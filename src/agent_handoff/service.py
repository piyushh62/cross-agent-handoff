"""Handoff orchestration: checkpoint -> package -> approval -> dispatch -> receive.

This module is the only place that changes handoff state. The CLI and HTTP
API are thin layers over :class:`HandoffService`.

Invariants enforced here:

* No package reaches a destination (mailbox) unless the handoff is APPROVED,
  and approval records the exact package hash that was released.
* Every stored or delivered package passes the secret gate.
* Every status change is a compare-and-set with an audit event.
* Acknowledgment and execution are owned by exactly one agent session.
"""

from __future__ import annotations

import json
import os
import subprocess
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from .agents import resolve_agent
from .briefing import render_briefing
from .mailbox import Mailbox, MailboxError
from .models import (
    AgentRef,
    AuditEvent,
    CheckpointInput,
    DiffReference,
    DriftReport,
    Finding,
    HandoffPackage,
    HandoffSummary,
    HandoffTrigger,
    ProgressSection,
    SecurityReport,
    TaskSection,
    TestResult,
)
from .security import SecretRedactor
from .state import EXPIRABLE, RELEASED, TERMINAL, HandoffStatus
from .storage import ConcurrentModification, DuplicateIdempotencyKey, NotFound, Store, sha256_text
from .verify import compare_workspace, validate_claims
from .workspace import WorkspaceInspector

S = HandoffStatus
HOME_DIRNAME = ".agent-handoff"
DEFAULT_TTL = timedelta(hours=72)
TEST_TIMEOUT_S = 900


# --------------------------------------------------------------------------- #
# Errors
# --------------------------------------------------------------------------- #


class HandoffError(Exception):
    """Base class for expected, user-facing failures."""


class NotApproved(HandoffError):
    pass


class StaleReview(HandoffError):
    pass


class Expired(HandoffError):
    pass


class WrongAgent(HandoffError):
    pass


class DuplicateAcknowledgment(HandoffError):
    pass


class DuplicateExecution(HandoffError):
    pass


class DeliveryFailed(HandoffError):
    pass


class InvalidState(HandoffError):
    pass


# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #


@dataclass
class HandoffConfig:
    project_root: Path
    home: Path
    database_url: str
    default_ttl: timedelta = DEFAULT_TTL

    @classmethod
    def for_project(cls, path: Path | str = ".", database_url: str | None = None) -> HandoffConfig:
        root = WorkspaceInspector(path).root
        home = root / HOME_DIRNAME
        url = database_url or os.environ.get("AGENT_HANDOFF_DATABASE_URL") or f"sqlite:///{(home / 'state.db').as_posix()}"
        return cls(project_root=root, home=home, database_url=url)


def project_id_for(root: Path) -> str:
    return sha256_text(os.path.normcase(str(root.resolve())))[:16]


def _ensure_home(home: Path) -> None:
    home.mkdir(parents=True, exist_ok=True)
    gi = home / ".gitignore"
    if not gi.exists():
        # Keep handoff state out of the user's repository without editing
        # their own .gitignore.
        gi.write_text("*\n", encoding="utf-8")


@dataclass
class Received:
    package: HandoffPackage
    briefing: str
    drift: DriftReport
    mailbox_path: Path
    status: HandoffStatus


@dataclass
class AckResult:
    handoff_id: str
    status: HandoffStatus
    already_acknowledged: bool
    session_id: str


@dataclass
class HandoffDetail:
    summary: HandoffSummary
    package: HandoffPackage
    revisions: list[dict[str, Any]] = field(default_factory=list)
    approvals: list[dict[str, Any]] = field(default_factory=list)


# --------------------------------------------------------------------------- #
# Service
# --------------------------------------------------------------------------- #


