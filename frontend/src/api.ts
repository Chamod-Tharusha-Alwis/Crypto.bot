export interface BotItem {
  symbol: string;
  market_type: string;
  leverage: number;
  leverage_mode: "auto" | "manual";
  margin_mode: string;
  position_mode: string;
  execution_mode: "signal_only" | "experimental_demo_auto" | "auto_demo";
  running: boolean;
  kill_switch_triggered: boolean;
  kill_switch_reason: string | null;
  active_model_id: number | null;
  active_model_tag: string | null;
  active_model_display?: string;
  active_model_valid?: boolean;
  active_model_invalid_reasons?: string[];
  active_model_timeframe?: string | null;
  expected_timeframe?: string;
  active_model_approved: boolean;
  candle_count?: number;
  day_start_equity: number | null;
  updated_at: string | null;
}

export interface TradeItem {
  id: number;
  symbol: string;
  market_type: string;
  broker: string;
  leverage: number;
  selected_leverage: number | null;
  coin_exchange_max_leverage: number | null;
  leverage_reason: string | null;
  margin_mode: string;
  side: string;
  qty: number;
  entry_price: number;
  exit_price: number | null;
  stop_loss: number;
  take_profit: number | null;
  liquidation_price: number | null;
  stop_order_id: string | null;
  tp_order_id?: string | null;
  accounting_status?: "pending" | "reconciled" | "estimated";
  realized_pnl_source?: string | null;
  unproven?: boolean;
  fee: number;
  slippage: number;
  funding_paid: number;
  liquidated: boolean;
  pnl: number | null;
  pnl_pct: number | null;
  status: string;
  reason: string | null;
  model_version_id: number | null;
  strategy_name?: string | null;
  strategy_version?: string | null;
  timeframe?: string | null;
  confidence?: number | null;
  entry_reason?: string | null;
  opened_at: string | null;
  closed_at: string | null;
}

export interface ScannerSignalItem {
  id: number;
  scan_batch_id: string;
  symbol: string;
  market_type: string;
  side: string;
  expected_gross_return: number;
  expected_net_return: number;
  estimated_cost: number;
  spread_bps: number;
  funding_rate_8h: number;
  entry_price: number;
  stop_loss: number | null;
  take_profit: number | null;
  max_hold_bars: number;
  correlation_max: number;
  selected_leverage: number | null;
  coin_exchange_max_leverage: number | null;
  leverage_reason: string | null;
  confidence: number | null;
  mtf_alignment: number | null;
  margin_required_usdt: number | null;
  action_taken: string;
  reason: string | null;
  created_at: string | null;
}

export interface ModelItem {
  id: number;
  symbol: string;
  market_type: string;
  timeframe: string;
  version_tag: string;
  status: string;
  approved_for_auto: boolean;
  valid_for_active?: boolean;
  invalid_reasons?: string[];
  decision_reason: string | null;
  metrics: Record<string, unknown>;
  baseline_comparison: Record<string, unknown>;
  integrity_audit?: {
    suspicious: boolean;
    flags: string[];
    oos_days: number;
    sharpe: number;
    total_return_pct: number;
    oos_trades: number;
  };
  promoted_at: string | null;
  created_at: string | null;
}

export interface SafetyDecisionItem {
  id: number;
  symbol: string;
  decision: "TRADE" | "REDUCE" | "PAUSE";
  size_multiplier: number;
  reasons: string[];
  active_stop_losses_preserved: boolean;
  macro_event: string | null;
  severe_headlines: Array<{
    source: string;
    severity: string;
    scope?: string;
    affected_symbols?: string;
    title: string;
    published_utc: string;
  }>;
  volatility_metrics: Record<string, number> | null;
  data_freshness: Record<string, unknown> | null;
  paused_symbols?: string[];
  paused_symbol_reasons?: Record<string, string[]>;
  evaluated_at: string | null;
}

export interface SchedulerJobItem {
  id: string;
  label: string;
  schedule: string;
  scheduler_active: boolean;
  status: string;
  cycle_count: number;
  last_run_at: string | null;
  next_run_at: string | null;
  last_decision: string | null;
  last_error: string | null;
}

export interface PerBotWhyNoTradesItem {
  symbol: string;
  market_type: string;
  running: boolean;
  execution_mode: string;
  kill_switch_triggered: boolean;
  active_model_tag: string | null;
  active_model_display?: string;
  active_model_valid?: boolean;
  active_model_invalid_reasons?: string[];
  active_model_approved: boolean;
  candle_count: number;
  open_positions_count: number;
  reasons: string[];
}

export interface HeartbeatItem {
  worker_name: string;
  status: string;
  last_heartbeat_at: string | null;
  last_reconciled_at: string | null;
  last_decision: string | null;
  cycle_count: number;
  last_error: string | null;
}

export interface EquityPoint {
  symbol: string;
  market_type: string;
  timestamp: string;
  equity: number;
  balance: number;
  daily_pnl: number;
  drawdown_pct: number;
}

export interface CandleCountItem {
  symbol: string;
  market_type: string;
  timeframe: string;
  count: number;
  latest_close_time: string | null;
}

