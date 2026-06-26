#!/usr/bin/env python3
import asyncio
import json
import logging
import os
import secrets
import struct
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

import httpx

from api_app import create_api_app, pool_broadcast_loop
from pool_db import PoolDatabase
from vardiff import (
    VardiffConfig,
    WorkerVardiffState,
    adjust_difficulty,
    pool_pressure_multiplier,
    record_share,
    shares_per_minute,
    warmstart_difficulty,
)
from pow import (
    block_header_from_hex,
    create_randomx_verifier,
    hash_meets_target_be,
    hash_meets_target_le,
    header_matches_job,
    share_targets,
    target_be_from_gbt_hex,
    target_le_from_gbt_hex,
)


def env_str(name: str, default: str) -> str:
    return os.environ.get(name, default)


def env_int(name: str, default: int) -> int:
    value = os.environ.get(name)
    if value is None:
        return default
    return int(value)


def env_float(name: str, default: float) -> float:
    value = os.environ.get(name)
    if value is None:
        return default
    return float(value)


@dataclass
class ClientState:
    extranonce1: str
    subscribed: bool = False
    authorized: bool = False
    worker: str = ""
    wallet: str = ""
    ip: str = ""
    connected_at: float = 0.0
    window_started_at: float = 0.0
    msg_count_in_window: int = 0
    stratum_difficulty: float = 1024.0
    vardiff: WorkerVardiffState = field(default_factory=WorkerVardiffState)


