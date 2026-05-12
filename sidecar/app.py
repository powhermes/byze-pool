import json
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
    """JSON-RPC 1.0 over HTTP: failures often use HTTP 500 with a JSON body (error object), not HTTP 200."""
    payload = {"jsonrpc": "1.0", "id": "byze-pool-sidecar", "method": method, "params": params or []}
    user, password = rpc_auth()
    async with httpx.AsyncClient(timeout=rpc_timeout()) as client:
        response = await client.post(rpc_url(), auth=(user, password), json=payload)
    body_text = response.text
    print("RPC_RESPONSE", method, response.status_code, body_text, flush=True)
    try:
        data = response.json()
    except json.JSONDecodeError:
        print("RPC_ERROR_NON_JSON", method, response.status_code, body_text[:4000], flush=True)
        raise HTTPException(
            status_code=502,
            detail={
                "rpc_method": method,
                "http_status": response.status_code,
                "parse_error": "response was not JSON",
                "body_preview": body_text[:8000],
            },
        ) from None

    err = data.get("error")
    if err is not None:
        # Always log structured daemon rejection (full object; message holds consensus reason).
        print(
            "RPC_JSONRPC_ERROR",
            method,
            response.status_code,
            json.dumps(err, default=str),
            flush=True,
        )
        raise HTTPException(
            status_code=502,
            detail={
                "rpc_error": err,
                "rpc_method": method,
                "http_status": response.status_code,
            },
        )

    if not response.is_success:
        print("RPC_HTTP_ERROR", method, response.status_code, body_text[:4000], flush=True)
        raise HTTPException(
            status_code=502,
            detail={
                "rpc_method": method,
                "http_status": response.status_code,
                "body_preview": body_text[:8000],
            },
        )

    return data


def _rpc_error_code_from_http_exc_detail(detail: Any) -> Optional[int]:
    if not isinstance(detail, dict):
        return None
    err = detail.get("rpc_error")
    if not isinstance(err, dict):
        return None
    code = err.get("code")
    if isinstance(code, int):
        return code
    if isinstance(code, str) and (code.startswith("-") and code[1:].isdigit() or code.isdigit()):
        try:
            return int(code)
        except ValueError:
            return None
    return None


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
    has_signpoolblock = await rpc_method_exists("signpoolblock")
    return {
        "ok": True,
        "chain": chain.get("result", {}).get("chain"),
        "height": chain.get("result", {}).get("blocks"),
        "rpc_methods": {
            "submitblocksigned": has_submitblocksigned,
            "signblock": has_signblock,
            "signpoolblock": has_signpoolblock,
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

    block_hex = req.block_hex.strip()
    submit_hex = block_hex
    submit_path = "submitblock"

    try:
        signed = await call_rpc("signpoolblock", [block_hex])
        sig_result = signed.get("result") or {}
        signed_hex = sig_result.get("hex")
        if isinstance(signed_hex, str) and signed_hex:
            submit_hex = signed_hex
            submit_path = "signpoolblock+submitblock"
    except HTTPException as exc:
        # Older daemons: method missing. Mainnet will reject unsigned blocks at consensus.
        if _rpc_error_code_from_http_exc_detail(exc.detail) == -32601:
            submit_hex = block_hex
            submit_path = "submitblock"
        else:
            raise

    res = await call_rpc("submitblock", [submit_hex])
    return {"path": submit_path, "result": res.get("result")}
