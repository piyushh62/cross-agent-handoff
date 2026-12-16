"""Usage monitoring: normalize provider signals and react to them.

Only documented signals are used:

* Claude Code ``StopFailure`` hook: ``error`` is a documented error type.
  ``rate_limit`` is a provider-reported limit event; other values (server
  errors, billing, auth, ...) are session interruptions.
* Claude Code status line JSON: ``rate_limits.<window>.used_percentage`` and
  ``resets_at`` (Pro/Max/Ultra, or a gateway spend limit). Crossing the
  warning threshold is *possible* exhaustion, never "limit reached".
* Codex ``PostModelRequest`` hook: ``status`` plus a free-text ``error``. No
  structured limit signal is documented, so at most a *possible* exhaustion,
  marked ``heuristic``.
* Codex ``Interrupt`` hook: session interruption.
* ``UserPromptSubmit`` / ``Stop`` hooks (both agents): the user's prompt and
  the agent's last message, kept locally (redacted) so an automatic
  checkpoint has an objective and a last known state.

Nothing here claims a usage limit unless the provider reported one, and
nothing here hands work to another agent: an automatic checkpoint is a
normal handoff waiting for developer approval.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from .models import AgentRef, CheckpointInput, HandoffPackage, HandoffTrigger


class UsageSignal(StrEnum):
    LIMIT_REACHED = "limit_reached"  # provider reported a limit (e.g. Claude Code rate_limit)
    POSSIBLE_EXHAUSTION = "possible_exhaustion"  # threshold crossed or heuristic match
    SESSION_INTERRUPTED = "session_interrupted"  # API error or user interrupt
    REQUEST_FAILED = "request_failed"  # a single model request failed (informational)


class Reliability(StrEnum):
    PROVIDER_REPORTED = "provider_reported"  # structured field from a documented interface
    THRESHOLD = "threshold"  # documented usage level crossed our threshold
    HEURISTIC = "heuristic"  # inferred from free text; may be wrong


TRIGGER_FOR_SIGNAL: dict[UsageSignal, HandoffTrigger] = {
    UsageSignal.LIMIT_REACHED: HandoffTrigger.USAGE_LIMIT,
    UsageSignal.POSSIBLE_EXHAUSTION: HandoffTrigger.POSSIBLE_USAGE_EXHAUSTION,
    UsageSignal.SESSION_INTERRUPTED: HandoffTrigger.SESSION_INTERRUPTED,
}


class UsageEvent(BaseModel):
    agent: str
    session_id: str | None = None
    signal: UsageSignal
    reliability: Reliability
    source: str = Field(description="e.g. 'claude-code:StopFailure'")
    summary: str
    detail: dict[str, Any] = Field(default_factory=dict)
    dedupe_key: str | None = None


class UsageLevel(BaseModel):
    agent: str
    window: str  # five_hour | seven_day | spend_limit
    used_percentage: float
    resets_at: datetime | None = None
    session_id: str | None = None


@dataclass
class MonitorPolicy:
    """What to do about each signal. Loaded from .agent-handoff/config.json
    (``{"monitoring": {...}}``) when present."""

    warn_at_percent: float = 85.0
    auto_checkpoint_on_limit: bool = True
    auto_checkpoint_on_possible_exhaustion: bool = False
    auto_checkpoint_on_interruption: bool = False
    nudge_agent: bool = True  # remind the agent (Claude Code) to checkpoint near the limit

    @classmethod
    def load(cls, home: Path) -> MonitorPolicy:
        path = home / "config.json"
        try:
            data = json.loads(path.read_text(encoding="utf-8")).get("monitoring", {})
        except (FileNotFoundError, ValueError, AttributeError):
            return cls()
        known = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        return cls(**known)

    def auto_checkpoint(self, signal: UsageSignal) -> bool:
        return {
            UsageSignal.LIMIT_REACHED: self.auto_checkpoint_on_limit,
            UsageSignal.POSSIBLE_EXHAUSTION: self.auto_checkpoint_on_possible_exhaustion,
            UsageSignal.SESSION_INTERRUPTED: self.auto_checkpoint_on_interruption,
        }.get(signal, False)


# --------------------------------------------------------------------------- #
# Normalizers (pure functions over documented payloads)
# --------------------------------------------------------------------------- #

_CLAUDE_INTERRUPTING_ERRORS = {
    "authentication_failed",
    "oauth_org_not_allowed",
    "account_on_hold",
    "billing_error",
    "invalid_request",
    "model_not_found",
    "server_error",
    "max_output_tokens",
    "cloud_credential_error",
    "unknown",
}


def normalize_claude_stop_failure(payload: dict[str, Any]) -> UsageEvent:
    """Claude Code ``StopFailure`` hook input -> UsageEvent."""
    error = str(payload.get("error") or "unknown")
    details = payload.get("error_details")
    session = payload.get("session_id")
    if error == "rate_limit":
        return UsageEvent(
            agent="claude-code",
            session_id=session,
            signal=UsageSignal.LIMIT_REACHED,
            reliability=Reliability.PROVIDER_REPORTED,
            source="claude-code:StopFailure",
            summary="Claude Code reported a rate limit; the turn ended before finishing.",
            detail={"error": error, "error_details": details, "message": str(payload.get("last_assistant_message") or "")[:500]},
        )
    label = error if error in _CLAUDE_INTERRUPTING_ERRORS else "unknown"
    return UsageEvent(
        agent="claude-code",
        session_id=session,
        signal=UsageSignal.SESSION_INTERRUPTED,
        reliability=Reliability.PROVIDER_REPORTED,
        source="claude-code:StopFailure",
        summary=f"Claude Code turn ended on an API error ({label.replace('_', ' ')}).",
        detail={"error": error, "error_details": details},
    )


def parse_claude_rate_limits(payload: dict[str, Any], agent: str = "claude-code") -> list[UsageLevel]:
    """Status line JSON -> usage levels. Missing windows are simply absent."""
    limits = payload.get("rate_limits") or {}
    out: list[UsageLevel] = []
    if not isinstance(limits, dict):
        return out
    for window, info in limits.items():
        if not isinstance(info, dict) or not isinstance(info.get("used_percentage"), (int, float)):
            continue
        resets = info.get("resets_at")
        out.append(
            UsageLevel(
                agent=agent,
                window=str(window),
                used_percentage=float(info["used_percentage"]),
                resets_at=datetime.fromtimestamp(resets, UTC) if isinstance(resets, (int, float)) else None,
                session_id=payload.get("session_id"),
            )
        )
    return out


def threshold_events(levels: list[UsageLevel], warn_at: float) -> list[UsageEvent]:
    """One POSSIBLE_EXHAUSTION event per window crossing (deduplicated per
    reset period, so a status line refresh doesn't create repeats)."""
    events = []
    for lv in levels:
        if lv.used_percentage < warn_at:
            continue
        reset_key = lv.resets_at.isoformat() if lv.resets_at else "unknown"
        events.append(
            UsageEvent(
                agent=lv.agent,
                session_id=lv.session_id,
                signal=UsageSignal.POSSIBLE_EXHAUSTION,
                reliability=Reliability.THRESHOLD,
                source=f"{lv.agent}:statusline",
                summary=f"{_window_label(lv.window)} usage is at {lv.used_percentage:.0f}% (warning at {warn_at:.0f}%).",
                detail={"window": lv.window, "used_percentage": lv.used_percentage, "resets_at": reset_key},
                dedupe_key=f"{lv.agent}:threshold:{lv.window}:{reset_key}",
            )
        )
    return events


_LIMIT_TEXT = re.compile(r"(?i)rate[ _-]?limit|usage[ _-]?limit|quota|too many requests|\b429\b")


def normalize_codex_post_model_request(payload: dict[str, Any]) -> UsageEvent | None:
    """Codex ``PostModelRequest`` hook input -> UsageEvent (only for failures).

    Codex documents only a free-text ``error`` here, so a limit-looking
    message is reported as *possible* exhaustion with HEURISTIC reliability."""
    if payload.get("status") != "failed":
        return None
    message = str(payload.get("error") or "")
    session = payload.get("session_id")
    base = {"status": "failed", "error": message[:500], "turn_id": payload.get("turn_id")}
    if _LIMIT_TEXT.search(message):
        return UsageEvent(
            agent="codex",
            session_id=session,
            signal=UsageSignal.POSSIBLE_EXHAUSTION,
            reliability=Reliability.HEURISTIC,
            source="codex:PostModelRequest",
            summary="A Codex model request failed with a message that mentions a limit (not confirmed by a structured signal).",
            detail=base,
        )
    return UsageEvent(
        agent="codex",
        session_id=session,
        signal=UsageSignal.REQUEST_FAILED,
        reliability=Reliability.PROVIDER_REPORTED,
        source="codex:PostModelRequest",
        summary="A Codex model request failed.",
        detail=base,
    )


def normalize_codex_interrupt(payload: dict[str, Any]) -> UsageEvent:
    return UsageEvent(
        agent="codex",
        session_id=payload.get("session_id"),
        signal=UsageSignal.SESSION_INTERRUPTED,
        reliability=Reliability.PROVIDER_REPORTED,
        source="codex:Interrupt",
        summary="The Codex turn was interrupted.",
        detail={"turn_id": payload.get("turn_id")},
    )


def _window_label(window: str) -> str:
    return {"five_hour": "5-hour", "seven_day": "7-day", "spend_limit": "Spend-limit"}.get(window, window)


# --------------------------------------------------------------------------- #
# Checkpoint inputs for automatic preparation
# --------------------------------------------------------------------------- #


def input_from_package(pkg: HandoffPackage) -> CheckpointInput:
    """Rebuild the agent's input from a stored package (used to refresh the
    workspace snapshot of an existing checkpoint)."""
    files = [c.path for c in pkg.workspace.changes if c.provenance.value != "verified"]
    return CheckpointInput(
        objective=pkg.task.objective,
        original_instructions=pkg.task.original_instructions,
        summary=pkg.task.summary,
        status=pkg.task.status,
        completed_tasks=pkg.progress.completed_tasks,
        pending_tasks=pkg.progress.pending_tasks,
        current_task=pkg.progress.current_task,
        decisions=pkg.decisions,
        constraints=pkg.constraints,
        known_issues=pkg.known_issues,
        test_results=[
            {"command": t.command, "outcome": t.outcome, "summary": t.summary}
            for t in pkg.test_results
            if t.source == "reported"
        ],
        dependencies=pkg.dependencies,
        next_steps=pkg.next_steps,
        files_touched=files,
    )


def automatic_input(agent: AgentRef, event: UsageEvent, context: dict[str, Any] | None) -> CheckpointInput:
    """A checkpoint written by the system, from what is reliably known: the
    session's first prompt, the agent's last message, and (added later by
    the service) the real workspace state. Clearly labelled as such."""
    ctx = context or {}
    first = (ctx.get("first_prompt") or "").strip()
    last_prompt = (ctx.get("last_prompt") or "").strip()
    last_msg = (ctx.get("last_agent_message") or "").strip()
    objective = first.splitlines()[0][:300] if first else f"Continue the interrupted {agent.agent} session"
    summary = [f"Automatic checkpoint written by the handoff system, not by {agent.agent}: {event.summary}"]
    if last_msg:
        summary.append(f"Last message from {agent.agent} before it stopped:\n{last_msg[:3000]}")
    instructions = first or None
    if last_prompt and last_prompt != first:
        instructions = f"{first}\n\nMost recent request:\n{last_prompt}" if first else last_prompt
    return CheckpointInput(
        objective=objective,
        original_instructions=instructions,
        summary="\n\n".join(summary),
        status="interrupted",
        next_steps=[
            "Read the diff and the modified files to work out what was already done",
            "Compare against the original instructions to find what remains",
            "Confirm your plan with the developer if the remaining work is unclear",
        ],
    )
