import type { Stage } from "../timeline";
import { formatDate } from "../format";

const ICON: Record<Stage["state"], string> = { done: "✓", current: "●", failed: "✕", pending: "" };

export function Timeline({ stages, compact = false }: { stages: Stage[]; compact?: boolean }) {
  if (compact) {
    return (
      <ol className="flow" aria-label="Handoff progress">
        {stages.map((s) => (
          <li key={s.key} className={`flow-step st-${s.state}`} title={`${s.label}: ${s.state}${s.detail ? ` (${s.detail})` : ""}`}>
            <span className="flow-dot">{ICON[s.state]}</span>
            <span className="flow-label">{s.label}</span>
          </li>
        ))}
      </ol>
    );
  }
  return (
    <ol className="timeline">
      {stages.map((s) => (
        <li key={s.key} className={`tl-item st-${s.state}`}>
          <span className="tl-dot" aria-hidden>
            {ICON[s.state]}
          </span>
          <div className="tl-body">
            <div className="tl-head">
              <strong>{s.label}</strong>
              <span className="tl-time">{s.at ? formatDate(s.at) : ""}</span>
            </div>
            <div className="tl-detail">{s.detail ?? (s.state === "pending" ? "not reached" : "")}</div>
          </div>
        </li>
      ))}
    </ol>
  );
}
