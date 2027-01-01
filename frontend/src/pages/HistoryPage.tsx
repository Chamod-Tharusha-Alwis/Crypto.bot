import { useEffect, useMemo, useState } from "react";
import { useNavigate } from "react-router-dom";
import {
  type IncomeReconciliationResponse,
  type ProfitReportResponse,
  type TradeItem,
  fetchIncomeReconciliation,
  fetchProfitReport,
} from "../api";
import { DataTable, type DataTableColumn } from "../components/DataTable";
import { LivePositionsTable } from "../components/LivePositionsTable";
import { PerformanceTab } from "../components/PerformanceTab";
import { useAppData } from "../context/AppDataContext";
import { fmtPct, fmtPrice, fmtUsd, fmtUtc } from "../utils/format";

export function HistoryPage() {
  const { overview, livePositions, loading, setFocusedChart } = useAppData();
  const navigate = useNavigate();
  const [range, setRange] = useState<string>("30d");
  const [sideFilter, setSideFilter] = useState<string>("all");
  const [coinFilter, setCoinFilter] = useState<string>("");
  const [botFilter, setBotFilter] = useState<string>("");
  const [report, setReport] = useState<ProfitReportResponse | null>(null);
  const [incomeRecon, setIncomeRecon] = useState<IncomeReconciliationResponse | null>(null);

  useEffect(() => {
    fetchIncomeReconciliation()
      .then((res) => setIncomeRecon(res))
      .catch(() => null);
  }, [overview?.summary.closed_trades]);

  useEffect(() => {
    fetchProfitReport({
      range,
      direction: sideFilter,
      coin: coinFilter.trim() || undefined,
      bot: botFilter || undefined,
    })
      .then((r) => setReport(r))
      .catch(() => null);
  }, [range, sideFilter, coinFilter, botFilter, overview?.summary.closed_trades]);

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
          t.exit_price ?? "",
          t.fee,
          t.funding_paid,
          t.pnl,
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
      render: (t) => `$${fmtPrice(t.entry_price)} → $${fmtPrice(t.exit_price)}`,
    },
    {
      key: "costs",
      header: "Fees / Funding",
      sortValue: (t) => t.fee + t.funding_paid,
      render: (t) => `${fmtUsd(t.fee)} / ${fmtUsd(t.funding_paid)}`,
    },
    {
      key: "pnl",
      header: "Net PnL",
      sortValue: (t) => t.pnl ?? 0,
      render: (t) => {
        const v = t.pnl ?? 0;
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
      sortValue: (t) => t.strategy_name ?? "",
      render: (t) =>
        t.strategy_name ? (
          <div>
            <strong>{t.strategy_name}</strong>
            <span className="lev-sub">
              {t.strategy_version ? `v${t.strategy_version}` : ""}
              {t.timeframe ? ` · ${t.timeframe}` : ""}
              {t.confidence != null ? ` · ${(t.confidence * 100).toFixed(0)}%` : ""}
            </span>
          </div>
        ) : (
          <span className="muted">—</span>
        ),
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

        <div className="perf-kpi-grid tabular">
          <div className="perf-kpi-card">
            <span className="muted">Net Profit (After Costs)</span>
            <span className={`perf-kpi-val ${(s?.net_profit_usdt ?? 0) >= 0 ? "pos" : "neg"}`}>
              {fmtUsd(s?.net_profit_usdt ?? 0, true)}
            </span>
            <span className="muted">
              Unrealized: {fmtUsd(s?.unrealized_pnl_usdt ?? 0, true)} · Fees {fmtUsd(s?.total_fees_usdt ?? 0)}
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
              <strong>Binance Demo Income Reconciliation:</strong>{" "}
              DB Net {fmtUsd(incomeRecon.db_net_pnl_usdt, true)} (fees {fmtUsd(incomeRecon.db_fees_usdt)},{" "}
              {incomeRecon.db_closed_count} closed) vs Exchange Net{" "}
              {incomeRecon.exchange_income_available
                ? `${fmtUsd(incomeRecon.exchange_net_pnl_usdt, true)} (fees ${fmtUsd(incomeRecon.exchange_fees_usdt)}, funding ${fmtUsd(incomeRecon.exchange_funding_usdt, true)})`
                : "Unavailable"}
            </div>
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
                ? "RECONCILED"
                : `DIFF ${fmtUsd(incomeRecon.net_pnl_diff_usdt, true)}`}
            </span>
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
