import { useEffect, useState } from "react";
import {
  type ModelItem,
  type StrategyLabResponse,
  type StrategyMetaItem,
  backfillHistoricalData,
  fetchStrategies,
  rollbackModel,
  runStrategyLabEval,
  trainAllBotsNow,
  trainAndValidateModelNow,
} from "../api";
import { DataTable, type DataTableColumn } from "../components/DataTable";
import { useAppData } from "../context/AppDataContext";
import { fmtPct } from "../utils/format";

export function ModelsPage() {
  const { overview, loading, busy, setBusy, setError, setNotice, refreshAll } = useAppData();
  const [statusFilter, setStatusFilter] = useState<string>("all");
  const [registeredStrategies, setRegisteredStrategies] = useState<StrategyMetaItem[]>([]);
  const [labReport, setLabReport] = useState<StrategyLabResponse | null>(null);

  useEffect(() => {
    fetchStrategies()
      .then((res) => setRegisteredStrategies(res.strategies ?? []))
      .catch(() => null);
  }, []);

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
    <>
      <section className="panel">
        <div className="panel-header">
          <div>
            <h2 className="panel-title">
              Strategy Lab ({registeredStrategies.length} Plug-In Strategies)
            </h2>
            <span className="muted">
              Evaluated on real public Binance history · purge gap · multiple-testing deflated Sharpe · locked final holdout used once
            </span>
          </div>
          <div className="bot-controls-row">
            {labReport && (
              <span
                className={`pill ${
                  labReport.status === "auto_ready"
                    ? "ok"
                    : labReport.status === "no_valid_strategy"
                    ? "warn"
                    : "info"
                }`}
              >
                {labReport.display} ({labReport.execution_mode})
              </span>
            )}
            <button
              type="button"
              className="btn-primary btn-sm"
              disabled={busy}
              onClick={() =>
                void runTask(async () => {
                  const rep = await runStrategyLabEval("BTCUSDT", "30m", true);
                  setLabReport(rep);
                  return `Strategy Lab (${rep.data_source}, ${rep.variants_tried} variants): ${rep.display} -> ${rep.execution_mode}`;
                })
              }
            >
              Run Strategy Lab (Real History)
            </button>
          </div>
        </div>

        <div className="table-wrap">
          <table className="tabular">
            <thead>
              <tr>
                <th>Strategy</th>
                <th>Category</th>
                <th>WF Return</th>
                <th>Raw / Deflated Sharpe</th>
                <th>Trades</th>
                <th>Locked Holdout</th>
                <th>Verdict</th>
              </tr>
            </thead>
            <tbody>
              {(labReport?.strategies ?? registeredStrategies.map((s) => ({
                ...s,
                variants_tried: registeredStrategies.length,
                wf_return_pct: 0,
                wf_raw_sharpe: 0,
                wf_deflated_sharpe: 0,
                wf_max_drawdown_pct: 0,
                wf_trades: 0,
                oos_passed: false,
                oos_reasons: ["Not evaluated yet"],
                locked_holdout_evaluated: false,
                locked_holdout_return_pct: null,
                locked_holdout_passed: false,
                auto_trade_eligible: false,
              }))).map((s) => (
                <tr key={s.name}>
                  <td>
                    <strong>{s.name}</strong>
                    <span className="lev-sub">v{s.version}</span>
                  </td>
                  <td>
                    <span className="pill idle">{s.category}</span>
                  </td>
                  <td className={s.wf_return_pct > 0 ? "pos" : s.wf_return_pct < 0 ? "neg" : ""}>
                    {labReport ? fmtPct(s.wf_return_pct, true) : "—"}
                  </td>
                  <td>
                    {labReport
                      ? `${s.wf_raw_sharpe.toFixed(2)} / ${s.wf_deflated_sharpe.toFixed(2)}`
                      : "—"}
                  </td>
                  <td>{labReport ? s.wf_trades : "—"}</td>
                  <td>
                    {s.locked_holdout_evaluated
                      ? `${fmtPct(s.locked_holdout_return_pct ?? 0, true)} (${
                          s.locked_holdout_passed ? "PASS" : "FAIL"
                        })`
                      : "Untouched"}
                  </td>
                  <td>
                    <span
                      className={`pill ${s.auto_trade_eligible ? "ok" : s.oos_passed ? "info" : "idle"}`}
                      title={(s.oos_reasons ?? []).join(" | ")}
                    >
                      {s.auto_trade_eligible
                        ? "AUTO READY"
                        : s.oos_passed
                        ? "PAPER GATE"
                        : labReport
                        ? "REJECTED"
                        : "READY"}
                    </span>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </section>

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
    </>
  );
}
