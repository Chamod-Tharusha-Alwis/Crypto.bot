"""Add trading_settings & trading_settings_history tables and raise futures ceiling to 20x.

Revision ID: 0008_trading_settings_and_20x
Revises: 0007_dynamic_leverage_all_coin
Create Date: 2026-12-30
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0008_trading_settings_and_20x"
down_revision = "0007_dynamic_leverage_all_coin"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 1. Update trades & bot_state futures leverage ceiling from 5x -> 20x (isolated + one_way unchanged).
    op.drop_constraint("ck_trades_leverage_bounds", "trades", type_="check")
    op.drop_constraint("ck_trades_futures_rules", "trades", type_="check")
    op.create_check_constraint(
        "ck_trades_leverage_bounds", "trades", "leverage >= 1 AND leverage <= 20"
    )
    op.create_check_constraint(
        "ck_trades_futures_rules",
        "trades",
        "market_type NOT IN ('usdtm_futures', 'mt5_demo') OR "
        "(side IN ('long', 'short') AND margin_mode = 'isolated' AND leverage BETWEEN 1 AND 20)",
    )

    op.drop_constraint("ck_bot_state_leverage_bounds", "bot_state", type_="check")
    op.drop_constraint("ck_bot_state_market_rules", "bot_state", type_="check")
    op.create_check_constraint(
        "ck_bot_state_leverage_bounds", "bot_state", "leverage >= 1 AND leverage <= 20"
    )
    op.create_check_constraint(
        "ck_bot_state_market_rules",
        "bot_state",
        "(market_type IN ('usdtm_futures', 'mt5_demo') AND margin_mode = 'isolated' AND leverage BETWEEN 1 AND 20) "
        "OR (market_type = 'spot' AND margin_mode = 'cash' AND leverage = 1)",
    )

    # 2. Create singleton trading_settings table with strict DB-level safety CHECK constraints.
    op.create_table(
        "trading_settings",
        sa.Column("id", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("preset_name", sa.String(24), nullable=False, server_default="conservative"),
        sa.Column("min_leverage", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("max_leverage", sa.Integer(), nullable=False, server_default="3"),
        sa.Column("risk_per_trade_pct", sa.Float(), nullable=False, server_default="0.005"),
        sa.Column("daily_loss_limit_pct", sa.Float(), nullable=False, server_default="0.02"),
        sa.Column("max_total_open_risk_pct", sa.Float(), nullable=False, server_default="0.02"),
        sa.Column("max_open_trades", sa.Integer(), nullable=False, server_default="3"),
        sa.Column("allowed_direction", sa.String(16), nullable=False, server_default="both"),
        sa.Column("coin_whitelist_json", sa.JSON(), nullable=False),
        sa.Column("coin_blacklist_json", sa.JSON(), nullable=False),
        sa.Column("min_ai_confidence", sa.Float(), nullable=False, server_default="0.60"),
        sa.Column("min_expected_net_return_pct", sa.Float(), nullable=False, server_default="0.003"),
        sa.Column("sl_atr_multiplier", sa.Float(), nullable=False, server_default="2.0"),
        sa.Column("tp_rr_ratio", sa.Float(), nullable=False, server_default="2.0"),
        sa.Column("max_hold_bars", sa.Integer(), nullable=False, server_default="24"),
        sa.Column("updated_by", sa.String(64), nullable=False, server_default="system"),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.CheckConstraint("id = 1", name="ck_trading_settings_singleton"),
        sa.CheckConstraint(
            "min_leverage >= 1 AND min_leverage <= 20 AND max_leverage >= 1 AND max_leverage <= 20 "
            "AND min_leverage <= max_leverage",
            name="ck_trading_settings_leverage_range",
        ),
        sa.CheckConstraint(
            "risk_per_trade_pct > 0 AND risk_per_trade_pct <= 0.01",
            name="ck_trading_settings_risk_per_trade",
        ),
        sa.CheckConstraint(
            "daily_loss_limit_pct > 0 AND daily_loss_limit_pct <= 0.03",
            name="ck_trading_settings_daily_loss",
        ),
        sa.CheckConstraint(
            "max_total_open_risk_pct > 0 AND max_total_open_risk_pct <= 0.03",
            name="ck_trading_settings_total_open_risk",
        ),
        sa.CheckConstraint(
            "max_open_trades >= 1 AND max_open_trades <= 5",
            name="ck_trading_settings_max_open_trades",
        ),
        sa.CheckConstraint(
            "allowed_direction IN ('both', 'long_only', 'short_only')",
            name="ck_trading_settings_direction",
        ),
        sa.CheckConstraint(
            "min_ai_confidence >= 0.5 AND min_ai_confidence <= 0.95",
            name="ck_trading_settings_min_confidence",
        ),
        sa.CheckConstraint(
            "min_expected_net_return_pct >= 0.0 AND min_expected_net_return_pct <= 0.10",
            name="ck_trading_settings_min_expected_return",
        ),
        sa.CheckConstraint(
            "sl_atr_multiplier >= 0.5 AND sl_atr_multiplier <= 5.0",
            name="ck_trading_settings_sl_atr_mult",
        ),
        sa.CheckConstraint(
            "tp_rr_ratio >= 1.0 AND tp_rr_ratio <= 6.0",
            name="ck_trading_settings_tp_rr_ratio",
        ),
        sa.CheckConstraint(
            "max_hold_bars >= 1 AND max_hold_bars <= 168",
            name="ck_trading_settings_max_hold_bars",
        ),
        sa.CheckConstraint(
            "preset_name IN ('conservative', 'balanced', 'aggressive', 'custom')",
            name="ck_trading_settings_preset",
        ),
    )

    # 3. Create immutable trading_settings_history audit log table.
    op.create_table(
        "trading_settings_history",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("changed_by", sa.String(64), nullable=False),
        sa.Column("preset_name", sa.String(24), nullable=False),
        sa.Column("previous_settings_json", sa.JSON(), nullable=True),
        sa.Column("new_settings_json", sa.JSON(), nullable=False),
        sa.Column("diff_summary", sa.Text(), nullable=False),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("changed_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_trading_settings_hist_changed_at", "trading_settings_history", ["changed_at"]
    )


def downgrade() -> None:
    op.drop_index("ix_trading_settings_hist_changed_at", table_name="trading_settings_history")
    op.drop_table("trading_settings_history")
    op.drop_table("trading_settings")

    op.execute("UPDATE bot_state SET leverage = 5 WHERE leverage > 5")
    op.execute("UPDATE trades SET leverage = 5 WHERE leverage > 5")

    op.drop_constraint("ck_bot_state_leverage_bounds", "bot_state", type_="check")
    op.drop_constraint("ck_bot_state_market_rules", "bot_state", type_="check")
    op.create_check_constraint(
        "ck_bot_state_leverage_bounds", "bot_state", "leverage >= 1 AND leverage <= 5"
    )
    op.create_check_constraint(
        "ck_bot_state_market_rules",
        "bot_state",
        "(market_type IN ('usdtm_futures', 'mt5_demo') AND margin_mode = 'isolated' AND leverage BETWEEN 1 AND 5) "
        "OR (market_type = 'spot' AND margin_mode = 'cash' AND leverage = 1)",
    )

    op.drop_constraint("ck_trades_leverage_bounds", "trades", type_="check")
    op.drop_constraint("ck_trades_futures_rules", "trades", type_="check")
    op.create_check_constraint(
        "ck_trades_leverage_bounds", "trades", "leverage >= 1 AND leverage <= 5"
    )
    op.create_check_constraint(
        "ck_trades_futures_rules",
        "trades",
        "market_type NOT IN ('usdtm_futures', 'mt5_demo') OR "
        "(side IN ('long', 'short') AND margin_mode = 'isolated' AND leverage BETWEEN 1 AND 5)",
    )
