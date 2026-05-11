"""
Consensus RandomX test: pool validator must agree with byze-miner's vendored RandomX (byze-rxhash).

Run from repo (or stratum-adapter) with PYTHONPATH containing this dir:
  cd byze-pool/stratum-adapter && PYTHONPATH=. python3 -m unittest test_rx_consensus -v

Requires a built native binary:
  cmake -S ../../byze-miner -B ../../byze-miner/build && cmake --build ../../byze-miner/build -j$(nproc)

Override path:
  export BYZE_RXHASH_BINARY=/path/to/byze-rxhash
"""

from __future__ import annotations

import os
import unittest
from pathlib import Path

from pow import NativeRxStdioHasher

# Expected hash for BYZE_RANDOMX_KEY_V1, 80-byte header = all-zero, RandomX FLAGS = JIT | FULL_MEM
# Recorded via: byze-miner/build/byze-rxhash --once "$(python3 -c 'print("00"*80)')"
HASH_ALL_ZERO_HEX = (
    "a9549ebd372c1fc59638ffd99f4c91b618e050ef013925fa6c26ffddbf84cba0"
)


def _default_binary() -> Path:
    env_bin = os.environ.get("BYZE_RXHASH_BINARY", "").strip()
    if env_bin:
        return Path(env_bin)
    # .../byze-pool/stratum-adapter/test_rx_consensus.py -> repo root ...
    repo = Path(__file__).resolve().parent.parent.parent
    return repo / "byze-miner" / "build" / "byze-rxhash"


BIN = _default_binary()


@unittest.skipUnless(BIN.is_file() and os.access(BIN, os.X_OK), f"missing executable {BIN}")
class TestRxConsensusGolden(unittest.TestCase):
    startup_timeout_s = float(os.environ.get("BYZE_RXHASH_TEST_STARTUP_TIMEOUT", "600"))

    def test_daemon_zero_header_matches_golden(self) -> None:
        hasher = NativeRxStdioHasher(str(BIN), startup_timeout_s=self.startup_timeout_s)
        try:
            out = hasher.hash_header80(bytes(80), per_hash_timeout_s=120.0)
            self.assertEqual(
                out.hex(),
                HASH_ALL_ZERO_HEX,
                "byze_rxhash mismatch: rebuild byze-rxhash or update GOLDEN_VECTOR in test_rx_consensus.py",
            )
        finally:
            hasher.close()


if __name__ == "__main__":
    unittest.main()
