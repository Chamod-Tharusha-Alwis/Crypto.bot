"""Safe CLI to inspect encrypted DB secrets and atomically rotate CREDENTIALS_MASTER_KEY.

Usage (inside backend container, NEVER passing keys on CLI args):
  # 1. Inspect what key currently decrypts stored rows (read-only):
  python -m app.security.rotate_master_key --check

  # 2. Re-encrypt all stored API keys & 2FA secrets atomically before updating .env:
  NEW_CREDENTIALS_MASTER_KEY="<fernet-key>" python -m app.security.rotate_master_key --apply
"""

from __future__ import annotations

import argparse
import json
import os
import sys

from app.db.session import get_session_factory
from app.security.crypto import inspect_encryption_state, rotate_credentials_master_key


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Inspect or safely rotate CREDENTIALS_MASTER_KEY.")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--check", action="store_true", help="Inspect current encryption state (read-only).")
    group.add_argument("--apply", action="store_true", help="Re-encrypt rows to NEW_CREDENTIALS_MASTER_KEY env var.")
    args = parser.parse_args(argv)

    with get_session_factory()() as session:
        if args.check:
            report = inspect_encryption_state(session)
            print(json.dumps(report, indent=2))
            return 0 if report["unreadable_ciphertexts"] == 0 else 2

        new_key = (os.environ.get("NEW_CREDENTIALS_MASTER_KEY") or "").strip()
        old_key = (os.environ.get("OLD_CREDENTIALS_MASTER_KEY") or "").strip() or None
        if not new_key:
            print("ERROR: Set NEW_CREDENTIALS_MASTER_KEY in environment (never pass key as CLI argument).", file=sys.stderr)
            return 1
        res = rotate_credentials_master_key(session, new_master_key=new_key, old_master_key=old_key)
        print(json.dumps(res, indent=2))
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