export interface DashboardOverview {
  mode: string;
  real_money_enabled: boolean;
  real_account_gate?: {
    enabled: boolean;
    is_live_ready: boolean;
    gates_passed: number;
    gates_total: number;
    kill_switch_triggered: boolean;
    status_label: string;
  };
  why_no_trades?: {
    open_trades_count: number;
    primary_bot_symbol: string | null;
    primary_bot_running: boolean;
    primary_bot_mode: string;
    primary_bot_kill_switch: boolean;
    active_model_approved: boolean;
    safety_decision: string;
    safety_reasons: string[];
    paused_symbols: string[];
    last_scan_batch_id: string | null;
    last_scan_at: string | null;
    last_scan_signals_total: number;
    skip_counts: Record<string, number>;
    top_reasons: string[];
    per_bot?: PerBotWhyNoTradesItem[];
  };
  futures_max_leverage: number;
  alert_email_configured: boolean;
  alert_email_to: string | null;
  summary: {
    realized_pnl: number;
    open_trades: number;
    closed_trades: number;
    win_rate: number;
    max_drawdown_pct: number;
    total_fees: number;
    total_funding_paid: number;
  };
  bots: BotItem[];
  trades: TradeItem[];
  scanner_signals: ScannerSignalItem[];
  equity_curve: EquityPoint[];
  models: ModelItem[];
  data_quality: Array<{
    id: number;
    symbol: string;
    market_type: string;
    timeframe: string;
    rows_inserted: number;
    duplicates_found: number;
    gaps_found: number;
    checked_at: string | null;
  }>;
  logs: Array<{
    id: number;
    level: string;
    module: string;
    message: string;
    created_at: string | null;
  }>;
  alerts: Array<{
    id: number;
    severity: string;
    category: string;
    message: string;
    delivered: boolean;
    delivery_error: string | null;
    created_at: string | null;
  }>;
  latest_safety_decision: SafetyDecisionItem | null;
  safety_decisions?: SafetyDecisionItem[];
  heartbeats?: HeartbeatItem[];
  runtime_heartbeats?: HeartbeatItem[];
  scheduler_jobs?: SchedulerJobItem[];
  last_hourly_scan_at: string | null;
  candle_counts?: CandleCountItem[];
}

export interface AccountSummary {
  available_usdt: number;
  wallet_balance_usdt: number;
  margin_balance_usdt: number;
  margin_used_usdt: number;
  free_margin_usdt: number;
  total_unrealized_pnl_usdt: number;
  total_unrealized_pnl_pct: number;
  spot_available_usdt: number;
  spot_total_usdt: number;
  total_equity_usdt: number;
  today_realized_pnl_usdt: number;
  open_positions_count: number;
  max_open_trades: number;
  total_open_risk_pct: number;
  actual_open_risk_usdt?: number;
  actual_open_risk_pct_wallet?: number;
  actual_open_risk_pct_budget?: number;
  simulated_capital_usdt?: number;
  open_risk_explanation?: string;
  max_total_open_risk_pct: number;
  daily_loss_used_pct: number;
  max_daily_loss_pct: number;
  win_rate: number;
  closed_trades_count: number;
  max_drawdown_pct: number;
  degraded: boolean;
  degraded_reason: string | null;
  fetched_at_utc: string;
}

export interface LivePosition {
  id: number;
  symbol: string;
  market_type: string;
  side: "long" | "short";
  qty: number;
  entry_price: number;
  mark_price: number;
  leverage: number;
  selected_leverage: number;
  leverage_source?: string;
  coin_exchange_max_leverage: number | null;
  leverage_reason: string | null;
  margin_mode: string;
  margin_used_usdt: number;
  notional_usdt: number;
  unrealized_pnl_usdt: number;
  unrealized_pnl_pct: number;
  stop_loss: number;
  take_profit: number | null;
  profit_at_tp_usdt?: number | null;
  profit_at_tp_pct?: number | null;
  loss_at_sl_usdt?: number | null;
  loss_at_sl_pct?: number | null;
  estimated_roundtrip_fee_usdt?: number;
  liquidation_price: number | null;
  distance_to_sl_pct: number;
  stop_order_id: string | null;
  tp_order_id?: string | null;
  tp_verified_on_exchange?: boolean;
  sl_verified_on_exchange?: boolean;
  sl_order_count?: number;
  tp_order_count?: number;
  exactly_one_sl_and_tp?: boolean;
  extra_orders_count?: number;
  exchange_orders_checked?: boolean;
  strategy_name?: string | null;
  strategy_version?: string | null;
  timeframe?: string | null;
  score_source?: "ml_model" | "rule_score";
  model_confidence?: number | null;
  entry_reason?: string | null;
  historical_win_rate?: number | null;
  historical_sample_size?: number;
  historical_win_rate_display?: string;
  opened_at: string | null;
  source?: "db+exchange" | "exchange_only" | "db_only";
}

export interface LiveCandleBar {
  time: number;
  open: number;
  high: number;
  low: number;
  close: number;
  volume: number;
  is_closed: boolean;
}

export interface LiveCandlesResponse {
  symbol: string;
  market_type: string;
  timeframe: string;
  candles: LiveCandleBar[];
  count?: number;
  has_more?: boolean;
  oldest_time?: number | null;
  newest_time?: number | null;
  last_price: number;
  source: "demo_fapi" | "demo_spot" | "db_fallback";
  stale: boolean;
  price_scale_mismatch?: boolean;
  server_time_ms?: number;
  server_time_utc: string;
  candle_close_time_utc: string | null;
  seconds_to_close: number | null;
}

export interface LiveTickerResponse {
  symbol: string;
  market_type: string;
  mark_price: number;
  last_price: number;
  index_price: number | null;
  bid: number;
  ask: number;
  price_change_pct_24h: number;
  server_time_ms: number;
  source: "demo_fapi" | "demo_spot" | "db_fallback";
  stale: boolean;
}

export type PerformanceRangePreset = "1d" | "3d" | "7d" | "14d" | "30d" | "45d" | "60d" | "90d" | "custom";

export interface ModelPerfVersionRow {
  id: number;
  symbol: string;
  market_type: string;
  timeframe: string;
  version_tag: string;
  status: string;
  approved_for_auto: boolean;
  decision_reason: string | null;
  created_at: string | null;
  promoted_at: string | null;
  oos_return_pct: number;
  oos_sharpe: number;
  oos_profit_factor: number;
  oos_max_drawdown_pct: number;
  oos_trades: number;
  buy_and_hold_return_pct: number | null;
  ma_crossover_return_pct: number | null;
  alpha_vs_bh_pct: number | null;
  alpha_vs_ma_pct: number | null;
  live_trade_count: number;
  live_closed_count: number;
  live_win_rate: number;
  live_net_pnl_usdt: number;
}

