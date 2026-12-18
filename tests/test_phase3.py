"""Phase 3: usage monitoring (normalization, policy, automatic checkpoints,
reminders, hooks, status line)."""

from __future__ import annotations

import io
import json
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from agent_handoff import cli
from agent_handoff.adapters import ClaudeCodeAdapter, CodexAdapter
from agent_handoff.api import create_app
from agent_handoff.models import HandoffTrigger
from agent_handoff.monitoring import (
    MonitorPolicy,
    Reliability,
    UsageSignal,
    normalize_claude_stop_failure,
    normalize_codex_interrupt,
    normalize_codex_post_model_request,
    parse_claude_rate_limits,
    threshold_events,
)
from agent_handoff.service import HandoffConfig, HandoffService
from agent_handoff.state import HandoffStatus as S
from agent_handoff.usage import UsageMonitor

FUTURE = int((datetime.now(UTC) + timedelta(days=365)).timestamp())  # always ahead of the test clock


def _statusline(five: float, seven: float = 10.0, session: str = "claude-session-1", resets: int = FUTURE) -> dict:
    return {
        "session_id": session,
        "rate_limits": {
            "five_hour": {"used_percentage": five, "resets_at": resets},
            "seven_day": {"used_percentage": seven, "resets_at": resets + 86400},
        },
    }


def _rate_limit(session: str = "claude-session-1") -> dict:
    return {
        "session_id": session,
        "hook_event_name": "StopFailure",
        "error": "rate_limit",
        "last_assistant_message": "API Error: Rate limit reached",
    }


@pytest.fixture
def mon(svc) -> UsageMonitor:
    return UsageMonitor(svc, MonitorPolicy())


# --------------------------------------------------------------------------- #
# Normalization: only provider-reported signals are called "limit reached"
# --------------------------------------------------------------------------- #


def test_claude_rate_limit_is_provider_reported_limit():
    ev = normalize_claude_stop_failure(_rate_limit())
    assert ev.signal == UsageSignal.LIMIT_REACHED
    assert ev.reliability == Reliability.PROVIDER_REPORTED


@pytest.mark.parametrize("error", ["server_error", "billing_error", "authentication_failed", "something_new"])
def test_other_claude_errors_are_interruptions_not_limits(error):
    ev = normalize_claude_stop_failure({"session_id": "s", "error": error})
    assert ev.signal == UsageSignal.SESSION_INTERRUPTED


def test_statusline_levels_parsed_and_missing_windows_ignored():
    levels = parse_claude_rate_limits({"session_id": "s", "rate_limits": {"five_hour": {"used_percentage": 40}}})
    assert [(lv.window, lv.used_percentage, lv.resets_at) for lv in levels] == [("five_hour", 40.0, None)]
    assert parse_claude_rate_limits({}) == []
    assert parse_claude_rate_limits({"rate_limits": {"seven_day": {"used_percentage": "high"}}}) == []


def test_threshold_is_possible_exhaustion_never_limit():
    levels = parse_claude_rate_limits(_statusline(92, 40))
    events = threshold_events(levels, 85)
    assert len(events) == 1
    assert events[0].signal == UsageSignal.POSSIBLE_EXHAUSTION and events[0].reliability == Reliability.THRESHOLD


def test_codex_limit_text_is_only_a_heuristic():
    ev = normalize_codex_post_model_request({"session_id": "c", "status": "failed", "error": "429 Too Many Requests"})
    assert ev.signal == UsageSignal.POSSIBLE_EXHAUSTION and ev.reliability == Reliability.HEURISTIC
    other = normalize_codex_post_model_request({"status": "failed", "error": "connection reset"})
    assert other.signal == UsageSignal.REQUEST_FAILED
    assert normalize_codex_post_model_request({"status": "completed"}) is None
    assert normalize_codex_interrupt({"session_id": "c"}).signal == UsageSignal.SESSION_INTERRUPTED


def test_policy_loaded_from_config(repo):
    home = repo / ".agent-handoff"
    home.mkdir(exist_ok=True)
    (home / "config.json").write_text(
        json.dumps({"monitoring": {"warn_at_percent": 70, "auto_checkpoint_on_limit": False, "bogus": 1}}),
        encoding="utf-8",
    )
    p = MonitorPolicy.load(home)
    assert p.warn_at_percent == 70 and p.auto_checkpoint_on_limit is False
    assert not p.auto_checkpoint(UsageSignal.LIMIT_REACHED)
    (home / "config.json").write_text("not json", encoding="utf-8")
    assert MonitorPolicy.load(home) == MonitorPolicy()


