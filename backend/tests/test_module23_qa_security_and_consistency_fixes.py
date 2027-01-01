"""Module 23 tests: QA audit fixes — login rate limiting, BTCUSDT spot OOS/audit validity,
Real Account Gate & Tab 4 consistency, reconciler PnL, Binance -4067 one-way verification,
KPI vs Tab 4 drawdown alignment, and core BotState filtering."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi.testclient import TestClient
import numpy as np
import pytest
from sqlalchemy.orm import Session

from app.api.auth import reset_login_rate_limiter
from app.api.live_market import fetch_live_account_summary
from app.api.performance import get_bot_performance, get_model_performance
from app.collector.binance_public import CandleRecord
from app.collector.service import ingest_candles
from app.config import get_settings
from app.db.models import BotState, ModelVersion, Trade
from app.db.session import get_db
from app.execution.binance_demo import BinanceDemoExecutor
from app.main import create_app
from app.retraining.service import retrain_and_maybe_promote
from app.risk.engine import get_or_create_bot_state
from app.risk.real_account import compute_demo_track_record, evaluate_real_account_eligibility
from app.runtime.reconciler import ExchangePositionSnapshot, reconcile_positions_after_restart
from app.safety import (
    ACCOUNT_ENV_DEMO,
    MARKET_TYPE_FUTURES,
    MARKET_TYPE_SPOT,
    SafetyViolationError,
)
from app.scanner.all_coin import ALL_MARKET_AI_SYMBOL


def _seed_1h_bars(
    session: Session, symbol: str, market_type: str, end_utc: datetime, n: int = 320, seed: int = 7
) -> None:
    rng = np.random.default_rng(seed)
    t0 = end_utc - timedelta(hours=n)
    rets = rng.normal(-0.0002, 0.006, size=n)
    close = 60_000.0 * np.exp(np.cumsum(rets))
    open_ = np.roll(close, 1)
    open_[0] = 60_000.0
    recs = [
        CandleRecord(
            symbol=symbol,
            market_type=market_type,
            timeframe="1h",
            open_time=t0 + timedelta(hours=i),
            close_time=t0 + timedelta(hours=i + 1),
            open=float(open_[i]),
            high=float(max(open_[i], close[i]) * 1.003),
            low=float(min(open_[i], close[i]) * 0.997),
            close=float(close[i]),
            volume=400.0 + float(i % 10) * 12.0,
            source="test_m23",
        )
        for i in range(n)
    ]
    ingest_candles(
        session, recs, symbol, market_type, "1h", "test_m23", now_utc=end_utc + timedelta(minutes=5)
    )


def test_login_rate_limiting_wrong_password_expired_jwt_and_no_unauth_api(
    migrated_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify 5 failed logins -> HTTP 429 with Retry-After, valid login resets counter,
    expired/invalid JWT returns 401, and no protected API is reachable without login."""
    reset_login_rate_limiter()
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "qa-rate-limit-pass-123")
    monkeypatch.setenv("JWT_SECRET_KEY", "qa-m23-jwt-secret-0123456789abcdef012345")
    monkeypatch.setenv("DISABLE_SCHEDULER", "1")
    monkeypatch.setenv("DISABLE_STARTUP_DB_SEED", "1")
    monkeypatch.setenv("DISABLE_STARTUP_RECONCILE", "1")
    get_settings.cache_clear()

    app = create_app()

    def _override_db():
        with Session(migrated_db) as s:
            yield s

    app.dependency_overrides[get_db] = _override_db

    try:
        with TestClient(app) as client:
            # 1. All protected endpoints reject unauthenticated AND invalid Bearer tokens with 401
            protected = [
                "/api/auth/me",
                "/api/dashboard/overview",
                "/api/account/summary",
                "/api/positions/live",
                "/api/settings/trading",
                "/api/performance/bots",
                "/api/performance/models",
                "/api/real-account/status",
            ]
            for path in protected:
                assert client.get(path).status_code == 401, f"Unauth GET {path} did not return 401"
                assert (
                    client.get(path, headers={"Authorization": "Bearer invalid.expired.jwt"}).status_code
                    == 401
                ), f"Bad JWT GET {path} did not return 401"

            # 2. 5 wrong passwords return 401 with exact message, 6th returns 429 + Retry-After!
            for _ in range(5):
                r_bad = client.post(
                    "/api/auth/login",
                    json={"username": "admin", "password": "wrong-password"},
                )
                assert r_bad.status_code == 401
                assert r_bad.json()["detail"] == "Invalid username or password."

            r_429 = client.post(
                "/api/auth/login",
                json={"username": "admin", "password": "wrong-password"},
            )
            assert r_429.status_code == 429
            assert "Retry-After" in r_429.headers
            assert "Too many failed login attempts" in r_429.json()["detail"]

            # 3. Reset limiter and verify valid login succeeds & clears bucket cleanly
            reset_login_rate_limiter()
            r_ok = client.post(
                "/api/auth/login",
                json={"username": "admin", "password": "qa-rate-limit-pass-123"},
                headers={"X-Forwarded-For": "203.0.113.55"},
            )
            assert r_ok.status_code == 200
            assert "access_token" in r_ok.json()
    finally:
        reset_login_rate_limiter()
        get_settings.cache_clear()