export interface ModelPerformanceResponse {
  account_env: "demo" | "real";
  range: string;
  from_utc: string;
  to_utc: string;
  no_data: boolean;
  summary: {
    total_models: number;
    active_models: number;
    approved_models: number;
    promoted_count: number;
    rejected_count: number;
    rolled_back_count: number;
    avg_oos_return_pct: number;
    avg_oos_sharpe: number;
    best_model_tag: string | null;
    best_oos_return_pct: number;
    live_trades_linked: number;
    live_net_pnl_usdt: number;
    live_win_rate: number;
  };
  models: ModelPerfVersionRow[];
  oos_vs_baseline: Array<{
    version_tag: string;
    symbol: string;
    status: string;
    approved_for_auto: boolean;
    created_at: string | null;
    model_return_pct: number;
    buy_and_hold_pct: number;
    ma_crossover_pct: number;
    sharpe: number;
  }>;
  timeline: Array<{
    timestamp: string;
    event: string;
    version_tag: string | null;
    symbol: string | null;
    approved_for_auto: boolean | null;
    detail: string;
  }>;
}

export interface BotPerformanceResponse {
  account_env: "demo" | "real";
  range: string;
  from_utc: string;
  to_utc: string;
  bot_id: string | null;
  mode: "all" | "approved" | "experimental";
  no_data: boolean;
  summary: {
    realized_pnl_net_usdt: number;
    gross_pnl_usdt: number;
    unrealized_pnl_usdt: number;
    total_pnl_usdt: number;
    total_fees_usdt: number;
    total_slippage_usdt: number;
    total_funding_usdt: number;
    trade_count: number;
    closed_trade_count: number;
    open_trade_count: number;
    wins: number;
    losses: number;
    win_rate: number;
    profit_factor: number;
    avg_win_usdt: number;
    avg_loss_usdt: number;
    max_drawdown_pct: number;
  };
  leverage_stats: {
    avg_leverage: number;
    min_leverage: number;
    max_leverage: number;
    distribution: Record<string, number>;
  };
  equity_series: Array<{
    timestamp: string;
    equity: number;
    drawdown_pct: number;
    cumulative_pnl_usdt: number;
  }>;
  per_bot: Array<{
    bot_id: string;
    symbol: string;
    market_type: string;
    execution_mode: string;
    running: boolean;
    kill_switch_triggered: boolean;
    trade_count: number;
    closed_trades: number;
    open_trades: number;
    win_rate: number;
    realized_pnl_net_usdt: number;
    unrealized_pnl_usdt: number;
    total_fees_usdt: number;
    total_funding_usdt: number;
    avg_leverage: number;
    max_leverage: number;
    max_drawdown_pct: number;
  }>;
  markers: Array<{
    timestamp: string;
    type: "PAUSE" | "KILL_SWITCH";
    label: string;
    detail: string;
  }>;
}

export interface MarketSymbolItem {
  symbol: string;
  status: string;
  quote_volume_24h: number;
  price_change_pct_24h: number;
  last_price: number;
  mark_price: number;
  spread_bps: number;
  funding_rate_8h: number;
  eligible: boolean;
  shortlisted: boolean;
  exclusion_reason: string | null;
  activity_score: number;
  ai_score: number | null;
  confidence: number | null;
  signal: string;
  action_taken: string;
  selected_leverage: number | null;
  coin_exchange_max_leverage: number | null;
  leverage_reason: string | null;
  margin_required_usdt: number | null;
  reason: string | null;
  mtf_alignment: number | null;
}

const TOKEN_KEY = "trading_bot_jwt";
const API_BASE = String(
  ((import.meta as unknown as { env?: Record<string, string> }).env?.VITE_API_BASE_URL ?? "")
).replace(/\/+$/, "");

export function getAuthToken(): string | null {
  return localStorage.getItem(TOKEN_KEY);
}

export function setAuthToken(token: string | null): void {
  if (token) {
    localStorage.setItem(TOKEN_KEY, token);
  } else {
    localStorage.removeItem(TOKEN_KEY);
  }
}

export function formatFriendlyError(err: unknown): string {
  const raw = err instanceof Error ? err.message : String(err || "Unexpected error");
  if (raw === "AUTH_REQUIRED") return "Session expired. Please sign in again.";
  if (/502|503|504|bad gateway|service unavailable/i.test(raw)) {
    return "Exchange or backend is temporarily busy. Please click Retry in a moment.";
  }
  if (/failed to fetch|networkerror|load failed/i.test(raw)) {
    return "Network connection interrupted. Check your connection and click Retry.";
  }
  return raw;
}

async function apiRequest<T>(path: string, options: RequestInit = {}): Promise<T> {
  const token = getAuthToken();
  const headers: Record<string, string> = {
    "Content-Type": "application/json",
    ...(options.headers as Record<string, string> | undefined),
  };
  if (token) {
    headers["Authorization"] = `Bearer ${token}`;
  }
  const res = await fetch(`${API_BASE}${path}`, { ...options, headers });
  if (res.status === 401 && path !== "/api/auth/login") {
    setAuthToken(null);
    throw new Error("AUTH_REQUIRED");
  }
  if (!res.ok) {
    const body = await res.json().catch(() => ({ detail: res.statusText }));
    const detail = typeof body?.detail === "string" ? body.detail : `HTTP ${res.status}`;
    if (res.status >= 502 && res.status <= 504 && detail === res.statusText) {
      throw new Error(`HTTP ${res.status}: Exchange or server is temporarily busy. Please retry.`);
    }
    throw new Error(detail || `HTTP ${res.status}`);
  }
  return (await res.json()) as T;
}

export async function login(username: string, password: string, totpCode?: string): Promise<string> {
  const payload: Record<string, string> = { username, password };
  if (totpCode && totpCode.trim()) {
    payload.totp_code = totpCode.trim();
  }
  const data = await apiRequest<{ access_token: string }>("/api/auth/login", {
    method: "POST",
    body: JSON.stringify(payload),
  });
  setAuthToken(data.access_token);
  return data.access_token;
}

export async function logoutSession(): Promise<void> {
  if (!getAuthToken()) return;
  try {
    await apiRequest("/api/auth/logout", { method: "POST" });
  } finally {
    setAuthToken(null);
  }
}

