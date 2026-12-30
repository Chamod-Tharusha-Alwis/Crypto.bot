"""Add funding_rates table and futures/spot market safety constraints on bot_state and trades.

Revision ID: 0002_futures_funding_constraints
Revises: 0001_initial_schema
Create Date: 2026-12-30
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0002_futures_funding_constraints"
down_revision = "0001_initial_schema"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "funding_rates",
        sa.Column("symbol", sa.String(20), nullable=False),
        sa.Column("funding_time", sa.DateTime(timezone=True), nullable=False),
        sa.Column("funding_rate", sa.Float(), nullable=False),
        sa.Column("mark_price", sa.Float(), nullable=True),
        sa.Column("source", sa.String(32), nullable=False),
        sa.Column("ingested_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("symbol", "funding_time"),
    )

    with op.batch_alter_table("bot_state") as batch_op:
        batch_op.add_column(
            sa.Column("market_type", sa.String(20), nullable=False, server_default="usdtm_futures")
        )
        batch_op.add_column(sa.Column("leverage", sa.Integer(), nullable=False, server_default="2"))
        batch_op.add_column(
            sa.Column("margin_mode", sa.String(16), nullable=False, server_default="isolated")
        )
        batch_op.add_column(
            sa.Column("position_mode", sa.String(16), nullable=False, server_default="one_way")
        )
        batch_op.create_check_constraint(
            "ck_bot_state_market_type", "market_type IN ('usdtm_futures', 'spot')"
        )
        batch_op.create_check_constraint("ck_bot_state_position_mode", "position_mode = 'one_way'")
        batch_op.create_check_constraint(
            "ck_bot_state_leverage_bounds", "leverage >= 1 AND leverage <= 3"
        )
        batch_op.create_check_constraint(
            "ck_bot_state_market_rules",
            "(market_type = 'usdtm_futures' AND margin_mode = 'isolated' AND leverage BETWEEN 1 AND 3) "
            "OR (market_type = 'spot' AND margin_mode = 'cash' AND leverage = 1)",
        )

    with op.batch_alter_table("trades") as batch_op:
        batch_op.add_column(
            sa.Column("market_type", sa.String(20), nullable=False, server_default="usdtm_futures")
        )
        batch_op.add_column(sa.Column("leverage", sa.Integer(), nullable=False, server_default="2"))
        batch_op.add_column(
            sa.Column("margin_mode", sa.String(16), nullable=False, server_default="isolated")
        )
        batch_op.add_column(sa.Column("stop_order_id", sa.String(128), nullable=True))
        batch_op.add_column(sa.Column("liquidation_price", sa.Float(), nullable=True))
        batch_op.add_column(
            sa.Column("funding_paid", sa.Float(), nullable=False, server_default="0")
        )
        batch_op.add_column(
            sa.Column("liquidated", sa.Boolean(), nullable=False, server_default=sa.false())
        )
        batch_op.create_check_constraint(
            "ck_trades_market_type", "market_type IN ('usdtm_futures', 'spot')"
        )
        batch_op.create_check_constraint(
            "ck_trades_leverage_bounds", "leverage >= 1 AND leverage <= 3"
        )
        batch_op.create_check_constraint(
            "ck_trades_spot_rules",
            "market_type != 'spot' OR (side = 'long' AND leverage = 1 AND margin_mode = 'cash')",
        )
        batch_op.create_check_constraint(
            "ck_trades_futures_rules",
            "market_type != 'usdtm_futures' OR "
            "(side IN ('long', 'short') AND margin_mode = 'isolated' AND leverage BETWEEN 1 AND 3)",
        )


def downgrade() -> None:
    with op.batch_alter_table("trades") as batch_op:
        batch_op.drop_constraint("ck_trades_futures_rules", type_="check")
        batch_op.drop_constraint("ck_trades_spot_rules", type_="check")
        batch_op.drop_constraint("ck_trades_leverage_bounds", type_="check")
        batch_op.drop_constraint("ck_trades_market_type", type_="check")
        batch_op.drop_column("liquidated")
        batch_op.drop_column("funding_paid")
        batch_op.drop_column("liquidation_price")
        batch_op.drop_column("stop_order_id")
        batch_op.drop_column("margin_mode")
        batch_op.drop_column("leverage")
        batch_op.drop_column("market_type")

    with op.batch_alter_table("bot_state") as batch_op:
        batch_op.drop_constraint("ck_bot_state_market_rules", type_="check")
        batch_op.drop_constraint("ck_bot_state_leverage_bounds", type_="check")
        batch_op.drop_constraint("ck_bot_state_position_mode", type_="check")
        batch_op.drop_constraint("ck_bot_state_market_type", type_="check")
        batch_op.drop_column("position_mode")
        batch_op.drop_column("margin_mode")
        batch_op.drop_column("leverage")
        batch_op.drop_column("market_type")

    op.drop_table("funding_rates")
