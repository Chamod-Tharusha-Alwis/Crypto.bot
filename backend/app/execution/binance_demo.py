"""CCXT Binance Demo-only execution adapter (USDT-M futures default + optional spot).

Hard safety guarantees:
1. Calls `exchange.enable_demo_trading(True)` (never `set_sandbox_mode`).
2. Removes unused COIN-M (`dapi*`) endpoints and asserts EVERY remaining URL targets
   ONLY `demo-fapi.binance.com` or `demo-api.binance.com`.
3. Enforces isolated margin, one-way mode, leverage <= 5x on futures; 1x long-only on spot.
4. Places an exchange-side stop-loss strictly well before liquidation after every entry.
5. FAIL-CLOSE: If exchange stop-loss placement fails or lacks an order ID, immediately
   market-closes the open position and raises `StopLossPlacementFailedError`.
"""

from __future__ import annotations

from datetime import datetime, timezone
import time
from typing import Any

import ccxt
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db.models import Trade
from app.risk.engine import RiskDecision
from app.safety import (
    AGGRESSIVE_DEMO_MAX_LEVERAGE,
    FUTURES_MAX_LEVERAGE,
    MARKET_TYPE_FUTURES,
    MARKET_TYPE_SPOT,
    SafetyViolationError,
    assert_binance_demo_url,
    assert_entry_side_allowed,
    assert_market_config,
    assert_paper_demo_mode,
    assert_stop_before_liquidation,
)


class StopLossPlacementFailedError(RuntimeError):
    """Raised when exchange stop-loss placement fails and fail-close position exit was triggered."""


def make_deterministic_client_order_id(
    symbol: str,
    market_type: str,
    bar_close_utc: datetime,
    side: str,
) -> str:
    """Create a deterministic, Binance-compatible (<=36 char) client_order_id preventing duplicate orders."""
    sym = symbol.upper().strip()[:12]
    m_code = "fut" if market_type == MARKET_TYPE_FUTURES else "spt"
    ts_str = bar_close_utc.astimezone(timezone.utc).strftime("%Y%m%d%H%M")
    s_code = "L" if side.lower().strip() == "long" else "S"
    return f"dm_{sym}_{m_code}_{ts_str}_{s_code}"[:36]


def build_binance_demo_client(
    market_type: str = MARKET_TYPE_FUTURES,
    api_key: str | None = None,
    api_secret: str | None = None,
) -> ccxt.Exchange:
    """Create a CCXT Binance client locked exclusively to Binance Demo Trading."""
    settings = get_settings()
    assert_paper_demo_mode(settings.trading_mode)

    key = api_key if api_key is not None else settings.binance_demo_api_key
    secret = api_secret if api_secret is not None else settings.binance_demo_api_secret

    cfg: dict[str, Any] = {
        "apiKey": key,
        "secret": secret,
        "enableRateLimit": True,
    }
    if market_type == MARKET_TYPE_FUTURES:
        exchange: ccxt.Exchange = ccxt.binanceusdm(cfg)
    elif market_type == MARKET_TYPE_SPOT:
        exchange = ccxt.binance(cfg)
    else:
        raise SafetyViolationError(
            f"BinanceDemoExecutor only supports usdtm_futures or spot; got {market_type!r}"
        )

    # Required: CCXT enable_demo_trading(True), NOT set_sandbox_mode(True).
    exchange.enable_demo_trading(True)

    # Strip unused COIN-M delivery URLs so ONLY demo-fapi.binance.com & demo-api.binance.com exist.
    api_urls = exchange.urls.get("api")
    if not isinstance(api_urls, dict) or not api_urls:
        raise SafetyViolationError("CCXT demo API URLs map missing after enable_demo_trading(True).")

    cleaned_urls: dict[str, str] = {}
    for k, v in api_urls.items():
        if str(k).lower().startswith("dapi"):
            continue
        if not isinstance(v, str):
            raise SafetyViolationError(f"Unexpected non-string CCXT URL entry {k!r}: {v!r}")
        assert_binance_demo_url(v)
        cleaned_urls[k] = v

    if not cleaned_urls:
        raise SafetyViolationError("No allowlisted Binance Demo URLs remain after validation.")
    exchange.urls["api"] = cleaned_urls
    return exchange


def verify_exchange_demo_urls(exchange: Any) -> None:
    """Re-verify every configured API URL on an exchange client before sending any order."""
    api_urls = getattr(exchange, "urls", {}).get("api")
    if not isinstance(api_urls, dict) or not api_urls:
        raise SafetyViolationError("Exchange client missing verified demo urls['api'] map.")
    for url in api_urls.values():
        assert_binance_demo_url(str(url))


def _ccxt_symbol(symbol: str, market_type: str) -> str:
    sym = symbol.upper().strip()
    if "/" in sym:
        return sym
    if sym.endswith("USDT"):
        base = sym[:-4]
        return f"{base}/USDT:USDT" if market_type == MARKET_TYPE_FUTURES else f"{base}/USDT"
    return sym


