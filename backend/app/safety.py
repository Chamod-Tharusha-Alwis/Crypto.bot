"""Hardcoded, non-overridable safety locks enforcing demo-only trading, leverage caps,
isolated/one-way futures rules, spot long-only rules, and pre-liquidation stop-losses."""

from __future__ import annotations

from urllib.parse import urlparse

# Hardcoded immutable safety constants — never configurable via env or API.
LOCKED_TRADING_MODE: str = "paper_demo"
REAL_MONEY_ENABLED: bool = False

# Disjoint market types so futures, spot, and MT5 demo data/models/trades never mix.
MARKET_TYPE_FUTURES: str = "usdtm_futures"
MARKET_TYPE_SPOT: str = "spot"
MARKET_TYPE_MT5_DEMO: str = "mt5_demo"
ALLOWED_MARKET_TYPES: frozenset[str] = frozenset(
    {MARKET_TYPE_FUTURES, MARKET_TYPE_SPOT, MARKET_TYPE_MT5_DEMO}
)

# Futures & MT5 demo hard limits (isolated margin, one-way mode, default 2x, hard max 20x).
FUTURES_DEFAULT_LEVERAGE: int = 2
FUTURES_MIN_LEVERAGE: int = 1
FUTURES_MAX_LEVERAGE: int = 20
FUTURES_REQUIRED_MARGIN_MODE: str = "isolated"
FUTURES_REQUIRED_POSITION_MODE: str = "one_way"

# Trading settings allowed enums (validated in Python & PostgreSQL).
ALLOWED_TRADE_DIRECTIONS: frozenset[str] = frozenset({"both", "long_only", "short_only"})
ALLOWED_SETTINGS_PRESETS: frozenset[str] = frozenset(
    {"conservative", "balanced", "aggressive", "custom"}
)

# Leverage selection modes (auto = dynamic per-coin AI 1x..5x; manual = fixed/capped 1x..5x).
LEVERAGE_MODE_AUTO: str = "auto"
LEVERAGE_MODE_MANUAL: str = "manual"
ALLOWED_LEVERAGE_MODES: frozenset[str] = frozenset({LEVERAGE_MODE_AUTO, LEVERAGE_MODE_MANUAL})

# Spot hard limits (long only, no leverage).
SPOT_REQUIRED_LEVERAGE: int = 1
SPOT_REQUIRED_MARGIN_MODE: str = "cash"

# Risk caps (unchanged regardless of leverage).
MAX_RISK_PER_TRADE_PCT: float = 0.01
MAX_TOTAL_OPEN_RISK_PCT: float = 0.03
MAX_DAILY_LOSS_PCT: float = 0.03
MAX_OPEN_TRADES: int = 5
MAX_OPEN_TRADES_PER_COIN: int = 1
DEFAULT_MAX_CORRELATION: float = 0.75

# Execution modes (signal_only is default; auto_demo requires an approved active model).
EXECUTION_MODE_SIGNAL_ONLY: str = "signal_only"
EXECUTION_MODE_AUTO_DEMO: str = "auto_demo"
ALLOWED_EXECUTION_MODES: frozenset[str] = frozenset(
    {EXECUTION_MODE_SIGNAL_ONLY, EXECUTION_MODE_AUTO_DEMO}
)

# Binance CCXT enable_demo_trading(True) allowlisted hosts ONLY.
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
    """Verify a Binance URL targets ONLY demo-fapi.binance.com or demo-api.binance.com."""
    parsed = urlparse(url.strip())
    host = (parsed.hostname or "").lower()
    if not host or parsed.scheme not in {"http", "https"}:
        raise SafetyViolationError(f"Invalid Binance URL: {url!r}")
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

    if market_type in {MARKET_TYPE_FUTURES, MARKET_TYPE_MT5_DEMO}:
        if not isinstance(leverage, int) or isinstance(leverage, bool):
            raise SafetyViolationError(f"Leverage must be an integer; got {leverage!r}.")
        if leverage < FUTURES_MIN_LEVERAGE or leverage > FUTURES_MAX_LEVERAGE:
            raise SafetyViolationError(
                f"Leverage {leverage}x exceeds hard bounds "
                f"[{FUTURES_MIN_LEVERAGE}x, {FUTURES_MAX_LEVERAGE}x]."
            )
        if margin_mode != FUTURES_REQUIRED_MARGIN_MODE:
            raise SafetyViolationError(
                f"{market_type} requires {FUTURES_REQUIRED_MARGIN_MODE!r} margin mode; got {margin_mode!r}."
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
    elif market_type in {MARKET_TYPE_FUTURES, MARKET_TYPE_MT5_DEMO}:
        if normalized not in {"long", "short"}:
            raise SafetyViolationError(
                f"{market_type} entry side must be 'long' or 'short'; got {side!r}."
            )
    else:
        raise SafetyViolationError(f"Unknown market_type={market_type!r}.")


def estimate_isolated_liquidation_price(
    side: str,
    entry_price: float,
    leverage: int,
    maintenance_margin_rate: float = 0.004,
) -> float:
    """Estimate isolated-margin liquidation price for a linear leveraged position."""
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
    """Validate that stop_loss is on the protective side AND placed well before liquidation."""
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


def assert_execution_mode_allowed(
    execution_mode: str,
    active_model_status: str | None = None,
    active_model_approved_for_auto: bool = False,
) -> None:
    """Block auto_demo execution unless an active, approved model is attached."""
    if execution_mode not in ALLOWED_EXECUTION_MODES:
        raise SafetyViolationError(
            f"Invalid execution_mode={execution_mode!r}. Allowed: {sorted(ALLOWED_EXECUTION_MODES)}"
        )
    if execution_mode == EXECUTION_MODE_AUTO_DEMO:
        if active_model_status != "active" or not active_model_approved_for_auto:
            raise SafetyViolationError(
                "Auto demo trading is blocked: requires an active model with approved_for_auto=True."
            )


def assert_leverage_mode_allowed(market_type: str, leverage_mode: str) -> None:
    """Validate bot leverage mode (spot stays manual 1x; futures/mt5_demo allow auto or manual)."""
    if leverage_mode not in ALLOWED_LEVERAGE_MODES:
        raise SafetyViolationError(
            f"Invalid leverage_mode={leverage_mode!r}. Allowed: {sorted(ALLOWED_LEVERAGE_MODES)}"
        )
    if market_type == MARKET_TYPE_SPOT and leverage_mode != LEVERAGE_MODE_MANUAL:
        raise SafetyViolationError("Spot market does not support auto leverage (locked at 1x).")
