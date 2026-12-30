"""Multi-year (2-3+ years, 100+ trades) real-data backtest runner using demo-fapi.binance.com.

Evaluates:
1. 4h/Daily trend + 1h EMA/RSI/MACD/VWAP/ATR/Volume-Profile/Funding MTF strategy (with causal
   macro blackout & extreme-volatility safety filter).
2. Purged Walk-Forward LightGBM using the MTF + extended feature set.
3. Buy-and-Hold (1x) and Simple SMA Crossover baselines on the identical unseen period.
All costs included: taker fees, spread, slippage, real 8h funding rates, and isolated liquidation.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path

import httpx
import lightgbm as lgb
import numpy as np
import pandas as pd

from app.analysis.macro_calendar import check_macro_release_window
from app.analysis.mtf import compute_mtf_analysis
from app.backtest.engine import BacktestConfig, run_backtest
from app.collector.binance_public import fetch_binance_funding_rates, fetch_binance_klines
from app.collector.quality import filter_closed_utc_candles
from app.indicators.engine import ANALYSIS_FEATURE_COLUMNS
from app.ml.dataset import buy_and_hold_signals, probabilities_to_signals, sma_crossover_signals
from app.safety import MARKET_TYPE_FUTURES, MARKET_TYPE_SPOT, SPOT_REQUIRED_LEVERAGE, SPOT_REQUIRED_MARGIN_MODE

MTF_MODEL_FEATURES: tuple[str, ...] = ANALYSIS_FEATURE_COLUMNS + ("trend_4h", "trend_1d", "mtf_trend_bias")


def fetch_paginated_demo_history(
    symbol: str = "BTCUSDT",
    start_utc: datetime = datetime(2024, 1, 1, 0, 0, tzinfo=timezone.utc),
    end_utc: datetime | None = None,
    timeframe: str = "1h",
    cache_dir: Path | None = None,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Fetch 2-3+ years of closed 1h BTCUSDT futures candles & funding rates from demo-fapi.binance.com."""
    end_t = end_utc or datetime.now(timezone.utc)
    if cache_dir is not None:
        cache_dir.mkdir(parents=True, exist_ok=True)
        c_file = cache_dir / f"{symbol}_{timeframe}_{start_utc.strftime('%Y%m%d')}_{end_t.strftime('%Y%m%d')}_candles.csv"
        f_file = cache_dir / f"{symbol}_{start_utc.strftime('%Y%m%d')}_{end_t.strftime('%Y%m%d')}_funding.csv"
        if c_file.exists() and f_file.exists():
            cdf = pd.read_csv(c_file)
            cdf["open_time"] = pd.to_datetime(cdf["open_time"], utc=True)
            cdf["close_time"] = pd.to_datetime(cdf["close_time"], utc=True)
            fdf = pd.read_csv(f_file)
            fdf["funding_time"] = pd.to_datetime(fdf["funding_time"], utc=True)
            return cdf, fdf

    all_candles: list[dict[str, object]] = []
    all_funding: list[dict[str, object]] = []

    with httpx.Client(timeout=20.0) as http:
        # Paginate 1h candles in 1000-bar chunks (~41 days per request -> ~26 requests for 3 years)
        cursor = start_utc
        while cursor < end_t:
            batch = fetch_binance_klines(
                symbol=symbol,
                market_type=MARKET_TYPE_FUTURES,
                timeframe=timeframe,
                limit=1000,
                start_time=cursor,
                end_time=end_t,
                client=http,
            )
            closed, _, _ = filter_closed_utc_candles(batch, now_utc=end_t)
            if not closed:
                break
            for c in closed:
                all_candles.append(
                    {
                        "open_time": c.open_time,
                        "close_time": c.close_time,
                        "open": c.open,
                        "high": c.high,
                        "low": c.low,
                        "close": c.close,
                        "volume": c.volume,
                    }
                )
            last_open = closed[-1].open_time
            next_cursor = last_open + timedelta(hours=1)
            if next_cursor <= cursor or len(batch) < 1000:
                break
            cursor = next_cursor

        # Paginate 8h funding rates (1000 records ~= 333 days -> ~3-4 requests for 3 years)
        f_cursor = start_utc
        while f_cursor < end_t:
            f_batch = fetch_binance_funding_rates(
                symbol=symbol,
                limit=1000,
                start_time=f_cursor,
                end_time=end_t,
                client=http,
            )
            if not f_batch:
                break
            for fr in f_batch:
                all_funding.append(
                    {
                        "funding_time": fr.funding_time,
                        "funding_rate": fr.funding_rate,
                    }
                )
            last_ft = f_batch[-1].funding_time
            next_f = last_ft + timedelta(seconds=1)
            if next_f <= f_cursor or len(f_batch) < 1000:
                break
            f_cursor = next_f

    cdf = pd.DataFrame(all_candles).drop_duplicates(subset=["open_time"]).sort_values("open_time").reset_index(drop=True)
    cdf["open_time"] = pd.to_datetime(cdf["open_time"], utc=True)
    cdf["close_time"] = pd.to_datetime(cdf["close_time"], utc=True)

    fdf = (
        pd.DataFrame(all_funding).drop_duplicates(subset=["funding_time"]).sort_values("funding_time").reset_index(drop=True)
        if all_funding
        else pd.DataFrame(columns=["funding_time", "funding_rate"])
    )
    if len(fdf) > 0:
        fdf["funding_time"] = pd.to_datetime(fdf["funding_time"], utc=True)

    if cache_dir is not None:
        cdf.to_csv(c_file, index=False)
        fdf.to_csv(f_file, index=False)

    return cdf, fdf


