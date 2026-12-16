import { api, type AgentStatus, type HandoffSummary, type ProjectStatus, type UsageSummary } from "../api";
import {
  actionLabel,
  agentActivity,
  BUCKETS,
  countByBucket,
  RELIABILITY_LABEL,
  shortId,
  SIGNAL_INFO,
  timeAgo,
  usageTone,
  windowLabel,
} from "../format";
import { navigate, usePoll } from "../hooks";
import { Card, Chip, Empty, ErrorNote, StatusBadge } from "../components/ui";

const CAP_LABEL: Record<string, string> = {
  mailbox: "Mailbox",
  mcp: "MCP tools",
  headless_launch: "Headless launch",
  edit_guard: "Edit guard",
  session_detection: "Session detection",
  limit_events: "Limit events",
  usage_levels: "Usage levels",
  error_events: "Error events",
};

export function Dashboard() {
  const agents = usePoll(() => api.agents(), [], 30000);
  const handoffs = usePoll(() => api.handoffs(), []);
  const project = usePoll(() => api.projectStatus(), []);
  const usage = usePoll(() => api.usage(), []);
  const rows = handoffs.data ?? [];
  const counts = countByBucket(rows);
  const needsReview = rows.filter((r) => r.status === "PENDING_APPROVAL");
  const failedRecent = rows.filter((r) => r.status === "FAILED").slice(0, 3);

  return (
    <div className="page">
      <header className="page-head">
        <div>
          <h1>Dashboard</h1>
          <p className="muted">Agents, project ownership and handoffs that need you.</p>
        </div>
      </header>
      <ErrorNote error={handoffs.error ?? agents.error} />

      <ProjectBanner status={project.data} />

      <div className="stats">
        {BUCKETS.map((b) => (
          <a key={b.key} className={`stat stat-${b.key}`} href={`#/handoffs?tab=${b.key}`}>
            <span className="stat-value">{counts[b.key]}</span>
            <span className="stat-label">{b.label}</span>
          </a>
        ))}
      </div>

      {needsReview.length > 0 && (
        <Card title={`Waiting for your review (${needsReview.length})`} className="card-attention">
          <HandoffList rows={needsReview} />
        </Card>
      )}

      <h2 className="section-title">Agents</h2>
      <div className="agent-grid">
        {agents.loading && !agents.data && <Empty>Detecting installed agents…</Empty>}
        {(agents.data ?? []).map((a) => (
          <AgentCard key={a.agent} agent={a} rows={rows} />
        ))}
      </div>

      <UsagePanel usage={usage.data} />

      {failedRecent.length > 0 && (
        <Card title="Recently failed">
          <HandoffList rows={failedRecent} />
        </Card>
      )}
    </div>
  );
}

function ProjectBanner({ status }: { status: ProjectStatus | null }) {
  if (!status) return null;
  if (!status.locked) {
    return (
      <div className="banner">
        <span className="dot dot-idle" /> No agent currently owns this project. A handoff takes ownership when you approve it.
      </div>
    );
  }
  return (
    <div className="banner banner-locked">
      <span className="dot dot-live" />
      <span>
        <strong>{status.agent}</strong> owns this project via handoff{" "}
        <a href={`#/handoffs/${status.handoff_id}`} className="mono">
          {shortId(status.handoff_id!)}
        </a>{" "}
        ({status.status?.toLowerCase().replace(/_/g, " ")}, since {timeAgo(status.acquired_at)}). Other agents should not edit.
      </span>
    </div>
  );
}

function AgentCard({ agent, rows }: { agent: AgentStatus; rows: HandoffSummary[] }) {
  const act = agentActivity(agent.agent, rows);
  return (
    <Card
      className="agent-card"
      title={
        <span className="agent-title">
          <span className={`dot ${act.active ? "dot-live" : agent.installed ? "dot-ok" : "dot-idle"}`} />
          {agent.display_name}
        </span>
      }
      action={<Chip tone={agent.installed ? "success" : "neutral"}>{agent.installed ? "installed" : "not installed"}</Chip>}
    >
      <dl className="kv">
        <dt>Provider</dt>
        <dd>{agent.provider}</dd>
        <dt>Version</dt>
        <dd className="mono">{agent.version ?? "—"}</dd>
        <dt>Active session</dt>
        <dd className="mono">{act.session ?? "—"}</dd>
        <dt>Current task</dt>
        <dd>
          {act.active ? (
            <a href={`#/handoffs/${act.active.handoff_id}`}>{act.active.objective}</a>
          ) : (
            <span className="muted">none</span>
          )}
        </dd>
        <dt>Last activity</dt>
        <dd>{timeAgo(act.lastActivity)}</dd>
      </dl>
      <div className="chips">
        {agent.capabilities.map((c) => (
          <Chip key={c}>{CAP_LABEL[c] ?? c}</Chip>
        ))}
      </div>
      {agent.notes.map((n) => (
        <p key={n} className="small muted">
          {n}
        </p>
      ))}
    </Card>
  );
}

