import type { AuditEvent, HandoffStatus, HandoffSummary } from "./api";

export type StageState = "done" | "current" | "failed" | "pending";

export interface Stage {
  key: StageKey;
  label: string;
  state: StageState;
  at?: string;
  detail?: string;
}

export type StageKey = "source" | "checkpoint" | "package" | "approval" | "destination" | "ack" | "execution";

const LABELS: Record<StageKey, string> = {
  source: "Source agent",
  checkpoint: "Checkpoint",
  package: "Handoff package",
  approval: "Developer approval",
  destination: "Destination agent",
  ack: "Acknowledgment",
  execution: "Continued execution",
};

const ENDED_BADLY: HandoffStatus[] = ["FAILED", "REJECTED", "CANCELLED"];

/**
 * Derive the seven-stage execution timeline from the audit log.
 *
 * A "reopened" event starts a new attempt, so stages from approval onwards
 * only consider events after the most recent reopen.
 */
export function buildTimeline(summary: HandoffSummary, events: AuditEvent[]): Stage[] {
  const lastReopen = events.map((e) => e.kind).lastIndexOf("reopened");
  const attempt = lastReopen >= 0 ? events.slice(lastReopen + 1) : events;

  const last = (list: AuditEvent[], pred: (e: AuditEvent) => boolean) => [...list].reverse().find(pred);
  const created = events.find((e) => e.kind === "created");
  const checkpoint = last(events, (e) => e.to_status === "CHECKPOINTED");
  const pkg = last(events, (e) => e.to_status === "PENDING_APPROVAL" && e.kind !== "reopened") ?? last(events, (e) => e.to_status === "PENDING_APPROVAL");
  const approved = last(attempt, (e) => e.kind === "approved");
  const rejected = last(attempt, (e) => e.kind === "rejected");
  const dispatched = last(attempt, (e) => e.kind === "dispatched");
  const deliveryErrors = attempt.filter((e) => e.kind === "delivery_error");
  const acked = last(attempt, (e) => e.kind === "acknowledged");
  const started = last(attempt, (e) => e.kind === "started");
  const completed = last(attempt, (e) => e.kind === "completed");

  const dest = summary.destination_agent?.agent;
  const stages: Stage[] = [
    {
      key: "source",
      label: LABELS.source,
      state: created ? "done" : "pending",
      at: created?.at,
      detail: `${summary.source_agent.agent} · trigger: ${summary.trigger.replace(/_/g, " ")}`,
    },
    {
      key: "checkpoint",
      label: LABELS.checkpoint,
      state: checkpoint ? "done" : "pending",
      at: checkpoint?.at,
      detail: checkpoint ? `revision ${summary.checkpoint_revision}` : undefined,
    },
    {
      key: "package",
      label: LABELS.package,
      state: pkg ? "done" : "pending",
      at: pkg?.at,
      detail: pkg ? "validated, secrets redacted" : undefined,
    },
    {
      key: "approval",
      label: LABELS.approval,
      state: approved ? "done" : rejected ? "failed" : "pending",
      at: (approved ?? rejected)?.at,
      detail: approved
        ? `approved by ${approved.actor}${dest ? ` → ${dest}` : ""}`
        : rejected
          ? `rejected by ${rejected.actor}${rejected.detail.reason ? `: ${String(rejected.detail.reason)}` : ""}`
          : undefined,
    },
    {
      key: "destination",
      label: LABELS.destination,
      state: dispatched ? "done" : "pending",
      at: dispatched?.at,
      detail: dispatched
        ? `delivered to ${dest ?? "agent"} mailbox`
        : deliveryErrors.length
          ? `${deliveryErrors.length} failed delivery attempt(s)`
          : undefined,
    },
    {
      key: "ack",
      label: LABELS.ack,
      state: acked ? "done" : "pending",
      at: acked?.at,
      detail: acked ? `session ${String(acked.detail.session_id ?? "?")}` : undefined,
    },
    {
      key: "execution",
      label: LABELS.execution,
      state: completed ? "done" : started ? "current" : "pending",
      at: (completed ?? started)?.at,
      detail: completed
        ? completed.detail.summary
          ? String(completed.detail.summary)
          : "completed"
        : started
          ? "in progress"
          : undefined,
    },
  ];

  // Mark where the flow currently waits, or where it stopped.
  const firstOpen = stages.findIndex((s) => s.state === "pending" || s.state === "current");
  if (ENDED_BADLY.includes(summary.status)) {
    const failedAt = stages.findIndex((s) => s.state === "failed");
    if (failedAt < 0 && firstOpen >= 0) {
      stages[firstOpen] = {
        ...stages[firstOpen],
        state: "failed",
        detail: `${summary.status.toLowerCase()}${summary.status_reason ? `: ${summary.status_reason}` : ""}`,
      };
    }
  } else if (firstOpen >= 0 && stages[firstOpen].state === "pending") {
    stages[firstOpen] = { ...stages[firstOpen], state: "current", detail: stages[firstOpen].detail ?? waitingText(stages[firstOpen].key) };
  }
  return stages;
}

function waitingText(key: StageKey): string {
  switch (key) {
    case "approval":
      return "waiting for your review";
    case "destination":
      return "approved, not yet delivered";
    case "ack":
      return "waiting for the agent to pick it up";
    case "execution":
      return "acknowledged, not started";
    default:
      return "in progress";
  }
}
