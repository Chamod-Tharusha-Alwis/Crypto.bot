import { useMemo, useState } from "react";
import { useNavigate } from "react-router-dom";
import { type MarketSymbolItem, startScanNowJob } from "../api";
import { DataTable, type DataTableColumn } from "../components/DataTable";
import { useAppData } from "../context/AppDataContext";
import { fmtCompactVol, fmtPct, fmtPrice, shortSkipReason } from "../utils/format";

export function ScannerPage() {
  const {
    marketSymbols,
    loading,
    busy,
    busyAction,
    activeJobs,
    launchBackgroundJob,
    setFocusedChart,
  } = useAppData();
  const [scope, setScope] = useState<"shortlisted" | "eligible" | "all">("shortlisted");
  const [signalFilter, setSignalFilter] = useState<string>("all");
  const navigate = useNavigate();

  const scanJobRunning = activeJobs.some((j) => j.kind === "scan_now");

  const filtered = useMemo(() => {
    return marketSymbols.filter((c) => {
      if (scope === "shortlisted" && !c.shortlisted) return false;
      if (scope === "eligible" && !c.eligible) return false;
      if (signalFilter !== "all" && c.signal !== signalFilter) return false;
      return true;
    });
  }, [marketSymbols, scope, signalFilter]);

  async function handleRunScan() {
    await launchBackgroundJob(
      "scan_now",
      () => startScanNowJob(true, 40),
      (job) => {
        const res = (job.result || {}) as Record<string, unknown>;
        const batch = String(res.scan_batch_id || "");
        const cnt = Number(res.signals_count ?? 0);
        return `AI Scan ${batch} complete: scored ${cnt} coins.`;
      }
    );
  }

  const columns: DataTableColumn<MarketSymbolItem>[] = [
    {
      key: "symbol",
      header: "Coin",
      sortValue: (c) => c.symbol,
      render: (c) => (
        <div>
          <strong>{c.symbol}</strong>
          {!c.eligible && <span className="lev-sub">{c.exclusion_reason || "excluded"}</span>}
        </div>
      ),
    },
    {
      key: "last_price",
      header: "Price / 24h",
      sortValue: (c) => c.price_change_pct_24h,
      render: (c) => (
        <div>
          ${fmtPrice(c.last_price)}
          <span className={`lev-sub ${c.price_change_pct_24h >= 0 ? "pos" : "neg"}`}>
            {c.price_change_pct_24h >= 0 ? "+" : ""}
            {c.price_change_pct_24h.toFixed(2)}%
          </span>
        </div>
      ),
    },
    {
      key: "vol",
      header: "24h Vol",
      sortValue: (c) => c.quote_volume_24h,
      render: (c) => fmtCompactVol(c.quote_volume_24h),
    },
    {
      key: "spread",
      header: "Spread / Fund",
      sortValue: (c) => c.spread_bps,
      render: (c) => (
        <div>
          {c.spread_bps.toFixed(1)} bps
          <span className="lev-sub">{(c.funding_rate_8h * 100).toFixed(4)}%</span>
        </div>
      ),
    },
    {
      key: "signal",
      header: "Signal",
      sortValue: (c) => c.signal,
      render: (c) => (
        <span
          className={`pill ${
            c.signal === "long" ? "ok" : c.signal === "short" ? "danger" : "idle"
          }`}
        >
          {c.signal}
        </span>
      ),
    },
    {
      key: "ai_score",
      header: "Net Edge",
      sortValue: (c) => c.ai_score ?? -999,
      render: (c) =>
        c.ai_score !== null ? (
          <span className={c.ai_score > 0 ? "pos" : "neg"}>{fmtPct(c.ai_score, true)}</span>
        ) : (
          "—"
        ),
    },
    {
      key: "leverage",
      header: "Auto Lev",
      sortValue: (c) => c.selected_leverage ?? 0,
      render: (c) => (
        <span title={c.leverage_reason || undefined}>
          {c.action_taken === "paused_by_safety_filter" || c.selected_leverage === 0
            ? "0x (PAUSED)"
            : c.selected_leverage
            ? `${c.selected_leverage}x`
            : "—"}
        </span>
      ),
    },
    {
      key: "status",
      header: "Status",
      sortValue: (c) => c.action_taken,
      render: (c) => {
        const shortTxt = shortSkipReason(c.action_taken, c.reason);
        const fullTxt = c.reason || c.action_taken;
        return (
          <div onClick={(e) => e.stopPropagation()}>
            <span className="pill idle" title={fullTxt}>
              {shortTxt}
            </span>
            {fullTxt && fullTxt !== shortTxt && (
              <details className="inline-details">
                <summary>Details</summary>
                <div className="muted wrap-anywhere">{fullTxt}</div>
              </details>
            )}
          </div>
        );
      },
    },
  ];

  return (
    <section className="panel">
      <div className="panel-header">
        <div>
          <h2 className="panel-title">All-Coin Futures Scanner ({filtered.length})</h2>
          <span className="muted">Click any row to open its chart · tap Details for full reason</span>
        </div>
        <button
          type="button"
          className="btn-primary btn-sm"
          disabled={busy || scanJobRunning}
          onClick={() => void handleRunScan()}
        >
          {busyAction === "scan_now" || scanJobRunning ? "Scanning..." : "Run AI Scan Now"}
        </button>
      </div>

      <DataTable
        rows={filtered}
        columns={columns}
        rowKey={(c) => c.symbol}
        loading={loading && marketSymbols.length === 0}
        searchPlaceholder="Search coin or reason..."
        searchMatch={(c, q) =>
          c.symbol.toLowerCase().includes(q) || (c.reason || "").toLowerCase().includes(q)
        }
        defaultSortKey="ai_score"
        defaultSortDir="desc"
        pageSize={20}
        emptyMessage="No coins match filter. Click Run AI Scan Now."
        onRowClick={(c) => {
          setFocusedChart(c.symbol, "usdtm_futures");
          navigate("/trade");
        }}
        filters={[
          {
            label: "Universe",
            value: scope,
            onChange: (v) => setScope(v as "shortlisted" | "eligible" | "all"),
            options: [
              { value: "shortlisted", label: "Top-40 Shortlist" },
              { value: "eligible", label: "Eligible Only" },
              { value: "all", label: "All Perpetuals" },
            ],
          },
          {
            label: "Signal",
            value: signalFilter,
            onChange: setSignalFilter,
            options: [
              { value: "all", label: "All Signals" },
              { value: "long", label: "Long" },
              { value: "short", label: "Short" },
              { value: "flat", label: "Flat / No Trade" },
            ],
          },
        ]}
      />
    </section>
  );
}
