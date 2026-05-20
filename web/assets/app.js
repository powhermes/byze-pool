const API = "/api/pool";
const STRATUM_PORT = "3333";

function $(sel) {
  return document.querySelector(sel);
}

function el(tag, cls, text) {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (text != null) n.textContent = text;
  return n;
}

function fmtHash(h) {
  if (h == null || h === "") return "—";
  const n = Number(h);
  if (n >= 1e9) return (n / 1e9).toFixed(2) + " GH/s";
  if (n >= 1e6) return (n / 1e6).toFixed(2) + " MH/s";
  if (n >= 1e3) return (n / 1e3).toFixed(2) + " kH/s";
  return n.toFixed(0) + " H/s";
}

function fmtSats(s) {
  const n = Number(s || 0);
  return (n / 1e8).toFixed(8) + " BYZ";
}

function fmtTs(ts) {
  if (!ts) return "—";
  return new Date(ts * 1000).toISOString().replace("T", " ").slice(0, 19);
}

function badge(status) {
  const s = String(status || "").toLowerCase();
  let cls = "neutral";
  if (s === "confirmed" || s === "sent" || s === "ok") cls = "ok";
  else if (s === "immature" || s === "requested") cls = "warn";
  else if (s === "orphan" || s === "failed") cls = "bad";
  return `<span class="badge ${cls}">${status || "?"}</span>`;
}

async function apiGet(path) {
  const r = await fetch(API + path, { cache: "no-store", headers: { Accept: "application/json" } });
  if (!r.ok) throw new Error(`${path}: ${r.status}`);
  return r.json();
}

let lastStats = null;
let ws = null;

function setWsLive(on) {
  const dot = $("#ws-indicator");
  if (!dot) return;
  dot.classList.toggle("live", on);
  dot.title = on ? "Live WebSocket" : "Polling fallback";
}

function connectWs() {
  const proto = location.protocol === "https:" ? "wss:" : "ws:";
  const url = `${proto}//${location.host}${API}/ws`;
  try {
    ws = new WebSocket(url);
  } catch (e) {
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
      if (msg.type === "pool.stats") {
        lastStats = msg.data;
        renderCurrentRoute();
      }
    } catch (_) {}
  };
}

