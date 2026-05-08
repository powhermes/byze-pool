import os
from typing import Any, Dict, Optional

import httpx
from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel, Field


class SubmitCandidateRequest(BaseModel):
    block_hex: str = Field(min_length=2)


def rpc_url() -> str:
    return os.environ.get("BYZE_RPC_URL", "http://127.0.0.1:8332")


def rpc_auth() -> tuple[str, str]:
    user = os.environ.get("BYZE_RPC_USER", "")
    password = os.environ.get("BYZE_RPC_PASSWORD", "")
    return user, password


def rpc_timeout() -> float:
    return float(os.environ.get("BYZE_RPC_TIMEOUT_SECONDS", "10"))


async def call_rpc(method: str, params: Optional[list[Any]] = None) -> Dict[str, Any]:
    payload = {"jsonrpc": "1.0", "id": "byze-pool-sidecar", "method": method, "params": params or []}
    user, password = rpc_auth()
    async with httpx.AsyncClient(timeout=rpc_timeout()) as client:
        response = await client.post(rpc_url(), auth=(user, password), json=payload)
    response.raise_for_status()
    data = response.json()
    if data.get("error"):
        raise HTTPException(status_code=502, detail={"rpc_error": data["error"], "rpc_method": method})
    return data


async def rpc_method_exists(method: str) -> bool:
    try:
        await call_rpc("help", [method])
        return True
    except Exception:
        return False


app = FastAPI(title="Byze Signing Sidecar", version="1.0.0")


@app.get("/healthz")
async def healthz() -> Dict[str, Any]:
    try:
        chain = await call_rpc("getblockchaininfo")
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Daemon RPC unavailable: {exc}") from exc

    has_submitblocksigned = await rpc_method_exists("submitblocksigned")
    has_signblock = await rpc_method_exists("signblock")
    return {
        "ok": True,
        "chain": chain.get("result", {}).get("chain"),
        "height": chain.get("result", {}).get("blocks"),
        "rpc_methods": {
            "submitblocksigned": has_submitblocksigned,
            "signblock": has_signblock,
            "submitblock": True,
        },
    }


@app.post("/submit-candidate")
async def submit_candidate(
    req: SubmitCandidateRequest, x_pool_api_key: Optional[str] = Header(default=None)
) -> Dict[str, Any]:
    required_key = os.environ.get("SIDECAR_API_KEY", "")
    if required_key and x_pool_api_key != required_key:
        raise HTTPException(status_code=401, detail="Invalid pool API key")

    # Preferred path: daemon atomically signs + submits.
    if await rpc_method_exists("submitblocksigned"):
        res = await call_rpc("submitblocksigned", [req.block_hex])
        return {"path": "submitblocksigned", "result": res.get("result")}

    # Fallback path: sign first, then submit.
    if await rpc_method_exists("signblock"):
        signed = await call_rpc("signblock", [req.block_hex, True])
        signed_hex = signed.get("result", {}).get("hex")
        if not signed_hex:
            raise HTTPException(status_code=502, detail="signblock did not return signed hex")
        res = await call_rpc("submitblock", [signed_hex])
        return {"path": "signblock+submitblock", "result": res.get("result")}

    # Safe failure mode: do not send unsigned blocks.
    raise HTTPException(
        status_code=501,
        detail="No quantum-safe submission RPC available on daemon (need submitblocksigned or signblock).",
    )
