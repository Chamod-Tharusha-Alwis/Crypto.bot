import { useMemo } from "react";
import {
  type BotItem,
  resetKillSwitch,
  setBotExecutionMode,
  setBotLeverage,
  startBot,
  stopBot,
  triggerKillSwitch,
} from "../api";
import { useAppData } from "../context/AppDataContext";

export function BotsPage() {
  const { overview, loading, busy, busyAction, setBusyAction, setError, setNotice, refreshAll } = useAppData();

  const sortedBots = useMemo(() => {
    const list = [...(overview?.bots ?? [])];
    const order = (b: BotItem) => {
      if (b.symbol === "ALL_MARKET_AI") return 0;
      if (b.symbol === "BTCUSDT" && b.market_type === "usdtm_futures") return 1;
      if (b.symbol === "BTCUSDT" && b.market_type === "spot") return 2;
      if (b.symbol === "XAUUSD") return 3;
      return 4;
    };
    return list.sort((a, b) => order(a) - order(b));
  }, [overview?.bots]);

  const diagByKey = useMemo(() => {
    const map = new Map<string, string[]>();
    for (const pb of overview?.why_no_trades?.per_bot ?? []) {
      map.set(`${pb.symbol}:${pb.market_type}`, pb.reasons ?? []);
    }
    return map;
  }, [overview?.why_no_trades?.per_bot]);

  const maxLev = Math.min(5, overview?.futures_max_leverage ?? 5);

  async function act(actionKey: string, fn: () => Promise<unknown>, okMsg: string) {
    if (busy) return;
    setBusyAction(actionKey);
    setError(null);
    setNotice(null);
    try {
      await fn();
      setNotice(okMsg);
      await refreshAll(false);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Bot command failed");
    } finally {
      setBusyAction(null);
    }
  }

  if (loading && !overview) {
    return <div className="state-box">Loading bots...</div>;
  }

  return (
    <section className="bot-grid" aria-label="Configured Trading Bots">
      {sortedBots.map((bot) => {
        const isSpot = bot.market_type === "spot";
        const isPrimary = bot.symbol === "ALL_MARKET_AI";
        const levVal = !isSpot && bot.leverage_mode === "auto" ? "auto" : String(bot.leverage);
        const reasons = diagByKey.get(`${bot.symbol}:${bot.market_type}`) ?? [];

        return (
          <article
            key={`${bot.symbol}:${bot.market_type}`}
            className={`bot-card ${isPrimary ? "primary-bot" : ""}`}
          >
            <div className="bot-card-top">
              <div>
                <h2 className="panel-title">
                  {isPrimary ? "ALL_MARKET_AI" : bot.symbol}
                </h2>
                <div className="muted">
                  {bot.market_type} · {bot.margin_mode} · {bot.expected_timeframe || "1h"}
                </div>
              </div>
              <div style={{ display: "flex", gap: 6, alignItems: "center", flexWrap: "wrap" }}>
                {bot.active_model_valid && bot.active_model_approved ? (
                  <span
                    className="pill ok"
                    title="Validated walk-forward ML model is active for scoring on this bot"
                  >
                    AI MODEL ACTIVE
                  </span>
                ) : (
                  <>
                    <span
                      className="pill idle"
                      title="No ML model passed the strict 90-day real-Binance OOS gate — AI stays Signal-Only"
                    >
                      AI SIGNAL-ONLY
                    </span>
                    {bot.execution_mode === "experimental_demo_auto" && (
                      <span
                        className="pill warn"
                        title="Operator enabled Experimental Demo Auto — places demo trades using rule-based MTF fallback"
                      >
                        RULE FALLBACK (UNPROVEN)
                      </span>
                    )}
                  </>
                )}
                <span
                  className={`pill ${
                    bot.kill_switch_triggered ? "danger" : bot.running ? "ok" : "idle"
                  }`}
                >
                  {bot.kill_switch_triggered ? "KILL SWITCH" : bot.running ? "RUNNING" : "STOPPED"}
                </span>
              </div>
            </div>

            <div className="bot-meta">
              <div>
                Model:{" "}
                {bot.active_model_valid && bot.active_model_tag ? (
                  <>
                    <strong>{bot.active_model_tag}</strong>{" "}
                    <span className={`pill ${bot.active_model_approved ? "ok" : "warn"}`}>
                      {bot.active_model_approved ? "APPROVED" : "UNAPPROVED"}
                    </span>
                  </>
                ) : (
                  <span
                    className="pill warn"
                    title={(bot.active_model_invalid_reasons ?? ["No valid model"]).join(" | ")}
                  >
                    {bot.active_model_display || "No valid model"}
                  </span>
                )}
              </div>
              <div>
                Leverage:{" "}
                <strong>
                  {isSpot
                    ? "1x Cash"
                    : bot.leverage_mode === "auto"
                    ? `Auto (1x–${maxLev}x)`
                    : `Cap ${bot.leverage}x`}
                </strong>
              </div>
              {reasons.length > 0 && (
                <details className="expand-box" style={{ marginTop: 4 }}>
                  <summary>{reasons[0]}</summary>
                  {reasons.length > 1 && (
                    <ul style={{ margin: "6px 0 0 18px", padding: 0, fontSize: 12 }} className="muted">
                      {reasons.map((r, i) => (
                        <li key={i}>{r}</li>
                      ))}
                    </ul>
                  )}
                </details>
              )}
              {bot.kill_switch_reason && (
                <div className="neg">Kill reason: {bot.kill_switch_reason}</div>
              )}
            </div>

            <div className="bot-controls-row">
              <button
                type="button"
                className="btn-emerald btn-sm"
                disabled={
                  busy ||
                  bot.running ||
                  bot.kill_switch_triggered ||
                  (bot.candle_count != null && bot.candle_count <= 0)
                }
                title={
                  bot.kill_switch_triggered
                    ? "Kill Switch active — reset first"
                    : bot.candle_count != null && bot.candle_count <= 0
                    ? `Cannot start: 0 candles stored for ${bot.symbol}`
                    : `Start ${bot.symbol}`
                }
                onClick={() =>
                  void act(
                    `start:${bot.symbol}:${bot.market_type}`,
                    () => startBot(bot.symbol, bot.market_type),
                    `Started ${bot.symbol}`
                  )
                }
              >
                {busyAction === `start:${bot.symbol}:${bot.market_type}`
                  ? "Starting..."
                  : bot.candle_count != null && bot.candle_count <= 0
                  ? "No Data (0)"
                  : "Start"}
              </button>
              <button
                type="button"
                className="btn-ghost btn-sm"
                disabled={busy || !bot.running}
                onClick={() =>
                  void act(
                    `stop:${bot.symbol}:${bot.market_type}`,
                    () => stopBot(bot.symbol, bot.market_type),
                    `Stopped ${bot.symbol}`
                  )
                }
              >
                {busyAction === `stop:${bot.symbol}:${bot.market_type}` ? "Stopping..." : "Stop"}
              </button>

              <select
                aria-label={`Execution mode for ${bot.symbol}`}
                value={bot.execution_mode}
                disabled={busy}
                onChange={(e) => {
                  const nextMode = e.target.value as
                    | "signal_only"
                    | "experimental_demo_auto"
                    | "auto_demo";
                  let confirmed = false;
                  if (nextMode === "experimental_demo_auto") {
                    const ok = window.confirm(
                      `CONFIRM EXPERIMENTAL DEMO AUTO on ${bot.symbol} (${bot.market_type})?\n\n` +
                        `• Allows DEMO orders using active model or rule-based MTF fallback.\n` +
                        `• Default is Signal-Only. Real mode stays OFF.\n\n` +
                        `Enable Experimental Demo Auto for ${bot.symbol}?`
                    );
                    if (!ok) return;
                    confirmed = true;
                  }
                  void act(
                    `mode:${bot.symbol}:${bot.market_type}`,
                    () => setBotExecutionMode(bot.symbol, bot.market_type, nextMode, confirmed),
                    `Updated mode for ${bot.symbol} to ${nextMode}`
                  );
                }}
              >
                <option value="signal_only">Signal-Only</option>
                <option value="experimental_demo_auto">Experimental Demo</option>
                <option value="auto_demo" disabled={!bot.active_model_approved}>
                  Auto-Demo {!bot.active_model_approved ? "(Locked)" : ""}
                </option>
              </select>

              {!isSpot && (
                <select
                  aria-label={`Leverage mode for ${bot.symbol}`}
                  value={levVal}
                  disabled={busy}
                  onChange={(e) => {
                    const v = e.target.value;
                    if (v === "auto") {
                      void act(
                        `lev:${bot.symbol}:${bot.market_type}`,
                        () => setBotLeverage(bot.symbol, bot.market_type, Math.min(bot.leverage, maxLev), "auto"),
                        `Set Auto leverage (1x–${maxLev}x) on ${bot.symbol}`
                      );
                    } else {
                      void act(
                        `lev:${bot.symbol}:${bot.market_type}`,
                        () => setBotLeverage(bot.symbol, bot.market_type, Number(v), "manual"),
                        `Set ${v}x cap on ${bot.symbol}`
                      );
                    }
                  }}
                >
                  <option value="auto">Auto (1x–{maxLev}x)</option>
                  {[1, 2, 3, 4, 5].filter((n) => n <= maxLev).map((n) => (
                    <option key={n} value={String(n)}>
                      Cap {n}x
                    </option>
                  ))}
                </select>
              )}

              {bot.kill_switch_triggered ? (
                <button
                  type="button"
                  className="btn-warn btn-sm"
                  disabled={busy}
                  onClick={() => {
                    if (window.confirm(`Reset Kill Switch on ${bot.symbol}/${bot.market_type}?`)) {
                      void act(
                        `rks:${bot.symbol}:${bot.market_type}`,
                        () => resetKillSwitch(bot.symbol, bot.market_type),
                        `Reset Kill Switch on ${bot.symbol}`
                      );
                    }
                  }}
                >
                  {busyAction === `rks:${bot.symbol}:${bot.market_type}` ? "Resetting..." : "Reset Kill Switch"}
                </button>
              ) : (
                <button
                  type="button"
                  className="btn-danger btn-sm"
                  disabled={busy}
                  onClick={() => {
                    if (window.confirm(`Trigger Kill Switch on ${bot.symbol}/${bot.market_type}?`)) {
                      void act(
                        `ks:${bot.symbol}:${bot.market_type}`,
                        () => triggerKillSwitch(bot.symbol, bot.market_type, "manual_bot_kill"),
                        `Triggered Kill Switch on ${bot.symbol}`
                      );
                    }
                  }}
                >
                  {busyAction === `ks:${bot.symbol}:${bot.market_type}` ? "Triggering..." : "Kill Switch"}
                </button>
              )}
            </div>
          </article>
        );
      })}
    </section>
  );
}
