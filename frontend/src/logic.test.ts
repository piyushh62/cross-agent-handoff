import { describe, expect, it } from "vitest";
import type { AuditEvent, HandoffStatus, HandoffSummary } from "./api";
import { actionLabel, agentActivity, bucketOf, countByBucket, timeAgo, usageTone, windowLabel } from "./format";
import { buildTimeline } from "./timeline";

let nextId = 1;
const ev = (kind: string, to: HandoffStatus | null = null, detail: Record<string, unknown> = {}): AuditEvent => ({
  id: nextId++,
  handoff_id: "h",
  at: `2026-12-16T12:00:${String(nextId).padStart(2, "0")}Z`,
  actor: kind === "approved" || kind === "rejected" ? "developer:ui" : "system",
  kind,
  from_status: null,
  to_status: to,
  detail,
});

const summary = (status: HandoffStatus, over: Partial<HandoffSummary> = {}): HandoffSummary => ({
  handoff_id: "h",
  project_id: "p",
  status,
  trigger: "usage_limit",
  source_agent: { provider: "anthropic", agent: "claude-code" },
  destination_agent: { provider: "openai", agent: "codex" },
  objective: "x",
  checkpoint_revision: 1,
  created_at: "2026-12-16T12:00:00Z",
  updated_at: "2026-12-16T12:00:00Z",
  expires_at: null,
  status_reason: null,
  acknowledged_by: null,
  claimed_by: null,
  delivery_attempts: 0,
  ack_deadline: null,
  ...over,
});

const base = () => [ev("created", "DRAFT"), ev("status_change", "CHECKPOINTED"), ev("status_change", "PENDING_APPROVAL")];
const states = (s: ReturnType<typeof buildTimeline>) => s.map((x) => x.state);

describe("buildTimeline", () => {
  it("waits on developer approval after checkpointing", () => {
    const t = buildTimeline(summary("PENDING_APPROVAL", { destination_agent: null }), base());
    expect(states(t)).toEqual(["done", "done", "done", "current", "pending", "pending", "pending"]);
    expect(t[3].detail).toBe("waiting for your review");
  });

  it("shows a full successful run", () => {
    const events = [
      ...base(),
      ev("approved", "APPROVED"),
      ev("dispatched", "DISPATCHED"),
      ev("acknowledged", "ACKNOWLEDGED", { session_id: "cx1" }),
      ev("started", "IN_PROGRESS"),
      ev("completed", "COMPLETED", { summary: "refill done" }),
    ];
    const t = buildTimeline(summary("COMPLETED"), events);
    expect(states(t).every((s) => s === "done")).toBe(true);
    expect(t[5].detail).toBe("session cx1");
    expect(t[6].detail).toBe("refill done");
  });

  it("marks rejection at the approval stage", () => {
    const t = buildTimeline(summary("REJECTED"), [...base(), ev("rejected", "REJECTED", { reason: "wrong approach" })]);
    expect(t[3].state).toBe("failed");
    expect(t[3].detail).toContain("wrong approach");
  });

  it("marks an ack timeout at the acknowledgment stage", () => {
    const events = [...base(), ev("approved", "APPROVED"), ev("dispatched", "DISPATCHED"), ev("expired", "FAILED")];
    const t = buildTimeline(summary("FAILED", { status_reason: "not acknowledged in time" }), events);
    expect(t[5].state).toBe("failed");
    expect(t[5].detail).toContain("not acknowledged in time");
  });

  it("starts a fresh attempt after reopen", () => {
    const events = [
      ...base(),
      ev("approved", "APPROVED"),
      ev("dispatched", "DISPATCHED"),
      ev("expired", "FAILED"),
      ev("reopened", "PENDING_APPROVAL"),
    ];
    const t = buildTimeline(summary("PENDING_APPROVAL", { destination_agent: null }), events);
    expect(states(t)).toEqual(["done", "done", "done", "current", "pending", "pending", "pending"]);
  });

  it("reports failed delivery attempts", () => {
    const events = [...base(), ev("approved", "APPROVED"), ev("delivery_error", null, { error: "disk full" })];
    const t = buildTimeline(summary("APPROVED"), events);
    expect(t[4].state).toBe("current");
    expect(t[4].detail).toBe("1 failed delivery attempt(s)");
  });
});

describe("format helpers", () => {
  it("buckets statuses", () => {
    expect(bucketOf("PENDING_APPROVAL")).toBe("pending");
    expect(bucketOf("IN_PROGRESS")).toBe("active");
    expect(bucketOf("CANCELLED")).toBe("failed");
    expect(countByBucket([summary("COMPLETED"), summary("FAILED"), summary("DISPATCHED")])).toEqual({
      pending: 0,
      active: 1,
      completed: 1,
      failed: 1,
    });
  });

  it("formats relative times", () => {
    const now = new Date("2026-12-16T12:00:00Z");
    expect(timeAgo("2026-12-16T11:58:00Z", now)).toBe("2m ago");
    expect(timeAgo("2026-12-17T14:00:00Z", now)).toBe("in 1d");
    expect(timeAgo(null, now)).toBe("—");
  });

  it("derives agent activity", () => {
    const rows = [
      summary("IN_PROGRESS", { claimed_by: { agent: "codex", session_id: "cx1" }, updated_at: "2026-12-16T13:00:00Z" }),
      summary("COMPLETED", { updated_at: "2026-12-16T10:00:00Z" }),
    ];
    const a = agentActivity("codex", rows);
    expect(a.session).toBe("cx1");
    expect(a.lastActivity).toBe("2026-12-16T13:00:00Z");
    expect(agentActivity("claude-code", rows).active).toBeUndefined();
  });
});

describe("usage helpers", () => {
  it("colours usage by the warning threshold", () => {
    expect(usageTone(40, 85)).toBe("success");
    expect(usageTone(85, 85)).toBe("attention");
    expect(usageTone(104, 85)).toBe("danger");
  });

  it("labels windows and actions", () => {
    expect(windowLabel("five_hour")).toBe("5-hour");
    expect(windowLabel("custom")).toBe("custom");
    expect(actionLabel("auto_checkpoint")).toBe("checkpoint prepared");
    expect(actionLabel("checkpoint_failed: boom")).toBe("checkpoint failed");
    expect(actionLabel(null)).toBe("recorded");
  });
});
