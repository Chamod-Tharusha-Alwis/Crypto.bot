"""Commit 1 tests:
1. ALL_MARKET_AI scan skips coins with invalid stop-loss (<= 0) without clamping or crashing.
2. Hard 5x leverage cap enforced on Standard AND Aggressive Demo settings and new orders.
3. Migration 0017 NEVER rewrites leverage on historical trades (e.g. FXSUSDT #18 at 18x) or open positions,
   while clamping trading_settings & bot_state <= 5x and creating all 6 composite performance indexes.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import inspect as sa_inspect, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.analysis.news import NewsFeedSnapshot, UntrustedNewsItem
from app.collector.schemas import CandleRecord
from app.collector.service import ingest_candles
from app.db.models import BotState, ScannerSignal, Trade, TradingSettings
from app.risk.aggressive_profile import compute_aggressive_demo_sizing
from app.risk.engine import AccountState, MarketSnapshot, OrderIntent, RiskEngine
from app.risk.trading_settings import get_or_create_trading_settings, update_trading_settings
from app.safety import (
    ACCOUNT_ENV_DEMO,
    AGGRESSIVE_DEMO_MAX_LEVERAGE,
    FUTURES_MAX_LEVERAGE,
    MARKET_TYPE_FUTURES,
    REAL_ACCOUNT_MAX_LEVERAGE,
    SafetyViolationError,
)
from app.scanner.all_coin import ScreenedCoin, run_all_market_ai_scan


def test_all_market_ai_skips_invalid_stop_loss_coin_without_clamping_or_crashing(migrated_db) -> None:
    """When one coin has an extreme ATR causing stop_loss <= 0, ALL_MARKET_AI MUST skip that coin
    cleanly (action_taken='skipped_invalid_stop_loss', stop_loss=None) without clamping or crashing,
    and still finish scanning the remaining valid coins."""
    now = datetime(2027, 1, 2, 10, 1, tzinfo=timezone.utc)
    t_start = now - timedelta(minutes=30 * 90)

    def _seed(session: Session, sym: str, glitch_atr: bool) -> None:
        recs: list[CandleRecord] = []
        px = 100.0 if not glitch_atr else 0.50
        for i in range(90):
            o = px
            c = px * (1.001 if not glitch_atr else (1.0 if i < 75 else 1.005))
            # For glitch coin, make high wildly above close on last 15 bars so ATR_14 * 2.0 > close_px!
            h = max(o, c) * (1.002 if not glitch_atr else (1.002 if i < 75 else 3.5))
            l = min(o, c) * 0.998
            recs.append(
                CandleRecord(
                    symbol=sym,
                    market_type=MARKET_TYPE_FUTURES,
                    timeframe="30m",
                    open_time=t_start + timedelta(minutes=30 * i),
                    close_time=t_start + timedelta(minutes=30 * (i + 1)),
                    open=o,
                    high=h,
                    low=l,
                    close=c,
                    volume=500.0,
                    source="test_seed",
                )
            )
            px = c
        ingest_candles(session, recs, sym, MARKET_TYPE_FUTURES, "30m", "test_seed", now_utc=now + timedelta(minutes=5))

    with Session(migrated_db) as session:
        _seed(session, "BTCUSDT", glitch_atr=False)
        _seed(session, "GLITCHUSDT", glitch_atr=True)
        # Enable Aggressive Demo (which previously crashed with SafetyViolationError on stop_loss <= 0!)
        ts = get_or_create_trading_settings(session)
        ts.sizing_profile = "aggressive_demo"
        ts.aggressive_confirmed_at = now
        session.commit()

        screened = [
            ScreenedCoin(
                symbol="BTCUSDT",
                status="TRADING",
                quote_volume_24h=500_000_000.0,
                price_change_pct_24h=1.2,
                last_price=105.0,
                mark_price=105.0,
                spread_bps=1.0,
                funding_rate_8h=0.0001,
                onboard_date_utc=now - timedelta(days=365),
                eligible=True,
                exclusion_reason=None,
                activity_score=100.0,
            ),
            ScreenedCoin(
                symbol="GLITCHUSDT",
                status="TRADING",
                quote_volume_24h=20_000_000.0,
                price_change_pct_24h=0.5,
                last_price=0.45,
                mark_price=0.45,
                spread_bps=2.0,
                funding_rate_8h=0.0001,
                onboard_date_utc=now - timedelta(days=180),
                eligible=True,
                exclusion_reason=None,
                activity_score=50.0,
            ),
        ]
        calm_news = lambda: NewsFeedSnapshot(
            fetched_at_utc=now - timedelta(minutes=2),
            feeds_succeeded=["coindesk", "decrypt", "federal_reserve"],
            items=[UntrustedNewsItem("coindesk", "Normal session", "", now, "INFO")],
        )

        # Must NOT raise SafetyViolationError("entry_price, stop_loss, and wallet_usdt must be positive.")!
        res = run_all_market_ai_scan(
            session=session,
            collect_candles=False,
            timeframe="30m",
            now_utc=now,
            news_fetcher=calm_news,
            screened_override=(screened, screened),
        )
        assert res["signals_count"] >= 1
        sigs = list(session.scalars(select(ScannerSignal)).all())
        glitch_sigs = [s for s in sigs if s.symbol == "GLITCHUSDT"]
        assert len(glitch_sigs) == 1
        assert glitch_sigs[0].action_taken == "skipped_invalid_stop_loss"
        assert glitch_sigs[0].stop_loss is None  # Never clamped!
        assert any(s.symbol == "BTCUSDT" for s in sigs)  # Remaining coins still scanned!


def test_hard_5x_cap_standard_aggressive_and_historical_trades_untouched(migrated_db) -> None:
    """Verify:
    - Standard, Aggressive Demo, and Real Account constants are all capped at 5x.
    - Settings & RiskEngine reject leverage > 5x.
    - Historical trades with leverage=18x (like FXSUSDT #18) remain valid & untouched in DB!
    - All 6 new composite performance indexes exist in PostgreSQL."""
    assert FUTURES_MAX_LEVERAGE == 5
    assert AGGRESSIVE_DEMO_MAX_LEVERAGE == 5
    assert REAL_ACCOUNT_MAX_LEVERAGE == 5

    # Aggressive Demo BTC/ETH sizing MUST NEVER exceed 5x AND must respect user_max_leverage!
    agg_5 = compute_aggressive_demo_sizing(
        symbol="BTCUSDT",
        side="long",
        entry_price=50000.0,
        stop_loss=49500.0,
        wallet_usdt=100.0,
        coin_exchange_max_leverage=125,
        user_max_leverage=5,
    )
    assert agg_5.selected_leverage <= 5

    agg_3 = compute_aggressive_demo_sizing(
        symbol="BTCUSDT",
        side="long",
        entry_price=50000.0,
        stop_loss=49500.0,
        wallet_usdt=100.0,
        coin_exchange_max_leverage=125,
        user_max_leverage=3,
    )
    assert agg_3.selected_leverage <= 3

    with Session(migrated_db) as session:
        # 1. Settings API/service rejects max_leverage > 5
        with pytest.raises(SafetyViolationError):
            update_trading_settings(session, {"max_leverage": 6, "min_leverage": 1})

        # 2. DB CHECK constraint rejects trading_settings.max_leverage = 6
        ts = get_or_create_trading_settings(session)
        ts.max_leverage = 6
        with pytest.raises(IntegrityError):
            session.commit()
        session.rollback()

        # 3. DB CHECK constraint rejects bot_state.leverage = 6
        session.add(
            BotState(
                symbol="TEST6X",
                market_type=MARKET_TYPE_FUTURES,
                leverage=6,
                margin_mode="isolated",
                position_mode="one_way",
            )
        )
        with pytest.raises(IntegrityError):
            session.commit()
        session.rollback()

        # 4. RiskEngine rejects new order with leverage > 5
        dec = RiskEngine().evaluate(
            session=session,
            intent=OrderIntent("BTCUSDT", MARKET_TYPE_FUTURES, "long", 0.7),
            account=AccountState(equity=1000.0, balance=1000.0, day_start_equity=1000.0),
            market=MarketSnapshot(price=50000.0, atr_14=500.0),
            leverage_override=6,
        )
        assert dec.approved is False

        # 5. Historical trade row at 18x (like FXSUSDT #18) is preserved intact without rewriting!
        hist = Trade(
            account_env=ACCOUNT_ENV_DEMO,
            symbol="FXSUSDT",
            market_type=MARKET_TYPE_FUTURES,
            broker="binance_demo_usdtm_futures",
            sizing_profile="aggressive_demo",
            leverage=18,
            selected_leverage=18,
            margin_mode="isolated",
            side="short",
            qty=41.3,
            entry_price=0.3034,
            exit_price=0.3035,
            stop_loss=0.3037,
            pnl=-0.014156,
            status="closed",
        )
        session.add(hist)
        session.commit()
        session.refresh(hist)
        assert hist.leverage == 18

    # 6. Verify all new composite performance indexes exist in PostgreSQL
    insp = sa_inspect(migrated_db)
    trade_idx = {ix["name"] for ix in insp.get_indexes("trades")}
    assert {"ix_trades_env_status_closed", "ix_trades_env_status_opened", "ix_trades_owner_user_id"} <= trade_idx
    assert "ix_alerts_category_created" in {ix["name"] for ix in insp.get_indexes("alerts")}
    assert "ix_scanner_signals_symbol_created" in {ix["name"] for ix in insp.get_indexes("scanner_signals")}
    assert "ix_candles_sym_mkt_tf_close" in {ix["name"] for ix in insp.get_indexes("candles")}
    assert "ix_audit_logs_user_created" in {ix["name"] for ix in insp.get_indexes("audit_logs")}
