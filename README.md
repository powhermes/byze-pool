# Byze External Pool Provisioning

This directory provisions an external pool stack without modifying core daemon files.

## What this deployment provides

- A dedicated external deployment directory for pool infrastructure.
- A Byze submission sidecar (`byze-signing-sidecar`) that accepts candidate block hex and submits through daemon RPC.
- A custom lightweight Python Stratum adapter for non-standard Byze flow.
- Redis + Postgres services for pool software state.
- Environment-driven limits to reduce overload during miner spikes.
- API-key gate for block submission endpoint.

## Important compatibility note

Byze mainnet requires quantum block signatures (XMSS + SPHINCS+). This sidecar supports:

1. `submitblocksigned` (preferred, if available in your running daemon)
2. `signblock` then `submitblock` (fallback if available)

If neither RPC exists on the running daemon binary, sidecar returns HTTP 501 for block submission so unsigned blocks are never sent blindly.

## Layout

- `docker-compose.yml` - external services stack
- `sidecar/` - FastAPI service for block submission
- `scripts/start.sh` - start stack
- `scripts/stop.sh` - stop stack
- `scripts/healthcheck.sh` - quick status check
- `.env.example` - environment variables template

## Quick start (without Docker)

1. Copy env template:

```bash
cd infrastructure/byze-pool
cp .env.example .env
```

2. Fill `.env` with your daemon RPC settings.
   - Set a strong `SIDECAR_API_KEY`.

3. Start services:

```bash
./scripts/setup-venv.sh
./scripts/start-sidecar.sh
./scripts/start-stratum-adapter.sh
```

Optional (recommended for production): install Stratum adapter as a `systemd` service:

```bash
sudo ./scripts/install-stratum-adapter-systemd.sh
sudo systemctl restart byze-stratum-adapter.service
sudo systemctl status byze-stratum-adapter.service --no-pager
```

Also install sidecar as `systemd`:

```bash
sudo ./scripts/install-sidecar-systemd.sh
sudo systemctl restart byze-sidecar.service
sudo systemctl status byze-sidecar.service --no-pager
```

Start both together:

```bash
sudo systemctl restart byze-sidecar.service byze-stratum-adapter.service
sudo systemctl status byze-sidecar.service byze-stratum-adapter.service --no-pager
```

4. Health check:

```bash
./scripts/healthcheck.sh
./scripts/healthcheck-stratum-adapter.sh
```

For `systemd` logs:

```bash
sudo journalctl -u byze-sidecar.service -f
sudo journalctl -u byze-stratum-adapter.service -f
```

If you have Docker installed later, you can still use:

```bash
./scripts/start.sh
```

## Pool integration

Configure your pool software's "block found" callback to call:

- `POST http://127.0.0.1:${SIDECAR_PORT:-8085}/submit-candidate`

with JSON body:

```json
{
  "block_hex": "<full_block_hex>"
}
```

The sidecar returns daemon RPC result and reject reason text if present.

Include header:

- `X-Pool-Api-Key: <SIDECAR_API_KEY>`

## Custom lightweight Stratum adapter

The adapter listens on `STRATUM_PORT` (default `3333`) and supports a small method set:

- `mining.subscribe`
- `mining.authorize`
- `mining.get_job` (custom convenience method)
- `mining.submit` with params `[worker_name, full_block_hex]`

Notes:

- This is intentionally Byze-specific and lightweight for non-standard chain behavior.
- It does not emulate every legacy Stratum edge case.
- `mining.submit` delegates block acceptance to sidecar `/submit-candidate` to preserve quantum-signature safety.

## Nginx integration with existing frontend

Public pool API (REST + WebSocket) runs on the stratum adapter (`POOL_API_PORT`, default `8086`). Block submission stays on the sidecar (`8085`, localhost-only).

```bash
# Add WebSocket map once in nginx http {} (see nginx/pool-ws-map.conf)
sudo bash ./scripts/install-nginx-route.sh
sudo bash ./scripts/deploy-web-assets.sh
sudo bash ./scripts/install-nginx-web-route.sh
sudo nginx -t && sudo systemctl reload nginx
```

Routes:

- `/api/pool/healthz` → pool API (chain height)
- `/api/pool/*` → pool API (stats, miners, blocks, payouts, `/ws`)
- `/api/pool/submit-candidate` → sidecar (127.0.0.1 only)
- `/pool/` → static dashboard (`web/`)

## Public pool API

| Endpoint | Description |
|----------|-------------|
| `GET /api/pool/stats` | Pool hashrate, luck, round, blocks |
| `GET /api/pool/network` | Daemon chain info |
| `GET /api/pool/miner/{wallet}` | Balances + workers |
| `GET /api/pool/miner/{wallet}/estimate` | Payout / round estimates |
| `GET /api/pool/blocks` | Found blocks (+ explorer URLs if configured) |
| `GET /api/pool/payouts` | Payment history |
| `WS /api/pool/ws` | Live `pool.stats` events |
| `GET /api/pool/admin/*` | Requires `X-Pool-Admin-Key` |