export function HandoffList({ rows }: { rows: HandoffSummary[] }) {
  if (!rows.length) return <Empty>Nothing here.</Empty>;
  return (
    <ul className="hlist">
      {rows.map((r) => (
        <li key={r.handoff_id} onClick={() => navigate(`/handoffs/${r.handoff_id}`)}>
          <div className="hlist-main">
            <a href={`#/handoffs/${r.handoff_id}`} onClick={(e) => e.stopPropagation()}>
              {r.objective}
            </a>
            <span className="muted small">
              <span className="mono">{shortId(r.handoff_id)}</span> · {r.source_agent.agent} → {r.destination_agent?.agent ?? "destination not chosen"} ·{" "}
              {timeAgo(r.created_at)}
            </span>
          </div>
          <StatusBadge status={r.status} />
        </li>
      ))}
    </ul>
  );
}

function UsagePanel({ usage }: { usage: UsageSummary | null }) {
  if (!usage) return null;
  const { levels, events, policy } = usage;
  return (
    <>
      <h2 className="section-title">Usage &amp; limits</h2>
      <Card>
        {levels.length === 0 ? (
          <p className="muted">
            No usage levels reported yet. Claude Code reports them through its status line (Pro/Max plans); run{" "}
            <code>handoff connect claude-code</code> to set it up. Codex does not report usage levels.
          </p>
        ) : (
          <div className="usage-levels">
            {levels.map((lv) => {
              const tone = usageTone(lv.used_percentage, policy.warn_at_percent);
              const pct = Math.min(100, Math.max(0, lv.used_percentage));
              return (
                <div key={`${lv.agent}-${lv.window}`} className="usage-level">
                  <div className="usage-level-head">
                    <span>
                      <strong>{lv.agent}</strong> <span className="muted">{windowLabel(lv.window)}</span>
                    </span>
                    <span className={`usage-pct fg-${tone}`}>{lv.used_percentage.toFixed(0)}%</span>
                  </div>
                  <div
                    className="meter"
                    role="meter"
                    aria-valuemin={0}
                    aria-valuemax={100}
                    aria-valuenow={Math.round(pct)}
                    aria-label={`${lv.agent} ${windowLabel(lv.window)} usage`}
                  >
                    <span className={`meter-fill bg-${tone}`} style={{ width: `${pct}%` }} />
                  </div>
                  <div className="muted small">
                    {lv.resets_at ? `resets ${new Date(lv.resets_at).toLocaleString()}` : "reset time not reported"} · updated{" "}
                    {timeAgo(lv.updated_at)}
                  </div>
                </div>
              );
            })}
          </div>
        )}
        <p className="muted small">
          Warning at {policy.warn_at_percent}%.{" "}
          {policy.auto_checkpoint_on_limit
            ? "When a provider reports a limit, a checkpoint is prepared for your review. Nothing is handed off without you."
            : "Automatic checkpoints are off; limit events are only recorded."}
        </p>
      </Card>

      {events.length > 0 && (
        <Card title="Recent usage events">
          <ul className="usage-events">
            {events.map((e) => {
              const info = SIGNAL_INFO[e.signal] ?? { label: e.signal, tone: "neutral" };
              return (
                <li key={e.id}>
                  <div className="chips tight">
                    <Chip tone={info.tone}>{info.label}</Chip>
                    <Chip>{RELIABILITY_LABEL[e.reliability] ?? e.reliability}</Chip>
                    <span className="muted small">
                      {e.agent} · {timeAgo(e.at)} · {actionLabel(e.action)}
                    </span>
                    {e.handoff_id && <a href={`#/handoffs/${e.handoff_id}`}>handoff {shortId(e.handoff_id)}</a>}
                  </div>
                  <div className="small">{e.summary}</div>
                </li>
              );
            })}
          </ul>
        </Card>
      )}
    </>
  );
}
