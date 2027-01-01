"""Live Demo-Only Account Summary, Real-Time Forming Candles, Active Positions,
Manual Close, and Full-Market Screener Helpers (demo-fapi.binance.com & demo-api.binance.com ONLY).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import math
import time
from typing import Any
import uuid

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.collector.binance_public import (
    BINANCE_DEMO_FUTURES_KLINES_URL,
    BINANCE_DEMO_SPOT_KLINES_URL,
)
from app.collector.service import load_candles_df
from app.config import get_settings
from app.db.models import BotState, EquitySnapshot, ScannerSignal, Trade, TradingSettings
from app.execution.binance_demo import (
    BinanceDemoExecutor,
    _ccxt_symbol,
    build_binance_demo_client,
)
from app.observability.alerts import dispatch_alert
from app.observability.logging import record_system_log, redact_text
from app.risk.dynamic_leverage import get_leverage_bracket_cache
from app.risk.engine import RiskDecision
from app.runtime.reconciler import normalize_exchange_symbol
from app.safety import (
    ACCOUNT_ENV_DEMO,
    MARKET_TYPE_FUTURES,
    MARKET_TYPE_MT5_DEMO,
    MARKET_TYPE_SPOT,
    MAX_DAILY_LOSS_PCT,
    MAX_OPEN_TRADES,
    MAX_RISK_PER_TRADE_PCT,
    MAX_TOTAL_OPEN_RISK_PCT,
    SafetyViolationError,
    assert_binance_demo_url,
    assert_market_config,
    assert_paper_demo_mode,
    assert_stop_before_liquidation,
    estimate_isolated_liquidation_price,
)
from app.scanner.all_coin import ScreenedCoin, fetch_and_screen_all_usdtm_perpetuals
from app.scanner.universe import DEMO_FAPI_PREMIUM_INDEX

DEMO_SPOT_PRICE_URL = "https://demo-api.binance.com/api/v3/ticker/price"
DEMO_SPOT_TICKER_24HR_URL = "https://demo-api.binance.com/api/v3/ticker/24hr"
DEMO_SPOT_BOOK_TICKER_URL = "https://demo-api.binance.com/api/v3/ticker/bookTicker"
DEMO_FAPI_TICKER_24HR_URL = "https://demo-fapi.binance.com/fapi/v1/ticker/24hr"
DEMO_FAPI_BOOK_TICKER_URL = "https://demo-fapi.binance.com/fapi/v1/ticker/bookTicker"

ALLOWED_CHART_TIMEFRAMES: frozenset[str] = frozenset({"15m", "30m", "1h", "4h"})
TIMEFRAME_SECONDS: dict[str, int] = {"15m": 900, "30m": 1800, "1h": 3600, "4h": 14400}

# Lightweight in-memory TTL cache for full-market screener & mark prices (avoids rate limits)
_SYMBOLS_CACHE: dict[str, Any] = {"ts": 0.0, "all": [], "shortlist": []}
_MARK_PRICE_CACHE: dict[str, Any] = {"ts": 0.0, "prices": {}}
_TICKER_STALE_SECONDS = 15.0


def _safe_float(val: Any, default: float = 0.0) -> float:
    try:
        if val is None or val == "":
            return default
        f = float(val)
        return f if f == f else default
    except (TypeError, ValueError):
        return default


def parse_binance_demo_futures_balance(balance: dict[str, Any]) -> dict[str, float]:
    """Parse BOTH normalized CCXT balance['USDT'] AND raw Binance Futures `info` fields
    (availableBalance, totalWalletBalance, totalMarginBalance, totalUnrealizedProfit,
    totalInitialMargin) so Demo USDT balances always display accurately."""
    info = balance.get("info") if isinstance(balance.get("info"), dict) else {}
    usdt = balance.get("USDT") if isinstance(balance.get("USDT"), dict) else {}
    free_map = balance.get("free") if isinstance(balance.get("free"), dict) else {}
    total_map = balance.get("total") if isinstance(balance.get("total"), dict) else {}
    used_map = balance.get("used") if isinstance(balance.get("used"), dict) else {}

    # Also check info.assets[] USDT entry as a tertiary source.
    asset_usdt: dict[str, Any] = {}
    if isinstance(info.get("assets"), list):
        for a in info["assets"]:
            if isinstance(a, dict) and str(a.get("asset", "")).upper() == "USDT":
                asset_usdt = a
                break

    available = _safe_float(
        info.get("availableBalance"),
        _safe_float(
            asset_usdt.get("availableBalance"),
            _safe_float(usdt.get("free"), _safe_float(free_map.get("USDT"), 0.0)),
        ),
    )
    wallet = _safe_float(
        info.get("totalWalletBalance"),
        _safe_float(
            asset_usdt.get("walletBalance"),
            _safe_float(usdt.get("total"), _safe_float(total_map.get("USDT"), available)),
        ),
    )
    unrealized = _safe_float(
        info.get("totalUnrealizedProfit"),
        _safe_float(asset_usdt.get("unrealizedProfit"), 0.0),
    )
    margin_balance = _safe_float(
        info.get("totalMarginBalance"),
        _safe_float(asset_usdt.get("marginBalance"), wallet + unrealized),
    )
    margin_used = _safe_float(
        info.get("totalInitialMargin"),
        _safe_float(
            info.get("totalPositionInitialMargin"),
            _safe_float(
                asset_usdt.get("initialMargin"),
                _safe_float(usdt.get("used"), _safe_float(used_map.get("USDT"), 0.0)),
            ),
        ),
    )
    # Fallback: if normalized USDT total is larger than 0 while info was empty
    if wallet <= 0 and _safe_float(usdt.get("total")) > 0:
        wallet = _safe_float(usdt.get("total"))
        available = _safe_float(usdt.get("free"), wallet)
        margin_balance = wallet + unrealized

    pnl_pct = (unrealized / wallet) if wallet > 0 else 0.0
    return {
        "available_usdt": round(available, 4),
        "wallet_balance_usdt": round(wallet, 4),
        "margin_balance_usdt": round(margin_balance, 4),
        "margin_used_usdt": round(margin_used, 4),
        "free_margin_usdt": round(max(margin_balance - margin_used, 0.0), 4),
        "total_unrealized_pnl_usdt": round(unrealized, 4),
        "total_unrealized_pnl_pct": round(pnl_pct, 6),
    }


def fetch_live_account_summary(
    session: Session,
    futures_exchange: Any | None = None,
    spot_exchange: Any | None = None,
) -> dict[str, Any]:
    """Fetch live Binance Demo Futures + Spot account balances & compute DB risk gauges."""
    assert_paper_demo_mode(get_settings().trading_mode)
    settings = get_settings()
    now = datetime.now(timezone.utc)
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)

    # DB-level trade & risk stats (strictly account_env='demo')
    open_trades = list(
        session.scalars(
            select(Trade).where(
                Trade.account_env == ACCOUNT_ENV_DEMO,
                Trade.status == "open",
            )
        ).all()
    )
    closed_trades = list(
        session.scalars(
            select(Trade).where(
                Trade.account_env == ACCOUNT_ENV_DEMO,
                Trade.status == "closed",
            )
        ).all()
    )
    today_realized = sum(
        float(t.pnl or 0.0)
        for t in closed_trades
        if t.closed_at is not None and t.closed_at >= today_start
    )
    wins = sum(1 for t in closed_trades if (t.pnl or 0.0) > 0)
    win_rate = (wins / len(closed_trades)) if closed_trades else 0.0

    eq_snaps = list(
        session.scalars(
            select(EquitySnapshot)
            .where(EquitySnapshot.account_env == ACCOUNT_ENV_DEMO)
            .order_by(EquitySnapshot.timestamp.desc())
            .limit(200)
        ).all()
    )
    max_drawdown_pct = max((float(e.drawdown_pct) for e in eq_snaps), default=0.0)
    # Match Tab 4 (performance.py) drawdown when EquitySnapshot table is empty/sparse:
    # compute realized equity curve drawdown from closed demo trades using simulated capital base.
    if closed_trades:
        ts_row = session.get(TradingSettings, 1)
        start_cap = float(ts_row.simulated_capital_usdt) if ts_row else 100.0
        eq_val = start_cap
        peak_val = start_cap
        cum_pnl = 0.0
        ordered_closed = sorted(
            closed_trades,
            key=lambda t: t.closed_at or t.opened_at or now,
        )
        for tr in ordered_closed:
            cum_pnl += float(tr.pnl or 0.0)
            eq_val = start_cap + cum_pnl
            peak_val = max(peak_val, eq_val)
            dd = ((peak_val - eq_val) / peak_val) if peak_val > 0 else 0.0
            max_drawdown_pct = max(max_drawdown_pct, dd)

    degraded = False
    degraded_reasons: list[str] = []
    futures_metrics = {
        "available_usdt": 0.0,
        "wallet_balance_usdt": 0.0,
        "margin_balance_usdt": 0.0,
        "margin_used_usdt": 0.0,
        "free_margin_usdt": 0.0,
        "total_unrealized_pnl_usdt": 0.0,
        "total_unrealized_pnl_pct": 0.0,
    }
    spot_available = 0.0
    spot_total = 0.0
    exchange_open_keys: set[tuple[str, str]] = set()

    has_keys = bool(settings.binance_demo_api_key and settings.binance_demo_api_secret)
    if not has_keys and futures_exchange is None and spot_exchange is None:
        degraded = True
        degraded_reasons.append(
            "Binance Demo API keys not configured in .env; showing DB-only risk metrics."
        )
    else:
        # 1. Futures balance
        try:
            fx = futures_exchange or build_binance_demo_client(MARKET_TYPE_FUTURES)
            f_bal = fx.fetch_balance()
            futures_metrics = parse_binance_demo_futures_balance(f_bal)
            # Track active non-zero exchange positions using the same normalized (symbol, market_type) key
            info_pos = (f_bal.get("info") or {}).get("positions") if isinstance(f_bal, dict) else None
            if isinstance(info_pos, list):
                for p in info_pos:
                    if abs(_safe_float(p.get("positionAmt"))) > 0:
                        norm_s = normalize_exchange_symbol(p.get("symbol"))
                        if norm_s:
                            exchange_open_keys.add((norm_s, MARKET_TYPE_FUTURES))
        except Exception as exc:
            degraded = True
            degraded_reasons.append(f"Futures demo balance unavailable: {redact_text(str(exc))}")

        # 2. Spot balance (best-effort; never breaks futures summary)
        try:
            sx = spot_exchange or build_binance_demo_client(MARKET_TYPE_SPOT)
            s_bal = sx.fetch_balance()
            s_usdt = s_bal.get("USDT") if isinstance(s_bal.get("USDT"), dict) else {}
            spot_available = round(_safe_float(s_usdt.get("free")), 4)
            spot_total = round(_safe_float(s_usdt.get("total"), spot_available), 4)
        except Exception as exc:
            # Spot failure alone is soft-degraded; keep futures metrics intact.
            degraded_reasons.append(f"Spot demo balance unavailable: {redact_text(str(exc))}")

    ref_equity = futures_metrics["wallet_balance_usdt"] or 10_000.0
    daily_loss_used_pct = max(0.0, (-today_realized / ref_equity)) if ref_equity > 0 else 0.0

    # Union of DB open demo positions and live exchange open positions -> matches /api/positions/live 1:1
    db_open_keys = {(normalize_exchange_symbol(t.symbol), t.market_type) for t in open_trades}
    reconciled_keys = db_open_keys | exchange_open_keys
    open_positions_count = len(reconciled_keys)
    exchange_only_count = len(exchange_open_keys - db_open_keys)
    total_open_risk_pct = (
        sum(float(t.risk_pct or 0.01) for t in open_trades) + exchange_only_count * 0.01
    )

    return {
        **futures_metrics,
        "spot_available_usdt": spot_available,
        "spot_total_usdt": spot_total,
        "total_equity_usdt": round(futures_metrics["margin_balance_usdt"] + spot_total, 4),
        "today_realized_pnl_usdt": round(today_realized, 4),
        "open_positions_count": open_positions_count,
        "max_open_trades": MAX_OPEN_TRADES,
        "total_open_risk_pct": round(total_open_risk_pct, 6),
        "max_total_open_risk_pct": MAX_TOTAL_OPEN_RISK_PCT,
        "daily_loss_used_pct": round(daily_loss_used_pct, 6),
        "max_daily_loss_pct": MAX_DAILY_LOSS_PCT,
        "win_rate": round(win_rate, 4),
        "closed_trades_count": len(closed_trades),
        "max_drawdown_pct": round(max_drawdown_pct, 6),
        "degraded": degraded,
        "degraded_reason": "; ".join(degraded_reasons) if degraded_reasons else None,
        "fetched_at_utc": now.isoformat(),
    }


def fetch_demo_mark_prices(
    symbols: list[str] | None = None,
    client: httpx.Client | None = None,
) -> dict[str, float]:
    """Fetch live USDT-M mark prices strictly from demo-fapi.binance.com (5s TTL cache)."""
    assert_binance_demo_url(DEMO_FAPI_PREMIUM_INDEX)
    now_mono = time.monotonic()
    if _MARK_PRICE_CACHE["prices"] and (now_mono - _MARK_PRICE_CACHE["ts"]) < 4.0:
        prices = _MARK_PRICE_CACHE["prices"]
        return {s: prices[s] for s in symbols if s in prices} if symbols else dict(prices)

    owns = client is None
    http = client or httpx.Client(timeout=8.0)
    try:
        resp = http.get(DEMO_FAPI_PREMIUM_INDEX)
        resp.raise_for_status()
        data = resp.json()
        parsed: dict[str, float] = {}
        if isinstance(data, list):
            for row in data:
                sym = str(row.get("symbol", "")).upper()
                mk = _safe_float(row.get("markPrice"))
                if sym and mk > 0:
                    parsed[sym] = mk
        if parsed:
            _MARK_PRICE_CACHE["prices"] = parsed
            _MARK_PRICE_CACHE["ts"] = now_mono
    except Exception:
        parsed = dict(_MARK_PRICE_CACHE["prices"])
    finally:
        if owns:
            http.close()

    return {s: parsed[s] for s in symbols if s in parsed} if symbols else parsed


def fetch_live_ticker(
    session: Session,
    symbol: str,
    market_type: str = MARKET_TYPE_FUTURES,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Fetch live demo ticker (mark, last, index, bid, ask, 24h change, server_time_ms, source).

    Strictly demo-fapi.binance.com / demo-api.binance.com ONLY; falls back to PostgreSQL with
    source='db_fallback' and stale flag if unreachable or for mt5_demo.
    """
    assert_paper_demo_mode(get_settings().trading_mode)
    sym = symbol.upper().strip()
    if not sym:
        raise ValueError("symbol is required.")
    if market_type not in (MARKET_TYPE_FUTURES, MARKET_TYPE_SPOT, MARKET_TYPE_MT5_DEMO):
        raise SafetyViolationError(f"Unsupported market_type={market_type!r}.")

    now = datetime.now(timezone.utc)
    now_ms = int(now.timestamp() * 1000)

    if market_type == MARKET_TYPE_FUTURES:
        assert_binance_demo_url(DEMO_FAPI_PREMIUM_INDEX)
        assert_binance_demo_url(DEMO_FAPI_TICKER_24HR_URL)
        assert_binance_demo_url(DEMO_FAPI_BOOK_TICKER_URL)
        owns = client is None
        http = client or httpx.Client(timeout=6.0)
        try:
            r_prem = http.get(DEMO_FAPI_PREMIUM_INDEX, params={"symbol": sym})
            r_prem.raise_for_status()
            prem = r_prem.json() if isinstance(r_prem.json(), dict) else {}

            mark_price = _safe_float(prem.get("markPrice"))
            index_price = _safe_float(prem.get("indexPrice"))
            server_time_ms = int(_safe_float(prem.get("time"), float(now_ms)))

            last_price = mark_price
            price_change_pct_24h = 0.0
            try:
                r_24 = http.get(DEMO_FAPI_TICKER_24HR_URL, params={"symbol": sym})
                if r_24.status_code == 200 and isinstance(r_24.json(), dict):
                    t24 = r_24.json()
                    lp = _safe_float(t24.get("lastPrice"))
                    if lp > 0:
                        last_price = lp
                    price_change_pct_24h = _safe_float(t24.get("priceChangePercent"))
            except Exception:
                pass

            bid = last_price
            ask = last_price
            try:
                r_bk = http.get(DEMO_FAPI_BOOK_TICKER_URL, params={"symbol": sym})
                if r_bk.status_code == 200 and isinstance(r_bk.json(), dict):
                    bk = r_bk.json()
                    bp = _safe_float(bk.get("bidPrice"))
                    ap = _safe_float(bk.get("askPrice"))
                    if bp > 0:
                        bid = bp
                    if ap > 0:
                        ask = ap
            except Exception:
                pass

            if mark_price > 0 or last_price > 0:
                eff_mark = mark_price if mark_price > 0 else last_price
                eff_last = last_price if last_price > 0 else eff_mark
                _MARK_PRICE_CACHE["prices"][sym] = eff_mark
                _MARK_PRICE_CACHE["ts"] = time.monotonic()
                return {
                    "symbol": sym,
                    "market_type": market_type,
                    "mark_price": eff_mark,
                    "last_price": eff_last,
                    "index_price": index_price if index_price > 0 else None,
                    "bid": bid if bid > 0 else eff_last,
                    "ask": ask if ask > 0 else eff_last,
                    "price_change_pct_24h": round(price_change_pct_24h, 4),
                    "server_time_ms": server_time_ms,
                    "source": "demo_fapi",
                    "stale": False,
                }
        except Exception:
            pass
        finally:
            if owns:
                http.close()

    elif market_type == MARKET_TYPE_SPOT:
        assert_binance_demo_url(DEMO_SPOT_TICKER_24HR_URL)
        assert_binance_demo_url(DEMO_SPOT_BOOK_TICKER_URL)
        owns = client is None
        http = client or httpx.Client(timeout=6.0)
        try:
            r_24 = http.get(DEMO_SPOT_TICKER_24HR_URL, params={"symbol": sym})
            r_24.raise_for_status()
            t24 = r_24.json() if isinstance(r_24.json(), dict) else {}
            last_price = _safe_float(t24.get("lastPrice"))
            price_change_pct_24h = _safe_float(t24.get("priceChangePercent"))
            server_time_ms = int(_safe_float(t24.get("closeTime"), float(now_ms)))
            bid = _safe_float(t24.get("bidPrice"), last_price)
            ask = _safe_float(t24.get("askPrice"), last_price)
            if bid <= 0 or ask <= 0:
                try:
                    r_bk = http.get(DEMO_SPOT_BOOK_TICKER_URL, params={"symbol": sym})
                    if r_bk.status_code == 200 and isinstance(r_bk.json(), dict):
                        bk = r_bk.json()
                        bid = _safe_float(bk.get("bidPrice"), last_price)
                        ask = _safe_float(bk.get("askPrice"), last_price)
                except Exception:
                    pass
            if last_price > 0:
                return {
                    "symbol": sym,
                    "market_type": market_type,
                    "mark_price": last_price,
                    "last_price": last_price,
                    "index_price": last_price,
                    "bid": bid if bid > 0 else last_price,
                    "ask": ask if ask > 0 else last_price,
                    "price_change_pct_24h": round(price_change_pct_24h, 4),
                    "server_time_ms": server_time_ms,
                    "source": "demo_spot",
                    "stale": False,
                }
        except Exception:
            pass
        finally:
            if owns:
                http.close()

    # DB fallback (used for mt5_demo or when Binance Demo REST is temporarily unreachable)
    latest_close = 0.0
    latest_ts_ms = now_ms
    stale = True
    for tf in ("30m", "1h", "15m", "4h"):
        db_df = load_candles_df(session, sym, market_type, tf)
        if not db_df.empty:
            last_row = db_df.iloc[-1]
            latest_close = float(last_row["close"])
            close_dt = last_row["close_time"]
            if hasattr(close_dt, "to_pydatetime"):
                close_dt = close_dt.to_pydatetime()
            if isinstance(close_dt, datetime):
                if close_dt.tzinfo is None:
                    close_dt = close_dt.replace(tzinfo=timezone.utc)
                latest_ts_ms = int(close_dt.timestamp() * 1000)
                stale = (now - close_dt).total_seconds() > _TICKER_STALE_SECONDS
            break

    return {
        "symbol": sym,
        "market_type": market_type,
        "mark_price": latest_close,
        "last_price": latest_close,
        "index_price": None,
        "bid": latest_close,
        "ask": latest_close,
        "price_change_pct_24h": 0.0,
        "server_time_ms": latest_ts_ms,
        "source": "db_fallback",
        "stale": stale,
    }