Set `POOL_FEE_WALLET` to the pool treasury address (fee immature/confirmed credits).

### Payout wallet liquidity

Scheduled payouts spend from `poolwallet` (`BYZE_RPC_WALLET`). The payout engine:

- Skips `tr([...])` / `rawtr(...)` UTXOs (visible in `listunspent` but fail signing with RPC -25).
- Uses only `addr(...)` and `quantum_program(...)` descriptors for coin control.
- Applies `POOL_COINBASE_MATURITY` (default 100) to outputs ≥ `POOL_PAYOUT_COINBASE_AMOUNT_BYZ` (default 5 BYZ).
- Applies `POOL_PAYOUT_CHANGE_MINCONF` (default 1) to smaller change/consolidation outputs.

Check liquidity:

```bash
./.venv/bin/python3 scripts/pool-wallet-liquidity.py
```

Optional: merge many small change UTXOs into `POOL_FEE_WALLET` before paying (off by default):

```bash
./.venv/bin/python3 stratum-adapter/payouts.py --db "$POOL_SQLITE_PATH" --sendmany --consolidate --dry-run
```

If **blocked mature** balance is large, repair `poolwallet` / `byzed` taproot coinbase signing before those funds can pay miners. Large immature `addr(...)` coinbases unlock automatically after maturity.

Reconcile:

```bash
./scripts/pool-reconcile.py --db "$POOL_SQLITE_PATH"
```

Hashrate windows use accepted **shares** (not `hashrate_buckets`). Long windows can look high after vardiff spikes; reset the display epoch after calibration changes:

```bash
./scripts/pool-reset-hashrate-metrics.py --db "$POOL_SQLITE_PATH"
sudo systemctl restart byze-stratum-adapter.service   # optional; meta is live immediately
```

## Production vardiff

Per-worker variable difficulty is implemented in `stratum-adapter/vardiff.py` and tuned via `.env`:

| Setting | Default | Purpose |
|---------|---------|---------|
| `STRATUM_VARDIFF_TARGET_SHARES_PER_MIN` | `8` | Target accepted shares/min per worker |
| `STRATUM_VARDIFF_MAX` | `8192` | Hard cap (prevents runaway pdiff on ~1 KH/s miners) |
| `STRATUM_VARDIFF_UP_FACTOR` / `DOWN_FACTOR` | `1.12` / `0.82` | Slow up, fast down |
| `STRATUM_VARDIFF_IDLE_DECAY_*` | `120s` / `0.75` | Lower difficulty when share rate drops |
| `STRATUM_VARDIFF_WARMSTART_MEDIAN` | `1` | New miners start near pool median difficulty |
| `STRATUM_POOL_MAX_SHARES_PER_MIN` | `0` (auto) | Pool-wide share budget; raises difficulty under load |

When many miners disconnect, remaining workers decay via idle/low-SPM down-adjustment. When many join, warmstart + pool pressure prevent share floods from overwhelming the adapter.

Production capacity defaults: `STRATUM_MAX_CLIENTS=500`, `STRATUM_MAX_CONNECTIONS_PER_IP=20`, `STRATUM_MAX_WORKERS_PER_WALLET=20`.

Optional scheduled payout dry-run (enable send with `POOL_PAYOUT_AUTO_SEND=1`):

```bash
sudo cp systemd/byze-pool-payout.{service,timer} /etc/systemd/system/
sudo systemctl enable --now byze-pool-payout.timer
```

## Overload controls included

- Uvicorn request concurrency cap (`SIDECAR_LIMIT_CONCURRENCY`)
- Uvicorn max requests per worker (`SIDECAR_LIMIT_MAX_REQUESTS`)
- Redis max memory policy
- DB container resource caps (adjust in compose as needed)
- Stratum total miner cap (`STRATUM_MAX_CLIENTS`, default `100`)
- Stratum per-IP cap (`STRATUM_MAX_CONNECTIONS_PER_IP`, default `3`)
- Stratum per-wallet worker cap (`STRATUM_MAX_WORKERS_PER_WALLET`, default `5`)
- Aggressive read + handshake timeouts (`STRATUM_READ_TIMEOUT_SECONDS`, `STRATUM_HANDSHAKE_TIMEOUT_SECONDS`)
- Per-connection message-rate limiter (`STRATUM_MAX_MESSAGES_PER_WINDOW`, `STRATUM_MESSAGE_WINDOW_SECONDS`)
- Fixed initial share difficulty (`STRATUM_FIXED_SHARE_DIFFICULTY`) for stability-first rollout
- Socket line-size limit (`STRATUM_SOCKET_READ_LIMIT`) to reduce flood/oversized payload pressure

For miner-join bursts, still enforce connection limits in your Stratum layer and ramp users in stages.
