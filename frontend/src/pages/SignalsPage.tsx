import { useEffect, useState } from "react";
import {
  type ExternalSignalItem,
  type SignalProviderItem,
  closePaperSignalApi,
  fetchExternalSignals,
  fetchSignalProviders,
  parseAndTrackSignal,
  toggleProviderAutoTrade,
} from "../api";
import { DataTable, type DataTableColumn } from "../components/DataTable";
import { fmtPct, fmtPrice, fmtUtc, shortSkipReason } from "../utils/format";

export function SignalsPage() {
  const [rawText, setRawText] = useState("");
  const [source, setSource] = useState("ManualPaste");
  const [signals, setSignals] = useState<ExternalSignalItem[]>([]);
  const [providers, setProviders] = useState<SignalProviderItem[]>([]);
  const [minForAuto, setMinForAuto] = useState(100);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [statusFilter, setStatusFilter] = useState("all");

  async function reload() {
    setLoading(true);
    try {
      const [sRes, pRes] = await Promise.all([fetchExternalSignals(), fetchSignalProviders()]);
      setSignals(sRes.signals ?? []);
      setProviders(pRes.providers ?? []);
      setMinForAuto(pRes.min_signals_required_for_auto ?? 100);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to load external signals");
    } finally {
      setLoading(false);
    }
  }

  useEffect(() => {
    void reload();
  }, []);

  async function handleSubmit() {
    if (!rawText.trim()) return;
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      const res = await parseAndTrackSignal({
        raw_text: rawText,
        source: source.trim() || "ManualPaste",
      });
      setRawText("");
      setNotice(
        res.status === "rejected_unsafe"
          ? `Signal rejected (${res.reject_reason}). Recorded in provider audit log.`
          : `Signal #${res.id} accepted for paper tracking (${res.symbol} ${res.direction?.toUpperCase()} · strategies: ${res.strategy_agreement}).`
      );
      await reload();
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to parse signal");
    } finally {
      setBusy(false);
    }
  }

  async function handlePaperClose(sig: ExternalSignalItem) {
    const val = window.prompt(
      `Enter paper exit price for #${sig.id} (${sig.symbol} ${sig.direction}):`,
      String(sig.targets[0] ?? sig.entry_price ?? "")
    );
    if (!val) return;
    const px = Number(val);
    if (!Number.isFinite(px) || px <= 0) {
      setError("Exit price must be a positive number.");
      return;
    }
    setBusy(true);
    setError(null);
    try {
      const closed = await closePaperSignalApi(sig.id, px);
      setNotice(
        `Closed paper signal #${closed.id}: ${closed.status} (${fmtPct(
          closed.paper_net_pnl_pct ?? 0,
          true
        )} net after fees).`
      );
      await reload();
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to close paper signal");
    } finally {
      setBusy(false);
    }
  }

  async function handleToggleAuto(prov: SignalProviderItem) {
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      const updated = await toggleProviderAutoTrade(prov.id, !prov.auto_trade_enabled);
      setNotice(
        `Provider ${updated.name}: auto-trade ${updated.auto_trade_enabled ? "ENABLED" : "DISABLED"}.`
      );
      await reload();
    } catch (e) {
      setError(e instanceof Error ? e.message : "Blocked by provider safety gate");
    } finally {
      setBusy(false);
    }
  }

  const filteredSignals = signals.filter(
    (s) => statusFilter === "all" || s.status === statusFilter
  );

  const signalColumns: DataTableColumn<ExternalSignalItem>[] = [
    { key: "id", header: "#", sortValue: (s) => s.id, render: (s) => `#${s.id}` },
    {
      key: "provider",
      header: "Source",
      sortValue: (s) => s.provider_name,
      render: (s) => <strong>{s.provider_name}</strong>,
    },
    {
      key: "coin",
      header: "Coin / Side",
      sortValue: (s) => s.symbol ?? "",
      render: (s) => (
        <div>
          <strong>{s.symbol || "—"}</strong>{" "}
          {s.direction && (
            <span className={`pill ${s.direction === "long" ? "ok" : "danger"}`}>{s.direction}</span>
          )}
        </div>
      ),
    },
    {
      key: "levels",
      header: "Entry / SL / TP1",
      render: (s) =>
        s.entry_price
          ? `$${fmtPrice(s.entry_price)} · SL $${fmtPrice(s.stop_loss)} · TP $${fmtPrice(
              s.targets[0] ?? null
            )}`
          : "—",
    },
    {
      key: "agreement",
      header: "Strategy Score",
      sortValue: (s) => s.strategy_agreement,
      render: (s) => (
        <div>
          <span
            className={`pill ${
              s.strategy_agreement === "agree"
                ? "ok"
                : s.strategy_agreement === "disagree"
                ? "danger"
                : "idle"
            }`}
          >
            {s.strategy_agreement.toUpperCase()}
          </span>
          {s.strategy_reason && (
            <details className="inline-details">
              <summary>{shortSkipReason("", s.strategy_reason)}</summary>
              <div className="muted wrap-anywhere">{s.strategy_reason}</div>
            </details>
          )}
        </div>
      ),
    },
    {
      key: "status",
      header: "Status / Result",
      sortValue: (s) => s.status,
      render: (s) => (
        <div>
          <span
            className={`pill ${
              s.status === "closed_win"
                ? "ok"
                : s.status === "closed_loss" || s.status === "rejected_unsafe"
                ? "danger"
                : "info"
            }`}
          >
            {s.status}
          </span>
          {s.reject_reason && <span className="lev-sub">{s.reject_reason}</span>}
          {s.paper_net_pnl_pct != null && (
            <span className={`lev-sub ${s.paper_net_pnl_pct >= 0 ? "pos" : "neg"}`}>
              {fmtPct(s.paper_net_pnl_pct, true)}
            </span>
          )}
        </div>
      ),
    },
    {
      key: "time",
      header: "Created (UTC)",
      sortValue: (s) => s.created_at ?? "",
      render: (s) => fmtUtc(s.created_at),
    },
    {
      key: "action",
      header: "Paper Close",
      render: (s) =>
        s.status === "accepted_paper" ? (
          <button
            type="button"
            className="btn-ghost btn-sm"
            disabled={busy}
            onClick={() => void handlePaperClose(s)}
          >
            Close Paper
          </button>
        ) : (
          "—"
        ),
    },
  ];

  return (
    <>
      {error && (
        <div className="banner danger" role="alert">
          <span>{error}</span>
          <button type="button" className="btn-ghost btn-sm" onClick={() => void reload()}>
            Retry
          </button>
        </div>
      )}
      {notice && <div className="banner banner-ok">{notice}</div>}

      <section className="panel">
        <div className="panel-header">
          <div>
            <h2 className="panel-title">External Signal Inbox</h2>
            <span className="muted">
              Untrusted signal text is parsed deterministically — embedded instructions are always ignored
            </span>
          </div>
          <span className="pill warn">PAPER TRACKING ({minForAuto}+ NET-POSITIVE SIGNALS FOR AUTO)</span>
        </div>

        <div style={{ display: "flex", flexDirection: "column", gap: 10 }}>
          <label style={{ display: "flex", flexDirection: "column", gap: 4 }}>
            <span className="muted">Provider / Channel Name</span>
            <input
              placeholder="e.g. AlphaCalls Free"
              value={source}
              onChange={(e) => setSource(e.target.value)}
            />
          </label>
          <label style={{ display: "flex", flexDirection: "column", gap: 4 }}>
            <span className="muted">Paste Signal Text</span>
            <textarea
              rows={3}
              placeholder="LONG BTCUSDT Entry 50000 SL 49000 TP1 52000 TP2 54000 Leverage 2x"
              value={rawText}
              onChange={(e) => setRawText(e.target.value)}
            />
          </label>
          <div>
            <button
              type="button"
              className="btn-primary"
              disabled={busy || !rawText.trim()}
              onClick={() => void handleSubmit()}
            >
              Parse, Validate &amp; Paper-Track
            </button>
          </div>
        </div>
      </section>

      <section className="panel">
        <div className="panel-header">
          <h2 className="panel-title">Provider Scorecards ({providers.length})</h2>
          <span className="muted">
            Every paper-tracked win and loss is counted after fees · Auto-trade blocked until {minForAuto}+ closed &amp; net positive
          </span>
        </div>
        <div className="table-wrap">
          <table className="tabular">
            <thead>
              <tr>
                <th>Provider</th>
                <th>Tracked / Closed</th>
                <th>Win Rate</th>
                <th>Net PnL (After Fees)</th>
                <th>Auto Gate</th>
              </tr>
            </thead>
            <tbody>
              {providers.length === 0 ? (
                <tr>
                  <td colSpan={5} className="muted">
                    No signal providers tracked yet.
                  </td>
                </tr>
              ) : (
                providers.map((p) => (
                  <tr key={p.id}>
                    <td>
                      <strong>{p.name}</strong>
                    </td>
                    <td>
                      {p.total_signals} / {p.closed_signals}
                    </td>
                    <td>{fmtPct(p.win_rate, false, 1)}</td>
                    <td className={p.net_pnl_after_fees >= 0 ? "pos" : "neg"}>
                      {fmtPct(p.net_pnl_after_fees, true)}
                    </td>
                    <td>
                      <button
                        type="button"
                        className={p.auto_trade_enabled ? "btn-danger btn-sm" : "btn-ghost btn-sm"}
                        disabled={busy || (!p.auto_trade_enabled && !p.auto_trade_eligible)}
                        title={
                          p.auto_trade_eligible
                            ? "Eligible to enable auto-trading"
                            : `Requires >= ${minForAuto} closed signals and positive net PnL`
                        }
                        onClick={() => void handleToggleAuto(p)}
                      >
                        {p.auto_trade_enabled
                          ? "Disable Auto"
                          : p.auto_trade_eligible
                          ? "Enable Auto"
                          : `Locked (${p.closed_signals}/${minForAuto})`}
                      </button>
                    </td>
                  </tr>
                ))
              )}
            </tbody>
          </table>
        </div>
      </section>

      <section className="panel">
        <div className="panel-header">
          <h2 className="panel-title">Signal History ({filteredSignals.length})</h2>
        </div>
        <DataTable
          rows={filteredSignals}
          columns={signalColumns}
          rowKey={(s) => s.id}
          loading={loading}
          searchPlaceholder="Search provider or coin..."
          searchMatch={(s, q) =>
            s.provider_name.toLowerCase().includes(q) || (s.symbol ?? "").toLowerCase().includes(q)
          }
          defaultSortKey="id"
          defaultSortDir="desc"
          pageSize={15}
          emptyMessage="No signals ingested yet."
          filters={[
            {
              label: "Status",
              value: statusFilter,
              onChange: setStatusFilter,
              options: [
                { value: "all", label: "All" },
                { value: "accepted_paper", label: "Open Paper" },
                { value: "closed_win", label: "Closed Win" },
                { value: "closed_loss", label: "Closed Loss" },
                { value: "rejected_unsafe", label: "Rejected Unsafe" },
              ],
            },
          ]}
        />
      </section>
    </>
  );
}
