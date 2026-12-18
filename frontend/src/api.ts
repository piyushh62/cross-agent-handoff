// Typed client for the local handoff API. Types mirror the Pydantic models in
// src/agent_handoff/models.py; keep them in sync when the schema changes.

export type HandoffStatus =
  | "DRAFT"
  | "CHECKPOINTED"
  | "PENDING_APPROVAL"
  | "APPROVED"
  | "DISPATCHED"
  | "ACKNOWLEDGED"
  | "IN_PROGRESS"
  | "COMPLETED"
  | "FAILED"
  | "REJECTED"
  | "CANCELLED";

export interface AgentRef {
  provider: string;
  agent: string;
  session_id?: string | null;
}

export interface HandoffSummary {
  handoff_id: string;
  project_id: string;
  status: HandoffStatus;
  trigger: string;
  source_agent: AgentRef;
  destination_agent: AgentRef | null;
  objective: string;
  checkpoint_revision: number;
  created_at: string;
  updated_at: string;
  expires_at: string | null;
  status_reason: string | null;
  acknowledged_by: { agent: string; session_id: string; at?: string } | null;
  claimed_by: { agent: string; session_id: string } | null;
  delivery_attempts: number;
  ack_deadline: string | null;
}

export interface TaskItem {
  description: string;
  notes?: string | null;
}

export interface FileChange {
  path: string;
  change_type: string;
  original_path?: string | null;
  sha256?: string | null;
  provenance: "verified" | "reported" | "contradicted";
  sensitive: boolean;
}

export interface Finding {
  code: string;
  severity: "info" | "warning" | "error";
  message: string;
}

export interface HandoffPackage {
  version: number;
  handoff_id: string;
  project_id: string;
  checkpoint_revision: number;
  trigger: string;
  source_agent: AgentRef;
  destination_agent: AgentRef | null;
  continuation_instructions: string | null;
  task: { objective: string; original_instructions?: string | null; summary: string; status: string };
  progress: { completed_tasks: TaskItem[]; pending_tasks: TaskItem[]; current_task: TaskItem | null };
  workspace: {
    working_directory: string;
    is_git_repo: boolean;
    git_branch: string | null;
    head_commit: string | null;
    changes: FileChange[];
    git_diff_reference: {
      path: string;
      sha256: string;
      size_bytes: number;
      truncated: boolean;
      excluded_files: string[];
    } | null;
    captured_at: string;
  };
  decisions: { summary: string; rationale?: string | null }[];
  constraints: string[];
  known_issues: { description: string; error_excerpt?: string | null; attempted_fixes: string[]; resolved: boolean }[];
  test_results: {
    command: string;
    outcome: string;
    summary?: string | null;
    source: "reported" | "executed";
    exit_code?: number | null;
    output_tail?: string | null;
  }[];
  dependencies: string[];
  next_steps: string[];
  validation: Finding[];
  security: { redaction_count: number; redactions_by_kind: Record<string, number>; excluded_files: string[] };
  created_at: string;
  expires_at: string | null;
}

export interface Revision {
  revision: number;
  package_sha256: string;
  created_at: string;
}

export interface Approval {
  id: number;
  handoff_id: string;
  checkpoint_revision: number;
  decision: "approved" | "rejected";
  actor: string;
  destination_agent: AgentRef | null;
  package_sha256: string | null;
  note: string | null;
  at: string;
}

export interface HandoffDetail {
  summary: HandoffSummary;
  package: HandoffPackage;
  revisions: Revision[];
  approvals: Approval[];
}

export interface AuditEvent {
  id: number;
  handoff_id: string;
  at: string;
  actor: string;
  kind: string;
  from_status: HandoffStatus | null;
  to_status: HandoffStatus | null;
  detail: Record<string, unknown>;
}

export interface DriftReport {
  clean: boolean;
  head_changed: boolean;
  branch_changed: boolean;
  changed_since_checkpoint: string[];
  new_changes: string[];
  no_longer_changed: string[];
  messages: string[];
}

export interface AgentStatus {
  agent: string;
  provider: string;
  display_name: string;
  installed: boolean;
  executable: string | null;
  version: string | null;
  capabilities: string[];
  notes: string[];
}

export interface AgentSetup {
  agent: string;
  mcp_command: string[] | null;
  mcp_config_snippet: string | null;
  guard_snippet: string | null;
  notes: string[];
  resume_prompt_example: string;
}

export interface ProjectStatus {
  locked: boolean;
  handoff_id?: string;
  agent?: string;
  status?: HandoffStatus;
  session_id?: string | null;
  acquired_at?: string;
}

