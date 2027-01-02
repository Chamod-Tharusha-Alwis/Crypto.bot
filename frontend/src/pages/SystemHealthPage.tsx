import { useCallback, useEffect, useState } from "react";
import {
  type CandleCountItem,
  type PreflightReportResponse,
  fetchPreflightReport,
  runSafetyFilterScan,
  sendTestAlert,
} from "../api";
import { DataTable, type DataTableColumn } from "../components/DataTable";
import { useAppData } from "../context/AppDataContext";
import { fmtUtc } from "../utils/format";

export function SystemHealthPage() {
  const { overview, loading, busy, setBusy, setError, setNotice, refreshAll } = useAppData();
  const [preflight, setPreflight] = useState<PreflightReportResponse | null>(null);
  const [pfLoading, setPfLoading] = useState(true);

  const loadPreflight = useCallback(async (withAlert = false) => {
    setPfLoading(true);
    try {
      const rep = await fetchPreflightReport(withAlert);
      setPreflight(rep);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Preflight check failed");
    } finally {
      setPfLoading(false);
    }
  }, [setError]);

  useEffect(() => {
    void loadPreflight(false);
  }, [loadPreflight]);

  if (loading && !overview) {
    return <div className="state-box">Loading system health...</div>;
  }

  const schedJobs = overview?.scheduler_jobs ?? [];
  const heartbeats = overview?.heartbeats ?? overview?.runtime_heartbeats ?? [];
  const candles = overview?.candle_counts ?? [];
  const logs = overview?.logs ?? [];
  const alerts = overview?.alerts ?? [];

  async function runQuick(fn: () => Promise<string>) {
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      const msg = await fn();
      setNotice(msg);
      await refreshAll(false);
      await loadPreflight(false);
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
            <h2 className="panel-title">
              {preflight ? `${preflight.checks.length}-Point Preflight Health Check` : "Preflight Health Check"}
            </h2>
            <span className="muted">
              {preflight
                ? `Overall: ${preflight.overall_status} · ${preflight.ok_count} OK, ${preflight.warning_count} Warn, ${preflight.failed_count} Failed · Checked ${fmtUtc(preflight.checked_at_utc)}`
                : "Running preflight diagnostics..."}
            </span>
          </div>
          <div className="bot-controls-row">
            <button
              type="button"
              className="btn-primary btn-sm"
              disabled={busy || pfLoading}
              onClick={() => void loadPreflight(true)}
            >
              {pfLoading ? "Checking..." : "Run Preflight Now"}
            </button>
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
              Test Alert
            </button>
          </div>
        </div>

        {preflight?.new_entries_blocked && (
          <div className="error-bar" role="alert" style={{ marginBottom: 12 }}>
            <strong>New Entries Blocked:</strong> Critical preflight failure active (
            {preflight.critical_failures.join("; ")}). Open positions and exchange SL/TP remain managed.
          </div>
        )}

        <div className="health-grid">
          {(preflight?.checks ?? []).map((c) => (
            <div key={c.id} className="health-card">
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
              {c.status !== "OK" && c.fix && c.fix !== "None" && (
                <div style={{ fontSize: 11.5 }}>
                  <strong>Fix:</strong> {c.fix}
                </div>
              )}
            </div>
          ))}
        </div>
      </section>

      <section className="panel">
        <div className="panel-header">
          <h2 className="panel-title">24/7 Scheduler Jobs &amp; Workers</h2>
        </div>
        <div className="table-scroll">
          <table className="tabular responsive-cards">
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
                  <td data-label="Job"><strong>{j.label}</strong></td>
                  <td data-label="Schedule" className="muted">{j.schedule}</td>
                  <td data-label="Status">
                    <span className={`pill ${j.last_error ? "danger" : "ok"}`}>{j.status}</span>
                  </td>
                  <td data-label="Cycles">{j.cycle_count}</td>
                  <td data-label="Last Run">{fmtUtc(j.last_run_at)}</td>
                  <td data-label="Next Run">{fmtUtc(j.next_run_at)}</td>
                  <td data-label="Error" className={j.last_error ? "neg reason-cell" : "muted"}>{j.last_error || "None"}</td>
                </tr>
              ))}
              {schedJobs.length === 0 && (
                <tr className="empty-row">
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
          <h2 className="panel-title">Alerts ({alerts.length}) &amp; Error Logs ({logs.length})</h2>
        </div>
        <div className="info-grid">
          <div className="info-box">
            <h4>Recent Alerts</h4>
            {alerts.slice(0, 10).map((a) => (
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
            {logs.slice(0, 10).map((l) => (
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
            {logs.length === 0 && <div className="muted">No logs recorded.</div>}
          </div>
        </div>
      </section>
    </>
  );
}
