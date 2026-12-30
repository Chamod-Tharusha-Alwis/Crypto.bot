"""AegisQuant v1.0: account_env separation, experimental_demo_auto, $100 simulated capital,
and strictly gated real_account_state table (OFF by default).

Revision ID: 0009_v1_auto_run_real_account
Revises: 0008_trading_settings_and_20x
Create Date: 2026-12-30
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0009_v1_auto_run_real_account"
down_revision = "0008_trading_settings_and_20x"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 1. Separate demo vs real records across trades, equity_snapshots, bot_state, scanner_signals.
    for tbl, ck_name in (
        ("trades", "ck_trades_account_env"),
        ("equity_snapshots", "ck_equity_account_env"),
        ("bot_state", "ck_bot_state_account_env"),
        ("scanner_signals", "ck_scanner_signals_account_env"),
    ):
        with op.batch_alter_table(tbl) as batch_op:
            batch_op.add_column(
                sa.Column("account_env", sa.String(16), nullable=False, server_default="demo")
            )
        op.create_check_constraint(ck_name, tbl, "account_env IN ('demo', 'real')")

    # 2. Add experimental_demo_auto mode to bot_state (strictly forbidden on real accounts)
    #    and widen execution_mode / action_taken columns for v1.0 labels.
    with op.batch_alter_table("bot_state") as batch_op:
        batch_op.alter_column(
            "execution_mode",
            type_=sa.String(32),
            existing_type=sa.String(16),
            existing_nullable=False,
        )
    with op.batch_alter_table("scanner_signals") as batch_op:
        batch_op.alter_column(
            "action_taken",
            type_=sa.String(64),
            existing_type=sa.String(32),
            existing_nullable=False,
        )
    op.drop_constraint("ck_bot_state_execution_mode", "bot_state", type_="check")
    op.create_check_constraint(
        "ck_bot_state_execution_mode",
        "bot_state",
        "execution_mode IN ('signal_only', 'experimental_demo_auto', 'auto_demo')",
    )
    op.create_check_constraint(
        "ck_bot_state_real_no_experimental",
        "bot_state",
        "account_env != 'real' OR execution_mode != 'experimental_demo_auto'",
    )

    # 3. Add simulated_capital_usdt (default $100) to trading_settings.
    with op.batch_alter_table("trading_settings") as batch_op:
        batch_op.add_column(
            sa.Column("simulated_capital_usdt", sa.Float(), nullable=False, server_default="100.0")
        )
    op.create_check_constraint(
        "ck_trading_settings_sim_capital",
        "trading_settings",
        "simulated_capital_usdt >= 10.0 AND simulated_capital_usdt <= 1000000.0",
    )

    # 4. Create singleton real_account_state table (OFF by default, strict DB ceilings).
    op.create_table(
        "real_account_state",
        sa.Column("id", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("operator_confirmed", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("confirmed_by", sa.String(64), nullable=True),
        sa.Column("confirmed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("confirmed_model_id", sa.Integer(), sa.ForeignKey("model_versions.id"), nullable=True),
        sa.Column("capital_cap_usdt", sa.Float(), nullable=False, server_default="100.0"),
        sa.Column("max_leverage", sa.Integer(), nullable=False, server_default="20"),
        sa.Column("max_risk_per_trade_pct", sa.Float(), nullable=False, server_default="0.01"),
        sa.Column("max_daily_loss_pct", sa.Float(), nullable=False, server_default="0.03"),
        sa.Column("max_open_trades", sa.Integer(), nullable=False, server_default="2"),
        sa.Column("kill_switch_triggered", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("kill_switch_reason", sa.Text(), nullable=True),
        sa.Column("last_eligibility_check_json", sa.JSON(), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.CheckConstraint("id = 1", name="ck_real_account_singleton"),
        sa.CheckConstraint(
            "capital_cap_usdt > 0 AND capital_cap_usdt <= 100.0",
            name="ck_real_account_capital_cap",
        ),
        sa.CheckConstraint(
            "max_leverage >= 1 AND max_leverage <= 20",
            name="ck_real_account_max_leverage",
        ),
        sa.CheckConstraint(
            "max_risk_per_trade_pct > 0 AND max_risk_per_trade_pct <= 0.01",
            name="ck_real_account_risk_cap",
        ),
        sa.CheckConstraint(
            "max_daily_loss_pct > 0 AND max_daily_loss_pct <= 0.03",
            name="ck_real_account_daily_loss",
        ),
        sa.CheckConstraint(
            "max_open_trades >= 1 AND max_open_trades <= 2",
            name="ck_real_account_max_open_trades",
        ),
    )


def downgrade() -> None:
    op.drop_table("real_account_state")

    op.drop_constraint("ck_trading_settings_sim_capital", "trading_settings", type_="check")
    with op.batch_alter_table("trading_settings") as batch_op:
        batch_op.drop_column("simulated_capital_usdt")

    op.execute(
        "UPDATE bot_state SET execution_mode = 'signal_only' "
        "WHERE execution_mode = 'experimental_demo_auto'"
    )
    op.execute("UPDATE scanner_signals SET action_taken = LEFT(action_taken, 32)")
    op.drop_constraint("ck_bot_state_real_no_experimental", "bot_state", type_="check")
    op.drop_constraint("ck_bot_state_execution_mode", "bot_state", type_="check")
    op.create_check_constraint(
        "ck_bot_state_execution_mode",
        "bot_state",
        "execution_mode IN ('signal_only', 'auto_demo')",
    )
    with op.batch_alter_table("scanner_signals") as batch_op:
        batch_op.alter_column(
            "action_taken",
            type_=sa.String(32),
            existing_type=sa.String(64),
            existing_nullable=False,
        )
    with op.batch_alter_table("bot_state") as batch_op:
        batch_op.alter_column(
            "execution_mode",
            type_=sa.String(16),
            existing_type=sa.String(32),
            existing_nullable=False,
        )

    for tbl, ck_name in (
        ("scanner_signals", "ck_scanner_signals_account_env"),
        ("bot_state", "ck_bot_state_account_env"),
        ("equity_snapshots", "ck_equity_account_env"),
        ("trades", "ck_trades_account_env"),
    ):
        op.drop_constraint(ck_name, tbl, type_="check")
        with op.batch_alter_table(tbl) as batch_op:
            batch_op.drop_column("account_env")
