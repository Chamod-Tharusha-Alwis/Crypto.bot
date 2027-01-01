import {
  type CandleCountItem,
  runSafetyFilterScan,
  sendTestAlert,
} from "../api";
import { DataTable, type DataTableColumn } from "../components/DataTable";
import { useAppData } from "../context/AppDataContext";
import { fmtUtc } from "../utils/format";

export function SystemHealthPage() {
  const { overview, account, loading, busy, setBusy, setError, setNotice, refreshAll } = useAppData();

  if (loading && !overview) {
    return <div className="state-box">Loading system health...</div>;
  }

  const safety = overview?.latest_safety_decision;
  const schedJobs = overview?.scheduler_jobs ?? [];
  const heartbeats = overview?.heartbeats ?? overview?.runtime_heartbeats ?? [];
  const candles = overview?.candle_counts ?? [];
  const logs = overview?.logs ?? [];
  const alerts = overview?.alerts ?? [];

  const validModels = (overview?.models ?? []).filter((m) => m.status === "active" && m.valid_for_active).length;

  const checks = [
    {
      name: "Exchange API (Demo)",
      status: account?.degraded ? "Warning" : "OK",
      detail: account?.degraded ? account.degraded_reason || "Degraded" : "Connected to Binance Demo",
    },
    {
      name: "Market Safety Filter",
      status: safety?.decision === "PAUSE" ? "Failed" : safety?.decision === "REDUCE" ? "Warning" : "OK",
      detail: safety?.reasons?.[0] || "Not scanned yet",
    },
    {
      name: "24/7 Scheduler",
      status: schedJobs.some((j) => Boolean(j.last_error)) ? "Warning" : "OK",
      detail: `${schedJobs.length} scheduled jobs active`,
    },
    {
      name: "Valid Active Models",
      status: validModels > 0 ? "OK" : "Warning",
      detail: validModels > 0 ? `${validModels} valid active model(s)` : "No valid model (signal-only)",
    },
    {
      name: "Email Alerts (Resend)",
      status: overview?.alert_email_configured ? "OK" : "Warning",
      detail: overview?.alert_email_configured ? `Configured (${overview.alert_email_to})` : "Not configured",
    },
    {
      name: "Stored Market Candles",
      status: candles.length > 0 ? "OK" : "Warning",
      detail: `${candles.length} symbol/timeframe series stored`,
    },
  ];

  async function runQuick(fn: () => Promise<string>) {
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      const msg = await fn();
      setNotice(msg);
      await refreshAll(false);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Health action failed");
    } finally {
      setBusy(false);
    }
  }

  const candleCols: DataTableColumn<CandleCountItem>[] = [
    { key: "symbol", header: "Symbol", sortValue: (c) => c.symbol, render: (c) => <strong>{c.symbol}</strong> },
    { key: "market", header: "Market", sortValue: (c) => c.market_type, render: (c) => c.market_type },
    { key: "tf", header: "TF", sortValue: (c) => c.timeframe, render: (c) => c.timeframe },
    { key: "count", header: "Closed Bars", sortValue: (c) => c.count, render: (c) => c.count.toLocaleString() },
    {
      key: "latest",
      header: "Latest Close (UTC)",
      sortValue: (c) => c.latest_close_time ?? "",
      render: (c) => fmtUtc(c.latest_close_time),
    },
  ];

  return (
    <>
      <section className="panel">
        <div className="panel-header">
          <div>
            <h2 className="panel-title">Preflight &amp; System Checks</h2>
            <span className="muted">Critical failures block new entries while keeping open SL/TP managed</span>
          </div>
          <div className="bot-controls-row">
            <button
              type="button"
              className="btn-ghost btn-sm"
              disabled={busy}
              onClick={() =>
                void runQuick(async () => {
                  const r = await runSafetyFilterScan("BTCUSDT", "usdtm_futures");
                  return `Safety Scan: ${r.decision} — ${r.reasons[0] || "OK"}`;
                })
              }
            >
              Run Safety Scan
            </button>
            <button
              type="button"
              className="btn-ghost btn-sm"
              disabled={busy}
              onClick={() =>
                void runQuick(async () => {
                  const r = await sendTestAlert();
                  return r.delivered
                    ? `Test alert sent to ${r.recipient}`
                    : `Alert #${r.id} logged (${r.delivery_error || "email not sent"})`;
                })
              }
            >
              Send Test Alert
            </button>
          </div>
        </div>

        <div className="health-grid">
          {checks.map((c) => (
            <div key={c.name} className="health-card">
              <div className="health-card-top">
                <strong>{c.name}</strong>
                <span
                  className={`pill ${
                    c.status === "OK" ? "ok" : c.status === "Failed" ? "danger" : "warn"
                  }`}
                >
                  {c.status}
                </span>
              </div>
              <div className="muted wrap-anywhere">{c.detail}</div>
            </div>
          ))}
        </div>
      </section>

      <section className="panel">
        <div className="panel-header">
          <h2 className="panel-title">24/7 Scheduler Jobs &amp; Workers</h2>
        </div>
        <div className="table-scroll">
          <table className="tabular">
            <thead>
              <tr>
                <th>Job</th>
                <th>Schedule</th>
                <th>Status</th>
                <th>Cycles</th>
                <th>Last Run (UTC)</th>
                <th>Next Run (UTC)</th>
                <th>Error</th>
              </tr>
            </thead>
            <tbody>
              {schedJobs.map((j) => (
                <tr key={j.id}>
                  <td><strong>{j.label}</strong></td>
                  <td className="muted">{j.schedule}</td>
                  <td>
                    <span className={`pill ${j.last_error ? "danger" : "ok"}`}>{j.status}</span>
                  </td>
                  <td>{j.cycle_count}</td>
                  <td>{fmtUtc(j.last_run_at)}</td>
                  <td>{fmtUtc(j.next_run_at)}</td>
                  <td className={j.last_error ? "neg reason-cell" : "muted"}>{j.last_error || "None"}</td>
                </tr>
              ))}
              {schedJobs.length === 0 && (
                <tr>
                  <td colSpan={7} className="dt-empty">
                    No scheduler metadata available.
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </div>
      </section>

      <section className="panel">
        <div className="panel-header">
          <h2 className="panel-title">Stored Closed UTC Candles ({candles.length})</h2>
        </div>
        <DataTable
          rows={candles}
          columns={candleCols}
          rowKey={(c) => `${c.symbol}:${c.market_type}:${c.timeframe}`}
          searchPlaceholder="Search symbol or timeframe..."
          searchMatch={(c, q) =>
            c.symbol.toLowerCase().includes(q) ||
            c.market_type.toLowerCase().includes(q) ||
            c.timeframe.toLowerCase().includes(q)
          }
          defaultSortKey="count"
          defaultSortDir="desc"
          pageSize={15}
          emptyMessage="No candles stored."
        />
      </section>

      <section className="panel">
        <div className="panel-header">
          <h2 className="panel-title">Recent Alerts ({alerts.length}) &amp; Error Logs ({logs.length})</h2>
        </div>
        <div className="info-grid">
          <div className="info-box">
            <h4>Recent Alerts</h4>
            {alerts.slice(0, 8).map((a) => (
              <div key={a.id} style={{ marginBottom: 6 }}>
                <span className={`pill ${a.severity === "CRITICAL" ? "danger" : "info"}`}>
                  {a.severity}
                </span>{" "}
                <span className="muted">{fmtUtc(a.created_at)}</span>
                <div className="wrap-anywhere" style={{ fontSize: 12 }}>
                  {a.message}
                </div>
              </div>
            ))}
            {alerts.length === 0 && <div className="muted">No alerts recorded.</div>}
          </div>

          <div className="info-box">
            <h4>System Logs &amp; Workers ({heartbeats.length})</h4>
            {logs.slice(0, 8).map((l) => (
              <div key={l.id} style={{ marginBottom: 6 }}>
                <span className={`pill ${l.level === "ERROR" || l.level === "CRITICAL" ? "danger" : "idle"}`}>
                  {l.level}
                </span>{" "}
                <span className="muted">{l.module}</span>
                <div className="wrap-anywhere" style={{ fontSize: 12 }}>
                  {l.message}
                </div>
              </div>
            ))}
            {logs.length === 0 && <div className="muted">No system logs recorded.</div>}
          </div>
        </div>
      </section>
    </>
  );
}