def run_multi_year_backtest(
    candles_df: pd.DataFrame,
    funding_df: pd.DataFrame | None = None,
    symbol: str = "BTCUSDT",
    leverage: int = 2,
    horizon: int = 6,
    train_years_bars: int = 8760,  # 1 year initial train, then walk-forward across remaining 1.5-2+ years
    test_fold_bars: int = 2160,  # 90-day OOS folds
) -> dict[str, object]:
    """Run 2-3+ year strictly out-of-sample backtest with all costs, MTF features & safety filter."""
    feat = compute_mtf_analysis(candles_df, funding_df=funding_df, compute_volume_profile=True)

    # Causal forward target (open[t+1] -> close[t+horizon])
    next_open = feat["open"].shift(-1)
    future_close = feat["close"].shift(-horizon)
    feat["fwd_return"] = (future_close - next_open) / next_open
    feat["target"] = (feat["fwd_return"] > 0.0).astype(float)

    req_cols = list(MTF_MODEL_FEATURES) + ["fwd_return", "target", "atr_14"]
    clean = feat.dropna(subset=req_cols).reset_index(drop=True)
    clean["target"] = clean["target"].astype(int)

    purge_bars = horizon + 1
    if len(clean) < train_years_bars + purge_bars + test_fold_bars:
        # Adapt fold sizes proportionally while preserving strict chronological purge gap
        train_years_bars = int(len(clean) * 0.40)
        test_fold_bars = max(200, int((len(clean) - train_years_bars - purge_bars) // 4))

    oos_indices: list[int] = []
    oos_probs: list[float] = []
    train_end = train_years_bars
    folds = 0

    while True:
        test_start = train_end + purge_bars
        test_end = min(test_start + test_fold_bars, len(clean))
        if test_end - test_start < 100:
            break

        tr_df = clean.iloc[:train_end]
        te_df = clean.iloc[test_start:test_end]
        ds = lgb.Dataset(tr_df[list(MTF_MODEL_FEATURES)], label=tr_df["target"].to_numpy())
        params = {
            "objective": "binary",
            "metric": "binary_logloss",
            "learning_rate": 0.03,
            "num_leaves": 15,
            "max_depth": 4,
            "min_data_in_leaf": max(50, len(tr_df) // 60),
            "feature_fraction": 0.8,
            "bagging_fraction": 0.8,
            "bagging_freq": 1,
            "lambda_l1": 1.0,
            "lambda_l2": 2.0,
            "verbose": -1,
            "seed": 42,
            "deterministic": True,
            "num_threads": 2,
        }
        booster = lgb.train(params, ds, num_boost_round=80)
        preds = booster.predict(te_df[list(MTF_MODEL_FEATURES)])
        oos_indices.extend(range(test_start, test_end))
        oos_probs.extend(preds.tolist())
        folds += 1
        train_end = test_end

    oos_df = clean.iloc[oos_indices].reset_index(drop=True)

    # Apply causal macro blackout & extreme volatility safety filter on new entry signals
    # (note: existing positions keep their exchange stop-losses active during PAUSE!)
    safety_pause_mask = np.zeros(len(oos_df), dtype=bool)
    for idx in range(len(oos_df)):
        row = oos_df.iloc[idx]
        ts = pd.Timestamp(row["close_time"]).to_pydatetime()
        macro = check_macro_release_window(ts)
        extreme_vol = (
            float(row["atr_pct_14"]) >= 0.04
            or float(row["atr_zscore_72"]) >= 3.5
            or abs(float(row["ret_1"])) >= 0.05
        )
        if macro.action == "PAUSE" or extreme_vol:
            safety_pause_mask[idx] = True

    # 1. LightGBM MTF walk-forward signals (gated by 4h/daily trend + safety filter PAUSE)
    raw_lgb_sig = probabilities_to_signals(np.asarray(oos_probs), MARKET_TYPE_FUTURES, threshold=0.54)
    # Require LightGBM signal not to fight aligned 4h/daily trend; hold 0 on PAUSE for new entries
    mtf_bias = oos_df["mtf_trend_bias"].to_numpy()
    lgb_mtf_sig = np.where((mtf_bias != 0) & (raw_lgb_sig != mtf_bias), 0, raw_lgb_sig)
    lgb_mtf_sig = np.where(safety_pause_mask, 0, lgb_mtf_sig)

    # 2. Pure Rule-based 4h/Daily Trend + 1h EMA/MACD/VWAP/RSI/Funding strategy (with safety filter)
    rule_mtf_sig = np.where(safety_pause_mask, 0, oos_df["mtf_entry_signal"].to_numpy())

    # 3. Baselines on exact same OOS period
    sma_sig = sma_crossover_signals(oos_df, MARKET_TYPE_FUTURES)
    bh_sig = buy_and_hold_signals(len(oos_df))

    fut_cfg = BacktestConfig(
        symbol=symbol,
        market_type=MARKET_TYPE_FUTURES,
        leverage=leverage,
        fee_rate=0.0005,
        spread_bps=2.0,
        slippage_bps=3.0,
        sl_atr_mult=2.0,
    )
    bh_cfg = BacktestConfig(
        symbol=symbol,
        market_type=MARKET_TYPE_SPOT,
        leverage=SPOT_REQUIRED_LEVERAGE,
        margin_mode=SPOT_REQUIRED_MARGIN_MODE,
        position_mode="one_way",
        fee_rate=0.0005,
        spread_bps=2.0,
        slippage_bps=3.0,
    )

    res_lgb = run_backtest(oos_df, lgb_mtf_sig, config=fut_cfg, funding_df=funding_df)
    res_mtf = run_backtest(oos_df, rule_mtf_sig, config=fut_cfg, funding_df=funding_df)
    res_sma = run_backtest(oos_df, sma_sig, config=fut_cfg, funding_df=funding_df)
    res_bh = run_backtest(oos_df, bh_sig, config=bh_cfg, funding_df=None, use_fixed_full_allocation=True)

    span_days = (
        pd.Timestamp(oos_df["close_time"].iloc[-1]) - pd.Timestamp(oos_df["open_time"].iloc[0])
    ).total_seconds() / 86400.0
    total_span_days = (
        pd.Timestamp(clean["close_time"].iloc[-1]) - pd.Timestamp(clean["open_time"].iloc[0])
    ).total_seconds() / 86400.0

    return {
        "symbol": symbol,
        "total_bars_loaded": len(candles_df),
        "total_history_years": round(total_span_days / 365.25, 2),
        "oos_bars": len(oos_df),
        "oos_years": round(span_days / 365.25, 2),
        "oos_start": str(oos_df["open_time"].iloc[0]),
        "oos_end": str(oos_df["close_time"].iloc[-1]),
        "walk_forward_folds": folds,
        "safety_filter_pause_bars": int(safety_pause_mask.sum()),
        "lgbm_mtf_filtered": res_lgb.summary_dict(),
        "rule_mtf_filtered": res_mtf.summary_dict(),
        "sma_crossover": res_sma.summary_dict(),
        "buy_and_hold": res_bh.summary_dict(),
    }


if __name__ == "__main__":
    cache = Path("/app/artifacts/backtest_cache")
    cdf, fdf = fetch_paginated_demo_history(
        symbol="BTCUSDT",
        start_utc=datetime(2024, 1, 1, 0, 0, tzinfo=timezone.utc),
        cache_dir=cache,
    )
    rep = run_multi_year_backtest(cdf, fdf, symbol="BTCUSDT", leverage=2)
    print(json.dumps(rep, indent=2))
