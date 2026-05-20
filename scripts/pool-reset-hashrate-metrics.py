#!/usr/bin/env python3
"""
Reset pool hashrate display epoch and purge legacy hashrate_buckets.

Does not delete shares (PROP accounting unchanged). After reset, 1h/24h windows
grow from zero and converge toward live miner H/s under the calibrated model.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "stratum-adapter"))

from pool_db import PoolDatabase  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description="Reset pool hashrate metrics epoch")
    ap.add_argument("--db", default=os.environ.get("POOL_SQLITE_PATH", ""))
    ap.add_argument("--epoch", type=int, default=0, help="unix epoch (default: now)")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    if not args.db:
        print("Set --db or POOL_SQLITE_PATH", file=sys.stderr)
        return 2

    db = PoolDatabase(args.db)
    try:
        buckets = db.hashrate_buckets_summary()
        before = {
            "stats_since": db.hashrate_stats_since(),
            "buckets": buckets,
            "1m": db.pool_hashrate_window_detail(60),
            "1h": db.pool_hashrate_window_detail(3600),
            "24h": db.pool_hashrate_window_detail(86400),
        }
        print("Before:", json.dumps(before, indent=2))

        if args.dry_run:
            print("Dry-run: would set stats_since=now and DELETE FROM hashrate_buckets")
            return 0

        epoch = args.epoch or int(time.time())
        result = db.reset_hashrate_metrics(epoch_ts=epoch)
        after = {
            "stats_since": db.hashrate_stats_since(),
            "buckets": db.hashrate_buckets_summary(),
            "1m": db.pool_hashrate_window_detail(60),
            "1h": db.pool_hashrate_window_detail(3600),
            "24h": db.pool_hashrate_window_detail(86400),
        }
        print("Reset:", json.dumps(result, indent=2))
        print("After:", json.dumps(after, indent=2))
        print("Restart not required; API reads epoch from meta immediately.")
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
