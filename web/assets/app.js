/**
 * Byze Pool dashboard — consumes nested /api/pool/stats { pool, network, ts }.
 */
const API = "/api/pool";
const STRATUM_PORT = "3333";
const POLL_MS = 10000;

const $ = (sel, root = document) => root.querySelector(sel);

let lastStats = null;
let ws = null;
let mountedKey = null;

/* ── helpers ───────────────────────────────────────────── */

function normalizeStats(raw) {
  if (!raw) return { pool: null, network: {}, ts: null };
  if (raw.pool) return { pool: raw.pool, network: raw.network || {}, ts: raw.ts };
  // legacy flat payload
  return {
    pool: {
      active_round_id: raw.active_round_id,
      pool_fee_percent: raw.pool_fee_percent,
      pool_fee_wallet: raw.pool_fee_wallet,
      total_shares_recorded: raw.total_shares_recorded,
      total_accepted_shares: raw.total_accepted_shares,
      blocks_found: raw.blocks_found,
      connected_miners: raw.connected_miners,
      hashrate: raw.hashrate || {},
      luck: raw.luck || {},
      blocks: raw.blocks || {},
      live_workers: raw.live_workers || [],
      hashrate_model: raw.hashrate_model || {},
      fee_credits_total_satoshi: raw.fee_credits_total_satoshi,
    },
    network: raw.network || {},
    ts: raw.ts,
  };
}

function fmtHashrate(hs, win) {
  if (win && !win.ready) return { text: "Warming up", warm: true };
  const n = Number(hs);
  if (!Number.isFinite(n) || n <= 0) {
    if (win && win.effective_seconds < (win.min_effective_seconds || 0)) {
      return { text: "Warming up", warm: true };
    }
    return { text: "—", warm: false };
  }
  if (n >= 1e12) return { text: (n / 1e12).toFixed(2), unit: "TH/s", warm: false };
  if (n >= 1e9) return { text: (n / 1e9).toFixed(2), unit: "GH/s", warm: false };
  if (n >= 1e6) return { text: (n / 1e6).toFixed(2), unit: "MH/s", warm: false };
  if (n >= 1e3) return { text: (n / 1e3).toFixed(2), unit: "kH/s", warm: false };
  return { text: n.toFixed(0), unit: "H/s", warm: false };
}

function fmtSats(s) {
  const n = Number(s || 0);
  if (n >= 1e8) return (n / 1e8).toFixed(4) + " BYZ";
  return n.toLocaleString() + " sats";
}

function fmtDiff(d) {
  const n = Number(d);
  if (!Number.isFinite(n)) return "—";
  if (n >= 1e12) return (n / 1e12).toFixed(3) + " T";
  if (n >= 1e9) return (n / 1e9).toFixed(3) + " G";
  if (n >= 1e6) return (n / 1e6).toFixed(3) + " M";
  if (n >= 1e3) return (n / 1e3).toFixed(3) + " k";
  return n.toFixed(6);
}

function fmtTs(ts) {
  if (!ts) return "—";
  return new Date(ts * 1000).toISOString().replace("T", " ").slice(0, 19) + " UTC";
}

function shortAddr(a, n = 14) {
  if (!a) return "—";
  const s = String(a);
  return s.length <= n + 4 ? s : s.slice(0, n) + "…";
}

function badge(status) {
  const s = String(status || "").toLowerCase();
  let cls = "neutral";
  if (["confirmed", "sent", "ok", "main"].includes(s)) cls = "ok";
  else if (["immature", "requested", "active"].includes(s)) cls = "warn";
  else if (["orphan", "failed", "bad"].includes(s)) cls = "bad";
  return `<span class="badge ${cls}">${status || "?"}</span>`;
}

function el(tag, cls, html) {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (html != null) n.innerHTML = html;
  return n;
}

const MINER_REPO = "https://github.com/powhermes/byze-miner";
const BUILD_CMD = `git clone ${MINER_REPO}.git
cd byze-miner
mkdir -p build
cd build
cmake ..
make -j$(nproc)`;

const RUN_CMD = `~/byze-miner/build/byze-miner \\
  --pool pool.byze.org:3333 \\
  --wallet YOUR_BYZE_ADDRESS \\
  --worker worker1 \\
  --threads 8`;

