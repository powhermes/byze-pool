#!/usr/bin/env python3
"""Mine one unsigned block; verify signpoolblock + stratum submit-candidate path."""

from __future__ import annotations

import hashlib
import json
import os
import socket
import sqlite3
import struct
import sys
import time
from pathlib import Path
from typing import Any, Dict, Tuple

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "stratum-adapter"))

from pow import NativeRxStdioHasher, hash_meets_target_be, target_be_from_gbt_hex


def load_env() -> None:
    env_path = ROOT / ".env"
    if not env_path.exists():
        return
    for line in env_path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip())


def rpc(method: str, params: list[Any] | None = None) -> Any:
    import base64
    import urllib.request

    url = os.environ["BYZE_RPC_URL"]
    user = os.environ["BYZE_RPC_USER"]
    password = os.environ["BYZE_RPC_PASSWORD"]
    payload = json.dumps({"jsonrpc": "1.0", "id": "pool-smoke", "method": method, "params": params or []}).encode()
    req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json"})
    req.add_header("Authorization", "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode())
    with urllib.request.urlopen(req, timeout=300) as resp:
        data = json.loads(resp.read().decode())
    if data.get("error"):
        raise RuntimeError(f"RPC {method} failed: {data['error']}")
    return data.get("result")


def write_le32(v: int) -> bytes:
    return struct.pack("<I", v)


def write_le64(v: int) -> bytes:
    return struct.pack("<Q", v)


def write_varint(v: int) -> bytes:
    if v < 0xFD:
        return bytes([v])
    if v <= 0xFFFF:
        return bytes([0xFD]) + struct.pack("<H", v)
    return bytes([0xFE]) + struct.pack("<I", v)


def serialize_scriptnum(value: int) -> bytes:
    if value == 0:
        return b""
    out = bytearray()
    neg = value < 0
    absv = -value if neg else value
    while absv:
        out.append(absv & 0xFF)
        absv >>= 8
    if out[-1] & 0x80:
        out.append(0x80 if neg else 0)
    elif neg:
        out[-1] |= 0x80
    return bytes(out)


def append_coinbase_height(scriptsig: bytearray, height: int) -> None:
    if height == 0:
        scriptsig.append(0x00)
        return
    if 1 <= height <= 16:
        scriptsig.append(0x50 + height)
        return
    num = serialize_scriptnum(height)
    if len(num) < 0x4C:
        scriptsig.append(len(num))
    elif len(num) <= 0xFF:
        scriptsig.extend([0x4C, len(num)])
    else:
        scriptsig.extend([0x4D, len(num) & 0xFF, (len(num) >> 8) & 0xFF])
    scriptsig.extend(num)


def sha256d(data: bytes) -> bytes:
    return hashlib.sha256(hashlib.sha256(data).digest()).digest()


def build_coinbase(height: int, value: int, worker: str) -> Tuple[bytes, bytes]:
    tag = f"/pool-smoke/{worker}/".encode()
    scriptsig = bytearray()
    append_coinbase_height(scriptsig, height)
    scriptsig.append(min(len(tag), 60))
    scriptsig.extend(tag[:60])
    witness_commitment = sha256d(bytes(64))

    def assemble(with_witness: bool) -> bytes:
        tx = bytearray()
        tx.extend(write_le32(2))
        if with_witness:
            tx.extend([0x00, 0x01])
        tx.extend(write_varint(1))
        tx.extend(bytes(32))
        tx.extend(write_le32(0xFFFFFFFF))
        tx.extend(write_varint(len(scriptsig)))
        tx.extend(scriptsig)
        tx.extend(write_le32(0xFFFFFFFF))
        tx.extend(write_varint(2))
        tx.extend(write_le64(value))
        tx.append(0x01)
        tx.append(0x51)
        tx.extend(write_le64(0))
        wscript = bytearray([0x6A, 0x24, 0xAA, 0x21, 0xA9, 0xED])
        wscript.extend(witness_commitment)
        tx.extend(write_varint(len(wscript)))
        tx.extend(wscript)
        if with_witness:
            tx.extend(write_varint(1))
            tx.extend(write_varint(32))
            tx.extend(bytes(32))
        tx.extend(write_le32(0))
        return bytes(tx)

    return assemble(True), assemble(False)


def build_block(version: int, prev_be: bytes, bits: int, curtime: int, nonce: int, coinbase_wit: bytes, coinbase_no: bytes) -> bytes:
    block = bytearray()
    block.extend(write_le32(version))
    block.extend(bytes(reversed(prev_be)))
    block.extend(sha256d(coinbase_no))
    block.extend(write_le32(curtime))
    block.extend(write_le32(bits))
    block.extend(write_le32(nonce))
    block.extend(write_varint(1))
    block.extend(coinbase_wit)
    block.extend(write_varint(0))
    block.extend(write_varint(0))
    block.extend(write_varint(0))
    return bytes(block)


def mine_block(rx: NativeRxStdioHasher, header_prefix: bytes, target_be: bytes, max_tries: int = 100_000_000) -> Tuple[int, bytes]:
    for nonce in range(max_tries):
        header = header_prefix + write_le32(nonce)
        h = rx.hash_header80(header)
        if hash_meets_target_be(h, target_be):
            return nonce, h
        if nonce and nonce % 500_000 == 0:
            print(f"  nonce={nonce} ...", flush=True)
    raise RuntimeError("PoW not found in nonce search window")


def mine_block_parallel(rx_bin: str, header_prefix: bytes, target_be: bytes, workers: int = 4, chunk: int = 250_000) -> Tuple[int, bytes]:
    import concurrent.futures

    def search(start: int) -> Tuple[int, bytes] | None:
        rx = NativeRxStdioHasher(rx_bin)
        for nonce in range(start, start + chunk):
            header = header_prefix + write_le32(nonce)
            h = rx.hash_header80(header)
            if hash_meets_target_be(h, target_be):
                return nonce, h
        return None

    start = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        while True:
            futures = [pool.submit(search, start + i * chunk) for i in range(workers)]
            for fut in concurrent.futures.as_completed(futures):
                hit = fut.result()
                if hit:
                    return hit
            start += workers * chunk
            print(f"  searched through nonce ~{start} ...", flush=True)


def sidecar_submit(block_hex: str) -> Dict[str, Any]:
    import urllib.request

    port = os.environ.get("SIDECAR_PORT", "8085")
    key = os.environ.get("SIDECAR_API_KEY", "")
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/submit-candidate",
        data=json.dumps({"block_hex": block_hex}).encode(),
        headers={"Content-Type": "application/json", "X-Pool-Api-Key": key},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=600) as resp:
        return json.loads(resp.read().decode())


