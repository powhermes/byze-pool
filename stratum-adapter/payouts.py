"""
Payout engine (dry-run + sendmany) for Byze pool.

This is intentionally an operator tool (not a public endpoint).
"""

from __future__ import annotations

import argparse
import json
import os
import time
from decimal import Decimal
from typing import Any, Dict, List, Tuple

import httpx

from pool_db import PoolDatabase


def env_str(name: str, default: str) -> str:
    return os.environ.get(name, default)


def env_float(name: str, default: float) -> float:
    v = os.environ.get(name)
    return default if v is None else float(v)


def env_int(name: str, default: int) -> int:
    v = os.environ.get(name)
    return default if v is None else int(v)


class ByzeRpc:
    def __init__(self) -> None:
        self.url = env_str("BYZE_RPC_URL", "http://127.0.0.1:8332")
        self.user = env_str("BYZE_RPC_USER", "")
        self.password = env_str("BYZE_RPC_PASSWORD", "")
        self.timeout = env_float("BYZE_RPC_TIMEOUT_SECONDS", 10.0)

    async def call(self, method: str, params: List[Any]) -> Dict[str, Any]:
        payload = {"jsonrpc": "1.0", "id": "byze-pool-payouts", "method": method, "params": params}
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            resp = await client.post(self.url, auth=(self.user, self.password), json=payload)
        resp.raise_for_status()
        return resp.json()


def sat_to_byz(sat: int) -> str:
    # 1e8 sat per coin (bitcoin-like)
    return format(Decimal(sat) / Decimal(100_000_000), "f")


def plan_payouts(
    db: PoolDatabase,
    min_confirmed_satoshi: int,
    max_payouts: int,
) -> List[Tuple[str, int]]:
    cur = db._conn.cursor()  # read-only usage; sqlite conn is thread-safe with lock for writes
    cur.execute(
        """
        SELECT wallet, confirmed_satoshi
        FROM miner_rewards
        WHERE confirmed_satoshi >= ?
        ORDER BY confirmed_satoshi DESC
        LIMIT ?
        """,
        (min_confirmed_satoshi, max_payouts),
    )
    rows = cur.fetchall()
    return [(str(r[0]), int(r[1])) for r in rows]


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=env_str("POOL_SQLITE_PATH", "./data/pool.db"))
    ap.add_argument("--min", type=int, default=env_int("POOL_PAYOUT_THRESHOLD_SATOSHI", 100_000))
    ap.add_argument("--max", type=int, default=env_int("POOL_PAYOUT_MAX_BATCH", 200))
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--notes", default="")
    ap.add_argument("--sendmany", action="store_true", help="Use sendmany \"\" {addr:amount,...} (recommended)")
    args = ap.parse_args()

    db = PoolDatabase(
        args.db,
        pool_fee_percent=env_float("POOL_FEE_PERCENT", 0.0),
        pool_fee_wallet=env_str("POOL_FEE_WALLET", ""),
    )
    rpc = ByzeRpc()

    plan = plan_payouts(db, min_confirmed_satoshi=args.min, max_payouts=args.max)
    if not plan:
        print("No eligible payouts.")
        return

    # Build sendmany amounts map as decimal coins.
    amounts: Dict[str, str] = {w: sat_to_byz(amt) for (w, amt) in plan}
    total_sat = sum(amt for _, amt in plan)
    print(f"Planned payouts: n={len(plan)} total_sat={total_sat} total_byz={sat_to_byz(total_sat)} min_sat={args.min}")

    if args.dry_run:
        print(json.dumps({"amounts": amounts}, indent=2, sort_keys=True))
        return

    # Reserve balances first (atomic debit + payout record). If anything fails later, mark failed to refund.
    payout_ids: List[int] = []
    try:
        for wallet, amt in plan:
            pid = db.reserve_payout(wallet, amt, notes=args.notes)
            payout_ids.append(pid)
    except Exception as exc:
        # nothing reserved? some may have; refund those
        for pid in payout_ids:
            try:
                db.mark_payout_failed(pid, reason=f"reserve failed: {exc}")
            except Exception:
                pass
        raise

    try:
        if args.sendmany:
            # sendmany "" {"addr":amount,...}
            res = await rpc.call("sendmany", ["", {k: str(v) for k, v in amounts.items()}])
        else:
            # fallback: create raw list; operator can copy-paste
            raise RuntimeError("Only --sendmany is supported for broadcast mode")
        if res.get("error"):
            raise RuntimeError(f"RPC error: {res['error']}")
        txid = str(res.get("result") or "")
        if not txid:
            raise RuntimeError("missing txid result")
        for pid in payout_ids:
            db.mark_payout_sent(pid, txid)
        print(f"Sent batch txid={txid} payouts={len(payout_ids)}")
    except Exception as exc:
        for pid in payout_ids:
            try:
                db.mark_payout_failed(pid, reason=f"broadcast failed: {exc}")
            except Exception:
                pass
        raise


if __name__ == "__main__":
    import asyncio

    asyncio.run(main())

