"""SQLAlchemy ORM models for the trading platform (strictly separated by market_type)."""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Candle(Base):
    __tablename__ = "candles"
    __table_args__ = (
        CheckConstraint(
            "market_type IN ('usdtm_futures', 'spot', 'mt5_demo')",
            name="ck_candles_market_type",
        ),
    )

    symbol: Mapped[str] = mapped_column(String(20), primary_key=True)
    market_type: Mapped[str] = mapped_column(
        String(20), primary_key=True, default="usdtm_futures"
    )
    timeframe: Mapped[str] = mapped_column(String(10), primary_key=True)
    open_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    close_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    open: Mapped[float] = mapped_column(Float, nullable=False)
    high: Mapped[float] = mapped_column(Float, nullable=False)
    low: Mapped[float] = mapped_column(Float, nullable=False)
    close: Mapped[float] = mapped_column(Float, nullable=False)
    volume: Mapped[float] = mapped_column(Float, nullable=False)
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    ingested_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )


class FundingRate(Base):
    __tablename__ = "funding_rates"

    symbol: Mapped[str] = mapped_column(String(20), primary_key=True)
    funding_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    funding_rate: Mapped[float] = mapped_column(Float, nullable=False)
    mark_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    ingested_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )


class DataQualityLog(Base):
    __tablename__ = "data_quality_logs"
    __table_args__ = (Index("ix_dq_symbol_market_checked", "symbol", "market_type", "checked_at"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    symbol: Mapped[str] = mapped_column(String(20), nullable=False)
    market_type: Mapped[str] = mapped_column(String(20), nullable=False, default="usdtm_futures")
    timeframe: Mapped[str] = mapped_column(String(10), nullable=False)
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    rows_fetched: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    rows_inserted: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    duplicates_found: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    gaps_found: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    gap_details_json: Mapped[list | None] = mapped_column(JSON, nullable=True)
    checked_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )


class ModelVersion(Base):
    __tablename__ = "model_versions"
    __table_args__ = (
        Index("ix_model_symbol_market_status", "symbol", "market_type", "status"),
        CheckConstraint(
            "market_type IN ('usdtm_futures', 'spot', 'mt5_demo')",
            name="ck_model_versions_market_type",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    symbol: Mapped[str] = mapped_column(String(20), nullable=False)
    market_type: Mapped[str] = mapped_column(String(20), nullable=False, default="usdtm_futures")
    timeframe: Mapped[str] = mapped_column(String(10), nullable=False)
    version_tag: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    artifact_path: Mapped[str] = mapped_column(String(255), nullable=False)
    train_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    train_end: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    val_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    val_end: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    metrics_json: Mapped[dict] = mapped_column(JSON, nullable=False)
    baseline_comparison_json: Mapped[dict] = mapped_column(JSON, nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="candidate")
    approved_for_auto: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    decision_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    promoted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )


class Trade(Base):
    __tablename__ = "trades"
    __table_args__ = (
        Index("ix_trades_symbol_market_opened", "symbol", "market_type", "opened_at"),
        Index("ix_trades_env_status_closed", "account_env", "status", "closed_at"),
        Index("ix_trades_env_status_opened", "account_env", "status", "opened_at"),
        Index("ix_trades_owner_user_id", "owner_user_id"),
        CheckConstraint(
            "market_type IN ('usdtm_futures', 'spot', 'mt5_demo')",
            name="ck_trades_market_type",
        ),
        CheckConstraint(
            "sizing_profile IN ('standard', 'aggressive_demo') "
            "AND (account_env != 'real' OR sizing_profile = 'standard')",
            name="ck_trades_sizing_profile",
        ),
        CheckConstraint(
            "(sizing_profile = 'standard' AND leverage >= 1 AND leverage <= 20) "
            "OR (account_env = 'demo' AND sizing_profile = 'aggressive_demo' AND leverage >= 1 AND leverage <= 75)",
            name="ck_trades_leverage_bounds",
        ),
        CheckConstraint(
            "market_type != 'spot' OR (side = 'long' AND leverage = 1 AND margin_mode = 'cash')",
            name="ck_trades_spot_rules",
        ),
        CheckConstraint(
            "market_type NOT IN ('usdtm_futures', 'mt5_demo') OR "
            "(side IN ('long', 'short') AND margin_mode = 'isolated' AND ("
            "(sizing_profile = 'standard' AND leverage BETWEEN 1 AND 20) OR "
            "(account_env = 'demo' AND sizing_profile = 'aggressive_demo' AND leverage BETWEEN 1 AND 75)))",
            name="ck_trades_futures_rules",
        ),
        CheckConstraint("account_env IN ('demo', 'real')", name="ck_trades_account_env"),
        CheckConstraint(
            "accounting_status IN ('pending', 'reconciled', 'estimated')",
            name="ck_trades_accounting_status",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_env: Mapped[str] = mapped_column(String(16), nullable=False, default="demo")
    sizing_profile: Mapped[str] = mapped_column(String(32), nullable=False, default="standard")
    symbol: Mapped[str] = mapped_column(String(20), nullable=False)
    broker: Mapped[str] = mapped_column(String(32), nullable=False)
    market_type: Mapped[str] = mapped_column(String(20), nullable=False, default="usdtm_futures")
    leverage: Mapped[int] = mapped_column(Integer, nullable=False, default=2)
    selected_leverage: Mapped[int | None] = mapped_column(Integer, nullable=True)
    coin_exchange_max_leverage: Mapped[int | None] = mapped_column(Integer, nullable=True)
    leverage_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    margin_mode: Mapped[str] = mapped_column(String(16), nullable=False, default="isolated")
    broker_order_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    client_order_id: Mapped[str | None] = mapped_column(String(64), nullable=True, unique=True)
    stop_order_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    tp_order_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    accounting_status: Mapped[str] = mapped_column(String(24), nullable=False, default="reconciled")
    realized_pnl_source: Mapped[str | None] = mapped_column(String(32), nullable=True)
    side: Mapped[str] = mapped_column(String(8), nullable=False)
    qty: Mapped[float] = mapped_column(Float, nullable=False)
    entry_price: Mapped[float] = mapped_column(Float, nullable=False)
    exit_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    stop_loss: Mapped[float] = mapped_column(Float, nullable=False)
    take_profit: Mapped[float | None] = mapped_column(Float, nullable=True)
    max_hold_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    risk_pct: Mapped[float] = mapped_column(Float, nullable=False, default=0.01)
    liquidation_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    fee: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    slippage: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    funding_paid: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    liquidated: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    pnl: Mapped[float | None] = mapped_column(Float, nullable=True)
    pnl_pct: Mapped[float | None] = mapped_column(Float, nullable=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="open")
    reason: Mapped[str | None] = mapped_column(String(128), nullable=True)
    strategy_name: Mapped[str | None] = mapped_column(String(64), nullable=True)
    strategy_version: Mapped[str | None] = mapped_column(String(32), nullable=True)
    timeframe: Mapped[str | None] = mapped_column(String(10), nullable=True)
    confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    entry_reason: Mapped[str | None] = mapped_column(String(255), nullable=True)
    model_version_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("model_versions.id"), nullable=True
    )
    owner_user_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    opened_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class EquitySnapshot(Base):
    __tablename__ = "equity_snapshots"
    __table_args__ = (
        Index("ix_equity_symbol_market_ts", "symbol", "market_type", "timestamp"),
        CheckConstraint("account_env IN ('demo', 'real')", name="ck_equity_account_env"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_env: Mapped[str] = mapped_column(String(16), nullable=False, default="demo")
    symbol: Mapped[str] = mapped_column(String(20), nullable=False)
    market_type: Mapped[str] = mapped_column(String(20), nullable=False, default="usdtm_futures")
    timestamp: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )
    equity: Mapped[float] = mapped_column(Float, nullable=False)
    balance: Mapped[float] = mapped_column(Float, nullable=False)
    unrealized_pnl: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    daily_pnl: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    peak_equity: Mapped[float] = mapped_column(Float, nullable=False)
    drawdown_pct: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)


class BotState(Base):
    __tablename__ = "bot_state"
    __table_args__ = (
        CheckConstraint(
            "market_type IN ('usdtm_futures', 'spot', 'mt5_demo')",
            name="ck_bot_state_market_type",
        ),
        CheckConstraint("position_mode = 'one_way'", name="ck_bot_state_position_mode"),
        CheckConstraint("leverage >= 1 AND leverage <= 5", name="ck_bot_state_leverage_bounds"),
        CheckConstraint(
            "execution_mode IN ('signal_only', 'experimental_demo_auto', 'auto_demo')",
            name="ck_bot_state_execution_mode",
        ),
        CheckConstraint("account_env IN ('demo', 'real')", name="ck_bot_state_account_env"),
        CheckConstraint(
            "account_env != 'real' OR execution_mode != 'experimental_demo_auto'",
            name="ck_bot_state_real_no_experimental",
        ),
        CheckConstraint(
            "leverage_mode IN ('auto', 'manual')",
            name="ck_bot_state_leverage_mode",
        ),
        CheckConstraint(
            "(market_type IN ('usdtm_futures', 'mt5_demo') AND margin_mode = 'isolated' AND leverage BETWEEN 1 AND 5) "
            "OR (market_type = 'spot' AND margin_mode = 'cash' AND leverage = 1)",
            name="ck_bot_state_market_rules",
        ),
        CheckConstraint(
            "(kill_switch_triggered = false) OR (running = false)",
            name="ck_bot_state_kill_switch_stopped",
        ),
    )

    symbol: Mapped[str] = mapped_column(String(20), primary_key=True)
    market_type: Mapped[str] = mapped_column(
        String(20), primary_key=True, default="usdtm_futures"
    )
    account_env: Mapped[str] = mapped_column(String(16), nullable=False, default="demo")
    leverage: Mapped[int] = mapped_column(Integer, nullable=False, default=2)
    leverage_mode: Mapped[str] = mapped_column(String(16), nullable=False, default="manual")
    margin_mode: Mapped[str] = mapped_column(String(16), nullable=False, default="isolated")
    position_mode: Mapped[str] = mapped_column(String(16), nullable=False, default="one_way")
    execution_mode: Mapped[str] = mapped_column(String(32), nullable=False, default="signal_only")
    running: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    kill_switch_triggered: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    kill_switch_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    active_model_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("model_versions.id"), nullable=True
    )
    day_start_equity: Mapped[float | None] = mapped_column(Float, nullable=True)
    day_start_date: Mapped[str | None] = mapped_column(String(10), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow
    )


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    username: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    email: Mapped[str | None] = mapped_column(String(255), nullable=True, unique=True)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    role: Mapped[str] = mapped_column(String(20), nullable=False, default="admin")
    email_verified: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    is_approved: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    totp_secret_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)
    totp_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    verification_token_hash: Mapped[str | None] = mapped_column(String(128), nullable=True)
    reset_token_hash: Mapped[str | None] = mapped_column(String(128), nullable=True)
    reset_token_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    terms_accepted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    token_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    kill_switch_triggered: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    kill_switch_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )


