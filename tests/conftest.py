from __future__ import annotations

import os
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest

from agent_handoff.agents import resolve_agent
from agent_handoff.models import CheckpointInput
from agent_handoff.service import HandoffConfig, HandoffService

GIT_ENV = {
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@example.invalid",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "test@example.invalid",
}


@pytest.fixture(autouse=True)
def _isolated_postgres(monkeypatch):
    """With AGENT_HANDOFF_TEST_POSTGRES_URL set (an admin URL, e.g. in CI),
    every test gets its own fresh PostgreSQL database instead of a SQLite
    file, so the whole suite also runs against PostgreSQL."""
    admin_url = os.environ.get("AGENT_HANDOFF_TEST_POSTGRES_URL")
    if not admin_url:
        yield
        return
    import uuid

    from sqlalchemy import create_engine, text
    from sqlalchemy.engine import make_url

    name = f"handoff_test_{uuid.uuid4().hex[:12]}"
    admin = create_engine(admin_url, isolation_level="AUTOCOMMIT")
    with admin.connect() as c:
        c.execute(text(f'CREATE DATABASE "{name}"'))
    monkeypatch.setenv(
        "AGENT_HANDOFF_DATABASE_URL", make_url(admin_url).set(database=name).render_as_string(hide_password=False)
    )
    try:
        yield
    finally:
        with admin.connect() as c:
            c.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()


def git(repo: Path, *args: str) -> str:
    env = {**os.environ, **GIT_ENV}
    out = subprocess.run(["git", *args], cwd=repo, env=env, capture_output=True, text=True, check=True)
    return out.stdout


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    r = tmp_path / "project"
    r.mkdir()
    git(r, "init", "-q", "-b", "main")
    git(r, "config", "core.autocrlf", "false")
    (r / "app").mkdir()
    (r / "app" / "main.py").write_text("def handler():\n    return 1\n", encoding="utf-8")
    (r / "README.md").write_text("# demo\n", encoding="utf-8")
    git(r, "add", ".")
    git(r, "commit", "-q", "-m", "initial")
    return r


class Clock:
    def __init__(self) -> None:
        # Start at the real time: the CLI and the API read the wall clock, so a
        # fixed date here would make tests fail once it is far enough in the past.
        self.now = datetime.now(UTC).replace(microsecond=0)

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def make_service(repo: Path, clock: Clock):
    created: list[HandoffService] = []

    def _make(environ: dict[str, str] | None = None) -> HandoffService:
        svc = HandoffService(HandoffConfig.for_project(repo), environ=environ or {}, clock=clock)
        created.append(svc)
        return svc

    yield _make
    for s in created:
        s.close()


@pytest.fixture
def svc(make_service) -> HandoffService:
    return make_service()


@pytest.fixture
def claude():
    return resolve_agent("claude-code", "claude-session-1")


@pytest.fixture
def codex():
    return resolve_agent("codex")


@pytest.fixture
def work_in_progress(repo: Path) -> CheckpointInput:
    """Simulate Claude Code having done part of a task."""
    (repo / "app" / "main.py").write_text(
        "def handler():\n    return limiter.check() or 1\n", encoding="utf-8"
    )
    (repo / "app" / "ratelimit.py").write_text("class TokenBucket:\n    pass\n", encoding="utf-8")
    return CheckpointInput(
        objective="Add rate limiting to the API",
        original_instructions="Token bucket per key, 100 req/min.",
        summary="TokenBucket stub created and wired into handler.",
        completed_tasks=["Create TokenBucket class", "Wire limiter into handler"],
        current_task="Implement refill logic",
        pending_tasks=["Implement refill logic", "Write tests"],
        decisions=[{"summary": "In-memory buckets", "rationale": "single instance"}],
        constraints=["No Redis yet"],
        known_issues=["limiter not yet imported in main.py"],
        next_steps=["Import limiter in app/main.py", "Implement TokenBucket.refill"],
        files_touched=["app/main.py", "app/ratelimit.py"],
    )
