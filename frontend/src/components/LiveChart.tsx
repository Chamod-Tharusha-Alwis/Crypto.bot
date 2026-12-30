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
  type UTCTimestamp,
  createChart,
} from "lightweight-charts";
import {
  type LiveCandleBar,
  type LivePosition,
  type MarketSymbolItem,
  fetchLiveCandles,
} from "../api";
import { normalizeCandles, selectIncrementalCandles } from "./chartUtils";

interface LiveChartProps {
  symbol: string;
  marketType: string;
  onSelectSymbol: (symbol: string, marketType: string) => void;
  activePositions: LivePosition[];
  marketSymbols: MarketSymbolItem[];
  topPickSymbols: string[];
}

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
  const [timeframe, setTimeframe] = useState<"15m" | "30m" | "1h" | "4h">("30m");
  const [showEma, setShowEma] = useState(true);
  const [searchQuery, setSearchQuery] = useState("");
  const [pickerOpen, setPickerOpen] = useState(false);
  const [lastPrice, setLastPrice] = useState<number>(0);
  const [priceChangePct, setPriceChangePct] = useState<number>(0);
  const [secondsToClose, setSecondsToClose] = useState<number | null>(null);
  const [chartError, setChartError] = useState<string | null>(null);

  const containerRef = useRef<HTMLDivElement | null>(null);
  const chartRef = useRef<IChartApi | null>(null);
  const candleSeriesRef = useRef<ISeriesApi<"Candlestick"> | null>(null);
  const volumeSeriesRef = useRef<ISeriesApi<"Histogram"> | null>(null);
  const ema20SeriesRef = useRef<ISeriesApi<"Line"> | null>(null);
  const ema50SeriesRef = useRef<ISeriesApi<"Line"> | null>(null);
  const priceLinesRef = useRef<IPriceLine[]>([]);
  const barsRef = useRef<LiveCandleBar[]>([]);
  const loadedKeyRef = useRef<string>("");
  const lastBarTimeRef = useRef<number | null>(null);
  const ema20LastTimeRef = useRef<number | null>(null);
  const ema50LastTimeRef = useRef<number | null>(null);
  const requestSeqRef = useRef<number>(0);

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

    const candleSeries = chart.addSeries(CandlestickSeries, {
      upColor: "#10b981",
      downColor: "#f43f5e",
      borderUpColor: "#10b981",
      borderDownColor: "#f43f5e",
      wickUpColor: "#10b981",
      wickDownColor: "#f43f5e",
    });

    const volSeries = chart.addSeries(HistogramSeries, {
      priceFormat: { type: "volume" },
      priceScaleId: "volume",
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

    const ro = new ResizeObserver((entries) => {
      const rect = entries[0]?.contentRect;
      if (rect && rect.width > 0) {
        chart.applyOptions({ width: Math.floor(rect.width) });
      }
    });
    ro.observe(el);

    return () => {
      ro.disconnect();
      priceLinesRef.current = [];
      chart.remove();
      chartRef.current = null;
      candleSeriesRef.current = null;
      volumeSeriesRef.current = null;
      ema20SeriesRef.current = null;
      ema50SeriesRef.current = null;
    };
  }, []);

  // 2. Toggle EMA overlay visibility
  useEffect(() => {
    ema20SeriesRef.current?.applyOptions({ visible: showEma });
    ema50SeriesRef.current?.applyOptions({ visible: showEma });
  }, [showEma]);

  // 3. Draw Entry / SL / TP / Liquidation price lines when viewing an active position
  useEffect(() => {
    const series = candleSeriesRef.current;
    if (!series) return;
    for (const pl of priceLinesRef.current) {
      try {
        series.removePriceLine(pl);
      } catch {
        // ignore already-removed lines
      }
    }
    priceLinesRef.current = [];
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
    priceLinesRef.current = lines;
  }, [activePosForSymbol]);

  // 4. Fetch initial bars & poll live forming candle every 4s (paused when tab is hidden)
  useEffect(() => {
    let cancelled = false;
    const key = `${symbol}:${marketType}:${timeframe}`;
    let activeAbort: AbortController | null = null;

    // Reset loaded key & last timestamps immediately when symbol/marketType/timeframe changes
    // so the next response ALWAYS reloads cleanly with setData (never incremental update across series).
    loadedKeyRef.current = "";
    lastBarTimeRef.current = null;
    ema20LastTimeRef.current = null;
    ema50LastTimeRef.current = null;
    barsRef.current = [];

    const syncCandles = async (isInitial: boolean) => {
      if (!isInitial && document.hidden) return;
      if (activeAbort) {
        activeAbort.abort();
      }
      const controller = new AbortController();
      activeAbort = controller;
      const reqId = ++requestSeqRef.current;

      try {
        const res = await fetchLiveCandles(symbol, marketType, timeframe, 200, controller.signal);
        // Ignore stale or superseded responses cleanly
        if (cancelled || reqId !== requestSeqRef.current) return;

        setChartError(null);
        setSecondsToClose(res.seconds_to_close);

        // Normalize strictly to numeric UTC seconds, sorted ascending & deduplicated
        const bars = normalizeCandles(res.candles);
        const cSeries = candleSeriesRef.current;
        const vSeries = volumeSeriesRef.current;
        const e20 = ema20SeriesRef.current;
        const e50 = ema50SeriesRef.current;
        if (!cSeries || !vSeries || !e20 || !e50) return;

        if (!bars.length) {
          barsRef.current = [];
          lastBarTimeRef.current = null;
          ema20LastTimeRef.current = null;
          ema50LastTimeRef.current = null;
          loadedKeyRef.current = key;
          cSeries.setData([]);
          vSeries.setData([]);
          e20.setData([]);
          e50.setData([]);
          setLastPrice(0);
          return;
        }

        const latest = bars[bars.length - 1];
        const prev = bars.length > 1 ? bars[bars.length - 2] : latest;
        const prevLastTime = lastBarTimeRef.current;

        // Same symbol/timeframe already loaded: apply flicker-free incremental update ONLY for bars >= lastTime
        if (!isInitial && loadedKeyRef.current === key && prevLastTime !== null) {
          // Strictly ignore older/stale payloads
          if (latest.time < prevLastTime) return;

          const updates = selectIncrementalCandles(bars, prevLastTime);
          if (!updates.length) return;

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

          barsRef.current = bars;
          setLastPrice(latest.close);
          setPriceChangePct(prev.close > 0 ? ((latest.close - prev.close) / prev.close) * 100 : 0);

          const ema20Vals = computeEma(bars, 20);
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

          const ema50Vals = computeEma(bars, 50);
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
          // Full reload with setData on initial mount or symbol/timeframe switch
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
          lastBarTimeRef.current = latest.time;
          ema20LastTimeRef.current = ema20Vals.length ? Number(ema20Vals[ema20Vals.length - 1].time) : null;
          ema50LastTimeRef.current = ema50Vals.length ? Number(ema50Vals[ema50Vals.length - 1].time) : null;
          loadedKeyRef.current = key;
          setLastPrice(latest.close);
          setPriceChangePct(prev.close > 0 ? ((latest.close - prev.close) / prev.close) * 100 : 0);
          chartRef.current?.timeScale().fitContent();
        }
      } catch (e) {
        if (cancelled || reqId !== requestSeqRef.current) return;
        if (e instanceof DOMException && e.name === "AbortError") return;
        setChartError(e instanceof Error ? e.message : "Failed to load live candles");
      }
    };

    void syncCandles(true);
    const pollTimer = window.setInterval(() => void syncCandles(false), 4000);
    const tickTimer = window.setInterval(() => {
      if (!document.hidden) {
        setSecondsToClose((prev) => (prev !== null && prev > 0 ? prev - 1 : prev));
      }
    }, 1000);

    return () => {
      cancelled = true;
      activeAbort?.abort();
      window.clearInterval(pollTimer);
      window.clearInterval(tickTimer);
    };
  }, [symbol, marketType, timeframe]);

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
            <span className="live-price-val">${formatPrice(lastPrice)}</span>
            <span className={`live-price-chg ${priceChangePct >= 0 ? "pos" : "neg"}`}>
              {priceChangePct >= 0 ? "+" : ""}
              {priceChangePct.toFixed(2)}%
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
        {activePosForSymbol && (
          <span className="position-overlay-badge">
            Overlay: Entry / SL / {activePosForSymbol.take_profit ? "TP / " : ""}Liq active
          </span>
        )}
      </div>

      {chartError && <div className="inline-warn">{chartError}</div>}
      <div ref={containerRef} className="chart-canvas" />
    </section>
  );
}
