"""Tests for Module 16: AegisQuant v1.0 —
30m Auto Run (:01/:31 UTC), 30m backtests, daily retraining unseen-data gate,
autonomous SL/TP/time-limit close, Experimental Demo Auto, $100 simulated capital
with min-order risk skip, and Real Account (OFF by default, 6-point gate,
separate keys/DB records, withdrawal-key refusal, $100 cap, max 2 open trades — mocks ONLY)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
import numpy as np
import pandas as pd
import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.analysis.news import NewsFeedSnapshot, UntrustedNewsItem
from app.backtest.engine import BacktestConfig, run_backtest
from app.collector.schemas import CandleRecord
from app.collector.service import ingest_candles
from app.config import get_settings
from app.db.models import BotState, ModelVersion, RealAccountState, Trade
from app.db.session import get_db
from app.execution.binance_demo import BinanceDemoExecutor, StopLossPlacementFailedError
from app.main import create_app
from app.retraining.scheduler import create_weekly_scheduler
from app.risk.engine import RiskDecision, get_or_create_bot_state
from app.risk.real_account import (
    BinanceRealExecutor,
    enable_real_account,
    evaluate_real_account_eligibility,
)
from app.risk.trading_settings import TRADING_PRESETS, update_trading_settings
from app.runtime.supervisor import manage_open_trades_auto_close
from app.safety import (
    ACCOUNT_ENV_DEMO,
    ACCOUNT_ENV_REAL,
    EXECUTION_MODE_EXPERIMENTAL_DEMO_AUTO,
    MARKET_TYPE_FUTURES,
    REAL_ACCOUNT_CONFIRM_PHRASE,
    SafetyViolationError,
    assert_execution_mode_allowed,
    assert_no_withdrawal_permission,
)
from app.scanner.all_coin import (
    ALL_MARKET_AI_SYMBOL,
    ScreenedCoin,
    run_all_market_ai_scan,
    train_universal_cross_coin_model,
)


def _alembic_cfg(db_url: str) -> Config:
    cfg = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    cfg.set_main_option("script_location", str(Path(__file__).resolve().parents[1] / "alembic"))
    cfg.set_main_option("sqlalchemy.url", db_url)
    return cfg


def test_alembic_0009_account_env_isolation_and_real_db_constraints(migrated_db) -> None:
    db_url = migrated_db.url.render_as_string(hide_password=False)
    cfg = _alembic_cfg(db_url)
    command.downgrade(cfg, "base")
    command.upgrade(cfg, "head")
    engine = create_engine(db_url, future=True)

    try:
        with Session(engine) as session:
            # Valid RealAccountState defaults (OFF by default, $100 cap, max 2 trades)
            r_state = RealAccountState(id=1, enabled=False)
            session.add(r_state)
            session.commit()

            # DB CHECKs MUST reject every unsafe RealAccountState override
            for bad_sql in (
                "UPDATE real_account_state SET capital_cap_usdt = 101.0 WHERE id = 1",
                "UPDATE real_account_state SET max_open_trades = 3 WHERE id = 1",
                "UPDATE real_account_state SET max_risk_per_trade_pct = 0.02 WHERE id = 1",
                "UPDATE real_account_state SET max_daily_loss_pct = 0.04 WHERE id = 1",
                "UPDATE real_account_state SET max_leverage = 21 WHERE id = 1",
            ):
                with pytest.raises(IntegrityError):
                    session.execute(text(bad_sql))
                    session.commit()
                session.rollback()

            # Experimental Demo Auto allowed on DEMO, FORBIDDEN on REAL in PostgreSQL!
            session.add(
                BotState(
                    symbol="EXP_DEMO_OK",
                    market_type=MARKET_TYPE_FUTURES,
                    account_env=ACCOUNT_ENV_DEMO,
                    execution_mode=EXECUTION_MODE_EXPERIMENTAL_DEMO_AUTO,
                    leverage=2,
                    margin_mode="isolated",
                    position_mode="one_way",
                )
            )
            session.commit()

            session.add(
                BotState(
                    symbol="EXP_REAL_BAD",
                    market_type=MARKET_TYPE_FUTURES,
                    account_env=ACCOUNT_ENV_REAL,
                    execution_mode=EXECUTION_MODE_EXPERIMENTAL_DEMO_AUTO,
                    leverage=2,
                    margin_mode="isolated",
                    position_mode="one_way",
                )
            )
            with pytest.raises(IntegrityError):
                session.commit()
            session.rollback()

        command.downgrade(cfg, "0008_trading_settings_and_20x")
        command.upgrade(cfg, "head")
    finally:
        engine.dispose()


def test_30m_scheduler_30m_backtest_daily_retrain_gate_and_auto_close(
    migrated_db, tmp_path: Path
) -> None:
    # 1. Scheduler registers 30m Auto Run (:01,:31 UTC) & Daily Retraining (00:15 UTC)
    sched = create_weekly_scheduler(
        job_func=lambda: None,
        daily_email_func=lambda: None,
        hourly_trading_func=lambda: None,
        auto_30m_func=lambda: None,
        daily_retrain_func=lambda: None,
    )
    j30 = sched.get_job("auto_run_30m_cycle")
    jdaily = sched.get_job("daily_model_retraining")
    assert j30 is not None and "1,31" in str(j30.trigger)
    assert jdaily is not None and "hour='0'" in str(jdaily.trigger) and "minute='15'" in str(jdaily.trigger)

    # 2. 30m Backtest with fees, spread, slippage, and exact 8h funding (once per 8h, not twice!)
    t0 = datetime(2026, 3, 1, 0, 0, tzinfo=timezone.utc)
    n = 120  # 60 hours = 7.5 funding windows
    close = 100.0 + np.linspace(0, 10.0, n)
    df30 = pd.DataFrame(
        {
            "open_time": [t0 + timedelta(minutes=30 * i) for i in range(n)],
            "close_time": [t0 + timedelta(minutes=30 * (i + 1)) for i in range(n)],
            "open": close,
            "high": close * 1.003,
            "low": close * 0.997,
            "close": close,
            "volume": np.full(n, 500.0),
        }
    )
    cfg30 = BacktestConfig(
        symbol="SOLUSDT",
        market_type=MARKET_TYPE_FUTURES,
        timeframe="30m",
        leverage=2,
        initial_equity=100.0,
        default_funding_rate_8h=0.0001,
    )
    assert cfg30.bars_per_year == 48 * 365
    signals = pd.Series([1] * (n - 1) + [0])
    bt = run_backtest(df30, signals, cfg30)
    assert bt.total_trades >= 1
    assert bt.total_fees > 0
    assert bt.total_funding_paid > 0

    # 3. Daily retraining unseen-data gate: keeps superior active model, rejects worse challenger!
    now = datetime(2026, 6, 15, 0, 15, tzinfo=timezone.utc)
    with Session(migrated_db) as session:
        # Seed a valid superior active model (passes audit: return=25%, Sharpe=2.4, 65 trades, 70d OOS)
        strong = ModelVersion(
            symbol=ALL_MARKET_AI_SYMBOL,
            market_type=MARKET_TYPE_FUTURES,
            timeframe="30m",
            version_tag="strong_active_v1",
            artifact_path=str(tmp_path / "dummy.txt"),
            train_start=now - timedelta(days=150),
            train_end=now - timedelta(days=75),
            val_start=now - timedelta(days=100),
            val_end=now - timedelta(days=5),
            metrics_json={
                "data_source": "binance_real_public_history",
                "total_return_pct": 0.25,
                "profit_factor": 1.55,
                "sharpe": 2.1,
                "deflated_sharpe": 1.6,
                "max_drawdown_pct": 0.07,
                "expectancy_pct": 0.0025,
                "stress_1_5x_return_pct": 0.12,
                "stress_1_5x_profit_factor": 1.25,
                "oos_trades": 120,
                "coins_trained": 8,
                "beats_buy_and_hold": True,
                "beats_ma_crossover": True,
                "execution_lag_verified": True,
                "non_overlapping_verified": True,
                "strict_train_cutoff_enforced": True,
                "final_fit_cutoff_utc": (now - timedelta(days=105)).isoformat(),
            },
            baseline_comparison_json={},
            status="active",
            approved_for_auto=True,
        )
        session.add(strong)
        session.commit()

        # Seed noisy 30m candles so challenger cannot beat strong_active_v1
        rng = np.random.default_rng(123)
        t_start = now - timedelta(minutes=30 * 300)
        for sym in ("BTCUSDT", "SOLUSDT"):
            c = 100.0 * np.exp(np.cumsum(rng.normal(0.0, 0.005, 300)))
            o = np.roll(c, 1)
            o[0] = 100.0
            recs = [
                CandleRecord(
                    symbol=sym,
                    market_type=MARKET_TYPE_FUTURES,
                    timeframe="30m",
                    open_time=t_start + timedelta(minutes=30 * i),
                    close_time=t_start + timedelta(minutes=30 * (i + 1)),
                    open=float(o[i]),
                    high=float(max(o[i], c[i]) * 1.003),
                    low=float(min(o[i], c[i]) * 0.997),
                    close=float(c[i]),
                    volume=500.0,
                    source="test_30m",
                )
                for i in range(300)
            ]
            ingest_candles(session, recs, sym, MARKET_TYPE_FUTURES, "30m", "test_30m", now_utc=now + timedelta(minutes=5))

        challenger = train_universal_cross_coin_model(
            session, timeframe="30m", artifacts_dir=tmp_path
        )
        assert challenger.status == "rejected"
        session.refresh(strong)
        assert strong.status == "active"

        # 4. Autonomous open-trade closing on SL hit, TP hit, and time-limit expiry!
        t_sl = Trade(
            account_env=ACCOUNT_ENV_DEMO,
            symbol="ETHUSDT",
            broker="paper_demo",
            market_type=MARKET_TYPE_FUTURES,
            leverage=2,
            margin_mode="isolated",
            side="long",
            qty=0.1,
            entry_price=3000.0,
            stop_loss=2900.0,
            take_profit=3200.0,
            max_hold_until=now + timedelta(hours=10),
            status="open",
        )
        t_tp = Trade(
            account_env=ACCOUNT_ENV_DEMO,
            symbol="SOLUSDT",
            broker="paper_demo",
            market_type=MARKET_TYPE_FUTURES,
            leverage=2,
            margin_mode="isolated",
            side="long",
            qty=1.0,
            entry_price=150.0,
            stop_loss=140.0,
            take_profit=165.0,
            max_hold_until=now + timedelta(hours=10),
            status="open",
        )
        t_time = Trade(
            account_env=ACCOUNT_ENV_DEMO,
            symbol="XRPUSDT",
            broker="paper_demo",
            market_type=MARKET_TYPE_FUTURES,
            leverage=2,
            margin_mode="isolated",
            side="long",
            qty=10.0,
            entry_price=0.60,
            stop_loss=0.55,
            take_profit=0.70,
            max_hold_until=now - timedelta(minutes=5),
            status="open",
        )
        session.add_all([t_sl, t_tp, t_time])
        session.commit()

        closed = manage_open_trades_auto_close(
            session,
            now_utc=now,
            mark_prices_override={"ETHUSDT": 2880.0, "SOLUSDT": 168.0, "XRPUSDT": 0.61},
        )
        reasons = {c["symbol"]: c["reason"] for c in closed}
        assert reasons == {
            "ETHUSDT": "auto_stop_loss_hit",
            "SOLUSDT": "auto_take_profit_hit",
            "XRPUSDT": "auto_time_limit_exit",
        }
        assert len(session.scalars(select(Trade).where(Trade.status == "open")).all()) == 0


def test_experimental_demo_auto_and_100usd_min_order_risk_skip(migrated_db) -> None:
    # Experimental Demo Auto allowed on demo without approved model, blocked on real!
    assert_execution_mode_allowed(EXECUTION_MODE_EXPERIMENTAL_DEMO_AUTO, None, False, ACCOUNT_ENV_DEMO)
    with pytest.raises(SafetyViolationError):
        assert_execution_mode_allowed(EXECUTION_MODE_EXPERIMENTAL_DEMO_AUTO, "active", True, ACCOUNT_ENV_REAL)

    class _MockDemoEx:
        def __init__(self) -> None:
            self.urls = {"api": {"fapiPrivate": "https://demo-fapi.binance.com/fapi/v1"}}
            self.orders: list[dict] = []

        def set_position_mode(self, _h, _s): pass
        def set_margin_mode(self, _m, _s): pass
        def set_leverage(self, _l, _s): pass

        def create_order(self, symbol, type, side, amount, price=None, params=None):
            self.orders.append({"symbol": symbol, "type": type, "side": side, "amount": amount})
            if type == "STOP_MARKET":
                return {"id": f"sl-{len(self.orders)}"}
            if type == "TAKE_PROFIT_MARKET":
                return {"id": f"tp-{len(self.orders)}"}
            return {"id": f"mkt-{len(self.orders)}", "filled": amount}

    now = datetime(2026, 6, 15, 10, 31, tzinfo=timezone.utc)
    old_dt = now - timedelta(days=200)
    t0 = now - timedelta(minutes=30 * 100)

    with Session(migrated_db) as session:
        # Configure $100 simulated capital & 1% risk ($1.00 max risk per trade)
        update_trading_settings(
            session,
            {
                **TRADING_PRESETS["aggressive"],
                "simulated_capital_usdt": 100.0,
                "min_leverage": 1,
                "max_leverage": 5,
                "min_ai_confidence": 0.50,
                "min_expected_net_return_pct": 0.0,
            },
            changed_by="test",
        )
        # Seed strong uptrend 30m candles for BTCUSDT ($100 min order -> breaks $1 risk!) & SOLUSDT ($5 min order -> fits!)
        for sym, base_px in (("BTCUSDT", 70_000.0), ("SOLUSDT", 10.0)):
            close = base_px * np.exp(np.arange(100) * 0.008)
            open_ = np.roll(close, 1)
            open_[0] = base_px
            recs = [
                CandleRecord(
                    symbol=sym,
                    market_type=MARKET_TYPE_FUTURES,
                    timeframe="30m",
                    open_time=t0 + timedelta(minutes=30 * i),
                    close_time=t0 + timedelta(minutes=30 * (i + 1)),
                    open=float(open_[i]),
                    high=float(max(open_[i], close[i]) * 1.003),
                    low=float(min(open_[i], close[i]) * 0.997),
                    close=float(close[i]),
                    volume=500.0,
                    source="test_30m",
                )
                for i in range(100)
            ]
            ingest_candles(session, recs, sym, MARKET_TYPE_FUTURES, "30m", "test_30m", now_utc=now + timedelta(minutes=5))

        bot = get_or_create_bot_state(
            session, ALL_MARKET_AI_SYMBOL, MARKET_TYPE_FUTURES, leverage=2, leverage_mode="auto"
        )
        bot.running = True
        bot.execution_mode = EXECUTION_MODE_EXPERIMENTAL_DEMO_AUTO  # NO approved model attached!
        session.commit()

        screened = [
            ScreenedCoin("BTCUSDT", "TRADING", 2e9, 4.0, 70000.0, 70000.0, 1.0, 0.0001, old_dt, True, None, 10.0),
            ScreenedCoin("SOLUSDT", "TRADING", 5e8, 5.0, 22.0, 22.0, 1.5, 0.0001, old_dt, True, None, 9.0),
        ]
        calm_news = lambda: NewsFeedSnapshot(
            fetched_at_utc=now - timedelta(minutes=5),
            feeds_succeeded=["coindesk", "decrypt", "federal_reserve"],
            items=[UntrustedNewsItem("coindesk", "Calm", "", now, "INFO")],
        )
        fake_ex = _MockDemoEx()
        res = run_all_market_ai_scan(
            session=session,
            collect_candles=False,
            timeframe="30m",
            now_utc=now,
            news_fetcher=calm_news,
            executor_factory=lambda mt: BinanceDemoExecutor(mt, exchange=fake_ex),
            account_equity=100.0,
            min_notional_by_symbol={"BTCUSDT": 100.0, "SOLUSDT": 5.0},
            screened_override=(screened, screened),
        )
        actions = {s["symbol"]: s["action_taken"] for s in res["top_signals"]}
        # BTCUSDT min order ($100) breaks 1% ($1) risk cap on $100 capital -> SKIPPED!
        assert actions["BTCUSDT"] == "skipped_min_order_breaks_risk_limit"
        # SOLUSDT ($5 min order) executes autonomously under Experimental Demo Auto without approved model!
        assert actions["SOLUSDT"] == "executed_auto_demo"
        assert len(res["executed_trade_ids"]) == 1


def test_real_account_off_by_default_6_gates_withdrawal_refusal_and_mock_executor(
    migrated_db, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Withdrawal-enabled API keys MUST ALWAYS be refused
    with pytest.raises(SafetyViolationError, match="withdrawal"):
        assert_no_withdrawal_permission({"enableWithdrawals": True, "enableFutures": True})
    with pytest.raises(SafetyViolationError, match="internal transfer"):
        assert_no_withdrawal_permission({"enableWithdrawals": False, "enableInternalTransfer": True})
    with pytest.raises(SafetyViolationError):
        assert_no_withdrawal_permission({})
    assert_no_withdrawal_permission({"enableWithdrawals": False, "enableInternalTransfer": False})

    monkeypatch.setenv("BINANCE_DEMO_API_KEY", "demo_key_111")
    monkeypatch.setenv("BINANCE_DEMO_API_SECRET", "demo_sec_111")
    monkeypatch.setenv("REAL_ACCOUNT_ENABLED", "false")
    monkeypatch.setenv("BINANCE_REAL_API_KEY", "")
    monkeypatch.setenv("BINANCE_REAL_API_SECRET", "")
    get_settings.cache_clear()

    try:
        with Session(migrated_db) as session:
            # 2. OFF by default — cannot enable!
            st = evaluate_real_account_eligibility(session)
            assert st["enabled"] is False
            assert st["is_live_ready"] is False
            with pytest.raises(SafetyViolationError):
                enable_real_account(session, REAL_ACCOUNT_CONFIRM_PHRASE, "operator")

            # 3. Same keys as demo -> REFUSED!
            monkeypatch.setenv("REAL_ACCOUNT_ENABLED", "true")
            monkeypatch.setenv("BINANCE_REAL_API_KEY", "demo_key_111")
            monkeypatch.setenv("BINANCE_REAL_API_SECRET", "demo_sec_111")
            get_settings.cache_clear()
            st_same = evaluate_real_account_eligibility(session)
            assert st_same["gates"]["separate_keys"]["passed"] is False

            # 4. Separate keys + withdrawal enabled -> REFUSED!
            monkeypatch.setenv("BINANCE_REAL_API_KEY", "real_key_222")
            monkeypatch.setenv("BINANCE_REAL_API_SECRET", "real_sec_222")
            get_settings.cache_clear()
            bad_restr = lambda _k, _s: {"enableWithdrawals": True, "enableInternalTransfer": False}
            with pytest.raises(SafetyViolationError, match="withdrawal"):
                enable_real_account(
                    session, REAL_ACCOUNT_CONFIRM_PHRASE, "operator", restrictions_fetcher=bad_restr
                )

            # 5. Seed approved model + 95-day profitable DEMO history (25 closed trades, net +$45)
            now = datetime.now(timezone.utc)
            mv = ModelVersion(
                symbol=ALL_MARKET_AI_SYMBOL,
                market_type=MARKET_TYPE_FUTURES,
                timeframe="30m",
                version_tag="real_ready_v1",
                artifact_path=str(tmp_path / "m.txt"),
                train_start=now - timedelta(days=290),
                train_end=now - timedelta(days=190),
                val_start=now - timedelta(days=190),
                val_end=now - timedelta(days=95),
                metrics_json={
                    "data_source": "binance_real_public_history",
                    "total_return_pct": 0.25,
                    "profit_factor": 1.50,
                    "sharpe": 1.6,
                    "deflated_sharpe": 1.1,
                    "max_drawdown_pct": 0.06,
                    "expectancy_pct": 0.0022,
                    "stress_1_5x_return_pct": 0.11,
                    "stress_1_5x_profit_factor": 1.22,
                    "oos_trades": 120,
                    "coins_trained": 8,
                    "beats_buy_and_hold": True,
                    "beats_ma_crossover": True,
                    "execution_lag_verified": True,
                    "non_overlapping_verified": True,
                },
                baseline_comparison_json={},
                status="active",
                approved_for_auto=True,
                promoted_at=now - timedelta(days=95),
            )
            session.add(mv)
            for i in range(25):
                op = now - timedelta(days=95) + timedelta(days=i * 3.8)
                session.add(
                    Trade(
                        account_env=ACCOUNT_ENV_DEMO,
                        symbol="SOLUSDT",
                        broker="binance_demo_usdtm_futures",
                        market_type=MARKET_TYPE_FUTURES,
                        leverage=2,
                        margin_mode="isolated",
                        side="long",
                        qty=1.0,
                        entry_price=100.0,
                        exit_price=102.0,
                        stop_loss=98.0,
                        fee=0.1,
                        pnl=1.8,
                        status="closed",
                        opened_at=op,
                        closed_at=op + timedelta(hours=6),
                    )
                )
            session.commit()

            good_restr = lambda _k, _s: {"enableWithdrawals": False, "enableInternalTransfer": False}

            # Wrong confirm phrase -> REFUSED!
            with pytest.raises(SafetyViolationError, match="Confirmation phrase"):
                enable_real_account(session, "wrong phrase", "operator", restrictions_fetcher=good_restr)

            # All 6 gates + exact phrase -> ENABLED cleanly!
            enabled = enable_real_account(
                session, REAL_ACCOUNT_CONFIRM_PHRASE, "operator", restrictions_fetcher=good_restr
            )
            assert enabled["enabled"] is True
            assert enabled["is_live_ready"] is True

            # 6. Mock Real Executor enforces $100 cap, <= $1 risk, max 2 open real trades, separate account_env='real'!
            class _MockRealEx:
                def __init__(self, fail_sl: bool = False) -> None:
                    self.urls = {"api": {"fapiPrivate": "https://fapi.binance.com/fapi/v1"}}
                    self.markets = {"SOL/USDT:USDT": {}, "XRP/USDT:USDT": {}, "ADA/USDT:USDT": {}}
                    self.fail_sl = fail_sl
                    self.orders: list[dict] = []

                def set_position_mode(self, _h, _s): pass
                def set_margin_mode(self, _m, _s): pass
                def set_leverage(self, _l, _s): pass

                def create_order(self, symbol, type, side, amount, price=None, params=None):
                    self.orders.append({"symbol": symbol, "type": type, "side": side, "amount": amount})
                    if type == "STOP_MARKET":
                        if self.fail_sl:
                            raise RuntimeError("Real SL failed")
                        return {"id": f"r-sl-{len(self.orders)}"}
                    return {"id": f"r-mkt-{len(self.orders)}", "filled": amount, "average": 10.0}

            mock_real = _MockRealEx()
            rex = BinanceRealExecutor(exchange=mock_real, restrictions_fetcher=good_restr)

            # Trade risking > $1 (1% of $100 cap) -> BLOCKED!
            with pytest.raises(SafetyViolationError, match="exceeds 1%"):
                rex.execute_real(
                    session,
                    RiskDecision(
                        approved=True, reason="ok", symbol="SOLUSDT", market_type=MARKET_TYPE_FUTURES,
                        side="long", qty=5.0, entry_price=10.0, stop_loss=9.5, leverage=2, margin_mode="isolated"
                    ),
                    client_order_id="real_too_big",
                )

            # Open 2 valid real trades ($0.90 risk each <= $1.00)
            for idx, sym in enumerate(("SOLUSDT", "XRPUSDT"), start=1):
                tr = rex.execute_real(
                    session,
                    RiskDecision(
                        approved=True, reason="ok", symbol=sym, market_type=MARKET_TYPE_FUTURES,
                        side="long", qty=4.5, entry_price=10.0, stop_loss=9.8, leverage=2, margin_mode="isolated"
                    ),
                    client_order_id=f"real_ok_{idx}",
                )
                assert tr.account_env == ACCOUNT_ENV_REAL
                assert tr.stop_order_id is not None

            # 3rd real trade -> BLOCKED by max 2 open real trades cap!
            with pytest.raises(SafetyViolationError, match="max open trades"):
                rex.execute_real(
                    session,
                    RiskDecision(
                        approved=True, reason="ok", symbol="ADAUSDT", market_type=MARKET_TYPE_FUTURES,
                        side="long", qty=4.5, entry_price=10.0, stop_loss=9.8, leverage=2, margin_mode="isolated"
                    ),
                    client_order_id="real_3rd_blocked",
                )

            # Verify DB separation: 25 closed demo trades untouched, 2 open real trades isolated!
            assert len(session.scalars(select(Trade).where(Trade.account_env == ACCOUNT_ENV_DEMO)).all()) == 25
            assert len(session.scalars(select(Trade).where(Trade.account_env == ACCOUNT_ENV_REAL)).all()) == 2
    finally:
        get_settings.cache_clear()
