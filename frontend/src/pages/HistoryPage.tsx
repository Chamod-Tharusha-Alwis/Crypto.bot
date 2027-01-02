import { useEffect, useMemo, useState } from "react";
import { useNavigate } from "react-router-dom";
import {
  type IncomeReconciliationResponse,
  type ProfitReportResponse,
  type TradeItem,
  backfillAccountingNow,
  fetchIncomeReconciliation,
  fetchProfitReport,
} from "../api";
import { DataTable, type DataTableColumn } from "../components/DataTable";
import { LivePositionsTable } from "../components/LivePositionsTable";
import { PerformanceTab } from "../components/PerformanceTab";
import { useAppData } from "../context/AppDataContext";
import { fmtPct, fmtPrice, fmtUsd, fmtUtc, fmtVersion } from "../utils/format";

function isTradeUnproven(t: TradeItem): boolean {
  if (t.unproven) return true;
  const s = (t.strategy_name || "legacy").toLowerCase();
  return (
    s.includes("experimental") ||
    s.includes("fallback") ||
    s.includes("legacy") ||
    s.includes("test_demo")
  );
}

function isTradeAccountingPending(t: TradeItem): boolean {
  return t.accounting_status === "pending" || t.exit_price == null || t.pnl == null;
}

export function HistoryPage() {
  const { overview, livePositions, loading, setFocusedChart, setNotice, setError, refreshAll } = useAppData();
  const navigate = useNavigate();
  const [range, setRange] = useState<string>("30d");
  const [sideFilter, setSideFilter] = useState<string>("all");
  const [coinFilter, setCoinFilter] = useState<string>("");
  const [botFilter, setBotFilter] = useState<string>("");
  const [report, setReport] = useState<ProfitReportResponse | null>(null);
  const [reportError, setReportError] = useState<string | null>(null);
  const [incomeRecon, setIncomeRecon] = useState<IncomeReconciliationResponse | null>(null);
  const [backfilling, setBackfilling] = useState<boolean>(false);

  useEffect(() => {
    fetchIncomeReconciliation()
      .then((res) => setIncomeRecon(res))
      .catch(() => null);
  }, [overview?.summary.closed_trades]);

  useEffect(() => {
    setReportError(null);
    fetchProfitReport({
      range,
      direction: sideFilter,
      coin: coinFilter.trim() || undefined,
      bot: botFilter || undefined,
    })
      .then((r) => setReport(r))
      .catch((e) => setReportError(e instanceof Error ? e.message : "Failed to load profit report"));
  }, [range, sideFilter, coinFilter, botFilter, overview?.summary.closed_trades]);

  async function handleBackfillAccounting() {
    setBackfilling(true);
    setError(null);
    setNotice(null);
    try {
      const res = await backfillAccountingNow();
      setIncomeRecon(res.reconciliation);
      setNotice(
        `Accounting backfill complete: ${res.backfill.backfilled_count} updated, ${res.backfill.still_pending_count} still pending.`
      );
      const updatedReport = await fetchProfitReport({
        range,
        direction: sideFilter,
        coin: coinFilter.trim() || undefined,
        bot: botFilter || undefined,
      });
      setReport(updatedReport);
      await refreshAll(false);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Accounting backfill failed");
    } finally {
      setBackfilling(false);
    }
  }

  const closedTrades = useMemo(
    () =>
      (overview?.trades ?? []).filter((t) => {
        if (t.status !== "closed") return false;
        if (sideFilter !== "all" && t.side !== sideFilter) return false;
        if (coinFilter.trim() && !t.symbol.includes(coinFilter.trim().toUpperCase())) return false;
        return true;
      }),
    [overview?.trades, sideFilter, coinFilter]
  );

  function exportCsv() {
    const rows = report?.trades ?? [];
    const header = [
      "id",
      "symbol",
      "market_type",
      "side",
      "leverage",
      "qty",
      "entry_price",
      "exit_price",
      "fee",
      "funding_paid",
      "pnl",
      "exit_bucket",
      "reason",
      "opened_at",
      "closed_at",
    ];
    const lines = [
      header.join(","),
      ...rows.map((t) =>
        [
          t.id,
          t.symbol,
          t.market_type,
          t.side,
          t.leverage,
          t.qty,
          t.entry_price,
          t.exit_price ?? "pending",
          t.fee,
          t.funding_paid,
          t.pnl ?? "pending",
          t.exit_bucket,
          JSON.stringify(t.reason ?? ""),
          t.opened_at ?? "",
          t.closed_at ?? "",
        ].join(",")
      ),
    ];
    const blob = new Blob([lines.join("\n")], { type: "text/csv;charset=utf-8;" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `aegisquant_profit_report_${range}.csv`;
    a.click();
    URL.revokeObjectURL(url);
  }

  const columns: DataTableColumn<TradeItem>[] = [
    { key: "id", header: "#", sortValue: (t) => t.id, render: (t) => `#${t.id}` },
    {
      key: "symbol",
      header: "Coin",
      sortValue: (t) => t.symbol,
      render: (t) => (
        <div>
          <strong>{t.symbol}</strong>
          <span className="lev-sub">{t.market_type}</span>
        </div>
      ),
    },
    {
      key: "side",
      header: "Side",
      sortValue: (t) => t.side,
      render: (t) => <span className={`pill ${t.side === "long" ? "ok" : "danger"}`}>{t.side}</span>,
    },
    {
      key: "lev",
      header: "Lev",
      sortValue: (t) => t.selected_leverage ?? t.leverage,
      render: (t) => `${t.selected_leverage ?? t.leverage}x`,
    },
    {
      key: "prices",
      header: "Entry → Exit",
      sortValue: (t) => t.entry_price,
      render: (t) => (
        <span>
          ${fmtPrice(t.entry_price)} →{" "}
          {t.exit_price == null || t.accounting_status === "pending" ? (
            <span className="pill warn" title="Waiting for Binance Demo trade fill history backfill">
              Pending
            </span>
          ) : (
            `$${fmtPrice(t.exit_price)}`
          )}
        </span>
      ),
    },
    {
      key: "costs",
      header: "Fees / Funding",
      sortValue: (t) => t.fee + t.funding_paid,
      render: (t) =>
        isTradeAccountingPending(t) ? (
          <span className="muted">Pending</span>
        ) : (
          `${fmtUsd(t.fee)} / ${fmtUsd(t.funding_paid)}`
        ),
    },
    {
      key: "pnl",
      header: "Net PnL",
      sortValue: (t) => (isTradeAccountingPending(t) ? Number.NEGATIVE_INFINITY : (t.pnl ?? 0)),
      render: (t) => {
        if (isTradeAccountingPending(t)) {
          return (
            <span className="pill warn" title="Realized PnL not yet synced from Binance Demo history — never shown as $0.00">
              Pending
            </span>
          );
        }
        const v = t.pnl as number;
        return (
          <strong className={v >= 0 ? "pos" : "neg"}>
            {v >= 0 ? "▲ " : "▼ "}
            {fmtUsd(v, true)}
          </strong>
        );
      },
    },
    {
      key: "strategy",
      header: "Strategy / Entry",
      sortValue: (t) => t.strategy_name ?? "legacy",
      render: (t) => {
        const unproven = isTradeUnproven(t);
        return (
          <div>
            <strong>{t.strategy_name || "legacy"}</strong>
            {unproven && (
              <span
                className="pill warn"
                style={{ marginLeft: 4 }}
                title="Unproven experimental / fallback trade — not a walk-forward approved strategy"
              >
                UNPROVEN
              </span>
            )}
            <span className="lev-sub">
              {fmtVersion(t.strategy_version)}
              {t.timeframe ? ` · ${t.timeframe}` : ""}
              {t.confidence != null ? ` · ${(t.confidence * 100).toFixed(0)}%` : ""}
            </span>
          </div>
        );
      },
    },
    {
      key: "reason",
      header: "Exit Reason",
      sortValue: (t) => t.reason ?? "",
      render: (t) => (
        <span className="reason-cell" title={t.entry_reason ?? t.reason ?? ""}>
          {t.reason || "—"}
        </span>
      ),
    },
    {
      key: "closed_at",
      header: "Closed (UTC)",
      sortValue: (t) => t.closed_at ?? "",
      render: (t) => fmtUtc(t.closed_at),
    },
  ];

  const s = report?.summary;
  const b = report?.breakdown;

  return (
    <>
      <section className="panel">
        <div className="panel-header">
          <div>
            <h2 className="panel-title">Live Open Trades ({livePositions.length})</h2>
            <span className="muted">
              Same live exchange metrics, net TP/SL projections, strategy &amp; historical win rate as Overview and Trade
            </span>
          </div>
        </div>
        <LivePositionsTable
          positions={livePositions}
          onSelectPosition={(p) => {
            setFocusedChart(p.symbol, p.market_type);
            navigate("/trade");
          }}
        />
      </section>

      <section className="panel">
        <div className="panel-header">
          <div>
            <h2 className="panel-title">Profit Report Breakdown</h2>
            <span className="muted">Filter by date, bot, coin, and direction · matches Overview 1:1</span>
          </div>
          <div className="bot-controls-row">
            <div className="segmented">
              {["1d", "7d", "30d", "90d", "all"].map((rk) => (
                <button
                  key={rk}
                  type="button"
                  className={range === rk ? "seg-btn active" : "seg-btn"}
                  onClick={() => setRange(rk)}
                >
                  {rk.toUpperCase()}
                </button>
              ))}
            </div>
            <select aria-label="Filter by bot" value={botFilter} onChange={(e) => setBotFilter(e.target.value)}>
              <option value="">All Bots</option>
              {(overview?.bots ?? []).map((bot) => (
                <option key={`${bot.symbol}:${bot.market_type}`} value={`${bot.symbol}:${bot.market_type}`}>
                  {bot.symbol} ({bot.market_type})
                </option>
              ))}
            </select>
            <input
              placeholder="Coin (e.g. BTCUSDT)"
              value={coinFilter}
              onChange={(e) => setCoinFilter(e.target.value)}
              style={{ width: 130 }}
            />
            <button type="button" className="btn-ghost btn-sm" onClick={exportCsv}>
              Export CSV
            </button>
          </div>
        </div>

        {reportError && (
          <div className="banner danger" style={{ marginBottom: 10 }} role="alert">
            <span>{reportError}</span>
            <button
              type="button"
              className="btn-ghost btn-sm"
              onClick={() => {
                setReportError(null);
                void fetchProfitReport({
                  range,
                  direction: sideFilter,
                  coin: coinFilter.trim() || undefined,
                  bot: botFilter || undefined,
                })
                  .then((r) => setReport(r))
                  .catch((e) => setReportError(e instanceof Error ? e.message : "Failed to load profit report"));
              }}
            >
              Retry
            </button>
          </div>
        )}

        <div className="perf-kpi-grid tabular">
          <div className="perf-kpi-card">
            <span className="muted">Net Profit (After Costs)</span>
            <span className={`perf-kpi-val ${(s?.net_profit_usdt ?? 0) >= 0 ? "pos" : "neg"}`}>
              {fmtUsd(s?.net_profit_usdt ?? 0, true)}
            </span>
            <span className="muted">
              Unrealized: {fmtUsd(s?.unrealized_pnl_usdt ?? 0, true)} · Fees {fmtUsd(s?.total_fees_usdt ?? 0)}
              {(s?.pending_trades ?? 0) > 0 ? ` · ${s?.pending_trades} pending` : ""}
            </span>
          </div>
          <div className="perf-kpi-card">
            <span className="muted">Take-Profit Hits</span>
            <span className="perf-kpi-val pos">
              {b?.take_profit_hits.count ?? 0} ({fmtUsd(b?.take_profit_hits.total_gained_usdt ?? 0, true)})
            </span>
            <span className="muted">Avg Win: {fmtUsd(s?.avg_win_usdt ?? 0, true)}</span>
          </div>
          <div className="perf-kpi-card">
            <span className="muted">Stop-Loss Hits</span>
            <span className="perf-kpi-val neg">
              {b?.stop_loss_hits.count ?? 0} ({fmtUsd(b?.stop_loss_hits.total_lost_usdt ?? 0, true)})
            </span>
            <span className="muted">Avg Loss: {fmtUsd(s?.avg_loss_usdt ?? 0, true)}</span>
          </div>
          <div className="perf-kpi-card">
            <span className="muted">Early Exits / Manual</span>
            <span className="perf-kpi-val">
              {b?.early_exits.count ?? 0} / {b?.manual_closes.count ?? 0}
            </span>
            <span className="muted">
              Early {fmtUsd(b?.early_exits.net_pnl_usdt ?? 0, true)} · Manual{" "}
              {fmtUsd(b?.manual_closes.net_pnl_usdt ?? 0, true)}
            </span>
          </div>
          <div className="perf-kpi-card">
            <span className="muted">Win Rate / PF / Max DD</span>
            <span className="perf-kpi-val">
              {fmtPct(s?.win_rate ?? 0, false, 1)} · PF {(s?.profit_factor ?? 0).toFixed(2)}
            </span>
            <span className="muted">Max Drawdown: {fmtPct(s?.max_drawdown_pct ?? 0)}</span>
          </div>
        </div>

        {report?.by_strategy && report.by_strategy.length > 0 && (
          <div style={{ marginTop: 12 }}>
            <h3 style={{ margin: "0 0 6px", fontSize: 12.5, fontWeight: 700 }}>
              Net PnL by Strategy (After Fees &amp; Funding)
            </h3>
            <div className="table-scroll">
              <table className="tabular responsive-cards">
                <thead>
                  <tr>
                    <th>Strategy</th>
                    <th>Validation Status</th>
                    <th>Trades (W/L)</th>
                    <th>Win Rate</th>
                    <th>Fees / Funding</th>
                    <th>Profit Factor</th>
                    <th>Net PnL</th>
                  </tr>
                </thead>
                <tbody>
                  {report.by_strategy.map((row) => (
                    <tr key={row.strategy_name}>
                      <td data-label="Strategy"><strong>{row.strategy_name}</strong></td>
                      <td data-label="Status">
                        <span className={`pill ${row.unproven ? "warn" : "ok"}`}>
                          {row.unproven ? "UNPROVEN" : "VALIDATED"}
                        </span>
                      </td>
                      <td data-label="Trades">{row.trades} ({row.wins}W / {row.losses}L)</td>
                      <td data-label="Win Rate">{fmtPct(row.win_rate, false, 1)}</td>
                      <td data-label="Fees / Fund">{fmtUsd(row.fees_usdt)} / {fmtUsd(row.funding_usdt)}</td>
                      <td data-label="Profit Factor">{row.profit_factor.toFixed(2)}</td>
                      <td data-label="Net PnL" className={row.net_pnl_usdt >= 0 ? "pos" : "neg"}>
                        <strong>
                          {row.net_pnl_usdt >= 0 ? "▲ " : "▼ "}
                          {fmtUsd(row.net_pnl_usdt, true)}
                        </strong>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </div>
        )}

        {incomeRecon && (
          <div
            className="muted tabular"
            style={{
              marginTop: 10,
              padding: "8px 10px",
              borderRadius: 6,
              border: "1px solid var(--border)",
              display: "flex",
              flexWrap: "wrap",
              gap: 12,
              alignItems: "center",
              justifyContent: "space-between",
            }}
          >
            <div>
              <strong>Binance Demo Income Sync (tol ±${(incomeRecon.tolerance_usdt ?? 0.05).toFixed(2)}):</strong>{" "}
              DB Closed {fmtUsd(incomeRecon.db_net_pnl_usdt, true)}
              {(incomeRecon.db_open_costs_usdt ?? 0) > 0
                ? ` · Open costs -${fmtUsd(incomeRecon.db_open_costs_usdt)}`
                : ""}
              {" · "}DB Cashflow {fmtUsd(incomeRecon.db_total_cashflow_usdt ?? incomeRecon.db_net_pnl_usdt, true)} (
              {incomeRecon.db_closed_count} closed
              {(incomeRecon.db_pending_count ?? 0) > 0 ? `, ${incomeRecon.db_pending_count} pending` : ""}) vs Exchange{" "}
              {incomeRecon.exchange_income_available
                ? `${fmtUsd(incomeRecon.exchange_net_pnl_usdt, true)} (fees ${fmtUsd(incomeRecon.exchange_fees_usdt)}, funding ${fmtUsd(incomeRecon.exchange_funding_usdt, true)})`
                : "Unavailable"}
            </div>
            <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
              <button
                type="button"
                className="btn-ghost btn-sm"
                disabled={backfilling}
                onClick={() => void handleBackfillAccounting()}
              >
                {backfilling ? "Backfilling..." : "Backfill Accounting"}
              </button>
              <span
                className={`pill ${
                  !incomeRecon.exchange_income_available
                    ? "warn"
                    : incomeRecon.reconciled
                    ? "ok"
                    : "danger"
                }`}
              >
                {!incomeRecon.exchange_income_available
                  ? "EXCHANGE OFFLINE"
                  : incomeRecon.reconciled
                  ? `RECONCILED ≤ $${(incomeRecon.tolerance_usdt ?? 0.05).toFixed(2)}`
                  : `MISMATCH ${fmtUsd(incomeRecon.net_pnl_diff_usdt, true)}`}
              </span>
            </div>

            {incomeRecon.discrepancy_breakdown &&
              (incomeRecon.discrepancy_breakdown.mismatched_symbols.length > 0 ||
                incomeRecon.discrepancy_breakdown.pending_trades.length > 0) && (
                <details style={{ width: "100%", marginTop: 6 }}>
                  <summary style={{ cursor: "pointer", fontWeight: 600 }}>
                    Inspect Exact Mismatch Breakdown (
                    {incomeRecon.discrepancy_breakdown.mismatched_symbols.length} symbol(s),{" "}
                    {incomeRecon.discrepancy_breakdown.pending_trades.length} pending trade(s))
                  </summary>
                  <div style={{ marginTop: 8, display: "flex", flexDirection: "column", gap: 8 }}>
                    <div className="muted">
                      Component diffs — Gross Realized:{" "}
                      <strong>{fmtUsd(incomeRecon.discrepancy_breakdown.component_diffs.realized_gross_diff_usdt, true)}</strong>
                      {" · "}Fees diff:{" "}
                      <strong>{fmtUsd(incomeRecon.discrepancy_breakdown.component_diffs.fees_diff_usdt, true)}</strong>
                      {" · "}Funding diff:{" "}
                      <strong>{fmtUsd(incomeRecon.discrepancy_breakdown.component_diffs.funding_diff_usdt, true)}</strong>
                      {" · "}Open trades:{" "}
                      <strong>{incomeRecon.discrepancy_breakdown.component_diffs.open_trades_count}</strong>
                    </div>

                    {incomeRecon.discrepancy_breakdown.pending_trades.length > 0 && (
                      <div className="inline-warn">
                        <strong>Pending Trades ({incomeRecon.discrepancy_breakdown.pending_trades.length}):</strong>{" "}
                        {incomeRecon.discrepancy_breakdown.pending_trades
                          .map(
                            (pt) =>
                              `#${pt.id} ${pt.symbol} (${pt.side}, qty=${pt.qty}, reason=${pt.reason || "pending"})`
                          )
                          .join(" · ")}
                      </div>
                    )}

                    <div className="table-scroll">
                      <table className="tabular">
                        <thead>
                          <tr>
                            <th>Symbol</th>
                            <th>DB (Closed / Open / Pend)</th>
                            <th>DB Net (Fees / Fund)</th>
                            <th>Exchange Net (RP / Fees / Fund)</th>
                            <th>Diff</th>
                            <th>Cause(s)</th>
                          </tr>
                        </thead>
                        <tbody>
                          {incomeRecon.discrepancy_breakdown.mismatched_symbols.map((row) => (
                            <tr key={row.symbol}>
                              <td><strong>{row.symbol}</strong></td>
                              <td>
                                {row.db_closed_count} / {row.db_open_count} / {row.db_pending_count}
                              </td>
                              <td>
                                {fmtUsd(row.db_net_pnl_usdt, true)}{" "}
                                <span className="lev-sub">
                                  ({fmtUsd(row.db_fees_usdt)} / {fmtUsd(row.db_funding_paid_usdt)})
                                </span>
                              </td>
                              <td>
                                {fmtUsd(row.exchange_net_pnl_usdt, true)}{" "}
                                <span className="lev-sub">
                                  ({fmtUsd(row.exchange_realized_pnl_usdt, true)} / {fmtUsd(row.exchange_fees_usdt)} /{" "}
                                  {fmtUsd(row.exchange_funding_usdt, true)})
                                </span>
                              </td>
                              <td className={Math.abs(row.diff_usdt) > 0.05 ? "neg" : ""}>
                                <strong>{fmtUsd(row.diff_usdt, true)}</strong>
                              </td>
                              <td>{row.causes.join("; ") || "—"}</td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  </div>
                </details>
              )}
          </div>
        )}
      </section>

      <section className="panel">
        <div className="panel-header">
          <h2 className="panel-title">Closed Trades ({closedTrades.length})</h2>
        </div>

        <DataTable
          rows={closedTrades}
          columns={columns}
          rowKey={(t) => t.id}
          loading={loading && !overview}
          searchPlaceholder="Search coin or exit reason..."
          searchMatch={(t, q) =>
            t.symbol.toLowerCase().includes(q) || (t.reason || "").toLowerCase().includes(q)
          }
          defaultSortKey="id"
          defaultSortDir="desc"
          pageSize={15}
          emptyMessage="No closed trades in filter."
          filters={[
            {
              label: "Direction",
              value: sideFilter,
              onChange: setSideFilter,
              options: [
                { value: "all", label: "Both" },
                { value: "long", label: "Long" },
                { value: "short", label: "Short" },
              ],
            },
          ]}
        />
      </section>

      <section className="panel">
        <PerformanceTab bots={overview?.bots ?? []} />
      </section>
    </>
  );
}
