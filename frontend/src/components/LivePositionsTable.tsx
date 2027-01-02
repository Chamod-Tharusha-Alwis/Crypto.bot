import { type LivePosition } from "../api";
import { fmtPct, fmtPrice, fmtUsd } from "../utils/format";

interface LivePositionsTableProps {
  positions: LivePosition[];
  onSelectPosition?: (pos: LivePosition) => void;
  onClosePosition?: (pos: LivePosition) => void;
  busy?: boolean;
  emptyMessage?: string;
}

export function LivePositionsTable({
  positions,
  onSelectPosition,
  onClosePosition,
  busy = false,
  emptyMessage = "No open demo positions right now.",
}: LivePositionsTableProps) {
  if (positions.length === 0) {
    return <div className="state-box">{emptyMessage}</div>;
  }

  return (
    <div className="table-scroll">
      <table className="tabular responsive-cards">
        <thead>
          <tr>
            <th>Symbol / Side</th>
            <th>Lev / Margin</th>
            <th>Entry / Mark</th>
            <th>Live PnL</th>
            <th>SL &amp; Loss at SL (net)</th>
            <th>TP &amp; Profit at TP (net)</th>
            <th>Strategy / Score / Win Rate</th>
            {onClosePosition && <th>Action</th>}
          </tr>
        </thead>
        <tbody>
          {positions.map((pos) => {
            const winSample = pos.historical_sample_size ?? 0;
            const winDisplay =
              pos.historical_win_rate != null && winSample >= 30
                ? `${(pos.historical_win_rate * 100).toFixed(1)}% (n=${winSample})`
                : pos.historical_win_rate_display || `not enough data (n=${winSample}/30)`;

            const slCnt = pos.sl_order_count ?? (pos.sl_verified_on_exchange ? 1 : 0);
            const tpCnt = pos.tp_order_count ?? (pos.tp_verified_on_exchange ? 1 : 0);
            const exactOk = pos.exchange_orders_checked && slCnt === 1 && tpCnt === 1;
            const hasExtra = (pos.extra_orders_count ?? 0) > 0;
            const stratLower = (pos.strategy_name || "legacy").toLowerCase();
            const isUnproven =
              pos.score_source === "rule_score" ||
              stratLower.includes("experimental") ||
              stratLower.includes("fallback") ||
              stratLower.includes("legacy") ||
              stratLower.includes("test_demo");

            return (
              <tr
                key={`${pos.symbol}:${pos.market_type}:${pos.id}`}
                className={onSelectPosition ? "clickable-row" : undefined}
                onClick={() => onSelectPosition?.(pos)}
              >
                <td data-label="Symbol / Side">
                  <div>
                    <strong>{pos.symbol}</strong>{" "}
                    <span className={`pill ${pos.side === "long" ? "ok" : "danger"}`}>
                      {pos.side.toUpperCase()}
                    </span>
                    {pos.source === "db_only" && (
                      <span
                        className="pill warn"
                        style={{ marginLeft: 4 }}
                        title="DB shows open but Binance Demo did not return a live position — sync pending"
                      >
                        SYNC CHECK
                      </span>
                    )}
                  </div>
                  <span className="lev-sub">
                    {pos.qty.toFixed(4)} · {pos.source || pos.market_type}
                  </span>
                </td>

                <td data-label="Lev / Margin">
                  <div>
                    <strong title={`Leverage source: ${pos.leverage_source || "exchange"}`}>
                      {pos.selected_leverage}x
                    </strong>
                    {pos.leverage_source && pos.leverage_source.startsWith("exchange") && (
                      <span className="pill info" style={{ marginLeft: 4 }}>
                        EXCH
                      </span>
                    )}
                  </div>
                  <span className="lev-sub">Margin {fmtUsd(pos.margin_used_usdt)}</span>
                </td>

                <td data-label="Entry / Mark">
                  <div>${fmtPrice(pos.entry_price)}</div>
                  <span className="lev-sub">Mark ${fmtPrice(pos.mark_price)}</span>
                </td>

                <td data-label="Live PnL" className={pos.unrealized_pnl_usdt >= 0 ? "pos" : "neg"}>
                  <strong>
                    {pos.unrealized_pnl_usdt >= 0 ? "▲ " : "▼ "}
                    {fmtUsd(pos.unrealized_pnl_usdt, true)}
                  </strong>
                  <span className="lev-sub">{fmtPct(pos.unrealized_pnl_pct, true)}</span>
                </td>

                <td data-label="SL (net)">
                  <div>
                    ${fmtPrice(pos.stop_loss)}{" "}
                    {pos.exchange_orders_checked && (
                      <span className={`pill ${slCnt === 1 ? "ok" : "danger"}`}>
                        {slCnt === 1 ? "1 SL" : `${slCnt} SL`}
                      </span>
                    )}
                  </div>
                  <span className="lev-sub neg">
                    {pos.loss_at_sl_usdt != null
                      ? `${fmtUsd(pos.loss_at_sl_usdt, true)} (${fmtPct(pos.loss_at_sl_pct ?? 0, true)})`
                      : "—"}
                  </span>
                </td>

                <td data-label="TP (net)">
                  <div>
                    {pos.take_profit ? `$${fmtPrice(pos.take_profit)}` : "—"}{" "}
                    {pos.exchange_orders_checked && (
                      <span className={`pill ${exactOk ? "ok" : tpCnt === 1 ? "info" : "warn"}`}>
                        {tpCnt === 1 ? "1 TP" : `${tpCnt} TP`}
                      </span>
                    )}
                    {hasExtra && (
                      <span className="pill danger" style={{ marginLeft: 4 }}>
                        +{pos.extra_orders_count} EXTRA
                      </span>
                    )}
                  </div>
                  <span className="lev-sub pos">
                    {pos.profit_at_tp_usdt != null
                      ? `${fmtUsd(pos.profit_at_tp_usdt, true)} (${fmtPct(pos.profit_at_tp_pct ?? 0, true)})`
                      : "—"}
                  </span>
                </td>

                <td data-label="Strategy / Score">
                  <div>
                    <strong>{pos.strategy_name || "legacy"}</strong>
                    {isUnproven && (
                      <span
                        className="pill warn"
                        style={{ marginLeft: 4 }}
                        title="Unproven experimental / rule fallback — not a walk-forward approved strategy"
                      >
                        UNPROVEN
                      </span>
                    )}
                    {pos.timeframe && <span className="lev-sub" style={{ marginLeft: 4 }}>({pos.timeframe})</span>}
                    {pos.model_confidence != null ? (
                      pos.score_source === "ml_model" ? (
                        <span
                          className="lev-sub"
                          title="Trained ML model output score — NOT a historical win probability"
                        >
                          Model conf: {(pos.model_confidence * 100).toFixed(1)}% (not win prob)
                        </span>
                      ) : (
                        <span
                          className="lev-sub"
                          title="Rule-based fallback score — no validated ML model active"
                        >
                          Rule score: {(pos.model_confidence * 100).toFixed(1)}% (no ML model)
                        </span>
                      )
                    ) : (
                      <span className="lev-sub">Rule score: —</span>
                    )}
                  </div>
                  <span className="lev-sub">Hist win rate: {winDisplay}</span>
                </td>

                {onClosePosition && (
                  <td data-label="Action" onClick={(e) => e.stopPropagation()}>
                    <button
                      type="button"
                      className="btn-danger btn-sm"
                      disabled={busy}
                      onClick={() => onClosePosition(pos)}
                    >
                      Close
                    </button>
                  </td>
                )}
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}