# --------------------------------------------------------------------------- #
# Scenario 1: Claude Code reaches a usage limit during a task
# --------------------------------------------------------------------------- #


def test_limit_without_checkpoint_prepares_automatic_one(svc, mon, work_in_progress):
    mon.record_prompt("claude-code", "claude-session-1", "Add rate limiting to the API\nToken bucket per key.")
    mon.record_agent_message("claude-code", "claude-session-1", "Wired the limiter; refill logic next.")

    out = mon.handle(normalize_claude_stop_failure(_rate_limit()))

    assert out.action == "auto_checkpoint" and out.handoff_id
    s = svc.get_summary(out.handoff_id)
    assert s.status == S.PENDING_APPROVAL  # waits for the developer
    assert s.destination_agent is None
    assert s.trigger == HandoffTrigger.USAGE_LIMIT
    pkg = svc.get_package(out.handoff_id)
    assert pkg.task.objective == "Add rate limiting to the API"
    assert "not by claude-code" in pkg.task.summary and "refill logic next" in pkg.task.summary
    # Workspace state comes from git, not from the agent.
    assert {c.path for c in pkg.workspace.changes} >= {"app/main.py", "app/ratelimit.py"}
    codes = {f.code for f in pkg.validation}
    assert {"AUTO_CHECKPOINT", "USAGE_SIGNAL"} <= codes
    assert not svc.mailbox.exists("codex", out.handoff_id)


def test_limit_refreshes_the_agents_own_checkpoint(svc, mon, claude, work_in_progress, repo, clock):
    own = svc.create_handoff(work_in_progress, claude, actor="agent:claude-code")
    clock.now += timedelta(minutes=20)
    (repo / "app" / "ratelimit.py").write_text("class TokenBucket:\n    def refill(self): ...\n", encoding="utf-8")

    out = mon.handle(normalize_claude_stop_failure(_rate_limit()))

    assert out.action == "refreshed_checkpoint" and out.handoff_id == own.handoff_id
    s = svc.get_summary(own.handoff_id)
    assert s.checkpoint_revision == 2 and s.trigger == HandoffTrigger.USAGE_LIMIT
    pkg = svc.get_package(own.handoff_id)
    assert pkg.task.objective == work_in_progress.objective  # agent's words kept
    assert pkg.progress.completed_tasks[0].description == "Create TokenBucket class"
    assert len(svc.list_handoffs()) == 1


def test_policy_can_disable_auto_checkpoint(svc, work_in_progress):
    mon = UsageMonitor(svc, MonitorPolicy(auto_checkpoint_on_limit=False))
    out = mon.handle(normalize_claude_stop_failure(_rate_limit()))
    assert out.action == "notified" and out.handoff_id is None
    assert svc.list_handoffs() == []
    assert mon.summary()["events"][0]["signal"] == "limit_reached"


def test_heuristic_and_threshold_signals_do_not_checkpoint_by_default(svc, mon, work_in_progress):
    mon.handle(normalize_codex_post_model_request({"session_id": "c", "status": "failed", "error": "usage limit"}))
    mon.record_levels(parse_claude_rate_limits(_statusline(95)))
    mon.handle(normalize_claude_stop_failure({"session_id": "s", "error": "server_error"}))
    assert svc.list_handoffs() == []
    signals = {e["signal"] for e in mon.summary()["events"]}
    assert "limit_reached" not in signals  # never claimed


def test_threshold_events_deduplicated_per_reset_window(mon):
    first = mon.record_levels(parse_claude_rate_limits(_statusline(86)))
    again = mon.record_levels(parse_claude_rate_limits(_statusline(91)))
    assert len(first) == 1 and again == []
    new_window = mon.record_levels(parse_claude_rate_limits(_statusline(88, resets=FUTURE + 5 * 3600)))
    assert len(new_window) == 1
    levels = {lv["window"]: lv["used_percentage"] for lv in mon.summary()["levels"]}
    assert levels == {"five_hour": 88.0, "seven_day": 10.0}


