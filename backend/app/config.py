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

    # Database
    database_url: str = Field(
        default="postgresql+psycopg://trader:change_me_local_only@localhost:5432/trading_bot",
        alias="DATABASE_URL",
    )

    # Binance Demo Trading API credentials (kept in .env only; CCXT enable_demo_trading(True))
    binance_demo_api_key: str = Field(default="", alias="BINANCE_DEMO_API_KEY")
    binance_demo_api_secret: str = Field(default="", alias="BINANCE_DEMO_API_SECRET")

    # Local MQL5 Expert Advisor demo-only bridge auth token
    mt5_ea_bridge_token: str = Field(default="", alias="MT5_EA_BRIDGE_TOKEN")

    # Artifacts
    model_artifacts_dir: Path = Field(default=Path("./artifacts/models"), alias="MODEL_ARTIFACTS_DIR")

    # Auth & Alerts
    jwt_secret_key: str = Field(default="dev-only-override-in-env", alias="JWT_SECRET_KEY")
    admin_username: str = Field(default="admin", alias="ADMIN_USERNAME")
    admin_password: str = Field(default="", alias="ADMIN_PASSWORD")
    alert_webhook_url: str = Field(default="", alias="ALERT_WEBHOOK_URL")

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
