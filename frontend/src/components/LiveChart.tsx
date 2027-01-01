import { useEffect, useMemo, useRef, useState } from "react";
import {
  CandlestickSeries,
  ColorType,
  HistogramSeries,
  LineSeries,
  LineStyle,
  type IChartApi,
  type IPriceLine,
  type ISeriesApi,
  type LogicalRange,
  type UTCTimestamp,
  createChart,
} from "lightweight-charts";
import {
  type LiveCandleBar,
  type LivePosition,
  type MarketSymbolItem,
  fetchLiveCandles,
  fetchLiveTicker,
} from "../api";
import { useTheme } from "../context/ThemeContext";
import { DemoMarketWsController, type WsConnectionState } from "../utils/demoMarketWs";
import { mergeCandles, normalizeCandles, selectIncrementalCandles } from "./chartUtils";

interface LiveChartProps {
  symbol: string;
  marketType: string;
  onSelectSymbol: (symbol: string, marketType: string) => void;
  activePositions: LivePosition[];
  marketSymbols: MarketSymbolItem[];
  topPickSymbols: string[];
}

type FeedStatus = "LIVE WS" | "REST FALLBACK" | "STALE";

const INITIAL_CANDLE_LIMIT = 1000;
const PAGINATION_CHUNK_LIMIT = 1000;
const INCREMENTAL_POLL_LIMIT = 20;
const LEFT_SCROLL_TRIGGER_BARS = 25;
const STALE_THRESHOLD_MS = 15_000;
const TICKER_POLL_MS = 1800;
const CANDLE_RESYNC_MS = 8000;

function computeEma(bars: LiveCandleBar[], period: number): Array<{ time: UTCTimestamp; value: number }> {
  if (bars.length < period) return [];
  const k = 2 / (period + 1);
  let ema = bars.slice(0, period).reduce((acc, b) => acc + b.close, 0) / period;
  const out: Array<{ time: UTCTimestamp; value: number }> = [
    { time: bars[period - 1].time as UTCTimestamp, value: ema },
  ];
  for (let i = period; i < bars.length; i++) {
    ema = bars[i].close * k + ema * (1 - k);
    out.push({ time: bars[i].time as UTCTimestamp, value: ema });
  }
  return out;
}

function formatPrice(px: number): string {
  if (!Number.isFinite(px) || px === 0) return "—";
  if (px >= 1000) return px.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  if (px >= 1) return px.toLocaleString(undefined, { minimumFractionDigits: 3, maximumFractionDigits: 4 });
  return px.toLocaleString(undefined, { minimumFractionDigits: 5, maximumFractionDigits: 6 });
}

