import { useEffect, useMemo, useRef, useState } from "react";
import {
  AreaSeries,
  ColorType,
  HistogramSeries,
  type IChartApi,
  type UTCTimestamp,
  createChart,
} from "lightweight-charts";
import {
  type BotItem,
  type BotPerformanceResponse,
  type ModelPerformanceResponse,
  fetchBotPerformance,
  fetchModelPerformance,
} from "../api";
import {
  DateRangeBar,
  type DateRangeSelection,
  type DisplayTimezone,
  buildIsoRangeBound,
  validateCustomRange,
} from "./DateRangeBar";
import { useTheme } from "../context/ThemeContext";

interface PerformanceTabProps {
  bots: BotItem[];
}

function fmtUsd(val: number, signed = false): string {
  if (!Number.isFinite(val)) return "$0.00";
  const sign = signed && val > 0 ? "+" : val < 0 ? "-" : "";
  return `${sign}$${Math.abs(val).toLocaleString(undefined, {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  })}`;
}

function fmtPct(val: number | null | undefined, signed = false): string {
  if (val === null || val === undefined || !Number.isFinite(val)) return "—";
  const pct = val * 100;
  const sign = signed && pct > 0 ? "+" : "";
  return `${sign}${pct.toFixed(2)}%`;
}

function fmtTs(iso: string | null | undefined, tz: DisplayTimezone): string {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return new Intl.DateTimeFormat("en-GB", {
    timeZone: tz,
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  }).format(d);
}

function defaultDateOffset(daysAgo: number): string {
  const d = new Date(Date.now() - daysAgo * 86_400_000);
  return d.toISOString().slice(0, 10);
}

function EquityDrawdownChart({
  series,
}: {
  series: BotPerformanceResponse["equity_series"];
}) {
  const { resolved: themeMode } = useTheme();
  const elRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    const el = elRef.current;
    if (!el || series.length === 0) return;

    const isLight = themeMode === "light";
    const chart: IChartApi = createChart(el, {
      layout: {
        background: { type: ColorType.Solid, color: isLight ? "#ffffff" : "#0d131f" },
        textColor: isLight ? "#334155" : "#94a3b8",
        fontFamily: "Inter, ui-sans-serif, system-ui, sans-serif",
      },
      grid: {
        vertLines: { color: isLight ? "rgba(148, 163, 184, 0.25)" : "rgba(30, 41, 59, 0.5)" },
        horzLines: { color: isLight ? "rgba(148, 163, 184, 0.25)" : "rgba(30, 41, 59, 0.5)" },
      },
      rightPriceScale: {
        borderColor: isLight ? "#cbd5e1" : "#1e293b",
        scaleMargins: { top: 0.1, bottom: 0.3 },
      },
      timeScale: {
        borderColor: isLight ? "#cbd5e1" : "#1e293b",
        timeVisible: true,
        secondsVisible: false,
      },
      width: el.clientWidth,
      height: 270,
    });

    const eqSeries = chart.addSeries(AreaSeries, {
      lineColor: "#10b981",
      topColor: "rgba(16, 185, 129, 0.28)",
      bottomColor: "rgba(16, 185, 129, 0.02)",
      lineWidth: 2,
    });

    const ddSeries = chart.addSeries(HistogramSeries, {
      priceScaleId: "dd",
      color: "rgba(244, 63, 94, 0.45)",
      priceFormat: { type: "percent" },
    });
    chart.priceScale("dd").applyOptions({
      scaleMargins: { top: 0.72, bottom: 0 },
    });

    // Deduplicate & sort strictly ascending UTC seconds for lightweight-charts
    const byTime = new Map<number, { equity: number; ddPct: number }>();
    for (const pt of series) {
      const ms = Date.parse(pt.timestamp);
      if (!Number.isFinite(ms)) continue;
      const t = Math.floor(ms / 1000);
      byTime.set(t, { equity: pt.equity, ddPct: -(pt.drawdown_pct * 100) });
    }
    const sorted = Array.from(byTime.entries()).sort((a, b) => a[0] - b[0]);

    eqSeries.setData(sorted.map(([t, v]) => ({ time: t as UTCTimestamp, value: v.equity })));
    ddSeries.setData(sorted.map(([t, v]) => ({ time: t as UTCTimestamp, value: v.ddPct })));
    chart.timeScale().fitContent();

    const ro = new ResizeObserver((entries) => {
      const rect = entries[0]?.contentRect;
      if (rect && rect.width > 0) {
        chart.applyOptions({ width: Math.floor(rect.width) });
      }
    });
    ro.observe(el);

    return () => {
      ro.disconnect();
      chart.remove();
    };
  }, [series, themeMode]);

  if (series.length === 0) {
    return (
      <div className="empty-chart-box">
        No equity points recorded in this date window.
      </div>
    );
  }
  return <div ref={elRef} className="perf-chart-canvas" />;
}