def test_secrets_in_signals_and_prompts_are_redacted(svc, mon, work_in_progress):
    token = "ghp_" + "a" * 36
    mon.record_prompt("claude-code", "claude-session-1", f"Deploy with GITHUB_TOKEN={token} please")
    payload = {**_rate_limit(), "error_details": f"key {token}", "last_assistant_message": f"used {token}"}
    mon.record_agent_message("claude-code", "claude-session-1", payload["last_assistant_message"])
    out = mon.handle(normalize_claude_stop_failure(payload))
    assert token not in json.dumps(mon.summary(), default=str)
    assert token not in svc.get_package(out.handoff_id).model_dump_json()


# --------------------------------------------------------------------------- #
# Reminder before the limit
# --------------------------------------------------------------------------- #


def test_reminder_once_per_window_and_skipped_after_checkpoint(svc, mon, claude, work_in_progress):
    assert mon.reminder_for("claude-code") is None  # nothing reported yet
    mon.record_levels(parse_claude_rate_limits(_statusline(90)))
    text = mon.reminder_for("claude-code")
    assert text and "90%" in text and "handoff_checkpoint" in text and "does not hand off" in text
    assert mon.reminder_for("claude-code") is None  # only once
    assert mon.reminder_for("codex") is None


def test_no_reminder_when_checkpoint_already_pending(svc, mon, claude, work_in_progress):
    svc.create_handoff(work_in_progress, claude, actor="agent:claude-code")
    mon.record_levels(parse_claude_rate_limits(_statusline(95)))
    assert mon.reminder_for("claude-code") is None


def test_no_reminder_after_window_reset(svc, mon):
    past = int((datetime.now(UTC) - timedelta(hours=1)).timestamp())  # before the test clock
    mon.record_levels(parse_claude_rate_limits(_statusline(99, seven=10, resets=past)))
    assert mon.reminder_for("claude-code") is None


def test_status_line_text(svc, mon, claude, work_in_progress):
    svc.create_handoff(work_in_progress, claude, actor="agent:claude-code")
    levels = parse_claude_rate_limits(_statusline(91, 34))
    line = mon.status_line("claude-code", levels)
    assert line == "⚠ 5h 91% · 7d 34% · 1 handoff to review"


# --------------------------------------------------------------------------- #
# CLI hooks: fail-safe, quiet, correct output format
# --------------------------------------------------------------------------- #


def _run(monkeypatch, capsys, argv, payload):
    monkeypatch.setattr(cli.sys, "stdin", io.StringIO(json.dumps(payload) if isinstance(payload, dict) else payload))
    code = cli.main(argv)
    return code, capsys.readouterr()


def test_hook_stop_failure_creates_checkpoint(monkeypatch, capsys, repo, work_in_progress):
    code, out = _run(monkeypatch, capsys, ["--project", str(repo), "hook", "claude-code", "StopFailure"], _rate_limit())
    assert code == 0 and out.out == ""
    svc = HandoffService(HandoffConfig.for_project(repo))
    try:
        [h] = svc.list_handoffs()
        assert h.status == S.PENDING_APPROVAL and h.trigger == HandoffTrigger.USAGE_LIMIT
    finally:
        svc.close()


def test_stop_failure_keeps_last_real_agent_message(monkeypatch, capsys, repo, work_in_progress):
    p = ["--project", str(repo), "hook", "claude-code"]
    _run(monkeypatch, capsys, [*p, "UserPromptSubmit"], {"session_id": "claude-session-1", "prompt": "Add rate limiting"})
    _run(monkeypatch, capsys, [*p, "Stop"], {"session_id": "claude-session-1", "last_assistant_message": "Limiter wired; refill next."})
    _run(monkeypatch, capsys, [*p, "StopFailure"], _rate_limit())
    svc = HandoffService(HandoffConfig.for_project(repo))
    try:
        [h] = svc.list_handoffs()
        summary = svc.get_package(h.handoff_id).task.summary
        assert "refill next" in summary and "API Error" not in summary
    finally:
        svc.close()


def test_hook_uses_payload_cwd(monkeypatch, capsys, repo, tmp_path, work_in_progress):
    monkeypatch.chdir(tmp_path)
    code, _ = _run(monkeypatch, capsys, ["hook", "claude-code", "StopFailure"], {**_rate_limit(), "cwd": str(repo)})
    assert code == 0
    assert (repo / ".agent-handoff").exists() and not (tmp_path / ".agent-handoff").exists()