class UserExchangeKey(Base):
    """Per-user encrypted DEMO exchange API keys (never returned raw; demo-only constraint)."""

    __tablename__ = "user_exchange_keys"
    __table_args__ = (
        CheckConstraint("exchange_name IN ('binance_demo')", name="ck_user_keys_demo_only"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    exchange_name: Mapped[str] = mapped_column(String(32), nullable=False, default="binance_demo")
    api_key_encrypted: Mapped[str] = mapped_column(Text, nullable=False)
    api_secret_encrypted: Mapped[str] = mapped_column(Text, nullable=False)
    key_last4: Mapped[str] = mapped_column(String(8), nullable=False)
    verified_no_withdrawals: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow
    )


class AuditLog(Base):
    """Security & account action audit trail."""

    __tablename__ = "audit_logs"
    __table_args__ = (Index("ix_audit_logs_user_created", "user_id", "created_at"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    username: Mapped[str | None] = mapped_column(String(64), nullable=True)
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    resource: Mapped[str] = mapped_column(String(128), nullable=False)
    detail: Mapped[str | None] = mapped_column(Text, nullable=True)
    ip_address: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )


class SystemLog(Base):
    __tablename__ = "system_logs"
    __table_args__ = (Index("ix_syslogs_level_created", "level", "created_at"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    level: Mapped[str] = mapped_column(String(16), nullable=False)
    module: Mapped[str] = mapped_column(String(64), nullable=False)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    context_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )


class Alert(Base):
    __tablename__ = "alerts"
    __table_args__ = (
        Index("ix_alerts_created_at", "created_at"),
        Index("ix_alerts_category_created", "category", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    severity: Mapped[str] = mapped_column(String(16), nullable=False)
    category: Mapped[str] = mapped_column(String(32), nullable=False)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    delivered: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    delivery_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )


class Mt5EaCommand(Base):
    __tablename__ = "mt5_ea_commands"
    __table_args__ = (Index("ix_mt5_ea_cmd_status_created", "status", "created_at"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    symbol: Mapped[str] = mapped_column(String(20), nullable=False)
    action: Mapped[str] = mapped_column(String(24), nullable=False)
    qty: Mapped[float] = mapped_column(Float, nullable=False)
    stop_loss: Mapped[float] = mapped_column(Float, nullable=False)
    leverage: Mapped[int] = mapped_column(Integer, nullable=False, default=2)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="pending")
    broker_ticket: Mapped[str | None] = mapped_column(String(128), nullable=True)
    filled_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    stop_order_confirmed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    trade_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("trades.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow
    )


class ScannerSignal(Base):
    __tablename__ = "scanner_signals"
    __table_args__ = (
        Index("ix_scanner_signals_created", "created_at"),
        Index("ix_scanner_signals_symbol_created", "symbol", "created_at"),
        CheckConstraint("account_env IN ('demo', 'real')", name="ck_scanner_signals_account_env"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_env: Mapped[str] = mapped_column(String(16), nullable=False, default="demo")
    scan_batch_id: Mapped[str] = mapped_column(String(64), nullable=False)
    symbol: Mapped[str] = mapped_column(String(20), nullable=False)
    market_type: Mapped[str] = mapped_column(String(20), nullable=False, default="usdtm_futures")
    side: Mapped[str] = mapped_column(String(8), nullable=False)
    expected_gross_return: Mapped[float] = mapped_column(Float, nullable=False)
    expected_net_return: Mapped[float] = mapped_column(Float, nullable=False)
    estimated_cost: Mapped[float] = mapped_column(Float, nullable=False)
    spread_bps: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    funding_rate_8h: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    entry_price: Mapped[float] = mapped_column(Float, nullable=False)
    stop_loss: Mapped[float | None] = mapped_column(Float, nullable=True)
    take_profit: Mapped[float | None] = mapped_column(Float, nullable=True)
    max_hold_bars: Mapped[int] = mapped_column(Integer, nullable=False, default=12)
    correlation_max: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    selected_leverage: Mapped[int | None] = mapped_column(Integer, nullable=True)
    coin_exchange_max_leverage: Mapped[int | None] = mapped_column(Integer, nullable=True)
    leverage_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    mtf_alignment: Mapped[int | None] = mapped_column(Integer, nullable=True)
    margin_required_usdt: Mapped[float | None] = mapped_column(Float, nullable=True)
    action_taken: Mapped[str] = mapped_column(String(64), nullable=False)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    model_version_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("model_versions.id"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )


class MarketSafetyDecision(Base):
    __tablename__ = "market_safety_decisions"
    __table_args__ = (
        Index("ix_safety_decisions_eval_at", "evaluated_at"),
        CheckConstraint(
            "decision IN ('TRADE', 'REDUCE', 'PAUSE')",
            name="ck_market_safety_decision",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    symbol: Mapped[str] = mapped_column(String(20), nullable=False, default="PORTFOLIO")
    decision: Mapped[str] = mapped_column(String(16), nullable=False)
    size_multiplier: Mapped[float] = mapped_column(Float, nullable=False, default=1.0)
    reasons_json: Mapped[list] = mapped_column(JSON, nullable=False)
    active_stop_losses_preserved: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True
    )
    macro_event: Mapped[str | None] = mapped_column(String(128), nullable=True)
    severe_headlines_json: Mapped[list | None] = mapped_column(JSON, nullable=True)
    volatility_metrics_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    data_freshness_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    evaluated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )


class RuntimeHeartbeat(Base):
    __tablename__ = "runtime_heartbeats"

    worker_name: Mapped[str] = mapped_column(String(64), primary_key=True)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="running")
    last_heartbeat_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )
    last_reconciled_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_decision: Mapped[str | None] = mapped_column(String(16), nullable=True)
    cycle_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)


class TradingSettings(Base):
    """Singleton user trading settings (applies to NEW trades only; bounded by hard DB CHECKs)."""

    __tablename__ = "trading_settings"
    __table_args__ = (
        CheckConstraint("id = 1", name="ck_trading_settings_singleton"),
        CheckConstraint(
            "min_leverage >= 1 AND min_leverage <= 5 AND max_leverage >= 1 AND max_leverage <= 5 "
            "AND min_leverage <= max_leverage",
            name="ck_trading_settings_leverage_range",
        ),
        CheckConstraint(
            "risk_per_trade_pct > 0 AND risk_per_trade_pct <= 0.01",
            name="ck_trading_settings_risk_per_trade",
        ),
        CheckConstraint(
            "daily_loss_limit_pct > 0 AND daily_loss_limit_pct <= 0.03",
            name="ck_trading_settings_daily_loss",
        ),
        CheckConstraint(
            "max_total_open_risk_pct > 0 AND max_total_open_risk_pct <= 0.03",
            name="ck_trading_settings_total_open_risk",
        ),
        CheckConstraint(
            "max_open_trades >= 1 AND max_open_trades <= 10",
            name="ck_trading_settings_max_open_trades",
        ),
        CheckConstraint(
            "allowed_direction IN ('both', 'long_only', 'short_only')",
            name="ck_trading_settings_direction",
        ),
        CheckConstraint(
            "min_ai_confidence >= 0.5 AND min_ai_confidence <= 0.95",
            name="ck_trading_settings_min_confidence",
        ),
        CheckConstraint(
            "min_expected_net_return_pct >= 0.0 AND min_expected_net_return_pct <= 0.10",
            name="ck_trading_settings_min_expected_return",
        ),
        CheckConstraint(
            "sl_atr_multiplier >= 0.5 AND sl_atr_multiplier <= 5.0",
            name="ck_trading_settings_sl_atr_mult",
        ),
        CheckConstraint(
            "tp_rr_ratio >= 1.0 AND tp_rr_ratio <= 6.0",
            name="ck_trading_settings_tp_rr_ratio",
        ),
        CheckConstraint(
            "max_hold_bars >= 1 AND max_hold_bars <= 168",
            name="ck_trading_settings_max_hold_bars",
        ),
        CheckConstraint(
            "early_exit_mode IN ('off', 'alert_only', 'auto')",
            name="ck_trading_settings_early_exit_mode",
        ),
        CheckConstraint(
            "preset_name IN ('conservative', 'balanced', 'aggressive', 'custom')",
            name="ck_trading_settings_preset",
        ),
        CheckConstraint(
            "simulated_capital_usdt >= 10.0 AND simulated_capital_usdt <= 1000000.0",
            name="ck_trading_settings_sim_capital",
        ),
        CheckConstraint(
            "sizing_profile IN ('standard', 'aggressive_demo')",
            name="ck_trading_settings_sizing_profile",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    preset_name: Mapped[str] = mapped_column(String(24), nullable=False, default="conservative")
    sizing_profile: Mapped[str] = mapped_column(String(32), nullable=False, default="standard")
    aggressive_confirmed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    simulated_capital_usdt: Mapped[float] = mapped_column(Float, nullable=False, default=100.0)
    min_leverage: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    max_leverage: Mapped[int] = mapped_column(Integer, nullable=False, default=3)
    risk_per_trade_pct: Mapped[float] = mapped_column(Float, nullable=False, default=0.005)
    daily_loss_limit_pct: Mapped[float] = mapped_column(Float, nullable=False, default=0.02)
    max_total_open_risk_pct: Mapped[float] = mapped_column(Float, nullable=False, default=0.02)
    max_open_trades: Mapped[int] = mapped_column(Integer, nullable=False, default=10)
    allowed_direction: Mapped[str] = mapped_column(String(16), nullable=False, default="both")
    coin_whitelist_json: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    coin_blacklist_json: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    min_ai_confidence: Mapped[float] = mapped_column(Float, nullable=False, default=0.60)
    min_expected_net_return_pct: Mapped[float] = mapped_column(Float, nullable=False, default=0.003)
    sl_atr_multiplier: Mapped[float] = mapped_column(Float, nullable=False, default=2.0)
    tp_rr_ratio: Mapped[float] = mapped_column(Float, nullable=False, default=2.0)
    max_hold_bars: Mapped[int] = mapped_column(Integer, nullable=False, default=24)
    early_exit_mode: Mapped[str] = mapped_column(String(16), nullable=False, default="alert_only")
    updated_by: Mapped[str] = mapped_column(String(64), nullable=False, default="system")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow
    )


class TradingSettingsHistory(Base):
    """Immutable audit trail of every Trading Settings modification."""

    __tablename__ = "trading_settings_history"
    __table_args__ = (Index("ix_trading_settings_hist_changed_at", "changed_at"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    changed_by: Mapped[str] = mapped_column(String(64), nullable=False)
    preset_name: Mapped[str] = mapped_column(String(24), nullable=False)
    previous_settings_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    new_settings_json: Mapped[dict] = mapped_column(JSON, nullable=False)
    diff_summary: Mapped[str] = mapped_column(Text, nullable=False)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    changed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )


class RealAccountState(Base):
    """Singleton state for the strictly gated Real Account (OFF by default)."""

    __tablename__ = "real_account_state"
    __table_args__ = (
        CheckConstraint("id = 1", name="ck_real_account_singleton"),
        CheckConstraint(
            "capital_cap_usdt > 0 AND capital_cap_usdt <= 100.0",
            name="ck_real_account_capital_cap",
        ),
        CheckConstraint(
            "max_leverage >= 1 AND max_leverage <= 20",
            name="ck_real_account_max_leverage",
        ),
        CheckConstraint(
            "max_risk_per_trade_pct > 0 AND max_risk_per_trade_pct <= 0.01",
            name="ck_real_account_risk_cap",
        ),
        CheckConstraint(
            "max_daily_loss_pct > 0 AND max_daily_loss_pct <= 0.03",
            name="ck_real_account_daily_loss",
        ),
        CheckConstraint(
            "max_open_trades >= 1 AND max_open_trades <= 2",
            name="ck_real_account_max_open_trades",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    operator_confirmed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    confirmed_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    confirmed_model_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("model_versions.id"), nullable=True
    )
    capital_cap_usdt: Mapped[float] = mapped_column(Float, nullable=False, default=100.0)
    max_leverage: Mapped[int] = mapped_column(Integer, nullable=False, default=20)
    max_risk_per_trade_pct: Mapped[float] = mapped_column(Float, nullable=False, default=0.01)
    max_daily_loss_pct: Mapped[float] = mapped_column(Float, nullable=False, default=0.03)
    max_open_trades: Mapped[int] = mapped_column(Integer, nullable=False, default=2)
    kill_switch_triggered: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    kill_switch_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_eligibility_check_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow
    )


class SignalProvider(Base):
    """External signal provider scorecard (paper-tracked; 100+ net-positive signals required for auto)."""

    __tablename__ = "signal_providers"
    __table_args__ = (
        CheckConstraint(
            "(auto_trade_enabled = false) OR (closed_signals >= 100 AND net_pnl_after_fees > 0.0)",
            name="ck_signal_provider_auto_gate",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False, unique=True)
    channel_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    total_signals: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    closed_signals: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    wins: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    net_pnl_after_fees: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    auto_trade_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow
    )


class ExternalSignal(Base):
    """Parsed, safety-checked, strategy-scored, and paper-tracked external trading signal."""

    __tablename__ = "external_signals"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    provider_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("signal_providers.id", ondelete="CASCADE"), nullable=False
    )
    owner_user_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    raw_text: Mapped[str] = mapped_column(Text, nullable=False)
    symbol: Mapped[str | None] = mapped_column(String(32), nullable=True)
    direction: Mapped[str | None] = mapped_column(String(16), nullable=True)
    entry_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    stop_loss: Mapped[float | None] = mapped_column(Float, nullable=True)
    targets_json: Mapped[list | None] = mapped_column(JSON, nullable=True)
    leverage: Mapped[int | None] = mapped_column(Integer, nullable=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="accepted_paper")
    reject_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    strategy_agreement: Mapped[str] = mapped_column(String(16), nullable=False, default="neutral")
    strategy_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    paper_exit_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    paper_net_pnl_pct: Mapped[float | None] = mapped_column(Float, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
