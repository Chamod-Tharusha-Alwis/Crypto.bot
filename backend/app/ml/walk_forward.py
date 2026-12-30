"""Purged chronological walk-forward LightGBM training, evaluation, and artifact persistence."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
from pathlib import Path

import lightgbm as lgb
import numpy as np
import pandas as pd

from app.backtest.engine import BacktestConfig, BacktestResult, run_backtest
from app.indicators.engine import FEATURE_COLUMNS, compute_indicators
from app.ml.dataset import (
    build_supervised_dataset,
    buy_and_hold_signals,
    probabilities_to_signals,
    sma_crossover_signals,
)
from app.safety import MARKET_TYPE_SPOT, SPOT_REQUIRED_LEVERAGE, SPOT_REQUIRED_MARGIN_MODE


@dataclass(frozen=True)
class WalkForwardSplit:
    fold: int
    train_start: int
    train_end: int  # exclusive
    test_start: int
    test_end: int  # exclusive


def generate_purged_walk_forward_splits(
    n_samples: int,
    initial_train_size: int,
    test_size: int,
    purge_bars: int,
    horizon: int,
) -> list[WalkForwardSplit]:
    """Build strictly chronological expanding walk-forward splits with a mandatory purge gap."""
    if purge_bars < horizon:
        raise ValueError(
            f"purge_bars ({purge_bars}) must be >= label horizon ({horizon}) to prevent leakage."
        )
    if initial_train_size < 50 or test_size < 10:
        raise ValueError("initial_train_size must be >= 50 and test_size >= 10.")

    splits: list[WalkForwardSplit] = []
    fold = 0
    train_end = initial_train_size

    while True:
        test_start = train_end + purge_bars
        test_end = test_start + test_size
        if test_end > n_samples:
            break
        splits.append(
            WalkForwardSplit(
                fold=fold,
                train_start=0,
                train_end=train_end,
                test_start=test_start,
                test_end=test_end,
            )
        )
        fold += 1
        train_end = test_end

    if not splits:
        raise ValueError(
            f"Insufficient samples ({n_samples}) for initial_train={initial_train_size}, "
            f"purge={purge_bars}, test_size={test_size}."
        )
    return splits


def train_lightgbm_classifier(
    X_train: pd.DataFrame,
    y_train: pd.Series,
    random_state: int = 42,
) -> lgb.Booster:
    """Train a conservative, regularized LightGBM binary classifier."""
    params = {
        "objective": "binary",
        "metric": "binary_logloss",
        "learning_rate": 0.03,
        "num_leaves": 15,
        "max_depth": 4,
        "min_data_in_leaf": max(10, len(X_train) // 30),
        "feature_fraction": 0.8,
        "bagging_fraction": 0.8,
        "bagging_freq": 1,
        "lambda_l1": 1.0,
        "lambda_l2": 1.0,
        "verbose": -1,
        "seed": random_state,
        "deterministic": True,
        "num_threads": 2,
    }
    dataset = lgb.Dataset(X_train[list(FEATURE_COLUMNS)], label=y_train.to_numpy())
    return lgb.train(params, dataset, num_boost_round=80)


@dataclass
class WalkForwardReport:
    symbol: str
    market_type: str
    timeframe: str
    folds: int
    purge_bars: int
    horizon: int
    threshold: float
    train_start: datetime
    train_end: datetime
    oos_start: datetime
    oos_end: datetime
    oos_bars: int
    lgbm_metrics: dict[str, object]
    buy_and_hold_metrics: dict[str, object]
    sma_crossover_metrics: dict[str, object]
    beats_buy_and_hold: bool
    beats_sma_crossover: bool
    honest_assessment: str
    final_model: lgb.Booster
    oos_backtest: BacktestResult

    def to_comparison_dict(self) -> dict[str, object]:
        return {
            "symbol": self.symbol,
            "market_type": self.market_type,
            "timeframe": self.timeframe,
            "folds": self.folds,
            "purge_bars": self.purge_bars,
            "horizon": self.horizon,
            "threshold": self.threshold,
            "oos_bars": self.oos_bars,
            "lightgbm": self.lgbm_metrics,
            "buy_and_hold": self.buy_and_hold_metrics,
            "sma_crossover": self.sma_crossover_metrics,
            "beats_buy_and_hold": self.beats_buy_and_hold,
            "beats_sma_crossover": self.beats_sma_crossover,
            "honest_assessment": self.honest_assessment,
        }


def run_walk_forward_evaluation(
    candles_df: pd.DataFrame,
    backtest_config: BacktestConfig,
    timeframe: str = "1h",
    funding_df: pd.DataFrame | None = None,
    horizon: int = 4,
    purge_bars: int | None = None,
    initial_train_size: int = 200,
    test_size: int = 60,
    threshold: float = 0.55,
    random_state: int = 42,
) -> WalkForwardReport:
    """Run purged walk-forward LightGBM validation and compare honestly vs Buy-and-Hold and SMA."""
    effective_purge = purge_bars if purge_bars is not None else (horizon + 1)
    dataset = build_supervised_dataset(candles_df, horizon=horizon)

    splits = generate_purged_walk_forward_splits(
        n_samples=len(dataset),
        initial_train_size=initial_train_size,
        test_size=test_size,
        purge_bars=effective_purge,
        horizon=horizon,
    )

    oos_indices: list[int] = []
    oos_probs: list[float] = []

    for sp in splits:
        assert sp.train_end + effective_purge <= sp.test_start
        train_df = dataset.iloc[sp.train_start : sp.train_end]
        test_df = dataset.iloc[sp.test_start : sp.test_end]
        model = train_lightgbm_classifier(train_df, train_df["target"], random_state=random_state)
        preds = model.predict(test_df[list(FEATURE_COLUMNS)])
        oos_indices.extend(range(sp.test_start, sp.test_end))
        oos_probs.extend(preds.tolist())

    oos_df = dataset.iloc[oos_indices].reset_index(drop=True)
    lgbm_signals = probabilities_to_signals(
        np.asarray(oos_probs), market_type=backtest_config.market_type, threshold=threshold
    )
    sma_signals = sma_crossover_signals(oos_df, market_type=backtest_config.market_type)
    bh_signals = buy_and_hold_signals(len(oos_df))

    # 1. LightGBM OOS backtest (full fees, spread, slippage, funding, liquidation, 1% risk, 3% daily)
    lgbm_bt = run_backtest(oos_df, lgbm_signals, config=backtest_config, funding_df=funding_df)

    # 2. SMA Crossover baseline on identical OOS bars & identical risk/cost config
    sma_bt = run_backtest(oos_df, sma_signals, config=backtest_config, funding_df=funding_df)

    # 3. Buy-and-Hold benchmark on identical OOS bars (1x unleveraged spot exposure with fees/slippage)
    bh_cfg = BacktestConfig(
        symbol=backtest_config.symbol,
        market_type=MARKET_TYPE_SPOT,
        leverage=SPOT_REQUIRED_LEVERAGE,
        margin_mode=SPOT_REQUIRED_MARGIN_MODE,
        position_mode="one_way",
        initial_equity=backtest_config.initial_equity,
        fee_rate=backtest_config.fee_rate,
        spread_bps=backtest_config.spread_bps,
        slippage_bps=backtest_config.slippage_bps,
        bars_per_year=backtest_config.bars_per_year,
    )
    bh_bt = run_backtest(
        oos_df, bh_signals, config=bh_cfg, funding_df=None, use_fixed_full_allocation=True
    )

    # Train final deployable model on all labeled rows up to the last fold's train end
    # (or full labeled dataset when saving a candidate after walk-forward verification).
    final_model = train_lightgbm_classifier(dataset, dataset["target"], random_state=random_state)

    lgbm_m = lgbm_bt.summary_dict()
    bh_m = bh_bt.summary_dict()
    sma_m = sma_bt.summary_dict()

    beats_bh = lgbm_bt.total_return_pct > bh_bt.total_return_pct
    beats_sma = lgbm_bt.total_return_pct > sma_bt.total_return_pct

    if lgbm_bt.total_trades == 0:
        assessment = "POOR / NO TRADES: LightGBM produced 0 out-of-sample trades at current threshold."
    elif lgbm_bt.total_return_pct <= 0:
        assessment = (
            f"POOR / NEGATIVE OOS RETURN ({lgbm_bt.total_return_pct:.2%}) after costs/funding; "
            f"Buy-and-Hold={bh_bt.total_return_pct:.2%}, SMA={sma_bt.total_return_pct:.2%}."
        )
    elif beats_bh and beats_sma:
        assessment = (
            f"OUTPERFORMED BOTH BASELINES OOS: LightGBM={lgbm_bt.total_return_pct:.2%} "
            f"(Sharpe={lgbm_bt.annualized_sharpe:.2f}) vs B&H={bh_bt.total_return_pct:.2%}, "
            f"SMA={sma_bt.total_return_pct:.2%}."
        )
    else:
        assessment = (
            f"UNDERPERFORMED AT LEAST ONE BASELINE OOS: LightGBM={lgbm_bt.total_return_pct:.2%} "
            f"vs B&H={bh_bt.total_return_pct:.2%}, SMA={sma_bt.total_return_pct:.2%}."
        )

    def _ts(val) -> datetime:
        ts = pd.Timestamp(val)
        if ts.tzinfo is None:
            return ts.tz_localize("UTC").to_pydatetime()
        return ts.tz_convert("UTC").to_pydatetime()

    return WalkForwardReport(
        symbol=backtest_config.symbol,
        market_type=backtest_config.market_type,
        timeframe=timeframe,
        folds=len(splits),
        purge_bars=effective_purge,
        horizon=horizon,
        threshold=threshold,
        train_start=_ts(dataset.iloc[0]["open_time"]),
        train_end=_ts(dataset.iloc[splits[-1].train_end - 1]["close_time"]),
        oos_start=_ts(oos_df.iloc[0]["open_time"]),
        oos_end=_ts(oos_df.iloc[-1]["close_time"]),
        oos_bars=len(oos_df),
        lgbm_metrics=lgbm_m,
        buy_and_hold_metrics=bh_m,
        sma_crossover_metrics=sma_m,
        beats_buy_and_hold=beats_bh,
        beats_sma_crossover=beats_sma,
        honest_assessment=assessment,
        final_model=final_model,
        oos_backtest=lgbm_bt,
    )


def save_model_artifact(
    model: lgb.Booster,
    artifacts_root: Path,
    symbol: str,
    market_type: str,
    version_tag: str,
    metadata: dict[str, object],
) -> Path:
    """Save LightGBM model & metadata under a market_type-isolated directory."""
    model_dir = Path(artifacts_root) / f"{symbol.upper()}_{market_type}" / version_tag
    model_dir.mkdir(parents=True, exist_ok=True)
    model_path = model_dir / "model.txt"
    meta_path = model_dir / "metadata.json"

    model.save_model(str(model_path))
    meta_payload = {
        **metadata,
        "symbol": symbol.upper(),
        "market_type": market_type,
        "version_tag": version_tag,
        "features": list(FEATURE_COLUMNS),
        "saved_at_utc": datetime.now(timezone.utc).isoformat(),
    }
    meta_path.write_text(json.dumps(meta_payload, indent=2), encoding="utf-8")
    return model_path


def load_model_and_predict_latest(
    model_path: str | Path,
    candles_df: pd.DataFrame,
    market_type: str,
    threshold: float = 0.55,
) -> tuple[int, float]:
    """Load saved LightGBM booster and emit strictly causal (signal, prob_up) for latest closed bar."""
    booster = lgb.Booster(model_file=str(model_path))
    feat = compute_indicators(candles_df)
    latest = feat.iloc[[-1]][list(FEATURE_COLUMNS)]
    if latest.isna().any().any():
        return 0, 0.5
    prob_up = float(booster.predict(latest)[0])
    sig = int(probabilities_to_signals(np.array([prob_up]), market_type=market_type, threshold=threshold)[0])
    return sig, prob_up
