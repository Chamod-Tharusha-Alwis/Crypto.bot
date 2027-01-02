"""Phase 1: Binance USD-M Futures Demo User Data Stream & Real-Time Event Processor.

Connects strictly to Binance Demo Futures:
- REST listenKey: POST / PUT / DELETE https://demo-fapi.binance.com/fapi/v1/listenKey
- WebSocket stream: wss://demo-fstream.binance.com/ws/<listenKey>

Handles all Binance Futures Account, Order, and Algo Service events:
- ALGO_UPDATE        (STOP_MARKET / TAKE_PROFIT_MARKET conditional orders in Binance Algo Service)
- ORDER_TRADE_UPDATE (partial fills, full fills, cancellations, realized profit & commissions)
- ACCOUNT_UPDATE     (live position amount transitions -> flat / partial close / leverage sync)
- listenKeyExpired   (immediate listenKey refresh + full reconnect reconciliation)

Maintains keepalive every 30 minutes, auto-reconnects with bounded exponential backoff,
reconciles positions + cancels leftover SL/TP on every reconnect, and exposes telemetry for
System Health.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import logging
import threading
from typing import Any, Callable

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session
import websockets

from app.config import get_settings
from app.db.models import Trade
from app.db.session import get_session_factory
from app.execution.binance_demo import (
    _ccxt_symbol,
    build_binance_demo_client,
    cancel_all_symbol_exit_orders,
)
from app.observability.alerts import dispatch_alert
from app.observability.logging import record_system_log, redact_text
from app.runtime.reconciler import normalize_exchange_symbol
from app.safety import (
    ACCOUNT_ENV_DEMO,
    MARKET_TYPE_FUTURES,
    assert_binance_demo_url,
    assert_binance_demo_ws_url,
    assert_paper_demo_mode,
)

logger = logging.getLogger(__name__)

DEMO_FAPI_LISTEN_KEY_URL = "https://demo-fapi.binance.com/fapi/v1/listenKey"
DEMO_FSTREAM_WS_BASE = "wss://demo-fstream.binance.com/private/ws"
LISTEN_KEY_KEEPALIVE_SECONDS = 30 * 60  # Binance expires listenKey after 60m -> refresh every 30m

_stream_lock = threading.Lock()
_stream_status: dict[str, Any] = {
    "enabled": False,
    "running": False,
    "connected": False,
    "ws_endpoint": f"{DEMO_FSTREAM_WS_BASE}/<redacted>",
    "last_connected_at": None,
    "last_disconnected_at": None,
    "last_event_at": None,
    "last_event_type": None,
    "events_processed": 0,
    "reconnect_count": 0,
    "consecutive_failures": 0,
    "last_error": None,
}
_ACTIVE_STREAM: "BinanceDemoUserDataStream | None" = None


def get_user_stream_status() -> dict[str, Any]:
    with _stream_lock:
        return dict(_stream_status)


def reset_user_stream_status() -> None:
    with _stream_lock:
        _stream_status.update(
            {
                "enabled": False,
                "running": False,
                "connected": False,
                "ws_endpoint": f"{DEMO_FSTREAM_WS_BASE}/<redacted>",
                "last_connected_at": None,
                "last_disconnected_at": None,
                "last_event_at": None,
                "last_event_type": None,
                "events_processed": 0,
                "reconnect_count": 0,
                "consecutive_failures": 0,
                "last_error": None,
            }
        )


def _update_stream_status(**kwargs: Any) -> None:
    with _stream_lock:
        _stream_status.update(kwargs)


def _safe_float(v: Any, default: float = 0.0) -> float:
    try:
        return float(v) if v is not None and v != "" else default
    except (TypeError, ValueError):
        return default


def _ms_to_utc(ms: Any) -> datetime:
    try:
        v = int(ms)
        if v > 0:
            return datetime.fromtimestamp(v / 1000.0, tz=timezone.utc)
    except (TypeError, ValueError):
        pass
    return datetime.now(timezone.utc)


def _classify_exit_reason_from_order_type(order_type: str, orig_type: str) -> str:
    combined = f"{order_type} {orig_type}".upper()
    if "TAKE_PROFIT" in combined:
        return "take_profit_filled"
    if "STOP" in combined:
        return "stop_loss_filled"
    if "LIQUIDATION" in combined:
        return "liquidated_on_exchange"
    return "exchange_order_filled"


def process_user_data_event(
    session: Session,
    event: dict[str, Any],
    exchange: Any | None = None,
    cancel_leftover_fn: Callable[[Any, str, str], Any] | None = None,
) -> dict[str, Any]:
    """Process one Binance USD-M Futures User Data Stream JSON payload cleanly & idempotently.

    Handles:
    - ALGO_UPDATE (Binance Futures Algo Service TP/SL triggers, completions, cancellations)
    - ORDER_TRADE_UPDATE (partial & full fills -> updates qty, exit_price, fee, realized PnL, cancels leftover SL/TP)
    - ACCOUNT_UPDATE (position flat / partial reduction -> closes/updates DB trade & cancels leftover SL/TP)
    - listenKeyExpired (signals caller to renew listenKey & reconnect)
    """
    etype = str(event.get("e") or "").strip()
    now = datetime.now(timezone.utc)
    with _stream_lock:
        _stream_status["last_event_at"] = now.isoformat()
        _stream_status["last_event_type"] = etype or "unknown"
        _stream_status["events_processed"] = int(_stream_status.get("events_processed", 0)) + 1

    if etype == "listenKeyExpired":
        record_system_log(session, "WARNING", "user_stream", "Binance Demo listenKey expired; reconnecting.")
        return {"event_type": etype, "action": "reconnect_required"}

    def _cancel_leftovers(sym: str) -> dict[str, int]:
        if cancel_leftover_fn is not None:
            res = cancel_leftover_fn(exchange, _ccxt_symbol(sym, MARKET_TYPE_FUTURES), sym)
            return res if isinstance(res, dict) else {"cancelled": 1}
        if exchange is not None:
            return cancel_all_symbol_exit_orders(exchange, _ccxt_symbol(sym, MARKET_TYPE_FUTURES), sym)
        return {"standard_cancelled": 0, "algo_cancelled": 0}

    # --- 1. ALGO_UPDATE (Binance Futures Algo Service TP/SL conditional orders) ---
    if etype == "ALGO_UPDATE":
        o = event.get("o") if isinstance(event.get("o"), dict) else event
        sym = normalize_exchange_symbol(o.get("s") or o.get("symbol"))
        algo_id = str(o.get("aid") or o.get("algoId") or "")
        algo_status = str(o.get("X") or o.get("algoStatus") or "").upper()
        order_type = str(o.get("o") or o.get("orderType") or o.get("type") or "").upper()
        side = str(o.get("S") or o.get("side") or "").upper()
        trig_px = _safe_float(o.get("tp") or o.get("triggerPrice"), 0.0)
        actual_px = _safe_float(o.get("ap") or o.get("actualPrice") or o.get("p"), 0.0)
        filled_qty = _safe_float(o.get("aq") or o.get("executedQty") or o.get("q"), 0.0)
        evt_time = _ms_to_utc(event.get("T") or event.get("E"))

        if not sym:
            return {"event_type": etype, "action": "ignored_no_symbol"}

        trade = session.scalar(
            select(Trade)
            .where(
                Trade.account_env == ACCOUNT_ENV_DEMO,
                Trade.market_type == MARKET_TYPE_FUTURES,
                Trade.symbol == sym,
                Trade.status == "open",
            )
            .order_by(Trade.opened_at.desc())
        )

        record_system_log(
            session,
            "INFO",
            "user_stream",
            f"ALGO_UPDATE {sym}: algoId={algo_id} type={order_type} status={algo_status} side={side} trig={trig_px}",
        )

        if trade is None:
            return {"event_type": etype, "symbol": sym, "algo_status": algo_status, "action": "no_open_trade"}

        # Sync order IDs on NEW
        if algo_status == "NEW" and algo_id:
            if "STOP" in order_type and "TAKE_PROFIT" not in order_type:
                trade.stop_order_id = algo_id
                if trig_px > 0:
                    trade.stop_loss = trig_px
            elif "TAKE_PROFIT" in order_type and trig_px > 0:
                trade.take_profit = trig_px
            session.commit()
            return {"event_type": etype, "symbol": sym, "algo_status": algo_status, "action": "algo_order_tracked"}

        # When Algo TP/SL triggers or finishes: record reason hint and, if FINISHED with full fill price, close cleanly
        if algo_status in ("TRIGGERING", "TRIGGERED"):
            reason_hint = _classify_exit_reason_from_order_type(order_type, order_type)
            trade.reason = f"algo_{reason_hint}_pending_fill"
            session.commit()
            return {"event_type": etype, "symbol": sym, "algo_status": algo_status, "action": "algo_triggered"}

        if algo_status in ("FINISHED", "FILLED"):
            expected_close = "SELL" if trade.side == "long" else "BUY"
            if (not side or side == expected_close) and actual_px > 0 and filled_qty >= float(trade.qty) * 0.995:
                exit_reason = _classify_exit_reason_from_order_type(order_type, order_type)
                gross = (
                    (actual_px - trade.entry_price) * trade.qty
                    if trade.side == "long"
                    else (trade.entry_price - actual_px) * trade.qty
                )
                net = gross - float(trade.fee or 0.0) - float(trade.funding_paid or 0.0)
                notional = trade.entry_price * trade.qty
                trade.exit_price = actual_px
                trade.pnl = round(net, 6)
                trade.pnl_pct = round(net / notional, 6) if notional > 0 else 0.0
                trade.status = "closed"
                trade.accounting_status = "reconciled"
                trade.realized_pnl_source = "user_stream"
                trade.reason = exit_reason
                trade.closed_at = evt_time
                session.commit()
                cancelled = _cancel_leftovers(sym)
                return {
                    "event_type": etype,
                    "symbol": sym,
                    "action": "trade_closed_via_algo",
                    "reason": exit_reason,
                    "exit_price": actual_px,
                    "cancelled_leftovers": cancelled,
                }
            return {"event_type": etype, "symbol": sym, "algo_status": algo_status, "action": "algo_finished_awaiting_fill"}

        if algo_status in ("CANCELED", "EXPIRED", "REJECTED"):
            if "STOP" in order_type and "TAKE_PROFIT" not in order_type and trade.stop_order_id == algo_id:
                trade.stop_order_id = None
                session.commit()
                msg = f"ALGO_UPDATE {sym}: stop-loss algo order {algo_id} became {algo_status} while position still open!"
                record_system_log(session, "WARNING", "user_stream", msg)
            return {"event_type": etype, "symbol": sym, "algo_status": algo_status, "action": "algo_inactive"}

        return {"event_type": etype, "symbol": sym, "algo_status": algo_status, "action": "logged"}

    # --- 2. ORDER_TRADE_UPDATE (actual fills — partial & full — from TP, SL, manual, or algo trigger) ---
    if etype == "ORDER_TRADE_UPDATE":
        o = event.get("o") if isinstance(event.get("o"), dict) else {}
        sym = normalize_exchange_symbol(o.get("s"))
        side = str(o.get("S") or "").upper()
        order_type = str(o.get("o") or "").upper()
        orig_type = str(o.get("ot") or order_type).upper()
        exec_type = str(o.get("x") or "").upper()
        order_status = str(o.get("X") or "").upper()
        last_qty = _safe_float(o.get("l"), 0.0)
        last_px = _safe_float(o.get("L"), 0.0)
        cum_qty = _safe_float(o.get("z"), 0.0)
        avg_px = _safe_float(o.get("ap"), last_px)
        realized_profit = _safe_float(o.get("rp"), 0.0)
        commission = abs(_safe_float(o.get("n"), 0.0))
        reduce_only = bool(o.get("R"))
        evt_time = _ms_to_utc(o.get("T") or event.get("T") or event.get("E"))

        record_system_log(
            session,
            "INFO",
            "user_stream",
            f"ORDER_TRADE_UPDATE {sym or 'UNKNOWN'}: side={side} type={order_type}/{orig_type} exec={exec_type} status={order_status} lastQty={last_qty} lastPx={last_px} cumQty={cum_qty} ro={reduce_only}",
        )

        if not sym or exec_type != "TRADE" or last_qty <= 0:
            return {"event_type": etype, "symbol": sym, "action": "ignored_non_trade"}

        trade = session.scalar(
            select(Trade)
            .where(
                Trade.account_env == ACCOUNT_ENV_DEMO,
                Trade.market_type == MARKET_TYPE_FUTURES,
                Trade.symbol == sym,
                Trade.status == "open",
            )
            .order_by(Trade.opened_at.desc())
        )
        if trade is None:
            return {"event_type": etype, "symbol": sym, "action": "no_open_trade"}

        expected_close_side = "SELL" if trade.side == "long" else "BUY"
        if side != expected_close_side:
            # Entry fill commission accumulation
            if commission > 0:
                trade.fee = round(float(trade.fee or 0.0) + commission, 6)
                session.commit()
            return {"event_type": etype, "symbol": sym, "action": "entry_fill_fee_recorded"}

        # Closing fill (TP, SL, partial close, or manual reduce-only)!
        prev_qty = float(trade.qty or 0.0)
        remaining_qty = max(0.0, prev_qty - last_qty)
        trade.fee = round(float(trade.fee or 0.0) + commission, 6)

        # Accumulate exact realized profit from exchange fills
        fill_px = avg_px if avg_px > 0 else last_px
        prior_pnl = float(trade.pnl) if trade.pnl is not None else 0.0
        if realized_profit != 0.0:
            # Binance `rp` is gross realized PnL on that fill before commission
            incremental_net = realized_profit - commission
        else:
            raw_fill_pnl = (
                (fill_px - float(trade.entry_price)) * last_qty
                if trade.side == "long"
                else (float(trade.entry_price) - fill_px) * last_qty
            )
            incremental_net = raw_fill_pnl - commission

        is_fully_closed = remaining_qty <= max(1e-8, prev_qty * 0.005) or (
            order_status == "FILLED" and (cum_qty >= prev_qty * 0.995 or reduce_only)
        )

        if not is_fully_closed:
            # PARTIAL FILL: keep trade OPEN with exact remaining quantity!
            trade.qty = round(remaining_qty, 8)
            trade.pnl = round(prior_pnl + incremental_net, 6)
            trade.reason = f"partial_fill_synced:{last_qty:.6f}_closed_rem_{remaining_qty:.6f}"
            session.commit()
            record_system_log(
                session,
                "INFO",
                "user_stream",
                f"ORDER_TRADE_UPDATE PARTIAL FILL {sym}: closed {last_qty} @ {fill_px}, remaining={remaining_qty}",
            )
            return {
                "event_type": etype,
                "symbol": sym,
                "action": "partial_fill_synced",
                "filled_qty": last_qty,
                "remaining_qty": remaining_qty,
                "fill_price": fill_px,
            }

        # FULL CLOSE (e.g., 1000CHEEMSUSDT TP hit: sold 178038 @ 0.0002847)!
        exit_reason = _classify_exit_reason_from_order_type(order_type, orig_type)
        # Preserve algo TP/SL hint if Binance executed the child MARKET order after ALGO_UPDATE
        if exit_reason == "exchange_order_filled" and trade.reason:
            if "take_profit" in trade.reason:
                exit_reason = "take_profit_filled"
            elif "stop_loss" in trade.reason:
                exit_reason = "stop_loss_filled"

        total_net = round(prior_pnl + incremental_net - float(trade.funding_paid or 0.0), 6)
        orig_notional = float(trade.entry_price) * max(prev_qty, cum_qty)
        trade.exit_price = fill_px
        trade.pnl = total_net
        trade.pnl_pct = round(total_net / orig_notional, 6) if orig_notional > 0 else 0.0
        trade.status = "closed"
        trade.accounting_status = "reconciled"
        trade.realized_pnl_source = "user_stream"
        trade.reason = exit_reason
        trade.closed_at = evt_time
        session.commit()

        # Immediately cancel the leftover opposite SL/TP order (standard + Algo Service)!
        cancelled = _cancel_leftovers(sym)
        record_system_log(
            session,
            "INFO",
            "user_stream",
            f"ORDER_TRADE_UPDATE CLOSED {sym} ({exit_reason}): exit={fill_px}, net_pnl=${total_net:.4f}, leftovers_cancelled={cancelled}",
        )
        return {
            "event_type": etype,
            "symbol": sym,
            "action": "trade_closed",
            "reason": exit_reason,
            "exit_price": fill_px,
            "net_pnl": total_net,
            "cancelled_leftovers": cancelled,
        }

    # --- 3. ACCOUNT_UPDATE (position snapshot updates: flat close or partial size reduction) ---
    if etype == "ACCOUNT_UPDATE":
        a = event.get("a") if isinstance(event.get("a"), dict) else {}
        positions = a.get("P") if isinstance(a.get("P"), list) else []
        evt_time = _ms_to_utc(event.get("T") or event.get("E"))
        closed_syms: list[str] = []
        resized_syms: list[str] = []

        for p in positions:
            if not isinstance(p, dict):
                continue
            sym = normalize_exchange_symbol(p.get("s"))
            if not sym:
                continue
            pa = _safe_float(p.get("pa"), 0.0)
            abs_pa = abs(pa)

            trade = session.scalar(
                select(Trade)
                .where(
                    Trade.account_env == ACCOUNT_ENV_DEMO,
                    Trade.market_type == MARKET_TYPE_FUTURES,
                    Trade.symbol == sym,
                    Trade.status == "open",
                )
                .order_by(Trade.opened_at.desc())
            )
            if trade is None:
                continue

            if abs_pa <= 1e-12:
                # Position is now FLAT on exchange! Mark closed cleanly & cancel leftover SL/TP.
                # Leave exit_price/pnl as None (pending backfill) if ORDER_TRADE_UPDATE hasn't filled them yet!
                trade.status = "closed"
                if trade.exit_price is None or trade.pnl is None:
                    trade.accounting_status = "pending"
                if not trade.reason or "open" in trade.reason or "entry" in trade.reason:
                    trade.reason = "closed_via_account_update_pending_backfill"
                elif "take_profit" in trade.reason:
                    trade.reason = "take_profit_filled"
                elif "stop_loss" in trade.reason:
                    trade.reason = "stop_loss_filled"
                trade.closed_at = evt_time
                session.commit()
                _cancel_leftovers(sym)
                closed_syms.append(sym)
            elif abs_pa < float(trade.qty) * 0.995:
                trade.qty = round(abs_pa, 8)
                session.commit()
                resized_syms.append(sym)

        if closed_syms or resized_syms or positions:
            record_system_log(
                session,
                "INFO",
                "user_stream",
                f"ACCOUNT_UPDATE: positions={len(positions)} closed={closed_syms} resized={resized_syms}",
            )

        return {
            "event_type": etype,
            "action": "account_synced",
            "closed_symbols": closed_syms,
            "resized_symbols": resized_syms,
        }

    record_system_log(session, "INFO", "user_stream", f"Received user_stream event type={etype or 'unknown'}")
    return {"event_type": etype, "action": "ignored"}


class BinanceDemoUserDataStream:
    """Background WebSocket worker for Binance USD-M Futures Demo User Data Stream.

    Features:
    - Creates listenKey on demo-fapi.binance.com, sends PUT keepalive every 30 min.
    - Connects strictly to wss://demo-fstream.binance.com/ws/<listenKey>.
    - Auto-reconnects on disconnect/listenKeyExpired with bounded backoff (2s..60s).
    - Runs full reconciliation + leftover order cleanup on every reconnect.
    - Alerts on consecutive sync failures (>= 3 failed reconnects).
    """

    def __init__(
        self,
        api_key: str | None = None,
        on_reconnect_reconcile: Callable[[Session], Any] | None = None,
        listen_key_url: str = DEMO_FAPI_LISTEN_KEY_URL,
        ws_base_url: str = DEMO_FSTREAM_WS_BASE,
        keepalive_seconds: int = LISTEN_KEY_KEEPALIVE_SECONDS,
    ) -> None:
        settings = get_settings()
        assert_paper_demo_mode(settings.trading_mode)
        assert_binance_demo_url(listen_key_url)
        assert_binance_demo_ws_url(ws_base_url)

        self.api_key = api_key if api_key is not None else settings.binance_demo_api_key
        self.on_reconnect_reconcile = on_reconnect_reconcile
        self.listen_key_url = listen_key_url
        self.ws_base_url = ws_base_url.rstrip("/")
        self.keepalive_seconds = keepalive_seconds
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def create_listen_key(self, client: httpx.Client | None = None) -> str:
        assert_binance_demo_url(self.listen_key_url)
        owns = client is None
        http = client or httpx.Client(timeout=10.0)
        try:
            r = http.post(self.listen_key_url, headers={"X-MBX-APIKEY": self.api_key})
            r.raise_for_status()
            lk = str((r.json() or {}).get("listenKey") or "").strip()
            if not lk:
                raise RuntimeError("Binance Demo returned empty listenKey.")
            return lk
        finally:
            if owns:
                http.close()

    def keepalive_listen_key(self, client: httpx.Client | None = None) -> bool:
        assert_binance_demo_url(self.listen_key_url)
        owns = client is None
        http = client or httpx.Client(timeout=10.0)
        try:
            r = http.put(self.listen_key_url, headers={"X-MBX-APIKEY": self.api_key})
            return 200 <= r.status_code < 300
        except Exception:
            return False
        finally:
            if owns:
                http.close()

    def _log_lifecycle(self, level: str, msg: str) -> None:
        safe_msg = redact_text(msg)
        try:
            with get_session_factory()() as session:
                record_system_log(session, level, "user_stream", safe_msg)
        except Exception:
            record_system_log(None, level, "user_stream", safe_msg)

    def start(self) -> None:
        redacted_ep = f"{self.ws_base_url}/<redacted>"
        if not self.api_key:
            _update_stream_status(
                enabled=False,
                running=False,
                connected=False,
                ws_endpoint=redacted_ep,
                last_error="BINANCE_DEMO_API_KEY not configured.",
            )
            self._log_lifecycle("WARNING", "User Data Stream disabled: BINANCE_DEMO_API_KEY not configured.")
            return
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        _update_stream_status(enabled=True, running=True, ws_endpoint=redacted_ep, last_error=None)
        self._log_lifecycle("INFO", f"Starting Binance Demo User Data Stream ({redacted_ep}).")
        self._thread = threading.Thread(
            target=self._run_loop_thread, name="binance-demo-user-stream", daemon=True
        )
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop_event.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=timeout)
        _update_stream_status(running=False, connected=False)
        self._log_lifecycle("INFO", "Binance Demo User Data Stream stopped.")

    def _run_loop_thread(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(self._stream_forever())
        finally:
            loop.close()

    def _trigger_reconnect_reconcile(self) -> None:
        try:
            with get_session_factory()() as session:
                if self.on_reconnect_reconcile is not None:
                    self.on_reconnect_reconcile(session)
                else:
                    from app.runtime.supervisor import DemoTradingSupervisor

                    DemoTradingSupervisor().startup_reconcile(
                        session=session, market_type=MARKET_TYPE_FUTURES
                    )
        except Exception as exc:
            logger.warning("User stream reconnect reconciliation error: %s", redact_text(str(exc)))

    async def _stream_forever(self) -> None:
        backoff = 2.0
        ever_connected = False
        exchange_client: Any = None
        try:
            exchange_client = build_binance_demo_client(MARKET_TYPE_FUTURES)
        except Exception:
            exchange_client = None

        while not self._stop_event.is_set():
            redacted_ep = f"{self.ws_base_url}/<redacted>"
            try:
                listen_key = await asyncio.to_thread(self.create_listen_key)
                ws_url = f"{self.ws_base_url}/{listen_key}"
                assert_binance_demo_ws_url(ws_url)
                await asyncio.to_thread(
                    self._log_lifecycle,
                    "INFO",
                    f"Acquired Binance Demo listenKey (len={len(listen_key)}); connecting to {redacted_ep}.",
                )

                async with websockets.connect(
                    ws_url,
                    ping_interval=20,
                    ping_timeout=20,
                    close_timeout=5,
                ) as ws:
                    now_iso = datetime.now(timezone.utc).isoformat()
                    if ever_connected:
                        with _stream_lock:
                            _stream_status["reconnect_count"] = int(_stream_status.get("reconnect_count", 0)) + 1
                            rec_cnt = int(_stream_status["reconnect_count"])
                        await asyncio.to_thread(
                            self._log_lifecycle,
                            "INFO",
                            f"Binance Demo User Data Stream RECONNECTED ({redacted_ep}, reconnects={rec_cnt}); running full reconciliation.",
                        )
                        # Reconcile immediately after every reconnect so zero fills are missed!
                        await asyncio.to_thread(self._trigger_reconnect_reconcile)
                    else:
                        await asyncio.to_thread(
                            self._log_lifecycle,
                            "INFO",
                            f"Binance Demo User Data Stream CONNECTED ({redacted_ep}).",
                        )
                    ever_connected = True
                    backoff = 2.0
                    _update_stream_status(
                        connected=True,
                        ws_endpoint=redacted_ep,
                        last_connected_at=now_iso,
                        consecutive_failures=0,
                        last_error=None,
                    )

                    last_ka = asyncio.get_running_loop().time()
                    while not self._stop_event.is_set():
                        # Periodic listenKey PUT keepalive (every 30m)
                        now_mono = asyncio.get_running_loop().time()
                        if now_mono - last_ka >= self.keepalive_seconds:
                            ok_ka = await asyncio.to_thread(self.keepalive_listen_key)
                            last_ka = now_mono
                            if not ok_ka:
                                raise RuntimeError("Binance Demo listenKey keepalive failed.")
                            await asyncio.to_thread(
                                self._log_lifecycle,
                                "INFO",
                                "Binance Demo listenKey keepalive PUT 200 OK.",
                            )

                        try:
                            raw_msg = await asyncio.wait_for(ws.recv(), timeout=5.0)
                        except asyncio.TimeoutError:
                            continue

                        try:
                            payload = json.loads(raw_msg)
                        except Exception:
                            continue

                        if isinstance(payload, dict):
                            res = await asyncio.to_thread(
                                self._handle_payload_in_db, payload, exchange_client
                            )
                            if res.get("action") == "reconnect_required":
                                break

            except Exception as exc:
                # Scrub listenKey if present in any websocket library exception message
                raw_err = str(exc)
                if "listen_key" in locals() and listen_key:
                    raw_err = raw_err.replace(listen_key, "<redacted>")
                err = redact_text(raw_err)
                disc_iso = datetime.now(timezone.utc).isoformat()
                with _stream_lock:
                    fails = int(_stream_status.get("consecutive_failures", 0)) + 1
                    _stream_status["connected"] = False
                    _stream_status["last_disconnected_at"] = disc_iso
                    _stream_status["consecutive_failures"] = fails
                    _stream_status["last_error"] = err

                await asyncio.to_thread(
                    self._log_lifecycle,
                    "WARNING",
                    f"Binance Demo User Data Stream DISCONNECTED ({redacted_ep}, failures={fails}, retry_in={backoff:.0f}s): {err}",
                )

                if fails == 3:
                    # Alert once when sync stream fails 3 consecutive times (alert dedup protects Resend quota)
                    try:
                        with get_session_factory()() as session:
                            msg = f"Binance Demo User Data Stream sync failure ({fails} consecutive disconnects): {err}"
                            record_system_log(session, "ERROR", "user_stream", msg)
                            dispatch_alert(session, "CRITICAL", "order_sync_failure", msg)
                    except Exception:
                        pass

                # Sleep in small slices so stop() returns promptly
                slept = 0.0
                while slept < backoff and not self._stop_event.is_set():
                    await asyncio.sleep(min(0.5, backoff - slept))
                    slept += 0.5
                backoff = min(backoff * 2.0, 60.0)

        _update_stream_status(running=False, connected=False)

    def _handle_payload_in_db(self, payload: dict[str, Any], exchange_client: Any) -> dict[str, Any]:
        with get_session_factory()() as session:
            return process_user_data_event(session, payload, exchange=exchange_client)


def start_global_user_stream() -> BinanceDemoUserDataStream | None:
    global _ACTIVE_STREAM
    settings = get_settings()
    if not settings.binance_demo_api_key or not settings.binance_demo_api_secret:
        _update_stream_status(
            enabled=False,
            running=False,
            connected=False,
            last_error="BINANCE_DEMO_API_KEY not configured.",
        )
        return None
    stream = BinanceDemoUserDataStream()
    stream.start()
    _ACTIVE_STREAM = stream
    return stream


def stop_global_user_stream() -> None:
    global _ACTIVE_STREAM
    if _ACTIVE_STREAM is not None:
        _ACTIVE_STREAM.stop()
        _ACTIVE_STREAM = None