def _parse_binance_kline_rows(
    rows: list[Any], now_ms: int
) -> tuple[dict[int, dict[str, Any]], datetime | None, int | None]:
    parsed: dict[int, dict[str, Any]] = {}
    candle_close_utc: datetime | None = None
    seconds_to_close: int | None = None
    for k in rows or []:
        open_ms = int(k[0])
        close_ms = int(k[6])
        ot = open_ms // 1000
        is_closed = close_ms <= now_ms
        parsed[ot] = {
            "time": ot,
            "open": float(k[1]),
            "high": float(k[2]),
            "low": float(k[3]),
            "close": float(k[4]),
            "volume": float(k[5]),
            "is_closed": is_closed,
        }
        if not is_closed:
            candle_close_utc = datetime.fromtimestamp(close_ms / 1000.0, tz=timezone.utc)
            seconds_to_close = max(0, int((close_ms - now_ms) / 1000))
    return parsed, candle_close_utc, seconds_to_close


def fetch_live_candles_with_forming(
    session: Session,
    symbol: str,
    market_type: str = MARKET_TYPE_FUTURES,
    timeframe: str = "1h",
    limit: int = 1000,
    end_time_ms: int | None = None,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Return recent closed candles PLUS the live in-progress forming candle from Binance Demo,
    supporting >=1000-bar initial loads and backward pagination via `end_time_ms` (`endTime`).

    Aligned to the exact same demo price source as /api/market/ticker/live; flags source & staleness
    and never silently mixes stale or differently-scaled DB bars with live demo klines.
    NEVER writes unclosed candles to PostgreSQL!
    """
    assert_paper_demo_mode(get_settings().trading_mode)
    sym = symbol.upper().strip()
    tf = timeframe.lower().strip()
    if tf not in ALLOWED_CHART_TIMEFRAMES:
        raise ValueError(f"Unsupported timeframe={tf!r}. Allowed: {sorted(ALLOWED_CHART_TIMEFRAMES)}")
    lim = max(20, min(int(limit), 1500))
    now = datetime.now(timezone.utc)
    now_ms = int(now.timestamp() * 1000)
    step_sec = TIMEFRAME_SECONDS[tf]

    # Normalize end_time_ms if caller supplied UTC seconds (< 1e12)
    eff_end_ms: int | None = None
    if end_time_ms is not None:
        eff_end_ms = int(end_time_ms) * 1000 if int(end_time_ms) < 1_000_000_000_000 else int(end_time_ms)

    # Read DB candles (used for MT5 Demo or fallback when Binance Demo REST is unreachable)
    db_by_ts: dict[int, dict[str, Any]] = {}
    db_has_older = False
    db_df = load_candles_df(session, sym, market_type, tf)
    if not db_df.empty:
        if eff_end_ms is not None:
            end_dt = datetime.fromtimestamp(eff_end_ms / 1000.0, tz=timezone.utc)
            filtered_db = db_df[db_df["open_time"] <= end_dt]
            db_has_older = len(filtered_db) > lim
            slice_df = filtered_db.tail(lim)
        else:
            db_has_older = len(db_df) > lim
            slice_df = db_df.tail(lim)
        for row in slice_df.itertuples(index=False):
            ot = int(row.open_time.timestamp())
            db_by_ts[ot] = {
                "time": ot,
                "open": float(row.open),
                "high": float(row.high),
                "low": float(row.low),
                "close": float(row.close),
                "volume": float(row.volume),
                "is_closed": True,
            }

    candles_by_ts: dict[int, dict[str, Any]] = dict(db_by_ts)
    candle_close_utc: datetime | None = None
    seconds_to_close: int | None = None
    source = "db_fallback"
    stale = True
    price_scale_mismatch = False
    has_more = db_has_older

    if market_type in (MARKET_TYPE_FUTURES, MARKET_TYPE_SPOT):
        url = (
            BINANCE_DEMO_FUTURES_KLINES_URL
            if market_type == MARKET_TYPE_FUTURES
            else BINANCE_DEMO_SPOT_KLINES_URL
        )
        expected_source = "demo_fapi" if market_type == MARKET_TYPE_FUTURES else "demo_spot"
        assert_binance_demo_url(url)
        exchange_max_per_req = 1500 if market_type == MARKET_TYPE_FUTURES else 1000

        owns = client is None
        http = client or httpx.Client(timeout=12.0)
        try:
            # Paginate backward across Binance Demo chunks if lim exceeds single-request cap (e.g. Spot >1000)
            live_by_ts: dict[int, dict[str, Any]] = {}
            cursor_end_ms = eff_end_ms
            remaining = lim
            last_batch_len = 0
            last_batch_req = 0

            for _page in range(3):
                if remaining <= 0:
                    break
                req_lim = min(remaining, exchange_max_per_req)
                params: dict[str, Any] = {"symbol": sym, "interval": tf, "limit": req_lim}
                if cursor_end_ms is not None:
                    params["endTime"] = cursor_end_ms
                resp = http.get(url, params=params)
                resp.raise_for_status()
                rows = resp.json()
                last_batch_req = req_lim
                last_batch_len = len(rows) if isinstance(rows, list) else 0
                if not rows:
                    break
                page_map, c_close, s_close = _parse_binance_kline_rows(rows, now_ms)
                if c_close is not None and candle_close_utc is None:
                    candle_close_utc = c_close
                    seconds_to_close = s_close
                live_by_ts.update(page_map)
                remaining = lim - len(live_by_ts)
                if last_batch_len < req_lim:
                    break
                oldest_open_ms = int(rows[0][0])
                cursor_end_ms = oldest_open_ms - 1

            if live_by_ts:
                source = expected_source
                stale = False
                # Detect if DB had a mismatched price scale vs live Binance Demo
                if db_by_ts:
                    latest_db_ts = max(db_by_ts.keys())
                    db_ref = db_by_ts[latest_db_ts]["close"]
                    live_ref = live_by_ts[max(live_by_ts.keys())]["close"]
                    if live_ref > 0 and abs(db_ref - live_ref) / live_ref > 0.15:
                        price_scale_mismatch = True
                # Always use the pure live demo series when fetched so scales & pagination stay 100% consistent
                candles_by_ts = dict(live_by_ts)
                has_more = last_batch_len >= last_batch_req and last_batch_req > 0
            elif eff_end_ms is not None:
                # Exchange explicitly returned 0 older candles before endTime -> reached start of history!
                source = expected_source
                stale = False
                candles_by_ts = {}
                has_more = False
        except Exception:
            pass
        finally:
            if owns:
                http.close()

    ordered = [candles_by_ts[t] for t in sorted(candles_by_ts.keys())][-lim:]
    last_price = ordered[-1]["close"] if ordered else 0.0
    if source == "db_fallback" and ordered:
        last_close_ts = ordered[-1]["time"] + step_sec
        stale = (int(now.timestamp()) - last_close_ts) > _TICKER_STALE_SECONDS
    if seconds_to_close is None and ordered and eff_end_ms is None:
        next_close = ((int(now.timestamp()) // step_sec) + 1) * step_sec
        candle_close_utc = datetime.fromtimestamp(next_close, tz=timezone.utc)
        seconds_to_close = max(0, next_close - int(now.timestamp()))

    return {
        "symbol": sym,
        "market_type": market_type,
        "timeframe": tf,
        "candles": ordered,
        "count": len(ordered),
        "has_more": has_more,
        "oldest_time": ordered[0]["time"] if ordered else None,
        "newest_time": ordered[-1]["time"] if ordered else None,
        "last_price": last_price,
        "source": source,
        "stale": stale,
        "price_scale_mismatch": price_scale_mismatch,
        "server_time_ms": now_ms,
        "server_time_utc": now.isoformat(),
        "candle_close_time_utc": candle_close_utc.isoformat() if candle_close_utc else None,
        "seconds_to_close": seconds_to_close,
    }


def fetch_live_demo_exchange_positions(
    futures_exchange: Any | None = None,
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]], bool]:
    """Fetch live non-zero USDT-M Futures positions & open SL/TP orders from Binance Demo.

    Returns (positions_by_symbol, orders_by_symbol, exchange_checked).
    Strictly demo-fapi.binance.com via CCXT enable_demo_trading(True). Never crashes on missing keys.
    """
    settings = get_settings()
    if futures_exchange is None and not (
        settings.binance_demo_api_key and settings.binance_demo_api_secret
    ):
        return {}, {}, False

    try:
        ex = futures_exchange or build_binance_demo_client(MARKET_TYPE_FUTURES)
        if hasattr(ex, "options") and isinstance(ex.options, dict):
            ex.options["warnOnFetchOpenOrdersWithoutSymbol"] = False
            fo = ex.options.get("fetchOpenOrders")
            if isinstance(fo, dict):
                fo["warnWithoutSymbol"] = False
            else:
                ex.options["fetchOpenOrders"] = {"warnWithoutSymbol": False}

        raw_positions = ex.fetch_positions() if hasattr(ex, "fetch_positions") else []
        pos_map: dict[str, dict[str, Any]] = {}
        for p in raw_positions or []:
            if not isinstance(p, dict):
                continue
            info = p.get("info") if isinstance(p.get("info"), dict) else {}
            pos_amt = _safe_float(info.get("positionAmt"), 0.0)
            contracts = abs(_safe_float(p.get("contracts"), 0.0)) or abs(pos_amt)
            if contracts <= 0:
                continue
            sym = normalize_exchange_symbol(p.get("symbol") or info.get("symbol"))
            if not sym:
                continue
            raw_side = str(p.get("side") or "").lower()
            if raw_side in ("long", "short"):
                side = raw_side
            else:
                side = "long" if pos_amt >= 0 else "short"

            entry = _safe_float(p.get("entryPrice"), _safe_float(info.get("entryPrice"), 0.0))
            mark = _safe_float(p.get("markPrice"), _safe_float(info.get("markPrice"), entry))
            lev = max(1, int(round(_safe_float(p.get("leverage"), _safe_float(info.get("leverage"), 1.0)))))
            margin_mode = str(p.get("marginMode") or info.get("marginType") or "isolated").lower()
            notional = abs(_safe_float(p.get("notional"), _safe_float(info.get("notional"), entry * contracts)))
            margin_used = _safe_float(
                p.get("initialMargin"),
                _safe_float(
                    info.get("positionInitialMargin"),
                    _safe_float(info.get("isolatedWallet"), (notional / lev) if lev > 0 else notional),
                ),
            )
            unrealized_raw = p.get("unrealizedPnl")
            if unrealized_raw is None:
                unrealized_raw = info.get("unRealizedProfit")
            if unrealized_raw is not None and unrealized_raw != "":
                unrealized = _safe_float(unrealized_raw)
            else:
                unrealized = (mark - entry) * contracts if side == "long" else (entry - mark) * contracts
            liq = _safe_float(p.get("liquidationPrice"), _safe_float(info.get("liquidationPrice"), 0.0))
            ts_ms = int(_safe_float(p.get("timestamp"), _safe_float(info.get("updateTime"), 0.0)))

            pos_map[sym] = {
                "symbol": sym,
                "side": side,
                "qty": contracts,
                "entry_price": entry,
                "mark_price": mark,
                "leverage": lev,
                "margin_mode": margin_mode,
                "margin_used_usdt": margin_used,
                "notional_usdt": notional if notional > 0 else entry * contracts,
                "unrealized_pnl_usdt": unrealized,
                "liquidation_price": liq if liq > 0 else None,
                "timestamp_ms": ts_ms if ts_ms > 0 else None,
            }

        # Best-effort fetch of open SL / TP orders on Binance Demo (verify TP & SL exist on exchange)
        orders_map: dict[str, dict[str, Any]] = {}
        orders_checked = False
        if pos_map and hasattr(ex, "fetch_open_orders"):
            try:
                open_orders = ex.fetch_open_orders() or []
                orders_checked = True
                for o in open_orders:
                    if not isinstance(o, dict):
                        continue
                    o_info = o.get("info") if isinstance(o.get("info"), dict) else {}
                    sym = normalize_exchange_symbol(o.get("symbol") or o_info.get("symbol"))
                    if sym not in pos_map:
                        continue
                    otype = str(o.get("type") or o_info.get("type") or "").upper()
                    reduce_only = bool(
                        o.get("reduceOnly")
                        or str(o_info.get("reduceOnly", "")).lower() == "true"
                        or str(o_info.get("closePosition", "")).lower() == "true"
                    )
                    trigger_px = _safe_float(
                        o.get("triggerPrice"),
                        _safe_float(
                            o.get("stopPrice"),
                            _safe_float(o_info.get("stopPrice"), 0.0),
                        ),
                    )
                    limit_px = _safe_float(o.get("price"), _safe_float(o_info.get("price"), 0.0))
                    oid = str(o.get("id") or o_info.get("orderId") or "")
                    slot = orders_map.setdefault(sym, {})
                    if "TAKE_PROFIT" in otype and (trigger_px > 0 or limit_px > 0):
                        slot["take_profit"] = trigger_px if trigger_px > 0 else limit_px
                        slot["tp_order_id"] = oid
                        slot["tp_verified_on_exchange"] = True
                    elif "STOP" in otype and trigger_px > 0:
                        slot["stop_loss"] = trigger_px
                        slot["stop_order_id"] = oid
                        slot["sl_verified_on_exchange"] = True
                    elif otype == "LIMIT" and reduce_only and limit_px > 0 and "take_profit" not in slot:
                        # Reduce-only limit exit on profit side counts as exchange TP order
                        pos_side = pos_map[sym]["side"]
                        pos_entry = pos_map[sym]["entry_price"]
                        is_tp_side = (pos_side == "long" and limit_px > pos_entry) or (
                            pos_side == "short" and limit_px < pos_entry
                        )
                        if is_tp_side:
                            slot["take_profit"] = limit_px
                            slot["tp_order_id"] = oid
                            slot["tp_verified_on_exchange"] = True
            except Exception:
                orders_checked = False

        if orders_checked:
            for sym in pos_map:
                orders_map.setdefault(sym, {})["_orders_checked"] = True

        return pos_map, orders_map, True
    except Exception:
        return {}, {}, False


def fetch_live_positions(
    session: Session,
    mark_prices_override: dict[str, float] | None = None,
    client: httpx.Client | None = None,
    futures_exchange: Any | None = None,
) -> list[dict[str, Any]]:
    """Combine open demo DB trades WITH live Binance Demo exchange positions (handling BTC/USDT:USDT vs BTCUSDT).

    Returns every active position tagged with source: 'db+exchange' | 'exchange_only' | 'db_only'.
    NEVER drops an active Binance Demo position just because the DB row is missing or marked closed.
    """
    assert_paper_demo_mode(get_settings().trading_mode)
    open_trades = list(
        session.scalars(
            select(Trade)
            .where(Trade.account_env == ACCOUNT_ENV_DEMO, Trade.status == "open")
            .order_by(Trade.opened_at.desc())
        ).all()
    )

    # Fetch live non-zero positions directly from Binance Demo Futures (demo-fapi.binance.com)
    ex_pos_map, ex_orders_map, _ex_checked = fetch_live_demo_exchange_positions(
        futures_exchange=futures_exchange
    )

    if not open_trades and not ex_pos_map:
        return []

    fut_syms = sorted(
        {normalize_exchange_symbol(t.symbol) for t in open_trades if t.market_type == MARKET_TYPE_FUTURES}
        | set(ex_pos_map.keys())
    )
    mark_map = (
        dict(mark_prices_override)
        if mark_prices_override is not None
        else (fetch_demo_mark_prices(fut_syms, client=client) if fut_syms else {})
    )

    # Also check spot prices if any spot trade is open
    spot_syms = sorted({t.symbol for t in open_trades if t.market_type == MARKET_TYPE_SPOT})
    if spot_syms and mark_prices_override is None:
        assert_binance_demo_url(DEMO_SPOT_PRICE_URL)
        owns = client is None
        http = client or httpx.Client(timeout=8.0)
        try:
            for s in spot_syms:
                r = http.get(DEMO_SPOT_PRICE_URL, params={"symbol": s})
                if r.status_code == 200:
                    mark_map[f"spot:{s}"] = _safe_float(r.json().get("price"))
        except Exception:
            pass
        finally:
            if owns:
                http.close()

    results: list[dict[str, Any]] = []
    matched_ex_syms: set[str] = set()

    for t in open_trades:
        norm_sym = normalize_exchange_symbol(t.symbol)
        ex_pos = ex_pos_map.get(norm_sym) if t.market_type == MARKET_TYPE_FUTURES else None
        ex_ord = ex_orders_map.get(norm_sym, {}) if t.market_type == MARKET_TYPE_FUTURES else {}

        if ex_pos is not None:
            matched_ex_syms.add(norm_sym)
            source = "db+exchange"
            side = ex_pos["side"]
            qty = float(ex_pos["qty"])
            entry = float(ex_pos["entry_price"]) if ex_pos["entry_price"] > 0 else float(t.entry_price)
            mark = (
                mark_map.get(norm_sym)
                or float(ex_pos["mark_price"])
                or entry
            )
            lev = max(1, int(ex_pos["leverage"] or t.selected_leverage or t.leverage or 1))
            notional = float(ex_pos["notional_usdt"]) if ex_pos["notional_usdt"] > 0 else (entry * qty)
            margin_used = float(ex_pos["margin_used_usdt"]) if ex_pos["margin_used_usdt"] > 0 else (notional / lev)
            unrealized = (
                float(ex_pos["unrealized_pnl_usdt"])
                if mark_prices_override is None
                else ((mark - entry) * qty if side == "long" else (entry - mark) * qty)
            )
            liq = ex_pos["liquidation_price"] or t.liquidation_price
            sl = float(ex_ord.get("stop_loss") or t.stop_loss or 0.0)
            tp = ex_ord.get("take_profit") or t.take_profit
            stop_order_id = ex_ord.get("stop_order_id") or t.stop_order_id
            tp_order_id = ex_ord.get("tp_order_id")
            tp_verified = bool(ex_ord.get("tp_verified_on_exchange", False))
            sl_verified = bool(ex_ord.get("sl_verified_on_exchange", False))
            orders_checked = bool(ex_ord.get("_orders_checked", False))
            margin_mode = ex_pos["margin_mode"] or t.margin_mode
        else:
            source = "db_only"
            side = t.side
            qty = float(t.qty)
            entry = float(t.entry_price)
            if t.market_type == MARKET_TYPE_SPOT:
                mark = mark_map.get(f"spot:{t.symbol}") or mark_map.get(norm_sym) or entry
            elif t.market_type == MARKET_TYPE_MT5_DEMO:
                df_c = load_candles_df(session, t.symbol, MARKET_TYPE_MT5_DEMO, "1h")
                mark = float(df_c["close"].iloc[-1]) if not df_c.empty else entry
            else:
                mark = mark_map.get(norm_sym) or entry
            lev = max(1, int(t.selected_leverage or t.leverage or 1))
            notional = entry * qty
            margin_used = notional / lev
            unrealized = (mark - entry) * qty if side == "long" else (entry - mark) * qty
            liq = t.liquidation_price
            sl = float(t.stop_loss or 0.0)
            tp = t.take_profit
            stop_order_id = t.stop_order_id
            tp_order_id = None
            tp_verified = False
            sl_verified = False
            orders_checked = False
            margin_mode = t.margin_mode

        roi_pct = (unrealized / margin_used) if margin_used > 0 else 0.0
        if mark > 0 and sl > 0:
            dist_to_sl = ((mark - sl) / mark) if side == "long" else ((sl - mark) / mark)
        else:
            dist_to_sl = 0.0

        if liq is None and t.market_type != MARKET_TYPE_SPOT and entry > 0:
            try:
                liq = estimate_isolated_liquidation_price(side, entry, lev)
            except Exception:
                liq = None

        results.append(
            {
                "id": t.id,
                "symbol": norm_sym or t.symbol,
                "market_type": t.market_type,
                "side": side,
                "qty": qty,
                "entry_price": entry,
                "mark_price": round(mark, 6),
                "leverage": lev,
                "selected_leverage": lev,
                "coin_exchange_max_leverage": t.coin_exchange_max_leverage,
                "leverage_reason": t.leverage_reason,
                "margin_mode": margin_mode,
                "margin_used_usdt": round(margin_used, 4),
                "notional_usdt": round(notional, 4),
                "unrealized_pnl_usdt": round(unrealized, 4),
                "unrealized_pnl_pct": round(roi_pct, 6),
                "stop_loss": sl,
                "take_profit": tp,
                "liquidation_price": round(liq, 6) if liq is not None else None,
                "distance_to_sl_pct": round(dist_to_sl, 6),
                "stop_order_id": stop_order_id,
                "tp_order_id": tp_order_id,
                "tp_verified_on_exchange": tp_verified,
                "sl_verified_on_exchange": sl_verified,
                "exchange_orders_checked": orders_checked,
                "opened_at": t.opened_at.isoformat() if t.opened_at else None,
                "source": source,
            }
        )

    # Surface ALL exchange-only active positions (never drop an active Binance Demo position!)
    for sym, ex_pos in sorted(ex_pos_map.items()):
        if sym in matched_ex_syms:
            continue
        ex_ord = ex_orders_map.get(sym, {})
        side = ex_pos["side"]
        qty = float(ex_pos["qty"])
        entry = float(ex_pos["entry_price"])
        mark = mark_map.get(sym) or float(ex_pos["mark_price"]) or entry
        lev = max(1, int(ex_pos["leverage"] or 1))
        notional = float(ex_pos["notional_usdt"]) if ex_pos["notional_usdt"] > 0 else (entry * qty)
        margin_used = float(ex_pos["margin_used_usdt"]) if ex_pos["margin_used_usdt"] > 0 else (notional / lev)
        unrealized = (
            float(ex_pos["unrealized_pnl_usdt"])
            if mark_prices_override is None
            else ((mark - entry) * qty if side == "long" else (entry - mark) * qty)
        )
        roi_pct = (unrealized / margin_used) if margin_used > 0 else 0.0
        sl = float(ex_ord.get("stop_loss") or 0.0)
        tp = ex_ord.get("take_profit")
        stop_order_id = ex_ord.get("stop_order_id")
        tp_order_id = ex_ord.get("tp_order_id")
        tp_verified = bool(ex_ord.get("tp_verified_on_exchange", False))
        sl_verified = bool(ex_ord.get("sl_verified_on_exchange", False))
        orders_checked = bool(ex_ord.get("_orders_checked", False))
        if mark > 0 and sl > 0:
            dist_to_sl = ((mark - sl) / mark) if side == "long" else ((sl - mark) / mark)
        else:
            dist_to_sl = 0.0
        liq = ex_pos["liquidation_price"]
        if liq is None and entry > 0:
            try:
                liq = estimate_isolated_liquidation_price(side, entry, lev)
            except Exception:
                liq = None
        opened_iso = (
            datetime.fromtimestamp(ex_pos["timestamp_ms"] / 1000.0, tz=timezone.utc).isoformat()
            if ex_pos.get("timestamp_ms")
            else None
        )

        results.append(
            {
                "id": 0,
                "symbol": sym,
                "market_type": MARKET_TYPE_FUTURES,
                "side": side,
                "qty": qty,
                "entry_price": entry,
                "mark_price": round(mark, 6),
                "leverage": lev,
                "selected_leverage": lev,
                "coin_exchange_max_leverage": None,
                "leverage_reason": "Live Binance Demo position (no matching open DB trade row)",
                "margin_mode": ex_pos["margin_mode"] or "isolated",
                "margin_used_usdt": round(margin_used, 4),
                "notional_usdt": round(notional, 4),
                "unrealized_pnl_usdt": round(unrealized, 4),
                "unrealized_pnl_pct": round(roi_pct, 6),
                "stop_loss": sl,
                "take_profit": tp,
                "liquidation_price": round(liq, 6) if liq is not None else None,
                "distance_to_sl_pct": round(dist_to_sl, 6),
                "stop_order_id": stop_order_id,
                "tp_order_id": tp_order_id,
                "tp_verified_on_exchange": tp_verified,
                "sl_verified_on_exchange": sl_verified,
                "exchange_orders_checked": orders_checked,
                "opened_at": opened_iso,
                "source": "exchange_only",
            }
        )

    return results


def _cancel_symbol_open_orders_safe(exchange: Any, ccxt_symbol: str, norm_symbol: str) -> int:
    """Best-effort cancel of open SL/TP orders on Binance Demo after/during manual close."""
    cancelled = 0
    try:
        if hasattr(exchange, "cancel_all_orders"):
            exchange.cancel_all_orders(ccxt_symbol)
            return 1
    except Exception:
        pass
    try:
        if hasattr(exchange, "fetch_open_orders") and hasattr(exchange, "cancel_order"):
            for o in exchange.fetch_open_orders(ccxt_symbol) or []:
                oid = o.get("id")
                osym = normalize_exchange_symbol(o.get("symbol") or (o.get("info") or {}).get("symbol"))
                if oid and (not osym or osym == norm_symbol):
                    try:
                        exchange.cancel_order(oid, ccxt_symbol)
                        cancelled += 1
                    except Exception:
                        pass
    except Exception:
        pass
    return cancelled


def close_open_demo_position(
    session: Session,
    symbol: str,
    market_type: str,
    reason: str = "manual_dashboard_emergency_close",
    executor: BinanceDemoExecutor | None = None,
    mark_price_override: float | None = None,
    futures_exchange: Any | None = None,
) -> dict[str, Any]:
    """Manually close an open demo position (DB+exchange, DB-only, OR exchange_only),
    with fail-safe SL cleanup, audit log, and alert."""
    assert_paper_demo_mode(get_settings().trading_mode)
    sym = normalize_exchange_symbol(symbol)
    if not sym:
        raise ValueError("symbol is required.")

    trade = session.scalar(
        select(Trade)
        .where(
            Trade.account_env == ACCOUNT_ENV_DEMO,
            Trade.symbol == sym,
            Trade.market_type == market_type,
            Trade.status == "open",
        )
        .order_by(Trade.opened_at.desc())
    )

    settings = get_settings()
    mark = mark_price_override
    if mark is None and market_type == MARKET_TYPE_FUTURES:
        mark = fetch_demo_mark_prices([sym]).get(sym)

    # Handle exchange_only position (active on Binance Demo with no open DB row)!
    if trade is None:
        if market_type != MARKET_TYPE_FUTURES:
            raise LookupError(f"No open demo position found for {sym}/{market_type}.")
        ex_client = futures_exchange or (executor.exchange if executor is not None else None)
        ex_pos_map, ex_ord_map, _ = fetch_live_demo_exchange_positions(futures_exchange=ex_client)
        ex_pos = ex_pos_map.get(sym)
        if ex_pos is None:
            raise LookupError(f"No open demo position found for {sym}/{market_type}.")

        fallback_px = mark or float(ex_pos["mark_price"]) or float(ex_pos["entry_price"])
        ex_ord = ex_ord_map.get(sym, {})
        ex_sl = float(ex_ord.get("stop_loss") or 0.0)
        entry_px = float(ex_pos["entry_price"]) if ex_pos["entry_price"] > 0 else fallback_px
        safe_sl = (
            ex_sl
            if ex_sl > 0
            else (entry_px * 0.98 if ex_pos["side"] == "long" else entry_px * 1.02)
        )
        safe_lev = min(max(int(ex_pos["leverage"] or 1), 1), 20)

        # Create an audit Trade record strictly in demo env so history + close flow stay unified
        trade = Trade(
            account_env=ACCOUNT_ENV_DEMO,
            symbol=sym,
            broker=f"binance_demo_{market_type}",
            market_type=market_type,
            leverage=safe_lev,
            selected_leverage=safe_lev,
            margin_mode="isolated",
            side=ex_pos["side"],
            qty=float(ex_pos["qty"]),
            entry_price=entry_px,
            stop_loss=safe_sl,
            take_profit=ex_ord.get("take_profit"),
            stop_order_id=ex_ord.get("stop_order_id"),
            liquidation_price=ex_pos.get("liquidation_price"),
            status="open",
            reason=f"exchange_only_manual_close:{reason}",
        )
        session.add(trade)
        session.flush()

        active_exec = executor or BinanceDemoExecutor(
            market_type=market_type, exchange=futures_exchange
        )
        ccxt_sym = _ccxt_symbol(sym, market_type)
        _cancel_symbol_open_orders_safe(active_exec.exchange, ccxt_sym, sym)
        trade = active_exec.close_position_market(
            session, trade, exit_price_fallback=fallback_px, reason=f"exchange_only_{reason}"
        )
        _cancel_symbol_open_orders_safe(active_exec.exchange, ccxt_sym, sym)

        msg = (
            f"Manual close executed for EXCHANGE-ONLY {trade.symbol}/{trade.market_type} "
            f"({trade.side} {trade.leverage}x): entry={trade.entry_price:.4f}, "
            f"exit={trade.exit_price:.4f}, pnl=${(trade.pnl or 0.0):.2f} (SL orders cleaned)."
        )
        record_system_log(session, "WARNING", "positions", msg)
        dispatch_alert(session, "WARNING", "manual_position_close", msg)

        return {
            "trade_id": trade.id,
            "symbol": trade.symbol,
            "market_type": trade.market_type,
            "status": trade.status,
            "source": "exchange_only",
            "exit_price": trade.exit_price,
            "pnl": round(float(trade.pnl or 0.0), 4),
            "exchange_order_submitted": True,
            "closed_at": trade.closed_at.isoformat() if trade.closed_at else None,
        }

    fallback_px = mark or float(trade.entry_price)

    used_exchange = False
    if executor is not None:
        ccxt_sym = _ccxt_symbol(sym, market_type)
        _cancel_symbol_open_orders_safe(executor.exchange, ccxt_sym, sym)
        trade = executor.close_position_market(
            session, trade, exit_price_fallback=fallback_px, reason=reason
        )
        _cancel_symbol_open_orders_safe(executor.exchange, ccxt_sym, sym)
        used_exchange = True
    elif (
        market_type in (MARKET_TYPE_FUTURES, MARKET_TYPE_SPOT)
        and (futures_exchange is not None or (settings.binance_demo_api_key and settings.binance_demo_api_secret))
    ):
        try:
            ex = BinanceDemoExecutor(market_type=market_type, exchange=futures_exchange)
            ccxt_sym = _ccxt_symbol(sym, market_type)
            _cancel_symbol_open_orders_safe(ex.exchange, ccxt_sym, sym)
            trade = ex.close_position_market(
                session, trade, exit_price_fallback=fallback_px, reason=reason
            )
            _cancel_symbol_open_orders_safe(ex.exchange, ccxt_sym, sym)
            used_exchange = True
        except Exception as exc:
            # If demo exchange had no live matching position (e.g. DB paper trade), close DB cleanly and log warning
            record_system_log(
                session,
                "WARNING",
                "positions",
                f"Exchange close fallback to DB close for {sym}/{market_type}: {redact_text(str(exc))}",
            )

    if not used_exchange:
        gross_pnl = (
            (fallback_px - trade.entry_price) * trade.qty
            if trade.side == "long"
            else (trade.entry_price - fallback_px) * trade.qty
        )
        notional = trade.entry_price * trade.qty
        trade.exit_price = fallback_px
        trade.pnl = gross_pnl - float(trade.fee or 0.0) - float(trade.funding_paid or 0.0)
        trade.pnl_pct = (trade.pnl / notional) if notional > 0 else 0.0
        trade.status = "closed"
        trade.reason = reason
        trade.closed_at = datetime.now(timezone.utc)
        session.commit()
        session.refresh(trade)

    msg = (
        f"Manual close executed for {trade.symbol}/{trade.market_type} ({trade.side} {trade.leverage}x): "
        f"entry={trade.entry_price:.4f}, exit={trade.exit_price:.4f}, pnl=${(trade.pnl or 0.0):.2f} "
        f"(exchange_order={used_exchange})."
    )
    record_system_log(session, "WARNING", "positions", msg)
    dispatch_alert(session, "WARNING", "manual_position_close", msg)

    return {
        "trade_id": trade.id,
        "symbol": trade.symbol,
        "market_type": trade.market_type,
        "status": trade.status,
        "source": "db+exchange" if used_exchange else "db_only",
        "exit_price": trade.exit_price,
        "pnl": round(float(trade.pnl or 0.0), 4),
        "exchange_order_submitted": used_exchange,
        "closed_at": trade.closed_at.isoformat() if trade.closed_at else None,
    }


def open_test_demo_trade(
    session: Session,
    executor: BinanceDemoExecutor | None = None,
    mark_price_override: float | None = None,
    account_equity_override: float | None = None,
) -> dict[str, Any]:
    """Open the smallest allowed BTCUSDT USDT-M Futures LONG order at 1x isolated with SL & TP.

    Enforces ALL safety locks: paper_demo only, demo-fapi.binance.com only, persistent kill switch,
    no duplicate BTCUSDT open trade, max 5 open trades, <=1% dollar risk, and fail-close SL.
    """
    assert_paper_demo_mode(get_settings().trading_mode)
    assert_market_config(MARKET_TYPE_FUTURES, 1, "isolated", "one_way")

    sym = "BTCUSDT"

    # 1. Enforce persistent kill switch on BTCUSDT futures and ALL_MARKET_AI
    for bot_sym in (sym, "ALL_MARKET_AI"):
        b = session.get(BotState, (bot_sym, MARKET_TYPE_FUTURES))
        if b is not None and b.kill_switch_triggered:
            raise PermissionError(
                f"Kill switch is active on {bot_sym}/{MARKET_TYPE_FUTURES}: "
                f"{b.kill_switch_reason or 'triggered'}. Reset kill switch before placing a test trade."
            )

    # 2. Enforce max open trades & 1 open position per coin (one-way mode)
    open_trades = list(
        session.scalars(
            select(Trade).where(
                Trade.market_type == MARKET_TYPE_FUTURES,
                Trade.status == "open",
            )
        ).all()
    )
    if any(t.symbol == sym for t in open_trades):
        raise ValueError(
            f"An open {sym}/{MARKET_TYPE_FUTURES} position already exists. Close it first."
        )
    if len(open_trades) >= MAX_OPEN_TRADES:
        raise ValueError(
            f"Max open trades cap ({MAX_OPEN_TRADES}) reached. Close a position first."
        )

    # 3. Live BTCUSDT mark price strictly from demo-fapi.binance.com
    mark = mark_price_override
    if mark is None:
        mark = fetch_demo_mark_prices([sym]).get(sym)
    if not mark or mark <= 0:
        raise RuntimeError("Unable to fetch live BTCUSDT mark price from demo-fapi.binance.com.")

    # 4. Smallest allowed BTCUSDT USDT-M futures lot size (step=0.001, min_notional=$100 -> target $105)
    step = 0.001
    min_notional = 105.0  # $100 Binance USDT-M BTCUSDT MIN_NOTIONAL + 5% price buffer
    qty = round(max(step, math.ceil((min_notional / mark) / step) * step), 6)

    # 5. Mandatory protective SL (-2.0%) and TP (+3.0%) verified well before 1x isolated liquidation
    stop_loss = round(mark * 0.98, 2)
    take_profit = round(mark * 1.03, 2)
    liq_price = assert_stop_before_liquidation("long", mark, stop_loss, leverage=1)

    risk_dollars = qty * (mark - stop_loss)
    ref_equity = account_equity_override
    if ref_equity is None:
        acc = fetch_live_account_summary(session)
        ref_equity = acc["wallet_balance_usdt"] if acc["wallet_balance_usdt"] > 0 else 10_000.0
    if risk_dollars > ref_equity * MAX_RISK_PER_TRADE_PCT + 1e-9:
        raise SafetyViolationError(
            f"Smallest BTCUSDT test order risk (${risk_dollars:.2f}) exceeds 1% of account equity (${ref_equity:.2f})."
        )

    bracket = get_leverage_bracket_cache().get_bracket(sym, notional_usdt=qty * mark)
    lev_reason = f"Test Demo Trade (forced 1x isolated / {bracket.max_leverage}x exch max)"
    decision = RiskDecision(
        approved=True,
        reason="test_demo_trade_1x",
        symbol=sym,
        market_type=MARKET_TYPE_FUTURES,
        side="long",
        qty=qty,
        entry_price=mark,
        stop_loss=stop_loss,
        take_profit=take_profit,
        max_hold_until=datetime.now(timezone.utc) + timedelta(hours=24),
        liquidation_price=liq_price,
        leverage=1,
        selected_leverage=1,
        coin_exchange_max_leverage=bracket.max_leverage,
        leverage_reason=lev_reason,
        margin_mode="isolated",
        risk_pct=round(risk_dollars / ref_equity, 6),
        risk_amount=round(risk_dollars, 4),
    )

    settings = get_settings()
    cid = f"demo_test_{uuid.uuid4().hex[:16]}"
    used_exchange = False

    if executor is not None:
        trade = executor.execute(session, decision, client_order_id=cid)
        used_exchange = True
    elif settings.binance_demo_api_key and settings.binance_demo_api_secret:
        ex = BinanceDemoExecutor(market_type=MARKET_TYPE_FUTURES)
        trade = ex.execute(session, decision, client_order_id=cid)
        used_exchange = True
    else:
        trade = Trade(
            symbol=sym,
            broker="paper_demo_usdtm_futures",
            market_type=MARKET_TYPE_FUTURES,
            leverage=1,
            selected_leverage=1,
            coin_exchange_max_leverage=bracket.max_leverage,
            leverage_reason=lev_reason,
            margin_mode="isolated",
            client_order_id=cid,
            stop_order_id="paper_sl_attached",
            side="long",
            qty=qty,
            entry_price=mark,
            stop_loss=stop_loss,
            take_profit=take_profit,
            max_hold_until=decision.max_hold_until,
            risk_pct=decision.risk_pct,
            liquidation_price=liq_price,
            status="open",
            reason="test_demo_trade_paper_only",
        )
        session.add(trade)
        session.commit()
        session.refresh(trade)

    msg = (
        f"Test Demo Trade opened (#{trade.id}): {trade.symbol} LONG 1x isolated, "
        f"qty={trade.qty}, entry=${trade.entry_price:.2f}, SL=${trade.stop_loss:.2f}, "
        f"TP=${(trade.take_profit or take_profit):.2f} (exchange_order={used_exchange})."
    )
    record_system_log(session, "INFO", "positions", msg)
    dispatch_alert(session, "INFO", "test_demo_trade", msg)

    return {
        "trade_id": trade.id,
        "symbol": trade.symbol,
        "market_type": trade.market_type,
        "side": trade.side,
        "leverage": trade.leverage,
        "qty": trade.qty,
        "entry_price": trade.entry_price,
        "stop_loss": trade.stop_loss,
        "take_profit": trade.take_profit,
        "liquidation_price": trade.liquidation_price,
        "stop_order_id": trade.stop_order_id,
        "risk_dollars": round(risk_dollars, 2),
        "exchange_order_submitted": used_exchange,
        "status": trade.status,
    }


def fetch_enriched_market_symbols(
    session: Session,
    force_refresh: bool = False,
    client: httpx.Client | None = None,
) -> list[dict[str, Any]]:
    """Return all scanned USDT-M perpetual coins enriched with latest AI signal & leverage metadata."""
    assert_paper_demo_mode(get_settings().trading_mode)
    now_mono = time.monotonic()
    if force_refresh or not _SYMBOLS_CACHE["all"] or (now_mono - _SYMBOLS_CACHE["ts"]) > 60.0:
        try:
            all_coins, shortlist = fetch_and_screen_all_usdtm_perpetuals(
                shortlist_n=40, client=client
            )
            _SYMBOLS_CACHE["all"] = all_coins
            _SYMBOLS_CACHE["shortlist"] = shortlist
            _SYMBOLS_CACHE["ts"] = now_mono
        except Exception:
            pass

    all_coins: list[ScreenedCoin] = _SYMBOLS_CACHE["all"]
    shortlist_syms = {c.symbol for c in _SYMBOLS_CACHE["shortlist"]}

    # Latest ScannerSignal per symbol from DB
    recent_sigs = list(
        session.scalars(
            select(ScannerSignal).order_by(ScannerSignal.created_at.desc()).limit(300)
        ).all()
    )
    sig_by_sym: dict[str, ScannerSignal] = {}
    for s in recent_sigs:
        if s.symbol not in sig_by_sym:
            sig_by_sym[s.symbol] = s

    bracket_cache = get_leverage_bracket_cache()
    rows: list[dict[str, Any]] = []
    for c in all_coins:
        sig = sig_by_sym.get(c.symbol)
        exch_max = (
            sig.coin_exchange_max_leverage
            if (sig and sig.coin_exchange_max_leverage)
            else bracket_cache.get_bracket(c.symbol).max_leverage
        )
        rows.append(
            {
                **c.to_dict(),
                "shortlisted": c.symbol in shortlist_syms,
                "ai_score": round(float(sig.expected_net_return), 6) if sig else None,
                "confidence": round(float(sig.confidence), 4) if (sig and sig.confidence is not None) else None,
                "signal": sig.side if sig else "flat",
                "action_taken": sig.action_taken if sig else ("shortlisted" if c.symbol in shortlist_syms else "excluded"),
                "selected_leverage": sig.selected_leverage if sig else None,
                "coin_exchange_max_leverage": exch_max,
                "leverage_reason": sig.leverage_reason if sig else None,
                "margin_required_usdt": sig.margin_required_usdt if sig else None,
                "reason": sig.reason if sig else (c.exclusion_reason or "Eligible for Stage 2 AI scan"),
                "mtf_alignment": sig.mtf_alignment if sig else None,
            }
        )
    return rows
