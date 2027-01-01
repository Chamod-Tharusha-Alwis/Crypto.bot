import { createContext, ReactNode, useCallback, useContext, useEffect, useState } from "react";
import {
  type AccountSummary,
  type DashboardOverview,
  type LivePosition,
  type MarketSymbolItem,
  fetchAccountSummary,
  fetchLivePositions,
  fetchMarketSymbols,
  fetchOverview,
  getAuthToken,
  logoutSession,
  setAuthToken,
} from "../api";

interface AppDataContextValue {
  authed: boolean;
  loading: boolean;
  error: string | null;
  notice: string | null;
  busy: boolean;
  overview: DashboardOverview | null;
  account: AccountSummary | null;
  livePositions: LivePosition[];
  marketSymbols: MarketSymbolItem[];
  focusedSymbol: string;
  focusedMarketType: string;
  setFocusedChart: (symbol: string, marketType: string) => void;
  setError: (msg: string | null) => void;
  setNotice: (msg: string | null) => void;
  setBusy: (b: boolean) => void;
  refreshAll: (forceSymbols?: boolean) => Promise<void>;
  onSignedIn: () => Promise<void>;
  handleLogout: () => Promise<void>;
}

const AppDataContext = createContext<AppDataContextValue | null>(null);

export function AppDataProvider({ children }: { children: ReactNode }) {
  const [authed, setAuthed] = useState<boolean>(() => Boolean(getAuthToken()));
  const [loading, setLoading] = useState<boolean>(() => Boolean(getAuthToken()));
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [busy, setBusy] = useState<boolean>(false);

  const [overview, setOverview] = useState<DashboardOverview | null>(null);
  const [account, setAccount] = useState<AccountSummary | null>(null);
  const [livePositions, setLivePositions] = useState<LivePosition[]>([]);
  const [marketSymbols, setMarketSymbols] = useState<MarketSymbolItem[]>([]);
  const [focusedSymbol, setFocusedSymbol] = useState<string>("BTCUSDT");
  const [focusedMarketType, setFocusedMarketType] = useState<string>("usdtm_futures");

  const setFocusedChart = useCallback((symbol: string, marketType: string) => {
    setFocusedSymbol(symbol);
    setFocusedMarketType(marketType);
  }, []);

  const refreshAll = useCallback(async (forceSymbols = false) => {
    if (!getAuthToken()) {
      setAuthed(false);
      setLoading(false);
      return;
    }
    try {
      const [ov, acc, posRes, symRes] = await Promise.all([
        fetchOverview(),
        fetchAccountSummary().catch(() => null),
        fetchLivePositions().catch(() => ({
          count: 0,
          total_unrealized_pnl_usdt: 0,
          total_margin_used_usdt: 0,
          positions: [],
        })),
        fetchMarketSymbols(forceSymbols).catch(() => ({
          count: 0,
          eligible_count: 0,
          shortlisted_count: 0,
          symbols: [],
        })),
      ]);
      setOverview(ov);
      if (acc) setAccount(acc);
      setLivePositions(posRes.positions);
      if (symRes.symbols.length > 0 || forceSymbols) {
        setMarketSymbols(symRes.symbols);
      }
      setAuthed(true);
      setError(null);
    } catch (err) {
      if (err instanceof Error && err.message === "AUTH_REQUIRED") {
        setAuthed(false);
        setOverview(null);
        setAccount(null);
        setLivePositions([]);
        setMarketSymbols([]);
      } else {
        setError(err instanceof Error ? err.message : "Failed to load platform data");
      }
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    if (!authed || !getAuthToken()) return;
    void refreshAll(false);
    const id = window.setInterval(() => {
      if (!document.hidden && getAuthToken()) void refreshAll(false);
    }, 20_000);
    return () => window.clearInterval(id);
  }, [authed, refreshAll]);

  useEffect(() => {
    if (!authed || !getAuthToken()) return;
    const id = window.setInterval(async () => {
      if (document.hidden || !getAuthToken()) return;
      try {
        const res = await fetchLivePositions();
        setLivePositions(res.positions);
      } catch {
        // silent background poll
      }
    }, 4_000);
    return () => window.clearInterval(id);
  }, [authed]);

  const onSignedIn = useCallback(async () => {
    setAuthed(true);
    setLoading(true);
    await refreshAll(false);
  }, [refreshAll]);

  const handleLogout = useCallback(async () => {
    try {
      await logoutSession();
    } catch {
      // always clear local session even if server call fails
    }
    setAuthToken(null);
    setAuthed(false);
    setOverview(null);
    setAccount(null);
    setLivePositions([]);
    setMarketSymbols([]);
    setError(null);
    setNotice(null);
  }, []);

  return (
    <AppDataContext.Provider
      value={{
        authed,
        loading,
        error,
        notice,
        busy,
        overview,
        account,
        livePositions,
        marketSymbols,
        focusedSymbol,
        focusedMarketType,
        setFocusedChart,
        setError,
        setNotice,
        setBusy,
        refreshAll,
        onSignedIn,
        handleLogout,
      }}
    >
      {children}
    </AppDataContext.Provider>
  );
}

export function useAppData(): AppDataContextValue {
  const ctx = useContext(AppDataContext);
  if (!ctx) throw new Error("useAppData must be used inside AppDataProvider");
  return ctx;
}