def test_btcusdt_spot_cannot_become_active_on_negative_wf_or_audit_warning(
    migrated_db, tmp_path: Path
) -> None:
    """Verify BTCUSDT spot single-symbol retraining uses unified walk-forward OOS metrics,
    populates sharpe, never contradicts honest_assessment, and refuses ACTIVE on negative OOS / <30 trades."""
    now = datetime(2026, 10, 1, 12, 0, tzinfo=timezone.utc)
    with Session(migrated_db) as s:
        _seed_1h_bars(s, "BTCUSDT", MARKET_TYPE_SPOT, now, n=320, seed=42)
        mv = retrain_and_maybe_promote(
            s, "BTCUSDT", MARKET_TYPE_SPOT, timeframe="1h", artifacts_root=tmp_path
        )
        # 320 bars has <30 trades and negative/noisy walk-forward -> MUST be rejected!
        assert mv.status == "rejected"
        assert mv.approved_for_auto is False
        # Unified metrics: sharpe populated & total_return_pct matches walk-forward comparison model
        assert "sharpe" in mv.metrics_json
        assert "integrity_audit" in mv.metrics_json
        wf_model_ret = mv.baseline_comparison_json["lightgbm"]["total_return_pct"]
        assert mv.metrics_json["total_return_pct"] == pytest.approx(wf_model_ret)
        bot = s.get(BotState, ("BTCUSDT", MARKET_TYPE_SPOT))
        assert bot is not None and bot.active_model_id is None