export function PerformanceTab({ bots }: PerformanceTabProps) {
  const [subView, setSubView] = useState<"models" | "bots">("bots");
  const [accountEnv, setAccountEnv] = useState<"demo" | "real">("demo");
  const [botMode, setBotMode] = useState<"all" | "approved" | "experimental">("all");
  const [selectedBotId, setSelectedBotId] = useState<string>("");
  const [dateRange, setDateRange] = useState<DateRangeSelection>({
    range: "30d",
    customStart: defaultDateOffset(30),
    customEnd: defaultDateOffset(0),
    timezone: "UTC",
  });

  const [modelPerf, setModelPerf] = useState<ModelPerformanceResponse | null>(null);
  const [botPerf, setBotPerf] = useState<BotPerformanceResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const reqSeqRef = useRef(0);

  const botOptions = useMemo(() => {
    const list = [{ value: "", label: "All Bots" }];
    const seen = new Set<string>();
    for (const b of bots) {
      const k = b.symbol === "ALL_MARKET_AI" ? "ALL_MARKET_AI" : `${b.symbol}:${b.market_type}`;
      if (!seen.has(k)) {
        seen.add(k);
        list.push({ value: k, label: `${b.symbol} (${b.market_type})` });
      }
    }
    return list;
  }, [bots]);

  useEffect(() => {
    if (dateRange.range === "custom") {
      const vErr = validateCustomRange(dateRange.customStart, dateRange.customEnd, dateRange.timezone);
      if (vErr) {
        setErr(vErr);
        return;
      }
    }

    const controller = new AbortController();
    const seq = ++reqSeqRef.current;
    setLoading(true);
    setErr(null);

    const fromIso =
      dateRange.range === "custom"
        ? buildIsoRangeBound(dateRange.customStart, dateRange.timezone, false) ?? undefined
        : undefined;
    const toIso =
      dateRange.range === "custom"
        ? buildIsoRangeBound(dateRange.customEnd, dateRange.timezone, true) ?? undefined
        : undefined;

    const run = async () => {
      try {
        if (subView === "models") {
          const res = await fetchModelPerformance(
            {
              range: dateRange.range,
              from: fromIso,
              to: toIso,
              account_env: accountEnv,
            },
            controller.signal
          );
          if (seq !== reqSeqRef.current) return;
          setModelPerf(res);
        } else {
          const res = await fetchBotPerformance(
            {
              range: dateRange.range,
              from: fromIso,
              to: toIso,
              account_env: accountEnv,
              bot_id: selectedBotId || undefined,
              mode: botMode,
            },
            controller.signal
          );
          if (seq !== reqSeqRef.current) return;
          setBotPerf(res);
        }
      } catch (e) {
        if (seq !== reqSeqRef.current) return;
        if (e instanceof DOMException && e.name === "AbortError") return;
        setErr(e instanceof Error ? e.message : "Failed to load performance analytics");
      } finally {
        if (seq === reqSeqRef.current) setLoading(false);
      }
    };

    void run();
    return () => {
      controller.abort();
    };
  }, [subView, accountEnv, botMode, selectedBotId, dateRange]);

  const maxAbsBaselineBar = useMemo(() => {
    const items = modelPerf?.oos_vs_baseline ?? [];
    let m = 0.01;
    for (const it of items) {
      m = Math.max(m, Math.abs(it.model_return_pct), Math.abs(it.buy_and_hold_pct), Math.abs(it.ma_crossover_pct));
    }
    return m;
  }, [modelPerf]);

  return (
    <div className="perf-panel-wrap">
      <div className="perf-top-controls">
        <div className="segmented">
          <button
            type="button"
            className={`seg-btn ${subView === "bots" ? "active" : ""}`}
            onClick={() => setSubView("bots")}
          >
            AI Bot Performance
          </button>
          <button
            type="button"
            className={`seg-btn ${subView === "models" ? "active" : ""}`}
            onClick={() => setSubView("models")}
          >
            AI Model Performance
          </button>
        </div>

        <div className="perf-env-controls">
          <div className="segmented" title="Demo and Real records are strictly separated">
            <button
              type="button"
              className={`seg-btn ${accountEnv === "demo" ? "active" : ""}`}
              onClick={() => setAccountEnv("demo")}
            >
              DEMO Account
            </button>
            <button
              type="button"
              className={`seg-btn ${accountEnv === "real" ? "active" : ""}`}
              onClick={() => setAccountEnv("real")}
            >
              REAL Account (Isolated)
            </button>
          </div>

          {subView === "bots" && (
            <>
              <select
                className="select-sm"
                value={botMode}
                onChange={(e) => setBotMode(e.target.value as "all" | "approved" | "experimental")}
                title="Filter by execution mode"
              >
                <option value="all">Mode: All</option>
                <option value="approved">Mode: Approved Only</option>
                <option value="experimental">Mode: Experimental Demo</option>
              </select>
              <select
                className="select-sm"
                value={selectedBotId}
                onChange={(e) => setSelectedBotId(e.target.value)}
                title="Filter by bot"
              >
                {botOptions.map((o) => (
                  <option key={o.value} value={o.value}>
                    {o.label}
                  </option>
                ))}
              </select>
            </>
          )}
        </div>
      </div>

      <DateRangeBar value={dateRange} onChange={setDateRange} disabled={loading} />

      {err && <div className="inline-warn">{err}</div>}
      {loading && <div className="muted" style={{ padding: "6px 0" }}>Loading analytics...</div>}

      {/* SUB-VIEW 1: AI BOT PERFORMANCE */}
      {subView === "bots" && botPerf && (
        <div className="perf-section">
          <div className="muted" style={{ fontSize: 11.5 }}>
            Window ({dateRange.timezone}):{" "}
            <strong>{fmtTs(botPerf.from_utc, dateRange.timezone)}</strong> →{" "}
            <strong>{fmtTs(botPerf.to_utc, dateRange.timezone)}</strong> · Env:{" "}
            <strong style={{ textTransform: "uppercase" }}>{botPerf.account_env}</strong>
            {botPerf.no_data && (
              <span className="pill idle" style={{ marginLeft: 8 }}>
                NO DATA IN WINDOW
              </span>
            )}
          </div>

          <div className="perf-kpi-grid tabular">
            <div className="perf-kpi-card">
              <div className="kpi-label">Net Realized PnL</div>
              <div className={`perf-kpi-val ${botPerf.summary.realized_pnl_net_usdt >= 0 ? "pos" : "neg"}`}>
                {fmtUsd(botPerf.summary.realized_pnl_net_usdt, true)}
              </div>
              <div className="kpi-sub">
                Fees {fmtUsd(botPerf.summary.total_fees_usdt)} · Funding {fmtUsd(botPerf.summary.total_funding_usdt)}
              </div>
            </div>
            <div className="perf-kpi-card">
              <div className="kpi-label">Open Unrealized PnL</div>
              <div className={`perf-kpi-val ${botPerf.summary.unrealized_pnl_usdt >= 0 ? "pos" : "neg"}`}>
                {fmtUsd(botPerf.summary.unrealized_pnl_usdt, true)}
              </div>
              <div className="kpi-sub">Open trades: {botPerf.summary.open_trade_count}</div>
            </div>
            <div className="perf-kpi-card">
              <div className="kpi-label">Win Rate &amp; Profit Factor</div>
              <div className="perf-kpi-val">{fmtPct(botPerf.summary.win_rate)}</div>
              <div className="kpi-sub">
                {botPerf.summary.wins}W / {botPerf.summary.losses}L · PF {botPerf.summary.profit_factor.toFixed(2)}
              </div>
            </div>
            <div className="perf-kpi-card">
              <div className="kpi-label">Trades &amp; Max Drawdown</div>
              <div className="perf-kpi-val">{botPerf.summary.trade_count}</div>
              <div className="kpi-sub">
                Closed {botPerf.summary.closed_trade_count} · Max DD {fmtPct(botPerf.summary.max_drawdown_pct)}
              </div>
            </div>
            <div className="perf-kpi-card">
              <div className="kpi-label">Dynamic Leverage</div>
              <div className="perf-kpi-val">
                {botPerf.leverage_stats.avg_leverage > 0 ? `${botPerf.leverage_stats.avg_leverage.toFixed(1)}x` : "—"}
              </div>
              <div className="kpi-sub">
                Min {botPerf.leverage_stats.min_leverage}x · Max {botPerf.leverage_stats.max_leverage}x
              </div>
            </div>
          </div>

          <div>
            <h3 className="panel-title" style={{ marginBottom: 8 }}>
              Equity Curve (Green) &amp; Drawdown % (Red)
            </h3>
            <EquityDrawdownChart series={botPerf.equity_series} />
          </div>

          {botPerf.markers.length > 0 && (
            <div className="perf-markers-box">
              <h3 className="panel-title" style={{ marginBottom: 6 }}>
                Safety Pause &amp; Kill-Switch Markers ({botPerf.markers.length})
              </h3>
              <div className="marker-list">
                {botPerf.markers.slice(0, 12).map((m, i) => (
                  <div key={`${m.timestamp}-${i}`} className="marker-row">
                    <span className={`pill ${m.type === "KILL_SWITCH" ? "danger" : "warn"}`}>
                      {m.label}
                    </span>
                    <span className="tabular muted">{fmtTs(m.timestamp, dateRange.timezone)}</span>
                    <span className="marker-detail">{m.detail}</span>
                  </div>
                ))}
              </div>
            </div>
          )}

          <div className="table-scroll">
            <h3 className="panel-title" style={{ marginBottom: 8 }}>Per-Bot Breakdown</h3>
            <table className="tabular">
              <thead>
                <tr>
                  <th>Bot</th>
                  <th>Mode</th>
                  <th>Status</th>
                  <th>Trades (Open)</th>
                  <th>Win Rate</th>
                  <th>Net Realized PnL</th>
                  <th>Unrealized PnL</th>
                  <th>Fees / Funding</th>
                  <th>Avg / Max Lev</th>
                  <th>Max DD</th>
                </tr>
              </thead>
              <tbody>
                {botPerf.per_bot.map((b) => (
                  <tr key={b.bot_id}>
                    <td>
                      <strong>{b.symbol}</strong>
                      <span className="lev-sub">{b.market_type}</span>
                    </td>
                    <td><span className="pill info">{b.execution_mode}</span></td>
                    <td>
                      <span className={`pill ${b.kill_switch_triggered ? "danger" : b.running ? "ok" : "idle"}`}>
                        {b.kill_switch_triggered ? "KILL SWITCH" : b.running ? "RUNNING" : "STOPPED"}
                      </span>
                    </td>
                    <td>{b.trade_count} ({b.open_trades})</td>
                    <td>{fmtPct(b.win_rate)}</td>
                    <td className={b.realized_pnl_net_usdt >= 0 ? "pos" : "neg"}>
                      {fmtUsd(b.realized_pnl_net_usdt, true)}
                    </td>
                    <td className={b.unrealized_pnl_usdt >= 0 ? "pos" : "neg"}>
                      {fmtUsd(b.unrealized_pnl_usdt, true)}
                    </td>
                    <td>{fmtUsd(b.total_fees_usdt)} / {fmtUsd(b.total_funding_usdt)}</td>
                    <td>{b.avg_leverage.toFixed(1)}x / {b.max_leverage}x</td>
                    <td>{fmtPct(b.max_drawdown_pct)}</td>
                  </tr>
                ))}
                {botPerf.per_bot.length === 0 && (
                  <tr>
                    <td colSpan={10} className="muted" style={{ textAlign: "center", padding: 16 }}>
                      No bot trades recorded for the selected window, mode, and account environment.
                    </td>
                  </tr>
                )}
              </tbody>
            </table>
          </div>
        </div>
      )}

      {/* SUB-VIEW 2: AI MODEL PERFORMANCE */}
      {subView === "models" && modelPerf && (
        <div className="perf-section">
          <div className="muted" style={{ fontSize: 11.5 }}>
            Window ({dateRange.timezone}):{" "}
            <strong>{fmtTs(modelPerf.from_utc, dateRange.timezone)}</strong> →{" "}
            <strong>{fmtTs(modelPerf.to_utc, dateRange.timezone)}</strong> · Env:{" "}
            <strong style={{ textTransform: "uppercase" }}>{modelPerf.account_env}</strong>
            {modelPerf.no_data && (
              <span className="pill idle" style={{ marginLeft: 8 }}>
                NO DATA IN WINDOW
              </span>
            )}
          </div>

          <div className="perf-kpi-grid tabular">
            <div className="perf-kpi-card">
              <div className="kpi-label">Models Evaluated</div>
              <div className="perf-kpi-val">{modelPerf.summary.total_models}</div>
              <div className="kpi-sub">
                Active {modelPerf.summary.active_models} · Approved {modelPerf.summary.approved_models}
              </div>
            </div>
            <div className="perf-kpi-card">
              <div className="kpi-label">Promotions / Rollbacks</div>
              <div className="perf-kpi-val">
                {modelPerf.summary.promoted_count} / {modelPerf.summary.rolled_back_count}
              </div>
              <div className="kpi-sub">Rejected: {modelPerf.summary.rejected_count}</div>
            </div>
            <div className="perf-kpi-card">
              <div className="kpi-label">Avg OOS Return</div>
              <div className={`perf-kpi-val ${modelPerf.summary.avg_oos_return_pct >= 0 ? "pos" : "neg"}`}>
                {fmtPct(modelPerf.summary.avg_oos_return_pct, true)}
              </div>
              <div className="kpi-sub">Avg Sharpe: {modelPerf.summary.avg_oos_sharpe.toFixed(2)}</div>
            </div>
            <div className="perf-kpi-card">
              <div className="kpi-label">Best Model OOS</div>
              <div className={`perf-kpi-val ${modelPerf.summary.best_oos_return_pct >= 0 ? "pos" : "neg"}`}>
                {fmtPct(modelPerf.summary.best_oos_return_pct, true)}
              </div>
              <div className="kpi-sub">{modelPerf.summary.best_model_tag || "—"}</div>
            </div>
            <div className="perf-kpi-card">
              <div className="kpi-label">Linked Live Trades ({modelPerf.account_env.toUpperCase()})</div>
              <div className={`perf-kpi-val ${modelPerf.summary.live_net_pnl_usdt >= 0 ? "pos" : "neg"}`}>
                {fmtUsd(modelPerf.summary.live_net_pnl_usdt, true)}
              </div>
              <div className="kpi-sub">
                {modelPerf.summary.live_trades_linked} trades · Win {fmtPct(modelPerf.summary.live_win_rate)}
              </div>
            </div>
          </div>

          {modelPerf.oos_vs_baseline.length > 0 && (
            <div className="baseline-chart-box">
              <div className="baseline-chart-head">
                <h3 className="panel-title">OOS Return vs Baselines (After Costs)</h3>
                <div className="baseline-legend">
                  <span><i className="leg-dot model" /> LightGBM OOS</span>
                  <span><i className="leg-dot bh" /> Buy &amp; Hold</span>
                  <span><i className="leg-dot ma" /> MA Crossover</span>
                </div>
              </div>
              <div className="baseline-bars-list tabular">
                {modelPerf.oos_vs_baseline.map((row) => (
                  <div key={row.version_tag} className="baseline-row">
                    <div className="baseline-label">
                      <strong>{row.version_tag}</strong>
                      <span className="muted">{row.symbol}</span>
                    </div>
                    <div className="baseline-bars">
                      {[
                        { cls: "model", val: row.model_return_pct, lbl: "Model" },
                        { cls: "bh", val: row.buy_and_hold_pct, lbl: "B&H" },
                        { cls: "ma", val: row.ma_crossover_pct, lbl: "MA" },
                      ].map((bar) => (
                        <div key={bar.cls} className="bar-line">
                          <span className="bar-tag">{bar.lbl}</span>
                          <div className="bar-track">
                            <div
                              className={`bar-fill ${bar.cls} ${bar.val < 0 ? "neg-bar" : ""}`}
                              style={{
                                width: `${Math.min(100, (Math.abs(bar.val) / maxAbsBaselineBar) * 100)}%`,
                              }}
                            />
                          </div>
                          <span className={`bar-val ${bar.val >= 0 ? "pos" : "neg"}`}>
                            {fmtPct(bar.val, true)}
                          </span>
                        </div>
                      ))}
                    </div>
                  </div>
                ))}
              </div>
            </div>
          )}

          <div className="table-scroll">
            <h3 className="panel-title" style={{ marginBottom: 8 }}>Model Version Comparison</h3>
            <table className="tabular">
              <thead>
                <tr>
                  <th>Version</th>
                  <th>Status / Gate</th>
                  <th>OOS Return</th>
                  <th>Sharpe / PF</th>
                  <th>OOS Max DD</th>
                  <th>vs Buy &amp; Hold</th>
                  <th>vs MA</th>
                  <th>Live Trades / Net PnL</th>
                  <th>Created ({dateRange.timezone})</th>
                </tr>
              </thead>
              <tbody>
                {modelPerf.models.map((m) => (
                  <tr key={m.id}>
                    <td>
                      <strong>{m.version_tag}</strong>
                      <span className="lev-sub">{m.symbol} · {m.timeframe}</span>
                    </td>
                    <td>
                      <span
                        className={`pill ${
                          m.status === "active"
                            ? "ok"
                            : m.status === "rolled_back"
                            ? "warn"
                            : m.status === "rejected"
                            ? "danger"
                            : "idle"
                        }`}
                      >
                        {m.status}
                      </span>{" "}
                      <span className={`pill ${m.approved_for_auto ? "ok" : "warn"}`}>
                        {m.approved_for_auto ? "APPROVED" : "UNAPPROVED"}
                      </span>
                    </td>
                    <td className={m.oos_return_pct >= 0 ? "pos" : "neg"}>
                      {fmtPct(m.oos_return_pct, true)}
                    </td>
                    <td>{m.oos_sharpe.toFixed(2)} / {m.oos_profit_factor.toFixed(2)}</td>
                    <td>{fmtPct(m.oos_max_drawdown_pct)}</td>
                    <td className={(m.alpha_vs_bh_pct ?? 0) >= 0 ? "pos" : "neg"}>
                      {m.buy_and_hold_return_pct !== null
                        ? `${fmtPct(m.buy_and_hold_return_pct, true)} (α ${fmtPct(m.alpha_vs_bh_pct, true)})`
                        : "—"}
                    </td>
                    <td className={(m.alpha_vs_ma_pct ?? 0) >= 0 ? "pos" : "neg"}>
                      {m.ma_crossover_return_pct !== null
                        ? `${fmtPct(m.ma_crossover_return_pct, true)} (α ${fmtPct(m.alpha_vs_ma_pct, true)})`
                        : "—"}
                    </td>
                    <td className={m.live_net_pnl_usdt >= 0 ? "pos" : "neg"}>
                      {m.live_trade_count} · {fmtUsd(m.live_net_pnl_usdt, true)}
                    </td>
                    <td>{fmtTs(m.created_at, dateRange.timezone)}</td>
                  </tr>
                ))}
                {modelPerf.models.length === 0 && (
                  <tr>
                    <td colSpan={9} className="muted" style={{ textAlign: "center", padding: 16 }}>
                      No models evaluated or traded in this date window.
                    </td>
                  </tr>
                )}
              </tbody>
            </table>
          </div>

          {modelPerf.timeline.length > 0 && (
            <div className="perf-markers-box">
              <h3 className="panel-title" style={{ marginBottom: 6 }}>
                Promotion &amp; Rollback Timeline
              </h3>
              <div className="marker-list">
                {modelPerf.timeline.slice(0, 15).map((ev, idx) => (
                  <div key={`${ev.timestamp}-${idx}`} className="marker-row">
                    <span
                      className={`pill ${
                        ev.event === "promoted"
                          ? "ok"
                          : ev.event === "rollback" || ev.event === "rolled_back"
                          ? "warn"
                          : ev.event === "rejected"
                          ? "danger"
                          : "info"
                      }`}
                    >
                      {ev.event}
                    </span>
                    <span className="tabular muted">{fmtTs(ev.timestamp, dateRange.timezone)}</span>
                    <span className="marker-detail">
                      {ev.version_tag ? `${ev.version_tag}: ` : ""}
                      {ev.detail}
                    </span>
                  </div>
                ))}
              </div>
            </div>
          )}
        </div>
      )}
    </div>
  );
}
