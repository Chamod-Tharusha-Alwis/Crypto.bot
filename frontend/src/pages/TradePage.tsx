import { useMemo } from "react";
import {
  type LivePosition,
  closeLivePosition,
  openTestDemoTrade,
  reconcilePositionsNow,
} from "../api";
import { LiveChart } from "../components/LiveChart";
import { useAppData } from "../context/AppDataContext";
import { fmtPct, fmtPrice, fmtUsd } from "../utils/format";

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
    setBusy,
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
    const ok = window.confirm(
      `Confirm DEMO close for ${pos.symbol} (${pos.side.toUpperCase()} ${pos.selected_leverage}x)?\n` +
        `Entry $${fmtPrice(pos.entry_price)} | Mark $${fmtPrice(pos.mark_price)} | Est PnL ${fmtUsd(pos.unrealized_pnl_usdt, true)}`
    );
    if (!ok) return;
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      const res = await closeLivePosition(pos.symbol, pos.market_type);
      setNotice(`Closed ${res.symbol} @ $${fmtPrice(res.exit_price)} | Net PnL ${fmtUsd(res.pnl, true)}`);
      await refreshAll(false);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to close position");
    } finally {
      setBusy(false);
    }
  }

  async function handleReconcile() {
    setBusy(true);
    setError(null);
    try {
      const res = await reconcilePositionsNow();
      setNotice(`Reconciled positions (${res.open_positions_count} open).`);
      await refreshAll(false);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Reconciliation failed");
    } finally {
      setBusy(false);
    }
  }

  async function handleTestTrade() {
    const ok = window.confirm(
      "DEMO ONLY — Open smallest allowed BTCUSDT 1x isolated LONG order with exchange SL (-2%) & TP (+3%)?"
    );
    if (!ok) return;
    setBusy(true);
    setError(null);
    try {
      const res = await openTestDemoTrade();
      setFocusedChart(res.symbol, res.market_type);
      setNotice(`Opened Demo Test Trade #${res.trade_id}: ${res.symbol} LONG 1x @ $${fmtPrice(res.entry_price)}.`);
      await refreshAll(false);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Test Demo Trade failed");
    } finally {
      setBusy(false);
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
            <h2 className="panel-title">Open Positions ({livePositions.length} / {maxOpen})</h2>
            <span className="muted">Reconciled with Binance Futures Demo · click row to focus chart</span>
          </div>
          <div className="bot-controls-row">
            <button type="button" className="btn-emerald btn-sm" disabled={busy} onClick={() => void handleTestTrade()}>
              Test Demo Trade
            </button>
            <button type="button" className="btn-ghost btn-sm" disabled={busy} onClick={() => void handleReconcile()}>
              Reconcile Now
            </button>
          </div>
        </div>

        {livePositions.length === 0 ? (
          <div className="state-box">No open demo positions.</div>
        ) : (
          <div className="table-scroll">
            <table className="tabular">
              <thead>
                <tr>
                  <th>Symbol</th>
                  <th>Side</th>
                  <th>Leverage</th>
                  <th>Size</th>
                  <th>Entry / Mark</th>
                  <th>Unrealized PnL</th>
                  <th>Margin</th>
                  <th>SL / TP / Liq</th>
                  <th>Action</th>
                </tr>
              </thead>
              <tbody>
                {livePositions.map((pos) => (
                  <tr
                    key={`${pos.symbol}:${pos.market_type}:${pos.id}`}
                    className="clickable-row"
                    onClick={() => setFocusedChart(pos.symbol, pos.market_type)}
                  >
                    <td>
                      <strong>{pos.symbol}</strong>
                      <span className="lev-sub">{pos.source || pos.market_type}</span>
                    </td>
                    <td>
                      <span className={`pill ${pos.side === "long" ? "ok" : "danger"}`}>{pos.side}</span>
                    </td>
                    <td>
                      <strong>{pos.selected_leverage}x</strong>
                      {pos.coin_exchange_max_leverage ? (
                        <span className="lev-sub">max {pos.coin_exchange_max_leverage}x</span>
                      ) : null}
                    </td>
                    <td>{pos.qty.toFixed(4)}</td>
                    <td>
                      ${fmtPrice(pos.entry_price)}
                      <span className="lev-sub">Mark ${fmtPrice(pos.mark_price)}</span>
                    </td>
                    <td className={pos.unrealized_pnl_usdt >= 0 ? "pos" : "neg"}>
                      <strong>{fmtUsd(pos.unrealized_pnl_usdt, true)}</strong>
                      <span className="lev-sub">{fmtPct(pos.unrealized_pnl_pct, true)}</span>
                    </td>
                    <td>{fmtUsd(pos.margin_used_usdt)}</td>
                    <td>
                      <div>
                        SL ${fmtPrice(pos.stop_loss)}{" "}
                        {pos.exchange_orders_checked && (
                          <span className={`pill ${pos.sl_verified_on_exchange ? "ok" : "danger"}`}>
                            {pos.sl_verified_on_exchange ? "SL OK" : "NO SL"}
                          </span>
                        )}
                      </div>
                      <div className="lev-sub">
                        TP {pos.take_profit ? `$${fmtPrice(pos.take_profit)}` : "—"}{" "}
                        {pos.exchange_orders_checked && (
                          <span className={`pill ${pos.tp_verified_on_exchange ? "ok" : "warn"}`}>
                            {pos.tp_verified_on_exchange ? "TP OK" : "NO TP"}
                          </span>
                        )}
                      </div>
                      <div className="lev-sub">
                        Liq {pos.liquidation_price ? `$${fmtPrice(pos.liquidation_price)}` : "—"}
                      </div>
                    </td>
                    <td onClick={(e) => e.stopPropagation()}>
                      <button
                        type="button"
                        className="btn-danger btn-sm"
                        disabled={busy}
                        onClick={() => void handleClose(pos)}
                      >
                        Close
                      </button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>
    </>
  );
}