export interface UsageLevel {
  project_id: string;
  agent: string;
  window: string;
  used_percentage: number;
  resets_at: string | null;
  session_id: string | null;
  updated_at: string;
}

export type UsageSignal = "limit_reached" | "possible_exhaustion" | "session_interrupted" | "request_failed";

export interface UsageEvent {
  id: number;
  at: string;
  agent: string;
  session_id: string | null;
  signal: UsageSignal;
  reliability: "provider_reported" | "threshold" | "heuristic";
  source: string;
  summary: string;
  handoff_id: string | null;
  action: string | null;
}

export interface UsageSummary {
  levels: UsageLevel[];
  events: UsageEvent[];
  policy: { warn_at_percent: number; auto_checkpoint_on_limit: boolean; nudge_agent: boolean };
}

export class ApiError extends Error {
  constructor(
    public status: number,
    message: string,
  ) {
    super(message);
  }
}

// The developer token lives only in this tab's memory and sessionStorage; it
// is never sent anywhere except this local server.
const TOKEN_KEY = "handoff-approval-token";

export function getToken(): string | null {
  try {
    return sessionStorage.getItem(TOKEN_KEY);
  } catch {
    return null;
  }
}

export function setToken(token: string | null): void {
  try {
    if (token) sessionStorage.setItem(TOKEN_KEY, token);
    else sessionStorage.removeItem(TOKEN_KEY);
  } catch {
    /* storage unavailable: token just won't persist across reloads */
  }
}

async function request<T>(path: string, init: RequestInit = {}, auth = false, tokenOverride?: string): Promise<T> {
  const headers: Record<string, string> = { Accept: "application/json" };
  if (init.body) headers["Content-Type"] = "application/json";
  if (auth) {
    const t = tokenOverride ?? getToken();
    if (t) headers["X-Approval-Token"] = t;
  }
  const res = await fetch(path, { ...init, headers });
  if (!res.ok) {
    let msg = res.statusText;
    try {
      const body = await res.json();
      msg = typeof body.detail === "string" ? body.detail : JSON.stringify(body.detail);
    } catch {
      /* non-JSON error */
    }
    throw new ApiError(res.status, msg);
  }
  if (res.status === 204) return undefined as T;
  const type = res.headers.get("content-type") ?? "";
  return (type.includes("application/json") ? res.json() : res.text()) as Promise<T>;
}

const post = <T>(path: string, body: unknown) =>
  request<T>(path, { method: "POST", body: JSON.stringify(body) }, true);

export const api = {
  health: () => request<{ status: string; project: string }>("/api/health"),
  agents: (refresh = false) => request<AgentStatus[]>(`/api/agents${refresh ? "?refresh=true" : ""}`),
  agentSetup: (agent: string) => request<AgentSetup>(`/api/agents/${encodeURIComponent(agent)}/setup`),
  projectStatus: () => request<ProjectStatus>("/api/project/status"),
  usage: () => request<UsageSummary>("/api/usage?limit=8"),
  checkToken: (token: string) => request<{ ok: boolean }>("/api/auth/check", {}, true, token),

  handoffs: () => request<HandoffSummary[]>("/api/handoffs"),
  handoff: (id: string) => request<HandoffDetail>(`/api/handoffs/${id}`),
  events: (id: string) => request<AuditEvent[]>(`/api/handoffs/${id}/events`),
  verify: (id: string) => request<DriftReport>(`/api/handoffs/${id}/verify`),
  diff: (id: string) => request<string | undefined>(`/api/handoffs/${id}/diff`),
  resumePrompt: (id: string) => request<{ agent: string | null; prompt: string | null }>(`/api/handoffs/${id}/resume-prompt`),

  approve: (id: string, body: { destination_agent: string; continuation_instructions: string | null; reviewed_revision: number }) =>
    post<HandoffSummary>(`/api/handoffs/${id}/approve`, { ...body, dispatch: true }),
  reject: (id: string, reason: string | null) => post<HandoffSummary>(`/api/handoffs/${id}/reject`, { reason }),
  cancel: (id: string, reason: string | null) => post<HandoffSummary>(`/api/handoffs/${id}/cancel`, { reason }),
  dispatch: (id: string) => post<HandoffSummary>(`/api/handoffs/${id}/dispatch`, {}),
  reopen: (id: string) => post<HandoffSummary>(`/api/handoffs/${id}/reopen`, {}),
  fail: (id: string, reason: string) => post<HandoffSummary>(`/api/handoffs/${id}/fail`, { reason }),
};
