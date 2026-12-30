"""Tests for Module 6: Weekly retraining, unseen-data promotion gate, atomic rollback, and scheduler."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pytest
from sqlalchemy.orm import Session

from app.collector.schemas import CandleRecord
from app.collector.service import ingest_candles
from app.db.models import BotState, ModelVersion
from app.retraining.scheduler import create_weekly_scheduler
from app.retraining.service import (
    PromotionPolicy,
    retrain_and_maybe_promote,
    rollback_model,
)
from app.safety import MARKET_TYPE_FUTURES, MARKET_TYPE_SPOT


def _seed_candles(session: Session, symbol: str, market_type: str, n: int = 340, seed: int = 42) -> None:
    rng = np.random.default_rng(seed)
    t0 = datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc)
    rets = rng.normal(0.0003, 0.007, size=n)
    close = 50000.0 * np.exp(np.cumsum(rets))
    open_ = np.roll(close, 1)
    open_[0] = 50000.0
    spread = np.abs(rng.normal(0.002, 0.001, size=n))
    records = [
        CandleRecord(
            symbol=symbol,
            market_type=market_type,
            timeframe="1h",
            open_time=t0 + timedelta(hours=i),
            close_time=t0 + timedelta(hours=i + 1),
            open=float(open_[i]),
            high=float(max(open_[i], close[i]) * (1.0 + spread[i])),
            low=float(min(open_[i], close[i]) * (1.0 - spread[i])),
            close=float(close[i]),
            volume=float(rng.uniform(100.0, 500.0)),
            source="test_seed",
        )
        for i in range(n)
    ]
    ingest_candles(
        session,
        records,
        symbol=symbol,
        market_type=market_type,
        timeframe="1h",
        source="test_seed",
        now_utc=t0 + timedelta(hours=n + 10),
    )


def test_challenger_rejected_when_worse_and_promoted_when_better_then_rollback(
    migrated_db, tmp_path: Path
) -> None:
    with Session(migrated_db) as session:
        _seed_candles(session, "BTCUSDT", MARKET_TYPE_FUTURES, n=340, seed=11)
        _seed_candles(session, "BTCUSDT", MARKET_TYPE_SPOT, n=340, seed=12)

        # Deterministic evaluator simulating unseen-holdout outcomes cleanly without faking pipeline
        def _eval_v1(_m, _df, _cfg, _f):
            return {
                "total_return_pct": 0.04,
                "annualized_sharpe": 1.2,
                "max_drawdown_pct": 0.05,
                "total_trades": 10,
            }

        # 1. Initial model wins on unseen data -> promoted to active
        v1 = retrain_and_maybe_promote(
            session,
            "BTCUSDT",
            MARKET_TYPE_FUTURES,
            artifacts_root=tmp_path,
            holdout_evaluator=_eval_v1,
        )
        assert v1.status == "active"
        bot = session.get(BotState, ("BTCUSDT", MARKET_TYPE_FUTURES))
        assert bot is not None and bot.active_model_id == v1.id

        # 2. Worse challenger evaluated head-to-head on unseen data -> REJECTED, v1 stays active
        call_n = {"i": 0}

        def _eval_worse(_m, _df, _cfg, _f):
            call_n["i"] += 1
            if call_n["i"] == 1:  # candidate
                return {
                    "total_return_pct": -0.02,
                    "annualized_sharpe": -0.5,
                    "max_drawdown_pct": 0.08,
                    "total_trades": 12,
                }
            return {  # champion
                "total_return_pct": 0.03,
                "annualized_sharpe": 1.0,
                "max_drawdown_pct": 0.04,
                "total_trades": 10,
            }

        v2_bad = retrain_and_maybe_promote(
            session,
            "BTCUSDT",
            MARKET_TYPE_FUTURES,
            artifacts_root=tmp_path,
            holdout_evaluator=_eval_worse,
        )
        assert v2_bad.status == "rejected"
        assert "did not beat champion" in (v2_bad.decision_reason or "")
        session.refresh(v1)
        session.refresh(bot)
        assert v1.status == "active"
        assert bot.active_model_id == v1.id

        # 3. Better challenger wins on unseen data -> v1 retired, v3 promoted
        call_n2 = {"i": 0}

        def _eval_better(_m, _df, _cfg, _f):
            call_n2["i"] += 1
            if call_n2["i"] == 1:  # candidate
                return {
                    "total_return_pct": 0.07,
                    "annualized_sharpe": 1.8,
                    "max_drawdown_pct": 0.04,
                    "total_trades": 14,
                }
            return {  # champion
                "total_return_pct": 0.03,
                "annualized_sharpe": 1.0,
                "max_drawdown_pct": 0.04,
                "total_trades": 10,
            }

        v3_good = retrain_and_maybe_promote(
            session,
            "BTCUSDT",
            MARKET_TYPE_FUTURES,
            artifacts_root=tmp_path,
            holdout_evaluator=_eval_better,
        )
        assert v3_good.status == "active"
        session.refresh(v1)
        session.refresh(bot)
        assert v1.status == "retired"
        assert bot.active_model_id == v3_good.id

        # 4. Rollback restores v1 atomically and marks v3 rolled_back
        restored = rollback_model(session, "BTCUSDT", MARKET_TYPE_FUTURES)
        assert restored.id == v1.id
        assert restored.status == "active"
        session.refresh(v3_good)
        session.refresh(bot)
        assert v3_good.status == "rolled_back"
        assert bot.active_model_id == v1.id

        # 5. Cross-market rollback is strictly forbidden (spot model cannot be rolled back onto futures)
        v_spot = retrain_and_maybe_promote(
            session,
            "BTCUSDT",
            MARKET_TYPE_SPOT,
            artifacts_root=tmp_path,
            holdout_evaluator=_eval_v1,
        )
        assert v_spot.status == "active"
        with pytest.raises(ValueError, match="cross-assign"):
            rollback_model(session, "BTCUSDT", MARKET_TYPE_FUTURES, target_model_id=v_spot.id)


def test_weekly_scheduler_registers_cron_job() -> None:
    sched = create_weekly_scheduler(job_func=lambda: None)
    job = sched.get_job("weekly_model_retraining")
    assert job is not None
    assert "sun" in str(job.trigger).lower()
