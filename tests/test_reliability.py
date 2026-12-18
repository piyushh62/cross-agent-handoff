"""Phase 4: reliability under real concurrency, crashes and restarts."""

from __future__ import annotations

import multiprocessing as mp
import os
import time
from datetime import UTC, datetime, timedelta
from concurrent.futures import ProcessPoolExecutor

from tests import _workers
import pytest

from agent_handoff.agents import resolve_agent
from agent_handoff.service import HandoffConfig, HandoffService
from agent_handoff.state import HandoffStatus as S

N = 6  # parallel processes per race


@pytest.fixture(scope="module")
def pool():
    with ProcessPoolExecutor(max_workers=N, mp_context=mp.get_context("spawn")) as ex:
        # Warm up so process start-up time doesn't decide the race.
        list(ex.map(time.sleep, [0] * N))
        yield ex


def race(pool, fn, *argsets):
    start_at = time.time() + 1.0
    url = os.environ.get("AGENT_HANDOFF_DATABASE_URL")
    futures = [pool.submit(_workers.with_env, url, fn, *a, start_at) for a in argsets]
    return [f.result(timeout=120) for f in futures]


def fresh(repo) -> HandoffService:
    return HandoffService(HandoffConfig.for_project(repo), environ={})


def _pending(repo, work_in_progress, claude):
    svc = fresh(repo)
    try:
        return svc.create_handoff(work_in_progress, claude, actor="agent:claude-code").handoff_id
    finally:
        svc.close()


def _dispatched(repo, work_in_progress, claude):
    hid = _pending(repo, work_in_progress, claude)
    svc = fresh(repo)
    try:
        svc.approve(hid, actor="d", destination=resolve_agent("codex"), reviewed_revision=1)
        svc.dispatch(hid, actor="d")
    finally:
        svc.close()
    return hid


# --------------------------------------------------------------------------- #
# Real multi-process races
# --------------------------------------------------------------------------- #


def test_parallel_acks_exactly_one_session_wins(pool, repo, work_in_progress, claude):
    hid = _dispatched(repo, work_in_progress, claude)
    results = race(pool, _workers.ack, *[(str(repo), hid, f"session-{i}") for i in range(N)])
    wins = [r for r in results if r == "ok:False"]
    assert len(wins) == 1, results
    assert all(r.startswith("err:DuplicateAcknowledgment") or r.startswith("err:ConcurrentModification") for r in results if r != "ok:False"), results
    svc = fresh(repo)
    try:
        assert svc.get_summary(hid).status == S.ACKNOWLEDGED
        acks = [e for e in svc.events(hid) if e.kind == "acknowledged"]
        assert len(acks) == 1
    finally:
        svc.close()


def test_parallel_starts_from_same_session_run_once(pool, repo, work_in_progress, claude):
    hid = _dispatched(repo, work_in_progress, claude)
    svc = fresh(repo)
    try:
        svc.acknowledge(hid, "codex", "owner")
    finally:
        svc.close()
    results = race(pool, _workers.start, *[(str(repo), hid, "owner") for _ in range(N)])
    assert all(r == "ok:IN_PROGRESS" for r in results), results
    svc = fresh(repo)
    try:
        assert len([e for e in svc.events(hid) if e.kind == "started"]) == 1
    finally:
        svc.close()


def test_parallel_approvals_for_one_project_take_one_lock(pool, repo, work_in_progress, claude):
    ids = [_pending(repo, work_in_progress, claude) for _ in range(N)]
    results = race(pool, _workers.approve, *[(str(repo), hid, "codex") for hid in ids])
    assert results.count("ok:APPROVED") == 1, results
    assert all(r.startswith("err:ProjectBusy") for r in results if r != "ok:APPROVED"), results
    svc = fresh(repo)
    try:
        statuses = [svc.get_summary(h).status for h in ids]
        assert statuses.count(S.APPROVED) == 1 and statuses.count(S.PENDING_APPROVAL) == N - 1
        assert svc.project_status()["handoff_id"] == ids[statuses.index(S.APPROVED)]
    finally:
        svc.close()


