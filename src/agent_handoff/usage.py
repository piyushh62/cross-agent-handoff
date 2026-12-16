"""Reacting to usage signals: record, notify, prepare checkpoints, remind.

The flow for Claude Code (the agent with documented limit signals):

1. Status line refreshes report usage levels. Crossing the warning threshold
   records a POSSIBLE_EXHAUSTION event (once per window reset).
2. On the next prompt, a ``UserPromptSubmit`` hook reminds Claude, once, to
   save a checkpoint while it still can.
3. If the provider then reports ``rate_limit`` (``StopFailure``), the system
   refreshes that checkpoint against the current workspace, or, if the
   agent never wrote one, prepares an automatic checkpoint from the git
   state, the session's prompts and the agent's last message.

Every resulting handoff waits in PENDING_APPROVAL. Nothing is delivered
without the developer.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from .agents import resolve_agent
from .models import Finding, HandoffSummary
from .monitoring import (
    TRIGGER_FOR_SIGNAL,
    MonitorPolicy,
    UsageEvent,
    UsageLevel,
    UsageSignal,
    automatic_input,
    input_from_package,
    threshold_events,
)
from .service import HandoffService
from .state import HandoffStatus

ACTOR = "system:usage-monitor"
REUSE_PENDING_WITHIN = timedelta(hours=6)
MAX_CONTEXT_CHARS = 4000


@dataclass
class Outcome:
    event_id: int | None
    action: str  # duplicate | recorded | notified | auto_checkpoint | refreshed_checkpoint | checkpoint_failed
    handoff_id: str | None = None


class UsageMonitor:
    def __init__(self, svc: HandoffService, policy: MonitorPolicy | None = None):
        self.svc = svc
        self.policy = policy or MonitorPolicy.load(svc.config.home)

    # ------------------------------------------------------------------ #
    # Signals
    # ------------------------------------------------------------------ #
    def handle(self, event: UsageEvent) -> Outcome:
        """Record a normalized event and apply the policy."""
        with self.svc.store.tx() as c:
            event_id = self.svc.store.add_usage_event(
                c,
                project_id=self.svc.project_id,
                agent=event.agent,
                session_id=event.session_id,
                signal=str(event.signal),
                reliability=str(event.reliability),
                source=event.source,
                summary=self.svc.redactor.redact(event.summary).text,
                detail=self.svc.redactor.redact_obj(event.detail)[0],
                dedupe_key=event.dedupe_key,
                action="recorded",
            )
        if event_id is None:
            return Outcome(None, "duplicate")

        action, handoff_id = "recorded", None
        if event.signal in TRIGGER_FOR_SIGNAL:
            action = "notified"  # visible in `handoff usage`, the dashboard and the status line
            if self.policy.auto_checkpoint(event.signal):
                try:
                    action, handoff_id = self.prepare_checkpoint(event)
                except Exception as e:  # never let a hook crash the agent's session
                    action = "checkpoint_failed"
                    with self.svc.store.tx() as c:
                        self.svc.store.set_usage_event_outcome(c, event_id, f"checkpoint_failed: {e}"[:64], None)
                    return Outcome(event_id, action)
        with self.svc.store.tx() as c:
            self.svc.store.set_usage_event_outcome(c, event_id, action, handoff_id)
        return Outcome(event_id, action, handoff_id)

    def record_levels(self, levels: list[UsageLevel]) -> list[Outcome]:
        with self.svc.store.tx() as c:
            for lv in levels:
                self.svc.store.upsert_usage_level(c, self.svc.project_id, **lv.model_dump())
        return [o for o in (self.handle(e) for e in threshold_events(levels, self.policy.warn_at_percent)) if o.event_id]

    # ------------------------------------------------------------------ #
    # Checkpoint preparation
    # ------------------------------------------------------------------ #
    def prepare_checkpoint(self, event: UsageEvent) -> tuple[str, str]:
        trigger = TRIGGER_FOR_SIGNAL[event.signal]
        finding = Finding(
            code="USAGE_SIGNAL",
            severity="warning" if event.signal == UsageSignal.LIMIT_REACHED else "info",
            message=f"{event.summary} (source: {event.source}, {event.reliability.value.replace('_', ' ')})",
        )
        existing = self._reusable_pending(event.agent, event.session_id)
        if existing:
            # The agent already saved its own checkpoint (e.g. after the
            # reminder): keep its words, refresh the workspace state.
            pkg = self.svc.get_package(existing.handoff_id)
            s = self.svc.recheckpoint(
                existing.handoff_id,
                input_from_package(pkg),
                actor=ACTOR,
                trigger=trigger,
                extra_findings=[finding],
            )
            return "refreshed_checkpoint", s.handoff_id

        with self.svc.store.tx() as c:
            ctx = self.svc.store.get_session_context(c, self.svc.project_id, event.agent, event.session_id)
        source = resolve_agent(event.agent, event.session_id)
        auto = Finding(
            code="AUTO_CHECKPOINT",
            severity="warning",
            message=f"Written by the handoff system because {event.agent} could not write its own summary. "
            "Progress and remaining work are inferred from git and the session's prompts; review carefully.",
        )
        s = self.svc.create_handoff(
            automatic_input(source, event, ctx),
            source,
            trigger,
            actor=ACTOR,
            extra_findings=[auto, finding],
        )
        return "auto_checkpoint", s.handoff_id

    def _reusable_pending(self, agent: str, session_id: str | None) -> HandoffSummary | None:
        pending = [
            h for h in self.svc.list_handoffs([HandoffStatus.PENDING_APPROVAL]) if h.source_agent.agent == agent
        ]
        if session_id:
            same = [h for h in pending if h.source_agent.session_id == session_id]
            if same:
                return same[0]
        # MCP/CLI checkpoints may carry a different session id than hooks do;
        # a recent pending checkpoint from the same agent is the same task.
        recent = [h for h in pending if self.svc.now() - h.created_at <= REUSE_PENDING_WITHIN]
        return recent[0] if recent else None

    # ------------------------------------------------------------------ #
    # Session context (prompts, last agent message)
    # ------------------------------------------------------------------ #
    def record_prompt(self, agent: str, session_id: str, prompt: str) -> None:
        if not prompt.strip():
            return
        text = self.svc.redactor.redact(prompt[:MAX_CONTEXT_CHARS]).text
        with self.svc.store.tx() as c:
            self.svc.store.update_session_context(c, self.svc.project_id, agent, session_id, last_prompt=text)

    def record_agent_message(self, agent: str, session_id: str, message: str) -> None:
        if not message.strip():
            return
        text = self.svc.redactor.redact(message[-MAX_CONTEXT_CHARS:]).text
        with self.svc.store.tx() as c:
            self.svc.store.update_session_context(c, self.svc.project_id, agent, session_id, last_agent_message=text)

    # ------------------------------------------------------------------ #
    # Reminder for the agent
    # ------------------------------------------------------------------ #
    def reminder_for(self, agent: str) -> str | None:
        """Text to add to the agent's context once per window crossing, if
        usage is near the limit and the agent hasn't checkpointed since."""
        if not self.policy.nudge_agent:
            return None
        now = self.svc.now()
        with self.svc.store.tx() as c:
            levels = [
                lv
                for lv in self.svc.store.list_usage_levels(c, self.svc.project_id)
                if lv["agent"] == agent
                and lv["used_percentage"] >= self.policy.warn_at_percent
                and (lv["resets_at"] is None or lv["resets_at"] > now)
            ]
        if not levels:
            return None
        recent_own = [
            h
            for h in self.svc.list_handoffs([HandoffStatus.PENDING_APPROVAL])
            if h.source_agent.agent == agent and now - h.created_at <= REUSE_PENDING_WITHIN
        ]
        if recent_own:
            return None  # a checkpoint is already waiting; a limit will refresh it
        lv = max(levels, key=lambda x: x["used_percentage"])
        reset_key = lv["resets_at"].isoformat() if lv["resets_at"] else "unknown"
        key = f"{agent}:reminder:{lv['window']}:{reset_key}"
        with self.svc.store.tx() as c:
            if self.svc.store.has_usage_event(c, key):
                return None
            self.svc.store.add_usage_event(
                c,
                project_id=self.svc.project_id,
                agent=agent,
                signal=str(UsageSignal.POSSIBLE_EXHAUSTION),
                reliability="threshold",
                source=f"{agent}:reminder",
                summary=f"Reminded {agent} to save a checkpoint.",
                detail={"window": lv["window"], "used_percentage": lv["used_percentage"]},
                dedupe_key=key,
                action="agent_reminded",
            )
        resets = f", resets {lv['resets_at']:%Y-%m-%d %H:%M} UTC" if lv["resets_at"] else ""
        window = {"five_hour": "5-hour", "seven_day": "7-day", "spend_limit": "spend"}.get(lv["window"], lv["window"])
        return (
            f"[handoff system] Your {window} usage is at {lv['used_percentage']:.0f}%{resets}. "
            "If the limit is reached mid-task, work in progress can be lost. Before continuing, save a checkpoint "
            "with the `handoff_checkpoint` MCP tool (or `handoff checkpoint --agent "
            f"{agent} --from <file>`): objective, what is done, what remains, decisions, known issues, next steps. "
            "This does not hand off the task; the developer decides. Then continue with the user's request."
        )

    # ------------------------------------------------------------------ #
    # Status line
    # ------------------------------------------------------------------ #
    def status_line(self, agent: str, levels: list[UsageLevel]) -> str:
        parts: list[str] = []
        for lv in sorted(levels, key=lambda x: x.window):
            label = {"five_hour": "5h", "seven_day": "7d", "spend_limit": "spend"}.get(lv.window, lv.window)
            warn = "⚠ " if lv.used_percentage >= self.policy.warn_at_percent else ""
            parts.append(f"{warn}{label} {lv.used_percentage:.0f}%")
        pending = len(self.svc.list_handoffs([HandoffStatus.PENDING_APPROVAL]))
        if pending:
            parts.append(f"{pending} handoff{'s' if pending > 1 else ''} to review")
        owner = self.svc.project_status()
        if owner.get("locked") and owner.get("agent") != agent:
            parts.append(f"🔒 {owner['agent']} owns project")
        return " · ".join(parts)

    def summary(self, limit: int = 50) -> dict[str, Any]:
        with self.svc.store.tx() as c:
            return {
                "levels": self.svc.store.list_usage_levels(c, self.svc.project_id),
                "events": self.svc.store.list_usage_events(c, self.svc.project_id, limit),
                "policy": self.policy.__dict__,
            }
