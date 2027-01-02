import { useEffect, useState } from "react";
import { useNavigate } from "react-router-dom";
import {
  type BotPerformanceResponse,
  fetchBotPerformance,
  resetKillSwitch,
  startBot,
  stopBot,
  triggerKillSwitch,
} from "../api";
import { useAppData } from "../context/AppDataContext";
import { LivePositionsTable } from "../components/LivePositionsTable";
import { fmtPct, fmtUsd } from "../utils/format";

export function OverviewPage() {
  const {
    overview,
    account,
    livePositions,
    loading,
    busy,
    busyAction,
    setBusyAction,
    setError,
    setNotice,
    refreshAll,
    setFocusedChart,
  } = useAppData();
  const navigate = useNavigate();
  const [profitRange, setProfitRange] = useState<"7d" | "30d" | "90d" | "all">("30d");
  const [profitWindow, setProfitWindow] = useState<BotPerformanceResponse | null>(null);

  useEffect(() => {
    if (profitRange === "all") {
      setProfitWindow(null);
      return;
    }
    const ctrl = new AbortController();
    fetchBotPerformance({ range: profitRange, account_env: "demo", mode: "all" }, ctrl.signal)
      .then((res) => setProfitWindow(res))
      .catch(() => null);
    return () => ctrl.abort();
  }, [profitRange, overview?.summary.closed_trades]);

  if (loading && !overview) {
    return <div className="state-box">Loading overview...</div>;
  }

  const primaryBot =
    (overview?.bots ?? []).find((b) => b.symbol === "ALL_MARKET_AI") ?? overview?.bots?.[0] ?? null;

  const netProfit =
    profitRange === "all"
      ? (overview?.summary.realized_pnl ?? 0)
      : (profitWindow?.summary.realized_pnl_net_usdt ?? 0);
  const closedCount =
    profitRange === "all"
      ? (overview?.summary.closed_trades ?? 0)
      : (profitWindow?.summary.closed_trade_count ?? 0);
  const maxDd = account?.max_drawdown_pct ?? overview?.summary.max_drawdown_pct ?? 0;

  const liveUnrealized = livePositions.reduce((sum, p) => sum + p.unrealized_pnl_usdt, 0);
  const displayUnrealized =
    account && Math.abs(account.total_unrealized_pnl_usdt) > 0
      ? account.total_unrealized_pnl_usdt
      : liveUnrealized;

  const openCount = account?.open_positions_count ?? livePositions.length;
  const maxOpen = account?.max_open_trades ?? 5;
  const openRiskPct = (account?.total_open_risk_pct ?? 0) * 100;
  const dailyLossPct = (account?.daily_loss_used_pct ?? 0) * 100;

  const safety = overview?.latest_safety_decision;
  const schedOk = !(overview?.scheduler_jobs ?? []).some((j) => Boolean(j.last_error));
  const pendingAccountingCount = (overview?.trades ?? []).filter(
    (t) => t.status === "closed" && (t.accounting_status === "pending" || t.exit_price == null || t.pnl == null)
  ).length;

  async function runBotAction(actionKey: string, fn: () => Promise<unknown>, msg: string) {
    if (busy) return;
    setBusyAction(actionKey);
    setError(null);
    setNotice(null);
    try {
      await fn();
      setNotice(msg);
      await refreshAll(false);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Action failed");
    } finally {
      setBusyAction(null);
    }
  }

  return (
    <>
      {account?.degraded && (
        <div className="inline-warn" role="status" style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 10, flexWrap: "wrap" }}>
          <span>
            <strong>Stale / Degraded Exchange Sync:</strong>{" "}
            {account.degraded_reason || "Binance Demo temporarily unreachable — showing last cached state."}
          </span>
          <div style={{ display: "flex", gap: 6 }}>
            <button type="button" className="btn-ghost btn-sm" disabled={busy} onClick={() => void refreshAll(false)}>
              Retry Sync
            </button>
            <button type="button" className="btn-ghost btn-sm" onClick={() => navigate("/system-health")}>
              System Health →
            </button>
          </div>
        </div>
      )}

      {pendingAccountingCount > 0 && (
        <div className="inline-warn" role="status" style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 10, flexWrap: "wrap" }}>
          <span>
            <strong>{pendingAccountingCount} closed trade(s) pending accounting backfill</strong> — unknown exit/PnL values are shown as Pending (never $0.00).
          </span>
          <button type="button" className="btn-ghost btn-sm" onClick={() => navigate("/history")}>
            Open History &amp; Backfill →
          </button>
        </div>
      )}

      {/* KPI Strip */}
      <section className="kpi-strip tabular" aria-label="Account Key Metrics">
        <div className="kpi-card">
          <div className="kpi-label">
            <span>Demo Balance</span>
            <span className="pill info">FUTURES</span>
          </div>
          <div className="kpi-main">
            {fmtUsd(account?.margin_balance_usdt ?? account?.available_usdt ?? 0)}
          </div>
          <div className="kpi-sub-row">
            <span>Available: {fmtUsd(account?.available_usdt ?? 0)}</span>
            <span>Margin Used: {fmtUsd(account?.margin_used_usdt ?? 0)}</span>
          </div>
        </div>

        <div className="kpi-card">
          <div className="kpi-label">
            <span>Net Profit ({profitRange.toUpperCase()})</span>
            <div className="segmented">
              {(["7d", "30d", "90d", "all"] as const).map((r) => (
                <button
                  key={r}
                  type="button"
                  className={profitRange === r ? "seg-btn active" : "seg-btn"}
                  onClick={() => setProfitRange(r)}
                >
                  {r.toUpperCase()}
                </button>
              ))}
            </div>
          </div>
          <div className={`kpi-main ${netProfit >= 0 ? "pos" : "neg"}`}>
            {netProfit >= 0 ? "▲ " : "▼ "}
            {fmtUsd(netProfit, true)}
          </div>
          <div className="kpi-sub-row">
            <span>Unrealized: {fmtUsd(displayUnrealized, true)}</span>
            <span>Closed: {closedCount} · Max DD: {fmtPct(maxDd)}</span>
          </div>
        </div>

        <div className="kpi-card">
          <div className="kpi-label">
            <span>Risk Budget</span>
            <span className="pill ok">LOCKED</span>
          </div>
          <div className="gauge-list">
            <div className="gauge-item">
              <div className="gauge-head">
                <span>Open Trades</span>
                <strong>{openCount} / {maxOpen}</strong>
              </div>
              <div className="gauge-track">
                <div
                  className={`gauge-fill ${openCount >= maxOpen ? "danger" : ""}`}
                  style={{ width: `${Math.min(100, (openCount / Math.max(1, maxOpen)) * 100)}%` }}
                />
              </div>
            </div>
            <div className="gauge-item" title={account?.open_risk_explanation || ""}>
              <div className="gauge-head">
                <span>Open Risk / Daily Loss</span>
                <strong>
                  {fmtUsd(account?.actual_open_risk_usdt ?? 0)} ({openRiskPct.toFixed(2)}% wallet) /{" "}
                  {dailyLossPct.toFixed(2)}%
                </strong>
              </div>
              <div className="gauge-track">
                <div
                  className={`gauge-fill ${
                    Math.max((account?.actual_open_risk_pct_budget ?? 0) * 100, dailyLossPct) >= 2.2
                      ? "warn"
                      : ""
                  }`}
                  style={{
                    width: `${Math.min(
                      100,
                      (Math.max((account?.actual_open_risk_pct_budget ?? openRiskPct / 100) * 100, dailyLossPct) /
                        3) *
                        100
                    )}%`,
                  }}
                />
              </div>
              {account?.simulated_capital_usdt != null && (
                <div className="kpi-sub-row" style={{ marginTop: 2 }}>
                  <span>
                    Budget ({fmtUsd(account.simulated_capital_usdt)}):{" "}
                    {((account.actual_open_risk_pct_budget ?? 0) * 100).toFixed(2)}% /{" "}
                    {((account.max_total_open_risk_pct ?? 0.03) * 100).toFixed(0)}%
                  </span>
                </div>
              )}
            </div>
          </div>
        </div>

        <div className="kpi-card">
          <div className="kpi-label">
            <span>System Status</span>
            <span className={`pill ${schedOk && !account?.degraded ? "ok" : "warn"}`}>
              {schedOk && !account?.degraded ? "OK" : "CHECK"}
            </span>
          </div>
          <div className="kpi-main" style={{ fontSize: 16 }}>
            Safety: {safety?.decision ?? "UNSCANNED"}
          </div>
          <div className="kpi-sub-row">
            <span>Real Mode: OFF</span>
            <button type="button" className="btn-ghost btn-sm" onClick={() => navigate("/system-health")}>
              System Health →
            </button>
          </div>
        </div>
      </section>

      {/* Primary Engine Quick Controls */}
      {primaryBot && (
        <section className="panel">
          <div className="panel-header" style={{ marginBottom: 8 }}>
            <div>
              <h2 className="panel-title">Primary Engine — {primaryBot.symbol}</h2>
              <span className="muted">
                Mode: <strong>{primaryBot.execution_mode}</strong> · Model:{" "}
                <strong>{primaryBot.active_model_display || "No valid model"}</strong>
              </span>
            </div>
            <div className="bot-controls-row">
              {primaryBot.active_model_valid && primaryBot.active_model_approved ? (
                <span className="pill ok" title="Validated walk-forward ML model is active for scoring">
                  AI MODEL ACTIVE
                </span>
              ) : (
                <>
                  <span
                    className="pill idle"
                    title="No ML model passed the strict 90-day real-Binance OOS gate — AI auto-trading stays Signal-Only"
                  >
                    AI SIGNAL-ONLY (NO VALID MODEL)
                  </span>
                  {primaryBot.execution_mode === "experimental_demo_auto" && (
                    <span className="pill warn" title="Operator enabled Experimental Demo Auto — places demo trades using rule-based MTF fallback">
                      RULE FALLBACK (UNPROVEN)
                    </span>
                  )}
                </>
              )}
              <span
                className={`pill ${
                  primaryBot.kill_switch_triggered ? "danger" : primaryBot.running ? "ok" : "idle"
                }`}
              >
                {primaryBot.kill_switch_triggered
                  ? "KILL SWITCH"
                  : primaryBot.running
                  ? "RUNNING"
                  : "STOPPED"}
              </span>
              <button
                type="button"
                className="btn-emerald btn-sm"
                disabled={busy || primaryBot.running || primaryBot.kill_switch_triggered}
                onClick={() =>
                  void runBotAction(
                    "overview_start",
                    () => startBot(primaryBot.symbol, primaryBot.market_type),
                    `Started ${primaryBot.symbol}`
                  )
                }
              >
                {busyAction === "overview_start" ? "Starting..." : "Start"}
              </button>
              <button
                type="button"
                className="btn-ghost btn-sm"
                disabled={busy || !primaryBot.running}
                onClick={() =>
                  void runBotAction(
                    "overview_stop",
                    () => stopBot(primaryBot.symbol, primaryBot.market_type),
                    `Stopped ${primaryBot.symbol}`
                  )
                }
              >
                {busyAction === "overview_stop" ? "Stopping..." : "Stop"}
              </button>
              {primaryBot.kill_switch_triggered ? (
                <button
                  type="button"
                  className="btn-warn btn-sm"
                  disabled={busy}
                  onClick={() => {
                    if (window.confirm(`Reset Kill Switch on ${primaryBot.symbol}? Bot remains STOPPED.`)) {
                      void runBotAction(
                        "overview_reset_ks",
                        () => resetKillSwitch(primaryBot.symbol, primaryBot.market_type),
                        `Kill Switch reset on ${primaryBot.symbol}`
                      );
                    }
                  }}
                >
                  {busyAction === "overview_reset_ks" ? "Resetting..." : "Reset Kill Switch"}
                </button>
              ) : (
                <button
                  type="button"
                  className="btn-danger btn-sm"
                  disabled={busy}
                  onClick={() => {
                    if (window.confirm(`Trigger Kill Switch on ${primaryBot.symbol}? This stops all new entries.`)) {
                      void runBotAction(
                        "overview_ks",
                        () => triggerKillSwitch(primaryBot.symbol, primaryBot.market_type, "manual_overview_kill"),
                        `Kill Switch triggered on ${primaryBot.symbol}`
                      );
                    }
                  }}
                >
                  {busyAction === "overview_ks" ? "Triggering..." : "Kill Switch"}
                </button>
              )}
            </div>
          </div>

          {overview?.why_no_trades?.top_reasons && overview.why_no_trades.top_reasons.length > 0 && (
            <details className="expand-box">
              <summary>
                Status note: {overview.why_no_trades.top_reasons[0]}
              </summary>
              <ul style={{ margin: "6px 0 0 18px", padding: 0, fontSize: 12 }} className="muted">
                {overview.why_no_trades.top_reasons.map((r, idx) => (
                  <li key={idx}>{r}</li>
                ))}
              </ul>
            </details>
          )}
        </section>
      )}

      {/* Open Positions Summary */}
      <section className="panel">
        <div className="panel-header">
          <div>
            <h2 className="panel-title">Live Open Positions ({livePositions.length} / {maxOpen})</h2>
            <span className="muted">
              Exchange leverage · Net TP/SL projections after fees · Click any row to focus chart
            </span>
          </div>
          <button type="button" className="btn-ghost btn-sm" onClick={() => navigate("/trade")}>
            Open Trade Desk →
          </button>
        </div>

        <LivePositionsTable
          positions={livePositions}
          onSelectPosition={(p) => {
            setFocusedChart(p.symbol, p.market_type);
            navigate("/trade");
          }}
        />
      </section>
    </>
  );
}
