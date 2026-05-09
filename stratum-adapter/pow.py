"""
RandomX PoW helpers for Byze pool share validation (Bitcoin-style 80-byte header).
Must match byze-miner / daemon consensus key.
"""

from __future__ import annotations

import struct
import threading
from typing import Optional, Tuple

import randomx

# Same as byze-miner BYZE_RANDOMX_KEY_V1
BYZE_RANDOMX_KEY_V1 = bytes(
    [
        0x48,
        0x45,
        0x52,
        0x4D,
        0x48,
        0x65,
        0x72,
        0x6D,
        0x65,
        0x73,
        0x20,
        0x43,
        0x6F,
        0x69,
        0x6E,
        0x20,
        0x52,
        0x61,
        0x6E,
        0x64,
        0x6F,
        0x58,
        0x20,
        0x4E,
        0x65,
        0x74,
        0x77,
        0x6F,
        0x72,
        0x6B,
        0x00,
    ]
)


def hex_to_bytes_be32(hex_str: str) -> bytes:
    raw = bytes.fromhex(hex_str)
    if len(raw) != 32:
        raise ValueError("expected 32-byte hex hash")
    return raw


def target_le_from_gbt_hex(target_hex: str) -> bytes:
    """GBT target hex (Bitcoin uint256 GetHex) -> little-endian 32 bytes for comparison."""
    be = hex_to_bytes_be32(target_hex)
    return bytes(reversed(be))


def target_be_from_gbt_hex(target_hex: str) -> bytes:
    return hex_to_bytes_be32(target_hex)


def parse_bits_hex(bits_hex: str) -> int:
    return int(bits_hex, 16)


def hash_meets_target_le(hash_le: bytes, target_le: bytes) -> bool:
    if len(hash_le) != 32 or len(target_le) != 32:
        return False
    for i in range(31, -1, -1):
        if hash_le[i] < target_le[i]:
            return True
        if hash_le[i] > target_le[i]:
            return False
    return True


def hash_meets_target_be(hash_le: bytes, target_be: bytes) -> bool:
    if len(hash_le) != 32 or len(target_be) != 32:
        return False
    for i in range(32):
        hb = hash_le[31 - i]
        tb = target_be[i]
        if hb < tb:
            return True
        if hb > tb:
            return False
    return True


def share_targets(network_target_hex: str, stratum_difficulty: float) -> Tuple[bytes, bytes]:
    """
    Pool share target (easier than network): multiply uint256 target by stratum difficulty.
    Returns (target_le, target_be) for the two compare modes used by the native miner.
    """
    mult = int(stratum_difficulty)
    if mult < 1:
        mult = 1
    net_le = target_le_from_gbt_hex(network_target_hex)
    n = int.from_bytes(net_le, "little", signed=False)
    cap = (1 << 256) - 1
    st = min(n * mult, cap)
    le = st.to_bytes(32, "little", signed=False)
    be = st.to_bytes(32, "big", signed=False)
    return le, be


def header_matches_job(header80: bytes, job: dict) -> Tuple[bool, str]:
    if len(header80) != 80:
        return False, "bad_header_len"
    version, prevhash, merkle, curtime, bits, nonce = struct.unpack("<I32s32sIII", header80)
    tpl = job.get("template") or {}
    exp_ver = int(tpl.get("version", 0))
    if version != exp_ver:
        return False, "version_mismatch"
    exp_prev_le = bytes(reversed(hex_to_bytes_be32(str(job.get("previousblockhash", "")))))
    if prevhash != exp_prev_le:
        return False, "prevhash_mismatch"
    exp_bits = parse_bits_hex(str(job.get("bits", "0")))
    if bits != exp_bits:
        return False, "bits_mismatch"
    exp_time = int(job.get("curtime", 0))
    if curtime != exp_time:
        return False, "time_mismatch"
    _ = merkle  # merkle checked implicitly when submitting to sidecar for blocks
    _ = nonce
    return True, "ok"


class RandomXVerifier:
    """Thread-safe RandomX hasher (full dataset, ~2GB)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._vm: Optional[randomx.VM] = None

    def _ensure(self) -> None:
        if self._vm is not None:
            return
        # randomx.RandomX enables JIT via internal get_flags() when available.
        self._vm = randomx.RandomX(BYZE_RANDOMX_KEY_V1, full_mem=True, threads=2)

    def hash_header80(self, header80: bytes) -> bytes:
        if len(header80) != 80:
            raise ValueError("header must be 80 bytes")
        with self._lock:
            self._ensure()
            assert self._vm is not None
            return bytes(self._vm(header80))


def block_header_from_hex(block_hex: str) -> bytes:
    raw = bytes.fromhex(block_hex.strip())
    if len(raw) < 80:
        raise ValueError("block hex too short")
    return raw[:80]
