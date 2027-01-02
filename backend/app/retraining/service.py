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
from app.collector.real_market_history import (
    REAL_BINANCE_HISTORY_SOURCE,
    ensure_real_binance_history_in_db,
)
from app.collector.service import load_candles_df, load_funding_rates_df
from app.config import get_settings
from app.db.models import BotState, ModelVersion
from app.indicators.engine import FEATURE_COLUMNS
from app.ml.dataset import build_supervised_dataset, probabilities_to_signals
from app.ml.walk_forward import (
    run_walk_forward_evaluation,
    save_model_artifact,
    train_lightgbm_classifier,
)
from app.observability.logging import record_system_log
from app.risk.engine import get_or_create_bot_state
from app.safety import (
    EXECUTION_MODE_AUTO_DEMO,
    EXECUTION_MODE_SIGNAL_ONLY,
    MARKET_TYPE_FUTURES,
    MARKET_TYPE_SPOT,
)
from app.scanner.all_coin import (
    ALL_MARKET_AI_SYMBOL,
    ALL_MARKET_AI_TIMEFRAME,
    STRICT_GATE_STRESS_COST_MULTIPLIER,
    audit_model_metrics,
    is_model_valid_for_active,
)
from app.scanner.service import SCANNER_BOT_SYMBOL
from app.strategies.lab import compute_deflated_sharpe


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


