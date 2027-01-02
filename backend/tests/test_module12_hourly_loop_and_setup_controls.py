"""Tests for Module 12: 24/7 hourly UTC job, startup_reconcile in FastAPI lifespan,
DemoTradingSupervisor bot execution (signal_only vs approved auto_demo vs PAUSE),
and authenticated Backfill & Train-Now endpoints."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi.testclient import TestClient
import numpy as np
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.analysis.news import NewsFeedSnapshot, UntrustedNewsItem
from app.collector.schemas import CandleRecord
from app.collector.service import ingest_candles
from app.config import get_settings
from app.db.models import BotState, ModelVersion, RuntimeHeartbeat, ScannerSignal, Trade
from app.db.session import get_db
from app.execution.binance_demo import BinanceDemoExecutor
from app.main import create_app
from app.ml.walk_forward import save_model_artifact, train_lightgbm_classifier
from app.ml.dataset import build_supervised_dataset
from app.retraining.scheduler import create_weekly_scheduler
from app.risk.engine import get_or_create_bot_state
from app.runtime.supervisor import HOURLY_WORKER_NAME, DemoTradingSupervisor
from app.safety import (
    EXECUTION_MODE_AUTO_DEMO,
    EXECUTION_MODE_SIGNAL_ONLY,
    MARKET_TYPE_FUTURES,
    MARKET_TYPE_SPOT,
)


def test_scheduler_registers_hourly_utc_minute_1_job() -> None:
    sched = create_weekly_scheduler(
        job_func=lambda: None,
        daily_email_func=lambda: None,
        hourly_trading_func=lambda: None,
    )
    hourly = sched.get_job("hourly_demo_trading_cycle")
    assert hourly is not None
    assert str(hourly.trigger.timezone) == "UTC"
    assert "minute='1'" in str(hourly.trigger)
    assert sched.get_job("daily_summary_email_colombo") is not None
    assert sched.get_job("weekly_model_retraining") is not None


def _seed_recent_trending_candles(
    session: Session,
    symbol: str,
    market_type: str,
    n: int = 800,
    now_utc: datetime | None = None,
) -> None:
    now = (now_utc or datetime.now(timezone.utc)).replace(minute=0, second=0, microsecond=0)
    t_start = now - timedelta(hours=n)
    # 33+ days steady uptrend with realistic constant-amplitude hourly volatility (no ATR z-score spike),
    # mild pullback then 6-bar recovery so 4h/1D trend=+1, close>VWAP, MACD>0, RSI~58.
    rets = np.where(np.arange(n) % 3 == 0, -0.0016, 0.0014)
    if n >= 20:
        rets[-14:-6] = -0.0015
        rets[-6:] = 0.0015
    close = 50_000.0 * np.exp(np.cumsum(rets))
    open_ = np.roll(close, 1)
    open_[0] = 50_000.0
    records = [
        CandleRecord(
            symbol=symbol,
            market_type=market_type,
            timeframe="1h",
            open_time=t_start + timedelta(hours=i),
            close_time=t_start + timedelta(hours=i + 1),
            open=float(open_[i]),
            high=float(max(open_[i], close[i]) * 1.002),
            low=float(min(open_[i], close[i]) * 0.998),
            close=float(close[i]),
            volume=200.0,
            source="test_seed",
        )
        for i in range(n)
    ]
    ingest_candles(
        session, records, symbol, market_type, "1h", "test_seed", now_utc=now + timedelta(minutes=5)
    )


class _LoopFakeExchange:
    def __init__(self) -> None:
        self.urls = {"api": {"fapiPrivate": "https://demo-fapi.binance.com/fapi/v1"}}
        self.orders: list[dict] = []

    def set_position_mode(self, _h, _s): pass
    def set_margin_mode(self, _m, _s): pass
    def set_leverage(self, _l, _s): pass

    def create_order(self, symbol, type, side, amount, price=None, params=None):
        self.orders.append({"symbol": symbol, "type": type, "side": side, "amount": amount, "params": params})
        if type == "STOP_MARKET":
            return {"id": f"sl-{len(self.orders)}"}
        return {"id": f"mkt-{len(self.orders)}", "filled": amount}


def test_supervisor_hourly_cycle_enforces_signal_only_approval_pause_and_idempotency(
    migrated_db, tmp_path: Path
) -> None:
    now = datetime(2026, 5, 20, 10, 1, tzinfo=timezone.utc)
    calm_news = lambda: NewsFeedSnapshot(
        fetched_at_utc=now - timedelta(minutes=5),
        feeds_succeeded=["coindesk", "decrypt", "federal_reserve"],
        items=[UntrustedNewsItem("coindesk", "Calm BTC session", "", now, "INFO")],
    )
    severe_news = lambda: NewsFeedSnapshot(
        fetched_at_utc=now - timedelta(minutes=5),
        feeds_succeeded=["coindesk", "decrypt", "federal_reserve"],
        items=[
            UntrustedNewsItem(
                "coindesk",
                "Major exchange hacked for $400 million, withdrawals halted",
                "",
                now - timedelta(minutes=10),
                "SEVERE_HACK",
            )
        ],
    )

    with Session(migrated_db) as session:
        _seed_recent_trending_candles(session, "BTCUSDT", MARKET_TYPE_FUTURES, n=800, now_utc=now)
        bot = get_or_create_bot_state(session, "BTCUSDT", MARKET_TYPE_FUTURES, leverage=2)
        assert bot.running is False
        assert bot.execution_mode == EXECUTION_MODE_SIGNAL_ONLY

        fake_ex = _LoopFakeExchange()
        ex_factory = lambda mtype: BinanceDemoExecutor(mtype, exchange=fake_ex)
        sup = DemoTradingSupervisor()

        # 1. Bot is STOPPED -> 0 signals, 0 exchange orders
        res_stopped = sup.run_hourly_cycle(
            session, collect_data=False, news_fetcher=calm_news, executor_factory=ex_factory, now_utc=now
        )
        assert res_stopped["safety_decision"]["decision"] == "TRADE"
        assert len(fake_ex.orders) == 0
        assert len(session.scalars(select(ScannerSignal)).all()) == 0

        # 2. Bot is RUNNING in signal_only mode -> logs signal, places 0 exchange orders
        bot.running = True
        session.commit()
        sup.run_hourly_cycle(
            session, collect_data=False, news_fetcher=calm_news, executor_factory=ex_factory, now_utc=now
        )
        sigs = session.scalars(select(ScannerSignal)).all()
        assert len(sigs) == 1
        assert sigs[0].action_taken == "signal_only"
        assert len(fake_ex.orders) == 0

        # 3. Switch bot to auto_demo in DB with UNAPPROVED model -> BLOCKED, 0 orders!
        from app.collector.service import load_candles_df

        df = load_candles_df(session, "BTCUSDT", MARKET_TYPE_FUTURES, "1h")
        ds = build_supervised_dataset(df, horizon=4)
        # Train a model on strong uptrend targets so it emits a long signal reliably
        ds["target"] = 1
        booster = train_lightgbm_classifier(ds, ds["target"])
        art_path = save_model_artifact(booster, tmp_path, "BTCUSDT", MARKET_TYPE_FUTURES, "test_v1", {})

        mv = ModelVersion(
            symbol="BTCUSDT",
            market_type=MARKET_TYPE_FUTURES,
            timeframe="1h",
            version_tag="test_v1",
            artifact_path=str(art_path),
            train_start=now - timedelta(days=14),
            train_end=now,
            val_start=now - timedelta(days=2),
            val_end=now,
            metrics_json={},
            baseline_comparison_json={},
            status="active",
            approved_for_auto=False,
        )
        session.add(mv)
        session.flush()
        bot.active_model_id = mv.id
        bot.execution_mode = EXECUTION_MODE_AUTO_DEMO
        session.commit()

        sup.run_hourly_cycle(
            session, collect_data=False, news_fetcher=calm_news, executor_factory=ex_factory, now_utc=now
        )
        assert len(fake_ex.orders) == 0
        latest_sig = session.scalars(select(ScannerSignal).order_by(ScannerSignal.id.desc())).first()
        assert latest_sig is not None and latest_sig.action_taken == "blocked_unapproved_model"

        # 4. Approve model, but safety filter returns PAUSE -> still 0 new orders, stops preserved!
        mv.approved_for_auto = True
        session.commit()
        res_pause = sup.run_hourly_cycle(
            session, collect_data=False, news_fetcher=severe_news, executor_factory=ex_factory, now_utc=now
        )
        assert res_pause["safety_decision"]["decision"] == "PAUSE"
        assert res_pause["safety_decision"]["active_stop_losses_preserved"] is True
        assert len(fake_ex.orders) == 0

        # 5. Calm news + approved model + auto_demo -> executes ONCE (entry + SL + TP = 3 calls),
        #    and re-running the same bar is IDEMPOTENT (still 3 calls total, zero duplicate orders!).
        sup.run_hourly_cycle(
            session, collect_data=False, news_fetcher=calm_news, executor_factory=ex_factory, now_utc=now
        )
        assert len(fake_ex.orders) == 3
        sup.run_hourly_cycle(
            session, collect_data=False, news_fetcher=calm_news, executor_factory=ex_factory, now_utc=now
        )
        assert len(fake_ex.orders) == 3
        trades = session.scalars(select(Trade)).all()
        assert len(trades) == 1 and trades[0].stop_order_id is not None and trades[0].tp_order_id is not None

        hb = session.get(RuntimeHeartbeat, HOURLY_WORKER_NAME)
        assert hb is not None and hb.cycle_count >= 5


@pytest.mark.live_binance
def test_backfill_and_train_now_endpoints_and_startup_reconcile(
    migrated_db, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "setup-controls-pass-123")
    monkeypatch.setenv("JWT_SECRET_KEY", "setup-jwt-secret-key-0123456789abcdef0123")
    monkeypatch.setenv("MODEL_ARTIFACTS_DIR", str(tmp_path))
    monkeypatch.setenv("DISABLE_SCHEDULER", "1")
    monkeypatch.setenv("DISABLE_STARTUP_DB_SEED", "1")
    monkeypatch.setenv("DISABLE_STARTUP_RECONCILE", "0")
    get_settings.cache_clear()

    # Point startup_reconcile session factory to migrated_db for this test
    import app.main as main_mod
    from sqlalchemy.orm import sessionmaker

    test_sf = sessionmaker(bind=migrated_db, autoflush=False, expire_on_commit=False)
    monkeypatch.setattr(main_mod, "get_session_factory", lambda: test_sf)

    app = create_app()

    def _override_db():
        with Session(migrated_db) as s:
            yield s

    app.dependency_overrides[get_db] = _override_db

    try:
        with TestClient(app) as client:
            # Verify startup_reconcile ran on FastAPI startup and recorded heartbeat!
            with Session(migrated_db) as session:
                hb = session.get(RuntimeHeartbeat, HOURLY_WORKER_NAME)
                assert hb is not None and hb.last_reconciled_at is not None

            # Unauthenticated calls blocked
            assert client.post("/api/data/backfill", json={"limit": 300, "top_n": 2}).status_code == 401
            assert client.post("/api/models/train-now", json={}).status_code == 401

            tok = client.post(
                "/api/auth/login",
                json={"username": "admin", "password": "setup-controls-pass-123"},
            ).json()["access_token"]
            headers = {"Authorization": f"Bearer {tok}"}

            # 1. Backfill real closed BTCUSDT futures + spot + funding + top-2 futures from demo-fapi/demo-api
            r_bf = client.post(
                "/api/data/backfill",
                json={"limit": 340, "include_top30": True, "top_n": 2, "timeframe": "1h"},
                headers=headers,
            )
            assert r_bf.status_code == 200
            bf = r_bf.json()
            assert bf["collection"]["btcusdt_futures_inserted"] >= 300
            assert bf["collection"]["btcusdt_spot_inserted"] >= 300
            assert bf["collection"]["funding_inserted"] >= 10
            # Market data is now fresh, so "Market data missing" MUST be cleared!
            assert not any(
                "Market data missing" in r for r in bf["safety_decision"]["reasons"]
            )

            # 2. Train & Validate Model Now on the backfilled PostgreSQL candles
            r_tr = client.post(
                "/api/models/train-now",
                json={"symbol": "BTCUSDT", "market_type": MARKET_TYPE_FUTURES, "timeframe": "1h"},
                headers=headers,
            )
            assert r_tr.status_code == 200
            tr = r_tr.json()
            assert tr["status"] in ("active", "rejected")
            assert "honest_assessment" in tr["baseline_comparison"]

            # 3. Dashboard overview shows candle_counts and last_hourly_scan_at
            ov = client.get("/api/dashboard/overview", headers=headers).json()
            assert ov["last_hourly_scan_at"] is not None
            assert len(ov["candle_counts"]) >= 2
            assert any(
                c["symbol"] == "BTCUSDT" and c["market_type"] == MARKET_TYPE_FUTURES and c["count"] >= 300
                for c in ov["candle_counts"]
            )
            assert any(
                c["symbol"] == "BTCUSDT" and c["market_type"] == MARKET_TYPE_SPOT and c["count"] >= 300
                for c in ov["candle_counts"]
            )
    finally:
        get_settings.cache_clear()
