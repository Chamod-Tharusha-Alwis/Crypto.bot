"""Module 22 tests: strict model selection validity, post-both-cutoffs head-to-head,
30m timeframe alignment, Trading Settings min_leverage > safety cap warnings, and PAUSE 0x lock."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi.testclient import TestClient
import lightgbm as lgb
import numpy as np
import pytest
from sqlalchemy.orm import Session

from app.analysis.news import NewsFeedSnapshot, UntrustedNewsItem
from app.analysis.safety_filter import DECISION_PAUSE
from app.collector.binance_public import CandleRecord
from app.collector.service import ingest_candles, load_candles_df
from app.config import get_settings
from app.db.models import BotState, ModelVersion
from app.db.session import get_db
from app.main import create_app
from app.ml.walk_forward import save_model_artifact
from app.retraining.scheduler import train_and_evaluate_all_bots
from app.risk.dynamic_leverage import select_dynamic_leverage
from app.risk.engine import get_or_create_bot_state
from app.risk.trading_settings import (
    TRADING_PRESETS,
    preview_trade_with_settings,
)
from app.safety import (
    EXECUTION_MODE_AUTO_DEMO,
    EXECUTION_MODE_EXPERIMENTAL_DEMO_AUTO,
    EXECUTION_MODE_SIGNAL_ONLY,
    MARKET_TYPE_FUTURES,
)
from app.scanner.all_coin import (
    ALL_MARKET_AI_SYMBOL,
    ALL_MARKET_AI_TIMEFRAME,
    UNIVERSAL_FEATURE_COLS,
    ScreenedCoin,
    build_cross_coin_features,
    is_model_valid_for_active,
    run_all_market_ai_scan,
    train_universal_cross_coin_model,
)


def _seed_bars(
    session: Session,
    symbol: str,
    timeframe: str,
    end_utc: datetime,
    n: int = 320,
    seed: int = 1,
) -> None:
    step_min = 30 if timeframe == "30m" else 60
    t0 = end_utc - timedelta(minutes=step_min * n)
    rng = np.random.default_rng(seed)
    rets = rng.normal(0.0002, 0.004, size=n)
    base = 65_000.0 if symbol == "BTCUSDT" else 150.0
    close = base * np.exp(np.cumsum(rets))
    open_ = np.roll(close, 1)
    open_[0] = base
    recs = [
        CandleRecord(
            symbol=symbol,
            market_type=MARKET_TYPE_FUTURES,
            timeframe=timeframe,
            open_time=t0 + timedelta(minutes=step_min * i),
            close_time=t0 + timedelta(minutes=step_min * (i + 1)),
            open=float(open_[i]),
            high=float(max(open_[i], close[i]) * 1.003),
            low=float(min(open_[i], close[i]) * 0.997),
            close=float(close[i]),
            volume=500.0 + float(i % 7) * 10.0,
            source="test_m22",
        )
        for i in range(n)
    ]
    ingest_candles(
        session,
        recs,
        symbol,
        MARKET_TYPE_FUTURES,
        timeframe,
        "test_m22",
        now_utc=end_utc + timedelta(minutes=5),
    )


def test_item1_invalid_or_negative_oos_model_never_active_and_dashboard_shows_no_valid_model(
    migrated_db, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Requirement 1: Audit-warned or negative OOS model MUST NOT be ACTIVE.
    If no model passes, dashboard shows 'No valid model' and auto_demo is forced signal-only."""
    now = datetime(2026, 9, 1, 12, 0, tzinfo=timezone.utc)

    # Direct validity gate checks
    ok_neg, r_neg = is_model_valid_for_active(
        {
            "total_return_pct": -0.02,
            "sharpe": 0.5,
            "oos_trades": 50,
            "execution_lag_verified": True,
            "non_overlapping_verified": True,
        },
        val_start=now - timedelta(days=70),
        val_end=now,
    )
    assert ok_neg is False
    assert any("Negative" in r for r in r_neg)

    ok_audit, r_audit = is_model_valid_for_active(
        {
            "total_return_pct": 0.6151,
            "sharpe": 10.22,
            "oos_trades": 18,
        },
        val_start=now - timedelta(days=9),
        val_end=now,
    )
    assert ok_audit is False
    assert any("Sharpe" in r for r in r_audit)

    ok_tf, r_tf = is_model_valid_for_active(
        {
            "total_return_pct": 0.12,
            "sharpe": 1.5,
            "oos_trades": 60,
            "execution_lag_verified": True,
            "non_overlapping_verified": True,
        },
        val_start=now - timedelta(days=70),
        val_end=now,
        expected_timeframe="30m",
        model_timeframe="1h",
    )
    assert ok_tf is False
    assert any("Timeframe mismatch" in r for r in r_tf)

    # Train on 220 bars (~10 non-overlapping periods -> <30 OOS trades -> guaranteed audit warning!)
    # Even with NO prior active model, an audit-warned model MUST be rejected (NEVER ACTIVE)!
    with Session(migrated_db) as s:
        _seed_bars(s, "BTCUSDT", "30m", now, n=220, seed=101)
        _seed_bars(s, "SOLUSDT", "30m", now, n=220, seed=102)
        mv = train_universal_cross_coin_model(s, timeframe="30m", artifacts_dir=tmp_path)
        assert mv.metrics_json["integrity_audit"]["suspicious"] is True
        assert mv.status == "rejected"
        assert mv.approved_for_auto is False
        bot = s.get(BotState, (ALL_MARKET_AI_SYMBOL, MARKET_TYPE_FUTURES))
        assert bot is not None
        assert bot.active_model_id is None

        # Now seed an already-active legacy e8ee37-like 1h inflated model on the bot
        legacy = ModelVersion(
            symbol=ALL_MARKET_AI_SYMBOL,
            market_type=MARKET_TYPE_FUTURES,
            timeframe="1h",
            version_tag="v20260801_allcoin_e8ee37",
            artifact_path=str(mv.artifact_path),
            train_start=now - timedelta(days=30),
            train_end=now - timedelta(days=10),
            val_start=now - timedelta(days=10),
            val_end=now,
            metrics_json={"total_return_pct": 0.6151, "sharpe": 10.22, "oos_trades": 18},
            baseline_comparison_json={},
            status="active",
            approved_for_auto=True,
        )
        s.add(legacy)
        s.flush()
        bot.active_model_id = legacy.id
        bot.execution_mode = EXECUTION_MODE_AUTO_DEMO
        s.commit()

        # Dashboard overview MUST NOT display e8ee37 as a valid active model!
        monkeypatch.setenv("ADMIN_USERNAME", "admin")
        monkeypatch.setenv("ADMIN_PASSWORD", "m22-test-pass-99")
        monkeypatch.setenv("JWT_SECRET_KEY", "m22-jwt-secret-0123456789abcdef012345")
        monkeypatch.setenv("DISABLE_SCHEDULER", "1")
        monkeypatch.setenv("DISABLE_STARTUP_DB_SEED", "1")
        monkeypatch.setenv("DISABLE_STARTUP_RECONCILE", "1")
        get_settings.cache_clear()
        app = create_app()

        def _override_db():
            with Session(migrated_db) as sess:
                yield sess

        app.dependency_overrides[get_db] = _override_db
        try:
            with TestClient(app) as client:
                tok = client.post(
                    "/api/auth/login",
                    json={"username": "admin", "password": "m22-test-pass-99"},
                ).json()["access_token"]
                headers = {"Authorization": f"Bearer {tok}"}

                ov = client.get("/api/dashboard/overview", headers=headers).json()
                ai_bot = next(
                    b
                    for b in ov["bots"]
                    if b["symbol"] == ALL_MARKET_AI_SYMBOL and b["market_type"] == MARKET_TYPE_FUTURES
                )
                assert ai_bot["active_model_valid"] is False
                assert ai_bot["active_model_display"] == "No valid model"
                assert ai_bot["active_model_tag"] is None
                assert ai_bot["active_model_approved"] is False

                legacy_row = next(m for m in ov["models"] if m["version_tag"] == "v20260801_allcoin_e8ee37")
                assert legacy_row["status"] == "invalid"
                assert legacy_row["valid_for_active"] is False

                # Attempting to set auto_demo with invalid model MUST fail with 409!
                r_auto = client.post(
                    f"/api/bots/{ALL_MARKET_AI_SYMBOL}/{MARKET_TYPE_FUTURES}/execution-mode",
                    json={"execution_mode": "auto_demo"},
                    headers=headers,
                )
                assert r_auto.status_code == 409
                assert "No valid model" in r_auto.json()["detail"]
        finally:
            get_settings.cache_clear()

        # Retraining demotes invalid legacy active model & forces bot back to signal_only
        mv_re = train_universal_cross_coin_model(s, timeframe="30m", artifacts_dir=tmp_path)
        assert mv_re.status == "rejected"
        s.refresh(legacy)
        s.refresh(bot)
        assert legacy.status == "invalid"
        assert legacy.approved_for_auto is False
        assert bot.active_model_id is None
        assert bot.execution_mode == EXECUTION_MODE_SIGNAL_ONLY


