export interface BotItem {
  symbol: string;
  market_type: "usdtm_futures" | "spot" | "mt5_demo";
  leverage: number;
  margin_mode: string;
  position_mode: string;
  execution_mode: "signal_only" | "auto_demo";
  running: boolean;
  kill_switch_triggered: boolean;
  kill_switch_reason: string | null;
  active_model_id: number | null;
  active_model_tag: string | null;
  active_model_approved: boolean;
  day_start_equity: number | null;
  updated_at: string | null;
}

export interface TradeItem {
  id: number;
  symbol: string;
  market_type: string;
  broker: string;
  leverage: number;
  margin_mode: string;
  side: string;
  qty: number;
  entry_price: number;
  exit_price: number | null;
  stop_loss: number;
  take_profit: number | null;
  liquidation_price: number | null;
  stop_order_id: string | null;
  fee: number;
  slippage: number;
  funding_paid: number;
  liquidated: boolean;
  pnl: number | null;
  pnl_pct: number | null;
  status: string;
  reason: string | null;
  model_version_id: number | null;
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
  action_taken: string;
  reason: string | null;
  created_at: string | null;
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

export interface ModelItem {
  id: number;
  symbol: string;
  market_type: string;
  timeframe: string;
  version_tag: string;
  status: string;
  approved_for_auto: boolean;
  decision_reason: string | null;
  metrics: Record<string, unknown>;
  baseline_comparison: Record<string, unknown>;
  promoted_at: string | null;
  created_at: string | null;
}

export interface OverviewResponse {
  mode: string;
  real_money_enabled: boolean;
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
  alerts: Array<{
    id: number;
    severity: string;
    category: string;
    message: string;
    delivered: boolean;
    delivery_error: string | null;
    created_at: string | null;
  }>;
  logs: Array<{
    id: number;
    level: string;
    module: string;
    message: string;
    created_at: string | null;
  }>;
  latest_safety_decision: {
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
      title: string;
      published_utc: string;
    }>;
    volatility_metrics: Record<string, number>;
    data_freshness: Record<string, unknown>;
    evaluated_at: string;
  } | null;
  runtime_heartbeats: Array<{
    worker_name: string;
    status: string;
    last_heartbeat_at: string;
    last_reconciled_at: string | null;
    last_decision: string | null;
    cycle_count: number;
    last_error: string | null;
  }>;
  last_hourly_scan_at: string | null;
  candle_counts: Array<{
    symbol: string;
    market_type: string;
    timeframe: string;
    count: number;
    latest_close_time: string | null;
  }>;
}

const TOKEN_KEY = "demo_trading_jwt";
const API_BASE = ((import.meta as unknown as { env?: Record<string, string> }).env?.VITE_API_BASE_URL || "").replace(/\/+$/, "");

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

async function apiRequest<T>(path: string, init?: RequestInit): Promise<T> {
  const token = getAuthToken();
  const headers: Record<string, string> = {
    "Content-Type": "application/json",
    ...(init?.headers as Record<string, string> | undefined),
  };
  if (token) {
    headers["Authorization"] = `Bearer ${token}`;
  }
  const resp = await fetch(`${API_BASE}${path}`, { ...init, headers });
  if (resp.status === 401) {
    throw new Error("AUTH_REQUIRED");
  }
  if (!resp.ok) {
    const errBody = await resp.json().catch(() => ({ detail: resp.statusText }));
    throw new Error(errBody.detail || `HTTP ${resp.status}`);
  }
  return resp.json() as Promise<T>;
}

export async function login(username: string, password: string): Promise<string> {
  const res = await apiRequest<{ access_token: string }>("/api/auth/login", {
    method: "POST",
    body: JSON.stringify({ username, password }),
  });
  setAuthToken(res.access_token);
  return res.access_token;
}

export function fetchOverview(marketType?: string): Promise<OverviewResponse> {
  const qs = marketType && marketType !== "all" ? `?market_type=${encodeURIComponent(marketType)}` : "";
  return apiRequest<OverviewResponse>(`/api/dashboard/overview${qs}`);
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

export function runSafetyFilterScan(symbol = "BTCUSDT", marketType = "usdtm_futures"): Promise<{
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

export function backfillHistoricalData(limit = 800, includeTop30 = true, topN = 30): Promise<{
  collection: {
    btcusdt_futures_inserted: number;
    btcusdt_spot_inserted: number;
    funding_inserted: number;
    top30_symbols_collected: number;
    top30_candles_inserted: number;
  };
  safety_decision: {
    decision: string;
    reasons: string[];
  };
}> {
  return apiRequest("/api/data/backfill", {
    method: "POST",
    body: JSON.stringify({ limit, include_top30: includeTop30, top_n: topN, timeframe: "1h" }),
  });
}

export function trainAndValidateModelNow(
  symbol = "BTCUSDT",
  marketType = "usdtm_futures"
): Promise<{
  version_tag: string;
  status: string;
  approved_for_auto: boolean;
  decision_reason: string | null;
}> {
  return apiRequest("/api/models/train-now", {
    method: "POST",
    body: JSON.stringify({ symbol, market_type: marketType, timeframe: "1h" }),
  });
}

export function startBot(symbol: string, marketType: string): Promise<unknown> {
  return apiRequest(`/api/bots/${symbol}/${marketType}/start`, { method: "POST" });
}

export function stopBot(symbol: string, marketType: string): Promise<unknown> {
  return apiRequest(`/api/bots/${symbol}/${marketType}/stop`, { method: "POST" });
}

export function setBotLeverage(symbol: string, marketType: string, leverage: number): Promise<unknown> {
  return apiRequest(`/api/bots/${symbol}/${marketType}/leverage`, {
    method: "POST",
    body: JSON.stringify({ leverage }),
  });
}

export function setBotExecutionMode(
  symbol: string,
  marketType: string,
  executionMode: "signal_only" | "auto_demo"
): Promise<unknown> {
  return apiRequest(`/api/bots/${symbol}/${marketType}/execution-mode`, {
    method: "POST",
    body: JSON.stringify({ execution_mode: executionMode }),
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

export function rollbackModel(symbol: string, marketType: string, targetModelId: number): Promise<unknown> {
  return apiRequest(`/api/models/${symbol}/${marketType}/rollback`, {
    method: "POST",
    body: JSON.stringify({ target_model_id: targetModelId }),
  });
}
