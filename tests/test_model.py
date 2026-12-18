"""Phase 4: randomized model-based testing and restart at every status.

Random sequences of developer, agent and system operations (including
invalid ones, wrong sessions, expiry, crashes simulated by restarts and
recovery) are run against the real service. After every step the safety
invariants of the spec are checked against the database, the audit log and
the mailbox on disk.
"""

from __future__ import annotations

import random
from datetime import timedelta

import pytest

from agent_handoff.agents import resolve_agent
from agent_handoff.mailbox import MailboxError
from agent_handoff.models import CheckpointInput
from agent_handoff.service import HandoffConfig, HandoffError, HandoffService
from agent_handoff.state import RELEASED, InvalidTransition
from agent_handoff.state import HandoffStatus as S
from agent_handoff.storage import ConcurrentModification, NotFound, ProjectBusy, sha256_text

EXPECTED = (HandoffError, InvalidTransition, ConcurrentModification, ProjectBusy, NotFound, MailboxError)
LOCK_HOLDING = {S.APPROVED, S.DISPATCHED, S.ACKNOWLEDGED, S.IN_PROGRESS}
AGENTS = ["codex", "claude-code"]
SESSIONS = ["s1", "s2", "s3"]


def check_invariants(svc: HandoffService) -> None:
    rows = svc.list_handoffs()
    lock = svc.project_status()
    holders = [h for h in rows if h.status in LOCK_HOLDING]

    # One agent per project: at most one handoff holds the lock, and it is
    # exactly the one the lock table names.
    assert len(holders) <= 1, [(h.handoff_id[:6], h.status) for h in holders]
    if holders:
        assert lock["locked"] and lock["handoff_id"] == holders[0].handoff_id
    else:
        assert not lock["locked"], lock

    for h in rows:
        events = svc.events(h.handoff_id)
        changes = [e for e in events if e.to_status]
        # The status always equals the last recorded transition.
        assert changes and changes[-1].to_status == h.status, (h.status, [e.kind for e in events])
        # Every transition was allowed and the audit trail is continuous.
        for prev, cur in zip(changes, changes[1:]):
            assert cur.from_status == prev.to_status, (prev.kind, cur.kind)

        # Nothing reaches an agent without the developer: each release to an
        # agent is preceded by an approval in the same cycle.
        cycle: list = []
        for e in changes:
            if e.kind == "reopened":
                cycle = []
            cycle.append(e)
            if e.to_status == S.DISPATCHED:
                assert any(x.kind == "approved" for x in cycle), [x.kind for x in cycle]
                assert all(not x.actor.startswith("agent:") for x in cycle if x.kind == "approved")

        # At most one acknowledging session per cycle; start/complete only by it.
        acks = [e for e in cycle if e.kind == "acknowledged"]
        assert len(acks) <= 1
        if h.status in (S.IN_PROGRESS, S.COMPLETED):
            assert h.claimed_by and h.acknowledged_by
            assert h.claimed_by["session_id"] == h.acknowledged_by["session_id"]

        # What is in the mailbox for a released handoff is exactly what the
        # developer approved.
        if h.status in RELEASED - {S.COMPLETED}:
            agent = h.destination_agent.agent
            pkg = svc.mailbox.read(agent, h.handoff_id, "package.json")
            detail = svc.get_detail(h.handoff_id)
            approved = [a for a in detail.approvals if a["decision"] == "approved"]
            assert approved and sha256_text(pkg) == approved[-1]["package_sha256"]


