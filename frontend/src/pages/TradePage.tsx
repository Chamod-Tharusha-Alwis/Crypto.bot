import { useMemo } from "react";
import {
  type LivePosition,
  auditExchangeOrders,
  closeLivePosition,
  openTestDemoTrade,
  reconcilePositionsNow,
} from "../api";
import { LiveChart } from "../components/LiveChart";
import { LivePositionsTable } from "../components/LivePositionsTable";
import { useAppData } from "../context/AppDataContext";
import { fmtPrice, fmtUsd } from "../utils/format";

export function TradePage() {
  const {
    overview,
    account,
    livePositions,
    marketSymbols,
    focusedSymbol,
    focusedMarketType,
    setFocusedChart,
    busy,
    busyAction,
    setBusyAction,
    setError,
    setNotice,
    refreshAll,
  } = useAppData();

  const topPickSymbols = useMemo(() => {
    const list: string[] = [];
    for (const s of overview?.scanner_signals ?? []) {
      if ((s.side === "long" || s.side === "short") && !list.includes(s.symbol)) {
        list.push(s.symbol);
      }
    }
    return list;
  }, [overview?.scanner_signals]);

  async function handleClose(pos: LivePosition) {
    if (busy) return;
    const ok = window.confirm(
      `Confirm DEMO close for ${pos.symbol} (${pos.side.toUpperCase()} ${pos.selected_leverage}x)?\n` +
        `Entry $${fmtPrice(pos.entry_price)} | Mark $${fmtPrice(pos.mark_price)} | Est PnL ${fmtUsd(pos.unrealized_pnl_usdt, true)}`
    );
    if (!ok) return;
    setBusyAction(`close:${pos.symbol}`);
    setError(null);
    setNotice(null);
    try {
      const res = await closeLivePosition(pos.symbol, pos.market_type);
      setNotice(`Closed ${res.symbol} @ $${fmtPrice(res.exit_price)} | Net PnL ${fmtUsd(res.pnl, true)}`);
      await refreshAll(false);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to close position");
    } finally {
      setBusyAction(null);
    }
  }

  async function handleReconcile() {
    if (busy) return;
    setBusyAction("reconcile");
    setError(null);
    try {
      const res = await reconcilePositionsNow();
      const levNote = res.leverage_synced?.length ? ` · Leverage synced: ${res.leverage_synced.join(", ")}` : "";
      const orphNote = res.cancelled_orphan_orders?.length
        ? ` · Cancelled ${res.cancelled_orphan_orders.length} confirmed orphan order(s)`
        : "";
      setNotice(`Reconciled positions (${res.open_positions_count} open)${levNote}${orphNote}.`);
      await refreshAll(false);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Reconciliation failed");
    } finally {
      setBusyAction(null);
    }
  }

  async function handleAuditOrders() {
    if (busy) return;
    setBusyAction("audit_orders");
    setError(null);
    try {
      const res = await auditExchangeOrders(true);
      if (!res.checked) {
        setNotice(res.reason || "Exchange order audit skipped.");
      } else {
        setNotice(
          `SL/TP Audit: ${res.positions_audited ?? 0} pos audited, exact 1 SL + 1 TP = ${
            res.all_positions_have_exact_sl_tp ? "YES" : "CHECK"
          }, cancelled ${res.cancelled_orphan_ids?.length ?? 0} confirmed orphan(s), ${
            res.unconfirmed_extra_orders_count ?? 0
          } unconfirmed extra order(s) kept.`
        );
      }
      await refreshAll(false);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Order audit failed");
    } finally {
      setBusyAction(null);
    }
  }

  async function handleTestTrade() {
    if (busy) return;
    const ok = window.confirm(
      "DEMO ONLY — Open smallest allowed BTCUSDT 1x isolated LONG order with exchange SL (-2%) & TP (+3%)?"
    );
    if (!ok) return;
    setBusyAction("test_trade");
    setError(null);
    try {
      const res = await openTestDemoTrade();
      setFocusedChart(res.symbol, res.market_type);
      setNotice(`Opened Demo Test Trade #${res.trade_id}: ${res.symbol} LONG 1x @ $${fmtPrice(res.entry_price)}.`);
      await refreshAll(false);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Test Demo Trade failed");
    } finally {
      setBusyAction(null);
    }
  }

  const maxOpen = account?.max_open_trades ?? 5;

  return (
    <>
      <LiveChart
        symbol={focusedSymbol}
        marketType={focusedMarketType}
        onSelectSymbol={setFocusedChart}
        activePositions={livePositions}
        marketSymbols={marketSymbols}
        topPickSymbols={topPickSymbols}
      />

      <section className="panel">
        <div className="panel-header">
          <div>
            <h2 className="panel-title">Live Open Positions ({livePositions.length} / {maxOpen})</h2>
            <span className="muted">
              Binance Demo exchange leverage · Net TP/SL projections after fees · Click row to focus chart
            </span>
          </div>
          <div className="bot-controls-row">
            <button type="button" className="btn-emerald btn-sm" disabled={busy} onClick={() => void handleTestTrade()}>
              {busyAction === "test_trade" ? "Opening..." : "Test Demo Trade"}
            </button>
            <button type="button" className="btn-ghost btn-sm" disabled={busy} onClick={() => void handleAuditOrders()}>
              {busyAction === "audit_orders" ? "Auditing..." : "Audit SL/TP & Orphans"}
            </button>
            <button type="button" className="btn-ghost btn-sm" disabled={busy} onClick={() => void handleReconcile()}>
              {busyAction === "reconcile" ? "Reconciling..." : "Reconcile Now"}
            </button>
          </div>
        </div>

        <LivePositionsTable
          positions={livePositions}
          onSelectPosition={(pos) => setFocusedChart(pos.symbol, pos.market_type)}
          onClosePosition={(pos) => void handleClose(pos)}
          busy={busy}
        />
      </section>
    </>
  );
}
