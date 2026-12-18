"""Provider-independent agent adapters.

Each coding agent gets an adapter that describes how to reach it through its
*documented* interfaces only:

* Claude Code: ``claude -p`` (headless), MCP servers (``claude mcp add`` /
  ``.mcp.json``), and ``PreToolUse`` hooks (exit code 2 blocks a tool call).
* Codex CLI: ``codex exec`` (headless; read-only sandbox by default), MCP
  servers (``codex mcp add`` / ``[mcp_servers.<name>]`` in ``config.toml``)
  and hooks (``hooks.json``; ``PreToolUse`` exit 2 blocks ``apply_patch``).

Usage monitoring uses each agent's documented hook events; see
``monitoring.py`` for which signals are trusted and how much.

Every agent always supports the filesystem mailbox, so a handoff never
depends on an agent being online or installed on this machine.

Capabilities are detected at runtime (is the CLI on PATH, what version is
it) rather than assumed. Nothing here starts an agent unless the developer
explicitly asks via ``handoff launch --execute``.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from abc import ABC
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from enum import StrEnum
from typing import ClassVar

from .models import AgentRef

MCP_SERVER_NAME = "agent-handoff"


class Capability(StrEnum):
    MAILBOX = "mailbox"  # offline delivery: always available
    MCP = "mcp"  # agent can call the handoff MCP server's tools
    HEADLESS_LAUNCH = "headless_launch"  # agent CLI can be started non-interactively with a prompt
    EDIT_GUARD = "edit_guard"  # agent supports a hook that can block file edits
    SESSION_DETECTION = "session_detection"  # agent exposes its identity to child processes
    LIMIT_EVENTS = "limit_events"  # agent reports usage-limit errors through a documented hook
    USAGE_LEVELS = "usage_levels"  # agent reports usage percentages through a documented interface
    ERROR_EVENTS = "error_events"  # agent reports failed model requests (no structured limit type)


@dataclass
class AgentStatus:
    agent: str
    provider: str
    display_name: str
    installed: bool
    executable: str | None
    version: str | None
    capabilities: list[str]
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class SetupInstructions:
    """How the developer connects an agent to this system. Printed, never
    applied automatically, so the developer stays in control of their
    agent configuration."""

    agent: str
    mcp_command: list[str] | None
    mcp_config_snippet: str | None
    guard_snippet: str | None
    notes: list[str] = field(default_factory=list)
    monitor_snippet: str | None = None


class BaseAgentAdapter(ABC):
    agent: ClassVar[str]
    provider: ClassVar[str]
    display_name: ClassVar[str]
    executable: ClassVar[str | None] = None
    supports_mcp: ClassVar[bool] = False
    supports_edit_guard: ClassVar[bool] = False
    usage_capabilities: ClassVar[tuple[Capability, ...]] = ()

    # ------------------------------------------------------------------ #
    def identity(self, session_id: str | None = None) -> AgentRef:
        return AgentRef(provider=self.provider, agent=self.agent, session_id=session_id)

    def find_executable(self) -> str | None:
        return shutil.which(self.executable) if self.executable else None

    def detect(self) -> AgentStatus:
        exe = self.find_executable()
        version: str | None = None
        notes: list[str] = []
        if exe:
            try:
                proc = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=15)
                version = (proc.stdout or proc.stderr).strip().splitlines()[0] if (proc.stdout or proc.stderr) else None
            except (OSError, subprocess.TimeoutExpired) as e:
                notes.append(f"could not read version: {e}")
        elif self.executable:
            notes.append(f"'{self.executable}' not found on PATH; handoffs can still be delivered to the mailbox")
        caps = [Capability.MAILBOX]
        if self.supports_mcp:
            caps.append(Capability.MCP)
        if self.supports_edit_guard:
            caps.append(Capability.EDIT_GUARD)
        caps.extend(self.usage_capabilities)
        if exe and self.headless_command("x") is not None:
            caps.append(Capability.HEADLESS_LAUNCH)
        if type(self).current_session is not BaseAgentAdapter.current_session:
            caps.append(Capability.SESSION_DETECTION)
        return AgentStatus(
            agent=self.agent,
            provider=self.provider,
            display_name=self.display_name,
            installed=exe is not None,
            executable=exe,
            version=version,
            capabilities=[str(c) for c in caps],
            notes=notes,
        )

    def current_session(self, environ: Mapping[str, str]) -> str | None:
        """Session id if this process runs inside this agent, else None."""
        return None

    def is_current(self, environ: Mapping[str, str]) -> bool:
        return False

    def resume_prompt(self, handoff_id: str) -> str:
        return (
            f"A coding task was handed off to you (handoff {handoff_id}) and approved by the developer. "
            f"Load it by calling the `handoff_resume` MCP tool with handoff_id=\"{handoff_id}\", or by running "
            f"`handoff resume {handoff_id} --agent {self.agent}`. "
            "Read the briefing and the workspace drift report, then inspect the actual files to confirm the "
            "described progress before changing anything. Do not redo completed work. "
            "Call `handoff_start` when you begin and `handoff_complete` with a summary when you finish. "
            "Report any conflict between the checkpoint and the code to the developer."
        )

    def headless_command(self, handoff_id: str) -> list[str] | None:
        """Official non-interactive invocation, or None if unsupported."""
        return None

    def setup(self, server_argv: list[str]) -> SetupInstructions:
        return SetupInstructions(
            agent=self.agent,
            mcp_command=None,
            mcp_config_snippet=None,
            guard_snippet=None,
            notes=[f"{self.display_name} has no integration beyond the mailbox. Ask it to read "
                   f".agent-handoff/mailbox/{self.agent}/<handoff_id>/BRIEFING.md."],
        )


class ClaudeCodeAdapter(BaseAgentAdapter):
    agent = "claude-code"
    provider = "anthropic"
    display_name = "Claude Code"
    executable = "claude"
    supports_mcp = True
    supports_edit_guard = True
    usage_capabilities = (Capability.LIMIT_EVENTS, Capability.USAGE_LEVELS)

    def is_current(self, environ: Mapping[str, str]) -> bool:
        # Claude Code sets CLAUDECODE=1 for commands it runs.
        return environ.get("CLAUDECODE") == "1"

    def current_session(self, environ: Mapping[str, str]) -> str | None:
        if not self.is_current(environ):
            return None
        # Present in Claude Code's command environment; used opportunistically.
        return environ.get("CLAUDE_CODE_SESSION_ID") or None

    def headless_command(self, handoff_id: str) -> list[str] | None:
        exe = self.find_executable() or "claude"
        return [exe, "-p", self.resume_prompt(handoff_id)]

    def setup(self, server_argv: list[str]) -> SetupInstructions:
        import json

        snippet = json.dumps(
            {"mcpServers": {MCP_SERVER_NAME: {"command": server_argv[0], "args": server_argv[1:]}}}, indent=2
        )
        guard = json.dumps(
            {
                "hooks": {
                    "PreToolUse": [
                        {
                            "matcher": "Edit|Write|MultiEdit|NotebookEdit",
                            "hooks": [{"type": "command", "command": _shell_join([*server_argv[:-3], "guard", "--agent", self.agent])}],
                        }
                    ]
                }
            },
            indent=2,
        )
        return SetupInstructions(
            agent=self.agent,
            mcp_command=["claude", "mcp", "add", "--scope", "project", MCP_SERVER_NAME, "--", *server_argv],
            mcp_config_snippet=f"# .mcp.json (project scope)\n{snippet}",
            guard_snippet=f"# .claude/settings.json: blocks edits while another agent owns this project\n{guard}",
            notes=[
                "Claude Code asks you to approve project-scoped MCP servers before first use.",
                "Usage levels are only reported to the status line for Claude.ai subscribers (Pro/Max) or a "
                "gateway spend limit, and only after the first response of a session.",
            ],
            monitor_snippet=self._monitor_snippet(server_argv),
        )

    def _monitor_snippet(self, server_argv: list[str]) -> str:
        import json

        base = server_argv[:-3]  # [handoff..., --project, root]

        def hook(event: str) -> list[dict]:
            return [{"hooks": [{"type": "command", "command": _shell_join([*base, "hook", self.agent, event])}]}]

        cfg = {
            "hooks": {"StopFailure": hook("StopFailure"), "UserPromptSubmit": hook("UserPromptSubmit"), "Stop": hook("Stop")},
            "statusLine": {"type": "command", "command": _shell_join([*base, "statusline"])},
        }
        return (
            "# .claude/settings.local.json: usage monitoring\n"
            "#  StopFailure (error=rate_limit) -> refresh or prepare a checkpoint, waiting for your approval\n"
            "#  statusLine rate_limits >= 85% -> remind Claude once to save a checkpoint\n"
            "#  UserPromptSubmit/Stop -> keep the task's prompt and Claude's last message (redacted, local only)\n"
            "# Already have a status line? Use: statusline --wrap \"<your command>\"\n"
            + json.dumps(cfg, indent=2)
        )


class CodexAdapter(BaseAgentAdapter):
    agent = "codex"
    provider = "openai"
    display_name = "Codex CLI"
    executable = "codex"
    supports_mcp = True
    supports_edit_guard = True
    usage_capabilities = (Capability.ERROR_EVENTS,)

    def headless_command(self, handoff_id: str) -> list[str] | None:
        exe = self.find_executable() or "codex"
        # Default sandbox for `codex exec` is read-only; the developer adds
        # e.g. `--sandbox workspace-write` explicitly via `handoff launch -- ...`.
        return [exe, "exec", self.resume_prompt(handoff_id)]

    def setup(self, server_argv: list[str]) -> SetupInstructions:
        args = ", ".join(_toml_str(a) for a in server_argv[1:])
        return SetupInstructions(
            agent=self.agent,
            mcp_command=["codex", "mcp", "add", MCP_SERVER_NAME, "--", *server_argv],
            mcp_config_snippet=(
                "# ~/.codex/config.toml (or .codex/config.toml in a trusted project)\n"
                f"[mcp_servers.{MCP_SERVER_NAME}]\ncommand = {_toml_str(server_argv[0])}\nargs = [{args}]"
            ),
            guard_snippet=self._hooks_snippet(
                "blocks file edits (apply_patch) while another agent owns this project",
                {
                    "PreToolUse": [
                        {
                            "matcher": "apply_patch|Edit|Write",
                            "hooks": [{"type": "command", "command": _shell_join([*server_argv[:-3], "guard", "--agent", self.agent])}],
                        }
                    ]
                },
            ),
            notes=[
                "`codex exec` runs read-only by default. To let a launched Codex edit files, pass "
                "`handoff launch <id> --execute -- --sandbox workspace-write`.",
                "Codex only runs hooks you have reviewed and trusted: open `/hooks` in Codex after adding them.",
                "Codex documents no structured usage-limit event. A failed model request whose message mentions "
                "a limit is recorded as *possible* exhaustion (heuristic) and does not create a checkpoint by default.",
            ],
            monitor_snippet=self._hooks_snippet(
                "usage monitoring (failed requests, interrupts, prompt and last message)",
                {ev: [{"hooks": [{"type": "command", "command": _shell_join([*server_argv[:-3], "hook", self.agent, ev])}]}]
                 for ev in ("PostModelRequest", "Interrupt", "UserPromptSubmit", "Stop")},
            ),
        )

    @staticmethod
    def _hooks_snippet(purpose: str, hooks: dict) -> str:
        import json

        return (
            f"# .codex/hooks.json (trusted project) or ~/.codex/hooks.json: {purpose}\n"
            + json.dumps({"hooks": hooks}, indent=2)
        )


class MailboxOnlyAdapter(BaseAgentAdapter):
    """For agents without a dedicated integration. They read the mailbox
    files and report back through the ``handoff`` CLI."""

    def __init__(self, agent: str, provider: str, display_name: str | None = None):
        self.agent = agent  # type: ignore[misc]
        self.provider = provider  # type: ignore[misc]
        self.display_name = display_name or agent  # type: ignore[misc]


# --------------------------------------------------------------------------- #
# Registry
# --------------------------------------------------------------------------- #

_REGISTRY: dict[str, BaseAgentAdapter] = {}


def register_adapter(adapter: BaseAgentAdapter) -> None:
    _REGISTRY[adapter.agent] = adapter


def unregister_adapter(agent: str) -> None:
    _REGISTRY.pop(agent, None)


def get_adapter(agent: str) -> BaseAgentAdapter | None:
    return _REGISTRY.get(agent.strip().lower())


def all_adapters() -> list[BaseAgentAdapter]:
    return list(_REGISTRY.values())


register_adapter(ClaudeCodeAdapter())
register_adapter(CodexAdapter())


def default_server_argv(project_root: str, agent: str) -> list[str]:
    """Command that starts this package's MCP server for ``agent``."""
    handoff = shutil.which("handoff")
    base = [handoff] if handoff else [sys.executable, "-m", "agent_handoff"]
    return [*base, "--project", project_root, "mcp", "--agent", agent]


def _toml_str(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _shell_join(argv: list[str]) -> str:
    return " ".join(f'"{a}"' if (" " in a or "\\" in a) else a for a in argv)
