"""
Public pool API (FastAPI). Co-hosted with stratum adapter (adapter.py).
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Set

from fastapi import FastAPI, Header, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse

from pool_rpc import network_snapshot

if TYPE_CHECKING:
    from pool_db import PoolDatabase


def _env_int(name: str, default: int) -> int:
    value = os.environ.get(name)
    return default if value is None else int(value)


def explorer_base() -> str:
    return os.environ.get("BYZE_EXPLORER_BASE", "").strip().rstrip("/")


def block_explorer_url(block_hash: str) -> Optional[str]:
    base = explorer_base()
    if not base or not block_hash:
        return None
    return f"{base}/block/{block_hash}"


def tx_explorer_url(txid: str) -> Optional[str]:
    base = explorer_base()
    if not base or not txid:
        return None
    return f"{base}/tx/{txid}"


def enrich_block(row: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(row)
    bh = str(out.get("block_hash") or "")
    out["explorer_url"] = block_explorer_url(bh)
    return out


def enrich_payout(row: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(row)
    txid = out.get("txid")
    if txid:
        out["explorer_url"] = tx_explorer_url(str(txid))
    return out


class PoolEventHub:
    def __init__(self) -> None:
        self._queues: Set[asyncio.Queue[Dict[str, Any]]] = set()
        self._lock = asyncio.Lock()

    async def subscribe(self) -> asyncio.Queue[Dict[str, Any]]:
        q: asyncio.Queue[Dict[str, Any]] = asyncio.Queue(maxsize=64)
        async with self._lock:
            self._queues.add(q)
        return q

    async def unsubscribe(self, q: asyncio.Queue[Dict[str, Any]]) -> None:
        async with self._lock:
            self._queues.discard(q)

    async def publish(self, event: Dict[str, Any]) -> None:
        async with self._lock:
            targets = list(self._queues)
        for q in targets:
            try:
                q.put_nowait(event)
            except asyncio.QueueFull:
                pass


def create_api_app(db: "PoolDatabase", adapter: Optional[Any] = None) -> FastAPI:
    app = FastAPI(title="Byze Pool API", version="1.0.0")
    hub = PoolEventHub()
    app.state.event_hub = hub

    api_key = os.environ.get("POOL_API_KEY", "").strip()
    admin_key = os.environ.get("POOL_ADMIN_KEY", "").strip() or api_key
    rate_per_min = float(os.environ.get("POOL_API_RATE_PER_MIN", "120").strip() or "120")
    bursts = int(os.environ.get("POOL_API_RATE_BURST", "30").strip() or "30")
    min_payout = _env_int("POOL_PAYOUT_THRESHOLD_SATOSHI", 100_000)
    block_reward_est = _env_int("POOL_ESTIMATED_BLOCK_REWARD_SATOSHI", 0)
    _bucket: dict[str, tuple[float, float]] = {}

    if adapter is not None:
        adapter.event_hub = hub

    def _client_ip(x_forwarded_for: Optional[str]) -> str:
        return (x_forwarded_for or "unknown").split(",")[0].strip() or "unknown"

    def _auth_check(provided: Optional[str], required: str) -> None:
        if not required:
            return
        if provided != required:
            raise HTTPException(status_code=401, detail="invalid or missing API key")

    def _rate_limit(ip: str) -> None:
        now = time.monotonic()
        refill_per_s = max(0.1, rate_per_min / 60.0)
        cap = max(1.0, float(bursts))
        tokens, last = _bucket.get(ip, (cap, now))
        tokens = min(cap, tokens + (now - last) * refill_per_s)
        if tokens < 1.0:
            _bucket[ip] = (tokens, now)
            raise HTTPException(status_code=429, detail="rate limited")
        _bucket[ip] = (tokens - 1.0, now)

    async def _db_call(func: Any, *args: Any, **kwargs: Any) -> Any:
        """Run blocking pool DB work off the asyncio loop (stratum shares stay responsive)."""
        return await asyncio.to_thread(func, *args, **kwargs)

    def _live_workers() -> List[Dict[str, Any]]:
        if not adapter:
            return []
        out: List[Dict[str, Any]] = []
        for _writer, st in adapter.clients.items():
            if not getattr(st, "authorized", False):
                continue
            out.append(
                {
                    "wallet": st.wallet,
                    "worker": st.worker,
                    "difficulty": float(getattr(st, "stratum_difficulty", 0)),
                    "ip": st.ip,
                }
            )
        return out

    async def _build_stats_payload() -> Dict[str, Any]:
        net = await network_snapshot()
        nd = net.get("difficulty")
        try:
            await _db_call(db.update_luck_meta, float(nd) if nd is not None else None)
        except Exception:
            pass
        pool_stats = await _db_call(
            db.get_extended_stats,
            connected_miners=len(adapter.clients) if adapter else 0,
            live_workers=_live_workers(),
        )
        return {"pool": pool_stats, "network": net, "ts": int(time.time())}

    @app.get("/api/pool/stats")
    async def pool_stats(
        x_pool_api_key: Optional[str] = Header(default=None, alias="X-Pool-Api-Key"),
        x_forwarded_for: Optional[str] = Header(default=None, alias="X-Forwarded-For"),
    ) -> JSONResponse:
        _auth_check(x_pool_api_key, api_key)
        _rate_limit(_client_ip(x_forwarded_for))
        return JSONResponse(await _build_stats_payload())

    @app.get("/api/pool/network")
    async def pool_network(
        x_forwarded_for: Optional[str] = Header(default=None, alias="X-Forwarded-For"),
    ) -> JSONResponse:
        _rate_limit(_client_ip(x_forwarded_for))
        return JSONResponse(await network_snapshot())

    @app.get("/api/pool/miner/{wallet}")
    async def pool_miner(
        wallet: str,
        x_pool_api_key: Optional[str] = Header(default=None, alias="X-Pool-Api-Key"),
        x_forwarded_for: Optional[str] = Header(default=None, alias="X-Forwarded-For"),
    ) -> JSONResponse:
        _auth_check(x_pool_api_key, api_key)
        _rate_limit(_client_ip(x_forwarded_for))
        summary = await _db_call(db.miner_summary, wallet)
        summary["workers"] = await _db_call(db.miner_workers, wallet)
        return JSONResponse(summary)

    @app.get("/api/pool/miner/{wallet}/workers")
    async def pool_miner_workers(
        wallet: str,
        x_forwarded_for: Optional[str] = Header(default=None, alias="X-Forwarded-For"),
    ) -> JSONResponse:
        _rate_limit(_client_ip(x_forwarded_for))
        workers = await _db_call(db.miner_workers, wallet)
        return JSONResponse({"wallet": wallet, "workers": workers})

    @app.get("/api/pool/miner/{wallet}/estimate")
    async def pool_miner_estimate(
        wallet: str,
        x_forwarded_for: Optional[str] = Header(default=None, alias="X-Forwarded-For"),
    ) -> JSONResponse:
        _rate_limit(_client_ip(x_forwarded_for))
        est = await _db_call(db.miner_estimate, wallet, min_payout, block_reward_est)
        return JSONResponse(est)

    @app.get("/api/pool/miner/{wallet}/payouts")
    async def pool_miner_payouts(
        wallet: str,
        limit: int = 50,
        offset: int = 0,
        x_forwarded_for: Optional[str] = Header(default=None, alias="X-Forwarded-For"),
    ) -> JSONResponse:
        _rate_limit(_client_ip(x_forwarded_for))
        limit = min(max(1, limit), 500)
        rows = await _db_call(db.list_payouts_for_wallet, wallet, limit, offset)
        payouts = [enrich_payout(r) for r in rows]
        return JSONResponse({"wallet": wallet, "payouts": payouts, "limit": limit, "offset": offset})

    @app.get("/api/pool/miners")
    async def pool_miners(
        window: int = Query(default=86400, ge=60, le=604800),
        limit: int = Query(default=50, ge=1, le=200),
        x_forwarded_for: Optional[str] = Header(default=None, alias="X-Forwarded-For"),
    ) -> JSONResponse:
        _rate_limit(_client_ip(x_forwarded_for))
        miners = await _db_call(db.list_top_miners, window, limit)
        return JSONResponse({"miners": miners, "window_seconds": window})

    @app.get("/api/pool/blocks")
    async def pool_blocks(
        limit: int = 50,
        offset: int = 0,
        x_pool_api_key: Optional[str] = Header(default=None, alias="X-Pool-Api-Key"),
        x_forwarded_for: Optional[str] = Header(default=None, alias="X-Forwarded-For"),
    ) -> JSONResponse:
        _auth_check(x_pool_api_key, api_key)
        _rate_limit(_client_ip(x_forwarded_for))
        limit = min(max(1, limit), 500)
        offset = max(0, offset)
        rows = await _db_call(db.list_blocks, limit, offset)
        blocks = [enrich_block(r) for r in rows]
        return JSONResponse({"blocks": blocks, "limit": limit, "offset": offset})

    @app.get("/api/pool/blocks/{height}")
    async def pool_block_height(
        height: int,
        x_forwarded_for: Optional[str] = Header(default=None, alias="X-Forwarded-For"),
    ) -> JSONResponse:
        _rate_limit(_client_ip(x_forwarded_for))
        rows = await _db_call(db.list_blocks, 500, 0)
        for row in rows:
            if int(row.get("height", -1)) == height:
                return JSONResponse(enrich_block(row))
        raise HTTPException(status_code=404, detail="block not found")

    @app.get("/api/pool/payouts")
    async def pool_payouts(
        limit: int = 50,
        offset: int = 0,
        wallet: Optional[str] = None,
        x_pool_api_key: Optional[str] = Header(default=None, alias="X-Pool-Api-Key"),
        x_forwarded_for: Optional[str] = Header(default=None, alias="X-Forwarded-For"),
    ) -> JSONResponse:
        _auth_check(x_pool_api_key, api_key)
        _rate_limit(_client_ip(x_forwarded_for))
        limit = min(max(1, limit), 500)
        offset = max(0, offset)
        if wallet:
            rows = await _db_call(db.list_payouts_for_wallet, wallet, limit, offset)
        else:
            rows = await _db_call(db.list_payouts, limit, offset)
        payouts = [enrich_payout(r) for r in rows]
        return JSONResponse({"payouts": payouts, "limit": limit, "offset": offset})

    @app.get("/api/pool/rounds")
    async def pool_rounds(
        limit: int = 50,
        offset: int = 0,
        x_forwarded_for: Optional[str] = Header(default=None, alias="X-Forwarded-For"),
    ) -> JSONResponse:
        _rate_limit(_client_ip(x_forwarded_for))
        lim = min(max(1, limit), 500)
        off = max(0, offset)
        rounds = await _db_call(db.list_rounds, lim, off)
        return JSONResponse({"rounds": rounds, "limit": limit, "offset": offset})

    @app.get("/api/pool/rounds/active")
    async def pool_rounds_active(
        x_forwarded_for: Optional[str] = Header(default=None, alias="X-Forwarded-For"),
    ) -> JSONResponse:
        _rate_limit(_client_ip(x_forwarded_for))
        return JSONResponse(db.active_round_detail())

    @app.get("/api/pool/healthz")
    async def pool_healthz() -> Dict[str, Any]:
        try:
            net = await network_snapshot()
            return {"status": "ok", "chain": net.get("chain"), "height": net.get("height")}
        except Exception as exc:
            return {"status": "degraded", "error": str(exc)}

    @app.get("/api/pool/admin/summary")
    async def admin_summary(
        x_pool_admin_key: Optional[str] = Header(default=None, alias="X-Pool-Admin-Key"),
    ) -> JSONResponse:
        _auth_check(x_pool_admin_key, admin_key)
        body = db.admin_summary()
        body["connected_miners"] = len(adapter.clients) if adapter else 0
        body["reconcile"] = db.reconcile()
        return JSONResponse(body)

    @app.get("/api/pool/admin/fees")
    async def admin_fees(
        limit: int = 100,
        offset: int = 0,
        x_pool_admin_key: Optional[str] = Header(default=None, alias="X-Pool-Admin-Key"),
    ) -> JSONResponse:
        _auth_check(x_pool_admin_key, admin_key)
        return JSONResponse({"fee_credits": db.list_fee_credits(limit, offset)})

    @app.get("/api/pool/admin/payouts/plan")
    async def admin_payout_plan(
        min_sats: Optional[int] = None,
        max_n: int = 200,
        x_pool_admin_key: Optional[str] = Header(default=None, alias="X-Pool-Admin-Key"),
    ) -> JSONResponse:
        _auth_check(x_pool_admin_key, admin_key)
        threshold = min_sats if min_sats is not None else min_payout
        plan = db.plan_payouts(threshold, max(1, min(max_n, 500)))
        total = sum(p["amount_satoshi"] for p in plan)
        return JSONResponse({"plan": plan, "count": len(plan), "total_satoshi": total})

    @app.get("/api/pool/admin/reconcile")
    async def admin_reconcile(
        x_pool_admin_key: Optional[str] = Header(default=None, alias="X-Pool-Admin-Key"),
    ) -> JSONResponse:
        _auth_check(x_pool_admin_key, admin_key)
        return JSONResponse(db.reconcile())

    @app.post("/api/pool/admin/hashrate/reset")
    async def admin_hashrate_reset(
        x_pool_admin_key: Optional[str] = Header(default=None, alias="X-Pool-Admin-Key"),
    ) -> JSONResponse:
        _auth_check(x_pool_admin_key, admin_key)
        before = {
            "buckets": db.hashrate_buckets_summary(),
            "1h": db.pool_hashrate_window_detail(3600),
        }
        result = db.reset_hashrate_metrics()
        after = {
            "buckets": db.hashrate_buckets_summary(),
            "1m": db.pool_hashrate_window_detail(60),
            "1h": db.pool_hashrate_window_detail(3600),
        }
        return JSONResponse({"reset": result, "before": before, "after": after})

    @app.websocket("/api/pool/ws")
    async def pool_ws(websocket: WebSocket, wallet: Optional[str] = None) -> None:
        await websocket.accept()
        q = await hub.subscribe()
        try:
            await websocket.send_json({"type": "hello", "wallet": wallet})
            while True:
                try:
                    event = await asyncio.wait_for(q.get(), timeout=25.0)
                except asyncio.TimeoutError:
                    payload = await _build_stats_payload()
                    await websocket.send_json({"type": "pool.stats", "data": payload})
                    continue
                if wallet and event.get("type") == "miner.stats":
                    if event.get("wallet") != wallet:
                        continue
                await websocket.send_json(event)
        except WebSocketDisconnect:
            pass
        finally:
            await hub.unsubscribe(q)

    @app.get("/")
    async def index() -> FileResponse:
        base = os.path.dirname(os.path.abspath(__file__))
        web_index = os.path.join(base, "..", "web", "index.html")
        if os.path.isfile(web_index):
            return FileResponse(web_index, media_type="text/html")
        return FileResponse(os.path.join(base, "static_index.html"), media_type="text/html")

    return app


async def pool_broadcast_loop(hub: PoolEventHub, db: "PoolDatabase", adapter: Any, interval: float = 5.0) -> None:
    while True:
        try:
            await asyncio.sleep(interval)
            net = await network_snapshot()
            nd = net.get("difficulty")
            try:
                db.update_luck_meta(float(nd) if nd is not None else None)
            except Exception:
                pass
            live: List[Dict[str, Any]] = []
            for _w, st in adapter.clients.items():
                if st.authorized:
                    live.append({"wallet": st.wallet, "worker": st.worker, "difficulty": st.stratum_difficulty})
            payload = {"pool": db.get_extended_stats(len(adapter.clients), live), "network": net, "ts": int(time.time())}
            await hub.publish({"type": "pool.stats", "data": payload})
        except asyncio.CancelledError:
            raise
        except Exception:
            pass
