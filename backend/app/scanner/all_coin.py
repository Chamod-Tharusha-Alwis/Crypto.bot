"""ALL-COIN Dynamic Two-Stage AI Scanner & Universal Cross-Coin LightGBM Engine (DEMO ONLY).

Stage 1: Lightweight full-market screener over ALL Binance Demo USDT-M perpetuals
         (demo-fapi.binance.com ONLY), excluding POSITION_RISK_CONTROL, thin volume,
         wide spreads (>15 bps), and new listings (<30 days), shortlisting top 40.
Stage 2: ONE universal cross-coin LightGBM model trained on strictly causal, scale-free
         features (including MTF trend alignment and relative strength vs BTCUSDT) using
         purged walk-forward validation across the multi-coin panel.
Execution: Scores & ranks every shortlisted coin with dynamic per-coin auto-leverage (1x..5x),
         enforces correlation & 5-position / 3% total-risk caps, preserves signal_only default
         and approved_for_auto gate, and executes via BinanceDemoExecutor with fail-close SL.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import math
from pathlib import Path
from typing import Any
import uuid

import httpx
import lightgbm as lgb
import numpy as np
import pandas as pd
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.analysis.mtf import compute_mtf_analysis
from app.analysis.news import fetch_untrusted_news_snapshot
from app.analysis.safety_filter import (
    DECISION_PAUSE,
    DECISION_REDUCE,
    evaluate_market_safety,
    load_incident_first_seen_from_db,
    persist_and_notify_safety_decision,
)
from app.runtime.reconciler import normalize_exchange_symbol
from app.backtest.engine import bars_per_year_for_timeframe
from app.collector.binance_public import fetch_binance_klines
from app.collector.real_market_history import (
    REAL_BINANCE_HISTORY_SOURCE,
    ensure_real_binance_history_in_db,
)
from app.collector.service import ingest_candles, load_candles_df, load_funding_rates_df
from app.strategies.lab import compute_deflated_sharpe
from app.config import get_settings
from app.db.models import BotState, Candle, ModelVersion, ScannerSignal, Trade
from app.execution.binance_demo import BinanceDemoExecutor, make_deterministic_client_order_id
from app.ml.walk_forward import save_model_artifact
from app.observability.logging import record_system_log, redact_text
from app.risk.dynamic_leverage import (
    get_leverage_bracket_cache,
    select_dynamic_leverage,
)
from app.risk.trading_settings import (
    check_symbol_and_direction_allowed,
    get_or_create_trading_settings,
    serialize_trading_settings,
)
from app.risk.engine import (
    AccountState,
    MarketSnapshot,
    OrderIntent,
    RiskEngine,
    get_or_create_bot_state,
)
from app.safety import (
    ACCOUNT_ENV_DEMO,
    EXECUTION_MODE_AUTO_DEMO,
    EXECUTION_MODE_EXPERIMENTAL_DEMO_AUTO,
    EXECUTION_MODE_SIGNAL_ONLY,
    FUTURES_MAX_LEVERAGE,
    MARKET_TYPE_FUTURES,
    MAX_OPEN_TRADES,
    MAX_RISK_PER_TRADE_PCT,
    MAX_TOTAL_OPEN_RISK_PCT,
    SafetyViolationError,
    assert_binance_demo_url,
    assert_execution_mode_allowed,
    assert_paper_demo_mode,
)
from app.scanner.portfolio_risk import OpenPositionSpec, PortfolioRiskEngine
from app.scanner.universe import (
    DEMO_FAPI_BOOK_TICKER,
    DEMO_FAPI_EXCHANGE_INFO,
    DEMO_FAPI_PREMIUM_INDEX,
    DEMO_FAPI_TICKER_24H,
)

ALL_MARKET_AI_SYMBOL = "ALL_MARKET_AI"
ALL_MARKET_AI_TIMEFRAME = "30m"

UNIVERSAL_FEATURE_COLS: tuple[str, ...] = (
    "ret_1",
    "ret_4",
    "ret_12",
    "ret_24",
    "ema_20_50_spread",
    "rsi_14",
    "macd_hist_pct",
    "close_to_vwap",
    "atr_pct",
    "vol_zscore_20",
    "trend_4h",
    "trend_1d",
    "mtf_trend_bias",
    "funding_rate_8h",
    "rs_vs_btc_4h",
    "rs_vs_btc_24h",
)


@dataclass(frozen=True)
class ScreenedCoin:
    symbol: str
    status: str
    quote_volume_24h: float
    price_change_pct_24h: float
    last_price: float
    mark_price: float
    spread_bps: float
    funding_rate_8h: float
    onboard_date_utc: datetime | None
    eligible: bool
    exclusion_reason: str | None
    activity_score: float
    min_qty: float = 0.0001
    qty_step: float = 0.0001
    min_notional: float = 5.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "status": self.status,
            "quote_volume_24h": round(self.quote_volume_24h, 2),
            "price_change_pct_24h": round(self.price_change_pct_24h, 3),
            "last_price": self.last_price,
            "mark_price": self.mark_price,
            "spread_bps": round(self.spread_bps, 2),
            "funding_rate_8h": self.funding_rate_8h,
            "onboard_date_utc": self.onboard_date_utc.isoformat() if self.onboard_date_utc else None,
            "eligible": self.eligible,
            "exclusion_reason": self.exclusion_reason,
            "activity_score": round(self.activity_score, 4),
        }


def screen_all_usdtm_records(
    exchange_symbols: list[dict[str, Any]],
    tickers_24h: list[dict[str, Any]],
    book_tickers: list[dict[str, Any]],
    premium_index: list[dict[str, Any]] | None = None,
    shortlist_n: int = 40,
    min_listing_age_days: int = 30,
    min_quote_volume_24h: float = 5_000_000.0,
    max_spread_bps: float = 15.0,
    now_utc: datetime | None = None,
) -> tuple[list[ScreenedCoin], list[ScreenedCoin]]:
    """Stage 1 screener across ALL USDT-M perpetuals; returns (all_coins, shortlisted_top_n)."""
    now = now_utc or datetime.now(timezone.utc)
    min_onboard_cutoff = now - timedelta(days=min_listing_age_days)

    ticker_map: dict[str, tuple[float, float, float]] = {}
    for t in tickers_24h:
        sym = str(t.get("symbol", "")).upper()
        try:
            qvol = float(t.get("quoteVolume") or 0.0)
            last_px = float(t.get("lastPrice") or 0.0)
            chg_pct = float(t.get("priceChangePercent") or 0.0)
        except (TypeError, ValueError):
            continue
        ticker_map[sym] = (qvol, last_px, chg_pct)

    spread_map: dict[str, float] = {}
    for b in book_tickers:
        sym = str(b.get("symbol", "")).upper()
        try:
            bid = float(b.get("bidPrice") or 0.0)
            ask = float(b.get("askPrice") or 0.0)
        except (TypeError, ValueError):
            continue
        if bid > 0 and ask >= bid:
            mid = 0.5 * (bid + ask)
            spread_map[sym] = ((ask - bid) / mid) * 10_000.0

    prem_map: dict[str, tuple[float, float]] = {}
    for p in premium_index or []:
        sym = str(p.get("symbol", "")).upper()
        try:
            fr = float(p.get("lastFundingRate") or 0.0001)
            mk = float(p.get("markPrice") or 0.0)
        except (TypeError, ValueError):
            continue
        prem_map[sym] = (fr, mk)

    all_coins: list[ScreenedCoin] = []
    for info in exchange_symbols:
        if info.get("contractType") != "PERPETUAL" or info.get("quoteAsset") != "USDT":
            continue
        sym = str(info.get("symbol", "")).upper()
        raw_status = str(info.get("status") or "UNKNOWN").upper()
        sub_types = [str(x).upper() for x in (info.get("underlyingSubType") or [])]

        qvol, last_px, chg_pct = ticker_map.get(sym, (0.0, 0.0, 0.0))
        spread_bps = spread_map.get(sym, 999.0)
        funding_rate, mark_px = prem_map.get(sym, (0.0001, last_px))
        if mark_px <= 0:
            mark_px = last_px

        onboard_ms = info.get("onboardDate")
        onboard_dt = (
            datetime.fromtimestamp(int(onboard_ms) / 1000.0, tz=timezone.utc)
            if onboard_ms is not None
            else None
        )

        excl: str | None = None
        if "POSITION_RISK_CONTROL" in raw_status or "POSITION_RISK_CONTROL" in sub_types:
            excl = "POSITION_RISK_CONTROL"
        elif raw_status != "TRADING":
            excl = f"status={raw_status}"
        elif onboard_dt is None or onboard_dt > min_onboard_cutoff:
            excl = f"listing_age<{min_listing_age_days}d"
        elif qvol < min_quote_volume_24h or last_px <= 0:
            excl = f"thin_24h_vol<{min_quote_volume_24h/1e6:.1f}M"
        elif spread_bps > max_spread_bps:
            excl = f"wide_spread={spread_bps:.1f}bps>{max_spread_bps:.0f}bps"

        eligible = excl is None
        activity_score = (
            math.log1p(max(qvol, 0.0))
            * (1.0 + min(abs(chg_pct), 25.0) / 50.0)
            / (1.0 + max(spread_bps, 0.0) / 10.0)
            if eligible
            else 0.0
        )

        f_min_qty = 0.0001
        f_qty_step = 0.0001
        f_min_notional = DEFAULT_MIN_NOTIONAL_BY_SYMBOL.get(sym, DEFAULT_ALTCOIN_MIN_NOTIONAL)
        for flt in info.get("filters") or []:
            if not isinstance(flt, dict):
                continue
            ft = str(flt.get("filterType") or "")
            if ft in ("LOT_SIZE", "MARKET_LOT_SIZE"):
                try:
                    if flt.get("stepSize"):
                        f_qty_step = float(flt["stepSize"])
                    if flt.get("minQty"):
                        f_min_qty = float(flt["minQty"])
                except (TypeError, ValueError):
                    pass
            elif ft == "MIN_NOTIONAL":
                try:
                    if flt.get("notional"):
                        f_min_notional = max(f_min_notional, float(flt["notional"]))
                except (TypeError, ValueError):
                    pass

        all_coins.append(
            ScreenedCoin(
                symbol=sym,
                status=raw_status,
                quote_volume_24h=qvol,
                price_change_pct_24h=chg_pct,
                last_price=last_px,
                mark_price=mark_px,
                spread_bps=spread_bps if spread_bps < 999.0 else 0.0,
                funding_rate_8h=funding_rate,
                onboard_date_utc=onboard_dt,
                eligible=eligible,
                exclusion_reason=excl,
                activity_score=activity_score,
                min_qty=f_min_qty,
                qty_step=f_qty_step,
                min_notional=f_min_notional,
            )
        )

    all_coins.sort(key=lambda c: (c.eligible, c.activity_score, c.quote_volume_24h), reverse=True)
    shortlist = [c for c in all_coins if c.eligible][:shortlist_n]
    return all_coins, shortlist


def fetch_and_screen_all_usdtm_perpetuals(
    shortlist_n: int = 40,
    min_listing_age_days: int = 30,
    min_quote_volume_24h: float = 5_000_000.0,
    max_spread_bps: float = 15.0,
    now_utc: datetime | None = None,
    client: httpx.Client | None = None,
) -> tuple[list[ScreenedCoin], list[ScreenedCoin]]:
    """Fetch ALL active USDT-M perpetual contracts strictly from demo-fapi.binance.com."""
    assert_paper_demo_mode(get_settings().trading_mode)
    for url in (
        DEMO_FAPI_EXCHANGE_INFO,
        DEMO_FAPI_TICKER_24H,
        DEMO_FAPI_BOOK_TICKER,
        DEMO_FAPI_PREMIUM_INDEX,
    ):
        assert_binance_demo_url(url)

    owns = client is None
    http = client or httpx.Client(timeout=15.0)
    try:
        ex_info = http.get(DEMO_FAPI_EXCHANGE_INFO).json()
        tickers = http.get(DEMO_FAPI_TICKER_24H).json()
        books = http.get(DEMO_FAPI_BOOK_TICKER).json()
        premiums = http.get(DEMO_FAPI_PREMIUM_INDEX).json()
    finally:
        if owns:
            http.close()

    return screen_all_usdtm_records(
        exchange_symbols=ex_info.get("symbols", []),
        tickers_24h=tickers,
        book_tickers=books,
        premium_index=premiums,
        shortlist_n=shortlist_n,
        min_listing_age_days=min_listing_age_days,
        min_quote_volume_24h=min_quote_volume_24h,
        max_spread_bps=max_spread_bps,
        now_utc=now_utc,
    )


def build_cross_coin_features(
    df: pd.DataFrame,
    btc_df: pd.DataFrame | None = None,
    funding_df: pd.DataFrame | None = None,
) -> pd.DataFrame:
    """Compute strictly causal, scale-free features for the universal cross-coin LightGBM model."""
    out = compute_mtf_analysis(df, funding_df=funding_df, compute_volume_profile=False).copy()
    close = out["close"].astype(float)
    out["ret_1"] = close.pct_change(1)
    out["ret_4"] = close.pct_change(4)
    out["ret_12"] = close.pct_change(12)
    out["ret_24"] = close.pct_change(24)
    ema20 = close.ewm(span=20, adjust=False, min_periods=20).mean()
    ema50 = close.ewm(span=50, adjust=False, min_periods=50).mean()
    out["ema_20_50_spread"] = (ema20 - ema50) / close.replace(0.0, np.nan)
    out["macd_hist_pct"] = out["macd_hist"] / close.replace(0.0, np.nan)
    out["atr_pct"] = out["atr_14"] / close.replace(0.0, np.nan)

    # Strictly causal relative strength vs BTCUSDT (backward merge_asof on close_time).
    if btc_df is not None and len(btc_df) >= 30:
        btc_tmp = btc_df[["close_time", "close"]].sort_values("close_time").copy()
        btc_tmp["btc_ret_4"] = btc_tmp["close"].astype(float).pct_change(4)
        btc_tmp["btc_ret_24"] = btc_tmp["close"].astype(float).pct_change(24)
        merged = pd.merge_asof(
            out.sort_values("close_time"),
            btc_tmp[["close_time", "btc_ret_4", "btc_ret_24"]],
            on="close_time",
            direction="backward",
        )
        out = merged
        out["rs_vs_btc_4h"] = (out["ret_4"] - out["btc_ret_4"]).fillna(0.0)
        out["rs_vs_btc_24h"] = (out["ret_24"] - out["btc_ret_24"]).fillna(0.0)
        out = out.drop(columns=["btc_ret_4", "btc_ret_24"])
    else:
        out["rs_vs_btc_4h"] = 0.0
        out["rs_vs_btc_24h"] = 0.0

    return out.reset_index(drop=True)


_TIMEFRAME_TO_SECONDS: dict[str, int] = {
    "15m": 900,
    "30m": 1800,
    "1h": 3600,
    "4h": 14400,
    "1d": 86400,
}


def audit_demo_candles_quality(
    df: pd.DataFrame,
    max_single_bar_jump: float = 0.25,
    max_bar_range_ratio: float = 1.35,
) -> tuple[pd.DataFrame, dict[str, Any]]:
    """Detect and strip corrupted Binance Demo candles (non-positive OHLC, bad H/L, glitch spikes).

    Binance Futures Demo (demo-fapi.binance.com) frequently prints synthetic flash spikes that
    immediately mean-revert, creating fake ML alpha if left uncleaned.
    """
    if df.empty:
        return df.copy(), {
            "total_bars": 0,
            "dropped_bars": 0,
            "bad_ohlc_bars": 0,
            "spike_bars": 0,
            "bad_bar_ratio": 0.0,
        }

    work = df.sort_values("open_time").reset_index(drop=True).copy()
    o = work["open"].astype(float)
    h = work["high"].astype(float)
    l = work["low"].astype(float)
    c = work["close"].astype(float)

    bad_ohlc = (o <= 0) | (h <= 0) | (l <= 0) | (c <= 0) | (h < l) | (h < np.maximum(o, c) * 0.999) | (l > np.minimum(o, c) * 1.001)
    ret_1 = c.pct_change().abs().fillna(0.0)
    bar_range = (h / l.replace(0.0, np.nan)).fillna(1.0)
    spike_bar = (ret_1 > max_single_bar_jump) | (bar_range > max_bar_range_ratio)

    bad_mask = bad_ohlc | spike_bar
    clean = work.loc[~bad_mask].reset_index(drop=True)
    total = int(len(work))
    dropped = int(bad_mask.sum())
    return clean, {
        "total_bars": total,
        "dropped_bars": dropped,
        "bad_ohlc_bars": int(bad_ohlc.sum()),
        "spike_bars": int(spike_bar.sum()),
        "bad_bar_ratio": round(dropped / total, 6) if total > 0 else 0.0,
    }


# Stricter Model Approval Gate (user-approved; NEVER lower thresholds to force a pass!)
STRICT_GATE_MIN_OOS_TRADES_MULTI_COIN: int = 100
STRICT_GATE_MIN_OOS_TRADES_SINGLE_COIN: int = 60
STRICT_GATE_MIN_OOS_DAYS: float = 90.0
STRICT_GATE_MIN_PROFIT_FACTOR: float = 1.25
STRICT_GATE_MIN_SHARPE: float = 0.80
STRICT_GATE_MAX_SHARPE: float = 3.50
STRICT_GATE_MAX_DRAWDOWN_PCT: float = 0.15
STRICT_GATE_MIN_EXPECTANCY_PCT: float = 0.0010  # >= +0.10% net per trade
STRICT_GATE_STRESS_COST_MULTIPLIER: float = 1.5
STRICT_GATE_MIN_STRESS_PROFIT_FACTOR: float = 1.10
DEFAULT_REAL_HISTORY_TRAINING_SYMBOLS: tuple[str, ...] = (
    "BTCUSDT",
    "ETHUSDT",
    "SOLUSDT",
    "BNBUSDT",
    "XRPUSDT",
    "DOGEUSDT",
    "ADAUSDT",
    "LINKUSDT",
)


def audit_model_metrics(
    metrics_json: dict[str, Any] | None,
    val_start: datetime | None = None,
    val_end: datetime | None = None,
    multi_coin: bool | None = None,
) -> dict[str, Any]:
    """Audit stored or newly trained model metrics against the strict production approval gate:
    - Real public Binance market history ONLY (demo/synthetic feeds cannot pass)
    - >= 90 calendar days out-of-sample
    - >= 100 OOS trades (multi-coin) or >= 60 OOS trades (single-coin)
    - Profit Factor >= 1.25 net of costs
    - Annualized Sharpe in [0.80, 3.50] and positive deflated Sharpe
    - OOS Max Drawdown <= 15%
    - Positive expectancy per trade >= +0.10% net
    - 1.5x cost stress test stays net-positive (> 0%) with PF >= 1.10
    - Verified next-bar-open lag, non-overlapping periods, and low bad-bar ratio.
    """
    m = metrics_json or {}
    flags: list[str] = []

    is_multi = (
        bool(multi_coin)
        if multi_coin is not None
        else (int(m.get("coins_trained") or 1) > 1 or "symbols_trained" in m)
    )
    min_trades = (
        STRICT_GATE_MIN_OOS_TRADES_MULTI_COIN if is_multi else STRICT_GATE_MIN_OOS_TRADES_SINGLE_COIN
    )

    sharpe = float(m.get("sharpe", m.get("annualized_sharpe", 0.0)) or 0.0)
    deflated_sharpe = m.get("deflated_sharpe")
    total_ret = float(m.get("total_return_pct", m.get("net_return_pct", 0.0)) or 0.0)
    oos_trades = int(m.get("oos_trades", m.get("total_trades", 0)) or 0)
    pf = float(m.get("profit_factor") or 0.0)
    max_dd = float(m.get("max_drawdown_pct") or 0.0)
    expectancy = m.get("expectancy_pct")
    stress_ret = m.get("stress_1_5x_return_pct")
    stress_pf = m.get("stress_1_5x_profit_factor")
    data_source = str(m.get("data_source") or "unknown")
    bad_ratio = float(m.get("bad_demo_bar_ratio") or 0.0)

    oos_days = float(m.get("oos_days") or 0.0)
    if val_start is not None and val_end is not None:
        vs = val_start.replace(tzinfo=timezone.utc) if val_start.tzinfo is None else val_start
        ve = val_end.replace(tzinfo=timezone.utc) if val_end.tzinfo is None else val_end
        oos_days = max(0.0, (ve - vs).total_seconds() / 86400.0)

    if data_source != REAL_BINANCE_HISTORY_SOURCE:
        flags.append(
            f"Non-real training data (source={data_source!r}): real public Binance market history only is required."
        )
    if oos_days < STRICT_GATE_MIN_OOS_DAYS:
        flags.append(
            f"Short OOS span ({oos_days:.1f}d < {STRICT_GATE_MIN_OOS_DAYS:.0f}d): at least 90 days out-of-sample required."
        )
    if total_ret > 0.50 and oos_days < 60.0:
        flags.append(
            f"Suspicious OOS return ({total_ret:.1%}) over short {oos_days:.1f}d span (<60d): "
            "high overfitting or synthetic data-spike artifact risk."
        )
    if oos_trades < min_trades:
        flags.append(
            f"Low OOS trade count ({oos_trades} < {min_trades}): insufficient sample size for reliable validation."
        )
    if pf < STRICT_GATE_MIN_PROFIT_FACTOR:
        flags.append(
            f"Weak Profit Factor ({pf:.2f} < {STRICT_GATE_MIN_PROFIT_FACTOR:.2f} net of costs)."
        )
    if sharpe > STRICT_GATE_MAX_SHARPE:
        flags.append(
            f"Unrealistic Sharpe ({sharpe:.2f} > {STRICT_GATE_MAX_SHARPE:.1f}): indicates inflation, "
            "bad data spikes, overlapping periods, or label leakage."
        )
    elif sharpe < STRICT_GATE_MIN_SHARPE:
        flags.append(
            f"Weak annualized Sharpe ({sharpe:.2f} < {STRICT_GATE_MIN_SHARPE:.2f})."
        )
    if deflated_sharpe is None or float(deflated_sharpe) <= 0.0:
        ds_val = float(deflated_sharpe) if deflated_sharpe is not None else 0.0
        flags.append(
            f"Non-positive deflated Sharpe ({ds_val:.2f} <= 0.00) after multiple-testing penalty."
        )
    if max_dd > STRICT_GATE_MAX_DRAWDOWN_PCT:
        flags.append(
            f"OOS Max Drawdown ({max_dd:.2%} > {STRICT_GATE_MAX_DRAWDOWN_PCT:.0%} limit)."
        )
    if expectancy is None or float(expectancy) < STRICT_GATE_MIN_EXPECTANCY_PCT:
        exp_val = float(expectancy) if expectancy is not None else 0.0
        flags.append(
            f"Low expectancy per trade ({exp_val:.2%} < +{STRICT_GATE_MIN_EXPECTANCY_PCT:.2%} net)."
        )
    if (
        stress_ret is None
        or stress_pf is None
        or float(stress_ret) <= 0.0
        or float(stress_pf) < STRICT_GATE_MIN_STRESS_PROFIT_FACTOR
    ):
        sr_v = float(stress_ret) if stress_ret is not None else 0.0
        sp_v = float(stress_pf) if stress_pf is not None else 0.0
        flags.append(
            f"Failed 1.5x cost stress test (return={sr_v:.2%}, PF={sp_v:.2f}; need >0% and PF>={STRICT_GATE_MIN_STRESS_PROFIT_FACTOR:.2f})."
        )
    if bad_ratio > 0.02:
        flags.append(
            f"High bad candle ratio ({bad_ratio:.1%} > 2%): corrupted price spikes detected."
        )
    if not m.get("execution_lag_verified") or not m.get("non_overlapping_verified"):
        flags.append(
            "Legacy validation run (missing strict next-bar-open / non-overlapping verification): retrain required."
        )

    return {
        "suspicious": len(flags) > 0,
        "flags": flags,
        "oos_days": round(oos_days, 2),
        "sharpe": round(sharpe, 4),
        "profit_factor": round(pf, 4),
        "max_drawdown_pct": round(max_dd, 6),
        "total_return_pct": round(total_ret, 6),
        "oos_trades": oos_trades,
        "data_source": data_source,
    }


def is_model_valid_for_active(
    metrics_json: dict[str, Any] | None,
    val_start: datetime | None = None,
    val_end: datetime | None = None,
    expected_timeframe: str | None = None,
    model_timeframe: str | None = None,
    multi_coin: bool | None = None,
) -> tuple[bool, list[str]]:
    """Strict gate for whether a model may be ACTIVE (used for live AI inference or auto_demo).

    A model is INVALID and MUST NOT be ACTIVE if ANY of the following hold:
    - Out-of-sample return <= 0.0 (negative or zero OOS return)
    - Fails ANY stricter audit gate (real Binance data only, >= 90d OOS, >= 100/60 trades,
      PF >= 1.25, Sharpe 0.8–3.5, deflated Sharpe > 0, DD <= 15%, expectancy >= +0.10%,
      1.5x cost stress > 0% & PF >= 1.10)
    - Did not beat Buy-and-Hold or MA baseline when recorded
    - Timeframe mismatch vs expected live scan timeframe (e.g. 1h model on 30m auto-run)
    """
    m = metrics_json or {}
    reasons: list[str] = []

    total_ret = float(m.get("total_return_pct", m.get("net_return_pct", 0.0)) or 0.0)
    if total_ret <= 0.0:
        reasons.append(f"Negative or zero out-of-sample return ({total_ret:.2%} <= 0.00%).")

    if m.get("beats_buy_and_hold") is False:
        reasons.append("Did not beat Buy-and-Hold baseline out-of-sample.")
    if m.get("beats_ma_crossover") is False:
        reasons.append("Did not beat MA crossover baseline out-of-sample.")

    audit = audit_model_metrics(m, val_start=val_start, val_end=val_end, multi_coin=multi_coin)
    if audit["suspicious"]:
        reasons.extend(audit["flags"])

    if expected_timeframe and model_timeframe:
        if model_timeframe.lower().strip() != expected_timeframe.lower().strip():
            reasons.append(
                f"Timeframe mismatch: model trained on {model_timeframe} but live scan runs on {expected_timeframe}."
            )

    return (len(reasons) == 0, reasons)


def _to_utc_timestamp(dt: datetime | str | pd.Timestamp | None) -> pd.Timestamp | None:
    if dt is None:
        return None
    ts = pd.Timestamp(dt)
    if ts.tzinfo is None:
        return ts.tz_localize("UTC")
    return ts.tz_convert("UTC")


def train_universal_cross_coin_model(
    session: Session,
    symbols: list[str] | None = None,
    timeframe: str = "1h",
    horizon: int = 8,
    min_bars_per_coin: int = 200,
    artifacts_dir: Path | None = None,
    target_symbol: str = ALL_MARKET_AI_SYMBOL,
    force: bool = False,
    fetch_real_history: bool = True,
    real_history_days: int = 200,
    http_client: httpx.Client | None = None,
) -> ModelVersion:
    """Train ONE universal cross-coin LightGBM model with purged walk-forward validation.

    Hard anti-leakage, real-data & stricter approval gate invariants:
    1. Prefers and fetches REAL public Binance market history (never synthetic Binance Demo prices);
       models trained on non-real/demo data are strictly rejected by the approval gate.
    2. Next-bar-open execution lag: `fwd_ret = close[t+h] / open[t+1] - 1` (never same-bar close!).
    3. Strict purge gap (`train_end_i = val_start_i - horizon - 1`) so ZERO training label exit bar
       touches any validation bar.
    4. Strict wall-clock non-overlapping trade periods (`next_entry >= prev_entry + horizon*tf`)
       capped at `MAX_OPEN_TRADES` equal portfolio slots.
    5. Stricter approval gate: >= 90d OOS, >= 100 trades, PF >= 1.25, Sharpe 0.8–3.5,
       deflated Sharpe > 0, DD <= 15%, expectancy >= +0.10%, 1.5x cost stress > 0% & PF >= 1.10,
       beats Buy-and-Hold & MA, real Binance data only.
    """
    import os

    assert_paper_demo_mode(get_settings().trading_mode)

    # Fetch real public Binance history when running outside pytest (or when mock http_client injected)
    if fetch_real_history and (http_client is not None or not os.environ.get("PYTEST_CURRENT_TEST")):
        target_fetch_syms = list(symbols) if symbols else list(DEFAULT_REAL_HISTORY_TRAINING_SYMBOLS)
        try:
            ensure_real_binance_history_in_db(
                session=session,
                symbols=target_fetch_syms,
                market_type=MARKET_TYPE_FUTURES,
                timeframe=timeframe,
                min_days=real_history_days,
                client=http_client,
            )
        except Exception:
            pass

    # Prefer symbols with REAL public Binance history first; fall back to stored candles only
    # so offline tests can still run and observe honest rejection of non-real data.
    real_only = False
    if symbols is None:
        real_rows = session.execute(
            select(Candle.symbol, func.count(Candle.open_time).label("cnt"))
            .where(
                Candle.market_type == MARKET_TYPE_FUTURES,
                Candle.timeframe == timeframe,
                Candle.source == REAL_BINANCE_HISTORY_SOURCE,
            )
            .group_by(Candle.symbol)
            .having(func.count(Candle.open_time) >= min_bars_per_coin)
        ).all()
        if real_rows:
            symbols = sorted(str(r.symbol) for r in real_rows)
            real_only = True
        else:
            rows = session.execute(
                select(Candle.symbol, func.count(Candle.open_time).label("cnt"))
                .where(Candle.market_type == MARKET_TYPE_FUTURES, Candle.timeframe == timeframe)
                .group_by(Candle.symbol)
                .having(func.count(Candle.open_time) >= min_bars_per_coin)
            ).all()
            symbols = sorted(str(r.symbol) for r in rows)

    if not symbols:
        raise ValueError(
            f"Need at least 1 USDT-M futures symbol with >= {min_bars_per_coin} closed {timeframe} candles. "
            "Run 'Backfill Historical Data' first."
        )

    # Data fingerprint dedup: skip retraining when closed candle dataset has NOT changed!
    import hashlib

    fp_row = session.execute(
        select(func.count(Candle.open_time).label("cnt"), func.max(Candle.close_time).label("mx"))
        .where(
            Candle.market_type == MARKET_TYPE_FUTURES,
            Candle.timeframe == timeframe,
            Candle.symbol.in_(symbols),
        )
    ).one()
    fp_raw = f"{target_symbol}|{timeframe}|{horizon}|{','.join(sorted(symbols))}|{int(fp_row.cnt or 0)}|{fp_row.mx.isoformat() if fp_row.mx else ''}"
    data_fingerprint = hashlib.sha256(fp_raw.encode("utf-8")).hexdigest()[:24]

    if not force:
        latest_existing = session.scalar(
            select(ModelVersion)
            .where(
                ModelVersion.symbol == target_symbol,
                ModelVersion.market_type == MARKET_TYPE_FUTURES,
                ModelVersion.timeframe == timeframe,
            )
            .order_by(ModelVersion.created_at.desc(), ModelVersion.id.desc())
            .limit(1)
        )
        if (
            latest_existing is not None
            and isinstance(latest_existing.metrics_json, dict)
            and latest_existing.metrics_json.get("data_fingerprint") == data_fingerprint
        ):
            # Even when skipping retraining on unchanged candles, still demote any invalid active legacy model!
            prev_active = session.scalar(
                select(ModelVersion).where(
                    ModelVersion.symbol == target_symbol,
                    ModelVersion.market_type == MARKET_TYPE_FUTURES,
                    ModelVersion.status == "active",
                )
            )
            if prev_active is not None:
                pv_ok, pv_reasons = is_model_valid_for_active(
                    prev_active.metrics_json or {},
                    val_start=prev_active.val_start,
                    val_end=prev_active.val_end,
                    expected_timeframe=timeframe,
                    model_timeframe=prev_active.timeframe,
                )
                if not pv_ok:
                    prev_active.status = "invalid"
                    prev_active.approved_for_auto = False
                    prev_active.decision_reason = f"Demoted invalid active model: {'; '.join(pv_reasons)}"
                    bot_st = session.get(BotState, (target_symbol, MARKET_TYPE_FUTURES))
                    if bot_st is not None and bot_st.active_model_id == prev_active.id:
                        bot_st.active_model_id = None
                        if bot_st.execution_mode == EXECUTION_MODE_AUTO_DEMO:
                            bot_st.execution_mode = EXECUTION_MODE_SIGNAL_ONLY
                    session.commit()
            record_system_log(
                session,
                "INFO",
                "retraining",
                f"Skipped retraining {target_symbol}/{timeframe}: candle data unchanged (fp={data_fingerprint}); reusing {latest_existing.version_tag}.",
            )
            return latest_existing

    raw_btc_df = load_candles_df(session, "BTCUSDT", MARKET_TYPE_FUTURES, timeframe)
    btc_df: pd.DataFrame | None = None
    if not raw_btc_df.empty:
        btc_clean, _ = audit_demo_candles_quality(raw_btc_df)
        btc_df = btc_clean if not btc_clean.empty else None

    panels: list[pd.DataFrame] = []
    total_raw_bars = 0
    total_dropped_bars = 0
    total_spike_bars = 0
    total_outlier_labels_dropped = 0
    observed_sources: set[str] = set()

    for sym in symbols:
        raw_df = load_candles_df(session, sym, MARKET_TYPE_FUTURES, timeframe)
        if real_only and not raw_df.empty and "source" in raw_df.columns:
            raw_df = raw_df[raw_df["source"] == REAL_BINANCE_HISTORY_SOURCE].reset_index(drop=True)
        if len(raw_df) < min_bars_per_coin:
            continue
        if "source" in raw_df.columns:
            observed_sources.update(str(v) for v in raw_df["source"].dropna().unique().tolist())
        clean_df, q_stats = audit_demo_candles_quality(raw_df)
        total_raw_bars += q_stats["total_bars"]
        total_dropped_bars += q_stats["dropped_bars"]
        total_spike_bars += q_stats["spike_bars"]
        if len(clean_df) < min_bars_per_coin:
            continue

        fr_df = load_funding_rates_df(session, sym)
        feat = build_cross_coin_features(
            clean_df, btc_df=(None if sym == "BTCUSDT" else btc_df), funding_df=fr_df
        )
        feat["symbol"] = sym
        # Strict next-bar-open execution lag (prevents same-bar close look-ahead!)
        next_open = feat["open"].astype(float).shift(-1).replace(0.0, np.nan)
        exit_close = feat["close"].astype(float).shift(-horizon)
        feat["fwd_ret"] = (exit_close / next_open) - 1.0
        # Drop corrupted extreme demo return glitches (>50% over a single horizon)
        outlier_mask = feat["fwd_ret"].abs() > 0.50
        total_outlier_labels_dropped += int(outlier_mask.sum())
        feat.loc[outlier_mask, "fwd_ret"] = np.nan
        feat["target"] = (feat["fwd_ret"] > 0.0020).astype(int)
        feat = feat.dropna(subset=list(UNIVERSAL_FEATURE_COLS) + ["fwd_ret"])
        if len(feat) >= 80:
            panels.append(feat)

    if not panels:
        raise ValueError("Insufficient clean cross-coin feature rows after demo-data hygiene & indicator warmup.")

    panel = pd.concat(panels, ignore_index=True).sort_values(["open_time", "symbol"]).reset_index(drop=True)
    unique_times = np.sort(panel["open_time"].unique())
    if len(unique_times) < 120:
        raise ValueError(
            f"Need >= 120 common UTC timestamps across coins for purged walk-forward; got {len(unique_times)}."
        )

    # Purged expanding walk-forward folds on global UTC timestamps (strict +1 bar purge gap!)
    n_folds = 3
    min_train_ts = max(60, int(len(unique_times) * 0.50))
    remaining_ts = len(unique_times) - min_train_ts
    step_ts = max(15, remaining_ts // n_folds)

    oos_records: list[dict[str, Any]] = []
    feature_cols = list(UNIVERSAL_FEATURE_COLS)
    round_trip_cost = 0.0018  # 0.04%*2 taker + ~0.04% spread + ~0.06% slip + funding buffer
    stress_round_trip_cost = round_trip_cost * STRICT_GATE_STRESS_COST_MULTIPLIER  # 1.5x cost stress test!

    for f_idx in range(n_folds):
        val_start_i = min_train_ts + f_idx * step_ts
        val_end_i = min(val_start_i + step_ts, len(unique_times))
        # Strict purge: last training row's exit bar (train_end_i + horizon) MUST be strictly < val_start_i
        train_end_i = val_start_i - horizon - 1
        if train_end_i < 40 or val_end_i <= val_start_i:
            continue

        train_cutoff = unique_times[train_end_i]
        val_start_t = unique_times[val_start_i]
        val_end_t = unique_times[val_end_i - 1]

        tr = panel[panel["open_time"] <= train_cutoff]
        va = panel[(panel["open_time"] >= val_start_t) & (panel["open_time"] <= val_end_t)]
        if len(tr) < 50 or len(va) < 10:
            continue

        if tr["target"].nunique() < 2:
            probs = np.full(len(va), float(tr["target"].mean()))
        else:
            params = {
                "objective": "binary",
                "metric": "binary_logloss",
                "learning_rate": 0.05,
                "num_leaves": 15,
                "min_data_in_leaf": 20,
                "feature_fraction": 0.85,
                "bagging_fraction": 0.85,
                "bagging_freq": 1,
                "verbose": -1,
                "seed": 42 + f_idx,
                "num_threads": 2,
            }
            dtrain = lgb.Dataset(tr[feature_cols], label=tr["target"])
            booster = lgb.train(params, dtrain, num_boost_round=60)
            probs = booster.predict(va[feature_cols])

        for row_idx, prob in zip(va.index, probs):
            r = panel.loc[row_idx]
            signal = 1 if prob >= 0.56 else (-1 if prob <= 0.44 else 0)
            net_r = (signal * float(r["fwd_ret"]) - round_trip_cost) if signal != 0 else 0.0
            stress_net_r = (signal * float(r["fwd_ret"]) - stress_round_trip_cost) if signal != 0 else 0.0
            bh_r = float(r["fwd_ret"])
            ma_sig = 1 if float(r["ema_20_50_spread"]) > 0 else (-1 if float(r["ema_20_50_spread"]) < 0 else 0)
            ma_r = (ma_sig * float(r["fwd_ret"]) - round_trip_cost) if ma_sig != 0 else 0.0
            oos_records.append(
                {
                    "panel_idx": int(row_idx),
                    "open_time": pd.Timestamp(r["open_time"]),
                    "symbol": r["symbol"],
                    "prob": float(prob),
                    "conviction": abs(float(prob) - 0.5),
                    "signal": signal,
                    "net_ret": net_r,
                    "stress_net_ret": stress_net_r,
                    "bh_ret": bh_r,
                    "ma_ret": ma_r,
                    "fwd_ret": float(r["fwd_ret"]),
                }
            )

    if not oos_records:
        raise ValueError("Purged walk-forward produced zero OOS evaluation rows.")

    oos_df = pd.DataFrame(oos_records)
    # Strict wall-clock non-overlapping period spacing: next entry >= prev entry + horizon * bar_seconds
    bar_sec = _TIMEFRAME_TO_SECONDS.get(timeframe.lower(), 3600)
    horizon_delta = pd.Timedelta(seconds=max(1, horizon) * bar_sec)
    sampled_ts: list[pd.Timestamp] = []
    next_allowed: pd.Timestamp | None = None
    for ts in sorted(oos_df["open_time"].unique()):
        ts_pd = pd.Timestamp(ts)
        if next_allowed is None or ts_pd >= next_allowed:
            sampled_ts.append(ts_pd)
            next_allowed = ts_pd + horizon_delta

    oos_nonoverlap = oos_df[oos_df["open_time"].isin(sampled_ts)]

    # Portfolio sleeve return per non-overlapping period: cap at MAX_OPEN_TRADES (5) top-conviction coins,
    # each allocated 1/MAX_OPEN_TRADES of portfolio capital (matching real live risk constraint!)
    period_rows: list[dict[str, float]] = []
    selected_trade_rets: list[float] = []
    selected_stress_rets: list[float] = []
    for ts, grp in oos_nonoverlap.groupby("open_time", sort=True):
        active = grp[grp["signal"] != 0].sort_values("conviction", ascending=False).head(MAX_OPEN_TRADES)
        model_r = float(active["net_ret"].sum() / MAX_OPEN_TRADES) if not active.empty else 0.0
        stress_r = float(active["stress_net_ret"].sum() / MAX_OPEN_TRADES) if not active.empty else 0.0
        selected_trade_rets.extend(active["net_ret"].astype(float).tolist())
        selected_stress_rets.extend(active["stress_net_ret"].astype(float).tolist())

        ma_active = grp[grp["ma_ret"] != 0.0].head(MAX_OPEN_TRADES)
        ma_r = float(ma_active["ma_ret"].sum() / MAX_OPEN_TRADES) if not ma_active.empty else 0.0
        bh_r = float(grp["bh_ret"].mean())
        period_rows.append({"model_ret": model_r, "stress_ret": stress_r, "bh_ret": bh_r, "ma_ret": ma_r})

    per_period = pd.DataFrame(period_rows)
    trade_rets = pd.Series(selected_trade_rets, dtype=float)
    stress_trade_rets = pd.Series(selected_stress_rets, dtype=float)
    n_trades = int(len(trade_rets))
    win_rate = float((trade_rets > 0).mean()) if n_trades > 0 else 0.0
    expectancy_pct = float(trade_rets.mean()) if n_trades > 0 else 0.0
    gross_profit = float(trade_rets[trade_rets > 0].sum()) if n_trades > 0 else 0.0
    gross_loss = float(abs(trade_rets[trade_rets < 0].sum())) if n_trades > 0 else 0.0
    profit_factor = (gross_profit / gross_loss) if gross_loss > 1e-12 else (gross_profit if gross_profit > 0 else 0.0)

    stress_gp = float(stress_trade_rets[stress_trade_rets > 0].sum()) if n_trades > 0 else 0.0
    stress_gl = float(abs(stress_trade_rets[stress_trade_rets < 0].sum())) if n_trades > 0 else 0.0
    stress_pf = (stress_gp / stress_gl) if stress_gl > 1e-12 else (stress_gp if stress_gp > 0 else 0.0)

    periods_per_year = float(bars_per_year_for_timeframe(timeframe)) / max(1, horizon)

    def _portfolio_stats(series: pd.Series) -> dict[str, float]:
        eq = (1.0 + series.fillna(0.0)).cumprod()
        total_ret = float(eq.iloc[-1] - 1.0) if len(eq) else 0.0
        peak = eq.cummax()
        dd = float(((peak - eq) / peak.replace(0, np.nan)).max()) if len(eq) else 0.0
        std = float(series.std(ddof=1)) if len(series) > 1 else 0.0
        sharpe = float((series.mean() / std) * math.sqrt(periods_per_year)) if std > 1e-12 else 0.0
        return {
            "total_return_pct": round(total_ret, 6),
            "sharpe": round(sharpe, 4),
            "max_drawdown_pct": round(dd, 6),
        }

    m_stats = _portfolio_stats(per_period["model_ret"])
    stress_stats = _portfolio_stats(per_period["stress_ret"])
    bh_stats = _portfolio_stats(per_period["bh_ret"])
    ma_stats = _portfolio_stats(per_period["ma_ret"])
    deflated_sharpe = compute_deflated_sharpe(m_stats["sharpe"], variants_tried=max(2, n_folds))

    # Fit final universal booster STRICTLY on data <= final_train_cutoff (before val_start - purge)
    # so the persisted artifact NEVER trains on ANY validation / comparison bar!
    final_train_end_idx = max(40, min_train_ts - horizon - 1)
    final_train_cutoff_ts = _to_utc_timestamp(unique_times[final_train_end_idx])
    assert final_train_cutoff_ts is not None
    final_train_cutoff_dt = final_train_cutoff_ts.to_pydatetime()
    fit_panel = panel[panel["open_time"] <= unique_times[final_train_end_idx]]
    if len(fit_panel) < 50:
        fit_panel = panel.iloc[: max(50, min_train_ts)]

    final_params = {
        "objective": "binary",
        "metric": "binary_logloss",
        "learning_rate": 0.05,
        "num_leaves": 15,
        "min_data_in_leaf": 20,
        "feature_fraction": 0.85,
        "bagging_fraction": 0.85,
        "bagging_freq": 1,
        "verbose": -1,
        "seed": 42,
        "num_threads": 2,
    }
    if fit_panel["target"].nunique() < 2:
        y_fit = fit_panel["target"].copy()
        y_fit.iloc[0] = 1 - int(y_fit.iloc[0])
        final_booster = lgb.train(final_params, lgb.Dataset(fit_panel[feature_cols], label=y_fit), num_boost_round=10)
    else:
        final_booster = lgb.train(
            final_params,
            lgb.Dataset(fit_panel[feature_cols], label=fit_panel["target"]),
            num_boost_round=75,
        )

    out_dir = artifacts_dir or get_settings().model_artifacts_dir
    tag = f"v{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}_allcoin_{uuid.uuid4().hex[:6]}"

    val_start_dt = pd.Timestamp(unique_times[min_train_ts]).to_pydatetime()
    val_end_dt = pd.Timestamp(unique_times[-1]).to_pydatetime()
    oos_days_val = max(0.0, (val_end_dt - val_start_dt).total_seconds() / 86400.0)
    bad_bar_ratio = round(total_dropped_bars / total_raw_bars, 6) if total_raw_bars > 0 else 0.0
    detected_data_source = (
        REAL_BINANCE_HISTORY_SOURCE
        if (observed_sources and observed_sources == {REAL_BINANCE_HISTORY_SOURCE})
        else (",".join(sorted(observed_sources)) if observed_sources else "unknown")
    )
    beats_bh = m_stats["total_return_pct"] > bh_stats["total_return_pct"]
    beats_ma = m_stats["total_return_pct"] > ma_stats["total_return_pct"]

    metrics_json: dict[str, Any] = {
        **m_stats,
        "profit_factor": round(profit_factor, 4),
        "win_rate": round(win_rate, 4),
        "expectancy_pct": round(expectancy_pct, 6),
        "deflated_sharpe": round(deflated_sharpe, 4),
        "stress_1_5x_return_pct": round(stress_stats["total_return_pct"], 6),
        "stress_1_5x_profit_factor": round(stress_pf, 4),
        "oos_days": round(oos_days_val, 2),
        "oos_trades": n_trades,
        "oos_periods": int(len(per_period)),
        "coins_trained": len(panels),
        "symbols_trained": sorted(panel["symbol"].unique().tolist()),
        "data_source": detected_data_source,
        "beats_buy_and_hold": beats_bh,
        "beats_ma_crossover": beats_ma,
        "feature_cols": feature_cols,
        "data_fingerprint": data_fingerprint,
        "timeframe": timeframe,
        "horizon_bars": horizon,
        "horizon_hours": round((horizon * bar_sec) / 3600.0, 2),
        "purge_gap_bars": horizon + 1,
        "execution_lag_verified": True,
        "non_overlapping_verified": True,
        "strict_train_cutoff_enforced": True,
        "final_fit_cutoff_utc": final_train_cutoff_dt.isoformat(),
        "max_concurrent_slots": MAX_OPEN_TRADES,
        "bad_demo_bars_dropped": total_dropped_bars,
        "bad_demo_spike_bars": total_spike_bars,
        "bad_demo_outlier_labels_dropped": total_outlier_labels_dropped,
        "bad_demo_bar_ratio": bad_bar_ratio,
    }
    integrity_audit = audit_model_metrics(
        metrics_json, val_start=val_start_dt, val_end=val_end_dt, multi_coin=True
    )
    metrics_json["integrity_audit"] = integrity_audit
    model_valid, model_invalid_reasons = is_model_valid_for_active(
        metrics_json, val_start=val_start_dt, val_end=val_end_dt, multi_coin=True
    )
    metrics_json["valid_for_active"] = model_valid
    metrics_json["invalid_reasons"] = model_invalid_reasons

    # Stricter approved gate: MUST pass every real-data, 90d OOS, >=100 trades, PF>=1.25,
    # Sharpe 0.8–3.5, deflated Sharpe>0, DD<=15%, expectancy>=+0.10%, 1.5x stress & baseline check!
    approved = bool(model_valid and not integrity_audit["suspicious"] and beats_bh and beats_ma)

    if approved and model_valid:
        assessment = (
            f"Universal model beat Buy-and-Hold ({bh_stats['total_return_pct']:.2%}) and "
            f"MA baseline ({ma_stats['total_return_pct']:.2%}) with OOS net return "
            f"{m_stats['total_return_pct']:.2%} and Sharpe {m_stats['sharpe']:.2f} "
            f"(verified non-overlapping, next-bar-open, strict train cutoff, demo spikes cleaned)."
        )
    else:
        flag_note = (
            f" Validity/audit flags: {'; '.join(model_invalid_reasons)}"
            if model_invalid_reasons
            else ""
        )
        assessment = (
            f"HONEST OOS REPORT: Model did NOT pass validity/approval gate "
            f"(OOS net={m_stats['total_return_pct']:.2%}, Sharpe={m_stats['sharpe']:.2f}, "
            f"PF={profit_factor:.2f}, trades={n_trades}; Buy-Hold={bh_stats['total_return_pct']:.2%}, "
            f"MA={ma_stats['total_return_pct']:.2%}).{flag_note} Cannot be ACTIVE; auto-demo remains BLOCKED."
        )

    baseline_json = {
        "buy_and_hold": bh_stats,
        "ma_crossover": ma_stats,
        "beats_buy_and_hold": beats_bh,
        "beats_ma_crossover": beats_ma,
        "honest_assessment": assessment,
    }

    target_sym = target_symbol.upper().strip() or ALL_MARKET_AI_SYMBOL
    art_path = save_model_artifact(
        final_booster,
        out_dir,
        target_sym,
        MARKET_TYPE_FUTURES,
        tag,
        {"metrics": metrics_json, "baselines": baseline_json, "features": feature_cols},
    )

    now = datetime.now(timezone.utc)
    # Archive/demote previous active model ONLY using strictly post-cutoff data (after BOTH models' training cutoffs!)
    prev_active = session.scalar(
        select(ModelVersion).where(
            ModelVersion.symbol == target_sym,
            ModelVersion.market_type == MARKET_TYPE_FUTURES,
            ModelVersion.status == "active",
        )
    )
    prev_valid = True
    prev_invalid_reasons: list[str] = []
    beats_prev = True
    same_period_cmp: dict[str, Any] | None = None
    if prev_active is not None:
        prev_m = prev_active.metrics_json or {}
        prev_valid, prev_invalid_reasons = is_model_valid_for_active(
            prev_m,
            val_start=prev_active.val_start,
            val_end=prev_active.val_end,
            expected_timeframe=timeframe,
            model_timeframe=prev_active.timeframe,
        )
        prev_stored_ret = float(prev_m.get("total_return_pct", -999.0))
        prev_stored_sharpe = float(prev_m.get("sharpe", -999.0))
        prev_art_ok = bool(prev_active.artifact_path and Path(prev_active.artifact_path).is_file())

        # True training cutoff of prev_active:
        # Legacy models (like e8ee37) fit final_booster on the ENTIRE panel up to val_end!
        # Only models with strict_train_cutoff_enforced=True stopped training at final_fit_cutoff_utc.
        if prev_m.get("strict_train_cutoff_enforced") and prev_m.get("final_fit_cutoff_utc"):
            prev_true_cutoff = _to_utc_timestamp(prev_m.get("final_fit_cutoff_utc"))
        else:
            c1 = _to_utc_timestamp(prev_active.train_end)
            c2 = _to_utc_timestamp(prev_active.val_end)
            if c1 is not None and c2 is not None:
                prev_true_cutoff = max(c1, c2)
            else:
                prev_true_cutoff = c2 or c1

        both_cutoff = (
            max(prev_true_cutoff, final_train_cutoff_ts)
            if prev_true_cutoff is not None
            else final_train_cutoff_ts
        )
        min_eval_open_ts = both_cutoff + horizon_delta

        oos_open_utc = pd.to_datetime(oos_nonoverlap["open_time"], utc=True)
        post_mask = oos_open_utc > min_eval_open_ts
        oos_post_cutoff = oos_nonoverlap.loc[post_mask].copy()
        overlap_rows_excluded = int((~post_mask).sum())
        overlap_periods_excluded = int(
            oos_nonoverlap.loc[~post_mask, "open_time"].nunique()
        )
        active_trained_on_comparison_period = bool(
            prev_true_cutoff is not None and overlap_periods_excluded > 0
        )

        # Recompute challenger metrics on the EXACT same post-cutoff unseen window
        challenger_cmp_ret = m_stats["total_return_pct"]
        challenger_cmp_sharpe = m_stats["sharpe"]
        challenger_cmp_dd = m_stats["max_drawdown_pct"]
        challenger_cmp_trades = n_trades

        active_eval_ret: float | None = prev_stored_ret
        active_eval_sharpe: float | None = prev_stored_sharpe
        active_eval_dd: float | None = float(prev_m.get("max_drawdown_pct", 0.0))
        active_eval_trades = int(prev_m.get("oos_trades", 0))
        comparison_mode = "stored_fallback_missing_artifact"

        if oos_post_cutoff.empty:
            comparison_mode = "no_post_cutoff_overlap_excluded"
            active_eval_ret = None
            active_eval_sharpe = None
            active_eval_dd = None
            active_eval_trades = 0
            # Never score prev_active in-sample!
            # If prev_active is invalid (audit warning / negative OOS / wrong tf), it cannot block a valid challenger.
            # If prev_active is valid, cannot dethrone it without post-cutoff unseen data.
            beats_prev = not prev_valid
        elif prev_art_ok:
            try:
                prev_booster = lgb.Booster(model_file=str(prev_active.artifact_path))
                prev_feat_names = prev_booster.feature_name()
                use_cols = (
                    list(prev_feat_names)
                    if prev_feat_names and all(c in panel.columns for c in prev_feat_names)
                    else feature_cols
                )
                if len(use_cols) == prev_booster.num_feature():
                    eval_rows = panel.loc[oos_post_cutoff["panel_idx"].values]
                    prev_probs = prev_booster.predict(eval_rows[use_cols])
                    prev_df = oos_post_cutoff[["open_time", "symbol", "fwd_ret"]].copy()
                    prev_df["prob"] = np.asarray(prev_probs, dtype=float)
                    prev_df["conviction"] = (prev_df["prob"] - 0.5).abs()
                    prev_df["signal"] = np.where(
                        prev_df["prob"] >= 0.56, 1, np.where(prev_df["prob"] <= 0.44, -1, 0)
                    )
                    prev_df["net_ret"] = np.where(
                        prev_df["signal"] != 0,
                        prev_df["signal"] * prev_df["fwd_ret"] - round_trip_cost,
                        0.0,
                    )
                    prev_period_rets: list[float] = []
                    prev_sel_trades = 0
                    for _ts, pgrp in prev_df.groupby("open_time", sort=True):
                        p_act = (
                            pgrp[pgrp["signal"] != 0]
                            .sort_values("conviction", ascending=False)
                            .head(MAX_OPEN_TRADES)
                        )
                        prev_period_rets.append(
                            float(p_act["net_ret"].sum() / MAX_OPEN_TRADES) if not p_act.empty else 0.0
                        )
                        prev_sel_trades += int(len(p_act))
                    prev_stats_same = _portfolio_stats(pd.Series(prev_period_rets, dtype=float))
                    active_eval_ret = prev_stats_same["total_return_pct"]
                    active_eval_sharpe = prev_stats_same["sharpe"]
                    active_eval_dd = prev_stats_same["max_drawdown_pct"]
                    active_eval_trades = prev_sel_trades

                    # Score challenger on the EXACT SAME post-cutoff bars!
                    ch_period_rets: list[float] = []
                    ch_sel_trades = 0
                    for _ts, cgrp in oos_post_cutoff.groupby("open_time", sort=True):
                        c_act = (
                            cgrp[cgrp["signal"] != 0]
                            .sort_values("conviction", ascending=False)
                            .head(MAX_OPEN_TRADES)
                        )
                        ch_period_rets.append(
                            float(c_act["net_ret"].sum() / MAX_OPEN_TRADES) if not c_act.empty else 0.0
                        )
                        ch_sel_trades += int(len(c_act))
                    ch_stats_same = _portfolio_stats(pd.Series(ch_period_rets, dtype=float))
                    challenger_cmp_ret = ch_stats_same["total_return_pct"]
                    challenger_cmp_sharpe = ch_stats_same["sharpe"]
                    challenger_cmp_dd = ch_stats_same["max_drawdown_pct"]
                    challenger_cmp_trades = ch_sel_trades
                    comparison_mode = "post_both_cutoffs_head_to_head"
                    beats_prev = (
                        not prev_valid
                        or (
                            challenger_cmp_ret > active_eval_ret
                            and challenger_cmp_sharpe >= active_eval_sharpe
                        )
                    )
                else:
                    beats_prev = (
                        not prev_valid
                        or (
                            m_stats["total_return_pct"] > prev_stored_ret
                            and m_stats["sharpe"] >= prev_stored_sharpe
                        )
                    )
            except Exception as cmp_exc:
                comparison_mode = f"stored_fallback_eval_error:{type(cmp_exc).__name__}"
                beats_prev = (
                    not prev_valid
                    or (
                        m_stats["total_return_pct"] > prev_stored_ret
                        and m_stats["sharpe"] >= prev_stored_sharpe
                    )
                )
        else:
            beats_prev = (
                not prev_valid
                or (
                    m_stats["total_return_pct"] > prev_stored_ret
                    and m_stats["sharpe"] >= prev_stored_sharpe
                )
            )

        post_start_iso = (
            _to_utc_timestamp(oos_post_cutoff["open_time"].min()).isoformat()
            if not oos_post_cutoff.empty
            else None
        )
        post_end_iso = (
            _to_utc_timestamp(oos_post_cutoff["open_time"].max()).isoformat()
            if not oos_post_cutoff.empty
            else None
        )
        same_period_cmp = {
            "comparison_mode": comparison_mode,
            "active_version_tag": prev_active.version_tag,
            "active_model_valid": prev_valid,
            "active_invalid_reasons": prev_invalid_reasons,
            "active_train_cutoff_utc": prev_true_cutoff.isoformat() if prev_true_cutoff is not None else None,
            "challenger_train_cutoff_utc": final_train_cutoff_dt.isoformat(),
            "combined_cutoff_utc": both_cutoff.isoformat(),
            "active_trained_on_comparison_period": active_trained_on_comparison_period,
            "overlap_rows_excluded": overlap_rows_excluded,
            "overlap_periods_excluded": overlap_periods_excluded,
            "post_cutoff_periods": int(oos_post_cutoff["open_time"].nunique()) if not oos_post_cutoff.empty else 0,
            "eval_start_utc": post_start_iso,
            "eval_end_utc": post_end_iso,
            "round_trip_cost": round_trip_cost,
            "challenger_return_pct": challenger_cmp_ret,
            "challenger_sharpe": challenger_cmp_sharpe,
            "challenger_max_drawdown_pct": challenger_cmp_dd,
            "challenger_trades": challenger_cmp_trades,
            "active_same_period_return_pct": active_eval_ret,
            "active_same_period_sharpe": active_eval_sharpe,
            "active_same_period_max_drawdown_pct": active_eval_dd,
            "active_same_period_trades": active_eval_trades,
            "active_stored_legacy_return_pct": prev_stored_ret,
            "active_stored_legacy_sharpe": prev_stored_sharpe,
            "challenger_wins": beats_prev,
        }
        baseline_json["same_period_comparison"] = same_period_cmp
        baseline_json["beats_active_model"] = beats_prev
        if not prev_valid:
            assessment = (
                f"DEMOTED INVALID ACTIVE MODEL ({prev_active.version_tag}: {'; '.join(prev_invalid_reasons)}). "
                + (
                    f"Challenger promoted ({challenger_cmp_ret:.2%}/Sharpe={challenger_cmp_sharpe:.2f})."
                    if (approved and model_valid)
                    else f"Challenger also rejected ({'; '.join(model_invalid_reasons) or 'did not pass approval gate'}); No valid model active (signal-only)."
                )
            )
            baseline_json["honest_assessment"] = assessment
        elif comparison_mode == "no_post_cutoff_overlap_excluded":
            assessment = (
                f"NO POST-CUTOFF OVERLAP: active {prev_active.version_tag} trained through "
                f"{prev_true_cutoff.isoformat() if prev_true_cutoff is not None else 'unknown'}; "
                f"excluded {overlap_periods_excluded} overlapping period(s). Kept {prev_active.version_tag}."
            )
            baseline_json["honest_assessment"] = assessment
        elif not beats_prev:
            assessment = (
                f"CHALLENGER REJECTED (kept {prev_active.version_tag}, {comparison_mode}): "
                f"challenger post-cutoff OOS net={challenger_cmp_ret:.2%}/Sharpe={challenger_cmp_sharpe:.2f} "
                f"did not beat active {active_eval_ret:.2%}/{active_eval_sharpe:.2f}."
            )
            baseline_json["honest_assessment"] = assessment
        else:
            assessment = (
                f"CHALLENGER BEAT ACTIVE ({prev_active.version_tag}, {comparison_mode}): "
                f"challenger {challenger_cmp_ret:.2%}/Sharpe={challenger_cmp_sharpe:.2f} vs "
                f"active {active_eval_ret:.2%}/{active_eval_sharpe:.2f}. "
                + ("Approved & promoted." if (approved and model_valid) else "Blocked from ACTIVE/auto_demo by validity/approval gate.")
            )
            baseline_json["honest_assessment"] = assessment

    # NEVER promote a model with an audit warning or negative OOS return to ACTIVE (even when prev_active is None!)
    status_val = "active" if (approved and model_valid and beats_prev) else "rejected"
    if prev_active is not None:
        if status_val == "active":
            prev_active.status = "archived"
        elif not prev_valid:
            prev_active.status = "invalid"
            prev_active.approved_for_auto = False
            prev_active.decision_reason = (
                f"Demoted from ACTIVE (invalid): {'; '.join(prev_invalid_reasons)}"
            )

    mv = ModelVersion(
        symbol=target_sym,
        market_type=MARKET_TYPE_FUTURES,
        timeframe=timeframe,
        version_tag=tag,
        artifact_path=str(art_path),
        train_start=pd.Timestamp(unique_times[0]).to_pydatetime(),
        train_end=final_train_cutoff_dt,
        val_start=val_start_dt,
        val_end=val_end_dt,
        metrics_json=metrics_json,
        baseline_comparison_json=baseline_json,
        status=status_val,
        approved_for_auto=bool(approved and model_valid),
        decision_reason=assessment,
        promoted_at=now if status_val == "active" else None,
    )
    session.add(mv)
    session.flush()

    bot = get_or_create_bot_state(
        session, target_sym, MARKET_TYPE_FUTURES, leverage=2, leverage_mode="auto"
    )
    if status_val == "active":
        bot.active_model_id = mv.id
    elif prev_active is not None and not prev_valid:
        bot.active_model_id = None
        if bot.execution_mode == EXECUTION_MODE_AUTO_DEMO:
            bot.execution_mode = EXECUTION_MODE_SIGNAL_ONLY
    session.commit()
    session.refresh(mv)

    record_system_log(
        session,
        "INFO",
        "universal_ai",
        f"Trained {target_sym} model {tag} across {len(panels)} coins: status={status_val} approved={approved}",
    )
    return mv


# Conservative Binance USDT-M minimum order notional estimates (used when live exchangeInfo filter not supplied)
DEFAULT_MIN_NOTIONAL_BY_SYMBOL: dict[str, float] = {
    "BTCUSDT": 100.0,
    "ETHUSDT": 20.0,
}
DEFAULT_ALTCOIN_MIN_NOTIONAL: float = 5.0


def run_all_market_ai_scan(
    session: Session,
    collect_candles: bool = True,
    shortlist_n: int = 40,
    candle_limit: int = 60,
    min_edge_pct: float | None = None,
    timeframe: str = "1h",
    now_utc: datetime | None = None,
    news_fetcher=None,
    executor_factory=None,
    account_equity: float | None = None,
    min_notional_by_symbol: dict[str, float] | None = None,
    http_client: httpx.Client | None = None,
    screened_override: tuple[list[ScreenedCoin], list[ScreenedCoin]] | None = None,
) -> dict[str, Any]:
    """Run full two-stage ALL-COIN AI scan + dynamic per-coin auto-leverage + TradingSettings.

    Supports both `30m` (v1.0 Auto Run) and `1h` closed candles, `$100` simulated demo capital
    with strict min-order risk-skip protection, and `experimental_demo_auto` (DEMO ONLY).
    """
    assert_paper_demo_mode(get_settings().trading_mode)
    now = now_utc or datetime.now(timezone.utc)
    bot = get_or_create_bot_state(
        session, ALL_MARKET_AI_SYMBOL, MARKET_TYPE_FUTURES, leverage=2, leverage_mode="auto"
    )
    ts_row = get_or_create_trading_settings(session)
    ts_dict = serialize_trading_settings(ts_row)
    eff_equity_base = (
        float(account_equity)
        if account_equity is not None
        else float(getattr(ts_row, "simulated_capital_usdt", 100.0) or 100.0)
    )
    eff_min_edge = (
        float(min_edge_pct)
        if min_edge_pct is not None
        else float(ts_row.min_expected_net_return_pct)
    )
    eff_min_conf = float(ts_row.min_ai_confidence)
    eff_sl_mult = float(ts_row.sl_atr_multiplier)
    eff_tp_rr = float(ts_row.tp_rr_ratio)
    eff_max_hold = int(ts_row.max_hold_bars)
    eff_risk_pct = min(float(ts_row.risk_per_trade_pct), MAX_RISK_PER_TRADE_PCT)
    eff_open_risk_pct = min(float(ts_row.max_total_open_risk_pct), MAX_TOTAL_OPEN_RISK_PCT)
    eff_daily_loss_pct = min(float(ts_row.daily_loss_limit_pct), 0.03)
    eff_max_open = min(int(ts_row.max_open_trades), MAX_OPEN_TRADES)

    # 1. Stage 1: Full-market screener
    if screened_override is not None:
        all_screened, shortlist = screened_override
    else:
        all_screened, shortlist = fetch_and_screen_all_usdtm_perpetuals(
            shortlist_n=shortlist_n, now_utc=now, client=http_client
        )

    # Cross-bot duplicate position guard: read ALL open demo positions across all bots & markets
    open_trades = list(
        session.scalars(
            select(Trade).where(
                Trade.account_env == ACCOUNT_ENV_DEMO,
                Trade.status == "open",
            )
        ).all()
    )
    open_syms = {normalize_exchange_symbol(t.symbol) for t in open_trades}
    shortlist_syms = [c.symbol for c in shortlist]
    symbols_to_sync = list(dict.fromkeys(["BTCUSDT"] + shortlist_syms + sorted(open_syms)))

    # 2. Collect closed UTC candles (30m or 1h) for shortlisted coins + open positions
    candles_inserted = 0
    sync_errors: list[str] = []
    if collect_candles:
        owns = http_client is None
        client = http_client or httpx.Client(timeout=15.0)
        try:
            for sym in symbols_to_sync:
                try:
                    raw = fetch_binance_klines(
                        sym, MARKET_TYPE_FUTURES, timeframe, limit=candle_limit, client=client
                    )
                    rep = ingest_candles(
                        session, raw, sym, MARKET_TYPE_FUTURES, timeframe, "binance_demo_futures", now_utc=now
                    )
                    candles_inserted += rep.rows_inserted
                except Exception as exc:
                    sync_errors.append(f"{sym}: {redact_text(str(exc))}")
        finally:
            if owns:
                client.close()

    # 3. Market Safety Filter evaluation
    btc_df = load_candles_df(session, "BTCUSDT", MARKET_TYPE_FUTURES, timeframe)
    if btc_df.empty and timeframe != "1h":
        btc_df = load_candles_df(session, "BTCUSDT", MARKET_TYPE_FUTURES, "1h")
    latest_btc_close = (
        pd.Timestamp(btc_df["close_time"].iloc[-1]).to_pydatetime() if not btc_df.empty else None
    )
    atr_pct_btc: float | None = None
    atr_z_btc: float | None = None
    last_abs_ret_btc: float | None = None
    if len(btc_df) >= 80:
        btc_mtf = compute_mtf_analysis(btc_df, compute_volume_profile=False)
        last_b = btc_mtf.iloc[-1]
        if pd.notna(last_b["atr_14"]) and float(last_b["close"]) > 0:
            atr_pct_btc = float(last_b["atr_14"]) / float(last_b["close"])
            atr_series = (btc_mtf["atr_14"] / btc_mtf["close"]).dropna()
            if len(atr_series) >= 72:
                tail = atr_series.iloc[-72:]
                sd = float(tail.std(ddof=0))
                if sd > 1e-12:
                    atr_z_btc = float((tail.iloc[-1] - tail.mean()) / sd)
        if pd.notna(last_b["log_ret_1"]):
            last_abs_ret_btc = abs(float(last_b["log_ret_1"]))

    news_snap = news_fetcher() if news_fetcher is not None else fetch_untrusted_news_snapshot(now_utc=now)
    incident_reg = load_incident_first_seen_from_db(session)
    safety_decision = evaluate_market_safety(
        now_utc=now,
        latest_candle_close_utc=latest_btc_close,
        news_snapshot=news_snap,
        atr_pct_14=atr_pct_btc,
        atr_zscore_72=atr_z_btc,
        last_bar_abs_return=last_abs_ret_btc,
        incident_first_seen=incident_reg,
    )
    persist_and_notify_safety_decision(
        session, safety_decision, symbol=ALL_MARKET_AI_SYMBOL, notify_email=False
    )

    # 4. Load universal AI model ONLY if valid (no audit warnings, positive OOS return, matching timeframe!)
    active_model = session.get(ModelVersion, bot.active_model_id) if bot.active_model_id else None
    active_model_valid = False
    active_model_invalid_reasons: list[str] = ["No valid model"]
    booster: lgb.Booster | None = None
    if active_model is not None:
        active_model_valid, active_model_invalid_reasons = is_model_valid_for_active(
            active_model.metrics_json,
            val_start=active_model.val_start,
            val_end=active_model.val_end,
            expected_timeframe=timeframe,
            model_timeframe=active_model.timeframe,
        )
        if active_model_valid and Path(active_model.artifact_path).exists():
            try:
                booster = lgb.Booster(model_file=active_model.artifact_path)
            except Exception:
                booster = None
                active_model_valid = False
                active_model_invalid_reasons = ["Model artifact could not be loaded."]
        elif not active_model_valid:
            booster = None

    # 5. Score every shortlisted coin with AI model + dynamic per-coin auto-leverage
    screen_map = {c.symbol: c for c in all_screened}
    bracket_cache = get_leverage_bracket_cache()
    batch_id = f"allcoin_{now.strftime('%Y%m%dT%H%M%SZ')}_{uuid.uuid4().hex[:6]}"
    returns_by_symbol: dict[str, pd.Series] = {}
    scored_rows: list[dict[str, Any]] = []

    for coin in shortlist:
        df = load_candles_df(session, coin.symbol, MARKET_TYPE_FUTURES, timeframe)
        if len(df) < 60 and timeframe != "1h":
            df = load_candles_df(session, coin.symbol, MARKET_TYPE_FUTURES, "1h")
        if len(df) < 60:
            continue
        fr_df = load_funding_rates_df(session, coin.symbol)
        feat = build_cross_coin_features(
            df, btc_df=(None if coin.symbol == "BTCUSDT" else btc_df), funding_df=fr_df
        )
        latest = feat.iloc[-1]
        returns_by_symbol[coin.symbol] = feat["log_ret_1"].dropna()

        close_px = float(latest["close"])
        atr_14 = float(latest["atr_14"]) if pd.notna(latest["atr_14"]) else close_px * 0.015
        atr_pct = (atr_14 / close_px) if close_px > 0 else 0.015
        mtf_bias = int(latest.get("mtf_trend_bias", 0) or 0)
        bar_close_dt = pd.Timestamp(latest["close_time"]).to_pydatetime()

        # AI probability or causal MTF fallback (strictly observation-only if no approved model)
        if booster is not None:
            x_row = pd.DataFrame([{c: float(latest[c]) if pd.notna(latest[c]) else 0.0 for c in UNIVERSAL_FEATURE_COLS}])
            prob_up = float(booster.predict(x_row)[0])
        else:
            # Causal MTF + momentum score mapped smoothly to [0.35, 0.65]
            mtf_sig = int(latest.get("mtf_entry_signal", 0) or 0)
            mom = float(latest.get("ret_4") or 0.0)
            if mtf_sig > 0:
                prob_up = 0.62
            elif mtf_sig < 0:
                prob_up = 0.38
            else:
                prob_up = float(np.clip(0.5 + mom * 3.0, 0.42, 0.58))

        direction = "long" if prob_up >= 0.54 else ("short" if prob_up <= 0.46 else "no_trade")
        confidence = prob_up if direction == "long" else ((1.0 - prob_up) if direction == "short" else 0.5)
        edge_strength = abs(prob_up - 0.5) * 2.0  # 0..1
        expected_gross = edge_strength * max(atr_pct * 2.5, 0.008)

        # Round-trip fees (0.08%) + spread + slippage (~0.04%) + 12h funding cost
        spread_frac = coin.spread_bps / 10_000.0
        funding_cost = (coin.funding_rate_8h * 1.5) if direction == "long" else (-coin.funding_rate_8h * 1.5)
        est_cost = 0.0008 + spread_frac + 0.0004 + max(funding_cost, 0.0)
        expected_net = (expected_gross - est_cost) if direction != "no_trade" else -est_cost

        sl_dist = max(atr_14 * eff_sl_mult, close_px * 0.005)
        sl_dist_pct = sl_dist / close_px if close_px > 0 else 0.0
        stop_loss = (close_px - sl_dist) if direction != "short" else (close_px + sl_dist)
        take_profit = (
            (close_px + sl_dist * eff_tp_rr)
            if direction != "short"
            else (close_px - sl_dist * eff_tp_rr)
        )

        # Condition #1: NEVER clamp an invalid stop-loss — skip this coin cleanly so one extreme/glitch coin
        # never crashes the entire 40-coin ALL_MARKET_AI scan cycle!
        sl_invalid = (
            close_px <= 0.0
            or stop_loss <= 0.0
            or (direction != "short" and stop_loss >= close_px)
            or (direction == "short" and stop_loss <= close_px)
        )
        if sl_invalid:
            session.add(
                ScannerSignal(
                    scan_batch_id=batch_id,
                    symbol=coin.symbol,
                    market_type=MARKET_TYPE_FUTURES,
                    side=direction,
                    expected_gross_return=round(expected_gross, 6),
                    expected_net_return=round(expected_net, 6),
                    estimated_cost=round(est_cost, 6),
                    spread_bps=round(coin.spread_bps, 4),
                    funding_rate_8h=coin.funding_rate_8h,
                    entry_price=max(close_px, 0.0),
                    stop_loss=None,
                    take_profit=None,
                    max_hold_bars=eff_max_hold,
                    correlation_max=0.0,
                    selected_leverage=None,
                    coin_exchange_max_leverage=None,
                    leverage_reason="Skipped: invalid stop-loss (<=0 or wrong side of entry); never clamped.",
                    confidence=round(confidence, 4),
                    mtf_alignment=mtf_bias,
                    margin_required_usdt=None,
                    action_taken="skipped_invalid_stop_loss",
                    reason=(
                        f"Skipped {coin.symbol}: invalid stop_loss={stop_loss:.6f} vs entry={close_px:.6f} "
                        f"(ATR={atr_14:.6f}, mult={eff_sl_mult}); refused to clamp."
                    ),
                    model_version_id=active_model.id if active_model else None,
                )
            )
            continue

        # Size strictly from divided risk budget (<= 1% per trade, <= 3% total across up to 10 trades)
        # FIRST — leverage NEVER increases dollar risk!
        effective_equity = eff_equity_base * (0.5 if safety_decision.decision == DECISION_REDUCE else 1.0)
        slot_risk_pct = min(
            eff_risk_pct,
            (eff_open_risk_pct / max(1, eff_max_open)) if eff_max_open > 3 else eff_risk_pct,
        )
        risk_dollars = effective_equity * slot_risk_pct
        qty_by_risk = risk_dollars / max(sl_dist, 1e-9)
        planned_notional = qty_by_risk * close_px

        # Min-order risk limit check ($100 simulated capital protection!):
        # Account for exact Binance exchangeInfo stepSize (e.g. ENJUSDT stepSize=1) & MIN_NOTIONAL!
        coin_min_notional = (
            min_notional_by_symbol.get(coin.symbol)
            if (min_notional_by_symbol and coin.symbol in min_notional_by_symbol)
            else max(
                float(getattr(coin, "min_notional", DEFAULT_ALTCOIN_MIN_NOTIONAL) or DEFAULT_ALTCOIN_MIN_NOTIONAL),
                DEFAULT_MIN_NOTIONAL_BY_SYMBOL.get(coin.symbol, DEFAULT_ALTCOIN_MIN_NOTIONAL),
            )
        )
        coin_min_qty = float(getattr(coin, "min_qty", 0.0001) or 0.0001)
        coin_qty_step = float(getattr(coin, "qty_step", 0.0001) or 0.0001)

        is_aggressive_demo = bool(
            getattr(ts_row, "sizing_profile", "standard") == "aggressive_demo"
            and getattr(ts_row, "aggressive_confirmed_at", None) is not None
        )
        bracket = bracket_cache.get_bracket(coin.symbol, notional_usdt=planned_notional)

        if is_aggressive_demo and safety_decision.decision != DECISION_PAUSE:
            from app.risk.aggressive_profile import compute_aggressive_demo_sizing
            from app.risk.dynamic_leverage import DynamicLeverageResult

            listing_days = (
                (now - coin.onboard_date_utc).total_seconds() / 86400.0
                if coin.onboard_date_utc is not None
                else None
            )
            agg_res = compute_aggressive_demo_sizing(
                symbol=coin.symbol,
                side=direction if direction in ("long", "short") else "long",
                entry_price=close_px,
                stop_loss=stop_loss,
                wallet_usdt=eff_equity_base,
                coin_exchange_max_leverage=bracket.max_leverage,
                mmr=bracket.mmr,
                safety_filter_decision=safety_decision.decision,
                quote_volume_24h=coin.quote_volume_24h,
                listing_age_days=listing_days,
                user_max_leverage=int(ts_row.max_leverage),
            )
            risk_dollars = agg_res.max_loss_cap_usdt
            planned_notional = agg_res.notional_usdt
            lev_res = DynamicLeverageResult(
                symbol=coin.symbol,
                selected_leverage=agg_res.selected_leverage,
                safe_leverage=agg_res.selected_leverage,
                min_leverage_requested=agg_res.tier_min_leverage,
                max_leverage_requested=agg_res.tier_max_leverage,
                coin_exchange_max_leverage=agg_res.coin_exchange_max_leverage,
                mmr=bracket.mmr,
                sl_ceiling_leverage=agg_res.sl_ceiling_leverage,
                volatility_tier_cap=agg_res.tier_max_leverage,
                safety_cap=agg_res.selected_leverage,
                isolated_margin_required=agg_res.actual_margin_usdt,
                leverage_reason=agg_res.reason,
                skipped_below_min_leverage=False,
                skip_reason=None,
            )
        else:
            lev_res = select_dynamic_leverage(
                symbol=coin.symbol,
                stop_loss_distance_pct=sl_dist_pct,
                atr_pct=atr_pct,
                safety_filter_decision=safety_decision.decision,
                coin_exchange_max_leverage=bracket.max_leverage,
                mmr=bracket.mmr,
                notional_usdt=planned_notional,
                manual_cap=bot.leverage if bot.leverage_mode == "manual" else None,
                leverage_mode=bot.leverage_mode,
                min_leverage=int(ts_row.min_leverage),
                max_leverage=int(ts_row.max_leverage),
            )

        rounded_qty_est = (
            math.floor(((planned_notional / close_px) + 1e-12) / coin_qty_step) * coin_qty_step
            if (coin_qty_step > 0 and close_px > 0)
            else (planned_notional / close_px if close_px > 0 else 0.0)
        )
        rounded_notional_est = rounded_qty_est * close_px
        min_order_risk_dollars = coin_min_notional * sl_dist_pct
        min_order_breaks_risk = (
            rounded_qty_est < coin_min_qty
            or rounded_notional_est < coin_min_notional
            or min_order_risk_dollars > risk_dollars + 1e-9
        )

        scored_rows.append(
            {
                "symbol": coin.symbol,
                "direction": direction,
                "confidence": confidence,
                "expected_gross": expected_gross,
                "expected_net": expected_net,
                "est_cost": est_cost,
                "spread_bps": coin.spread_bps,
                "funding_rate_8h": coin.funding_rate_8h,
                "entry_price": close_px,
                "stop_loss": stop_loss,
                "take_profit": take_profit,
                "atr_14": atr_14,
                "atr_pct": atr_pct,
                "mtf_bias": mtf_bias,
                "bar_close_dt": bar_close_dt,
                "lev": lev_res,
                "bracket": bracket,
                "coin_min_notional": coin_min_notional,
                "coin_min_qty": coin_min_qty,
                "coin_qty_step": coin_qty_step,
                "min_order_risk_dollars": min_order_risk_dollars,
                "risk_dollars": risk_dollars,
                "min_order_breaks_risk": min_order_breaks_risk,
            }
        )

    scored_rows.sort(key=lambda r: r["expected_net"], reverse=True)

    # 6. Portfolio risk & correlation enforcement + optional auto_demo execution
    open_specs = [
        OpenPositionSpec(
            symbol=t.symbol,
            side=t.side,
            risk_pct=float(t.risk_pct),
            entry_price=float(t.entry_price),
            stop_loss=float(t.stop_loss),
            take_profit=float(t.take_profit or 0.0),
            qty=float(t.qty),
        )
        for t in open_trades
    ]
    day_start = bot.day_start_equity if bot.day_start_equity else eff_equity_base
    persisted_signals: list[dict[str, Any]] = []
    executed_trades: list[int] = []

    experimental_demo_allowed = (
        bot.account_env == ACCOUNT_ENV_DEMO
        and bot.execution_mode == EXECUTION_MODE_EXPERIMENTAL_DEMO_AUTO
    )
    auto_model_approved = False
    if bot.execution_mode == EXECUTION_MODE_AUTO_DEMO and active_model is not None and active_model_valid:
        try:
            assert_execution_mode_allowed(
                execution_mode=EXECUTION_MODE_AUTO_DEMO,
                active_model_status=active_model.status,
                active_model_approved_for_auto=bool(active_model.approved_for_auto),
                account_env=bot.account_env,
            )
            auto_model_approved = True
        except SafetyViolationError:
            auto_model_approved = False
    can_auto_execute = experimental_demo_allowed or auto_model_approved

    from app.runtime.preflight import is_new_entries_blocked_by_preflight

    preflight_blocked, preflight_block_reasons = is_new_entries_blocked_by_preflight()

    for item in scored_rows:
        sym = item["symbol"]
        direction = item["direction"]
        lev_res = item["lev"]
        corr_max = 0.0

        allowed_ok, filter_reason = check_symbol_and_direction_allowed(
            ts_dict, sym, direction if direction in ("long", "short") else "long"
        )
        coin_blocked = (
            sym in [s.upper() for s in (ts_dict.get("coin_blacklist") or [])]
            or (
                bool(ts_dict.get("coin_whitelist"))
                and sym not in [s.upper() for s in (ts_dict.get("coin_whitelist") or [])]
            )
        )

        # PAUSE MUST BE EVALUATED FIRST: never allow leverage (>0x) or new entries during PAUSE!
        if safety_decision.decision == DECISION_PAUSE:
            action = "paused_by_safety_filter"
            reason = (
                f"Paused by Market Safety Filter (0x leverage, entries blocked): "
                f"{'; '.join(safety_decision.reasons)}"
            )
        elif preflight_blocked:
            action = "blocked_by_preflight_failure"
            reason = (
                f"Blocked by critical System Health preflight failure (open SL/TP still managed): "
                f"{'; '.join(preflight_block_reasons)}"
            )
        elif coin_blocked:
            action = "skipped_by_trading_settings"
            reason = f"Skipped by Trading Settings: {filter_reason}"
        elif normalize_exchange_symbol(sym) in open_syms:
            action = "skipped_duplicate_open_position"
            reason = f"Skipped: open position already active on {sym} (no duplicate positions across bots)."
        elif sym in safety_decision.paused_symbols:
            action = "paused_single_coin_hack"
            c_reasons = safety_decision.paused_symbol_reasons.get(sym) or [
                f"Single-coin hack alert paused {sym}"
            ]
            reason = f"Coin paused (single-coin hack): {'; '.join(c_reasons)}"
        elif direction == "no_trade" or item["expected_net"] < eff_min_edge or item["confidence"] < eff_min_conf:
            action = "no_trade_below_min_edge"
            reason = (
                f"Skipped: dir={direction}, net_edge={item['expected_net']:.2%} (min {eff_min_edge:.2%}), "
                f"conf={item['confidence']:.1%} (min {eff_min_conf:.0%}), MTF={item['mtf_bias']:+d}."
            )
        elif not allowed_ok:
            action = "skipped_by_trading_settings"
            reason = f"Skipped by Trading Settings: {filter_reason}"
        elif lev_res.skipped_below_min_leverage:
            action = "skipped_safe_leverage_below_min"
            reason = lev_res.skip_reason or "Safe leverage below user min_leverage."
        elif item["min_order_breaks_risk"]:
            action = "skipped_min_order_breaks_risk_limit"
            reason = (
                f"Skipped: {sym} min order (${item['coin_min_notional']:.0f}) risks "
                f"${item['min_order_risk_dollars']:.2f} > max allowed ${item['risk_dollars']:.2f} "
                f"on ${eff_equity_base:.0f} capital."
            )
        else:
            p_engine = PortfolioRiskEngine(
                leverage=lev_res.selected_leverage,
                max_open_trades=eff_max_open,
                max_risk_per_trade_pct=eff_risk_pct,
                max_total_open_risk_pct=eff_open_risk_pct,
                max_daily_loss_pct=eff_daily_loss_pct,
            )
            p_dec = p_engine.evaluate_candidate(
                symbol=sym,
                side=direction,
                entry_price=item["entry_price"],
                stop_loss=item["stop_loss"],
                take_profit=item["take_profit"],
                equity=eff_equity_base * (0.5 if safety_decision.decision == DECISION_REDUCE else 1.0),
                day_start_equity=day_start,
                open_positions=open_specs,
                returns_by_symbol=returns_by_symbol,
                kill_switch_active=bot.kill_switch_triggered,
            )
            corr_max = p_dec.max_correlation
            if not p_dec.approved:
                action = "blocked_by_portfolio_risk"
                reason = f"Skipped (portfolio risk): {p_dec.reason}"
            elif not bot.running or bot.execution_mode == EXECUTION_MODE_SIGNAL_ONLY:
                action = "signal_only"
                reason = (
                    f"Top AI pick ({direction.upper()}, net={item['expected_net']:.2%}, "
                    f"conf={item['confidence']:.1%}, MTF={item['mtf_bias']:+d}); "
                    f"{'bot STOPPED' if not bot.running else 'signal_only mode'} — no order sent."
                )
                open_specs.append(
                    OpenPositionSpec(
                        symbol=sym,
                        side=direction,
                        risk_pct=p_dec.risk_pct,
                        entry_price=item["entry_price"],
                        stop_loss=p_dec.stop_loss,
                        take_profit=p_dec.take_profit,
                        qty=p_dec.qty,
                    )
                )
            elif not can_auto_execute:
                action = "signal_only_no_valid_model" if not active_model_valid else "blocked_unapproved_model"
                reason = (
                    f"No valid model ({'; '.join(active_model_invalid_reasons)}): running signal-only."
                    if not active_model_valid
                    else "Blocked: auto_demo requires an active universal model with approved_for_auto=True (or switch demo bot to Experimental Demo Auto)."
                )
            else:
                # Approved auto_demo OR Experimental Demo Auto execution with RiskEngine + fail-close SL!
                # Hard non-overridable Signal-Only check (A.2): NEVER place orders when signal_only or stopped!
                if not bot.running or bot.execution_mode == EXECUTION_MODE_SIGNAL_ONLY:
                    raise SafetyViolationError("Refusing order execution: bot is STOPPED or in signal_only mode.")
                strat_name = "lgbm_universal" if booster is not None else "mtf_experimental_fallback"
                strat_ver = active_model.version_tag if (active_model is not None and active_model_valid) else "heuristic_v1"
                r_dec = RiskEngine().evaluate(
                    session=session,
                    intent=OrderIntent(
                        symbol=sym,
                        market_type=MARKET_TYPE_FUTURES,
                        side=direction,
                        confidence=item["confidence"],
                        model_version_id=active_model.id if active_model else None,
                        owner_bot_symbol=ALL_MARKET_AI_SYMBOL,
                        strategy_name=strat_name,
                        strategy_version=strat_ver,
                        timeframe=timeframe,
                        entry_reason=(
                            f"{strat_name}: net_edge={item['expected_net']:.2%}, "
                            f"conf={item['confidence']:.1%}, MTF={item['mtf_bias']:+d}"
                        ),
                    ),
                    account=AccountState(
                        equity=eff_equity_base * (0.5 if safety_decision.decision == DECISION_REDUCE else 1.0),
                        balance=eff_equity_base,
                        day_start_equity=day_start,
                        has_open_position=(sym in open_syms),
                    ),
                    market=MarketSnapshot(
                        price=item["entry_price"],
                        atr_14=item["atr_14"],
                        min_qty=float(item["coin_min_qty"]),
                        qty_step=float(item["coin_qty_step"]),
                        min_notional=float(item["coin_min_notional"]),
                        maintenance_margin_rate=lev_res.mmr,
                    ),
                    now_utc=now,
                    leverage_override=lev_res.selected_leverage,
                    coin_exchange_max_leverage=lev_res.coin_exchange_max_leverage,
                    leverage_reason=lev_res.leverage_reason,
                    take_profit=item["take_profit"],
                    max_hold_until=now + timedelta(hours=eff_max_hold),
                    enforce_execution_mode=True,
                    safety_filter_decision=safety_decision.decision,
                )
                if not r_dec.approved:
                    action = "rejected_by_risk_engine"
                    reason = f"RiskEngine rejected: {r_dec.reason}"
                else:
                    cid = make_deterministic_client_order_id(
                        sym, MARKET_TYPE_FUTURES, item["bar_close_dt"], direction
                    )
                    executor = (
                        executor_factory(MARKET_TYPE_FUTURES)
                        if executor_factory is not None
                        else BinanceDemoExecutor(MARKET_TYPE_FUTURES)
                    )
                    try:
                        trade = executor.execute(session, r_dec, client_order_id=cid)
                        executed_trades.append(trade.id)
                        open_syms.add(sym)
                        open_specs.append(
                            OpenPositionSpec(
                                symbol=sym,
                                side=direction,
                                risk_pct=MAX_RISK_PER_TRADE_PCT,
                                entry_price=trade.entry_price,
                                stop_loss=trade.stop_loss,
                                take_profit=float(trade.take_profit or item["take_profit"]),
                                qty=trade.qty,
                            )
                        )
                        action = "executed_auto_demo"
                        reason = (
                            f"Executed {direction.upper()} {lev_res.selected_leverage}x/{lev_res.coin_exchange_max_leverage}x "
                            f"(trade #{trade.id}, net={item['expected_net']:.2%}, SL={trade.stop_loss:.4f})."
                        )
                    except Exception as exc:
                        action = "execution_error"
                        reason = f"Execution error (fail-closed if SL failed): {redact_text(str(exc))}"

        sig = ScannerSignal(
            scan_batch_id=batch_id,
            symbol=sym,
            market_type=MARKET_TYPE_FUTURES,
            side=direction if direction in ("long", "short") else "flat",
            expected_gross_return=item["expected_gross"],
            expected_net_return=item["expected_net"],
            estimated_cost=item["est_cost"],
            spread_bps=item["spread_bps"],
            funding_rate_8h=item["funding_rate_8h"],
            entry_price=item["entry_price"],
            stop_loss=item["stop_loss"],
            take_profit=item["take_profit"],
            max_hold_bars=eff_max_hold,
            correlation_max=corr_max,
            selected_leverage=lev_res.selected_leverage,
            coin_exchange_max_leverage=lev_res.coin_exchange_max_leverage,
            leverage_reason=lev_res.leverage_reason,
            confidence=item["confidence"],
            mtf_alignment=item["mtf_bias"],
            margin_required_usdt=lev_res.isolated_margin_required,
            action_taken=action,
            reason=reason,
            model_version_id=active_model.id if active_model else None,
        )
        session.add(sig)
        persisted_signals.append(
            {
                "symbol": sym,
                "side": sig.side,
                "expected_net_return": round(sig.expected_net_return, 6),
                "confidence": round(item["confidence"], 4),
                "mtf_alignment": item["mtf_bias"],
                "entry_price": item["entry_price"],
                "stop_loss": round(item["stop_loss"], 6),
                "take_profit": round(item["take_profit"], 6),
                "selected_leverage": lev_res.selected_leverage,
                "coin_exchange_max_leverage": lev_res.coin_exchange_max_leverage,
                "leverage_reason": lev_res.leverage_reason,
                "margin_required_usdt": round(lev_res.isolated_margin_required, 2),
                "action_taken": action,
                "reason": reason,
            }
        )

    session.commit()
    record_system_log(
        session,
        "INFO",
        "all_coin_ai",
        (
            f"All-Coin AI scan {batch_id}: screened={len(all_screened)}, shortlisted={len(shortlist)}, "
            f"scored={len(persisted_signals)}, executed={len(executed_trades)}, "
            f"safety={safety_decision.decision}"
        ),
    )

    return {
        "scan_batch_id": batch_id,
        "scanned_at_utc": now.isoformat(),
        "timeframe": timeframe,
        "active_model_valid": active_model_valid,
        "active_model_display": (
            active_model.version_tag if (active_model is not None and active_model_valid) else "No valid model"
        ),
        "active_model_invalid_reasons": active_model_invalid_reasons,
        "total_perpetuals_screened": len(all_screened),
        "shortlisted_count": len(shortlist),
        "candles_inserted": candles_inserted,
        "sync_errors": sync_errors[:10],
        "safety_decision": safety_decision.to_dict(),
        "signals_count": len(persisted_signals),
        "executed_trade_ids": executed_trades,
        "top_signals": persisted_signals[:20],
        "screened_coins": [c.to_dict() for c in all_screened],
    }
