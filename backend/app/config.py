"""Application configuration loaded from environment / .env with hard safety validation."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.safety import (
    FUTURES_DEFAULT_LEVERAGE,
    FUTURES_REQUIRED_MARGIN_MODE,
    FUTURES_REQUIRED_POSITION_MODE,
    LOCKED_TRADING_MODE,
    MARKET_TYPE_FUTURES,
    SPOT_REQUIRED_LEVERAGE,
    SPOT_REQUIRED_MARGIN_MODE,
    assert_market_config,
    assert_paper_demo_mode,
)


def normalize_database_url(url: str) -> str:
    """Normalize Render/Heroku postgres:// or postgresql:// URLs to SQLAlchemy psycopg3 driver."""
    trimmed = url.strip()
    if trimmed.startswith("postgres://"):
        return "postgresql+psycopg://" + trimmed[len("postgres://") :]
    if trimmed.startswith("postgresql://"):
        return "postgresql+psycopg://" + trimmed[len("postgresql://") :]
    return trimmed


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Hard safety lock — validated on every instantiation.
    trading_mode: str = Field(default=LOCKED_TRADING_MODE, alias="TRADING_MODE")

    # Market defaults (selectable per bot: usdtm_futures default, spot optional)
    default_timeframe: str = Field(default="1h", alias="DEFAULT_TIMEFRAME")
    binance_market_type: Literal["usdtm_futures", "spot"] = Field(
        default=MARKET_TYPE_FUTURES, alias="BINANCE_MARKET_TYPE"
    )
    binance_futures_leverage: int = Field(
        default=FUTURES_DEFAULT_LEVERAGE, alias="BINANCE_FUTURES_LEVERAGE"
    )
    binance_futures_margin_mode: str = Field(
        default=FUTURES_REQUIRED_MARGIN_MODE, alias="BINANCE_FUTURES_MARGIN_MODE"
    )
    binance_futures_position_mode: str = Field(
        default=FUTURES_REQUIRED_POSITION_MODE, alias="BINANCE_FUTURES_POSITION_MODE"
    )

    # Database (Render managed Postgres or local Docker Postgres)
    database_url: str = Field(
        default="postgresql+psycopg://trader:change_me_local_only@localhost:5432/trading_bot",
        alias="DATABASE_URL",
    )

    # Binance Demo Trading API credentials (kept in .env only; CCXT enable_demo_trading(True))
    binance_demo_api_key: str = Field(default="", alias="BINANCE_DEMO_API_KEY")
    binance_demo_api_secret: str = Field(default="", alias="BINANCE_DEMO_API_SECRET")
    demo_simulated_capital_usdt: float = Field(
        default=100.0, alias="DEMO_SIMULATED_CAPITAL_USDT"
    )

    # Real Account (OFF by default — separate keys, gated by 3-month profitable demo + approval + confirmation)
    real_account_enabled: bool = Field(default=False, alias="REAL_ACCOUNT_ENABLED")
    binance_real_api_key: str = Field(default="", alias="BINANCE_REAL_API_KEY")
    binance_real_api_secret: str = Field(default="", alias="BINANCE_REAL_API_SECRET")

    # Local MQL5 Expert Advisor demo-only bridge auth token
    mt5_ea_bridge_token: str = Field(default="", alias="MT5_EA_BRIDGE_TOKEN")

    # Artifacts
    model_artifacts_dir: Path = Field(default=Path("./artifacts/models"), alias="MODEL_ARTIFACTS_DIR")

    # Auth & CORS
    jwt_secret_key: str = Field(default="dev-only-override-in-env", alias="JWT_SECRET_KEY")
    credentials_master_key: str = Field(default="", alias="CREDENTIALS_MASTER_KEY")
    admin_username: str = Field(default="admin", alias="ADMIN_USERNAME")
    admin_password: str = Field(default="", alias="ADMIN_PASSWORD")
    cors_allow_origins: str = Field(
        default="http://localhost:3000,http://127.0.0.1:3000,http://localhost:5173,http://127.0.0.1:5173",
        alias="CORS_ALLOW_ORIGINS",
    )

    # Alerts: Resend HTTPS API + optional webhook
    # Disabled by default in local dev & tests so test runs NEVER burn real Resend quota!
    # Production docker-compose.prod.yml explicitly enables EMAIL_ALERTS_ENABLED=true.
    email_alerts_enabled: bool = Field(default=False, alias="EMAIL_ALERTS_ENABLED")
    resend_api_key: str = Field(default="", alias="RESEND_API_KEY")
    alert_email_to: str = Field(default="", alias="ALERT_EMAIL_TO")
    alert_email_from: str = Field(
        default="Trading Bot Demo <onboarding@resend.dev>", alias="ALERT_EMAIL_FROM"
    )
    alert_webhook_url: str = Field(default="", alias="ALERT_WEBHOOK_URL")

    @property
    def normalized_database_url(self) -> str:
        return normalize_database_url(self.database_url)

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_allow_origins.split(",") if o.strip()]

    @model_validator(mode="after")
    def _enforce_safety_locks(self) -> Settings:
        assert_paper_demo_mode(self.trading_mode)
        if self.binance_market_type == MARKET_TYPE_FUTURES:
            assert_market_config(
                market_type=MARKET_TYPE_FUTURES,
                leverage=self.binance_futures_leverage,
                margin_mode=self.binance_futures_margin_mode,
                position_mode=self.binance_futures_position_mode,
            )
        else:
            assert_market_config(
                market_type=self.binance_market_type,
                leverage=SPOT_REQUIRED_LEVERAGE,
                margin_mode=SPOT_REQUIRED_MARGIN_MODE,
                position_mode=self.binance_futures_position_mode,
            )
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
