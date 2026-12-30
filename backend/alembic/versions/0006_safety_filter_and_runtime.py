"""Add market_safety_decisions, runtime_heartbeats, and unique trades.client_order_id.

Revision ID: 0006_safety_filter_and_runtime
Revises: 0005_scanner_and_signal_only
Create Date: 2026-12-30
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0006_safety_filter_and_runtime"
down_revision = "0005_scanner_and_signal_only"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("trades") as batch_op:
        batch_op.add_column(sa.Column("client_order_id", sa.String(64), nullable=True))
        batch_op.create_unique_constraint("uq_trades_client_order_id", ["client_order_id"])

    op.create_table(
        "market_safety_decisions",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("symbol", sa.String(20), nullable=False, server_default="PORTFOLIO"),
        sa.Column("decision", sa.String(16), nullable=False),
        sa.Column("size_multiplier", sa.Float(), nullable=False, server_default="1.0"),
        sa.Column("reasons_json", sa.JSON(), nullable=False),
        sa.Column(
            "active_stop_losses_preserved",
            sa.Boolean(),
            nullable=False,
            server_default=sa.true(),
        ),
        sa.Column("macro_event", sa.String(128), nullable=True),
        sa.Column("severe_headlines_json", sa.JSON(), nullable=True),
        sa.Column("volatility_metrics_json", sa.JSON(), nullable=True),
        sa.Column("data_freshness_json", sa.JSON(), nullable=True),
        sa.Column("evaluated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "decision IN ('TRADE', 'REDUCE', 'PAUSE')", name="ck_market_safety_decision"
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_safety_decisions_eval_at", "market_safety_decisions", ["evaluated_at"])

    op.create_table(
        "runtime_heartbeats",
        sa.Column("worker_name", sa.String(64), nullable=False),
        sa.Column("status", sa.String(24), nullable=False, server_default="running"),
        sa.Column("last_heartbeat_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_reconciled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_decision", sa.String(16), nullable=True),
        sa.Column("cycle_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("worker_name"),
    )


def downgrade() -> None:
    op.drop_table("runtime_heartbeats")
    op.drop_index("ix_safety_decisions_eval_at", table_name="market_safety_decisions")
    op.drop_table("market_safety_decisions")

    with op.batch_alter_table("trades") as batch_op:
        batch_op.drop_constraint("uq_trades_client_order_id", type_="unique")
        batch_op.drop_column("client_order_id")
