"""
Public pool API (FastAPI). Run alongside stratum via run_services.py.
"""

from __future__ import annotations

import os
from typing import TYPE_CHECKING, Any, Dict, Optional

from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import JSONResponse

if TYPE_CHECKING:
    from pool_db import PoolDatabase


def create_api_app(db: "PoolDatabase", adapter: Optional[Any] = None) -> FastAPI:
    app = FastAPI(title="Byze Pool API", version="0.1.0")
    api_key = os.environ.get("POOL_API_KEY", "").strip()

    def _auth_check(provided: Optional[str]) -> None:
        if not api_key:
            return
        if provided != api_key:
            raise HTTPException(status_code=401, detail="invalid or missing X-Pool-Api-Key")

    @app.get("/api/pool/stats")
    async def pool_stats(x_pool_api_key: Optional[str] = Header(default=None, alias="X-Pool-Api-Key")) -> JSONResponse:
        _auth_check(x_pool_api_key)
        connected = len(adapter.clients) if adapter else 0
        body = db.get_stats_snapshot(connected_miners=connected)
        return JSONResponse(body)

    @app.get("/api/pool/miner/{wallet}")
    async def pool_miner(wallet: str, x_pool_api_key: Optional[str] = Header(default=None, alias="X-Pool-Api-Key")) -> JSONResponse:
        _auth_check(x_pool_api_key)
        summary = db.miner_summary(wallet)
        return JSONResponse(summary)

    @app.get("/api/pool/blocks")
    async def pool_blocks(limit: int = 50, x_pool_api_key: Optional[str] = Header(default=None, alias="X-Pool-Api-Key")) -> JSONResponse:
        _auth_check(x_pool_api_key)
        if limit > 500:
            limit = 500
        return JSONResponse({"blocks": db.list_blocks(limit)})

    @app.get("/api/pool/payouts")
    async def pool_payouts(limit: int = 50, x_pool_api_key: Optional[str] = Header(default=None, alias="X-Pool-Api-Key")) -> JSONResponse:
        _auth_check(x_pool_api_key)
        if limit > 500:
            limit = 500
        return JSONResponse({"payouts": db.list_payouts(limit)})

    @app.get("/healthz")
    async def healthz() -> Dict[str, str]:
        return {"status": "ok"}

    return app
