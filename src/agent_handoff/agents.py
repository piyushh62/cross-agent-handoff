"""Known coding agents.

Phase 1 keeps a static registry so packages name agents consistently.
Phase 2 replaces this with adapters that detect capabilities at runtime.
"""

from __future__ import annotations

import os
from collections.abc import Mapping

from .models import AgentRef

KNOWN_AGENTS: dict[str, AgentRef] = {
    "claude-code": AgentRef(provider="anthropic", agent="claude-code"),
    "codex": AgentRef(provider="openai", agent="codex"),
}


class UnknownAgent(ValueError):
    pass


def resolve_agent(name: str, session_id: str | None = None) -> AgentRef:
    key = name.strip().lower()
    if key not in KNOWN_AGENTS:
        raise UnknownAgent(f"unknown agent '{name}'. Known agents: {', '.join(sorted(KNOWN_AGENTS))}")
    return KNOWN_AGENTS[key].model_copy(update={"session_id": session_id})


def detect_current_agent(environ: Mapping[str, str] | None = None) -> AgentRef | None:
    """Identify the agent running this process from documented environment
    markers. Returns None rather than guessing."""
    env = os.environ if environ is None else environ
    # Claude Code sets CLAUDECODE=1 in the environment of commands it runs.
    if env.get("CLAUDECODE") == "1":
        return resolve_agent("claude-code", env.get("CLAUDE_CODE_SESSION_ID"))
    return None


def running_inside_agent(environ: Mapping[str, str] | None = None) -> bool:
    return detect_current_agent(environ) is not None
