import { useEffect, useMemo, useState } from "react";
import {
  api,
  ApiError,
  type AgentStatus,
  type AuditEvent,
  type HandoffDetail as Detail,
  type HandoffPackage,
  type HandoffSummary,
} from "../api";
import { formatDate, shortId, timeAgo } from "../format";
import { usePoll } from "../hooks";
import { buildTimeline } from "../timeline";
import { Timeline } from "../components/Timeline";
import { useToken } from "../components/Token";
import { Card, Chip, Code, CopyButton, Empty, ErrorNote, Field, JsonView, StatusBadge, Tabs } from "../components/ui";

type Tab = "review" | "timeline" | "inspector";

export function HandoffDetail({ id, initialTab }: { id: string; initialTab?: string }) {
  const [tab, setTab] = useState<Tab>((["review", "timeline", "inspector"].includes(initialTab ?? "") ? initialTab : "review") as Tab);
  const detail = usePoll(() => api.handoff(id), [id]);
  const events = usePoll(() => api.events(id), [id]);
  const d = detail.data;
  const stages = useMemo(() => (d && events.data ? buildTimeline(d.summary, events.data) : []), [d, events.data]);

  if (detail.error && !d) {
    return (
      <div className="page">
        <a href="#/handoffs" className="back">
          ← Handoff Center
        </a>
        <ErrorNote error={detail.error} />
      </div>
    );
  }
  if (!d) return <div className="page"><Empty>Loading handoff…</Empty></div>;

  const reload = () => {
    void detail.reload();
    void events.reload();
  };
  const s = d.summary;
  return (
    <div className="page">
      <a href="#/handoffs" className="back">
        ← Handoff Center
      </a>
      <header className="page-head detail-head">
        <div>
          <div className="row gap-sm wrap">
            <StatusBadge status={s.status} />
            <span className="mono muted">{s.handoff_id}</span>
            <CopyButton text={s.handoff_id} label="Copy id" />
          </div>
          <h1>{s.objective}</h1>
          <p className="muted">
            {s.source_agent.agent} → {s.destination_agent?.agent ?? "destination not chosen"} · created {timeAgo(s.created_at)} · revision{" "}
            {s.checkpoint_revision}
            {s.status_reason ? ` · ${s.status_reason}` : ""}
          </p>
        </div>
      </header>
      {stages.length > 0 && <Timeline stages={stages} compact />}
      <Tabs<Tab>
        value={tab}
        onChange={setTab}
        tabs={[
          { key: "review", label: "Review" },
          { key: "timeline", label: "Timeline" },
          { key: "inspector", label: "Technical inspector" },
        ]}
      />
      {tab === "review" && (
        <div className="split">
          <ReviewContent pkg={d.package} summary={s} />
          <aside className="side">
            <DecisionPanel detail={d} events={events.data ?? []} onChanged={reload} />
          </aside>
        </div>
      )}
      {tab === "timeline" && (
        <Card title="Execution timeline">
          <Timeline stages={stages} />
        </Card>
      )}
      {tab === "inspector" && <Inspector detail={d} events={events.data ?? []} />}
    </div>
  );
}

// --------------------------------------------------------------------------- //
// Review (readable view)
// --------------------------------------------------------------------------- //