const EXAMPLE_CMD = `~/byze-miner/build/byze-miner \\
  --pool pool.byze.org:3333 \\
  --wallet byz1p9f7l37lf9f2s48gy9awfz8p75yt58mw2urdn46507m6wwf9car8qur3xdj \\
  --worker poolminer \\
  --threads 8`;

function mountCodeBlock(parent, label, code) {
  const wrap = el("div", "cmd-block");
  const head = el("div", "cmd-block-head");
  head.appendChild(el("span", "cmd-label", label));
  const copyBtn = el("button", "copy-btn");
  copyBtn.type = "button";
  copyBtn.textContent = "Copy";
  copyBtn.onclick = async () => {
    try {
      await navigator.clipboard.writeText(code);
      copyBtn.textContent = "Copied!";
      setTimeout(() => {
        copyBtn.textContent = "Copy";
      }, 2000);
    } catch (_) {
      copyBtn.textContent = "Failed";
      setTimeout(() => {
        copyBtn.textContent = "Copy";
      }, 2000);
    }
  };
  head.appendChild(copyBtn);
  const pre = el("pre", "cmd-pre");
  pre.textContent = code;
  wrap.appendChild(head);
  wrap.appendChild(pre);
  parent.appendChild(wrap);
}

function mountHowToMine(root) {
  const sec = el("section", "card");
  sec.id = "how-to-mine";
  sec.innerHTML = `
    <h2>How to Mine</h2>
    <p class="subtle" style="margin-bottom:12px">
      Connect the official <a href="${MINER_REPO}" target="_blank" rel="noopener">byze-miner</a>
      to this pool. Use <strong>your own</strong> Byze wallet address for payouts — not the example below.
    </p>
    <ul class="mine-facts">
      <li><strong>Pool URL:</strong> <span class="mono">pool.byze.org:3333</span></li>
      <li><strong>Algorithm:</strong> RandomX</li>
      <li><strong>Payout scheme:</strong> PROP</li>
      <li><strong>Pool fee:</strong> 0.5%</li>
      <li>Payouts are automatic after coinbase maturity</li>
    </ul>
  `;
  mountCodeBlock(sec, "Build", BUILD_CMD);
  mountCodeBlock(sec, "Run miner", RUN_CMD);
  mountCodeBlock(sec, "Example", EXAMPLE_CMD);
  root.appendChild(sec);
}

function statCard(label, value, sub = "") {
  const d = el("div", "stat");
  d.innerHTML = `<div class="k">${label}</div><div class="v">${value}</div>${sub ? `<div class="sub">${sub}</div>` : ""}`;
  return d;
}

async function apiGet(path, opts = {}) {
  const retries = opts.retries ?? 3;
  const delayMs = opts.delayMs ?? 2000;
  let lastErr;
  for (let attempt = 0; attempt < retries; attempt++) {
    try {
      const r = await fetch(API + path, { cache: "no-store", headers: { Accept: "application/json" } });
      if (r.status === 429 && attempt + 1 < retries) {
        await new Promise((res) => setTimeout(res, delayMs));
        continue;
      }
      if (!r.ok) throw new Error(`${path}: HTTP ${r.status}`);
      return r.json();
    } catch (err) {
      lastErr = err;
      if (attempt + 1 < retries) await new Promise((res) => setTimeout(res, delayMs));
    }
  }
  throw lastErr;
}

function fillTable(box, headers, rowHtmlList) {
  const tbl = document.createElement("table");
  const thead = document.createElement("thead");
  const headRow = document.createElement("tr");
  headers.forEach((h) => {
    const th = document.createElement("th");
    th.textContent = h;
    headRow.appendChild(th);
  });
  thead.appendChild(headRow);
  const tbody = document.createElement("tbody");
  rowHtmlList.forEach((html) => {
    const tr = document.createElement("tr");
    tr.innerHTML = html;
    tbody.appendChild(tr);
  });
  tbl.appendChild(thead);
  tbl.appendChild(tbody);
  box.innerHTML = "";
  box.appendChild(tbl);
}

/* ── live feed ─────────────────────────────────────────── */

function setWsLive(on) {
  const dot = $("#ws-indicator");
  if (!dot) return;
  dot.classList.toggle("live", on);
  dot.title = on ? "Live WebSocket connected" : "Polling every " + POLL_MS / 1000 + "s";
}

