#!/usr/bin/env python3
"""Report poolwallet spendable vs blocked UTXO liquidity (for ops/debug)."""
from __future__ import annotations

import os
import sys
from decimal import Decimal
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "stratum-adapter"))

from payouts import (  # noqa: E402
    UTXO_DESCRIPTOR_PREFIX_ALLOWED,
    UTXO_DESCRIPTOR_PREFIX_BLOCKED,
    load_dotenv_from_repo,
    utxo_descriptor_allows_manual_spend,
)


def main() -> int:
    load_dotenv_from_repo()
    url = os.environ.get("BYZE_RPC_URL", "http://127.0.0.1:8882")
    auth = (os.environ.get("BYZE_RPC_USER", ""), os.environ.get("BYZE_RPC_PASSWORD", ""))
    wallet = os.environ.get("BYZE_RPC_WALLET", "poolwallet")
    maturity = int(os.environ.get("POOL_COINBASE_MATURITY", "100"))
    change_min = int(os.environ.get("POOL_PAYOUT_CHANGE_MINCONF", "1"))
    coinbase_floor = float(os.environ.get("POOL_PAYOUT_COINBASE_AMOUNT_BYZ", "5"))

    r = httpx.post(
        f"{url.rstrip('/')}/wallet/{wallet}",
        auth=auth,
        json={"jsonrpc": "1.0", "id": 1, "method": "listunspent", "params": [1, 9999999]},
        timeout=60,
    )
    r.raise_for_status()
    utxos = [u for u in r.json().get("result", []) if u.get("spendable")]

    signable_payout = []
    blocked_m = []
    signable_i = []
    for u in utxos:
        conf = int(u.get("confirmations") or 0)
        desc = str(u.get("desc") or "")
        amt = Decimal(str(u.get("amount", 0)))
        need = maturity if float(amt) >= coinbase_floor else change_min
        if utxo_descriptor_allows_manual_spend(desc):
            if conf >= need:
                signable_payout.append(amt)
            else:
                signable_i.append(amt)
        elif conf >= maturity and (
            desc.startswith(UTXO_DESCRIPTOR_PREFIX_BLOCKED)
            or not desc.startswith(UTXO_DESCRIPTOR_PREFIX_ALLOWED)
        ):
            blocked_m.append(amt)

    def s(xs: list) -> Decimal:
        return sum(xs) if xs else Decimal(0)

    print("poolwallet liquidity (payout engine rules)")
    print(
        f"  signable now:      {s(signable_payout):.8f} BYZ  ({len(signable_payout)} UTXOs) "
        f"[>={coinbase_floor} BYZ needs {maturity} conf, else {change_min}]"
    )
    print(f"  signable waiting:  {s(signable_i):.8f} BYZ  ({len(signable_i)} UTXOs)")
    print(f"  blocked mature:    {s(blocked_m):.8f} BYZ  ({len(blocked_m)} UTXOs)")
    if blocked_m:
        print(
            "\nBlocked outputs need a byzed/poolwallet fix (tr/rawtr coinbase descriptors). "
            "Payouts only spend signable mature UTXOs until repaired."
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
