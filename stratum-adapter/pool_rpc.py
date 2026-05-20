"""
Shared Byze daemon JSON-RPC helpers for pool API and stats.
"""

from __future__ import annotations

import os
from typing import Any, Dict, List, Optional

import httpx


def env_str(name: str, default: str) -> str:
    return os.environ.get(name, default)


def env_float(name: str, default: float) -> float:
    value = os.environ.get(name)
    return default if value is None else float(value)


async def call_byze_rpc(method: str, params: Optional[List[Any]] = None) -> Dict[str, Any]:
    url = env_str("BYZE_RPC_URL", "http://127.0.0.1:8332")
    user = env_str("BYZE_RPC_USER", "")
    password = env_str("BYZE_RPC_PASSWORD", "")
    timeout = env_float("BYZE_RPC_TIMEOUT_SECONDS", 10.0)
    payload = {"jsonrpc": "1.0", "id": "byze-pool-api", "method": method, "params": params or []}
    async with httpx.AsyncClient(timeout=timeout) as client:
        response = await client.post(url, auth=(user, password), json=payload)
    try:
        data = response.json()
    except Exception as exc:
        raise RuntimeError(f"RPC {method}: non-JSON response") from exc
    if data.get("error"):
        raise RuntimeError(f"RPC {method}: {data['error']}")
    if not response.is_success:
        raise RuntimeError(f"RPC {method}: HTTP {response.status_code}")
    return data


async def network_snapshot() -> Dict[str, Any]:
    try:
        info = await call_byze_rpc("getblockchaininfo")
        res = info.get("result") or {}
        return {
            "chain": res.get("chain"),
            "height": res.get("blocks"),
            "difficulty": res.get("difficulty"),
            "verificationprogress": res.get("verificationprogress"),
        }
    except Exception as exc:
        return {"chain": None, "height": None, "difficulty": None, "error": str(exc)}