function setLastUpdated(ts) {
  const elu = $("#last-updated");
  if (!elu) return;
  elu.textContent = ts ? "Updated " + fmtTs(ts) : "";
}

function connectWs() {
  const proto = location.protocol === "https:" ? "wss:" : "ws:";
  const url = `${proto}//${location.host}${API}/ws`;
  try {
    ws = new WebSocket(url);
  } catch (_) {
    setWsLive(false);
    return;
  }
  ws.onopen = () => setWsLive(true);
  ws.onclose = () => {
    setWsLive(false);
    setTimeout(connectWs, 8000);
  };
  ws.onerror = () => setWsLive(false);
  ws.onmessage = (ev) => {
    try {
      const msg = JSON.parse(ev.data);
      if (msg.type === "pool.stats" && msg.data) {
        applyStats(msg.data);
      }
    } catch (_) {}
  };
}

function applyStats(raw) {
  lastStats = normalizeStats(raw);
  setLastUpdated(lastStats.ts || Math.floor(Date.now() / 1000));
  updateFooter(lastStats.pool);
  const { path } = route();
  if (!path || path === "home") refreshHomeLive();
  else if (mountedKey === routeKey()) refreshLivePanels();
}

async function pollStats() {
  try {
    const data = await apiGet("/stats");
    applyStats(data);
  } catch (_) {
    setWsLive(false);
  }
}

/* ── routing ───────────────────────────────────────────── */