def test_item2_head_to_head_strictly_after_both_models_training_cutoffs(
    migrated_db, tmp_path: Path
) -> None:
    """Requirement 2: Final booster trains strictly <= train_end (never on val bars).
    Head-to-head uses ONLY data strictly after BOTH models' training cutoffs."""
    now = datetime(2026, 9, 10, 12, 0, tzinfo=timezone.utc)
    with Session(migrated_db) as s:
        _seed_bars(s, "BTCUSDT", "30m", now, n=420, seed=201)
        _seed_bars(s, "SOLUSDT", "30m", now, n=420, seed=202)

        # Build a valid earlier active model with an explicit strict cutoff 5 days before `now`
        df_btc = load_candles_df(s, "BTCUSDT", MARKET_TYPE_FUTURES, "30m")
        feat = build_cross_coin_features(df_btc).dropna(subset=list(UNIVERSAL_FEATURE_COLS))
        earlier_cutoff = now - timedelta(days=5)
        early_feat = feat[feat["open_time"] <= earlier_cutoff]
        y = np.where(np.arange(len(early_feat)) % 2 == 0, 1, 0)
        booster = lgb.train(
            {"objective": "binary", "verbose": -1, "min_data_in_leaf": 2, "num_leaves": 4},
            lgb.Dataset(early_feat[list(UNIVERSAL_FEATURE_COLS)], label=y),
            num_boost_round=15,
        )
        art = save_model_artifact(
            booster, tmp_path, ALL_MARKET_AI_SYMBOL, MARKET_TYPE_FUTURES, "valid_earlier_30m", {}
        )
        active_prev = ModelVersion(
            symbol=ALL_MARKET_AI_SYMBOL,
            market_type=MARKET_TYPE_FUTURES,
            timeframe="30m",
            version_tag="valid_earlier_30m",
            artifact_path=str(art),
            train_start=now - timedelta(days=90),
            train_end=earlier_cutoff,
            val_start=now - timedelta(days=70),
            val_end=now - timedelta(days=5),
            metrics_json={
                "total_return_pct": 0.14,
                "sharpe": 1.6,
                "oos_trades": 55,
                "execution_lag_verified": True,
                "non_overlapping_verified": True,
                "strict_train_cutoff_enforced": True,
                "final_fit_cutoff_utc": earlier_cutoff.isoformat(),
            },
            baseline_comparison_json={},
            status="active",
            approved_for_auto=True,
        )
        s.add(active_prev)
        s.commit()

        challenger = train_universal_cross_coin_model(
            s, timeframe="30m", horizon=8, artifacts_dir=tmp_path
        )
        # 1. Challenger's own final_fit_cutoff_utc MUST be strictly BEFORE val_start!
        assert challenger.metrics_json["strict_train_cutoff_enforced"] is True
        ch_cutoff = datetime.fromisoformat(challenger.metrics_json["final_fit_cutoff_utc"])
        val_start = challenger.val_start.replace(tzinfo=timezone.utc) if challenger.val_start.tzinfo is None else challenger.val_start
        assert ch_cutoff < val_start

        # 2. Head-to-head used ONLY bars strictly AFTER BOTH models' cutoffs!
        cmp = challenger.baseline_comparison_json["same_period_comparison"]
        assert cmp["comparison_mode"] == "post_both_cutoffs_head_to_head"
        assert cmp["post_cutoff_periods"] > 0
        eval_start = datetime.fromisoformat(cmp["eval_start_utc"])
        combined_cutoff = datetime.fromisoformat(cmp["combined_cutoff_utc"])
        assert eval_start > combined_cutoff
        assert eval_start > earlier_cutoff
        assert eval_start > ch_cutoff


