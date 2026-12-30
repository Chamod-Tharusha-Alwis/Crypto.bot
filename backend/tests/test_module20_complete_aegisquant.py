"""Module 20 Tests:
1. Safety filter: single-coin hack pauses that coin; other-exchange hack -> REDUCE;
   Binance / market-wide -> PAUSE; incident-date & first-report 24h expiry (repeated stories don't restart).
2. Same-unseen-period head-to-head comparison between active model (with legacy 61.51% / Sharpe 10.22)
   and new challenger on identical data & costs, without loosening approval rules.
3. Train & evaluate ALL 5 bots (ALL_MARKET_AI, BTC futures, BTC spot, SCANNER_TOP30, XAUUSD)
   honestly reporting missing_data for XAUUSD (never faking a model).
4. 30m Auto-Run in Experimental Demo Auto, cross-bot duplicate position prevention,
   and scheduler telemetry (last_run_at, next_run_at, last_error).
5. Overview API non-null arrays (heartbeats, safety_decisions, scheduler_jobs, per_bot why_no_trades)
   and manual Reset Kill Switch keeping bot stopped.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi.testclient import TestClient
import numpy as np
import pytest
from sqlalchemy.orm import Session

from app.analysis.news import (
    NewsFeedSnapshot,
    UntrustedNewsItem,
    classify_untrusted_headline,
    extract_affected_coins_and_scope,
    extract_incident_datetime,
)
from app.analysis.safety_filter import (
    DECISION_PAUSE,
    DECISION_REDUCE,
    DECISION_TRADE,
    evaluate_market_safety,
    reset_incident_first_seen_cache,
)
from app.collector.schemas import CandleRecord
from app.collector.service import ingest_candles
from app.config import get_settings
from app.db.models import ModelVersion, Trade
from app.db.session import get_db
from app.main import create_app
from app.retraining.scheduler import (
    create_weekly_scheduler,
    get_scheduler_status,
    train_and_evaluate_all_bots,
)
from app.risk.engine import get_or_create_bot_state
from app.runtime.supervisor import DemoTradingSupervisor
from app.safety import (
    ACCOUNT_ENV_DEMO,
    EXECUTION_MODE_EXPERIMENTAL_DEMO_AUTO,
    MARKET_TYPE_FUTURES,
    MARKET_TYPE_MT5_DEMO,
    MARKET_TYPE_SPOT,
)
from app.scanner.all_coin import (
    ALL_MARKET_AI_SYMBOL,
    ScreenedCoin,
    run_all_market_ai_scan,
    train_universal_cross_coin_model,
)
from app.scanner.service import SCANNER_BOT_SYMBOL


def _seed_candles(
    session: Session,
    symbol: str,
    market_type: str,
    timeframe: str,
    now: datetime,
    n: int = 320,
    seed: int = 1,
) -> None:
    step_min = 30 if timeframe == "30m" else 60
    t0 = now - timedelta(minutes=step_min * n)
    rng = np.random.default_rng(seed)
    rets = rng.normal(0.0002, 0.004, size=n)
    base = 60_000.0 if symbol == "BTCUSDT" else 150.0
    close = base * np.exp(np.cumsum(rets))
    open_ = np.roll(close, 1)
    open_[0] = base
    recs = [
        CandleRecord(
            symbol=symbol,
            market_type=market_type,
            timeframe=timeframe,
            open_time=t0 + timedelta(minutes=step_min * i),
            close_time=t0 + timedelta(minutes=step_min * (i + 1)),
            open=float(open_[i]),
            high=float(max(open_[i], close[i]) * 1.0025),
            low=float(min(open_[i], close[i]) * 0.9975),
            close=float(close[i]),
            volume=500.0 + float(i % 10) * 10.0,
            source="test_m20",
        )
        for i in range(n)
    ]
    ingest_candles(session, recs, symbol, market_type, timeframe, "test_m20", now_utc=now + timedelta(minutes=5))


def test_safety_filter_other_exchange_reduce_binance_pause_and_24h_incident_expiry() -> None:
    reset_incident_first_seen_cache()
    now = datetime(2026, 8, 10, 12, 0, tzinfo=timezone.utc)
    fresh_candle = now - timedelta(minutes=10)

    # 1. Other exchange hack (Bybit) -> REDUCE (NOT PAUSE!)
    bybit_title = "Bybit exchange hacked for $50 million in hot wallet breach"
    sev_b, _ = classify_untrusted_headline(bybit_title)
    assert sev_b == "SEVERE_HACK"
    scope_b, aff_b = extract_affected_coins_and_scope(bybit_title, severity=sev_b)
    assert scope_b == "other_exchange"
    assert aff_b == ()

    reg: dict[str, datetime] = {}
    snap_bybit_t0 = NewsFeedSnapshot(
        fetched_at_utc=now - timedelta(minutes=2),
        feeds_succeeded=["coindesk", "decrypt", "federal_reserve"],
        items=[
            UntrustedNewsItem(
                source="coindesk",
                title=bybit_title,
                summary="",
                published_utc=now - timedelta(hours=1),
                severity=sev_b,
                scope=scope_b,
                affected_symbols=aff_b,
            )
        ],
    )
    d_bybit = evaluate_market_safety(
        now_utc=now,
        latest_candle_close_utc=fresh_candle,
        news_snapshot=snap_bybit_t0,
        incident_first_seen=reg,
    )
    assert d_bybit.decision == DECISION_REDUCE
    assert d_bybit.size_multiplier == 0.5
    assert any("Other-exchange hack REDUCE" in r for r in d_bybit.reasons)

    # 2. Repeated story 25 hours later MUST NOT restart the 24h clock -> EXPIRED -> TRADE!
    later = now + timedelta(hours=25)
    snap_bybit_repeat = NewsFeedSnapshot(
        fetched_at_utc=later - timedelta(minutes=2),
        feeds_succeeded=["coindesk", "decrypt", "federal_reserve"],
        items=[
            UntrustedNewsItem(
                source="decrypt",
                title="Bybit exchange hacked update: analysts review $50 million breach",
                summary="",
                published_utc=later - timedelta(minutes=15),  # freshly published repeat!
                severity="SEVERE_HACK",
                scope="other_exchange",
            )
        ],
    )
    d_expired = evaluate_market_safety(
        now_utc=later,
        latest_candle_close_utc=later - timedelta(minutes=10),
        news_snapshot=snap_bybit_repeat,
        incident_first_seen=reg,
    )
    assert d_expired.decision == DECISION_TRADE
    assert len(d_expired.data_freshness.get("expired_incidents_ignored") or []) >= 1

    # 3. Article published TODAY referencing an old incident date ('3 days ago') -> EXPIRED -> TRADE!
    old_inc_title = "Kraken exchange hacked 3 days ago: post-mortem report released"
    inc_dt = extract_incident_datetime(old_inc_title, "", now - timedelta(minutes=20), now)
    assert inc_dt is not None and (now - inc_dt) >= timedelta(days=2)
    snap_old = NewsFeedSnapshot(
        fetched_at_utc=now - timedelta(minutes=2),
        feeds_succeeded=["coindesk", "decrypt", "federal_reserve"],
        items=[
            UntrustedNewsItem(
                source="coindesk",
                title=old_inc_title,
                summary="",
                published_utc=now - timedelta(minutes=20),
                severity="SEVERE_HACK",
                scope="other_exchange",
                incident_utc=inc_dt,
            )
        ],
    )
    d_old = evaluate_market_safety(
        now_utc=now,
        latest_candle_close_utc=fresh_candle,
        news_snapshot=snap_old,
        incident_first_seen={},
    )
    assert d_old.decision == DECISION_TRADE

    # 4. Binance hack STILL triggers global PAUSE!
    bin_title = "Binance exchange hacked for $200 million, withdrawals halted"
    sev_bin, _ = classify_untrusted_headline(bin_title)
    scope_bin, _ = extract_affected_coins_and_scope(bin_title, severity=sev_bin)
    assert scope_bin == "global"
    snap_bin = NewsFeedSnapshot(
        fetched_at_utc=now - timedelta(minutes=2),
        feeds_succeeded=["coindesk", "decrypt", "federal_reserve"],
        items=[
            UntrustedNewsItem(
                source="coindesk",
                title=bin_title,
                summary="",
                published_utc=now - timedelta(minutes=20),
                severity=sev_bin,
                scope=scope_bin,
            )
        ],
    )
    d_bin = evaluate_market_safety(
        now_utc=now,
        latest_candle_close_utc=fresh_candle,
        news_snapshot=snap_bin,
        incident_first_seen={},
    )
    assert d_bin.decision == DECISION_PAUSE


def test_same_unseen_period_head_to_head_vs_legacy_61pct_sharpe10_and_all_5_bots(
    migrated_db, tmp_path: Path
) -> None:
    now = datetime(2026, 8, 12, 0, 15, tzinfo=timezone.utc)
    with Session(migrated_db) as s:
        _seed_candles(s, "BTCUSDT", MARKET_TYPE_FUTURES, "30m", now, n=320, seed=10)
        _seed_candles(s, "SOLUSDT", MARKET_TYPE_FUTURES, "30m", now, n=320, seed=20)
        _seed_candles(s, "BTCUSDT", MARKET_TYPE_FUTURES, "1h", now, n=320, seed=30)
        _seed_candles(s, "SOLUSDT", MARKET_TYPE_FUTURES, "1h", now, n=320, seed=40)
        _seed_candles(s, "BTCUSDT", MARKET_TYPE_SPOT, "1h", now, n=320, seed=50)
        # Intentionally leave XAUUSD mt5_demo EMPTY -> MUST report missing_data, NEVER fake!

        # 1. Train initial ALL_MARKET_AI model on short 320-bar window (<30 OOS trades -> audit warning!)
        # Under strict model selection, an audit-warned model MUST NOT become ACTIVE (status == rejected).
        mv1 = train_universal_cross_coin_model(s, timeframe="30m", artifacts_dir=tmp_path)
        assert mv1.status == "rejected"
        assert Path(mv1.artifact_path).is_file()

        # Simulate a legacy e8ee37-style active model stamped with 61.51% / Sharpe 10.22 (no strict cutoff)
        mv1.status = "active"
        mv1.approved_for_auto = True
        mv1.metrics_json = {
            "total_return_pct": 0.6151,
            "sharpe": 10.22,
            "oos_trades": 18,
            "coins_trained": 2,
        }
        s.commit()

        # 2. Retrain challenger -> detects legacy model trained through comparison period & demotes invalid active!
        mv2 = train_universal_cross_coin_model(s, timeframe="30m", artifacts_dir=tmp_path)
        cmp = (mv2.baseline_comparison_json or {}).get("same_period_comparison")
        assert cmp is not None
        assert cmp["comparison_mode"] == "no_post_cutoff_overlap_excluded"
        assert cmp["active_trained_on_comparison_period"] is True
        assert cmp["active_model_valid"] is False
        assert cmp["active_version_tag"] == mv1.version_tag
        assert cmp["active_stored_legacy_return_pct"] == pytest.approx(0.6151)
        assert cmp["active_stored_legacy_sharpe"] == pytest.approx(10.22)
        assert cmp["round_trip_cost"] == pytest.approx(0.0018)
        s.refresh(mv1)
        assert mv1.status == "invalid"
        assert mv1.approved_for_auto is False

        # 3. Train & evaluate ALL 5 bots honestly
        results = train_and_evaluate_all_bots(s, artifacts_dir=tmp_path)
        by_bot = {r["bot"]: r for r in results}
        assert f"{ALL_MARKET_AI_SYMBOL}/{MARKET_TYPE_FUTURES}" in by_bot
        assert f"{SCANNER_BOT_SYMBOL}/{MARKET_TYPE_FUTURES}" in by_bot
        assert f"BTCUSDT/{MARKET_TYPE_FUTURES}" in by_bot
        assert f"BTCUSDT/{MARKET_TYPE_SPOT}" in by_bot
        assert f"XAUUSD/{MARKET_TYPE_MT5_DEMO}" in by_bot
        # XAUUSD has 0 candles -> MUST honestly report missing_data (never fake a model!)
        assert by_bot[f"XAUUSD/{MARKET_TYPE_MT5_DEMO}"]["status"] == "missing_data"
        assert by_bot[f"BTCUSDT/{MARKET_TYPE_FUTURES}"]["status"] in ("active", "rejected")
        assert by_bot[f"BTCUSDT/{MARKET_TYPE_SPOT}"]["status"] in ("active", "rejected")
        assert by_bot[f"{SCANNER_BOT_SYMBOL}/{MARKET_TYPE_FUTURES}"]["status"] in ("active", "rejected")


def test_30m_auto_run_cross_bot_dedup_scheduler_telemetry_and_overview_contract(
    migrated_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "aegis-m20-pass-99")
    monkeypatch.setenv("JWT_SECRET_KEY", "aegis-m20-jwt-secret-0123456789abcdef01")
    monkeypatch.setenv("BINANCE_DEMO_API_KEY", "")
    monkeypatch.setenv("BINANCE_DEMO_API_SECRET", "")
    monkeypatch.setenv("RESEND_API_KEY", "")
    monkeypatch.setenv("DISABLE_SCHEDULER", "1")
    monkeypatch.setenv("DISABLE_STARTUP_DB_SEED", "1")
    monkeypatch.setenv("DISABLE_STARTUP_RECONCILE", "1")
    get_settings.cache_clear()

    now = datetime.now(timezone.utc)
    with Session(migrated_db) as s:
        _seed_candles(s, "BTCUSDT", MARKET_TYPE_FUTURES, "30m", now, n=120, seed=7)
        _seed_candles(s, "SOLUSDT", MARKET_TYPE_FUTURES, "30m", now, n=120, seed=8)

        # Put ALL_MARKET_AI in Experimental Demo Auto and RUNNING
        bot = get_or_create_bot_state(s, ALL_MARKET_AI_SYMBOL, MARKET_TYPE_FUTURES)
        bot.running = True
        bot.execution_mode = EXECUTION_MODE_EXPERIMENTAL_DEMO_AUTO
        # Seed an existing open BTCUSDT trade (e.g. from another bot) -> cross-bot dedup MUST skip BTCUSDT!
        s.add(
            Trade(
                account_env=ACCOUNT_ENV_DEMO,
                symbol="BTCUSDT",
                broker="binance_demo_usdtm_futures",
                market_type=MARKET_TYPE_FUTURES,
                leverage=2,
                selected_leverage=2,
                margin_mode="isolated",
                side="long",
                qty=0.002,
                entry_price=60_000.0,
                stop_loss=58_800.0,
                status="open",
            )
        )
        s.commit()

        calm_news = lambda: NewsFeedSnapshot(
            fetched_at_utc=now - timedelta(minutes=2),
            feeds_succeeded=["coindesk", "decrypt", "federal_reserve"],
            items=[UntrustedNewsItem("coindesk", "Quiet market", "", now - timedelta(minutes=5), "INFO")],
        )
        old_dt = now - timedelta(days=200)
        screened = [
            ScreenedCoin("BTCUSDT", "TRADING", 2e9, 2.0, 60000.0, 60000.0, 1.0, 0.0001, old_dt, True, None, 10.0),
            ScreenedCoin("SOLUSDT", "TRADING", 5e8, 3.0, 150.0, 150.0, 2.0, 0.0001, old_dt, True, None, 9.0),
        ]
        scan_res = run_all_market_ai_scan(
            session=s,
            collect_candles=False,
            timeframe="30m",
            now_utc=now,
            news_fetcher=calm_news,
            screened_override=(screened, screened),
            account_equity=100.0,
        )
        by_sym = {row["symbol"]: row for row in scan_res["top_signals"]}
        assert by_sym["BTCUSDT"]["action_taken"] == "skipped_duplicate_open_position"

        # Run 30m supervisor auto cycle & verify scheduler telemetry
        DemoTradingSupervisor().run_30m_auto_cycle(
            session=s,
            collect_data=False,
            news_fetcher=calm_news,
            now_utc=now,
        )
        jobs = get_scheduler_status(s, now_utc=now)
        j_by_id = {j["id"]: j for j in jobs}
        assert "auto_run_30m_cycle" in j_by_id
        assert "daily_model_retraining" in j_by_id
        assert j_by_id["auto_run_30m_cycle"]["last_run_at"] is not None
        assert j_by_id["auto_run_30m_cycle"]["next_run_at"] is not None
        assert j_by_id["daily_model_retraining"]["next_run_at"] is not None

        # Verify cron triggers fire automatically every 30m (:01,:31) and daily (00:15 UTC)
        sched = create_weekly_scheduler()
        assert "1,31" in str(sched.get_job("auto_run_30m_cycle").trigger)
        assert "minute='15'" in str(sched.get_job("daily_model_retraining").trigger)

    app = create_app()

    def _override_db():
        with Session(migrated_db) as s:
            yield s

    app.dependency_overrides[get_db] = _override_db

    try:
        with TestClient(app) as client:
            tok = client.post(
                "/api/auth/login",
                json={"username": "admin", "password": "aegis-m20-pass-99"},
            ).json()["access_token"]
            headers = {"Authorization": f"Bearer {tok}"}

            # Overview returns non-null arrays for EVERY tab (prevents Tab 6 crash!)
            ov = client.get("/api/dashboard/overview", headers=headers).json()
            assert isinstance(ov["heartbeats"], list) and len(ov["heartbeats"]) >= 1
            assert isinstance(ov["runtime_heartbeats"], list)
            assert isinstance(ov["safety_decisions"], list)
            assert isinstance(ov["scheduler_jobs"], list) and len(ov["scheduler_jobs"]) == 5
            assert isinstance(ov["candle_counts"], list)
            assert isinstance(ov["why_no_trades"]["per_bot"], list) and len(ov["why_no_trades"]["per_bot"]) >= 1

            # Kill Switch -> blocks Start (409) -> Reset Kill Switch keeps bot STOPPED!
            r_ks = client.post(
                f"/api/bots/{ALL_MARKET_AI_SYMBOL}/{MARKET_TYPE_FUTURES}/kill-switch",
                json={"reason": "test_manual_kill"},
                headers=headers,
            )
            assert r_ks.status_code == 200
            assert r_ks.json()["kill_switch_triggered"] is True
            assert r_ks.json()["running"] is False

            assert (
                client.post(
                    f"/api/bots/{ALL_MARKET_AI_SYMBOL}/{MARKET_TYPE_FUTURES}/start",
                    headers=headers,
                ).status_code
                == 409
            )

            r_rst = client.post(
                f"/api/bots/{ALL_MARKET_AI_SYMBOL}/{MARKET_TYPE_FUTURES}/kill-switch/reset",
                headers=headers,
            )
            assert r_rst.status_code == 200
            assert r_rst.json()["kill_switch_triggered"] is False
            assert r_rst.json()["running"] is False  # NEVER auto-restarts!

            # POST /api/models/train-all endpoint works and requires auth
            assert client.post("/api/models/train-all").status_code == 401
            r_ta = client.post("/api/models/train-all", headers=headers)
            assert r_ta.status_code == 200
            assert r_ta.json()["count"] == 5
    finally:
        get_settings.cache_clear()
