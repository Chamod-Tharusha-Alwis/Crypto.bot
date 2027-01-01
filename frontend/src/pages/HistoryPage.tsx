import { useMemo, useState } from "react";
import { type TradeItem } from "../api";
import { DataTable, type DataTableColumn } from "../components/DataTable";
import { PerformanceTab } from "../components/PerformanceTab";
import { useAppData } from "../context/AppDataContext";
import { fmtPrice, fmtUsd, fmtUtc } from "../utils/format";

export function HistoryPage() {
  const { overview, loading } = useAppData();
  const [sideFilter, setSideFilter] = useState<string>("all");

  const closedTrades = useMemo(
    () =>
      (overview?.trades ?? []).filter((t) => {
        if (t.status !== "closed") return false;
        if (sideFilter !== "all" && t.side !== sideFilter) return false;
        return true;
      }),
    [overview?.trades, sideFilter]
  );

  function exportCsv() {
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
      "reason",
      "opened_at",
      "closed_at",
    ];
    const lines = [
      header.join(","),
      ...closedTrades.map((t) =>
        [
          t.id,
          t.symbol,
          t.market_type,
          t.side,
          t.selected_leverage ?? t.leverage,
          t.qty,
          t.entry_price,
          t.exit_price ?? "",
          t.fee,
          t.funding_paid,
          t.pnl ?? 0,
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
    a.download = `aegisquant_trades_${new Date().toISOString().slice(0, 10)}.csv`;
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
      key: "reason",
      header: "Exit Reason",
      sortValue: (t) => t.reason ?? "",
      render: (t) => <span className="reason-cell">{t.reason || "—"}</span>,
    },
    {
      key: "closed_at",
      header: "Closed (UTC)",
      sortValue: (t) => t.closed_at ?? "",
      render: (t) => fmtUtc(t.closed_at),
    },
  ];

  return (
    <>
      <section className="panel">
        <div className="panel-header">
          <div>
            <h2 className="panel-title">Closed Trades ({closedTrades.length})</h2>
            <span className="muted">Net PnL after fees and funding · matches Overview &amp; Reports</span>
          </div>
          <button
            type="button"
            className="btn-ghost btn-sm"
            disabled={closedTrades.length === 0}
            onClick={exportCsv}
          >
            Export CSV
          </button>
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
          emptyMessage="No closed trades yet."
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