def test_item3_30m_training_and_live_scan_timeframe_alignment(
    migrated_db, tmp_path: Path
) -> None:
    """Requirement 3: ALL_MARKET_AI trains strictly on 30m (no silent 1h fallback),
    and 30m live scan refuses a 1h active model and runs signal-only."""
    now = datetime(2026, 9, 12, 12, 0, tzinfo=timezone.utc)
    old_dt = now - timedelta(days=200)
    with Session(migrated_db) as s:
        # Seed ONLY 1h candles (ZERO 30m candles!)
        _seed_bars(s, "BTCUSDT", "1h", now, n=320, seed=301)
        _seed_bars(s, "SOLUSDT", "1h", now, n=320, seed=302)

        # Multi-bot retraining MUST report missing_data for ALL_MARKET_AI on 30m — NEVER train 1h!
        results = train_and_evaluate_all_bots(s, artifacts_dir=tmp_path)
        ai_res = next(r for r in results if r["bot"] == f"{ALL_MARKET_AI_SYMBOL}/{MARKET_TYPE_FUTURES}")
        assert ai_res["timeframe"] == ALL_MARKET_AI_TIMEFRAME == "30m"
        assert ai_res["status"] == "missing_data"
        assert "30m" in ai_res["reason"]

        # Seed 30m candles + attach a valid-looking 1h model to ALL_MARKET_AI -> 30m scan MUST refuse it!
        _seed_bars(s, "BTCUSDT", "30m", now, n=120, seed=303)
        df_btc = load_candles_df(s, "BTCUSDT", MARKET_TYPE_FUTURES, "30m")
        feat = build_cross_coin_features(df_btc).dropna(subset=list(UNIVERSAL_FEATURE_COLS))
        y = np.ones(len(feat), dtype=int)
        y[0] = 0
        booster = lgb.train(
            {"objective": "binary", "verbose": -1, "min_data_in_leaf": 1, "num_leaves": 4},
            lgb.Dataset(feat[list(UNIVERSAL_FEATURE_COLS)], label=y),
            num_boost_round=10,
        )
        art = save_model_artifact(booster, tmp_path, ALL_MARKET_AI_SYMBOL, MARKET_TYPE_FUTURES, "mismatch_1h", {})
        mv_1h = ModelVersion(
            symbol=ALL_MARKET_AI_SYMBOL,
            market_type=MARKET_TYPE_FUTURES,
            timeframe="1h",
            version_tag="mismatch_1h",
            artifact_path=str(art),
            train_start=now - timedelta(days=90),
            train_end=now - timedelta(days=70),
            val_start=now - timedelta(days=65),
            val_end=now,
            metrics_json={
                "total_return_pct": 0.15,
                "sharpe": 1.6,
                "oos_trades": 55,
                "execution_lag_verified": True,
                "non_overlapping_verified": True,
            },
            baseline_comparison_json={},
            status="active",
            approved_for_auto=True,
        )
        s.add(mv_1h)
        s.flush()
        bot = get_or_create_bot_state(s, ALL_MARKET_AI_SYMBOL, MARKET_TYPE_FUTURES)
        bot.active_model_id = mv_1h.id
        bot.running = True
        bot.execution_mode = EXECUTION_MODE_AUTO_DEMO
        s.commit()

        screened = [
            ScreenedCoin("BTCUSDT", "TRADING", 2e9, 2.0, 65000.0, 65000.0, 1.0, 0.0001, old_dt, True, None, 10.0),
        ]
        fresh_news = NewsFeedSnapshot(
            fetched_at_utc=now - timedelta(minutes=2),
            feeds_succeeded=["coindesk", "decrypt", "federal_reserve"],
            items=[],
        )
        res = run_all_market_ai_scan(
            session=s,
            collect_candles=False,
            timeframe="30m",
            now_utc=now,
            news_fetcher=lambda: fresh_news,
            screened_override=(screened, screened),
            account_equity=10_000.0,
        )
        assert res["timeframe"] == "30m"
        assert res["active_model_valid"] is False
        assert res["active_model_display"] == "No valid model"
        assert any("Timeframe mismatch" in r for r in res["active_model_invalid_reasons"])
        assert res["executed_trade_ids"] == []  # Refused auto_demo on 1h model during 30m scan!


