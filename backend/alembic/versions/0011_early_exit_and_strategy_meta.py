"""Phase 6 & 7: Add early_exit_mode to trading_settings and strategy attribution fields to trades.

Revision ID: 0011_early_exit_strategy
Revises: 0010_bot_cleanup_max_10
Create Date: 2027-01-01
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0011_early_exit_strategy"
down_revision = "0010_bot_cleanup_max_10"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("trading_settings") as batch_op:
        batch_op.add_column(
            sa.Column(
                "early_exit_mode",
                sa.String(16),
                nullable=False,
                server_default="alert_only",
            )
        )
    op.create_check_constraint(
        "ck_trading_settings_early_exit_mode",
        "trading_settings",
        "early_exit_mode IN ('off', 'alert_only', 'auto')",
    )

    with op.batch_alter_table("trades") as batch_op:
        batch_op.add_column(sa.Column("strategy_name", sa.String(64), nullable=True))
        batch_op.add_column(sa.Column("strategy_version", sa.String(32), nullable=True))
        batch_op.add_column(sa.Column("timeframe", sa.String(10), nullable=True))
        batch_op.add_column(sa.Column("confidence", sa.Float(), nullable=True))
        batch_op.add_column(sa.Column("entry_reason", sa.String(255), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("trades") as batch_op:
        batch_op.drop_column("entry_reason")
        batch_op.drop_column("confidence")
        batch_op.drop_column("timeframe")
        batch_op.drop_column("strategy_version")
        batch_op.drop_column("strategy_name")

    op.drop_constraint("ck_trading_settings_early_exit_mode", "trading_settings", type_="check")
    with op.batch_alter_table("trading_settings") as batch_op:
        batch_op.drop_column("early_exit_mode")
