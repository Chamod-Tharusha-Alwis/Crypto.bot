"""Hardcoded, non-overridable safety locks enforcing demo-only trading, leverage caps,
isolated/one-way futures rules, spot long-only rules, and pre-liquidation stop-losses."""

from __future__ import annotations

from urllib.parse import urlparse

# Hardcoded immutable safety constants — never configurable via env or API.
LOCKED_TRADING_MODE: str = "paper_demo"
REAL_MONEY_ENABLED: bool = False

# Market types selectable per bot.
MARKET_TYPE_FUTURES: str = "usdtm_futures"
MARKET_TYPE_SPOT: str = "spot"
ALLOWED_MARKET_TYPES: frozenset[str] = frozenset({MARKET_TYPE_FUTURES, MARKET_TYPE_SPOT})

# Futures hard limits (BTCUSDT perpetual, isolated margin, one-way mode).
FUTURES_DEFAULT_LEVERAGE: int = 2
FUTURES_MIN_LEVERAGE: int = 1
FUTURES_MAX_LEVERAGE: int = 3
FUTURES_REQUIRED_MARGIN_MODE: str = "isolated"
FUTURES_REQUIRED_POSITION_MODE: str = "one_way"

# Spot hard limits (long only, no leverage).
SPOT_REQUIRED_LEVERAGE: int = 1
SPOT_REQUIRED_MARGIN_MODE: str = "cash"

# Risk caps (unchanged regardless of leverage).
MAX_RISK_PER_TRADE_PCT: float = 0.01
MAX_DAILY_LOSS_PCT: float = 0.03

# Binance CCXT enable_demo_trading(True) allowlisted execution hosts ONLY.
ALLOWED_BINANCE_DEMO_HOSTS: frozenset[str] = frozenset(
    {
        "demo-fapi.binance.com",
        "demo-api.binance.com",
    }
)

FORBIDDEN_BINANCE_HOSTS: frozenset[str] = frozenset(
    {
        "api.binance.com",
        "api1.binance.com",
        "api2.binance.com",
        "api3.binance.com",
        "api4.binance.com",
        "fapi.binance.com",
        "dapi.binance.com",
        "api.binance.us",
        "testnet.binance.vision",
        "testnet.binancefuture.com",
    }
)

# MetaTrader 5 ACCOUNT_TRADE_MODE_DEMO constant is 0 (CONTEST=1, REAL=2).
MT5_ACCOUNT_TRADE_MODE_DEMO: int = 0


class SafetyViolationError(RuntimeError):
    """Raised whenever any component attempts to violate demo-only or risk/leverage locks."""


def assert_paper_demo_mode(mode: str | None) -> None:
    """Abort if trading mode is anything other than the locked paper_demo mode."""
    if REAL_MONEY_ENABLED:
        raise SafetyViolationError("Real-money execution flag must never be enabled.")
    if mode != LOCKED_TRADING_MODE:
        raise SafetyViolationError(
            f"Refusing to run with TRADING_MODE={mode!r}. "
            f"Only {LOCKED_TRADING_MODE!r} (demo/paper) is permitted."
        )


def assert_binance_demo_url(url: str) -> None:
    """Verify a Binance execution URL targets ONLY demo-fapi.binance.com or demo-api.binance.com."""
    parsed = urlparse(url.strip())
    host = (parsed.hostname or "").lower()
    if not host or parsed.scheme not in {"http", "https"}:
        raise SafetyViolationError(f"Invalid Binance execution URL: {url!r}")
    if host in FORBIDDEN_BINANCE_HOSTS:
        raise SafetyViolationError(f"Blocked forbidden Binance host: {host!r}")
    if host not in ALLOWED_BINANCE_DEMO_HOSTS:
        raise SafetyViolationError(
            f"Blocked non-allowlisted Binance host: {host!r}. "
            f"Allowed demo hosts: {sorted(ALLOWED_BINANCE_DEMO_HOSTS)}"
        )


def assert_mt5_demo_account(trade_mode: int | None) -> None:
    """Verify an MT5 account reported by the local MQL5 EA is strictly DEMO (trade_mode == 0)."""
    if trade_mode != MT5_ACCOUNT_TRADE_MODE_DEMO:
        raise SafetyViolationError(
            f"Blocked non-demo MT5 account (trade_mode={trade_mode!r}). "
            f"Only ACCOUNT_TRADE_MODE_DEMO ({MT5_ACCOUNT_TRADE_MODE_DEMO}) is allowed."
        )


def assert_market_config(
    market_type: str,
    leverage: int,
    margin_mode: str,
    position_mode: str,
) -> None:
    """Enforce market-specific leverage, margin mode, and position mode locks."""
    if market_type not in ALLOWED_MARKET_TYPES:
        raise SafetyViolationError(
            f"Invalid market_type={market_type!r}. Allowed: {sorted(ALLOWED_MARKET_TYPES)}"
        )

    if position_mode != FUTURES_REQUIRED_POSITION_MODE:
        raise SafetyViolationError(
            f"Only {FUTURES_REQUIRED_POSITION_MODE!r} position mode is permitted; got {position_mode!r}."
        )

    if market_type == MARKET_TYPE_FUTURES:
        if not isinstance(leverage, int) or isinstance(leverage, bool):
            raise SafetyViolationError(f"Futures leverage must be an integer; got {leverage!r}.")
        if leverage < FUTURES_MIN_LEVERAGE or leverage > FUTURES_MAX_LEVERAGE:
            raise SafetyViolationError(
                f"Futures leverage {leverage}x exceeds hard bounds "
                f"[{FUTURES_MIN_LEVERAGE}x, {FUTURES_MAX_LEVERAGE}x]."
            )
        if margin_mode != FUTURES_REQUIRED_MARGIN_MODE:
            raise SafetyViolationError(
                f"Futures requires {FUTURES_REQUIRED_MARGIN_MODE!r} margin mode; got {margin_mode!r}."
            )
    else:  # MARKET_TYPE_SPOT
        if leverage != SPOT_REQUIRED_LEVERAGE:
            raise SafetyViolationError(
                f"Spot trading forbids leverage (must be {SPOT_REQUIRED_LEVERAGE}x); got {leverage}x."
            )
        if margin_mode != SPOT_REQUIRED_MARGIN_MODE:
            raise SafetyViolationError(
                f"Spot requires {SPOT_REQUIRED_MARGIN_MODE!r} margin mode; got {margin_mode!r}."
            )