export function fetchOverview(marketType?: string): Promise<DashboardOverview> {
  const q = marketType && marketType !== "all" ? `?market_type=${encodeURIComponent(marketType)}` : "";
  return apiRequest<DashboardOverview>(`/api/dashboard/overview${q}`);
}

export function fetchAccountSummary(): Promise<AccountSummary> {
  return apiRequest<AccountSummary>("/api/account/summary");
}

export function fetchLivePositions(): Promise<{
  count: number;
  exchange_only_count?: number;
  total_unrealized_pnl_usdt: number;
  total_margin_used_usdt: number;
  positions: LivePosition[];
}> {
  return apiRequest("/api/positions/live");
}

export function reconcilePositionsNow(): Promise<{
  closed_in_db: string[];
  imported_from_exchange: string[];
  leverage_synced?: string[];
  cancelled_orphan_orders?: string[];
  stops_verified: string[];
  stops_reattached: string[];
  fail_closed_positions: string[];
  warnings: string[];
  open_positions_count: number;
  positions: LivePosition[];
}> {
  return apiRequest("/api/positions/reconcile", { method: "POST" });
}

export function openTestDemoTrade(): Promise<{
  trade_id: number;
  symbol: string;
  market_type: string;
  side: string;
  leverage: number;
  qty: number;
  entry_price: number;
  stop_loss: number;
  take_profit: number | null;
  liquidation_price: number | null;
  stop_order_id: string | null;
  risk_dollars: number;
  exchange_order_submitted: boolean;
  status: string;
}> {
  return apiRequest("/api/positions/test-demo-trade", { method: "POST" });
}

export function closeLivePosition(
  symbol: string,
  marketType: string,
  reason = "manual_dashboard_emergency_close"
): Promise<{ trade_id: number; symbol: string; status: string; pnl: number; exit_price: number }> {
  return apiRequest(`/api/positions/${encodeURIComponent(symbol)}/${encodeURIComponent(marketType)}/close`, {
    method: "POST",
    body: JSON.stringify({ reason }),
  });
}

export function fetchLiveCandles(
  symbol: string,
  marketType = "usdtm_futures",
  timeframe: "15m" | "30m" | "1h" | "4h" = "30m",
  limit = 1000,
  signal?: AbortSignal,
  endTimeMs?: number
): Promise<LiveCandlesResponse> {
  const params = new URLSearchParams({
    symbol,
    market_type: marketType,
    timeframe,
    limit: String(limit),
  });
  if (endTimeMs !== undefined && Number.isFinite(endTimeMs) && endTimeMs > 0) {
    params.set("endTime", String(Math.floor(endTimeMs)));
  }
  return apiRequest<LiveCandlesResponse>(`/api/market/candles/live?${params.toString()}`, {
    signal,
  });
}

export function fetchMarketSymbols(refresh = false): Promise<{
  count: number;
  eligible_count: number;
  shortlisted_count: number;
  symbols: MarketSymbolItem[];
}> {
  return apiRequest(`/api/market/symbols?refresh=${refresh ? "true" : "false"}`);
}

export function runAiScanNow(
  collectCandles = true,
  shortlistN = 40
): Promise<{
  scan_batch_id: string;
  total_perpetuals_screened: number;
  shortlisted_count: number;
  candles_inserted: number;
  signals_count: number;
  executed_trade_ids: number[];
  safety_decision: { decision: string; reasons: string[] };
}> {
  return apiRequest("/api/scanner/run-now", {
    method: "POST",
    body: JSON.stringify({ collect_candles: collectCandles, shortlist_n: shortlistN, candle_limit: 60 }),
  });
}

export function sendTestAlert(): Promise<{
  id: number;
  delivered: boolean;
  delivery_error: string | null;
  email_configured: boolean;
  recipient: string | null;
}> {
  return apiRequest("/api/alerts/test", { method: "POST" });
}

export function runSafetyFilterScan(
  symbol = "BTCUSDT",
  marketType = "usdtm_futures"
): Promise<{
  id: number;
  decision: "TRADE" | "REDUCE" | "PAUSE";
  size_multiplier: number;
  reasons: string[];
  active_stop_losses_preserved: boolean;
}> {
  return apiRequest(
    `/api/safety-filter/evaluate?symbol=${encodeURIComponent(symbol)}&market_type=${encodeURIComponent(marketType)}`,
    { method: "POST" }
  );
}

export function backfillHistoricalData(
  limit = 800,
  includeTop30 = true,
  topN = 30,
  timeframe = "30m"
): Promise<{
  collection: {
    btcusdt_futures_inserted: number;
    btcusdt_spot_inserted: number;
    funding_inserted: number;
    top30_symbols_collected: number;
    top30_candles_inserted: number;
  };
  safety_decision: { decision: string; reasons: string[] };
}> {
  return apiRequest("/api/data/backfill", {
    method: "POST",
    body: JSON.stringify({ limit, include_top30: includeTop30, top_n: topN, timeframe }),
  });
}

export function trainAndValidateModelNow(
  symbol = "ALL_MARKET_AI",
  marketType = "usdtm_futures",
  timeframe?: string
): Promise<{
  version_tag: string;
  status: string;
  approved_for_auto: boolean;
  decision_reason: string | null;
}> {
  const tf = timeframe ?? (symbol === "ALL_MARKET_AI" ? "30m" : "1h");
  return apiRequest("/api/models/train-now", {
    method: "POST",
    body: JSON.stringify({ symbol, market_type: marketType, timeframe: tf }),
  });
}

export function startBot(symbol: string, marketType: string): Promise<unknown> {
  return apiRequest(`/api/bots/${symbol}/${marketType}/start`, { method: "POST" });
}

export function stopBot(symbol: string, marketType: string): Promise<unknown> {
  return apiRequest(`/api/bots/${symbol}/${marketType}/stop`, { method: "POST" });
}

