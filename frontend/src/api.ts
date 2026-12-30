export interface BotItem {
  symbol: string;
  market_type: "usdtm_futures" | "spot" | "mt5_demo";
  leverage: number;
  margin_mode: string;
  position_mode: string;
  running: boolean;
  kill_switch_triggered: boolean;
  kill_switch_reason: string | null;
  active_model_id: number | null;
  active_model_tag: string | null;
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
    created_at: string | null;
  }>;
  logs: Array<{
    id: number;
    level: string;
    module: string;
    message: string;
    created_at: string | null;
  }>;
}

const TOKEN_KEY = "demo_trading_jwt";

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
  const resp = await fetch(path, { ...init, headers });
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
