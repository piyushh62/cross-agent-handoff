"""End-to-end handoff scenarios against a real git repository."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest

from agent_handoff.models import CheckpointInput, HandoffTrigger, Provenance
from agent_handoff.security import SecretRedactor
from agent_handoff.service import (
    DeliveryFailed,
    DuplicateAcknowledgment,
    DuplicateExecution,
    InvalidState,
    NotApproved,
    StaleReview,
    WrongAgent,
)
from agent_handoff.state import HandoffStatus as S
from agent_handoff.storage import ConcurrentModification

from .conftest import git


def _approve(svc, hid, codex, **kw):
    rev = svc.get_summary(hid).checkpoint_revision
    return svc.approve(hid, actor="developer:test", destination=codex, reviewed_revision=rev, **kw)


def _delivered(svc, hid, codex, **kw):
    _approve(svc, hid, codex, **kw)
    return svc.dispatch(hid, actor="developer:test")


# --------------------------------------------------------------------------- #
# Scenario 2 & 3: manual handoff, checkpoint created
# --------------------------------------------------------------------------- #


def test_manual_handoff_creates_checkpoint(svc, claude, work_in_progress, repo):
    s = svc.create_handoff(work_in_progress, claude, HandoffTrigger.MANUAL, actor="agent:claude-code")
    assert s.status == S.PENDING_APPROVAL
    assert s.checkpoint_revision == 1

    pkg = svc.get_package(s.handoff_id)
    assert pkg.version == 1
    assert pkg.destination_agent is None
    assert pkg.task.objective == "Add rate limiting to the API"
    assert [t.description for t in pkg.progress.completed_tasks] == ["Create TokenBucket class", "Wire limiter into handler"]
    assert pkg.workspace.git_branch == "main"
    assert pkg.workspace.head_commit == git(repo, "rev-parse", "HEAD").strip()

    changes = {c.path: c for c in pkg.workspace.changes}
    assert changes["app/main.py"].change_type == "modified"
    assert changes["app/ratelimit.py"].change_type == "untracked"
    assert all(c.provenance == Provenance.VERIFIED for c in changes.values())

    ref = pkg.workspace.git_diff_reference
    assert ref is not None
    diff = (svc.config.home / ref.path).read_text(encoding="utf-8")
    assert "limiter.check()" in diff

    kinds = [(e.from_status, e.to_status) for e in svc.events(s.handoff_id)]
    assert kinds == [(None, S.DRAFT), (S.DRAFT, S.CHECKPOINTED), (S.CHECKPOINTED, S.PENDING_APPROVAL)]


def test_checkpoint_does_not_modify_repository(svc, claude, work_in_progress, repo):
    before = git(repo, "status", "--porcelain")
    head = git(repo, "rev-parse", "HEAD")
    svc.create_handoff(work_in_progress, claude, actor="t")
    assert git(repo, "status", "--porcelain") == before
    assert git(repo, "rev-parse", "HEAD") == head
    assert git(repo, "stash", "list") == ""


def test_usage_limit_trigger_is_recorded(svc, claude, work_in_progress):
    """Scenario 1 (Phase 1 part): a usage-limit-triggered checkpoint is
    labelled as such and still waits for approval."""
    s = svc.create_handoff(work_in_progress, claude, HandoffTrigger.USAGE_LIMIT, actor="t")
    assert s.trigger == HandoffTrigger.USAGE_LIMIT
    assert s.status == S.PENDING_APPROVAL


def test_agent_claims_are_validated_against_git(svc, claude, repo):
    (repo / "app" / "main.py").write_text("changed\n", encoding="utf-8")
    data = CheckpointInput(objective="x", next_steps=["y"], files_touched=["app/main.py", "app/ghost.py"])
    pkg = svc.get_package(svc.create_handoff(data, claude, actor="t").handoff_id)
    ghost = next(c for c in pkg.workspace.changes if c.path == "app/ghost.py")
    assert ghost.provenance == Provenance.CONTRADICTED
    assert any(f.code == "CLAIMED_FILE_UNCHANGED" for f in pkg.validation)


def test_idempotent_create(svc, claude, work_in_progress):
    a = svc.create_handoff(work_in_progress, claude, actor="t", idempotency_key="claude-session-1:limit")
    b = svc.create_handoff(work_in_progress, claude, actor="t", idempotency_key="claude-session-1:limit")
    assert a.handoff_id == b.handoff_id
    assert len(svc.list_handoffs()) == 1


def test_executed_tests_are_recorded_as_verified(svc, claude, work_in_progress):
    s = svc.create_handoff(work_in_progress, claude, actor="t", test_command='python -c "import sys; sys.exit(1)"')
    pkg = svc.get_package(s.handoff_id)
    executed = [t for t in pkg.test_results if t.source == "executed"]
    assert executed and executed[0].outcome == "failed" and executed[0].exit_code == 1


# --------------------------------------------------------------------------- #
# Scenario 4: restart during pending handoff
# --------------------------------------------------------------------------- #


def test_restart_preserves_pending_handoff(make_service, claude, codex, work_in_progress):
    first = make_service()
    hid = first.create_handoff(work_in_progress, claude, actor="t").handoff_id
    first.close()

    second = make_service()  # fresh process, same store
    assert second.get_summary(hid).status == S.PENDING_APPROVAL
    _delivered(second, hid, codex)
    assert second.get_summary(hid).status == S.DISPATCHED


# --------------------------------------------------------------------------- #
# Scenarios 5 & 6: reject / approve; nothing moves without approval
# --------------------------------------------------------------------------- #


def test_reject(svc, claude, codex, work_in_progress):
    hid = svc.create_handoff(work_in_progress, claude, actor="t").handoff_id
    s = svc.reject(hid, actor="developer:test", reason="wrong approach")
    assert s.status == S.REJECTED
    with pytest.raises(InvalidState):
        _approve(svc, hid, codex)
    with pytest.raises(NotApproved):
        svc.dispatch(hid, actor="x")
    assert not svc.mailbox.exists("codex", hid)


def test_nothing_delivered_before_approval(svc, claude, codex, work_in_progress):
    hid = svc.create_handoff(work_in_progress, claude, actor="t").handoff_id
    with pytest.raises(NotApproved):
        svc.dispatch(hid, actor="x")
    with pytest.raises(NotApproved):
        svc.receive(hid, "codex")
    with pytest.raises(NotApproved):
        svc.acknowledge(hid, "codex", "s1")
    assert not (svc.config.home / "mailbox").exists() or not any((svc.config.home / "mailbox").rglob("package.json"))


def test_approve_then_dispatch(svc, claude, codex, work_in_progress):
    hid = svc.create_handoff(work_in_progress, claude, actor="t").handoff_id
    s = _approve(svc, hid, codex, continuation_instructions="Focus on refill first.")
    assert s.status == S.APPROVED
    assert not svc.mailbox.exists("codex", hid)  # approval alone does not deliver

    path = svc.dispatch(hid, actor="developer:test")
    assert svc.get_summary(hid).status == S.DISPATCHED
    assert {p.name for p in Path(path).iterdir()} == {"package.json", "BRIEFING.md", "diff.patch", "MANIFEST.json"}
    approvals = svc.get_detail(hid).approvals
    assert approvals[-1]["decision"] == "approved" and approvals[-1]["actor"] == "developer:test"


def test_stale_review_refused(svc, claude, codex, work_in_progress, repo):
    hid = svc.create_handoff(work_in_progress, claude, actor="t").handoff_id
    reviewed = svc.get_summary(hid).checkpoint_revision
    (repo / "app" / "ratelimit.py").write_text("class TokenBucket:\n    def refill(self): ...\n", encoding="utf-8")
    svc.recheckpoint(hid, work_in_progress, actor="agent:claude-code")
    with pytest.raises(StaleReview):
        svc.approve(hid, actor="d", destination=codex, reviewed_revision=reviewed)


# --------------------------------------------------------------------------- #
# Scenarios 7 & 8: Codex receives and acknowledges
# --------------------------------------------------------------------------- #


def test_codex_receives_and_acknowledges(svc, claude, codex, work_in_progress):
    hid = svc.create_handoff(work_in_progress, claude, actor="t").handoff_id
    _delivered(svc, hid, codex, continuation_instructions="Focus on refill first.")

    assert [s.handoff_id for s in svc.inbox("codex")] == [hid]
    got = svc.receive(hid, "codex")
    assert got.package.destination_agent.agent == "codex"
    assert got.drift.clean
    assert "Add rate limiting to the API" in got.briefing
    assert "Focus on refill first." in got.briefing
    assert "Before you change anything" in got.briefing

    ack = svc.acknowledge(hid, "codex", "codex-1")
    assert ack.status == S.ACKNOWLEDGED and not ack.already_acknowledged
    svc.start(hid, "codex", "codex-1")
    done = svc.complete(hid, "codex", "codex-1", "refill implemented")
    assert done.status == S.COMPLETED


def test_wrong_agent_cannot_receive(svc, claude, codex, work_in_progress):
    hid = svc.create_handoff(work_in_progress, claude, actor="t").handoff_id
    _delivered(svc, hid, codex)
    with pytest.raises(WrongAgent):
        svc.receive(hid, "claude-code")
    with pytest.raises(WrongAgent):
        svc.acknowledge(hid, "claude-code", "s")


# --------------------------------------------------------------------------- #
# Scenario 9: duplicate delivery / acknowledgment / execution
# --------------------------------------------------------------------------- #


def test_duplicate_delivery_and_ack(svc, claude, codex, work_in_progress):
    hid = svc.create_handoff(work_in_progress, claude, actor="t").handoff_id
    _delivered(svc, hid, codex)
    with pytest.raises(NotApproved):
        svc.dispatch(hid, actor="x")  # already dispatched

    svc.acknowledge(hid, "codex", "codex-1")
    again = svc.acknowledge(hid, "codex", "codex-1")
    assert again.already_acknowledged
    with pytest.raises(DuplicateAcknowledgment):
        svc.acknowledge(hid, "codex", "codex-2")

    with pytest.raises(DuplicateExecution):
        svc.start(hid, "codex", "codex-2")
    svc.start(hid, "codex", "codex-1")
    svc.start(hid, "codex", "codex-1")  # idempotent
    with pytest.raises(DuplicateExecution):
        svc.complete(hid, "codex", "codex-2")
    kinds = [e.kind for e in svc.events(hid)]
    assert "duplicate_ack_ignored" in kinds and "duplicate_ack_rejected" in kinds


def test_concurrent_transition_loses_cleanly(svc, claude, codex, work_in_progress):
    hid = svc.create_handoff(work_in_progress, claude, actor="t").handoff_id
    _approve(svc, hid, codex)
    # A second process that still believes the handoff is pending tries to reject it.
    with pytest.raises(ConcurrentModification):
        with svc.store.tx() as c:
            svc.store.transition(c, hid, S.PENDING_APPROVAL, S.REJECTED, actor="other")
    assert svc.get_summary(hid).status == S.APPROVED


def test_tampered_mailbox_detected(svc, claude, codex, work_in_progress):
    hid = svc.create_handoff(work_in_progress, claude, actor="t").handoff_id
    path = Path(_delivered(svc, hid, codex))
    (path / "package.json").write_text('{"tampered": true}', encoding="utf-8")
    with pytest.raises(Exception, match="modified after delivery"):
        svc.receive(hid, "codex")


# --------------------------------------------------------------------------- #
# Scenario 10 / expiry
# --------------------------------------------------------------------------- #


def test_unacknowledged_handoff_expires(svc, claude, codex, work_in_progress, clock):
    hid = svc.create_handoff(work_in_progress, claude, actor="t", ttl=timedelta(hours=1)).handoff_id
    _delivered(svc, hid, codex)
    clock.now += timedelta(hours=2)
    s = svc.get_summary(hid)
    assert s.status == S.FAILED and s.status_reason == "expired"
    assert not svc.mailbox.exists("codex", hid)  # withdrawn

    # Developer can re-checkpoint and re-approve (possibly to another agent).
    s = svc.recheckpoint(hid, work_in_progress, actor="developer:test")
    assert s.status == S.PENDING_APPROVAL and s.checkpoint_revision == 2


# --------------------------------------------------------------------------- #
# Scenario 11: sensitive information
# --------------------------------------------------------------------------- #


def test_secrets_never_reach_package_or_mailbox(make_service, claude, codex, repo):
    env_secret = "envsecret-9f8e7d6c5b4a"
    svc = make_service(environ={"PAYMENT_API_TOKEN": env_secret})
    gh = "ghp_" + "Q" * 36
    (repo / ".env").write_text(f"OPENAI_API_KEY=sk-proj-{'k' * 40}\n", encoding="utf-8")
    (repo / "app" / "main.py").write_text(
        f'GITHUB_TOKEN = "{gh}"\nDB = "postgres://u:pw12345678@h/db"\n', encoding="utf-8"
    )
    data = CheckpointInput(
        objective="Integrate payments",
        summary=f"Used token {env_secret} to test the API",
        known_issues=[{"description": "auth fails", "error_excerpt": f"Authorization: Bearer {'z' * 30}"}],
        next_steps=["finish"],
    )
    hid = svc.create_handoff(data, claude, actor="t").handoff_id
    path = Path(_delivered(svc, hid, codex))

    leaked = [env_secret, gh, "k" * 40, "pw12345678", "z" * 30]
    everything = "".join(p.read_text(encoding="utf-8") for p in path.iterdir())
    everything += svc.get_package(hid).model_dump_json()
    for s in leaked:
        assert s not in everything
    SecretRedactor(environ={"PAYMENT_API_TOKEN": env_secret}).assert_no_secrets(everything)

    pkg = svc.get_package(hid)
    assert pkg.security.redaction_count >= 4
    assert ".env" in pkg.security.excluded_files
    env_change = next(c for c in pkg.workspace.changes if c.path == ".env")
    assert env_change.sensitive


# --------------------------------------------------------------------------- #
# Scenario 12: workspace changes after checkpoint
# --------------------------------------------------------------------------- #


def test_drift_detected_after_checkpoint(svc, claude, codex, work_in_progress, repo):
    hid = svc.create_handoff(work_in_progress, claude, actor="t").handoff_id
    _delivered(svc, hid, codex)

    (repo / "app" / "main.py").write_text("edited again\n", encoding="utf-8")
    (repo / "README.md").write_text("# changed\n", encoding="utf-8")
    git(repo, "add", "app/ratelimit.py")
    git(repo, "commit", "-q", "-m", "commit ratelimit")

    got = svc.receive(hid, "codex")
    d = got.drift
    assert not d.clean
    assert d.head_changed
    assert d.changed_since_checkpoint == ["app/main.py"]
    assert d.new_changes == ["README.md"]
    assert d.no_longer_changed == ["app/ratelimit.py"]
    assert "Drift detected" in got.briefing


# --------------------------------------------------------------------------- #
# Scenario 14: delivery fails and is retried
# --------------------------------------------------------------------------- #


def test_delivery_failure_then_retry(svc, claude, codex, work_in_progress):
    hid = svc.create_handoff(work_in_progress, claude, actor="t").handoff_id
    _approve(svc, hid, codex)

    mailbox_root = svc.config.home / "mailbox"
    mailbox_root.parent.mkdir(parents=True, exist_ok=True)
    mailbox_root.write_text("not a directory", encoding="utf-8")  # force an OS error
    with pytest.raises(DeliveryFailed):
        svc.dispatch(hid, actor="developer:test")
    assert svc.get_summary(hid).status == S.APPROVED  # still retryable
    assert any(e.kind == "delivery_error" for e in svc.events(hid))

    mailbox_root.unlink()
    svc.dispatch(hid, actor="developer:test")
    assert svc.get_summary(hid).status == S.DISPATCHED


def test_cancel_after_dispatch_withdraws_package(svc, claude, codex, work_in_progress):
    hid = svc.create_handoff(work_in_progress, claude, actor="t").handoff_id
    _delivered(svc, hid, codex)
    svc.cancel(hid, actor="developer:test", reason="changed my mind")
    assert svc.get_summary(hid).status == S.CANCELLED
    assert not svc.mailbox.exists("codex", hid)


def test_non_git_workspace(tmp_path, claude, clock):
    from agent_handoff.service import HandoffConfig, HandoffService

    d = tmp_path / "plain"
    d.mkdir()
    svc = HandoffService(HandoffConfig.for_project(d), environ={}, clock=clock)
    try:
        data = CheckpointInput(objective="x", next_steps=["y"], files_touched=["a.py"])
        pkg = svc.get_package(svc.create_handoff(data, claude, actor="t").handoff_id)
        assert not pkg.workspace.is_git_repo
        assert any(f.code == "NOT_A_GIT_REPO" for f in pkg.validation)
        assert pkg.workspace.changes[0].provenance == Provenance.REPORTED
    finally:
        svc.close()


def test_test_command_output_does_not_cause_drift(svc, claude, work_in_progress, repo):
    # A test run that writes a file (like a cache) must not make the fresh checkpoint look stale.
    cmd = 'python -c "open(\'.test-cache\', \'w\').write(\'x\')"'
    hid = svc.create_handoff(work_in_progress, claude, actor="t", test_command=cmd).handoff_id
    assert svc.verify(hid).clean
