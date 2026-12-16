"""Agent identity helpers, backed by the adapter registry in ``adapters.py``."""

from __future__ import annotations

import os
from collections.abc import Mapping

from .adapters import all_adapters, get_adapter
from .models import AgentRef


class UnknownAgent(ValueError):
    pass


def known_agents() -> dict[str, AgentRef]:
    return {a.agent: a.identity() for a in all_adapters()}


def resolve_agent(name: str, session_id: str | None = None) -> AgentRef:
    adapter = get_adapter(name)
    if adapter is None:
        raise UnknownAgent(f"unknown agent '{name}'. Known agents: {', '.join(sorted(known_agents()))}")
    return adapter.identity(session_id)


def detect_current_agent(environ: Mapping[str, str] | None = None) -> AgentRef | None:
    """Identify the agent running this process from documented environment
    markers. Returns None rather than guessing."""
    env = os.environ if environ is None else environ
    for adapter in all_adapters():
        if adapter.is_current(env):
            return adapter.identity(adapter.current_session(env))
    return None


def running_inside_agent(environ: Mapping[str, str] | None = None) -> bool:
    return detect_current_agent(environ) is not None
