import { useState, type ReactNode } from "react";
import type { HandoffStatus } from "../api";
import { STATUS_TONE, statusLabel } from "../format";

export function StatusBadge({ status }: { status: HandoffStatus }) {
  return <span className={`badge tone-${STATUS_TONE[status]}`}>{statusLabel(status)}</span>;
}

export function Chip({ children, tone = "neutral" }: { children: ReactNode; tone?: string }) {
  return <span className={`chip tone-${tone}`}>{children}</span>;
}

export function Card({ title, action, children, className = "" }: { title?: ReactNode; action?: ReactNode; children: ReactNode; className?: string }) {
  return (
    <section className={`card ${className}`}>
      {(title || action) && (
        <header className="card-head">
          {title && <h3>{title}</h3>}
          {action}
        </header>
      )}
      {children}
    </section>
  );
}

export function Empty({ children }: { children: ReactNode }) {
  return <p className="empty">{children}</p>;
}

export function ErrorNote({ error }: { error: string | null }) {
  if (!error) return null;
  return (
    <div className="note tone-danger" role="alert">
      {error}
    </div>
  );
}

export function CopyButton({ text, label = "Copy" }: { text: string; label?: string }) {
  const [done, setDone] = useState(false);
  return (
    <button
      type="button"
      className="btn btn-ghost btn-sm"
      onClick={async () => {
        try {
          await navigator.clipboard.writeText(text);
          setDone(true);
          setTimeout(() => setDone(false), 1500);
        } catch {
          /* clipboard blocked; user can select manually */
        }
      }}
    >
      {done ? "Copied" : label}
    </button>
  );
}

export function Code({ children, copy }: { children: string; copy?: boolean }) {
  return (
    <div className="code-wrap">
      {copy && (
        <div className="code-copy">
          <CopyButton text={children} />
        </div>
      )}
      <pre className="code">{children}</pre>
    </div>
  );
}

/** Pretty JSON with light syntax colouring (no HTML injection: React escapes text). */
export function JsonView({ value }: { value: unknown }) {
  const text = JSON.stringify(value, null, 2);
  const parts = text.split(/("(?:\\.|[^"\\])*"(?:\s*:)?|\b(?:true|false|null)\b|-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)/g);
  return (
    <div className="code-wrap">
      <div className="code-copy">
        <CopyButton text={text} />
      </div>
      <pre className="code json">
        {parts.map((p, i) => {
          if (i % 2 === 0) return p;
          const cls = p.endsWith(":") ? "j-key" : p.startsWith('"') ? "j-str" : /true|false|null/.test(p) ? "j-lit" : "j-num";
          return (
            <span key={i} className={cls}>
              {p}
            </span>
          );
        })}
      </pre>
    </div>
  );
}

export function Tabs<T extends string>({ tabs, value, onChange }: { tabs: { key: T; label: ReactNode }[]; value: T; onChange: (t: T) => void }) {
  return (
    <div className="tabs" role="tablist">
      {tabs.map((t) => (
        <button
          key={t.key}
          role="tab"
          aria-selected={value === t.key}
          className={`tab ${value === t.key ? "active" : ""}`}
          onClick={() => onChange(t.key)}
        >
          {t.label}
        </button>
      ))}
    </div>
  );
}

export function Field({ label, children, hint }: { label: string; children: ReactNode; hint?: ReactNode }) {
  return (
    <label className="field">
      <span className="field-label">{label}</span>
      {children}
      {hint && <span className="field-hint">{hint}</span>}
    </label>
  );
}
