#!/usr/bin/env python3
"""
Summarize confirmed miner balances from pool SQLite and print example payout commands.

Does not move funds; operators run byze-cli (or wallet) after review.
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
import time
from typing import List, Tuple


def load_balances(db_path: str, min_sats: int) -> List[Tuple[str, int]]:
    con = sqlite3.connect(db_path)
    try:
        cur = con.execute(
            "SELECT wallet, confirmed_satoshi FROM miner_rewards WHERE confirmed_satoshi >= ? ORDER BY confirmed_satoshi DESC",
            (min_sats,),
        )
        return [(str(r[0]), int(r[1])) for r in cur.fetchall()]
    finally:
        con.close()


def main() -> int:
    ap = argparse.ArgumentParser(description="Byze pool payout helper (dry-run)")
    ap.add_argument("--db", default=os.environ.get("POOL_SQLITE_PATH", ""), help="pool SQLite path")
    ap.add_argument("--min-sats", type=int, default=1, help="minimum confirmed balance to include")
    ap.add_argument(
        "--byze-cli",
        default=os.environ.get("BYZE_CLI", "byze-cli"),
        help="byze-cli executable for example commands",
    )
    args = ap.parse_args()
    if not args.db:
        print("Set --db or POOL_SQLITE_PATH", file=sys.stderr)
        return 2
    rows = load_balances(args.db, args.min_sats)
    if not rows:
        print("No balances over threshold.")
        return 0
    ts = int(time.time())
    print(f"# pool payout preview generated_at={ts} db={args.db}")
    total = 0
    for w, amt in rows:
        total += amt
        print(f"# {w}  {amt} sats")
    print(f"# total_sats={total}")
    print("# Example (adjust -datadir/-conf and run from a funded pool wallet):")
    parts = [f'"{w}":{amt / 1e8:.8f}' for w, amt in rows]
    dest = "{" + ",".join(parts) + "}"
    print(f'{args.byze-cli} sendmany "" \'{dest}\'')
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
