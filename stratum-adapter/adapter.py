#!/usr/bin/env python3
import asyncio
import json
import logging
import os
import secrets
import time
from dataclasses import dataclass
from typing import Any, Dict, Optional

import httpx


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


class ByzeStratumAdapter:
    """
    Lightweight Stratum-like adapter for non-standard Byze mining flow.
    This intentionally avoids Bitcoin SHA256 assumptions and delegates block
    final acceptance to the Byze signing sidecar.
    """

    def __init__(self) -> None:
        logging.basicConfig(
            level=getattr(logging, env_str("STRATUM_LOG_LEVEL", "INFO").upper(), logging.INFO),
            format="%(asctime)s %(levelname)s [stratum] %(message)s",
        )
        self.logger = logging.getLogger("byze-stratum-adapter")

        self.bind_host = env_str("STRATUM_BIND_HOST", "0.0.0.0")
        self.bind_port = env_int("STRATUM_PORT", 3333)
        self.max_clients = env_int("STRATUM_MAX_CLIENTS", 100)
        self.max_connections_per_ip = env_int("STRATUM_MAX_CONNECTIONS_PER_IP", 3)
        self.max_workers_per_wallet = env_int("STRATUM_MAX_WORKERS_PER_WALLET", 5)
        self.max_submit_len = env_int("STRATUM_MAX_SUBMIT_LEN", 4_000_000)
        self.job_refresh_seconds = env_float("STRATUM_JOB_REFRESH_SECONDS", 15.0)
        self.read_timeout_seconds = env_float("STRATUM_READ_TIMEOUT_SECONDS", 30.0)
        # After mining.authorize, native miners may stay silent for a long time while
        # hashing; the subscribe/handshake timeout must not apply to that idle period.
        # 0 = wait indefinitely for the next line (mining.submit, etc.).
        self.authorized_read_timeout_seconds = env_float("STRATUM_AUTHORIZED_READ_TIMEOUT_SECONDS", 0.0)
        self.handshake_timeout_seconds = env_float("STRATUM_HANDSHAKE_TIMEOUT_SECONDS", 20.0)
        self.max_messages_per_window = env_int("STRATUM_MAX_MESSAGES_PER_WINDOW", 30)
        self.message_window_seconds = env_float("STRATUM_MESSAGE_WINDOW_SECONDS", 1.0)
        self.fixed_share_difficulty = env_float("STRATUM_FIXED_SHARE_DIFFICULTY", 1024.0)
        self.socket_read_limit = env_int("STRATUM_SOCKET_READ_LIMIT", 16384)

        self.sidecar_url = env_str("SIDEcar_URL", "").strip() or env_str(
            "SIDECAR_URL", f"http://127.0.0.1:{env_int('SIDECAR_PORT', 8085)}"
        )
        self.sidecar_api_key = env_str("SIDECAR_API_KEY", "")
        self.byze_rpc_url = env_str("BYZE_RPC_URL", "http://127.0.0.1:8332")
        self.byze_rpc_user = env_str("BYZE_RPC_USER", "")
        self.byze_rpc_password = env_str("BYZE_RPC_PASSWORD", "")
        self.byze_rpc_timeout = env_float("BYZE_RPC_TIMEOUT_SECONDS", 10.0)

        self.clients: Dict[asyncio.StreamWriter, ClientState] = {}
        self.current_job: Dict[str, Any] = {}
        self.job_counter = 0
        self.ip_connections: Dict[str, int] = {}
        self.wallet_workers: Dict[str, int] = {}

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
        data = await self.call_byze_rpc("getblocktemplate", [{"rules": ["segwit"]}])
        result = data.get("result", {})
        self.job_counter += 1
        self.current_job = {
            "job_id": f"job-{self.job_counter}",
            "height": result.get("height"),
            "previousblockhash": result.get("previousblockhash"),
            "bits": result.get("bits"),
            "curtime": result.get("curtime"),
            "target": result.get("target"),
            "template": result,
            "created_at": int(time.time()),
        }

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
            return {"ok": False, "status": resp.status_code, "error": resp.text}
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
                await self.send_json(writer, {"id": None, "method": "mining.set_difficulty", "params": [self.fixed_share_difficulty]})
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

    async def handle_submit(self, params: list[Any]) -> Dict[str, Any]:
        # Custom lightweight submit schema:
        # [worker_name, full_block_hex]
        if len(params) < 2:
            return {"ok": False, "error": "invalid submit params, expected [worker_name, full_block_hex]"}
        block_hex = str(params[1])
        if len(block_hex) > self.max_submit_len:
            return {"ok": False, "error": "block_hex too large"}
        res = await self.submit_candidate_to_sidecar(block_hex)
        if not res.get("ok"):
            return res

        # Sidecar payload shape:
        # {"path":"signblock+submitblock|submitblocksigned","result":<submitblock_result>}
        # submitblock_result is null/None on acceptance, otherwise reject reason string.
        payload = res.get("result", {})
        submit_result = payload.get("result")
        accepted = submit_result in (None, "")
        return {
            "ok": accepted,
            "status": res.get("status"),
            "path": payload.get("path"),
            "submit_result": submit_result,
            "error": None if accepted else f"submitblock rejected: {submit_result}",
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
                            resp = {"id": req_id, "result": True, "error": None}
                            await self.send_json(
                                writer,
                                {"id": None, "method": "mining.set_difficulty", "params": [self.fixed_share_difficulty]},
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
                        submit_res = await self.handle_submit(params)
                        ok = submit_res.get("ok", False)
                        worker_name = str(params[0]) if params else state.worker
                        if ok:
                            self.logger.info(
                                "candidate accepted: peer=%s wallet=%s worker=%s path=%s",
                                peer,
                                state.wallet,
                                worker_name,
                                submit_res.get("path"),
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

    async def run(self) -> None:
        try:
            await self.refresh_job()
        except Exception as exc:
            # Stability-first boot: keep service alive even if daemon RPC is
            # temporarily unavailable during startup.
            self.logger.error("initial job refresh failed (continuing in retry mode): %s", exc)
        asyncio.create_task(self.job_loop())
        server = await asyncio.start_server(
            self.handle_client, self.bind_host, self.bind_port, limit=self.socket_read_limit
        )
        addrs = ", ".join(str(sock.getsockname()) for sock in (server.sockets or []))
        self.logger.info(
            "listening on %s max_clients=%d per_ip=%d per_wallet=%d fixed_diff=%.2f",
            addrs,
            self.max_clients,
            self.max_connections_per_ip,
            self.max_workers_per_wallet,
            self.fixed_share_difficulty,
        )
        async with server:
            await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(ByzeStratumAdapter().run())