def test_hook_user_prompt_submit_reminder_json(monkeypatch, capsys, repo):
    _run(monkeypatch, capsys, ["--project", str(repo), "statusline"], _statusline(93))
    code, out = _run(
        monkeypatch,
        capsys,
        ["--project", str(repo), "hook", "claude-code", "UserPromptSubmit"],
        {"session_id": "claude-session-1", "prompt": "keep going"},
    )
    assert code == 0
    body = json.loads(out.out)
    assert body["hookSpecificOutput"]["hookEventName"] == "UserPromptSubmit"
    assert "93%" in body["hookSpecificOutput"]["additionalContext"]
    _, again = _run(monkeypatch, capsys, ["--project", str(repo), "hook", "claude-code", "UserPromptSubmit"], {"session_id": "claude-session-1", "prompt": "more"})
    assert again.out == ""


def test_hook_never_fails_the_agent(monkeypatch, capsys, repo):
    code, out = _run(monkeypatch, capsys, ["--project", str(repo), "hook", "claude-code", "StopFailure"], "{not json")
    assert code == 0 and out.out == "" and "skipped" in out.err


def test_codex_stop_hook_prints_json(monkeypatch, capsys, repo):
    code, out = _run(
        monkeypatch, capsys, ["--project", str(repo), "hook", "codex", "Stop"], {"session_id": "c", "last_assistant_message": "done"}
    )
    assert code == 0 and json.loads(out.out) == {}


def test_statusline_output_and_wrap(monkeypatch, capsys, repo):
    code, out = _run(monkeypatch, capsys, ["--project", str(repo), "statusline"], _statusline(40, 12))
    assert code == 0 and out.out.strip() == "5h 40% · 7d 12%"
    code, out = _run(monkeypatch, capsys, ["--project", str(repo), "statusline", "--wrap", "echo mine"], _statusline(40, 12))
    assert out.out.strip() == "mine | 5h 40% · 7d 12%"
    code, out = _run(monkeypatch, capsys, ["--project", str(repo), "statusline"], "")
    assert code == 0  # no payload: still exits cleanly


def test_usage_command(monkeypatch, capsys, repo):
    _run(monkeypatch, capsys, ["--project", str(repo), "statusline"], _statusline(90))
    code, out = _run(monkeypatch, capsys, ["--project", str(repo), "usage"], "")
    assert code == 0 and "five_hour" in out.out and "possible_exhaustion" in out.out and "[threshold]" in out.out


# --------------------------------------------------------------------------- #
# Adapters and API
# --------------------------------------------------------------------------- #


def test_monitor_snippets():
    argv = ["handoff", "--project", "/p", "mcp", "--agent", "x"]
    cl = ClaudeCodeAdapter().setup(argv)
    cfg = json.loads(cl.monitor_snippet[cl.monitor_snippet.index("{") :])
    assert set(cfg["hooks"]) == {"StopFailure", "UserPromptSubmit", "Stop"}
    assert cfg["hooks"]["StopFailure"][0]["hooks"][0]["command"] == "handoff --project /p hook claude-code StopFailure"
    assert cfg["statusLine"]["command"] == "handoff --project /p statusline"
    cx = CodexAdapter().setup(argv)
    cxcfg = json.loads(cx.monitor_snippet[cx.monitor_snippet.index("{") :])
    assert set(cxcfg["hooks"]) == {"PostModelRequest", "Interrupt", "UserPromptSubmit", "Stop"}
    assert any("/hooks" in n for n in cx.notes)


def test_usage_api(repo):
    app = create_app(HandoffConfig.for_project(repo), approval_token="phase3-test-token-0123456789")
    with TestClient(app) as c:
        assert c.get("/api/usage").json()["events"] == []
        svc = HandoffService(HandoffConfig.for_project(repo))
        try:
            UsageMonitor(svc).record_levels(parse_claude_rate_limits(_statusline(87)))
        finally:
            svc.close()
        data = c.get("/api/usage").json()
        assert data["levels"][0]["agent"] == "claude-code"
        assert data["events"][0]["signal"] == "possible_exhaustion"
        assert data["policy"]["warn_at_percent"] == 85.0
