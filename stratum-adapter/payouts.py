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

# Mature coinbase outputs using HD taproot descriptors (tr([...]) / rawtr(...)) report
# spendable in listunspent but fail coin-control send with RPC -25.
UTXO_DESCRIPTOR_PREFIX_BLOCKED = ("tr([", "rawtr(")
# Descriptors observed to sign reliably in poolwallet (fee wallet uses quantum_program).
UTXO_DESCRIPTOR_PREFIX_ALLOWED = ("addr(", "quantum_program(")


def load_dotenv_from_repo() -> None:
    """Load byze-pool/.env when running outside systemd (timer sources it)."""
    env_path = Path(__file__).resolve().parents[1] / ".env"
    if not env_path.is_file():
        return
    for line in env_path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip())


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
        return _parse_rpc_response(resp, method)

    async def wallet_call(self, method: str, params: List[Any]) -> Dict[str, Any]:
        """Wallet RPC via /wallet/<name> path (Bitcoin-compatible)."""
        base = self.url.rstrip("/")
        url = f"{base}/wallet/{self.wallet}" if self.wallet else base
        payload = {"jsonrpc": "1.0", "id": "byze-pool-payouts", "method": method, "params": params}
        timeout = httpx.Timeout(self.timeout)
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(url, auth=(self.user, self.password), json=payload)
        return _parse_rpc_response(resp, method)


def sat_to_byz(sat: int) -> str:
    return format(
        (Decimal(sat) / Decimal(100_000_000)).quantize(Decimal("0.00000001")),
        "f",
    )


def _parse_rpc_response(resp: httpx.Response, method: str) -> Dict[str, Any]:
    try:
        data = resp.json()
    except Exception as exc:
        resp.raise_for_status()
        raise RuntimeError(f"RPC {method}: non-JSON HTTP {resp.status_code}") from exc
    if data.get("error"):
        err = data["error"]
        code = err.get("code")
        msg = err.get("message") or str(err)
        raise RuntimeError(f"RPC {method} failed ({code}): {msg}")
    if resp.status_code >= 400:
        raise RuntimeError(f"RPC {method}: HTTP {resp.status_code}")
    return data


def utxo_descriptor_allows_manual_spend(desc: str) -> bool:
    d = (desc or "").strip()
    if not d:
        return False
    if d.startswith(UTXO_DESCRIPTOR_PREFIX_BLOCKED):
        return False
    return d.startswith(UTXO_DESCRIPTOR_PREFIX_ALLOWED)


def fee_reserve_for_inputs(
    n_inputs: int,
    base_byz: Decimal,
    per_input_byz: Decimal,
) -> Decimal:
    n = max(1, n_inputs)
    return base_byz + (per_input_byz * Decimal(n))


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


def utxo_required_confirmations(
    utxo: Dict[str, Any],
    *,
    coinbase_maturity: int,
    change_min_conf: int,
    coinbase_amount_byz: Decimal,
) -> int:
    """Large outputs are treated as coinbase; change/consolidation may spend sooner."""
    try:
        amt = Decimal(str(utxo.get("amount", 0)))
    except Exception:
        amt = Decimal(0)
    if amt >= coinbase_amount_byz:
        return coinbase_maturity
    return change_min_conf