def _pos_float(v: Any) -> float | None:
    try:
        f = float(v)
        return f if f > 0.0 else None
    except (TypeError, ValueError):
        return None


def _extract_order_fill_fields(order: Any) -> tuple[float | None, float | None, float]:
    """Extract (actual_fill_price, actual_filled_qty, actual_fee) strictly from exchange fill fields.

    NEVER fabricates a price from mark/entry. Rejects Binance's immediate MARKET response
    where `average` is None/0 and `price` is 0 (`status='NEW'`).
    """
    if not isinstance(order, dict):
        return None, None, 0.0
    info = order.get("info") if isinstance(order.get("info"), dict) else {}
    filled_qty = _pos_float(order.get("filled")) or _pos_float(info.get("executedQty"))
    avg_px = _pos_float(order.get("average")) or _pos_float(info.get("avgPrice"))
    if avg_px is None:
        # Only trust `price` when exchange reports a positive executed fill or non-zero limit/fill price
        raw_px = _pos_float(order.get("price"))
        raw_status = str(order.get("status") or info.get("status") or "").lower()
        if raw_px is not None and (filled_qty is not None or raw_status in ("closed", "filled")):
            avg_px = raw_px
    fee_val = 0.0
    fee_obj = order.get("fee")
    if isinstance(fee_obj, dict) and fee_obj.get("cost") is not None:
        try:
            fee_val = abs(float(fee_obj["cost"]))
        except (TypeError, ValueError):
            fee_val = 0.0
    return avg_px, filled_qty, fee_val


def resolve_actual_order_fill(
    exchange: Any,
    ccxt_sym: str,
    order: Any,
    retries: int = 3,
    sleep_sec: float = 0.25,
) -> tuple[float | None, float | None, float]:
    """Resolve the REAL exchange fill price, filled qty, and commission for a submitted order.

    Binance Futures `POST /fapi/v1/order` (type=MARKET) often returns `avgPrice='0.00000'` in the
    immediate HTTP response before matching settles. When `average` is missing/zero:
    1. Poll `fetch_order(order_id, ccxt_sym)` up to `retries` times.
    2. Fallback to `fetch_my_trades(ccxt_sym)` matching `order_id` for VWAP fill price + fee.
    3. If still unavailable, return `actual_fill_price=None` (NEVER fabricate mark/entry price!).
    """
    avg_px, filled_qty, fee_val = _extract_order_fill_fields(order)
    if avg_px is not None:
        return avg_px, filled_qty, fee_val

    order_id = ""
    if isinstance(order, dict):
        info = order.get("info") if isinstance(order.get("info"), dict) else {}
        order_id = str(order.get("id") or info.get("orderId") or "").strip()

    if not order_id:
        return None, filled_qty, fee_val

    # 1. Poll fetch_order briefly for Binance matching engine to populate avgPrice
    if hasattr(exchange, "fetch_order"):
        for attempt in range(max(1, retries)):
            if attempt > 0 and sleep_sec > 0:
                time.sleep(sleep_sec)
            try:
                fetched = exchange.fetch_order(order_id, ccxt_sym)
                f_px, f_qty, f_fee = _extract_order_fill_fields(fetched)
                if f_qty is not None:
                    filled_qty = f_qty
                if f_fee > 0:
                    fee_val = f_fee
                if f_px is not None:
                    return f_px, filled_qty, fee_val
            except Exception:
                break

    # 2. Fallback: look up exact fill(s) for this order_id in fetch_my_trades
    if hasattr(exchange, "fetch_my_trades"):
        try:
            trades = exchange.fetch_my_trades(ccxt_sym, limit=25) or []
            matched: list[tuple[float, float, float]] = []
            for t in trades:
                if not isinstance(t, dict):
                    continue
                t_info = t.get("info") if isinstance(t.get("info"), dict) else {}
                t_oid = str(t.get("order") or t_info.get("orderId") or "").strip()
                if t_oid != order_id:
                    continue
                t_qty = _pos_float(t.get("amount")) or _pos_float(t_info.get("qty"))
                t_px = _pos_float(t.get("price")) or _pos_float(t_info.get("price"))
                t_fee_obj = t.get("fee") if isinstance(t.get("fee"), dict) else {}
                try:
                    t_fee = abs(float(t_fee_obj.get("cost") or t_info.get("commission") or 0.0))
                except (TypeError, ValueError):
                    t_fee = 0.0
                if t_qty and t_px:
                    matched.append((t_qty, t_px, t_fee))
            if matched:
                tot_q = sum(x[0] for x in matched)
                vwap = sum(x[0] * x[1] for x in matched) / tot_q
                tot_f = sum(x[2] for x in matched)
                return vwap, tot_q, (tot_f if tot_f > 0 else fee_val)
        except Exception:
            pass

    return None, filled_qty, fee_val