def test_parallel_dispatch_delivers_once(pool, repo, work_in_progress, claude):
    hid = _pending(repo, work_in_progress, claude)
    svc = fresh(repo)
    try:
        svc.approve(hid, actor="d", destination=resolve_agent("codex"), reviewed_revision=1)
    finally:
        svc.close()
    results = race(pool, _workers.dispatch, *[(str(repo), hid) for _ in range(N)])
    # Callers that overlap the winner get its result; one that arrives after the
    # status moved gets the same refusal as a sequential re-dispatch.
    late = "err:NotApproved:handoff is DISPATCHED"
    assert any(r == f"ok:{hid}" for r in results), results
    assert all(r == f"ok:{hid}" or r.startswith(late) for r in results), results
    svc = fresh(repo)
    try:
        s = svc.get_summary(hid)
        assert s.status == S.DISPATCHED and s.delivery_attempts == 1
        assert len([e for e in svc.events(hid) if e.kind == "dispatched"]) == 1
        assert svc.receive(hid, "codex").package.handoff_id == hid
    finally:
        svc.close()


def test_parallel_create_with_same_idempotency_key(pool, repo, work_in_progress):
    results = race(pool, _workers.create, *[(str(repo), "same-key") for _ in range(N)])
    ids = {r for r in results}
    assert len(ids) == 1 and next(iter(ids)).startswith("ok:"), results
    svc = fresh(repo)
    try:
        assert len(svc.list_handoffs()) == 1
    finally:
        svc.close()


