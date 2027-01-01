import { FormEvent, useCallback, useEffect, useMemo, useState } from "react";
import {
  type AccountSummary,
  type BotItem,
  type BotPerformanceResponse,
  type DashboardOverview,
  type LivePosition,
  type MarketSymbolItem,
  backfillHistoricalData,
  closeLivePosition,
  fetchAccountSummary,
  fetchBotPerformance,
  fetchLivePositions,
  fetchMarketSymbols,
  fetchOverview,
  getAuthToken,
  login,
  openTestDemoTrade,
  reconcilePositionsNow,
  resetKillSwitch,
  rollbackModel,
  runAiScanNow,
  runSafetyFilterScan,
  sendTestAlert,
  setAuthToken,
  setBotExecutionMode,
  setBotLeverage,
  startBot,
  stopBot,
  trainAllBotsNow,
  trainAndValidateModelNow,
  triggerKillSwitch,
} from "./api";
import { ErrorBoundary } from "./components/ErrorBoundary";
import { LiveChart } from "./components/LiveChart";
import { PerformanceTab } from "./components/PerformanceTab";
import { TradingSettingsPage } from "./components/TradingSettingsPage";

type WorkspaceTab = "bots" | "scanner" | "models" | "performance" | "history" | "system";
type PageView = "terminal" | "settings";

function fmtUsd(val: number, signed = false): string {
  if (!Number.isFinite(val)) return "$0.00";
  const sign = signed && val > 0 ? "+" : val < 0 ? "-" : "";
  return `${sign}$${Math.abs(val).toLocaleString(undefined, {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  })}`;
}

function fmtPrice(px: number | null | undefined): string {
  if (px === null || px === undefined || !Number.isFinite(px) || px === 0) return "—";
  if (px >= 1000) return px.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  if (px >= 1) return px.toLocaleString(undefined, { minimumFractionDigits: 3, maximumFractionDigits: 4 });
  return px.toLocaleString(undefined, { minimumFractionDigits: 5, maximumFractionDigits: 6 });
}

function fmtCompactVol(v: number): string {
  if (v >= 1e9) return `$${(v / 1e9).toFixed(2)}B`;
  if (v >= 1e6) return `$${(v / 1e6).toFixed(1)}M`;
  if (v >= 1e3) return `$${(v / 1e3).toFixed(0)}K`;
  return `$${v.toFixed(0)}`;
}

function fmtClock(date: Date, timeZone: string): string {
  return new Intl.DateTimeFormat("en-GB", {
    timeZone,
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
  }).format(date);
}