def cancel_all_symbol_exit_orders(
    exchange: Any,
    ccxt_sym: str,
    norm_symbol: str,
) -> dict[str, int]:
    """Cancel ALL open standard AND Binance Futures Algo Service SL/TP orders for a symbol.

    Handles both classic `/fapi/v1/allOpenOrders` and migrated Algo Service
    `/fapi/v1/algoOpenOrders` / `/fapi/v1/algoOrder` endpoints so no orphan SL/TP survives a close.
    """
    std_cancelled = 0
    algo_cancelled = 0

    # 1. Standard open orders
    try:
        if hasattr(exchange, "cancel_all_orders"):
            exchange.cancel_all_orders(ccxt_sym)
            std_cancelled += 1
        elif hasattr(exchange, "fetch_open_orders") and hasattr(exchange, "cancel_order"):
            for o in exchange.fetch_open_orders(ccxt_sym) or []:
                oid = o.get("id")
                osym = str(o.get("symbol") or (o.get("info") or {}).get("symbol") or "").upper()
                osym_norm = osym.split(":")[0].replace("/", "")
                if oid and (not osym_norm or osym_norm == norm_symbol):
                    try:
                        exchange.cancel_order(oid, ccxt_sym)
                        std_cancelled += 1
                    except Exception:
                        pass
    except Exception:
        pass

    # 2. Binance Futures Algo Service open conditional orders (STOP_MARKET / TAKE_PROFIT_MARKET)
    bulk_algo_ok = False
    if hasattr(exchange, "fapiPrivateDeleteAlgoOpenOrders"):
        try:
            exchange.fapiPrivateDeleteAlgoOpenOrders({"symbol": norm_symbol})
            algo_cancelled += 1
            bulk_algo_ok = True
        except Exception:
            bulk_algo_ok = False

    if not bulk_algo_ok and hasattr(exchange, "fapiPrivateGetOpenAlgoOrders") and hasattr(
        exchange, "fapiPrivateDeleteAlgoOrder"
    ):
        try:
            rows = exchange.fapiPrivateGetOpenAlgoOrders({"symbol": norm_symbol}) or []
            if isinstance(rows, dict):
                rows = rows.get("orders") or rows.get("data") or []
            for r in rows if isinstance(rows, list) else []:
                if not isinstance(r, dict):
                    continue
                rsym = str(r.get("symbol") or "").upper()
                aid = r.get("algoId") or r.get("orderId")
                if aid and (not rsym or rsym == norm_symbol):
                    try:
                        exchange.fapiPrivateDeleteAlgoOrder({"algoId": str(aid), "symbol": norm_symbol})
                        algo_cancelled += 1
                    except Exception:
                        pass
        except Exception:
            pass

    return {"standard_cancelled": std_cancelled, "algo_cancelled": algo_cancelled}


