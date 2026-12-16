"""Operations run in separate OS processes by the reliability tests.

Each worker opens its own HandoffService (its own SQLite connection pool), waits
until a shared start time so the processes really overlap, performs one
operation and reports the outcome as a plain string.
"""

from __future__ import annotations

import time

from agent_handoff.agents import resolve_agent
from agent_handoff.models import CheckpointInput
from agent_handoff.service import HandoffConfig, HandoffService


def with_env(database_url: str | None, fn, *args):
    """Run ``fn`` with the parent test's database (pool processes are
    started once per module, before each test picks its database)."""
    import os

    if database_url:
        os.environ["AGENT_HANDOFF_DATABASE_URL"] = database_url
    else:
        os.environ.pop("AGENT_HANDOFF_DATABASE_URL", None)
    return fn(*args)


def _svc(repo: str) -> HandoffService:
    return HandoffService(HandoffConfig.for_project(repo), environ={})


def _wait(start_at: float) -> None:
    delay = start_at - time.time()
    if delay > 0:
        time.sleep(delay)


def _outcome(fn) -> str:
    try:
        r = fn()
        return f"ok:{r}"
    except Exception as e:  # noqa: BLE001
        return f"err:{type(e).__name__}:{e}"


def ack(repo: str, hid: str, session: str, start_at: float) -> str:
    svc = _svc(repo)
    try:
        _wait(start_at)
        return _outcome(lambda: svc.acknowledge(hid, "codex", session).already_acknowledged)
    finally:
        svc.close()


def start(repo: str, hid: str, session: str, start_at: float) -> str:
    svc = _svc(repo)
    try:
        _wait(start_at)
        return _outcome(lambda: svc.start(hid, "codex", session).status)
    finally:
        svc.close()


def approve(repo: str, hid: str, agent: str, start_at: float) -> str:
    svc = _svc(repo)
    try:
        rev = svc.get_summary(hid).checkpoint_revision
        _wait(start_at)
        return _outcome(
            lambda: svc.approve(hid, actor="developer:test", destination=resolve_agent(agent), reviewed_revision=rev).status
        )
    finally:
        svc.close()


def dispatch(repo: str, hid: str, start_at: float) -> str:
    svc = _svc(repo)
    try:
        _wait(start_at)
        return _outcome(lambda: svc.dispatch(hid, actor="developer:test").name)
    finally:
        svc.close()


def create(repo: str, key: str | None, start_at: float) -> str:
    svc = _svc(repo)
    try:
        _wait(start_at)
        return _outcome(
            lambda: svc.create_handoff(
                CheckpointInput(objective="parallel checkpoint", next_steps=["continue"]),
                resolve_agent("claude-code", "s"),
                actor="agent:claude-code",
                idempotency_key=key,
            ).handoff_id
        )
    finally:
        svc.close()


def reject(repo: str, hid: str, start_at: float) -> str:
    svc = _svc(repo)
    try:
        _wait(start_at)
        return _outcome(lambda: svc.reject(hid, actor="developer:test", reason="parallel").status)
    finally:
        svc.close()


# --------------------------------------------------------------------------- #
# Hard crashes: the process dies with os._exit at a chosen point (no finally
# blocks, no Python-level rollback), like a kill -9 or a power cut.
# --------------------------------------------------------------------------- #


def crash_at(repo: str, point: str, hid: str | None = None) -> None:
    import os

    from agent_handoff import mailbox as mailbox_mod
    from agent_handoff import service as service_mod
    from agent_handoff import storage as storage_mod

    def die(*_a, **_k):
        os._exit(17)

    svc = _svc(repo)
    if point == "checkpoint":
        service_mod.HandoffService._build_package = die  # type: ignore[method-assign]
        svc.create_handoff(
            CheckpointInput(objective="interrupted checkpoint", next_steps=["n"]),
            resolve_agent("claude-code", "s"),
            actor="agent:claude-code",
            idempotency_key="crash-key",
        )
    elif point == "after_mailbox_write":
        real = storage_mod.Store.transition

        def transition(self, conn, handoff_id, expected, target, **kw):
            if str(target) == "DISPATCHED":
                os._exit(17)
            return real(self, conn, handoff_id, expected, target, **kw)

        storage_mod.Store.transition = transition  # type: ignore[method-assign]
        svc.dispatch(hid, actor="developer:test")
    elif point == "mid_mailbox_write":
        mailbox_mod.os.replace = die  # type: ignore[assignment]
        svc.dispatch(hid, actor="developer:test")
    elif point == "before_withdraw":
        mailbox_mod.Mailbox.withdraw = die  # type: ignore[method-assign]
        svc.fail(hid, actor="developer:test", reason="session died")
    elif point == "inside_ack_transaction":
        real_add = storage_mod.Store.add_event

        def add_event(self, conn, handoff_id, actor, kind, *a, **k):
            if kind == "acknowledged":
                os._exit(17)  # status UPDATE already executed, not committed
            return real_add(self, conn, handoff_id, actor, kind, *a, **k)

        storage_mod.Store.add_event = add_event  # type: ignore[method-assign]
        svc.acknowledge(hid, "codex", "doomed-session")
    os._exit(0)  # the crash point was never reached
