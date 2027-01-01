"""Universe selection for top 30 USDT-M perpetuals by 24h volume (DEMO ONLY).

Excludes new listings and wide spreads. Supports point-in-time historical selection
to prevent look-ahead and survivorship bias during backtesting.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import httpx
import pandas as pd

from app.safety import assert_binance_demo_url

DEMO_FAPI_EXCHANGE_INFO = "https://demo-fapi.binance.com/fapi/v1/exchangeInfo"
DEMO_FAPI_TICKER_24H = "https://demo-fapi.binance.com/fapi/v1/ticker/24hr"
DEMO_FAPI_BOOK_TICKER = "https://demo-fapi.binance.com/fapi/v1/ticker/bookTicker"
DEMO_FAPI_PREMIUM_INDEX = "https://demo-fapi.binance.com/fapi/v1/premiumIndex"


@dataclass(frozen=True)
class UniverseCoin:
    symbol: str
    quote_volume_24h: float
    spread_bps: float
    onboard_date_utc: datetime
    funding_rate_8h: float = 0.0001
    last_price: float = 0.0


def filter_universe_records(
    exchange_symbols: list[dict],
    tickers_24h: list[dict],
    book_tickers: list[dict],
    premium_index: list[dict] | None = None,
    top_n: int = 30,
    min_listing_age_days: int = 90,
    max_spread_bps: float = 10.0,
    now_utc: datetime | None = None,
) -> list[UniverseCoin]:
    """Filter Binance USDT-M perpetual metadata to top N liquid, mature, tight-spread symbols."""
    for name, payload in (("exchange_symbols", exchange_symbols), ("tickers_24h", tickers_24h), ("book_tickers", book_tickers)):
        if not isinstance(payload, list):
            raise ValueError(f"Binance {name} expected a list, got {type(payload).__name__} (error/geo-block response?)")
    now = now_utc or datetime.now(timezone.utc)
    min_onboard_cutoff = now - timedelta(days=min_listing_age_days)

    vol_map: dict[str, tuple[float, float]] = {}
    for t in tickers_24h:
        sym = str(t.get("symbol", "")).upper()
        try:
            qvol = float(t.get("quoteVolume", 0.0))
            last_px = float(t.get("lastPrice", 0.0))
        except (TypeError, ValueError):
            continue
        vol_map[sym] = (qvol, last_px)

    spread_map: dict[str, float] = {}
    for b in book_tickers:
        sym = str(b.get("symbol", "")).upper()
        try:
            bid = float(b.get("bidPrice", 0.0))
            ask = float(b.get("askPrice", 0.0))
        except (TypeError, ValueError):
            continue
        if bid > 0 and ask >= bid:
            mid = 0.5 * (bid + ask)
            spread_map[sym] = ((ask - bid) / mid) * 10_000.0

    funding_map: dict[str, float] = {}
    for p in premium_index or []:
        sym = str(p.get("symbol", "")).upper()
        try:
            funding_map[sym] = float(p.get("lastFundingRate", 0.0001))
        except (TypeError, ValueError):
            continue

    eligible: list[UniverseCoin] = []
    for info in exchange_symbols:
        if info.get("status") != "TRADING":
            continue
        if info.get("contractType") != "PERPETUAL":
            continue
        if info.get("quoteAsset") != "USDT":
            continue

        sym = str(info.get("symbol", "")).upper()
        onboard_ms = info.get("onboardDate")
        if onboard_ms is None:
            continue
        onboard_dt = datetime.fromtimestamp(int(onboard_ms) / 1000.0, tz=timezone.utc)
        # Exclude new listings younger than min_listing_age_days.
        if onboard_dt > min_onboard_cutoff:
            continue

        # Exclude missing or wide spreads.
        spread_bps = spread_map.get(sym)
        if spread_bps is None or spread_bps > max_spread_bps:
            continue

        qvol, last_px = vol_map.get(sym, (0.0, 0.0))
        if qvol <= 0 or last_px <= 0:
            continue

        eligible.append(
            UniverseCoin(
                symbol=sym,
                quote_volume_24h=qvol,
                spread_bps=spread_bps,
                onboard_date_utc=onboard_dt,
                funding_rate_8h=funding_map.get(sym, 0.0001),
                last_price=last_px,
            )
        )

    eligible.sort(key=lambda c: c.quote_volume_24h, reverse=True)
    return eligible[:top_n]


def fetch_top_usdtm_perpetuals(
    top_n: int = 30,
    min_listing_age_days: int = 90,
    max_spread_bps: float = 10.0,
    now_utc: datetime | None = None,
    client: httpx.Client | None = None,
) -> list[UniverseCoin]:
    """Fetch live top-N USDT-M perpetual universe strictly from demo-fapi.binance.com."""
    for url in (
        DEMO_FAPI_EXCHANGE_INFO,
        DEMO_FAPI_TICKER_24H,
        DEMO_FAPI_BOOK_TICKER,
        DEMO_FAPI_PREMIUM_INDEX,
    ):
        assert_binance_demo_url(url)

    owns_client = client is None
    http = client or httpx.Client(timeout=15.0)
    try:
        ex_info = http.get(DEMO_FAPI_EXCHANGE_INFO).json()
        tickers = http.get(DEMO_FAPI_TICKER_24H).json()
        books = http.get(DEMO_FAPI_BOOK_TICKER).json()
        premiums = http.get(DEMO_FAPI_PREMIUM_INDEX).json()
    finally:
        if owns_client:
            http.close()

    return filter_universe_records(
        exchange_symbols=ex_info.get("symbols", []),
        tickers_24h=tickers,
        book_tickers=books,
        premium_index=premiums,
        top_n=top_n,
        min_listing_age_days=min_listing_age_days,
        max_spread_bps=max_spread_bps,
        now_utc=now_utc,
    )


def select_point_in_time_universe(
    candles_by_symbol: dict[str, pd.DataFrame],
    as_of_time: pd.Timestamp,
    top_n: int = 30,
    min_history_bars: int = 200,
    max_spread_bps: float = 10.0,
    spreads_bps: dict[str, float] | None = None,
) -> list[str]:
    """Point-in-time historical universe filter to prevent look-ahead & survivorship bias.

    Only considers symbols with >= min_history_bars strictly on or before `as_of_time`,
    ranks strictly by trailing 24-bar quote volume <= `as_of_time`, and excludes wide spreads.
    """
    scored: list[tuple[str, float]] = []
    for sym, df in candles_by_symbol.items():
        if spreads_bps is not None and spreads_bps.get(sym, 0.0) > max_spread_bps:
            continue
        hist = df[df["open_time"] <= as_of_time]
        if len(hist) < min_history_bars:
            continue
        # Ensure the symbol is actively trading at `as_of_time` (not delisted/stale before t).
        if hist["open_time"].iloc[-1] != as_of_time:
            continue
        tail24 = hist.iloc[-24:]
        qvol_24 = float((tail24["close"] * tail24["volume"]).sum())
        if qvol_24 > 0:
            scored.append((sym, qvol_24))

    scored.sort(key=lambda x: x[1], reverse=True)
    return [sym for sym, _ in scored[:top_n]]
