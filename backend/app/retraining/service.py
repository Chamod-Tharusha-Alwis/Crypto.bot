"""Weekly retraining, unseen holdout challenger evaluation, promotion gate, and atomic rollback."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

import lightgbm as lgb
import numpy as np
import pandas as pd
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.backtest.engine import BacktestConfig, BacktestResult, run_backtest
from app.collector.service import load_candles_df, load_funding_rates_df
from app.config import get_settings
from app.db.models import ModelVersion
from app.indicators.engine import FEATURE_COLUMNS
from app.ml.dataset import build_supervised_dataset, probabilities_to_signals
from app.ml.walk_forward import (
    run_walk_forward_evaluation,
    save_model_artifact,
    train_lightgbm_classifier,
)
from app.risk.engine import get_or_create_bot_state
from app.safety import MARKET_TYPE_FUTURES, MARKET_TYPE_SPOT


@dataclass(frozen=True)
class PromotionPolicy:
    min_oos_trades: int = 3
    max_oos_drawdown_pct: float = 0.15
    require_beat_champion_return: bool = True
    require_beat_champion_sharpe: bool = True
    min_initial_return_pct: float = 0.0


def evaluate_model_on_holdout(
    model: lgb.Booster,
    holdout_df: pd.DataFrame,
    backtest_config: BacktestConfig,
    funding_df: pd.DataFrame | None = None,
    threshold: float = 0.55,
) -> BacktestResult:
    """Evaluate a trained LightGBM booster on a strictly unseen holdout DataFrame."""
    probs = model.predict(holdout_df[list(FEATURE_COLUMNS)])
    signals = probabilities_to_signals(
        np.asarray(probs), market_type=backtest_config.market_type, threshold=threshold
    )
    return run_backtest(holdout_df, signals, config=backtest_config, funding_df=funding_df)


def should_promote_candidate(
    candidate_metrics: dict[str, object],
    champion_metrics: dict[str, object] | None,
    policy: PromotionPolicy = PromotionPolicy(),
) -> tuple[bool, str]:
    """Decide honestly whether a candidate model beats the champion on unseen data."""
    c_trades = int(candidate_metrics.get("total_trades", 0))
    c_dd = float(candidate_metrics.get("max_drawdown_pct", 1.0))
    c_ret = float(candidate_metrics.get("total_return_pct", -1.0))
    c_sharpe = float(candidate_metrics.get("annualized_sharpe", -999.0))

    if c_trades < policy.min_oos_trades:
        return (
            False,
            f"Rejected: candidate made {c_trades} unseen trades (< min {policy.min_oos_trades}).",
        )
    if c_sharpe > 4.0:
        return (
            False,
            f"Rejected (audit warning): candidate unseen Sharpe ({c_sharpe:.2f} > 4.0) is unrealistic.",
        )
    if c_dd > policy.max_oos_drawdown_pct:
        return (
            False,
            f"Rejected: candidate unseen max drawdown {c_dd:.2%} > limit {policy.max_oos_drawdown_pct:.2%}.",
        )

    if champion_metrics is None:
        if c_ret <= max(0.0, policy.min_initial_return_pct):
            return (
                False,
                f"Rejected initial candidate: unseen net return {c_ret:.2%} <= {max(0.0, policy.min_initial_return_pct):.2%}.",
            )
        return (
            True,
            f"Promoted initial champion: unseen return={c_ret:.2%}, Sharpe={c_sharpe:.2f}, max_dd={c_dd:.2%}.",
        )

    ch_ret = float(champion_metrics.get("total_return_pct", 0.0))
    ch_sharpe = float(champion_metrics.get("annualized_sharpe", 0.0))

    if policy.require_beat_champion_return and c_ret <= ch_ret:
        return (
            False,
            f"Rejected: candidate unseen return ({c_ret:.2%}) did not beat champion ({ch_ret:.2%}).",
        )
    if c_ret <= 0.0:
        return (
            False,
            f"Rejected: candidate has non-positive unseen net return ({c_ret:.2%} <= 0.00%).",
        )
    if policy.require_beat_champion_sharpe and c_sharpe < ch_sharpe:
        return (
            False,
            f"Rejected: candidate unseen Sharpe ({c_sharpe:.2f}) < champion ({ch_sharpe:.2f}).",
        )

    return (
        True,
        f"Promoted: candidate beat champion on unseen data "
        f"(return {c_ret:.2%} vs {ch_ret:.2%}, Sharpe {c_sharpe:.2f} vs {ch_sharpe:.2f}).",
    )


def retrain_and_maybe_promote(
    session: Session,
    symbol: str,
    market_type: str,
    timeframe: str = "1h",
    artifacts_root: Path | None = None,
    policy: PromotionPolicy = PromotionPolicy(),
    horizon: int = 4,
    purge_bars: int = 5,
    holdout_bars: int = 60,
    threshold: float = 0.55,
    random_state: int = 42,
    holdout_evaluator: Callable[[lgb.Booster, pd.DataFrame, BacktestConfig, pd.DataFrame | None], dict[str, object]]
    | None = None,
) -> ModelVersion:
    """Train a candidate LightGBM model, compare against active champion on strictly unseen holdout,
    and promote ONLY if it wins on unseen data."""
    sym = symbol.upper().strip()
    tf = timeframe.lower().strip()
    root = artifacts_root or get_settings().model_artifacts_dir

    candles_df = load_candles_df(session, sym, market_type, tf)
    if len(candles_df) < 260:
        raise ValueError(
            f"Insufficient closed candles for ({sym}, {market_type}, {tf}): "
            f"got {len(candles_df)}, need >= 260."
        )

    funding_df = (
        load_funding_rates_df(session, sym) if market_type == MARKET_TYPE_FUTURES else None
    )
    bot_state = get_or_create_bot_state(session, sym, market_type)
    bt_cfg = BacktestConfig(
        symbol=sym,
        market_type=market_type,
        leverage=1 if market_type == MARKET_TYPE_SPOT else bot_state.leverage,
        margin_mode="cash" if market_type == MARKET_TYPE_SPOT else bot_state.margin_mode,
        position_mode=bot_state.position_mode,
    )

    # Full walk-forward evaluation for honest baseline comparison report.
    wf_report = run_walk_forward_evaluation(
        candles_df=candles_df,
        backtest_config=bt_cfg,
        timeframe=tf,
        funding_df=funding_df,
        horizon=horizon,
        purge_bars=purge_bars,
        initial_train_size=max(120, len(candles_df) - 180),
        test_size=min(50, max(20, holdout_bars // 2)),
        threshold=threshold,
        random_state=random_state,
    )

    # Strictly unseen holdout split for head-to-head champion vs challenger comparison.
    dataset = build_supervised_dataset(candles_df, horizon=horizon)
    holdout_start = len(dataset) - holdout_bars
    train_end = holdout_start - purge_bars
    if train_end < 80:
        raise ValueError("Dataset too short for purged holdout challenger evaluation.")

    train_slice = dataset.iloc[:train_end]
    holdout_slice = dataset.iloc[holdout_start:].reset_index(drop=True)

    candidate_model = train_lightgbm_classifier(
        train_slice, train_slice["target"], random_state=random_state
    )

    def _eval_fn(m: lgb.Booster) -> dict[str, object]:
        if holdout_evaluator is not None:
            return holdout_evaluator(m, holdout_slice, bt_cfg, funding_df)
        return evaluate_model_on_holdout(
            m, holdout_slice, bt_cfg, funding_df=funding_df, threshold=threshold
        ).summary_dict()

    train_cutoff_dt = pd.Timestamp(train_slice.iloc[-1]["open_time"]).tz_convert("UTC").to_pydatetime()
    cand_holdout_metrics = {
        **dict(_eval_fn(candidate_model)),
        "strict_train_cutoff_enforced": True,
        "final_fit_cutoff_utc": train_cutoff_dt.isoformat(),
        "timeframe": tf,
    }

    active_champ = session.scalar(
        select(ModelVersion)
        .where(
            ModelVersion.symbol == sym,
            ModelVersion.market_type == market_type,
            ModelVersion.status == "active",
        )
        .order_by(ModelVersion.promoted_at.desc())
    )

    champ_valid = True
    champ_invalid_reason: str | None = None
    champ_holdout_metrics: dict[str, object] | None = None
    if active_champ is not None:
        ch_m = active_champ.metrics_json or {}
        ch_ret_stored = float(ch_m.get("total_return_pct", 0.0) or 0.0)
        ch_sharpe_stored = float(ch_m.get("annualized_sharpe", ch_m.get("sharpe", 0.0)) or 0.0)
        if ch_ret_stored <= 0.0:
            champ_valid = False
            champ_invalid_reason = f"Negative/zero OOS return ({ch_ret_stored:.2%})"
        elif ch_sharpe_stored > 4.0:
            champ_valid = False
            champ_invalid_reason = f"Audit warning: Sharpe {ch_sharpe_stored:.2f} > 4.0"
        elif active_champ.timeframe.lower() != tf:
            champ_valid = False
            champ_invalid_reason = f"Timeframe mismatch ({active_champ.timeframe} != {tf})"

        if champ_valid and Path(active_champ.artifact_path).exists():
            # Enforce post-cutoff comparison: keep ONLY holdout rows strictly after champion's true cutoff!
            if ch_m.get("strict_train_cutoff_enforced") and ch_m.get("final_fit_cutoff_utc"):
                ch_cutoff = pd.Timestamp(ch_m["final_fit_cutoff_utc"]).tz_convert("UTC")
            else:
                t1 = pd.Timestamp(active_champ.train_end)
                t2 = pd.Timestamp(active_champ.val_end)
                t1 = t1.tz_localize("UTC") if t1.tzinfo is None else t1.tz_convert("UTC")
                t2 = t2.tz_localize("UTC") if t2.tzinfo is None else t2.tz_convert("UTC")
                ch_cutoff = max(t1, t2)
            holdout_times = pd.to_datetime(holdout_slice["open_time"], utc=True)
            post_holdout = holdout_slice.loc[holdout_times > ch_cutoff].reset_index(drop=True)
            champ_booster = lgb.Booster(model_file=active_champ.artifact_path)
            if holdout_evaluator is not None:
                champ_holdout_metrics = holdout_evaluator(champ_booster, holdout_slice, bt_cfg, funding_df)
            elif len(post_holdout) >= 10:
                champ_holdout_metrics = evaluate_model_on_holdout(
                    champ_booster, post_holdout, bt_cfg, funding_df=funding_df, threshold=threshold
                ).summary_dict()
            else:
                champ_holdout_metrics = ch_m

    promote, reason = should_promote_candidate(
        candidate_metrics=cand_holdout_metrics,
        champion_metrics=champ_holdout_metrics if champ_valid else None,
        policy=policy,
    )

    now = datetime.now(timezone.utc)
    version_tag = f"{sym.lower()}_{market_type}_{tf}_{now.strftime('%Y%m%dT%H%M%S%fZ')}"
    comparison = {
        **wf_report.to_comparison_dict(),
        "unseen_holdout_candidate": cand_holdout_metrics,
        "unseen_holdout_champion": champ_holdout_metrics,
    }
    artifact_path = save_model_artifact(
        model=candidate_model,
        artifacts_root=root,
        symbol=sym,
        market_type=market_type,
        version_tag=version_tag,
        metadata={
            "decision_reason": reason,
            "promoted": promote,
            "comparison": comparison,
        },
    )

    new_mv = ModelVersion(
        symbol=sym,
        market_type=market_type,
        timeframe=tf,
        version_tag=version_tag,
        artifact_path=str(artifact_path),
        train_start=wf_report.train_start,
        train_end=train_cutoff_dt,
        val_start=pd.Timestamp(holdout_slice.iloc[0]["open_time"]).tz_convert("UTC").to_pydatetime(),
        val_end=pd.Timestamp(holdout_slice.iloc[-1]["close_time"]).tz_convert("UTC").to_pydatetime(),
        metrics_json=cand_holdout_metrics,
        baseline_comparison_json=comparison,
        status="active" if promote else "rejected",
        approved_for_auto=bool(promote),
        decision_reason=reason,
        promoted_at=now if promote else None,
    )
    session.add(new_mv)
    session.flush()

    if promote:
        if active_champ is not None:
            active_champ.status = "retired"
        bot_state.active_model_id = new_mv.id
        bot_state.updated_at = now
    elif active_champ is not None and not champ_valid:
        active_champ.status = "invalid"
        active_champ.approved_for_auto = False
        active_champ.decision_reason = f"Demoted from ACTIVE (invalid): {champ_invalid_reason}"
        bot_state.active_model_id = None
        if bot_state.execution_mode == "auto_demo":
            bot_state.execution_mode = "signal_only"
        bot_state.updated_at = now

    session.commit()
    session.refresh(new_mv)
    return new_mv


def rollback_model(
    session: Session,
    symbol: str,
    market_type: str,
    target_model_id: int | None = None,
) -> ModelVersion:
    """Atomically roll back active model for (symbol, market_type) to a previous retired version."""
    sym = symbol.upper().strip()
    bot_state = get_or_create_bot_state(session, sym, market_type)

    current_active = session.scalar(
        select(ModelVersion)
        .where(
            ModelVersion.symbol == sym,
            ModelVersion.market_type == market_type,
            ModelVersion.status == "active",
        )
        .order_by(ModelVersion.promoted_at.desc())
    )

    if target_model_id is not None:
        target = session.get(ModelVersion, target_model_id)
        if target is None:
            raise ValueError(f"Target model_version id={target_model_id} not found.")
        if target.symbol != sym or target.market_type != market_type:
            raise ValueError(
                f"Cannot cross-assign model ({target.symbol}, {target.market_type}) "
                f"onto ({sym}, {market_type})."
            )
    else:
        target = session.scalar(
            select(ModelVersion)
            .where(
                ModelVersion.symbol == sym,
                ModelVersion.market_type == market_type,
                ModelVersion.status == "retired",
            )
            .order_by(ModelVersion.promoted_at.desc(), ModelVersion.id.desc())
        )
        if target is None:
            raise ValueError(f"No prior retired model available for rollback on ({sym}, {market_type}).")

    if not Path(target.artifact_path).exists():
        raise FileNotFoundError(f"Rollback model artifact missing at {target.artifact_path}")

    now = datetime.now(timezone.utc)
    if current_active is not None and current_active.id != target.id:
        current_active.status = "rolled_back"
        current_active.decision_reason = f"Rolled back to {target.version_tag} at {now.isoformat()}"

    target.status = "active"
    target.promoted_at = now
    bot_state.active_model_id = target.id
    bot_state.updated_at = now

    session.commit()
    session.refresh(target)
    return target