export function setBotLeverage(
  symbol: string,
  marketType: string,
  leverage: number,
  leverageMode?: "auto" | "manual"
): Promise<unknown> {
  return apiRequest(`/api/bots/${symbol}/${marketType}/leverage`, {
    method: "POST",
    body: JSON.stringify(leverageMode ? { leverage, leverage_mode: leverageMode } : { leverage }),
  });
}

export function setBotExecutionMode(
  symbol: string,
  marketType: string,
  executionMode: "signal_only" | "experimental_demo_auto" | "auto_demo",
  confirmExperimental = false
): Promise<unknown> {
  return apiRequest(`/api/bots/${symbol}/${marketType}/execution-mode`, {
    method: "POST",
    body: JSON.stringify({
      execution_mode: executionMode,
      confirm_experimental: confirmExperimental,
    }),
  });
}

export function triggerKillSwitch(symbol: string, marketType: string, reason: string): Promise<unknown> {
  return apiRequest(`/api/bots/${symbol}/${marketType}/kill-switch`, {
    method: "POST",
    body: JSON.stringify({ reason }),
  });
}

export function resetKillSwitch(symbol: string, marketType: string): Promise<unknown> {
  return apiRequest(`/api/bots/${symbol}/${marketType}/kill-switch/reset`, { method: "POST" });
}

export interface AggressiveWorstCaseSummary {
  wallet_usdt: number;
  margin_per_trade_pct: number;
  margin_per_trade_usdt: number;
  max_open_trades: number;
  max_total_margin_usdt: number;
  max_loss_per_trade_pct: number;
  worst_case_loss_per_trade_usdt: number;
  max_daily_loss_pct: number;
  worst_case_daily_loss_usdt: number;
  worst_case_all_5_sl_hit_usdt: number;
  worst_case_all_5_sl_hit_pct: number;
  warning_text: string;
}

export interface TradingSettingsData {
  preset_name: "conservative" | "balanced" | "aggressive" | "custom";
  sizing_profile?: "standard" | "aggressive_demo";
  aggressive_demo_enabled?: boolean;
  aggressive_confirmed_at?: string | null;
  aggressive_worst_case?: AggressiveWorstCaseSummary;
  simulated_capital_usdt?: number;
  min_leverage: number;
  max_leverage: number;
  risk_per_trade_pct: number;
  daily_loss_limit_pct: number;
  max_total_open_risk_pct: number;
  max_open_trades: number;
  allowed_direction: "both" | "long_only" | "short_only";
  coin_whitelist: string[];
  coin_blacklist: string[];
  min_ai_confidence: number;
  min_expected_net_return_pct: number;
  sl_atr_multiplier: number;
  tp_rr_ratio: number;
  max_hold_bars: number;
  early_exit_mode?: "off" | "alert_only" | "auto";
  updated_by?: string;
  updated_at?: string | null;
  applies_to_new_trades_only?: boolean;
  warnings?: string[];
}

export interface TradingPresetItem extends TradingSettingsData {
  label: string;
  description: string;
}

export interface TradingSettingsHistoryItem {
  id: number;
  changed_by: string;
  preset_name: string;
  diff_summary: string;
  note: string | null;
  changed_at: string | null;
}

export interface TradingSettingsPreviewResult {
  symbol: string;
  side: "long" | "short";
  entry_price: number;
  atr_pct: number;
  account_equity: number;
  safety_filter_decision: string;
  would_skip: boolean;
  skip_reason: string | null;
  selected_leverage: number;
  safe_leverage: number;
  min_leverage: number;
  max_leverage: number;
  coin_exchange_max_leverage: number;
  leverage_reason: string;
  position_qty: number;
  notional_usdt: number;
  isolated_margin_required_usdt: number;
  max_loss_usdt: number;
  max_loss_pct: number;
  stop_loss_price: number;
  take_profit_price: number;
  liquidation_price: number;
  sl_to_liq_buffer_pct: number;
  max_hold_bars: number;
  min_leverage_exceeds_safety_cap?: boolean;
  warnings?: string[];
}

export function fetchTradingSettings(): Promise<{
  settings: TradingSettingsData;
  presets: TradingPresetItem[];
  hard_limits: Record<string, unknown>;
  history: TradingSettingsHistoryItem[];
}> {
  return apiRequest("/api/settings/trading");
}

export function updateTradingSettings(
  payload: TradingSettingsData & { note?: string; confirm_aggressive?: boolean }
): Promise<{ settings: TradingSettingsData; history_entry: TradingSettingsHistoryItem }> {
  return apiRequest("/api/settings/trading", {
    method: "PUT",
    body: JSON.stringify(payload),
  });
}

export function auditExchangeOrders(cancelConfirmedOrphans = true): Promise<{
  checked: boolean;
  positions_audited?: number;
  all_positions_have_exact_sl_tp?: boolean;
  confirmed_orphans_count?: number;
  cancelled_orphan_ids?: string[];
  unconfirmed_extra_orders_count?: number;
  reason?: string;
}> {
  return apiRequest(`/api/positions/audit-orders?cancel_confirmed_orphans=${String(cancelConfirmedOrphans)}`, {
    method: "POST",
  });
}

export function previewTradingSettings(
  params: {
    settings: TradingSettingsData;
    symbol: string;
    side: "long" | "short";
    entry_price: number;
    atr_pct: number;
    account_equity: number;
    safety_filter_decision: "TRADE" | "REDUCE" | "PAUSE";
  },
  signal?: AbortSignal
): Promise<TradingSettingsPreviewResult> {
  return apiRequest("/api/settings/trading/preview", {
    method: "POST",
    body: JSON.stringify(params),
    signal,
  });
}

export interface RealAccountStatus {
  enabled: boolean;
  is_live_ready: boolean;
  can_enable_on_confirm: boolean;
  operator_confirmed: boolean;
  confirmed_by: string | null;
  confirmed_at: string | null;
  kill_switch_triggered: boolean;
  kill_switch_reason: string | null;
  hard_limits: {
    capital_cap_usdt: number;
    max_leverage: number;
    max_risk_per_trade_pct: number;
    max_daily_loss_pct: number;
    max_open_trades: number;
    margin_mode: string;
    stop_loss_required: boolean;
  };
  gates: Record<string, { passed: boolean; reason: string }>;
  required_confirm_phrase: string;
}

