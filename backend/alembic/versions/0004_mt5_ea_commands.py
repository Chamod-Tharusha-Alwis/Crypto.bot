"""Add mt5_ea_commands queue table for local MQL5 EA demo execution bridge.

Revision ID: 0004_mt5_ea_commands
Revises: 0003_separate_market_types
Create Date: 2026-12-30
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0004_mt5_ea_commands"
down_revision = "0003_separate_market_types"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "mt5_ea_commands",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("symbol", sa.String(20), nullable=False),
        sa.Column("action", sa.String(24), nullable=False),
        sa.Column("qty", sa.Float(), nullable=False),
        sa.Column("stop_loss", sa.Float(), nullable=False),
        sa.Column("leverage", sa.Integer(), nullable=False, server_default="2"),
        sa.Column("status", sa.String(24), nullable=False, server_default="pending"),
        sa.Column("broker_ticket", sa.String(128), nullable=True),
        sa.Column("filled_price", sa.Float(), nullable=True),
        sa.Column("stop_order_confirmed", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("trade_id", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["trade_id"], ["trades.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_mt5_ea_cmd_status_created", "mt5_ea_commands", ["status", "created_at"])


def downgrade() -> None:
    op.drop_index("ix_mt5_ea_cmd_status_created", table_name="mt5_ea_commands")
    op.drop_table("mt5_ea_commands")
