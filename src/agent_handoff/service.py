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

import functools
import json
import os
import shutil
import subprocess
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from .adapters import get_adapter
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
from .storage import ConcurrentModification, DuplicateIdempotencyKey, NotFound, ProjectBusy, Store, sha256_text  # noqa: F401
from .verify import compare_workspace, validate_claims
from .workspace import WorkspaceInspector

S = HandoffStatus
HOME_DIRNAME = ".agent-handoff"
DEFAULT_TTL = timedelta(hours=72)
DEFAULT_ACK_TIMEOUT = timedelta(hours=24)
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
    ack_timeout: timedelta = DEFAULT_ACK_TIMEOUT
    # A checkpoint that is still DRAFT after this long was interrupted
    # (the process building it was killed).
    draft_timeout: timedelta = timedelta(minutes=15)
    # IN_PROGRESS with no activity for this long is reported (not failed):
    # the agent session may have died.
    idle_warning: timedelta = timedelta(hours=24)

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


def _retry_conflicts(fn):
    """Re-run a read-then-compare-and-set operation when another process
    changed the handoff in between. The re-run sees the new state, so the
    caller gets the meaningful answer (e.g. "already acknowledged by session
    X", or an idempotent success) instead of a bare ConcurrentModification.
    Safe because every wrapped operation commits all-or-nothing."""

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        for attempt in range(4):
            try:
                return fn(*args, **kwargs)
            except ConcurrentModification:
                if attempt == 3:
                    raise
        raise AssertionError("unreachable")

    return wrapper


