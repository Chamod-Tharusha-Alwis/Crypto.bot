import React, { useCallback, useEffect, useState } from "react";
import {
  backfillHistoricalData,
  fetchOverview,
  login,
  resetKillSwitch,
  rollbackModel,
  runSafetyFilterScan,
  sendTestAlert,
  setAuthToken,
  setBotExecutionMode,
  setBotLeverage,
  startBot,
  stopBot,
  trainAndValidateModelNow,
  triggerKillSwitch,
  type OverviewResponse,
} from "./api";
import { EquityChart } from "./components/EquityChart";

export default function App() {
  const [data, setData] = useState<OverviewResponse | null>(null);
  const [marketFilter, setMarketFilter] = useState<string>("all");
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [authRequired, setAuthRequired] = useState<boolean>(false);
  const [username, setUsername] = useState<string>("admin");
  const [password, setPassword] = useState<string>("");
  const [busy, setBusy] = useState<boolean>(false);

  const load = useCallback(async () => {
    try {
      const res = await fetchOverview(marketFilter);
      setData(res);
      setAuthRequired(false);
      setError(null);
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err);
      if (msg === "AUTH_REQUIRED") {
        setAuthRequired(true);
      } else {
        setError(msg);
      }
    }
  }, [marketFilter]);

  useEffect(() => {
    void load();
    const timer = window.setInterval(() => void load(), 10_000);
    return () => window.clearInterval(timer);
  }, [load]);

  async function handleLogin(e: React.FormEvent) {
    e.preventDefault();
    setBusy(true);
    setError(null);
    try {
      await login(username, password);
      setPassword("");
      await load();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Login failed");
    } finally {
      setBusy(false);
    }
  }

  async function runAction(fn: () => Promise<unknown>, okMsg?: string) {
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      await fn();
      if (okMsg) setNotice(okMsg);
      await load();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  }

  async function handleBackfill() {
    setBusy(true);
    setError(null);
    setNotice("Backfilling closed 1h BTCUSDT (futures + spot), funding rates, and top-30 futures...");
    try {
      const res = await backfillHistoricalData(500, true, 30);
      setNotice(
        `Backfill complete: BTCUSDT fut +${res.collection.btcusdt_futures_inserted}, ` +
          `spot +${res.collection.btcusdt_spot_inserted}, funding +${res.collection.funding_inserted}, ` +
          `top30=${res.collection.top30_symbols_collected} symbols (+${res.collection.top30_candles_inserted} bars). ` +
          `Safety filter: ${res.safety_decision.decision}.`
      );
      await load();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  }

  async function handleTrainNow() {
    setBusy(true);
    setError(null);
    setNotice("Running purged walk-forward LightGBM training & honest baseline evaluation...");
    try {
      const targetMarket = marketFilter === "spot" ? "spot" : "usdtm_futures";
      const res = await trainAndValidateModelNow("BTCUSDT", targetMarket);
      setNotice(
        `Model ${res.version_tag} -> status=${res.status} (approved_for_auto=${res.approved_for_auto}). ` +
          `${res.decision_reason || ""}`
      );
      await load();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  }

  async function handleTestAlert() {
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      const res = await sendTestAlert();
      if (res.delivered) {
        setNotice(`Test alert delivered to ${res.recipient || "configured channel"} (id #${res.id}).`);
      } else if (!res.email_configured) {
        setNotice(`Test alert saved (id #${res.id}). Set RESEND_API_KEY and ALERT_EMAIL_TO to send emails.`);
      } else {
        setError(`Test alert failed: ${res.delivery_error || "unknown error"}`);
      }
      await load();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  }

  if (authRequired) {
    return (
      <div className="login-shell">
        <div className="demo-banner">
          DEMO / PAPER ONLY — REAL MONEY PERMANENTLY DISABLED
        </div>
        <form className="card login-card" onSubmit={handleLogin}>
          <h2>Operator Login</h2>
          <p className="muted">Authenticate to control demo bots and inspect model metrics.</p>
          {error && <div className="error-box">{error}</div>}
          <label>
            Username
            <input value={username} onChange={(e) => setUsername(e.target.value)} required />
          </label>
          <label>
            Password
            <input
              type="password"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              required
            />
          </label>
          <button type="submit" disabled={busy}>
            {busy ? "Signing in..." : "Sign In"}
          </button>
        </form>
      </div>
    );
  }

  return (
    <div className="app-shell">
      <div className="demo-banner">
        DEMO / PAPER ONLY — REAL MONEY PERMANENTLY DISABLED (1% Trade Risk · 3% Total Open Risk · 3% Daily Limit · Isolated Max 3x)
      </div>

      <header className="topbar">
        <div>
          <h1>BTCUSDT, XAUUSD &amp; Multi-Coin Futures Platform</h1>
          <p className="muted">
            Bots start STOPPED in Signal-Only mode. Auto-Demo blocked without an approved active model.
          </p>
        </div>
        <div className="topbar-controls">
          <select value={marketFilter} onChange={(e) => setMarketFilter(e.target.value)}>
            <option value="all">All Markets</option>
            <option value="usdtm_futures">USDT-M Futures</option>
            <option value="spot">Spot (Long Only)</option>
            <option value="mt5_demo">MT5 Demo (XAUUSD)</option>
          </select>
          <button onClick={() => void handleBackfill()} disabled={busy}>
            Backfill Historical Data
          </button>
          <button onClick={() => void handleTrainNow()} disabled={busy}>
            Train &amp; Validate Model Now
          </button>
          <button className="secondary" onClick={() => void handleTestAlert()} disabled={busy}>
            Send Test Alert
          </button>
          <button
            className="secondary"
            onClick={() =>
              void runAction(
                () => runSafetyFilterScan("BTCUSDT", "usdtm_futures"),
                "Market safety scan completed."
              )
            }
            disabled={busy}
          >
            Run Safety Scan
          </button>
          <button onClick={() => void load()} disabled={busy}>
            Refresh
          </button>
          <button
            className="secondary"
            onClick={() => {
              setAuthToken(null);
              void load();
            }}
          >
            Logout
          </button>
        </div>
      </header>

      {error && <div className="error-box">{error}</div>}
      {notice && <div className="card">{notice}</div>}

      {!data ? (
        <div className="card">Loading demo platform state...</div>
      ) : (
        <>
          <section className="card">
            <div className="bot-header">
              <div>
                <h2>Market Safety Filter (News · Macro Calendar · Volatility · Freshness)</h2>
                <p className="muted">
                  RSS news (CoinDesk, Decrypt, Federal Reserve) is read-only untrusted data; it cannot change settings or place orders.
                </p>
              </div>
              {data.latest_safety_decision ? (
                <span
                  className={`status-pill ${
                    data.latest_safety_decision.decision === "TRADE"
                      ? "ok"
                      : data.latest_safety_decision.decision === "PAUSE"
                      ? "danger"
                      : "idle"
                  }`}
                >
                  {data.latest_safety_decision.decision} (size {(data.latest_safety_decision.size_multiplier * 100).toFixed(0)}%)
                </span>
              ) : (
                <span className="status-pill idle">NOT SCANNED</span>
              )}
            </div>
            {data.latest_safety_decision ? (
              <div className="bot-meta">
                <div>
                  <strong>Stop-Losses:</strong>{" "}
                  {data.latest_safety_decision.active_stop_losses_preserved
                    ? "ACTIVE & PRESERVED (even during PAUSE)"
                    : "CHECK REQUIRED"}
                  {data.latest_safety_decision.macro_event && (
                    <> · <strong>Macro Window:</strong> {data.latest_safety_decision.macro_event}</>
                  )}
                </div>
                <ul className="log-list" style={{ marginTop: 8 }}>
                  {data.latest_safety_decision.reasons.map((r, i) => (
                    <li key={i}>{r}</li>
                  ))}
                </ul>
              </div>
            ) : (
              <p className="muted">Click &ldquo;Run Safety Scan&rdquo; to evaluate live RSS feeds, US FOMC/CPI/Jobs calendar, and data freshness.</p>
            )}
          </section>

          <section className="kpi-grid">
            <div className="card kpi">
              <span className="muted">Realized PnL</span>
              <strong className={data.summary.realized_pnl >= 0 ? "pos" : "neg"}>
                ${data.summary.realized_pnl.toFixed(2)}
              </strong>
            </div>
            <div className="card kpi">
              <span className="muted">Max Drawdown</span>
              <strong className="neg">{(data.summary.max_drawdown_pct * 100).toFixed(2)}%</strong>
            </div>
            <div className="card kpi">
              <span className="muted">Win Rate (Closed)</span>
              <strong>
                {(data.summary.win_rate * 100).toFixed(1)}% ({data.summary.closed_trades})
              </strong>
            </div>
            <div className="card kpi">
              <span className="muted">Open Trades</span>
              <strong>{data.summary.open_trades} / 5 max</strong>
            </div>
            <div className="card kpi">
              <span className="muted">Email Alerts (Resend)</span>
              <strong>
                {data.alert_email_configured ? data.alert_email_to : "Not configured"}
              </strong>
            </div>
            <div className="card kpi">
              <span className="muted">Last Hourly Scan (UTC)</span>
              <strong>
                {data.last_hourly_scan_at
                  ? data.last_hourly_scan_at.replace("T", " ").slice(0, 19)
                  : "Not run yet"}
              </strong>
            </div>
            <div className="card kpi">
              <span className="muted">Active Closed Candles</span>
              <strong>
                {data.candle_counts.reduce((acc, c) => acc + c.count, 0).toLocaleString()} ({data.candle_counts.length} series)
              </strong>
            </div>
          </section>

          {data.candle_counts.length > 0 && (
            <section className="card">
              <h2>Stored Closed Candles &amp; 24/7 Worker Status</h2>
              <div className="table-scroll">
                <table>
                  <thead>
                    <tr>
                      <th>Symbol</th>
                      <th>Market Type</th>
                      <th>TF</th>
                      <th>Closed Candles</th>
                      <th>Latest Closed Bar (UTC)</th>
                    </tr>
                  </thead>
                  <tbody>
                    {data.candle_counts.slice(0, 12).map((c) => (
                      <tr key={`${c.symbol}_${c.market_type}_${c.timeframe}`}>
                        <td><strong>{c.symbol}</strong></td>
                        <td>{c.market_type}</td>
                        <td>{c.timeframe}</td>
                        <td>{c.count}</td>
                        <td>{c.latest_close_time || "-"}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </section>
          )}

          <section className="bot-grid">
            {data.bots.map((bot) => (
              <div className="card bot-card" key={`${bot.symbol}_${bot.market_type}`}>
                <div className="bot-header">
                  <div>
                    <h3>{bot.symbol}</h3>
                    <span className="tag">{bot.market_type}</span>
                    <span className="tag">{bot.margin_mode}</span>
                    <span className="tag">{bot.leverage}x</span>
                    <span className="tag">
                      {bot.execution_mode === "signal_only" ? "SIGNAL ONLY" : "AUTO DEMO"}
                    </span>
                  </div>
                  <span
                    className={`status-pill ${
                      bot.kill_switch_triggered
                        ? "danger"
                        : bot.running
                        ? "ok"
                        : "idle"
                    }`}
                  >
                    {bot.kill_switch_triggered
                      ? "KILL SWITCH"
                      : bot.running
                      ? "RUNNING"
                      : "STOPPED"}
                  </span>
                </div>

                <div className="bot-meta">
                  <div>
                    Active Model: <code>{bot.active_model_tag || "none"}</code>{" "}
                    {bot.active_model_tag && (
                      <span className="tag">
                        {bot.active_model_approved ? "approved" : "unapproved"}
                      </span>
                    )}
                  </div>
                  {bot.kill_switch_reason && (
                    <div className="neg">Kill Reason: {bot.kill_switch_reason}</div>
                  )}
                </div>

                <div className="bot-actions">
                  {bot.running ? (
                    <button
                      className="secondary"
                      disabled={busy}
                      onClick={() => void runAction(() => stopBot(bot.symbol, bot.market_type))}
                    >
                      Stop Bot
                    </button>
                  ) : (
                    <button
                      disabled={busy || bot.kill_switch_triggered}
                      onClick={() => void runAction(() => startBot(bot.symbol, bot.market_type))}
                    >
                      Start Bot
                    </button>
                  )}

                  <select
                    aria-label={`Execution mode ${bot.symbol}`}
                    value={bot.execution_mode}
                    disabled={busy}
                    onChange={(e) =>
                      void runAction(() =>
                        setBotExecutionMode(
                          bot.symbol,
                          bot.market_type,
                          e.target.value as "signal_only" | "auto_demo"
                        )
                      )
                    }
                  >
                    <option value="signal_only">Signal Only (Default)</option>
                    <option value="auto_demo" disabled={!bot.active_model_approved}>
                      Auto Demo (Approved Model Only)
                    </option>
                  </select>

                  {bot.market_type !== "spot" && (
                    <select
                      aria-label={`Leverage ${bot.symbol}`}
                      value={bot.leverage}
                      disabled={busy}
                      onChange={(e) =>
                        void runAction(() =>
                          setBotLeverage(bot.symbol, bot.market_type, Number(e.target.value))
                        )
                      }
                    >
                      <option value={1}>1x</option>
                      <option value={2}>2x (Default)</option>
                      <option value={3}>3x (Hard Max)</option>
                    </select>
                  )}

                  {bot.kill_switch_triggered ? (
                    <button
                      className="secondary"
                      disabled={busy}
                      onClick={() =>
                        void runAction(() => resetKillSwitch(bot.symbol, bot.market_type))
                      }
                    >
                      Reset Kill Switch
                    </button>
                  ) : (
                    <button
                      className="danger-btn"
                      disabled={busy}
                      onClick={() =>
                        void runAction(() =>
                          triggerKillSwitch(bot.symbol, bot.market_type, "manual_dashboard_halt")
                        )
                      }
                    >
                      Kill Switch
                    </button>
                  )}
                </div>
              </div>
            ))}
          </section>

          <section className="card">
            <h2>Equity &amp; Drawdown</h2>
            <EquityChart points={data.equity_curve} />
          </section>

          <section className="card">
            <h2>Multi-Coin Futures Scanner Signals (Top 30 Universe)</h2>
            <div className="table-scroll">
              <table>
                <thead>
                  <tr>
                    <th>Symbol</th>
                    <th>Side</th>
                    <th>Gross Exp.</th>
                    <th>Cost</th>
                    <th>Net Edge</th>
                    <th>Spread (bps)</th>
                    <th>SL / TP</th>
                    <th>Max Corr</th>
                    <th>Action</th>
                    <th>Reason</th>
                  </tr>
                </thead>
                <tbody>
                  {data.scanner_signals.length === 0 ? (
                    <tr>
                      <td colSpan={10} className="muted">
                        No scanner signals recorded yet.
                      </td>
                    </tr>
                  ) : (
                    data.scanner_signals.map((s) => (
                      <tr key={s.id}>
                        <td><strong>{s.symbol}</strong></td>
                        <td>{s.side}</td>
                        <td>{(s.expected_gross_return * 100).toFixed(2)}%</td>
                        <td>{(s.estimated_cost * 100).toFixed(2)}%</td>
                        <td className={s.expected_net_return > 0 ? "pos" : "neg"}>
                          {(s.expected_net_return * 100).toFixed(2)}%
                        </td>
                        <td>{s.spread_bps.toFixed(2)}</td>
                        <td>
                          {s.stop_loss?.toFixed(2) ?? "-"} / {s.take_profit?.toFixed(2) ?? "-"}
                        </td>
                        <td>{s.correlation_max.toFixed(2)}</td>
                        <td><span className="tag">{s.action_taken}</span></td>
                        <td>{s.reason || "-"}</td>
                      </tr>
                    ))
                  )}
                </tbody>
              </table>
            </div>
          </section>

          <section className="card">
            <h2>Trades</h2>
            <div className="table-scroll">
              <table>
                <thead>
                  <tr>
                    <th>ID</th>
                    <th>Symbol</th>
                    <th>Market</th>
                    <th>Side / Lev</th>
                    <th>Qty</th>
                    <th>Entry</th>
                    <th>Exit</th>
                    <th>SL / TP</th>
                    <th>Liq Px</th>
                    <th>Fee / Fund</th>
                    <th>PnL</th>
                    <th>Status / Reason</th>
                  </tr>
                </thead>
                <tbody>
                  {data.trades.length === 0 ? (
                    <tr>
                      <td colSpan={12} className="muted">
                        No demo trades recorded yet.
                      </td>
                    </tr>
                  ) : (
                    data.trades.map((t) => (
                      <tr key={t.id}>
                        <td>{t.id}</td>
                        <td>{t.symbol}</td>
                        <td>{t.market_type}</td>
                        <td>
                          {t.side} ({t.leverage}x)
                        </td>
                        <td>{t.qty.toFixed(4)}</td>
                        <td>{t.entry_price.toFixed(2)}</td>
                        <td>{t.exit_price !== null ? t.exit_price.toFixed(2) : "-"}</td>
                        <td>
                          {t.stop_loss.toFixed(2)} / {t.take_profit !== null ? t.take_profit.toFixed(2) : "-"}
                        </td>
                        <td>{t.liquidation_price !== null ? t.liquidation_price.toFixed(2) : "-"}</td>
                        <td>
                          ${t.fee.toFixed(2)} / ${t.funding_paid.toFixed(2)}
                        </td>
                        <td className={(t.pnl ?? 0) >= 0 ? "pos" : "neg"}>
                          {t.pnl !== null ? `$${t.pnl.toFixed(2)}` : "-"}
                        </td>
                        <td>
                          {t.status} {t.reason ? `(${t.reason})` : ""}
                        </td>
                      </tr>
                    ))
                  )}
                </tbody>
              </table>
            </div>
          </section>

          <section className="card">
            <h2>Model Versions &amp; Honest Baseline Comparisons</h2>
            <div className="table-scroll">
              <table>
                <thead>
                  <tr>
                    <th>Version</th>
                    <th>Symbol / Market</th>
                    <th>Status / Auto</th>
                    <th>Honest Assessment / Decision</th>
                    <th>Action</th>
                  </tr>
                </thead>
                <tbody>
                  {data.models.length === 0 ? (
                    <tr>
                      <td colSpan={5} className="muted">
                        No model versions trained yet.
                      </td>
                    </tr>
                  ) : (
                    data.models.map((m) => (
                      <tr key={m.id}>
                        <td><code>{m.version_tag}</code></td>
                        <td>{m.symbol} ({m.market_type})</td>
                        <td>
                          <span className="tag">{m.status}</span>
                          <span className="tag">{m.approved_for_auto ? "approved" : "unapproved"}</span>
                        </td>
                        <td>
                          {m.decision_reason ||
                            String(m.baseline_comparison?.honest_assessment || "-")}
                        </td>
                        <td>
                          {m.status === "retired" && (
                            <button
                              className="secondary"
                              disabled={busy}
                              onClick={() =>
                                void runAction(() =>
                                  rollbackModel(m.symbol, m.market_type, m.id)
                                )
                              }
                            >
                              Rollback
                            </button>
                          )}
                        </td>
                      </tr>
                    ))
                  )}
                </tbody>
              </table>
            </div>
          </section>

          <section className="two-col">
            <div className="card">
              <h2>Recent Alerts</h2>
              {data.alerts.length === 0 ? (
                <p className="muted">No alerts triggered.</p>
              ) : (
                <ul className="log-list">
                  {data.alerts.map((a) => (
                    <li key={a.id}>
                      <span className="tag">{a.severity}</span> [{a.category}] {a.message}{" "}
                      <span className="muted">({a.delivered ? "delivered" : a.delivery_error || "stored"})</span>
                    </li>
                  ))}
                </ul>
              )}
            </div>
            <div className="card">
              <h2>Data Quality &amp; System Logs</h2>
              {data.data_quality.length === 0 && data.logs.length === 0 ? (
                <p className="muted">No logs yet.</p>
              ) : (
                <ul className="log-list">
                  {data.data_quality.slice(0, 6).map((dq) => (
                    <li key={`dq-${dq.id}`}>
                      [DQ] {dq.symbol}/{dq.market_type} ({dq.timeframe}): +{dq.rows_inserted} rows,{" "}
                      {dq.duplicates_found} dups, {dq.gaps_found} gaps
                    </li>
                  ))}
                  {data.logs.slice(0, 8).map((l) => (
                    <li key={`log-${l.id}`}>
                      [{l.level}] {l.module}: {l.message}
                    </li>
                  ))}
                </ul>
              )}
            </div>
          </section>
        </>
      )}
    </div>
  );
}
