import { createContext, ReactNode, useCallback, useContext, useEffect, useRef, useState } from "react";
import {
  type AccountSummary,
  type BackgroundJobItem,
  type DashboardOverview,
  type LivePosition,
  type MarketSymbolItem,
  fetchAccountSummary,
  fetchBackgroundJob,
  fetchLivePositions,
  fetchMarketSymbols,
  fetchMyProfile,
  fetchOverview,
  formatFriendlyError,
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
  busyAction: string | null;
  activeJobs: BackgroundJobItem[];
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
  setBusyAction: (action: string | null) => void;
  launchBackgroundJob: (
    actionKey: string,
    starter: () => Promise<BackgroundJobItem>,
    onDoneNotice?: (job: BackgroundJobItem) => string
  ) => Promise<void>;
  refreshAll: (forceSymbols?: boolean) => Promise<void>;
  onSignedIn: () => Promise<void>;
  handleLogout: () => Promise<void>;
}

const AppDataContext = createContext<AppDataContextValue | null>(null);

export function AppDataProvider({ children }: { children: ReactNode }) {
  // Start unauthenticated until stored token is verified by ONE /api/auth/me probe
  // so expired tokens never trigger a 4x parallel 401 console error burst.
  const [authed, setAuthed] = useState<boolean>(false);
  const [loading, setLoading] = useState<boolean>(() => Boolean(getAuthToken()));
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [busyAction, setBusyActionState] = useState<string | null>(null);
  const [activeJobs, setActiveJobs] = useState<BackgroundJobItem[]>([]);

  const [overview, setOverview] = useState<DashboardOverview | null>(null);
  const [account, setAccount] = useState<AccountSummary | null>(null);
  const [livePositions, setLivePositions] = useState<LivePosition[]>([]);
  const [marketSymbols, setMarketSymbols] = useState<MarketSymbolItem[]>([]);
  const [focusedSymbol, setFocusedSymbol] = useState<string>("BTCUSDT");
  const [focusedMarketType, setFocusedMarketType] = useState<string>("usdtm_futures");

  const refreshInFlightRef = useRef<boolean>(false);
  const positionsInFlightRef = useRef<boolean>(false);
  const jobNoticeCallbacksRef = useRef<Map<string, (job: BackgroundJobItem) => string>>(new Map());

  const setBusy = useCallback((b: boolean) => {
    setBusyActionState(b ? "__global__" : null);
  }, []);

  const setBusyAction = useCallback((action: string | null) => {
    setBusyActionState(action);
  }, []);

  const busy = busyAction !== null;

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
    if (refreshInFlightRef.current && !forceSymbols) {
      return;
    }
    refreshInFlightRef.current = true;
    try {
      const [ov, acc, posRes, symRes] = await Promise.all([
        fetchOverview(),
        fetchAccountSummary().catch(() => null),
        fetchLivePositions().catch(() => null),
        fetchMarketSymbols(forceSymbols).catch(() => ({
          count: 0,
          eligible_count: 0,
          shortlisted_count: 0,
          symbols: [],
        })),
      ]);
      setOverview(ov);
      if (acc) setAccount(acc);
      if (posRes) setLivePositions(posRes.positions);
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
        setError(formatFriendlyError(err));
      }
    } finally {
      refreshInFlightRef.current = false;
      setLoading(false);
    }
  }, []);

  // Verify existing localStorage token ONCE on mount before enabling dashboard polls
  useEffect(() => {
    let cancelled = false;
    const token = getAuthToken();
    if (!token) {
      setAuthed(false);
      setLoading(false);
      return;
    }
    fetchMyProfile()
      .then(() => {
        if (!cancelled) {
          setAuthed(true);
        }
      })
      .catch(() => {
        if (!cancelled) {
          setAuthToken(null);
          setAuthed(false);
          setLoading(false);
        }
      });
    return () => {
      cancelled = true;
    };
  }, []);

  // Single authoritative overview refresh loop (20s) when authenticated
  useEffect(() => {
    if (!authed || !getAuthToken()) return;
    void refreshAll(false);
    const id = window.setInterval(() => {
      if (!document.hidden && getAuthToken()) void refreshAll(false);
    }, 20_000);
    return () => window.clearInterval(id);
  }, [authed, refreshAll]);

  // Single-flight live positions poll (8s) — never overlaps slow requests
  useEffect(() => {
    if (!authed || !getAuthToken()) return;
    const id = window.setInterval(async () => {
      if (document.hidden || !getAuthToken() || positionsInFlightRef.current) return;
      positionsInFlightRef.current = true;
      try {
        const res = await fetchLivePositions();
        setLivePositions(res.positions);
      } catch {
        // silent background poll
      } finally {
        positionsInFlightRef.current = false;
      }
    }, 8_000);
    return () => window.clearInterval(id);
  }, [authed]);

  // Poll any active background jobs (1.2s) and auto-refresh on completion
  useEffect(() => {
    const runningIds = activeJobs
      .filter((j) => j.status === "queued" || j.status === "running")
      .map((j) => j.job_id);
    if (!authed || runningIds.length === 0) return;

    const id = window.setInterval(async () => {
      const updates = await Promise.all(
        runningIds.map((jid) => fetchBackgroundJob(jid).catch(() => null))
      );
      let anyFinished = false;
      let forceSyms = false;
      setActiveJobs((prev) => {
        const byId = new Map(prev.map((j) => [j.job_id, j]));
        for (const u of updates) {
          if (!u) continue;
          const prevStatus = byId.get(u.job_id)?.status;
          byId.set(u.job_id, u);
          if ((prevStatus === "queued" || prevStatus === "running") && u.status === "completed") {
            anyFinished = true;
            if (u.kind === "scan_now") forceSyms = true;
            const cb = jobNoticeCallbacksRef.current.get(u.job_id);
            setNotice(cb ? cb(u) : `${u.label} completed.`);
            jobNoticeCallbacksRef.current.delete(u.job_id);
          } else if ((prevStatus === "queued" || prevStatus === "running") && u.status === "failed") {
            anyFinished = true;
            setError(`${u.label} failed: ${formatFriendlyError(u.error)}`);
            jobNoticeCallbacksRef.current.delete(u.job_id);
          }
        }
        return Array.from(byId.values()).filter(
          (j) => j.status === "queued" || j.status === "running"
        );
      });
      if (anyFinished) {
        void refreshAll(forceSyms);
      }
    }, 1_200);
    return () => window.clearInterval(id);
  }, [authed, activeJobs, refreshAll]);

  const launchBackgroundJob = useCallback(
    async (
      actionKey: string,
      starter: () => Promise<BackgroundJobItem>,
      onDoneNotice?: (job: BackgroundJobItem) => string
    ) => {
      if (busyAction !== null) return;
      setBusyActionState(actionKey);
      setError(null);
      try {
        const job = await starter();
        if (onDoneNotice) {
          jobNoticeCallbacksRef.current.set(job.job_id, onDoneNotice);
        }
        setActiveJobs((prev) => {
          const filtered = prev.filter((j) => j.job_id !== job.job_id);
          return [...filtered, job];
        });
        setNotice(
          job.deduplicated
            ? `${job.label} is already running (${job.progress_pct}%).`
            : `Started ${job.label} in background...`
        );
      } catch (err) {
        setError(formatFriendlyError(err));
      } finally {
        setBusyActionState(null);
      }
    },
    [busyAction]
  );

  const onSignedIn = useCallback(async () => {
    setLoading(true);
    setAuthed(true);
  }, []);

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
    setActiveJobs([]);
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
        busyAction,
        activeJobs,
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
        setBusyAction,
        launchBackgroundJob,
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
