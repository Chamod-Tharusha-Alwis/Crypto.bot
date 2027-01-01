"""Master Prompt v3: Harden bot safety defaults & backfill legacy trade strategy attribution.

1. Defaults all bots currently in `experimental_demo_auto` back to `signal_only` (explicit per-bot confirm required).
2. Enforces DB CHECK constraint: a Kill-Switched bot MUST ALWAYS have running = false.
3. Stops any bot with 0 candles (e.g. XAUUSD with no MT5 data).
4. Marks existing pre-v3 trades with NULL/empty strategy_name as 'legacy'.

Revision ID: 0015_v3_hardening
Revises: 0014_aggressive_demo_profile
"""

from __future__ import annotations

from alembic import op


revision = "0015_v3_hardening"
down_revision = "0014_aggressive_demo_profile"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 1. Default every bot back to signal_only (explicit per-bot confirmation required for experimental_demo_auto)
    op.execute(
        "UPDATE bot_state SET execution_mode = 'signal_only' WHERE execution_mode = 'experimental_demo_auto'"
    )
    # 2. Ensure any kill-switched bot is stopped, then enforce at DB constraint level
    op.execute("UPDATE bot_state SET running = false WHERE kill_switch_triggered = true")
    op.create_check_constraint(
        "ck_bot_state_kill_switch_stopped",
        "bot_state",
        "(kill_switch_triggered = false) OR (running = false)",
    )
    # 3. Stop any single-symbol bot with 0 candles (e.g. XAUUSD without MT5 data)
    op.execute(
        """
        UPDATE bot_state b
        SET running = false
        WHERE b.running = true
          AND b.symbol NOT IN ('ALL_MARKET_AI', 'SCANNER_TOP30')
          AND NOT EXISTS (
              SELECT 1 FROM candles c
              WHERE c.symbol = b.symbol AND c.market_type = b.market_type
          )
        """
    )
    # 4. Backfill old trades with missing strategy metadata as 'legacy'
    op.execute(
        """
        UPDATE trades
        SET strategy_name = 'legacy',
            strategy_version = COALESCE(NULLIF(strategy_version, ''), 'legacy'),
            timeframe = COALESCE(NULLIF(timeframe, ''), '1h'),
            entry_reason = COALESCE(NULLIF(entry_reason, ''), COALESCE(reason, 'legacy_trade'))
        WHERE strategy_name IS NULL OR TRIM(strategy_name) = '' OR LOWER(strategy_name) = 'unassigned'
        """
    )


def downgrade() -> None:
    op.drop_constraint("ck_bot_state_kill_switch_stopped", "bot_state", type_="check")