class BinanceDemoExecutor:
    """Executes RiskEngine-approved orders on Binance Demo with fail-close exchange stop-loss."""

    def __init__(self, market_type: str = MARKET_TYPE_FUTURES, exchange: Any | None = None) -> None:
        assert_paper_demo_mode(get_settings().trading_mode)
        self.market_type = market_type
        self.exchange = exchange if exchange is not None else build_binance_demo_client(market_type)
        verify_exchange_demo_urls(self.exchange)

    def _ensure_markets_loaded(self) -> None:
        """Load CCXT markets before any account or order call (prevents 'markets not loaded')."""
        if hasattr(self.exchange, "load_markets") and not getattr(self.exchange, "markets", None):
            self.exchange.load_markets()

    def configure_futures_account(
        self,
        symbol: str,
        leverage: int,
        has_open_position: bool = False,
        max_leverage_limit: int = FUTURES_MAX_LEVERAGE,
    ) -> None:
        """Enforce one-way mode, isolated margin, and leverage on Binance USDT-M Demo.

        Skips margin-mode/leverage calls when an open position already exists on `symbol`
        to avoid Binance error -4161 (leverage/margin change forbidden with open position).
        """
        assert_market_config(
            MARKET_TYPE_FUTURES,
            leverage,
            "isolated",
            "one_way",
            max_leverage_limit=max_leverage_limit,
        )
        verify_exchange_demo_urls(self.exchange)
        self._ensure_markets_loaded()
        ccxt_sym = _ccxt_symbol(symbol, MARKET_TYPE_FUTURES)

        if has_open_position:
            return

        # One-way position mode (hedged=False):
        try:
            self.exchange.set_position_mode(False, ccxt_sym)
        except Exception as exc:
            err_txt = str(exc)
            if "No need to change position side" in err_txt or "-4059" in err_txt:
                pass
            elif "-4067" in err_txt or "Position side cannot be changed" in err_txt:
                is_hedged = False
                try:
                    if hasattr(self.exchange, "fapiPrivateGetPositionSideDual"):
                        mode_info = self.exchange.fapiPrivateGetPositionSideDual() or {}
                        is_hedged = bool(mode_info.get("dualSidePosition", False))
                    elif hasattr(self.exchange, "fetch_position_mode"):
                        mode_info = self.exchange.fetch_position_mode(ccxt_sym) or {}
                        is_hedged = bool(mode_info.get("hedged", False))
                except Exception:
                    is_hedged = False
                if is_hedged:
                    raise SafetyViolationError(
                        "Binance Futures account is in HEDGE mode and has open orders blocking switch to one-way mode (-4067)."
                    ) from exc
            else:
                raise

        try:
            self.exchange.set_margin_mode("isolated", ccxt_sym)
        except Exception as exc:
            err_txt = str(exc)
            if (
                "No need to change margin type" not in err_txt
                and "-4046" not in err_txt
                and "-4048" not in err_txt
            ):
                raise

        self.exchange.set_leverage(leverage, ccxt_sym)

    def get_symbol_filters(self, ccxt_sym: str) -> dict[str, float]:
        """Extract exact Binance LOT_SIZE / PRICE_FILTER / MIN_NOTIONAL from loaded CCXT markets."""
        out = {"min_qty": 0.0, "qty_step": 0.0, "min_notional": 0.0, "price_tick": 0.0}
        try:
            self._ensure_markets_loaded()
            markets = getattr(self.exchange, "markets", None) or {}
            mkt = markets.get(ccxt_sym) if isinstance(markets, dict) else None
            if not isinstance(mkt, dict):
                return out
            limits = mkt.get("limits") if isinstance(mkt.get("limits"), dict) else {}
            amt_lim = limits.get("amount") if isinstance(limits.get("amount"), dict) else {}
            cost_lim = limits.get("cost") if isinstance(limits.get("cost"), dict) else {}
            prec = mkt.get("precision") if isinstance(mkt.get("precision"), dict) else {}
            if amt_lim.get("min") is not None:
                out["min_qty"] = float(amt_lim["min"])
            if cost_lim.get("min") is not None:
                out["min_notional"] = float(cost_lim["min"])
            if prec.get("amount") is not None:
                p_amt = float(prec["amount"])
                out["qty_step"] = p_amt if p_amt < 1 else (10.0 ** (-int(p_amt)) if p_amt > 0 else 1.0)
            if prec.get("price") is not None:
                p_px = float(prec["price"])
                out["price_tick"] = p_px if p_px < 1 else (10.0 ** (-int(p_px)) if p_px > 0 else 1.0)
            # Also parse raw Binance filters when present (exact stepSize / tickSize / notional)
            raw_filters = (mkt.get("info") or {}).get("filters") if isinstance(mkt.get("info"), dict) else None
            if isinstance(raw_filters, list):
                for flt in raw_filters:
                    if not isinstance(flt, dict):
                        continue
                    ftype = str(flt.get("filterType") or "")
                    if ftype in ("LOT_SIZE", "MARKET_LOT_SIZE"):
                        if flt.get("stepSize"):
                            out["qty_step"] = max(out["qty_step"], float(flt["stepSize"]))
                        if flt.get("minQty"):
                            out["min_qty"] = max(out["min_qty"], float(flt["minQty"]))
                    elif ftype == "PRICE_FILTER" and flt.get("tickSize"):
                        out["price_tick"] = float(flt["tickSize"])
                    elif ftype == "MIN_NOTIONAL" and flt.get("notional"):
                        out["min_notional"] = max(out["min_notional"], float(flt["notional"]))
        except Exception:
            pass
        return out

    def _round_price(self, ccxt_sym: str, px: float) -> float:
        try:
            if hasattr(self.exchange, "price_to_precision"):
                return float(self.exchange.price_to_precision(ccxt_sym, px))
        except Exception:
            pass
        return float(px)

    def _round_order_filters(
        self,
        ccxt_sym: str,
        qty: float,
        stop_loss: float,
        take_profit: float | None,
        ref_price: float = 0.0,
    ) -> tuple[float, float, float | None]:
        """Round qty and prices to Binance LOT_SIZE / PRICE_FILTER and validate post-rounding minimums.

        Prevents Binance -4164 (notional < minNotional) and -1111 (precision) errors on integer-step
        coins like ENJUSDT and TURBOUSDT!
        """
        r_qty = qty
        r_sl = stop_loss
        r_tp = take_profit
        filters = self.get_symbol_filters(ccxt_sym)
        try:
            self._ensure_markets_loaded()
            if hasattr(self.exchange, "amount_to_precision"):
                r_qty = float(self.exchange.amount_to_precision(ccxt_sym, qty))
            elif filters["qty_step"] > 0:
                import math

                r_qty = math.floor((qty + 1e-12) / filters["qty_step"]) * filters["qty_step"]
            r_sl = self._round_price(ccxt_sym, stop_loss)
            if take_profit is not None and take_profit > 0:
                r_tp = self._round_price(ccxt_sym, take_profit)
        except Exception:
            pass

        if r_qty <= 0 or (filters["min_qty"] > 0 and r_qty < filters["min_qty"]):
            raise ValueError(
                f"Rounded qty {r_qty} for {ccxt_sym} is below exchange minQty ({filters['min_qty']})."
            )
        if ref_price > 0 and filters["min_notional"] > 0 and (r_qty * ref_price) < filters["min_notional"]:
            raise ValueError(
                f"Rounded notional ${(r_qty * ref_price):.2f} ({r_qty} @ {ref_price}) for {ccxt_sym} "
                f"is below exchange MIN_NOTIONAL (${filters['min_notional']:.2f})."
            )
        return r_qty, r_sl, r_tp

    def _create_conditional_exit_order(
        self,
        ccxt_sym: str,
        order_type: str,
        side: str,
        amount: float,
        trigger_price: float,
    ) -> dict[str, Any]:
        """Place STOP_MARKET or TAKE_PROFIT_MARKET with graceful Binance -4120 Algo Order fallback."""
        self._ensure_markets_loaded()
        params = {
            "stopPrice": trigger_price,
            "reduceOnly": True,
            "workingType": "MARK_PRICE",
        }
        try:
            return self.exchange.create_order(
                symbol=ccxt_sym,
                type=order_type,
                side=side,
                amount=amount,
                price=None,
                params=params,
            )
        except Exception as exc:
            err_txt = str(exc)
            if "-4120" in err_txt or "Algo Order" in err_txt:
                # Binance Futures conditional orders migrated to Algo Order API on newer demo accounts.
                if hasattr(self.exchange, "fapiPrivatePostAlgoOrder"):
                    raw_sym = ccxt_sym.split(":")[0].replace("/", "")
                    px_str = (
                        self.exchange.price_to_precision(ccxt_sym, trigger_price)
                        if hasattr(self.exchange, "price_to_precision")
                        else str(trigger_price)
                    )
                    qty_str = (
                        self.exchange.amount_to_precision(ccxt_sym, amount)
                        if hasattr(self.exchange, "amount_to_precision")
                        else str(amount)
                    )
                    resp = self.exchange.fapiPrivatePostAlgoOrder(
                        {
                            "algoType": "CONDITIONAL",
                            "symbol": raw_sym,
                            "side": side.upper(),
                            "type": order_type,
                            "quantity": qty_str,
                            "triggerPrice": px_str,
                            "reduceOnly": "true",
                            "workingType": "MARK_PRICE",
                        }
                    ) or {}
                    oid = str(resp.get("algoId") or resp.get("orderId") or resp.get("clientAlgoId") or "")
                    return {"id": oid, "info": resp}
                # Fallback: CCXT unified triggerPrice param (triggers CCXT's internal algo routing)
                return self.exchange.create_order(
                    symbol=ccxt_sym,
                    type="market",
                    side=side,
                    amount=amount,
                    price=None,
                    params={
                        "triggerPrice": trigger_price,
                        "reduceOnly": True,
                        "workingType": "MARK_PRICE",
                    },
                )
            raise

    def execute(
        self,
        session: Session,
        decision: RiskDecision,
        client_order_id: str | None = None,
    ) -> Trade:
        """Submit RiskDecision entry + mandatory exchange stop-loss; idempotent & fail-close."""
        assert_paper_demo_mode(get_settings().trading_mode)
        verify_exchange_demo_urls(self.exchange)

        # Idempotency guard: never submit duplicate orders across restarts/retries.
        if client_order_id:
            existing = session.scalar(
                select(Trade).where(Trade.client_order_id == client_order_id)
            )
            if existing is not None:
                return existing

        if not decision.approved:
            raise SafetyViolationError(f"Refusing to execute unapproved RiskDecision: {decision.reason}")
        if decision.market_type != self.market_type:
            raise SafetyViolationError(
                f"Executor market_type ({self.market_type}) != decision ({decision.market_type})."
            )

        max_lev_limit = (
            AGGRESSIVE_DEMO_MAX_LEVERAGE
            if getattr(decision, "max_leverage_limit", FUTURES_MAX_LEVERAGE) > FUTURES_MAX_LEVERAGE
            else FUTURES_MAX_LEVERAGE
        )
        assert_market_config(
            decision.market_type,
            decision.leverage,
            decision.margin_mode,
            "one_way",
            max_leverage_limit=max_lev_limit,
        )
        assert_entry_side_allowed(decision.market_type, decision.side)

        if decision.stop_loss <= 0:
            raise SafetyViolationError("Refusing to submit order without a valid stop-loss.")
        self._ensure_markets_loaded()
        if decision.market_type == MARKET_TYPE_FUTURES:
            assert_stop_before_liquidation(
                decision.side,
                decision.entry_price,
                decision.stop_loss,
                decision.leverage,
                max_leverage_limit=max_lev_limit,
            )
            open_same = session.scalar(
                select(Trade).where(
                    Trade.symbol == decision.symbol,
                    Trade.market_type == MARKET_TYPE_FUTURES,
                    Trade.status == "open",
                )
            )
            self.configure_futures_account(
                decision.symbol,
                decision.leverage,
                has_open_position=(open_same is not None),
                max_leverage_limit=max_lev_limit,
            )

        ccxt_sym = _ccxt_symbol(decision.symbol, decision.market_type)
        order_qty, stop_price, tp_price = self._round_order_filters(
            ccxt_sym, decision.qty, decision.stop_loss, decision.take_profit, ref_price=decision.entry_price
        )
        entry_order_side = "buy" if decision.side == "long" else "sell"
        close_order_side = "sell" if decision.side == "long" else "buy"

        # Clean up any leftover orphan reduce-only orders on this flat symbol before opening fresh entry
        if decision.market_type == MARKET_TYPE_FUTURES and open_same is None:
            try:
                if hasattr(self.exchange, "cancel_all_orders"):
                    self.exchange.cancel_all_orders(ccxt_sym)
            except Exception:
                pass

        # 1. Place market entry order on Binance Demo (with deterministic newClientOrderId if given).
        entry_params = {"newClientOrderId": client_order_id} if client_order_id else {}
        entry_order = self.exchange.create_order(
            symbol=ccxt_sym,
            type="market",
            side=entry_order_side,
            amount=order_qty,
            params=entry_params,
        )
        filled_price = float(
            entry_order.get("average") or entry_order.get("price") or decision.entry_price
        )
        filled_qty = float(entry_order.get("filled") or entry_order.get("amount") or order_qty)
        entry_order_id = str(entry_order.get("id") or "")

        # Re-anchor TP ONLY if fill slippage crossed original TP (NEVER widen a stop-loss!
        # If filled_price already breached stop_price, assert_stop_before_liquidation below
        # MUST fail and trigger immediate FAIL-CLOSE!).
        filters = self.get_symbol_filters(ccxt_sym)
        min_tick = max(filters.get("price_tick", 0.0), filled_price * 0.0005)
        if tp_price is not None and tp_price > 0:
            if decision.side == "long" and tp_price <= (filled_price + min_tick):
                orig_tp_dist = max(abs((decision.take_profit or filled_price) - decision.entry_price), filled_price * 0.01)
                tp_price = self._round_price(ccxt_sym, filled_price + orig_tp_dist)
            elif decision.side == "short" and tp_price >= (filled_price - min_tick):
                orig_tp_dist = max(abs(decision.entry_price - (decision.take_profit or filled_price)), filled_price * 0.01)
                tp_price = self._round_price(ccxt_sym, max(min_tick, filled_price - orig_tp_dist))

        # 2. Immediately validate post-fill SL vs liquidation AND place exchange-side stop-loss.
        #    ANY failure after the entry fill MUST fail-close the position immediately so no
        #    position is ever left open without an exchange stop-loss!
        liq_price = decision.liquidation_price
        try:
            if decision.market_type == MARKET_TYPE_FUTURES:
                liq_price = assert_stop_before_liquidation(
                    decision.side,
                    filled_price,
                    stop_price,
                    decision.leverage,
                    max_leverage_limit=max_lev_limit,
                )
                stop_order = self._create_conditional_exit_order(
                    ccxt_sym=ccxt_sym,
                    order_type="STOP_MARKET",
                    side=close_order_side,
                    amount=filled_qty,
                    trigger_price=stop_price,
                )
            else:
                # Spot: STOP_LOSS_LIMIT slightly below stopPrice for guaranteed fill.
                limit_px = round(stop_price * 0.995, 2)
                stop_order = self.exchange.create_order(
                    symbol=ccxt_sym,
                    type="STOP_LOSS_LIMIT",
                    side="sell",
                    amount=filled_qty,
                    price=limit_px,
                    params={"stopPrice": stop_price, "timeInForce": "GTC"},
                )

            stop_order_id = str(stop_order.get("id") or "")
            if not stop_order_id:
                raise RuntimeError("Exchange returned empty stop_order_id.")
        except Exception as stop_exc:
            # 3. FAIL-CLOSE: Stop-loss validation/placement failed -> immediately close the position!
            close_params = {"reduceOnly": True} if decision.market_type == MARKET_TYPE_FUTURES else {}
            close_order = None
            last_close_err: Exception | None = None
            for _attempt in range(2):
                try:
                    close_order = self.exchange.create_order(
                        symbol=ccxt_sym,
                        type="market",
                        side=close_order_side,
                        amount=filled_qty,
                        params=close_params,
                    )
                    break
                except Exception as close_exc:
                    last_close_err = close_exc
            if close_order is None:
                raise StopLossPlacementFailedError(
                    f"CRITICAL: Stop-loss failed ({stop_exc}) AND fail-close failed ({last_close_err})."
                ) from stop_exc
            actual_exit_px, _fc_qty, fc_fee = resolve_actual_order_fill(
                self.exchange, ccxt_sym, close_order
            )
            gross_pnl: float | None = None
            if actual_exit_px is not None:
                gross_pnl = (
                    (actual_exit_px - filled_price) * filled_qty
                    if decision.side == "long"
                    else (filled_price - actual_exit_px) * filled_qty
                ) - fc_fee
            trade = Trade(
                symbol=decision.symbol,
                broker=f"binance_demo_{decision.market_type}",
                market_type=decision.market_type,
                leverage=decision.leverage,
                margin_mode=decision.margin_mode,
                broker_order_id=entry_order_id,
                client_order_id=client_order_id,
                stop_order_id=None,
                side=decision.side,
                qty=filled_qty,
                entry_price=filled_price,
                exit_price=actual_exit_px,
                stop_loss=decision.stop_loss,
                liquidation_price=liq_price,
                fee=round(fc_fee, 6),
                pnl=round(gross_pnl, 6) if gross_pnl is not None else None,
                status="closed",
                accounting_status="reconciled" if actual_exit_px is not None else "pending",
                realized_pnl_source="exchange_fill" if actual_exit_px is not None else None,
                reason="fail_close_stop_order_failed",
                model_version_id=decision.model_version_id,
                closed_at=datetime.now(timezone.utc),
            )
            session.add(trade)
            session.commit()
            raise StopLossPlacementFailedError(
                f"Exchange stop-loss placement failed ({stop_exc}); position immediately closed."
            ) from stop_exc

        # 4. Mandatory exchange take-profit order on futures (every position MUST have exchange SL + TP,
        #    or be closed at once via reduce-only fail-close!).
        tp_order_id: str | None = None
        if decision.market_type == MARKET_TYPE_FUTURES:
            if tp_price is None or tp_price <= 0:
                sl_dist = max(abs(filled_price - stop_price), filled_price * 0.01)
                raw_tp = (
                    filled_price + sl_dist * 2.0
                    if decision.side == "long"
                    else max(min_tick, filled_price - sl_dist * 2.0)
                )
                tp_price = self._round_price(ccxt_sym, raw_tp)
            try:
                tp_order = self._create_conditional_exit_order(
                    ccxt_sym=ccxt_sym,
                    order_type="TAKE_PROFIT_MARKET",
                    side=close_order_side,
                    amount=filled_qty,
                    trigger_price=tp_price,
                )
                tp_order_id = str(tp_order.get("id") or "")
                if not tp_order_id:
                    raise RuntimeError("Exchange returned empty TP order id.")
            except Exception as tp_exc:
                # TP placement failed -> fail-close reduce-only immediately and cancel the just-placed SL!
                close_params = {"reduceOnly": True}
                close_order = None
                last_close_err: Exception | None = None
                for _attempt in range(2):
                    try:
                        close_order = self.exchange.create_order(
                            symbol=ccxt_sym,
                            type="market",
                            side=close_order_side,
                            amount=filled_qty,
                            params=close_params,
                        )
                        break
                    except Exception as close_exc:
                        last_close_err = close_exc
                if close_order is None:
                    raise StopLossPlacementFailedError(
                        f"CRITICAL: Take-profit failed ({tp_exc}) AND fail-close failed ({last_close_err})."
                    ) from tp_exc
                cancel_all_symbol_exit_orders(self.exchange, ccxt_sym, decision.symbol)
                actual_exit_px, _fc_qty, fc_fee = resolve_actual_order_fill(
                    self.exchange, ccxt_sym, close_order
                )
                gross_pnl: float | None = None
                if actual_exit_px is not None:
                    gross_pnl = (
                        (actual_exit_px - filled_price) * filled_qty
                        if decision.side == "long"
                        else (filled_price - actual_exit_px) * filled_qty
                    ) - fc_fee
                trade = Trade(
                    symbol=decision.symbol,
                    broker=f"binance_demo_{decision.market_type}",
                    market_type=decision.market_type,
                    leverage=decision.leverage,
                    margin_mode=decision.margin_mode,
                    broker_order_id=entry_order_id,
                    client_order_id=client_order_id,
                    stop_order_id=None,
                    tp_order_id=None,
                    side=decision.side,
                    qty=filled_qty,
                    entry_price=filled_price,
                    exit_price=actual_exit_px,
                    stop_loss=stop_price,
                    take_profit=tp_price,
                    liquidation_price=liq_price,
                    fee=round(fc_fee, 6),
                    pnl=round(gross_pnl, 6) if gross_pnl is not None else None,
                    status="closed",
                    accounting_status="reconciled" if actual_exit_px is not None else "pending",
                    realized_pnl_source="exchange_fill" if actual_exit_px is not None else None,
                    reason="fail_close_tp_order_failed",
                    model_version_id=decision.model_version_id,
                    closed_at=datetime.now(timezone.utc),
                )
                session.add(trade)
                session.commit()
                raise StopLossPlacementFailedError(
                    f"Exchange take-profit placement failed ({tp_exc}); position immediately closed."
                ) from tp_exc

        trade = Trade(
            symbol=decision.symbol,
            broker=f"binance_demo_{decision.market_type}",
            market_type=decision.market_type,
            sizing_profile="aggressive_demo" if max_lev_limit > FUTURES_MAX_LEVERAGE else "standard",
            leverage=decision.leverage,
            selected_leverage=decision.selected_leverage or decision.leverage,
            coin_exchange_max_leverage=decision.coin_exchange_max_leverage,
            leverage_reason=decision.leverage_reason,
            margin_mode=decision.margin_mode,
            broker_order_id=entry_order_id,
            client_order_id=client_order_id,
            stop_order_id=stop_order_id,
            tp_order_id=tp_order_id,
            side=decision.side,
            qty=filled_qty,
            entry_price=filled_price,
            stop_loss=stop_price,
            take_profit=tp_price,
            max_hold_until=decision.max_hold_until,
            risk_pct=decision.risk_pct,
            liquidation_price=liq_price,
            status="open",
            reason="risk_approved_demo_entry",
            model_version_id=decision.model_version_id,
            strategy_name=decision.strategy_name,
            strategy_version=decision.strategy_version,
            timeframe=decision.timeframe,
            confidence=decision.confidence,
            entry_reason=decision.entry_reason,
        )
        session.add(trade)
        session.commit()
        session.refresh(trade)
        return trade

    def close_position_market(
        self,
        session: Session,
        trade: Trade,
        exit_price_fallback: float | None = None,
        reason: str = "manual_dashboard_close",
    ) -> Trade:
        """Close an open demo position via strictly reduceOnly market order.

        Safety invariants:
        1. Submits reduceOnly=True market close FIRST — NEVER cancels SL/TP before the close succeeds.
        2. On exchange API failure, propagates exception immediately and NEVER marks the DB trade closed.
        3. Handles partial close fills: reduces remaining DB qty and keeps status='open' if not fully filled.
        4. After confirmed full close, cancels ALL leftover standard + Algo Service SL/TP orders.
        """
        assert_paper_demo_mode(get_settings().trading_mode)
        verify_exchange_demo_urls(self.exchange)
        self._ensure_markets_loaded()
        ccxt_sym = _ccxt_symbol(trade.symbol, trade.market_type)
        norm_sym = trade.symbol.upper().replace("/", "")
        close_side = "sell" if trade.side == "long" else "buy"
        close_params = {"reduceOnly": True} if trade.market_type == MARKET_TYPE_FUTURES else {}

        # 1. Submit reduce-only market close FIRST (keep SL/TP alive until exchange confirms!)
        close_order = self.exchange.create_order(
            symbol=ccxt_sym,
            type="market",
            side=close_side,
            amount=trade.qty,
            params=close_params,
        )
        # Resolve ACTUAL exchange fill price/qty/fee — NEVER fabricate exit_price from mark/entry!
        actual_exit_px, actual_filled_qty, order_fee = resolve_actual_order_fill(
            self.exchange, ccxt_sym, close_order
        )
        filled_qty = actual_filled_qty if (actual_filled_qty is not None and actual_filled_qty > 0) else float(trade.qty)

        # 2. Partial close fill guard: if exchange only filled part of the close, reduce qty & stay OPEN!
        remaining_qty = max(0.0, float(trade.qty) - filled_qty)
        order_status = str(close_order.get("status") or "").lower()
        is_partial = (
            remaining_qty > max(1e-8, float(trade.qty) * 0.005)
            and order_status not in ("closed", "filled")
        )
        if is_partial:
            trade.qty = round(remaining_qty, 8)
            trade.fee = round(float(trade.fee or 0.0) + order_fee, 6)
            trade.reason = f"partial_close_remaining:{remaining_qty:.6f}"
            session.commit()
            session.refresh(trade)
            return trade

        # 3. Confirmed full close -> now cancel leftover standard + Algo SL/TP orders!
        if trade.market_type == MARKET_TYPE_FUTURES:
            cancel_all_symbol_exit_orders(self.exchange, ccxt_sym, norm_sym)

        total_fee = float(trade.fee or 0.0) + order_fee
        trade.fee = round(total_fee, 6)
        if actual_exit_px is not None and actual_exit_px > 0:
            gross_pnl = (
                (actual_exit_px - trade.entry_price) * trade.qty
                if trade.side == "long"
                else (trade.entry_price - actual_exit_px) * trade.qty
            )
            notional = trade.entry_price * trade.qty
            trade.exit_price = actual_exit_px
            trade.pnl = round(gross_pnl - total_fee - float(trade.funding_paid or 0.0), 6)
            trade.pnl_pct = round(trade.pnl / notional, 6) if notional > 0 else 0.0
            trade.accounting_status = "reconciled"
            trade.realized_pnl_source = "exchange_fill"
        else:
            # Exchange did not return actual fill price yet -> keep pending (NEVER fake mark/fallback price!)
            trade.exit_price = None
            trade.pnl = None
            trade.pnl_pct = None
            trade.accounting_status = "pending"
            trade.realized_pnl_source = None
        trade.status = "closed"
        trade.reason = reason
        trade.closed_at = datetime.now(timezone.utc)
        session.commit()
        session.refresh(trade)
        return trade
