#!/usr/bin/env python3
"""Verify pool SQLite accounting invariants (immature credits vs balances, fees)."""

from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "stratum-adapter"))

from pool_db import PoolDatabase  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description="Byze pool accounting reconcile")
    ap.add_argument("--db", default=os.environ.get("POOL_SQLITE_PATH", ""))
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    if not args.db:
        print("Set --db or POOL_SQLITE_PATH", file=sys.stderr)
        return 2
    fee_wallet = os.environ.get("POOL_FEE_WALLET", "").strip()
    fee_pct = float(os.environ.get("POOL_FEE_PERCENT", "0"))
    db = PoolDatabase(args.db, pool_fee_percent=fee_pct, pool_fee_wallet=fee_wallet)
    try:
        report = db.reconcile()
        report["admin"] = db.admin_summary()
        if args.json:
            print(json.dumps(report, indent=2))
        else:
            print("OK" if report["ok"] else "ISSUES")
            for issue in report.get("issues", []):
                print(f"  - {issue}")
            print(json.dumps(report["admin"], indent=2))
        return 0 if report["ok"] else 1
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
