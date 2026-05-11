"""
Public pool API (FastAPI). Run alongside stratum via run_services.py.
"""

from __future__ import annotations

import os
import time
from typing import TYPE_CHECKING, Any, Dict, Optional

from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import JSONResponse
from fastapi.responses import FileResponse

if TYPE_CHECKING:
    from pool_db import PoolDatabase


def create_api_app(db: "PoolDatabase", adapter: Optional[Any] = None) -> FastAPI:
    app = FastAPI(title="Byze Pool API", version="0.1.0")
    api_key = os.environ.get("POOL_API_KEY", "").strip()
    rate_per_min = float(os.environ.get("POOL_API_RATE_PER_MIN", "120").strip() or "120")
    bursts = int(os.environ.get("POOL_API_RATE_BURST", "30").strip() or "30")
    _bucket: dict[str, tuple[float, float]] = {}

    def _auth_check(provided: Optional[str]) -> None:
        if not api_key:
            return
        if provided != api_key:
            raise HTTPException(status_code=401, detail="invalid or missing X-Pool-Api-Key")

    def _rate_limit(ip: str) -> None:
        # Token bucket: rate_per_min tokens/min with small burst.
        now = time.monotonic()
        refill_per_s = max(0.1, rate_per_min / 60.0)
        cap = max(1.0, float(bursts))
        tokens, last = _bucket.get(ip, (cap, now))
        tokens = min(cap, tokens + (now - last) * refill_per_s)
        if tokens < 1.0:
            _bucket[ip] = (tokens, now)
            raise HTTPException(status_code=429, detail="rate limited")
        _bucket[ip] = (tokens - 1.0, now)

    @app.get("/api/pool/stats")
    async def pool_stats(
        x_pool_api_key: Optional[str] = Header(default=None, alias="X-Pool-Api-Key"),
        x_forwarded_for: Optional[str] = Header(default=None, alias="X-Forwarded-For"),
    ) -> JSONResponse:
        _auth_check(x_pool_api_key)
        _rate_limit((x_forwarded_for or "unknown").split(",")[0].strip() or "unknown")
        connected = len(adapter.clients) if adapter else 0
        body = db.get_stats_snapshot(connected_miners=connected)
        return JSONResponse(body)

    @app.get("/api/pool/miner/{wallet}")
    async def pool_miner(
        wallet: str,
        x_pool_api_key: Optional[str] = Header(default=None, alias="X-Pool-Api-Key"),
        x_forwarded_for: Optional[str] = Header(default=None, alias="X-Forwarded-For"),
    ) -> JSONResponse:
        _auth_check(x_pool_api_key)
        _rate_limit((x_forwarded_for or "unknown").split(",")[0].strip() or "unknown")
        summary = db.miner_summary(wallet)
        return JSONResponse(summary)

    @app.get("/api/pool/blocks")
    async def pool_blocks(
        limit: int = 50,
        offset: int = 0,
        x_pool_api_key: Optional[str] = Header(default=None, alias="X-Pool-Api-Key"),
        x_forwarded_for: Optional[str] = Header(default=None, alias="X-Forwarded-For"),
    ) -> JSONResponse:
        _auth_check(x_pool_api_key)
        _rate_limit((x_forwarded_for or "unknown").split(",")[0].strip() or "unknown")
        if limit > 500:
            limit = 500
        if offset < 0:
            offset = 0
        return JSONResponse({"blocks": db.list_blocks(limit=limit, offset=offset), "limit": limit, "offset": offset})

    @app.get("/api/pool/payouts")
    async def pool_payouts(
        limit: int = 50,
        offset: int = 0,
        x_pool_api_key: Optional[str] = Header(default=None, alias="X-Pool-Api-Key"),
        x_forwarded_for: Optional[str] = Header(default=None, alias="X-Forwarded-For"),
    ) -> JSONResponse:
        _auth_check(x_pool_api_key)
        _rate_limit((x_forwarded_for or "unknown").split(",")[0].strip() or "unknown")
        if limit > 500:
            limit = 500
        if offset < 0:
            offset = 0
        return JSONResponse({"payouts": db.list_payouts(limit=limit, offset=offset), "limit": limit, "offset": offset})

    @app.get("/")
    async def index() -> FileResponse:
        # Simple static dashboard / how-to-mine page.
        base = os.path.dirname(os.path.abspath(__file__))
        return FileResponse(os.path.join(base, "static_index.html"), media_type="text/html")

    @app.get("/healthz")
    async def healthz() -> Dict[str, str]:
        return {"status": "ok"}

    return app