function route() {
  const hash = location.hash.replace(/^#/, "") || "/";
  const parts = hash.split("/").filter(Boolean);
  const path = parts[0] || "home";
  return { path, wallet: parts[1] ? decodeURIComponent(parts[1]) : "" };
}

function routeKey() {
  const r = route();
  return r.path + "|" + r.wallet;
}

function setNavActive() {
  const { path } = route();
  document.querySelectorAll(".topnav a[data-nav]").forEach((a) => {
    const nav = a.getAttribute("data-nav");
    a.classList.toggle("active", nav === path || (path === "home" && nav === "home"));
  });
}

/* ── footer ────────────────────────────────────────────── */

function updateFooter(pool) {
  if (!pool) return;
  const fee = $("#footer-fee");
  const scheme = $("#footer-scheme");
  const chain = $("#footer-chain");
  if (scheme) scheme.textContent = pool.scheme || "PROP";
  if (fee) fee.textContent = `Pool fee ${pool.pool_fee_percent ?? 0}%`;
  if (chain && lastStats?.network?.chain) {
    chain.textContent = `Chain ${lastStats.network.chain} · height ${lastStats.network.height ?? "—"}`;
  }
}

/* ── home dashboard ────────────────────────────────────── */

function hashratePill(label, hs, win) {
  const f = fmtHashrate(hs, win);
  const cls = f.warm ? "hash-pill warming" : "hash-pill";
  const unit = f.unit ? ` ${f.unit}` : "";
  return `<span class="${cls}">${label}<strong>${f.text}${unit}</strong></span>`;
}

function mountHome(root) {
  root.innerHTML = `
    <h1>Pool Dashboard</h1>
    <p class="subtle">PROP rewards · live pool &amp; network stats</p>

    <section class="card highlight" id="hero-card">
      <h2>Pool hashrate</h2>
      <div class="hero-hash" id="hero-1m">—<span class="unit">H/s</span></div>
      <div class="hash-row" id="hero-windows"></div>
    </section>

    <div class="layout-2">
      <section class="card">
        <h2>Network</h2>
        <div class="grid" id="network-grid"></div>
      </section>
      <section class="card">
        <h2>Pool</h2>
        <div class="grid" id="pool-grid"></div>
        <p class="mono wallet-chip" id="fee-wallet-row" style="margin-top:10px;display:none"></p>
      </section>
    </div>

    <section class="card">
      <h2>Blocks</h2>
      <div class="grid grid-wide" id="blocks-grid"></div>
      <p class="subtle" id="last-block-line" style="margin-top:8px"></p>
    </section>

    <section class="card">
      <h2>Live workers <span class="badge neutral" id="live-count">0</span></h2>
      <div id="live-workers-table"><p class="empty pulse">Waiting for miners…</p></div>
    </section>

    <section class="card">
      <h2>Miner lookup</h2>
      <div class="lookup">
        <input type="text" id="wallet-lookup" placeholder="byz1… wallet address" autocomplete="off">
        <button type="button" id="wallet-lookup-btn">View account</button>
      </div>
    </section>

    <section class="card">
      <h2>Top miners (24h)</h2>
      <div id="top-miners"><p class="empty pulse">Loading…</p></div>
    </section>

    <div id="how-to-mine-mount"></div>
  `;

  $("#wallet-lookup-btn", root).onclick = () => {
    const w = $("#wallet-lookup", root).value.trim();
    if (w) location.hash = `#/account/${encodeURIComponent(w)}`;
  };
  $("#wallet-lookup", root).onkeydown = (e) => {
    if (e.key === "Enter") $("#wallet-lookup-btn", root).click();
  };

  const howMount = $("#how-to-mine-mount", root);
  if (howMount) mountHowToMine(howMount);

  loadTopMiners();
  refreshHomeLive();
}

function refreshHomeLive() {
  const data = lastStats;
  const pool = data?.pool;
  const net = data?.network || {};
  if (!pool) return;

  const model = pool.hashrate_model || {};
  const wins = model.windows || {};
  const hr = pool.hashrate || {};

  const f1 = fmtHashrate(hr["1m"], wins["1m"]);
  const hero = $("#hero-1m");
  if (hero) {
    hero.innerHTML = `${f1.text}<span class="unit">${f1.unit || (f1.warm ? "" : "H/s")}</span>`;
  }

  const row = $("#hero-windows");
  if (row) {
    row.innerHTML =
      hashratePill("1 minute", hr["1m"], wins["1m"]) +
      hashratePill("1 hour", hr["1h"], wins["1h"]) +
      hashratePill("24 hours", hr["24h"], wins["24h"]);
  }

  const ng = $("#network-grid");
  if (ng) {
    ng.innerHTML = "";
    ng.appendChild(statCard("Chain", net.chain ?? "—"));
    ng.appendChild(statCard("Height", net.height != null ? String(net.height) : "—"));
    ng.appendChild(statCard("Difficulty", fmtDiff(net.difficulty)));
  }

  const pg = $("#pool-grid");
  if (pg) {
    pg.innerHTML = "";
    pg.appendChild(statCard("Miners online", String(pool.connected_miners ?? 0)));
    pg.appendChild(statCard("Pool luck", (pool.luck?.percent ?? "—") + "%"));
    pg.appendChild(statCard("Pool fee", (pool.pool_fee_percent ?? 0) + "%"));
    pg.appendChild(statCard("Fee collected", fmtSats(pool.fee_credits_total_satoshi)));
    pg.appendChild(statCard("Round", "#" + (pool.active_round_id ?? "—")));
    pg.appendChild(statCard("Round shares", String(pool.round?.accepted_shares ?? "—")));
  }

  const fw = $("#fee-wallet-row");
  if (fw && pool.pool_fee_wallet) {
    fw.style.display = "flex";
    fw.innerHTML = `<span>Fee wallet</span><span class="mono">${pool.pool_fee_wallet}</span>`;
  }

  const bg = $("#blocks-grid");
  if (bg) {
    bg.innerHTML = "";
    bg.appendChild(statCard("Blocks found", String(pool.blocks_found ?? 0)));
    bg.appendChild(statCard("Immature", String(pool.blocks?.immature ?? 0)));
    const st = pool.blocks?.last_status;
    bg.appendChild(statCard("Last block", pool.blocks?.last_height != null ? "#" + pool.blocks.last_height : "—", st ? badge(st) : ""));
  }

  const lbl = $("#last-block-line");
  if (lbl && pool.blocks?.last_hash) {
    lbl.innerHTML =
      `Last hash <span class="mono">${shortAddr(pool.blocks.last_hash, 20)}</span> · ` +
      `${badge(pool.blocks.last_status || "unknown")} · ${fmtTs(pool.blocks.last_at)}`;
  }

  renderLiveWorkers(pool.live_workers || []);
}

function renderLiveWorkers(workers) {
  const box = $("#live-workers-table");
  const cnt = $("#live-count");
  if (cnt) cnt.textContent = String(workers.length);
  if (!box) return;
  if (!workers.length) {
    box.innerHTML = '<p class="empty">No miners connected</p>';
    return;
  }
  const tbl = document.createElement("table");
  tbl.innerHTML = "<tr><th>Worker</th><th>Wallet</th><th>Diff</th><th>IP</th></tr>";
  workers.forEach((w) => {
    const tr = document.createElement("tr");
    const wname = w.worker || "default";
    tr.innerHTML = `
      <td class="mono">${wname}</td>
      <td><a href="#/account/${encodeURIComponent(w.wallet)}">${shortAddr(w.wallet, 18)}</a></td>
      <td>${Number(w.difficulty || 0).toLocaleString()}</td>
      <td class="mono">${w.ip || "—"}</td>`;
    tbl.appendChild(tr);
  });
  box.innerHTML = "";
  box.appendChild(tbl);
}

async function loadTopMiners() {
  const box = $("#top-miners");
  if (!box) return;
  try {
    const data = await apiGet("/miners?window=86400&limit=10");
    const miners = data.miners || [];
    if (!miners.length) {
      box.innerHTML = '<p class="empty">No miners in the last 24h</p>';
      return;
    }
    const tbl = document.createElement("table");
    tbl.innerHTML = "<tr><th>Wallet</th><th>Shares</th><th>Work</th></tr>";
    miners.forEach((m) => {
      const tr = document.createElement("tr");
      tr.innerHTML = `
        <td><a href="#/account/${encodeURIComponent(m.wallet)}">${shortAddr(m.wallet, 20)}</a></td>
        <td>${m.accepted_shares}</td>
        <td>${Number(m.difficulty_units).toLocaleString()}</td>`;
      tbl.appendChild(tr);
    });
    box.innerHTML = "";
    box.appendChild(tbl);
  } catch (_) {
    box.innerHTML = '<p class="empty">Could not load miners</p>';
  }
}

/* ── account page ──────────────────────────────────────── */

function mountAccount(root, wallet) {
  root.innerHTML = `
    <h1>Miner account</h1>
    <p class="mono wallet-chip">${wallet}</p>
    <div class="grid" id="acct-stats"></div>
    <section class="card"><h2>Workers</h2><div id="acct-workers"><p class="empty pulse">Loading…</p></div></section>
    <section class="card"><h2>Payout estimate</h2><div id="acct-est"></div></section>
    <section class="card"><h2>Payments</h2><div id="acct-pays"><p class="empty pulse">Loading…</p></div></section>
  `;
  loadAccountData(wallet);
}

async function loadAccountData(wallet) {
  try {
    const [miner, est, pays] = await Promise.all([
      apiGet(`/miner/${encodeURIComponent(wallet)}`),
      apiGet(`/miner/${encodeURIComponent(wallet)}/estimate`),
      apiGet(`/miner/${encodeURIComponent(wallet)}/payouts?limit=20`),
    ]);

    const g = $("#acct-stats");
    if (g) {
      g.innerHTML = "";
      g.appendChild(statCard("Immature", fmtSats(miner.immature_satoshi)));
      g.appendChild(statCard("Confirmed", fmtSats(miner.confirmed_satoshi)));
      g.appendChild(statCard("Accepted shares", String(miner.accepted_shares)));
      g.appendChild(statCard("Round share %", (est.round_share_percent ?? "—") + "%"));
    }

    const wbox = $("#acct-workers");
    if (wbox) {
      const workers = miner.workers || [];
      if (!workers.length) {
        wbox.innerHTML = '<p class="empty">No workers</p>';
      } else {
        const tbl = document.createElement("table");
        tbl.innerHTML = "<tr><th>Worker</th><th>Shares</th><th>Last share</th></tr>";
        workers.forEach((w) => {
          const tr = document.createElement("tr");
          tr.innerHTML = `<td>${w.worker}</td><td>${w.accepted_shares}</td><td>${fmtTs(w.last_share_at)}</td>`;
          tbl.appendChild(tr);
        });
        wbox.innerHTML = "";
        wbox.appendChild(tbl);
      }
    }

    const estEl = $("#acct-est");
    if (estEl) {
      estEl.innerHTML = `
        <p>Est. credit if block found now: <strong>${fmtSats(est.estimated_next_block_credit_satoshi)}</strong></p>
        <p class="subtle">Min payout ${fmtSats(est.min_payout_satoshi)} · maturity ETA ~${Math.round((est.eta_confirm_seconds || 0) / 3600)}h</p>`;
    }

    const pbox = $("#acct-pays");
    if (pbox) {
      const list = pays.payouts || [];
      if (!list.length) {
        pbox.innerHTML = '<p class="empty">No payments yet</p>';
      } else {
        const tbl = document.createElement("table");
        tbl.innerHTML = "<tr><th>When</th><th>Amount</th><th>Status</th><th>Tx</th></tr>";
        list.forEach((p) => {
          const tx = p.txid
            ? p.explorer_url
              ? `<a href="${p.explorer_url}" target="_blank" rel="noopener">${shortAddr(p.txid, 12)}</a>`
              : shortAddr(p.txid, 16)
            : "—";
          const tr = document.createElement("tr");
          tr.innerHTML = `<td>${fmtTs(p.created_at)}</td><td>${fmtSats(p.amount_satoshi)}</td><td>${badge(p.status)}</td><td>${tx}</td>`;
          tbl.appendChild(tr);
        });
        pbox.innerHTML = "";
        pbox.appendChild(tbl);
      }
    }
  } catch (_) {
    const app = $("#app");
    if (app) app.appendChild(el("p", "subtle", "Could not load miner data."));
  }
}

/* ── blocks page ───────────────────────────────────────── */

function mountBlocks(root) {
  root.innerHTML = `
    <h1>Blocks found</h1>
    <p class="subtle">Pool-discovered blocks · immature until coinbase matures</p>
    <section class="card" id="blocks-table"><p class="empty pulse">Loading…</p></section>
  `;
  loadBlocks();
}

async function loadBlocks() {
  const box = $("#blocks-table");
  if (!box) return;
  try {
    const data = await apiGet("/blocks?limit=50");
    const blocks = data.blocks || [];
    if (!blocks.length) {
      box.innerHTML = '<p class="empty">No blocks yet</p>';
      return;
    }
    const tbl = document.createElement("table");
    tbl.innerHTML =
      "<tr><th>Height</th><th>Status</th><th>Conf</th><th>Reward</th><th>Finder</th><th>Hash</th><th>Found</th></tr>";
    blocks.forEach((b) => {
      const tr = document.createElement("tr");
      const hashCell = b.explorer_url
        ? `<a href="${b.explorer_url}" target="_blank" rel="noopener">${shortAddr(b.block_hash, 16)}</a>`
        : shortAddr(b.block_hash, 16);
      tr.innerHTML = `
        <td>${b.height}</td>
        <td>${badge(b.status)}</td>
        <td>${b.confirmations ?? 0}</td>
        <td>${fmtSats(b.reward_satoshi)}</td>
        <td class="mono">${shortAddr(b.miner_wallet, 14)}</td>
        <td class="mono">${hashCell}</td>
        <td>${fmtTs(b.found_at)}</td>`;
      tbl.appendChild(tr);
    });
    box.innerHTML = "";
    box.appendChild(tbl);
  } catch (_) {
    box.innerHTML = '<p class="empty">Failed to load blocks</p>';
  }
}

/* ── payments page ─────────────────────────────────────── */

function mountPayments(root) {
  root.innerHTML = `
    <h1>Pool payments</h1>
    <p class="subtle">Payout history</p>
    <section class="card" id="pay-table"><p class="empty pulse">Loading…</p></section>
  `;
  loadPayments();
}

async function loadPayments() {
  const box = $("#pay-table");
  if (!box) return;
  const slowTimer = setTimeout(() => {
    if (box.querySelector(".pulse")) {
      box.innerHTML = '<p class="empty pulse">Loading payouts (pool may be busy)…</p>';
    }
  }, 4000);
  try {
    const data = await apiGet("/payouts?limit=50", { retries: 4, delayMs: 2500 });
    const payouts = data.payouts || [];
    if (!payouts.length) {
      box.innerHTML = '<p class="empty">No payouts yet</p>';
      return;
    }
    const rows = payouts.map((p) => {
      const tx =
        p.txid && p.explorer_url
          ? `<a href="${p.explorer_url}" target="_blank" rel="noopener">${shortAddr(p.txid, 12)}</a>`
          : p.txid
            ? shortAddr(p.txid, 12)
            : "—";
      return `
        <td>${fmtTs(p.created_at)}</td>
        <td class="mono"><a href="#/account/${encodeURIComponent(p.wallet)}">${shortAddr(p.wallet, 16)}</a></td>
        <td>${fmtSats(p.amount_satoshi)}</td>
        <td>${badge(p.status)}</td>
        <td>${tx}</td>`;
    });
    fillTable(box, ["When", "Wallet", "Amount", "Status", "Tx"], rows);
  } catch (_) {
    box.innerHTML =
      '<p class="empty">Failed to load payments — the pool API is busy. <a href="javascript:location.reload()">Retry</a></p>';
  } finally {
    clearTimeout(slowTimer);
  }
}

/* ── help / admin ──────────────────────────────────────── */

function mountHelp(root) {
  root.innerHTML = `
    <h1>Mining help</h1>
    <p class="subtle">Byze RandomX · quantum-signed blocks · PROP pool</p>
    <p class="subtle"><a href="#/">← Dashboard</a> includes step-by-step <strong>How to Mine</strong> with copy buttons.</p>
    <div id="help-how-mount"></div>
    <section class="card">
      <h2>Stratum</h2>
      <pre>stratum+tcp://${location.hostname}:${STRATUM_PORT}
Wallet: byz1….worker_name
Password: x</pre>
    </section>
    <section class="card">
      <h2>Rewards</h2>
      <p>Shares are credited per round (PROP). Block rewards are immature until coinbase maturity, then move to confirmed balance. Payouts run when balance exceeds the pool minimum.</p>
    </section>
    <section class="card">
      <h2>API</h2>
      <pre>${API}/stats
${API}/miner/&lt;wallet&gt;
${API}/blocks
${API}/payouts
WS ${API}/ws</pre>
    </section>
  `;
  const howMount = $("#help-how-mount", root);
  if (howMount) mountHowToMine(howMount);
}

function mountAdmin(root) {
  root.innerHTML = `
    <h1>Admin</h1>
    <p class="subtle">Requires X-Pool-Admin-Key</p>
    <div class="lookup">
      <input type="password" id="admin-key" placeholder="Admin API key" autocomplete="off">
      <button type="button" id="admin-load">Load summary</button>
      <button type="button" id="admin-reset-hr">Reset hashrate epoch</button>
    </div>
    <section class="card" id="admin-out"><p class="empty">Enter key and load</p></section>
  `;
  $("#admin-load", root).onclick = () => adminFetch("/admin/summary");
  $("#admin-reset-hr", root).onclick = () => adminFetch("/admin/hashrate/reset", "POST");
}

async function adminFetch(path, method = "GET") {
  const out = $("#admin-out");
  const key = $("#admin-key")?.value;
  if (!key) {
    out.innerHTML = '<p class="empty">API key required</p>';
    return;
  }
  out.innerHTML = '<p class="empty pulse">Loading…</p>';
  try {
    const r = await fetch(API + path, {
      method,
      headers: { "X-Pool-Admin-Key": key, Accept: "application/json" },
    });
    const j = await r.json();
    out.innerHTML = `<pre>${JSON.stringify(j, null, 2)}</pre>`;
    if (method === "POST") pollStats();
  } catch (_) {
    out.innerHTML = '<p class="empty">Request failed</p>';
  }
}

/* ── router ────────────────────────────────────────────── */

function refreshLivePanels() {
  const { path } = route();
  if (path === "home") refreshHomeLive();
}

function renderRoute(force = false) {
  const app = $("#app");
  if (!app) return;
  const key = routeKey();
  if (!force && key === mountedKey) {
    refreshLivePanels();
    setNavActive();
    return;
  }
  mountedKey = key;
  app.innerHTML = "";
  setNavActive();

  const { path, wallet } = route();
  if (path === "account" && wallet) return mountAccount(app, wallet);
  if (path === "blocks") return mountBlocks(app);
  if (path === "payments") return mountPayments(app);
  if (path === "help") return mountHelp(app);
  if (path === "admin") return mountAdmin(app);
  return mountHome(app);
}

function boot() {
  connectWs();
  pollStats();
  setInterval(pollStats, POLL_MS);
  window.addEventListener("hashchange", () => renderRoute(true));
  renderRoute(true);
}

boot();
