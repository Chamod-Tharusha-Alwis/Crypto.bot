"""Phase 4 tests: BotState clutter root-cause fix + migration 0010 cleanup + max 10 open trades
with unchanged 3% total open risk & margin caps, altcoin directional cluster cap, and advisory lock."""

from __future__ import annotations

from datetime import datetime, timezone

from alembic import command
from alembic.config import Config
import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db.models import BotState, Trade, TradingSettings
from app.risk.engine import AccountState, MarketSnapshot, OrderIntent, RiskEngine, get_or_create_bot_state
from app.risk.trading_settings import TRADING_PRESETS, get_or_create_trading_settings, validate_trading_settings_dict
from app.safety import (
    ACCOUNT_ENV_DEMO,
    MARKET_TYPE_FUTURES,
    MARKET_TYPE_SPOT,
    MAX_OPEN_TRADES,
    MAX_SAME_DIRECTION_ALTCOINS,
    MAX_TOTAL_OPEN_RISK_PCT,
    SafetyViolationError,
)
from app.scanner.all_coin import ALL_MARKET_AI_SYMBOL
from app.scanner.portfolio_risk import OpenPositionSpec, PortfolioRiskEngine


def test_migration_0010_cleans_stale_per_coin_bots_and_enforces_10_trade_db_cap(migrated_db) -> None:
    """Verify migration 0010 deletes stale per-coin bot_state rows while preserving core/running/kill-switched
    rows, raises DB max_open_trades CHECK to 10 (blocking 11), and supports clean downgrade+upgrade."""
    cfg = Config("alembic.ini")
    cfg.set_main_option(
        "sqlalchemy.url", migrated_db.url.render_as_string(hide_password=False)
    )

    # Step down to 0009, seed stale per-coin rows + a kill-switched non-core row, then upgrade to 0010
    command.downgrade(cfg, "0009_v1_auto_run_real_account")
    with Session(migrated_db) as s:
        get_or_create_bot_state(s, ALL_MARKET_AI_SYMBOL, MARKET_TYPE_FUTURES)
        get_or_create_bot_state(s, "BTCUSDT", MARKET_TYPE_FUTURES)
        get_or_create_bot_state(s, "BTCUSDT", MARKET_TYPE_SPOT)
        # Stale per-coin rows (should be deleted by 0010)
        for stale in ("TURBOUSDT", "REZUSDT", "ZECUSDT", "PEPEUSDT"):
            get_or_create_bot_state(s, stale, MARKET_TYPE_FUTURES)
        # Non-core row with active kill switch (MUST be preserved!)
        ks_bot = get_or_create_bot_state(s, "SOLUSDT", MARKET_TYPE_FUTURES)
        ks_bot.kill_switch_triggered = True
        ks_bot.kill_switch_reason = "preserve_me"
        s.commit()

    command.upgrade(cfg, "head")

    with Session(migrated_db) as s:
        remaining = {(b.symbol, b.market_type) for b in s.scalars(select(BotState)).all()}
        assert (ALL_MARKET_AI_SYMBOL, MARKET_TYPE_FUTURES) in remaining
        assert ("BTCUSDT", MARKET_TYPE_FUTURES) in remaining
        assert ("BTCUSDT", MARKET_TYPE_SPOT) in remaining
        assert ("SOLUSDT", MARKET_TYPE_FUTURES) in remaining  # preserved because kill_switch=True!
        for stale in ("TURBOUSDT", "REZUSDT", "ZECUSDT", "PEPEUSDT"):
            assert (stale, MARKET_TYPE_FUTURES) not in remaining

        # DB allows max_open_trades = 10 and blocks 11
        ts = get_or_create_trading_settings(s)
        assert ts.max_open_trades == 10
        s.execute(text("UPDATE trading_settings SET max_open_trades = 10 WHERE id = 1"))
        s.commit()
        with pytest.raises(IntegrityError):
            s.execute(text("UPDATE trading_settings SET max_open_trades = 11 WHERE id = 1"))
            s.commit()
        s.rollback()


