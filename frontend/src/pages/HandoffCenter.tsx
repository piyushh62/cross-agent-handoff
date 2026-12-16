import { useState } from "react";
import { api } from "../api";
import { BUCKETS, bucketOf, countByBucket, formatDate, shortId, timeAgo, type Bucket } from "../format";
import { navigate, usePoll } from "../hooks";
import { Empty, ErrorNote, StatusBadge, Tabs } from "../components/ui";

type Tab = Bucket | "all";

export function HandoffCenter({ initialTab }: { initialTab?: string }) {
  const valid = ["all", ...BUCKETS.map((b) => b.key)];
  const [tab, setTab] = useState<Tab>((valid.includes(initialTab ?? "") ? initialTab : "pending") as Tab);
  const [query, setQuery] = useState("");
  const { data, error, loading } = usePoll(() => api.handoffs(), []);
  const rows = data ?? [];
  const counts = countByBucket(rows);
  const q = query.trim().toLowerCase();
  const visible = rows.filter(
    (r) =>
      (tab === "all" || bucketOf(r.status) === tab) &&
      (!q ||
        r.objective.toLowerCase().includes(q) ||
        r.handoff_id.startsWith(q) ||
        r.source_agent.agent.includes(q) ||
        (r.destination_agent?.agent ?? "").includes(q)),
  );

  return (
    <div className="page">
      <header className="page-head">
        <div>
          <h1>Handoff Center</h1>
          <p className="muted">Every handoff in this project, newest first.</p>
        </div>
        <input className="input search" placeholder="Search objective, id or agent" value={query} onChange={(e) => setQuery(e.target.value)} />
      </header>
      <ErrorNote error={error} />
      <Tabs<Tab>
        value={tab}
        onChange={setTab}
        tabs={[
          ...BUCKETS.map((b) => ({ key: b.key as Tab, label: `${b.label} (${counts[b.key]})` })),
          { key: "all", label: `All (${rows.length})` },
        ]}
      />
      {loading && !data ? (
        <Empty>Loading…</Empty>
      ) : visible.length === 0 ? (
        <Empty>
          {rows.length === 0 ? (
            <>
              No handoffs yet. A source agent creates one with <code>handoff checkpoint</code> or the{" "}
              <code>handoff_checkpoint</code> MCP tool.
            </>
          ) : (
            "No handoffs match."
          )}
        </Empty>
      ) : (
        <div className="table-wrap">
          <table className="table">
            <thead>
              <tr>
                <th>Handoff</th>
                <th>Objective</th>
                <th>Source → destination</th>
                <th>Status</th>
                <th>Created</th>
              </tr>
            </thead>
            <tbody>
              {visible.map((r) => (
                <tr key={r.handoff_id} className="clickable" onClick={() => navigate(`/handoffs/${r.handoff_id}`)}>
                  <td className="mono">{shortId(r.handoff_id)}</td>
                  <td className="objective">
                    <a href={`#/handoffs/${r.handoff_id}`} onClick={(e) => e.stopPropagation()}>
                      {r.objective}
                    </a>
                    <div className="muted small">trigger: {r.trigger.replace(/_/g, " ")}</div>
                  </td>
                  <td>
                    {r.source_agent.agent} → {r.destination_agent?.agent ?? <span className="muted">not chosen</span>}
                  </td>
                  <td>
                    <StatusBadge status={r.status} />
                    {r.status_reason && <div className="muted small">{r.status_reason}</div>}
                  </td>
                  <td title={formatDate(r.created_at)}>{timeAgo(r.created_at)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}