def test_item4_trading_settings_warns_when_min_leverage_above_safety_cap() -> None:
    """Requirement 4: Trading Settings warns when min_leverage exceeds safety caps."""
    base_cfg = {
        k: v
        for k, v in TRADING_PRESETS["conservative"].items()
        if k not in ("label", "description")
    }
    # Case A: min_leverage=8x during high volatility (ATR=5% -> safety cap 2x)
    high_min = {**base_cfg, "min_leverage": 8, "max_leverage": 15}
    prev = preview_trade_with_settings(
        settings_payload=high_min,
        symbol="SOLUSDT",
        side="long",
        entry_price=150.0,
        atr_pct=0.05,
        account_equity=10_000.0,
        safety_filter_decision="TRADE",
        coin_exchange_max_leverage=20,
        mmr=0.004,
    )
    assert prev["safe_leverage"] == 2
    assert prev["would_skip"] is True
    assert prev["min_leverage_exceeds_safety_cap"] is True
    assert len(prev["warnings"]) >= 1
    assert any("8x" in w and "2x" in w for w in prev["warnings"])

    # Case B: min_leverage=2x during REDUCE (safety cap 1x)
    med_min = {**base_cfg, "min_leverage": 2, "max_leverage": 5}
    prev_red = preview_trade_with_settings(
        settings_payload=med_min,
        symbol="BTCUSDT",
        side="long",
        entry_price=65_000.0,
        atr_pct=0.01,
        account_equity=10_000.0,
        safety_filter_decision="REDUCE",
        coin_exchange_max_leverage=20,
        mmr=0.004,
    )
    assert prev_red["safe_leverage"] == 1
    assert prev_red["would_skip"] is True
    assert prev_red["min_leverage_exceeds_safety_cap"] is True
    assert any("REDUCE" in w for w in prev_red["warnings"])


