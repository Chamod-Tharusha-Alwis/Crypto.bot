import { ReactNode, useEffect, useState } from "react";
import { NavLink, useLocation, useNavigate } from "react-router-dom";
import { useAppData } from "../context/AppDataContext";
import { useTheme } from "../context/ThemeContext";

interface NavItem {
  to: string;
  label: string;
  shortLabel: string;
  icon: string;
  primaryMobile?: boolean;
}

const NAV_ITEMS: NavItem[] = [
  { to: "/", label: "Overview", shortLabel: "Home", icon: "◈", primaryMobile: true },
  { to: "/trade", label: "Trade", shortLabel: "Trade", icon: "◫", primaryMobile: true },
  { to: "/scanner", label: "Scanner", shortLabel: "Scan", icon: "◎", primaryMobile: true },
  { to: "/bots", label: "Bots", shortLabel: "Bots", icon: "⚙", primaryMobile: true },
  { to: "/history", label: "History", shortLabel: "History", icon: "☰" },
  { to: "/models", label: "Models & Strategies", shortLabel: "Models", icon: "❖" },
  { to: "/signals", label: "Signals", shortLabel: "Signals", icon: "⚡" },
  { to: "/system-health", label: "System Health", shortLabel: "Health", icon: "✚" },
  { to: "/settings", label: "Settings", shortLabel: "Settings", icon: "⚒" },
];

function fmtClock(date: Date, timeZone: string): string {
  return new Intl.DateTimeFormat("en-GB", {
    timeZone,
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  }).format(date);
}