def record_found_block(height: int, block_hash: str, reward: int, wallet: str) -> None:
    from pool_db import PoolDatabase

    db = PoolDatabase(
        os.environ.get("POOL_SQLITE_PATH", str(ROOT / "data" / "pool.db")),
        pool_fee_percent=float(os.environ.get("POOL_FEE_PERCENT", "0")),
        pool_fee_wallet=os.environ.get("POOL_FEE_WALLET", ""),
    )
    try:
        db.distribute_prop_round(db.get_active_round_id(), reward, height, block_hash, wallet)
    finally:
        db.close()


def stratum_submit(block_hex: str, wallet: str, worker: str) -> Dict[str, Any]:
    host = os.environ.get("STRATUM_BIND_HOST", "127.0.0.1")
    if host == "0.0.0.0":
        host = "127.0.0.1"
    port = int(os.environ.get("STRATUM_PORT", "3333"))
    with socket.create_connection((host, port), timeout=30) as sock:
        f = sock.makefile("rwb")
        for payload in (
            {"id": 1, "method": "mining.subscribe", "params": []},
            {"id": 2, "method": "mining.authorize", "params": [f"{wallet}.{worker}", "x"]},
        ):
            f.write((json.dumps(payload) + "\n").encode())
            f.flush()
            f.readline()
        submit = {"id": 99, "method": "mining.submit", "params": [worker, block_hex]}
        f.write((json.dumps(submit) + "\n").encode())
        f.flush()
        return json.loads(f.readline().decode())


def main() -> int:
    load_env()
    worker = os.environ.get("POOL_SMOKE_WORKER", "smokepy")
    wallet = os.environ.get("POOL_SMOKE_WALLET", "byz1pqg2lxht8gs85s3mfzdgem6qhnl5zhptym366dxc2tptljgd3sxjscg8yr5")

    info = rpc("getblockchaininfo")
    tip = info["bestblockhash"]
    height = int(info["blocks"])
    next_height = height + 1
    target_be = target_be_from_gbt_hex(info["target"])
    bits = int(info["bits"], 16)
    version = 0x20000000
    curtime = max(int(time.time()), int(info.get("mediantime", info.get("time", 0))) + 1)

    print(f"Mining height {next_height} off tip {tip[:16]}...", flush=True)
    coinbase_wit, coinbase_no = build_coinbase(next_height, 5_000_000_000, worker)
    rx_bin = os.environ.get("STRATUM_RXHASH_BINARY", str(ROOT.parent / "byze-miner" / "build" / "byze-rxhash"))
    header_prefix = build_block(version, bytes.fromhex(tip), bits, curtime, 0, coinbase_wit, coinbase_no)[:76]
    nonce, pow_hash = mine_block_parallel(rx_bin, header_prefix, target_be, workers=int(os.environ.get("POOL_SMOKE_THREADS", str(os.cpu_count() or 4))))
    block_hex = build_block(version, bytes.fromhex(tip), bits, curtime, nonce, coinbase_wit, coinbase_no).hex()
    print(f"Found nonce={nonce} hash={pow_hash[::-1].hex()}", flush=True)

    signed = rpc("signpoolblock", [block_hex])
    print(f"signpoolblock OK quantum_signed={signed.get('quantum_signed')}", flush=True)
    if not signed.get("quantum_signed"):
        raise RuntimeError("signpoolblock did not attach quantum signatures")

    print("submit-candidate via sidecar...", flush=True)
    sc = sidecar_submit(block_hex)
    print(f"sidecar path={sc.get('path')} result={sc.get('result')!r}", flush=True)
    if sc.get("result") not in (None, ""):
        raise RuntimeError(f"submitblock rejected: {sc.get('result')}")

    block_hash = rpc("getbestblockhash")
    record_found_block(next_height, block_hash, 5_000_000_000, wallet)

    time.sleep(2)
    new_height = int(rpc("getblockchaininfo")["blocks"])
    db_path = os.environ.get("POOL_SQLITE_PATH", str(ROOT / "data" / "pool.db"))
    conn = sqlite3.connect(db_path)
    blocks = conn.execute("SELECT height, block_hash, status FROM found_blocks ORDER BY height DESC LIMIT 3").fetchall()
    print(f"chain height={new_height} found_blocks={blocks}", flush=True)
    if not blocks or int(blocks[0][0]) != next_height:
        raise RuntimeError("pool DB did not record found block")
    print("smoke complete", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
