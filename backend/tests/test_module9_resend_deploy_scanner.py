"""Tests for Resend HTTPS email alerts, Render URL normalization, signal-only & approved-model gate,
and the Multi-Coin USDT-M Futures Scanner + Portfolio Risk + Whole-Portfolio Walk-Forward Backtest."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from typing import Any

from fastapi.testclient import TestClient
import httpx
import numpy as np
import pandas as pd
import pytest
from sqlalchemy.orm import Session

from app.collector.binance_public import fetch_binance_klines
from app.collector.quality import filter_closed_utc_candles
from app.config import get_settings, normalize_database_url
from app.db.models import BotState, ModelVersion
from app.db.session import get_db
from app.main import create_app
from app.observability.alerts import RESEND_EMAILS_URL, dispatch_alert
from app.safety import (
    EXECUTION_MODE_AUTO_DEMO,
    EXECUTION_MODE_SIGNAL_ONLY,
    MARKET_TYPE_FUTURES,
    SafetyViolationError,
    assert_execution_mode_allowed,
)
from app.scanner.portfolio_backtest import (
    PortfolioBacktestConfig,
    run_portfolio_walk_forward_backtest,
)
from app.scanner.portfolio_risk import OpenPositionSpec, PortfolioRiskEngine
from app.scanner.ranker import build_pooled_regression_dataset, train_pooled_return_model
from app.scanner.service import SCANNER_BOT_SYMBOL, run_scanner_evaluation
from app.scanner.universe import (
    fetch_top_usdtm_perpetuals,
    filter_universe_records,
    select_point_in_time_universe,
)


def test_render_database_url_normalization() -> None:
    assert (
        normalize_database_url("postgres://u:p@host.render.com:5432/db")
        == "postgresql+psycopg://u:p@host.render.com:5432/db"
    )
    assert (
        normalize_database_url("postgresql://u:p@host.render.com:5432/db")
        == "postgresql+psycopg://u:p@host.render.com:5432/db"
    )
    assert (
        normalize_database_url("postgresql+psycopg://u:p@localhost:5432/db")
        == "postgresql+psycopg://u:p@localhost:5432/db"
    )


def test_resend_https_email_alert_and_secret_redaction_and_test_endpoint(
    migrated_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_resend_key = "re_test_super_secret_key_99999"
    monkeypatch.setenv("RESEND_API_KEY", fake_resend_key)
    monkeypatch.setenv("ALERT_EMAIL_TO", "chamodtharusha13@gmail.com")
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "test-pass-alert-123")
    monkeypatch.setenv("JWT_SECRET_KEY", "test-jwt-secret-key-0123456789abcdef0123")
    monkeypatch.setenv("DISABLE_SCHEDULER", "1")
    monkeypatch.setenv("DISABLE_STARTUP_DB_SEED", "1")
    get_settings.cache_clear()

    captured: list[dict[str, Any]] = []

    def _mock_resend(request: httpx.Request) -> httpx.Response:
        captured.append(
            {
                "url": str(request.url),
                "auth": request.headers.get("authorization"),
                "body": json.loads(request.content.decode("utf-8")),
            }
        )
        return httpx.Response(200, json={"id": "email_123"})

    try:
        with Session(migrated_db) as session:
            with httpx.Client(transport=httpx.MockTransport(_mock_resend)) as mock_http:
                alert = dispatch_alert(
                    session=session,
                    severity="CRITICAL",
                    category="kill_switch",
                    message=f"Daily loss limit hit (key leak test {fake_resend_key})",
                    http_client=mock_http,
                )
            assert alert.delivered is True
            assert fake_resend_key not in alert.message
            assert len(captured) == 1
            assert captured[0]["url"] == RESEND_EMAILS_URL
            assert captured[0]["auth"] == f"Bearer {fake_resend_key}"
            assert captured[0]["body"]["to"] == ["chamodtharusha13@gmail.com"]
            assert fake_resend_key not in captured[0]["body"]["text"]

        # Test POST /api/alerts/test endpoint with unconfigured key -> safely stores alert without crashing
        monkeypatch.setenv("RESEND_API_KEY", "")
        get_settings.cache_clear()
        app = create_app()

        def _override_db():
            with Session(migrated_db) as s:
                yield s

        app.dependency_overrides[get_db] = _override_db
        with TestClient(app) as client:
            tok = client.post(
                "/api/auth/login", json={"username": "admin", "password": "test-pass-alert-123"}
            ).json()["access_token"]
            headers = {"Authorization": f"Bearer {tok}"}

            r_test = client.post("/api/alerts/test", headers=headers)
            assert r_test.status_code == 200
            body = r_test.json()
            assert body["recipient"] == "chamodtharusha13@gmail.com"
            assert body["email_configured"] is False
            assert body["id"] > 0
    finally:
        get_settings.cache_clear()


def test_signal_only_default_and_blocks_auto_demo_with_unapproved_model(
    migrated_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "test-pass-gate-123")
    monkeypatch.setenv("JWT_SECRET_KEY", "test-jwt-secret-key-abcdef01234567890123")
    monkeypatch.setenv("DISABLE_SCHEDULER", "1")
    monkeypatch.setenv("DISABLE_STARTUP_DB_SEED", "1")
    get_settings.cache_clear()

    # Pure unit check on safety lock
    assert_execution_mode_allowed(EXECUTION_MODE_SIGNAL_ONLY, None, False)
    with pytest.raises(SafetyViolationError):
        assert_execution_mode_allowed(EXECUTION_MODE_AUTO_DEMO, None, False)
    with pytest.raises(SafetyViolationError):
        assert_execution_mode_allowed(EXECUTION_MODE_AUTO_DEMO, "active", False)
    assert_execution_mode_allowed(EXECUTION_MODE_AUTO_DEMO, "active", True)

    app = create_app()

    def _override_db():
        with Session(migrated_db) as s:
            yield s

    app.dependency_overrides[get_db] = _override_db

    try:
        with TestClient(app) as client:
            tok = client.post(
                "/api/auth/login", json={"username": "admin", "password": "test-pass-gate-123"}
            ).json()["access_token"]
            headers = {"Authorization": f"Bearer {tok}"}

            # Default bots start STOPPED and in signal_only mode
            ov = client.get("/api/dashboard/overview", headers=headers).json()
            scanner_bot = next(b for b in ov["bots"] if b["symbol"] == SCANNER_BOT_SYMBOL)
            assert scanner_bot["running"] is False
            assert scanner_bot["execution_mode"] == "signal_only"

            # Switching to auto_demo without an approved model returns 409 Conflict
            r_deny = client.post(
                f"/api/bots/{SCANNER_BOT_SYMBOL}/usdtm_futures/execution-mode",
                json={"execution_mode": "auto_demo"},
                headers=headers,
            )
            assert r_deny.status_code == 409

            # Attach an active but UNAPPROVED model -> STILL blocked with 409!
            now = datetime.now(timezone.utc)
            with Session(migrated_db) as session:
                mv = ModelVersion(
                    symbol=SCANNER_BOT_SYMBOL,
                    market_type=MARKET_TYPE_FUTURES,
                    timeframe="1h",
                    version_tag="scanner_unapproved_v1",
                    artifact_path="/tmp/none.txt",
                    train_start=now - timedelta(days=200),
                    train_end=now - timedelta(days=100),
                    val_start=now - timedelta(days=95),
                    val_end=now,
                    metrics_json={
                        "data_source": "binance_real_public_history",
                        "total_return_pct": 0.16,
                        "profit_factor": 1.45,
                        "sharpe": 1.2,
                        "deflated_sharpe": 0.85,
                        "max_drawdown_pct": 0.06,
                        "expectancy_pct": 0.0020,
                        "stress_1_5x_return_pct": 0.08,
                        "stress_1_5x_profit_factor": 1.20,
                        "oos_trades": 110,
                        "coins_trained": 8,
                        "beats_buy_and_hold": True,
                        "beats_ma_crossover": True,
                        "execution_lag_verified": True,
                        "non_overlapping_verified": True,
                    },
                    baseline_comparison_json={},
                    status="active",
                    approved_for_auto=False,
                )
                session.add(mv)
                session.flush()
                bot = session.get(BotState, (SCANNER_BOT_SYMBOL, MARKET_TYPE_FUTURES))
                assert bot is not None
                bot.active_model_id = mv.id
                session.commit()
                mv_id = mv.id

            assert (
                client.post(
                    f"/api/bots/{SCANNER_BOT_SYMBOL}/usdtm_futures/execution-mode",
                    json={"execution_mode": "auto_demo"},
                    headers=headers,
                ).status_code
                == 409
            )

            # Mark model approved -> now auto_demo is allowed!
            with Session(migrated_db) as session:
                mv_db = session.get(ModelVersion, mv_id)
                assert mv_db is not None
                mv_db.approved_for_auto = True
                session.commit()

            r_ok = client.post(
                f"/api/bots/{SCANNER_BOT_SYMBOL}/usdtm_futures/execution-mode",
                json={"execution_mode": "auto_demo"},
                headers=headers,
            )
            assert r_ok.status_code == 200
            assert r_ok.json()["execution_mode"] == "auto_demo"
    finally:
        get_settings.cache_clear()


def test_universe_filter_excludes_new_listings_and_wide_spreads() -> None:
    now = datetime(2026, 12, 30, 0, 0, tzinfo=timezone.utc)
    old_ms = int((now - timedelta(days=365)).timestamp() * 1000)
    new_ms = int((now - timedelta(days=15)).timestamp() * 1000)

    ex_syms = [
        {"symbol": "BTCUSDT", "status": "TRADING", "contractType": "PERPETUAL", "quoteAsset": "USDT", "onboardDate": old_ms},
        {"symbol": "ETHUSDT", "status": "TRADING", "contractType": "PERPETUAL", "quoteAsset": "USDT", "onboardDate": old_ms},
        {"symbol": "NEWCOINUSDT", "status": "TRADING", "contractType": "PERPETUAL", "quoteAsset": "USDT", "onboardDate": new_ms},
        {"symbol": "WIDEUSDT", "status": "TRADING", "contractType": "PERPETUAL", "quoteAsset": "USDT", "onboardDate": old_ms},
        {"symbol": "BTCUSD_PERP", "status": "TRADING", "contractType": "PERPETUAL", "quoteAsset": "USD", "onboardDate": old_ms},
    ]
    tickers = [
        {"symbol": "BTCUSDT", "quoteVolume": "5000000000", "lastPrice": "50000"},
        {"symbol": "ETHUSDT", "quoteVolume": "3000000000", "lastPrice": "3000"},
        {"symbol": "NEWCOINUSDT", "quoteVolume": "9000000000", "lastPrice": "10"},
        {"symbol": "WIDEUSDT", "quoteVolume": "4000000000", "lastPrice": "100"},
    ]
    books = [
        {"symbol": "BTCUSDT", "bidPrice": "49999", "askPrice": "50001"},  # 0.4 bps
        {"symbol": "ETHUSDT", "bidPrice": "2999.5", "askPrice": "3000.5"},  # 3.3 bps
        {"symbol": "NEWCOINUSDT", "bidPrice": "9.999", "askPrice": "10.001"},  # 2 bps (but new listing!)
        {"symbol": "WIDEUSDT", "bidPrice": "99.5", "askPrice": "100.5"},  # 100 bps (wide spread!)
    ]
    res = filter_universe_records(
        ex_syms, tickers, books, top_n=30, min_listing_age_days=90, max_spread_bps=10.0, now_utc=now
    )
    assert [c.symbol for c in res] == ["BTCUSDT", "ETHUSDT"]


def test_portfolio_risk_engine_caps_5_trades_1_per_coin_3pct_total_and_correlation() -> None:
    engine = PortfolioRiskEngine(leverage=2, max_open_trades=5, max_directional_corr=0.75)

    # 1. Total open risk cap (3 open at 1% = 3% -> 4th rejected)
    three_at_1pct = [
        OpenPositionSpec(f"COIN{i}USDT", "long", 0.01, 100.0, 95.0, 110.0, 20.0) for i in range(3)
    ]
    dec_risk_cap = engine.evaluate_candidate(
        "NEWUSDT", "long", 100.0, 95.0, 110.0, equity=10_000.0, day_start_equity=10_000.0, open_positions=three_at_1pct
    )
    assert dec_risk_cap.approved is False
    assert "total_open_risk_cap_reached" in dec_risk_cap.reason

    # 2. Remaining risk budget capping (4 open at 0.6% = 2.4%, mixed sides -> 5th capped to 0.6% risk!)
    four_at_06 = [
        OpenPositionSpec(
            f"COIN{i}USDT", "long" if i % 2 == 0 else "short", 0.006, 100.0, 95.0, 110.0, 12.0
        )
        for i in range(4)
    ]
    dec_5th = engine.evaluate_candidate(
        "FIFTHUSDT", "long", 100.0, 95.0, 110.0, equity=10_000.0, day_start_equity=10_000.0, open_positions=four_at_06
    )
    assert dec_5th.approved is True
    assert dec_5th.risk_pct == pytest.approx(0.006, abs=1e-6)
    assert dec_5th.risk_amount == pytest.approx(60.0, abs=1e-4)

    # 3. Max 5 open trades (5 open at 0.5% = 2.5% -> 6th rejected despite risk room)
    five_at_05 = [
        OpenPositionSpec(
            f"COIN{i}USDT", "long" if i % 2 == 0 else "short", 0.005, 100.0, 95.0, 110.0, 10.0
        )
        for i in range(5)
    ]
    dec_6th = engine.evaluate_candidate(
        "SIXTHUSDT", "long", 100.0, 95.0, 110.0, equity=10_000.0, day_start_equity=10_000.0, open_positions=five_at_05
    )
    assert dec_6th.approved is False
    assert "max_open_trades_reached" in dec_6th.reason

    # 4. Strictly 1 open trade per coin
    dec_dup = engine.evaluate_candidate(
        "COIN0USDT", "long", 100.0, 95.0, 110.0, equity=10_000.0, day_start_equity=10_000.0, open_positions=four_at_06[:1]
    )
    assert dec_dup.approved is False
    assert "coin_already_open" in dec_dup.reason

    # 5. Correlation gate blocks highly correlated same-direction position, allows uncorrelated
    rng = np.random.default_rng(7)
    base = pd.Series(rng.normal(0, 0.01, 100))
    highly_corr = base * 0.95 + pd.Series(rng.normal(0, 0.001, 100))
    uncorr = pd.Series(rng.normal(0, 0.01, 100))
    returns_map = {"BTCUSDT": base, "ETHUSDT": highly_corr, "XRPUSDT": uncorr}
    open_btc = [OpenPositionSpec("BTCUSDT", "long", 0.01, 50_000.0, 49_000.0, 52_000.0, 0.1)]

    dec_corr_block = engine.evaluate_candidate(
        "ETHUSDT", "long", 3000.0, 2900.0, 3200.0, equity=10_000.0, day_start_equity=10_000.0, open_positions=open_btc, returns_by_symbol=returns_map
    )
    assert dec_corr_block.approved is False
    assert "correlation" in dec_corr_block.reason

    dec_uncorr_ok = engine.evaluate_candidate(
        "XRPUSDT", "long", 1.0, 0.95, 1.1, equity=10_000.0, day_start_equity=10_000.0, open_positions=open_btc, returns_by_symbol=returns_map
    )
    assert dec_uncorr_ok.approved is True


def _synthetic_multi_coin(n_bars: int = 380, n_coins: int = 8) -> dict[str, pd.DataFrame]:
    rng = np.random.default_rng(2026)
    t0 = datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc)
    market_factor = rng.normal(0.0, 0.004, size=n_bars)
    out: dict[str, pd.DataFrame] = {}
    for c_idx in range(n_coins):
        sym = f"COIN{c_idx}USDT"
        # Half coins independent, half mildly correlated
        beta = 0.2 if c_idx % 2 == 0 else 0.7
        eps = rng.normal(0.0001, 0.008, size=n_bars)
        rets = np.zeros(n_bars)
        for i in range(1, n_bars):
            rets[i] = 0.1 * rets[i - 1] + beta * market_factor[i] + eps[i]
        close = (100.0 * (c_idx + 1)) * np.exp(np.cumsum(rets))
        open_ = np.roll(close, 1)
        open_[0] = 100.0 * (c_idx + 1)
        sp = np.abs(rng.normal(0.003, 0.001, size=n_bars))
        out[sym] = pd.DataFrame(
            {
                "open_time": [t0 + timedelta(hours=i) for i in range(n_bars)],
                "close_time": [t0 + timedelta(hours=i + 1) for i in range(n_bars)],
                "open": open_,
                "high": np.maximum(open_, close) * (1.0 + sp),
                "low": np.minimum(open_, close) * (1.0 - sp),
                "close": close,
                "volume": rng.uniform(500.0, 5000.0, size=n_bars),
            }
        )
    return out


def test_portfolio_walk_forward_backtest_and_signal_only_persistence(migrated_db) -> None:
    candles_map = _synthetic_multi_coin(n_bars=380, n_coins=8)

    # Verify point-in-time universe excludes symbols without enough prior history
    t_early = pd.Timestamp(candles_map["COIN0USDT"]["open_time"].iloc[50]).tz_convert("UTC")
    assert select_point_in_time_universe(candles_map, t_early, min_history_bars=80) == []

    # Run whole-portfolio purged walk-forward backtest vs baselines
    cfg = PortfolioBacktestConfig(
        leverage=2,
        min_edge_pct=0.0015,
        horizon=8,
        max_hold_bars=8,
        max_open_trades=5,
        max_risk_per_trade_pct=0.01,
        max_total_open_risk_pct=0.03,
        max_daily_loss_pct=0.03,
        min_history_bars=80,
    )
    report = run_portfolio_walk_forward_backtest(
        candles_map, config=cfg, initial_train_bars=200, test_fold_bars=50, purge_bars=9
    )
    assert report.folds >= 3
    assert report.scanner.max_concurrent_trades <= 5
    assert report.scanner.max_concurrent_open_risk_pct <= 0.03 + 1e-6

    # Verify high min_edge produces valid "no trade" result
    strict_cfg = PortfolioBacktestConfig(leverage=2, min_edge_pct=0.50, horizon=8, max_hold_bars=8)
    no_trade_rep = run_portfolio_walk_forward_backtest(
        candles_map, config=strict_cfg, initial_train_bars=200, test_fold_bars=50, purge_bars=9
    )
    assert no_trade_rep.scanner.total_trades == 0
    assert "NO TRADES TAKEN" in no_trade_rep.honest_assessment

    # Verify scanner runtime persists signals in signal_only mode (never opens trades)
    train_df = build_pooled_regression_dataset(candles_map, horizon=8)
    model = train_pooled_return_model(train_df)
    with Session(migrated_db) as session:
        rows = run_scanner_evaluation(
            session=session,
            model=model,
            candles_by_symbol=candles_map,
            equity=10_000.0,
            day_start_equity=10_000.0,
            min_edge_pct=0.0001,
        )
        assert len(rows) == 8
        assert all(r.action_taken != "ready_for_auto_demo" for r in rows)


@pytest.mark.live_binance
def test_real_live_binance_demo_multi_coin_universe_and_portfolio_backtest() -> None:
    """Real live demo-fapi.binance.com check: Top 30 universe filter + multi-coin OOS portfolio backtest."""
    universe = fetch_top_usdtm_perpetuals(top_n=30, min_listing_age_days=90, max_spread_bps=10.0)
    assert len(universe) >= 10
    assert all(c.spread_bps <= 10.0 for c in universe)

    # Fetch real closed 1h history (600 bars each) for top 10 liquid coins to keep test runtime fast & honest
    sample_coins = universe[:10]
    candles_by_sym: dict[str, pd.DataFrame] = {}
    spreads: dict[str, float] = {}
    fundings: dict[str, float] = {}

    with httpx.Client(timeout=15.0) as http:
        for coin in sample_coins:
            raw = fetch_binance_klines(coin.symbol, MARKET_TYPE_FUTURES, "1h", limit=600, client=http)
            closed, _, _ = filter_closed_utc_candles(raw)
            if len(closed) < 400:
                continue
            candles_by_sym[coin.symbol] = pd.DataFrame(
                [
                    {
                        "open_time": c.open_time,
                        "close_time": c.close_time,
                        "open": c.open,
                        "high": c.high,
                        "low": c.low,
                        "close": c.close,
                        "volume": c.volume,
                    }
                    for c in closed
                ]
            )
            spreads[coin.symbol] = coin.spread_bps
            fundings[coin.symbol] = coin.funding_rate_8h

    assert len(candles_by_sym) >= 6

    cfg = PortfolioBacktestConfig(
        leverage=2,
        min_edge_pct=0.0020,
        horizon=12,
        max_hold_bars=12,
        max_open_trades=5,
        max_risk_per_trade_pct=0.01,
        max_total_open_risk_pct=0.03,
        max_daily_loss_pct=0.03,
        min_history_bars=80,
    )
    report = run_portfolio_walk_forward_backtest(
        candles_by_sym,
        config=cfg,
        spreads_bps=spreads,
        funding_rates_8h=fundings,
        initial_train_bars=260,
        test_fold_bars=72,
        purge_bars=13,
    )
    assert report.folds >= 3
    assert report.scanner.max_concurrent_trades <= 5
    assert report.scanner.max_concurrent_open_risk_pct <= 0.03 + 1e-6
    print(
        f"\n[HONEST REAL MULTI-COIN DEMO-FAPI PORTFOLIO BACKTEST (universe={len(universe)} eligible, tested top {len(candles_by_sym)})]",
        report.to_dict(),
    )
