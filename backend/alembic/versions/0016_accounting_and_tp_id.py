"""Add trade tp_order_id, accounting_status ('pending'|'reconciled'|'estimated'),
and realized_pnl_source without deleting or altering any historical trade rows."""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "0016_accounting_and_tp_id"
down_revision = "0015_v3_hardening"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("trades", sa.Column("tp_order_id", sa.String(length=128), nullable=True))
    op.add_column(
        "trades",
        sa.Column(
            "accounting_status",
            sa.String(length=24),
            nullable=False,
            server_default="reconciled",
        ),
    )
    op.add_column(
        "trades",
        sa.Column("realized_pnl_source", sa.String(length=32), nullable=True),
    )
    op.create_check_constraint(
        "ck_trades_accounting_status",
        "trades",
        "accounting_status IN ('pending', 'reconciled', 'estimated')",
    )

    # Mark existing closed trades missing exit_price or pnl (e.g. reconciled_closed_during_downtime)
    # as 'pending' so the accounting backfiller fills them from Binance Demo history (never fake $0.00).
    op.execute(
        """
        UPDATE trades
        SET accounting_status = 'pending'
        WHERE status = 'closed'
          AND (exit_price IS NULL OR pnl IS NULL OR reason = 'reconciled_closed_during_downtime')
        """
    )


def downgrade() -> None:
    op.drop_constraint("ck_trades_accounting_status", "trades", type_="check")
    op.drop_column("trades", "realized_pnl_source")
    op.drop_column("trades", "accounting_status")
    op.drop_column("trades", "tp_order_id")