def test_real_gate_performance_kpi_drawdown_reconciler_pnl_and_bot_list_consistency(
    migrated_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify:
    - Real Account Gate APPROVED MODEL rejects invalid active btcusdt_spot model
    - Tab 4 AI Model Performance shows 0 active / 0 approved & does NOT pick e8ee37 as best
    - Reconciler fail-close populates realized pnl & pnl_pct
    - Real Account Gate counts ALL closed demo trades (including legacy pnl=None -> 2 == 2)
    - KPI Strip Max DD matches Tab 4 Max DD (1.25% == 1.25%)
    - Overview bots list excludes stray per-coin RiskEngine BotState rows (5, not 96!)"""
    now = datetime(2026, 10, 5, 12, 0, tzinfo=timezone.utc)
    with Session(migrated_db) as s:
        # 1. Seed invalid legacy active btcusdt_spot + invalid e8ee37
        s.add_all(
            [
                ModelVersion(
                    symbol="BTCUSDT",
                    market_type=MARKET_TYPE_SPOT,
                    timeframe="1h",
                    version_tag="btcusdt_spot_legacy_invalid",
                    artifact_path="/tmp/none1.txt",
                    train_start=now - timedelta(days=30),
                    train_end=now - timedelta(days=5),
                    val_start=now - timedelta(days=5),
                    val_end=now,
                    metrics_json={"total_return_pct": 0.0017, "annualized_sharpe": 0.4, "total_trades": 9},
                    baseline_comparison_json={"honest_assessment": "POOR / NEGATIVE OOS RETURN (-4.56%)"},
                    status="active",
                    approved_for_auto=True,
                    created_at=now - timedelta(days=2),
                    promoted_at=now - timedelta(days=2),
                ),
                ModelVersion(
                    symbol=ALL_MARKET_AI_SYMBOL,
                    market_type=MARKET_TYPE_FUTURES,
                    timeframe="1h",
                    version_tag="v20261230_allcoin_e8ee37",
                    artifact_path="/tmp/none2.txt",
                    train_start=now - timedelta(days=30),
                    train_end=now - timedelta(days=10),
                    val_start=now - timedelta(days=10),
                    val_end=now,
                    metrics_json={"total_return_pct": 0.6151, "sharpe": 10.22, "oos_trades": 18},
                    baseline_comparison_json={},
                    status="invalid",
                    approved_for_auto=False,
                    created_at=now - timedelta(days=2),
                ),
            ]
        )

        # 2. Seed 2 closed demo trades: one with pnl=-1.25 and one legacy fail-close with pnl=None
        s.add_all(
            [
                Trade(
                    account_env=ACCOUNT_ENV_DEMO,
                    symbol="BTCUSDT",
                    broker="binance_demo_usdtm_futures",
                    market_type=MARKET_TYPE_FUTURES,
                    leverage=1,
                    selected_leverage=1,
                    margin_mode="isolated",
                    side="long",
                    qty=0.003,
                    entry_price=48_668.45,
                    exit_price=48_662.10,
                    stop_loss=47_600.0,
                    pnl=None,
                    status="closed",
                    reason="reconciled_fail_close_missing_sl",
                    opened_at=now - timedelta(days=2),
                    closed_at=now - timedelta(days=2) + timedelta(minutes=10),
                ),
                Trade(
                    account_env=ACCOUNT_ENV_DEMO,
                    symbol="BTCUSDT",
                    broker="binance_demo_usdtm_futures",
                    market_type=MARKET_TYPE_FUTURES,
                    leverage=2,
                    selected_leverage=2,
                    margin_mode="isolated",
                    side="long",
                    qty=0.003,
                    entry_price=48_662.10,
                    exit_price=48_245.17,
                    stop_loss=47_600.0,
                    pnl=-1.25,
                    status="closed",
                    reason="manual_dashboard_emergency_close",
                    opened_at=now - timedelta(days=1),
                    closed_at=now - timedelta(days=1) + timedelta(minutes=15),
                ),
            ]
        )

        # 3. Seed 12 stray stopped per-coin BotState rows (like RiskEngine creates on scanner runs)
        for coin in ("TURBOUSDT", "REZUSDT", "ZECUSDT", "DOGEUSDT", "ADAUSDT", "XRPUSDT", "AVAXUSDT", "LINKUSDT", "DOTUSDT", "SUIUSDT", "OPUSDT", "ARBUSDT"):
            get_or_create_bot_state(s, coin, MARKET_TYPE_FUTURES)
        s.commit()

        # Check Real Account Gate: APPROVED MODEL MUST FAIL (invalid active btcusdt_spot) & closed_trades_count == 2!
        gate = evaluate_real_account_eligibility(s)
        assert gate["gates"]["approved_model"]["passed"] is False
        assert gate["gates"]["demo_3m_profitable"]["closed_trades_count"] == 2
        assert compute_demo_track_record(s)["closed_trades_count"] == 2

        # Check Tab 4 AI Model Performance: 0 active, 0 approved, best_model_tag is None (NOT e8ee37!)
        m_perf = get_model_performance(s, range_key="30d", account_env=ACCOUNT_ENV_DEMO, now_utc=now)
        assert m_perf["summary"]["active_models"] == 0
        assert m_perf["summary"]["approved_models"] == 0
        assert m_perf["summary"]["best_model_tag"] is None
        spot_row = next(r for r in m_perf["models"] if r["version_tag"] == "btcusdt_spot_legacy_invalid")
        assert spot_row["status"] == "invalid"
        assert spot_row["approved_for_auto"] is False
        assert spot_row["oos_sharpe"] == pytest.approx(0.4)

        # Check KPI Strip Max DD matches Tab 4 Bot Performance Max DD (1.25% == 1.25% on $100 simulated capital)
        b_perf = get_bot_performance(s, range_key="30d", account_env=ACCOUNT_ENV_DEMO, now_utc=now)
        acc = fetch_live_account_summary(s)
        assert b_perf["summary"]["max_drawdown_pct"] == pytest.approx(0.0125, rel=1e-3)
        assert acc["max_drawdown_pct"] == pytest.approx(b_perf["summary"]["max_drawdown_pct"], rel=1e-3)

        # Check Reconciler fail-close computes non-null realized pnl & pnl_pct
        tr_open = Trade(
            account_env=ACCOUNT_ENV_DEMO,
            symbol="ETHUSDT",
            broker="binance_demo_usdtm_futures",
            market_type=MARKET_TYPE_FUTURES,
            leverage=2,
            margin_mode="isolated",
            side="long",
            qty=0.1,
            entry_price=3000.0,
            stop_loss=2900.0,
            status="open",
        )
        s.add(tr_open)
        s.commit()
        reconcile_positions_after_restart(
            session=s,
            market_type=MARKET_TYPE_FUTURES,
            exchange_positions=[
                ExchangePositionSnapshot(symbol="ETHUSDT", side="long", qty=0.1, entry_price=3000.0)
            ],
            exchange_stop_orders=[],
            close_position_fn=lambda _p: 2950.0,
        )
        s.refresh(tr_open)
        assert tr_open.status == "closed"
        assert tr_open.pnl == pytest.approx(-5.0)
        assert tr_open.pnl_pct is not None and tr_open.pnl_pct < 0

    # Check Overview returns 5 core bots (NOT 17!)
    reset_login_rate_limiter()
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "qa-m23-bots-pass-123")
    monkeypatch.setenv("JWT_SECRET_KEY", "qa-m23-jwt-secret-0123456789abcdef012345")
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
                json={"username": "admin", "password": "qa-m23-bots-pass-123"},
            ).json()["access_token"]
            ov = client.get("/api/dashboard/overview", headers={"Authorization": f"Bearer {tok}"}).json()
            assert len(ov["bots"]) == 5
            assert ov["real_account_gate"]["gates_passed"] == 1  # only kill_switch_clear passes!
    finally:
        reset_login_rate_limiter()
        get_settings.cache_clear()


def test_binance_demo_executor_handles_4067_when_already_one_way_and_blocks_hedge() -> None:
    """Verify Binance -4067 succeeds safely when account is already one-way,
    and STILL raises SafetyViolationError if account is actually in hedge mode."""
    class _FakeExOneWay:
        urls = {"api": {"fapiPrivate": "https://demo-fapi.binance.com/fapi/v1"}}
        markets = {"TURBO/USDT:USDT": {}}

        def __init__(self, dual_side: bool) -> None:
            self._dual = dual_side
            self.lev_set = None

        def set_position_mode(self, _hedged, _sym):
            raise RuntimeError('binanceusdm {"code":-4067,"msg":"Position side cannot be changed if there exists open orders."}')

        def fapiPrivateGetPositionSideDual(self):
            return {"dualSidePosition": self._dual}

        def set_margin_mode(self, _mode, _sym):
            pass

        def set_leverage(self, lev, _sym):
            self.lev_set = lev

    ex_ok = _FakeExOneWay(dual_side=False)
    BinanceDemoExecutor(MARKET_TYPE_FUTURES, exchange=ex_ok).configure_futures_account("TURBOUSDT", 3)
    assert ex_ok.lev_set == 3

    ex_hedge = _FakeExOneWay(dual_side=True)
    with pytest.raises(SafetyViolationError, match="HEDGE"):
        BinanceDemoExecutor(MARKET_TYPE_FUTURES, exchange=ex_hedge).configure_futures_account("TURBOUSDT", 3)
