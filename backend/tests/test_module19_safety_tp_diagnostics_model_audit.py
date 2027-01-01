"""Module 19 Tests:
1. Single-coin hack pauses ONLY that coin (global exchange hacks still pause all coins).
2. Open positions display Take-Profit and verify TP/SL order existence on the demo exchange.
3. Dashboard overview returns 'Why no trades' diagnostics (bot mode, safety reason, skip counts).
4. Total bot profit after fees with date filtering.
5. Banner / overview reports TRUE Real Account gate status (never falsely claiming permanently disabled).
6. Model integrity audit flags 61% / Sharpe 10 inflation + universal model cleans bad demo spikes,
   enforces next-bar-open lag, strict +1 purge gap, wall-clock non-overlap, and 5-slot cap.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi.testclient import TestClient
import numpy as np
import pandas as pd
import pytest
from sqlalchemy.orm import Session

from app.analysis.news import (
    NewsFeedSnapshot,
    UntrustedNewsItem,
    classify_untrusted_headline,
    extract_affected_coins_and_scope,
)
from app.analysis.safety_filter import DECISION_PAUSE, DECISION_TRADE, evaluate_market_safety
from app.api.live_market import fetch_live_positions
from app.collector.schemas import CandleRecord
from app.collector.service import ingest_candles
from app.config import get_settings
from app.db.models import MarketSafetyDecision, ModelVersion, ScannerSignal, Trade
from app.db.session import get_db
from app.main import create_app
from app.risk.engine import get_or_create_bot_state
from app.safety import ACCOUNT_ENV_DEMO, MARKET_TYPE_FUTURES
from app.scanner.all_coin import (
    ALL_MARKET_AI_SYMBOL,
    ScreenedCoin,
    audit_demo_candles_quality,
    audit_model_metrics,
    run_all_market_ai_scan,
    train_universal_cross_coin_model,
)


def test_single_coin_hack_pauses_only_affected_coin_while_global_hack_pauses_all(
    migrated_db,
) -> None:
    now = datetime(2026, 7, 10, 12, 0, tzinfo=timezone.utc)
    fresh_candle = now - timedelta(minutes=10)

    # 1. Single-coin hack headline -> scope='coin', affected_symbols=('SOLUSDT',)
    sol_title = "Solana bridge protocol hacked for $25 million in exploit"
    sev, _ = classify_untrusted_headline(sol_title)
    assert sev == "SEVERE_HACK"
    scope, affected = extract_affected_coins_and_scope(sol_title, severity=sev)
    assert scope == "coin"
    assert affected == ("SOLUSDT",)

    snap_sol = NewsFeedSnapshot(
        fetched_at_utc=now - timedelta(minutes=3),
        feeds_succeeded=["coindesk", "decrypt", "federal_reserve"],
        items=[
            UntrustedNewsItem(
                source="coindesk",
                title=sol_title,
                summary="",
                published_utc=now - timedelta(minutes=15),
                severity=sev,
                scope=scope,
                affected_symbols=affected,
            )
        ],
    )

    # Portfolio / unaffected coin (BTCUSDT) stays TRADE, with paused_symbols=['SOLUSDT']
    d_btc = evaluate_market_safety(
        now_utc=now,
        latest_candle_close_utc=fresh_candle,
        news_snapshot=snap_sol,
        target_symbol="BTCUSDT",
    )
    assert d_btc.decision == DECISION_TRADE
    assert d_btc.paused_symbols == ["SOLUSDT"]

    # Affected coin (SOLUSDT) is strictly PAUSED
    d_sol = evaluate_market_safety(
        now_utc=now,
        latest_candle_close_utc=fresh_candle,
        news_snapshot=snap_sol,
        target_symbol="SOLUSDT",
    )
    assert d_sol.decision == DECISION_PAUSE
    assert d_sol.active_stop_losses_preserved is True

    # Global exchange hack STILL pauses ALL coins!
    ex_title = "Binance exchange hacked for $300 million, withdrawals halted"
    ex_sev, _ = classify_untrusted_headline(ex_title)
    ex_scope, ex_aff = extract_affected_coins_and_scope(ex_title, severity=ex_sev)
    assert ex_scope == "global"
    assert ex_aff == ()
    snap_global = NewsFeedSnapshot(
        fetched_at_utc=now - timedelta(minutes=3),
        feeds_succeeded=["coindesk", "decrypt", "federal_reserve"],
        items=[
            UntrustedNewsItem(
                source="coindesk",
                title=ex_title,
                summary="",
                published_utc=now - timedelta(minutes=15),
                severity=ex_sev,
                scope=ex_scope,
                affected_symbols=ex_aff,
            )
        ],
    )
    d_global = evaluate_market_safety(
        now_utc=now,
        latest_candle_close_utc=fresh_candle,
        news_snapshot=snap_global,
        target_symbol="BTCUSDT",
    )
    assert d_global.decision == DECISION_PAUSE

    # 2. All-coin scanner pauses ONLY SOLUSDT while BTCUSDT remains unpaused!
    with Session(migrated_db) as s:
        t0 = now - timedelta(hours=120)
        for sym, base_px in (("BTCUSDT", 65_000.0), ("SOLUSDT", 150.0)):
            rets = np.full(120, 0.001)
            close = base_px * np.exp(np.cumsum(rets))
            open_ = np.roll(close, 1)
            open_[0] = base_px
            recs = [
                CandleRecord(
                    symbol=sym,
                    market_type=MARKET_TYPE_FUTURES,
                    timeframe="1h",
                    open_time=t0 + timedelta(hours=i),
                    close_time=t0 + timedelta(hours=i + 1),
                    open=float(open_[i]),
                    high=float(max(open_[i], close[i]) * 1.002),
                    low=float(min(open_[i], close[i]) * 0.998),
                    close=float(close[i]),
                    volume=500.0,
                    source="test_coin_hack",
                )
                for i in range(120)
            ]
            ingest_candles(s, recs, sym, MARKET_TYPE_FUTURES, "1h", "test_coin_hack", now_utc=now + timedelta(minutes=5))

        old_dt = now - timedelta(days=200)
        screened = [
            ScreenedCoin("BTCUSDT", "TRADING", 2e9, 2.0, 65000.0, 65000.0, 1.0, 0.0001, old_dt, True, None, 10.0),
            ScreenedCoin("SOLUSDT", "TRADING", 5e8, 3.0, 150.0, 150.0, 2.0, 0.0001, old_dt, True, None, 9.0),
        ]
        res = run_all_market_ai_scan(
            session=s,
            collect_candles=False,
            min_edge_pct=0.0001,
            now_utc=now,
            news_fetcher=lambda: snap_sol,
            screened_override=(screened, screened),
            account_equity=10_000.0,
        )
        assert res["safety_decision"]["decision"] == DECISION_TRADE
        assert res["safety_decision"]["paused_symbols"] == ["SOLUSDT"]
        by_sym = {row["symbol"]: row for row in res["top_signals"]}
        assert by_sym["SOLUSDT"]["action_taken"] == "paused_single_coin_hack"
        assert by_sym["BTCUSDT"]["action_taken"] != "paused_single_coin_hack"
        assert by_sym["BTCUSDT"]["action_taken"] != "paused_by_safety_filter"


def test_open_positions_take_profit_and_exchange_order_verification(migrated_db) -> None:
    """Verify tp_verified_on_exchange is True ONLY when a matching TP order actually exists on exchange."""
    class _FakeExWithTPAndMissingTP:
        def __init__(self) -> None:
            self.options: dict = {}

        def fetch_positions(self):
            return [
                {
                    "symbol": "BTC/USDT:USDT",
                    "side": "long",
                    "contracts": 0.003,
                    "entryPrice": 50_000.0,
                    "markPrice": 50_500.0,
                    "unrealizedPnl": 1.5,
                    "leverage": 1,
                    "marginMode": "isolated",
                    "initialMargin": 150.0,
                },
                {
                    "symbol": "SOL/USDT:USDT",
                    "side": "long",
                    "contracts": 1.0,
                    "entryPrice": 150.0,
                    "markPrice": 152.0,
                    "unrealizedPnl": 2.0,
                    "leverage": 2,
                    "marginMode": "isolated",
                    "initialMargin": 75.0,
                },
            ]

        def fetch_open_orders(self):
            return [
                # BTC has BOTH SL and TP (CCXT v4 triggerPrice format) verified on exchange
                {
                    "id": "btc-sl-1",
                    "symbol": "BTC/USDT:USDT",
                    "type": "STOP_MARKET",
                    "triggerPrice": 49_000.0,
                },
                {
                    "id": "btc-tp-1",
                    "symbol": "BTC/USDT:USDT",
                    "type": "TAKE_PROFIT_MARKET",
                    "triggerPrice": 51_500.0,
                },
                # SOL has SL ONLY on exchange (NO TP order on exchange even though DB has take_profit=160!)
                {
                    "id": "sol-sl-1",
                    "symbol": "SOL/USDT:USDT",
                    "type": "STOP_MARKET",
                    "stopPrice": 145.0,
                },
            ]

    with Session(migrated_db) as s:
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
                    entry_price=50_000.0,
                    stop_loss=49_000.0,
                    take_profit=51_500.0,
                    status="open",
                ),
                Trade(
                    account_env=ACCOUNT_ENV_DEMO,
                    symbol="SOLUSDT",
                    broker="binance_demo_usdtm_futures",
                    market_type=MARKET_TYPE_FUTURES,
                    leverage=2,
                    selected_leverage=2,
                    margin_mode="isolated",
                    side="long",
                    qty=1.0,
                    entry_price=150.0,
                    stop_loss=145.0,
                    take_profit=160.0,
                    status="open",
                ),
            ]
        )
        s.commit()

        positions = fetch_live_positions(
            s,
            mark_prices_override={"BTCUSDT": 50_500.0, "SOLUSDT": 152.0},
            futures_exchange=_FakeExWithTPAndMissingTP(),
        )
        by_sym = {p["symbol"]: p for p in positions}

        assert by_sym["BTCUSDT"]["take_profit"] == pytest.approx(51_500.0)
        assert by_sym["BTCUSDT"]["tp_order_id"] == "btc-tp-1"
        assert by_sym["BTCUSDT"]["tp_verified_on_exchange"] is True
        assert by_sym["BTCUSDT"]["sl_verified_on_exchange"] is True
        assert by_sym["BTCUSDT"]["exchange_orders_checked"] is True

        # SOL DB has take_profit=160, but exchange verification honestly reports False!
        assert by_sym["SOLUSDT"]["take_profit"] == pytest.approx(160.0)
        assert by_sym["SOLUSDT"]["tp_order_id"] is None
        assert by_sym["SOLUSDT"]["tp_verified_on_exchange"] is False
        assert by_sym["SOLUSDT"]["sl_verified_on_exchange"] is True
        assert by_sym["SOLUSDT"]["exchange_orders_checked"] is True


def test_dashboard_why_no_trades_real_gate_banner_and_date_filtered_net_profit(
    migrated_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "aegis-diag-pass-99")
    monkeypatch.setenv("JWT_SECRET_KEY", "aegis-diag-jwt-secret-0123456789abcdef01")
    monkeypatch.setenv("BINANCE_DEMO_API_KEY", "")
    monkeypatch.setenv("BINANCE_DEMO_API_SECRET", "")
    monkeypatch.setenv("RESEND_API_KEY", "")
    monkeypatch.setenv("DISABLE_SCHEDULER", "1")
    monkeypatch.setenv("DISABLE_STARTUP_DB_SEED", "1")
    monkeypatch.setenv("DISABLE_STARTUP_RECONCILE", "1")
    get_settings.cache_clear()

    now = datetime.now(timezone.utc)
    with Session(migrated_db) as s:
        get_or_create_bot_state(s, ALL_MARKET_AI_SYMBOL, MARKET_TYPE_FUTURES)
        s.add(
            MarketSafetyDecision(
                symbol="ALL_MARKET_AI",
                decision="TRADE",
                size_multiplier=1.0,
                reasons_json=["All checks passed", "Single-coin hack pause active ONLY for: SOLUSDT"],
                data_freshness_json={"paused_symbols": ["SOLUSDT"], "paused_symbol_reasons": {"SOLUSDT": ["Solana exploit"]}},
                evaluated_at=now - timedelta(minutes=5),
            )
        )
        for i in range(3):
            s.add(
                ScannerSignal(
                    account_env=ACCOUNT_ENV_DEMO,
                    scan_batch_id="batch_diag_1",
                    symbol=f"COIN{i}USDT",
                    market_type=MARKET_TYPE_FUTURES,
                    side="no_trade",
                    expected_gross_return=0.001,
                    expected_net_return=-0.0005,
                    estimated_cost=0.0015,
                    spread_bps=2.0,
                    funding_rate_8h=0.0001,
                    entry_price=10.0,
                    action_taken="no_trade_below_min_edge",
                    reason="Below min edge",
                    created_at=now - timedelta(minutes=4),
                )
            )
        s.add(
            ScannerSignal(
                account_env=ACCOUNT_ENV_DEMO,
                scan_batch_id="batch_diag_1",
                symbol="BTCUSDT",
                market_type=MARKET_TYPE_FUTURES,
                side="long",
                expected_gross_return=0.01,
                expected_net_return=0.008,
                estimated_cost=0.002,
                spread_bps=1.0,
                funding_rate_8h=0.0001,
                entry_price=65_000.0,
                action_taken="skipped_min_order_breaks_risk_limit",
                reason="Min order > risk limit",
                created_at=now - timedelta(minutes=4),
            )
        )
        # Seed a legacy inflated model (61% return, Sharpe 10.0) so overview audits it!
        s.add(
            ModelVersion(
                symbol=ALL_MARKET_AI_SYMBOL,
                market_type=MARKET_TYPE_FUTURES,
                timeframe="1h",
                version_tag="legacy_inflated_61pct_sharpe10",
                artifact_path="/tmp/inflated.txt",
                train_start=now - timedelta(days=30),
                train_end=now - timedelta(days=10),
                val_start=now - timedelta(days=10),
                val_end=now - timedelta(days=1),
                metrics_json={"total_return_pct": 0.61, "sharpe": 10.0, "oos_trades": 18},
                baseline_comparison_json={"honest_assessment": "legacy"},
                status="active",
                approved_for_auto=True,
                created_at=now - timedelta(days=1),
            )
        )
        # Seed two closed trades (2d ago = +4.50 net, 20d ago = +10.00 net) for date-filtered bot profit
        s.add_all(
            [
                Trade(
                    account_env=ACCOUNT_ENV_DEMO,
                    symbol="SOLUSDT",
                    broker="binance_demo_usdtm_futures",
                    market_type=MARKET_TYPE_FUTURES,
                    leverage=2,
                    selected_leverage=2,
                    margin_mode="isolated",
                    side="long",
                    qty=1.0,
                    entry_price=100.0,
                    exit_price=105.0,
                    stop_loss=96.0,
                    fee=0.4,
                    funding_paid=0.1,
                    pnl=4.5,
                    status="closed",
                    opened_at=now - timedelta(days=2),
                    closed_at=now - timedelta(days=2) + timedelta(hours=2),
                ),
                Trade(
                    account_env=ACCOUNT_ENV_DEMO,
                    symbol="ETHUSDT",
                    broker="binance_demo_usdtm_futures",
                    market_type=MARKET_TYPE_FUTURES,
                    leverage=2,
                    selected_leverage=2,
                    margin_mode="isolated",
                    side="long",
                    qty=0.1,
                    entry_price=3000.0,
                    exit_price=3105.0,
                    stop_loss=2900.0,
                    fee=0.5,
                    funding_paid=0.0,
                    pnl=10.0,
                    status="closed",
                    opened_at=now - timedelta(days=20),
                    closed_at=now - timedelta(days=20) + timedelta(hours=3),
                ),
            ]
        )
        s.commit()

    app = create_app()

    def _override_db():
        with Session(migrated_db) as s:
            yield s

    app.dependency_overrides[get_db] = _override_db

    try:
        with TestClient(app) as client:
            tok = client.post(
                "/api/auth/login",
                json={"username": "admin", "password": "aegis-diag-pass-99"},
            ).json()["access_token"]
            headers = {"Authorization": f"Bearer {tok}"}

            ov = client.get("/api/dashboard/overview", headers=headers).json()

            # Item 5: True Real Account gate status (OFF by default, never falsely "PERMANENTLY DISABLED")
            gate = ov["real_account_gate"]
            assert gate["enabled"] is False
            assert gate["is_live_ready"] is False
            assert gate["gates_total"] == 6
            assert "PERMANENTLY DISABLED" not in gate["status_label"].upper()
            assert "REAL ACCOUNT OFF" in gate["status_label"].upper()

            # Item 3: "Why no trades" diagnostics
            wnt = ov["why_no_trades"]
            assert wnt["primary_bot_running"] is False
            assert wnt["primary_bot_mode"] == "signal_only"
            assert wnt["safety_decision"] == "TRADE"
            assert wnt["paused_symbols"] == ["SOLUSDT"]
            assert wnt["skip_counts"]["no_trade_below_min_edge"] == 3
            assert wnt["skip_counts"]["skipped_min_order_breaks_risk_limit"] == 1
            assert len(wnt["top_reasons"]) >= 3

            # Item 6: Legacy 61% / Sharpe 10 model flagged by integrity_audit!
            flagged_m = next(m for m in ov["models"] if m["version_tag"] == "legacy_inflated_61pct_sharpe10")
            assert flagged_m["integrity_audit"]["suspicious"] is True
            assert any("Sharpe" in f for f in flagged_m["integrity_audit"]["flags"])
            assert any("50%" in f or "61" in f for f in flagged_m["integrity_audit"]["flags"])

            # Item 4: Date-filtered bot profit after fees (7d = +4.50, 30d = +14.50)
            p7 = client.get("/api/performance/bots?range=7d&account_env=demo", headers=headers).json()
            p30 = client.get("/api/performance/bots?range=30d&account_env=demo", headers=headers).json()
            assert p7["summary"]["realized_pnl_net_usdt"] == pytest.approx(4.5)
            assert p7["summary"]["total_fees_usdt"] == pytest.approx(0.4)
            assert p30["summary"]["realized_pnl_net_usdt"] == pytest.approx(14.5)
            assert p30["summary"]["total_fees_usdt"] == pytest.approx(0.9)
    finally:
        get_settings.cache_clear()


def test_model_integrity_audit_cleans_demo_spikes_and_blocks_inflated_approval(
    migrated_db, tmp_path: Path
) -> None:
    """Verify demo glitch spikes are stripped, next-bar-open & purge+1 & non-overlap enforced,
    and inflated 61% / Sharpe 10 metrics are ALWAYS caught and blocked from auto-approval."""
    now = datetime(2026, 7, 15, 10, 0, tzinfo=timezone.utc)

    # 1. Direct audit of suspicious 61% return & Sharpe 10.0 over 9-day OOS window
    aud = audit_model_metrics(
        {"total_return_pct": 0.61, "sharpe": 10.0, "oos_trades": 18},
        val_start=now - timedelta(days=9),
        val_end=now,
    )
    assert aud["suspicious"] is True
    assert len(aud["flags"]) >= 3

    # 2. Data hygiene strips synthetic Binance Demo flash spike (+80% jump & revert)
    t0 = now - timedelta(hours=320)
    rng = np.random.default_rng(77)
    with Session(migrated_db) as s:
        for sym, seed in (("BTCUSDT", 1), ("SOLUSDT", 2)):
            r = np.random.default_rng(seed).normal(0.0001, 0.004, size=320)
            close = 100.0 * np.exp(np.cumsum(r))
            open_ = np.roll(close, 1)
            open_[0] = close[0]
            # Inject a classic Binance Demo testnet flash-crash & instant mean-reversion spike!
            close[120] = close[119] * 0.50  # -50% synthetic glitch bar
            open_[121] = close[120]
            # Next bar reverts back to normal price (+100% fake bounce if uncleaned!)

            recs = [
                CandleRecord(
                    symbol=sym,
                    market_type=MARKET_TYPE_FUTURES,
                    timeframe="1h",
                    open_time=t0 + timedelta(hours=i),
                    close_time=t0 + timedelta(hours=i + 1),
                    open=float(open_[i]),
                    high=float(max(open_[i], close[i]) * 1.002),
                    low=float(min(open_[i], close[i]) * 0.998),
                    close=float(close[i]),
                    volume=500.0,
                    source="demo_glitch_test",
                )
                for i in range(320)
            ]
            ingest_candles(s, recs, sym, MARKET_TYPE_FUTURES, "1h", "demo_glitch_test", now_utc=now + timedelta(minutes=5))

        raw_sol = pd.DataFrame(
            [
                {
                    "open_time": t0 + timedelta(hours=i),
                    "open": 100.0,
                    "high": 101.0,
                    "low": 99.0,
                    "close": 100.0 if i != 10 else 45.0,
                    "volume": 500.0,
                }
                for i in range(25)
            ]
        )
        cleaned, q = audit_demo_candles_quality(raw_sol)
        assert q["spike_bars"] >= 1
        assert q["dropped_bars"] >= 1
        assert len(cleaned) < len(raw_sol)

        mv = train_universal_cross_coin_model(s, timeframe="1h", horizon=8, artifacts_dir=tmp_path)
        m = mv.metrics_json
        assert m["execution_lag_verified"] is True
        assert m["non_overlapping_verified"] is True
        assert m["purge_gap_bars"] == 9  # horizon + 1 strictly prevents validation bar leakage
        assert m["max_concurrent_slots"] == 10  # upgraded from 5 -> 10 in Phase 4 portfolio rules
        assert m["bad_demo_bars_dropped"] >= 2  # caught injected spikes on BTC & SOL
        assert "integrity_audit" in m
        # Short ~6-day OOS window with <30 trades MUST NOT be auto-approved!
        assert mv.approved_for_auto is False
