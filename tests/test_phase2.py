"""Phase 2: adapters, MCP tools, project lock, ack timeout, reopen/retry, launch."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import subprocess
from datetime import timedelta

import pytest
from sqlalchemy import text

from agent_handoff import adapters as adapters_mod
from agent_handoff import cli
from agent_handoff.adapters import (
    Capability,
    ClaudeCodeAdapter,
    CodexAdapter,
    MailboxOnlyAdapter,
    get_adapter,
    register_adapter,
    unregister_adapter,
)
from agent_handoff.agents import detect_current_agent, resolve_agent
from agent_handoff.mcp_server import HandoffTools, build_server
from agent_handoff.service import DuplicateAcknowledgment, HandoffConfig, HandoffError, InvalidState
from agent_handoff.state import HandoffStatus as S
from agent_handoff.storage import ProjectBusy, Store


def _approve(svc, hid, agent="codex", **kw):
    rev = svc.get_summary(hid).checkpoint_revision
    svc.approve(hid, actor="developer:test", destination=resolve_agent(agent), reviewed_revision=rev, **kw)
    return svc.dispatch(hid, actor="developer:test")


# --------------------------------------------------------------------------- #
# Adapters
# --------------------------------------------------------------------------- #


def test_registry_has_builtin_adapters():
    assert isinstance(get_adapter("claude-code"), ClaudeCodeAdapter)
    assert isinstance(get_adapter("Codex"), CodexAdapter)
    assert get_adapter("nope") is None


def test_detect_when_not_installed(monkeypatch):
    monkeypatch.setattr(adapters_mod.shutil, "which", lambda _: None)
    st = CodexAdapter().detect()
    assert not st.installed and st.version is None
    assert set(st.capabilities) == {Capability.MAILBOX, Capability.MCP, Capability.EDIT_GUARD, Capability.ERROR_EVENTS}
    assert any("not found on PATH" in n for n in st.notes)


def test_detect_when_installed(monkeypatch):
    monkeypatch.setattr(adapters_mod.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(
        adapters_mod.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, "codex-cli 9.9.9\n", "")
    )
    st = CodexAdapter().detect()
    assert st.installed and st.version == "codex-cli 9.9.9"
    assert Capability.HEADLESS_LAUNCH in st.capabilities

    claude = ClaudeCodeAdapter().detect()
    assert {Capability.EDIT_GUARD, Capability.SESSION_DETECTION} <= set(claude.capabilities)


def test_headless_commands_use_documented_entry_points(monkeypatch):
    monkeypatch.setattr(adapters_mod.shutil, "which", lambda _: None)
    c = ClaudeCodeAdapter().headless_command("abc123")
    assert c[:2] == ["claude", "-p"] and "abc123" in c[2]
    x = CodexAdapter().headless_command("abc123")
    assert x[:2] == ["codex", "exec"] and "abc123" in x[2]
    assert "Do not redo completed work" in x[2]


def test_setup_instructions():
    argv = ["handoff", "--project", "/p", "mcp", "--agent", "codex"]
    cx = CodexAdapter().setup(argv)
    assert cx.mcp_command[:5] == ["codex", "mcp", "add", "agent-handoff", "--"]
    assert "[mcp_servers.agent-handoff]" in cx.mcp_config_snippet
    assert "PreToolUse" in cx.guard_snippet and "apply_patch" in cx.guard_snippet
    assert "guard --agent codex" in cx.guard_snippet

    cl = ClaudeCodeAdapter().setup(["handoff", "--project", "/p", "mcp", "--agent", "claude-code"])
    assert cl.mcp_command[:6] == ["claude", "mcp", "add", "--scope", "project", "agent-handoff"]
    assert "PreToolUse" in cl.guard_snippet and "guard --agent claude-code" in cl.guard_snippet


def test_detect_current_agent():
    assert detect_current_agent({"CLAUDECODE": "1", "CLAUDE_CODE_SESSION_ID": "s1"}).session_id == "s1"
    assert detect_current_agent({}) is None


def test_future_agent_via_mailbox_adapter(svc, claude, work_in_progress):
    register_adapter(MailboxOnlyAdapter("future-agent", "example"))
    try:
        hid = svc.create_handoff(work_in_progress, claude, actor="t").handoff_id
        _approve(svc, hid, "future-agent")
        assert svc.receive(hid, "future-agent").package.destination_agent.agent == "future-agent"
        with pytest.raises(HandoffError, match="no headless mode"):
            svc.launch_command(hid)
    finally:
        unregister_adapter("future-agent")


# --------------------------------------------------------------------------- #
# Scenario 13: two agents, one project
# --------------------------------------------------------------------------- #


def test_project_lock_prevents_two_agents(svc, claude, work_in_progress):
    a = svc.create_handoff(work_in_progress, claude, actor="t").handoff_id
    b = svc.create_handoff(work_in_progress, claude, actor="t").handoff_id
    _approve(svc, a, "codex")

    with pytest.raises(ProjectBusy, match="codex"):
        svc.approve(b, actor="d", destination=resolve_agent("claude-code"), reviewed_revision=1)
    assert svc.get_summary(b).status == S.PENDING_APPROVAL  # rolled back cleanly

    st = svc.project_status()
    assert st["locked"] and st["handoff_id"] == a and st["agent"] == "codex"
    assert svc.edit_allowed("claude-code")[0] is False
    assert svc.edit_allowed("codex")[0] is True

    svc.acknowledge(a, "codex", "cx")
    svc.start(a, "codex", "cx")
    svc.complete(a, "codex", "cx", "done")
    assert not svc.project_status()["locked"]
    _approve(svc, b, "claude-code")  # now allowed


@pytest.mark.parametrize("ending", ["cancel", "fail"])
def test_lock_released_when_handoff_ends(svc, claude, work_in_progress, ending):
    a = svc.create_handoff(work_in_progress, claude, actor="t").handoff_id
    _approve(svc, a)
    if ending == "cancel":
        svc.cancel(a, actor="d")
    else:
        svc.fail(a, actor="d", reason="session died")
        assert not svc.mailbox.exists("codex", a)
    assert not svc.project_status()["locked"]


def test_stale_lock_is_reclaimed(svc, claude, work_in_progress):
    a = svc.create_handoff(work_in_progress, claude, actor="t").handoff_id
    b = svc.create_handoff(work_in_progress, claude, actor="t").handoff_id
    _approve(svc, a)
    # Simulate a crash that finished `a` without releasing its lock.
    with svc.store.engine.begin() as c:
        c.execute(text("UPDATE handoffs SET status='COMPLETED' WHERE id=:id"), {"id": a})
    _approve(svc, b, "claude-code")
    assert svc.project_status()["handoff_id"] == b


# --------------------------------------------------------------------------- #
# Scenario 10: destination never acknowledges -> retry or another agent
# --------------------------------------------------------------------------- #


def test_ack_timeout_then_reassign(svc, claude, work_in_progress, clock):
    hid = svc.create_handoff(work_in_progress, claude, actor="t").handoff_id
    _approve(svc, hid, "codex")
    clock.now += svc.config.ack_timeout + timedelta(minutes=1)

    s = svc.get_summary(hid)
    assert s.status == S.FAILED and s.status_reason == "not acknowledged in time"
    assert not svc.mailbox.exists("codex", hid)
    assert not svc.project_status()["locked"]

    s = svc.reopen(hid, actor="developer:test")
    assert s.status == S.PENDING_APPROVAL and s.destination_agent is None
    _approve(svc, hid, "claude-code")  # developer picks a different agent
    got = svc.receive(hid, "claude-code")
    assert got.package.destination_agent.agent == "claude-code"
    kinds = [e.kind for e in svc.events(hid)]
    assert kinds.count("approved") == 2 and "reopened" in kinds


def test_reopen_only_from_failed(svc, claude, work_in_progress):
    hid = svc.create_handoff(work_in_progress, claude, actor="t").handoff_id
    with pytest.raises(InvalidState):
        svc.reopen(hid, actor="d")


def test_stale_ack_after_reopen_rejected(svc, claude, work_in_progress):
    hid = svc.create_handoff(work_in_progress, claude, actor="t").handoff_id
    _approve(svc, hid, "codex")
    svc.acknowledge(hid, "codex", "old")
    svc.fail(hid, actor="d", reason="codex session crashed")
    svc.reopen(hid, actor="d")
    _approve(svc, hid, "codex")
    # The new delivery is a fresh acknowledgment; the old session doesn't own it.
    svc.acknowledge(hid, "codex", "new")
    with pytest.raises(DuplicateAcknowledgment):
        svc.acknowledge(hid, "codex", "old")


# --------------------------------------------------------------------------- #
# Launch (opt-in headless start)
# --------------------------------------------------------------------------- #


def test_launch_command_and_execution(svc, claude, work_in_progress, monkeypatch):
    hid = svc.create_handoff(work_in_progress, claude, actor="t").handoff_id
    with pytest.raises(InvalidState):
        svc.launch_command(hid)  # not dispatched yet
    _approve(svc, hid, "codex")

    cmd = svc.launch_command(hid, ["--sandbox", "workspace-write"])
    assert cmd[1] == "exec" and cmd[-2:] == ["--sandbox", "workspace-write"]

    monkeypatch.setattr(adapters_mod.shutil, "which", lambda _: None)
    with pytest.raises(HandoffError, match="not installed"):
        svc.launch(hid, actor="d")

    monkeypatch.setattr(adapters_mod.shutil, "which", lambda name: f"/bin/{name}")
    calls = []
    code = svc.launch(hid, actor="d", runner=lambda c, cwd: calls.append((c, cwd)) or subprocess.CompletedProcess(c, 0))
    assert code == 0 and calls[0][1] == svc.config.project_root
    kinds = [e.kind for e in svc.events(hid)]
    assert "launch_started" in kinds and "launch_finished" in kinds


# --------------------------------------------------------------------------- #
# MCP tools
# --------------------------------------------------------------------------- #


def test_mcp_tools_end_to_end(svc, work_in_progress):
    source = HandoffTools(svc, "claude-code", session_id="claude-1")
    out = source.checkpoint(work_in_progress.model_dump(mode="json"), "agent_switch")
    assert "Nothing has been sent" in out
    hid = svc.list_handoffs()[0].handoff_id
    assert svc.get_summary(hid).status == S.PENDING_APPROVAL

    dest = HandoffTools(svc, "codex", session_id="codex-mcp-1")
    assert "No dispatched handoffs" in dest.resume()
    _approve(svc, hid, "codex")
    assert json.loads(dest.inbox())[0]["handoff_id"] == hid

    text = dest.resume()
    assert "Before you change anything" in text and "acknowledged" in text
    assert json.loads(source.project_status())["you_may_edit"] is False
    assert json.loads(dest.project_status())["you_may_edit"] is True

    other = HandoffTools(svc, "codex", session_id="codex-mcp-2")  # a second Codex window
    with pytest.raises(DuplicateAcknowledgment):
        other.resume(hid)

    assert "IN_PROGRESS" in dest.start(hid)
    assert "COMPLETED" in dest.complete(hid, "refill implemented")


def test_mcp_server_has_no_approval_tools(repo):
    server = build_server(HandoffConfig.for_project(repo), "codex", session_id="s")
    try:
        names = {t.name for t in asyncio.run(server.list_tools())}
        assert {"handoff_resume", "handoff_checkpoint", "handoff_start", "handoff_complete"} <= names
        assert not any(w in n for n in names for w in ("approve", "reject", "dispatch", "launch"))
    finally:
        server._handoff_tools.svc.close()


# --------------------------------------------------------------------------- #
# CLI surface
# --------------------------------------------------------------------------- #


@pytest.fixture
def outside_agent(monkeypatch):
    monkeypatch.delenv("CLAUDECODE", raising=False)


def test_cli_guard_blocks_other_agent(svc, claude, work_in_progress, repo, capsys, monkeypatch, outside_agent):
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO('{"tool_name":"Edit"}'))
    assert cli.main(["--project", str(repo), "guard", "--agent", "claude-code"]) == 0

    hid = svc.create_handoff(work_in_progress, claude, actor="t").handoff_id
    _approve(svc, hid, "codex")
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO("{}"))
    assert cli.main(["--project", str(repo), "guard", "--agent", "claude-code"]) == 2
    assert "handed off to codex" in capsys.readouterr().err
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO("{}"))
    assert cli.main(["--project", str(repo), "guard", "--agent", "codex"]) == 0


def test_cli_launch_prints_by_default_and_refuses_inside_agent(svc, claude, work_in_progress, repo, capsys, monkeypatch):
    hid = svc.create_handoff(work_in_progress, claude, actor="t").handoff_id
    _approve(svc, hid, "codex")
    monkeypatch.delenv("CLAUDECODE", raising=False)
    assert cli.main(["--project", str(repo), "launch", hid[:10], "--", "--sandbox", "workspace-write"]) == 0
    out = capsys.readouterr().out
    assert "not run" in out and "exec" in out and "workspace-write" in out

    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setattr(cli, "is_interactive", lambda: True)
    assert cli.main(["--project", str(repo), "launch", hid[:10], "--execute"]) == 3


def test_cli_agents_and_connect(repo, capsys, monkeypatch):
    monkeypatch.setattr(adapters_mod.shutil, "which", lambda _: None)
    assert cli.main(["--project", str(repo), "agents", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert {d["agent"] for d in data} >= {"claude-code", "codex"}

    assert cli.main(["--project", str(repo), "connect", "codex"]) == 0
    out = capsys.readouterr().out
    assert "codex mcp add agent-handoff --" in out and "Nothing is changed" in out


# --------------------------------------------------------------------------- #
# Upgrade from a Phase 1 store
# --------------------------------------------------------------------------- #


def test_phase1_store_is_migrated(tmp_path):
    db = tmp_path / "old.db"
    Store(f"sqlite:///{db.as_posix()}").dispose()
    con = sqlite3.connect(db)
    con.execute("ALTER TABLE handoffs DROP COLUMN ack_deadline")
    con.commit()
    con.close()
    Store(f"sqlite:///{db.as_posix()}").dispose()
    cols = {r[1] for r in sqlite3.connect(db).execute("PRAGMA table_info(handoffs)")}
    assert "ack_deadline" in cols
