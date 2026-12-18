import type { HandoffStatus, HandoffSummary } from "./api";

export const shortId = (id: string) => id.slice(0, 8);

export function timeAgo(iso: string | null | undefined, now: Date = new Date()): string {
  if (!iso) return "—";
  const diff = (now.getTime() - new Date(iso).getTime()) / 1000;
  const future = diff < 0;
  const s = Math.abs(diff);
  const unit =
    s < 60 ? "just now" : s < 3600 ? `${Math.floor(s / 60)}m` : s < 86400 ? `${Math.floor(s / 3600)}h` : `${Math.floor(s / 86400)}d`;
  if (unit === "just now") return unit;
  return future ? `in ${unit}` : `${unit} ago`;
}

export function formatDate(iso: string | null | undefined): string {
  if (!iso) return "—";
  return new Date(iso).toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" });
}

export type Bucket = "pending" | "active" | "completed" | "failed";

export const BUCKETS: { key: Bucket; label: string; statuses: HandoffStatus[] }[] = [
  { key: "pending", label: "Pending", statuses: ["DRAFT", "CHECKPOINTED", "PENDING_APPROVAL"] },
  { key: "active", label: "In flight", statuses: ["APPROVED", "DISPATCHED", "ACKNOWLEDGED", "IN_PROGRESS"] },
  { key: "completed", label: "Completed", statuses: ["COMPLETED"] },
  { key: "failed", label: "Failed & closed", statuses: ["FAILED", "REJECTED", "CANCELLED"] },
];

export function bucketOf(status: HandoffStatus): Bucket {
  return BUCKETS.find((b) => b.statuses.includes(status))!.key;
}

export function countByBucket(rows: HandoffSummary[]): Record<Bucket, number> {
  const out: Record<Bucket, number> = { pending: 0, active: 0, completed: 0, failed: 0 };
  for (const r of rows) out[bucketOf(r.status)] += 1;
  return out;
}

export const STATUS_TONE: Record<HandoffStatus, "neutral" | "attention" | "info" | "success" | "danger"> = {
  DRAFT: "neutral",
  CHECKPOINTED: "neutral",
  PENDING_APPROVAL: "attention",
  APPROVED: "info",
  DISPATCHED: "info",
  ACKNOWLEDGED: "info",
  IN_PROGRESS: "info",
  COMPLETED: "success",
  FAILED: "danger",
  REJECTED: "danger",
  CANCELLED: "neutral",
};

export const statusLabel = (s: HandoffStatus) => s.replace(/_/g, " ").toLowerCase();

/** Per-agent activity derived from handoffs: current session/task and last activity. */
export function agentActivity(agent: string, rows: HandoffSummary[]) {
  const involved = rows.filter((r) => r.source_agent.agent === agent || r.destination_agent?.agent === agent);
  const active = rows.find(
    (r) => r.destination_agent?.agent === agent && (r.status === "ACKNOWLEDGED" || r.status === "IN_PROGRESS"),
  );
  const lastActivity = involved.map((r) => r.updated_at).sort().at(-1) ?? null;
  return {
    active,
    session: active?.claimed_by?.session_id ?? active?.acknowledged_by?.session_id ?? null,
    lastActivity,
    handoffCount: involved.length,
  };
}

// --------------------------------------------------------------------------
// Usage monitoring
// --------------------------------------------------------------------------

export function windowLabel(window: string): string {
  return ({ five_hour: "5-hour", seven_day: "7-day", spend_limit: "Spend" } as Record<string, string>)[window] ?? window;
}

/** Tone for a usage bar: attention at the warning threshold, danger at 100%. */
export function usageTone(pct: number, warnAt: number): "success" | "attention" | "danger" {
  if (pct >= 100) return "danger";
  if (pct >= warnAt) return "attention";
  return "success";
}

export const SIGNAL_INFO: Record<string, { label: string; tone: string }> = {
  limit_reached: { label: "Limit reached", tone: "danger" },
  possible_exhaustion: { label: "Possibly near limit", tone: "attention" },
  session_interrupted: { label: "Session interrupted", tone: "neutral" },
  request_failed: { label: "Request failed", tone: "neutral" },
};

export const RELIABILITY_LABEL: Record<string, string> = {
  provider_reported: "reported by provider",
  threshold: "usage threshold",
  heuristic: "guess from error text",
};

export const ACTION_LABEL: Record<string, string> = {
  auto_checkpoint: "checkpoint prepared",
  refreshed_checkpoint: "checkpoint refreshed",
  agent_reminded: "agent reminded",
  notified: "recorded",
  recorded: "recorded",
};

export function actionLabel(action: string | null): string {
  if (!action) return "recorded";
  if (action.startsWith("checkpoint_failed")) return "checkpoint failed";
  return ACTION_LABEL[action] ?? action;
}
