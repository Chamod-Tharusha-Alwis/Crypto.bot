import type { LiveCandleBar } from "../api";

/** Coerce any raw timestamp (UTC seconds, milliseconds, numeric/ISO string) to integer UTC seconds. */
export function toUtcSeconds(raw: unknown): number | null {
  if (typeof raw === "number") {
    if (!Number.isFinite(raw) || raw <= 0) return null;
    return Math.floor(raw > 1e12 ? raw / 1000 : raw);
  }
  if (typeof raw === "string" && raw.trim() !== "") {
    const asNum = Number(raw);
    if (Number.isFinite(asNum) && asNum > 0) {
      return Math.floor(asNum > 1e12 ? asNum / 1000 : asNum);
    }
    const parsed = Date.parse(raw);
    if (Number.isFinite(parsed) && parsed > 0) {
      return Math.floor(parsed / 1000);
    }
  }
  return null;
}

/** Normalize candles to finite numeric UTC seconds, deduplicated by timestamp (latest wins) and sorted ascending. */
export function normalizeCandles(rawBars: LiveCandleBar[] | null | undefined): LiveCandleBar[] {
  if (!Array.isArray(rawBars) || rawBars.length === 0) return [];
  const byTime = new Map<number, LiveCandleBar>();
  for (const b of rawBars) {
    if (!b || typeof b !== "object") continue;
    const t = toUtcSeconds((b as unknown as { time: unknown }).time);
    const open = Number(b.open);
    const high = Number(b.high);
    const low = Number(b.low);
    const close = Number(b.close);
    const volume = Number(b.volume ?? 0);
    if (
      t === null ||
      !Number.isFinite(open) ||
      !Number.isFinite(high) ||
      !Number.isFinite(low) ||
      !Number.isFinite(close) ||
      !Number.isFinite(volume)
    ) {
      continue;
    }
    byTime.set(t, {
      time: t,
      open,
      high,
      low,
      close,
      volume,
      is_closed: Boolean(b.is_closed),
    });
  }
  return Array.from(byTime.values()).sort((a, b) => a.time - b.time);
}

/** Return only bars with `time >= lastTime` in strictly ascending order; returns [] if payload is older/stale. */
export function selectIncrementalCandles(
  sortedBars: LiveCandleBar[],
  lastTime: number
): LiveCandleBar[] {
  if (!sortedBars.length || !Number.isFinite(lastTime)) return [];
  const latest = sortedBars[sortedBars.length - 1];
  if (latest.time < lastTime) return [];
  return sortedBars.filter((b) => b.time >= lastTime);
}

/** Merge two candle arrays, deduplicating by UTC second (second array wins on collision) and sorting ascending. */
export function mergeCandles(
  baseBars: LiveCandleBar[],
  overrideBars: LiveCandleBar[]
): LiveCandleBar[] {
  const byTime = new Map<number, LiveCandleBar>();
  for (const b of normalizeCandles(baseBars)) {
    byTime.set(b.time, b);
  }
  for (const b of normalizeCandles(overrideBars)) {
    byTime.set(b.time, b);
  }
  return Array.from(byTime.values()).sort((a, b) => a.time - b.time);
}