def test_risk_engine_owner_bot_prevents_per_coin_clutter_and_enforces_cross_bot_10_cap(
    migrated_db,
) -> None:
    """Verify RiskEngine with owner_bot_symbol=ALL_MARKET_AI never creates per-coin bot_state rows
    and enforces global max_open_trades <= 10 & total open risk <= 3% across all bots."""
    now = datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc)
    with Session(migrated_db) as s:
        get_or_create_bot_state(s, ALL_MARKET_AI_SYMBOL, MARKET_TYPE_FUTURES)
        engine = RiskEngine()

        dec = engine.evaluate(
            session=s,
            intent=OrderIntent(
                symbol="TURBOUSDT",
                market_type=MARKET_TYPE_FUTURES,
                side="long",
                confidence=0.72,
                owner_bot_symbol=ALL_MARKET_AI_SYMBOL,
            ),
            account=AccountState(equity=10_000.0, balance=10_000.0, day_start_equity=10_000.0),
            market=MarketSnapshot(price=0.01, atr_14=0.0002, min_qty=1.0, qty_step=1.0, min_notional=5.0),
            now_utc=now,
            leverage_override=2,
        )
        assert dec.approved is True
        # TURBOUSDT MUST NOT have been created in bot_state!
        assert s.get(BotState, ("TURBOUSDT", MARKET_TYPE_FUTURES)) is None

        # Seed 10 open demo trades across various symbols (each 0.25% risk = 2.5% total < 3%)
        for i in range(10):
            s.add(
                Trade(
                    account_env=ACCOUNT_ENV_DEMO,
                    symbol=f"ALT{i}USDT",
                    broker="binance_demo_usdtm_futures",
                    market_type=MARKET_TYPE_FUTURES,
                    leverage=2,
                    margin_mode="isolated",
                    side="long" if i % 2 == 0 else "short",
                    qty=1.0,
                    entry_price=100.0,
                    stop_loss=98.0 if i % 2 == 0 else 102.0,
                    risk_pct=0.0025,
                    status="open",
                )
            )
        s.commit()

        # 11th trade MUST be blocked by RiskEngine global cap (10/10)!
        dec_11 = engine.evaluate(
            session=s,
            intent=OrderIntent(
                symbol="ELEVENUSDT",
                market_type=MARKET_TYPE_FUTURES,
                side="long",
                confidence=0.80,
                owner_bot_symbol=ALL_MARKET_AI_SYMBOL,
            ),
            account=AccountState(equity=10_000.0, balance=10_000.0, day_start_equity=10_000.0),
            market=MarketSnapshot(price=100.0, atr_14=2.0),
            now_utc=now,
            leverage_override=2,
        )
        assert dec_11.approved is False
        assert "max_open_trades_reached" in dec_11.reason


def test_portfolio_10_trades_divides_3pct_budget_and_blocks_same_direction_altcoin_cluster() -> None:
    """Verify PortfolioRiskEngine divides <=3% budget across up to 10 trades (0.30%/slot),
    blocks 11th trade, and blocks >4 same-direction altcoins so 10 alts cannot act as 1 big bet."""
    assert MAX_OPEN_TRADES == 10
    assert MAX_TOTAL_OPEN_RISK_PCT == pytest.approx(0.03)
    assert MAX_SAME_DIRECTION_ALTCOINS == 4

    with pytest.raises(SafetyViolationError):
        PortfolioRiskEngine(max_open_trades=11)

    validated = validate_trading_settings_dict({**TRADING_PRESETS["aggressive"], "max_open_trades": 10})
    assert validated["max_open_trades"] == 10

    engine = PortfolioRiskEngine(leverage=2, max_open_trades=10)

    # 1. Single candidate in a 10-slot portfolio gets 3%/10 = 0.30% risk (NOT 1.0% -> total stays <=3%!)
    dec_first = engine.evaluate_candidate(
        "SOLUSDT", "long", 100.0, 95.0, 110.0, equity=10_000.0, day_start_equity=10_000.0, open_positions=[]
    )
    assert dec_first.approved is True
    assert dec_first.risk_pct == pytest.approx(0.003, abs=1e-6)
    assert dec_first.risk_amount == pytest.approx(30.0, abs=1e-4)

    # 2. 4 same-direction altcoins open -> 5th same-direction altcoin BLOCKED by cluster cap!
    four_long_alts = [
        OpenPositionSpec(f"ALT{i}USDT", "long", 0.003, 100.0, 95.0, 110.0, 6.0) for i in range(4)
    ]
    dec_5th_long_alt = engine.evaluate_candidate(
        "ALT5USDT", "long", 100.0, 95.0, 110.0, equity=10_000.0, day_start_equity=10_000.0, open_positions=four_long_alts
    )
    assert dec_5th_long_alt.approved is False
    assert "altcoin_directional_cluster_cap_reached" in dec_5th_long_alt.reason

    # Opposite-direction altcoin (short) or BTCUSDT long IS still allowed within 3% budget!
    dec_short_alt = engine.evaluate_candidate(
        "ALT5USDT", "short", 100.0, 105.0, 90.0, equity=10_000.0, day_start_equity=10_000.0, open_positions=four_long_alts
    )
    assert dec_short_alt.approved is True

    # 3. 10 open positions (mixed directions, 0.25% each = 2.5% < 3%) -> 11th blocked!
    ten_open = [
        OpenPositionSpec(
            f"POS{i}USDT", "long" if i % 2 == 0 else "short", 0.0025, 100.0, 95.0, 110.0, 5.0
        )
        for i in range(10)
    ]
    dec_11th = engine.evaluate_candidate(
        "POS11USDT", "long", 100.0, 95.0, 110.0, equity=10_000.0, day_start_equity=10_000.0, open_positions=ten_open
    )
    assert dec_11th.approved is False
    assert "max_open_trades_reached" in dec_11th.reason
