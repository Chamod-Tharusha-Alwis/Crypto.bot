"""Cap settings & bot_state leverage at 5x (never altering historical trades or open positions)
and add composite PostgreSQL performance indexes.

Revision ID: 0017_cap_5x_and_perf_indexes
Revises: 0016_accounting_and_tp_id
Create Date: 2027-01-02 09:20:00+00:00
"""

from __future__ import annotations

from alembic import op

revision = "0017_cap_5x_and_perf_indexes"
down_revision = "0016_accounting_and_tp_id"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # IMPORTANT (Condition #2):
    # NEVER rewrite leverage/selected_leverage on `trades` (historical OR open positions).
    # Only clamp `trading_settings` and `bot_state` so all NEW orders respect the 5x hard cap.
    op.execute(
        """
        UPDATE trading_settings
        SET max_leverage = LEAST(max_leverage, 5),
            min_leverage = LEAST(min_leverage, LEAST(max_leverage, 5))
        WHERE max_leverage > 5 OR min_leverage > 5
        """
    )
    op.execute(
        """
        UPDATE bot_state
        SET leverage = LEAST(leverage, 5)
        WHERE leverage > 5
        """
    )

    op.drop_constraint("ck_trading_settings_leverage_range", "trading_settings", type_="check")
    op.create_check_constraint(
        "ck_trading_settings_leverage_range",
        "trading_settings",
        "min_leverage >= 1 AND min_leverage <= 5 AND max_leverage >= 1 AND max_leverage <= 5 "
        "AND min_leverage <= max_leverage",
    )

    op.drop_constraint("ck_bot_state_leverage_bounds", "bot_state", type_="check")
    op.create_check_constraint(
        "ck_bot_state_leverage_bounds",
        "bot_state",
        "leverage >= 1 AND leverage <= 5",
    )

    op.drop_constraint("ck_bot_state_market_rules", "bot_state", type_="check")
    op.create_check_constraint(
        "ck_bot_state_market_rules",
        "bot_state",
        "(market_type IN ('usdtm_futures', 'mt5_demo') AND margin_mode = 'isolated' AND leverage BETWEEN 1 AND 5) "
        "OR (market_type = 'spot' AND margin_mode = 'cash' AND leverage = 1)",
    )

    # New composite performance indexes (never duplicating 0010/0013 indexes!)
    op.create_index(
        "ix_trades_env_status_closed",
        "trades",
        ["account_env", "status", "closed_at"],
        if_not_exists=True,
    )
    op.create_index(
        "ix_alerts_category_created",
        "alerts",
        ["category", "created_at"],
        if_not_exists=True,
    )
    op.create_index(
        "ix_scanner_signals_symbol_created",
        "scanner_signals",
        ["symbol", "created_at"],
        if_not_exists=True,
    )
    op.create_index(
        "ix_candles_sym_mkt_tf_close",
        "candles",
        ["symbol", "market_type", "timeframe", "close_time"],
        if_not_exists=True,
    )


def downgrade() -> None:
    op.drop_index("ix_candles_sym_mkt_tf_close", table_name="candles", if_exists=True)
    op.drop_index("ix_scanner_signals_symbol_created", table_name="scanner_signals", if_exists=True)
    op.drop_index("ix_alerts_category_created", table_name="alerts", if_exists=True)
    op.drop_index("ix_trades_env_status_closed", table_name="trades", if_exists=True)

    op.drop_constraint("ck_bot_state_market_rules", "bot_state", type_="check")
    op.create_check_constraint(
        "ck_bot_state_market_rules",
        "bot_state",
        "(market_type IN ('usdtm_futures', 'mt5_demo') AND margin_mode = 'isolated' AND leverage BETWEEN 1 AND 20) "
        "OR (market_type = 'spot' AND margin_mode = 'cash' AND leverage = 1)",
    )

    op.drop_constraint("ck_bot_state_leverage_bounds", "bot_state", type_="check")
    op.create_check_constraint(
        "ck_bot_state_leverage_bounds",
        "bot_state",
        "leverage >= 1 AND leverage <= 20",
    )

    op.drop_constraint("ck_trading_settings_leverage_range", "trading_settings", type_="check")
    op.create_check_constraint(
        "ck_trading_settings_leverage_range",
        "trading_settings",
        "min_leverage >= 1 AND min_leverage <= 20 AND max_leverage >= 1 AND max_leverage <= 20 "
        "AND min_leverage <= max_leverage",
    )
