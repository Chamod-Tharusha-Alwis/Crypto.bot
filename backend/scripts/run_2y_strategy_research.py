"""Master Prompt v3 — Section 4: 2-Year Real Public Binance Strategy Research.

Read-only historical research script (ZERO API keys, ZERO order placement, Demo/Real execution untouched).
Fetches >= 2 full years of real public Binance market data (1h and 4h) + real 8h funding rates for
5 liquid coins (BTCUSDT, ETHUSDT, SOLUSDT, BNBUSDT, XRPUSDT), evaluates all 8 platform strategies
plus 4 lower-turnover variants using the exact platform BacktestConfig (fees, spread, slippage,
8h funding, isolated liquidation, 1% risk/trade, 3% daily loss limit), applies strict multiple-testing
correction (Deflated Sharpe across ALL variants tried), and reserves the final 20% as a LOCKED
holdout evaluated AT MOST ONCE on the single top OOS-passing candidate (if any).

Outputs exact, unedited real results to RESEARCH.md.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import math
from pathlib import Path
import sys
import time
from typing import Any

# Ensure /app (Docker) or backend/ is importable when invoked as a standalone script
_backend_dir = Path(__file__).resolve().parents[1]
for _p in ("/app", str(_backend_dir)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import httpx
import numpy as np
import pandas as pd

from app.backtest.engine import BacktestConfig, run_backtest
from app.safety import MARKET_TYPE_FUTURES
from app.strategies.base import BaseStrategy, discover_strategies
from app.strategies.lab import compute_deflated_sharpe


COINS = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT"]
TIMEFRAMES = ["4h", "1h"]
LOOKBACK_DAYS = 790  # ~26 months (> 2 full years)
LOCKED_HOLDOUT_FRAC = 0.20
MIN_OOS_TRADES = 30
MIN_DEFLATED_SHARPE = 0.30
MAX_RAW_SHARPE = 4.0
MAX_DRAWDOWN = 0.25


# --- Lower-turnover research variants (evaluated alongside the 8 built-in strategies) ---

class SlowEmaTrendStrategy(BaseStrategy):
    name = "ema_50_200_trend"
    version = "1.0.0"
    category = "trend_low_turnover"
    description = "Slow EMA(50/200) trend filter with 2x ATR deadband to cut churn."

    def generate_signals(
        self, candles_df: pd.DataFrame, funding_df: pd.DataFrame | None = None
    ) -> pd.Series:
        close = candles_df["close"].astype(float)
        ema_fast = close.ewm(span=50, adjust=False).mean()
        ema_slow = close.ewm(span=200, adjust=False).mean()
        spread = (ema_fast - ema_slow) / close.replace(0, np.nan)
        sig = pd.Series(0, index=candles_df.index, dtype=int)
        sig[spread > 0.005] = 1
        sig[spread < -0.005] = -1
        sig.iloc[:200] = 0
        return sig


class TurtleDonchian55Strategy(BaseStrategy):
    name = "donchian_55_20_turtle"
    version = "1.0.0"
    category = "trend_low_turnover"
    description = "Classic Turtle breakout: 55-bar channel entry, 20-bar channel exit."

    def generate_signals(
        self, candles_df: pd.DataFrame, funding_df: pd.DataFrame | None = None
    ) -> pd.Series:
        high = candles_df["high"].astype(float)
        low = candles_df["low"].astype(float)
        close = candles_df["close"].astype(float)
        hi55 = high.shift(1).rolling(55).max()
        lo55 = low.shift(1).rolling(55).min()
        hi20 = high.shift(1).rolling(20).max()
        lo20 = low.shift(1).rolling(20).min()
        pos = 0
        out = np.zeros(len(candles_df), dtype=int)
        for i in range(56, len(candles_df)):
            c = float(close.iloc[i])
            if pos == 0:
                if c > float(hi55.iloc[i]):
                    pos = 1
                elif c < float(lo55.iloc[i]):
                    pos = -1
            elif pos == 1 and c < float(lo20.iloc[i]):
                pos = 0
            elif pos == -1 and c > float(hi20.iloc[i]):
                pos = 0
            out[i] = pos
        return pd.Series(out, index=candles_df.index, dtype=int)


class LowTurnoverMomentumStrategy(BaseStrategy):
    name = "momentum_72_240_filtered"
    version = "1.0.0"
    category = "momentum_low_turnover"
    description = "Time-series momentum over 72 bars aligned with 240-bar trend & vol cap."

    def generate_signals(
        self, candles_df: pd.DataFrame, funding_df: pd.DataFrame | None = None
    ) -> pd.Series:
        close = candles_df["close"].astype(float)
        ret_med = close.pct_change(72)
        ret_long = close.pct_change(240)
        vol = close.pct_change().rolling(48).std()
        vol_med = vol.rolling(240).median()
        sig = pd.Series(0, index=candles_df.index, dtype=int)
        calm = vol <= (vol_med * 1.8)
        sig[(ret_med > 0.03) & (ret_long > 0.0) & calm] = 1
        sig[(ret_med < -0.03) & (ret_long < 0.0) & calm] = -1
        sig.iloc[:245] = 0
        return sig


class CarryTrendComboStrategy(BaseStrategy):
    name = "carry_trend_low_turnover"
    version = "1.0.0"
    category = "funding_trend_low_turnover"
    description = "Trend EMA(30/120) confirmed by non-crowded 8h funding rate."

    def generate_signals(
        self, candles_df: pd.DataFrame, funding_df: pd.DataFrame | None = None
    ) -> pd.Series:
        close = candles_df["close"].astype(float)
        ema_fast = close.ewm(span=30, adjust=False).mean()
        ema_slow = close.ewm(span=120, adjust=False).mean()
        sig = pd.Series(0, index=candles_df.index, dtype=int)

        if funding_df is not None and not funding_df.empty:
            f = funding_df.sort_values("funding_time")[["funding_time", "funding_rate"]].copy()
            c = pd.DataFrame({"open_time": candles_df["open_time"]})
            merged = pd.merge_asof(
                c.sort_values("open_time"),
                f,
                left_on="open_time",
                right_on="funding_time",
                direction="backward",
            )
            fr = merged["funding_rate"].fillna(0.0).to_numpy()
        else:
            fr = np.zeros(len(candles_df))

        fr_s = pd.Series(fr, index=candles_df.index)
        # Go long in uptrend ONLY when funding isn't excessively crowded (> 4 bps/8h)
        sig[(ema_fast > ema_slow * 1.003) & (fr_s < 0.0004)] = 1
        # Go short in downtrend ONLY when funding isn't deeply negative (< -4 bps/8h)
        sig[(ema_fast < ema_slow * 0.997) & (fr_s > -0.0004)] = -1
        sig.iloc[:125] = 0
        return sig


def fetch_public_binance_klines(
    client: httpx.Client,
    symbol: str,
    timeframe: str,
    start_ms: int,
    end_ms: int,
) -> tuple[pd.DataFrame, str]:
    """Fetch real public historical OHLCV from Binance Futures (or data-api.binance.vision fallback)."""
    endpoints = [
        ("fapi_public", "https://fapi.binance.com/fapi/v1/klines", 1500),
        ("data_api_spot_public", "https://data-api.binance.vision/api/v3/klines", 1000),
    ]
    tf_ms = {"1h": 3_600_000, "4h": 14_400_000}[timeframe]

    for source_name, url, page_limit in endpoints:
        rows: list[list[Any]] = []
        cursor = start_ms
        failed = False
        while cursor < end_ms:
            try:
                r = client.get(
                    url,
                    params={
                        "symbol": symbol,
                        "interval": timeframe,
                        "startTime": cursor,
                        "endTime": end_ms,
                        "limit": page_limit,
                    },
                    timeout=20.0,
                )
                if r.status_code != 200:
                    failed = True
                    break
                batch = r.json()
                if not isinstance(batch, list) or not batch:
                    break
                rows.extend(batch)
                last_open = int(batch[-1][0])
                next_cursor = last_open + tf_ms
                if next_cursor <= cursor:
                    break
                cursor = next_cursor
                if len(batch) < page_limit:
                    break
                time.sleep(0.05)
            except Exception:
                failed = True
                break

        if not failed and len(rows) >= 500:
            df = pd.DataFrame(
                [
                    {
                        "open_time": datetime.fromtimestamp(int(b[0]) / 1000.0, tz=timezone.utc),
                        "close_time": datetime.fromtimestamp(int(b[6]) / 1000.0, tz=timezone.utc),
                        "open": float(b[1]),
                        "high": float(b[2]),
                        "low": float(b[3]),
                        "close": float(b[4]),
                        "volume": float(b[5]),
                    }
                    for b in rows
                ]
            )
            df = df.drop_duplicates(subset=["open_time"]).sort_values("open_time").reset_index(drop=True)
            # Keep strictly closed candles
            now_utc = datetime.now(timezone.utc)
            df = df[df["close_time"] <= now_utc].reset_index(drop=True)
            return df, source_name

    raise RuntimeError(f"Could not fetch real public Binance klines for {symbol} {timeframe}")


def fetch_public_binance_funding(
    client: httpx.Client,
    symbol: str,
    start_ms: int,
    end_ms: int,
) -> tuple[pd.DataFrame | None, str]:
    """Fetch real public 8h funding rate history from fapi.binance.com."""
    url = "https://fapi.binance.com/fapi/v1/fundingRate"
    rows: list[dict[str, Any]] = []
    cursor = start_ms
    while cursor < end_ms:
        try:
            r = client.get(
                url,
                params={"symbol": symbol, "startTime": cursor, "endTime": end_ms, "limit": 1000},
                timeout=20.0,
            )
            if r.status_code != 200:
                return None, f"default_1bp_8h (HTTP {r.status_code})"
            batch = r.json()
            if not isinstance(batch, list) or not batch:
                break
            rows.extend(batch)
            last_ts = int(batch[-1]["fundingTime"])
            if last_ts + 1 <= cursor:
                break
            cursor = last_ts + 1
            if len(batch) < 1000:
                break
            time.sleep(0.05)
        except Exception as exc:
            return None, f"default_1bp_8h ({type(exc).__name__})"

    if not rows:
        return None, "default_1bp_8h (empty)"
    fdf = pd.DataFrame(
        [
            {
                "funding_time": datetime.fromtimestamp(int(x["fundingTime"]) / 1000.0, tz=timezone.utc),
                "funding_rate": float(x["fundingRate"]),
            }
            for x in rows
        ]
    )
    fdf = fdf.drop_duplicates(subset=["funding_time"]).sort_values("funding_time").reset_index(drop=True)
    return fdf, f"real_binance_fapi ({len(fdf)} 8h prints)"


def main() -> None:
    end_dt = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    start_dt = end_dt - timedelta(days=LOOKBACK_DAYS)
    start_ms = int(start_dt.timestamp() * 1000)
    end_ms = int(end_dt.timestamp() * 1000)

    # All 8 built-in strategies + 4 lower-turnover variants = 12 strategy variants
    all_strats: dict[str, BaseStrategy] = dict(discover_strategies())
    for extra in [
        SlowEmaTrendStrategy(),
        TurtleDonchian55Strategy(),
        LowTurnoverMomentumStrategy(),
        CarryTrendComboStrategy(),
    ]:
        all_strats[extra.name] = extra

    total_variants_tried = len(all_strats) * len(TIMEFRAMES) * len(COINS)
    print(
        f"Fetching >=2y ({LOOKBACK_DAYS}d) real public Binance data for {COINS} x {TIMEFRAMES} "
        f"| {len(all_strats)} strategies => {total_variants_tried} total variants...",
        flush=True,
    )

    datasets: dict[tuple[str, str], pd.DataFrame] = {}
    data_sources: dict[tuple[str, str], str] = {}
    funding_map: dict[str, pd.DataFrame | None] = {}
    funding_sources: dict[str, str] = {}

    with httpx.Client(headers={"User-Agent": "AegisQuant-Research/1.0"}) as client:
        for sym in COINS:
            fdf, fsrc = fetch_public_binance_funding(client, sym, start_ms, end_ms)
            funding_map[sym] = fdf
            funding_sources[sym] = fsrc
            for tf in TIMEFRAMES:
                df, src = fetch_public_binance_klines(client, sym, tf, start_ms, end_ms)
                datasets[(sym, tf)] = df
                data_sources[(sym, tf)] = src
                print(
                    f"  Loaded {sym} {tf}: {len(df)} closed bars "
                    f"({df['open_time'].iloc[0].date()} -> {df['open_time'].iloc[-1].date()}) "
                    f"[{src} | funding={fsrc}]",
                    flush=True,
                )

    # Evaluate every (strategy, timeframe, coin) strictly on the FIRST 80% (walk-forward/discovery)!
    # The final 20% + purge gap stays LOCKED and UNTOUCHED until after screening.
    variant_rows: list[dict[str, Any]] = []
    locked_splits: dict[tuple[str, str], tuple[pd.DataFrame, pd.DataFrame]] = {}

    for sym in COINS:
        for tf in TIMEFRAMES:
            df = datasets[(sym, tf)]
            purge_bars = 48 if tf == "1h" else 12
            holdout_n = int(len(df) * LOCKED_HOLDOUT_FRAC)
            wf_end = len(df) - holdout_n - purge_bars
            wf_df = df.iloc[:wf_end].reset_index(drop=True)
            locked_df = df.iloc[wf_end + purge_bars :].reset_index(drop=True)
            locked_splits[(sym, tf)] = (wf_df, locked_df)

            cfg = BacktestConfig(
                symbol=sym,
                market_type=MARKET_TYPE_FUTURES,
                timeframe=tf,
                leverage=2,
                fee_rate=0.0005,      # 5 bps taker/side = 10 bps RT
                spread_bps=2.0,       # 2 bps full spread
                slippage_bps=3.0,     # 3 bps slippage/side
                risk_per_trade_pct=0.01,
                daily_loss_limit_pct=0.03,
            )
            fdf = funding_map[sym]

            for sname, strat in all_strats.items():
                sigs = strat.generate_signals(wf_df, funding_df=fdf)
                bt = run_backtest(wf_df, sigs, config=cfg, funding_df=fdf).summary_dict()
                raw_sharpe = float(bt.get("annualized_sharpe", 0.0) or 0.0)
                deflated_sharpe = compute_deflated_sharpe(raw_sharpe, total_variants_tried)
                ret = float(bt.get("total_return_pct", 0.0) or 0.0)
                dd = float(bt.get("max_drawdown_pct", 0.0) or 0.0)
                pf = float(bt.get("profit_factor", 0.0) or 0.0)
                trades = int(bt.get("total_trades", 0) or 0)
                wr = float(bt.get("win_rate", 0.0) or 0.0)
                fees = float(bt.get("total_fees", 0.0) or 0.0)
                funding_paid = float(bt.get("total_funding_paid", 0.0) or 0.0)

                reasons: list[str] = []
                if ret <= 0.0:
                    reasons.append(f"net return {ret:.2%} <= 0")
                if trades < MIN_OOS_TRADES:
                    reasons.append(f"low trades ({trades} < {MIN_OOS_TRADES}; needs more history)")
                if deflated_sharpe <= MIN_DEFLATED_SHARPE:
                    reasons.append(
                        f"deflated Sharpe {deflated_sharpe:.2f} <= {MIN_DEFLATED_SHARPE:.2f} "
                        f"(raw {raw_sharpe:.2f}, N={total_variants_tried})"
                    )
                if raw_sharpe > MAX_RAW_SHARPE:
                    reasons.append(f"audit cap raw Sharpe {raw_sharpe:.2f} > {MAX_RAW_SHARPE:.1f}")
                if dd > MAX_DRAWDOWN:
                    reasons.append(f"max DD {dd:.2%} > {MAX_DRAWDOWN:.0%}")

                variant_rows.append(
                    {
                        "strategy": sname,
                        "category": strat.category,
                        "timeframe": tf,
                        "symbol": sym,
                        "wf_bars": len(wf_df),
                        "wf_start": str(wf_df["open_time"].iloc[0].date()),
                        "wf_end": str(wf_df["open_time"].iloc[-1].date()),
                        "trades": trades,
                        "win_rate": round(wr, 4),
                        "net_return_pct": round(ret, 6),
                        "profit_factor": round(pf, 4),
                        "raw_sharpe": round(raw_sharpe, 4),
                        "deflated_sharpe": round(deflated_sharpe, 4),
                        "max_dd_pct": round(dd, 6),
                        "fees_usdt": round(fees, 2),
                        "funding_usdt": round(funding_paid, 2),
                        "passed_wf_gate": len(reasons) == 0,
                        "reject_reasons": reasons,
                    }
                )

    # Aggregate portfolio summary across the 5 liquid coins for each (strategy, timeframe)
    portfolio_rows: list[dict[str, Any]] = []
    n_portfolios = len(all_strats) * len(TIMEFRAMES)
    for sname in all_strats:
        for tf in TIMEFRAMES:
            sub = [r for r in variant_rows if r["strategy"] == sname and r["timeframe"] == tf]
            mean_ret = float(np.mean([r["net_return_pct"] for r in sub]))
            mean_raw_sharpe = float(np.mean([r["raw_sharpe"] for r in sub]))
            # Correct for total variants tried (all 120 variants across strategies x timeframes x coins)
            port_deflated = compute_deflated_sharpe(mean_raw_sharpe, total_variants_tried)
            total_tr = int(sum(r["trades"] for r in sub))
            worst_dd = float(max(r["max_dd_pct"] for r in sub))
            mean_pf = float(np.mean([r["profit_factor"] for r in sub]))
            coins_pos = sum(1 for r in sub if r["net_return_pct"] > 0)

            reasons = []
            if mean_ret <= 0.0:
                reasons.append(f"mean net return {mean_ret:.2%} <= 0")
            if total_tr < MIN_OOS_TRADES * 2:
                reasons.append(f"total portfolio trades {total_tr} < {MIN_OOS_TRADES * 2}")
            if port_deflated <= MIN_DEFLATED_SHARPE:
                reasons.append(
                    f"deflated Sharpe {port_deflated:.2f} <= {MIN_DEFLATED_SHARPE:.2f} "
                    f"(raw {mean_raw_sharpe:.2f}, N={total_variants_tried})"
                )
            if worst_dd > MAX_DRAWDOWN:
                reasons.append(f"worst coin DD {worst_dd:.2%} > {MAX_DRAWDOWN:.0%}")
            if coins_pos < 3:
                reasons.append(f"only {coins_pos}/5 coins profitable")

            portfolio_rows.append(
                {
                    "strategy": sname,
                    "timeframe": tf,
                    "total_trades": total_tr,
                    "coins_profitable": coins_pos,
                    "mean_net_return_pct": round(mean_ret, 6),
                    "mean_profit_factor": round(mean_pf, 4),
                    "mean_raw_sharpe": round(mean_raw_sharpe, 4),
                    "deflated_sharpe": round(port_deflated, 4),
                    "worst_coin_dd_pct": round(worst_dd, 6),
                    "passed_wf_gate": len(reasons) == 0,
                    "reject_reasons": reasons,
                }
            )

    portfolio_rows.sort(
        key=lambda r: (r["passed_wf_gate"], r["deflated_sharpe"], r["mean_net_return_pct"]),
        reverse=True,
    )

    # Evaluate ONLY the single top OOS-passing portfolio candidate ONCE on the LOCKED final 20% holdout!
    top_passing_port = next((r for r in portfolio_rows if r["passed_wf_gate"]), None)
    holdout_eval: dict[str, Any] | None = None
    final_verdict = "NO STRATEGY PASSED"

    if top_passing_port is not None:
        sname = top_passing_port["strategy"]
        tf = top_passing_port["timeframe"]
        strat = all_strats[sname]
        per_coin_ho: list[dict[str, Any]] = []
        for sym in COINS:
            _wf_df, locked_df = locked_splits[(sym, tf)]
            cfg = BacktestConfig(
                symbol=sym,
                market_type=MARKET_TYPE_FUTURES,
                timeframe=tf,
                leverage=2,
                fee_rate=0.0005,
                spread_bps=2.0,
                slippage_bps=3.0,
                risk_per_trade_pct=0.01,
                daily_loss_limit_pct=0.03,
            )
            sigs = strat.generate_signals(locked_df, funding_df=funding_map[sym])
            bt = run_backtest(locked_df, sigs, config=cfg, funding_df=funding_map[sym]).summary_dict()
            per_coin_ho.append(
                {
                    "symbol": sym,
                    "holdout_start": str(locked_df["open_time"].iloc[0].date()),
                    "holdout_end": str(locked_df["open_time"].iloc[-1].date()),
                    "trades": int(bt.get("total_trades", 0) or 0),
                    "net_return_pct": round(float(bt.get("total_return_pct", 0.0) or 0.0), 6),
                    "profit_factor": round(float(bt.get("profit_factor", 0.0) or 0.0), 4),
                    "raw_sharpe": round(float(bt.get("annualized_sharpe", 0.0) or 0.0), 4),
                    "max_dd_pct": round(float(bt.get("max_drawdown_pct", 0.0) or 0.0), 6),
                }
            )
        ho_mean_ret = float(np.mean([x["net_return_pct"] for x in per_coin_ho]))
        ho_total_trades = int(sum(x["trades"] for x in per_coin_ho))
        ho_coins_pos = sum(1 for x in per_coin_ho if x["net_return_pct"] > 0)
        ho_passed = ho_mean_ret > 0.0 and ho_total_trades >= 15 and ho_coins_pos >= 3
        holdout_eval = {
            "candidate_strategy": sname,
            "timeframe": tf,
            "mean_holdout_return_pct": round(ho_mean_ret, 6),
            "total_holdout_trades": ho_total_trades,
            "coins_profitable": ho_coins_pos,
            "passed_locked_holdout": ho_passed,
            "per_coin": per_coin_ho,
        }
        if ho_passed:
            final_verdict = (
                f"CANDIDATE PASSED LOCKED HOLDOUT ({sname} on {tf}): "
                f"requires 14+ days profitable forward paper period before auto-demo eligibility"
            )
        else:
            final_verdict = (
                f"NO STRATEGY PASSED (top WF candidate {sname}/{tf} failed locked final holdout: "
                f"mean return {ho_mean_ret:.2%}, {ho_coins_pos}/5 coins profitable)"
            )

    # Also check single-coin winners (for full transparency, still NOT bypassing portfolio/holdout discipline)
    single_coin_passers = [r for r in variant_rows if r["passed_wf_gate"]]

    # Generate RESEARCH.md
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    sample_wf_1h, sample_ho_1h = locked_splits[("BTCUSDT", "1h")]
    sample_wf_4h, sample_ho_4h = locked_splits[("BTCUSDT", "4h")]

    lines: list[str] = [
        "# AegisQuant 2-Year Strategy Research Report (`RESEARCH.md`)",
        "",
        f"- **Generated:** {now_iso}",
        f"- **Verdict:** **{final_verdict}**",
        f"- **Universe:** 5 liquid USDT-M perpetuals (`{', '.join(COINS)}`)",
        f"- **Timeframes tested:** `4h` and `1h`",
        f"- **History span:** ~{LOOKBACK_DAYS} days (>2 full years) of **real public Binance market data** (read-only public klines & funding, ZERO Binance Demo synthetic prices)",
        f"  - Walk-forward / discovery window (first 80%): `{sample_wf_1h['open_time'].iloc[0].date()}` → `{sample_wf_1h['open_time'].iloc[-1].date()}` ({len(sample_wf_1h):,} 1h bars / {len(sample_wf_4h):,} 4h bars per coin)",
        f"  - Purge gap: `48 bars` (1h) / `12 bars` (4h)",
        f"  - Locked final holdout (final 20%, untouched during screening): `{sample_ho_1h['open_time'].iloc[0].date()}` → `{sample_ho_1h['open_time'].iloc[-1].date()}` ({len(sample_ho_1h):,} 1h bars / {len(sample_ho_4h):,} 4h bars per coin)",
        f"- **Costs & risk rules (unchanged, never weakened):** `5 bps` taker fee/side (`10 bps` round-trip), `2 bps` spread, `3 bps` slippage/side, real historical 8h funding rates, `2x` isolated leverage, `1%` risk/trade, `3%` daily loss limit, strict bar `t+1` open execution (no look-ahead).",
        f"- **Multiple-testing correction:** `{len(all_strats)}` strategies × `{len(TIMEFRAMES)}` timeframes × `{len(COINS)}` coins = **`{total_variants_tried}` variants tried**. Deflated Sharpe penalty = `sqrt(2 * ln({total_variants_tried})) * 0.25 = {math.sqrt(2.0 * math.log(total_variants_tried)) * 0.25:.3f}` subtracted from raw Sharpe.",
        f"- **Unchanged approval gates:** Net OOS return `> 0%`, trades `>= {MIN_OOS_TRADES}` per coin (`>= {MIN_OOS_TRADES * 2}` portfolio), Deflated Sharpe `> {MIN_DEFLATED_SHARPE:.2f}`, raw Sharpe `<= {MAX_RAW_SHARPE:.1f}`, worst-coin max DD `<= {MAX_DRAWDOWN:.0%}`, `>= 3/5` liquid coins profitable, THEN single-shot positive Locked Holdout + 14-day forward paper period.",
        "",
        "## 1. Data Provenance",
        "",
        "| Coin | 4h Bars | 1h Bars | Price Source | Funding Source |",
        "|---|---:|---:|---|---|",
    ]
    for sym in COINS:
        lines.append(
            f"| {sym} | {len(datasets[(sym, '4h')]):,} | {len(datasets[(sym, '1h')]):,} | "
            f"`{data_sources[(sym, '4h')]}` | `{funding_sources[sym]}` |"
        )

    lines += [
        "",
        "## 2. Portfolio-Level Walk-Forward Screening (All 24 Strategy × Timeframe Combinations)",
        "",
        "| Strategy | TF | Total Trades (5 coins) | Coins Profitable | Mean Net Return | Mean PF | Mean Raw Sharpe | Deflated Sharpe (N=120) | Worst Coin Max DD | WF Gate | Reject Reason(s) |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---|---|",
    ]
    for r in portfolio_rows:
        status = "PASS" if r["passed_wf_gate"] else "REJECT"
        reason = "; ".join(r["reject_reasons"]) if r["reject_reasons"] else "Passed WF screening"
        lines.append(
            f"| `{r['strategy']}` | `{r['timeframe']}` | {r['total_trades']} | {r['coins_profitable']}/5 | "
            f"{r['mean_net_return_pct']:+.2%} | {r['mean_profit_factor']:.2f} | {r['mean_raw_sharpe']:.2f} | "
            f"{r['deflated_sharpe']:.2f} | {r['worst_coin_dd_pct']:.2%} | **{status}** | {reason} |"
        )

    lines += [
        "",
        "## 3. Locked Final Holdout Evaluation (Used AT MOST ONCE)",
        "",
    ]
    if holdout_eval is None:
        lines += [
            "**No strategy passed walk-forward screening after realistic costs and multiple-testing correction (`N = 120` variants).**",
            "Per strict scientific discipline, the locked final holdout was **NOT** mined or peeked to search for an alternative winner.",
            "",
            "> **Plain conclusion:** **No strategy passed.** Do NOT lower approval gates. Live demo execution stays strictly in `signal_only` unless explicitly confirmed per-bot for experimental testing.",
        ]
    else:
        lines += [
            f"Single top WF-passing candidate evaluated ONCE on untouched locked holdout: **`{holdout_eval['candidate_strategy']}` (`{holdout_eval['timeframe']}`)**.",
            f"- Mean Holdout Net Return: **{holdout_eval['mean_holdout_return_pct']:+.2%}**",
            f"- Total Holdout Trades (5 coins): **{holdout_eval['total_holdout_trades']}**",
            f"- Coins Profitable: **{holdout_eval['coins_profitable']}/5**",
            f"- Locked Holdout Result: **{'PASSED' if holdout_eval['passed_locked_holdout'] else 'FAILED'}**",
            "",
            "| Coin | Holdout Span | Trades | Net Return | Profit Factor | Raw Sharpe | Max DD |",
            "|---|---|---:|---:|---:|---:|---:|",
        ]
        for x in holdout_eval["per_coin"]:
            lines.append(
                f"| {x['symbol']} | `{x['holdout_start']}` → `{x['holdout_end']}` | {x['trades']} | "
                f"{x['net_return_pct']:+.2%} | {x['profit_factor']:.2f} | {x['raw_sharpe']:.2f} | {x['max_dd_pct']:.2%} |"
            )

    # Low trade-count audit (specifically addressing EMA cross & sparse strategies)
    low_trade_rows = [r for r in variant_rows if r["trades"] < MIN_OOS_TRADES]
    lines += [
        "",
        "## 4. Low Trade-Count Audit (Insufficient Sample Size)",
        "",
        f"{len(low_trade_rows)} of {total_variants_tried} coin-timeframe runs produced fewer than `{MIN_OOS_TRADES}` trades over the 20.8-month walk-forward window and **cannot be judged reliably without longer history or multi-coin pooling**:",
        "",
    ]
    by_strat_tf: dict[tuple[str, str], list[int]] = {}
    for r in low_trade_rows:
        by_strat_tf.setdefault((r["strategy"], r["timeframe"]), []).append(r["trades"])
    if by_strat_tf:
        lines.append("| Strategy | Timeframe | Coins with <30 Trades | Trade Counts |")
        lines.append("|---|---:|---:|---|")
        for (st, tf), counts in sorted(by_strat_tf.items()):
            lines.append(f"| `{st}` | `{tf}` | {len(counts)}/5 | `{counts}` |")
    else:
        lines.append("All 120 runs exceeded 30 trades over the 2-year walk-forward window.")

    lines += [
        "",
        "## 5. Full Per-Coin Variant Log (All 120 Variants Tried)",
        "",
        "| Strategy | TF | Coin | Trades | Win Rate | Net Return | PF | Raw Sharpe | Deflated Sharpe | Max DD | Fees ($) | Funding ($) | WF Gate |",
        "|---|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|",
    ]
    for r in sorted(variant_rows, key=lambda x: (x["strategy"], x["timeframe"], x["symbol"])):
        lines.append(
            f"| `{r['strategy']}` | `{r['timeframe']}` | {r['symbol']} | {r['trades']} | "
            f"{r['win_rate']:.1%} | {r['net_return_pct']:+.2%} | {r['profit_factor']:.2f} | "
            f"{r['raw_sharpe']:.2f} | {r['deflated_sharpe']:.2f} | {r['max_dd_pct']:.2%} | "
            f"${r['fees_usdt']:.2f} | ${r['funding_usdt']:.2f} | {'PASS' if r['passed_wf_gate'] else 'REJECT'} |"
        )

    lines += [
        "",
        "## 6. Reproducibility",
        "",
        "Run inside the backend Docker container (read-only public data, no keys required):",
        "```bash",
        "docker compose run --rm -v \"$(pwd):/workspace\" backend python /workspace/backend/scripts/run_2y_strategy_research.py /workspace/RESEARCH.md",
        "```",
        "",
    ]

    import sys

    out_path = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("/workspace/RESEARCH.md")
    out_path.write_text("\n".join(lines), encoding="utf-8")
    print(f"\nDONE: Wrote {out_path} | Verdict: {final_verdict}", flush=True)
    print(f"Single-coin WF passers: {len(single_coin_passers)} / {total_variants_tried}", flush=True)


if __name__ == "__main__":
    main()
