"""Tests for Parts A, B, and C:
A.1: Exchange leverage 3x/2x/3x always displayed (never fake 1x when v3 positionRisk omits leverage).
A.2: Signal-only NEVER places orders; UI never falsely says 'signal-only' during experimental_demo_auto.
A.3: Audit verifies exactly 1 SL and 1 TP per open position; cancels ONLY confirmed orphans.
A.4: ENJUSDT integer stepSize=1 / MIN_NOTIONAL / -2021 slippage re-anchor / -4120 Algo Order fallback.
B:   Aggressive Demo sizing profile (OFF by default, Conservative default, confirmation required,
     15% margin, max 5 open, 4 coin leverage tiers, never > exchange limit, 5% max SL loss & 15% daily
     loss beat tier ranges & lower leverage/margin, SL well before liquidation).
C:   Live trades return Profit at TP & Loss at SL after fees ($ and %), strategy, model confidence,
     and historical win rate with sample size ('not enough data' under 30 trades).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi.testclient import TestClient
import pytest
from sqlalchemy.orm import Session

from app.api.live_market import (
    compute_tp_sl_net_projections,
    fetch_live_positions,
)
from app.config import get_settings
from app.db.models import BotState, Trade
from app.execution.binance_demo import BinanceDemoExecutor
from app.main import create_app
from app.risk.aggressive_profile import (
    classify_coin_leverage_tier,
    compute_aggressive_demo_sizing,
    compute_aggressive_worst_case_summary,
)
from app.risk.engine import AccountState, MarketSnapshot, OrderIntent, RiskDecision, RiskEngine, get_or_create_bot_state
from app.risk.trading_settings import get_or_create_trading_settings, update_trading_settings
from app.runtime.reconciler import (
    ExchangeOrderSnapshot,
    ExchangePositionSnapshot,
    audit_and_clean_exchange_orders,
    reconcile_positions_after_restart,
)
from app.safety import (
    ACCOUNT_ENV_DEMO,
    EXECUTION_MODE_EXPERIMENTAL_DEMO_AUTO,
    EXECUTION_MODE_SIGNAL_ONLY,
    MARKET_TYPE_FUTURES,
    REAL_MONEY_ENABLED,
    SafetyViolationError,
    assert_stop_before_liquidation,
)


class _FakeV3DemoExchange:
    """Simulates Binance Futures /fapi/v3/positionRisk where `leverage` is omitted from positions,
    while /fapi/v2/positionRisk & notional/initialMargin carry the real 3x / 2x / 3x leverage."""

    urls = {"api": {"fapiPublic": "https://demo-fapi.binance.com/fapi/v1"}}

    def __init__(self, positions: list[dict[str, Any]], v2_risk: list[dict[str, Any]], open_orders: list[dict[str, Any]]):
        self._positions = positions
        self._v2_risk = v2_risk
        self._open_orders = open_orders
        self.options: dict[str, Any] = {}
        self.cancelled: list[tuple[str, str]] = []

    def fetch_positions(self) -> list[dict[str, Any]]:
        return self._positions

    def fapiPrivateV2GetPositionRisk(self) -> list[dict[str, Any]]:
        return self._v2_risk

    def fetch_open_orders(self) -> list[dict[str, Any]]:
        return self._open_orders

    def cancel_order(self, oid: str, sym: str) -> dict[str, Any]:
        self.cancelled.append((oid, sym))
        return {"id": oid, "status": "canceled"}


# ---------------------------------------------------------------------------
# A.1 — Exchange leverage (3x / 2x / 3x) always displayed, never fake 1x
# ---------------------------------------------------------------------------
def test_a1_exchange_leverage_never_falls_back_to_fake_1x_and_syncs_db(migrated_db) -> None:
    assert REAL_MONEY_ENABLED is False
    # Seed 3 open demo trades in DB that wrongly had 1x stored
    with Session(migrated_db) as sess:
        for sym, px in (("BTCUSDT", 50_000.0), ("ETHUSDT", 3_000.0), ("SOLUSDT", 150.0)):
            sess.add(
                Trade(
                    account_env=ACCOUNT_ENV_DEMO,
                    symbol=sym,
                    broker="binance_demo_usdtm_futures",
                    market_type=MARKET_TYPE_FUTURES,
                    leverage=1,
                    selected_leverage=1,
                    margin_mode="isolated",
                    side="long",
                    qty=1.0 if sym != "BTCUSDT" else 0.01,
                    entry_price=px,
                    stop_loss=px * 0.98,
                    take_profit=px * 1.04,
                    status="open",
                    strategy_name="ema_cross",
                    confidence=0.64,
                )
            )
        sess.commit()

        # Simulate Binance v3 positions where `leverage` is None in both CCXT pos and raw info!
        fake_ex = _FakeV3DemoExchange(
            positions=[
                {
                    "symbol": "BTC/USDT:USDT",
                    "side": "long",
                    "contracts": 0.01,
                    "entryPrice": 50_000.0,
                    "markPrice": 50_500.0,
                    "leverage": None,
                    "notional": 505.0,
                    "initialMargin": 168.33,
                    "marginMode": "isolated",
                    "info": {"symbol": "BTCUSDT", "positionAmt": "0.01"},
                },
                {
                    "symbol": "ETH/USDT:USDT",
                    "side": "long",
                    "contracts": 1.0,
                    "entryPrice": 3_000.0,
                    "markPrice": 3_030.0,
                    "leverage": None,
                    "notional": 3_030.0,
                    "initialMargin": 1_515.0,
                    "marginMode": "isolated",
                    "info": {"symbol": "ETHUSDT", "positionAmt": "1.0"},
                },
                {
                    "symbol": "SOL/USDT:USDT",
                    "side": "long",
                    "contracts": 1.0,
                    "entryPrice": 150.0,
                    "markPrice": 153.0,
                    "leverage": None,
                    "notional": 153.0,
                    "initialMargin": 51.0,
                    "marginMode": "isolated",
                    "info": {"symbol": "SOLUSDT", "positionAmt": "1.0"},
                },
            ],
            v2_risk=[
                {"symbol": "BTCUSDT", "leverage": "3"},
                {"symbol": "ETHUSDT", "leverage": "2"},
                {"symbol": "SOLUSDT", "leverage": "3"},
            ],
            open_orders=[],
        )

        live = fetch_live_positions(
            sess,
            mark_prices_override={"BTCUSDT": 50_500.0, "ETHUSDT": 3_030.0, "SOLUSDT": 153.0},
            futures_exchange=fake_ex,
        )
        lev_by_sym = {p["symbol"]: p["leverage"] for p in live}
        assert lev_by_sym == {"BTCUSDT": 3, "ETHUSDT": 2, "SOLUSDT": 3}

        # Reconciler also syncs live exchange leverage into DB rows!
        rep = reconcile_positions_after_restart(
            sess,
            market_type=MARKET_TYPE_FUTURES,
            exchange_positions=[
                ExchangePositionSnapshot("BTCUSDT", "long", 0.01, 50_000.0, leverage=3),
                ExchangePositionSnapshot("ETHUSDT", "long", 1.0, 3_000.0, leverage=2),
                ExchangePositionSnapshot("SOLUSDT", "long", 1.0, 150.0, leverage=3),
            ],
            exchange_stop_orders=[],
            place_stop_fn=lambda p, sl: f"sl_{p.symbol}",
        )
        assert sorted(rep.leverage_synced) == ["BTCUSDT:3x", "ETHUSDT:2x", "SOLUSDT:3x"]


# ---------------------------------------------------------------------------
# A.2 — Signal-only NEVER places orders + UI never contradicts execution_mode
# ---------------------------------------------------------------------------
def test_a2_signal_only_blocks_orders_in_risk_engine_and_ui_never_lies(migrated_db) -> None:
    with Session(migrated_db) as sess:
        bot = get_or_create_bot_state(sess, "ALL_MARKET_AI", MARKET_TYPE_FUTURES)
        bot.running = True
        bot.execution_mode = EXECUTION_MODE_SIGNAL_ONLY
        sess.commit()

        # RiskEngine with enforce_execution_mode=True MUST reject signal_only bots!
        dec = RiskEngine().evaluate(
            session=sess,
            intent=OrderIntent(
                symbol="TURBOUSDT",
                market_type=MARKET_TYPE_FUTURES,
                side="long",
                confidence=0.72,
                owner_bot_symbol="ALL_MARKET_AI",
            ),
            account=AccountState(equity=100.0, balance=100.0),
            market=MarketSnapshot(price=0.005, atr_14=0.0001, min_qty=1.0, qty_step=1.0, min_notional=5.0),
            enforce_execution_mode=True,
        )
        assert dec.approved is False
        assert dec.reason == "blocked_signal_only_mode"

        # When switched to experimental_demo_auto, UI why_no_trades MUST NOT claim 'signal-only'!
        bot.execution_mode = EXECUTION_MODE_EXPERIMENTAL_DEMO_AUTO
        sess.commit()

    app = create_app()
    client = TestClient(app)
    s = get_settings()
    tok = client.post(
        "/api/auth/login", json={"username": s.admin_username, "password": s.admin_password}
    ).json()["access_token"]
    ov = client.get("/api/dashboard/overview", headers={"Authorization": f"Bearer {tok}"}).json()
    top_reasons = " | ".join(ov["why_no_trades"]["top_reasons"])
    assert "Experimental Demo Auto ACTIVE" in top_reasons
    assert "No valid model" in top_reasons
    assert "— signal-only until" not in top_reasons


# ---------------------------------------------------------------------------
# A.3 — Verify exactly 1 SL & 1 TP per position; cancel ONLY confirmed orphans
# ---------------------------------------------------------------------------
def test_a3_order_audit_verifies_exact_sl_tp_and_cancels_only_confirmed_orphans() -> None:
    positions = [
        ExchangePositionSnapshot("BTCUSDT", "long", 0.01, 50_000.0, leverage=3),
    ]
    orders = [
        # Active BTCUSDT position has 2 SLs (duplicate!), 2 TPs (duplicate!), and 1 unconfirmed limit entry!
        ExchangeOrderSnapshot("sl_old", "BTCUSDT", "STOP_MARKET", "sell", True, False, stop_price=48_500.0, timestamp_ms=100),
        ExchangeOrderSnapshot("sl_new", "BTCUSDT", "STOP_MARKET", "sell", True, False, stop_price=49_000.0, timestamp_ms=200),
        ExchangeOrderSnapshot("tp_old", "BTCUSDT", "TAKE_PROFIT_MARKET", "sell", True, False, stop_price=52_000.0, timestamp_ms=100),
        ExchangeOrderSnapshot("tp_new", "BTCUSDT", "TAKE_PROFIT_MARKET", "sell", True, False, stop_price=53_000.0, timestamp_ms=200),
        ExchangeOrderSnapshot("entry_lim", "BTCUSDT", "LIMIT", "buy", False, False, price=49_200.0, timestamp_ms=150),
        # Flat symbol ETHUSDT has a leftover reduce-only SL (confirmed orphan!) and a resting buy limit (NOT orphan!)
        ExchangeOrderSnapshot("eth_orphan_sl", "ETHUSDT", "STOP_MARKET", "sell", True, False, stop_price=2_900.0, timestamp_ms=120),
        ExchangeOrderSnapshot("eth_resting_entry", "ETHUSDT", "LIMIT", "buy", False, False, price=2_800.0, timestamp_ms=130),
    ]
    cancelled: list[tuple[str, str]] = []
    rep = audit_and_clean_exchange_orders(
        exchange_positions=positions,
        open_orders=orders,
        cancel_order_fn=lambda oid, sym: cancelled.append((oid, sym)),
        cancel_confirmed_orphans=True,
    )
    cancelled_ids = {oid for oid, _ in cancelled}
    # ONLY the 3 confirmed orphans were cancelled (duplicate SL, duplicate TP, flat-symbol SL)
    assert cancelled_ids == {"sl_old", "tp_old", "eth_orphan_sl"}
    # Active sole SL, sole TP, and both non-reduce-only limit entries were NOT cancelled!
    assert "sl_new" not in cancelled_ids
    assert "tp_new" not in cancelled_ids
    assert "entry_lim" not in cancelled_ids
    assert "eth_resting_entry" not in cancelled_ids
    assert rep.per_symbol["BTCUSDT"]["exactly_one_sl_and_tp"] is True
    assert len(rep.unconfirmed_extra_orders) == 2


# ---------------------------------------------------------------------------
# A.4 — ENJUSDT integer stepSize=1 / MIN_NOTIONAL / -2021 / -4120 Algo fallback
# ---------------------------------------------------------------------------
class _FakeEnjExchange:
    urls = {"api": {"fapiPublic": "https://demo-fapi.binance.com/fapi/v1"}}

    def __init__(self, trigger_4120: bool = False, fill_price: float = 0.10):
        self.trigger_4120 = trigger_4120
        self.fill_price = fill_price
        self.markets = {
            "ENJ/USDT:USDT": {
                "limits": {"amount": {"min": 1.0}, "cost": {"min": 5.0}},
                "precision": {"amount": 0, "price": 5},
                "info": {
                    "filters": [
                        {"filterType": "LOT_SIZE", "stepSize": "1", "minQty": "1"},
                        {"filterType": "PRICE_FILTER", "tickSize": "0.00001"},
                        {"filterType": "MIN_NOTIONAL", "notional": "5"},
                    ]
                },
            }
        }
        self.algo_calls: list[dict[str, Any]] = []
        self.orders: list[dict[str, Any]] = []

    def load_markets(self) -> dict[str, Any]:
        return self.markets

    def amount_to_precision(self, _sym: str, amt: float) -> str:
        return str(int(amt))

    def price_to_precision(self, _sym: str, px: float) -> str:
        return f"{px:.5f}"

    def set_position_mode(self, _hedged: bool, _sym: str) -> None:
        return None

    def set_margin_mode(self, _mode: str, _sym: str) -> None:
        raise RuntimeError("binanceusdm -4048 Margin type cannot be changed if there exists position")

    def set_leverage(self, _lev: int, _sym: str) -> None:
        return None

    def cancel_all_orders(self, _sym: str) -> None:
        return None

    def create_order(self, symbol: str, type: str, side: str, amount: float, price=None, params=None) -> dict[str, Any]:
        if type in ("STOP_MARKET", "TAKE_PROFIT_MARKET") and self.trigger_4120:
            raise RuntimeError("binanceusdm -4120 Order type not supported for this endpoint. Please use the Algo Order API endpoints instead.")
        self.orders.append({"symbol": symbol, "type": type, "side": side, "amount": amount, "params": params})
        return {"id": f"ord_{len(self.orders)}", "average": self.fill_price, "filled": amount}

    def fapiPrivatePostAlgoOrder(self, body: dict[str, Any]) -> dict[str, Any]:
        self.algo_calls.append(body)
        return {"algoId": f"algo_{len(self.algo_calls)}"}


def test_a4_enjusdt_min_notional_check_and_4120_algo_and_slippage_reanchor(migrated_db) -> None:
    with Session(migrated_db) as sess:
        # 1. Quantity 49.9 at $0.10 floors to 49 ($4.90 < $5 MIN_NOTIONAL) -> clean ValueError BEFORE entry!
        ex_small = _FakeEnjExchange(trigger_4120=False, fill_price=0.10)
        exec_small = BinanceDemoExecutor(MARKET_TYPE_FUTURES, exchange=ex_small)
        dec_small = RiskDecision(
            approved=True,
            reason="approved",
            symbol="ENJUSDT",
            market_type=MARKET_TYPE_FUTURES,
            side="long",
            qty=49.9,
            entry_price=0.10,
            stop_loss=0.097,
            take_profit=0.106,
            leverage=2,
            margin_mode="isolated",
        )
        with pytest.raises(ValueError, match="MIN_NOTIONAL"):
            exec_small.execute(sess, dec_small)
        assert len(ex_small.orders) == 0  # Never sent bad order to Binance!

        # 2. Valid ENJUSDT qty=60 ($6 >= $5) + -4120 Algo Order API + -4048 margin ignored + TP slippage re-anchor
        ex_algo = _FakeEnjExchange(trigger_4120=True, fill_price=0.107)
        exec_algo = BinanceDemoExecutor(MARKET_TYPE_FUTURES, exchange=ex_algo)
        dec_ok = RiskDecision(
            approved=True,
            reason="approved",
            symbol="ENJUSDT",
            market_type=MARKET_TYPE_FUTURES,
            side="long",
            qty=60.4,
            entry_price=0.10,
            stop_loss=0.097,
            take_profit=0.106,  # filled at 0.107 -> TP re-anchors ABOVE 0.107 (never widens SL!)
            leverage=2,
            margin_mode="isolated",
        )
        tr = exec_algo.execute(sess, dec_ok)
        assert tr.status == "open"
        assert tr.qty == 60.0
        assert tr.stop_loss == pytest.approx(0.097, abs=1e-5)  # SL NEVER widened!
        assert tr.take_profit is not None and tr.take_profit > 0.107  # TP safely re-anchored!
        assert tr.stop_order_id == "algo_1"
        assert len(ex_algo.algo_calls) == 2  # Exactly 1 SL + 1 TP via Algo Order API!


# ---------------------------------------------------------------------------
# B — Aggressive Demo sizing profile (OFF by default, limits beat tier ranges)
# ---------------------------------------------------------------------------
def test_b_aggressive_demo_profile_defaults_confirmation_tiers_and_limits_win(migrated_db) -> None:
    # 1. Tier classifications (capped at 5x globally for Standard AND Aggressive Demo)
    assert classify_coin_leverage_tier("BTCUSDT")[:3] == ("btc_eth", 2, 5)
    assert classify_coin_leverage_tier("ETHUSDT")[:3] == ("btc_eth", 2, 5)
    assert classify_coin_leverage_tier("SOLUSDT")[:3] == ("large_cap", 2, 5)
    assert classify_coin_leverage_tier("DOGEUSDT")[:3] == ("mid_cap_meme", 1, 4)
    assert classify_coin_leverage_tier("TURBOUSDT")[:3] == ("mid_cap_meme", 1, 4)
    assert classify_coin_leverage_tier("NEWSMALLUSDT")[:3] == ("small_new", 1, 3)

    # 2. Tight SL on BTCUSDT ($100 wallet -> $15 margin, 0.5% SL): capped at 5x global max
    btc_tight = compute_aggressive_demo_sizing(
        symbol="BTCUSDT",
        side="long",
        entry_price=100_000.0,
        stop_loss=99_500.0,  # 0.5% SL
        wallet_usdt=100.0,
        coin_exchange_max_leverage=75,
        mmr=0.004,
    )
    assert 2 <= btc_tight.selected_leverage <= 5
    assert btc_tight.actual_margin_usdt <= 15.0001
    assert btc_tight.estimated_loss_at_sl_usdt <= 5.0001
    assert_stop_before_liquidation("long", 100_000.0, 99_500.0, btc_tight.selected_leverage, max_leverage_limit=5)

    # 3. Wide SL (25% SL on BTCUSDT): 5% loss & pre-liq limits BEAT tier minimum (2x) -> lowers leverage below 2x!
    btc_wide = compute_aggressive_demo_sizing(
        symbol="BTCUSDT",
        side="long",
        entry_price=100_000.0,
        stop_loss=75_000.0,  # 25.0% SL -> safe cap 1x < tier min 2x
        wallet_usdt=100.0,
        coin_exchange_max_leverage=75,
        mmr=0.004,
    )
    assert btc_wide.leverage_lowered_below_tier_min is True
    assert btc_wide.selected_leverage < 2
    assert btc_wide.estimated_loss_at_sl_usdt <= 5.0001
    assert_stop_before_liquidation("long", 100_000.0, 75_000.0, btc_wide.selected_leverage, max_leverage_limit=5)

    # 4. Exchange limit ALWAYS caps leverage (even if BTC tier allows 5x, exchange max 3x caps at 3x!)
    btc_exch_cap = compute_aggressive_demo_sizing(
        symbol="BTCUSDT",
        side="long",
        entry_price=100_000.0,
        stop_loss=99_600.0,
        wallet_usdt=100.0,
        coin_exchange_max_leverage=3,
    )
    assert btc_exch_cap.selected_leverage <= 3

    # 5. Extreme wide SL (40% SL): even at 1x, 15% margin ($15) would lose $6 > $5 -> lowers MARGIN below $15!
    extreme = compute_aggressive_demo_sizing(
        symbol="NEWSMALLUSDT",
        side="long",
        entry_price=1.0,
        stop_loss=0.60,
        wallet_usdt=100.0,
        coin_exchange_max_leverage=15,
    )
    assert extreme.selected_leverage == 1
    assert extreme.margin_lowered_below_target is True
    assert extreme.actual_margin_usdt < 15.0
    assert extreme.estimated_loss_at_sl_usdt <= 5.0001

    # 6. Worst-case summary numbers exact on $100 wallet
    wc = compute_aggressive_worst_case_summary(100.0)
    assert wc["margin_per_trade_usdt"] == 15.0
    assert wc["max_open_trades"] == 5
    assert wc["worst_case_loss_per_trade_usdt"] == 5.0
    assert wc["worst_case_daily_loss_usdt"] == 15.0
    assert wc["worst_case_all_5_sl_hit_usdt"] == 25.0

    # 7. Default in PostgreSQL is standard (Conservative), switching to aggressive_demo REQUIRES confirmation!
    with Session(migrated_db) as sess:
        ts = get_or_create_trading_settings(sess)
        assert ts.preset_name == "conservative"
        assert ts.sizing_profile == "standard"
        assert ts.aggressive_confirmed_at is None

        base_payload = {
            "preset_name": "conservative",
            "sizing_profile": "aggressive_demo",
            "simulated_capital_usdt": 100.0,
            "min_leverage": 1,
            "max_leverage": 3,
            "risk_per_trade_pct": 0.005,
            "daily_loss_limit_pct": 0.02,
            "max_total_open_risk_pct": 0.02,
            "max_open_trades": 5,
            "allowed_direction": "both",
            "coin_whitelist": [],
            "coin_blacklist": [],
            "min_ai_confidence": 0.60,
            "min_expected_net_return_pct": 0.003,
            "sl_atr_multiplier": 2.0,
            "tp_rr_ratio": 2.0,
            "max_hold_bars": 24,
        }
        with pytest.raises(SafetyViolationError, match="confirmation"):
            update_trading_settings(sess, base_payload, confirm_aggressive=False)

        saved, _ = update_trading_settings(sess, base_payload, confirm_aggressive=True)
        assert saved.sizing_profile == "aggressive_demo"
        assert saved.aggressive_confirmed_at is not None


# ---------------------------------------------------------------------------
# C — Live trades: Profit at TP & Loss at SL after fees + Strategy/Conf + Win Rate (>=30 gate)
# ---------------------------------------------------------------------------
def test_c_live_trades_net_tp_sl_and_honest_win_rate_sample_size_gate(migrated_db) -> None:
    proj = compute_tp_sl_net_projections(
        side="long",
        entry_price=100.0,
        qty=1.0,
        margin_used=50.0,
        stop_loss=95.0,
        take_profit=110.0,
    )
    # Gross TP = +$10.00, entry fee = $0.04, exit fee = $0.044 -> net = +$9.916
    assert proj["profit_at_tp_usdt"] == pytest.approx(9.916, abs=0.001)
    assert proj["profit_at_tp_pct"] == pytest.approx(9.916 / 50.0, abs=0.001)
    # Gross SL = -$5.00, entry fee = $0.04, exit fee = $0.038 -> net = -$5.078
    assert proj["loss_at_sl_usdt"] == pytest.approx(-5.078, abs=0.001)
    assert proj["loss_at_sl_pct"] == pytest.approx(-5.078 / 50.0, abs=0.001)

    with Session(migrated_db) as sess:
        # 1. Strategy with only 12 closed trades (< 30) -> MUST show 'not enough data', NEVER invent a figure!
        for i in range(12):
            sess.add(
                Trade(
                    account_env=ACCOUNT_ENV_DEMO,
                    symbol="BTCUSDT",
                    broker="binance_demo_usdtm_futures",
                    market_type=MARKET_TYPE_FUTURES,
                    leverage=2,
                    margin_mode="isolated",
                    side="long",
                    qty=0.01,
                    entry_price=50_000.0,
                    exit_price=50_500.0,
                    stop_loss=49_000.0,
                    pnl=5.0 if i < 9 else -4.0,
                    status="closed",
                    strategy_name="small_sample_strat",
                    closed_at=datetime.now(timezone.utc) - timedelta(hours=i + 1),
                )
            )
        # 2. Strategy with 35 closed trades (21 wins -> 60.0%) -> MUST report 0.6 and n=35!
        for i in range(35):
            sess.add(
                Trade(
                    account_env=ACCOUNT_ENV_DEMO,
                    symbol="ETHUSDT",
                    broker="binance_demo_usdtm_futures",
                    market_type=MARKET_TYPE_FUTURES,
                    leverage=2,
                    margin_mode="isolated",
                    side="long",
                    qty=0.1,
                    entry_price=3_000.0,
                    exit_price=3_050.0,
                    stop_loss=2_900.0,
                    pnl=4.0 if i < 21 else -3.0,
                    status="closed",
                    strategy_name="proven_strat",
                    closed_at=datetime.now(timezone.utc) - timedelta(hours=i + 1),
                )
            )
        # 3. Open live positions for both strategies
        sess.add(
            Trade(
                account_env=ACCOUNT_ENV_DEMO,
                symbol="BTCUSDT",
                broker="binance_demo_usdtm_futures",
                market_type=MARKET_TYPE_FUTURES,
                leverage=3,
                selected_leverage=3,
                margin_mode="isolated",
                side="long",
                qty=0.01,
                entry_price=50_000.0,
                stop_loss=49_000.0,
                take_profit=52_000.0,
                status="open",
                strategy_name="small_sample_strat",
                confidence=0.68,
            )
        )
        sess.add(
            Trade(
                account_env=ACCOUNT_ENV_DEMO,
                symbol="ETHUSDT",
                broker="binance_demo_usdtm_futures",
                market_type=MARKET_TYPE_FUTURES,
                leverage=2,
                selected_leverage=2,
                margin_mode="isolated",
                side="long",
                qty=0.2,
                entry_price=3_000.0,
                stop_loss=2_900.0,
                take_profit=3_200.0,
                status="open",
                strategy_name="proven_strat",
                confidence=0.71,
            )
        )
        sess.commit()

        live = fetch_live_positions(
            sess,
            mark_prices_override={"BTCUSDT": 50_300.0, "ETHUSDT": 3_040.0},
            futures_exchange=_FakeV3DemoExchange([], [], []),
        )
        by_sym = {p["symbol"]: p for p in live}

        btc = by_sym["BTCUSDT"]
        assert btc["strategy_name"] == "small_sample_strat"
        assert btc["model_confidence"] == 0.68
        assert btc["historical_sample_size"] == 12
        assert btc["historical_win_rate"] is None
        assert "not enough data" in btc["historical_win_rate_display"]
        assert btc["profit_at_tp_usdt"] is not None and btc["profit_at_tp_usdt"] > 0
        assert btc["loss_at_sl_usdt"] is not None and btc["loss_at_sl_usdt"] < 0

        eth = by_sym["ETHUSDT"]
        assert eth["strategy_name"] == "proven_strat"
        assert eth["model_confidence"] == 0.71
        assert eth["historical_sample_size"] == 35
        assert eth["historical_win_rate"] == pytest.approx(21 / 35, abs=0.001)
        assert "60.0% (n=35)" == eth["historical_win_rate_display"]