def run_model(repo, seed: int, steps: int) -> None:
    rnd = random.Random(seed)
    svc = HandoffService(HandoffConfig.for_project(repo), environ={})
    ids: list[str] = []
    claude = resolve_agent("claude-code", "src")
    (repo / "app" / "main.py").write_text(f"# seed {seed}\n", encoding="utf-8")

    def pick():
        return rnd.choice(ids) if ids else "missing"

    ops = {
        "create": lambda: ids.append(
            svc.create_handoff(
                CheckpointInput(objective=f"task {len(ids)}", next_steps=["go"], files_touched=["app/main.py"]),
                claude,
                actor="agent:claude-code",
            ).handoff_id
        ),
        "approve": lambda: svc.approve(
            (h := pick()), actor="developer:t", destination=resolve_agent(rnd.choice(AGENTS)),
            reviewed_revision=svc.get_summary(h).checkpoint_revision if rnd.random() < 0.9 else 99,
        ),
        "dispatch": lambda: svc.dispatch(pick(), actor="developer:t"),
        "reject": lambda: svc.reject(pick(), actor="developer:t"),
        "cancel": lambda: svc.cancel(pick(), actor="developer:t"),
        "ack": lambda: svc.acknowledge(pick(), rnd.choice(AGENTS), rnd.choice(SESSIONS)),
        "start": lambda: svc.start(pick(), rnd.choice(AGENTS), rnd.choice(SESSIONS)),
        "complete": lambda: svc.complete(pick(), rnd.choice(AGENTS), rnd.choice(SESSIONS), "done"),
        "fail": lambda: svc.fail(pick(), actor="developer:t", reason="random"),
        "reopen": lambda: svc.reopen(pick(), actor="developer:t"),
        "recheckpoint": lambda: svc.recheckpoint(
            pick(), CheckpointInput(objective="again", next_steps=["go"]), actor="agent:claude-code"
        ),
        "edit_workspace": lambda: (repo / "app" / "main.py").write_text(f"# {rnd.random()}\n", encoding="utf-8"),
        "time_passes": lambda: setattr(svc.config, "ack_timeout", timedelta(seconds=-1)),
        "time_normal": lambda: setattr(svc.config, "ack_timeout", timedelta(hours=24)),
        "expire": lambda: svc.expire_stale(),
        "recover": lambda: svc.recover(),
        "restart": None,  # handled below
    }
    weights = {k: 3 for k in ops} | {"create": 2, "restart": 1, "time_passes": 1, "edit_workspace": 1}
    names = list(ops)

    def guided():
        """A valid next step for a random handoff (mostly with the right
        agent/session), so runs reach the deep states, not just refusals."""
        live = [svc.get_summary(h) for h in ids]
        live = [h for h in live if h.status not in (S.COMPLETED, S.REJECTED, S.CANCELLED)]
        if not live:
            return ops["create"]()
        h = rnd.choice(live)
        hid, st = h.handoff_id, h.status
        dest = h.destination_agent.agent if h.destination_agent else rnd.choice(AGENTS)
        owner = (h.acknowledged_by or {}).get("session_id") or rnd.choice(SESSIONS)
        sess = owner if rnd.random() < 0.8 else rnd.choice(SESSIONS)
        if st == S.PENDING_APPROVAL:
            if rnd.random() < 0.8:
                return svc.approve(hid, actor="developer:t", destination=resolve_agent(rnd.choice(AGENTS)),
                                   reviewed_revision=h.checkpoint_revision)
            return rnd.choice([ops["recheckpoint"], lambda: svc.reject(hid, actor="developer:t")])()
        if st == S.APPROVED:
            return svc.dispatch(hid, actor="developer:t")
        if st == S.DISPATCHED:
            return svc.acknowledge(hid, dest, rnd.choice(SESSIONS))
        if st == S.ACKNOWLEDGED:
            return svc.start(hid, dest, sess)
        if st == S.IN_PROGRESS:
            if rnd.random() < 0.15:
                return svc.fail(hid, actor="developer:t", reason="session died")
            return svc.complete(hid, dest, sess, "done")
        if st == S.FAILED:
            return svc.reopen(hid, actor="developer:t")
        return None

    try:
        for _ in range(steps):
            name = "guided" if rnd.random() < 0.65 else rnd.choices(names, [weights[n] for n in names])[0]
            if name == "guided":
                try:
                    guided()
                except EXPECTED:
                    pass
            elif name == "restart":
                svc.close()
                svc = HandoffService(HandoffConfig.for_project(repo), environ={})
            else:
                try:
                    ops[name]()
                except EXPECTED:
                    pass  # refused operations are part of the model
            check_invariants(svc)
        svc.recover()
        check_invariants(svc)
        # After recovery the mailbox only holds packages an agent may act on.
        for agent_dir in (svc.mailbox.root.iterdir() if svc.mailbox.root.exists() else []):
            for entry in agent_dir.iterdir():
                s = svc.get_summary(entry.name)
                assert s.status in RELEASED | {S.APPROVED} and s.destination_agent.agent == agent_dir.name
    finally:
        svc.close()