function formatCountdown(secs: number | null): string {
  if (secs === null || secs < 0) return "--:--";
  const h = Math.floor(secs / 3600);
  const m = Math.floor((secs % 3600) / 60);
  const s = secs % 60;
  if (h > 0) return `${h}:${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
  return `${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
}

export function LiveChart({
  symbol,
  marketType,
  onSelectSymbol,
  activePositions,
  marketSymbols,
  topPickSymbols,
}: LiveChartProps) {
  const { resolved: themeMode } = useTheme();
  const [timeframe, setTimeframe] = useState<"15m" | "30m" | "1h" | "4h">("30m");
  const [showEma, setShowEma] = useState(true);
  const [searchQuery, setSearchQuery] = useState("");
  const [pickerOpen, setPickerOpen] = useState(false);
  const [lastPrice, setLastPrice] = useState<number>(0);
  const [priceChangePct, setPriceChangePct] = useState<number>(0);
  const [secondsToClose, setSecondsToClose] = useState<number | null>(null);
  const [feedStatus, setFeedStatus] = useState<FeedStatus>("REST FALLBACK");
  const [feedReason, setFeedReason] = useState<string>("Connecting live price feed...");
  const [dataSource, setDataSource] = useState<string>("");
  const [loadedCount, setLoadedCount] = useState<number>(0);
  const [loadingOlder, setLoadingOlder] = useState<boolean>(false);
  const [hasMoreHistory, setHasMoreHistory] = useState<boolean>(true);
  const [chartError, setChartError] = useState<string | null>(null);

  const containerRef = useRef<HTMLDivElement | null>(null);
  const chartRef = useRef<IChartApi | null>(null);
  const candleSeriesRef = useRef<ISeriesApi<"Candlestick"> | null>(null);
  const volumeSeriesRef = useRef<ISeriesApi<"Histogram"> | null>(null);
  const ema20SeriesRef = useRef<ISeriesApi<"Line"> | null>(null);
  const ema50SeriesRef = useRef<ISeriesApi<"Line"> | null>(null);
  const positionPriceLinesRef = useRef<IPriceLine[]>([]);
  const marketPriceLineRef = useRef<IPriceLine | null>(null);

  const barsRef = useRef<LiveCandleBar[]>([]);
  const loadedKeyRef = useRef<string>("");
  const didFitForKeyRef = useRef<string>("");
  const lastBarTimeRef = useRef<number | null>(null);
  const ema20LastTimeRef = useRef<number | null>(null);
  const ema50LastTimeRef = useRef<number | null>(null);
  const candleReqSeqRef = useRef<number>(0);
  const tickerReqSeqRef = useRef<number>(0);
  const olderReqSeqRef = useRef<number>(0);
  const loadingOlderRef = useRef<boolean>(false);
  const hasMoreHistoryRef = useRef<boolean>(true);
  const loadOlderCallbackRef = useRef<() => void>(() => {});
  const lastTickAtRef = useRef<number | null>(null);
  const lastWsTickAtRef = useRef<number>(0);
  const wsConnectedRef = useRef<boolean>(false);
  const wsControllerRef = useRef<DemoMarketWsController | null>(null);
  const applyLiveTickRef = useRef<
    (price: number, change24hPct: number | null, mode: FeedStatus, isStale: boolean, sourceLabel?: string) => void
  >(() => {});
  const candleCloseMsRef = useRef<number | null>(null);

  const activePosForSymbol = useMemo(
    () =>
      activePositions.find(
        (p) => p.symbol.toUpperCase() === symbol.toUpperCase() && p.market_type === marketType
      ) ?? null,
    [activePositions, symbol, marketType]
  );

  // Build searchable options across ALL scanned USDT-M coins + BTC Spot + XAUUSD
  const allOptions = useMemo(() => {
    const map = new Map<string, { symbol: string; marketType: string; label: string; sub?: string }>();
    for (const p of activePositions) {
      const k = `${p.symbol}:${p.market_type}`;
      map.set(k, {
        symbol: p.symbol,
        marketType: p.market_type,
        label: `${p.symbol} (${p.market_type === "spot" ? "Spot" : p.market_type === "mt5_demo" ? "MT5" : "Perp"})`,
        sub: `OPEN ${p.side.toUpperCase()}`,
      });
    }
    map.set("BTCUSDT:usdtm_futures", {
      symbol: "BTCUSDT",
      marketType: "usdtm_futures",
      label: "BTCUSDT (Perp)",
    });
    map.set("BTCUSDT:spot", {
      symbol: "BTCUSDT",
      marketType: "spot",
      label: "BTCUSDT (Spot)",
    });
    map.set("XAUUSD:mt5_demo", {
      symbol: "XAUUSD",
      marketType: "mt5_demo",
      label: "XAUUSD (MT5 Demo)",
    });
    for (const m of marketSymbols) {
      const k = `${m.symbol}:usdtm_futures`;
      if (!map.has(k)) {
        map.set(k, {
          symbol: m.symbol,
          marketType: "usdtm_futures",
          label: `${m.symbol} (Perp)`,
          sub: m.shortlisted ? "AI Shortlist" : m.eligible ? "Eligible" : undefined,
        });
      }
    }
    return Array.from(map.values());
  }, [activePositions, marketSymbols]);

  const filteredOptions = useMemo(() => {
    const q = searchQuery.trim().toUpperCase();
    if (!q) return allOptions.slice(0, 60);
    return allOptions
      .filter((o) => o.symbol.includes(q) || o.label.toUpperCase().includes(q))
      .slice(0, 60);
  }, [allOptions, searchQuery]);

  // Quick-jump pills: active trades + top AI picks + BTCUSDT/XAUUSD
  const quickPills = useMemo(() => {
    const list: Array<{ symbol: string; marketType: string; tag?: string }> = [];
    const seen = new Set<string>();
    for (const p of activePositions) {
      const k = `${p.symbol}:${p.market_type}`;
      if (!seen.has(k)) {
        seen.add(k);
        list.push({ symbol: p.symbol, marketType: p.market_type, tag: p.side.toUpperCase() });
      }
    }
    for (const s of topPickSymbols.slice(0, 6)) {
      const k = `${s}:usdtm_futures`;
      if (!seen.has(k)) {
        seen.add(k);
        list.push({ symbol: s, marketType: "usdtm_futures", tag: "AI" });
      }
    }
    for (const fallback of [
      { symbol: "BTCUSDT", marketType: "usdtm_futures" },
      { symbol: "ETHUSDT", marketType: "usdtm_futures" },
      { symbol: "SOLUSDT", marketType: "usdtm_futures" },
      { symbol: "XAUUSD", marketType: "mt5_demo" },
    ]) {
      const k = `${fallback.symbol}:${fallback.marketType}`;
      if (!seen.has(k) && list.length < 10) {
        seen.add(k);
        list.push(fallback);
      }
    }
    return list;
  }, [activePositions, topPickSymbols]);

  // Helper: push complete sorted candle + volume + EMA 20/50 dataset to series
  const renderFullSeries = (bars: LiveCandleBar[]) => {
    const cSeries = candleSeriesRef.current;
    const vSeries = volumeSeriesRef.current;
    const e20 = ema20SeriesRef.current;
    const e50 = ema50SeriesRef.current;
    if (!cSeries || !vSeries || !e20 || !e50) return;

    cSeries.setData(
      bars.map((b) => ({
        time: b.time as UTCTimestamp,
        open: b.open,
        high: b.high,
        low: b.low,
        close: b.close,
      }))
    );
    vSeries.setData(
      bars.map((b) => ({
        time: b.time as UTCTimestamp,
        value: b.volume,
        color: b.close >= b.open ? "rgba(16, 185, 129, 0.35)" : "rgba(244, 63, 94, 0.35)",
      }))
    );
    const ema20Vals = computeEma(bars, 20);
    const ema50Vals = computeEma(bars, 50);
    e20.setData(ema20Vals);
    e50.setData(ema50Vals);

    barsRef.current = bars;
    lastBarTimeRef.current = bars.length ? bars[bars.length - 1].time : null;
    ema20LastTimeRef.current = ema20Vals.length ? Number(ema20Vals[ema20Vals.length - 1].time) : null;
    ema50LastTimeRef.current = ema50Vals.length ? Number(ema50Vals[ema50Vals.length - 1].time) : null;
    setLoadedCount(bars.length);
  };

  // Helper: create or update the dedicated dynamic MARKET PRICE horizontal price line
  const upsertMarketPriceLine = (price: number) => {
    const series = candleSeriesRef.current;
    if (!series || !Number.isFinite(price) || price <= 0) return;
    if (!marketPriceLineRef.current) {
      marketPriceLineRef.current = series.createPriceLine({
        price,
        color: "#a855f7",
        lineWidth: 2,
        lineStyle: LineStyle.LargeDashed,
        axisLabelVisible: true,
        lineVisible: true,
        title: "MARKET",
      });
    } else {
      marketPriceLineRef.current.applyOptions({ price });
    }
  };

  // Helper: synchronize header price, dynamic MARKET price line, and forming candle to the exact same tick
  const applyLiveTick = (
    price: number,
    change24hPct: number | null,
    mode: FeedStatus,
    isStale: boolean,
    sourceLabel?: string
  ) => {
    if (!Number.isFinite(price) || price <= 0) return;
    const nowMs = Date.now();
    setLastPrice(price);
    if (change24hPct !== null && Number.isFinite(change24hPct)) {
      setPriceChangePct(change24hPct);
    }
    if (sourceLabel) {
      setDataSource(sourceLabel);
    }
    if (isStale) {
      setFeedStatus("STALE");
    } else {
      lastTickAtRef.current = nowMs;
      setFeedStatus(mode);
    }

    // 1. Update dedicated MARKET PRICE horizontal line & right-axis badge
    upsertMarketPriceLine(price);

    // 2. Update the live forming candle's close/high/low strictly preserving monotonic UTC seconds
    const cSeries = candleSeriesRef.current;
    const bars = barsRef.current;
    const lastTime = lastBarTimeRef.current;
    if (cSeries && bars.length > 0 && lastTime !== null) {
      const latest = bars[bars.length - 1];
      if (latest.time >= lastTime) {
        const updatedBar: LiveCandleBar = {
          ...latest,
          high: Math.max(latest.high, price),
          low: Math.min(latest.low, price),
          close: price,
        };
        bars[bars.length - 1] = updatedBar;
        cSeries.update({
          time: updatedBar.time as UTCTimestamp,
          open: updatedBar.open,
          high: updatedBar.high,
          low: updatedBar.low,
          close: updatedBar.close,
        });
        lastBarTimeRef.current = updatedBar.time;
      }
    }
  };
  applyLiveTickRef.current = applyLiveTick;

  // 1. Mount TradingView lightweight-charts v5 once and clean up strictly on unmount
  useEffect(() => {
    const el = containerRef.current;
    if (!el) return;

    const chart = createChart(el, {
      layout: {
        background: { type: ColorType.Solid, color: "#0d131f" },
        textColor: "#94a3b8",
        fontFamily: "Inter, ui-sans-serif, system-ui, sans-serif",
      },
      grid: {
        vertLines: { color: "rgba(30, 41, 59, 0.55)" },
        horzLines: { color: "rgba(30, 41, 59, 0.55)" },
      },
      crosshair: {
        vertLine: { color: "#475569", labelBackgroundColor: "#1e293b" },
        horzLine: { color: "#475569", labelBackgroundColor: "#1e293b" },
      },
      rightPriceScale: {
        borderColor: "#1e293b",
        scaleMargins: { top: 0.08, bottom: 0.24 },
      },
      timeScale: {
        borderColor: "#1e293b",
        timeVisible: true,
        secondsVisible: false,
      },
      width: el.clientWidth,
      height: 410,
    });

    // Disable built-in series priceLine/lastValue so our dynamic MARKET priceLine is the sole synced axis badge
    const candleSeries = chart.addSeries(CandlestickSeries, {
      upColor: "#10b981",
      downColor: "#f43f5e",
      borderUpColor: "#10b981",
      borderDownColor: "#f43f5e",
      wickUpColor: "#10b981",
      wickDownColor: "#f43f5e",
      priceLineVisible: false,
      lastValueVisible: false,
    });

    const volSeries = chart.addSeries(HistogramSeries, {
      priceFormat: { type: "volume" },
      priceScaleId: "volume",
      priceLineVisible: false,
      lastValueVisible: false,
    });
    chart.priceScale("volume").applyOptions({
      scaleMargins: { top: 0.8, bottom: 0 },
    });

    const ema20 = chart.addSeries(LineSeries, {
      color: "#38bdf8",
      lineWidth: 1,
      priceLineVisible: false,
      lastValueVisible: false,
    });
    const ema50 = chart.addSeries(LineSeries, {
      color: "#f59e0b",
      lineWidth: 1,
      priceLineVisible: false,
      lastValueVisible: false,
    });

    chartRef.current = chart;
    candleSeriesRef.current = candleSeries;
    volumeSeriesRef.current = volSeries;
    ema20SeriesRef.current = ema20;
    ema50SeriesRef.current = ema50;

    // Trigger backward historical pagination when user scrolls or zooms near left edge
    const onLogicalRangeChange = (range: LogicalRange | null) => {
      if (
        range !== null &&
        range.from < LEFT_SCROLL_TRIGGER_BARS &&
        !loadingOlderRef.current &&
        hasMoreHistoryRef.current &&
        barsRef.current.length > 0
      ) {
        loadOlderCallbackRef.current();
      }
    };
    chart.timeScale().subscribeVisibleLogicalRangeChange(onLogicalRangeChange);

    const ro = new ResizeObserver((entries) => {
      const rect = entries[0]?.contentRect;
      if (rect && rect.width > 0) {
        chart.applyOptions({ width: Math.floor(rect.width) });
      }
    });
    ro.observe(el);

    return () => {
      chart.timeScale().unsubscribeVisibleLogicalRangeChange(onLogicalRangeChange);
      ro.disconnect();
      positionPriceLinesRef.current = [];
      marketPriceLineRef.current = null;
      chart.remove();
      chartRef.current = null;
      candleSeriesRef.current = null;
      volumeSeriesRef.current = null;
      ema20SeriesRef.current = null;
      ema50SeriesRef.current = null;
    };
  }, []);

  // 1b. Sync Dark / Light theme palette dynamically to the TradingView chart
  useEffect(() => {
    const chart = chartRef.current;
    if (!chart) return;
    const isLight = themeMode === "light";
    chart.applyOptions({
      layout: {
        background: { type: ColorType.Solid, color: isLight ? "#ffffff" : "#0d131f" },
        textColor: isLight ? "#334155" : "#94a3b8",
      },
      grid: {
        vertLines: { color: isLight ? "rgba(148, 163, 184, 0.28)" : "rgba(30, 41, 59, 0.55)" },
        horzLines: { color: isLight ? "rgba(148, 163, 184, 0.28)" : "rgba(30, 41, 59, 0.55)" },
      },
      rightPriceScale: { borderColor: isLight ? "#cbd5e1" : "#1e293b" },
      timeScale: { borderColor: isLight ? "#cbd5e1" : "#1e293b" },
    });
  }, [themeMode]);

  // 2. Toggle EMA overlay visibility
  useEffect(() => {
    ema20SeriesRef.current?.applyOptions({ visible: showEma });
    ema50SeriesRef.current?.applyOptions({ visible: showEma });
  }, [showEma]);

  // 3. Draw Entry / SL / TP / Liquidation price lines when viewing an active position
  useEffect(() => {
    const series = candleSeriesRef.current;
    if (!series) return;
    for (const pl of positionPriceLinesRef.current) {
      try {
        series.removePriceLine(pl);
      } catch {
        // ignore already-removed lines
      }
    }
    positionPriceLinesRef.current = [];
    if (!activePosForSymbol) return;

    const lines: IPriceLine[] = [];
    lines.push(
      series.createPriceLine({
        price: activePosForSymbol.entry_price,
        color: "#38bdf8",
        lineWidth: 1,
        lineStyle: LineStyle.Dashed,
        axisLabelVisible: true,
        title: `ENTRY ${activePosForSymbol.side.toUpperCase()}`,
      })
    );
    if (activePosForSymbol.stop_loss > 0) {
      lines.push(
        series.createPriceLine({
          price: activePosForSymbol.stop_loss,
          color: "#f43f5e",
          lineWidth: 2,
          lineStyle: LineStyle.Solid,
          axisLabelVisible: true,
          title: "STOP LOSS",
        })
      );
    }
    if (activePosForSymbol.take_profit && activePosForSymbol.take_profit > 0) {
      lines.push(
        series.createPriceLine({
          price: activePosForSymbol.take_profit,
          color: "#10b981",
          lineWidth: 1,
          lineStyle: LineStyle.Dashed,
          axisLabelVisible: true,
          title: "TAKE PROFIT",
        })
      );
    }
    if (activePosForSymbol.liquidation_price && activePosForSymbol.liquidation_price > 0) {
      lines.push(
        series.createPriceLine({
          price: activePosForSymbol.liquidation_price,
          color: "#f59e0b",
          lineWidth: 1,
          lineStyle: LineStyle.Dotted,
          axisLabelVisible: true,
          title: "EST LIQ",
        })
      );
    }
    positionPriceLinesRef.current = lines;
  }, [activePosForSymbol]);

  // 4a. Safe Binance Demo Futures WebSocket lifecycle (scoped to symbol + marketType only,
  //     so timeframe switches never tear down or recreate the socket).
  useEffect(() => {
    lastWsTickAtRef.current = 0;
    wsConnectedRef.current = false;

    if (marketType !== "usdtm_futures" || typeof WebSocket === "undefined") {
      setFeedStatus("REST FALLBACK");
      setFeedReason("Using 1.8s REST ticker fallback (WebSocket is futures-only)");
      return;
    }

    const ctrl = new DemoMarketWsController({
      maxRetries: 3,
      baseBackoffMs: 2000,
      onMessage: (rawData) => {
        try {
          const msg = JSON.parse(rawData) as { stream?: string; data?: Record<string, unknown> };
          const payload = msg.data ?? (msg as unknown as Record<string, unknown>);
          const stream = msg.stream ?? "";
          if (stream.includes("markPrice") || payload.e === "markPriceUpdate") {
            const mark = Number(payload.p);
            if (Number.isFinite(mark) && mark > 0) {
              lastWsTickAtRef.current = Date.now();
              wsConnectedRef.current = true;
              setFeedReason("Connected to Binance Demo Futures WebSocket");
              applyLiveTickRef.current(mark, null, "LIVE WS", false, "demo_fapi");
            }
          } else if (stream.includes("ticker") || payload.e === "24hrTicker") {
            const last = Number(payload.c);
            const chg = Number(payload.P);
            if (Number.isFinite(chg)) {
              setPriceChangePct(chg);
            }
            if (Number.isFinite(last) && last > 0 && Date.now() - lastWsTickAtRef.current > 1500) {
              lastWsTickAtRef.current = Date.now();
              wsConnectedRef.current = true;
              setFeedReason("Connected to Binance Demo Futures WebSocket");
              applyLiveTickRef.current(last, Number.isFinite(chg) ? chg : null, "LIVE WS", false, "demo_fapi");
            }
          }
        } catch {
          // ignore malformed WS frames
        }
      },
      onStateChange: (wsState: WsConnectionState, reason?: string) => {
        if (wsState === "open") {
          wsConnectedRef.current = true;
          setFeedReason("Connected to Binance Demo Futures WebSocket");
        } else if (wsState === "connecting") {
          wsConnectedRef.current = false;
          setFeedReason("Connecting Binance Demo WebSocket (REST fallback active)...");
        } else {
          wsConnectedRef.current = false;
          setFeedStatus((prev) => (prev === "STALE" ? "STALE" : "REST FALLBACK"));
          setFeedReason(reason || "WebSocket unavailable — using 1.8s REST fallback");
        }
      },
    });
    wsControllerRef.current = ctrl;

    const sLow = symbol.toLowerCase();
    const wsUrl = `wss://fstream.binancefuture.com/stream?streams=${sLow}@markPrice@1s/${sLow}@ticker`;
    ctrl.connect(wsUrl);

    return () => {
      ctrl.dispose();
      if (wsControllerRef.current === ctrl) {
        wsControllerRef.current = null;
      }
      wsConnectedRef.current = false;
    };
  }, [symbol, marketType]);

  // 4b. Candles sync (1000-bar initial + left-scroll endTime pagination) + 1.8s REST Ticker Fallback
  useEffect(() => {
    let cancelled = false;
    const key = `${symbol}:${marketType}:${timeframe}`;
    let candleAbort: AbortController | null = null;
    let olderAbort: AbortController | null = null;
    let tickerAbort: AbortController | null = null;

    // Reset state cleanly on symbol/marketType/timeframe change
    loadedKeyRef.current = "";
    didFitForKeyRef.current = "";
    lastBarTimeRef.current = null;
    ema20LastTimeRef.current = null;
    ema50LastTimeRef.current = null;
    barsRef.current = [];
    loadingOlderRef.current = false;
    hasMoreHistoryRef.current = true;
    lastTickAtRef.current = null;
    candleCloseMsRef.current = null;
    setLoadedCount(0);
    setLoadingOlder(false);
    setHasMoreHistory(true);
    if (!wsConnectedRef.current) {
      setFeedStatus("REST FALLBACK");
    }

    if (marketPriceLineRef.current && candleSeriesRef.current) {
      try {
        candleSeriesRef.current.removePriceLine(marketPriceLineRef.current);
      } catch {
        // ignore
      }
      marketPriceLineRef.current = null;
    }

    // Left-scroll historical pagination (endTime = oldestBarSec * 1000 - 1)
    const loadOlderCandles = async () => {
      if (cancelled || loadingOlderRef.current || !hasMoreHistoryRef.current) return;
      if (loadedKeyRef.current !== key || barsRef.current.length === 0) return;

      const oldestSec = barsRef.current[0].time;
      const endTimeMs = oldestSec * 1000 - 1;
      if (!Number.isFinite(endTimeMs) || endTimeMs <= 0) {
        hasMoreHistoryRef.current = false;
        setHasMoreHistory(false);
        return;
      }

      loadingOlderRef.current = true;
      setLoadingOlder(true);
      olderAbort?.abort();
      const controller = new AbortController();
      olderAbort = controller;
      const reqId = ++olderReqSeqRef.current;

      try {
        const res = await fetchLiveCandles(
          symbol,
          marketType,
          timeframe,
          PAGINATION_CHUNK_LIMIT,
          controller.signal,
          endTimeMs
        );
        if (cancelled || reqId !== olderReqSeqRef.current || loadedKeyRef.current !== key) return;

        const olderRaw = normalizeCandles(res.candles).filter((b) => b.time < oldestSec);
        if (olderRaw.length === 0) {
          hasMoreHistoryRef.current = false;
          setHasMoreHistory(false);
          return;
        }

        const prevLen = barsRef.current.length;
        const prevRange = chartRef.current?.timeScale().getVisibleLogicalRange() ?? null;
        // Merge older bars underneath current bars so live forming ticks always win on overlap
        const merged = mergeCandles(olderRaw, barsRef.current);
        const addedCount = merged.length - prevLen;

        if (addedCount <= 0) {
          hasMoreHistoryRef.current = false;
          setHasMoreHistory(false);
          return;
        }

        // Re-render candles, volume, and EMA 20/50 across ALL loaded candles without resetting zoom!
        renderFullSeries(merged);
        if (prevRange !== null) {
          chartRef.current?.timeScale().setVisibleLogicalRange({
            from: prevRange.from + addedCount,
            to: prevRange.to + addedCount,
          });
        }

        const more = res.has_more !== false && olderRaw.length >= 20;
        hasMoreHistoryRef.current = more;
        setHasMoreHistory(more);
      } catch (e) {
        if (cancelled || reqId !== olderReqSeqRef.current) return;
        if (e instanceof DOMException && e.name === "AbortError") return;
      } finally {
        if (!cancelled && reqId === olderReqSeqRef.current) {
          loadingOlderRef.current = false;
          setLoadingOlder(false);
        }
      }
    };
    loadOlderCallbackRef.current = () => {
      void loadOlderCandles();
    };

    const syncCandles = async (isInitial: boolean) => {
      if (!isInitial && document.hidden) return;
      if (candleAbort) candleAbort.abort();
      const controller = new AbortController();
      candleAbort = controller;
      const reqId = ++candleReqSeqRef.current;

      const reqLimit = isInitial || loadedKeyRef.current !== key ? INITIAL_CANDLE_LIMIT : INCREMENTAL_POLL_LIMIT;

      try {
        const res = await fetchLiveCandles(symbol, marketType, timeframe, reqLimit, controller.signal);
        if (cancelled || reqId !== candleReqSeqRef.current) return;

        setChartError(null);
        setDataSource(res.source || "");
        if (res.candle_close_time_utc) {
          const parsedClose = Date.parse(res.candle_close_time_utc);
          candleCloseMsRef.current = Number.isFinite(parsedClose) ? parsedClose : null;
        }
        setSecondsToClose(res.seconds_to_close);

        const incoming = normalizeCandles(res.candles);
        const cSeries = candleSeriesRef.current;
        const vSeries = volumeSeriesRef.current;
        const e20 = ema20SeriesRef.current;
        const e50 = ema50SeriesRef.current;
        if (!cSeries || !vSeries || !e20 || !e50) return;

        if (!incoming.length) {
          if (isInitial || loadedKeyRef.current !== key) {
            renderFullSeries([]);
            loadedKeyRef.current = key;
            hasMoreHistoryRef.current = false;
            setHasMoreHistory(false);
            setLastPrice(0);
            setFeedStatus("STALE");
          }
          return;
        }

        const prevLastTime = lastBarTimeRef.current;

        // Incremental live update (preserves ALL older paginated history & NEVER calls fitContent!)
        if (!isInitial && loadedKeyRef.current === key && prevLastTime !== null) {
          const updates = selectIncrementalCandles(incoming, prevLastTime);
          if (!updates.length) return;

          const merged = mergeCandles(barsRef.current, updates);
          for (const b of updates) {
            const ts = b.time as UTCTimestamp;
            cSeries.update({
              time: ts,
              open: b.open,
              high: b.high,
              low: b.low,
              close: b.close,
            });
            vSeries.update({
              time: ts,
              value: b.volume,
              color: b.close >= b.open ? "rgba(16, 185, 129, 0.35)" : "rgba(244, 63, 94, 0.35)",
            });
            lastBarTimeRef.current = b.time;
          }
          barsRef.current = merged;
          setLoadedCount(merged.length);

          const latest = merged[merged.length - 1];
          const prev = merged.length > 1 ? merged[merged.length - 2] : latest;

          // Only push candle close to price line if no fresher WS tick arrived in the last 2s
          if (Date.now() - lastWsTickAtRef.current > 2000) {
            const fallbackChg = prev.close > 0 ? ((latest.close - prev.close) / prev.close) * 100 : null;
            applyLiveTick(
              latest.close,
              fallbackChg,
              wsConnectedRef.current ? "LIVE WS" : "REST FALLBACK",
              Boolean(res.stale),
              res.source
            );
          }

          // Recompute EMA 20/50 across ALL loaded candles and push only monotonic trailing updates
          const ema20Vals = computeEma(merged, 20);
          if (ema20Vals.length) {
            if (ema20LastTimeRef.current === null) {
              e20.setData(ema20Vals);
              ema20LastTimeRef.current = Number(ema20Vals[ema20Vals.length - 1].time);
            } else {
              for (const pt of ema20Vals) {
                const ptTime = Number(pt.time);
                if (ptTime >= ema20LastTimeRef.current) {
                  e20.update(pt);
                  ema20LastTimeRef.current = ptTime;
                }
              }
            }
          }

          const ema50Vals = computeEma(merged, 50);
          if (ema50Vals.length) {
            if (ema50LastTimeRef.current === null) {
              e50.setData(ema50Vals);
              ema50LastTimeRef.current = Number(ema50Vals[ema50Vals.length - 1].time);
            } else {
              for (const pt of ema50Vals) {
                const ptTime = Number(pt.time);
                if (ptTime >= ema50LastTimeRef.current) {
                  e50.update(pt);
                  ema50LastTimeRef.current = ptTime;
                }
              }
            }
          }
        } else {
          // Initial 1000-candle full load on mount or symbol/timeframe switch
          renderFullSeries(incoming);
          loadedKeyRef.current = key;
          const more = res.has_more !== false;
          hasMoreHistoryRef.current = more;
          setHasMoreHistory(more);

          const latest = incoming[incoming.length - 1];
          const prev = incoming.length > 1 ? incoming[incoming.length - 2] : latest;
          const fallbackChg = prev.close > 0 ? ((latest.close - prev.close) / prev.close) * 100 : 0;
          applyLiveTick(
            latest.close,
            fallbackChg,
            wsConnectedRef.current ? "LIVE WS" : "REST FALLBACK",
            Boolean(res.stale),
            res.source
          );

          // Call fitContent() ONLY ONCE per symbol/timeframe change so live updates never reset zoom
          if (didFitForKeyRef.current !== key) {
            didFitForKeyRef.current = key;
            chartRef.current?.timeScale().fitContent();
          }
        }
      } catch (e) {
        if (cancelled || reqId !== candleReqSeqRef.current) return;
        if (e instanceof DOMException && e.name === "AbortError") return;
        setChartError(e instanceof Error ? e.message : "Failed to load live candles");
      }
    };

    const pollTicker = async (force = false) => {
      if (!force && document.hidden) return;
      if (!force && wsConnectedRef.current && Date.now() - lastWsTickAtRef.current < 5000) return;

      if (tickerAbort) tickerAbort.abort();
      const controller = new AbortController();
      tickerAbort = controller;
      const reqId = ++tickerReqSeqRef.current;

      try {
        const t = await fetchLiveTicker(symbol, marketType, controller.signal);
        if (cancelled || reqId !== tickerReqSeqRef.current) return;
        const px = t.mark_price > 0 ? t.mark_price : t.last_price;
        if (px > 0) {
          applyLiveTick(px, t.price_change_pct_24h, "REST FALLBACK", Boolean(t.stale), t.source);
        } else if (t.stale) {
          setFeedStatus("STALE");
        }
      } catch (e) {
        if (cancelled || reqId !== tickerReqSeqRef.current) return;
        if (e instanceof DOMException && e.name === "AbortError") return;
      }
    };

    // Initial 1000-bar load + immediate ticker sync
    void syncCandles(true).then(() => {
      if (!cancelled) void pollTicker(true);
    });

    const candleTimer = window.setInterval(() => void syncCandles(false), CANDLE_RESYNC_MS);
    const tickerTimer = window.setInterval(() => void pollTicker(false), TICKER_POLL_MS);
    const watchdogTimer = window.setInterval(() => {
      if (document.hidden) return;
      if (candleCloseMsRef.current !== null) {
        const rem = Math.max(0, Math.floor((candleCloseMsRef.current - Date.now()) / 1000));
        setSecondsToClose(rem);
      } else {
        setSecondsToClose((prev) => (prev !== null && prev > 0 ? prev - 1 : prev));
      }
      const lastTick = lastTickAtRef.current;
      if (lastTick === null || Date.now() - lastTick > STALE_THRESHOLD_MS) {
        setFeedStatus("STALE");
      }
    }, 1000);

    const onVisibilityChange = () => {
      if (!document.hidden && !cancelled) {
        wsControllerRef.current?.resumeIfNeeded();
        void syncCandles(false);
        void pollTicker(true);
      }
    };
    document.addEventListener("visibilitychange", onVisibilityChange);

    return () => {
      cancelled = true;
      candleAbort?.abort();
      olderAbort?.abort();
      tickerAbort?.abort();
      loadOlderCallbackRef.current = () => {};
      window.clearInterval(candleTimer);
      window.clearInterval(tickerTimer);
      window.clearInterval(watchdogTimer);
      document.removeEventListener("visibilitychange", onVisibilityChange);
    };
  }, [symbol, marketType, timeframe]);

  const feedBadgeClass =
    feedStatus === "LIVE WS" ? "ok" : feedStatus === "REST FALLBACK" ? "warn" : "danger";

  return (
    <section className="panel chart-panel">
      <div className="chart-toolbar">
        <div className="chart-symbol-group">
          <div className="symbol-picker-wrap">
            <button
              type="button"
              className="symbol-picker-btn"
              onClick={() => setPickerOpen((o) => !o)}
            >
              <span className="symbol-name">{symbol}</span>
              <span className="market-chip">
                {marketType === "spot" ? "SPOT" : marketType === "mt5_demo" ? "MT5" : "PERP"}
              </span>
              <span className="caret">▾</span>
            </button>
            {pickerOpen && (
              <div className="symbol-dropdown">
                <input
                  className="symbol-search-input"
                  placeholder="Search any USDT-M coin (e.g. SOL, ETH, XRP)..."
                  value={searchQuery}
                  onChange={(e) => setSearchQuery(e.target.value)}
                  autoFocus
                />
                <div className="symbol-dropdown-list">
                  {filteredOptions.map((opt) => (
                    <button
                      key={`${opt.symbol}:${opt.marketType}`}
                      type="button"
                      className={`symbol-option ${
                        opt.symbol === symbol && opt.marketType === marketType ? "active" : ""
                      }`}
                      onClick={() => {
                        onSelectSymbol(opt.symbol, opt.marketType);
                        setPickerOpen(false);
                        setSearchQuery("");
                      }}
                    >
                      <span>{opt.label}</span>
                      {opt.sub && <span className="option-tag">{opt.sub}</span>}
                    </button>
                  ))}
                  {filteredOptions.length === 0 && (
                    <div className="dropdown-empty">No matching symbol</div>
                  )}
                </div>
              </div>
            )}
          </div>

          <div className="live-price-readout tabular">
            <span className="live-price-val">
              ${formatPrice(lastPrice)}
            </span>
            <span className={`live-price-chg ${priceChangePct >= 0 ? "pos" : "neg"}`}>
              {priceChangePct >= 0 ? "+" : ""}
              {priceChangePct.toFixed(2)}%
            </span>
            <span
              className={`pill ${feedBadgeClass}`}
              title={`${feedReason} (${dataSource || "demo"})${feedStatus === "STALE" ? " — last tick > 15s old" : ""}`}
            >
              {feedStatus}
            </span>
            <span className="countdown-pill" title="Time until current forming candle closes">
              Close {formatCountdown(secondsToClose)}
            </span>
          </div>
        </div>

        <div className="chart-controls">
          <div className="segmented">
            {(["15m", "30m", "1h", "4h"] as const).map((tf) => (
              <button
                key={tf}
                type="button"
                className={timeframe === tf ? "seg-btn active" : "seg-btn"}
                onClick={() => setTimeframe(tf)}
              >
                {tf}
              </button>
            ))}
          </div>
          <button
            type="button"
            className={`btn-ghost ${showEma ? "active-toggle" : ""}`}
            onClick={() => setShowEma((v) => !v)}
          >
            EMA 20/50
          </button>
        </div>
      </div>

      <div className="quick-pills-row">
        {quickPills.map((p) => {
          const isActive = p.symbol === symbol && p.marketType === marketType;
          return (
            <button
              key={`${p.symbol}:${p.marketType}`}
              type="button"
              className={`quick-pill ${isActive ? "active" : ""}`}
              onClick={() => onSelectSymbol(p.symbol, p.marketType)}
            >
              {p.symbol}
              {p.tag && <span className={`pill-tag ${p.tag.toLowerCase()}`}>{p.tag}</span>}
            </button>
          );
        })}
        <span className="position-overlay-badge tabular">
          {loadingOlder
            ? `Loading older… (${loadedCount.toLocaleString()} bars)`
            : hasMoreHistory
            ? `${loadedCount.toLocaleString()} bars (scroll left for more)`
            : `Full history (${loadedCount.toLocaleString()} bars)`}{" "}
          · <strong style={{ color: "var(--primary)" }}>MARKET</strong>
          {activePosForSymbol
            ? ` · Entry / SL / ${activePosForSymbol.take_profit ? "TP / " : ""}Liq`
            : ""}
        </span>
      </div>

      {chartError && <div className="inline-warn">{chartError}</div>}
      <div ref={containerRef} className="chart-canvas" />
    </section>
  );
}
