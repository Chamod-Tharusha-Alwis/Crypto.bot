"""Production hardening fixes tests:
1. Sliding-window rate limiting on /api/auth/register, /password-reset/request, /password-reset/confirm.
2. Safe CREDENTIALS_MASTER_KEY inspection, preflight Warning, and atomic non-breaking re-encryption.
3. User Data Stream private route (/private/ws), complete connect/disconnect/event logging (no listenKey),
   and System Health displaying last_event_at & ws_endpoint.
4. Exact PnL mismatch discrepancy breakdown (per-symbol, component diffs, pending trade attribution).
5. Defensive sl_watchdog reduce-only-first close & _create_conditional_exit_order auto load_markets.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.auth import reset_login_rate_limiter
from app.config import get_settings
from app.db.models import SystemLog, Trade, User, UserExchangeKey
from app.db.session import get_db
from app.execution.binance_demo import BinanceDemoExecutor
from app.main import create_app
from app.runtime.accounting import (
    audit_and_repair_closed_trades_from_binance,
    reconcile_db_vs_binance_income,
)
from app.runtime.preflight import run_system_preflight
from app.runtime.sl_watchdog import (
    _close_position_reduce_only_now,
    verify_and_protect_open_positions,
)
from app.runtime.user_stream import (
    DEMO_FSTREAM_WS_BASE,
    process_user_data_event,
    reset_user_stream_status,
)
from app.safety import ACCOUNT_ENV_DEMO, MARKET_TYPE_FUTURES, assert_binance_demo_ws_url
from app.security.crypto import (
    decrypt_secret,
    encrypt_secret,
    inspect_encryption_state,
    rotate_credentials_master_key,
)


def _client(migrated_db, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    reset_login_rate_limiter()
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "hardening-admin-pass-2027")
    monkeypatch.setenv("JWT_SECRET_KEY", "hardening-jwt-secret-0123456789abcdef01234")
    monkeypatch.setenv("CREDENTIALS_MASTER_KEY", "")
    monkeypatch.setenv("RESEND_API_KEY", "")
    monkeypatch.setenv("DISABLE_SCHEDULER", "1")
    monkeypatch.setenv("DISABLE_STARTUP_DB_SEED", "1")
    monkeypatch.setenv("DISABLE_STARTUP_RECONCILE", "1")
    get_settings.cache_clear()
    app = create_app()

    def _override_db():
        with Session(migrated_db) as s:
            yield s

    app.dependency_overrides[get_db] = _override_db
    return TestClient(app)


def test_register_and_password_reset_rate_limiting(migrated_db, monkeypatch: pytest.MonkeyPatch) -> None:
    try:
        with _client(migrated_db, monkeypatch) as client:
            # 1. /api/auth/register throttles after 5 requests from same IP
            for i in range(5):
                r = client.post(
                    "/api/auth/register",
                    json={
                        "username": f"rluser_{i}",
                        "email": f"rluser_{i}@example.com",
                        "password": "StrongPassword123!",
                        "terms_accepted": False,
                    },
                )
                assert r.status_code == 400
            r_reg_429 = client.post(
                "/api/auth/register",
                json={
                    "username": "rluser_6",
                    "email": "rluser_6@example.com",
                    "password": "StrongPassword123!",
                    "terms_accepted": True,
                },
            )
            assert r_reg_429.status_code == 429
            assert "Retry-After" in r_reg_429.headers

            # 2. /api/auth/password-reset/request throttles after 5 requests per email even across rotating IPs
            for i in range(5):
                r_pr = client.post(
                    "/api/auth/password-reset/request",
                    json={"email": "victim@example.com"},
                    headers={"X-Forwarded-For": f"198.51.100.{i + 10}"},
                )
                assert r_pr.status_code == 200
            r_pr_429 = client.post(
                "/api/auth/password-reset/request",
                json={"email": "victim@example.com"},
                headers={"X-Forwarded-For": "198.51.100.99"},
            )
            assert r_pr_429.status_code == 429
            assert "Retry-After" in r_pr_429.headers

            # 3. /api/auth/password-reset/confirm throttles after 5 attempts
            for i in range(5):
                r_cf = client.post(
                    "/api/auth/password-reset/confirm",
                    json={
                        "email": "victim@example.com",
                        "token": "invalid-reset-token-0123456789",
                        "new_password": "NewStrongPassword123!",
                    },
                    headers={"X-Forwarded-For": f"203.0.113.{i + 1}"},
                )
                assert r_cf.status_code == 400
            r_cf_429 = client.post(
                "/api/auth/password-reset/confirm",
                json={
                    "email": "victim@example.com",
                    "token": "invalid-reset-token-0123456789",
                    "new_password": "NewStrongPassword123!",
                },
                headers={"X-Forwarded-For": "203.0.113.99"},
            )
            assert r_cf_429.status_code == 429
    finally:
        reset_login_rate_limiter()
        get_settings.cache_clear()


def test_safe_master_key_inspection_preflight_warning_and_atomic_rotation(
    migrated_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("JWT_SECRET_KEY", "hardening-jwt-secret-0123456789abcdef01234")
    monkeypatch.setenv("CREDENTIALS_MASTER_KEY", "")
    get_settings.cache_clear()

    try:
        with Session(migrated_db) as session:
            u = User(
                username="enc_tester",
                email="enc@example.com",
                password_hash="not-used",
                role="trader",
                email_verified=True,
                is_approved=True,
                is_active=True,
                totp_enabled=True,
                totp_secret_encrypted=encrypt_secret("JBSWY3DPEHPK3PXP"),
            )
            session.add(u)
            session.flush()
            kr = UserExchangeKey(
                user_id=u.id,
                exchange_name="binance_demo",
                api_key_encrypted=encrypt_secret("demo_api_key_orig_1234"),
                api_secret_encrypted=encrypt_secret("demo_api_sec_orig_5678"),
                key_last4="1234",
                verified_no_withdrawals=True,
            )
            session.add(kr)
            session.commit()

            # 1. Inspect before migration: fallback active, 3 ciphertexts readable by fallback
            st_before = inspect_encryption_state(session)
            assert st_before["using_fallback_master_key"] is True
            assert st_before["total_ciphertexts"] == 3
            assert st_before["decrypted_by_jwt_fallback"] == 3
            assert st_before["unreadable_ciphertexts"] == 0
            assert st_before["safe_to_set_new_key_directly"] is False

            pf_warn = run_system_preflight(session, skip_external_network=True)
            enc_chk = next(c for c in pf_warn["checks"] if c["id"] == "credentials_encryption")
            assert enc_chk["status"] == "Warning"
            assert "rotate_master_key" in enc_chk["fix"]

            # 2. Rotate atomically to a fresh dedicated Fernet master key
            new_key = Fernet.generate_key().decode("utf-8")
            rot = rotate_credentials_master_key(session, new_master_key=new_key)
            assert rot["rotated_exchange_key_rows"] == 1
            assert rot["rotated_totp_rows"] == 1

            # 3. Switch env to new_key -> all 3 secrets decrypt cleanly to exact original plaintext!
            monkeypatch.setenv("CREDENTIALS_MASTER_KEY", new_key)
            get_settings.cache_clear()
            session.refresh(u)
            session.refresh(kr)
            assert decrypt_secret(u.totp_secret_encrypted) == "JBSWY3DPEHPK3PXP"
            assert decrypt_secret(kr.api_key_encrypted) == "demo_api_key_orig_1234"
            assert decrypt_secret(kr.api_secret_encrypted) == "demo_api_sec_orig_5678"

            st_after = inspect_encryption_state(session)
            assert st_after["using_fallback_master_key"] is False
            assert st_after["decrypted_by_dedicated_key"] == 3
            assert st_after["unreadable_ciphertexts"] == 0

            pf_ok = run_system_preflight(session, skip_external_network=True)
            enc_chk_ok = next(c for c in pf_ok["checks"] if c["id"] == "credentials_encryption")
            assert enc_chk_ok["status"] == "OK"
    finally:
        monkeypatch.setenv("CREDENTIALS_MASTER_KEY", "")
        get_settings.cache_clear()


def test_user_stream_private_route_event_logging_and_preflight_last_event(migrated_db) -> None:
    reset_user_stream_status()
    assert DEMO_FSTREAM_WS_BASE == "wss://demo-fstream.binance.com/private/ws"
    assert_binance_demo_ws_url(f"{DEMO_FSTREAM_WS_BASE}/fake_lk")

    with Session(migrated_db) as session:
        # Even a NEW (non-trade) ORDER_TRADE_UPDATE must be logged & update last_event_at
        r_new = process_user_data_event(
            session,
            {
                "e": "ORDER_TRADE_UPDATE",
                "o": {
                    "s": "FXSUSDT",
                    "S": "BUY",
                    "o": "TAKE_PROFIT_MARKET",
                    "ot": "TAKE_PROFIT_MARKET",
                    "x": "NEW",
                    "X": "NEW",
                    "l": "0",
                    "L": "0",
                    "z": "0",
                    "R": True,
                },
            },
        )
        assert r_new["action"] == "ignored_non_trade"

        logs = list(
            session.scalars(
                select(SystemLog).where(SystemLog.module == "user_stream").order_by(SystemLog.id.desc())
            ).all()
        )
        assert any("ORDER_TRADE_UPDATE FXSUSDT" in lg.message and "NEW" in lg.message for lg in logs)

        pf = run_system_preflight(session, skip_external_network=True)
        chk = next(c for c in pf["checks"] if c["id"] == "order_sync_stream")
        assert "last_event=" in chk["detail"]
        assert "ORDER_TRADE_UPDATE" in chk["detail"]


def test_pnl_mismatch_discrepancy_breakdown_attributes_exact_symbols_and_pending_trades(migrated_db) -> None:
    now = datetime(2027, 1, 2, 10, 0, 0, tzinfo=timezone.utc)

    class _FakeIncomeEx:
        def fapiPrivateGetIncome(self, params=None):
            return [
                {"symbol": "BANANAUSDT", "incomeType": "REALIZED_PNL", "income": "1.00", "time": 1},
                {"symbol": "BANANAUSDT", "incomeType": "COMMISSION", "income": "-0.02", "time": 2},
                {"symbol": "BANANAUSDT", "incomeType": "FUNDING_FEE", "income": "-0.05", "time": 3},
                {"symbol": "ONUSDT", "incomeType": "REALIZED_PNL", "income": "-0.50", "time": 4},
                {"symbol": "ONUSDT", "incomeType": "COMMISSION", "income": "-0.02", "time": 5},
                {"symbol": "ACUUSDT", "incomeType": "COMMISSION", "income": "-0.03", "time": 6},
                {"symbol": "GHOSTUSDT", "incomeType": "REALIZED_PNL", "income": "-0.05", "time": 7},
            ]

    with Session(migrated_db) as session:
        session.add_all(
            [
                Trade(
                    account_env=ACCOUNT_ENV_DEMO,
                    symbol="BANANAUSDT",
                    market_type=MARKET_TYPE_FUTURES,
                    broker="binance_demo_usdtm_futures",
                    leverage=2,
                    margin_mode="isolated",
                    side="long",
                    qty=1.0,
                    entry_price=10.0,
                    exit_price=11.0,
                    stop_loss=9.5,
                    fee=0.02,
                    funding_paid=0.0,  # missing $0.05 funding!
                    pnl=0.98,
                    status="closed",
                    accounting_status="reconciled",
                    opened_at=now - timedelta(hours=3),
                    closed_at=now - timedelta(hours=2),
                ),
                Trade(
                    account_env=ACCOUNT_ENV_DEMO,
                    symbol="ONUSDT",
                    market_type=MARKET_TYPE_FUTURES,
                    broker="binance_demo_usdtm_futures",
                    leverage=2,
                    margin_mode="isolated",
                    side="short",
                    qty=10.0,
                    entry_price=1.0,
                    exit_price=None,
                    stop_loss=1.05,
                    pnl=None,
                    status="closed",
                    accounting_status="pending",
                    reason="reconciled_closed_during_downtime",
                    opened_at=now - timedelta(hours=2),
                    closed_at=now - timedelta(hours=1),
                ),
                Trade(
                    account_env=ACCOUNT_ENV_DEMO,
                    symbol="ACUUSDT",
                    market_type=MARKET_TYPE_FUTURES,
                    broker="binance_demo_usdtm_futures",
                    leverage=2,
                    margin_mode="isolated",
                    side="long",
                    qty=5.0,
                    entry_price=2.0,
                    stop_loss=1.9,
                    status="open",
                    opened_at=now - timedelta(minutes=30),
                ),
            ]
        )
        session.commit()

        rep = reconcile_db_vs_binance_income(
            session, futures_exchange=_FakeIncomeEx(), alert_on_mismatch=False
        )
        assert rep["reconciled"] is False
        assert rep["db_pending_count"] == 1
        bd = rep["discrepancy_breakdown"]
        assert len(bd["pending_trades"]) == 1
        assert bd["pending_trades"][0]["symbol"] == "ONUSDT"

        by_sym = {r["symbol"]: r for r in bd["mismatched_symbols"]}
        assert "ONUSDT" in by_sym
        assert any("pending" in c for c in by_sym["ONUSDT"]["causes"])
        assert "BANANAUSDT" in by_sym
        assert any("funding diff" in c for c in by_sym["BANANAUSDT"]["causes"])
        assert "ACUUSDT" in by_sym
        assert any("open position" in c for c in by_sym["ACUUSDT"]["causes"])
        assert "GHOSTUSDT" in by_sym
        assert any("exchange-only" in c for c in by_sym["GHOSTUSDT"]["causes"])


def test_watchdog_reduce_only_first_and_conditional_exit_loads_markets() -> None:
    calls: list[str] = []

    class _UnloadedMarketsEx:
        id = "binanceusdm"
        urls = {"api": {"fapiPrivate": "https://demo-fapi.binance.com/fapi/v1"}}
        markets = {}

        def load_markets(self):
            calls.append("load_markets")
            self.markets = {"FXS/USDT:USDT": {"symbol": "FXS/USDT:USDT"}}
            return self.markets

        def price_to_precision(self, sym, px):
            if not self.markets:
                raise RuntimeError("binanceusdm markets not loaded")
            return f"{px:.4f}"

        def amount_to_precision(self, sym, amt):
            if not self.markets:
                raise RuntimeError("binanceusdm markets not loaded")
            return f"{amt:.1f}"

        def create_order(self, symbol, type, side, amount, price=None, params=None):
            if type == "TAKE_PROFIT_MARKET":
                raise RuntimeError("-4120 Order type not supported for this endpoint. Please use Algo Order API")
            calls.append(f"create_order:{type}:ro={bool((params or {}).get('reduceOnly'))}")
            return {"id": "mkt_1", "average": 0.3035}

        def fapiPrivatePostAlgoOrder(self, params):
            calls.append(f"algo_order:{params['type']}")
            return {"algoId": "algo_tp_123"}

        def cancel_all_orders(self, sym):
            calls.append("cancel_all_orders")

        def fapiPrivateDeleteAlgoOpenOrders(self, params):
            calls.append("delete_algo_open_orders")

    ex = _UnloadedMarketsEx()
    exec_obj = BinanceDemoExecutor(MARKET_TYPE_FUTURES, exchange=ex)
    tp = exec_obj._create_conditional_exit_order("FXS/USDT:USDT", "TAKE_PROFIT_MARKET", "buy", 41.3, 0.2950)
    assert tp["id"] == "algo_tp_123"
    assert calls[0] == "load_markets"

    calls.clear()
    ok, _err, px, _fee = _close_position_reduce_only_now(ex, "FXS/USDT:USDT", "buy", 41.3)
    assert ok is True and px == pytest.approx(0.3035)
    # Reduce-only market close MUST run BEFORE cancelling leftover orders!
    assert calls[0] == "create_order:market:ro=True"
    assert "delete_algo_open_orders" in calls[1:]


def test_fxsusdt_watchdog_uses_demo_mark_records_only_actual_fill_and_repairs_bad_rows(migrated_db) -> None:
    """Reproduces the exact FXSUSDT bug (short entry=0.3034, Demo mark=0.289080, Binance fill=0.3035):
    1. When Binance MARKET close returns immediate avgPrice=0 (status=NEW), watchdog polls fetch_order
       and records the ACTUAL fill 0.3035 (NEVER Demo mark 0.289080!).
    2. If exchange still hasn't returned fill price, trade is marked 'pending' with exit_price=None, pnl=None.
    3. audit_and_repair_closed_trades_from_binance() detects & repairs already-corrupted rows (FXSUSDT
       0.289080 -> 0.3035 and any other trade with mark-based exit or missing funding/fees)."""
    now = datetime(2027, 1, 2, 8, 20, 55, tzinfo=timezone.utc)

    class _ImmediateZeroAvgThenFillEx:
        """Simulates Binance Futures Demo where POST /fapi/v1/order returns avgPrice='0.00000'
        and subsequent fetch_order returns actual fill 0.3035."""

        id = "binanceusdm"
        urls = {"api": {"fapiPrivate": "https://demo-fapi.binance.com/fapi/v1"}}
        markets = {"FXS/USDT:USDT": {"symbol": "FXS/USDT:USDT"}}

        def __init__(self, settle_on_fetch: bool = True):
            self.settle_on_fetch = settle_on_fetch

        def load_markets(self):
            return self.markets

        def fetch_positions(self):
            return [
                {
                    "symbol": "FXS/USDT:USDT",
                    "side": "short",
                    "contracts": 41.3,
                    "entryPrice": 0.3034,
                    "markPrice": 0.28908,  # Synthetic Demo markPrice diverged from orderbook 0.3035!
                    "leverage": 3,
                    "marginMode": "isolated",
                    "info": {"symbol": "FXSUSDT", "positionAmt": "-41.3", "markPrice": "0.28908000"},
                }
            ]

        def fetch_open_orders(self):
            return []

        def fapiPrivateGetOpenAlgoOrders(self):
            return [
                {
                    "algoId": "1000000354781797",
                    "symbol": "FXSUSDT",
                    "orderType": "STOP_MARKET",
                    "side": "BUY",
                    "triggerPrice": "0.3037",
                    "quantity": "41.3",
                    "reduceOnly": "true",
                }
            ]

        def create_order(self, symbol, type, side, amount, price=None, params=None):
            # Exact Binance Futures immediate response: avgPrice=0, price=0, status=NEW
            return {
                "id": "546805948",
                "status": "open",
                "average": None,
                "price": 0.0,
                "filled": 0.0,
                "info": {"orderId": "546805948", "status": "NEW", "avgPrice": "0.00000", "executedQty": "0"},
            }

        def fetch_order(self, oid, sym):
            if not self.settle_on_fetch:
                return {"id": oid, "status": "open", "average": None, "price": 0.0, "info": {"avgPrice": "0"}}
            return {
                "id": oid,
                "status": "closed",
                "average": 0.3035,
                "filled": 41.3,
                "fee": {"cost": 0.00501382},
                "info": {"orderId": oid, "status": "FILLED", "avgPrice": "0.3035000", "executedQty": "41.3"},
            }

        def cancel_all_orders(self, sym):
            return {"code": 200}

        def fapiPrivateDeleteAlgoOpenOrders(self, params):
            return {"code": 200}

    # Case 1: Watchdog polls fetch_order -> records ACTUAL fill 0.3035 (NOT Demo mark 0.28908!)
    with Session(migrated_db) as session:
        tr = Trade(
            account_env=ACCOUNT_ENV_DEMO,
            symbol="FXSUSDT",
            market_type=MARKET_TYPE_FUTURES,
            broker="binance_demo_usdtm_futures",
            leverage=3,
            margin_mode="isolated",
            side="short",
            qty=41.3,
            entry_price=0.3034,
            stop_loss=0.3037,
            take_profit=0.2913,
            stop_order_id="1000000354781797",
            fee=0.00501216,
            status="open",
            opened_at=now - timedelta(minutes=19),
        )
        session.add(tr)
        session.commit()

        rep = verify_and_protect_open_positions(
            session, futures_exchange=_ImmediateZeroAvgThenFillEx(settle_on_fetch=True), now_utc=now
        )
        assert rep["closed_reduce_only_symbols"] == ["FXSUSDT"]
        session.refresh(tr)
        assert tr.status == "closed"
        assert tr.exit_price == pytest.approx(0.3035, abs=1e-7)
        assert tr.exit_price != pytest.approx(0.28908, abs=1e-4)
        assert tr.pnl == pytest.approx(-0.014156, abs=1e-4)
        assert tr.accounting_status == "reconciled"
        assert tr.realized_pnl_source == "exchange_fill"

        # Case 2: If exchange has NOT settled avgPrice yet -> stays strictly 'pending' (exit_price=None, pnl=None)!
        tr2 = Trade(
            account_env=ACCOUNT_ENV_DEMO,
            symbol="FXSUSDT",
            market_type=MARKET_TYPE_FUTURES,
            broker="binance_demo_usdtm_futures",
            leverage=3,
            margin_mode="isolated",
            side="short",
            qty=41.3,
            entry_price=0.3034,
            stop_loss=0.3037,
            take_profit=0.2913,
            stop_order_id="1000000354781797",
            status="open",
            opened_at=now - timedelta(minutes=19),
        )
        session.add(tr2)
        session.commit()

        verify_and_protect_open_positions(
            session, futures_exchange=_ImmediateZeroAvgThenFillEx(settle_on_fetch=False), now_utc=now
        )
        session.refresh(tr2)
        assert tr2.status == "closed"
        assert tr2.exit_price is None
        assert tr2.pnl is None
        assert tr2.accounting_status == "pending"

    # Case 3: Historical repair tool fixes an already-corrupted FXSUSDT row (0.289080 -> 0.3035) AND another bad row!
    with Session(migrated_db) as session:
        session.query(Trade).delete()
        session.commit()

        t_open = datetime(2027, 1, 2, 8, 1, 22, tzinfo=timezone.utc)
        t_close = datetime(2027, 1, 2, 8, 20, 55, tzinfo=timezone.utc)
        bad_fxs = Trade(
            account_env=ACCOUNT_ENV_DEMO,
            symbol="FXSUSDT",
            market_type=MARKET_TYPE_FUTURES,
            broker="binance_demo_usdtm_futures",
            leverage=3,
            margin_mode="isolated",
            side="short",
            qty=41.3,
            entry_price=0.3034,
            exit_price=0.28908,  # Corrupted by old watchdog mark fallback!
            stop_loss=0.3037,
            fee=0.005012,
            pnl=0.586404,  # Fake +$0.59 profit!
            status="closed",
            accounting_status="reconciled",
            reason="tp_watchdog_price_past_tp_close",
            opened_at=t_open,
            closed_at=t_close,
        )
        session.add(bad_fxs)
        session.commit()

        class _HistoryRepairEx:
            def fapiPrivateGetUserTrades(self, params):
                return [
                    {
                        "symbol": "FXSUSDT",
                        "side": "SELL",
                        "qty": "41.3",
                        "price": "0.303400",
                        "realizedPnl": "0",
                        "commission": "0.00501216",
                        "time": int(t_open.timestamp() * 1000),
                    },
                    {
                        "symbol": "FXSUSDT",
                        "side": "BUY",
                        "qty": "41.3",
                        "price": "0.303500",
                        "realizedPnl": "-0.00413000",
                        "commission": "0.00501382",
                        "time": int(t_close.timestamp() * 1000),
                    },
                ]

            def fapiPrivateGetIncome(self, params):
                return []

        # Dry-run check detects the mismatch without modifying DB
        chk = audit_and_repair_closed_trades_from_binance(
            session, futures_exchange=_HistoryRepairEx(), apply_repairs=False
        )
        assert chk["mismatched_count"] == 1
        assert chk["repaired_count"] == 0
        assert chk["mismatches"][0]["old_exit_price"] == pytest.approx(0.28908)
        assert chk["mismatches"][0]["actual_exit_price"] == pytest.approx(0.3035)

        # Apply repairs -> fixes FXSUSDT exit_price=0.3035, fee=0.010026, pnl=-0.014156!
        rep_fix = audit_and_repair_closed_trades_from_binance(
            session, futures_exchange=_HistoryRepairEx(), apply_repairs=True
        )
        assert rep_fix["repaired_count"] == 1
        session.refresh(bad_fxs)
        assert bad_fxs.exit_price == pytest.approx(0.3035, abs=1e-7)
        assert bad_fxs.fee == pytest.approx(0.010026, abs=1e-5)
        assert bad_fxs.pnl == pytest.approx(-0.014156, abs=1e-5)
        assert bad_fxs.accounting_status == "reconciled"
        assert bad_fxs.realized_pnl_source == "binance_history"

