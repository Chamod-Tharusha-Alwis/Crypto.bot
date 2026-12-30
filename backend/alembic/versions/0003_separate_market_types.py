"""Separate spot, futures, and mt5_demo across candles, models, equity, quality logs, and bot_state.

Revision ID: 0003_separate_market_types
Revises: 0002_futures_funding_constraints
Create Date: 2026-12-30
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0003_separate_market_types"
down_revision = "0002_futures_funding_constraints"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 1. candles: add market_type and widen PK to (symbol, market_type, timeframe, open_time)
    with op.batch_alter_table("candles") as batch_op:
        batch_op.add_column(
            sa.Column("market_type", sa.String(20), nullable=False, server_default="usdtm_futures")
        )
        batch_op.drop_constraint("candles_pkey", type_="primary")
        batch_op.create_primary_key(
            "candles_pkey", ["symbol", "market_type", "timeframe", "open_time"]
        )
        batch_op.create_check_constraint(
            "ck_candles_market_type", "market_type IN ('usdtm_futures', 'spot', 'mt5_demo')"
        )

    # 2. data_quality_logs: add market_type
    op.drop_index("ix_dq_symbol_checked_at", table_name="data_quality_logs")
    with op.batch_alter_table("data_quality_logs") as batch_op:
        batch_op.add_column(
            sa.Column("market_type", sa.String(20), nullable=False, server_default="usdtm_futures")
        )
    op.create_index(
        "ix_dq_symbol_market_checked",
        "data_quality_logs",
        ["symbol", "market_type", "checked_at"],
    )

    # 3. model_versions: add market_type + constraint
    op.drop_index("ix_model_symbol_status", table_name="model_versions")
    with op.batch_alter_table("model_versions") as batch_op:
        batch_op.add_column(
            sa.Column("market_type", sa.String(20), nullable=False, server_default="usdtm_futures")
        )
        batch_op.create_check_constraint(
            "ck_model_versions_market_type",
            "market_type IN ('usdtm_futures', 'spot', 'mt5_demo')",
        )
    op.create_index(
        "ix_model_symbol_market_status",
        "model_versions",
        ["symbol", "market_type", "status"],
    )

    # 4. equity_snapshots: add market_type
    op.drop_index("ix_equity_symbol_ts", table_name="equity_snapshots")
    with op.batch_alter_table("equity_snapshots") as batch_op:
        batch_op.add_column(
            sa.Column("market_type", sa.String(20), nullable=False, server_default="usdtm_futures")
        )
    op.create_index(
        "ix_equity_symbol_market_ts",
        "equity_snapshots",
        ["symbol", "market_type", "timestamp"],
    )

    # 5. bot_state: PK (symbol, market_type) + allow mt5_demo with strict isolated 1..3x rules
    with op.batch_alter_table("bot_state") as batch_op:
        batch_op.drop_constraint("ck_bot_state_market_rules", type_="check")
        batch_op.drop_constraint("ck_bot_state_market_type", type_="check")
        batch_op.drop_constraint("bot_state_pkey", type_="primary")
        batch_op.create_primary_key("bot_state_pkey", ["symbol", "market_type"])
        batch_op.create_check_constraint(
            "ck_bot_state_market_type",
            "market_type IN ('usdtm_futures', 'spot', 'mt5_demo')",
        )
        batch_op.create_check_constraint(
            "ck_bot_state_market_rules",
            "(market_type IN ('usdtm_futures', 'mt5_demo') AND margin_mode = 'isolated' AND leverage BETWEEN 1 AND 3) "
            "OR (market_type = 'spot' AND margin_mode = 'cash' AND leverage = 1)",
        )

    # 6. trades: index with market_type + allow mt5_demo with strict isolated 1..3x rules
    op.drop_index("ix_trades_symbol_opened_at", table_name="trades")
    with op.batch_alter_table("trades") as batch_op:
        batch_op.drop_constraint("ck_trades_futures_rules", type_="check")
        batch_op.drop_constraint("ck_trades_market_type", type_="check")
        batch_op.create_check_constraint(
            "ck_trades_market_type",
            "market_type IN ('usdtm_futures', 'spot', 'mt5_demo')",
        )
        batch_op.create_check_constraint(
            "ck_trades_futures_rules",
            "market_type NOT IN ('usdtm_futures', 'mt5_demo') OR "
            "(side IN ('long', 'short') AND margin_mode = 'isolated' AND leverage BETWEEN 1 AND 3)",
        )
    op.create_index(
        "ix_trades_symbol_market_opened",
        "trades",
        ["symbol", "market_type", "opened_at"],
    )


def downgrade() -> None:
    # Remove rows incompatible with the narrower 0002 schema before tightening constraints/PKs.
    op.execute("DELETE FROM trades WHERE market_type = 'mt5_demo'")
    op.execute("DELETE FROM bot_state WHERE market_type != 'usdtm_futures'")
    op.execute("DELETE FROM candles WHERE market_type != 'usdtm_futures'")

    op.drop_index("ix_trades_symbol_market_opened", table_name="trades")
    with op.batch_alter_table("trades") as batch_op:
        batch_op.drop_constraint("ck_trades_futures_rules", type_="check")
        batch_op.drop_constraint("ck_trades_market_type", type_="check")
        batch_op.create_check_constraint(
            "ck_trades_market_type", "market_type IN ('usdtm_futures', 'spot')"
        )
        batch_op.create_check_constraint(
            "ck_trades_futures_rules",
            "market_type != 'usdtm_futures' OR "
            "(side IN ('long', 'short') AND margin_mode = 'isolated' AND leverage BETWEEN 1 AND 3)",
        )
    op.create_index("ix_trades_symbol_opened_at", "trades", ["symbol", "opened_at"])

    with op.batch_alter_table("bot_state") as batch_op:
        batch_op.drop_constraint("ck_bot_state_market_rules", type_="check")
        batch_op.drop_constraint("ck_bot_state_market_type", type_="check")
        batch_op.drop_constraint("bot_state_pkey", type_="primary")
        batch_op.create_primary_key("bot_state_pkey", ["symbol"])
        batch_op.create_check_constraint(
            "ck_bot_state_market_type", "market_type IN ('usdtm_futures', 'spot')"
        )
        batch_op.create_check_constraint(
            "ck_bot_state_market_rules",
            "(market_type = 'usdtm_futures' AND margin_mode = 'isolated' AND leverage BETWEEN 1 AND 3) "
            "OR (market_type = 'spot' AND margin_mode = 'cash' AND leverage = 1)",
        )

    op.drop_index("ix_equity_symbol_market_ts", table_name="equity_snapshots")
    with op.batch_alter_table("equity_snapshots") as batch_op:
        batch_op.drop_column("market_type")
    op.create_index("ix_equity_symbol_ts", "equity_snapshots", ["symbol", "timestamp"])

    op.drop_index("ix_model_symbol_market_status", table_name="model_versions")
    with op.batch_alter_table("model_versions") as batch_op:
        batch_op.drop_constraint("ck_model_versions_market_type", type_="check")
        batch_op.drop_column("market_type")
    op.create_index("ix_model_symbol_status", "model_versions", ["symbol", "status"])

    op.drop_index("ix_dq_symbol_market_checked", table_name="data_quality_logs")
    with op.batch_alter_table("data_quality_logs") as batch_op:
        batch_op.drop_column("market_type")
    op.create_index("ix_dq_symbol_checked_at", "data_quality_logs", ["symbol", "checked_at"])

    with op.batch_alter_table("candles") as batch_op:
        batch_op.drop_constraint("ck_candles_market_type", type_="check")
        batch_op.drop_constraint("candles_pkey", type_="primary")
        batch_op.create_primary_key("candles_pkey", ["symbol", "timeframe", "open_time"])
        batch_op.drop_column("market_type")
