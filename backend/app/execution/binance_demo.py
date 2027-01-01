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
from typing import Any

import ccxt
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db.models import Trade
from app.risk.engine import RiskDecision
from app.safety import (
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
        self, symbol: str, leverage: int, has_open_position: bool = False
    ) -> None:
        """Enforce one-way mode, isolated margin, and leverage <= 20x on Binance USDT-M Demo.

        Skips margin-mode/leverage calls when an open position already exists on `symbol`
        to avoid Binance error -4161 (leverage/margin change forbidden with open position).
        """
        assert_market_config(MARKET_TYPE_FUTURES, leverage, "isolated", "one_way")
        verify_exchange_demo_urls(self.exchange)
        self._ensure_markets_loaded()
        ccxt_sym = _ccxt_symbol(symbol, MARKET_TYPE_FUTURES)

        if has_open_position:
            return

        # One-way position mode (hedged=False):
        # Binance raises -4059 if already one-way, or -4067 ("Position side cannot be changed
        # if there exists open orders") when another open order exists on the account even if
        # the account is ALREADY in one-way mode. Verify one-way mode instead of failing!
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
            if "No need to change margin type" not in str(exc) and "-4046" not in str(exc):
                raise

        self.exchange.set_leverage(leverage, ccxt_sym)

    def _round_order_filters(
        self, ccxt_sym: str, qty: float, stop_loss: float, take_profit: float | None
    ) -> tuple[float, float, float | None]:
        """Round qty and prices to Binance LOT_SIZE / PRICE_FILTER when markets metadata exists."""
        r_qty = qty
        r_sl = stop_loss
        r_tp = take_profit
        try:
            self._ensure_markets_loaded()
            if hasattr(self.exchange, "amount_to_precision"):
                r_qty = float(self.exchange.amount_to_precision(ccxt_sym, qty))
            if hasattr(self.exchange, "price_to_precision"):
                r_sl = float(self.exchange.price_to_precision(ccxt_sym, stop_loss))
                if take_profit is not None and take_profit > 0:
                    r_tp = float(self.exchange.price_to_precision(ccxt_sym, take_profit))
        except Exception:
            # Mock exchanges or un-loaded metadata gracefully fall back to original precision.
            pass
        return r_qty, r_sl, r_tp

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

        assert_market_config(
            decision.market_type, decision.leverage, decision.margin_mode, "one_way"
        )
        assert_entry_side_allowed(decision.market_type, decision.side)

        if decision.stop_loss <= 0:
            raise SafetyViolationError("Refusing to submit order without a valid stop-loss.")
        self._ensure_markets_loaded()
        if decision.market_type == MARKET_TYPE_FUTURES:
            assert_stop_before_liquidation(
                decision.side, decision.entry_price, decision.stop_loss, decision.leverage
            )
            open_same = session.scalar(
                select(Trade).where(
                    Trade.symbol == decision.symbol,
                    Trade.market_type == MARKET_TYPE_FUTURES,
                    Trade.status == "open",
                )
            )
            self.configure_futures_account(
                decision.symbol, decision.leverage, has_open_position=(open_same is not None)
            )

        ccxt_sym = _ccxt_symbol(decision.symbol, decision.market_type)
        order_qty, stop_price, tp_price = self._round_order_filters(
            ccxt_sym, decision.qty, decision.stop_loss, decision.take_profit
        )
        entry_order_side = "buy" if decision.side == "long" else "sell"
        close_order_side = "sell" if decision.side == "long" else "buy"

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

        # 2. Immediately validate post-fill SL vs liquidation AND place exchange-side stop-loss.
        #    ANY failure after the entry fill MUST fail-close the position immediately so no
        #    position is ever left open without an exchange stop-loss!
        liq_price = decision.liquidation_price
        try:
            if decision.market_type == MARKET_TYPE_FUTURES:
                liq_price = assert_stop_before_liquidation(
                    decision.side, filled_price, stop_price, decision.leverage
                )
                stop_order = self.exchange.create_order(
                    symbol=ccxt_sym,
                    type="STOP_MARKET",
                    side=close_order_side,
                    amount=filled_qty,
                    price=None,
                    params={
                        "stopPrice": stop_price,
                        "reduceOnly": True,
                        "workingType": "MARK_PRICE",
                    },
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
            exit_price = float(
                close_order.get("average") or close_order.get("price") or filled_price
            )
            gross_pnl = (
                (exit_price - filled_price) * filled_qty
                if decision.side == "long"
                else (filled_price - exit_price) * filled_qty
            )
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
                exit_price=exit_price,
                stop_loss=decision.stop_loss,
                liquidation_price=liq_price,
                pnl=gross_pnl,
                status="closed",
                reason="fail_close_stop_order_failed",
                model_version_id=decision.model_version_id,
                closed_at=datetime.now(timezone.utc),
            )
            session.add(trade)
            session.commit()
            raise StopLossPlacementFailedError(
                f"Exchange stop-loss placement failed ({stop_exc}); position immediately closed."
            ) from stop_exc

        # 4. Optional exchange take-profit order (never blocks or jeopardizes active SL).
        if decision.market_type == MARKET_TYPE_FUTURES and tp_price is not None and tp_price > 0:
            try:
                self.exchange.create_order(
                    symbol=ccxt_sym,
                    type="TAKE_PROFIT_MARKET",
                    side=close_order_side,
                    amount=filled_qty,
                    price=None,
                    params={
                        "stopPrice": tp_price,
                        "reduceOnly": True,
                        "workingType": "MARK_PRICE",
                    },
                )
            except Exception:
                pass

        trade = Trade(
            symbol=decision.symbol,
            broker=f"binance_demo_{decision.market_type}",
            market_type=decision.market_type,
            leverage=decision.leverage,
            selected_leverage=decision.selected_leverage or decision.leverage,
            coin_exchange_max_leverage=decision.coin_exchange_max_leverage,
            leverage_reason=decision.leverage_reason,
            margin_mode=decision.margin_mode,
            broker_order_id=entry_order_id,
            client_order_id=client_order_id,
            stop_order_id=stop_order_id,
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
        """Close an open demo position via reduceOnly market order and mark DB trade closed."""
        assert_paper_demo_mode(get_settings().trading_mode)
        verify_exchange_demo_urls(self.exchange)
        self._ensure_markets_loaded()
        ccxt_sym = _ccxt_symbol(trade.symbol, trade.market_type)
        close_side = "sell" if trade.side == "long" else "buy"
        close_params = {"reduceOnly": True} if trade.market_type == MARKET_TYPE_FUTURES else {}

        filled_exit = exit_price_fallback or trade.entry_price
        try:
            if hasattr(self.exchange, "cancel_all_orders"):
                self.exchange.cancel_all_orders(ccxt_sym)
        except Exception:
            pass
        close_order = self.exchange.create_order(
            symbol=ccxt_sym,
            type="market",
            side=close_side,
            amount=trade.qty,
            params=close_params,
        )
        filled_exit = float(
            close_order.get("average") or close_order.get("price") or filled_exit
        )
        gross_pnl = (
            (filled_exit - trade.entry_price) * trade.qty
            if trade.side == "long"
            else (trade.entry_price - filled_exit) * trade.qty
        )
        notional = trade.entry_price * trade.qty
        trade.exit_price = filled_exit
        trade.pnl = gross_pnl - float(trade.fee or 0.0) - float(trade.funding_paid or 0.0)
        trade.pnl_pct = (trade.pnl / notional) if notional > 0 else 0.0
        trade.status = "closed"
        trade.reason = reason
        trade.closed_at = datetime.now(timezone.utc)
        session.commit()
        session.refresh(trade)
        return trade