export function App() {
  const [data, setData] = useState<DashboardOverview | null>(null);
  const [account, setAccount] = useState<AccountSummary | null>(null);
  const [livePositions, setLivePositions] = useState<LivePosition[]>([]);
  const [marketSymbols, setMarketSymbols] = useState<MarketSymbolItem[]>([]);
  const [activeTab, setActiveTab] = useState<WorkspaceTab>("bots");
  const [activePage, setActivePage] = useState<PageView>("terminal");
  const [chartSymbol, setChartSymbol] = useState("BTCUSDT");
  const [chartMarketType, setChartMarketType] = useState("usdtm_futures");
  const [safetyExpanded, setSafetyExpanded] = useState(false);

  const [scannerSearch, setScannerSearch] = useState("");
  const [scannerOnlyShortlist, setScannerOnlyShortlist] = useState(true);
  const [candleSearch, setCandleSearch] = useState("");
  const [profitRange, setProfitRange] = useState<"1d" | "7d" | "30d" | "90d" | "all">("30d");
  const [profitWindow, setProfitWindow] = useState<BotPerformanceResponse | null>(null);

  const [authRequired, setAuthRequired] = useState(() => !getAuthToken());
  const [username, setUsername] = useState("admin");
  const [password, setPassword] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [clock, setClock] = useState<Date>(() => new Date());

  // Live UTC & Asia/Colombo ticking clock
  useEffect(() => {
    const id = window.setInterval(() => setClock(new Date()), 1000);
    return () => window.clearInterval(id);
  }, []);

  const loadAll = useCallback(async () => {
    if (!getAuthToken()) {
      setAuthRequired(true);
      return;
    }
    try {
      const [ov, acc, posRes, symRes] = await Promise.all([
        fetchOverview(),
        fetchAccountSummary().catch(() => null),
        fetchLivePositions().catch(() => ({ count: 0, total_unrealized_pnl_usdt: 0, total_margin_used_usdt: 0, positions: [] })),
        fetchMarketSymbols(false).catch(() => ({ count: 0, eligible_count: 0, shortlisted_count: 0, symbols: [] })),
      ]);
      setData(ov);
      if (acc) setAccount(acc);
      setLivePositions(posRes.positions);
      if (symRes.symbols.length > 0) setMarketSymbols(symRes.symbols);
      setAuthRequired(false);
      setError(null);
    } catch (err) {
      if (err instanceof Error && err.message === "AUTH_REQUIRED") {
        setAuthRequired(true);
      } else {
        setError(err instanceof Error ? err.message : "Failed to load dashboard");
      }
    }
  }, []);

  useEffect(() => {
    if (authRequired || !getAuthToken()) return;
    void loadAll();
    // Refresh overview & account every 20s when visible
    const ovTimer = window.setInterval(() => {
      if (!document.hidden && getAuthToken()) void loadAll();
    }, 20_000);
    return () => window.clearInterval(ovTimer);
  }, [loadAll, authRequired]);

  // Fast 4s poll for live active positions & unrealized PnL (pauses when tab is hidden)
  useEffect(() => {
    if (authRequired || !getAuthToken()) return;
    const posTimer = window.setInterval(async () => {
      if (document.hidden || !getAuthToken()) return;
      try {
        const res = await fetchLivePositions();
        setLivePositions(res.positions);
      } catch {
        // silent background poll
      }
    }, 4000);
    return () => window.clearInterval(posTimer);
  }, [authRequired]);

  // Date-filtered total bot profit after fees on KPI strip
  useEffect(() => {
    if (authRequired || !getAuthToken() || profitRange === "all") {
      setProfitWindow(null);
      return;
    }
    const ctrl = new AbortController();
    fetchBotPerformance({ range: profitRange, account_env: "demo", mode: "all" }, ctrl.signal)
      .then((res) => setProfitWindow(res))
      .catch(() => null);
    return () => ctrl.abort();
  }, [authRequired, profitRange, data?.summary.closed_trades]);

  async function handleLogin(e: FormEvent) {
    e.preventDefault();
    setBusy(true);
    setError(null);
    try {
      await login(username, password);
      setPassword("");
      await loadAll();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Login failed");
    } finally {
      setBusy(false);
    }
  }

  async function runAction(fn: () => Promise<unknown>, successMsg?: string) {
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      await fn();
      if (successMsg) setNotice(successMsg);
      await loadAll();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Action failed");
    } finally {
      setBusy(false);
    }
  }

  async function handleTestDemoTrade() {
    const confirmed = window.confirm(
      "DEMO ONLY — Open smallest allowed BTCUSDT USDT-M Futures LONG order at 1x isolated margin?\n\n" +
        "• Stop-Loss: -2.0% (exchange STOP_MARKET with fail-close)\n" +
        "• Take-Profit: +3.0% (exchange TAKE_PROFIT_MARKET)\n" +
        "• Risk: well under 1% cap · respects kill switch & open trade limits\n\n" +
        "Click OK to place this demo test trade. You can close it immediately with Close Position."
    );
    if (!confirmed) return;
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      const res = await openTestDemoTrade();
      setActivePage("terminal");
      setChartSymbol(res.symbol);
      setChartMarketType(res.market_type);
      setNotice(
        `Test Demo Trade #${res.trade_id} opened: ${res.symbol} LONG 1x, qty=${res.qty}, ` +
          `entry=$${fmtPrice(res.entry_price)}, SL=$${fmtPrice(res.stop_loss)}, TP=$${fmtPrice(res.take_profit)} ` +
          `(${res.exchange_order_submitted ? "Binance Demo order submitted" : "paper DB mode"}).`
      );
      await loadAll();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Test Demo Trade failed");
    } finally {
      setBusy(false);
    }
  }

  async function handleReconcilePositions() {
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      const res = await reconcilePositionsNow();
      setLivePositions(res.positions);
      const parts: string[] = [];
      if (res.imported_from_exchange.length) parts.push(`imported ${res.imported_from_exchange.join(", ")}`);
      if (res.closed_in_db.length) parts.push(`closed stale DB ${res.closed_in_db.join(", ")}`);
      if (res.stops_verified.length) parts.push(`SL verified ${res.stops_verified.join(", ")}`);
      if (res.warnings.length) parts.push(`warnings: ${res.warnings.join("; ")}`);
      setNotice(
        `Position reconciliation complete (${res.open_positions_count} open)` +
          (parts.length ? `: ${parts.join(" · ")}` : ".")
      );
      await loadAll();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Position reconciliation failed");
    } finally {
      setBusy(false);
    }
  }

  async function handleManualClose(pos: LivePosition) {
    const confirmed = window.confirm(
      `Confirm MANUAL DEMO CLOSE for ${pos.symbol} (${pos.side.toUpperCase()} ${pos.selected_leverage}x)?\n` +
        `Entry: $${fmtPrice(pos.entry_price)} | Mark: $${fmtPrice(pos.mark_price)} | Est PnL: ${fmtUsd(pos.unrealized_pnl_usdt, true)}`
    );
    if (!confirmed) return;
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      const res = await closeLivePosition(pos.symbol, pos.market_type);
      setNotice(
        `Closed ${res.symbol} @ $${fmtPrice(res.exit_price)} | Realized PnL: ${fmtUsd(res.pnl, true)}`
      );
      await loadAll();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Manual close failed");
    } finally {
      setBusy(false);
    }
  }

  const topPickSymbols = useMemo(() => {
    const syms: string[] = [];
    for (const s of data?.scanner_signals ?? []) {
      if ((s.side === "long" || s.side === "short") && !syms.includes(s.symbol)) {
        syms.push(s.symbol);
      }
    }
    return syms;
  }, [data?.scanner_signals]);

  const sortedBots = useMemo(() => {
    const list = [...(data?.bots ?? [])];
    const order = (b: BotItem) => {
      if (b.symbol === "ALL_MARKET_AI") return 0;
      if (b.symbol === "BTCUSDT" && b.market_type === "usdtm_futures") return 1;
      if (b.symbol === "BTCUSDT" && b.market_type === "spot") return 2;
      if (b.symbol === "XAUUSD") return 3;
      return 4;
    };
    return list.sort((a, b) => order(a) - order(b));
  }, [data?.bots]);

  const filteredMarketSymbols = useMemo(() => {
    const q = scannerSearch.trim().toUpperCase();
    return marketSymbols.filter((c) => {
      if (scannerOnlyShortlist && !c.shortlisted) return false;
      if (q && !c.symbol.includes(q) && !(c.reason || "").toUpperCase().includes(q)) return false;
      return true;
    });
  }, [marketSymbols, scannerSearch, scannerOnlyShortlist]);

  const filteredCandles = useMemo(() => {
    const q = candleSearch.trim().toUpperCase();
    return (data?.candle_counts ?? []).filter(
      (c) => !q || c.symbol.includes(q) || c.market_type.toUpperCase().includes(q)
    );
  }, [data?.candle_counts, candleSearch]);

  const closedTrades = useMemo(
    () => (data?.trades ?? []).filter((t) => t.status === "closed"),
    [data?.trades]
  );

  // Aggregate live unrealized PnL from fast-polled positions if exchange summary is 0/degraded
  const livePosUnrealized = useMemo(
    () => livePositions.reduce((acc, p) => acc + p.unrealized_pnl_usdt, 0),
    [livePositions]
  );
  const displayUnrealized =
    account && Math.abs(account.total_unrealized_pnl_usdt) > 0
      ? account.total_unrealized_pnl_usdt
      : livePosUnrealized;
  const displayUnrealizedPct =
    account && account.wallet_balance_usdt > 0
      ? (displayUnrealized / account.wallet_balance_usdt) * 100
      : 0;

  if (authRequired) {
    return (
      <div className="login-shell">
        <div className="demo-ribbon">
          <span>DEMO MODE ACTIVE — REAL ACCOUNT OFF BY DEFAULT (6-GATE LOCK)</span>
          <span className="demo-ribbon-sub">demo-fapi.binance.com · demo-api.binance.com · MT5 Demo</span>
        </div>
        <div className="login-center">
          <form className="login-card" onSubmit={handleLogin}>
            <div className="brand-logo">
              <div className="brand-mark">AQ</div>
              <div>
                <h1 className="brand-title">AegisQuant</h1>
                <div className="brand-sub">Institutional Demo Trading Terminal</div>
              </div>
            </div>
            {error && <div className="error-bar">{error}</div>}
            <label>
              Operator Username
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
            <button type="submit" className="btn-primary" disabled={busy}>
              {busy ? "Authenticating..." : "Sign In to Demo Terminal"}
            </button>
          </form>
        </div>
      </div>
    );
  }

  const safety = data?.latest_safety_decision ?? null;
  const safetyClass = safety ? safety.decision.toLowerCase() : "unknown";
  const maxLev = data?.futures_max_leverage ?? 20;

  const openCount = account?.open_positions_count ?? livePositions.length;
  const maxOpen = account?.max_open_trades ?? 5;
  const openRiskPct = (account?.total_open_risk_pct ?? 0) * 100;
  const maxOpenRiskPct = (account?.max_total_open_risk_pct ?? 0.03) * 100;
  const dailyLossPct = (account?.daily_loss_used_pct ?? 0) * 100;
  const maxDailyLossPct = (account?.max_daily_loss_pct ?? 0.03) * 100;

  const realGate = data?.real_account_gate ?? null;
  const whyNoTrades = data?.why_no_trades ?? null;
  const ribbonText =
    realGate?.status_label ?? "DEMO MODE — REAL ACCOUNT OFF BY DEFAULT (6-GATE LOCK)";

  const filteredNetProfit =
    profitRange === "all"
      ? (data?.summary.realized_pnl ?? 0)
      : (profitWindow?.summary.realized_pnl_net_usdt ?? 0);
  const filteredFees =
    profitRange === "all"
      ? (data?.summary.total_fees ?? 0)
      : (profitWindow?.summary.total_fees_usdt ?? 0);
  const filteredFunding =
    profitRange === "all"
      ? (data?.summary.total_funding_paid ?? 0)
      : (profitWindow?.summary.total_funding_usdt ?? 0);
  const filteredClosedCount =
    profitRange === "all"
      ? (data?.summary.closed_trades ?? 0)
      : (profitWindow?.summary.closed_trade_count ?? 0);

  return (
    <div>
      {/* 1. Slim Persistent Safety Ribbon showing TRUE Real Account Gate status */}
      <div className="demo-ribbon">
        <span>{ribbonText}</span>
        <span className="demo-ribbon-sub tabular">
          Isolated · One-Way · Dynamic 1x–{maxLev}x · ≤1% Risk/Trade · ≤3% Open Risk · ≤3% Daily Loss Limit · Max 5 Trades
        </span>
      </div>

      {/* 2. Persistent AegisQuant Top Header */}
      <header className="terminal-header">
        <div className="brand-block">
          <div className="brand-logo">
            <div className="brand-mark">AQ</div>
            <div>
              <h1 className="brand-title">AegisQuant</h1>
              <div className="brand-sub">All-Coin USDT-M Futures AI · Spot · XAUUSD Demo</div>
            </div>
          </div>

          <div className="segmented" style={{ marginLeft: 4 }}>
            <button
              type="button"
              className={activePage === "terminal" ? "seg-btn active" : "seg-btn"}
              onClick={() => setActivePage("terminal")}
            >
              Terminal
            </button>
            <button
              type="button"
              className={activePage === "settings" ? "seg-btn active" : "seg-btn"}
              onClick={() => setActivePage("settings")}
            >
              Trading Settings
            </button>
          </div>

          <div className="clock-group tabular">
            <span className="clock-pill">
              UTC <strong>{fmtClock(clock, "UTC")}</strong>
            </span>
            <span className="clock-pill">
              LKT <strong>{fmtClock(clock, "Asia/Colombo")}</strong>
            </span>
          </div>

          <button
            type="button"
            className={`safety-badge-btn ${safetyClass}`}
            onClick={() => setSafetyExpanded((v) => !v)}
            title="Click to inspect Market Safety Filter reasons"
          >
            <span>SAFETY: {safety ? safety.decision : "UNSCANNED"}</span>
            {safety && <span>({Math.round(safety.size_multiplier * 100)}%)</span>}
            <span>{safetyExpanded ? "▴" : "▾"}</span>
          </button>
        </div>

        <div className="header-actions">
          <button
            className="btn-primary"
            disabled={busy}
            onClick={async () => {
              setBusy(true);
              setError(null);
              setNotice("Running 2-stage All-Coin AI scan across demo-fapi.binance.com...");
              try {
                const r = await runAiScanNow(true, 40);
                setNotice(
                  `AI Scan ${r.scan_batch_id}: screened ${r.total_perpetuals_screened} perps, shortlisted ${r.shortlisted_count}, scored ${r.signals_count} coins, +${r.candles_inserted} closed bars, Safety=${r.safety_decision.decision}.`
                );
                await fetchMarketSymbols(true).then((s) => setMarketSymbols(s.symbols)).catch(() => null);
                await loadAll();
              } catch (err) {
                setError(err instanceof Error ? err.message : "AI Scan failed");
                setNotice(null);
              } finally {
                setBusy(false);
              }
            }}
          >
            Run AI Scan Now
          </button>

          <button
            className="btn-emerald"
            disabled={busy}
            onClick={() => void handleTestDemoTrade()}
            title="Open smallest allowed BTCUSDT 1x isolated demo order with SL & TP"
          >
            Test Demo Trade
          </button>

          <button
            className="btn-ghost"
            disabled={busy}
            onClick={async () => {
              setBusy(true);
              setError(null);
              setNotice("Backfilling 800 closed 1h BTCUSDT + top-30 futures candles & funding...");
              try {
                const r = await backfillHistoricalData(800, true, 30);
                setNotice(
                  `Backfilled BTC fut +${r.collection.btcusdt_futures_inserted}, spot +${r.collection.btcusdt_spot_inserted}, funding +${r.collection.funding_inserted}, top-30 (${r.collection.top30_symbols_collected} coins, +${r.collection.top30_candles_inserted} bars). Safety: ${r.safety_decision.decision}.`
                );
                await loadAll();
              } catch (err) {
                setError(err instanceof Error ? err.message : "Backfill failed");
                setNotice(null);
              } finally {
                setBusy(false);
              }
            }}
          >
            Backfill Data
          </button>

          <button
            className="btn-ghost"
            disabled={busy}
            onClick={async () => {
              setBusy(true);
              setError(null);
              setNotice("Training & evaluating all 5 bots (same unseen period; missing data reported honestly)...");
              try {
                const r = await trainAllBotsNow();
                const summary = r.results
                  .map((x) => `${x.bot}: ${x.status}${x.version_tag ? ` (${x.version_tag})` : x.reason ? ` — ${x.reason}` : ""}`)
                  .join(" | ");
                setNotice(`Multi-Bot Training (${r.count}): ${summary}`);
                await loadAll();
              } catch (err) {
                setError(err instanceof Error ? err.message : "Multi-bot training failed");
                setNotice(null);
              } finally {
                setBusy(false);
              }
            }}
          >
            Train All Bots
          </button>

          <button
            className="btn-ghost"
            disabled={busy}
            onClick={() =>
              void runAction(async () => {
                const r = await runSafetyFilterScan("BTCUSDT", "usdtm_futures");
                setNotice(`Safety Filter: ${r.decision} (${(r.size_multiplier * 100).toFixed(0)}%) — ${r.reasons.join("; ")}`);
              })
            }
          >
            Safety Scan
          </button>

          <button
            className="btn-ghost"
            disabled={busy}
            onClick={() =>
              void runAction(async () => {
                const r = await sendTestAlert();
                setNotice(
                  r.delivered
                    ? `Test alert email sent to ${r.recipient || "configured recipient"}.`
                    : `Alert logged (#${r.id}), not emailed: ${r.delivery_error || "Resend not configured"}`
                );
              })
            }
          >
            Test Alert
          </button>

          <button className="btn-ghost" disabled={busy} onClick={() => void loadAll()}>
            Refresh
          </button>

          <button
            className="btn-ghost"
            onClick={() => {
              setAuthToken(null);
              setAuthRequired(true);
              setData(null);
              setAccount(null);
              setLivePositions([]);
              setMarketSymbols([]);
              setProfitWindow(null);
              setError(null);
              setNotice(null);
            }}
          >
            Logout
          </button>
        </div>
      </header>

      {/* Expandable Market Safety Filter Details */}
      {safetyExpanded && safety && (
        <div className="safety-drawer">
          <div>
            <strong>
              Market Safety Filter: {safety.decision} (Size {(safety.size_multiplier * 100).toFixed(0)}%)
            </strong>
            <span className="muted" style={{ marginLeft: 10 }}>
              Evaluated {safety.evaluated_at ? new Date(safety.evaluated_at).toLocaleString() : "—"} · Active Stop-Losses Preserved:{" "}
              {safety.active_stop_losses_preserved ? "YES" : "NO"}
            </span>
            <ul>
              {safety.reasons.map((r, i) => (
                <li key={i} className="wrap-anywhere">
                  {r}
                </li>
              ))}
            </ul>
          </div>
          <button className="btn-ghost btn-sm" onClick={() => setSafetyExpanded(false)}>
            Hide
          </button>
        </div>
      )}

      <main className="workspace">
        {activePage === "settings" ? (
          <TradingSettingsPage
            defaultEquity={account?.margin_balance_usdt || account?.wallet_balance_usdt || 10000}
            onSaved={() => void loadAll()}
          />
        ) : (
          <>
        {error && (
          <div className="error-bar">
            <span className="wrap-anywhere">{error}</span>
            <button className="btn-ghost btn-sm" onClick={() => setError(null)}>
              Dismiss
            </button>
          </div>
        )}
        {notice && (
          <div className="notice-bar">
            <span className="wrap-anywhere">{notice}</span>
            <button className="btn-ghost btn-sm" onClick={() => setNotice(null)}>
              Dismiss
            </button>
          </div>
        )}
        {account?.degraded && account.degraded_reason && (
          <div className="degraded-bar wrap-anywhere">
            <strong>Demo Exchange Balance Notice:</strong> {account.degraded_reason}
          </div>
        )}

        {/* 3. Account & Risk KPI Strip */}
        <section className="kpi-strip tabular">
          <div className="kpi-card">
            <div className="kpi-label">
              <span>Available USDT &amp; Margin Balance</span>
              <span className="pill info">DEMO FUTURES</span>
            </div>
            <div className="kpi-main">
              {account ? fmtUsd(account.available_usdt) : "—"}
            </div>
            <div className="kpi-sub-row">
              <span>Margin Bal: <strong>{account ? fmtUsd(account.margin_balance_usdt) : "—"}</strong></span>
              <span>Wallet: <strong>{account ? fmtUsd(account.wallet_balance_usdt) : "—"}</strong></span>
            </div>
            <div className="kpi-sub-row">
              <span>Spot Free: <strong>{account ? fmtUsd(account.spot_available_usdt) : "—"}</strong></span>
              <span>Total Equity: <strong>{account ? fmtUsd(account.total_equity_usdt) : "—"}</strong></span>
            </div>
          </div>

          <div className="kpi-card">
            <div className="kpi-label">
              <span>Bot Profit After Fees ({profitRange.toUpperCase()})</span>
              <div style={{ display: "inline-flex", gap: 3 }}>
                {(["1d", "7d", "30d", "90d", "all"] as const).map((r) => (
                  <button
                    key={r}
                    type="button"
                    className={`seg-btn ${profitRange === r ? "active" : ""}`}
                    style={{ padding: "1px 5px", fontSize: 10 }}
                    onClick={() => setProfitRange(r)}
                  >
                    {r === "all" ? "All" : r}
                  </button>
                ))}
              </div>
            </div>
            <div className={`kpi-main ${filteredNetProfit >= 0 ? "pos" : "neg"}`}>
              {fmtUsd(filteredNetProfit, true)}
            </div>
            <div className="kpi-sub-row">
              <span>
                Unrealized:{" "}
                <strong className={displayUnrealized >= 0 ? "pos" : "neg"}>
                  {fmtUsd(displayUnrealized, true)} ({displayUnrealizedPct >= 0 ? "+" : ""}
                  {displayUnrealizedPct.toFixed(2)}%)
                </strong>
              </span>
              <span>Closed: <strong>{filteredClosedCount}</strong></span>
            </div>
            <div className="kpi-sub-row">
              <span>Fees: {fmtUsd(filteredFees)}</span>
              <span>Funding: {fmtUsd(filteredFunding)}</span>
            </div>
          </div>

          <div className="kpi-card">
            <div className="kpi-label">
              <span>Margin Used &amp; Performance</span>
              <span className="pill idle">ISOLATED</span>
            </div>
            <div className="kpi-main">
              {account ? fmtUsd(account.margin_used_usdt) : "—"}
            </div>
            <div className="kpi-sub-row">
              <span>Free Margin: <strong>{account ? fmtUsd(account.free_margin_usdt) : "—"}</strong></span>
              <span>
                Win Rate: <strong>{((account?.win_rate ?? data?.summary.win_rate ?? 0) * 100).toFixed(1)}%</strong>
              </span>
            </div>
            <div className="kpi-sub-row">
              <span>Closed Trades: <strong>{account?.closed_trades_count ?? data?.summary.closed_trades ?? 0}</strong></span>
              <span>
                Max DD: <strong>{((account?.max_drawdown_pct ?? data?.summary.max_drawdown_pct ?? 0) * 100).toFixed(2)}%</strong>
              </span>
            </div>
          </div>

          <div className="kpi-card">
            <div className="kpi-label">
              <span>Hard Risk Engine Gauges</span>
              <span className="pill ok">LOCKED</span>
            </div>
            <div className="gauge-list">
              <div className="gauge-item">
                <div className="gauge-head">
                  <span>Open Trades</span>
                  <strong>
                    {openCount} / {maxOpen}
                  </strong>
                </div>
                <div className="gauge-track">
                  <div
                    className={`gauge-fill ${openCount >= maxOpen ? "danger" : openCount >= 4 ? "warn" : ""}`}
                    style={{ width: `${Math.min(100, (openCount / maxOpen) * 100)}%` }}
                  />
                </div>
              </div>

              <div className="gauge-item">
                <div className="gauge-head">
                  <span>Total Open Risk</span>
                  <strong>
                    {openRiskPct.toFixed(2)}% / {maxOpenRiskPct.toFixed(0)}%
                  </strong>
                </div>
                <div className="gauge-track">
                  <div
                    className={`gauge-fill ${openRiskPct >= 2.5 ? "danger" : openRiskPct >= 1.8 ? "warn" : ""}`}
                    style={{ width: `${Math.min(100, (openRiskPct / maxOpenRiskPct) * 100)}%` }}
                  />
                </div>
              </div>

              <div className="gauge-item">
                <div className="gauge-head">
                  <span>UTC Daily Loss Used</span>
                  <strong>
                    {dailyLossPct.toFixed(2)}% / {maxDailyLossPct.toFixed(0)}%
                  </strong>
                </div>
                <div className="gauge-track">
                  <div
                    className={`gauge-fill ${dailyLossPct >= 2.2 ? "danger" : dailyLossPct >= 1.5 ? "warn" : ""}`}
                    style={{ width: `${Math.min(100, (dailyLossPct / maxDailyLossPct) * 100)}%` }}
                  />
                </div>
              </div>
            </div>
          </div>
        </section>

        {/* 4. Interactive TradingView Lightweight-Charts v5 Live Candlestick Chart */}
        <LiveChart
          symbol={chartSymbol}
          marketType={chartMarketType}
          onSelectSymbol={(sym, mt) => {
            setChartSymbol(sym);
            setChartMarketType(mt);
          }}
          activePositions={livePositions}
          marketSymbols={marketSymbols}
          topPickSymbols={topPickSymbols}
        />

        {/* 4b. "Why No Trades?" Live Diagnostics Banner */}
        {whyNoTrades && (
          <section className="panel" style={{ padding: "12px 16px" }}>
            <div className="panel-header" style={{ marginBottom: 8 }}>
              <div>
                <h2 className="panel-title">
                  {livePositions.length === 0
                    ? "Why No Trades? — Live Bot Diagnostics"
                    : "Bot Entry Gate & Skip Diagnostics"}
                </h2>
                <span className="muted">
                  Bot: <strong>{whyNoTrades.primary_bot_symbol || "ALL_MARKET_AI"}</strong>{" "}
                  ({whyNoTrades.primary_bot_running ? "RUNNING" : "STOPPED"} ·{" "}
                  <code>{whyNoTrades.primary_bot_mode}</code>) · Safety:{" "}
                  <strong>{whyNoTrades.safety_decision}</strong>
                  {whyNoTrades.paused_symbols.length > 0 && (
                    <> · Coin-Paused: <strong>{whyNoTrades.paused_symbols.join(", ")}</strong></>
                  )}
                </span>
              </div>
              <div style={{ display: "flex", gap: 6, flexWrap: "wrap" }}>
                <span className={`pill ${whyNoTrades.primary_bot_running ? "ok" : "idle"}`}>
                  {whyNoTrades.primary_bot_running ? "RUNNING" : "STOPPED"}
                </span>
                <span className="pill info">{whyNoTrades.primary_bot_mode}</span>
                <span
                  className={`pill ${
                    whyNoTrades.safety_decision === "TRADE"
                      ? "ok"
                      : whyNoTrades.safety_decision === "PAUSE"
                      ? "danger"
                      : "warn"
                  }`}
                >
                  {whyNoTrades.safety_decision}
                </span>
              </div>
            </div>

            {whyNoTrades.top_reasons.length > 0 && (
              <ul style={{ margin: "0 0 8px 18px", padding: 0, fontSize: 12, color: "var(--muted)" }}>
                {whyNoTrades.top_reasons.map((r, i) => (
                  <li key={i} className="wrap-anywhere" style={{ marginBottom: 2 }}>
                    {r}
                  </li>
                ))}
              </ul>
            )}

            {Object.keys(whyNoTrades.skip_counts ?? {}).length > 0 && (
              <div style={{ display: "flex", gap: 6, flexWrap: "wrap", alignItems: "center", marginBottom: 8 }}>
                <span className="muted" style={{ fontSize: 11.5 }}>
                  Latest scan ({whyNoTrades.last_scan_signals_total} coins) skips:
                </span>
                {Object.entries(whyNoTrades.skip_counts ?? {})
                  .sort((a, b) => b[1] - a[1])
                  .map(([k, cnt]) => (
                    <span key={k} className="pill idle">
                      {k}: {cnt}
                    </span>
                  ))}
              </div>
            )}

            {(whyNoTrades.per_bot ?? []).length > 0 && (
              <div className="table-scroll" style={{ marginTop: 6 }}>
                <table className="tabular" style={{ fontSize: 11.5 }}>
                  <thead>
                    <tr>
                      <th>Bot</th>
                      <th>Status / Mode</th>
                      <th>Candles</th>
                      <th>Why No Trades / Status</th>
                    </tr>
                  </thead>
                  <tbody>
                    {(whyNoTrades.per_bot ?? []).map((pb) => (
                      <tr key={`${pb.symbol}:${pb.market_type}`}>
                        <td>
                          <strong>{pb.symbol}</strong>{" "}
                          <span className="muted">({pb.market_type})</span>
                        </td>
                        <td>
                          <span className={`pill ${pb.kill_switch_triggered ? "danger" : pb.running ? "ok" : "idle"}`}>
                            {pb.kill_switch_triggered ? "KILL SWITCH" : pb.running ? "RUNNING" : "STOPPED"}
                          </span>{" "}
                          <span className="pill info">{pb.execution_mode}</span>
                        </td>
                        <td>{pb.candle_count}</td>
                        <td className="reason-cell">{(pb.reasons ?? []).join(" · ")}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}

            {(data?.scheduler_jobs ?? []).length > 0 && (
              <div style={{ display: "flex", gap: 10, flexWrap: "wrap", marginTop: 8, fontSize: 11.5 }} className="muted tabular">
                {(data?.scheduler_jobs ?? []).slice(0, 2).map((j) => (
                  <span key={j.id}>
                    <strong>{j.id === "auto_run_30m_cycle" ? "30m Auto-Run" : "Daily Retrain"}:</strong>{" "}
                    Last {j.last_run_at ? new Date(j.last_run_at).toLocaleTimeString() : "Pending"} ·{" "}
                    Next {j.next_run_at ? new Date(j.next_run_at).toLocaleTimeString() : "—"}
                    {j.last_error ? <span className="neg"> · Err: {j.last_error}</span> : null}
                  </span>
                ))}
              </div>
            )}
          </section>
        )}

        {/* 5. Prominent Live Active Trades Panel */}
        <section className="panel">
          <div className="panel-header">
            <div>
              <h2 className="panel-title">
                Live Active Positions ({livePositions.length} / {maxOpen})
              </h2>
              <span className="muted">
                Reconciled from PostgreSQL + live Binance Demo Futures. Click any row to focus chart. Polls every 4s.
              </span>
            </div>
            <div className="tabular" style={{ display: "flex", alignItems: "center", gap: 10 }}>
              <span className="muted">
                Unrealized:{" "}
                <strong className={livePosUnrealized >= 0 ? "pos" : "neg"}>
                  {fmtUsd(livePosUnrealized, true)}
                </strong>
              </span>
              <button
                type="button"
                className="btn-ghost btn-sm"
                disabled={busy}
                onClick={() => void handleReconcilePositions()}
                title="Sync PostgreSQL open trades with live Binance Demo exchange positions"
              >
                Reconcile Now
              </button>
            </div>
          </div>

          {account && account.open_positions_count !== livePositions.length && (
            <div className="inline-warn" style={{ marginBottom: 10, display: "flex", justifyContent: "space-between", alignItems: "center", gap: 10 }}>
              <span>
                Position count mismatch: KPI summary reports <strong>{account.open_positions_count}</strong> open
                position(s) while Active Positions table shows <strong>{livePositions.length}</strong>. Click{" "}
                <strong>Reconcile Now</strong> to resync.
              </span>
              <button
                type="button"
                className="btn-ghost btn-sm"
                disabled={busy}
                onClick={() => void handleReconcilePositions()}
              >
                Reconcile Now
              </button>
            </div>
          )}

          {livePositions.some((p) => p.source === "exchange_only") && (
            <div className="inline-warn" style={{ marginBottom: 10 }}>
              Live Binance Demo position(s) detected without a matching open DB trade row (marked{" "}
              <strong>EXCHANGE ONLY</strong>). You can sync them via <strong>Reconcile Now</strong> or close them
              directly with <strong>Close Position</strong>.
            </div>
          )}

          <div className="table-scroll">
            <table className="tabular">
              <thead>
                <tr>
                  <th>Symbol</th>
                  <th>Side</th>
                  <th>Auto Leverage</th>
                  <th>Size</th>
                  <th>Entry</th>
                  <th>Live Mark</th>
                  <th>Unrealized PnL</th>
                  <th>Margin Used</th>
                  <th>SL / TP / Est Liq</th>
                  <th>Dist to SL</th>
                  <th>Action</th>
                </tr>
              </thead>
              <tbody>
                {livePositions.map((pos) => (
                  <tr
                    key={`${pos.symbol}:${pos.market_type}:${pos.id}`}
                    className="clickable-row"
                    onClick={() => {
                      setChartSymbol(pos.symbol);
                      setChartMarketType(pos.market_type);
                    }}
                  >
                    <td>
                      <div style={{ display: "flex", alignItems: "center", gap: 6, flexWrap: "wrap" }}>
                        <strong>{pos.symbol}</strong>
                        {pos.source === "exchange_only" ? (
                          <span className="pill warn" title="Active on Binance Demo without matching open DB trade row">
                            EXCHANGE ONLY
                          </span>
                        ) : pos.source === "db+exchange" ? (
                          <span className="pill ok" title="Matched between PostgreSQL and live Binance Demo">
                            SYNCED
                          </span>
                        ) : pos.source === "db_only" ? (
                          <span className="pill idle" title="Recorded in PostgreSQL only">
                            DB ONLY
                          </span>
                        ) : null}
                      </div>
                      <span className="lev-sub">{pos.market_type}</span>
                    </td>
                    <td>
                      <span className={`pill ${pos.side === "long" ? "ok" : "danger"}`}>
                        {pos.side}
                      </span>
                    </td>
                    <td>
                      <strong>
                        {pos.selected_leverage}x
                        {pos.coin_exchange_max_leverage ? ` / ${pos.coin_exchange_max_leverage}x max` : ""}
                      </strong>
                      {pos.leverage_reason && (
                        <span className="lev-sub" title={pos.leverage_reason}>
                          {pos.leverage_reason}
                        </span>
                      )}
                    </td>
                    <td>{pos.qty.toFixed(4)}</td>
                    <td>${fmtPrice(pos.entry_price)}</td>
                    <td>
                      <strong>${fmtPrice(pos.mark_price)}</strong>
                    </td>
                    <td className={pos.unrealized_pnl_usdt >= 0 ? "pos" : "neg"}>
                      <strong>{fmtUsd(pos.unrealized_pnl_usdt, true)}</strong>
                      <span className="lev-sub">
                        ROI {pos.unrealized_pnl_pct >= 0 ? "+" : ""}
                        {(pos.unrealized_pnl_pct * 100).toFixed(2)}%
                      </span>
                    </td>
                    <td>{fmtUsd(pos.margin_used_usdt)}</td>
                    <td>
                      <div>
                        SL {pos.stop_loss > 0 ? `$${fmtPrice(pos.stop_loss)}` : "—"}{" "}
                        {pos.exchange_orders_checked && (
                          <span
                            className={`pill ${pos.sl_verified_on_exchange ? "ok" : "danger"}`}
                            style={{ fontSize: 9, padding: "1px 5px" }}
                            title={
                              pos.sl_verified_on_exchange
                                ? `Exchange SL verified (${pos.stop_order_id || "active"})`
                                : "No active SL order found on Binance Demo!"
                            }
                          >
                            {pos.sl_verified_on_exchange ? "SL OK" : "NO EXCH SL"}
                          </span>
                        )}
                      </div>
                      <div className="lev-sub" style={{ marginTop: 2 }}>
                        TP {pos.take_profit ? `$${fmtPrice(pos.take_profit)}` : "—"}{" "}
                        {pos.exchange_orders_checked && (
                          <span
                            className={`pill ${pos.tp_verified_on_exchange ? "ok" : "warn"}`}
                            style={{ fontSize: 9, padding: "1px 5px" }}
                            title={
                              pos.tp_verified_on_exchange
                                ? `Exchange TP verified (${pos.tp_order_id || "active"})`
                                : pos.take_profit
                                ? "TP price is in DB only — no matching TP order found on exchange"
                                : "No take-profit order found on exchange"
                            }
                          >
                            {pos.tp_verified_on_exchange
                              ? "TP EXCH"
                              : pos.take_profit
                              ? "TP NOT ON EXCH"
                              : "NO TP"}
                          </span>
                        )}
                      </div>
                      <div className="lev-sub">
                        Liq {pos.liquidation_price ? `$${fmtPrice(pos.liquidation_price)}` : "—"}
                      </div>
                    </td>
                    <td>{(pos.distance_to_sl_pct * 100).toFixed(2)}%</td>
                    <td onClick={(e) => e.stopPropagation()}>
                      <button
                        className="btn-danger btn-sm"
                        disabled={busy}
                        onClick={() => void handleManualClose(pos)}
                      >
                        Close Position
                      </button>
                    </td>
                  </tr>
                ))}
                {livePositions.length === 0 && (
                  <tr>
                    <td colSpan={11} className="muted" style={{ textAlign: "center", padding: 18 }}>
                      No active open positions. Bots start STOPPED in Signal-Only mode — no trades is normal and valid.
                    </td>
                  </tr>
                )}
              </tbody>
            </table>
          </div>
        </section>

        {/* 6. Organized 5-Tab Bottom Workspace */}
        <section className="panel">
          <div className="tabs-bar">
            <button
              className={`tab-btn ${activeTab === "bots" ? "active" : ""}`}
              onClick={() => setActiveTab("bots")}
            >
              1. Bot Controls &amp; Kill Switches ({sortedBots.length})
            </button>
            <button
              className={`tab-btn ${activeTab === "scanner" ? "active" : ""}`}
              onClick={() => setActiveTab("scanner")}
            >
              2. All-Coin AI Scanner &amp; Safety Log ({marketSymbols.length || (data?.scanner_signals ?? []).length})
            </button>
            <button
              className={`tab-btn ${activeTab === "models" ? "active" : ""}`}
              onClick={() => setActiveTab("models")}
            >
              3. Models &amp; Walk-Forward OOS ({(data?.models ?? []).length})
            </button>
            <button
              className={`tab-btn ${activeTab === "performance" ? "active" : ""}`}
              onClick={() => setActiveTab("performance")}
            >
              4. AI Model &amp; Bot Performance
            </button>
            <button
              className={`tab-btn ${activeTab === "history" ? "active" : ""}`}
              onClick={() => setActiveTab("history")}
            >
              5. Closed Trade History ({closedTrades.length})
            </button>
            <button
              className={`tab-btn ${activeTab === "system" ? "active" : ""}`}
              onClick={() => setActiveTab("system")}
            >
              6. Stored Candles &amp; 24/7 Worker ({(data?.candle_counts ?? []).length})
            </button>
          </div>

          <ErrorBoundary fallbackTitle="Workspace Tab Error" resetKey={activeTab}>

          {/* TAB 1: BOT CONTROLS */}
          {activeTab === "bots" && (
            <div className="bot-grid">
              {sortedBots.map((bot) => {
                const isPrimary = bot.symbol === "ALL_MARKET_AI";
                const isSpot = bot.market_type === "spot";
                const levSelectValue =
                  !isSpot && bot.leverage_mode === "auto" ? "auto" : String(bot.leverage);

                return (
                  <div
                    key={`${bot.symbol}-${bot.market_type}`}
                    className={`bot-card ${isPrimary ? "primary-bot" : ""}`}
                  >
                    <div className="bot-card-top">
                      <div>
                        <strong style={{ fontSize: 14 }}>
                          {bot.symbol === "ALL_MARKET_AI"
                            ? "ALL_MARKET_AI (Primary)"
                            : bot.symbol}
                        </strong>
                        <div className="muted">
                          {bot.market_type} · {bot.margin_mode} · {bot.position_mode}
                        </div>
                      </div>
                      <span
                        className={`pill ${
                          bot.kill_switch_triggered ? "danger" : bot.running ? "ok" : "idle"
                        }`}
                      >
                        {bot.kill_switch_triggered
                          ? "KILL SWITCH"
                          : bot.running
                          ? "RUNNING"
                          : "STOPPED"}
                      </span>
                    </div>

                    <div className="bot-meta tabular">
                      <div>
                        Execution:{" "}
                        <span
                          className={`pill ${bot.execution_mode === "auto_demo" ? "warn" : "info"}`}
                        >
                          {bot.execution_mode}
                        </span>
                      </div>
                      <div>
                        Leverage:{" "}
                        <strong>
                          {isSpot
                            ? "1x (Spot Cash)"
                            : bot.leverage_mode === "auto"
                            ? `Auto (AI Dynamic 1x–${maxLev}x)`
                            : `Manual Cap ${bot.leverage}x (Max ${maxLev}x)`}
                        </strong>
                      </div>
                      <div className="wrap-anywhere">
                        Active Model:{" "}
                        {bot.active_model_valid && bot.active_model_tag ? (
                          <>
                            <strong>{bot.active_model_tag}</strong>{" "}
                            {bot.active_model_timeframe && (
                              <span className="pill info">{bot.active_model_timeframe}</span>
                            )}{" "}
                            <span className={`pill ${bot.active_model_approved ? "ok" : "warn"}`}>
                              {bot.active_model_approved ? "APPROVED" : "UNAPPROVED"}
                            </span>
                          </>
                        ) : (
                          <>
                            <span
                              className="pill warn"
                              title={(bot.active_model_invalid_reasons ?? ["No valid model"]).join(" | ")}
                            >
                              {bot.active_model_display || "No valid model"}
                            </span>{" "}
                            <span className="muted" style={{ fontSize: 11 }}>
                              (signal-only · expects {bot.expected_timeframe || "1h"})
                            </span>
                          </>
                        )}
                      </div>
                      {bot.kill_switch_reason && (
                        <div className="neg wrap-anywhere">Kill reason: {bot.kill_switch_reason}</div>
                      )}
                    </div>

                    <div className="bot-controls-row">
                      <button
                        className="btn-emerald btn-sm"
                        disabled={busy || bot.running || bot.kill_switch_triggered}
                        onClick={() => void runAction(() => startBot(bot.symbol, bot.market_type))}
                      >
                        Start
                      </button>
                      <button
                        className="btn-ghost btn-sm"
                        disabled={busy || !bot.running}
                        onClick={() => void runAction(() => stopBot(bot.symbol, bot.market_type))}
                      >
                        Stop
                      </button>

                      <select
                        value={bot.execution_mode}
                        disabled={busy}
                        onChange={(e) =>
                          void runAction(() =>
                            setBotExecutionMode(
                              bot.symbol,
                              bot.market_type,
                              e.target.value as "signal_only" | "experimental_demo_auto" | "auto_demo"
                            )
                          )
                        }
                      >
                        <option value="signal_only">Signal-Only</option>
                        <option value="experimental_demo_auto">Experimental Demo Auto (DEMO)</option>
                        <option value="auto_demo" disabled={!bot.active_model_approved}>
                          Auto-Demo {bot.active_model_approved ? "" : "(Needs Approved Model)"}
                        </option>
                      </select>

                      {!isSpot && (
                        <select
                          value={levSelectValue}
                          disabled={busy}
                          onChange={(e) => {
                            const val = e.target.value;
                            if (val === "auto") {
                              void runAction(() =>
                                setBotLeverage(bot.symbol, bot.market_type, bot.leverage, "auto")
                              );
                            } else {
                              void runAction(() =>
                                setBotLeverage(bot.symbol, bot.market_type, Number(val), "manual")
                              );
                            }
                          }}
                        >
                          <option value="auto">Auto (AI Dynamic 1x–{maxLev}x)</option>
                          {[1, 2, 3, 4, 5, 10, 15, 20].filter((n) => n <= maxLev).map((n) => (
                            <option key={n} value={String(n)}>
                              Manual Cap {n}x
                            </option>
                          ))}
                        </select>
                      )}

                      {!bot.kill_switch_triggered ? (
                        <button
                          className="btn-danger btn-sm"
                          disabled={busy}
                          onClick={() => {
                            if (
                              window.confirm(
                                `Trigger Kill Switch on ${bot.symbol} (${bot.market_type})?\n\nThis stops the bot immediately and blocks new orders until manually reset.`
                              )
                            ) {
                              void runAction(
                                () => triggerKillSwitch(bot.symbol, bot.market_type, "manual_dashboard_kill"),
                                `Kill switch triggered on ${bot.symbol}/${bot.market_type}.`
                              );
                            }
                          }}
                        >
                          Kill Switch
                        </button>
                      ) : (
                        <button
                          className="btn-warn btn-sm"
                          disabled={busy}
                          onClick={() => {
                            if (
                              window.confirm(
                                `Confirm MANUAL RESET of Kill Switch for ${bot.symbol} (${bot.market_type})?\n\n` +
                                  `Previous reason: ${bot.kill_switch_reason || "kill switch triggered"}\n` +
                                  `The bot will stay STOPPED after reset until you explicitly click Start.`
                              )
                            ) {
                              void runAction(
                                () => resetKillSwitch(bot.symbol, bot.market_type),
                                `Kill switch reset for ${bot.symbol}/${bot.market_type} (bot remains STOPPED).`
                              );
                            }
                          }}
                        >
                          Reset Kill Switch
                        </button>
                      )}
                    </div>
                  </div>
                );
              })}
            </div>
          )}

          {/* TAB 2: ALL-COIN AI SCANNER & SAFETY LOG */}
          {activeTab === "scanner" && (
            <div style={{ display: "flex", flexDirection: "column", gap: 16 }}>
              <div className="panel-header" style={{ marginBottom: 0 }}>
                <div style={{ display: "flex", gap: 8, alignItems: "center", flexWrap: "wrap" }}>
                  <input
                    placeholder="Filter coin or reason..."
                    value={scannerSearch}
                    onChange={(e) => setScannerSearch(e.target.value)}
                    style={{ width: 220 }}
                  />
                  <label style={{ display: "inline-flex", alignItems: "center", gap: 5, fontSize: 12 }}>
                    <input
                      type="checkbox"
                      checked={scannerOnlyShortlist}
                      onChange={(e) => setScannerOnlyShortlist(e.target.checked)}
                    />
                    Shortlisted Top-40 only
                  </label>
                </div>
                <button
                  className="btn-primary btn-sm"
                  disabled={busy}
                  onClick={async () => {
                    setBusy(true);
                    try {
                      const res = await fetchMarketSymbols(true);
                      setMarketSymbols(res.symbols);
                    } finally {
                      setBusy(false);
                    }
                  }}
                >
                  Refresh Universe
                </button>
              </div>

              <div className="table-scroll">
                <table className="tabular">
                  <thead>
                    <tr>
                      <th>Coin</th>
                      <th>Mark Price</th>
                      <th>24h Chg</th>
                      <th>24h Vol</th>
                      <th>Spread / Fund</th>
                      <th>AI Signal</th>
                      <th>Net Edge / Conf</th>
                      <th>Auto Leverage</th>
                      <th>Margin Req</th>
                      <th>Why Picked / Skipped</th>
                    </tr>
                  </thead>
                  <tbody>
                    {filteredMarketSymbols.slice(0, 80).map((c) => (
                      <tr
                        key={c.symbol}
                        className="clickable-row"
                        onClick={() => {
                          setChartSymbol(c.symbol);
                          setChartMarketType("usdtm_futures");
                        }}
                      >
                        <td>
                          <strong>{c.symbol}</strong>
                          <span className="lev-sub">
                            {c.shortlisted ? "Top-40 AI" : c.eligible ? "Eligible" : c.exclusion_reason || "Excluded"}
                          </span>
                        </td>
                        <td>${fmtPrice(c.mark_price)}</td>
                        <td className={c.price_change_pct_24h >= 0 ? "pos" : "neg"}>
                          {c.price_change_pct_24h >= 0 ? "+" : ""}
                          {c.price_change_pct_24h.toFixed(2)}%
                        </td>
                        <td>{fmtCompactVol(c.quote_volume_24h)}</td>
                        <td>
                          {c.spread_bps.toFixed(1)} bps
                          <span className="lev-sub">{(c.funding_rate_8h * 100).toFixed(4)}%</span>
                        </td>
                        <td>
                          <span
                            className={`pill ${
                              c.signal === "long"
                                ? "ok"
                                : c.signal === "short"
                                ? "danger"
                                : "idle"
                            }`}
                          >
                            {c.signal}
                          </span>
                          <span className="lev-sub">{c.action_taken}</span>
                        </td>
                        <td>
                          {c.ai_score !== null ? `${(c.ai_score * 100).toFixed(2)}%` : "—"}
                          <span className="lev-sub">
                            {c.confidence !== null ? `Conf ${(c.confidence * 100).toFixed(0)}%` : ""}
                          </span>
                        </td>
                        <td>
                          <strong>
                            {c.selected_leverage ? `${c.selected_leverage}x` : "—"}
                            {c.coin_exchange_max_leverage ? ` / ${c.coin_exchange_max_leverage}x max` : ""}
                          </strong>
                          {c.leverage_reason && (
                            <span className="lev-sub" title={c.leverage_reason}>
                              {c.leverage_reason}
                            </span>
                          )}
                        </td>
                        <td>{c.margin_required_usdt ? fmtUsd(c.margin_required_usdt) : "—"}</td>
                        <td className="reason-cell">{c.reason || "—"}</td>
                      </tr>
                    ))}
                    {filteredMarketSymbols.length === 0 && (
                      <tr>
                        <td colSpan={10} className="muted" style={{ textAlign: "center", padding: 16 }}>
                          No scanned coins loaded yet. Click <strong>Run AI Scan Now</strong> above.
                        </td>
                      </tr>
                    )}
                  </tbody>
                </table>
              </div>

              <div>
                <h3 className="panel-title" style={{ marginBottom: 8 }}>
                  Recent Scanner Signals &amp; Market Safety Decisions
                </h3>
                <div className="table-scroll">
                  <table className="tabular">
                    <thead>
                      <tr>
                        <th>Time</th>
                        <th>Symbol</th>
                        <th>Side</th>
                        <th>Net Edge</th>
                        <th>Auto Leverage</th>
                        <th>Action</th>
                        <th>Reason</th>
                      </tr>
                    </thead>
                    <tbody>
                      {(data?.scanner_signals ?? []).slice(0, 20).map((s) => (
                        <tr
                          key={s.id}
                          className="clickable-row"
                          onClick={() => {
                            setChartSymbol(s.symbol);
                            setChartMarketType(s.market_type);
                          }}
                        >
                          <td>{s.created_at ? new Date(s.created_at).toLocaleTimeString() : "—"}</td>
                          <td><strong>{s.symbol}</strong></td>
                          <td>
                            <span className={`pill ${s.side === "long" ? "ok" : s.side === "short" ? "danger" : "idle"}`}>
                              {s.side}
                            </span>
                          </td>
                          <td className={s.expected_net_return > 0 ? "pos" : "neg"}>
                            {(s.expected_net_return * 100).toFixed(2)}%
                          </td>
                          <td>
                            {s.action_taken === "paused_by_safety_filter" || s.selected_leverage === 0
                              ? "0x (PAUSED)"
                              : s.selected_leverage
                              ? `${s.selected_leverage}x${s.coin_exchange_max_leverage ? ` / ${s.coin_exchange_max_leverage}x max` : ""}`
                              : "—"}
                          </td>
                          <td><span className="pill info">{s.action_taken}</span></td>
                          <td className="reason-cell">{s.reason || "—"}</td>
                        </tr>
                      ))}
                      {(data?.safety_decisions ?? []).slice(0, 8).map((sd) => (
                        <tr key={`sd-${sd.id}`}>
                          <td>{sd.evaluated_at ? new Date(sd.evaluated_at).toLocaleTimeString() : "—"}</td>
                          <td><strong>SAFETY:{sd.symbol}</strong></td>
                          <td>
                            <span className={`pill ${sd.decision === "TRADE" ? "ok" : sd.decision === "PAUSE" ? "danger" : "warn"}`}>
                              {sd.decision}
                            </span>
                          </td>
                          <td>{(sd.size_multiplier * 100).toFixed(0)}% size</td>
                          <td>
                            {sd.decision === "PAUSE"
                              ? "0x (BLOCKED)"
                              : sd.decision === "REDUCE"
                              ? "Forced 1x"
                              : "Dynamic"}
                          </td>
                          <td>{sd.macro_event || "safety_filter"}</td>
                          <td className="reason-cell">{sd.reasons.join("; ")}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </div>
            </div>
          )}

          {/* TAB 3: MODELS & WALK-FORWARD OOS */}
          {activeTab === "models" && (
            <div className="table-scroll">
              <table className="tabular">
                <thead>
                  <tr>
                    <th>Version</th>
                    <th>Target</th>
                    <th>Status</th>
                    <th>Auto Gate</th>
                    <th>OOS Net Return</th>
                    <th>Sharpe / PF</th>
                    <th>Max DD</th>
                    <th>Honest Assessment</th>
                    <th>Rollback</th>
                  </tr>
                </thead>
                <tbody>
                  {(data?.models ?? []).map((m) => {
                    const ret = Number(m.metrics.total_return_pct ?? 0);
                    const sharpe = Number(m.metrics.sharpe ?? m.metrics.annualized_sharpe ?? 0);
                    const pf = Number(m.metrics.profit_factor ?? 0);
                    const dd = Number(m.metrics.max_drawdown_pct ?? 0);
                    const assess =
                      String(m.baseline_comparison.honest_assessment || m.decision_reason || "—");
                    const audit = m.integrity_audit;
                    return (
                      <tr key={m.id}>
                        <td>
                          <strong>{m.version_tag}</strong>
                          {audit?.suspicious && (
                            <div style={{ marginTop: 3 }}>
                              <span
                                className="pill warn"
                                title={audit.flags.join(" | ")}
                              >
                                AUDIT WARNING
                              </span>
                            </div>
                          )}
                        </td>
                        <td>
                          {m.symbol}
                          <span className="lev-sub">{m.market_type} · {m.timeframe}</span>
                        </td>
                        <td>
                          <span
                            className={`pill ${
                              m.status === "active"
                                ? "ok"
                                : m.status === "invalid"
                                ? "danger"
                                : "idle"
                            }`}
                            title={(m.invalid_reasons ?? []).join(" | ")}
                          >
                            {m.status}
                          </span>
                        </td>
                        <td>
                          <span className={`pill ${m.approved_for_auto ? "ok" : "warn"}`}>
                            {m.approved_for_auto ? "APPROVED" : "BLOCKED"}
                          </span>
                        </td>
                        <td className={ret >= 0 ? "pos" : "neg"}>{(ret * 100).toFixed(2)}%</td>
                        <td>{sharpe.toFixed(2)} / {pf.toFixed(2)}</td>
                        <td>{(dd * 100).toFixed(2)}%</td>
                        <td className="reason-cell">{assess}</td>
                        <td>
                          {m.status === "active" && (
                            <button
                              className="btn-ghost btn-sm"
                              disabled={busy}
                              onClick={() =>
                                void runAction(() => rollbackModel(m.symbol, m.market_type))
                              }
                            >
                              Rollback
                            </button>
                          )}
                        </td>
                      </tr>
                    );
                  })}
                  {(data?.models ?? []).length === 0 && (
                    <tr>
                      <td colSpan={9} className="muted" style={{ textAlign: "center", padding: 16 }}>
                        No models trained yet. Click <strong>Backfill Data</strong> then <strong>Train AI Model</strong>.
                      </td>
                    </tr>
                  )}
                </tbody>
              </table>
            </div>
          )}

          {/* TAB 4: CLOSED TRADE HISTORY */}
          {activeTab === "history" && (
            <div className="table-scroll">
              <table className="tabular">
                <thead>
                  <tr>
                    <th>ID</th>
                    <th>Symbol</th>
                    <th>Side</th>
                    <th>Leverage</th>
                    <th>Entry → Exit</th>
                    <th>SL / TP</th>
                    <th>Fees / Funding</th>
                    <th>Net PnL</th>
                    <th>Reason</th>
                    <th>Closed At</th>
                  </tr>
                </thead>
                <tbody>
                  {closedTrades.map((t) => (
                    <tr key={t.id}>
                      <td>#{t.id}</td>
                      <td>
                        <strong>{t.symbol}</strong>
                        <span className="lev-sub">{t.market_type}</span>
                      </td>
                      <td>
                        <span className={`pill ${t.side === "long" ? "ok" : "danger"}`}>{t.side}</span>
                      </td>
                      <td>
                        {t.selected_leverage || t.leverage}x
                        {t.coin_exchange_max_leverage ? `/${t.coin_exchange_max_leverage}x` : ""}
                      </td>
                      <td>
                        ${fmtPrice(t.entry_price)} → ${fmtPrice(t.exit_price)}
                      </td>
                      <td>
                        ${fmtPrice(t.stop_loss)} / {t.take_profit ? `$${fmtPrice(t.take_profit)}` : "—"}
                      </td>
                      <td>
                        {fmtUsd(t.fee)} / {fmtUsd(t.funding_paid)}
                      </td>
                      <td className={(t.pnl ?? 0) >= 0 ? "pos" : "neg"}>
                        <strong>{fmtUsd(t.pnl ?? 0, true)}</strong>
                      </td>
                      <td className="reason-cell">{t.reason || "—"}</td>
                      <td>{t.closed_at ? new Date(t.closed_at).toLocaleString() : "—"}</td>
                    </tr>
                  ))}
                  {closedTrades.length === 0 && (
                    <tr>
                      <td colSpan={10} className="muted" style={{ textAlign: "center", padding: 16 }}>
                        No closed demo trades recorded yet.
                      </td>
                    </tr>
                  )}
                </tbody>
              </table>
            </div>
          )}

          {/* TAB 4: AI MODEL & BOT PERFORMANCE ANALYTICS */}
          {activeTab === "performance" && <PerformanceTab bots={sortedBots} />}

          {/* TAB 6: STORED CANDLES & 24/7 WORKER STATUS */}
          {activeTab === "system" && (() => {
            const heartbeats = data?.heartbeats ?? data?.runtime_heartbeats ?? [];
            const schedJobs = data?.scheduler_jobs ?? [];
            return (
            <div style={{ display: "flex", flexDirection: "column", gap: 14 }}>
              <div>
                <h3 className="panel-title" style={{ marginBottom: 8 }}>
                  24/7 Automated Schedule (Last Run, Next Run &amp; Errors)
                </h3>
                <div className="table-scroll">
                  <table className="tabular">
                    <thead>
                      <tr>
                        <th>Job</th>
                        <th>Schedule</th>
                        <th>Status</th>
                        <th>Cycles</th>
                        <th>Last Run</th>
                        <th>Next Run</th>
                        <th>Last Error</th>
                      </tr>
                    </thead>
                    <tbody>
                      {schedJobs.map((j) => (
                        <tr key={j.id}>
                          <td><strong>{j.label}</strong></td>
                          <td className="muted">{j.schedule}</td>
                          <td>
                            <span
                              className={`pill ${
                                j.last_error || j.status === "degraded"
                                  ? "danger"
                                  : j.status === "running" || j.status === "scheduled"
                                  ? "ok"
                                  : "idle"
                              }`}
                            >
                              {j.status}
                            </span>
                          </td>
                          <td>{j.cycle_count}</td>
                          <td>{j.last_run_at ? new Date(j.last_run_at).toLocaleString() : "Pending"}</td>
                          <td>{j.next_run_at ? new Date(j.next_run_at).toLocaleString() : "—"}</td>
                          <td className={j.last_error ? "neg reason-cell" : "muted"}>
                            {j.last_error || "None"}
                          </td>
                        </tr>
                      ))}
                      {schedJobs.length === 0 && (
                        <tr>
                          <td colSpan={7} className="muted" style={{ textAlign: "center", padding: 14 }}>
                            Scheduler metadata unavailable.
                          </td>
                        </tr>
                      )}
                    </tbody>
                  </table>
                </div>
              </div>

              <div className="info-grid">
                <div className="info-box">
                  <h4>24/7 Runtime Workers &amp; Reconciliation</h4>
                  {heartbeats.map((hb) => (
                    <div key={hb.worker_name} style={{ marginBottom: 8 }}>
                      <div style={{ display: "flex", justifyContent: "space-between", gap: 8 }}>
                        <strong>{hb.worker_name}</strong>
                        <span className={`pill ${hb.status === "running" || hb.status === "reconciled" ? "ok" : "warn"}`}>
                          {hb.status}
                        </span>
                      </div>
                      <div className="muted tabular">
                        Cycles: {hb.cycle_count} · Last:{" "}
                        {hb.last_heartbeat_at ? new Date(hb.last_heartbeat_at).toLocaleString() : "—"} ·
                        Reconciled:{" "}
                        {hb.last_reconciled_at ? new Date(hb.last_reconciled_at).toLocaleString() : "—"}
                      </div>
                      {hb.last_error && <div className="neg wrap-anywhere">{hb.last_error}</div>}
                    </div>
                  ))}
                  {heartbeats.length === 0 && (
                    <div className="muted">No worker heartbeat recorded yet.</div>
                  )}
                </div>

                <div className="info-box">
                  <h4>Resend Email Alerts &amp; Schedule Info</h4>
                  <div className="muted" style={{ display: "flex", flexDirection: "column", gap: 5 }}>
                    <div>
                      Email Alerts:{" "}
                      <span className={`pill ${data?.alert_email_configured ? "ok" : "warn"}`}>
                        {data?.alert_email_configured ? "CONFIGURED" : "NOT SET"}
                      </span>
                    </div>
                    <div className="wrap-anywhere">
                      Recipient: <strong>{data?.alert_email_to || "Not configured"}</strong>
                    </div>
                    <div className="tabular">
                      Last Hourly Scan:{" "}
                      <strong>
                        {data?.last_hourly_scan_at
                          ? new Date(data.last_hourly_scan_at).toLocaleString()
                          : "Pending (:01 UTC)"}
                      </strong>
                    </div>
                    <div>30m Auto-Run: :01 &amp; :31 UTC · Daily Retrain: 00:15 UTC</div>
                    <div>Daily Summary Email: 20:00 Asia/Colombo (always sent, even with 0 trades)</div>
                  </div>
                </div>
              </div>

              <div>
                <div className="panel-header" style={{ marginBottom: 8 }}>
                  <h3 className="panel-title">Stored Closed UTC Candles ({filteredCandles.length})</h3>
                  <input
                    placeholder="Search symbol or market..."
                    value={candleSearch}
                    onChange={(e) => setCandleSearch(e.target.value)}
                    style={{ width: 220 }}
                  />
                </div>
                <div className="table-scroll">
                  <table className="tabular">
                    <thead>
                      <tr>
                        <th>Symbol</th>
                        <th>Market</th>
                        <th>Timeframe</th>
                        <th>Closed Bars</th>
                        <th>Latest Close (UTC)</th>
                      </tr>
                    </thead>
                    <tbody>
                      {filteredCandles.map((c) => (
                        <tr
                          key={`${c.symbol}-${c.market_type}-${c.timeframe}`}
                          className="clickable-row"
                          onClick={() => {
                            setChartSymbol(c.symbol);
                            setChartMarketType(c.market_type);
                          }}
                        >
                          <td><strong>{c.symbol}</strong></td>
                          <td>{c.market_type}</td>
                          <td>{c.timeframe}</td>
                          <td>{c.count.toLocaleString()}</td>
                          <td>
                            {c.latest_close_time
                              ? `${new Date(c.latest_close_time).toISOString().replace("T", " ").slice(0, 19)} UTC`
                              : "—"}
                          </td>
                        </tr>
                      ))}
                      {filteredCandles.length === 0 && (
                        <tr>
                          <td colSpan={5} className="muted" style={{ textAlign: "center", padding: 14 }}>
                            No candles matching filter.
                          </td>
                        </tr>
                      )}
                    </tbody>
                  </table>
                </div>
              </div>

              <div>
                <h3 className="panel-title" style={{ marginBottom: 8 }}>Recent Audit Logs</h3>
                <div className="table-scroll">
                  <table className="tabular">
                    <thead>
                      <tr>
                        <th>Time</th>
                        <th>Level</th>
                        <th>Module</th>
                        <th>Message</th>
                      </tr>
                    </thead>
                    <tbody>
                      {(data?.logs ?? []).slice(0, 15).map((l) => (
                        <tr key={l.id}>
                          <td>{l.created_at ? new Date(l.created_at).toLocaleTimeString() : "—"}</td>
                          <td>
                            <span
                              className={`pill ${
                                l.level === "CRITICAL" || l.level === "ERROR"
                                  ? "danger"
                                  : l.level === "WARNING"
                                  ? "warn"
                                  : "idle"
                              }`}
                            >
                              {l.level}
                            </span>
                          </td>
                          <td>{l.module}</td>
                          <td className="reason-cell">{l.message}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </div>
            </div>
            );
          })()}
          </ErrorBoundary>
        </section>
          </>
        )}
      </main>
    </div>
  );
}

export default App;
