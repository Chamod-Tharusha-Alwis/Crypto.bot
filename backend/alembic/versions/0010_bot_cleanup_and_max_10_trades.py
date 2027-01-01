"""Phase 4: Clean stale per-coin bot_state rows, raise max_open_trades cap to 10 (same 3% risk cap),
and add composite performance indexes on trades & scanner_signals.

Revision ID: 0010_bot_cleanup_and_max_10_trades
Revises: 0009_v1_auto_run_real_account
Create Date: 2027-01-01
"""

from __future__ import annotations

from alembic import op

revision = "0010_bot_cleanup_max_10"
down_revision = "0009_v1_auto_run_real_account"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 1. Safely remove stale transient per-coin bot_state rows created by earlier RiskEngine scans.
    #    Preserves ALL 5 core bots AND any row that is running, kill-switched, or has an active model.
    op.execute(
        """
        DELETE FROM bot_state
        WHERE NOT (
            (symbol = 'ALL_MARKET_AI' AND market_type = 'usdtm_futures')
            OR (symbol = 'BTCUSDT' AND market_type = 'usdtm_futures')
            OR (symbol = 'BTCUSDT' AND market_type = 'spot')
            OR (symbol = 'XAUUSD' AND market_type = 'mt5_demo')
            OR (symbol = 'SCANNER_TOP30' AND market_type = 'usdtm_futures')
        )
        AND running = FALSE
        AND kill_switch_triggered = FALSE
        AND active_model_id IS NULL
        """
    )

    # 2. Raise trading_settings.max_open_trades hard CHECK ceiling from 5 to 10 (default 10).
    #    Total open risk (<=3%) and daily loss (<=3%) constraints remain strictly UNCHANGED.
    op.drop_constraint("ck_trading_settings_max_open_trades", "trading_settings", type_="check")
    op.create_check_constraint(
        "ck_trading_settings_max_open_trades",
        "trading_settings",
        "max_open_trades >= 1 AND max_open_trades <= 10",
    )

    # 3. Performance composite indexes identified in AUDIT.md.
    op.create_index(
        "ix_trades_env_status_opened",
        "trades",
        ["account_env", "status", "opened_at"],
        unique=False,
    )
    op.create_index(
        "ix_scanner_batch_created",
        "scanner_signals",
        ["scan_batch_id", "created_at"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_scanner_batch_created", table_name="scanner_signals")
    op.drop_index("ix_trades_env_status_opened", table_name="trades")
    op.execute("UPDATE trading_settings SET max_open_trades = 5 WHERE max_open_trades > 5")
    op.drop_constraint("ck_trading_settings_max_open_trades", "trading_settings", type_="check")
    op.create_check_constraint(
        "ck_trading_settings_max_open_trades",
        "trading_settings",
        "max_open_trades >= 1 AND max_open_trades <= 5",
    )
