"""Raise futures max leverage ceiling to 5x, add dynamic leverage metadata & leverage_mode.

Revision ID: 0007_dynamic_leverage_and_all_coin_ai
Revises: 0006_safety_filter_and_runtime
Create Date: 2026-12-30
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0007_dynamic_leverage_all_coin"
down_revision = "0006_safety_filter_and_runtime"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 1. Update trades leverage constraints (1..5) and add dynamic leverage transparency columns.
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
    with op.batch_alter_table("trades") as batch_op:
        batch_op.add_column(sa.Column("selected_leverage", sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column("coin_exchange_max_leverage", sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column("leverage_reason", sa.Text(), nullable=True))

    # 2. Update bot_state leverage constraints (1..5) and add leverage_mode ('auto' | 'manual').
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
    with op.batch_alter_table("bot_state") as batch_op:
        batch_op.add_column(
            sa.Column("leverage_mode", sa.String(16), nullable=False, server_default="manual")
        )
    op.create_check_constraint(
        "ck_bot_state_leverage_mode", "bot_state", "leverage_mode IN ('auto', 'manual')"
    )

    # 3. Add AI scoring & dynamic leverage transparency columns to scanner_signals.
    with op.batch_alter_table("scanner_signals") as batch_op:
        batch_op.add_column(sa.Column("selected_leverage", sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column("coin_exchange_max_leverage", sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column("leverage_reason", sa.Text(), nullable=True))
        batch_op.add_column(sa.Column("confidence", sa.Float(), nullable=True))
        batch_op.add_column(sa.Column("mtf_alignment", sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column("margin_required_usdt", sa.Float(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("scanner_signals") as batch_op:
        batch_op.drop_column("margin_required_usdt")
        batch_op.drop_column("mtf_alignment")
        batch_op.drop_column("confidence")
        batch_op.drop_column("leverage_reason")
        batch_op.drop_column("coin_exchange_max_leverage")
        batch_op.drop_column("selected_leverage")

    op.drop_constraint("ck_bot_state_leverage_mode", "bot_state", type_="check")
    with op.batch_alter_table("bot_state") as batch_op:
        batch_op.drop_column("leverage_mode")

    # Clamp any 4x/5x rows before restoring 1..3 constraints so downgrade is always clean.
    op.execute("UPDATE bot_state SET leverage = 3 WHERE leverage > 3")
    op.execute("UPDATE trades SET leverage = 3 WHERE leverage > 3")

    op.drop_constraint("ck_bot_state_leverage_bounds", "bot_state", type_="check")
    op.drop_constraint("ck_bot_state_market_rules", "bot_state", type_="check")
    op.create_check_constraint(
        "ck_bot_state_leverage_bounds", "bot_state", "leverage >= 1 AND leverage <= 3"
    )
    op.create_check_constraint(
        "ck_bot_state_market_rules",
        "bot_state",
        "(market_type IN ('usdtm_futures', 'mt5_demo') AND margin_mode = 'isolated' AND leverage BETWEEN 1 AND 3) "
        "OR (market_type = 'spot' AND margin_mode = 'cash' AND leverage = 1)",
    )

    with op.batch_alter_table("trades") as batch_op:
        batch_op.drop_column("leverage_reason")
        batch_op.drop_column("coin_exchange_max_leverage")
        batch_op.drop_column("selected_leverage")

    op.drop_constraint("ck_trades_leverage_bounds", "trades", type_="check")
    op.drop_constraint("ck_trades_futures_rules", "trades", type_="check")
    op.create_check_constraint(
        "ck_trades_leverage_bounds", "trades", "leverage >= 1 AND leverage <= 3"
    )
    op.create_check_constraint(
        "ck_trades_futures_rules",
        "trades",
        "market_type NOT IN ('usdtm_futures', 'mt5_demo') OR "
        "(side IN ('long', 'short') AND margin_mode = 'isolated' AND leverage BETWEEN 1 AND 3)",
    )
