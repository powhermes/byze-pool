"""
SQLite persistence for pool accounting (shares, rounds, blocks, balances, payouts).
"""

from __future__ import annotations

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


class PoolDatabase:
    def __init__(self, path: str, pool_fee_percent: float = 0.0) -> None:
        self.path = path
        self.pool_fee_percent = pool_fee_percent
        parent = os.path.dirname(os.path.abspath(path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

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