async def list_spendable_utxos(
    rpc: ByzeRpc,
    coinbase_maturity: int = 100,
    change_min_conf: int = 1,
    coinbase_amount_byz: Optional[Decimal] = None,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """
    Signable UTXOs for explicit coin control.

    Uses listunspent(1) then per-UTXO confirmation rules so we do not rely on
    listunspent(min_conf) alone (mature tr([...]) coinbases look spendable but fail send).
    """
    if coinbase_amount_byz is None:
        coinbase_amount_byz = Decimal(env_str("POOL_PAYOUT_COINBASE_AMOUNT_BYZ", "5"))
    res = await rpc.wallet_call("listunspent", [1, 9999999])
    utxos = res.get("result") or []
    solvable_cache: Dict[str, bool] = {}
    spendable: List[Dict[str, Any]] = []
    skipped_immature = 0
    skipped_blocked_desc = 0
    skipped_unsolvable = 0
    blocked_mature_byz = Decimal(0)
    for u in utxos:
        if not u.get("spendable") or u.get("locked"):
            continue
        conf = int(u.get("confirmations") or 0)
        desc = str(u.get("desc") or "")
        need_conf = utxo_required_confirmations(
            u,
            coinbase_maturity=coinbase_maturity,
            change_min_conf=change_min_conf,
            coinbase_amount_byz=coinbase_amount_byz,
        )
        if conf < need_conf:
            skipped_immature += 1
            continue
        if not utxo_descriptor_allows_manual_spend(desc):
            skipped_blocked_desc += 1
            blocked_mature_byz += Decimal(str(u.get("amount", 0)))
            continue
        addr = str(u.get("address") or "")
        if addr and not await address_is_solvable(rpc, addr, solvable_cache):
            skipped_unsolvable += 1
            continue
        spendable.append(u)
    spendable.sort(key=lambda u: (-float(u.get("amount", 0)), u.get("txid", ""), u.get("vout", 0)))
    stats = {
        "skipped_immature": skipped_immature,
        "skipped_blocked_descriptor": skipped_blocked_desc,
        "blocked_mature_byz": str(blocked_mature_byz),
        "skipped_unsolvable": skipped_unsolvable,
        "signable_mature_byz": str(sum(Decimal(str(u.get("amount", 0))) for u in spendable)),
        "signable_mature_count": len(spendable),
    }
    return spendable, stats


async def consolidate_signable_utxos(
    rpc: ByzeRpc,
    utxos: List[Dict[str, Any]],
    destination: str,
    *,
    coinbase_maturity: int,
    change_min_conf: int,
    coinbase_amount_byz: Decimal,
    max_inputs: int,
    fee_base_byz: Decimal,
    fee_per_input_byz: Decimal,
    logger: logging.Logger,
    max_rounds: int = 8,
) -> List[str]:
    """
    Merge small signable UTXOs into the pool treasury address (fewer, larger outputs).
  Only touches change-sized outputs, never large coinbase-sized UTXOs.
    """
    if not destination or not utxos:
        return []
    small = [
        u
        for u in utxos
        if Decimal(str(u.get("amount", 0))) < coinbase_amount_byz
        and utxo_descriptor_allows_manual_spend(str(u.get("desc") or ""))
    ]
    if len(small) <= max_inputs + 2:
        return []
    txids: List[str] = []
    remaining = sorted(small, key=lambda u: float(u.get("amount", 0)))
    for _round in range(max_rounds):
        if len(remaining) <= max_inputs:
            break
        batch = remaining[-max_inputs:]
        total = sum(Decimal(str(u["amount"])) for u in batch)
        reserve = fee_reserve_for_inputs(len(batch), fee_base_byz, fee_per_input_byz)
        pay_byz = total - reserve
        if pay_byz <= 0:
            break
        txid = await send_to_address(
            rpc,
            destination,
            str(pay_byz),
            batch,
            min_conf=change_min_conf,
        )
        txids.append(txid)
        used = {(u["txid"], int(u["vout"])) for u in batch}
        remaining = [u for u in remaining if (u["txid"], int(u["vout"])) not in used]
        log_event(
            logger,
            "payout_consolidate",
            txid=txid,
            inputs=len(batch),
            pay_byz=str(pay_byz),
            remaining_utxos=len(remaining),
        )
    return txids


def estimate_max_payable_byz(
    utxos: List[Dict[str, Any]],
    max_inputs: int,
    fee_base_byz: Decimal,
    fee_per_input_byz: Decimal,
) -> Decimal:
    """Upper bound on BYZ payable from signable UTXOs (greedy largest-first batches)."""
    if not utxos:
        return Decimal(0)
    ordered = sorted(utxos, key=lambda u: -float(u.get("amount", 0)))
    total_in = sum(Decimal(str(u.get("amount", 0))) for u in ordered)
    n_batches = max(1, (len(ordered) + max_inputs - 1) // max_inputs)
    reserve = fee_reserve_for_inputs(max_inputs, fee_base_byz, fee_per_input_byz) * Decimal(n_batches)
    return max(Decimal(0), total_in - reserve)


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
    *,
    min_conf: int,
) -> str:
    amount_byz = str(Decimal(amount_byz).quantize(Decimal("0.00000001")))
    outputs = [{address: amount_byz}]

    async def _send(options: Dict[str, Any]) -> Dict[str, Any]:
        return await rpc.wallet_call("send", [outputs, None, "unset", None, options])

    options: Dict[str, Any] = {"add_to_wallet": True, "minconf": min_conf}
    if inputs:
        options["add_inputs"] = False
        options["inputs"] = [{"txid": u["txid"], "vout": int(u["vout"])} for u in inputs]
        try:
            res = await _send(options)
        except RuntimeError as exc:
            # Retry without coin control only when inputs cannot cover amount+fee (not signing errors).
            if "preselected coins" not in str(exc):
                raise
            res = await _send({"add_to_wallet": True, "minconf": min_conf})
    else:
        res = await _send(options)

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
    ap.add_argument(
        "--consolidate",
        action="store_true",
        help="Merge excess signable UTXOs into POOL_FEE_WALLET before paying miners",
    )
    args = ap.parse_args()

    load_dotenv_from_repo()

    log_path = env_str("POOL_PAYOUT_LOG_PATH", str(Path(args.db).parent / "payout.log"))
    logger = setup_logging(log_path)
    lock_path = env_str("POOL_PAYOUT_LOCK_PATH", str(Path(args.db).parent / "payout.lock"))
    cooldown = env_int("POOL_PAYOUT_COOLDOWN_SECONDS", 1500)
    max_inputs = max(1, env_int("POOL_PAYOUT_MAX_INPUTS", 3))
    fee_base_byz = Decimal(env_str("POOL_PAYOUT_FEE_RESERVE_BYZ", "0.05"))
    fee_per_input_byz = Decimal(env_str("POOL_PAYOUT_FEE_PER_INPUT_BYZ", "0.05"))
    coinbase_maturity = env_int("POOL_COINBASE_MATURITY", 100)
    change_min_conf = env_int("POOL_PAYOUT_CHANGE_MINCONF", 1)
    coinbase_amount_byz = Decimal(env_str("POOL_PAYOUT_COINBASE_AMOUNT_BYZ", "5"))
    consolidate_before = args.consolidate or env_int("POOL_PAYOUT_CONSOLIDATE_BEFORE", 0) == 1
    treasury = env_str("POOL_FEE_WALLET", "").strip()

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

            utxos, utxo_stats = await list_spendable_utxos(
                rpc,
                coinbase_maturity=coinbase_maturity,
                change_min_conf=change_min_conf,
                coinbase_amount_byz=coinbase_amount_byz,
            )
            skipped_unsolvable = int(utxo_stats.get("skipped_unsolvable") or 0)
            log_event(
                logger,
                "payout_utxos",
                count=len(utxos),
                max_inputs_per_tx=max_inputs,
                change_min_conf=change_min_conf,
                coinbase_maturity=coinbase_maturity,
                **utxo_stats,
            )
            if consolidate_before and treasury:
                await consolidate_signable_utxos(
                    rpc,
                    utxos,
                    treasury,
                    coinbase_maturity=coinbase_maturity,
                    change_min_conf=change_min_conf,
                    coinbase_amount_byz=coinbase_amount_byz,
                    max_inputs=max_inputs,
                    fee_base_byz=fee_base_byz,
                    fee_per_input_byz=fee_per_input_byz,
                    logger=logger,
                )
                utxos, utxo_stats = await list_spendable_utxos(
                    rpc,
                    coinbase_maturity=coinbase_maturity,
                    change_min_conf=change_min_conf,
                    coinbase_amount_byz=coinbase_amount_byz,
                )
                skipped_unsolvable = int(utxo_stats.get("skipped_unsolvable") or 0)
                log_event(logger, "payout_utxos_after_consolidate", count=len(utxos), **utxo_stats)
            if int(utxo_stats.get("skipped_blocked_descriptor") or 0) > 0:
                print(
                    "Warning: "
                    f"{utxo_stats['skipped_blocked_descriptor']} mature UTXO(s) "
                    f"({utxo_stats['blocked_mature_byz']} BYZ) use tr/rawtr descriptors that "
                    "fail coin-control signing; excluded from payout selection. "
                    "Repair poolwallet or migrate those outputs before they can fund payouts.",
                    file=sys.stderr,
                )
            if skipped_unsolvable:
                print(
                    f"Warning: skipped {skipped_unsolvable} UTXO(s) with ismine but solvable=false "
                    "(legacy quantum address — repair wallet before full balance is spendable)",
                    file=sys.stderr,
                )
            if not utxos:
                log_event(
                    logger,
                    "payout_skip",
                    reason="liquidity_wait",
                    plan_fingerprint=fp,
                    signable_mature_byz=utxo_stats.get("signable_mature_byz"),
                    blocked_mature_byz=utxo_stats.get("blocked_mature_byz"),
                )
                print(
                    "No payout broadcast: no signable mature UTXOs in poolwallet "
                    f"(signable {utxo_stats.get('signable_mature_byz', '0')} BYZ; "
                    f"blocked {utxo_stats.get('blocked_mature_byz', '0')} BYZ). "
                    "Miner balances stay credited in the pool DB.",
                    file=sys.stderr,
                )
                return 0

            note = f"{args.notes or 'scheduled payout'} fp:{fp}"
            remaining_utxos = list(utxos)
            plan_total_byz = Decimal(sat_to_byz(total_sat))
            capacity_byz = estimate_max_payable_byz(
                remaining_utxos, max_inputs, fee_base_byz, fee_per_input_byz
            )
            if plan_total_byz > capacity_byz:
                log_event(
                    logger,
                    "payout_liquidity_partial",
                    plan_total_byz=str(plan_total_byz),
                    capacity_byz=str(capacity_byz),
                    signable_mature_byz=utxo_stats.get("signable_mature_byz"),
                )
                print(
                    f"Note: planned {plan_total_byz} BYZ exceeds signable wallet capacity ~{capacity_byz} BYZ; "
                    "will partial-pay or defer until more outputs mature (no failed reserve).",
                    file=sys.stderr,
                )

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

                reserve_byz = fee_reserve_for_inputs(len(inputs), fee_base_byz, fee_per_input_byz)
                sendable_byz = input_total_byz - reserve_byz
                if sendable_byz <= 0:
                    log_event(
                        logger,
                        "payout_recipient_skip",
                        wallet=wallet,
                        owed_satoshi=owed_sat,
                        reason="inputs_below_fee_reserve",
                        input_total_byz=str(input_total_byz),
                        fee_reserve_byz=str(reserve_byz),
                    )
                    print(
                        f"Skip {wallet}: input total {input_total_byz} BYZ below fee reserve {reserve_byz} BYZ",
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
                    send_min_conf = min(
                        utxo_required_confirmations(
                            u,
                            coinbase_maturity=coinbase_maturity,
                            change_min_conf=change_min_conf,
                            coinbase_amount_byz=coinbase_amount_byz,
                        )
                        for u in inputs
                    )
                    txid = await send_to_address(
                        rpc,
                        wallet,
                        sat_to_byz(pay_sat),
                        inputs,
                        min_conf=send_min_conf,
                    )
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
                log_event(
                    logger,
                    "payout_skip",
                    reason="liquidity_wait",
                    plan_fingerprint=fp,
                    signable_mature_byz=utxo_stats.get("signable_mature_byz"),
                    blocked_mature_byz=utxo_stats.get("blocked_mature_byz"),
                )
                print(
                    "No payout broadcast: insufficient signable wallet liquidity (waiting for maturity). "
                    "Miner balances stay credited in the pool DB.",
                    file=sys.stderr,
                )
                return 0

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