export interface ProfitReportResponse {
  account_env: string;
  range: string;
  from_utc: string;
  to_utc: string;
  summary: {
    net_profit_usdt: number;
    gross_profit_usdt: number;
    unrealized_pnl_usdt: number;
    total_fees_usdt: number;
    total_funding_usdt: number;
    closed_trades: number;
    pending_trades?: number;
    open_trades: number;
    wins: number;
    losses: number;
    win_rate: number;
    avg_win_usdt: number;
    avg_loss_usdt: number;
    profit_factor: number;
    max_drawdown_pct: number;
  };
  by_strategy?: Array<{
    strategy_name: string;
    unproven: boolean;
    trades: number;
    wins: number;
    losses: number;
    win_rate: number;
    net_pnl_usdt: number;
    fees_usdt: number;
    funding_usdt: number;
    profit_factor: number;
  }>;
  breakdown: {
    take_profit_hits: { count: number; total_gained_usdt: number };
    stop_loss_hits: { count: number; total_lost_usdt: number };
    early_exits: { count: number; net_pnl_usdt: number };
    manual_closes: { count: number; net_pnl_usdt: number };
    other_closes: { count: number; net_pnl_usdt: number };
  };
  equity_curve: Array<{
    timestamp: string;
    equity: number;
    cumulative_pnl_usdt: number;
    drawdown_pct: number;
  }>;
  trades: Array<{
    id: number;
    symbol: string;
    market_type: string;
    side: string;
    leverage: number;
    qty: number;
    entry_price: number;
    exit_price: number | null;
    fee: number;
    funding_paid: number;
    pnl: number | null;
    accounting_status?: "pending" | "reconciled" | "estimated";
    unproven?: boolean;
    exit_bucket: string;
    reason: string | null;
    strategy_name: string | null;
    opened_at: string | null;
    closed_at: string | null;
  }>;
}

export interface PreflightCheckItem {
  id: string;
  name: string;
  status: "OK" | "Warning" | "Failed";
  critical: boolean;
  detail: string;
  fix: string;
  checked_at_utc: string;
}

export interface PreflightReportResponse {
  overall_status: "OK" | "Warning" | "Failed";
  new_entries_blocked: boolean;
  open_positions_still_managed: boolean;
  ok_count: number;
  warning_count: number;
  failed_count: number;
  critical_failures: string[];
  checked_at_utc: string;
  checks: PreflightCheckItem[];
}

export function fetchProfitReport(params: {
  range?: string;
  bot?: string;
  strategy?: string;
  coin?: string;
  direction?: string;
}): Promise<ProfitReportResponse> {
  const sp = new URLSearchParams();
  if (params.range) sp.set("range", params.range);
  if (params.bot) sp.set("bot", params.bot);
  if (params.strategy) sp.set("strategy", params.strategy);
  if (params.coin) sp.set("coin", params.coin);
  if (params.direction && params.direction !== "all") sp.set("direction", params.direction);
  return apiRequest<ProfitReportResponse>(`/api/reports/profit?${sp.toString()}`);
}

export function fetchPreflightReport(runAlert = false): Promise<PreflightReportResponse> {
  return apiRequest<PreflightReportResponse>(
    runAlert ? "/api/health/preflight/run" : "/api/health/preflight",
    runAlert ? { method: "POST" } : {}
  );
}

export function fetchRealAccountStatus(): Promise<RealAccountStatus> {
  return apiRequest("/api/real-account/status");
}

export function enableRealAccount(confirmPhrase: string): Promise<RealAccountStatus> {
  return apiRequest("/api/real-account/enable", {
    method: "POST",
    body: JSON.stringify({ confirm_phrase: confirmPhrase }),
  });
}

export function disableRealAccount(): Promise<RealAccountStatus> {
  return apiRequest("/api/real-account/disable", { method: "POST" });
}

export function triggerRealKillSwitch(reason = "manual_real_kill_switch"): Promise<unknown> {
  return apiRequest("/api/real-account/kill-switch", {
    method: "POST",
    body: JSON.stringify({ reason }),
  });
}

export function resetRealKillSwitch(): Promise<unknown> {
  return apiRequest("/api/real-account/kill-switch/reset", { method: "POST" });
}

export function rollbackModel(symbol: string, marketType: string): Promise<unknown> {
  return apiRequest(`/api/models/${symbol}/${marketType}/rollback`, {
    method: "POST",
    body: JSON.stringify({}),
  });
}

export function trainAllBotsNow(): Promise<{
  count: number;
  results: Array<{
    bot: string;
    timeframe: string;
    status: string;
    version_tag?: string;
    approved_for_auto?: boolean;
    decision_reason?: string;
    reason?: string;
  }>;
}> {
  return apiRequest("/api/models/train-all", { method: "POST" });
}

export function fetchLiveTicker(
  symbol: string,
  marketType: string,
  signal?: AbortSignal
): Promise<LiveTickerResponse> {
  const qs = new URLSearchParams({ symbol, market_type: marketType });
  return apiRequest(`/api/market/ticker/live?${qs.toString()}`, { signal });
}

export function fetchModelPerformance(
  params: {
    range: PerformanceRangePreset;
    from?: string;
    to?: string;
    account_env?: "demo" | "real";
  },
  signal?: AbortSignal
): Promise<ModelPerformanceResponse> {
  const qs = new URLSearchParams({
    range: params.range,
    account_env: params.account_env ?? "demo",
  });
  if (params.range === "custom" && params.from && params.to) {
    qs.set("from", params.from);
    qs.set("to", params.to);
  }
  return apiRequest(`/api/performance/models?${qs.toString()}`, { signal });
}