export function Layout({ children }: { children: ReactNode }) {
  const {
    overview,
    account,
    activeJobs,
    busy,
    error,
    notice,
    setError,
    setNotice,
    refreshAll,
    handleLogout,
  } = useAppData();
  const { preference, resolved, cycleTheme } = useTheme();
  const [clock, setClock] = useState(() => new Date());
  const [moreOpen, setMoreOpen] = useState(false);
  const [safetyOpen, setSafetyOpen] = useState(false);
  const location = useLocation();
  const navigate = useNavigate();

  useEffect(() => {
    const id = window.setInterval(() => setClock(new Date()), 10_000);
    return () => window.clearInterval(id);
  }, []);

  useEffect(() => {
    setMoreOpen(false);
  }, [location.pathname]);

  const safety = overview?.latest_safety_decision ?? null;
  const safetyStatus = safety?.decision ?? "UNSCANNED";
  const safetyClass = safety ? safety.decision.toLowerCase() : "unknown";

  const hasKillSwitch = (overview?.bots ?? []).some((b) => b.kill_switch_triggered);
  const hasWorkerError =
    (overview?.scheduler_jobs ?? []).some((j) => Boolean(j.last_error) || j.status === "degraded") ||
    Boolean(account?.degraded);
  const healthIssue = hasKillSwitch || hasWorkerError || safetyStatus === "PAUSE";

  const currentNav = NAV_ITEMS.find((n) => n.to === location.pathname) ?? NAV_ITEMS[0];

  return (
    <div className="app-shell">
      {/* Desktop Sidebar */}
      <aside className="sidebar" aria-label="Primary Navigation">
        <div className="sidebar-brand">
          <div className="brand-mark" aria-hidden="true">
            AQ
          </div>
          <div>
            <div className="brand-title">AegisQuant</div>
            <div className="brand-sub">Binance Futures Demo</div>
          </div>
        </div>

        <nav className="sidebar-nav">
          {NAV_ITEMS.map((item) => (
            <NavLink
              key={item.to}
              to={item.to}
              end={item.to === "/"}
              className={({ isActive }) => `nav-link ${isActive ? "active" : ""}`}
            >
              <span className="nav-icon" aria-hidden="true">
                {item.icon}
              </span>
              <span>{item.label}</span>
              {item.to === "/system-health" && healthIssue && (
                <span className="status-dot warn" title="System issue detected" aria-label="Warning" />
              )}
            </NavLink>
          ))}
        </nav>

        <div className="sidebar-footer">
          <span className="demo-badge-pill">DEMO ONLY · REAL OFF</span>
          <div className="sidebar-clocks tabular muted">
            <span>UTC {fmtClock(clock, "UTC")}</span>
            <span>LKT {fmtClock(clock, "Asia/Colombo")}</span>
          </div>
        </div>
      </aside>

      {/* Main Content Area */}
      <div className="app-main-col">
        <header className="topbar">
          <div className="topbar-left">
            <h1 className="page-heading">{currentNav.label}</h1>
            <span className="demo-badge-pill compact" title="Binance Futures Demo only. Real money disabled.">
              DEMO ONLY
            </span>
          </div>

          <div className="topbar-right">
            <button
              type="button"
              className={`safety-chip ${safetyClass}`}
              onClick={() => setSafetyOpen((v) => !v)}
              aria-expanded={safetyOpen}
              title="Inspect Market Safety Filter status"
            >
              <span className="chip-dot" aria-hidden="true" />
              <span>{safetyStatus}</span>
            </button>

            <button
              type="button"
              className={`health-chip ${healthIssue ? "warn" : "ok"}`}
              onClick={() => navigate("/system-health")}
              title={healthIssue ? "System Health attention required" : "System Health OK"}
            >
              <span className={`status-dot ${healthIssue ? "warn" : "ok"}`} aria-hidden="true" />
              <span className="hide-xs">{healthIssue ? "Check Health" : "Healthy"}</span>
            </button>

            <button
              type="button"
              className="btn-ghost btn-sm"
              onClick={cycleTheme}
              aria-label={`Switch theme (current: ${preference})`}
              title={`Theme: ${preference} (${resolved})`}
            >
              {resolved === "dark" ? "☾" : "☀"} <span className="hide-xs">{preference}</span>
            </button>

            <button
              type="button"
              className="btn-ghost btn-sm"
              onClick={() => void refreshAll(false)}
              aria-label="Refresh data"
              title="Refresh data"
            >
              ↻
            </button>

            <button
              type="button"
              className="btn-ghost btn-sm"
              onClick={() => void handleLogout()}
            >
              Logout
            </button>
          </div>
        </header>

        {safetyOpen && (
          <div className="topbar-drawer" role="region" aria-label="Market Safety Filter Details">
            <div className="topbar-drawer-row">
              <strong>
                Market Safety: {safetyStatus}
                {safety ? ` (${Math.round(safety.size_multiplier * 100)}% size)` : ""}
              </strong>
              <button type="button" className="btn-ghost btn-sm" onClick={() => setSafetyOpen(false)}>
                Close
              </button>
            </div>
            <p className="muted" style={{ margin: "4px 0 0" }}>
              {safety?.reasons?.[0] ?? "No safety scan recorded yet."}
              {safety?.reasons && safety.reasons.length > 1
                ? ` (+${safety.reasons.length - 1} more — see Scanner / Health)`
                : ""}
            </p>
          </div>
        )}

        <main className="page-body">
          {activeJobs.length > 0 && (
            <div className="job-progress-stack" role="status" aria-live="polite">
              {activeJobs.map((job) => (
                <div key={job.job_id} className="job-progress-card">
                  <div className="job-progress-head">
                    <strong>{job.label}</strong>
                    <span className="tabular muted">
                      {job.stage} ({job.progress_pct}%)
                    </span>
                  </div>
                  <div className="gauge-track">
                    <div
                      className="gauge-fill"
                      style={{ width: `${Math.max(8, Math.min(100, job.progress_pct))}%` }}
                    />
                  </div>
                </div>
              ))}
            </div>
          )}
          {error && (
            <div className="banner danger" role="alert">
              <span className="wrap-anywhere">{error}</span>
              <div style={{ display: "flex", gap: 6, flexShrink: 0 }}>
                <button
                  type="button"
                  className="btn-ghost btn-sm"
                  disabled={busy}
                  onClick={() => {
                    setError(null);
                    void refreshAll(false);
                  }}
                >
                  Retry
                </button>
                <button type="button" className="btn-ghost btn-sm" onClick={() => setError(null)}>
                  Dismiss
                </button>
              </div>
            </div>
          )}
          {notice && (
            <div className="banner info" role="status">
              <span className="wrap-anywhere">{notice}</span>
              <button type="button" className="btn-ghost btn-sm" onClick={() => setNotice(null)}>
                Dismiss
              </button>
            </div>
          )}

          {children}
        </main>
      </div>

      {/* Mobile Bottom Navigation */}
      <nav className="mobile-bottom-nav" aria-label="Mobile Navigation">
        {NAV_ITEMS.filter((i) => i.primaryMobile).map((item) => (
          <NavLink
            key={item.to}
            to={item.to}
            end={item.to === "/"}
            className={({ isActive }) => `mobile-nav-item ${isActive ? "active" : ""}`}
          >
            <span className="mobile-nav-icon" aria-hidden="true">
              {item.icon}
            </span>
            <span>{item.shortLabel}</span>
          </NavLink>
        ))}
        <button
          type="button"
          className={`mobile-nav-item ${moreOpen ? "active" : ""}`}
          onClick={() => setMoreOpen((v) => !v)}
          aria-expanded={moreOpen}
          aria-label="More pages"
        >
          <span className="mobile-nav-icon" aria-hidden="true">
            ⋯
          </span>
          <span>More</span>
        </button>
      </nav>

      {moreOpen && (
        <div className="mobile-more-sheet" role="dialog" aria-label="More pages">
          <div className="mobile-more-grid">
            {NAV_ITEMS.filter((i) => !i.primaryMobile).map((item) => (
              <NavLink
                key={item.to}
                to={item.to}
                className={({ isActive }) => `mobile-more-link ${isActive ? "active" : ""}`}
                onClick={() => setMoreOpen(false)}
              >
                <span aria-hidden="true">{item.icon}</span>
                <span>{item.label}</span>
              </NavLink>
            ))}
          </div>
        </div>
      )}
    </div>
  );
}
