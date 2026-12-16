"""MCP server exposing handoff operations as tools to a coding agent.

Start it with ``handoff mcp --agent <name>`` and register it in the agent
(``claude mcp add ...`` / ``codex mcp add ...``; see ``handoff connect``).

Each agent session launches its own stdio server process, so the server
process doubles as the session identity used for acknowledgment and
execution ownership, unless the agent exposes its own session id.

Deliberately missing: any tool to approve, reject, dispatch or launch. Those
are developer decisions and only exist in the CLI/UI.
"""

from __future__ import annotations

import json
import os
import uuid
from typing import Any

from .adapters import get_adapter
from .agents import resolve_agent
from .models import CheckpointInput, HandoffTrigger
from .service import HandoffConfig, HandoffService
from .state import HandoffStatus


class HandoffTools:
    """Plain-Python implementation of the MCP tools (easy to test)."""

    def __init__(self, svc: HandoffService, agent: str, session_id: str | None = None):
        self.svc = svc
        self.agent = resolve_agent(agent).agent
        adapter = get_adapter(self.agent)
        self.session_id = (
            session_id
            or (adapter.current_session(os.environ) if adapter else None)
            or f"mcp-{uuid.uuid4().hex[:12]}"
        )

    def _id(self, ref: str) -> str:
        return self.svc.resolve_id(ref)

    # -------------------------- destination side -------------------------- #
    def inbox(self) -> str:
        rows = self.svc.inbox(self.agent)
        return json.dumps([r.model_dump(mode="json") for r in rows], indent=2)

    def resume(self, handoff_id: str | None = None) -> str:
        if handoff_id:
            hid = self._id(handoff_id)
        else:
            waiting = [s for s in self.svc.inbox(self.agent) if s.status == HandoffStatus.DISPATCHED]
            if not waiting:
                return f"No dispatched handoffs are waiting for {self.agent}."
            if len(waiting) > 1:
                ids = ", ".join(s.handoff_id[:12] for s in waiting)
                return f"Several handoffs are waiting ({ids}); call handoff_resume with one handoff_id."
            hid = waiting[0].handoff_id
        received = self.svc.receive(hid, self.agent)
        ack = self.svc.acknowledge(hid, self.agent, self.session_id)
        note = "already acknowledged by this session" if ack.already_acknowledged else "acknowledged"
        return (
            f"{received.briefing}\n\n---\nHandoff {hid} {note} (session {self.session_id}).\n"
            f"Package files: {received.mailbox_path}\n"
            "Next: verify the workspace, then call handoff_start before editing."
        )

    def start(self, handoff_id: str) -> str:
        s = self.svc.start(self._id(handoff_id), self.agent, self.session_id)
        return f"Handoff {s.handoff_id[:12]} is {s.status.value}. You own this project until you complete it."

    def complete(self, handoff_id: str, summary: str) -> str:
        s = self.svc.complete(self._id(handoff_id), self.agent, self.session_id, summary)
        return f"Handoff {s.handoff_id[:12]} is {s.status.value}."

    def verify(self, handoff_id: str) -> str:
        return self.svc.verify(self._id(handoff_id)).model_dump_json(indent=2)

    def project_status(self) -> str:
        st = self.svc.project_status()
        allowed, why = self.svc.edit_allowed(self.agent, self.session_id)
        st["you_may_edit"] = allowed
        if why:
            st["message"] = why
        return json.dumps(st, indent=2)

    # ----------------------------- source side ---------------------------- #
    def checkpoint(self, data: dict[str, Any], trigger: str = "manual") -> str:
        inp = CheckpointInput.model_validate(data)
        s = self.svc.create_handoff(
            inp,
            resolve_agent(self.agent, self.session_id),
            HandoffTrigger(trigger),
            actor=f"agent:{self.agent}",
        )
        pkg = self.svc.get_package(s.handoff_id)
        findings = "\n".join(f"- [{f.severity}] {f.code}: {f.message}" for f in pkg.validation) or "- none"
        return (
            f"Checkpoint saved as handoff {s.handoff_id} ({s.status.value}).\n"
            f"Validation findings:\n{findings}\n\n"
            "Nothing has been sent to another agent. Tell the developer to review and approve it with:\n"
            f"  handoff show {s.handoff_id[:12]}\n  handoff approve {s.handoff_id[:12]} --to <agent>"
        )


def build_server(config: HandoffConfig, agent: str, session_id: str | None = None):
    from mcp.server.fastmcp import FastMCP

    svc = HandoffService(config)
    tools = HandoffTools(svc, agent, session_id)
    mcp = FastMCP(
        "agent-handoff",
        log_level="WARNING",
        instructions=(
            "Developer-approved handoffs between coding agents. Use handoff_resume to load work handed to you, "
            "verify the workspace before editing, then handoff_start / handoff_complete. Use handoff_checkpoint "
            "to save your progress when you are interrupted or asked to hand off; the developer approves it."
        ),
    )

    @mcp.tool()
    def handoff_inbox() -> str:
        """List handoffs delivered to you that are not finished yet."""
        return tools.inbox()

    @mcp.tool()
    def handoff_resume(handoff_id: str | None = None) -> str:
        """Load an approved handoff, compare it with the live workspace, and
        acknowledge it. Returns the briefing and a drift report. Read it fully
        and inspect the real files before changing anything."""
        return tools.resume(handoff_id)

    @mcp.tool()
    def handoff_start(handoff_id: str) -> str:
        """Mark that you are starting work on an acknowledged handoff."""
        return tools.start(handoff_id)

    @mcp.tool()
    def handoff_complete(handoff_id: str, summary: str) -> str:
        """Mark a handoff you started as completed, with a short summary of what you did."""
        return tools.complete(handoff_id, summary)

    @mcp.tool()
    def handoff_verify(handoff_id: str) -> str:
        """Compare a handoff's checkpoint with the current workspace (drift report)."""
        return tools.verify(handoff_id)

    @mcp.tool()
    def handoff_project_status() -> str:
        """Which agent currently owns this project, and whether you may edit it."""
        return tools.project_status()

    @mcp.tool()
    def handoff_checkpoint(
        objective: str,
        summary: str = "",
        original_instructions: str | None = None,
        completed_tasks: list[str] | None = None,
        current_task: str | None = None,
        pending_tasks: list[str] | None = None,
        decisions: list[str] | None = None,
        constraints: list[str] | None = None,
        known_issues: list[str] | None = None,
        dependencies: list[str] | None = None,
        next_steps: list[str] | None = None,
        files_touched: list[str] | None = None,
        trigger: str = "manual",
    ) -> str:
        """Save your current progress as a handoff for the developer to review.
        This does NOT send work to another agent; the developer must approve.
        Be accurate: your claims are checked against git. trigger is one of
        manual, agent_switch, session_interrupted, possible_usage_exhaustion,
        usage_limit (only if the provider actually reported a limit)."""
        data = {
            "objective": objective,
            "summary": summary,
            "original_instructions": original_instructions,
            "completed_tasks": completed_tasks or [],
            "current_task": current_task,
            "pending_tasks": pending_tasks or [],
            "decisions": decisions or [],
            "constraints": constraints or [],
            "known_issues": known_issues or [],
            "dependencies": dependencies or [],
            "next_steps": next_steps or [],
            "files_touched": files_touched or [],
        }
        return tools.checkpoint(data, trigger)

    mcp._handoff_tools = tools  # type: ignore[attr-defined]  # for tests/introspection
    return mcp


def run_stdio(config: HandoffConfig, agent: str) -> None:
    build_server(config, agent).run("stdio")
