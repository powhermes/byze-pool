"""
Variable difficulty (vardiff) for Byze stratum.

Goals:
- Keep each worker near STRATUM_VARDIFF_TARGET_SHARES_PER_MIN without runaway difficulty.
- Cap maximum difficulty for low-hashrate mainnet (~1–10 KH/s miners).
- Decay difficulty quickly when share rate drops (miner left, luck spike, disconnect/reconnect).
- Optional pool-wide share budget so many miners do not overwhelm the adapter.
"""
from __future__ import annotations

import math
import time
from dataclasses import dataclass, field
from typing import List, Optional, Tuple


@dataclass
class VardiffConfig:
    enabled: bool = True
    target_spm: float = 8.0
    window_seconds: float = 120.0
    retarget_up_seconds: float = 90.0
    retarget_down_seconds: float = 30.0
    min_diff: float = 256.0
    max_diff: float = 8192.0
    up_factor: float = 1.12
    down_factor: float = 0.82
    up_ratio: float = 1.35  # increase only if spm > target * up_ratio
    down_ratio: float = 0.75  # decrease if spm < target * down_ratio
    idle_decay_seconds: float = 120.0
    idle_decay_factor: float = 0.75
    ema_alpha: float = 0.30
    initial_difficulty: float = 1024.0
    warmstart_median: bool = True
    pool_max_shares_per_min: float = 0.0  # 0 = auto: active * target * 2
    pool_pressure_up: float = 1.10
    pool_pressure_down: float = 0.95


@dataclass
class WorkerVardiffState:
    share_times: List[float] = field(default_factory=list)
    last_share_at: float = 0.0
    last_up_tune: float = 0.0
    last_down_tune: float = 0.0
    last_idle_decay: float = 0.0
    ema_spm: float = 0.0


def _clamp_diff(value: float, cfg: VardiffConfig) -> int:
    v = int(max(cfg.min_diff, min(cfg.max_diff, value)))
    return max(int(cfg.min_diff), v)


def shares_per_minute(share_times: List[float], now: float, window_seconds: float) -> float:
    w = max(1.0, window_seconds)
    recent = [t for t in share_times if now - t <= w]
    return len(recent) / (w / 60.0)


def update_ema_spm(state: WorkerVardiffState, sample_spm: float, alpha: float) -> float:
    if state.ema_spm <= 0:
        state.ema_spm = sample_spm
    else:
        state.ema_spm = (alpha * sample_spm) + ((1.0 - alpha) * state.ema_spm)
    return state.ema_spm


def median_active_difficulty(difficulties: List[float]) -> Optional[float]:
    vals = sorted(int(d) for d in difficulties if d > 0)
    if not vals:
        return None
    mid = len(vals) // 2
    if len(vals) % 2:
        return float(vals[mid])
    return (vals[mid - 1] + vals[mid]) / 2.0


def warmstart_difficulty(
    cfg: VardiffConfig,
    active_difficulties: List[float],
) -> int:
    if cfg.warmstart_median and active_difficulties:
        med = median_active_difficulty(active_difficulties)
        if med is not None:
            # Blend median with initial so new miners are not shocked.
            blended = (med * 0.65) + (cfg.initial_difficulty * 0.35)
            return _clamp_diff(blended, cfg)
    return _clamp_diff(cfg.initial_difficulty, cfg)


def pool_share_budget(cfg: VardiffConfig, active_workers: int) -> float:
    if cfg.pool_max_shares_per_min > 0:
        return cfg.pool_max_shares_per_min
    if active_workers <= 0:
        return 0.0
    return active_workers * cfg.target_spm * 2.0


def pool_pressure_multiplier(
    cfg: VardiffConfig,
    total_spm: float,
    active_workers: int,
) -> float:
    budget = pool_share_budget(cfg, active_workers)
    if budget <= 0 or active_workers <= 0:
        return 1.0
    ratio = total_spm / budget
    if ratio > 1.15:
        return cfg.pool_pressure_up
    if ratio < 0.55:
        return cfg.pool_pressure_down
    return 1.0


def adjust_difficulty(
    current: float,
    state: WorkerVardiffState,
    cfg: VardiffConfig,
    now: float,
    *,
    pool_multiplier: float = 1.0,
    force_idle_decay: bool = False,
) -> Tuple[int, Optional[str]]:
    """
    Return (new_difficulty_int, reason_or_none).
    If reason is None, difficulty unchanged.
    """
    cur = _clamp_diff(current, cfg)
    if not cfg.enabled:
        return cur, None

    sample_spm = shares_per_minute(state.share_times, now, cfg.window_seconds)
    spm = update_ema_spm(state, sample_spm, cfg.ema_alpha)
    target = max(0.1, cfg.target_spm)

    # Idle decay: no accepted share recently → ease difficulty down.
    if force_idle_decay or (
        state.last_share_at > 0 and (now - state.last_share_at) >= cfg.idle_decay_seconds
    ):
        if now - state.last_idle_decay >= cfg.retarget_down_seconds:
            state.last_idle_decay = now
            new = _clamp_diff(cur * cfg.idle_decay_factor * pool_multiplier, cfg)
            if new < cur:
                return new, f"idle_decay spm={spm:.2f}"

    # Down-adjust first (faster retarget when miners leave or share rate falls).
    if spm < target * cfg.down_ratio:
        if now - state.last_down_tune >= cfg.retarget_down_seconds:
            state.last_down_tune = now
            # Move toward target proportionally but damped.
            ratio = max(0.25, spm / target) if target > 0 else 0.5
            factor = max(cfg.down_factor, math.sqrt(ratio))
            new = _clamp_diff(cur * factor * pool_multiplier, cfg)
            if new < cur:
                return new, f"down spm={spm:.2f} target={target:.2f}"

    # Up-adjust slowly when consistently above target.
    if spm > target * cfg.up_ratio:
        if now - state.last_up_tune >= cfg.retarget_up_seconds:
            state.last_up_tune = now
            ratio = min(2.5, spm / target) if target > 0 else 1.0
            factor = min(cfg.up_factor * math.sqrt(ratio), cfg.up_factor * 1.25)
            new = _clamp_diff(cur * factor * pool_multiplier, cfg)
            if new > cur:
                return new, f"up spm={spm:.2f} target={target:.2f}"

    return cur, None


def record_share(state: WorkerVardiffState, now: Optional[float] = None) -> None:
    ts = now if now is not None else time.monotonic()
    state.share_times.append(ts)
    state.last_share_at = ts
