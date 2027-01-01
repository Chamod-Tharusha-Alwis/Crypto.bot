import { useState } from "react";
import {
  type ModelItem,
  backfillHistoricalData,
  rollbackModel,
  trainAllBotsNow,
  trainAndValidateModelNow,
} from "../api";
import { DataTable, type DataTableColumn } from "../components/DataTable";
import { useAppData } from "../context/AppDataContext";
import { fmtPct } from "../utils/format";

export function ModelsPage() {
  const { overview, loading, busy, setBusy, setError, setNotice, refreshAll } = useAppData();
  const [statusFilter, setStatusFilter] = useState<string>("all");

  const models = (overview?.models ?? []).filter(
    (m) => statusFilter === "all" || m.status === statusFilter
  );

  async function runTask(fn: () => Promise<string>) {
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      const msg = await fn();
      setNotice(msg);
      await refreshAll(false);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Operation failed");
    } finally {
      setBusy(false);
    }
  }

  const columns: DataTableColumn<ModelItem>[] = [
    {
      key: "version",
      header: "Model Version",
      sortValue: (m) => m.version_tag,
      render: (m) => (
        <div>
          <strong>{m.version_tag}</strong>
          {m.integrity_audit?.suspicious && (
            <span
              className="pill warn"
              style={{ marginLeft: 6 }}
              title={(m.integrity_audit.flags ?? []).join(" | ")}
            >
              AUDIT WARN
            </span>
          )}
        </div>
      ),
    },
    {
      key: "target",
      header: "Target / TF",
      sortValue: (m) => `${m.symbol}:${m.timeframe}`,
      render: (m) => (
        <div>
          {m.symbol}
          <span className="lev-sub">
            {m.market_type} · {m.timeframe}
          </span>
        </div>
      ),
    },
    {
      key: "status",
      header: "Status",
      sortValue: (m) => m.status,
      render: (m) => (
        <span
          className={`pill ${
            m.status === "active" ? "ok" : m.status === "invalid" ? "danger" : "idle"
          }`}
          title={(m.invalid_reasons ?? []).join(" | ")}
        >
          {m.status}
        </span>
      ),
    },
    {
      key: "gate",
      header: "Auto Gate",
      sortValue: (m) => (m.approved_for_auto ? 1 : 0),
      render: (m) => (
        <span className={`pill ${m.approved_for_auto ? "ok" : "warn"}`}>
          {m.approved_for_auto ? "APPROVED" : "BLOCKED"}
        </span>
      ),
    },
    {
      key: "ret",
      header: "OOS Return",
      sortValue: (m) => Number(m.metrics.total_return_pct ?? 0),
      render: (m) => {
        const ret = Number(m.metrics.total_return_pct ?? 0);
        return (
          <strong className={ret > 0 ? "pos" : "neg"}>
            {ret > 0 ? "▲ " : "▼ "}
            {fmtPct(ret, true)}
          </strong>
        );
      },
    },
    {
      key: "sharpe",
      header: "Sharpe / PF",
      sortValue: (m) => Number(m.metrics.sharpe ?? m.metrics.annualized_sharpe ?? 0),
      render: (m) => {
        const sh = Number(m.metrics.sharpe ?? m.metrics.annualized_sharpe ?? 0);
        const pf = Number(m.metrics.profit_factor ?? 0);
        return `${sh.toFixed(2)} / ${pf.toFixed(2)}`;
      },
    },
    {
      key: "dd",
      header: "Max DD",
      sortValue: (m) => Number(m.metrics.max_drawdown_pct ?? 0),
      render: (m) => fmtPct(Number(m.metrics.max_drawdown_pct ?? 0)),
    },
    {
      key: "assessment",
      header: "Summary",
      render: (m) => {
        const txt = String(m.baseline_comparison.honest_assessment || m.decision_reason || "—");
        return (
          <span className="reason-cell" title={txt}>
            {txt.length > 76 ? `${txt.slice(0, 76)}…` : txt}
          </span>
        );
      },
    },
    {
      key: "action",
      header: "Rollback",
      render: (m) =>
        m.status === "active" ? (
          <button
            type="button"
            className="btn-ghost btn-sm"
            disabled={busy}
            onClick={() =>
              void runTask(async () => {
                await rollbackModel(m.symbol, m.market_type);
                return `Rolled back ${m.symbol}/${m.market_type}`;
              })
            }
          >
            Rollback
          </button>
        ) : (
          "—"
        ),
    },
  ];

  return (
    <section className="panel">
      <div className="panel-header">
        <div>
          <h2 className="panel-title">Models &amp; Walk-Forward Validation ({models.length})</h2>
          <span className="muted">
            Models with negative OOS return or any audit warning are blocked from ACTIVE
          </span>
        </div>
        <div className="bot-controls-row">
          <button
            type="button"
            className="btn-ghost btn-sm"
            disabled={busy}
            onClick={() =>
              void runTask(async () => {
                const r = await backfillHistoricalData(800, true, 30, "30m");
                return `Backfill complete: +${r.collection.btcusdt_futures_inserted} BTC 30m bars, +${r.collection.top30_candles_inserted} altcoin bars.`;
              })
            }
          >
            Backfill Data
          </button>
          <button
            type="button"
            className="btn-primary btn-sm"
            disabled={busy}
            onClick={() =>
              void runTask(async () => {
                const r = await trainAndValidateModelNow("ALL_MARKET_AI", "usdtm_futures", "30m");
                return `Trained ${r.version_tag}: status=${r.status}, approved=${r.approved_for_auto}.`;
              })
            }
          >
            Train ALL_MARKET_AI (30m)
          </button>
          <button
            type="button"
            className="btn-ghost btn-sm"
            disabled={busy}
            onClick={() =>
              void runTask(async () => {
                const r = await trainAllBotsNow();
                return `Trained ${r.count} bots: ${r.results.map((x) => `${x.bot}=${x.status}`).join(", ")}`;
              })
            }
          >
            Train All Bots
          </button>
        </div>
      </div>

      <DataTable
        rows={models}
        columns={columns}
        rowKey={(m) => m.id}
        loading={loading && !overview}
        searchPlaceholder="Search model version or symbol..."
        searchMatch={(m, q) =>
          m.version_tag.toLowerCase().includes(q) || m.symbol.toLowerCase().includes(q)
        }
        defaultSortKey="version"
        defaultSortDir="desc"
        pageSize={15}
        emptyMessage="No models trained yet."
        filters={[
          {
            label: "Status",
            value: statusFilter,
            onChange: setStatusFilter,
            options: [
              { value: "all", label: "All" },
              { value: "active", label: "Active" },
              { value: "rejected", label: "Rejected" },
              { value: "invalid", label: "Invalid" },
              { value: "archived", label: "Archived" },
            ],
          },
        ]}
      />
    </section>
  );
}
