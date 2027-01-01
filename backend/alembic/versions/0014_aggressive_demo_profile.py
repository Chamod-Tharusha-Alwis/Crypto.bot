"""Demo-only Aggressive sizing profile columns and demo-scoped leverage ceiling (up to 75x BTC/ETH).

Conservative standard profile remains default. Standard & Real trades remain strictly <=20x at DB level.
Only explicitly tagged (account_env='demo' AND sizing_profile='aggressive_demo') trades allow 21x-75x.

Revision ID: 0014_aggressive_demo_profile
Revises: 0013_multiuser_audit
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "0014_aggressive_demo_profile"
down_revision = "0013_multiuser_audit"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 1. Add sizing_profile (default 'standard' -> Conservative) & confirmation timestamp to trading_settings.
    op.add_column(
        "trading_settings",
        sa.Column("sizing_profile", sa.String(length=32), nullable=False, server_default="standard"),
    )
    op.add_column(
        "trading_settings",
        sa.Column("aggressive_confirmed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_check_constraint(
        "ck_trading_settings_sizing_profile",
        "trading_settings",
        "sizing_profile IN ('standard', 'aggressive_demo')",
    )

    # 2. Add sizing_profile to trades (default 'standard' -> <=20x ALWAYS; 'aggressive_demo' ONLY on demo futures up to 75x).
    op.add_column(
        "trades",
        sa.Column("sizing_profile", sa.String(length=32), nullable=False, server_default="standard"),
    )
    op.create_check_constraint(
        "ck_trades_sizing_profile",
        "trades",
        "sizing_profile IN ('standard', 'aggressive_demo') "
        "AND (account_env != 'real' OR sizing_profile = 'standard')",
    )

    op.drop_constraint("ck_trades_leverage_bounds", "trades", type_="check")
    op.drop_constraint("ck_trades_futures_rules", "trades", type_="check")
    op.create_check_constraint(
        "ck_trades_leverage_bounds",
        "trades",
        "(sizing_profile = 'standard' AND leverage >= 1 AND leverage <= 20) "
        "OR (account_env = 'demo' AND sizing_profile = 'aggressive_demo' AND leverage >= 1 AND leverage <= 75)",
    )
    op.create_check_constraint(
        "ck_trades_futures_rules",
        "trades",
        "market_type NOT IN ('usdtm_futures', 'mt5_demo') OR "
        "(side IN ('long', 'short') AND margin_mode = 'isolated' AND ("
        "(sizing_profile = 'standard' AND leverage BETWEEN 1 AND 20) OR "
        "(account_env = 'demo' AND sizing_profile = 'aggressive_demo' AND leverage BETWEEN 1 AND 75)))",
    )


def downgrade() -> None:
    op.execute("UPDATE trades SET leverage = LEAST(leverage, 20), sizing_profile = 'standard' WHERE leverage > 20 OR sizing_profile != 'standard'")
    op.drop_constraint("ck_trades_futures_rules", "trades", type_="check")
    op.drop_constraint("ck_trades_leverage_bounds", "trades", type_="check")
    op.drop_constraint("ck_trades_sizing_profile", "trades", type_="check")
    op.drop_column("trades", "sizing_profile")
    op.create_check_constraint(
        "ck_trades_leverage_bounds",
        "trades",
        "leverage >= 1 AND leverage <= 20",
    )
    op.create_check_constraint(
        "ck_trades_futures_rules",
        "trades",
        "market_type NOT IN ('usdtm_futures', 'mt5_demo') OR "
        "(side IN ('long', 'short') AND margin_mode = 'isolated' AND leverage BETWEEN 1 AND 20)",
    )
    op.drop_constraint("ck_trading_settings_sizing_profile", "trading_settings", type_="check")
    op.drop_column("trading_settings", "aggressive_confirmed_at")
    op.drop_column("trading_settings", "sizing_profile")
