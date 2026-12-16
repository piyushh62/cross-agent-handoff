from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from agent_handoff.api import create_app
from agent_handoff.service import HandoffConfig

TOKEN = "t" * 32


@pytest.fixture
def client(repo):
    app = create_app(HandoffConfig.for_project(repo), approval_token=TOKEN)
    with TestClient(app) as c:
        yield c
    app.state.service.close()


def _create(client, repo):
    (repo / "app" / "main.py").write_text("x = 2\n", encoding="utf-8")
    r = client.post(
        "/api/handoffs",
        json={
            "source_agent": "claude-code",
            "trigger": "manual",
            "input": {"objective": "Do the thing", "next_steps": ["step"], "files_touched": ["app/main.py"]},
        },
    )
    assert r.status_code == 201, r.text
    return r.json()


def test_approval_requires_developer_token(client, repo):
    h = _create(client, repo)
    body = {"destination_agent": "codex", "reviewed_revision": 1}
    r = client.post(f"/api/handoffs/{h['handoff_id']}/approve", json=body)
    assert r.status_code == 401
    r = client.post(f"/api/handoffs/{h['handoff_id']}/approve", json=body, headers={"X-Approval-Token": "wrong" * 5})
    assert r.status_code == 401
    assert client.get(f"/api/handoffs/{h['handoff_id']}").json()["summary"]["status"] == "PENDING_APPROVAL"


def test_approve_and_dispatch_via_api(client, repo):
    h = _create(client, repo)
    r = client.post(
        f"/api/handoffs/{h['handoff_id']}/approve",
        json={"destination_agent": "codex", "reviewed_revision": 1, "continuation_instructions": "go"},
        headers={"X-Approval-Token": TOKEN},
    )
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "DISPATCHED"
    detail = client.get(f"/api/handoffs/{h['handoff_id']}").json()
    assert detail["package"]["destination_agent"]["agent"] == "codex"
    assert detail["package"]["continuation_instructions"] == "go"
    events = client.get(f"/api/handoffs/{h['handoff_id']}/events").json()
    assert [e["kind"] for e in events][-2:] == ["approved", "dispatched"]


def test_stale_revision_conflict(client, repo):
    h = _create(client, repo)
    r = client.post(
        f"/api/handoffs/{h['handoff_id']}/approve",
        json={"destination_agent": "codex", "reviewed_revision": 7},
        headers={"X-Approval-Token": TOKEN},
    )
    assert r.status_code == 409


def test_reject_via_api(client, repo):
    h = _create(client, repo)
    r = client.post(f"/api/handoffs/{h['handoff_id']}/reject", json={"reason": "no"}, headers={"X-Approval-Token": TOKEN})
    assert r.status_code == 200 and r.json()["status"] == "REJECTED"


def test_not_found(client):
    assert client.get("/api/handoffs/doesnotexist").status_code == 404


# --------------------------------------------------------------------------- #
# Endpoints used by the web UI
# --------------------------------------------------------------------------- #


def test_auth_check(client):
    assert client.get("/api/auth/check").status_code == 401
    assert client.get("/api/auth/check", headers={"X-Approval-Token": TOKEN}).json() == {"ok": True}


def test_summary_carries_delivery_and_ownership_fields(client, repo):
    h = _create(client, repo)
    client.post(
        f"/api/handoffs/{h['handoff_id']}/approve",
        json={"destination_agent": "codex", "reviewed_revision": 1},
        headers={"X-Approval-Token": TOKEN},
    )
    s = client.get("/api/handoffs").json()[0]
    assert s["delivery_attempts"] == 1 and s["ack_deadline"] is not None
    assert client.get("/api/project/status").json()["agent"] == "codex"
    prompt = client.get(f"/api/handoffs/{h['handoff_id']}/resume-prompt").json()
    assert prompt["agent"] == "codex" and h["handoff_id"] in prompt["prompt"]


def test_diff_endpoint(client, repo):
    h = _create(client, repo)  # modifies tracked app/main.py
    r = client.get(f"/api/handoffs/{h['handoff_id']}/diff")
    assert r.status_code == 200 and "x = 2" in r.text


def test_agent_setup_and_agents(client):
    setup = client.get("/api/agents/codex/setup").json()
    assert setup["mcp_command"][:3] == ["codex", "mcp", "add"]
    assert client.get("/api/agents/nope/setup").status_code == 422
    agents = client.get("/api/agents").json()
    assert {"claude-code", "codex"} <= {a["agent"] for a in agents}


def test_reopen_and_fail_require_token(client, repo):
    h = _create(client, repo)
    assert client.post(f"/api/handoffs/{h['handoff_id']}/fail", json={"reason": "x"}).status_code == 401
    r = client.post(f"/api/handoffs/{h['handoff_id']}/fail", json={"reason": "x"}, headers={"X-Approval-Token": TOKEN})
    assert r.json()["status"] == "FAILED"
    r = client.post(f"/api/handoffs/{h['handoff_id']}/reopen", json={}, headers={"X-Approval-Token": TOKEN})
    assert r.json()["status"] == "PENDING_APPROVAL"


def test_rejects_foreign_host_header(client):
    # DNS-rebinding protection: only localhost names are accepted.
    assert client.get("/api/health", headers={"Host": "evil.example"}).status_code == 400
    assert client.get("/api/health", headers={"Host": "127.0.0.1:8765"}).status_code == 200


def test_serves_built_ui(repo, tmp_path):
    ui = tmp_path / "webui"
    ui.mkdir()
    (ui / "index.html").write_text("<div id=root>handoff ui</div>", encoding="utf-8")
    app = create_app(HandoffConfig.for_project(repo), approval_token=TOKEN, webui_dir=ui)
    with TestClient(app) as c:
        assert "handoff ui" in c.get("/").text
        assert c.get("/api/health").json()["status"] == "ok"
        assert c.get("/api/does-not-exist").status_code == 404  # API 404s are not swallowed by the UI
    app.state.service.close()


def test_hint_when_ui_not_built(repo, tmp_path):
    app = create_app(HandoffConfig.for_project(repo), approval_token=TOKEN, webui_dir=tmp_path / "missing")
    with TestClient(app) as c:
        assert "npm run build" in c.get("/").text
    app.state.service.close()