def assert_entry_side_allowed(market_type: str, side: str) -> None:
    """Verify opening trade direction is allowed for the bot's market type."""
    normalized = side.lower().strip()
    if market_type == MARKET_TYPE_SPOT:
        if normalized != "long":
            raise SafetyViolationError(
                f"Spot market is long-only; opening side {side!r} is forbidden."
            )
    elif market_type == MARKET_TYPE_FUTURES:
        if normalized not in {"long", "short"}:
            raise SafetyViolationError(
                f"Futures entry side must be 'long' or 'short'; got {side!r}."
            )
    else:
        raise SafetyViolationError(f"Unknown market_type={market_type!r}.")


def estimate_isolated_liquidation_price(
    side: str,
    entry_price: float,
    leverage: int,
    maintenance_margin_rate: float = 0.004,
) -> float:
    """Estimate isolated-margin liquidation price for a USDT-M linear perpetual position."""
    if entry_price <= 0:
        raise SafetyViolationError(f"entry_price must be positive; got {entry_price!r}.")
    if leverage < FUTURES_MIN_LEVERAGE or leverage > FUTURES_MAX_LEVERAGE:
        raise SafetyViolationError(
            f"Leverage {leverage}x outside allowed bounds [{FUTURES_MIN_LEVERAGE}, {FUTURES_MAX_LEVERAGE}]."
        )
    if not (0.0 <= maintenance_margin_rate < 1.0 / leverage):
        raise SafetyViolationError(
            f"Invalid maintenance_margin_rate={maintenance_margin_rate!r} for leverage={leverage}x."
        )

    normalized = side.lower().strip()
    if normalized == "long":
        return entry_price * (1.0 - (1.0 / leverage) + maintenance_margin_rate)
    if normalized == "short":
        return entry_price * (1.0 + (1.0 / leverage) - maintenance_margin_rate)
    raise SafetyViolationError(f"Invalid side={side!r}; expected 'long' or 'short'.")


def assert_stop_before_liquidation(
    side: str,
    entry_price: float,
    stop_loss: float,
    leverage: int,
    maintenance_margin_rate: float = 0.004,
    max_liq_distance_fraction: float = 0.5,
) -> float:
    """Validate that stop_loss is on the protective side AND placed well before liquidation.

    Returns the estimated isolated liquidation price.
    Raises SafetyViolationError if stop_loss is missing, wrong-sided, beyond liquidation,
    or consumes more than `max_liq_distance_fraction` (default 50%) of distance to liquidation.
    """
    if stop_loss <= 0 or entry_price <= 0:
        raise SafetyViolationError("entry_price and stop_loss must be positive.")
    if not (0.0 < max_liq_distance_fraction < 1.0):
        raise SafetyViolationError("max_liq_distance_fraction must be between 0 and 1.")

    liq_price = estimate_isolated_liquidation_price(
        side=side,
        entry_price=entry_price,
        leverage=leverage,
        maintenance_margin_rate=maintenance_margin_rate,
    )
    normalized = side.lower().strip()

    if normalized == "long":
        if stop_loss >= entry_price:
            raise SafetyViolationError(
                f"Long stop_loss ({stop_loss}) must be strictly below entry_price ({entry_price})."
            )
        if stop_loss <= liq_price:
            raise SafetyViolationError(
                f"Long stop_loss ({stop_loss}) is at or beyond liquidation price ({liq_price:.4f})."
            )
        max_allowed_stop_distance = (entry_price - liq_price) * max_liq_distance_fraction
        actual_stop_distance = entry_price - stop_loss
        if actual_stop_distance > max_allowed_stop_distance:
            raise SafetyViolationError(
                f"Long stop_loss ({stop_loss}) is too close to liquidation ({liq_price:.4f}); "
                f"stop distance {actual_stop_distance:.4f} exceeds safe limit {max_allowed_stop_distance:.4f}."
            )
    else:  # short
        if stop_loss <= entry_price:
            raise SafetyViolationError(
                f"Short stop_loss ({stop_loss}) must be strictly above entry_price ({entry_price})."
            )
        if stop_loss >= liq_price:
            raise SafetyViolationError(
                f"Short stop_loss ({stop_loss}) is at or beyond liquidation price ({liq_price:.4f})."
            )
        max_allowed_stop_distance = (liq_price - entry_price) * max_liq_distance_fraction
        actual_stop_distance = stop_loss - entry_price
        if actual_stop_distance > max_allowed_stop_distance:
            raise SafetyViolationError(
                f"Short stop_loss ({stop_loss}) is too close to liquidation ({liq_price:.4f}); "
                f"stop distance {actual_stop_distance:.4f} exceeds safe limit {max_allowed_stop_distance:.4f}."
            )

    return liq_price
