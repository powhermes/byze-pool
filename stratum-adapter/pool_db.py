"""
SQLite persistence for pool accounting (shares, rounds, blocks, balances, payouts).
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Dict, Generator, List, Optional, Tuple


@dataclass
class PoolStats:
    active_round_id: int
    pool_fee_percent: float
    total_shares: int
    total_valid_shares: int
    connected_miners: int


def _env_float(name: str, default: float) -> float:
    value = os.environ.get(name)
    return default if value is None else float(value)


class PoolDatabase:
    def __init__(
        self,
        path: str,
        pool_fee_percent: float = 0.0,
        pool_fee_wallet: str = "",
    ) -> None:
        self.path = path
        self.pool_fee_percent = pool_fee_percent
        self.pool_fee_wallet = (pool_fee_wallet or os.environ.get("POOL_FEE_WALLET", "")).strip()
        # Byze stratum difficulty is a network-target multiplier (see pow.share_targets), not
        # classic "difficulty 1 = 2^32 hashes". Hashrate is calibrated from observed miner H/s.
        ref_diff = _env_float("POOL_HASHRATE_REF_DIFFICULTY", 3456.0)
        if ref_diff <= 0:
            ref_diff = 3456.0
        hashes_per_share = _env_float("POOL_HASHRATE_HASHES_PER_SHARE", 8000.0)
        if os.environ.get("POOL_HASHRATE_MULTIPLIER", "").strip():
            # Legacy override: direct H/s scale per (difficulty_units/sec), not 2^32.
            self.hashrate_scale = _env_float("POOL_HASHRATE_MULTIPLIER", hashes_per_share / ref_diff)
        else:
            self.hashrate_scale = hashes_per_share / ref_diff
        self.hashrate_ref_difficulty = ref_diff
        self.hashrate_hashes_per_share = hashes_per_share
        self.hashrate_buckets_enable = os.environ.get("POOL_HASHRATE_BUCKETS_ENABLE", "0").strip().lower() not in (
            "0",
            "false",
            "no",
        )
        self.block_time_target = _env_float("POOL_BLOCK_TIME_TARGET_SECONDS", 600.0)
        self.coinbase_maturity = int(os.environ.get("POOL_COINBASE_MATURITY", "100"))
        parent = os.path.dirname(os.path.abspath(path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()
        self._init_hashrate_epoch()

    def close(self) -> None:
        self._conn.close()

    @contextmanager
    def _write(self) -> Generator[sqlite3.Cursor, None, None]:
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("BEGIN IMMEDIATE")
            try:
                yield cur
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    def _init_schema(self) -> None:
        cur = self._conn.cursor()
        cur.executescript(
            """
            PRAGMA journal_mode=WAL;
            PRAGMA busy_timeout=10000;
            CREATE TABLE IF NOT EXISTS meta (
              k TEXT PRIMARY KEY,
              v TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS rounds (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              started_at INTEGER NOT NULL,
              ended_at INTEGER,
              block_height INTEGER,
              block_hash TEXT,
              reward_satoshi INTEGER,
              status TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS shares (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              ts INTEGER NOT NULL,
              round_id INTEGER NOT NULL,
              wallet TEXT NOT NULL,
              worker TEXT NOT NULL,
              job_id TEXT NOT NULL,
              height INTEGER,
              nonce INTEGER,
              hash_hex TEXT NOT NULL,
              difficulty_units REAL NOT NULL,
              is_block_candidate INTEGER NOT NULL,
              accepted INTEGER NOT NULL,
              reject_reason TEXT,
              FOREIGN KEY (round_id) REFERENCES rounds(id)
            );
            CREATE INDEX IF NOT EXISTS idx_shares_round ON shares(round_id);
            CREATE INDEX IF NOT EXISTS idx_shares_wallet ON shares(wallet);
            CREATE TABLE IF NOT EXISTS found_blocks (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              round_id INTEGER NOT NULL,
              height INTEGER NOT NULL,
              block_hash TEXT NOT NULL UNIQUE,
              reward_satoshi INTEGER NOT NULL,
              miner_wallet TEXT,
              found_at INTEGER NOT NULL,
              status TEXT NOT NULL,
              confirmations INTEGER NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS idx_blocks_status ON found_blocks(status);
            CREATE TABLE IF NOT EXISTS miner_rewards (
              wallet TEXT PRIMARY KEY,
              immature_satoshi INTEGER NOT NULL DEFAULT 0,
              confirmed_satoshi INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS payouts (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              created_at INTEGER NOT NULL,
              wallet TEXT NOT NULL,
              amount_satoshi INTEGER NOT NULL,
              txid TEXT,
              status TEXT NOT NULL,
              notes TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_payouts_wallet ON payouts(wallet);
            CREATE INDEX IF NOT EXISTS idx_payouts_status ON payouts(status);
            CREATE TABLE IF NOT EXISTS immature_credits (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              block_hash TEXT NOT NULL,
              wallet TEXT NOT NULL,
              amount_satoshi INTEGER NOT NULL,
              cleared INTEGER NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS idx_immature_block ON immature_credits(block_hash);
            CREATE TABLE IF NOT EXISTS fee_credits (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              ts INTEGER NOT NULL,
              round_id INTEGER NOT NULL,
              block_hash TEXT NOT NULL,
              amount_satoshi INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_fee_block ON fee_credits(block_hash);
            CREATE TABLE IF NOT EXISTS hashrate_buckets (
              bucket_ts INTEGER NOT NULL,
              wallet TEXT NOT NULL,
              worker TEXT NOT NULL,
              difficulty_units REAL NOT NULL,
              PRIMARY KEY (bucket_ts, wallet, worker)
            );
            CREATE INDEX IF NOT EXISTS idx_shares_wallet_worker_ts ON shares(wallet, worker, ts);
            """
        )
        self._conn.commit()
        cur.execute("SELECT COUNT(*) AS c FROM rounds")
        if int(cur.fetchone()[0]) == 0:
            now = int(time.time())
            cur.execute(
                "INSERT INTO rounds (started_at, status) VALUES (?, ?)",
                (now, "active"),
            )
            self._conn.commit()

    def get_active_round_id(self) -> int:
        cur = self._conn.cursor()
        cur.execute("SELECT id FROM rounds WHERE status = 'active' ORDER BY id DESC LIMIT 1")
        row = cur.fetchone()
        if not row:
            now = int(time.time())
            with self._write() as w:
                w.execute("INSERT INTO rounds (started_at, status) VALUES (?, ?)", (now, "active"))
                rid = w.execute("SELECT last_insert_rowid()").fetchone()[0]
            return int(rid)
        return int(row[0])

    def insert_share(
        self,
        round_id: int,
        wallet: str,
        worker: str,
        job_id: str,
        height: Optional[int],
        nonce: Optional[int],
        hash_hex: str,
        difficulty_units: float,
        is_block_candidate: bool,
        accepted: bool,
        reject_reason: Optional[str] = None,
    ) -> int:
        ts = int(time.time())
        with self._write() as w:
            w.execute(
                """
                INSERT INTO shares (
                  ts, round_id, wallet, worker, job_id, height, nonce, hash_hex,
                  difficulty_units, is_block_candidate, accepted, reject_reason
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ts,
                    round_id,
                    wallet,
                    worker,
                    job_id,
                    height,
                    nonce,
                    hash_hex,
                    difficulty_units,
                    1 if is_block_candidate else 0,
                    1 if accepted else 0,
                    reject_reason,
                ),
            )
            sid = w.execute("SELECT last_insert_rowid()").fetchone()[0]
        return int(sid)

    def update_share_outcome(
        self,
        share_id: int,
        accepted: bool,
        reject_reason: Optional[str] = None,
    ) -> None:
        with self._write() as w:
            w.execute(
                "UPDATE shares SET accepted = ?, reject_reason = ? WHERE id = ?",
                (1 if accepted else 0, reject_reason, share_id),
            )

    def sum_round_difficulty(self, round_id: int) -> float:
        cur = self._conn.cursor()
        cur.execute(
            "SELECT COALESCE(SUM(difficulty_units), 0) FROM shares WHERE round_id = ? AND accepted = 1",
            (round_id,),
        )
        return float(cur.fetchone()[0])

    def wallet_round_shares(self, round_id: int) -> List[Tuple[str, float]]:
        cur = self._conn.cursor()
        cur.execute(
            """
            SELECT wallet, COALESCE(SUM(difficulty_units), 0) AS s
            FROM shares WHERE round_id = ? AND accepted = 1
            GROUP BY wallet
            """,
            (round_id,),
        )
        return [(str(r[0]), float(r[1])) for r in cur.fetchall()]

    def distribute_prop_round(
        self,
        round_id: int,
        reward_satoshi: int,
        block_height: int,
        block_hash: str,
        finder_wallet: str,
    ) -> None:
        """Close round, credit miners (PROP), record found block as immature."""
        fee = Decimal(str(self.pool_fee_percent)) / Decimal(100)
        pool_cut = int(Decimal(reward_satoshi) * fee)
        distributable = reward_satoshi - pool_cut
        if distributable < 0:
            distributable = 0

        total_units = Decimal(str(self.sum_round_difficulty(round_id)))
        if total_units <= 0:
            total_units = Decimal(1)

        now = int(time.time())
        with self._write() as w:
            w.execute(
                "UPDATE rounds SET ended_at = ?, block_height = ?, block_hash = ?, reward_satoshi = ?, status = ? WHERE id = ?",
                (now, block_height, block_hash, reward_satoshi, "closed", round_id),
            )
            w.execute(
                """
                INSERT INTO found_blocks (
                  round_id, height, block_hash, reward_satoshi, miner_wallet, found_at, status, confirmations
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 0)
                """,
                (round_id, block_height, block_hash, reward_satoshi, finder_wallet, now, "immature"),
            )
            if pool_cut > 0:
                w.execute(
                    "INSERT INTO fee_credits (ts, round_id, block_hash, amount_satoshi) VALUES (?, ?, ?, ?)",
                    (now, round_id, block_hash, pool_cut),
                )
                if self.pool_fee_wallet:
                    w.execute(
                        """
                        INSERT INTO miner_rewards (wallet, immature_satoshi, confirmed_satoshi)
                        VALUES (?, ?, 0)
                        ON CONFLICT(wallet) DO UPDATE SET
                          immature_satoshi = immature_satoshi + excluded.immature_satoshi
                        """,
                        (self.pool_fee_wallet, pool_cut),
                    )
                    w.execute(
                        "INSERT INTO immature_credits (block_hash, wallet, amount_satoshi, cleared) VALUES (?, ?, ?, 0)",
                        (block_hash, self.pool_fee_wallet, pool_cut),
                    )
            rows = self.wallet_round_shares(round_id)
            for wallet, units in rows:
                amt = int(Decimal(distributable) * Decimal(str(units)) / total_units)
                if amt <= 0:
                    continue
                w.execute(
                    """
                    INSERT INTO miner_rewards (wallet, immature_satoshi, confirmed_satoshi)
                    VALUES (?, ?, 0)
                    ON CONFLICT(wallet) DO UPDATE SET
                      immature_satoshi = immature_satoshi + excluded.immature_satoshi
                    """,
                    (wallet, amt),
                )
                w.execute(
                    "INSERT INTO immature_credits (block_hash, wallet, amount_satoshi, cleared) VALUES (?, ?, ?, 0)",
                    (block_hash, wallet, amt),
                )
            w.execute("INSERT INTO rounds (started_at, status) VALUES (?, ?)", (now, "active"))

    def update_block_confirmations(self, block_hash: str, confirmations: int, status: str) -> None:
        with self._write() as w:
            w.execute(
                "UPDATE found_blocks SET confirmations = ?, status = ? WHERE block_hash = ?",
                (confirmations, status, block_hash),
            )

    def apply_maturity_credit(self, block_hash: str) -> None:
        """Move immature rewards recorded for this block hash to confirmed balances."""
        cur = self._conn.cursor()
        cur.execute(
            "SELECT id, wallet, amount_satoshi FROM immature_credits WHERE block_hash = ? AND cleared = 0",
            (block_hash,),
        )
        rows = cur.fetchall()
        if not rows:
            return
        with self._write() as w:
            for cid, wallet, amt in rows:
                w.execute(
                    """
                    UPDATE miner_rewards SET
                      immature_satoshi = immature_satoshi - ?,
                      confirmed_satoshi = confirmed_satoshi + ?
                    WHERE wallet = ?
                    """,
                    (amt, amt, wallet),
                )
                w.execute("UPDATE immature_credits SET cleared = 1 WHERE id = ?", (cid,))

    def reverse_block_credits(self, block_hash: str) -> None:
        """
        Reorg/orphan safety: reverse any credits associated with this block_hash.

        - If an immature credit is not cleared yet: subtract from immature_satoshi.
        - If it was cleared (already matured): subtract from confirmed_satoshi.
        - Marks the credit rows as cleared=1 to make the reversal idempotent.
        """
        cur = self._conn.cursor()
        cur.execute(
            "SELECT id, wallet, amount_satoshi, cleared FROM immature_credits WHERE block_hash = ?",
            (block_hash,),
        )
        rows = cur.fetchall()
        if not rows:
            return
        with self._write() as w:
            for cid, wallet, amt, cleared in rows:
                if int(cleared) == 0:
                    w.execute(
                        "UPDATE miner_rewards SET immature_satoshi = immature_satoshi - ? WHERE wallet = ?",
                        (amt, wallet),
                    )
                else:
                    w.execute(
                        "UPDATE miner_rewards SET confirmed_satoshi = confirmed_satoshi - ? WHERE wallet = ?",
                        (amt, wallet),
                    )
                w.execute("UPDATE immature_credits SET cleared = 1 WHERE id = ?", (cid,))

    def reserve_payout(self, wallet: str, amount_satoshi: int, notes: str = "") -> int:
        """
        Atomically reserve funds for payout by decreasing confirmed balance and
        creating a payouts row with status 'requested'.
        """
        if amount_satoshi <= 0:
            raise ValueError("amount_satoshi must be > 0")
        now = int(time.time())
        with self._write() as w:
            row = w.execute(
                "SELECT confirmed_satoshi FROM miner_rewards WHERE wallet = ?",
                (wallet,),
            ).fetchone()
            have = int(row[0]) if row else 0
            if have < amount_satoshi:
                raise ValueError("insufficient confirmed balance")
            w.execute(
                "UPDATE miner_rewards SET confirmed_satoshi = confirmed_satoshi - ? WHERE wallet = ?",
                (amount_satoshi, wallet),
            )
            w.execute(
                """
                INSERT INTO payouts (created_at, wallet, amount_satoshi, txid, status, notes)
                VALUES (?, ?, ?, NULL, 'requested', ?)
                """,
                (now, wallet, amount_satoshi, notes),
            )
            return int(w.execute("SELECT last_insert_rowid()").fetchone()[0])

    def mark_payout_sent(self, payout_id: int, txid: str) -> None:
        with self._write() as w:
            w.execute(
                "UPDATE payouts SET txid = ?, status = 'sent' WHERE id = ?",
                (txid, payout_id),
            )

    def has_pending_payout_requests(self) -> bool:
        cur = self._conn.cursor()
        cur.execute("SELECT 1 FROM payouts WHERE status = 'requested' LIMIT 1")
        return cur.fetchone() is not None

    def recent_payout_plan_sent(self, plan_fingerprint: str, within_seconds: int) -> bool:
        if within_seconds <= 0:
            return False
        cur = self._conn.cursor()
        since = int(time.time()) - within_seconds
        cur.execute(
            """
            SELECT 1 FROM payouts
            WHERE status = 'sent' AND txid IS NOT NULL AND created_at >= ?
              AND notes LIKE ?
            LIMIT 1
            """,
            (since, f"%fp:{plan_fingerprint}%"),
        )
        return cur.fetchone() is not None

    def record_payout_batch(
        self,
        plan_fingerprint: str,
        txid: str,
        total_satoshi: int,
        payout_count: int,
    ) -> None:
        now = int(time.time())
        self.meta_set("pool.payout.last_txid", txid)
        self.meta_set("pool.payout.last_sent_at", str(now))
        self.meta_set("pool.payout.last_plan_fingerprint", plan_fingerprint)
        self.meta_set(
            "pool.payout.last_batch",
            json.dumps(
                {
                    "txid": txid,
                    "sent_at": now,
                    "total_satoshi": total_satoshi,
                    "payout_count": payout_count,
                    "plan_fingerprint": plan_fingerprint,
                }
            ),
        )

    def mark_payout_failed(self, payout_id: int, reason: str = "") -> None:
        """
        Mark a payout as failed and restore reserved funds to confirmed balance.
        Idempotent: only restores if status was 'requested'.
        """
        cur = self._conn.cursor()
        cur.execute("SELECT wallet, amount_satoshi, status FROM payouts WHERE id = ?", (payout_id,))
        row = cur.fetchone()
        if not row:
            return
        wallet = str(row[0])
        amt = int(row[1])
        status = str(row[2])
        if status != "requested":
            with self._write() as w:
                w.execute("UPDATE payouts SET status = 'failed', notes = ? WHERE id = ?", (reason, payout_id))
            return
        with self._write() as w:
            w.execute(
                "UPDATE miner_rewards SET confirmed_satoshi = confirmed_satoshi + ? WHERE wallet = ?",
                (amt, wallet),
            )
            w.execute("UPDATE payouts SET status = 'failed', notes = ? WHERE id = ?", (reason, payout_id))

    def list_immature_blocks(self) -> List[sqlite3.Row]:
        cur = self._conn.cursor()
        cur.execute(
            "SELECT * FROM found_blocks WHERE status = 'immature' ORDER BY height ASC"
        )
        return list(cur.fetchall())

    def get_stats_snapshot(self, connected_miners: int) -> Dict[str, Any]:
        cur = self._conn.cursor()
        rid = self.get_active_round_id()
        cur.execute("SELECT COUNT(*) FROM shares")
        total_shares = int(cur.fetchone()[0])
        cur.execute("SELECT COUNT(*) FROM shares WHERE accepted = 1")
        valid = int(cur.fetchone()[0])
        cur.execute("SELECT COUNT(*) FROM found_blocks")
        blocks = int(cur.fetchone()[0])
        return {
            "active_round_id": rid,
            "pool_fee_percent": self.pool_fee_percent,
            "total_shares_recorded": total_shares,
            "total_accepted_shares": valid,
            "blocks_found": blocks,
            "connected_miners": connected_miners,
        }

    def miner_summary(self, wallet: str) -> Dict[str, Any]:
        cur = self._conn.cursor()
        cur.execute(
            """
            SELECT COALESCE(SUM(difficulty_units), 0), COUNT(*)
            FROM shares WHERE wallet = ? AND accepted = 1
            """,
            (wallet,),
        )
        du, n = cur.fetchone()
        cur.execute(
            "SELECT immature_satoshi, confirmed_satoshi FROM miner_rewards WHERE wallet = ?",
            (wallet,),
        )
        row = cur.fetchone()
        imm = int(row[0]) if row else 0
        conf = int(row[1]) if row else 0
        return {
            "wallet": wallet,
            "accepted_shares": int(n),
            "difficulty_units_total": float(du),
            "immature_satoshi": imm,
            "confirmed_satoshi": conf,
        }

    def list_blocks(self, limit: int = 50, offset: int = 0) -> List[Dict[str, Any]]:
        cur = self._conn.cursor()
        cur.execute(
            "SELECT * FROM found_blocks ORDER BY height DESC LIMIT ? OFFSET ?",
            (limit, offset),
        )
        return [dict(r) for r in cur.fetchall()]

    def list_payouts(self, limit: int = 50, offset: int = 0) -> List[Dict[str, Any]]:
        cur = self._conn.cursor()
        cur.execute("SELECT * FROM payouts ORDER BY id DESC LIMIT ? OFFSET ?", (limit, offset))
        return [dict(r) for r in cur.fetchall()]

    def record_payout_request(self, wallet: str, amount_satoshi: int, notes: str = "") -> int:
        # Backwards-compatible alias. Prefer reserve_payout which also debits confirmed balance.
        return self.reserve_payout(wallet, amount_satoshi, notes=notes)

    def confirm_payout(self, payout_id: int, txid: str) -> None:
        self.mark_payout_sent(payout_id, txid)

    def meta_get(self, key: str, default: str = "") -> str:
        cur = self._conn.cursor()
        cur.execute("SELECT v FROM meta WHERE k = ?", (key,))
        row = cur.fetchone()
        return str(row[0]) if row else default

    def meta_set(self, key: str, value: str) -> None:
        with self._write() as w:
            w.execute(
                "INSERT INTO meta (k, v) VALUES (?, ?) ON CONFLICT(k) DO UPDATE SET v = excluded.v",
                (key, value),
            )

    def _init_hashrate_epoch(self) -> None:
        """Optional epoch: only count shares after stats_since for hashrate windows."""
        env_since = os.environ.get("POOL_HASHRATE_STATS_SINCE", "").strip()
        if env_since:
            self.meta_set("pool.hashrate.stats_since", str(int(env_since)))

    def hashrate_stats_since(self) -> int:
        raw = os.environ.get("POOL_HASHRATE_STATS_SINCE", "").strip()
        if raw:
            try:
                return int(raw)
            except ValueError:
                pass
        meta = self.meta_get("pool.hashrate.stats_since", "0").strip()
        try:
            return int(meta) if meta else 0
        except ValueError:
            return 0

    def reset_hashrate_metrics(self, epoch_ts: Optional[int] = None) -> Dict[str, Any]:
        """Drop legacy bucket aggregates and start hashrate windows from epoch (shares kept for PROP)."""
        epoch = int(epoch_ts or time.time())
        with self._write() as w:
            w.execute("DELETE FROM hashrate_buckets")
            deleted = w.execute("SELECT changes()").fetchone()[0]
        self.meta_set("pool.hashrate.stats_since", str(epoch))
        self.meta_set("pool.hashrate.model", "byze_stratum_difficulty_v2")
        return {"stats_since": epoch, "buckets_deleted": int(deleted)}

    def hashrate_buckets_summary(self) -> Dict[str, Any]:
        cur = self._conn.cursor()
        cur.execute("SELECT COUNT(*), COALESCE(SUM(difficulty_units), 0) FROM hashrate_buckets")
        row = cur.fetchone()
        return {"rows": int(row[0]), "difficulty_units_sum": float(row[1])}

    def record_hashrate_bucket(self, wallet: str, worker: str, difficulty_units: float, ts: Optional[int] = None) -> None:
        if not self.hashrate_buckets_enable or not wallet or difficulty_units <= 0:
            return
        bucket_ts = int((ts or int(time.time())) // 60 * 60)
        with self._write() as w:
            w.execute(
                """
                INSERT INTO hashrate_buckets (bucket_ts, wallet, worker, difficulty_units)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(bucket_ts, wallet, worker) DO UPDATE SET
                  difficulty_units = difficulty_units + excluded.difficulty_units
                """,
                (bucket_ts, wallet, worker or "default", difficulty_units),
            )

    def _sum_accepted_difficulty_in_window(self, window_seconds: int) -> Tuple[float, int, int]:
        """Sum difficulty units, share count, and effective window seconds (respects stats_since epoch)."""
        now = int(time.time())
        since = now - window_seconds
        epoch = self.hashrate_stats_since()
        effective_since = max(since, epoch) if epoch > 0 else since
        effective_window = max(0, now - effective_since)
        cur = self._conn.cursor()
        cur.execute(
            """
            SELECT COALESCE(SUM(difficulty_units), 0), COUNT(*)
            FROM shares WHERE accepted = 1 AND ts >= ?
            """,
            (effective_since,),
        )
        row = cur.fetchone()
        return float(row[0]), int(row[1]), int(effective_window)

    def _min_effective_window_seconds(self, window_seconds: int) -> int:
        """Avoid spikes right after epoch reset or sparse windows."""
        if window_seconds <= 60:
            return 15
        if window_seconds <= 3600:
            return 300
        return 1800

    def pool_hashrate_hs(self, window_seconds: int) -> float:
        """
        Estimate pool H/s from accepted shares.

        Each share at pool difficulty D represents ~ (hashes_per_share * D / ref_D) hashes.
        Uses effective window length when stats_since is newer than the requested window.
        """
        if window_seconds <= 0:
            return 0.0
        units, _count, effective_window = self._sum_accepted_difficulty_in_window(window_seconds)
        min_eff = self._min_effective_window_seconds(window_seconds)
        if units <= 0 or effective_window < min_eff:
            return 0.0
        return (units / float(effective_window)) * self.hashrate_scale

    def pool_hashrate_window_detail(self, window_seconds: int) -> Dict[str, Any]:
        units, shares, effective_window = self._sum_accepted_difficulty_in_window(window_seconds)
        min_eff = self._min_effective_window_seconds(window_seconds)
        hps = self.pool_hashrate_hs(window_seconds)
        return {
            "window_seconds": window_seconds,
            "effective_seconds": effective_window,
            "min_effective_seconds": min_eff,
            "ready": effective_window >= min_eff and shares > 0,
            "shares": shares,
            "difficulty_units": units,
            "hashrate_hs": round(hps, 2),
        }

    def update_luck_meta(self, network_difficulty: Optional[float] = None) -> Dict[str, Any]:
        cur = self._conn.cursor()
        window_blocks = int(os.environ.get("POOL_LUCK_WINDOW_BLOCKS", "50"))
        cur.execute("SELECT COUNT(*) FROM found_blocks WHERE status IN ('immature', 'confirmed')")
        blocks_found = int(cur.fetchone()[0])
        cur.execute(
            """
            SELECT COALESCE(SUM(difficulty_units), 0)
            FROM shares WHERE accepted = 1 AND ts >= ?
            """,
            (int(time.time()) - 86400 * 7,),
        )
        pool_work_7d = float(cur.fetchone()[0])
        luck_percent = 100.0
        if network_difficulty and network_difficulty > 0 and pool_work_7d > 0:
            # Expected blocks ~ pool_work / network_difficulty (share-diff units vs chain diff).
            expected = pool_work_7d / float(network_difficulty)
            if expected > 0:
                luck_percent = round((blocks_found / expected) * 100.0, 2)
        payload = {
            "window_blocks": window_blocks,
            "blocks_found": blocks_found,
            "percent": luck_percent,
            "updated_at": int(time.time()),
        }
        self.meta_set("pool.luck.percent", str(luck_percent))
        self.meta_set("pool.luck.updated_at", str(payload["updated_at"]))
        return payload

    def get_extended_stats(
        self,
        connected_miners: int,
        live_workers: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        base = self.get_stats_snapshot(connected_miners)
        cur = self._conn.cursor()
        rid = int(base["active_round_id"])
        cur.execute(
            "SELECT COALESCE(SUM(difficulty_units), 0), COUNT(*) FROM shares WHERE round_id = ? AND accepted = 1",
            (rid,),
        )
        round_units, round_shares = cur.fetchone()
        cur.execute("SELECT COUNT(*) FROM found_blocks WHERE status = 'immature'")
        immature_blocks = int(cur.fetchone()[0])
        cur.execute(
            "SELECT height, block_hash, found_at, status FROM found_blocks ORDER BY height DESC LIMIT 1"
        )
        last = cur.fetchone()
        cur.execute("SELECT COALESCE(SUM(amount_satoshi), 0) FROM fee_credits")
        fee_total = int(cur.fetchone()[0])
        luck = {
            "percent": float(self.meta_get("pool.luck.percent", "100") or "100"),
            "updated_at": int(self.meta_get("pool.luck.updated_at", "0") or "0"),
        }
        hashrate = {
            "1m": round(self.pool_hashrate_hs(60), 2),
            "1h": round(self.pool_hashrate_hs(3600), 2),
            "24h": round(self.pool_hashrate_hs(86400), 2),
        }
        epoch = self.hashrate_stats_since()
        base.update(
            {
                "scheme": "PROP",
                "pool_fee_wallet": self.pool_fee_wallet,
                "hashrate": hashrate,
                "hashrate_model": {
                    "method": "byze_stratum_difficulty",
                    "ref_difficulty": self.hashrate_ref_difficulty,
                    "hashes_per_share_at_ref": self.hashrate_hashes_per_share,
                    "scale_hps_per_difficulty_per_sec": self.hashrate_scale,
                    "stats_since": epoch if epoch > 0 else None,
                    "buckets_enabled": self.hashrate_buckets_enable,
                    "windows": {
                        "1m": self.pool_hashrate_window_detail(60),
                        "1h": self.pool_hashrate_window_detail(3600),
                        "24h": self.pool_hashrate_window_detail(86400),
                    },
                },
                "luck": luck,
                "round": {
                    "id": rid,
                    "accepted_shares": int(round_shares),
                    "difficulty_units": float(round_units),
                },
                "blocks": {
                    "immature": immature_blocks,
                    "last_height": int(last[0]) if last else None,
                    "last_hash": str(last[1]) if last else None,
                    "last_at": int(last[2]) if last else None,
                    "last_status": str(last[3]) if last else None,
                },
                "fee_credits_total_satoshi": fee_total,
                "live_workers": live_workers or [],
            }
        )
        return base

    def miner_workers(self, wallet: str) -> List[Dict[str, Any]]:
        cur = self._conn.cursor()
        cur.execute(
            """
            SELECT worker,
                   COALESCE(SUM(difficulty_units), 0) AS units,
                   COUNT(*) AS shares,
                   MAX(ts) AS last_ts
            FROM shares
            WHERE wallet = ? AND accepted = 1
            GROUP BY worker
            ORDER BY units DESC
            """,
            (wallet,),
        )
        return [
            {
                "worker": str(r[0]),
                "difficulty_units": float(r[1]),
                "accepted_shares": int(r[2]),
                "last_share_at": int(r[3]),
            }
            for r in cur.fetchall()
        ]

    def list_top_miners(self, window_seconds: int = 86400, limit: int = 50) -> List[Dict[str, Any]]:
        since = int(time.time()) - window_seconds
        cur = self._conn.cursor()
        cur.execute(
            """
            SELECT wallet,
                   COALESCE(SUM(difficulty_units), 0) AS units,
                   COUNT(*) AS shares
            FROM shares
            WHERE accepted = 1 AND ts >= ?
            GROUP BY wallet
            ORDER BY units DESC
            LIMIT ?
            """,
            (since, limit),
        )
        return [
            {"wallet": str(r[0]), "difficulty_units": float(r[1]), "accepted_shares": int(r[2])}
            for r in cur.fetchall()
        ]

    def active_round_detail(self) -> Dict[str, Any]:
        rid = self.get_active_round_id()
        cur = self._conn.cursor()
        cur.execute("SELECT * FROM rounds WHERE id = ?", (rid,))
        row = cur.fetchone()
        wallets = [
            {"wallet": w, "difficulty_units": u, "share_percent": 0.0}
            for w, u in self.wallet_round_shares(rid)
        ]
        total = sum(x["difficulty_units"] for x in wallets) or 1.0
        for item in wallets:
            item["share_percent"] = round(100.0 * item["difficulty_units"] / total, 4)
        return {"round": dict(row) if row else {"id": rid}, "wallets": wallets}

    def list_rounds(self, limit: int = 50, offset: int = 0) -> List[Dict[str, Any]]:
        cur = self._conn.cursor()
        cur.execute(
            "SELECT * FROM rounds ORDER BY id DESC LIMIT ? OFFSET ?",
            (limit, offset),
        )
        return [dict(r) for r in cur.fetchall()]

    def list_payouts_for_wallet(self, wallet: str, limit: int = 50, offset: int = 0) -> List[Dict[str, Any]]:
        cur = self._conn.cursor()
        cur.execute(
            "SELECT * FROM payouts WHERE wallet = ? ORDER BY id DESC LIMIT ? OFFSET ?",
            (wallet, limit, offset),
        )
        return [dict(r) for r in cur.fetchall()]

    def miner_estimate(
        self,
        wallet: str,
        min_payout_satoshi: int,
        estimated_block_reward: int = 0,
    ) -> Dict[str, Any]:
        summary = self.miner_summary(wallet)
        rid = self.get_active_round_id()
        wallets = dict(self.wallet_round_shares(rid))
        wallet_units = float(wallets.get(wallet, 0.0))
        total_units = float(self.sum_round_difficulty(rid)) or 1.0
        fee = Decimal(str(self.pool_fee_percent)) / Decimal(100)
        distributable = int(Decimal(estimated_block_reward) * (Decimal(1) - fee)) if estimated_block_reward else 0
        est_block_credit = (
            int(Decimal(distributable) * Decimal(str(wallet_units)) / Decimal(str(total_units)))
            if distributable > 0 and wallet_units > 0
            else 0
        )
        cur = self._conn.cursor()
        cur.execute(
            "SELECT block_hash, amount_satoshi FROM immature_credits WHERE wallet = ? AND cleared = 0",
            (wallet,),
        )
        pending_blocks = [{"block_hash": str(r[0]), "amount_satoshi": int(r[1])} for r in cur.fetchall()]
        confirmed = int(summary["confirmed_satoshi"])
        eta_payout_seconds: Optional[int] = None
        if confirmed >= min_payout_satoshi:
            eta_payout_seconds = 0
        maturity_eta = int(self.coinbase_maturity * self.block_time_target)
        return {
            **summary,
            "pending_immature_blocks": pending_blocks,
            "estimated_next_block_credit_satoshi": est_block_credit,
            "round_share_percent": round(100.0 * wallet_units / total_units, 4),
            "min_payout_satoshi": min_payout_satoshi,
            "eta_confirm_seconds": maturity_eta,
            "eta_payout_seconds": eta_payout_seconds,
            "next_payout_amount_satoshi": confirmed if confirmed >= min_payout_satoshi else None,
        }

    def admin_summary(self) -> Dict[str, Any]:
        cur = self._conn.cursor()
        cur.execute("SELECT COALESCE(SUM(amount_satoshi), 0) FROM fee_credits")
        fee_ledger = int(cur.fetchone()[0])
        cur.execute("SELECT COUNT(*) FROM payouts WHERE status = 'requested'")
        pending_payouts = int(cur.fetchone()[0])
        cur.execute("SELECT COALESCE(SUM(amount_satoshi), 0) FROM payouts WHERE status = 'requested'")
        pending_sats = int(cur.fetchone()[0])
        fee_wallet_bal = {"immature_satoshi": 0, "confirmed_satoshi": 0}
        if self.pool_fee_wallet:
            cur.execute(
                "SELECT immature_satoshi, confirmed_satoshi FROM miner_rewards WHERE wallet = ?",
                (self.pool_fee_wallet,),
            )
            row = cur.fetchone()
            if row:
                fee_wallet_bal = {"immature_satoshi": int(row[0]), "confirmed_satoshi": int(row[1])}
        return {
            "fee_credits_ledger_satoshi": fee_ledger,
            "fee_wallet": self.pool_fee_wallet,
            "fee_wallet_balances": fee_wallet_bal,
            "pending_payouts": pending_payouts,
            "pending_payout_satoshi": pending_sats,
            "pool_fee_percent": self.pool_fee_percent,
        }

    def reconcile(self) -> Dict[str, Any]:
        cur = self._conn.cursor()
        cur.execute("SELECT COALESCE(SUM(amount_satoshi), 0) FROM immature_credits WHERE cleared = 0")
        immature_credits_sum = int(cur.fetchone()[0])
        cur.execute("SELECT COALESCE(SUM(immature_satoshi), 0) FROM miner_rewards")
        immature_bal_sum = int(cur.fetchone()[0])
        cur.execute("SELECT COALESCE(SUM(amount_satoshi), 0) FROM fee_credits")
        fee_ledger = int(cur.fetchone()[0])
        issues: List[str] = []
        if immature_credits_sum != immature_bal_sum:
            issues.append(
                f"immature mismatch: credits={immature_credits_sum} balances={immature_bal_sum}"
            )
        if self.pool_fee_wallet:
            cur.execute(
                "SELECT immature_satoshi FROM miner_rewards WHERE wallet = ?",
                (self.pool_fee_wallet,),
            )
            row = cur.fetchone()
            fee_imm = int(row[0]) if row else 0
            if fee_imm < fee_ledger:
                issues.append(f"fee wallet immature {fee_imm} < fee ledger {fee_ledger}")
        return {
            "ok": len(issues) == 0,
            "issues": issues,
            "immature_credits_sum": immature_credits_sum,
            "immature_balances_sum": immature_bal_sum,
            "fee_credits_ledger_satoshi": fee_ledger,
        }

    def list_fee_credits(self, limit: int = 100, offset: int = 0) -> List[Dict[str, Any]]:
        cur = self._conn.cursor()
        cur.execute(
            "SELECT * FROM fee_credits ORDER BY id DESC LIMIT ? OFFSET ?",
            (limit, offset),
        )
        return [dict(r) for r in cur.fetchall()]

    def plan_payouts(self, min_confirmed_satoshi: int, max_payouts: int) -> List[Dict[str, Any]]:
        cur = self._conn.cursor()
        cur.execute(
            """
            SELECT wallet, confirmed_satoshi
            FROM miner_rewards
            WHERE confirmed_satoshi >= ? AND wallet != ?
            ORDER BY confirmed_satoshi DESC
            LIMIT ?
            """,
            (min_confirmed_satoshi, self.pool_fee_wallet or "", max_payouts),
        )
        return [
            {"wallet": str(r[0]), "amount_satoshi": int(r[1])}
            for r in cur.fetchall()
        ]
