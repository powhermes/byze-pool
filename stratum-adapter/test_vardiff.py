#!/usr/bin/env python3
"""Unit tests for production vardiff tuning."""
import time
import unittest

from vardiff import (
    VardiffConfig,
    WorkerVardiffState,
    adjust_difficulty,
    median_active_difficulty,
    pool_pressure_multiplier,
    record_share,
    warmstart_difficulty,
)


class VardiffTests(unittest.TestCase):
    def test_caps_max_difficulty(self):
        cfg = VardiffConfig(max_diff=8192, min_diff=256, enabled=True, target_spm=8)
        st = WorkerVardiffState()
        st.ema_spm = 100.0
        now = 1000.0
        for _ in range(20):
            record_share(st, now)
            now += 0.5
        new, reason = adjust_difficulty(7000, st, cfg, now)
        self.assertLessEqual(new, 8192)
        self.assertIsNotNone(reason)

    def test_idle_decay_lowers_diff(self):
        cfg = VardiffConfig(idle_decay_seconds=60, idle_decay_factor=0.75, max_diff=8192)
        st = WorkerVardiffState(last_share_at=100.0)
        new, reason = adjust_difficulty(4096, st, cfg, 200.0, force_idle_decay=True)
        self.assertLess(new, 4096)
        self.assertIn("idle_decay", reason or "")

    def test_down_on_low_spm(self):
        cfg = VardiffConfig(target_spm=8, down_ratio=0.75, down_factor=0.82)
        st = WorkerVardiffState(ema_spm=2.0, last_down_tune=0)
        new, reason = adjust_difficulty(11664, st, cfg, 100.0)
        self.assertLess(new, 11664)
        self.assertIn("down", reason or "")

    def test_warmstart_median(self):
        cfg = VardiffConfig(initial_difficulty=1024, warmstart_median=True, max_diff=8192)
        d = warmstart_difficulty(cfg, [1024, 4096, 8192])
        self.assertGreater(d, 1024)
        self.assertLessEqual(d, 8192)

    def test_median(self):
        self.assertEqual(median_active_difficulty([100, 200, 900]), 200.0)
        self.assertEqual(median_active_difficulty([100, 200]), 150.0)

    def test_pool_pressure_high_load(self):
        cfg = VardiffConfig(target_spm=8, pool_max_shares_per_min=100)
        m = pool_pressure_multiplier(cfg, total_spm=200, active_workers=10)
        self.assertGreater(m, 1.0)


if __name__ == "__main__":
    unittest.main()