def test_parallel_approve_and_reject_one_decision(pool, repo, work_in_progress, claude):
    hid = _pending(repo, work_in_progress, claude)
    args = [(str(repo), hid, "codex")] * (N // 2)
    start_at = time.time() + 1.0
    url = os.environ.get("AGENT_HANDOFF_DATABASE_URL")
    futs = [pool.submit(_workers.with_env, url, _workers.approve, *a, start_at) for a in args]
    futs += [pool.submit(_workers.with_env, url, _workers.reject, str(repo), hid, start_at) for _ in range(N // 2)]
    results = [f.result(timeout=120) for f in futs]
    winners = [r for r in results if r.startswith("ok:")]
    assert len(winners) == 1, results
    svc = fresh(repo)
    try:
        s = svc.get_summary(hid)
        assert s.status in (S.APPROVED, S.REJECTED)
        decisions = [e for e in svc.events(hid) if e.kind in ("approved", "rejected")]
        assert len(decisions) == 1
        if s.status == S.REJECTED:
            assert svc.project_status()["locked"] is False
    finally:
        svc.close()


# --------------------------------------------------------------------------- #
# Hard crashes at every dangerous point, then restart + recover()
# --------------------------------------------------------------------------- #


def crash(repo, point, hid=None):
    p = mp.get_context("spawn").Process(target=_workers.crash_at, args=(str(repo), point, hid))
    p.start()
    p.join(120)
    assert p.exitcode == 17, f"crash point {point!r} not reached (exit {p.exitcode})"


def _approved(repo, work_in_progress, claude):
    hid = _pending(repo, work_in_progress, claude)
    svc = fresh(repo)
    try:
        svc.approve(hid, actor="d", destination=resolve_agent("codex"), reviewed_revision=1)
    finally:
        svc.close()
    return hid


def test_crash_while_checkpointing(repo, work_in_progress):
    crash(repo, "checkpoint")
    svc = fresh(repo)
    try:
        [stuck] = svc.list_handoffs()
        assert stuck.status == S.DRAFT
        # Shortly after, another process may still be building it: left alone.
        assert svc.recover().interrupted_checkpoints == []
        svc.config.draft_timeout = timedelta(0)
        rep = svc.recover()
        assert rep.interrupted_checkpoints == [stuck.handoff_id]
        assert svc.get_summary(stuck.handoff_id).status == S.FAILED
        # Retrying with the same idempotency key starts over instead of
        # returning the dead attempt.
        again = svc.create_handoff(
            work_in_progress, resolve_agent("claude-code", "s"), actor="agent:claude-code", idempotency_key="crash-key"
        )
        assert again.handoff_id != stuck.handoff_id and again.status == S.PENDING_APPROVAL
        assert svc.create_handoff(
            work_in_progress, resolve_agent("claude-code", "s"), actor="agent:claude-code", idempotency_key="crash-key"
        ).handoff_id == again.handoff_id
    finally:
        svc.close()


def test_idempotent_retry_of_stuck_draft_without_recover(repo, work_in_progress):
    crash(repo, "checkpoint")
    svc = fresh(repo)
    try:
        svc.config.draft_timeout = timedelta(0)
        s = svc.create_handoff(
            work_in_progress, resolve_agent("claude-code", "s"), actor="agent:claude-code", idempotency_key="crash-key"
        )
        assert s.status == S.PENDING_APPROVAL
        assert sorted(h.status for h in svc.list_handoffs()) == sorted([S.FAILED, S.PENDING_APPROVAL])
    finally:
        svc.close()


def test_crash_between_mailbox_write_and_status_update(repo, work_in_progress, claude):
    hid = _approved(repo, work_in_progress, claude)
    crash(repo, "after_mailbox_write", hid)
    svc = fresh(repo)
    try:
        assert svc.get_summary(hid).status == S.APPROVED
        assert svc.mailbox.exists("codex", hid)
        with pytest.raises(Exception, match="APPROVED"):
            svc.receive(hid, "codex")  # the agent cannot act on it yet
        rep = svc.recover()
        assert rep.finished_deliveries == [hid]
        assert svc.get_summary(hid).status == S.DISPATCHED
        assert svc.receive(hid, "codex").package.handoff_id == hid
        assert svc.recover().repaired == 0  # idempotent
    finally:
        svc.close()


def test_crash_mid_mailbox_write(repo, work_in_progress, claude):
    hid = _approved(repo, work_in_progress, claude)
    crash(repo, "mid_mailbox_write", hid)
    svc = fresh(repo)
    try:
        assert not svc.mailbox.exists("codex", hid)  # never half-visible
        temps = [p for p in (svc.mailbox.root / "codex").iterdir() if p.name.startswith(".")]
        assert len(temps) == 1
        rep = svc.recover()
        assert rep.needs_dispatch == [hid] and rep.removed_temp_dirs == []  # too fresh to touch
        old = time.time() - 3600
        os.utime(temps[0], (old, old))
        assert len(svc.recover().removed_temp_dirs) == 1
        svc.dispatch(hid, actor="developer:test")  # the developer's retry works
        assert svc.receive(hid, "codex").package.handoff_id == hid
    finally:
        svc.close()


def test_crash_before_mailbox_withdraw(repo, work_in_progress, claude):
    hid = _dispatched(repo, work_in_progress, claude)
    crash(repo, "before_withdraw", hid)
    svc = fresh(repo)
    try:
        assert svc.get_summary(hid).status == S.FAILED
        assert svc.project_status()["locked"] is False  # lock released atomically
        assert svc.mailbox.exists("codex", hid)
        with pytest.raises(Exception, match="FAILED"):
            svc.receive(hid, "codex")  # stale package is refused...
        assert svc.recover().removed_mailbox_entries == [f"codex/{hid}"]  # ...and cleaned up
        assert not svc.mailbox.exists("codex", hid)
    finally:
        svc.close()


def test_crash_inside_ack_transaction_rolls_back(repo, work_in_progress, claude):
    hid = _dispatched(repo, work_in_progress, claude)
    crash(repo, "inside_ack_transaction", hid)
    svc = fresh(repo)
    try:
        s = svc.get_summary(hid)
        assert s.status == S.DISPATCHED and s.acknowledged_by is None
        assert svc.acknowledge(hid, "codex", "new-session").already_acknowledged is False
    finally:
        svc.close()


def test_recover_keeps_live_mailbox_entries(svc, work_in_progress, claude):
    hid = svc.create_handoff(work_in_progress, claude, actor="a").handoff_id
    svc.approve(hid, actor="d", destination=resolve_agent("codex"), reviewed_revision=1)
    svc.dispatch(hid, actor="d")
    rep = svc.recover()
    assert rep.removed_mailbox_entries == [] and svc.mailbox.exists("codex", hid)
    # Reassigned to another agent: the old agent's copy goes away.
    svc.fail(hid, actor="d", reason="x")
    svc.reopen(hid, actor="d")
    svc.mailbox.deliver("codex", hid, {"package.json": "{}"})  # leftover from a crash
    svc.approve(hid, actor="d", destination=resolve_agent("claude-code"), reviewed_revision=1)
    svc.dispatch(hid, actor="d")
    assert svc.recover().removed_mailbox_entries == [f"codex/{hid}"]
    assert svc.mailbox.exists("claude-code", hid)


def test_recover_reports_idle_in_progress(svc, work_in_progress, claude, clock):
    hid = svc.create_handoff(work_in_progress, claude, actor="a").handoff_id
    svc.approve(hid, actor="d", destination=resolve_agent("codex"), reviewed_revision=1)
    svc.dispatch(hid, actor="d")
    svc.acknowledge(hid, "codex", "s")
    svc.start(hid, "codex", "s")
    assert svc.recover().possibly_abandoned == []
    svc.config.idle_warning = timedelta(0)
    time.sleep(0.01)
    clock.now = datetime.now(UTC) + timedelta(seconds=1)
    rep = svc.recover()
    assert rep.possibly_abandoned == [hid]
    assert svc.get_summary(hid).status == S.IN_PROGRESS  # reported, never failed automatically


# --------------------------------------------------------------------------- #
# Workspace conflicts after the checkpoint, one kind at a time
# --------------------------------------------------------------------------- #

from tests.conftest import git  # noqa: E402


def _mutate(repo, kind):
    if kind == "edited_again":
        (repo / "app" / "main.py").write_text("def handler():\n    return 2\n", encoding="utf-8")
    elif kind == "new_file_deleted":
        (repo / "app" / "ratelimit.py").unlink()
    elif kind == "tracked_file_deleted":
        (repo / "app" / "main.py").unlink()
    elif kind == "reverted":
        git(repo, "checkout", "--", "app/main.py")
    elif kind == "committed":
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "someone committed the work")
    elif kind == "stashed":
        git(repo, "stash", "-q", "--include-untracked")
    elif kind == "branch_switched":
        git(repo, "checkout", "-q", "-b", "other-work")
    elif kind == "unrelated_edit":
        (repo / "README.md").write_text("# also changed\n", encoding="utf-8")
    elif kind == "sensitive_file_added":
        (repo / ".env").write_text("API_KEY=sk-live-" + "z" * 32 + "\n", encoding="utf-8")


EXPECT = {
    "edited_again": dict(changed_since_checkpoint=["app/main.py"]),
    "new_file_deleted": dict(no_longer_changed=["app/ratelimit.py"]),
    "tracked_file_deleted": dict(changed_since_checkpoint=["app/main.py"]),
    "reverted": dict(no_longer_changed=["app/main.py"]),
    "committed": dict(head_changed=True, no_longer_changed=["app/main.py", "app/ratelimit.py"]),
    "stashed": dict(no_longer_changed=["app/main.py", "app/ratelimit.py"]),
    "branch_switched": dict(branch_changed=True),
    "unrelated_edit": dict(new_changes=["README.md"]),
    "sensitive_file_added": dict(new_changes=[".env"]),
}


@pytest.mark.parametrize("kind", list(EXPECT))
def test_workspace_conflict_is_reported_to_the_receiving_agent(svc, claude, work_in_progress, repo, kind):
    hid = svc.create_handoff(work_in_progress, claude, actor="a").handoff_id
    svc.approve(hid, actor="d", destination=resolve_agent("codex"), reviewed_revision=1)
    svc.dispatch(hid, actor="d")
    _mutate(repo, kind)

    got = svc.receive(hid, "codex")
    d = got.drift
    assert not d.clean
    for field_name, value in EXPECT[kind].items():
        assert getattr(d, field_name) == value, (field_name, getattr(d, field_name))
    assert "Drift detected" in got.briefing
    # Receiving is read-only: the repository is exactly as the user left it.
    if kind == "sensitive_file_added":
        assert "sk-live-" not in got.briefing  # names only, never contents
        assert (repo / ".env").exists()


def test_no_drift_when_nothing_changed(svc, claude, work_in_progress):
    hid = svc.create_handoff(work_in_progress, claude, actor="a").handoff_id
    svc.approve(hid, actor="d", destination=resolve_agent("codex"), reviewed_revision=1)
    svc.dispatch(hid, actor="d")
    assert svc.receive(hid, "codex").drift.clean


# --------------------------------------------------------------------------- #
# `handoff doctor`
# --------------------------------------------------------------------------- #

from agent_handoff import cli  # noqa: E402


def test_doctor_repairs_and_reports(repo, work_in_progress, claude, capsys):
    hid = _approved(repo, work_in_progress, claude)
    crash(repo, "after_mailbox_write", hid)
    assert cli.main(["--project", str(repo), "doctor"]) == 0
    out = capsys.readouterr().out
    assert "1 interrupted deliveries completed" in out and hid[:12] in out
    assert cli.main(["--project", str(repo), "doctor"]) == 0
    assert "nothing to repair" in capsys.readouterr().out


def test_doctor_reports_undelivered_approval(repo, work_in_progress, claude, capsys):
    hid = _approved(repo, work_in_progress, claude)
    assert cli.main(["--project", str(repo), "doctor"]) == 0
    out = capsys.readouterr().out
    assert f"handoff dispatch {hid[:12]}" in out