class ByzeStratumAdapter:
    """
    Lightweight Stratum-like adapter for non-standard Byze mining flow.
    This intentionally avoids Bitcoin SHA256 assumptions and delegates block
    final acceptance to the Byze signing sidecar.
    """

    def __init__(self, db: Optional[PoolDatabase] = None) -> None:
        logging.basicConfig(
            level=getattr(logging, env_str("STRATUM_LOG_LEVEL", "INFO").upper(), logging.INFO),
            format="%(asctime)s %(levelname)s [stratum] %(message)s",
        )
        self.logger = logging.getLogger("byze-stratum-adapter")

        self.bind_host = env_str("STRATUM_BIND_HOST", "0.0.0.0")
        self.bind_port = env_int("STRATUM_PORT", 3333)
        self.max_clients = env_int("STRATUM_MAX_CLIENTS", 500)
        self.max_connections_per_ip = env_int("STRATUM_MAX_CONNECTIONS_PER_IP", 20)
        self.max_workers_per_wallet = env_int("STRATUM_MAX_WORKERS_PER_WALLET", 20)
        self.max_submit_len = env_int("STRATUM_MAX_SUBMIT_LEN", 4_000_000)
        self.job_refresh_seconds = env_float("STRATUM_JOB_REFRESH_SECONDS", 15.0)
        # Keep old job ids long enough for in-flight mining.submit (miner may lag ~1 job refresh).
        self.job_grace_seconds = env_float("STRATUM_JOB_GRACE_SECONDS", max(120.0, self.job_refresh_seconds * 8))
        self.read_timeout_seconds = env_float("STRATUM_READ_TIMEOUT_SECONDS", 30.0)
        # After mining.authorize, native miners may stay silent for a long time while
        # hashing; the subscribe/handshake timeout must not apply to that idle period.
        # 0 = wait indefinitely for the next line (mining.submit, etc.).
        self.authorized_read_timeout_seconds = env_float("STRATUM_AUTHORIZED_READ_TIMEOUT_SECONDS", 0.0)
        self.handshake_timeout_seconds = env_float("STRATUM_HANDSHAKE_TIMEOUT_SECONDS", 20.0)
        self.max_messages_per_window = env_int("STRATUM_MAX_MESSAGES_PER_WINDOW", 30)
        self.message_window_seconds = env_float("STRATUM_MESSAGE_WINDOW_SECONDS", 1.0)
        self.initial_share_difficulty = env_float("STRATUM_FIXED_SHARE_DIFFICULTY", 1024.0)
        self.socket_read_limit = env_int("STRATUM_SOCKET_READ_LIMIT", 16384)
        self.vardiff_cfg = VardiffConfig(
            enabled=env_str("STRATUM_VARDIFF_ENABLE", "1").strip().lower() not in ("0", "false", "no"),
            target_spm=env_float("STRATUM_VARDIFF_TARGET_SHARES_PER_MIN", 8.0),
            window_seconds=env_float("STRATUM_VARDIFF_WINDOW_SECONDS", 120.0),
            retarget_up_seconds=env_float("STRATUM_VARDIFF_RETARGET_UP_SECONDS", 90.0),
            retarget_down_seconds=env_float("STRATUM_VARDIFF_RETARGET_DOWN_SECONDS", 30.0),
            min_diff=max(1.0, env_float("STRATUM_VARDIFF_MIN", 256.0)),
            max_diff=max(256.0, env_float("STRATUM_VARDIFF_MAX", 8192.0)),
            up_factor=env_float("STRATUM_VARDIFF_UP_FACTOR", 1.12),
            down_factor=env_float("STRATUM_VARDIFF_DOWN_FACTOR", 0.82),
            up_ratio=env_float("STRATUM_VARDIFF_UP_RATIO", 1.35),
            down_ratio=env_float("STRATUM_VARDIFF_DOWN_RATIO", 0.75),
            idle_decay_seconds=env_float("STRATUM_VARDIFF_IDLE_DECAY_SECONDS", 120.0),
            idle_decay_factor=env_float("STRATUM_VARDIFF_IDLE_DECAY_FACTOR", 0.75),
            ema_alpha=env_float("STRATUM_VARDIFF_EMA_ALPHA", 0.30),
            initial_difficulty=self.initial_share_difficulty,
            warmstart_median=env_str("STRATUM_VARDIFF_WARMSTART_MEDIAN", "1").strip().lower()
            not in ("0", "false", "no"),
            pool_max_shares_per_min=env_float("STRATUM_POOL_MAX_SHARES_PER_MIN", 0.0),
            pool_pressure_up=env_float("STRATUM_POOL_PRESSURE_UP_FACTOR", 1.10),
            pool_pressure_down=env_float("STRATUM_POOL_PRESSURE_DOWN_FACTOR", 0.95),
        )
        self.vardiff_maintenance_seconds = env_float("STRATUM_VARDIFF_MAINTENANCE_SECONDS", 30.0)
        self.debug_share_validation = env_str("STRATUM_DEBUG_SHARE_VALIDATION", "0").strip().lower() in (
            "1",
            "true",
            "yes",
            "on",
        )
        self.log_submit_block_hex = env_str("STRATUM_LOG_SUBMIT_BLOCK_HEX", "0").strip().lower() in (
            "1",
            "true",
            "yes",
            "on",
        )

        self.sidecar_url = env_str("SIDEcar_URL", "").strip() or env_str(
            "SIDECAR_URL", f"http://127.0.0.1:{env_int('SIDECAR_PORT', 8085)}"
        )
        self.sidecar_api_key = env_str("SIDECAR_API_KEY", "")
        self.byze_rpc_url = env_str("BYZE_RPC_URL", "http://127.0.0.1:8332")
        self.byze_rpc_user = env_str("BYZE_RPC_USER", "")
        self.byze_rpc_password = env_str("BYZE_RPC_PASSWORD", "")
        self.byze_rpc_timeout = env_float("BYZE_RPC_TIMEOUT_SECONDS", 10.0)

        pool_fee = env_float("POOL_FEE_PERCENT", 0.0)
        pool_fee_wallet = env_str("POOL_FEE_WALLET", "")
        repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
        default_db = os.path.join(repo_root, "data", "pool.db")
        db_path = env_str("POOL_SQLITE_PATH", default_db)
        self.db = (
            db
            if db is not None
            else PoolDatabase(db_path, pool_fee_percent=pool_fee, pool_fee_wallet=pool_fee_wallet)
        )
        self.event_hub: Optional[Any] = None
        self.repo_root = repo_root
        rx_timeout = env_float("STRATUM_RXHASH_STARTUP_TIMEOUT", 600.0)
        self.rx, self.rx_backend = create_randomx_verifier(self.logger, repo_root, startup_timeout_s=rx_timeout)
        self.pool_fee_percent = pool_fee
        self.coinbase_maturity = env_int("POOL_COINBASE_MATURITY", 100)
        self.api_bind = env_str("POOL_API_BIND", "127.0.0.1")
        self.api_port = env_int("POOL_API_PORT", 8086)
        self.enable_pool_api = env_str("POOL_API_ENABLE", "1").strip() not in ("0", "false", "no")
        self._executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="rx")

        self.clients: Dict[asyncio.StreamWriter, ClientState] = {}
        self.current_job: Dict[str, Any] = {}
        self.jobs_by_id: Dict[str, Dict[str, Any]] = {}
        self.job_counter = 0
        self.ip_connections: Dict[str, int] = {}
        self.wallet_workers: Dict[str, int] = {}
        self.coinbase_script_hex: str = ""

    def _inject_coinbase_script(self, template: Dict[str, Any]) -> None:
        if self.coinbase_script_hex:
            template["coinbasescript"] = self.coinbase_script_hex

    async def ensure_coinbase_script(self) -> None:
        """Resolve POOL_COINBASE_SCRIPT_HEX or scriptPubKey for POOL_COINBASE_ADDRESS."""
        if self.coinbase_script_hex:
            return
        direct = env_str("POOL_COINBASE_SCRIPT_HEX", "").strip().lower()
        if direct:
            self.coinbase_script_hex = direct
            self.logger.info("coinbase script from POOL_COINBASE_SCRIPT_HEX (%d bytes)", len(direct) // 2)
            return
        addr = env_str("POOL_COINBASE_ADDRESS", "").strip()
        if not addr:
            self.logger.warning(
                "POOL_COINBASE_ADDRESS unset; miners use legacy OP_1 coinbase "
                "(rewards do not land in poolwallet — payouts cannot spend)"
            )
            return
        wallet = env_str("BYZE_RPC_WALLET", "poolwallet")
        url = self.byze_rpc_url.rstrip("/")
        async with httpx.AsyncClient(timeout=self.byze_rpc_timeout) as client:
            resp = await client.post(
                f"{url}/wallet/{wallet}",
                auth=(self.byze_rpc_user, self.byze_rpc_password),
                json={"jsonrpc": "1.0", "id": 1, "method": "getaddressinfo", "params": [addr]},
            )
        resp.raise_for_status()
        data = resp.json()
        err = data.get("error")
        if err:
            raise RuntimeError(f"getaddressinfo({addr}) failed: {err}")
        info = data.get("result") or {}
        spk = str(info.get("scriptPubKey") or "").strip().lower()
        if not spk:
            raise RuntimeError(f"getaddressinfo({addr}) returned no scriptPubKey")
        if not info.get("ismine"):
            raise RuntimeError(f"POOL_COINBASE_ADDRESS {addr} is not owned by wallet {wallet}")
        desc = str(info.get("desc") or "")
        if desc.startswith(("tr(", "rawtr(")):
            self.logger.warning(
                "POOL_COINBASE_ADDRESS uses %s descriptor; prefer quantum_program/bech32m receive address",
                desc.split("(")[0],
            )
        self.coinbase_script_hex = spk
        self.logger.info("coinbase pays to %s script=%s...", addr, spk[:16])

    async def _notify_share_accepted(self, state: ClientState, difficulty_units: float) -> None:
        try:
            self.db.record_hashrate_bucket(state.wallet, state.worker, difficulty_units)
        except Exception as exc:
            self.logger.debug("hashrate bucket failed: %s", exc)
        hub = self.event_hub
        if hub is None:
            return
        try:
            await hub.publish(
                {
                    "type": "miner.stats",
                    "wallet": state.wallet,
                    "worker": state.worker,
                    "difficulty_units": difficulty_units,
                }
            )
        except Exception:
            pass

    async def _notify_block_found(self, block_hash: str, height: int, reward: int, wallet: str) -> None:
        hub = self.event_hub
        if hub is None:
            return
        try:
            await hub.publish(
                {
                    "type": "pool.block",
                    "data": {
                        "block_hash": block_hash,
                        "height": height,
                        "reward_satoshi": reward,
                        "miner_wallet": wallet,
                    },
                }
            )
        except Exception:
            pass

    def _active_authorized_states(self) -> List[ClientState]:
        return [st for st in self.clients.values() if st.authorized and st.wallet]

    def _pool_vardiff_pressure(self) -> float:
        states = self._active_authorized_states()
        if not states:
            return 1.0
        now = time.monotonic()
        total_spm = sum(
            shares_per_minute(st.vardiff.share_times, now, self.vardiff_cfg.window_seconds) for st in states
        )
        return pool_pressure_multiplier(self.vardiff_cfg, total_spm, len(states))

    async def _apply_vardiff(self, writer: asyncio.StreamWriter, state: ClientState, *, force_idle: bool = False) -> None:
        if not self.vardiff_cfg.enabled:
            return
        now = time.monotonic()
        pressure = self._pool_vardiff_pressure()
        new_i, reason = adjust_difficulty(
            state.stratum_difficulty,
            state.vardiff,
            self.vardiff_cfg,
            now,
            pool_multiplier=pressure,
            force_idle_decay=force_idle,
        )
        old_i = int(state.stratum_difficulty)
        if reason and new_i != old_i:
            state.stratum_difficulty = float(new_i)
            self.logger.info(
                "vardiff peer=%s wallet=%s worker=%s %s difficulty %s -> %s pressure=%.3f",
                state.ip,
                state.wallet,
                state.worker,
                reason,
                old_i,
                new_i,
                pressure,
            )
            try:
                await self.send_json(
                    writer,
                    {"id": None, "method": "mining.set_difficulty", "params": [state.stratum_difficulty]},
                )
            except Exception as exc:
                self.logger.warning("vardiff set_difficulty failed: %s", exc)

    async def maybe_adjust_vardiff(self, writer: asyncio.StreamWriter, state: ClientState) -> None:
        await self._apply_vardiff(writer, state)

    async def vardiff_maintenance_loop(self) -> None:
        """Periodic idle decay + pool pressure for connected miners."""
        interval = max(5.0, self.vardiff_maintenance_seconds)
        while True:
            await asyncio.sleep(interval)
            if not self.vardiff_cfg.enabled:
                continue
            for writer, state in list(self.clients.items()):
                if not state.authorized:
                    continue
                try:
                    await self._apply_vardiff(writer, state, force_idle=False)
                except Exception as exc:
                    self.logger.debug("vardiff maintenance skip peer=%s: %s", state.ip, exc)

    @staticmethod
    def _peer_ip(peer: Any) -> str:
        if isinstance(peer, tuple) and peer:
            return str(peer[0])
        return "unknown"

    @staticmethod
    def _wallet_from_worker(worker: str) -> str:
        value = worker.strip()
        if not value:
            return "unknown"
        return value.split(".", 1)[0]

    def _allow_message(self, state: ClientState) -> bool:
        now = time.monotonic()
        if now - state.window_started_at > self.message_window_seconds:
            state.window_started_at = now
            state.msg_count_in_window = 0
        state.msg_count_in_window += 1
        return state.msg_count_in_window <= self.max_messages_per_window

    def _track_ip_connect(self, ip: str) -> bool:
        next_count = self.ip_connections.get(ip, 0) + 1
        if next_count > self.max_connections_per_ip:
            return False
        self.ip_connections[ip] = next_count
        return True

    def _track_ip_disconnect(self, ip: str) -> None:
        count = self.ip_connections.get(ip, 0)
        if count <= 1:
            self.ip_connections.pop(ip, None)
            return
        self.ip_connections[ip] = count - 1

    def _track_wallet_authorize(self, wallet: str) -> bool:
        next_count = self.wallet_workers.get(wallet, 0) + 1
        if next_count > self.max_workers_per_wallet:
            return False
        self.wallet_workers[wallet] = next_count
        return True

    def _track_wallet_disconnect(self, wallet: str) -> None:
        if not wallet:
            return
        count = self.wallet_workers.get(wallet, 0)
        if count <= 1:
            self.wallet_workers.pop(wallet, None)
            return
        self.wallet_workers[wallet] = count - 1

    async def call_byze_rpc(self, method: str, params: Optional[list[Any]] = None) -> Dict[str, Any]:
        payload = {"jsonrpc": "1.0", "id": "byze-stratum-adapter", "method": method, "params": params or []}
        async with httpx.AsyncClient(timeout=self.byze_rpc_timeout) as client:
            resp = await client.post(self.byze_rpc_url, auth=(self.byze_rpc_user, self.byze_rpc_password), json=payload)
        resp.raise_for_status()
        data = resp.json()
        return data

    async def refresh_job(self) -> None:
        # Pull a fresh GBT snapshot for miners; custom miners can map this into
        # their own RandomX nonce-search loop.
        try:
            data = await self.call_byze_rpc("getblocktemplate", [{"rules": ["segwit"]}])
            result = data.get("result", {})
            self.job_counter += 1
            template = dict(result)
            # Miners build coinbase-only (empty) blocks, so the coinbase must claim
            # exactly the block subsidy. GBT's coinbasevalue = subsidy + mempool fees;
            # if we pass that through while the block omits the fee-paying txs, the node
            # rejects every block with "bad-cb-amount, coinbase pays too much" and the
            # chain stalls (height 10202 incident, 2026-06-26). Clamp to subsidy and drop
            # the transaction list. Halving-safe: subsidy = coinbasevalue - sum(tx fees).
            try:
                full_value = int(result.get("coinbasevalue") or 0)
                fee_total = sum(int(t.get("fee") or 0) for t in (result.get("transactions") or []))
                subsidy = full_value - fee_total
                if subsidy > 0:
                    template["coinbasevalue"] = subsidy
                template["transactions"] = []
            except Exception as exc:
                self.logger.warning("coinbase subsidy clamp failed; using raw template: %s", exc)
            self._inject_coinbase_script(template)
            self.current_job = {
                "job_id": f"job-{self.job_counter}",
                "height": result.get("height"),
                "previousblockhash": result.get("previousblockhash"),
                "bits": result.get("bits"),
                "curtime": result.get("curtime"),
                "target": result.get("target"),
                "template": template,
                "created_at": int(time.time()),
            }
        except Exception as exc:
            # Isolated seed nodes (private validation) may not satisfy getblocktemplate's
            # "is not connected" guard. Fall back to a minimal job derived from chain RPC.
            self.logger.warning("getblocktemplate failed; using fallback job: %s", exc)
            chain = await self.call_byze_rpc("getblockchaininfo")
            chain_info = chain.get("result", {}) if isinstance(chain, dict) else {}
            blocks = int(chain_info.get("blocks") or 0)
            height = blocks + 1
            best = await self.call_byze_rpc("getbestblockhash")
            prev_hash = str(best.get("result") or "")

            bits = str(chain_info.get("bits") or "")
            target = str(chain_info.get("target") or "")
            base_time = int(chain_info.get("mediantime") or chain_info.get("time") or int(time.time()))
            curtime = base_time + 1

            # Version is stable for this relaunch; use a sensible default matching byze-miner smoke scripts.
            template_version = 0x20000000
            coinbasevalue = 5_000_000_000  # 50 BYZ

            self.job_counter += 1
            fallback_template: Dict[str, Any] = {
                "version": template_version,
                "coinbasevalue": coinbasevalue,
                "height": height,
                "mintime": curtime,
                "rules": ["segwit"],
            }
            self._inject_coinbase_script(fallback_template)
            self.current_job = {
                "job_id": f"job-{self.job_counter}",
                "height": height,
                "previousblockhash": prev_hash,
                "bits": bits,
                "curtime": curtime,
                "target": target,
                "template": fallback_template,
                "created_at": int(time.time()),
            }
        # Cache jobs by id for a short grace window so late submits can still validate.
        jid = str(self.current_job.get("job_id") or "")
        if jid:
            self.jobs_by_id[jid] = dict(self.current_job)
        # Prune expired jobs.
        try:
            now = int(time.time())
            keep_after = now - int(max(1.0, self.job_grace_seconds))
            drop: list[str] = []
            for k, j in self.jobs_by_id.items():
                try:
                    if int(j.get("created_at") or 0) < keep_after:
                        drop.append(k)
                except Exception:
                    drop.append(k)
            for k in drop:
                self.jobs_by_id.pop(k, None)
        except Exception:
            pass

    async def submit_candidate_to_sidecar(self, block_hex: str) -> Dict[str, Any]:
        headers = {"Content-Type": "application/json"}
        if self.sidecar_api_key:
            headers["X-Pool-Api-Key"] = self.sidecar_api_key
        async with httpx.AsyncClient(timeout=self.byze_rpc_timeout) as client:
            resp = await client.post(
                f"{self.sidecar_url}/submit-candidate",
                headers=headers,
                json={"block_hex": block_hex},
            )
        if resp.status_code >= 400:
            err_summary = resp.text
            try:
                body = resp.json()
                detail = body.get("detail")
                if isinstance(detail, dict):
                    rpc_err = detail.get("rpc_error")
                    if isinstance(rpc_err, dict):
                        err_summary = json.dumps(
                            {"http_status": resp.status_code, "rpc_error": rpc_err},
                            default=str,
                        )
                    else:
                        err_summary = json.dumps(detail, default=str)
                elif isinstance(detail, str):
                    err_summary = detail
            except (json.JSONDecodeError, TypeError, ValueError):
                pass
            self.logger.warning(
                "sidecar-submit-http-error http_status=%s detail=%s",
                resp.status_code,
                err_summary[:4000],
            )
            return {"ok": False, "status": resp.status_code, "error": err_summary}
        return {"ok": True, "status": resp.status_code, "result": resp.json()}

    async def send_json(self, writer: asyncio.StreamWriter, payload: Dict[str, Any]) -> None:
        writer.write((json.dumps(payload) + "\n").encode("utf-8"))
        await writer.drain()

    async def reject_and_close(self, writer: asyncio.StreamWriter, reason: str) -> None:
        try:
            await self.send_json(writer, {"id": None, "result": None, "error": reason})
        except Exception:
            pass
        writer.close()
        await writer.wait_closed()

    async def broadcast_notify(self) -> None:
        if not self.current_job:
            return
        msg = {
            "id": None,
            "method": "mining.notify",
            "params": [self.current_job["job_id"], self.current_job, True],
        }
        dead = []
        for writer, st in self.clients.items():
            if not st.authorized:
                continue
            try:
                await self.send_json(
                    writer,
                    {"id": None, "method": "mining.set_difficulty", "params": [st.stratum_difficulty]},
                )
                await self.send_json(writer, msg)
            except Exception:
                dead.append(writer)
        for writer in dead:
            self.clients.pop(writer, None)

    async def job_loop(self) -> None:
        while True:
            try:
                await self.refresh_job()
                await self.broadcast_notify()
            except Exception as exc:
                self.logger.error("job refresh failed: %s", exc)
            await asyncio.sleep(self.job_refresh_seconds)

    async def _rx_hash_header(self, header80: bytes) -> bytes:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._executor, self.rx.hash_header80, header80)

    async def handle_submit(self, params: list[Any], state: ClientState) -> Dict[str, Any]:
        # Custom lightweight submit schema:
        # [worker_name, full_block_hex, job_id?]
        if len(params) < 2:
            return {"ok": False, "error": "invalid submit params, expected [worker_name, full_block_hex]"}
        block_hex = str(params[1])
        if len(block_hex) > self.max_submit_len:
            return {"ok": False, "error": "block_hex too large"}
        try:
            header = block_header_from_hex(block_hex)
        except Exception as exc:
            return {"ok": False, "error": f"invalid block hex: {exc}"}

        submit_job_id = ""
        if len(params) >= 3:
            submit_job_id = str(params[2] or "").strip()

        nonce = int(struct.unpack_from("<I", header, 76)[0])
        self.logger.warning(
            "mining.submit header80=%s submit_job_id=%s nonce=%s block_hex_len=%s "
            "backend=%s peer=%s worker=%s wallet=%s",
            header.hex(),
            submit_job_id or "-",
            nonce,
            len(block_hex),
            self.rx_backend,
            state.ip,
            state.worker,
            state.wallet,
        )
        if self.log_submit_block_hex:
            self.logger.info("mining.submit block_hex=%s", block_hex)

        job = self.current_job
        if submit_job_id:
            cached = self.jobs_by_id.get(submit_job_id)
            if not cached:
                return {"ok": False, "error": f"stale job: unknown job_id {submit_job_id}"}
            job = cached
        if not job:
            return {"ok": False, "error": "no active job"}

        sd = float(state.stratum_difficulty)
        ok_hdr, hdr_reason = header_matches_job(header, job)
        if not ok_hdr:
            self.logger.warning(
                "mining.submit stale_or_bad_header header80=%s reason=%s job_id=%s submit_job_id=%s peer=%s",
                header.hex(),
                hdr_reason,
                str(job.get("job_id", "")),
                submit_job_id or "-",
                state.ip,
            )
            self.db.insert_share(
                self.db.get_active_round_id(),
                state.wallet,
                state.worker,
                str(job.get("job_id", "")),
                int(job.get("height") or 0),
                struct.unpack_from("<I", header, 76)[0],
                "0" * 64,
                sd,
                False,
                False,
                f"stale_or_bad_header:{hdr_reason}",
            )
            return {"ok": False, "error": f"stale job: {hdr_reason}"}

        target_hex = str(job.get("target") or "")
        if not target_hex:
            return {"ok": False, "error": "job missing target"}

        try:
            rxh = await self._rx_hash_header(header)
        except Exception as exc:
            self.logger.error("randomx hash failed: %s", exc)
            return {"ok": False, "error": "randomx internal error"}

        hhex = rxh.hex()
        net_le = target_le_from_gbt_hex(target_hex)
        net_be = target_be_from_gbt_hex(target_hex)
        share_le, share_be = share_targets(target_hex, sd)

        # Two-tier checks (must match byze-miner):
        # 1) RandomX hash <= share_target  -> accepted pool share
        # 2) RandomX hash <= network_target -> full block candidate (forward to sidecar)
        hit_share = hash_meets_target_le(rxh, share_le) or hash_meets_target_be(rxh, share_be)
        hit_block = hash_meets_target_le(rxh, net_le) or hash_meets_target_be(rxh, net_be)

        round_id = self.db.get_active_round_id()
        job_id = str(job.get("job_id", ""))
        height = int(job.get("height") or 0)

        if not hit_share:
            if self.debug_share_validation:
                try:
                    h_le = int.from_bytes(rxh, "little", signed=False)
                    h_be = int.from_bytes(rxh, "big", signed=False)
                    share_le_i = int.from_bytes(share_le, "little", signed=False)
                    share_be_i = int.from_bytes(share_be, "big", signed=False)
                    net_le_i = int.from_bytes(net_le, "little", signed=False)
                    net_be_i = int.from_bytes(net_be, "big", signed=False)
                    self.logger.warning(
                        "lowdiff debug peer=%s wallet=%s worker=%s job_id=%s height=%s nonce=%s backend=%s "
                        "sd=%s header80=%s "
                        "hash=%s hash_rev=%s "
                        "share_le=%s share_be=%s net_target=%s "
                        "cmp_le(h<=share_le)=%s cmp_be(h<=share_be)=%s "
                        "cmp_le(h<=net_le)=%s cmp_be(h<=net_be)=%s "
                        "ints h_le=%s share_le=%s net_le=%s h_be=%s share_be=%s net_be=%s",
                        state.ip,
                        state.wallet,
                        state.worker,
                        job_id,
                        height,
                        nonce,
                        self.rx_backend,
                        sd,
                        header.hex(),
                        hhex,
                        bytes(reversed(rxh)).hex(),
                        share_le.hex(),
                        share_be.hex(),
                        target_hex,
                        h_le <= share_le_i,
                        h_be <= share_be_i,
                        h_le <= net_le_i,
                        h_be <= net_be_i,
                        h_le,
                        share_le_i,
                        net_le_i,
                        h_be,
                        share_be_i,
                        net_be_i,
                    )
                except Exception as exc:
                    self.logger.warning("lowdiff debug failed: %s", exc)
            self.db.insert_share(
                round_id,
                state.wallet,
                state.worker,
                job_id,
                height,
                nonce,
                hhex,
                sd,
                False,
                False,
                "below_share_target",
            )
            return {"ok": False, "error": "low difficulty share"}

        if not hit_block:
            self.logger.info(
                "share-target-hit peer=%s wallet=%s worker=%s job_id=%s height=%s nonce=%s hash=%s",
                state.ip,
                state.wallet,
                state.worker,
                job_id,
                height,
                nonce,
                hhex,
            )
            self.db.insert_share(
                round_id,
                state.wallet,
                state.worker,
                job_id,
                height,
                nonce,
                hhex,
                sd,
                False,
                True,
                None,
            )
            await self._notify_share_accepted(state, sd)
            return {
                "ok": True,
                "status": None,
                "path": None,
                "submit_result": None,
                "error": None,
                "share": True,
            }

        self.logger.warning(
            "network-target-hit peer=%s wallet=%s worker=%s job_id=%s height=%s nonce=%s hash=%s",
            state.ip,
            state.wallet,
            state.worker,
            job_id,
            height,
            nonce,
            hhex,
        )
        block_share_id = self.db.insert_share(
            round_id,
            state.wallet,
            state.worker,
            job_id,
            height,
            nonce,
            hhex,
            sd,
            True,
            False,
            "awaiting_sidecar",
        )
        self.logger.warning(
            "forwarding-to-sidecar share_id=%s peer=%s wallet=%s worker=%s job_id=%s height=%s block_hex_len=%s",
            block_share_id,
            state.ip,
            state.wallet,
            state.worker,
            job_id,
            height,
            len(block_hex),
        )

        res = await self.submit_candidate_to_sidecar(block_hex)
        self.logger.warning(
            "sidecar-submit-result share_id=%s ok=%s http_status=%s path=%s submit_result=%s err=%s",
            block_share_id,
            bool(res.get("ok")),
            res.get("status"),
            (res.get("result") or {}).get("path") if isinstance(res.get("result"), dict) else None,
            (res.get("result") or {}).get("result") if isinstance(res.get("result"), dict) else None,
            res.get("error"),
        )
        if not res.get("ok"):
            self.db.update_share_outcome(
                block_share_id,
                accepted=False,
                reject_reason=str(res.get("error", "sidecar_error")),
            )
            return {**res, "ok": False}

        payload = res.get("result", {})
        submit_result = payload.get("result")
        accepted = submit_result in (None, "")
        if not accepted:
            self.db.update_share_outcome(
                block_share_id,
                accepted=False,
                reject_reason=f"submitblock rejected: {submit_result}",
            )
            return {
                "ok": False,
                "status": res.get("status"),
                "path": payload.get("path"),
                "submit_result": submit_result,
                "error": f"submitblock rejected: {submit_result}",
            }

        block_hash = ""
        try:
            tip = await self.call_byze_rpc("getbestblockhash", [])
            block_hash = str(tip.get("result") or "")
        except Exception as exc:
            self.logger.warning("getbestblockhash failed after submit: %s", exc)

        tpl = job.get("template") or {}
        reward = int(tpl.get("coinbasevalue") or 0)

        self.db.update_share_outcome(block_share_id, accepted=True, reject_reason=None)
        await self._notify_share_accepted(state, sd)
        try:
            self.db.distribute_prop_round(
                round_id,
                reward,
                height,
                block_hash or "unknown",
                state.wallet,
            )
            await self._notify_block_found(block_hash or "unknown", height, reward, state.wallet)
        except Exception as exc:
            self.logger.error("PROP distribution failed: %s", exc)

        self.logger.warning(
            "found-block-recorded round_id=%s height=%s block_hash=%s reward_satoshi=%s finder_wallet=%s share_id=%s",
            round_id,
            height,
            block_hash or "unknown",
            reward,
            state.wallet,
            block_share_id,
        )

        return {
            "ok": True,
            "status": res.get("status"),
            "path": payload.get("path"),
            "submit_result": submit_result,
            "error": None,
            "block_hash": block_hash,
            "share": False,
        }

    async def handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        peer = writer.get_extra_info("peername")
        ip = self._peer_ip(peer)

        if len(self.clients) >= self.max_clients:
            self.logger.warning("reject client %s: max clients reached (%s)", peer, self.max_clients)
            await self.reject_and_close(writer, "server at max client capacity")
            return
        if not self._track_ip_connect(ip):
            self.logger.warning("reject client %s: per-ip limit reached (%s)", peer, self.max_connections_per_ip)
            await self.reject_and_close(writer, "per-ip connection limit reached")
            return

        state = ClientState(
            extranonce1=secrets.token_hex(4),
            ip=ip,
            connected_at=time.monotonic(),
            window_started_at=time.monotonic(),
            stratum_difficulty=float(self.initial_share_difficulty),
        )
        self.clients[writer] = state
        self.logger.info("client connected: peer=%s active=%d ip_active=%d", peer, len(self.clients), self.ip_connections.get(ip, 0))
        try:
            while True:
                timeout = (
                    self.authorized_read_timeout_seconds
                    if state.authorized
                    else self.read_timeout_seconds
                )
                try:
                    if timeout and timeout > 0:
                        raw = await asyncio.wait_for(reader.readline(), timeout=timeout)
                    else:
                        raw = await reader.readline()
                except asyncio.TimeoutError:
                    self.logger.warning(
                        "client read timeout: peer=%s authorized=%s timeout=%s",
                        peer,
                        state.authorized,
                        timeout if timeout and timeout > 0 else "disabled",
                    )
                    break

                if not raw:
                    break
                if len(raw) >= self.socket_read_limit:
                    self.logger.warning("oversized message from peer=%s len=%d", peer, len(raw))
                    break
                if not self._allow_message(state):
                    self.logger.warning("rate-limited peer=%s max=%d/%.1fs", peer, self.max_messages_per_window, self.message_window_seconds)
                    break

                try:
                    req = json.loads(raw.decode("utf-8").strip())
                except Exception:
                    self.logger.warning("invalid json from peer=%s", peer)
                    await self.send_json(writer, {"id": None, "result": None, "error": "invalid json"})
                    continue

                if state.connected_at and (not state.subscribed) and (time.monotonic() - state.connected_at > self.handshake_timeout_seconds):
                    self.logger.warning("handshake timeout for peer=%s", peer)
                    break

                req_id = req.get("id")
                method = req.get("method")
                params = req.get("params", [])

                if method == "mining.subscribe":
                    state.subscribed = True
                    result = [[["mining.notify", state.extranonce1]], state.extranonce1, 4]
                    resp = {"id": req_id, "result": result, "error": None}
                elif method == "mining.authorize":
                    if not state.subscribed:
                        resp = {"id": req_id, "result": False, "error": "subscribe required before authorize"}
                    else:
                        worker = str(params[0]) if params else "unknown"
                        wallet = self._wallet_from_worker(worker)
                        if not self._track_wallet_authorize(wallet):
                            self.logger.warning("wallet limit reject: peer=%s wallet=%s", peer, wallet)
                            resp = {"id": req_id, "result": False, "error": "wallet worker limit reached"}
                        else:
                            state.authorized = True
                            state.worker = worker
                            state.wallet = wallet
                            active_diffs = [
                                st.stratum_difficulty
                                for w, st in self.clients.items()
                                if w is not writer and st.authorized and st.wallet
                            ]
                            state.stratum_difficulty = float(
                                warmstart_difficulty(self.vardiff_cfg, active_diffs)
                            )
                            resp = {"id": req_id, "result": True, "error": None}
                            await self.send_json(
                                writer,
                                {"id": None, "method": "mining.set_difficulty", "params": [state.stratum_difficulty]},
                            )
                            if self.current_job:
                                notify = {
                                    "id": None,
                                    "method": "mining.notify",
                                    "params": [self.current_job["job_id"], self.current_job, True],
                                }
                                await self.send_json(writer, notify)
                elif method == "login":
                    login_params = params if isinstance(params, dict) else {}
                    worker = str(login_params.get("login", "unknown"))
                    wallet = self._wallet_from_worker(worker)

                    if not self._track_wallet_authorize(wallet):
                        self.logger.warning("wallet limit reject: peer=%s wallet=%s", peer, wallet)
                        resp = {"id": req_id, "result": None, "error": "wallet worker limit reached"}
                    else:
                        state.subscribed = True
                        state.authorized = True
                        state.worker = worker
                        state.wallet = wallet

                        job = {
                            "job_id": self.current_job.get("job_id", "job-0"),
                            "height": self.current_job.get("height"),
                            "target": "ffffffff",
                            "algo": "rx/0",
                            "blob": json.dumps(self.current_job, separators=(",", ":"), sort_keys=True).encode("utf-8").hex(),
                        }

                        self.logger.info("xmrig login accepted: peer=%s wallet=%s worker=%s", peer, wallet, worker)

                        resp = {
                            "id": req_id,
                            "result": {
                                "id": state.extranonce1,
                                "job": job,
                                "status": "OK",
                            },
                            "error": None,
                        }

                elif method == "mining.get_job":
                    resp = {"id": req_id, "result": self.current_job, "error": None}
                elif method == "mining.submit":
                    if not state.authorized:
                        resp = {"id": req_id, "result": False, "error": "authorize required"}
                    else:
                        submit_res = await self.handle_submit(params, state)
                        ok = submit_res.get("ok", False)
                        worker_name = str(params[0]) if params else state.worker
                        if ok:
                            now_m = time.monotonic()
                            record_share(state.vardiff, now_m)
                            keep = self.vardiff_cfg.window_seconds * 3
                            state.vardiff.share_times = [
                                t for t in state.vardiff.share_times if now_m - t <= keep
                            ]
                            await self.maybe_adjust_vardiff(writer, state)
                            if submit_res.get("share"):
                                self.logger.info(
                                    "share accepted: peer=%s wallet=%s worker=%s",
                                    peer,
                                    state.wallet,
                                    worker_name,
                                )
                            else:
                                self.logger.warning(
                                    "found-block-stratum-ok peer=%s wallet=%s worker=%s path=%s block_hash=%s",
                                    peer,
                                    state.wallet,
                                    worker_name,
                                    submit_res.get("path"),
                                    submit_res.get("block_hash") or "",
                                )
                        else:
                            self.logger.warning(
                                "candidate rejected: peer=%s wallet=%s worker=%s reason=%s path=%s submit_result=%s",
                                peer,
                                state.wallet,
                                worker_name,
                                submit_res.get("error"),
                                submit_res.get("path"),
                                submit_res.get("submit_result"),
                            )
                        resp = {"id": req_id, "result": ok, "error": None if ok else submit_res.get("error")}
                else:
                    resp = {"id": req_id, "result": None, "error": f"unsupported method: {method}"}

                await self.send_json(writer, resp)
        except Exception as exc:
            self.logger.error("client error peer=%s: %s", peer, exc)
        finally:
            self.clients.pop(writer, None)
            self._track_ip_disconnect(state.ip)
            if state.wallet:
                self._track_wallet_disconnect(state.wallet)
            writer.close()
            await writer.wait_closed()
            self.logger.info("client disconnected: peer=%s active=%d", peer, len(self.clients))

    async def maturity_loop(self) -> None:
        poll = env_float("POOL_MATURITY_POLL_SECONDS", 60.0)
        while True:
            await asyncio.sleep(poll)
            rows = self.db.list_immature_blocks()
            for row in rows:
                bh = str(row["block_hash"])
                if bh in ("unknown", "", "0" * 64):
                    continue
                try:
                    hdr = await self.call_byze_rpc("getblockheader", [bh])
                except Exception as exc:
                    self.logger.warning("maturity poll failed for %s: %s", bh, exc)
                    # network/RPC failure is not proof of orphan; keep as immature.
                    continue
                if hdr.get("error"):
                    # If daemon no longer knows this block, treat as orphan and reverse credits.
                    self.db.update_block_confirmations(bh, 0, "orphan")
                    try:
                        self.db.reverse_block_credits(bh)
                    except Exception as exc:
                        self.logger.error("reverse credits failed for orphan %s: %s", bh, exc)
                    continue
                res = hdr.get("result") or {}
                if not res:
                    self.db.update_block_confirmations(bh, 0, "orphan")
                    try:
                        self.db.reverse_block_credits(bh)
                    except Exception as exc:
                        self.logger.error("reverse credits failed for orphan %s: %s", bh, exc)
                    continue
                try:
                    conf = int(res.get("confirmations", 0))
                except (TypeError, ValueError):
                    conf = 0
                if conf < 0:
                    # Negative confirmations indicates an orphaned block in bitcoind-style RPC.
                    self.db.update_block_confirmations(bh, conf, "orphan")
                    try:
                        self.db.reverse_block_credits(bh)
                    except Exception as exc:
                        self.logger.error("reverse credits failed for orphan %s: %s", bh, exc)
                    continue
                if conf >= self.coinbase_maturity:
                    try:
                        self.db.apply_maturity_credit(bh)
                        self.db.update_block_confirmations(bh, conf, "confirmed")
                        self.logger.info("block matured: %s conf=%s", bh, conf)
                        if self.event_hub is not None:
                            try:
                                await self.event_hub.publish(
                                    {"type": "pool.maturity", "data": {"block_hash": bh, "confirmations": conf}}
                                )
                            except Exception:
                                pass
                    except Exception as exc:
                        self.logger.error("apply maturity failed %s: %s", bh, exc)
                else:
                    self.db.update_block_confirmations(bh, conf, "immature")

    async def run(self) -> None:
        try:
            await self.ensure_coinbase_script()
        except Exception as exc:
            self.logger.error("coinbase script resolution failed (continuing): %s", exc)
        try:
            await self.refresh_job()
        except Exception as exc:
            # Stability-first boot: keep service alive even if daemon RPC is
            # temporarily unavailable during startup.
            self.logger.error("initial job refresh failed (continuing in retry mode): %s", exc)
        asyncio.create_task(self.job_loop())
        asyncio.create_task(self.maturity_loop())
        asyncio.create_task(self.vardiff_maintenance_loop())
        stratum_server = await asyncio.start_server(
            self.handle_client, self.bind_host, self.bind_port, limit=self.socket_read_limit
        )
        addrs = ", ".join(str(sock.getsockname()) for sock in (stratum_server.sockets or []))
        self.logger.info(
            "stratum listening on %s max_clients=%d per_ip=%d per_wallet=%d initial_diff=%.2f vardiff=%s "
            "vardiff_max=%.0f target_spm=%.1f pool_fee=%.4f%% rx_backend=%s db=%s",
            addrs,
            self.max_clients,
            self.max_connections_per_ip,
            self.max_workers_per_wallet,
            self.initial_share_difficulty,
            "on" if self.vardiff_cfg.enabled else "off",
            self.vardiff_cfg.max_diff,
            self.vardiff_cfg.target_spm,
            self.pool_fee_percent,
            self.rx_backend,
            getattr(self.db, "path", ""),
        )
        async with stratum_server:
            tasks: list[asyncio.Task[Any]] = [asyncio.create_task(stratum_server.serve_forever())]
            if self.enable_pool_api:
                import uvicorn

                app = create_api_app(self.db, self)
                hub = app.state.event_hub
                self.event_hub = hub
                cfg = uvicorn.Config(
                    app,
                    host=self.api_bind,
                    port=self.api_port,
                    loop="asyncio",
                    lifespan="off",
                )
                uv_server = uvicorn.Server(cfg)
                self.logger.info("pool API listening on http://%s:%s", self.api_bind, self.api_port)
                tasks.append(asyncio.create_task(uv_server.serve()))
                tasks.append(asyncio.create_task(pool_broadcast_loop(hub, self.db, self)))
            await asyncio.gather(*tasks)


if __name__ == "__main__":
    asyncio.run(ByzeStratumAdapter().run())