export function fetchBotPerformance(
  params: {
    range: PerformanceRangePreset;
    from?: string;
    to?: string;
    account_env?: "demo" | "real";
    bot_id?: string;
    mode?: "all" | "approved" | "experimental";
  },
  signal?: AbortSignal
): Promise<BotPerformanceResponse> {
  const qs = new URLSearchParams({
    range: params.range,
    account_env: params.account_env ?? "demo",
    mode: params.mode ?? "all",
  });
  if (params.range === "custom" && params.from && params.to) {
    qs.set("from", params.from);
    qs.set("to", params.to);
  }
  if (params.bot_id) {
    qs.set("bot_id", params.bot_id);
  }
  return apiRequest(`/api/performance/bots?${qs.toString()}`, { signal });
}

export interface StrategyMetaItem {
  name: string;
  version: string;
  category: string;
  description: string;
}

export interface StrategyLabRow extends StrategyMetaItem {
  variants_tried: number;
  wf_return_pct: number;
  wf_raw_sharpe: number;
  wf_deflated_sharpe: number;
  wf_max_drawdown_pct: number;
  wf_trades: number;
  oos_passed: boolean;
  oos_reasons: string[];
  locked_holdout_evaluated: boolean;
  locked_holdout_return_pct: number | null;
  locked_holdout_passed: boolean;
  auto_trade_eligible: boolean;
}

export interface StrategyLabResponse {
  status: string;
  display: string;
  execution_mode: string;
  symbol: string;
  market_type: string;
  timeframe: string;
  data_source: string;
  variants_tried: number;
  purge_bars: number;
  locked_holdout_bars: number;
  winner: StrategyLabRow | null;
  strategies: StrategyLabRow[];
}

export function fetchStrategies(): Promise<{ count: number; strategies: StrategyMetaItem[] }> {
  return apiRequest("/api/strategies");
}

export function runStrategyLabEval(
  symbol = "BTCUSDT",
  timeframe = "30m",
  useRealHistory = true
): Promise<StrategyLabResponse> {
  const qs = new URLSearchParams({
    symbol,
    timeframe,
    use_real_public_history: String(useRealHistory),
  });
  return apiRequest(`/api/strategies/evaluate?${qs.toString()}`, { method: "POST" });
}

export interface ExternalSignalItem {
  id: number;
  provider_id: number;
  provider_name: string;
  symbol: string | null;
  direction: string | null;
  entry_price: number | null;
  stop_loss: number | null;
  targets: number[];
  leverage: number | null;
  status: string;
  reject_reason: string | null;
  strategy_agreement: "agree" | "disagree" | "neutral";
  strategy_reason: string | null;
  paper_exit_price: number | null;
  paper_net_pnl_pct: number | null;
  created_at: string | null;
  closed_at: string | null;
}

export interface SignalProviderItem {
  id: number;
  name: string;
  channel_id: string | null;
  total_signals: number;
  closed_signals: number;
  wins: number;
  win_rate: number;
  net_pnl_after_fees: number;
  auto_trade_eligible: boolean;
  auto_trade_enabled: boolean;
  updated_at: string | null;
}

