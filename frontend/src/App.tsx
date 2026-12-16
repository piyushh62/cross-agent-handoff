import { useEffect, useState } from "react";
import { api } from "./api";
import { usePoll } from "./hooks";
import { TokenProvider, useToken } from "./components/Token";
import { Dashboard } from "./pages/Dashboard";
import { HandoffCenter } from "./pages/HandoffCenter";
import { HandoffDetail } from "./pages/HandoffDetail";

function useHashRoute() {
  const parse = () => {
    const raw = window.location.hash.replace(/^#\/?/, "");
    const [path, query = ""] = raw.split("?");
    return { parts: path.split("/").filter(Boolean), query: new URLSearchParams(query) };
  };
  const [route, setRoute] = useState(parse);
  useEffect(() => {
    const on = () => {
      setRoute(parse());
      window.scrollTo(0, 0);
    };
    window.addEventListener("hashchange", on);
    return () => window.removeEventListener("hashchange", on);
  }, []);
  return route;
}

export function App() {
  return (
    <TokenProvider>
      <Shell />
    </TokenProvider>
  );
}

function Shell() {
  const { parts, query } = useHashRoute();
  const health = usePoll(() => api.health(), [], 15000);
  const pending = usePoll(() => api.handoffs().then((r) => r.filter((h) => h.status === "PENDING_APPROVAL").length), [], 5000);
  const token = useToken();
  const section = parts[0] ?? "";

  let page;
  if (section === "handoffs" && parts[1]) page = <HandoffDetail key={parts[1]} id={parts[1]} initialTab={parts[2]} />;
  else if (section === "handoffs") page = <HandoffCenter key={query.get("tab") ?? ""} initialTab={query.get("tab") ?? undefined} />;
  else page = <Dashboard />;

  return (
    <div className="layout">
      <aside className="sidebar">
        <a href="#/" className="brand">
          <span className="brand-mark" aria-hidden>
            ⇄
          </span>
          <span>
            Agent Handoff
            <small>developer control</small>
          </span>
        </a>
        <nav>
          <a href="#/" className={section === "" ? "active" : ""}>
            Dashboard
          </a>
          <a href="#/handoffs" className={section === "handoffs" ? "active" : ""}>
            Handoffs
            {!!pending.data && <span className="nav-count">{pending.data}</span>}
          </a>
        </nav>
        <div className="sidebar-foot">
          <div className="small muted">Project</div>
          <div className="mono small project-path" title={health.data?.project}>
            {health.error ? <span className="text-danger">server unreachable</span> : (health.data?.project ?? "…")}
          </div>
          <button className="btn btn-ghost btn-sm" onClick={() => (token.token ? token.clear() : token.open())}>
            {token.token ? "🔓 Lock (forget token)" : "🔒 Enter developer token"}
          </button>
        </div>
      </aside>
      <main className="main">{page}</main>
    </div>
  );
}
