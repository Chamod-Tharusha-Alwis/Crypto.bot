"""Add signal_only execution_mode default, model approved_for_auto flag, trade TP/time-limit, and scanner_signals.

Revision ID: 0005_scanner_and_signal_only
Revises: 0004_mt5_ea_commands
Create Date: 2026-12-30
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0005_scanner_and_signal_only"
down_revision = "0004_mt5_ea_commands"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("model_versions") as batch_op:
        batch_op.add_column(
            sa.Column("approved_for_auto", sa.Boolean(), nullable=False, server_default=sa.false())
        )

    with op.batch_alter_table("bot_state") as batch_op:
        batch_op.add_column(
            sa.Column(
                "execution_mode", sa.String(16), nullable=False, server_default="signal_only"
            )
        )
        batch_op.create_check_constraint(
            "ck_bot_state_execution_mode",
            "execution_mode IN ('signal_only', 'auto_demo')",
        )

    with op.batch_alter_table("trades") as batch_op:
        batch_op.add_column(sa.Column("take_profit", sa.Float(), nullable=True))
        batch_op.add_column(sa.Column("max_hold_until", sa.DateTime(timezone=True), nullable=True))
        batch_op.add_column(
            sa.Column("risk_pct", sa.Float(), nullable=False, server_default="0.01")
        )

    op.create_table(
        "scanner_signals",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("scan_batch_id", sa.String(64), nullable=False),
        sa.Column("symbol", sa.String(20), nullable=False),
        sa.Column("market_type", sa.String(20), nullable=False, server_default="usdtm_futures"),
        sa.Column("side", sa.String(8), nullable=False),
        sa.Column("expected_gross_return", sa.Float(), nullable=False),
        sa.Column("expected_net_return", sa.Float(), nullable=False),
        sa.Column("estimated_cost", sa.Float(), nullable=False),
        sa.Column("spread_bps", sa.Float(), nullable=False, server_default="0"),
        sa.Column("funding_rate_8h", sa.Float(), nullable=False, server_default="0"),
        sa.Column("entry_price", sa.Float(), nullable=False),
        sa.Column("stop_loss", sa.Float(), nullable=True),
        sa.Column("take_profit", sa.Float(), nullable=True),
        sa.Column("max_hold_bars", sa.Integer(), nullable=False, server_default="12"),
        sa.Column("correlation_max", sa.Float(), nullable=False, server_default="0"),
        sa.Column("action_taken", sa.String(32), nullable=False),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("model_version_id", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["model_version_id"], ["model_versions.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_scanner_signals_created", "scanner_signals", ["created_at"])


def downgrade() -> None:
    op.drop_index("ix_scanner_signals_created", table_name="scanner_signals")
    op.drop_table("scanner_signals")

    with op.batch_alter_table("trades") as batch_op:
        batch_op.drop_column("risk_pct")
        batch_op.drop_column("max_hold_until")
        batch_op.drop_column("take_profit")

    with op.batch_alter_table("bot_state") as batch_op:
        batch_op.drop_constraint("ck_bot_state_execution_mode", type_="check")
        batch_op.drop_column("execution_mode")

    with op.batch_alter_table("model_versions") as batch_op:
        batch_op.drop_column("approved_for_auto")