export function parseAndTrackSignal(payload: {
  raw_text: string;
  source: string;
}): Promise<ExternalSignalItem> {
  return apiRequest("/api/signals/parse-and-track", {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export function fetchExternalSignals(): Promise<{ count: number; signals: ExternalSignalItem[] }> {
  return apiRequest("/api/signals");
}

export function fetchSignalProviders(): Promise<{
  min_signals_required_for_auto: number;
  providers: SignalProviderItem[];
}> {
  return apiRequest("/api/signals/providers");
}

export function closePaperSignalApi(
  signalId: number,
  exitPrice: number
): Promise<ExternalSignalItem> {
  return apiRequest(`/api/signals/${signalId}/close-paper`, {
    method: "POST",
    body: JSON.stringify({ exit_price: exitPrice }),
  });
}

export function toggleProviderAutoTrade(
  providerId: number,
  enabled: boolean
): Promise<{ id: number; name: string; auto_trade_enabled: boolean }> {
  return apiRequest(`/api/signals/providers/${providerId}/auto-trade`, {
    method: "POST",
    body: JSON.stringify({ enabled }),
  });
}

export interface UserProfileMe {
  id: number;
  username: string;
  email: string | null;
  role: string;
  email_verified: boolean;
  is_approved: boolean;
  totp_enabled: boolean;
  kill_switch_triggered: boolean;
  kill_switch_reason: string | null;
}

export interface DemoKeysStatus {
  connected: boolean;
  exchange_name: string;
  key_last4: string | null;
  verified_no_withdrawals?: boolean;
  updated_at?: string | null;
}

export interface AuditLogItem {
  id: number;
  user_id: number | null;
  username: string | null;
  action: string;
  resource: string;
  detail: string | null;
  ip_address: string | null;
  created_at: string | null;
}

export interface AdminUserItem {
  id: number;
  username: string;
  email: string | null;
  role: string;
  email_verified: boolean;
  is_approved: boolean;
  is_active: boolean;
  totp_enabled: boolean;
  kill_switch_triggered: boolean;
  created_at: string | null;
}

export function fetchMyProfile(): Promise<UserProfileMe> {
  return apiRequest("/api/auth/me");
}

export function fetchDemoKeysStatus(): Promise<DemoKeysStatus> {
  return apiRequest("/api/account/demo-keys");
}

export function saveUserDemoKeys(apiKey: string, apiSecret: string): Promise<DemoKeysStatus> {
  return apiRequest("/api/account/demo-keys", {
    method: "PUT",
    body: JSON.stringify({ exchange_name: "binance_demo", api_key: apiKey, api_secret: apiSecret }),
  });
}

export function deleteUserDemoKeys(): Promise<{ connected: boolean; deleted: boolean }> {
  return apiRequest("/api/account/demo-keys", { method: "DELETE" });
}

export function setup2fa(): Promise<{ secret: string; otpauth_uri: string; totp_enabled: boolean }> {
  return apiRequest("/api/auth/2fa/setup", { method: "POST" });
}

export function enable2fa(code: string): Promise<{ totp_enabled: boolean }> {
  return apiRequest("/api/auth/2fa/enable", {
    method: "POST",
    body: JSON.stringify({ code }),
  });
}

export function fetchAuditLogs(): Promise<{ count: number; logs: AuditLogItem[] }> {
  return apiRequest("/api/audit-logs");
}

export function fetchAdminUsers(): Promise<{ count: number; users: AdminUserItem[] }> {
  return apiRequest("/api/admin/users");
}

export function approveAdminUser(
  userId: number,
  approved: boolean
): Promise<{ id: number; username: string; is_approved: boolean }> {
  return apiRequest(`/api/admin/users/${userId}/approve`, {
    method: "POST",
    body: JSON.stringify({ approved }),
  });
}

export function triggerAdminGlobalKillSwitch(
  reason: string
): Promise<{ global_kill_switch_triggered: boolean; bots_halted: number; users_halted: number }> {
  return apiRequest("/api/admin/global-kill-switch", {
    method: "POST",
    body: JSON.stringify({ reason }),
  });
}

export interface IncomeDiscrepancySymbolRow {
  symbol: string;
  db_closed_count: number;
  db_open_count: number;
  db_pending_count: number;
  db_net_pnl_usdt: number;
  db_fees_usdt: number;
  db_funding_paid_usdt: number;
  exchange_realized_pnl_usdt: number;
  exchange_fees_usdt: number;
  exchange_funding_usdt: number;
  exchange_net_pnl_usdt: number;
  diff_usdt: number;
  causes: string[];
}

export interface IncomeReconciliationResponse {
  checked_at_utc?: string;
  exchange_income_available: boolean;
  exchange_error: string | null;
  tolerance_usdt?: number;
  db_closed_count: number;
  db_open_count?: number;
  db_pending_count?: number;
  db_win_rate: number;
  db_net_pnl_usdt: number;
  db_open_fees_usdt?: number;
  db_open_funding_usdt?: number;
  db_open_costs_usdt?: number;
  db_total_cashflow_usdt?: number;
  db_fees_usdt: number;
  db_funding_usdt: number;
  exchange_realized_pnl_usdt: number;
  exchange_fees_usdt: number;
  exchange_funding_usdt: number;
  exchange_net_pnl_usdt: number;
  exchange_pnl_events: number;
  net_pnl_diff_usdt: number;
  reconciled: boolean;
  discrepancy_breakdown?: {
    component_diffs: {
      realized_gross_diff_usdt: number;
      fees_diff_usdt: number;
      funding_diff_usdt: number;
      open_trades_count: number;
      open_trades_db_fees_usdt: number;
      open_trades_db_funding_usdt: number;
    };
    mismatched_symbols: IncomeDiscrepancySymbolRow[];
    by_symbol: IncomeDiscrepancySymbolRow[];
    pending_trades: Array<{
      id: number;
      symbol: string;
      side: string;
      qty: number;
      entry_price: number;
      exit_price: number | null;
      pnl: number | null;
      accounting_status: string;
      reason: string | null;
      opened_at: string | null;
      closed_at: string | null;
    }>;
  };
}

export function fetchIncomeReconciliation(): Promise<IncomeReconciliationResponse> {
  return apiRequest("/api/account/reconcile-income");
}

export function backfillAccountingNow(): Promise<{
  backfill: {
    checked_count: number;
    backfilled_count: number;
    backfilled_trade_ids: number[];
    still_pending_count: number;
    still_pending_trade_ids: number[];
  };
  reconciliation: IncomeReconciliationResponse;
}> {
  return apiRequest("/api/account/backfill-accounting", { method: "POST" });
}

export async function changeMyPassword(
  currentPassword: string,
  newPassword: string
): Promise<{ status: string; previous_sessions_revoked: boolean; access_token: string }> {
  const res = await apiRequest<{ status: string; previous_sessions_revoked: boolean; access_token: string }>(
    "/api/auth/change-password",
    {
      method: "POST",
      body: JSON.stringify({ current_password: currentPassword, new_password: newPassword }),
    }
  );
  if (res.access_token) {
    setAuthToken(res.access_token);
  }
  return res;
}

export interface BackgroundJobItem {
  job_id: string;
  kind: string;
  label: string;
  status: "queued" | "running" | "completed" | "failed";
  progress_pct: number;
  stage: string;
  started_at: string;
  updated_at: string;
  finished_at: string | null;
  duration_ms: number | null;
  result: Record<string, unknown> | null;
  error: string | null;
  deduplicated?: boolean;
}

export function fetchBackgroundJobs(limit = 20): Promise<{ count: number; jobs: BackgroundJobItem[] }> {
  return apiRequest(`/api/jobs?limit=${limit}`);
}

export function fetchBackgroundJob(jobId: string): Promise<BackgroundJobItem> {
  return apiRequest(`/api/jobs/${encodeURIComponent(jobId)}`);
}

export function startBackfillJob(
  limit = 800,
  includeTop30 = true,
  topN = 30,
  timeframe = "30m"
): Promise<BackgroundJobItem> {
  return apiRequest("/api/jobs/backfill", {
    method: "POST",
    body: JSON.stringify({ limit, include_top30: includeTop30, top_n: topN, timeframe }),
  });
}

export function startTrainNowJob(
  symbol = "ALL_MARKET_AI",
  marketType = "usdtm_futures",
  timeframe?: string
): Promise<BackgroundJobItem> {
  return apiRequest("/api/jobs/train-now", {
    method: "POST",
    body: JSON.stringify({ symbol, market_type: marketType, ...(timeframe ? { timeframe } : {}) }),
  });
}

export function startTrainAllJob(): Promise<BackgroundJobItem> {
  return apiRequest("/api/jobs/train-all", { method: "POST" });
}

export function startScanNowJob(
  collectCandles = true,
  shortlistN = 40
): Promise<BackgroundJobItem> {
  return apiRequest("/api/jobs/scan-now", {
    method: "POST",
    body: JSON.stringify({ collect_candles: collectCandles, shortlist_n: shortlistN, candle_limit: 60 }),
  });
}