def test_item5_safety_pause_never_allows_leverage_or_entries(migrated_db) -> None:
    """Requirement 5: PAUSE ALWAYS sets leverage=0x (never 'safety PAUSE -> 20x') and blocks ALL entries."""
    # 1. Direct dynamic leverage test
    lev = select_dynamic_leverage(
        symbol="BTCUSDT",
        stop_loss_distance_pct=0.01,
        atr_pct=0.008,
        safety_filter_decision=DECISION_PAUSE,
        coin_exchange_max_leverage=50,
        mmr=0.004,
        notional_usdt=1_000.0,
        min_leverage=1,
        max_leverage=20,
    )
    assert lev.selected_leverage == 0
    assert lev.safe_leverage == 0
    assert lev.safety_cap == 0
    assert lev.isolated_margin_required == 0.0
    assert lev.skipped_below_min_leverage is True
    assert "safety PAUSE -> 0x" in lev.leverage_reason
    assert "safety PAUSE -> 20x" not in lev.leverage_reason

    # 2. Preview under PAUSE returns 0x and skips without ZeroDivisionError
    base_cfg = {
        k: v
        for k, v in TRADING_PRESETS["conservative"].items()
        if k not in ("label", "description")
    }
    prev_pause = preview_trade_with_settings(
        settings_payload={**base_cfg, "min_leverage": 1, "max_leverage": 20},
        symbol="BTCUSDT",
        side="long",
        entry_price=65_000.0,
        atr_pct=0.01,
        account_equity=10_000.0,
        safety_filter_decision=DECISION_PAUSE,
        coin_exchange_max_leverage=20,
        mmr=0.004,
    )
    assert prev_pause["selected_leverage"] == 0
    assert prev_pause["safe_leverage"] == 0
    assert prev_pause["would_skip"] is True
    assert prev_pause["isolated_margin_required_usdt"] == 0.0

    # 3. Full live scan during PAUSE (even with running=True + experimental_demo_auto) -> 0x & 0 trades!
    now = datetime(2026, 9, 14, 12, 0, tzinfo=timezone.utc)
    old_dt = now - timedelta(days=200)
    with Session(migrated_db) as s:
        _seed_bars(s, "BTCUSDT", "30m", now, n=120, seed=501)
        _seed_bars(s, "SOLUSDT", "30m", now, n=120, seed=502)
        bot = get_or_create_bot_state(s, ALL_MARKET_AI_SYMBOL, MARKET_TYPE_FUTURES)
        bot.running = True
        bot.execution_mode = EXECUTION_MODE_EXPERIMENTAL_DEMO_AUTO
        s.commit()

        pause_news = NewsFeedSnapshot(
            fetched_at_utc=now - timedelta(minutes=2),
            feeds_succeeded=["coindesk", "decrypt", "federal_reserve"],
            items=[
                UntrustedNewsItem(
                    source="coindesk",
                    title="Binance exchange hacked for $500M, withdrawals suspended",
                    summary="Emergency halt",
                    published_utc=now - timedelta(minutes=15),
                    severity="SEVERE_HACK",
                    scope="global",
                )
            ],
        )
        screened = [
            ScreenedCoin("BTCUSDT", "TRADING", 2e9, 2.0, 65000.0, 65000.0, 1.0, 0.0001, old_dt, True, None, 10.0),
            ScreenedCoin("SOLUSDT", "TRADING", 5e8, 3.0, 150.0, 150.0, 2.0, 0.0001, old_dt, True, None, 9.0),
        ]
        res = run_all_market_ai_scan(
            session=s,
            collect_candles=False,
            timeframe="30m",
            min_edge_pct=0.0001,
            now_utc=now,
            news_fetcher=lambda: pause_news,
            screened_override=(screened, screened),
            account_equity=10_000.0,
        )
        assert res["safety_decision"]["decision"] == DECISION_PAUSE
        assert res["executed_trade_ids"] == []
        assert len(res["top_signals"]) == 2
        for sig in res["top_signals"]:
            assert sig["action_taken"] == "paused_by_safety_filter"
            assert sig["selected_leverage"] == 0
            assert sig["margin_required_usdt"] == 0.0
            assert "safety PAUSE -> 0x" in sig["leverage_reason"]
            assert "20x" not in sig["leverage_reason"].split("safety PAUSE")[1]
