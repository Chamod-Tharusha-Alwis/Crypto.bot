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
    persist_and_notify_safety_decision,
)
from app.collector.binance_public import fetch_binance_klines
from app.collector.service import ingest_candles, load_candles_df, load_funding_rates_df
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


def train_universal_cross_coin_model(
    session: Session,
    symbols: list[str] | None = None,
    timeframe: str = "1h",
    horizon: int = 8,
    min_bars_per_coin: int = 200,
    artifacts_dir: Path | None = None,
) -> ModelVersion:
    """Train ONE universal cross-coin LightGBM model with purged walk-forward validation.

    Strictly prevents look-ahead bias & cross-coin timestamp leakage by splitting across
    global UTC timestamps with a `horizon`-bar purge gap between train and validation folds.
    Reports honest OOS metrics (Sharpe, profit factor, max drawdown, net return vs baselines).
    """
    assert_paper_demo_mode(get_settings().trading_mode)

    if symbols is None:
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

    btc_df = load_candles_df(session, "BTCUSDT", MARKET_TYPE_FUTURES, timeframe)
    if btc_df.empty:
        btc_df = None

    panels: list[pd.DataFrame] = []
    for sym in symbols:
        df = load_candles_df(session, sym, MARKET_TYPE_FUTURES, timeframe)
        if len(df) < min_bars_per_coin:
            continue
        fr_df = load_funding_rates_df(session, sym)
        feat = build_cross_coin_features(
            df, btc_df=(None if sym == "BTCUSDT" else btc_df), funding_df=fr_df
        )
        feat["symbol"] = sym
        feat["fwd_ret"] = feat["close"].shift(-horizon) / feat["close"] - 1.0
        feat["target"] = (feat["fwd_ret"] > 0.0020).astype(int)
        # Drop warm-up NaNs and trailing unlabelled horizon rows
        feat = feat.dropna(subset=list(UNIVERSAL_FEATURE_COLS) + ["fwd_ret"])
        if len(feat) >= 80:
            panels.append(feat)

    if not panels:
        raise ValueError("Insufficient clean cross-coin feature rows after indicator warmup.")

    panel = pd.concat(panels, ignore_index=True).sort_values(["open_time", "symbol"]).reset_index(drop=True)
    unique_times = np.sort(panel["open_time"].unique())
    if len(unique_times) < 120:
        raise ValueError(
            f"Need >= 120 common UTC timestamps across coins for purged walk-forward; got {len(unique_times)}."
        )

    # Purged expanding walk-forward folds on global UTC timestamps (zero cross-coin leakage!)
    n_folds = 3
    min_train_ts = max(60, int(len(unique_times) * 0.50))
    remaining_ts = len(unique_times) - min_train_ts
    step_ts = max(15, remaining_ts // n_folds)

    oos_records: list[dict[str, Any]] = []
    feature_cols = list(UNIVERSAL_FEATURE_COLS)
    round_trip_cost = 0.0018  # 0.04%*2 taker + ~0.04% spread + ~0.06% slip + funding buffer

    for f_idx in range(n_folds):
        val_start_i = min_train_ts + f_idx * step_ts
        val_end_i = min(val_start_i + step_ts, len(unique_times))
        train_end_i = val_start_i - horizon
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
            # Evaluate non-overlapping horizon trades (every `horizon`-th bar) for honest PnL
            signal = 1 if prob >= 0.56 else (-1 if prob <= 0.44 else 0)
            net_r = (signal * float(r["fwd_ret"]) - round_trip_cost) if signal != 0 else 0.0
            bh_r = float(r["fwd_ret"])
            ma_sig = 1 if float(r["ema_20_50_spread"]) > 0 else (-1 if float(r["ema_20_50_spread"]) < 0 else 0)
            ma_r = (ma_sig * float(r["fwd_ret"]) - round_trip_cost) if ma_sig != 0 else 0.0
            oos_records.append(
                {
                    "open_time": r["open_time"],
                    "symbol": r["symbol"],
                    "prob": float(prob),
                    "signal": signal,
                    "net_ret": net_r,
                    "bh_ret": bh_r,
                    "ma_ret": ma_r,
                }
            )

    if not oos_records:
        raise ValueError("Purged walk-forward produced zero OOS evaluation rows.")

    oos_df = pd.DataFrame(oos_records)
    # Sample every `horizon`-th timestamp so returns are non-overlapping!
    oos_ts = sorted(oos_df["open_time"].unique())
    sampled_ts = set(oos_ts[:: max(1, horizon)])
    oos_nonoverlap = oos_df[oos_df["open_time"].isin(sampled_ts)]

    # Equal-weight portfolio return per non-overlapping period across active signals
    per_period = oos_nonoverlap.groupby("open_time").agg(
        model_ret=("net_ret", "mean"),
        bh_ret=("bh_ret", "mean"),
        ma_ret=("ma_ret", "mean"),
        trades=("signal", lambda s: int((s != 0).sum())),
    )

    trade_rets = oos_nonoverlap.loc[oos_nonoverlap["signal"] != 0, "net_ret"]
    n_trades = int(len(trade_rets))
    win_rate = float((trade_rets > 0).mean()) if n_trades > 0 else 0.0
    gross_profit = float(trade_rets[trade_rets > 0].sum()) if n_trades > 0 else 0.0
    gross_loss = float(abs(trade_rets[trade_rets < 0].sum())) if n_trades > 0 else 0.0
    profit_factor = (gross_profit / gross_loss) if gross_loss > 1e-12 else (gross_profit if gross_profit > 0 else 0.0)

    def _portfolio_stats(series: pd.Series) -> dict[str, float]:
        eq = (1.0 + series.fillna(0.0)).cumprod()
        total_ret = float(eq.iloc[-1] - 1.0) if len(eq) else 0.0
        peak = eq.cummax()
        dd = float(((peak - eq) / peak.replace(0, np.nan)).max()) if len(eq) else 0.0
        std = float(series.std(ddof=0))
        periods_per_year = (365.0 * 24.0) / max(1, horizon)
        sharpe = float((series.mean() / std) * math.sqrt(periods_per_year)) if std > 1e-12 else 0.0
        return {
            "total_return_pct": round(total_ret, 6),
            "sharpe": round(sharpe, 4),
            "max_drawdown_pct": round(dd, 6),
        }

    m_stats = _portfolio_stats(per_period["model_ret"])
    bh_stats = _portfolio_stats(per_period["bh_ret"])
    ma_stats = _portfolio_stats(per_period["ma_ret"])

    # Fit final universal booster on full clean panel for artifact persistence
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
    if panel["target"].nunique() < 2:
        # Degenerate label safety: still save valid trivial model, NEVER approve for auto_demo
        y_fit = panel["target"].copy()
        y_fit.iloc[0] = 1 - int(y_fit.iloc[0])
        final_booster = lgb.train(final_params, lgb.Dataset(panel[feature_cols], label=y_fit), num_boost_round=10)
    else:
        final_booster = lgb.train(
            final_params,
            lgb.Dataset(panel[feature_cols], label=panel["target"]),
            num_boost_round=75,
        )

    out_dir = artifacts_dir or get_settings().model_artifacts_dir
    tag = f"v{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}_allcoin_{uuid.uuid4().hex[:6]}"

    beats_bh = m_stats["total_return_pct"] > bh_stats["total_return_pct"]
    beats_ma = m_stats["total_return_pct"] > ma_stats["total_return_pct"]
    approved = bool(
        n_trades >= 10
        and m_stats["total_return_pct"] > 0.0
        and m_stats["sharpe"] > 0.3
        and beats_bh
        and beats_ma
    )

    if approved:
        assessment = (
            f"Universal model beat Buy-and-Hold ({bh_stats['total_return_pct']:.2%}) and "
            f"MA baseline ({ma_stats['total_return_pct']:.2%}) with OOS net return "
            f"{m_stats['total_return_pct']:.2%} and Sharpe {m_stats['sharpe']:.2f}."
        )
    else:
        assessment = (
            f"HONEST OOS REPORT: Model did NOT pass auto-approval gate "
            f"(OOS net={m_stats['total_return_pct']:.2%}, Sharpe={m_stats['sharpe']:.2f}, "
            f"PF={profit_factor:.2f}, trades={n_trades}; Buy-Hold={bh_stats['total_return_pct']:.2%}, "
            f"MA={ma_stats['total_return_pct']:.2%}). Auto-demo remains BLOCKED."
        )

    metrics_json = {
        **m_stats,
        "profit_factor": round(profit_factor, 4),
        "win_rate": round(win_rate, 4),
        "oos_trades": n_trades,
        "coins_trained": len(panels),
        "symbols_trained": sorted(panel["symbol"].unique().tolist()),
        "feature_cols": feature_cols,
        "horizon_hours": horizon,
    }
    baseline_json = {
        "buy_and_hold": bh_stats,
        "ma_crossover": ma_stats,
        "beats_buy_and_hold": beats_bh,
        "beats_ma_crossover": beats_ma,
        "honest_assessment": assessment,
    }

    art_path = save_model_artifact(
        final_booster,
        out_dir,
        ALL_MARKET_AI_SYMBOL,
        MARKET_TYPE_FUTURES,
        tag,
        {"metrics": metrics_json, "baselines": baseline_json, "features": feature_cols},
    )

    now = datetime.now(timezone.utc)
    # Archive previous active ALL_MARKET_AI model only if new one is approved or no active model exists
    prev_active = session.scalar(
        select(ModelVersion).where(
            ModelVersion.symbol == ALL_MARKET_AI_SYMBOL,
            ModelVersion.market_type == MARKET_TYPE_FUTURES,
            ModelVersion.status == "active",
        )
    )
    # Daily retraining replacement gate: replace active model ONLY if challenger is strictly better
    # on unseen OOS data after all costs (or if no active model exists yet).
    beats_prev = True
    if prev_active is not None:
        prev_ret = float((prev_active.metrics_json or {}).get("total_return_pct", -999.0))
        prev_sharpe = float((prev_active.metrics_json or {}).get("sharpe", -999.0))
        beats_prev = (
            m_stats["total_return_pct"] > prev_ret and m_stats["sharpe"] > prev_sharpe
        )
        if not beats_prev:
            assessment = (
                f"CHALLENGER REJECTED (kept {prev_active.version_tag}): new OOS net="
                f"{m_stats['total_return_pct']:.2%}/Sharpe={m_stats['sharpe']:.2f} did not beat "
                f"active {prev_ret:.2%}/{prev_sharpe:.2f} after all costs."
            )
            baseline_json["honest_assessment"] = assessment
            baseline_json["beats_active_model"] = False
        else:
            baseline_json["beats_active_model"] = True

    status_val = "active" if ((approved and beats_prev) or prev_active is None) else "rejected"
    if status_val == "active" and prev_active is not None:
        prev_active.status = "archived"

    mv = ModelVersion(
        symbol=ALL_MARKET_AI_SYMBOL,
        market_type=MARKET_TYPE_FUTURES,
        timeframe=timeframe,
        version_tag=tag,
        artifact_path=str(art_path),
        train_start=pd.Timestamp(unique_times[0]).to_pydatetime(),
        train_end=pd.Timestamp(unique_times[min_train_ts - 1]).to_pydatetime(),
        val_start=pd.Timestamp(unique_times[min_train_ts]).to_pydatetime(),
        val_end=pd.Timestamp(unique_times[-1]).to_pydatetime(),
        metrics_json=metrics_json,
        baseline_comparison_json=baseline_json,
        status=status_val,
        approved_for_auto=approved,
        decision_reason=assessment,
        promoted_at=now if status_val == "active" else None,
    )
    session.add(mv)
    session.flush()

    bot = get_or_create_bot_state(
        session, ALL_MARKET_AI_SYMBOL, MARKET_TYPE_FUTURES, leverage=2, leverage_mode="auto"
    )
    if status_val == "active":
        bot.active_model_id = mv.id
    session.commit()
    session.refresh(mv)

    record_system_log(
        session,
        "INFO",
        "universal_ai",
        f"Trained universal model {tag} across {len(panels)} coins: status={status_val} approved={approved}",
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

    open_trades = list(
        session.scalars(
            select(Trade).where(
                Trade.account_env == ACCOUNT_ENV_DEMO,
                Trade.market_type == MARKET_TYPE_FUTURES,
                Trade.status == "open",
            )
        ).all()
    )
    open_syms = {t.symbol for t in open_trades}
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
    safety_decision = evaluate_market_safety(
        now_utc=now,
        latest_candle_close_utc=latest_btc_close,
        news_snapshot=news_snap,
        atr_pct_14=atr_pct_btc,
        atr_zscore_72=atr_z_btc,
        last_bar_abs_return=last_abs_ret_btc,
    )
    persist_and_notify_safety_decision(
        session, safety_decision, symbol=ALL_MARKET_AI_SYMBOL, notify_email=False
    )

    # 4. Load universal AI model if present
    active_model = session.get(ModelVersion, bot.active_model_id) if bot.active_model_id else None
    booster: lgb.Booster | None = None
    if active_model is not None and Path(active_model.artifact_path).exists():
        try:
            booster = lgb.Booster(model_file=active_model.artifact_path)
        except Exception:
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
        sl_dist_pct = sl_dist / close_px
        stop_loss = (close_px - sl_dist) if direction != "short" else (close_px + sl_dist)
        take_profit = (
            (close_px + sl_dist * eff_tp_rr)
            if direction != "short"
            else (close_px - sl_dist * eff_tp_rr)
        )

        # Size strictly from user risk_per_trade_pct (<= 1%) FIRST — leverage NEVER increases dollar risk!
        effective_equity = eff_equity_base * (0.5 if safety_decision.decision == DECISION_REDUCE else 1.0)
        risk_dollars = effective_equity * eff_risk_pct
        qty_by_risk = risk_dollars / max(sl_dist, 1e-9)
        planned_notional = qty_by_risk * close_px

        # Min-order risk limit check ($100 simulated capital protection!):
        # If the smallest legal exchange order on this coin would risk MORE than `risk_dollars`, SKIP!
        coin_min_notional = (
            min_notional_by_symbol.get(coin.symbol)
            if (min_notional_by_symbol and coin.symbol in min_notional_by_symbol)
            else DEFAULT_MIN_NOTIONAL_BY_SYMBOL.get(coin.symbol, DEFAULT_ALTCOIN_MIN_NOTIONAL)
        )
        min_order_risk_dollars = coin_min_notional * sl_dist_pct
        min_order_breaks_risk = (
            planned_notional < coin_min_notional or min_order_risk_dollars > risk_dollars + 1e-9
        )

        # Dynamic per-coin leverage selection within user's [min_leverage, max_leverage] range
        bracket = bracket_cache.get_bracket(coin.symbol, notional_usdt=planned_notional)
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
    if bot.execution_mode == EXECUTION_MODE_AUTO_DEMO and active_model is not None:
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

        if coin_blocked:
            action = "skipped_by_trading_settings"
            reason = f"Skipped by Trading Settings: {filter_reason}"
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
        elif safety_decision.decision == DECISION_PAUSE:
            action = "paused_by_safety_filter"
            reason = f"Paused by Market Safety Filter: {'; '.join(safety_decision.reasons)}"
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
                action = "blocked_unapproved_model"
                reason = "Blocked: auto_demo requires an active universal model with approved_for_auto=True (or switch demo bot to Experimental Demo Auto)."
            else:
                # Approved auto_demo OR Experimental Demo Auto execution with RiskEngine + fail-close SL!
                r_dec = RiskEngine().evaluate(
                    session=session,
                    intent=OrderIntent(
                        symbol=sym,
                        market_type=MARKET_TYPE_FUTURES,
                        side=direction,
                        confidence=item["confidence"],
                        model_version_id=active_model.id if active_model else None,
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
                        min_notional=float(item["coin_min_notional"]),
                        maintenance_margin_rate=lev_res.mmr,
                    ),
                    now_utc=now,
                    leverage_override=lev_res.selected_leverage,
                    coin_exchange_max_leverage=lev_res.coin_exchange_max_leverage,
                    leverage_reason=lev_res.leverage_reason,
                    take_profit=item["take_profit"],
                    max_hold_until=now + timedelta(hours=eff_max_hold),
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