function ReviewContent({ pkg, summary }: { pkg: HandoffPackage; summary: HandoffSummary }) {
  const ws = pkg.workspace;
  const findings = pkg.validation.filter((f) => f.severity !== "info");
  return (
    <div className="stack">
      {findings.length > 0 && (
        <div className="note tone-attention">
          <strong>Check before approving</strong>
          <ul>
            {findings.map((f, i) => (
              <li key={i}>
                <span className="mono small">{f.code}</span> {f.message}
              </li>
            ))}
          </ul>
        </div>
      )}

      <Card title="Task">
        <p className="lead">{pkg.task.objective}</p>
        {pkg.task.summary && <p>{pkg.task.summary}</p>}
        {pkg.task.original_instructions && (
          <details>
            <summary>Original instructions</summary>
            <p className="pre-wrap">{pkg.task.original_instructions}</p>
          </details>
        )}
        <div className="chips">
          <Chip>status at checkpoint: {pkg.task.status.replace(/_/g, " ")}</Chip>
          <Chip tone={pkg.trigger === "usage_limit" ? "attention" : "neutral"}>trigger: {pkg.trigger.replace(/_/g, " ")}</Chip>
          <Chip>source: {pkg.source_agent.agent}</Chip>
        </div>
      </Card>

      {pkg.continuation_instructions && (
        <Card title="Your instructions to the next agent">
          <p className="pre-wrap">{pkg.continuation_instructions}</p>
        </Card>
      )}

      <div className="grid-2">
        <Card title={`Completed (${pkg.progress.completed_tasks.length})`}>
          <TaskList items={pkg.progress.completed_tasks.map((t) => t.description)} mark="✓" empty="Nothing reported as completed." />
        </Card>
        <Card title={`Remaining (${pkg.progress.pending_tasks.length + (pkg.progress.current_task ? 1 : 0)})`}>
          {pkg.progress.current_task && (
            <p className="current-task">
              <span className="chip tone-info">in progress</span> {pkg.progress.current_task.description}
            </p>
          )}
          <TaskList items={pkg.progress.pending_tasks.map((t) => t.description)} mark="○" empty="No pending tasks listed." />
        </Card>
      </div>

      <Card title="Recommended next steps">
        {pkg.next_steps.length ? (
          <ol className="steps">
            {pkg.next_steps.map((n, i) => (
              <li key={i}>{n}</li>
            ))}
          </ol>
        ) : (
          <Empty>No next steps were provided.</Empty>
        )}
      </Card>

      <Card
        title={`Modified files (${ws.changes.length})`}
        action={
          <span className="muted small">
            {ws.is_git_repo ? (
              <>
                branch <span className="mono">{ws.git_branch ?? "detached"}</span> @ <span className="mono">{(ws.head_commit ?? "no commits").slice(0, 10)}</span>
              </>
            ) : (
              "not a git repository"
            )}
          </span>
        }
      >
        {ws.changes.length ? (
          <div className="table-wrap">
            <table className="table compact">
              <thead>
                <tr>
                  <th>File</th>
                  <th>Change</th>
                  <th>Verified?</th>
                </tr>
              </thead>
              <tbody>
                {ws.changes.map((c) => (
                  <tr key={c.path}>
                    <td className="mono">
                      {c.path}
                      {c.original_path && <span className="muted"> ← {c.original_path}</span>}
                      {c.sensitive && <Chip tone="attention">content withheld</Chip>}
                    </td>
                    <td>{c.change_type}</td>
                    <td>
                      <Chip tone={c.provenance === "verified" ? "success" : c.provenance === "contradicted" ? "danger" : "neutral"}>
                        {c.provenance === "verified" ? "confirmed by git" : c.provenance === "contradicted" ? "claimed, not in git" : "reported only"}
                      </Chip>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : (
          <Empty>No uncommitted changes were found.</Empty>
        )}
      </Card>

      <DriftCard id={summary.handoff_id} />

      <div className="grid-2">
        <Card title="Technical decisions">
          {pkg.decisions.length ? (
            <ul className="plain">
              {pkg.decisions.map((d, i) => (
                <li key={i}>
                  <strong>{d.summary}</strong>
                  {d.rationale && <div className="muted">{d.rationale}</div>}
                </li>
              ))}
            </ul>
          ) : (
            <Empty>None recorded.</Empty>
          )}
        </Card>
        <Card title="Constraints">
          <TaskList items={pkg.constraints} mark="!" empty="None recorded." />
        </Card>
      </div>

      <Card title="Known issues">
        {pkg.known_issues.length ? (
          <ul className="plain">
            {pkg.known_issues.map((k, i) => (
              <li key={i}>
                {k.resolved && <Chip tone="success">resolved</Chip>} {k.description}
                {k.attempted_fixes.length > 0 && <div className="muted small">Tried: {k.attempted_fixes.join("; ")}</div>}
                {k.error_excerpt && <Code>{k.error_excerpt}</Code>}
              </li>
            ))}
          </ul>
        ) : (
          <Empty>None recorded.</Empty>
        )}
      </Card>

      <Card title="Test results">
        {pkg.test_results.length ? (
          <ul className="plain">
            {pkg.test_results.map((t, i) => (
              <li key={i}>
                <Chip tone={t.outcome === "passed" ? "success" : t.outcome === "not_run" ? "neutral" : "danger"}>{t.outcome}</Chip>{" "}
                <span className="mono">{t.command}</span>{" "}
                <Chip tone={t.source === "executed" ? "info" : "neutral"}>{t.source === "executed" ? "run by the system" : "reported by agent"}</Chip>
                {t.summary && <div className="muted small">{t.summary}</div>}
                {t.output_tail && (
                  <details>
                    <summary>Output</summary>
                    <Code>{t.output_tail}</Code>
                  </details>
                )}
              </li>
            ))}
          </ul>
        ) : (
          <Empty>No test results.</Empty>
        )}
      </Card>

      {pkg.security.redaction_count > 0 && (
        <div className="note tone-info">
          {pkg.security.redaction_count} secret value(s) were redacted from this handoff (
          {Object.entries(pkg.security.redactions_by_kind)
            .map(([k, v]) => `${k.replace(/_/g, " ")}: ${v}`)
            .join(", ")}
          ).
        </div>
      )}
    </div>
  );
}

function TaskList({ items, mark, empty }: { items: string[]; mark: string; empty: string }) {
  if (!items.length) return <Empty>{empty}</Empty>;
  return (
    <ul className="tasks">
      {items.map((t, i) => (
        <li key={i}>
          <span className="task-mark">{mark}</span>
          {t}
        </li>
      ))}
    </ul>
  );
}

function DriftCard({ id }: { id: string }) {
  const { data, error, reload } = usePoll(() => api.verify(id), [id], 15000);
  return (
    <Card
      title="Workspace now vs checkpoint"
      action={
        <button className="btn btn-ghost btn-sm" onClick={() => void reload()}>
          Re-check
        </button>
      }
    >
      <ErrorNote error={error} />
      {data && (
        <div className={`note ${data.clean ? "tone-success" : "tone-attention"}`}>
          <strong>{data.clean ? "No drift." : "The workspace changed since the checkpoint."}</strong>
          <ul>
            {data.messages.map((m, i) => (
              <li key={i}>{m}</li>
            ))}
          </ul>
        </div>
      )}
    </Card>
  );
}

// --------------------------------------------------------------------------- //
// Decisions (developer actions)
// --------------------------------------------------------------------------- //

function DecisionPanel({ detail, events, onChanged }: { detail: Detail; events: AuditEvent[]; onChanged: () => void }) {
  const s = detail.summary;
  const token = useToken();
  const agents = usePoll(() => api.agents(), [], 0);
  const [dest, setDest] = useState("");
  const [instructions, setInstructions] = useState(detail.package.continuation_instructions ?? "");
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [confirmApprove, setConfirmApprove] = useState(false);

  useEffect(() => {
    // Default to an installed agent other than the source.
    if (!dest && agents.data?.length) {
      const pick =
        agents.data.find((a) => a.agent !== s.source_agent.agent && a.installed) ??
        agents.data.find((a) => a.agent !== s.source_agent.agent) ??
        agents.data[0];
      setDest(pick.agent);
    }
  }, [agents.data, dest, s.source_agent.agent]);

  const act = async (name: string, fn: () => Promise<unknown>) => {
    if (!(await token.ensure())) return;
    setBusy(name);
    setError(null);
    try {
      await fn();
      setConfirmApprove(false);
      setReason("");
      onChanged();
    } catch (e) {
      if (e instanceof ApiError && e.status === 401) {
        token.clear();
        setError("Your developer token is no longer valid (the server may have restarted). Enter the new one and try again.");
      } else setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(null);
    }
  };

  const id = s.handoff_id;
  const deliveryErrors = events.filter((e) => e.kind === "delivery_error");

  return (
    <div className="stack sticky">
      <Card title="Your decision">
        <ErrorNote error={error} />

        {s.status === "PENDING_APPROVAL" && (
          <div className="stack">
            <p className="small muted">
              Nothing has been sent to any agent yet. Review the handoff, choose who continues, and approve.
            </p>
            <Field label="Destination agent">
              <AgentSelect agents={agents.data ?? []} value={dest} onChange={setDest} source={s.source_agent.agent} />
            </Field>
            <Field label="Instructions for the next agent" hint="Optional. Added to the briefing; secrets are redacted.">
              <textarea
                className="input"
                rows={5}
                value={instructions}
                onChange={(e) => setInstructions(e.target.value)}
                placeholder="e.g. Fix the failing burst test before anything else."
              />
            </Field>
            {!confirmApprove ? (
              <button className="btn btn-primary" disabled={!dest} onClick={() => setConfirmApprove(true)}>
                Approve & deliver to {dest || "…"}
              </button>
            ) : (
              <div className="confirm">
                <p>
                  Deliver revision {s.checkpoint_revision} to <strong>{dest}</strong>? It takes ownership of this project until it finishes.
                </p>
                <div className="row gap-sm">
                  <button
                    className="btn btn-primary"
                    disabled={!!busy}
                    onClick={() =>
                      act("approve", () =>
                        api.approve(id, {
                          destination_agent: dest,
                          continuation_instructions: instructions.trim() || null,
                          reviewed_revision: s.checkpoint_revision,
                        }),
                      )
                    }
                  >
                    {busy === "approve" ? "Approving…" : "Yes, approve"}
                  </button>
                  <button className="btn btn-ghost" onClick={() => setConfirmApprove(false)}>
                    Back
                  </button>
                </div>
              </div>
            )}
            <hr />
            <Field label="Reason (for reject / cancel)">
              <input className="input" value={reason} onChange={(e) => setReason(e.target.value)} placeholder="optional" />
            </Field>
            <div className="row gap-sm">
              <button className="btn btn-danger" disabled={!!busy} onClick={() => act("reject", () => api.reject(id, reason || null))}>
                Reject
              </button>
              <button className="btn btn-ghost" disabled={!!busy} onClick={() => act("cancel", () => api.cancel(id, reason || null))}>
                Cancel handoff
              </button>
            </div>
          </div>
        )}

        {s.status === "APPROVED" && (
          <div className="stack">
            <p>
              Approved for <strong>{s.destination_agent?.agent}</strong> but not delivered yet
              {s.delivery_attempts ? ` (${s.delivery_attempts} attempt(s))` : ""}.
            </p>
            {deliveryErrors.length > 0 && (
              <div className="note tone-danger small">Last error: {String(deliveryErrors.at(-1)!.detail.error)}</div>
            )}
            <button className="btn btn-primary" disabled={!!busy} onClick={() => act("dispatch", () => api.dispatch(id))}>
              {busy === "dispatch" ? "Delivering…" : "Retry delivery"}
            </button>
            <button className="btn btn-ghost" disabled={!!busy} onClick={() => act("cancel", () => api.cancel(id, null))}>
              Cancel handoff
            </button>
          </div>
        )}

        {s.status === "DISPATCHED" && (
          <div className="stack">
            <p>
              Delivered to <strong>{s.destination_agent?.agent}</strong>. Waiting for it to pick up the handoff
              {s.ack_deadline ? ` (deadline ${timeAgo(s.ack_deadline)})` : ""}.
            </p>
            <ResumeHelp id={id} />
            <FailOrCancel busy={busy} reason={reason} setReason={setReason} act={act} id={id} allowCancel />
          </div>
        )}

        {(s.status === "ACKNOWLEDGED" || s.status === "IN_PROGRESS") && (
          <div className="stack">
            <p>
              <strong>{s.destination_agent?.agent}</strong> session{" "}
              <span className="mono">{s.claimed_by?.session_id ?? s.acknowledged_by?.session_id}</span>{" "}
              {s.status === "IN_PROGRESS" ? "is working on it." : "has acknowledged it and not started yet."}
            </p>
            <p className="small muted">If that session died, mark the handoff failed to release the project, then reopen it.</p>
            <FailOrCancel busy={busy} reason={reason} setReason={setReason} act={act} id={id} allowCancel={s.status === "ACKNOWLEDGED"} />
          </div>
        )}

        {s.status === "FAILED" && (
          <div className="stack">
            <p>
              This handoff failed{s.status_reason ? `: ${s.status_reason}` : ""}. Reopen it to approve again, to the same or a different agent.
            </p>
            <button className="btn btn-primary" disabled={!!busy} onClick={() => act("reopen", () => api.reopen(id))}>
              {busy === "reopen" ? "Reopening…" : "Reopen for approval"}
            </button>
            <button className="btn btn-ghost" disabled={!!busy} onClick={() => act("cancel", () => api.cancel(id, null))}>
              Close (cancel)
            </button>
          </div>
        )}

        {(s.status === "COMPLETED" || s.status === "REJECTED" || s.status === "CANCELLED") && (
          <p>
            This handoff is <strong>{s.status.toLowerCase()}</strong>
            {s.status_reason ? `: ${s.status_reason}` : "."} No further action is possible.
          </p>
        )}

        {(s.status === "DRAFT" || s.status === "CHECKPOINTED") && <p className="muted">The checkpoint is still being prepared.</p>}
      </Card>
      <Card title="At a glance">
        <dl className="kv">
          <dt>Created</dt>
          <dd>{formatDate(s.created_at)}</dd>
          <dt>Expires</dt>
          <dd>{s.expires_at ? `${formatDate(s.expires_at)} (${timeAgo(s.expires_at)})` : "—"}</dd>
          <dt>Revision</dt>
          <dd>{s.checkpoint_revision}</dd>
          <dt>Deliveries</dt>
          <dd>{s.delivery_attempts}</dd>
        </dl>
      </Card>
    </div>
  );
}

function AgentSelect({ agents, value, onChange, source }: { agents: AgentStatus[]; value: string; onChange: (v: string) => void; source: string }) {
  return (
    <select className="input" value={value} onChange={(e) => onChange(e.target.value)}>
      {agents.map((a) => (
        <option key={a.agent} value={a.agent}>
          {a.display_name}
          {a.agent === source ? " (same as source)" : ""}
          {a.installed ? "" : " (not installed here; mailbox only)"}
        </option>
      ))}
    </select>
  );
}

function FailOrCancel({
  busy,
  reason,
  setReason,
  act,
  id,
  allowCancel,
}: {
  busy: string | null;
  reason: string;
  setReason: (v: string) => void;
  act: (name: string, fn: () => Promise<unknown>) => Promise<void>;
  id: string;
  allowCancel: boolean;
}) {
  return (
    <>
      <Field label="Reason">
        <input className="input" value={reason} onChange={(e) => setReason(e.target.value)} placeholder="e.g. Codex session crashed" />
      </Field>
      <div className="row gap-sm wrap">
        <button className="btn btn-danger" disabled={!!busy || !reason.trim()} onClick={() => act("fail", () => api.fail(id, reason.trim()))}>
          Mark failed
        </button>
        {allowCancel && (
          <button className="btn btn-ghost" disabled={!!busy} onClick={() => act("cancel", () => api.cancel(id, reason || null))}>
            Cancel handoff
          </button>
        )}
      </div>
    </>
  );
}

function ResumeHelp({ id }: { id: string }) {
  const { data } = usePoll(() => api.resumePrompt(id), [id], 0);
  if (!data?.prompt) return null;
  return (
    <div className="stack">
      <p className="small">
        Open <strong>{data.agent}</strong> in this project and give it this prompt:
      </p>
      <Code copy>{data.prompt}</Code>
      <p className="small muted">
        Or start it headless from your terminal: <code>handoff launch {shortId(id)} --execute</code>
      </p>
    </div>
  );
}

// --------------------------------------------------------------------------- //
// Technical inspector (detailed view)
// --------------------------------------------------------------------------- //

type InspectTab = "json" | "adapters" | "checkpoint" | "acks" | "delivery" | "audit" | "diff";

function Inspector({ detail, events }: { detail: Detail; events: AuditEvent[] }) {
  const [tab, setTab] = useState<InspectTab>("json");
  const acks = events.filter((e) => e.kind.includes("ack") || e.kind === "started" || e.kind.includes("execution"));
  const delivery = events.filter((e) => ["dispatched", "delivery_error", "expired", "reopened", "launch_started", "launch_finished", "launch_error"].includes(e.kind));
  return (
    <div className="stack">
      <Tabs<InspectTab>
        value={tab}
        onChange={setTab}
        tabs={[
          { key: "json", label: "Handoff JSON" },
          { key: "adapters", label: "Agent adapters" },
          { key: "checkpoint", label: "Checkpoint metadata" },
          { key: "acks", label: `Acknowledgments (${acks.length})` },
          { key: "delivery", label: `Delivery & retries (${delivery.length})` },
          { key: "audit", label: `Audit log (${events.length})` },
          { key: "diff", label: "Diff" },
        ]}
      />
      {tab === "json" && (
        <Card title={`package.json · schema v${detail.package.version}`}>
          <JsonView value={detail.package} />
        </Card>
      )}
      {tab === "adapters" && <AdapterDetails detail={detail} />}
      {tab === "checkpoint" && (
        <div className="stack">
          <Card title="Revisions">
            <EventTable
              rows={detail.revisions.map((r) => ({ at: r.created_at, a: `revision ${r.revision}`, b: r.package_sha256 }))}
              cols={["Captured", "Revision", "Package sha256"]}
            />
          </Card>
          <Card title="Approval records">
            {detail.approvals.length ? (
              <EventTable
                rows={detail.approvals.map((a) => ({
                  at: a.at,
                  a: `${a.decision} by ${a.actor} (rev ${a.checkpoint_revision})${a.destination_agent ? ` → ${a.destination_agent.agent}` : ""}`,
                  b: a.package_sha256 ?? a.note ?? "",
                }))}
                cols={["When", "Decision", "Released package sha256 / note"]}
              />
            ) : (
              <Empty>No decisions yet.</Empty>
            )}
          </Card>
          <Card title="Workspace snapshot">
            <JsonView
              value={{
                working_directory: detail.package.workspace.working_directory,
                git_branch: detail.package.workspace.git_branch,
                head_commit: detail.package.workspace.head_commit,
                captured_at: detail.package.workspace.captured_at,
                git_diff_reference: detail.package.workspace.git_diff_reference,
                security: detail.package.security,
                validation: detail.package.validation,
              }}
            />
          </Card>
        </div>
      )}
      {tab === "acks" && (
        <Card title="Acknowledgment & execution events">
          {acks.length ? <AuditTable events={acks} /> : <Empty>No acknowledgment events yet.</Empty>}
        </Card>
      )}
      {tab === "delivery" && (
        <Card title={`Delivery, errors & retries · ${detail.summary.delivery_attempts} delivery attempt(s)`}>
          {delivery.length ? <AuditTable events={delivery} /> : <Empty>Nothing delivered yet.</Empty>}
        </Card>
      )}
      {tab === "audit" && (
        <Card title="Full audit log">
          <AuditTable events={events} />
        </Card>
      )}
      {tab === "diff" && <DiffView id={detail.summary.handoff_id} />}
    </div>
  );
}

function AdapterDetails({ detail }: { detail: Detail }) {
  const agents = usePoll(() => api.agents(), [], 0);
  const names = [detail.summary.source_agent.agent, detail.summary.destination_agent?.agent].filter((x): x is string => !!x);
  return (
    <div className="stack">
      {[...new Set(names)].map((n) => (
        <AdapterCard key={n} name={n} status={agents.data?.find((a) => a.agent === n)} role={n === detail.summary.source_agent.agent ? "source" : "destination"} />
      ))}
    </div>
  );
}

function AdapterCard({ name, status, role }: { name: string; status?: AgentStatus; role: string }) {
  const setup = usePoll(() => api.agentSetup(name), [name], 0);
  return (
    <Card title={`${status?.display_name ?? name} · ${role}`}>
      {status && <JsonView value={status} />}
      {setup.data?.mcp_command && (
        <>
          <h4>MCP registration</h4>
          <Code copy>{setup.data.mcp_command.map((a) => (/\s/.test(a) ? `"${a}"` : a)).join(" ")}</Code>
        </>
      )}
      {setup.data?.guard_snippet && (
        <>
          <h4>Edit guard hook</h4>
          <Code copy>{setup.data.guard_snippet}</Code>
        </>
      )}
      {setup.data?.notes.map((n) => (
        <p key={n} className="small muted">
          {n}
        </p>
      ))}
    </Card>
  );
}

function DiffView({ id }: { id: string }) {
  const { data, error, loading } = usePoll(() => api.diff(id), [id], 0);
  return (
    <Card title="Redacted diff of tracked changes">
      <ErrorNote error={error} />
      {loading ? (
        <Empty>Loading…</Empty>
      ) : data ? (
        <pre className="code diff">
          {data.split("\n").map((line, i) => (
            <span key={i} className={line.startsWith("+") && !line.startsWith("+++") ? "d-add" : line.startsWith("-") && !line.startsWith("---") ? "d-del" : line.startsWith("@@") ? "d-hunk" : ""}>
              {line + "\n"}
            </span>
          ))}
        </pre>
      ) : (
        <Empty>No tracked changes were captured (untracked files are listed in the review, not diffed).</Empty>
      )}
    </Card>
  );
}

function AuditTable({ events }: { events: AuditEvent[] }) {
  return (
    <div className="table-wrap">
      <table className="table compact">
        <thead>
          <tr>
            <th>When</th>
            <th>Event</th>
            <th>Transition</th>
            <th>Actor</th>
            <th>Detail</th>
          </tr>
        </thead>
        <tbody>
          {events.map((e) => (
            <tr key={e.id} className={e.kind.includes("error") || e.kind.includes("rejected") ? "row-danger" : ""}>
              <td title={e.at}>{formatDate(e.at)}</td>
              <td className="mono">{e.kind}</td>
              <td className="small">{e.to_status ? `${e.from_status ?? "∅"} → ${e.to_status}` : ""}</td>
              <td className="small">{e.actor}</td>
              <td className="mono small detail-cell">{Object.keys(e.detail).length ? JSON.stringify(e.detail) : ""}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function EventTable({ rows, cols }: { rows: { at: string; a: string; b: string }[]; cols: [string, string, string] }) {
  return (
    <div className="table-wrap">
      <table className="table compact">
        <thead>
          <tr>
            {cols.map((c) => (
              <th key={c}>{c}</th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.map((r, i) => (
            <tr key={i}>
              <td>{formatDate(r.at)}</td>
              <td>{r.a}</td>
              <td className="mono small detail-cell">{r.b}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
