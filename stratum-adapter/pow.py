"""
RandomX PoW helpers for Byze pool share validation (Bitcoin-style 80-byte header).
Must match byze-miner / daemon consensus key.
"""

from __future__ import annotations

import logging
import os
import select
import shutil
import struct
import subprocess
import threading
import time
from typing import Any, List, Optional, Tuple


def _pick_rx_binary(repo_root: str) -> List[str]:
    """
    Search order for consensus byze-rxhash (same C++ RandomX as byze-miner).
    """
    out: List[str] = []
    envp = os.environ.get("STRATUM_RXHASH_BINARY", "").strip()
    if envp:
        out.append(envp)
    out.append(os.path.join(repo_root, "..", "byze-miner", "build", "byze-rxhash"))
    which = shutil.which("byze-rxhash")
    if which:
        out.append(which)
    return out


def rx_hash_once_via_cli(binary_path: str, header80: bytes, timeout_s: float = 120.0) -> bytes:
    """One-shot hash (slow: full dataset init each call). For tests and tooling only."""
    if len(header80) != 80:
        raise ValueError("header must be 80 bytes")
    try:
        proc = subprocess.run(
            [binary_path, "--once", header80.hex()],
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("byze-rxhash --once timed out") from exc
    if proc.returncode != 0:
        raise RuntimeError(f"byze-rxhash failed rc={proc.returncode} stderr={proc.stderr!r}")
    line = (proc.stdout or "").strip().splitlines()
    if not line:
        raise RuntimeError("byze-rxhash empty stdout")
    hx = line[-1].strip()
    if hx.startswith("ERROR") or len(hx) != 64:
        raise RuntimeError(f"byze-rxhash bad output {hx!r}")
    return bytes.fromhex(hx)


class NativeRxStdioHasher:
    """
    Child process running byze-rxhash in --stdio mode (one dataset init; fast per hash).
    Thread-safe: one request at a time via lock.
    """

    def __init__(self, binary_path: str, startup_timeout_s: float = 600.0, log: Optional[logging.Logger] = None) -> None:
        self._binary = binary_path
        self._log = log
        self._lock = threading.Lock()
        self._proc = subprocess.Popen(
            [binary_path],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
        )
        assert self._proc.stdin and self._proc.stdout

        def drain_stderr() -> None:
            assert self._proc.stderr is not None
            for line in iter(self._proc.stderr.readline, b""):
                if self._log:
                    self._log.debug("byze-rxhash stderr: %s", line.decode("utf-8", errors="replace").rstrip())

        threading.Thread(target=drain_stderr, daemon=True).start()

        ready = self._read_line(self._proc.stdout, deadline=time.monotonic() + startup_timeout_s)
        if ready.strip() != b"READY":
            self._proc.kill()
            raise RuntimeError(f"byze-rxhash did not print READY (got {ready!r}) binary={binary_path!r}")

    @staticmethod
    def _read_line(stream, deadline: float) -> bytes:
        buf = bytearray()
        while time.monotonic() < deadline:
            remaining = max(0.0, deadline - time.monotonic())
            rlist, _, _ = select.select([stream], [], [], min(1.0, remaining))
            if not rlist:
                continue
            chunk = stream.read(1)
            if not chunk:
                break
            buf += chunk
            if buf.endswith(b"\n"):
                return bytes(buf)
        return bytes(buf)

    def hash_header80(self, header80: bytes, per_hash_timeout_s: float = 30.0) -> bytes:
        if len(header80) != 80:
            raise ValueError("header must be 80 bytes")
        with self._lock:
            assert self._proc.stdin and self._proc.stdout
            self._proc.stdin.write(header80.hex().encode("ascii") + b"\n")
            self._proc.stdin.flush()
            out = self._read_line(self._proc.stdout, deadline=time.monotonic() + per_hash_timeout_s)
            if not out.endswith(b"\n"):
                raise RuntimeError(f"byze-rxhash truncated output {out!r}")
            line = out.strip()
            if line.startswith(b"ERROR") or len(line) != 64:
                raise RuntimeError(f"byze-rxhash error line {line!r}")
            try:
                return bytes.fromhex(line.decode("ascii"))
            except ValueError as exc:
                raise RuntimeError(f"byze-rxhash invalid hex {line!r}") from exc

    def close(self) -> None:
        for stream in (self._proc.stdin, self._proc.stdout):
            try:
                if stream is not None:
                    stream.close()
            except Exception:
                pass
        if self._proc.poll() is None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                self._proc.kill()
                self._proc.wait(timeout=5)
        try:
            if self._proc.stderr is not None:
                self._proc.stderr.close()
        except Exception:
            pass


def create_randomx_verifier(
    logger: Optional[logging.Logger],
    repo_root: str,
    startup_timeout_s: float = 600.0,
) -> Tuple[object, str]:
    """
    Prefer native byze-rxhash (consensus with byze-miner). Fall back to PyPI randomx (may mismatch).
    """
    log = logger or logging.getLogger("byze-stratum-adapter")
    for path in _pick_rx_binary(repo_root):
        if not path:
            continue
        ap = os.path.abspath(path)
        if not (os.path.isfile(ap) and os.access(ap, os.X_OK)):
            continue
        try:
            vr = NativeRxStdioHasher(ap, startup_timeout_s=startup_timeout_s, log=log)
        except Exception as exc:
            log.warning("RandomX: failed to start native byze-rxhash %s: %s", ap, exc)
            continue
        log.warning(
            "RandomX: using native consensus hasher byze-rxhash at %s "
            "(stdio daemon; matches byze-miner C++)",
            ap,
        )
        return vr, f"native:{ap}"

    log.warning(
        "RandomX: using PyPI 'randomx' Python binding — may NOT match byze-miner; "
        "build byze-miner (byze-rxhash) and set STRATUM_RXHASH_BINARY or install on PATH"
    )
    return RandomXVerifier(), "python"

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
        self._vm: Optional[Any] = None

    def _ensure(self) -> None:
        if self._vm is not None:
            return
        import randomx  # type: ignore[import-untyped]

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