class HandoffService:
    def __init__(self, config: HandoffConfig, *, environ: dict[str, str] | None = None, clock=None):
        self.config = config
        _ensure_home(config.home)
        self.store = Store(config.database_url)
        self.inspector = WorkspaceInspector(config.project_root)
        self.redactor = SecretRedactor(environ)
        self.mailbox = Mailbox(config.home / "mailbox")
        self.project_id = project_id_for(config.project_root)
        self._clock = clock or (lambda: datetime.now(UTC))

    def close(self) -> None:
        self.store.dispose()

    def now(self) -> datetime:
        return self._clock()

    # ------------------------------------------------------------------ #
    # Lookup
    # ------------------------------------------------------------------ #
    def resolve_id(self, ref: str) -> str:
        """Accept a full handoff id or an unambiguous prefix."""
        with self.store.tx() as c:
            matches = self.store.find_by_prefix(c, ref)
        if ref in matches:
            return ref
        if len(matches) == 1:
            return matches[0]
        if not matches:
            raise NotFound(f"no handoff matches '{ref}'")
        raise HandoffError(f"'{ref}' is ambiguous ({len(matches)} matches)")

    def get_summary(self, handoff_id: str) -> HandoffSummary:
        self.expire_stale()
        with self.store.tx() as c:
            return _summary(self.store.get(c, handoff_id))

    def list_handoffs(self, statuses: list[HandoffStatus] | None = None, all_projects: bool = False) -> list[HandoffSummary]:
        self.expire_stale()
        with self.store.tx() as c:
            rows = self.store.list(c, None if all_projects else self.project_id, statuses)
        return [_summary(r) for r in rows]

    def get_package(self, handoff_id: str, revision: int | None = None) -> HandoffPackage:
        """The latest approved package if one exists, else the checkpoint."""
        with self.store.tx() as c:
            if revision is None:
                approved = [a for a in self.store.list_approvals(c, handoff_id) if a["decision"] == "approved"]
                if approved:
                    return HandoffPackage.model_validate_json(approved[-1]["package_json"])
            cp = self.store.get_checkpoint(c, handoff_id, revision)
        return HandoffPackage.model_validate_json(cp["package_json"])

    def get_detail(self, handoff_id: str) -> HandoffDetail:
        summary = self.get_summary(handoff_id)
        with self.store.tx() as c:
            revisions = self.store.list_checkpoints(c, handoff_id)
            approvals = [
                {k: v for k, v in a.items() if k != "package_json"} for a in self.store.list_approvals(c, handoff_id)
            ]
        return HandoffDetail(summary, self.get_package(handoff_id), revisions, approvals)

    def events(self, handoff_id: str) -> list[AuditEvent]:
        with self.store.tx() as c:
            return [AuditEvent.model_validate(e) for e in self.store.list_events(c, handoff_id)]

    # ------------------------------------------------------------------ #
    # Stage 1-3: checkpoint & package
    # ------------------------------------------------------------------ #
    def create_handoff(
        self,
        data: CheckpointInput,
        source_agent: AgentRef,
        trigger: HandoffTrigger = HandoffTrigger.MANUAL,
        *,
        actor: str,
        idempotency_key: str | None = None,
        test_command: str | None = None,
        ttl: timedelta | None = None,
    ) -> HandoffSummary:
        """Checkpoint the workspace and queue a handoff for developer approval.

        With an ``idempotency_key``, repeating the call returns the existing
        handoff instead of creating a second one.
        """
        if idempotency_key:
            with self.store.tx() as c:
                existing = self.store.get_by_idempotency_key(c, idempotency_key)
            if existing:
                return _summary(existing)

        hid = uuid.uuid4().hex
        now = self.now()
        expires = now + (ttl or self.config.default_ttl)
        try:
            with self.store.tx() as c:
                self.store.insert_handoff(
                    c,
                    dict(
                        id=hid,
                        project_id=self.project_id,
                        status=str(S.DRAFT),
                        trigger=str(trigger),
                        source_agent=source_agent.model_dump(mode="json"),
                        objective=self.redactor.redact(data.objective).text[:500],
                        checkpoint_revision=0,
                        idempotency_key=idempotency_key,
                        delivery_attempts=0,
                        row_version=1,
                        created_at=now,
                        updated_at=now,
                        expires_at=expires,
                    ),
                )
                self.store.add_event(
                    c, hid, actor, "created", None, S.DRAFT, {"trigger": str(trigger), "source": source_agent.agent}
                )
        except DuplicateIdempotencyKey:
            # Lost a race with a concurrent identical request.
            with self.store.tx() as c:
                existing = self.store.get_by_idempotency_key(c, idempotency_key or "")
            if existing is None:
                raise
            return _summary(existing)

        try:
            pkg = self._build_package(hid, 1, data, source_agent, trigger, test_command, now, expires)
            pkg_json = self._serialize_checked(pkg)
        except Exception as e:
            with self.store.tx() as c:
                self.store.transition(
                    c, hid, S.DRAFT, S.FAILED, actor="system", reason=f"checkpoint failed: {e}", detail={"error": str(e)}
                )
            raise

        with self.store.tx() as c:
            digest = self.store.add_checkpoint(c, hid, 1, pkg_json)
            self.store.transition(
                c,
                hid,
                S.DRAFT,
                S.CHECKPOINTED,
                actor=actor,
                detail={"revision": 1, "package_sha256": digest, "redactions": pkg.security.redaction_count},
                values={"checkpoint_revision": 1},
            )
            self.store.transition(c, hid, S.CHECKPOINTED, S.PENDING_APPROVAL, actor="system")
            return _summary(self.store.get(c, hid))

    def recheckpoint(
        self, handoff_id: str, data: CheckpointInput, *, actor: str, test_command: str | None = None
    ) -> HandoffSummary:
        """Capture a fresh checkpoint revision. Any earlier review is void:
        the handoff returns to PENDING_APPROVAL."""
        with self.store.tx() as c:
            row = self.store.get(c, handoff_id)
        status = S(row["status"])
        if status not in (S.PENDING_APPROVAL, S.FAILED):
            raise InvalidState(f"cannot re-checkpoint a handoff in {status}")
        rev = row["checkpoint_revision"] + 1
        source = AgentRef.model_validate(row["source_agent"])
        now = self.now()
        expires = now + self.config.default_ttl
        pkg = self._build_package(handoff_id, rev, data, source, HandoffTrigger(row["trigger"]), test_command, now, expires)
        pkg_json = self._serialize_checked(pkg)
        with self.store.tx() as c:
            digest = self.store.add_checkpoint(c, handoff_id, rev, pkg_json)
            if status == S.PENDING_APPROVAL:
                self.store.transition(
                    c, handoff_id, S.PENDING_APPROVAL, S.CHECKPOINTED, actor=actor,
                    detail={"revision": rev, "package_sha256": digest}, values={"checkpoint_revision": rev},
                )
                self.store.transition(
                    c, handoff_id, S.CHECKPOINTED, S.PENDING_APPROVAL, actor="system",
                    values={"expires_at": expires, "destination_agent": None},
                )
            else:
                self.store.transition(
                    c, handoff_id, S.FAILED, S.PENDING_APPROVAL, actor=actor,
                    detail={"revision": rev, "package_sha256": digest},
                    values={"checkpoint_revision": rev, "expires_at": expires, "destination_agent": None},
                )
            return _summary(self.store.get(c, handoff_id))

    def _build_package(
        self,
        hid: str,
        revision: int,
        data: CheckpointInput,
        source_agent: AgentRef,
        trigger: HandoffTrigger,
        test_command: str | None,
        created_at: datetime,
        expires_at: datetime,
    ) -> HandoffPackage:
        snapshot = self.inspector.snapshot()
        changes, findings = validate_claims(data, snapshot, str(self.inspector.root))
        snapshot = snapshot.model_copy(update={"changes": changes})

        # Diff -> redacted file referenced by hash.
        security = SecurityReport()
        raw = self.inspector.diff()
        security.excluded_files = raw.excluded_files
        if raw.text:
            red = self.redactor.redact(raw.text)
            for k, v in red.counts.items():
                security.redactions_by_kind[k] = security.redactions_by_kind.get(k, 0) + v
            rel = Path("checkpoints") / hid / f"r{revision}" / "diff.patch"
            dest = self.config.home / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(red.text.encode("utf-8"))
            snapshot = snapshot.model_copy(
                update={
                    "git_diff_reference": DiffReference(
                        path=rel.as_posix(),
                        sha256=sha256_text(red.text),
                        size_bytes=len(red.text.encode("utf-8")),
                        truncated=raw.truncated,
                        excluded_files=raw.excluded_files,
                    )
                }
            )
            if raw.truncated:
                findings.append(Finding(code="DIFF_TRUNCATED", severity="warning", message="Diff exceeded size limit and was truncated."))
        if raw.excluded_files:
            findings.append(
                Finding(
                    code="SENSITIVE_FILES_EXCLUDED",
                    severity="info",
                    message="Contents of sensitive files were not included: " + ", ".join(raw.excluded_files),
                )
            )

        tests: list[TestResult] = [
            TestResult(command=t.command, outcome=t.outcome, summary=t.summary, source="reported") for t in data.test_results
        ]
        if test_command:
            tests.append(self._run_tests(test_command))

        pkg_dict: dict[str, Any] = HandoffPackage(
            handoff_id=hid,
            project_id=self.project_id,
            checkpoint_revision=revision,
            trigger=trigger,
            source_agent=source_agent,
            task=TaskSection(
                objective=data.objective,
                original_instructions=data.original_instructions,
                summary=data.summary,
                status=data.status,
            ),
            progress=ProgressSection(
                completed_tasks=data.completed_tasks, pending_tasks=data.pending_tasks, current_task=data.current_task
            ),
            workspace=snapshot,
            decisions=data.decisions,
            constraints=data.constraints,
            known_issues=data.known_issues,
            test_results=tests,
            dependencies=data.dependencies,
            next_steps=data.next_steps,
            validation=findings,
            security=security,
            created_at=created_at,
            expires_at=expires_at,
        ).model_dump(mode="json")

        redacted, counts = self.redactor.redact_obj(pkg_dict)
        for k, v in counts.items():
            security.redactions_by_kind[k] = security.redactions_by_kind.get(k, 0) + v
        security.redaction_count = sum(security.redactions_by_kind.values())
        redacted["security"] = security.model_dump(mode="json")
        if security.redaction_count:
            redacted["validation"].append(
                Finding(
                    code="SECRETS_REDACTED",
                    severity="warning",
                    message=f"{security.redaction_count} secret value(s) were redacted from the handoff.",
                ).model_dump(mode="json")
            )
        return HandoffPackage.model_validate(redacted)

    def _run_tests(self, command: str) -> TestResult:
        """Run a developer-supplied test command so results are verified
        rather than reported. Only reachable from the local CLI."""
        started = self.now()
        try:
            proc = subprocess.run(
                command,
                shell=True,
                cwd=self.config.project_root,
                capture_output=True,
                timeout=TEST_TIMEOUT_S,
            )
            out = (proc.stdout + b"\n" + proc.stderr).decode("utf-8", "replace")
            tail = self.redactor.redact(out[-4000:]).text
            return TestResult(
                command=command,
                outcome="passed" if proc.returncode == 0 else "failed",
                source="executed",
                exit_code=proc.returncode,
                output_tail=tail,
                ran_at=started,
            )
        except subprocess.TimeoutExpired:
            return TestResult(command=command, outcome="error", source="executed", summary="timed out", ran_at=started)

    def _serialize_checked(self, pkg: HandoffPackage) -> str:
        text = pkg.model_dump_json(indent=2)
        self.redactor.assert_no_secrets(text)
        return text

    # ------------------------------------------------------------------ #
    # Stage 4: developer decision
    # ------------------------------------------------------------------ #
    def approve(
        self,
        handoff_id: str,
        *,
        actor: str,
        destination: AgentRef,
        continuation_instructions: str | None = None,
        reviewed_revision: int | None = None,
    ) -> HandoffSummary:
        """Record the developer's approval. Does not deliver anything."""
        self.expire_stale()
        resolve_agent(destination.agent)  # validates the destination is known
        with self.store.tx() as c:
            row = self.store.get(c, handoff_id)
            if row["status"] != S.PENDING_APPROVAL:
                raise InvalidState(f"handoff is {row['status']}, not PENDING_APPROVAL")
            if reviewed_revision is not None and reviewed_revision != row["checkpoint_revision"]:
                raise StaleReview(
                    f"you reviewed revision {reviewed_revision} but the latest is {row['checkpoint_revision']}; review again"
                )
            cp = self.store.get_checkpoint(c, handoff_id, row["checkpoint_revision"])

        pkg = HandoffPackage.model_validate_json(cp["package_json"])
        instr = self.redactor.redact(continuation_instructions).text if continuation_instructions else None
        final = pkg.model_copy(update={"destination_agent": destination, "continuation_instructions": instr})
        final_json = self._serialize_checked(final)
        digest = sha256_text(final_json)

        with self.store.tx() as c:
            self.store.transition(
                c,
                handoff_id,
                S.PENDING_APPROVAL,
                S.APPROVED,
                actor=actor,
                kind="approved",
                detail={"destination": destination.agent, "revision": pkg.checkpoint_revision, "package_sha256": digest},
                values={"destination_agent": destination.model_dump(mode="json")},
            )
            self.store.add_approval(
                c,
                handoff_id=handoff_id,
                checkpoint_revision=pkg.checkpoint_revision,
                decision="approved",
                actor=actor,
                destination_agent=destination.model_dump(mode="json"),
                package_sha256=digest,
                package_json=final_json,
                note=instr,
            )
            return _summary(self.store.get(c, handoff_id))

    def reject(self, handoff_id: str, *, actor: str, reason: str | None = None) -> HandoffSummary:
        with self.store.tx() as c:
            row = self.store.get(c, handoff_id)
            self.store.transition(
                c, handoff_id, S(row["status"]), S.REJECTED, actor=actor, kind="rejected",
                reason=reason, detail={"reason": reason},
            )
            self.store.add_approval(
                c, handoff_id=handoff_id, checkpoint_revision=row["checkpoint_revision"],
                decision="rejected", actor=actor, note=reason,
            )
            return _summary(self.store.get(c, handoff_id))

    def cancel(self, handoff_id: str, *, actor: str, reason: str | None = None) -> HandoffSummary:
        with self.store.tx() as c:
            row = self.store.get(c, handoff_id)
            status = S(row["status"])
            if status in TERMINAL or status == S.IN_PROGRESS:
                raise InvalidState(f"cannot cancel a handoff in {status}")
            self.store.transition(
                c, handoff_id, status, S.CANCELLED, actor=actor, kind="cancelled", reason=reason, detail={"reason": reason}
            )
            dest = row["destination_agent"]
        if dest and status in (S.DISPATCHED, S.ACKNOWLEDGED):
            self.mailbox.withdraw(dest["agent"], handoff_id)
        return self.get_summary(handoff_id)

    # ------------------------------------------------------------------ #
    # Stage 5: delivery & continuation
    # ------------------------------------------------------------------ #
    def dispatch(self, handoff_id: str, *, actor: str) -> Path:
        """Deliver an APPROVED handoff to its destination's mailbox.

        Safe to retry: the mailbox write is idempotent, and the status only
        advances after the files are in place.
        """
        self.expire_stale()
        with self.store.tx() as c:
            row = self.store.get(c, handoff_id)
            if row["status"] != S.APPROVED:
                raise NotApproved(f"handoff is {row['status']}; only APPROVED handoffs can be dispatched")
            approval = [a for a in self.store.list_approvals(c, handoff_id) if a["decision"] == "approved"][-1]

        pkg_json: str = approval["package_json"]
        if sha256_text(pkg_json) != approval["package_sha256"]:
            raise DeliveryFailed("approved package does not match its recorded hash")
        self.redactor.assert_no_secrets(pkg_json)
        pkg = HandoffPackage.model_validate_json(pkg_json)
        dest = pkg.destination_agent
        assert dest is not None

        files = {"package.json": pkg_json, "BRIEFING.md": render_briefing(pkg)}
        if pkg.workspace.git_diff_reference:
            diff_text = (self.config.home / pkg.workspace.git_diff_reference.path).read_bytes().decode("utf-8")
            if sha256_text(diff_text) != pkg.workspace.git_diff_reference.sha256:
                raise DeliveryFailed("stored diff does not match the checkpoint hash")
            self.redactor.assert_no_secrets(diff_text)
            files["diff.patch"] = diff_text

        try:
            path = self.mailbox.deliver(dest.agent, handoff_id, files)
        except (OSError, MailboxError) as e:
            with self.store.tx() as c:
                self.store.update_fields(
                    c, handoff_id, S.APPROVED, {"delivery_attempts": row["delivery_attempts"] + 1}
                )
                self.store.add_event(c, handoff_id, actor, "delivery_error", detail={"error": str(e)})
            raise DeliveryFailed(str(e)) from e

        with self.store.tx() as c:
            self.store.transition(
                c, handoff_id, S.APPROVED, S.DISPATCHED, actor=actor, kind="dispatched",
                detail={"channel": "mailbox", "path": str(path), "agent": dest.agent},
                values={"delivery_attempts": row["delivery_attempts"] + 1},
            )
        return path

    def inbox(self, agent: str) -> list[HandoffSummary]:
        self.expire_stale()
        out = []
        for s in self.list_handoffs([S.DISPATCHED, S.ACKNOWLEDGED, S.IN_PROGRESS]):
            if s.destination_agent and s.destination_agent.agent == agent:
                out.append(s)
        return out

    def receive(self, handoff_id: str, agent: str) -> Received:
        """Load a delivered handoff for the destination agent and compare it
        with the live workspace. Read-only."""
        self.expire_stale()
        with self.store.tx() as c:
            row = self.store.get(c, handoff_id)
            approval = [a for a in self.store.list_approvals(c, handoff_id) if a["decision"] == "approved"]
        status = S(row["status"])
        if status not in RELEASED:
            raise NotApproved(f"handoff is {status}; it has not been released to an agent")
        dest = row["destination_agent"] or {}
        if dest.get("agent") != agent:
            raise WrongAgent(f"handoff was approved for '{dest.get('agent')}', not '{agent}'")

        pkg_json = self.mailbox.read(agent, handoff_id, "package.json")
        if not approval or sha256_text(pkg_json) != approval[-1]["package_sha256"]:
            raise DeliveryFailed("mailbox package does not match the approved package")
        pkg = HandoffPackage.model_validate_json(pkg_json)
        drift = compare_workspace(pkg.workspace, self.inspector.snapshot())
        return Received(
            package=pkg,
            briefing=render_briefing(pkg, drift),
            drift=drift,
            mailbox_path=self.mailbox.path(agent, handoff_id),
            status=status,
        )

    def acknowledge(self, handoff_id: str, agent: str, session_id: str) -> AckResult:
        """Destination agent confirms receipt. Exactly one session can own a
        handoff; repeat acks from that session are no-ops."""
        if not session_id:
            raise HandoffError("session_id is required to acknowledge")
        self.expire_stale()
        actor = f"agent:{agent}"
        with self.store.tx() as c:
            row = self.store.get(c, handoff_id)
            status = S(row["status"])
            if status not in RELEASED:
                raise NotApproved(f"handoff is {status}; it cannot be acknowledged")
            dest = row["destination_agent"] or {}
            if dest.get("agent") != agent:
                raise WrongAgent(f"handoff was approved for '{dest.get('agent')}', not '{agent}'")
            if status == S.DISPATCHED:
                ack = {"agent": agent, "session_id": session_id, "at": self.now().isoformat()}
                self.store.transition(
                    c, handoff_id, S.DISPATCHED, S.ACKNOWLEDGED, actor=actor, kind="acknowledged",
                    detail=ack, values={"acknowledged_by": ack},
                )
                return AckResult(handoff_id, S.ACKNOWLEDGED, False, session_id)
            prior = row["acknowledged_by"] or {}
            if prior.get("session_id") == session_id:
                self.store.add_event(c, handoff_id, actor, "duplicate_ack_ignored", detail={"session_id": session_id})
                return AckResult(handoff_id, status, True, session_id)
        self._audit_refusal(
            handoff_id, actor, "duplicate_ack_rejected",
            {"session_id": session_id, "owner_session": prior.get("session_id")},
            DuplicateAcknowledgment(
                f"handoff already acknowledged by session {prior.get('session_id')}; "
                "the developer can cancel and re-approve it if that session is gone"
            ),
        )

    def _audit_refusal(self, handoff_id: str, actor: str, kind: str, detail: dict[str, Any], exc: Exception):
        """Record a refused operation in its own transaction, then raise.
        (Raising inside the original transaction would roll the record back.)"""
        with self.store.tx() as c:
            self.store.add_event(c, handoff_id, actor, kind, detail=detail)
        raise exc

    def start(self, handoff_id: str, agent: str, session_id: str) -> HandoffSummary:
        with self.store.tx() as c:
            row = self.store.get(c, handoff_id)
            status = S(row["status"])
            owner = row["acknowledged_by"] or {}
        if owner.get("agent") != agent or owner.get("session_id") != session_id:
            self._audit_refusal(
                handoff_id, f"agent:{agent}", "duplicate_execution_rejected",
                {"session_id": session_id, "owner_session": owner.get("session_id")},
                DuplicateExecution(
                    f"handoff is owned by {owner.get('agent')} session {owner.get('session_id')}; refusing to start it here"
                ),
            )
        with self.store.tx() as c:
            row = self.store.get(c, handoff_id)
            status = S(row["status"])
            if status == S.IN_PROGRESS:
                return _summary(row)  # idempotent
            if status != S.ACKNOWLEDGED:
                raise InvalidState(f"handoff is {status}; acknowledge it before starting")
            self.store.transition(
                c, handoff_id, S.ACKNOWLEDGED, S.IN_PROGRESS, actor=f"agent:{agent}", kind="started",
                values={"claimed_by": {"agent": agent, "session_id": session_id}},
            )
            return _summary(self.store.get(c, handoff_id))

    def complete(self, handoff_id: str, agent: str, session_id: str, summary: str | None = None) -> HandoffSummary:
        with self.store.tx() as c:
            row = self.store.get(c, handoff_id)
            claim = row["claimed_by"] or {}
            if claim.get("agent") != agent or claim.get("session_id") != session_id:
                raise DuplicateExecution("only the session that started this handoff can complete it")
            if row["status"] == S.COMPLETED:
                return _summary(row)
            text = self.redactor.redact(summary).text if summary else None
            self.store.transition(
                c, handoff_id, S.IN_PROGRESS, S.COMPLETED, actor=f"agent:{agent}", kind="completed",
                detail={"summary": text}, reason=text,
            )
            return _summary(self.store.get(c, handoff_id))

    def fail(self, handoff_id: str, *, actor: str, reason: str) -> HandoffSummary:
        with self.store.tx() as c:
            row = self.store.get(c, handoff_id)
            self.store.transition(
                c, handoff_id, S(row["status"]), S.FAILED, actor=actor, kind="failed", reason=reason, detail={"reason": reason}
            )
            return _summary(self.store.get(c, handoff_id))

    def verify(self, handoff_id: str) -> DriftReport:
        pkg = self.get_package(handoff_id)
        return compare_workspace(pkg.workspace, self.inspector.snapshot())

    # ------------------------------------------------------------------ #
    # Maintenance
    # ------------------------------------------------------------------ #
    def expire_stale(self) -> list[str]:
        """Fail handoffs whose deadline passed before an agent acknowledged."""
        now = self.now()
        expired: list[str] = []
        with self.store.tx() as c:
            rows = self.store.list(c, self.project_id, EXPIRABLE)
        for r in rows:
            if r["expires_at"] and r["expires_at"] < now:
                try:
                    with self.store.tx() as c:
                        self.store.transition(
                            c, r["id"], S(r["status"]), S.FAILED, actor="system", kind="expired",
                            reason="expired", detail={"expires_at": r["expires_at"].isoformat()},
                        )
                    expired.append(r["id"])
                    if r["destination_agent"] and r["status"] == S.DISPATCHED:
                        self.mailbox.withdraw(r["destination_agent"]["agent"], r["id"])
                except ConcurrentModification:
                    pass  # someone else moved it first
        return expired


def _summary(row: dict[str, Any]) -> HandoffSummary:
    return HandoffSummary(
        handoff_id=row["id"],
        project_id=row["project_id"],
        status=HandoffStatus(row["status"]),
        trigger=HandoffTrigger(row["trigger"]),
        source_agent=AgentRef.model_validate(row["source_agent"]),
        destination_agent=AgentRef.model_validate(row["destination_agent"]) if row["destination_agent"] else None,
        objective=row["objective"],
        checkpoint_revision=row["checkpoint_revision"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        expires_at=row["expires_at"],
        status_reason=row["status_reason"],
    )


def load_checkpoint_input(text: str) -> CheckpointInput:
    return CheckpointInput.model_validate(json.loads(text))
