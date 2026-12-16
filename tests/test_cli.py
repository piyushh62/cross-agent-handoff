"""CLI flow: agent checkpoints, developer approves interactively, Codex resumes."""

from __future__ import annotations

import json
import re

import pytest

from agent_handoff import cli


@pytest.fixture(autouse=True)
def _outside_agent(monkeypatch):
    # The test runner itself may run inside Claude Code.
    monkeypatch.delenv("CLAUDECODE", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)


def run(capsys, repo, *argv):
    code = cli.main(["--project", str(repo), *argv])
    out = capsys.readouterr()
    return code, out.out, out.err


def _checkpoint(capsys, repo, tmp_path):
    (repo / "app" / "main.py").write_text("def handler():\n    return 2\n", encoding="utf-8")
    f = tmp_path / "cp.json"
    f.write_text(json.dumps(cli.TEMPLATE | {"files_touched": ["app/main.py"]}), encoding="utf-8")
    code, out, _ = run(capsys, repo, "checkpoint", "--agent", "claude-code", "--from", str(f))
    assert code == 0, out
    assert "Nothing has been sent" in out
    return re.search(r"Handoff ([0-9a-f]{32})", out).group(1)


def test_approve_refused_when_not_interactive(capsys, repo, tmp_path, monkeypatch):
    hid = _checkpoint(capsys, repo, tmp_path)
    monkeypatch.setattr(cli, "is_interactive", lambda: False)
    code, _, err = run(capsys, repo, "approve", hid, "--to", "codex")
    assert code == 3 and "Refusing to approve" in err
    code, out, _ = run(capsys, repo, "list")
    assert "PENDING_APPROVAL" in out


def test_approve_refused_inside_agent_session(capsys, repo, tmp_path, monkeypatch):
    hid = _checkpoint(capsys, repo, tmp_path)
    monkeypatch.setattr(cli, "is_interactive", lambda: True)
    monkeypatch.setenv("CLAUDECODE", "1")
    code, _, err = run(capsys, repo, "approve", hid, "--to", "codex")
    assert code == 3


def test_wrong_confirmation_does_not_approve(capsys, repo, tmp_path, monkeypatch):
    hid = _checkpoint(capsys, repo, tmp_path)
    monkeypatch.setattr(cli, "is_interactive", lambda: True)
    monkeypatch.setattr(cli, "prompt", lambda _: "nope")
    code, out, _ = run(capsys, repo, "approve", hid, "--to", "codex")
    assert code == 1 and "Nothing was sent" in out


def test_full_cli_flow(capsys, repo, tmp_path, monkeypatch):
    hid = _checkpoint(capsys, repo, tmp_path)

    code, out, _ = run(capsys, repo, "show", hid[:8])
    assert code == 0 and "Add rate limiting" in out and "app/main.py" in out

    monkeypatch.setattr(cli, "is_interactive", lambda: True)
    monkeypatch.setattr(cli, "prompt", lambda _: hid[:8])
    code, out, _ = run(capsys, repo, "approve", hid[:8], "--to", "codex", "--instructions", "Fix the burst test first")
    assert code == 0, out
    assert "Delivered to codex" in out

    code, out, _ = run(capsys, repo, "inbox", "--agent", "codex")
    assert hid[:12] in out

    code, out, _ = run(capsys, repo, "resume", "--agent", "codex", "--session", "cx1")
    assert code == 0
    assert "Fix the burst test first" in out
    assert "Acknowledged as codex session cx1" in out

    code, _, err = run(capsys, repo, "resume", hid[:8], "--agent", "codex", "--session", "cx2")
    assert code == 2 and "already acknowledged" in err

    assert run(capsys, repo, "start", hid[:8], "--agent", "codex", "--session", "cx1")[0] == 0
    code, out, _ = run(capsys, repo, "complete", hid[:8], "--agent", "codex", "--session", "cx1", "--summary", "done")
    assert "COMPLETED" in out

    code, out, _ = run(capsys, repo, "events", hid[:8])
    for kind in ("created", "approved", "dispatched", "acknowledged", "started", "completed"):
        assert kind in out


def test_unknown_destination_rejected(capsys, repo, tmp_path, monkeypatch):
    hid = _checkpoint(capsys, repo, tmp_path)
    monkeypatch.setattr(cli, "is_interactive", lambda: True)
    code, _, err = run(capsys, repo, "approve", hid, "--to", "mystery-agent")
    assert code == 2 and "unknown agent" in err


def test_diff_prints_stored_redacted_diff(capsys, repo, tmp_path):
    hid = _checkpoint(capsys, repo, tmp_path)
    svc = cli.HandoffService(cli.HandoffConfig.for_project(repo))
    ref = svc.get_package(hid).workspace.git_diff_reference
    assert ref is not None
    stored = (svc.config.home / ref.path).read_bytes().decode("utf-8")
    assert "return 2" in stored
    (repo / "app" / "main.py").write_text("def handler():\n    return 3\n", encoding="utf-8")
    code, out, err = run(capsys, repo, "diff", hid, "--revision", "1")
    assert code == 0, err
    assert out == stored
    assert "return 3" not in out


def test_diff_no_stored_diff(capsys, repo):
    code, out, err = run(capsys, repo, "checkpoint", "--agent", "claude-code", "--objective", "Review clean project")
    assert code == 0, err
    hid = re.search(r"Handoff ([0-9a-f]{32})", out).group(1)
    code, out, err = run(capsys, repo, "diff", hid)
    assert code == 0, err
    assert "No stored diff" in out


def test_diff_refuses_tampered_file(capsys, repo, tmp_path):
    hid = _checkpoint(capsys, repo, tmp_path)
    svc = cli.HandoffService(cli.HandoffConfig.for_project(repo))
    ref = svc.get_package(hid).workspace.git_diff_reference
    assert ref is not None
    (svc.config.home / ref.path).write_text("tampered", encoding="utf-8")
    code, out, err = run(capsys, repo, "diff", hid)
    assert code == 2
    assert not out
    assert "checkpoint hash" in err
