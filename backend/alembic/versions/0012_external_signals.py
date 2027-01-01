"""Phase 8: External signals inbox and provider paper-tracking tables.

Revision ID: 0012_external_signals
Revises: 0011_early_exit_strategy
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "0012_external_signals"
down_revision = "0011_early_exit_strategy"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "signal_providers",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("name", sa.String(length=128), nullable=False, unique=True),
        sa.Column("channel_id", sa.String(length=128), nullable=True),
        sa.Column("total_signals", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("closed_signals", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("wins", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("net_pnl_after_fees", sa.Float(), nullable=False, server_default="0.0"),
        sa.Column("auto_trade_enabled", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint(
            "(auto_trade_enabled = false) OR (closed_signals >= 100 AND net_pnl_after_fees > 0.0)",
            name="ck_signal_provider_auto_gate",
        ),
    )

    op.create_table(
        "external_signals",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column(
            "provider_id",
            sa.Integer(),
            sa.ForeignKey("signal_providers.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("raw_text", sa.Text(), nullable=False),
        sa.Column("symbol", sa.String(length=32), nullable=True),
        sa.Column("direction", sa.String(length=16), nullable=True),
        sa.Column("entry_price", sa.Float(), nullable=True),
        sa.Column("stop_loss", sa.Float(), nullable=True),
        sa.Column("targets_json", sa.JSON(), nullable=True),
        sa.Column("leverage", sa.Integer(), nullable=True),
        sa.Column("status", sa.String(length=32), nullable=False, server_default="accepted_paper"),
        sa.Column("reject_reason", sa.Text(), nullable=True),
        sa.Column("strategy_agreement", sa.String(length=16), nullable=False, server_default="neutral"),
        sa.Column("strategy_reason", sa.Text(), nullable=True),
        sa.Column("paper_exit_price", sa.Float(), nullable=True),
        sa.Column("paper_net_pnl_pct", sa.Float(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_external_signals_provider_created", "external_signals", ["provider_id", "created_at"])


def downgrade() -> None:
    op.drop_index("ix_external_signals_provider_created", table_name="external_signals")
    op.drop_table("external_signals")
    op.drop_table("signal_providers")
