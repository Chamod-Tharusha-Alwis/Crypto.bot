"""Phase 9: Multi-user accounts (demo only), encrypted user demo keys, 2FA, audit logs, and per-user scoping.

Revision ID: 0013_multiuser_audit
Revises: 0012_external_signals
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "0013_multiuser_audit"
down_revision = "0012_external_signals"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 1. Extend users table for registration, admin approval, email verification, password reset, 2FA, and per-user kill switch.
    op.add_column("users", sa.Column("email", sa.String(length=255), nullable=True))
    op.add_column(
        "users",
        sa.Column("email_verified", sa.Boolean(), nullable=False, server_default=sa.text("true")),
    )
    op.add_column(
        "users",
        sa.Column("is_approved", sa.Boolean(), nullable=False, server_default=sa.text("true")),
    )
    op.add_column(
        "users",
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
    )
    op.add_column("users", sa.Column("totp_secret_encrypted", sa.Text(), nullable=True))
    op.add_column(
        "users",
        sa.Column("totp_enabled", sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )
    op.add_column("users", sa.Column("verification_token_hash", sa.String(length=128), nullable=True))
    op.add_column("users", sa.Column("reset_token_hash", sa.String(length=128), nullable=True))
    op.add_column("users", sa.Column("reset_token_expires_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("users", sa.Column("terms_accepted_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("users", sa.Column("token_version", sa.Integer(), nullable=False, server_default="1"))
    op.add_column(
        "users",
        sa.Column("kill_switch_triggered", sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )
    op.add_column("users", sa.Column("kill_switch_reason", sa.Text(), nullable=True))
    op.create_index("ix_users_email", "users", ["email"], unique=True)

    # 2. Per-user encrypted DEMO exchange keys (demo-only CHECK constraint!).
    op.create_table(
        "user_exchange_keys",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("exchange_name", sa.String(length=32), nullable=False, server_default="binance_demo"),
        sa.Column("api_key_encrypted", sa.Text(), nullable=False),
        sa.Column("api_secret_encrypted", sa.Text(), nullable=False),
        sa.Column("key_last4", sa.String(length=8), nullable=False),
        sa.Column(
            "verified_no_withdrawals",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("exchange_name IN ('binance_demo')", name="ck_user_keys_demo_only"),
        sa.UniqueConstraint("user_id", "exchange_name", name="uq_user_exchange_key"),
    )

    # 3. Audit log table for all security & account actions.
    op.create_table(
        "audit_logs",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("username", sa.String(length=64), nullable=True),
        sa.Column("action", sa.String(length=64), nullable=False),
        sa.Column("resource", sa.String(length=128), nullable=False),
        sa.Column("detail", sa.Text(), nullable=True),
        sa.Column("ip_address", sa.String(length=64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_audit_logs_user_created", "audit_logs", ["user_id", "created_at"])

    # 4. Per-user owner scoping on trades and external_signals (nullable so existing rows are preserved).
    op.add_column("trades", sa.Column("owner_user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True))
    op.create_index("ix_trades_owner_user_id", "trades", ["owner_user_id"])

    op.add_column(
        "external_signals",
        sa.Column("owner_user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
    )
    op.create_index("ix_external_signals_owner_user_id", "external_signals", ["owner_user_id"])


def downgrade() -> None:
    op.drop_index("ix_external_signals_owner_user_id", table_name="external_signals")
    op.drop_column("external_signals", "owner_user_id")
    op.drop_index("ix_trades_owner_user_id", table_name="trades")
    op.drop_column("trades", "owner_user_id")
    op.drop_index("ix_audit_logs_user_created", table_name="audit_logs")
    op.drop_table("audit_logs")
    op.drop_table("user_exchange_keys")
    op.drop_index("ix_users_email", table_name="users")
    for col in (
        "kill_switch_reason",
        "kill_switch_triggered",
        "token_version",
        "terms_accepted_at",
        "reset_token_expires_at",
        "reset_token_hash",
        "verification_token_hash",
        "totp_enabled",
        "totp_secret_encrypted",
        "is_active",
        "is_approved",
        "email_verified",
        "email",
    ):
        op.drop_column("users", col)
