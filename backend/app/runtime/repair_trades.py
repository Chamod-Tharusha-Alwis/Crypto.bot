"""CLI to audit and repair ALL closed Demo Futures trades against actual Binance Demo fills.

Usage (inside backend container):
  # 1. Read-only audit across EVERY closed demo trade (shows FXSUSDT + any other mark-price errors):
  python -m app.runtime.repair_trades --check

  # 2. Repair all mismatched closed demo trades from actual Binance fills & funding history:
  python -m app.runtime.repair_trades --apply
"""

from __future__ import annotations

import argparse
import json

from app.db.session import get_session_factory
from app.runtime.accounting import (
    audit_and_repair_closed_trades_from_binance,
    reconcile_db_vs_binance_income,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Audit/repair closed Demo trades against actual Binance fills.")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--check", action="store_true", help="Read-only audit of all closed demo trades.")
    group.add_argument("--apply", action="store_true", help="Repair mismatched trades from Binance fill history.")
    parser.add_argument("--symbol", default=None, help="Optional symbol filter (e.g. FXSUSDT).")
    args = parser.parse_args(argv)

    with get_session_factory()() as session:
        res = audit_and_repair_closed_trades_from_binance(
            session, apply_repairs=bool(args.apply), symbol_filter=args.symbol
        )
        recon = reconcile_db_vs_binance_income(session, alert_on_mismatch=False)
        out = {
            "audit_and_repair": res,
            "post_check_reconciliation": {
                "reconciled": recon["reconciled"],
                "tolerance_usdt": recon["tolerance_usdt"],
                "db_net_pnl_usdt": recon["db_net_pnl_usdt"],
                "db_open_costs_usdt": recon.get("db_open_costs_usdt", 0.0),
                "db_total_cashflow_usdt": recon.get("db_total_cashflow_usdt", recon["db_net_pnl_usdt"]),
                "exchange_net_pnl_usdt": recon["exchange_net_pnl_usdt"],
                "net_pnl_diff_usdt": recon["net_pnl_diff_usdt"],
                "db_pending_count": recon["db_pending_count"],
                "mismatched_symbols": recon["discrepancy_breakdown"]["mismatched_symbols"],
            },
        }
        print(json.dumps(out, indent=2))
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