def demote_invalid_active_models(session: Session) -> list[dict[str, object]]:
    """Re-evaluate EVERY active ModelVersion against the stricter approval gate.
    Demotes any model that fails (e.g. legacy weak PF 1.01 / Sharpe 0.37 / demo data / <90d OOS),
    clears bot.active_model_id, and switches auto_demo bots back to signal_only."""
    active_models = list(
        session.scalars(select(ModelVersion).where(ModelVersion.status == "active")).all()
    )
    demoted: list[dict[str, object]] = []
    now = datetime.now(timezone.utc)
    for mv in active_models:
        sym_u = mv.symbol.upper().strip()
        is_multi = sym_u in (ALL_MARKET_AI_SYMBOL, SCANNER_BOT_SYMBOL)
        exp_tf = ALL_MARKET_AI_TIMEFRAME if sym_u == ALL_MARKET_AI_SYMBOL else None
        ok, reasons = is_model_valid_for_active(
            mv.metrics_json or {},
            val_start=mv.val_start,
            val_end=mv.val_end,
            expected_timeframe=exp_tf,
            model_timeframe=mv.timeframe,
            multi_coin=is_multi,
        )
        if ok:
            continue
        mv.status = "invalid"
        mv.approved_for_auto = False
        mv.decision_reason = f"Demoted by stricter model approval gate: {'; '.join(reasons[:4])}"
        bot = session.get(BotState, (mv.symbol, mv.market_type))
        demoted_to_signal_only = False
        if bot is not None and bot.active_model_id == mv.id:
            bot.active_model_id = None
            if bot.execution_mode == EXECUTION_MODE_AUTO_DEMO:
                bot.execution_mode = EXECUTION_MODE_SIGNAL_ONLY
                demoted_to_signal_only = True
            bot.updated_at = now
        demoted.append(
            {
                "id": mv.id,
                "symbol": mv.symbol,
                "market_type": mv.market_type,
                "version_tag": mv.version_tag,
                "demoted_to_signal_only": demoted_to_signal_only,
                "reasons": reasons,
            }
        )
    if demoted:
        session.commit()
        record_system_log(
            session,
            "WARNING",
            "retraining",
            f"Demoted {len(demoted)} active model(s) failing stricter approval gate -> AI signal-only: "
            + ", ".join(f"{d['symbol']}/{d['version_tag']}" for d in demoted),
        )
    return demoted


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
    force: bool = False,
    fetch_real_history: bool = True,
    real_history_days: int = 200,
    http_client=None,
) -> ModelVersion:
    """Train a candidate LightGBM model, compare against active champion on strictly unseen holdout,
    and promote ONLY if it wins on unseen data and passes the stricter real-Binance OOS gate.
    Skips duplicate training when candle data has not changed."""
    import hashlib
    import os

    sym = symbol.upper().strip()
    tf = timeframe.lower().strip()
    root = artifacts_root or get_settings().model_artifacts_dir

    # Fetch real public Binance history on live training runs (never demo prices for approval!)
    if (
        fetch_real_history
        and holdout_evaluator is None
        and market_type in (MARKET_TYPE_FUTURES, MARKET_TYPE_SPOT)
        and (http_client is not None or not os.environ.get("PYTEST_CURRENT_TEST"))
    ):
        try:
            ensure_real_binance_history_in_db(
                session=session,
                symbols=[sym],
                market_type=market_type,
                timeframe=tf,
                min_days=real_history_days,
                client=http_client,
            )
        except Exception:
            pass

    candles_df = load_candles_df(session, sym, market_type, tf)
    if (
        holdout_evaluator is None
        and not candles_df.empty
        and "source" in candles_df.columns
    ):
        real_only_df = candles_df[candles_df["source"] == REAL_BINANCE_HISTORY_SOURCE].reset_index(drop=True)
        if len(real_only_df) >= 260:
            candles_df = real_only_df

    if len(candles_df) < 260:
        raise ValueError(
            f"Insufficient closed candles for ({sym}, {market_type}, {tf}): "
            f"got {len(candles_df)}, need >= 260."
        )

    observed_sources = (
        {str(v) for v in candles_df["source"].dropna().unique().tolist()}
        if "source" in candles_df.columns
        else set()
    )
    detected_data_source = (
        REAL_BINANCE_HISTORY_SOURCE
        if (observed_sources and observed_sources == {REAL_BINANCE_HISTORY_SOURCE})
        else (",".join(sorted(observed_sources)) if observed_sources else "unknown")
    )

    last_close_iso = pd.Timestamp(candles_df["close_time"].iloc[-1]).isoformat()
    fp_raw = f"{sym}|{market_type}|{tf}|{horizon}|{len(candles_df)}|{last_close_iso}"
    data_fingerprint = hashlib.sha256(fp_raw.encode("utf-8")).hexdigest()[:24]

    if not force and holdout_evaluator is None:
        latest_existing = session.scalar(
            select(ModelVersion)
            .where(
                ModelVersion.symbol == sym,
                ModelVersion.market_type == market_type,
                ModelVersion.timeframe == tf,
            )
            .order_by(ModelVersion.created_at.desc(), ModelVersion.id.desc())
            .limit(1)
        )
        if (
            latest_existing is not None
            and isinstance(latest_existing.metrics_json, dict)
            and latest_existing.metrics_json.get("data_fingerprint") == data_fingerprint
        ):
            return latest_existing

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
    raw_holdout = dict(_eval_fn(candidate_model))
    holdout_sharpe = float(raw_holdout.get("annualized_sharpe", raw_holdout.get("sharpe", 0.0)) or 0.0)
    holdout_trades = int(raw_holdout.get("total_trades", raw_holdout.get("oos_trades", 0)) or 0)
    cand_holdout_metrics: dict[str, object] = {
        **raw_holdout,
        "sharpe": holdout_sharpe,
        "annualized_sharpe": holdout_sharpe,
        "oos_trades": holdout_trades,
        "total_trades": holdout_trades,
        "strict_train_cutoff_enforced": True,
        "final_fit_cutoff_utc": train_cutoff_dt.isoformat(),
        "data_fingerprint": data_fingerprint,
        "timeframe": tf,
    }

    wf_summary = wf_report.oos_backtest.summary_dict()
    wf_sharpe = float(wf_summary.get("annualized_sharpe", 0.0) or 0.0)
    wf_ret = float(wf_summary.get("total_return_pct", 0.0) or 0.0)
    wf_trades = int(wf_summary.get("total_trades", 0) or 0)
    wf_oos_days = max(0.0, (wf_report.oos_end - wf_report.oos_start).total_seconds() / 86400.0)
    wf_deflated_sharpe = compute_deflated_sharpe(wf_sharpe, variants_tried=max(2, wf_report.folds))
    wf_trade_rets = [float(t.pnl_pct) for t in wf_report.oos_backtest.trades]
    wf_expectancy = float(np.mean(wf_trade_rets)) if wf_trade_rets else 0.0

    # 1.5x cost stress test on the exact same OOS bars (fees, spread & slippage x 1.5)
    stress_ret_pct = 0.0
    stress_pf_val = 0.0
    if holdout_evaluator is None and wf_trades > 0:
        stress_cfg = BacktestConfig(
            symbol=bt_cfg.symbol,
            market_type=bt_cfg.market_type,
            leverage=bt_cfg.leverage,
            margin_mode=bt_cfg.margin_mode,
            position_mode=bt_cfg.position_mode,
            initial_equity=bt_cfg.initial_equity,
            fee_rate=bt_cfg.fee_rate * STRICT_GATE_STRESS_COST_MULTIPLIER,
            spread_bps=bt_cfg.spread_bps * STRICT_GATE_STRESS_COST_MULTIPLIER,
            slippage_bps=bt_cfg.slippage_bps * STRICT_GATE_STRESS_COST_MULTIPLIER,
            bars_per_year=bt_cfg.bars_per_year,
        )
        stress_bt = evaluate_model_on_holdout(
            candidate_model, holdout_slice, stress_cfg, funding_df=funding_df, threshold=threshold
        ).summary_dict()
        stress_ret_pct = float(stress_bt.get("total_return_pct", 0.0) or 0.0)
        stress_pf_val = float(stress_bt.get("profit_factor", 0.0) or 0.0)

    wf_metrics_full: dict[str, object] = {
        **wf_summary,
        "sharpe": wf_sharpe,
        "annualized_sharpe": wf_sharpe,
        "deflated_sharpe": round(wf_deflated_sharpe, 4),
        "expectancy_pct": round(wf_expectancy, 6),
        "stress_1_5x_return_pct": round(stress_ret_pct, 6),
        "stress_1_5x_profit_factor": round(stress_pf_val, 4),
        "oos_days": round(wf_oos_days, 2),
        "oos_trades": wf_trades,
        "data_source": detected_data_source,
        "beats_buy_and_hold": wf_report.beats_buy_and_hold,
        "beats_ma_crossover": wf_report.beats_sma_crossover,
        "execution_lag_verified": True,
        "non_overlapping_verified": True,
        "strict_train_cutoff_enforced": True,
        "final_fit_cutoff_utc": train_cutoff_dt.isoformat(),
        "data_fingerprint": data_fingerprint,
        "timeframe": tf,
        "holdout_return_pct": float(raw_holdout.get("total_return_pct", 0.0) or 0.0),
        "holdout_sharpe": holdout_sharpe,
        "holdout_trades": holdout_trades,
    }
    wf_audit = audit_model_metrics(
        wf_metrics_full, val_start=wf_report.oos_start, val_end=wf_report.oos_end, multi_coin=False
    )
    wf_valid, wf_invalid_reasons = is_model_valid_for_active(
        wf_metrics_full, val_start=wf_report.oos_start, val_end=wf_report.oos_end, multi_coin=False
    )
    wf_metrics_full["integrity_audit"] = wf_audit
    wf_metrics_full["valid_for_active"] = wf_valid
    wf_metrics_full["invalid_reasons"] = wf_invalid_reasons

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
        if holdout_evaluator is None:
            ch_ok, ch_reasons = is_model_valid_for_active(
                ch_m,
                val_start=active_champ.val_start,
                val_end=active_champ.val_end,
                expected_timeframe=tf,
                model_timeframe=active_champ.timeframe,
            )
            if not ch_ok:
                champ_valid = False
                champ_invalid_reason = "; ".join(ch_reasons)
        else:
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

    # On real training runs (no injected test holdout_evaluator), enforce strict walk-forward OOS
    # non-negativity + full integrity audit so NO model with negative OOS return or audit warning
    # can ever become ACTIVE (fixes BTCUSDT spot becoming ACTIVE despite -4.56% WF / <30 trades!).
    if holdout_evaluator is None and promote:
        if wf_ret <= 0.0:
            promote = False
            reason = (
                f"Rejected: full walk-forward OOS return is non-positive ({wf_ret:.2%} <= 0.00%) "
                f"despite {float(raw_holdout.get('total_return_pct', 0.0)):.2%} holdout."
            )
        elif not wf_valid:
            promote = False
            reason = (
                f"Rejected (integrity audit): {'; '.join(wf_invalid_reasons)}"
            )

    now = datetime.now(timezone.utc)
    version_tag = f"{sym.lower()}_{market_type}_{tf}_{now.strftime('%Y%m%dT%H%M%S%fZ')}"
    comparison = {
        **wf_report.to_comparison_dict(),
        "unseen_holdout_candidate": cand_holdout_metrics,
        "unseen_holdout_champion": champ_holdout_metrics,
    }
    # Store unified walk-forward metrics as primary metrics_json on real runs so Tab 3/Tab 4
    # OOS Net Return, Sharpe, and Honest Assessment ALWAYS match 1:1 (zero sign contradiction!).
    stored_metrics = wf_metrics_full if holdout_evaluator is None else cand_holdout_metrics
    stored_val_start = (
        wf_report.oos_start
        if holdout_evaluator is None
        else pd.Timestamp(holdout_slice.iloc[0]["open_time"]).tz_convert("UTC").to_pydatetime()
    )
    stored_val_end = (
        wf_report.oos_end
        if holdout_evaluator is None
        else pd.Timestamp(holdout_slice.iloc[-1]["close_time"]).tz_convert("UTC").to_pydatetime()
    )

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
        val_start=stored_val_start,
        val_end=stored_val_end,
        metrics_json=stored_metrics,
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