@pytest.mark.parametrize("seed", range(12))
def test_random_operation_sequences_keep_invariants(repo, seed):
    run_model(repo, seed, steps=70)


# --------------------------------------------------------------------------- #
# Restart at every status
# --------------------------------------------------------------------------- #

PATHS = {
    S.PENDING_APPROVAL: [],
    S.APPROVED: ["approve"],
    S.DISPATCHED: ["approve", "dispatch"],
    S.ACKNOWLEDGED: ["approve", "dispatch", "ack"],
    S.IN_PROGRESS: ["approve", "dispatch", "ack", "start"],
    S.COMPLETED: ["approve", "dispatch", "ack", "start", "complete"],
    S.REJECTED: ["reject"],
    S.CANCELLED: ["cancel"],
    S.FAILED: ["approve", "dispatch", "fail"],
}


def _do(svc, hid, step):
    {
        "approve": lambda: svc.approve(hid, actor="developer:t", destination=resolve_agent("codex"), reviewed_revision=1),
        "dispatch": lambda: svc.dispatch(hid, actor="developer:t"),
        "ack": lambda: svc.acknowledge(hid, "codex", "cx"),
        "start": lambda: svc.start(hid, "codex", "cx"),
        "complete": lambda: svc.complete(hid, "codex", "cx", "done"),
        "reject": lambda: svc.reject(hid, actor="developer:t"),
        "cancel": lambda: svc.cancel(hid, actor="developer:t"),
        "fail": lambda: svc.fail(hid, actor="developer:t", reason="x"),
    }[step]()


@pytest.mark.parametrize("status", list(PATHS), ids=lambda s: s.value)
def test_restart_at_every_status(repo, work_in_progress, claude, status):
    a = HandoffService(HandoffConfig.for_project(repo), environ={})
    hid = a.create_handoff(work_in_progress, claude, actor="agent:claude-code").handoff_id
    for step in PATHS[status]:
        _do(a, hid, step)
    before = (a.get_summary(hid), [e.kind for e in a.events(hid)], a.get_package(hid).model_dump_json(), a.project_status())
    a.close()

    b = HandoffService(HandoffConfig.for_project(repo), environ={})  # "after the restart"
    try:
        after = (b.get_summary(hid), [e.kind for e in b.events(hid)], b.get_package(hid).model_dump_json(), b.project_status())
        assert after == before
        assert b.recover().repaired == 0  # a clean shutdown leaves nothing to repair
        # The workflow continues from exactly where it was.
        remaining = PATHS[S.COMPLETED][len(PATHS[status]):] if status in PATHS[S.COMPLETED] or status == S.PENDING_APPROVAL else []
        for step in remaining:
            _do(b, hid, step)
        if remaining:
            assert b.get_summary(hid).status == S.COMPLETED
        if status == S.FAILED:
            b.reopen(hid, actor="developer:t")
            for step in PATHS[S.COMPLETED]:
                _do(b, hid, step)
            assert b.get_summary(hid).status == S.COMPLETED
        check_invariants(b)
    finally:
        b.close()
