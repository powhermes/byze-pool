#!/usr/bin/env python3
import asyncio
import json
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


class ByzeStratumAdapter:
    """
    Lightweight Stratum-like adapter for non-standard Byze mining flow.
    This intentionally avoids Bitcoin SHA256 assumptions and delegates block
    final acceptance to the Byze signing sidecar.
    """

    def __init__(self) -> None:
        self.bind_host = env_str("STRATUM_BIND_HOST", "0.0.0.0")
        self.bind_port = env_int("STRATUM_PORT", 3333)
        self.max_clients = env_int("STRATUM_MAX_CLIENTS", 200)
        self.max_submit_len = env_int("STRATUM_MAX_SUBMIT_LEN", 4_000_000)
        self.job_refresh_seconds = env_float("STRATUM_JOB_REFRESH_SECONDS", 15.0)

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
        self.client_sem = asyncio.Semaphore(self.max_clients)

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
                writer.write((json.dumps(msg) + "\n").encode("utf-8"))
                await writer.drain()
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
                print(f"[stratum] job refresh failed: {exc}")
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
        return res

    async def handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        async with self.client_sem:
            state = ClientState(extranonce1=secrets.token_hex(4))
            self.clients[writer] = state
            peer = writer.get_extra_info("peername")
            print(f"[stratum] client connected: {peer}")
            try:
                while True:
                    raw = await reader.readline()
                    if not raw:
                        break
                    try:
                        req = json.loads(raw.decode("utf-8").strip())
                    except Exception:
                        continue

                    req_id = req.get("id")
                    method = req.get("method")
                    params = req.get("params", [])

                    if method == "mining.subscribe":
                        state.subscribed = True
                        result = [[["mining.notify", state.extranonce1]], state.extranonce1, 4]
                        resp = {"id": req_id, "result": result, "error": None}
                    elif method == "mining.authorize":
                        state.authorized = True
                        state.worker = str(params[0]) if params else "unknown"
                        resp = {"id": req_id, "result": True, "error": None}
                        if self.current_job:
                            notify = {
                                "id": None,
                                "method": "mining.notify",
                                "params": [self.current_job["job_id"], self.current_job, True],
                            }
                            writer.write((json.dumps(notify) + "\n").encode("utf-8"))
                    elif method == "mining.get_job":
                        resp = {"id": req_id, "result": self.current_job, "error": None}
                    elif method == "mining.submit":
                        submit_res = await self.handle_submit(params)
                        ok = submit_res.get("ok", False)
                        resp = {"id": req_id, "result": ok, "error": None if ok else submit_res.get("error")}
                    else:
                        resp = {"id": req_id, "result": None, "error": f"unsupported method: {method}"}

                    writer.write((json.dumps(resp) + "\n").encode("utf-8"))
                    await writer.drain()
            except Exception as exc:
                print(f"[stratum] client error {peer}: {exc}")
            finally:
                self.clients.pop(writer, None)
                writer.close()
                await writer.wait_closed()
                print(f"[stratum] client disconnected: {peer}")

    async def run(self) -> None:
        await self.refresh_job()
        asyncio.create_task(self.job_loop())
        server = await asyncio.start_server(self.handle_client, self.bind_host, self.bind_port)
        addrs = ", ".join(str(sock.getsockname()) for sock in (server.sockets or []))
        print(f"[stratum] listening on {addrs}")
        async with server:
            await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(ByzeStratumAdapter().run())
