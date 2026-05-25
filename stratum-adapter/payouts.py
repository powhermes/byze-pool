"""
Payout engine (dry-run + batched send) for Byze pool.

Uses explicit UTXO selection and per-recipient `send` RPC calls instead of one
large `sendmany`, because poolwallet accumulates many ~50 BYZ coinbase outputs
and each quantum input requires XMSS+SPHINCS signing.

When an owed balance needs more inputs than POOL_PAYOUT_MAX_INPUTS, each run sends
a partial amount funded by up to that many UTXOs (minus fee reserve), records it,
and leaves the remainder for the next timer cycle.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import logging
import os
import sys
import time
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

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


def setup_logging(log_path: str) -> logging.Logger:
    logger = logging.getLogger("byze-pool-payout")
    logger.setLevel(logging.INFO)
    if logger.handlers:
        return logger
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    if log_path:
        parent = os.path.dirname(os.path.abspath(log_path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        fh = logging.FileHandler(log_path)
        fh.setFormatter(fmt)
        logger.addHandler(fh)
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    logger.addHandler(sh)
    return logger


class PayoutLock:
    def __init__(self, path: str) -> None:
        self.path = path
        self._fh: Optional[Any] = None

    def __enter__(self) -> "PayoutLock":
        parent = os.path.dirname(os.path.abspath(self.path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._fh = open(self.path, "a+")
        try:
            fcntl.flock(self._fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError(f"payout already in progress (lock: {self.path})") from exc
        self._fh.seek(0)
        self._fh.truncate()
        self._fh.write(f"{os.getpid()} {int(time.time())}\n")
        self._fh.flush()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if self._fh is not None:
            try:
                fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
            finally:
                self._fh.close()
                self._fh = None


class ByzeRpc:
    def __init__(self) -> None:
        self.url = env_str("BYZE_RPC_URL", "http://127.0.0.1:8332")
        self.user = env_str("BYZE_RPC_USER", "")
        self.password = env_str("BYZE_RPC_PASSWORD", "")
        self.wallet = env_str("BYZE_RPC_WALLET", "poolwallet")
        self.timeout = env_float("BYZE_RPC_TIMEOUT_SECONDS", 300.0)

    async def call(self, method: str, params: List[Any]) -> Dict[str, Any]:
        payload = {"jsonrpc": "1.0", "id": "byze-pool-payouts", "method": method, "params": params}
        timeout = httpx.Timeout(self.timeout)
        headers: Dict[str, str] = {}
        if self.wallet:
            headers["X-Byze-Wallet"] = self.wallet
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(
                self.url,
                auth=(self.user, self.password),
                json=payload,
                headers=headers,
            )
        resp.raise_for_status()
        return resp.json()

    async def wallet_call(self, method: str, params: List[Any]) -> Dict[str, Any]:
        """Wallet RPC via /wallet/<name> path (Bitcoin-compatible)."""
        base = self.url.rstrip("/")
        url = f"{base}/wallet/{self.wallet}" if self.wallet else base
        payload = {"jsonrpc": "1.0", "id": "byze-pool-payouts", "method": method, "params": params}
        timeout = httpx.Timeout(self.timeout)
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(url, auth=(self.user, self.password), json=payload)
        resp.raise_for_status()
        return resp.json()


def sat_to_byz(sat: int) -> str:
    return format(Decimal(sat) / Decimal(100_000_000), "f")


def byz_to_sat(amount_byz: Decimal) -> int:
    return int((amount_byz * Decimal(100_000_000)).to_integral_value())


def plan_payouts(
    db: PoolDatabase,
    min_confirmed_satoshi: int,
    max_payouts: int,
) -> List[Tuple[str, int]]:
    cur = db._conn.cursor()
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


def plan_fingerprint(plan: List[Tuple[str, int]]) -> str:
    parts = [f"{w}:{a}" for w, a in sorted(plan)]
    digest = hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()
    return digest[:16]


def log_event(logger: logging.Logger, event: str, **fields: Any) -> None:
    payload = {"event": event, "ts": int(time.time()), **fields}
    logger.info(json.dumps(payload, sort_keys=True))


async def assert_rpc_idle(rpc: ByzeRpc, logger: logging.Logger) -> None:
    res = await rpc.call("getrpcinfo", [])
    if res.get("error"):
        raise RuntimeError(f"getrpcinfo error: {res['error']}")
    active = res.get("result", {}).get("active_commands", [])
    blocking = [c for c in active if c.get("method") in ("sendmany", "send", "sendtoaddress")]
    if blocking:
        log_event(logger, "payout_blocked", reason="rpc_busy", active=blocking)
        raise RuntimeError(
            f"byzed RPC busy ({len(blocking)} wallet spend RPCs in flight); "
            "wait for them to finish or restart byzed before payout"
        )


async def address_is_solvable(rpc: ByzeRpc, address: str, cache: Dict[str, bool]) -> bool:
    if address in cache:
        return cache[address]
    res = await rpc.wallet_call("getaddressinfo", [address])
    if res.get("error"):
        raise RuntimeError(f"getaddressinfo error for {address}: {res['error']}")
    info = res.get("result") or {}
    ok = bool(info.get("ismine")) and bool(info.get("solvable"))
    cache[address] = ok
    return ok


async def list_spendable_utxos(rpc: ByzeRpc, min_conf: int = 100) -> List[Dict[str, Any]]:
    res = await rpc.wallet_call("listunspent", [min_conf, 9999999])
    if res.get("error"):
        raise RuntimeError(f"listunspent error: {res['error']}")
    utxos = res.get("result") or []
    solvable_cache: Dict[str, bool] = {}
    spendable: List[Dict[str, Any]] = []
    for u in utxos:
        if not u.get("spendable") or u.get("locked"):
            continue
        addr = str(u.get("address") or "")
        if addr and not await address_is_solvable(rpc, addr, solvable_cache):
            continue
        spendable.append(u)
    spendable.sort(key=lambda u: (-float(u.get("amount", 0)), u.get("txid", ""), u.get("vout", 0)))
    return spendable, len(utxos) - len(spendable)


def select_utxos_for_amount(
    utxos: List[Dict[str, Any]],
    amount_byz: Decimal,
    max_inputs: int,
    *,
    allow_partial: bool = False,
) -> Tuple[List[Dict[str, Any]], Decimal]:
    """
    Greedy largest-first UTXO selection (pool coinbase outputs are ~50 BYZ).

    When allow_partial is True, returns up to max_inputs UTXOs even if their sum is
    below amount_byz (for batched draining of large balances).
    """
    selected: List[Dict[str, Any]] = []
    total = Decimal(0)
    for utxo in utxos:
        if len(selected) >= max_inputs:
            break
        if total >= amount_byz and not allow_partial:
            break
        amt = Decimal(str(utxo["amount"]))
        selected.append(utxo)
        total += amt
        if total >= amount_byz and not allow_partial:
            break
    if not allow_partial and total < amount_byz:
        raise RuntimeError(
            f"insufficient UTXO liquidity: need {amount_byz} BYZ, selected {total} BYZ "
            f"from {len(selected)} inputs (max_inputs={max_inputs}, utxos={len(utxos)})"
        )
    return selected, total


async def send_to_address(
    rpc: ByzeRpc,
    address: str,
    amount_byz: str,
    inputs: List[Dict[str, Any]],
) -> str:
    options = {
        "add_inputs": False,
        "inputs": [{"txid": u["txid"], "vout": int(u["vout"])} for u in inputs],
        "add_to_wallet": True,
    }
    res = await rpc.wallet_call(
        "send",
        [{address: amount_byz}, None, "unset", None, options],
    )
    if res.get("error"):
        raise RuntimeError(f"send error: {res['error']}")
    result = res.get("result")
    if isinstance(result, str):
        return result
    if isinstance(result, dict):
        txid = result.get("txid")
        if txid:
            return str(txid)
        if result.get("complete") and result.get("hex"):
            broadcast = await rpc.wallet_call("sendrawtransaction", [result["hex"]])
            if broadcast.get("error"):
                raise RuntimeError(f"sendrawtransaction error: {broadcast['error']}")
            return str(broadcast.get("result"))
    raise RuntimeError(f"unexpected send result: {result!r}")


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=env_str("POOL_SQLITE_PATH", "./data/pool.db"))
    ap.add_argument("--min", type=int, default=env_int("POOL_PAYOUT_THRESHOLD_SATOSHI", 100_000))
    ap.add_argument("--max", type=int, default=env_int("POOL_PAYOUT_MAX_BATCH", 200))
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--notes", default="")
    ap.add_argument(
        "--sendmany",
        action="store_true",
        help="Broadcast payouts (batched send with explicit coin control; not a single sendmany)",
    )
    ap.add_argument("--force", action="store_true", help="Skip duplicate-plan cooldown guard")
    args = ap.parse_args()

    log_path = env_str("POOL_PAYOUT_LOG_PATH", str(Path(args.db).parent / "payout.log"))
    logger = setup_logging(log_path)
    lock_path = env_str("POOL_PAYOUT_LOCK_PATH", str(Path(args.db).parent / "payout.lock"))
    cooldown = env_int("POOL_PAYOUT_COOLDOWN_SECONDS", 1500)
    max_inputs = max(1, env_int("POOL_PAYOUT_MAX_INPUTS", 3))
    fee_reserve_byz = Decimal(env_str("POOL_PAYOUT_FEE_RESERVE_BYZ", "0.1"))
    coinbase_maturity = env_int("POOL_COINBASE_MATURITY", 100)

    db = PoolDatabase(
        args.db,
        pool_fee_percent=env_float("POOL_FEE_PERCENT", 0.0),
        pool_fee_wallet=env_str("POOL_FEE_WALLET", ""),
    )
    rpc = ByzeRpc()

    plan = plan_payouts(db, min_confirmed_satoshi=args.min, max_payouts=args.max)
    if not plan:
        log_event(logger, "payout_skip", reason="no_eligible")
        print("No eligible payouts.")
        return 0

    fp = plan_fingerprint(plan)
    total_sat = sum(amt for _, amt in plan)
    print(f"Planned payouts: n={len(plan)} total_sat={total_sat} total_byz={sat_to_byz(total_sat)} min_sat={args.min}")
    log_event(
        logger,
        "payout_plan",
        n=len(plan),
        total_sat=total_sat,
        plan_fingerprint=fp,
        dry_run=bool(args.dry_run),
        max_inputs_per_tx=max_inputs,
    )

    if args.dry_run:
        amounts = {w: sat_to_byz(amt) for (w, amt) in plan}
        print(json.dumps({"amounts": amounts}, indent=2, sort_keys=True))
        return 0

    if not args.sendmany:
        log_event(logger, "payout_failed", reason="send_flag_required")
        print("Broadcast requires --sendmany", file=sys.stderr)
        return 2

    if db.has_pending_payout_requests():
        log_event(logger, "payout_skip", reason="pending_requested_payouts")
        print("Skip: pending payout requests already in database (status=requested).", file=sys.stderr)
        return 3

    if not args.force and db.recent_payout_plan_sent(fp, within_seconds=cooldown):
        log_event(logger, "payout_skip", reason="duplicate_plan_cooldown", plan_fingerprint=fp, cooldown_seconds=cooldown)
        print(f"Skip: identical payout plan sent within last {cooldown}s (fingerprint={fp}).", file=sys.stderr)
        return 0

    payout_ids: List[int] = []
    txids: List[str] = []
    sent_sat = 0
    partial_count = 0
    try:
        with PayoutLock(lock_path):
            if db.has_pending_payout_requests():
                raise RuntimeError("pending payout requests detected after lock")
            await assert_rpc_idle(rpc, logger)

            info = await rpc.wallet_call("getwalletinfo", [])
            if info.get("error"):
                raise RuntimeError(f"getwalletinfo error: {info['error']}")
            winfo = info.get("result") or {}
            if not winfo.get("quantum_can_sign"):
                raise RuntimeError("poolwallet quantum_can_sign=false (unlock wallet or fix quantum keys)")

            utxos, skipped_unsolvable = await list_spendable_utxos(rpc, min_conf=coinbase_maturity)
            log_event(
                logger,
                "payout_utxos",
                count=len(utxos),
                skipped_unsolvable=skipped_unsolvable,
                max_inputs_per_tx=max_inputs,
            )
            if skipped_unsolvable:
                print(
                    f"Warning: skipped {skipped_unsolvable} UTXO(s) with ismine but solvable=false "
                    "(legacy quantum address — repair wallet before full balance is spendable)",
                    file=sys.stderr,
                )
            if not utxos:
                raise RuntimeError("no solvable spendable UTXOs in poolwallet")

            note = f"{args.notes or 'scheduled payout'} fp:{fp}"
            remaining_utxos = list(utxos)

            for wallet, owed_sat in plan:
                owed_byz = Decimal(sat_to_byz(owed_sat))
                try:
                    inputs, input_total_byz = select_utxos_for_amount(
                        remaining_utxos,
                        owed_byz,
                        max_inputs,
                        allow_partial=True,
                    )
                except RuntimeError as exc:
                    log_event(
                        logger,
                        "payout_recipient_skip",
                        wallet=wallet,
                        owed_satoshi=owed_sat,
                        reason=str(exc),
                    )
                    print(f"Skip {wallet}: {exc}", file=sys.stderr)
                    continue

                if not inputs:
                    log_event(
                        logger,
                        "payout_recipient_skip",
                        wallet=wallet,
                        owed_satoshi=owed_sat,
                        reason="no_utxos_left",
                    )
                    print(f"Skip {wallet}: no UTXOs left in poolwallet", file=sys.stderr)
                    continue

                sendable_byz = input_total_byz - fee_reserve_byz
                if sendable_byz <= 0:
                    log_event(
                        logger,
                        "payout_recipient_skip",
                        wallet=wallet,
                        owed_satoshi=owed_sat,
                        reason="inputs_below_fee_reserve",
                        input_total_byz=str(input_total_byz),
                        fee_reserve_byz=str(fee_reserve_byz),
                    )
                    print(
                        f"Skip {wallet}: input total {input_total_byz} BYZ below fee reserve {fee_reserve_byz} BYZ",
                        file=sys.stderr,
                    )
                    continue

                pay_byz = min(owed_byz, sendable_byz)
                pay_sat = byz_to_sat(pay_byz)
                if pay_sat <= 0:
                    continue

                is_partial = pay_sat < owed_sat
                recipient_note = note
                if is_partial:
                    recipient_note = f"{note} partial:{pay_sat}/{owed_sat}"
                    partial_count += 1

                pid = db.reserve_payout(wallet, pay_sat, notes=recipient_note)
                payout_ids.append(pid)

                used_outpoints = {(u["txid"], int(u["vout"])) for u in inputs}
                remaining_utxos = [
                    u for u in remaining_utxos if (u["txid"], int(u["vout"])) not in used_outpoints
                ]

                log_event(
                    logger,
                    "payout_send_start",
                    wallet=wallet,
                    owed_satoshi=owed_sat,
                    pay_satoshi=pay_sat,
                    partial=is_partial,
                    inputs=len(inputs),
                    payout_id=pid,
                )
                try:
                    txid = await send_to_address(rpc, wallet, sat_to_byz(pay_sat), inputs)
                except Exception as send_exc:
                    db.mark_payout_failed(pid, reason=f"send failed: {send_exc}")
                    payout_ids.remove(pid)
                    log_event(
                        logger,
                        "payout_recipient_failed",
                        wallet=wallet,
                        payout_id=pid,
                        error=str(send_exc),
                    )
                    print(f"Failed {wallet} ({pay_sat} sat): {send_exc}", file=sys.stderr)
                    continue

                db.mark_payout_sent(pid, txid)
                txids.append(txid)
                sent_sat += pay_sat
                log_event(
                    logger,
                    "payout_tx_sent",
                    wallet=wallet,
                    txid=txid,
                    payout_id=pid,
                    pay_satoshi=pay_sat,
                    owed_satoshi=owed_sat,
                    partial=is_partial,
                    inputs=len(inputs),
                )
                if is_partial:
                    print(
                        f"Partial payout {wallet}: sent {sat_to_byz(pay_sat)} BYZ "
                        f"(owed {sat_to_byz(owed_sat)} BYZ); remainder on next run",
                        file=sys.stderr,
                    )

            if not txids:
                raise RuntimeError("no payout transactions were broadcast (all recipients skipped or failed)")

            db.record_payout_batch(fp, txids[0], sent_sat, len(txids))
    except Exception as exc:
        err = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
        for pid in payout_ids:
            try:
                db.mark_payout_failed(pid, reason=f"broadcast failed: {err}")
            except Exception:
                pass
        log_event(
            logger,
            "payout_failed",
            error=err,
            payout_ids=payout_ids,
            plan_fingerprint=fp,
            rpc_timeout_seconds=rpc.timeout,
            txids=txids,
        )
        print(f"Payout failed: {err}", file=sys.stderr)
        return 1

    log_event(
        logger,
        "payout_sent",
        txids=txids,
        payout_ids=payout_ids,
        n=len(txids),
        planned_total_sat=total_sat,
        sent_total_sat=sent_sat,
        partial_count=partial_count,
        plan_fingerprint=fp,
    )
    print(
        f"Sent {len(txids)} payout tx(s) ({sent_sat} sat"
        + (f", {partial_count} partial" if partial_count else "")
        + f"): {', '.join(txids)}"
    )
    return 0


if __name__ == "__main__":
    import asyncio

    raise SystemExit(asyncio.run(main()))