function route() {
  const hash = location.hash.replace(/^#/, "") || "/";
  const parts = hash.split("/").filter(Boolean);
  return { path: parts[0] || "", wallet: parts[1] || "" };
}

function setNavActive() {
  const { path } = route();
  document.querySelectorAll(".topnav a").forEach((a) => {
    const href = a.getAttribute("href") || "";
    a.classList.toggle("active", href === `#/${path}` || (path === "" && href === "#/"));
  });
}

function statCard(k, v) {
  const d = el("div", "stat");
  d.innerHTML = `<div class="k">${k}</div><div class="v">${v}</div>`;
  return d;
}

async function pageHome(root) {
  root.appendChild(el("h1", null, "Pool Dashboard"));
  root.appendChild(el("p", "subtle", "PROP mining pool — live stats"));

  const lookup = el("div", "card");
  lookup.innerHTML = "<h2>Miner lookup</h2>";
  const row = el("div", "lookup");
  const inp = document.createElement("input");
  inp.placeholder = "byz1… wallet address";
  inp.id = "wallet-lookup";
  const btn = el("button", null, "View account");
  btn.onclick = () => {
    const w = inp.value.trim();
    if (w) location.hash = `#/account/${encodeURIComponent(w)}`;
  };
  row.appendChild(inp);
  row.appendChild(btn);
  lookup.appendChild(row);
  root.appendChild(lookup);

  const grid = el("div", "grid");
  grid.id = "home-stats";
  root.appendChild(grid);

  const minersCard = el("div", "card");
  minersCard.innerHTML = "<h2>Top miners (24h)</h2><div id='top-miners'>Loading…</div>";
  root.appendChild(minersCard);

  const connect = el("div", "card");
  connect.innerHTML = `<h2>Connect</h2><pre>stratum+tcp://${location.hostname}:${STRATUM_PORT}
Wallet: YOUR_ADDRESS.worker_name
Pass: x</pre>`;
  root.appendChild(connect);

  renderHomeStats();
  try {
    const miners = await apiGet("/miners?window=86400&limit=10");
    const box = $("#top-miners");
    if (!miners.miners || !miners.miners.length) {
      box.textContent = "No miners yet.";
      return;
    }
    const tbl = document.createElement("table");
    tbl.innerHTML = "<tr><th>Wallet</th><th>Shares</th><th>Diff units</th></tr>";
    miners.miners.forEach((m) => {
      const tr = document.createElement("tr");
      const w = m.wallet.slice(0, 12) + "…";
      tr.innerHTML = `<td><a href="#/account/${encodeURIComponent(m.wallet)}">${w}</a></td><td>${m.accepted_shares}</td><td>${m.difficulty_units.toFixed(0)}</td>`;
      tbl.appendChild(tr);
    });
    box.innerHTML = "";
    box.appendChild(tbl);
  } catch (e) {
    $("#top-miners").textContent = "Could not load miners.";
  }
}

function renderHomeStats() {
  const grid = $("#home-stats");
  if (!grid) return;
  grid.innerHTML = "";
  const data = lastStats;
  if (!data || !data.pool) {
    grid.appendChild(statCard("Status", "Loading…"));
    return;
  }
  const p = data.pool;
  const n = data.network || {};
  grid.appendChild(statCard("Pool hashrate (1h)", fmtHash(p.hashrate?.["1h"])));
  grid.appendChild(statCard("Miners online", String(p.connected_miners ?? 0)));
  grid.appendChild(statCard("Network height", String(n.height ?? "—")));
  grid.appendChild(statCard("Blocks found", String(p.blocks_found ?? 0)));
  grid.appendChild(statCard("Pool luck", (p.luck?.percent ?? "—") + "%"));
  grid.appendChild(statCard("Immature blocks", String(p.blocks?.immature ?? 0)));
  grid.appendChild(statCard("Active round", String(p.active_round_id ?? "—")));
  grid.appendChild(statCard("Accepted shares", String(p.total_accepted_shares ?? 0)));
  const fee = $("#footer-fee");
  if (fee) fee.textContent = `Fee ${p.pool_fee_percent ?? 0}%`;
}

async function pageAccount(root, wallet) {
  root.appendChild(el("h1", null, "Miner account"));
  root.appendChild(el("p", "mono", wallet));

  const grid = el("div", "grid");
  grid.id = "acct-stats";
  root.appendChild(grid);

  const workersCard = el("div", "card");
  workersCard.innerHTML = "<h2>Workers</h2><div id='acct-workers'>…</div>";
  root.appendChild(workersCard);

  const estCard = el("div", "card");
  estCard.innerHTML = "<h2>Payout estimate</h2><div id='acct-est'>…</div>";
  root.appendChild(estCard);

  const payCard = el("div", "card");
  payCard.innerHTML = "<h2>Payments</h2><div id='acct-pays'>…</div>";
  root.appendChild(payCard);

  try {
    const [miner, est, pays] = await Promise.all([
      apiGet(`/miner/${encodeURIComponent(wallet)}`),
      apiGet(`/miner/${encodeURIComponent(wallet)}/estimate`),
      apiGet(`/miner/${encodeURIComponent(wallet)}/payouts?limit=20`),
    ]);
    const g = $("#acct-stats");
    g.appendChild(statCard("Immature", fmtSats(miner.immature_satoshi)));
    g.appendChild(statCard("Confirmed", fmtSats(miner.confirmed_satoshi)));
    g.appendChild(statCard("Accepted shares", String(miner.accepted_shares)));
    g.appendChild(statCard("Round share %", String(est.round_share_percent ?? "—")));

    const wbox = $("#acct-workers");
    if (!miner.workers || !miner.workers.length) {
      wbox.textContent = "No workers.";
    } else {
      const tbl = document.createElement("table");
      tbl.innerHTML = "<tr><th>Worker</th><th>Shares</th><th>Last share</th></tr>";
      miner.workers.forEach((w) => {
        const tr = document.createElement("tr");
        tr.innerHTML = `<td>${w.worker}</td><td>${w.accepted_shares}</td><td>${fmtTs(w.last_share_at)}</td>`;
        tbl.appendChild(tr);
      });
      wbox.innerHTML = "";
      wbox.appendChild(tbl);
    }

    $("#acct-est").innerHTML = `
      <p>Est. credit if block found now: <strong>${fmtSats(est.estimated_next_block_credit_satoshi)}</strong></p>
      <p>Min payout: ${fmtSats(est.min_payout_satoshi)} · ETA confirm ~${Math.round((est.eta_confirm_seconds || 0) / 3600)}h</p>
    `;

    const pbox = $("#acct-pays");
    if (!pays.payouts || !pays.payouts.length) {
      pbox.textContent = "No payments yet.";
    } else {
      const tbl = document.createElement("table");
      tbl.innerHTML = "<tr><th>When</th><th>Amount</th><th>Status</th><th>Tx</th></tr>";
      pays.payouts.forEach((p) => {
        const tr = document.createElement("tr");
        const tx = p.txid
          ? p.explorer_url
            ? `<a href="${p.explorer_url}" target="_blank" rel="noopener">${String(p.txid).slice(0, 10)}…</a>`
            : String(p.txid).slice(0, 16) + "…"
          : "—";
        tr.innerHTML = `<td>${fmtTs(p.created_at)}</td><td>${fmtSats(p.amount_satoshi)}</td><td>${badge(p.status)}</td><td>${tx}</td>`;
        tbl.appendChild(tr);
      });
      pbox.innerHTML = "";
      pbox.appendChild(tbl);
    }
  } catch (e) {
    root.appendChild(el("p", "subtle", "Could not load miner data."));
  }
}

async function pageBlocks(root) {
  root.appendChild(el("h1", null, "Blocks found"));
  const box = el("div", "card");
  box.id = "blocks-table";
  box.textContent = "Loading…";
  root.appendChild(box);
  try {
    const data = await apiGet("/blocks?limit=50");
    const tbl = document.createElement("table");
    tbl.innerHTML = "<tr><th>Height</th><th>Status</th><th>Reward</th><th>Finder</th><th>Hash</th></tr>";
    (data.blocks || []).forEach((b) => {
      const tr = document.createElement("tr");
      const hashLink = b.explorer_url
        ? `<a href="${b.explorer_url}" target="_blank" rel="noopener">${String(b.block_hash).slice(0, 14)}…</a>`
        : String(b.block_hash).slice(0, 14) + "…";
      tr.innerHTML = `<td>${b.height}</td><td>${badge(b.status)}</td><td>${fmtSats(b.reward_satoshi)}</td><td class="mono">${(b.miner_wallet || "").slice(0, 14)}…</td><td>${hashLink}</td>`;
      tbl.appendChild(tr);
    });
    box.innerHTML = "";
    box.appendChild(tbl);
  } catch (e) {
    box.textContent = "Failed to load blocks.";
  }
}

async function pagePayments(root) {
  root.appendChild(el("h1", null, "Pool payments"));
  const box = el("div", "card");
  box.id = "pay-table";
  box.textContent = "Loading…";
  root.appendChild(box);
  try {
    const data = await apiGet("/payouts?limit=50");
    const tbl = document.createElement("table");
    tbl.innerHTML = "<tr><th>When</th><th>Wallet</th><th>Amount</th><th>Status</th><th>Tx</th></tr>";
    (data.payouts || []).forEach((p) => {
      const tr = document.createElement("tr");
      const tx = p.txid && p.explorer_url
        ? `<a href="${p.explorer_url}" target="_blank" rel="noopener">${String(p.txid).slice(0, 12)}…</a>`
        : "—";
      tr.innerHTML = `<td>${fmtTs(p.created_at)}</td><td class="mono">${String(p.wallet).slice(0, 16)}…</td><td>${fmtSats(p.amount_satoshi)}</td><td>${badge(p.status)}</td><td>${tx}</td>`;
      tbl.appendChild(tr);
    });
    box.innerHTML = "";
    box.appendChild(tbl);
  } catch (e) {
    box.textContent = "Failed to load payments.";
  }
}

function pageHelp(root) {
  root.appendChild(el("h1", null, "Mining help"));
  root.appendChild(el("p", "subtle", "Byze RandomX pool — quantum-signed blocks"));
  const c = el("div", "card");
  c.innerHTML = `
    <h2>Stratum</h2>
    <pre>stratum+tcp://${location.hostname}:${STRATUM_PORT}
Wallet: byz1….worker_name
Password: x</pre>
    <h2>Rewards</h2>
    <p>PROP distribution per round. Immature until coinbase matures, then confirmed balance. Payouts sent when above pool minimum threshold.</p>
    <h2>API</h2>
    <pre>${API}/stats
${API}/miner/&lt;wallet&gt;
${API}/blocks
${API}/ws</pre>
  `;
  root.appendChild(c);
}

async function pageAdmin(root) {
  root.appendChild(el("h1", null, "Admin"));
  const keyInp = document.createElement("input");
  keyInp.type = "password";
  keyInp.placeholder = "X-Pool-Admin-Key";
  keyInp.id = "admin-key";
  const btn = el("button", null, "Load summary");
  const out = el("div", "card");
  out.id = "admin-out";
  root.appendChild(keyInp);
  root.appendChild(btn);
  root.appendChild(out);
  btn.onclick = async () => {
    out.textContent = "Loading…";
    try {
      const r = await fetch(`${API}/admin/summary`, {
        headers: { "X-Pool-Admin-Key": keyInp.value },
      });
      const j = await r.json();
      out.innerHTML = `<pre>${JSON.stringify(j, null, 2)}</pre>`;
    } catch (e) {
      out.textContent = "Admin API failed (check key / POOL_ADMIN_KEY).";
    }
  };
}

function renderCurrentRoute() {
  const app = $("#app");
  if (!app) return;
  app.innerHTML = "";
  setNavActive();
  const { path, wallet } = route();
  if (path === "account" && wallet) return pageAccount(app, decodeURIComponent(wallet));
  if (path === "blocks") return pageBlocks(app);
  if (path === "payments") return pagePayments(app);
  if (path === "help") return pageHelp(app);
  if (path === "admin") return pageAdmin(app);
  return pageHome(app);
}

async function pollStatsFallback() {
  try {
    const data = await apiGet("/stats");
    lastStats = data;
    renderCurrentRoute();
  } catch (_) {}
}

function boot() {
  connectWs();
  pollStatsFallback();
  setInterval(pollStatsFallback, 15000);
  window.addEventListener("hashchange", renderCurrentRoute);
  renderCurrentRoute();
}

boot();