@dataclass
class RecoveryReport:
    """What ``recover()`` repaired and what still needs the developer."""

    expired: list[str] = field(default_factory=list)
    interrupted_checkpoints: list[str] = field(default_factory=list)
    finished_deliveries: list[str] = field(default_factory=list)
    removed_mailbox_entries: list[str] = field(default_factory=list)
    removed_temp_dirs: list[str] = field(default_factory=list)
    needs_dispatch: list[str] = field(default_factory=list)
    possibly_abandoned: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def repaired(self) -> int:
        return sum(
            len(x)
            for x in (
                self.expired,
                self.interrupted_checkpoints,
                self.finished_deliveries,
                self.removed_mailbox_entries,
                self.removed_temp_dirs,
            )
        )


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
        extra_findings: list[Finding] | None = None,
    ) -> HandoffSummary:
        """Checkpoint the workspace and queue a handoff for developer approval.

        With an ``idempotency_key``, repeating the call returns the existing
        handoff instead of creating a second one.
        """
        if idempotency_key:
            with self.store.tx() as c:
                existing = self.store.get_by_idempotency_key(c, idempotency_key)
            if existing and self._checkpoint_abandoned(existing):
                # The earlier attempt never produced a checkpoint (it failed
                # or its process was killed): retrying starts over.
                self._release_idempotency_key(existing)
                existing = None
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
            pkg = self._build_package(hid, 1, data, source_agent, trigger, test_command, now, expires, extra_findings)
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
        self,
        handoff_id: str,
        data: CheckpointInput,
        *,
        actor: str,
        test_command: str | None = None,
        trigger: HandoffTrigger | None = None,
        extra_findings: list[Finding] | None = None,
    ) -> HandoffSummary:
        """Capture a fresh checkpoint revision. Any earlier review is void:
        the handoff returns to PENDING_APPROVAL. ``trigger`` replaces the
        recorded reason (e.g. a manual checkpoint that then hit a usage limit)."""
        with self.store.tx() as c:
            row = self.store.get(c, handoff_id)
        status = S(row["status"])
        if status not in (S.PENDING_APPROVAL, S.FAILED):
            raise InvalidState(f"cannot re-checkpoint a handoff in {status}")
        rev = row["checkpoint_revision"] + 1
        source = AgentRef.model_validate(row["source_agent"])
        now = self.now()
        expires = now + self.config.default_ttl
        new_trigger = trigger or HandoffTrigger(row["trigger"])
        pkg = self._build_package(handoff_id, rev, data, source, new_trigger, test_command, now, expires, extra_findings)
        pkg_json = self._serialize_checked(pkg)
        with self.store.tx() as c:
            digest = self.store.add_checkpoint(c, handoff_id, rev, pkg_json)
            if status == S.PENDING_APPROVAL:
                self.store.transition(
                    c, handoff_id, S.PENDING_APPROVAL, S.CHECKPOINTED, actor=actor,
                    detail={"revision": rev, "package_sha256": digest, "trigger": str(new_trigger)},
                    values={"checkpoint_revision": rev, "trigger": str(new_trigger)},
                )
                self.store.transition(
                    c, handoff_id, S.CHECKPOINTED, S.PENDING_APPROVAL, actor="system",
                    values={"expires_at": expires, "destination_agent": None},
                )
            else:
                self.store.transition(
                    c, handoff_id, S.FAILED, S.PENDING_APPROVAL, actor=actor,
                    detail={"revision": rev, "package_sha256": digest, "trigger": str(new_trigger)},
                    values={
                        "checkpoint_revision": rev,
                        "expires_at": expires,
                        "destination_agent": None,
                        "trigger": str(new_trigger),
                    },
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
        extra_findings: list[Finding] | None = None,
    ) -> HandoffPackage:
        # Run tests first: anything the test run writes (caches, reports) is then
        # part of the snapshot rather than showing up as drift straight away.
        executed = self._run_tests(test_command) if test_command else None
        snapshot = self.inspector.snapshot()
        changes, findings = validate_claims(data, snapshot, str(self.inspector.root))
        findings = [*(extra_findings or []), *findings]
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
        if executed:
            tests.append(executed)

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
    @_retry_conflicts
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

    @_retry_conflicts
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

    @_retry_conflicts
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
            try:
                with self.store.tx() as c:
                    self.store.update_fields(
                        c, handoff_id, S.APPROVED, {"delivery_attempts": row["delivery_attempts"] + 1}
                    )
                    self.store.add_event(c, handoff_id, actor, "delivery_error", detail={"error": str(e)})
            except ConcurrentModification:
                if self._dispatched_elsewhere(handoff_id, dest.agent, files):
                    return self.mailbox.path(dest.agent, handoff_id)
                raise
            raise DeliveryFailed(str(e)) from e

        try:
            with self.store.tx() as c:
                self.store.transition(
                    c, handoff_id, S.APPROVED, S.DISPATCHED, actor=actor, kind="dispatched",
                    detail={"channel": "mailbox", "path": str(path), "agent": dest.agent},
                    values={
                        "delivery_attempts": row["delivery_attempts"] + 1,
                        "ack_deadline": self.now() + self.config.ack_timeout,
                    },
                )
        except ConcurrentModification:
            if self._dispatched_elsewhere(handoff_id, dest.agent, files):
                return path
            raise
        return path

    def _dispatched_elsewhere(self, handoff_id: str, agent: str, files: dict[str, str]) -> bool:
        """True if a concurrent dispatch already delivered exactly this package."""
        status = self.get_summary(handoff_id).status
        return status in RELEASED and self.mailbox.matches(agent, handoff_id, files)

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

    @_retry_conflicts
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

    @_retry_conflicts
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

    @_retry_conflicts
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

    @_retry_conflicts
    def fail(self, handoff_id: str, *, actor: str, reason: str) -> HandoffSummary:
        """Mark a handoff failed (e.g. the destination session died). Releases
        the project lock and withdraws any undelivered package."""
        with self.store.tx() as c:
            row = self.store.get(c, handoff_id)
            self.store.transition(
                c, handoff_id, S(row["status"]), S.FAILED, actor=actor, kind="failed", reason=reason, detail={"reason": reason}
            )
        self._withdraw(row)
        return self.get_summary(handoff_id)

    @_retry_conflicts
    def reopen(self, handoff_id: str, *, actor: str) -> HandoffSummary:
        """Send a FAILED handoff back for a fresh developer approval, e.g. to
        retry with the same agent or pick a different one. The checkpoint is
        kept; the previous destination, acknowledgment and claim are cleared."""
        with self.store.tx() as c:
            row = self.store.get(c, handoff_id)
            if row["status"] != S.FAILED:
                raise InvalidState(f"only FAILED handoffs can be reopened (this one is {row['status']})")
            if row["checkpoint_revision"] < 1:
                raise InvalidState("handoff has no checkpoint; create a new handoff instead")
            self.store.transition(
                c, handoff_id, S.FAILED, S.PENDING_APPROVAL, actor=actor, kind="reopened",
                detail={"previous_destination": (row["destination_agent"] or {}).get("agent")},
                values={
                    "destination_agent": None,
                    "acknowledged_by": None,
                    "claimed_by": None,
                    "ack_deadline": None,
                    "expires_at": self.now() + self.config.default_ttl,
                },
            )
        self._withdraw(row)
        return self.get_summary(handoff_id)

    def _withdraw(self, row: dict[str, Any]) -> None:
        dest = row.get("destination_agent")
        if dest:
            self.mailbox.withdraw(dest["agent"], row["id"])

    def project_status(self) -> dict[str, Any]:
        """Which handoff (if any) currently owns this project."""
        with self.store.tx() as c:
            lock = self.store.get_lock(c, self.project_id)
            if not lock:
                return {"locked": False}
            row = self.store.get(c, lock["handoff_id"])
        return {
            "locked": True,
            "handoff_id": lock["handoff_id"],
            "agent": lock["agent"],
            "status": row["status"],
            "session_id": (row["acknowledged_by"] or {}).get("session_id"),
            "acquired_at": lock["acquired_at"].isoformat(),
        }

    def edit_allowed(self, agent: str, session_id: str | None = None) -> tuple[bool, str | None]:
        """Whether ``agent`` may modify the project right now. Used by agent
        edit guards (e.g. a Claude Code PreToolUse hook)."""
        st = self.project_status()
        if not st["locked"] or st["agent"] == agent and (
            session_id is None or st["session_id"] in (None, session_id)
        ):
            return True, None
        return False, (
            f"This project has been handed off to {st['agent']} (handoff {st['handoff_id'][:12]}, {st['status']}). "
            "Do not modify files. Tell the developer, who can cancel or fail that handoff with the `handoff` CLI."
        )

    def launch_command(self, handoff_id: str, extra_args: list[str] | None = None) -> list[str]:
        """Official headless command that starts the destination agent on a
        DISPATCHED handoff. Building it has no side effects."""
        summary = self.get_summary(handoff_id)
        if summary.status != S.DISPATCHED:
            raise InvalidState(f"handoff is {summary.status}; only DISPATCHED handoffs can be launched")
        assert summary.destination_agent is not None
        adapter = get_adapter(summary.destination_agent.agent)
        cmd = adapter.headless_command(handoff_id) if adapter else None
        if not cmd:
            raise HandoffError(f"{summary.destination_agent.agent} has no headless mode; ask it to read its mailbox")
        return [*cmd, *(extra_args or [])]

    def launch(self, handoff_id: str, *, actor: str, extra_args: list[str] | None = None, runner=subprocess.run) -> int:
        """Run the destination agent's headless command in the project, in
        the foreground, so the developer sees everything it does."""
        cmd = self.launch_command(handoff_id, extra_args)
        adapter = get_adapter(self.get_summary(handoff_id).destination_agent.agent)  # type: ignore[union-attr]
        if adapter is None or adapter.find_executable() is None:
            raise HandoffError(f"'{cmd[0]}' is not installed or not on PATH")
        with self.store.tx() as c:
            self.store.add_event(c, handoff_id, actor, "launch_started", detail={"argv0": cmd[0], "extra_args": extra_args or []})
        try:
            code = runner(cmd, cwd=self.config.project_root).returncode
        except OSError as e:
            with self.store.tx() as c:
                self.store.add_event(c, handoff_id, actor, "launch_error", detail={"error": str(e)})
            raise HandoffError(f"could not start {cmd[0]}: {e}") from e
        with self.store.tx() as c:
            self.store.add_event(c, handoff_id, actor, "launch_finished", detail={"exit_code": code})
        return code

    def diff_text(self, handoff_id: str) -> str | None:
        """The stored (already redacted) diff for the latest package."""
        ref = self.get_package(handoff_id).workspace.git_diff_reference
        if ref is None:
            return None
        text = (self.config.home / ref.path).read_bytes().decode("utf-8")
        self.redactor.assert_no_secrets(text)
        return text

    def verify(self, handoff_id: str) -> DriftReport:
        pkg = self.get_package(handoff_id)
        return compare_workspace(pkg.workspace, self.inspector.snapshot())

    # ------------------------------------------------------------------ #
    # Maintenance
    # ------------------------------------------------------------------ #
    def _checkpoint_abandoned(self, row: dict[str, Any]) -> bool:
        if row["checkpoint_revision"] >= 1:
            return False
        if row["status"] == S.FAILED:
            return True
        return row["status"] == S.DRAFT and self.now() - row["created_at"] > self.config.draft_timeout

    def _release_idempotency_key(self, row: dict[str, Any]) -> None:
        with self.store.tx() as c:
            if row["status"] == S.DRAFT:
                self.store.transition(
                    c, row["id"], S.DRAFT, S.FAILED, actor="system:recovery", kind="expired",
                    reason="checkpoint interrupted before it finished",
                )
            self.store.update_fields(c, row["id"], S.FAILED, {"idempotency_key": None})
            self.store.add_event(c, row["id"], "system:recovery", "idempotency_key_released", detail={})

    # ------------------------------------------------------------------ #
    # Crash recovery
    # ------------------------------------------------------------------ #
    def recover(self) -> RecoveryReport:
        """Repair what an interrupted process can leave behind. Safe to run
        at any time and repeatedly; it never approves or delivers anything
        the developer has not approved.

        * expire handoffs past their deadline (as ``expire_stale``)
        * fail checkpoints stuck in DRAFT (their process was killed)
        * finish a delivery whose files reached the mailbox but whose status
          update did not (crash between the two steps)
        * remove mailbox entries that no agent may act on any more, and
          half-written temp directories
        * report approved-but-undelivered and long-idle handoffs
        """
        rep = RecoveryReport(expired=self.expire_stale())
        now = self.now()
        with self.store.tx() as c:
            rows = {r["id"]: r for r in self.store.list(c, self.project_id)}

        for r in rows.values():
            if r["status"] == S.DRAFT and now - r["created_at"] > self.config.draft_timeout:
                try:
                    with self.store.tx() as c:
                        self.store.transition(
                            c, r["id"], S.DRAFT, S.FAILED, actor="system:recovery", kind="expired",
                            reason="checkpoint interrupted before it finished",
                        )
                    rep.interrupted_checkpoints.append(r["id"])
                except ConcurrentModification:
                    pass
            elif r["status"] == S.APPROVED:
                dest = (r["destination_agent"] or {}).get("agent")
                if dest and self.mailbox.exists(dest, r["id"]):
                    try:
                        self.dispatch(r["id"], actor="system:recovery")
                        rep.finished_deliveries.append(r["id"])
                    except Exception as e:  # noqa: BLE001
                        rep.errors.append(f"{r['id'][:12]}: could not finish delivery: {e}")
                else:
                    rep.needs_dispatch.append(r["id"])
            elif r["status"] == S.IN_PROGRESS and now - r["updated_at"] > self.config.idle_warning:
                rep.possibly_abandoned.append(r["id"])

        with self.store.tx() as c:
            rows = {r["id"]: r for r in self.store.list(c, self.project_id)}
        root = self.mailbox.root
        if root.exists():
            for agent_dir in [p for p in root.iterdir() if p.is_dir()]:
                for entry in agent_dir.iterdir():
                    if entry.name.startswith("."):
                        # temp dir of an interrupted delivery (".<id>.<random>")
                        age = datetime.now(UTC).timestamp() - entry.stat().st_mtime
                        if age > 600:
                            shutil.rmtree(entry, ignore_errors=True)
                            rep.removed_temp_dirs.append(f"{agent_dir.name}/{entry.name}")
                        continue
                    row = rows.get(entry.name)
                    if row is None:
                        # Unknown to this project. In a shared database it may
                        # be another project's: leave that alone.
                        orphan = self._belongs_to_other_project(entry.name) is None
                    else:
                        usable = S(row["status"]) in RELEASED or row["status"] == S.APPROVED
                        for_this_agent = (row["destination_agent"] or {}).get("agent") == agent_dir.name
                        orphan = not (usable and for_this_agent)
                    if orphan:
                        self.mailbox.withdraw(agent_dir.name, entry.name)
                        rep.removed_mailbox_entries.append(f"{agent_dir.name}/{entry.name}")
        return rep

    def _belongs_to_other_project(self, handoff_id: str) -> bool | None:
        """The store may be shared (e.g. PostgreSQL); never delete another
        project's mailbox entry. None = unknown handoff."""
        with self.store.tx() as c:
            try:
                return self.store.get(c, handoff_id)["project_id"] != self.project_id
            except NotFound:
                return None

    def expire_stale(self) -> list[str]:
        """Fail handoffs whose deadline passed before an agent acknowledged."""
        now = self.now()
        expired: list[str] = []
        with self.store.tx() as c:
            rows = self.store.list(c, self.project_id, EXPIRABLE)
        for r in rows:
            reason = None
            if r["expires_at"] and r["expires_at"] < now:
                reason, deadline = "expired", r["expires_at"]
            elif r["status"] == S.DISPATCHED and r["ack_deadline"] and r["ack_deadline"] < now:
                reason, deadline = "not acknowledged in time", r["ack_deadline"]
            if reason:
                try:
                    with self.store.tx() as c:
                        self.store.transition(
                            c, r["id"], S(r["status"]), S.FAILED, actor="system", kind="expired",
                            reason=reason, detail={"deadline": deadline.isoformat()},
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
        acknowledged_by=row.get("acknowledged_by"),
        claimed_by=row.get("claimed_by"),
        delivery_attempts=row.get("delivery_attempts") or 0,
        ack_deadline=row.get("ack_deadline"),
    )


def load_checkpoint_input(text: str) -> CheckpointInput:
    return CheckpointInput.model_validate(json.loads(text))
