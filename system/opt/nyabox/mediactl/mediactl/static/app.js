"use strict";
// ---------------------------------------------------------------- helpers
const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const main = $("#main");
let timer = null;
let view = null;

function bytes(n, dec = 1) {
  if (n == null) return "–";
  const u = ["B", "KB", "MB", "GB", "TB"]; let i = 0; n = Number(n);
  while (Math.abs(n) >= 1024 && i < u.length - 1) { n /= 1024; i++; }
  return `${n.toFixed(i ? dec : 0)} ${u[i]}`;
}
const rate = (n) => bytes(n) + "/s";
function dur(s) {
  if (s == null || !isFinite(s)) return "–";
  s = Math.max(0, Math.round(s));
  const d = Math.floor(s / 86400), h = Math.floor(s % 86400 / 3600), m = Math.floor(s % 3600 / 60);
  if (d) return `${d}d ${h}h`; if (h) return `${h}h ${m}m`; if (m) return `${m}m`; return `${s}s`;
}
const ago = (t) => t ? dur(Date.now() / 1000 - t) + " ago" : "never";
const pctBar = (p, cls = "") => `<div class="bar ${cls || (p > 90 ? "bad" : p > 75 ? "warn" : "")}"><i style="width:${Math.min(100, p || 0)}%"></i></div>`;
const fileName = (p) => p.split("/").pop();
const dirName = (p) => p.split("/").slice(0, -1).join("/");
// Which configured library root/drive a path falls under - mirrors encoder.library_root_for().
function rootFor(path, roots) {
  let best = "";
  for (const r of roots || []) {
    const rr = r.replace(/\/$/, "");
    if (path.startsWith(rr + "/") && rr.length > best.length) best = rr;
  }
  return best || dirName(path);
}
function pathCell(p) { return `<td class="path">${esc(fileName(p))}<div class="dir">${esc(dirName(p))}</div></td>`; }

function toast(msg, bad = false) {
  const d = document.createElement("div"); d.textContent = msg; if (bad) d.className = "bad";
  $("#toast").append(d); setTimeout(() => d.remove(), 4000);
}

async function api(path, opts = {}) {
  const o = { headers: {}, ...opts };
  if (o.body && typeof o.body !== "string") { o.body = JSON.stringify(o.body); o.headers["Content-Type"] = "application/json"; }
  const r = await fetch(path, o);
  if (r.status === 401 && path !== "/api/login") { showLogin(); throw new Error("login required"); }
  const data = r.headers.get("content-type")?.includes("json") ? await r.json() : await r.text();
  if (!r.ok) throw new Error(data?.detail || data || r.statusText);
  return data;
}
async function act(fn, okMsg) {
  try { const r = await fn(); if (okMsg) toast(okMsg); return r; } catch (e) { toast(e.message, true); }
}

// ---------------------------------------------------------------- login
function showLogin() { $("#login").classList.remove("hidden"); $("#loginPw").focus(); clearInterval(timer); }
function showForcePw() { $("#forcepw").classList.remove("hidden"); clearInterval(timer); }

// After a successful login (or on page load, if the session cookie is still valid): block on a
// forced password change if the dashboard/qBittorrent are still on their default password.
async function afterAuth() {
  let st;
  try { st = await api("/api/account"); } catch { return; } // 401 already called showLogin()
  document.body.classList.toggle("viewer", st.role === "viewer");
  $("#login").classList.add("hidden");
  if (st.must_change_password) {
    $("#fpQbitUser").value = st.qbit_username; $("#fpJellyfinUser").textContent = st.jellyfin_username;
    showForcePw(); return;
  }
  $("#forcepw").classList.add("hidden");
  route();
}

$("#loginForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  try {
    await api("/api/login", { method: "POST", body: { password: $("#loginPw").value } });
    $("#loginErr").textContent = "";
    await afterAuth();
  } catch (err) { $("#loginErr").textContent = err.message; }
});

$("#logoutBtn").onclick = () => api("/api/logout", { method: "POST" }).then(showLogin);

$("#forcePwForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  try {
    await api("/api/account/credentials", { method: "POST", body: {
      admin_password: $("#fpAdminPw").value,
      qbit_username: $("#fpQbitUser").value,
      qbit_password: $("#fpQbitPw").value,
      jellyfin_password: $("#fpJellyfinPw").value,
    } });
    $("#forcePwErr").textContent = "";
    $("#forcepw").classList.add("hidden");
    route();
  } catch (err) { $("#forcePwErr").textContent = err.message; }
});

// ---------------------------------------------------------------- router
const views = {};
const ADMIN_ONLY_VIEWS = new Set(["duplicates", "hashcat", "logs", "settings"]);
function route() {
  const name = (location.hash || "#overview").slice(1);
  view = views[name] && !(document.body.classList.contains("viewer") && ADMIN_ONLY_VIEWS.has(name)) ? name : "overview";
  $$("#nav a").forEach((a) => a.classList.toggle("active", a.getAttribute("href") === "#" + view));
  clearInterval(timer);
  main.innerHTML = `<div class="empty">Loading…</div>`;
  views[view]();
}
window.addEventListener("hashchange", route);
function every(ms, fn) { clearInterval(timer); fn(); timer = setInterval(() => { if (!document.hidden) fn(); }, ms); }

// ---------------------------------------------------------------- overview
views.overview = () => every(3000, async () => {
  const d = await api("/api/overview");
  if (view !== "overview") return;
  const s = d.system, sv = d.services;
  $("#hostname").textContent = s.hostname && s.hostname !== "nyabox" ? "@ " + s.hostname : "";
  $("#banner").innerHTML = d.live ? `<div class="live">Live USB mode – everything runs from RAM and is lost on reboot. When you're happy, run <code>nyabox install</code> on the server.</div>` : "";
  const svc = (name, label, link) => {
    const x = sv[name] || {};
    const st = x.ok ? (x.blocked ? "warn" : "ok") : "bad";
    const info = x.ok ? (x.version ? "v" + String(x.version).replace(/^v/, "") : (x.blocked ? x.blocked : "running")) : (x.error || "down");
    return `<div class="row"><span class="dot ${st}"></span><b>${label}</b><span class="muted small">${esc(info)}</span>
      <span class="spacer"></span>${link ? `<a href="${link}" target="_blank">open ↗</a>` : ""}</div>`;
  };
  const host = location.hostname;
  const net = s.net.filter((n) => n.rx_total || n.tx_total);
  const job = d.running;
  const q = d.queue || {};
  main.innerHTML = `
  <div class="grid">
    <div class="card"><h3>Services</h3><div style="display:grid;gap:9px">
      ${svc("jellyfin", "Jellyfin", `http://${host}:${d.ports.jellyfin}/`)}
      ${svc("qbittorrent", "qBittorrent", `http://${host}:${d.ports.qbittorrent}/`)}
      ${svc("worker", "Encoder")}
    </div></div>
    <div class="card"><h3>CPU</h3>
      <div class="row between"><span class="big">${s.cpu.pct.toFixed(0)}%</span>
        <span class="muted">${s.temps.cpu != null ? s.temps.cpu.toFixed(0) + "°C · " : ""}load ${s.cpu.load.map((x) => x.toFixed(2)).join(" ")}</span></div>
      <div class="cores">${s.cpu.per_core.map((p) => `<i style="height:${Math.max(4, p)}%" title="${p}%"></i>`).join("")}</div>
    </div>
    <div class="card"><h3>Memory</h3>
      <div class="row between"><span class="big">${s.mem.pct.toFixed(0)}%</span><span class="muted">${bytes(s.mem.used)} / ${bytes(s.mem.total)}</span></div>
      <div style="margin-top:12px">${pctBar(s.mem.pct)}</div>
      <div class="muted small" style="margin-top:8px">Up ${dur(s.uptime)}${s.temps.nvme != null ? ` · NVMe ${s.temps.nvme.toFixed(0)}°C` : ""}</div>
    </div>
    <div class="card"><h3>Network</h3>
      ${net.map((n) => `<div class="row between"><span>${esc(n.iface)}</span><span class="muted">↓ ${rate(n.rx_rate)} · ↑ ${rate(n.tx_rate)}</span></div>`).join("") || '<span class="muted">no interfaces</span>'}
      ${d.torrents ? `<div class="muted small" style="margin-top:10px">Torrents: ${d.torrents.downloading} downloading · ↓ ${rate(d.torrents.dl_rate)} ↑ ${rate(d.torrents.up_rate)}</div>` : ""}
    </div>
    <div class="card"><h3>Storage savings</h3>
      <div class="row between"><span class="big">${bytes(d.stats.saved_bytes)}</span>
        <span class="muted small">saved so far · ${d.stats.saved_count} file${d.stats.saved_count === 1 ? "" : "s"}</span></div>
      <div class="muted small" style="margin-top:8px">Library: ${bytes(d.stats.library_size)}${d.stats.potential_count
        ? ` · ~${bytes(d.stats.potential_bytes)} more could be saved from ${d.stats.potential_count} candidate${d.stats.potential_count === 1 ? "" : "s"} (avg ${(d.stats.savings_ratio * 100).toFixed(0)}% smaller)`
        : " · nothing left worth encoding right now"}</div>
    </div>
    <div class="card wide2"><h3>Encoding</h3>
      ${job ? `<div class="name small" style="word-break:break-all">${esc(fileName(job.path))}</div>
        <div class="row" style="margin:8px 0"><div style="flex:1">${pctBar(job.progress, "ok")}</div><b>${(job.progress || 0).toFixed(1)}%</b></div>
        <div class="muted small">${job.status === "paused" ? "⏸ " + esc(job.message || "paused") : `${esc(job.speed || "")} · ETA ${dur(job.eta)}`}</div>`
      : `<div class="muted">${sv.worker?.blocked ? "Waiting: " + esc(sv.worker.blocked) : "Idle"}</div>`}
      <div class="row small" style="margin-top:12px">
        <span class="pill acc">${q.queued || 0} queued</span><span class="pill ok">${q.done || 0} done</span>
        ${q.failed ? `<span class="pill bad">${q.failed} failed</span>` : ""}
        <span class="spacer"></span><span class="muted">saved ${bytes(d.saved?.s || 0)}</span></div>
    </div>
    <div class="card"><h3>Now playing</h3>
      ${!d.has_jellyfin_key ? `<div class="muted small">Add a Jellyfin API key in <a href="#settings">Settings</a> to see streams and pause encoding while someone watches.</div>`
      : d.streams.length ? d.streams.map((x) => `<div class="row" style="margin-bottom:6px"><span class="dot ${x.paused ? "warn" : "ok"}"></span>
          <div style="flex:1"><b>${esc(x.title)}</b><div class="muted small">${esc(x.user)} · ${esc(x.device || x.client)} · ${x.transcode ? "transcoding" + (x.hw ? " (" + esc(x.hw) + ")" : " (CPU!)") : "direct play"}</div></div></div>`).join("")
      : '<div class="muted">Nobody is watching.</div>'}
    </div>
    <div class="card"><h3>Duplicates</h3>
      ${d.dedup.scan.running
        ? `<div class="row" style="margin:8px 0"><div style="flex:1">${pctBar(d.dedup.scan.total ? (d.dedup.scan.checked / d.dedup.scan.total) * 100 : 0, "ok")}</div></div>
           <div class="muted small">scanning (${esc(d.dedup.scan.stage || "")}) · ${d.dedup.scan.checked ?? 0}/${d.dedup.scan.total || "?"}</div>`
        : `<div class="row between"><span class="big">${d.dedup.groups}</span>
             <span class="muted small">group${d.dedup.groups === 1 ? "" : "s"} waiting for review</span></div>
           <div class="muted small" style="margin-top:8px">${d.dedup.last_scan ? "last checked " + ago(d.dedup.last_scan) : "not checked yet"}</div>`}
      <div class="row" style="margin-top:12px"><a href="#duplicates">review ↗</a></div>
    </div>
    ${d.hashcat ? `<div class="card"><h3>Hashcat</h3>
      ${d.hashcat.running
        ? `<div class="name small">${esc(d.hashcat.running.name || "job #" + d.hashcat.running.id)}</div>
           <div class="row" style="margin:8px 0"><div style="flex:1">${pctBar(d.hashcat.running.progress, "ok")}</div><b>${(d.hashcat.running.progress || 0).toFixed(1)}%</b></div>
           <div class="muted small">${esc(d.hashcat.running.speed || "")} · cracked ${d.hashcat.running.cracked_count}/${d.hashcat.running.total_hashes}</div>`
        : `<div class="row between"><span class="big">${d.hashcat.cracked_total}</span>
             <span class="muted small">cracked all-time</span></div>
           <div class="muted small" style="margin-top:8px">${d.hashcat.queued ? d.hashcat.queued + " job(s) queued" : "Idle"}</div>`}
      <div class="row" style="margin-top:12px"><a href="#hashcat">open ↗</a></div>
    </div>` : ""}
  </div>
  <div class="card"><h3>Storage</h3><div class="table-wrap"><table>
    <tr><th>Mount</th><th class="hide-sm">Device</th><th style="width:35%">Used</th><th class="num">Free</th><th class="num hide-sm">Size</th></tr>
    ${s.disks.map((k) => `<tr><td>${esc(k.path)}</td><td class="muted hide-sm small">${esc(k.device)} (${esc(k.fs)})</td>
      <td>${pctBar(k.pct)}</td><td class="num">${bytes(k.free)}</td><td class="num hide-sm">${bytes(k.total)}</td></tr>`).join("")}
  </table></div></div>
  ${d.smart.length ? `<div class="card"><h3>Disk health <span class="muted small">(SMART)</span></h3><div class="table-wrap"><table>
    <tr><th>Device</th><th class="hide-sm">Model</th><th>Health</th><th class="num">Temp</th><th class="num hide-sm">Power-on</th></tr>
    ${d.smart.map(smartRow).join("")}
  </table></div></div>` : ""}`;
});

function smartRow(k) {
  let cls = "muted", label = "n/a";
  if (k.supported) {
    if (k.passed === true) { cls = "ok"; label = "OK"; }
    else if (k.passed === false) { cls = "bad"; label = "FAILING"; }
    else { cls = "warn"; label = "unknown"; }
  }
  const warn = [];
  if (k.reallocated_sectors) warn.push(`${k.reallocated_sectors} reallocated sectors`);
  if (k.pending_sectors) warn.push(`${k.pending_sectors} pending sectors`);
  if (k.offline_uncorrectable) warn.push(`${k.offline_uncorrectable} uncorrectable`);
  if (k.percentage_used != null && k.percentage_used >= 90) warn.push(`${k.percentage_used}% worn`);
  if (k.media_errors) warn.push(`${k.media_errors} media errors`);
  if (warn.length) cls = "bad";
  return `<tr><td>${esc(k.device)}</td><td class="muted hide-sm small">${esc(k.model || "?")}</td>
    <td><span class="dot ${cls}"></span>${esc(label)}${warn.length ? ` <span class="err small">${esc(warn.join(", "))}</span>` : ""}</td>
    <td class="num">${k.temperature_c != null ? k.temperature_c.toFixed(0) + "°C" : "-"}</td>
    <td class="num hide-sm">${k.power_on_hours != null ? Math.round(k.power_on_hours / 24) + "d" : "-"}</td></tr>`;
}

// ---------------------------------------------------------------- live logs
let logState = { service: "web", offset: 0 };
views.logs = () => {
  logState.offset = 0;
  main.innerHTML = `<div class="card">
    <div class="row">
      <select id="logsvc" style="width:auto">
        <option value="web">Dashboard</option>
        <option value="worker">Encoder</option>
        <option value="hashcat">Hashcat</option>
        <option value="jellyfin">Jellyfin</option>
        <option value="qbittorrent">qBittorrent</option>
      </select>
      <span class="spacer"></span>
    </div>
    <pre id="logbox" class="logbox">Loading…</pre>
  </div>`;
  $("#logsvc").value = logState.service;
  $("#logsvc").onchange = () => {
    logState = { service: $("#logsvc").value, offset: 0 };
    $("#logbox").textContent = "";
    loadLogs();
  };
  every(2000, loadLogs);
};

async function loadLogs() {
  if (view !== "logs") return;
  const box = $("#logbox");
  if (!box) return;
  const wasEmpty = logState.offset === 0;
  let d;
  try { d = await api(`/api/logs/${logState.service}?offset=${logState.offset}`); }
  catch (e) { box.textContent = "Error: " + e.message; return; }
  if (wasEmpty) box.textContent = "";
  if (d.text) {
    const atBottom = wasEmpty || box.scrollHeight - box.scrollTop - box.clientHeight < 30;
    box.textContent += d.text;
    if (atBottom) box.scrollTop = box.scrollHeight;
  } else if (wasEmpty) {
    box.textContent = "(empty)";
  }
  logState.offset = d.offset;
}

// ---------------------------------------------------------------- library
let libState = { filter: "candidates", search: "" };
let libSelected = new Set();
views.library = async () => {
  main.innerHTML = `
  <div class="card">
    <div class="row">
      <select id="lf" style="width:auto">
        <option value="candidates">Worth encoding</option><option value="all">All files</option>
        <option value="hevc">Already HEVC/AV1</option><option value="errors">Unreadable</option></select>
      <input id="ls" placeholder="Search…" style="flex:1;min-width:160px">
      <button id="scan">Scan now</button>
    </div>
    <div id="libsum" class="muted small" style="margin-top:10px"></div>
  </div>
  <div class="card">
    <div class="row" style="margin-bottom:10px">
      <button class="primary" id="qsel" disabled>Encode selected</button>
      <button id="qall">Encode all candidates</button>
      <button id="qbench" disabled title="Select exactly one file">Test iGPU vs CPU</button>
      <span class="spacer"></span><span id="libcount" class="muted small"></span></div>
    <div class="table-wrap" id="libtable"></div>
    <div id="benchout" class="muted small" style="margin-top:10px"></div>
  </div>`;
  $("#lf").value = libState.filter; $("#ls").value = libState.search;
  $("#lf").onchange = () => { libState.filter = $("#lf").value; load(); };
  let t; $("#ls").oninput = () => { clearTimeout(t); t = setTimeout(() => { libState.search = $("#ls").value; load(); }, 300); };
  $("#scan").onclick = () => act(() => api("/api/library/scan", { method: "POST" }), "Scan requested – runs in the background");
  $("#qall").onclick = async () => {
    if (!confirm("Queue every file in the 'worth encoding' list?")) return;
    const r = await act(() => api("/api/queue", { method: "POST", body: { all_candidates: true } }));
    if (r) { toast(`${r.added} files queued`); load(); }
  };
  $("#qsel").onclick = async () => {
    const paths = [...libSelected];
    const r = await act(() => api("/api/queue", { method: "POST", body: { paths } }));
    if (r) { paths.forEach((p) => libSelected.delete(p)); toast(`${r.added} files queued`); load(); }
  };
  $("#qbench").onclick = async () => {
    if (libSelected.size !== 1) return;
    const r = await act(() => api("/api/benchmark", { method: "POST", body: { path: [...libSelected][0] } }));
    if (r) pollBenchmark();
  };
  function renderBenchResult(r) {
    const out = $("#benchout");
    if (!out) return;
    if (!r || !r.path) { out.textContent = ""; return; }
    if (r.error) { out.innerHTML = `<span class="pill bad">benchmark failed</span> ${esc(r.error)}`; return; }
    const rows = (r.results || []).map((x) => x.ok
      ? `<div>${esc(x.label)}: ${x.seconds}s for ${r.clip_seconds}s of video (${x.speed}x real-time) → ${x.kbps} kbps (${bytes(x.size)})</div>`
      : `<div>${esc(x.label)}: <span class="pill bad">failed</span> ${esc(x.error || "")}</div>`).join("");
    out.innerHTML = `<div>Tested a ${r.clip_seconds}s clip of ${esc(fileName(r.path))} at quality ${r.quality} / ${esc(r.preset)}:</div>${rows}`;
  }
  async function pollBenchmark() {
    for (;;) {
      const r = await api("/api/benchmark");
      if (view !== "library") return;
      if (!r || !r.running) { renderBenchResult(r); return; }
      const out = $("#benchout");
      if (out) out.textContent = `Testing ${fileName(r.path)}… this runs the iGPU then the CPU, one after another, so it takes a minute or two.`;
      await new Promise((res) => setTimeout(res, 2000));
    }
  }
  async function load() {
    const d = await api(`/api/library?filter=${libState.filter}&search=${encodeURIComponent(libState.search)}&limit=500`);
    const sc = d.scan || {};
    $("#libsum").innerHTML = `Library: ${d.library.n} files, ${bytes(d.library.s)} · ` +
      d.by_codec.map((c) => `<span class="pill">${esc(c.codec || "?")} ${c.n} · ${bytes(c.s, 0)}</span>`).join(" ") +
      ` · ${sc.running ? `<b>scanning… ${sc.seen || 0} seen, ${sc.probed || 0} probed</b>` : "last scan " + ago(d.last_scan)}`;
    $("#libcount").textContent = `${d.count} files · ${bytes(d.size)}` + (libState.filter === "candidates" ? ` · roughly ${bytes(d.size * d.savings_ratio)} could be saved` : "");
    if (!d.rows.length) {
      $("#libtable").innerHTML = `<div class="empty">${d.library.n ? "Nothing here." : "No files scanned yet. Check the library folders in Settings and press Scan now."}</div>`;
      return;
    }
    const selectable = d.rows.filter((r) => !r.job).map((r) => r.path);
    libSelected = new Set([...libSelected].filter((p) => selectable.includes(p)));
    $("#libtable").innerHTML = `<table><tr><th><input type="checkbox" id="lall" ${selectable.length && selectable.every((p) => libSelected.has(p)) ? "checked" : ""}></th><th>File</th><th>Codec</th>
      <th class="hide-sm">Resolution</th><th class="num">Size</th><th class="num hide-sm">Bitrate</th><th>Status</th></tr>
      ${d.rows.map((r) => `<tr>
        <td>${r.job ? "" : `<input type="checkbox" data-p="${esc(r.path)}" ${libSelected.has(r.path) ? "checked" : ""}>`}</td>${pathCell(r.path)}
        <td>${r.error ? `<span class="pill bad" title="${esc(r.error)}">error</span>` : `${esc(r.codec)}${r.bit_depth > 8 ? ` <span class="pill">${r.bit_depth}-bit</span>` : ""}`}</td>
        <td class="hide-sm">${r.width ? r.width + "×" + r.height : ""}</td>
        <td class="num">${bytes(r.size)}</td><td class="num hide-sm">${r.bitrate ? (r.bitrate / 1e6).toFixed(1) + " Mb/s" : ""}</td>
        <td>${r.job ? `<span class="pill acc">${esc(r.job)}</span>` : r.note ? `<span class="pill">${esc(r.note)}</span>` : ""}</td></tr>`).join("")}
      </table>`;
    const upd = () => {
      const n = libSelected.size;
      $("#qsel").disabled = !n;
      $("#qbench").disabled = n !== 1;
    };
    $$("#libtable input[data-p]").forEach((c) => (c.onchange = () => {
      if (c.checked) libSelected.add(c.dataset.p); else libSelected.delete(c.dataset.p);
      upd();
    }));
    $("#lall").onchange = (e) => {
      $$("#libtable input[data-p]").forEach((c) => {
        c.checked = e.target.checked;
        if (c.checked) libSelected.add(c.dataset.p); else libSelected.delete(c.dataset.p);
      });
      upd();
    };
    upd();
  }
  await load();
  const b0 = await api("/api/benchmark");
  if (b0 && b0.path) { if (b0.running) pollBenchmark(); else renderBenchResult(b0); }
  let wasRunning = false;
  timer = setInterval(async () => {
    if (document.hidden || view !== "library") return;
    const running = !!(await api("/api/scan")).scan?.running;
    if (running || wasRunning) load();
    wasRunning = running;
  }, 4000);
};

// ---------------------------------------------------------------- queue / encoding
let queueState = { offset: 0, limit: 100, root: null };
let trashSelected = new Set();
let historyExpanded = new Set();
views.queue = () => every(3000, async () => {
  const q = new URLSearchParams({ queued_offset: queueState.offset, queued_limit: queueState.limit });
  if (queueState.root) q.set("root", queueState.root);
  const [d, tr] = await Promise.all([api(`/api/jobs?${q}`), api("/api/trash")]);
  if (view !== "queue") return;
  const trashIds = new Set(tr.rows.map((t) => t.id));
  trashSelected = new Set([...trashSelected].filter((id) => trashIds.has(id)));
  const statusPill = { done: "ok", failed: "bad", canceled: "", skipped: "warn" };
  main.innerHTML = `
  <div class="card"><div class="row">
    <h2 style="margin:0">Running</h2><span class="spacer"></span>
    ${d.blocked ? `<span class="pill warn">waiting: ${esc(d.blocked)}</span>` : ""}
    <button id="pz">${d.encoding_paused ? "▶ Resume encoding" : "⏸ Pause encoding"}</button>
  </div>
  ${d.running.length ? d.running.map((j) => `<div class="job">
      <div class="row"><div class="name" style="flex:1">${esc(fileName(j.path))}<div class="muted small">${esc(dirName(j.path))}</div></div>
        ${j.worker ? `<span class="pill" title="encoding on a remote worker">remote: ${esc(j.worker)}</span>` : ""}
        <span class="pill ${j.status === "running" ? "ok" : j.status === "paused" ? "warn" : "acc"}">${esc(j.status)}</span>
        <button class="link danger" data-cancel="${j.id}">cancel</button></div>
      <div class="row" style="margin-top:8px"><div style="flex:1">${pctBar(j.progress, "ok")}</div>
        <span class="small">${(j.progress || 0).toFixed(1)}% · ${esc(j.speed || "")} · ETA ${dur(j.eta)}</span></div>
        ${j.message ? `<div class="muted small">${esc(j.message)}</div>` : ""}
    </div>`).join("") : '<div class="empty">Nothing encoding right now.</div>'}
  </div>
  <div class="card"><div class="row" style="margin-bottom:8px">
    <h2 style="margin:0">Queued <span class="muted small">${d.queued_total}</span></h2><span class="spacer"></span>
    ${d.queued_total ? `<button class="danger" id="cancelAllQueued">Cancel all queued</button>` : ""}
  </div>
  ${!d.queued_total ? '<div class="empty">Queue is empty. Pick files in <a href="#library">Library</a>.</div>' : !queueState.root ? (() => {
    const topPriority = Math.max(0, ...d.queued_by_root.map((r) => r.priority));
    const sorted = [...d.queued_by_root].sort((a, b) => b.priority - a.priority);
    return `<div class="filelist">
    ${sorted.map((r) => `<div class="fitem">
      <span class="ficon">📁</span><span class="fname" ${r.root ? `data-droot="${esc(r.root)}" style="cursor:pointer"` : ""}>${esc(r.root || "Other")}</span>
      ${topPriority > 0 && r.priority === topPriority ? '<span class="pill ok">processing next</span>' : r.priority > 0 ? `<span class="pill">priority ${r.priority}</span>` : ""}
      <span class="spacer"></span><span class="muted small">${r.count} queued</span>
      ${r.root ? `<button class="link" data-prioritize="${esc(r.root)}">prioritize</button>` : ""}</div>`).join("")}
    </div>`;
  })() : `
    <div class="row" style="margin-bottom:8px"><button class="link" id="qback">← All drives</button>
      <b>${esc(queueState.root)}</b></div>
    <div class="table-wrap"><table><tr><th>File</th><th></th></tr>
    ${d.queued.map((j) => `<tr>${pathCell(j.path)}<td style="white-space:nowrap">
      <button class="link" data-top="${j.id}">↑ top</button>
      <button class="link danger" data-cancel="${j.id}">cancel</button></td></tr>`).join("")}</table></div>
    <div class="row" style="margin-top:10px;justify-content:center">
      <button id="qprev" ${queueState.offset === 0 ? "disabled" : ""}>← Prev</button>
      <span class="muted small">${queueState.offset + 1}–${Math.min(queueState.offset + queueState.limit, d.queued_total)} of ${d.queued_total}</span>
      <button id="qnext" ${queueState.offset + queueState.limit >= d.queued_total ? "disabled" : ""}>Next →</button>
    </div>`}
  </div>
  <div class="card"><div class="row" style="margin-bottom:8px">
    <h2 style="margin:0">History <span class="muted small">${d.history.length}</span></h2><span class="spacer"></span>
    ${d.history.some((j) => j.status === "failed") ? '<button class="link" id="clrFailed">clear failed</button>' : ""}
    ${d.history.length ? '<button class="link" id="clr">clear all</button>' : ""}</div>
    ${!d.history.length ? '<div class="muted">Nothing encoded yet.</div>' : (() => {
      const groups = new Map();
      for (const j of d.history) {
        const r = rootFor(j.output_path || j.path, d.library_roots);
        if (!groups.has(r)) groups.set(r, []);
        groups.get(r).push(j);
      }
      return [...groups.entries()].map(([r, jobs]) => {
        const saved = jobs.reduce((s, j) => s + (j.size_before && j.size_after ? j.size_before - j.size_after : 0), 0);
        const open = historyExpanded.has(r);
        return `<div class="job"><div class="row" style="cursor:pointer" data-hgroup="${esc(r)}">
          <span class="ficon">📁</span><b style="flex:1">${esc(r)}</b>
          <span class="muted small">${jobs.length} · saved ${bytes(saved)}</span>
          <button class="link">${open ? "hide" : "show"}</button></div>
          ${open ? `<div class="table-wrap" style="margin-top:8px"><table><tr><th>File</th><th>Result</th><th class="num">Before</th><th class="num">After</th><th class="hide-sm">Finished</th><th></th></tr>
          ${jobs.map((j) => `<tr>${pathCell(j.output_path || j.path)}
            <td><span class="pill ${statusPill[j.status] || ""}">${esc(j.status)}</span> <span class="muted small">${esc(j.message || "")}</span></td>
            <td class="num">${bytes(j.size_before)}</td><td class="num">${j.size_after ? bytes(j.size_after) : "–"}</td>
            <td class="muted small hide-sm">${ago(j.finished)}</td>
            <td style="white-space:nowrap">${j.status !== "done" ? `<button class="link" data-retry="${j.id}">retry</button>
              <button class="link danger" data-dismissjob="${j.id}">remove</button>` : ""}</td></tr>`).join("")}</table></div>` : ""}
        </div>`;
      }).join("");
    })()}
  </div>
  <div class="card"><div class="row" style="margin-bottom:8px">
    <h2 style="margin:0">Kept originals <span class="muted small">${tr.rows.length} files · ${bytes(tr.size)}</span></h2>
    <span class="spacer"></span>
    ${tr.rows.length ? `<button id="trestore" disabled>Restore selected</button><button class="danger" id="tdelsel" disabled>Delete selected</button>` : ""}
  </div>
    ${tr.rows.length ? `<div class="table-wrap"><table><tr><th><input type="checkbox" id="tall" ${tr.rows.every((t) => trashSelected.has(t.id)) ? "checked" : ""}></th><th>Original</th><th class="num">Saved</th><th class="hide-sm">Deleted in</th><th></th></tr>
      ${tr.rows.map((t) => `<tr><td><input type="checkbox" data-tid="${t.id}" ${trashSelected.has(t.id) ? "checked" : ""}></td>${pathCell(t.original_path)}
        <td class="num">${t.size_after != null && t.size ? `${Math.round(100 * (1 - t.size_after / t.size))}% <span class="muted small">(${bytes(t.size - t.size_after)})</span>` : "–"}</td>
        <td class="muted small hide-sm">${dur(t.expires - Date.now() / 1000)}</td>
        <td style="white-space:nowrap"><button class="link" data-restore="${t.id}">restore</button>
        <button class="link danger" data-tdel="${t.id}">delete now</button></td></tr>`).join("")}</table></div>`
      : '<div class="muted small">Originals of encoded files are kept here for the number of days set in Settings.</div>'}
  </div>`;
  $("#pz").onclick = () => act(() => api("/api/encoding/pause", { method: "POST", body: { paused: !d.encoding_paused } })).then(views.queue);
  $("#clr") && ($("#clr").onclick = () => confirm("Clear the whole encode history, including successful ones? This also resets the Overview page's lifetime Storage savings total.") &&
    act(() => api("/api/jobs/history", { method: "DELETE" })).then(views.queue));
  $("#clrFailed") && ($("#clrFailed").onclick = () => act(() => api("/api/jobs/history?status=failed", { method: "DELETE" }), "Cleared").then(views.queue));
  $$("[data-dismissjob]").forEach((b) => (b.onclick = () => act(() => api(`/api/jobs/${b.dataset.dismissjob}`, { method: "DELETE" }), "Removed").then(views.queue)));
  $$("[data-hgroup]").forEach((el) => (el.onclick = () => {
    const r = el.dataset.hgroup;
    if (historyExpanded.has(r)) historyExpanded.delete(r); else historyExpanded.add(r);
    views.queue();
  }));
  $("#qback") && ($("#qback").onclick = () => { queueState.root = null; queueState.offset = 0; views.queue(); });
  $$("[data-droot]").forEach((el) => (el.onclick = () => { queueState.root = el.dataset.droot; queueState.offset = 0; views.queue(); }));
  $$("[data-prioritize]").forEach((b) => (b.onclick = (e) => { e.stopPropagation();
    act(() => api("/api/jobs/queued/prioritize-root", { method: "POST", body: { root: b.dataset.prioritize } }), "Prioritized").then(views.queue); }));
  $("#qprev") && ($("#qprev").onclick = () => { queueState.offset = Math.max(0, queueState.offset - queueState.limit); views.queue(); });
  $("#qnext") && ($("#qnext").onclick = () => { queueState.offset += queueState.limit; views.queue(); });
  $("#cancelAllQueued") && ($("#cancelAllQueued").onclick = () => confirm(`Cancel all ${d.queued_total} queued jobs? They'll stay in the library to queue again later.`) &&
    act(() => api("/api/jobs/queued", { method: "DELETE" }), "Queue cleared").then(() => { queueState.offset = 0; views.queue(); }));
  $$("[data-cancel]").forEach((b) => (b.onclick = () => act(() => api(`/api/jobs/${b.dataset.cancel}/cancel`, { method: "POST" }), "Canceling…").then(views.queue)));
  $$("[data-top]").forEach((b) => (b.onclick = () => act(() => api(`/api/jobs/${b.dataset.top}/top`, { method: "POST" })).then(views.queue)));
  $$("[data-retry]").forEach((b) => (b.onclick = () => act(() => api(`/api/jobs/${b.dataset.retry}/retry`, { method: "POST" }), "Queued again")));
  $$("[data-restore]").forEach((b) => (b.onclick = () => confirm("Put the original back and delete the encoded version?") &&
    act(() => api(`/api/trash/${b.dataset.restore}/restore`, { method: "POST" }), "Original restored").then(views.queue)));
  $$("[data-tdel]").forEach((b) => (b.onclick = () => confirm("Delete this original permanently?") &&
    act(() => api(`/api/trash/${b.dataset.tdel}`, { method: "DELETE" }), "Deleted").then(views.queue)));
  const tUpd = () => {
    const n = trashSelected.size;
    $("#trestore") && ($("#trestore").disabled = !n);
    $("#tdelsel") && ($("#tdelsel").disabled = !n);
  };
  $$("[data-tid]").forEach((c) => (c.onchange = () => {
    const id = Number(c.dataset.tid);
    if (c.checked) trashSelected.add(id); else trashSelected.delete(id);
    tUpd();
  }));
  $("#tall") && ($("#tall").onchange = (e) => {
    $$("[data-tid]").forEach((c) => {
      c.checked = e.target.checked;
      const id = Number(c.dataset.tid);
      if (c.checked) trashSelected.add(id); else trashSelected.delete(id);
    });
    tUpd();
  });
  tUpd();
  $("#trestore") && ($("#trestore").onclick = async () => {
    const ids = [...trashSelected];
    if (!confirm(`Restore ${ids.length} original file(s) and delete their encoded versions?`)) return;
    const r = await act(() => api("/api/trash/restore-batch", { method: "POST", body: { ids } }));
    if (r) {
      ids.forEach((id) => trashSelected.delete(id));
      toast(`${r.restored.length} restored${r.failed.length ? `, ${r.failed.length} failed` : ""}`, !!r.failed.length); views.queue();
    }
  });
  $("#tdelsel") && ($("#tdelsel").onclick = async () => {
    const ids = [...trashSelected];
    if (!confirm(`Permanently delete ${ids.length} original file(s)? This can't be undone.`)) return;
    const r = await act(() => api("/api/trash/delete-batch", { method: "POST", body: { ids } }));
    if (r) {
      ids.forEach((id) => trashSelected.delete(id));
      toast(`${r.deleted} deleted${r.failed.length ? `, ${r.failed.length} failed` : ""}`, !!r.failed.length); views.queue();
    }
  });
});

// ---------------------------------------------------------------- duplicates
let dupFolderExpanded = new Set();
const dupKindLabel = { folder: "same folder", exact: "byte-identical", name: "same name", visual: "visually similar" };
// Resolving a group moves/trashes real files in the background (see web.py's resolve_jobs queue)
// - this just tracks which failures have already been toasted, so re-polling the same still-failed
// job doesn't nag about it again every second.
let dupResolveFailuresSeen = new Set();

// A group/stray with a queued/running/canceling job, or an undismissed canceled one, shows
// progress (or the cancellation notice) in place of its normal action buttons - clicking Resolve
// again while one of those is already in flight (or was just reverted and hasn't been
// acknowledged yet) would just queue a second, conflicting attempt at the same files. The status
// row's elements are always in the markup (just hidden) rather than conditionally rendered, so a
// poll tick can update them in place (see paintStatusRow) without rebuilding the page every
// second - doing that instead reset every radio pick and jumped the scroll position on every
// single tick, which is a much worse experience than one full rebuild only when something a job
// actually finishing changes (see pollResolveJobs/maybeReload).
function statusRowHtml() {
  return `<div class="row" data-resolvestatus style="display:none;margin-top:10px">
    <span class="small muted" style="flex:1" data-statustext></span>
    <button class="link" data-cancelresolvejob style="display:none">Cancel</button>
    <button class="link" data-dismissresolvefail style="display:none">dismiss</button>
  </div>`;
}

function paintStatusRow(row, job, canceled) {
  if (!row) return;
  const text = row.querySelector("[data-statustext]");
  const cancelBtn = row.querySelector("[data-cancelresolvejob]");
  const dismissBtn = row.querySelector("[data-dismissresolvefail]");
  if (job) {
    row.style.display = "flex";
    text.style.color = "";
    text.textContent = job.status === "queued" ? "Queued - waiting for its turn…"
      : job.status === "canceling" ? "Canceling - finishing its current step, then reverting…"
      : (job.step || "Working…");
    cancelBtn.style.display = job.status === "canceling" ? "none" : "";
    cancelBtn.dataset.cancelresolvejob = job.id;
    dismissBtn.style.display = "none";
  } else if (canceled) {
    row.style.display = "flex";
    const known = ["canceled before it started", "canceled - all changes reverted"];
    const extra = canceled.message && !known.includes(canceled.message) ? `: ${canceled.message}` : "";
    text.style.color = "var(--bad)";
    text.textContent = `Canceled - changes reverted${extra}`;
    cancelBtn.style.display = "none";
    dismissBtn.style.display = "";
    dismissBtn.dataset.dismissresolvefail = canceled.id;
  } else {
    row.style.display = "none";
  }
}

// Shows/hides a card's normal action buttons and (un)locks its radios to match whether a resolve
// job for it is currently active or was just canceled and not yet acknowledged - mutates the
// existing elements in place, same reasoning as statusRowHtml/paintStatusRow above.
function paintCardLock(cardEl, locked) {
  cardEl.querySelectorAll("[data-locksensitive]").forEach((el) => (el.style.display = locked ? "none" : ""));
  cardEl.querySelectorAll('input[type="radio"]').forEach((r) => (r.disabled = locked));
}

function dupGroupHtml(g) {
  const def = g.recommended_path || g.files[0].path;
  return `<div class="card" data-groupcard="${g.id}">
    <div class="row" style="margin-bottom:10px"><b>${g.files.length} copies</b>
      <span class="pill">${esc(dupKindLabel[g.kind] || g.kind)}</span>
      ${g.confidence != null ? `<span class="pill">${g.confidence.toFixed(0)}% similar</span>` : ""}
      <span class="spacer"></span>
      <button class="link" data-locksensitive data-dismiss="${g.id}">not a duplicate</button>
      <button class="primary" data-locksensitive data-resolve="${g.id}">Resolve</button></div>
    ${g.kind === "exact" ? '<div class="muted small" style="margin-bottom:8px">Exact byte-for-byte copies - any one of these is safe to keep.</div>'
      : '<div class="muted small" style="margin-bottom:8px">Pick which copy\'s quality to keep, and optionally a different copy\'s location to move it to.</div>'}
    <div class="table-wrap"><table><tr><th>Keep</th><th></th><th>File</th><th class="hide-sm">Resolution</th><th class="num">Size</th><th class="num hide-sm">Bitrate</th><th>Use this path</th></tr>
      ${g.files.map((f) => `<tr>
        <td><input type="radio" name="keep-${g.id}" value="${esc(f.path)}" ${f.path === def ? "checked" : ""}>${f.path === g.recommended_path ? ' <span class="pill ok">best</span>' : ""}</td>
        <td><img class="dup-thumb" src="/api/thumbnail?path=${encodeURIComponent(f.path)}" loading="lazy" alt="" onerror="this.remove()"></td>
        ${pathCell(f.path)}
        <td class="hide-sm">${f.width ? f.width + "×" + f.height : ""}</td>
        <td class="num">${bytes(f.size)}</td><td class="num hide-sm">${f.bitrate ? (f.bitrate / 1e6).toFixed(1) + " Mb/s" : ""}</td>
        <td><input type="radio" name="path-${g.id}" value="${esc(f.path)}" ${f.path === def ? "checked" : ""}></td>
      </tr>`).join("")}</table></div>
    ${statusRowHtml()}
  </div>`;
}

function strayRowHtml(s) {
  return `<div class="row" style="margin-top:10px" data-straycard data-straypath="${encodeURIComponent(s.file.path)}">
    <div style="flex:1">
      <div>${esc(fileName(s.file.path))}</div>
      <div class="muted small">${esc(dirName(s.file.path))} → ${esc(s.home_dir)}</div>
      ${statusRowHtml()}
    </div>
    <button class="link" data-locksensitive data-straydismiss="${s.id}">not misplaced</button>
    <button class="primary" data-locksensitive data-straymove="${s.id}">Move</button>
  </div>`;
}

// Many groups whose files sit in the same couple of folders are almost always one duplicated
// folder (a whole show backed up elsewhere) rather than N unrelated coincidences - collapse those
// into one row instead of flooding the page with a card per file. Folders are clustered by which
// *files* turned out to be duplicates of each other (union-find over each group's parent dirs),
// not by comparing folder name strings - so a folder whose name is spelled slightly differently
// (or a third copy that only matches some of the files) still joins the same cluster as long as at
// least one of its files matched something already in it.
//
// A directory that's an ancestor of another directory in the SAME group is excluded from that -
// it's almost always a generic staging folder (a new episode lands there loose, then gets filed
// into a proper per-show subfolder) rather than a real second copy location. Left in, one such
// folder shared by many unrelated shows (anything dropped straight into it before being sorted)
// transitively bridges every one of those shows into a single giant cluster, since union-find
// only needs one shared directory to link two groups together.
function groupDuplicatesByFolder(groups) {
  const parent = new Map();
  const find = (x) => {
    if (!parent.has(x)) parent.set(x, x);
    while (parent.get(x) !== x) { parent.set(x, parent.get(parent.get(x))); x = parent.get(x); }
    return x;
  };
  const union = (a, b) => { const ra = find(a), rb = find(b); if (ra !== rb) parent.set(ra, rb); };
  const isAncestorOrSame = (a, b) => b === a || b.startsWith(a + "/");

  const groupDirs = groups.map((g) => {
    const dirs = [...new Set(g.files.map((f) => dirName(f.path)))];
    return dirs.filter((d) => !dirs.some((other) => other !== d && isAncestorOrSame(d, other)));
  });

  // A directory that pairs with many different OTHER directories across different groups is a
  // shared staging folder (a new episode lands there loose before being filed into its own show's
  // folder) rather than one of a show's own handful of backup locations - a real duplicate pair/
  // trio keeps pairing with the SAME other folder(s) every time it shows up, while a staging
  // folder pairs with a different, unrelated folder for every different show that happens to have
  // an unfiled episode sitting in it right now. The ancestor check above doesn't catch this: the
  // staging folder is usually on a different mount/root entirely, a sibling rather than a literal
  // parent directory of the real copies. Left unbridged, this is the same giant-cluster problem as
  // the ancestor case - one shared folder transitively linking every unrelated show that passes
  // through it.
  const partners = new Map();
  groupDirs.forEach((dirs) => {
    dirs.forEach((d) => {
      if (!partners.has(d)) partners.set(d, new Set());
      dirs.forEach((other) => { if (other !== d) partners.get(d).add(other); });
    });
  });
  const HUB_PARTNER_LIMIT = 3;
  const isHub = (d) => (partners.get(d)?.size || 0) > HUB_PARTNER_LIMIT;

  groupDirs.forEach((dirs) => {
    const bridgeable = dirs.filter((d) => !isHub(d));
    for (let i = 1; i < bridgeable.length; i++) union(bridgeable[0], bridgeable[i]);
  });

  const byRoot = new Map();
  groups.forEach((g, i) => {
    const dirs = groupDirs[i];
    if (dirs.length < 2) return;
    const bridgeable = dirs.filter((d) => !isHub(d));
    const root = find(bridgeable[0] ?? dirs[0]);
    if (!byRoot.has(root)) byRoot.set(root, { groups: [], dirs: new Set() });
    const c = byRoot.get(root);
    c.groups.push(g);
    dirs.forEach((d) => c.dirs.add(d));
  });

  const clusters = [];
  const clustered = new Set();
  for (const c of byRoot.values()) {
    if (c.groups.length < 2) continue;
    const dirs = [...c.dirs].sort();
    // encodeURIComponent keeps this plain ASCII, so it survives the data-attribute round-trip
    // intact regardless of what characters the paths themselves contain.
    clusters.push({ key: encodeURIComponent(dirs.join("|")), dirs, groups: c.groups });
    c.groups.forEach((g) => clustered.add(g.id));
  }
  const solo = groups.filter((g) => !clustered.has(g.id));
  return { clusters, solo };
}

views.duplicates = async () => {
  main.innerHTML = `<div class="empty">Loading…</div>`;
  let lastClusters = [];  // set by loadDuplicates, read by refreshJobState's lighter-weight ticks
  // Seeded by loadDuplicates too, so pollResolveJobs' very first tick doesn't mistake a job that
  // was already active before this view loaded for one that just finished.
  let lastActiveIds = new Set();

  function renderScanStatus(st) {
    const box = $("#dupScanStatus");
    const btn = $("#dupScanBtn");
    if (btn) btn.disabled = !!st.running;
    if (!box) return;
    box.innerHTML = st.running
      ? `<div class="row" style="margin-top:8px"><div style="flex:1">${pctBar(st.total ? (st.checked / st.total) * 100 : 0, "ok")}</div>
          <span class="small muted">${esc(st.stage || "")}: ${st.checked ?? 0}/${st.total || "?"}</span></div>`
      : "";
  }

  async function pollScan() {
    let sawRunning = false;
    for (;;) {
      if (view !== "duplicates") return;
      const st = await api("/api/duplicates/scan-status");
      renderScanStatus(st);
      if (st.running) sawRunning = true;
      else if (sawRunning) { loadDuplicates(); return; }
      await new Promise((res) => setTimeout(res, 1500));
    }
  }

  // Just the top summary box (pending count, failures, cancellations) - cheap enough to redraw
  // every poll tick on its own, independent of the heavier per-card redraw loadDuplicates does.
  function renderResolveStatus(st) {
    const box = $("#dupResolveStatus");
    if (box) {
      const pending = st.active.length
        ? `<div class="row" style="margin-top:8px"><span class="small muted">Resolving ${st.active.length} duplicate item(s) in the background - safe to reload or navigate away, this keeps running.</span></div>`
        : "";
      // Stays listed (and would otherwise keep re-toasting on every reload) until explicitly
      // dismissed - the group/stray a failed or canceled job was about is untouched by either (a
      // cancellation actively reverts anything it had already done), so it's still there to retry.
      const issues = [...st.recent_failures, ...st.recent_canceled];
      const issuesHtml = issues.length ? `
        <div class="row" style="margin-top:8px">
          <span class="small muted" style="flex:1">${issues.length} resolve job(s) need attention</span>
          <button class="link" data-dismissallresolvefails>dismiss all</button>
        </div>
        ${issues.map((f) => `
          <div class="row" style="margin-top:4px">
            <span class="small" style="flex:1;color:var(--bad)">${esc(f.path || "job " + f.id)}: ${esc(f.message || "failed")}</span>
            <button class="link" data-dismissresolvefail="${f.id}">dismiss</button>
          </div>`).join("")}` : "";
      box.innerHTML = pending + issuesHtml;
      $$("[data-dismissresolvefail]").forEach((b) => (b.onclick = async () => {
        if (await act(() => api(`/api/duplicates/resolve-jobs/${b.dataset.dismissresolvefail}`, { method: "DELETE" }))) refreshJobState();
      }));
      const dismissAll = $("[data-dismissallresolvefails]");
      if (dismissAll) dismissAll.onclick = async () => {
        if (await act(() => api("/api/duplicates/resolve-jobs", { method: "DELETE" }))) refreshJobState();
      };
    }
    for (const f of st.recent_failures) {
      if (dupResolveFailuresSeen.has(f.id)) continue;
      dupResolveFailuresSeen.add(f.id);
      toast(`A duplicate-resolve job failed: ${f.message}`, true);
    }
  }

  // Patches the per-group/per-stray progress rows, lock state and "Resolve all" cluster buttons
  // in place, from the given resolve-jobs summary and the current cluster list - no DOM rebuild,
  // so this is safe to call every poll tick without resetting scroll position or radio picks.
  function applyJobState(jobs, clusters) {
    const jobByGroup = new Map(jobs.active.filter((j) => j.kind === "group").map((j) => [j.group_id, j]));
    const jobByStrayPath = new Map(jobs.active.filter((j) => j.kind === "stray").map((j) => [j.path, j]));
    const canceledByGroup = new Map(jobs.recent_canceled.filter((j) => j.kind === "group").map((j) => [j.group_id, j]));
    const canceledByStrayPath = new Map(jobs.recent_canceled.filter((j) => j.kind === "stray").map((j) => [j.path, j]));

    $$("[data-groupcard]").forEach((card) => {
      const gid = Number(card.dataset.groupcard);
      const job = jobByGroup.get(gid), canceled = canceledByGroup.get(gid);
      paintCardLock(card, !!(job || canceled));
      paintStatusRow(card.querySelector("[data-resolvestatus]"), job, canceled);
    });
    $$("[data-straycard]").forEach((card) => {
      const path = decodeURIComponent(card.dataset.straypath);
      const job = jobByStrayPath.get(path), canceled = canceledByStrayPath.get(path);
      paintCardLock(card, !!(job || canceled));
      paintStatusRow(card.querySelector("[data-resolvestatus]"), job, canceled);
    });
    for (const c of clusters) {
      const lockedCount = c.groups.filter((g) => jobByGroup.has(g.id) || canceledByGroup.has(g.id)).length;
      const btn = $(`[data-dupresolveall="${c.key}"]`);
      if (btn) btn.disabled = !!lockedCount;
      const note = $(`[data-dupresolveallnote="${c.key}"]`);
      if (note) note.textContent = lockedCount ? `${lockedCount} of these already in progress or just canceled - show them below` : "";
    }
  }

  // Re-fetches just the resolve-jobs summary and patches it into the page in place (top box +
  // per-card progress/lock state) - everything a cancel or a dismiss can possibly change, short
  // of a job actually finishing successfully (see pollResolveJobs), without the full-page rebuild
  // loadDuplicates() needs for that one case. Updates lastActiveIds too, so pollResolveJobs' own
  // next tick compares against this instead of mistaking a job this just canceled for one that
  // finished on its own.
  async function refreshJobState() {
    const st = await api("/api/duplicates/resolve-jobs");
    renderResolveStatus(st);
    applyJobState(st, lastClusters);
    lastActiveIds = new Set(st.active.map((j) => j.id));
    return st;
  }

  // Started unconditionally on every visit to this view (not just after clicking Resolve), so a
  // page reload mid-resolve still shows the in-progress indicator and still picks up the result -
  // the job itself lives on the server's queue, entirely independent of this poll loop. Every tick
  // just patches progress text in place (refreshJobState) rather than rebuilding the page - full
  // loadDuplicates() only earns its scroll/selection reset when a job has actually finished
  // successfully, which makes its group/stray disappear from the list entirely (the one change
  // refreshJobState's in-place patching has no way to make).
  async function pollResolveJobs() {
    let prevActiveIds = lastActiveIds;
    for (;;) {
      if (view !== "duplicates") return;
      try {
        const st = await refreshJobState();
        const activeIds = new Set(st.active.map((j) => j.id));
        const issueIds = new Set([...st.recent_failures, ...st.recent_canceled].map((j) => j.id));
        // An id that was active and is now neither active nor a listed failure/cancellation can
        // only mean the job finished ('done').
        const finished = [...prevActiveIds].some((id) => !activeIds.has(id) && !issueIds.has(id));
        prevActiveIds = activeIds;
        if (finished) await loadDuplicates();
      } catch {
        // A blip (page navigating away, a dropped connection) shouldn't permanently stop this
        // loop from checking again - the job itself is unaffected either way.
      }
      await new Promise((res) => setTimeout(res, 1000));
    }
  }

  function wireHandlers(clusters) {
    $("#dupScanBtn") && ($("#dupScanBtn").onclick = () => {
      act(() => api("/api/duplicates/scan", { method: "POST" }), "Scan requested - runs in the background");
      pollScan();
    });
    // Picking a different "Keep" defaults "Use this path" to that same file (no move) - the common
    // case by far - without stopping the user from then picking a different path by hand.
    $$('input[type="radio"]').forEach((r) => {
      if (!r.name.startsWith("keep-")) return;
      r.onchange = () => {
        const gid = r.name.slice(5);
        $$(`input[name="path-${gid}"]`).forEach((p) => (p.checked = p.value === r.value));
      };
    });
    $$("[data-dupfolder]").forEach((el) => (el.onclick = () => {
      if (dupFolderExpanded.has(el.dataset.dupfolder)) dupFolderExpanded.delete(el.dataset.dupfolder);
      else dupFolderExpanded.add(el.dataset.dupfolder);
      loadDuplicates();
    }));
    $$("[data-dupresolveall]").forEach((b) => (b.onclick = async () => {
      const key = b.dataset.dupresolveall;
      const cluster = clusters.find((c) => c.key === key);
      const targetDir = $(`input[name="dupdir-${key}"]:checked`)?.value;
      if (!cluster || !targetDir) return;
      if (!confirm(`Keep all ${cluster.groups.length} file(s) at:\n${targetDir}\n\nThe better-quality copy of each (or whichever already needs no move) ends up there; everything else goes to Kept originals. Continue?`)) return;
      const r = await act(() => api("/api/duplicates/folder-group/resolve", {
        method: "POST", body: { group_ids: cluster.groups.map((g) => g.id), target_dir: targetDir },
      }));
      // The actual moving happens on the server's background queue (see pollResolveJobs) - this
      // only reports how many got queued vs. rejected outright (missing member, wrong folder, ...).
      if (r) toast(`${r.queued.length} queued${r.failed.length ? `, ${r.failed.length} failed to queue` : ""}`, !!r.failed.length);
    }));
    $$("[data-resolve]").forEach((b) => (b.onclick = async () => {
      const gid = b.dataset.resolve;
      const keep = $(`input[name="keep-${gid}"]:checked`)?.value;
      const target = $(`input[name="path-${gid}"]:checked`)?.value;
      if (!keep) return;
      const msg = target && target !== keep
        ? "Keep that copy's quality, move it to the other copy's location, and trash the rest (restorable from the Encoding page)?"
        : "Keep the selected copy and move the others to Kept originals (restorable from the Encoding page)?";
      if (!confirm(msg)) return;
      // Queued, not resolved yet - web.py's background worker does the actual move (see
      // pollResolveJobs for progress/failure reporting), so this returns right away either way.
      await act(() => api(`/api/duplicates/${gid}/resolve`, { method: "POST", body: { keep_path: keep, target_path: target } }), "Queued");
    }));
    $$("[data-cancelresolvejob]").forEach((b) => (b.onclick = async () => {
      if (!confirm("Cancel this and undo whatever's already been done?")) return;
      if (await act(() => api(`/api/duplicates/resolve-jobs/${b.dataset.cancelresolvejob}/cancel`, { method: "POST" }))) refreshJobState();
    }));
    $$("[data-dismiss]").forEach((b) => (b.onclick = async () => {
      if (!confirm("Mark this as not a duplicate? It won't be flagged again.")) return;
      if (await act(() => api(`/api/duplicates/${b.dataset.dismiss}`, { method: "DELETE" }), "Dismissed")) loadDuplicates();
    }));
    $$("[data-straymove]").forEach((b) => (b.onclick = async () => {
      if (!confirm("Move this file into the folder the rest of its show lives in?")) return;
      // Queued, not moved yet - the same background queue duplicate-resolve jobs use (see
      // pollResolveJobs), so this returns right away either way.
      await act(() => api(`/api/strays/${b.dataset.straymove}/move`, { method: "POST" }), "Queued");
    }));
    $$("[data-straydismiss]").forEach((b) => (b.onclick = async () => {
      if (!confirm("Mark this as not misplaced? It won't be flagged again.")) return;
      if (await act(() => api(`/api/strays/${b.dataset.straydismiss}`, { method: "DELETE" }), "Dismissed")) loadDuplicates();
    }));
  }

  async function loadDuplicates() {
    const [d, strayBody, jobs] = await Promise.all([
      api("/api/duplicates"), api("/api/strays"), api("/api/duplicates/resolve-jobs"),
    ]);
    if (view !== "duplicates") return;
    const { clusters, solo } = groupDuplicatesByFolder(d.groups);
    lastClusters = clusters;
    lastActiveIds = new Set(jobs.active.map((j) => j.id));
    const strays = strayBody.strays;
    main.innerHTML = `
    <div class="card"><div class="row">
      <h2 style="margin:0">Duplicates</h2><span class="spacer"></span>
      <span class="muted small">${d.last_scan ? "last checked " + ago(d.last_scan) : "not checked yet"}</span>
      <button id="dupScanBtn">Scan now</button>
    </div>
    <div class="help" style="margin-top:8px">Checks the files the library scan already found - no re-scanning of its own - for whole folders with the same name and file count, byte-identical copies, same-name/duration matches across folders, (for anything left with no name in common) a handful of sampled frames compared directly, and single files that look misplaced (a name matching a show that otherwise lives together elsewhere). Also runs automatically on its own schedule (Settings → Library). Nothing here is ever deleted or moved without you asking for it.</div>
    <div id="dupScanStatus"></div>
    <div id="dupResolveStatus"></div>
    </div>
    ${!d.groups.length ? '<div class="card"><div class="empty">No duplicates found.</div></div>' : ""}
    ${clusters.map((c) => `<div class="card">
      <div class="row" style="cursor:pointer" data-dupfolder="${esc(c.key)}">
        <span class="ficon">📁</span><b style="flex:1">${c.groups.length} duplicate files between these folders</b>
        <button class="link">${dupFolderExpanded.has(c.key) ? "hide" : "show"}</button></div>
      <div class="muted small" style="margin:8px 0 10px 28px">Keep everything at:<br>
        ${c.dirs.map((dir, i) => `<label style="display:block;margin-top:4px"><input type="radio" name="dupdir-${esc(c.key)}" value="${esc(dir)}" ${i === 0 ? "checked" : ""}> ${esc(dir)}</label>`).join("")}
      </div>
      <div class="row" style="margin:0 0 4px 28px">
        <button class="primary" data-dupresolveall="${esc(c.key)}">Resolve all ${c.groups.length} as a group</button>
        <span class="small muted" style="margin-left:8px" data-dupresolveallnote="${esc(c.key)}"></span>
      </div>
      ${dupFolderExpanded.has(c.key) ? `<div style="margin-top:12px;display:grid;gap:14px">${c.groups.map(dupGroupHtml).join("")}</div>` : ""}
    </div>`).join("")}
    ${solo.map(dupGroupHtml).join("")}
    <div class="card">
      <h2 style="margin:0 0 8px">Misplaced episodes</h2>
      <div class="muted small">A file whose name matches a show that otherwise lives together in one folder - probably downloaded loose and never filed away. Not a duplicate: moving one just relocates it, nothing gets trashed.</div>
      ${!strays.length ? '<div class="empty" style="margin-top:8px">None found.</div>' : strays.map(strayRowHtml).join("")}
    </div>
    <div class="card">
      <h2 style="margin:0 0 8px">Excluded from deduping</h2>
      <div class="muted small">Folders here are skipped by every scan and can't be moved or trashed by a resolve - anything already flagged inside one stays hidden until it's removed from this list. Separate from the library folders in Settings, which only control what's offered for encoding.</div>
      <div class="row" style="margin-top:8px">
        <input id="dupExcludeInput" style="flex:1" placeholder="/srv/media/Some Show">
        <button id="dupExcludeAdd">Exclude</button>
      </div>
      <div style="margin-top:8px">
        ${d.excluded_dirs.length ? d.excluded_dirs.map((dir) => `<div class="row" style="margin-top:4px">
            <span class="small" style="flex:1;word-break:break-all">${esc(dir)}</span>
            <button class="link danger" data-dupexcluderemove="${esc(dir)}">remove</button>
          </div>`).join("") : '<div class="muted small">None.</div>'}
      </div>
    </div>`;
    wireHandlers(clusters);
    wireExcludedDirHandlers();
    renderResolveStatus(jobs);
    applyJobState(jobs, clusters);
    const st = await api("/api/duplicates/scan-status").catch(() => ({}));
    renderScanStatus(st);
    if (st.running) pollScan();
  }

  // Managing the dedup exclude list is a rare, deliberate action (not a polling tick), so a plain
  // loadDuplicates() reload on add/remove is fine - no scroll/selection state worth preserving
  // through it, unlike the routine background polling applyJobState exists to patch in place.
  function wireExcludedDirHandlers() {
    const input = $("#dupExcludeInput");
    if (!input) return;
    folderInput(input);
    $("#dupExcludeAdd").onclick = async () => {
      const path = input.value.trim();
      if (!path) return;
      const info = await act(() => api("/api/duplicates/excluded-dirs/check", { method: "POST", body: { path } }));
      if (!info) return;
      let revert = false;
      if (info.revertible > 0) {
        revert = confirm(`${info.revertible} duplicate file(s) already removed by past dedup resolves involving this folder (as the copy kept, or the one discarded) haven't been permanently deleted yet. Revert them back to where they were?`);
      }
      const note = info.active_jobs > 0 ? ` - ${info.active_jobs} in-progress job(s) here were canceled and rolled back` : "";
      if (await act(() => api("/api/duplicates/excluded-dirs", { method: "POST", body: { path, revert } }), `Excluded${note}`)) loadDuplicates();
    };
    $$("[data-dupexcluderemove]").forEach((b) => (b.onclick = async () => {
      if (await act(() => api(`/api/duplicates/excluded-dirs?path=${encodeURIComponent(b.dataset.dupexcluderemove)}`, { method: "DELETE" }), "Removed")) loadDuplicates();
    }));
  }

  await loadDuplicates();
  pollResolveJobs();  // unconditional and independent of loadDuplicates' own refreshes - a job
                      // already in progress from before a page reload still needs to be found
};

// ---------------------------------------------------------------- folder suggestions for path inputs
function folderInput(input) {
  input.setAttribute("list", "dirlist");
  const update = async () => {
    const v = input.value || "/srv/media/";
    const base = v.endsWith("/") ? v.slice(0, -1) : dirName(v) || "/srv";
    try {
      const d = await api(`/api/dirs?path=${encodeURIComponent(base || "/srv")}`);
      $("#dirlist").innerHTML = d.dirs.map((n) => `<option value="${esc(d.path + "/" + n)}">`).join("");
    } catch { /* outside allowed roots */ }
  };
  input.addEventListener("input", update); input.addEventListener("focus", update);
}

// ---------------------------------------------------------------- RSS
views.rss = async () => {
  const s = await api("/api/settings");
  let presets = [];
  let editing = null; // name of the feed currently being edited, or null for "add new"
  main.innerHTML = `
  <div class="card"><h2 id="rf-title">Add RSS feed</h2>
    <form id="rf" class="form">
      <div><label>Name</label><input name="name" required placeholder="e.g. Frieren S2"></div>
      <div class="full"><label>Feed URL</label><input name="url" required placeholder="https://…/rss?q=…"></div>
      <div class="full"><label>Preset</label><select name="preset"><option value="">(none – fill in manually)</option></select>
        <div class="help">Fills the fields below from a saved preset (see "Feed presets" below) – %Name% becomes this feed's own Name.</div></div>
      <div class="full"><label>Save new episodes to</label><input name="save_path" required value="${esc(s.default_save_root)}/">
        <div class="help">Folder under /srv or /mnt (NAS). It's created if missing – point your Jellyfin library at the parent folder.</div></div>
      <div class="full"><label>When finished, move to</label><input name="finish_path" placeholder="(leave blank to keep it where it downloaded)">
        <div class="help">Moved here once the torrent completes – only takes effect if "Move when finished" below is checked.</div></div>
      <div><label>Must contain</label><input name="must_contain" placeholder="1080p"><div class="help">Space = AND, | = OR (qBittorrent syntax)</div></div>
      <div><label>Must not contain</label><input name="must_not_contain" placeholder="720p|480p"></div>
      <div><label><input type="checkbox" name="use_regex"> Filters are regular expressions</label></div>
      <div class="full"><label><input type="checkbox" name="auto_move"> Move when finished</label>
        <label><input type="checkbox" name="auto_encode"> Queue for encoding when finished (if it's worth it)</label>
        <label><input type="checkbox" name="auto_remove"> Remove from qBittorrent when finished (keeps the file, stops seeding/won't redownload)</label></div>
      <div class="full"><button class="primary" type="submit">Add feed</button> <button type="button" id="rf-cancel" class="hidden">Cancel edit</button></div>
    </form></div>
  <div class="card"><h2>Feeds</h2><div id="rl"><div class="empty">Loading…</div></div></div>
  <div class="card"><h2>Feed presets</h2>
    <div class="help" style="margin-bottom:8px">A reusable template you can pick from the "Preset" dropdown above. %Name% in either path becomes the feed's own Name.</div>
    <form id="pf" class="form">
      <div><label>Preset name</label><input name="name" required placeholder="e.g. Anime (encode + archive)"></div>
      <div class="full"><label>Save new episodes to</label><input name="save_template" placeholder="/srv/media/%Name%"></div>
      <div class="full"><label>When finished, move to</label><input name="finish_template" placeholder="/mnt/archive/%Name%"></div>
      <div><label>Must contain</label><input name="must_contain" placeholder="1080p"></div>
      <div><label>Must not contain</label><input name="must_not_contain" placeholder="720p|480p"></div>
      <div><label><input type="checkbox" name="use_regex"> Filters are regular expressions</label></div>
      <div class="full"><button class="primary" type="submit">Save preset</button></div>
    </form>
    <div id="pl" style="margin-top:10px"><div class="empty">Loading…</div></div>
  </div>`;
  folderInput($("#rf [name=save_path]"));
  folderInput($("#rf [name=finish_path]"));
  folderInput($("#pf [name=save_template]"));
  folderInput($("#pf [name=finish_template]"));

  function resetForm() {
    editing = null;
    $("#rf").reset();
    $("#rf [name=save_path]").value = `${s.default_save_root}/`;
    $("#rf [name=name]").disabled = false;
    $("#rf-title").textContent = "Add RSS feed";
    $("#rf button[type=submit]").textContent = "Add feed";
    $("#rf-cancel").classList.add("hidden");
  }
  $("#rf-cancel").onclick = resetForm;

  $("#rf [name=preset]").onchange = (e) => {
    const p = presets.find((x) => x.name === e.target.value);
    if (!p) return;
    const name = $("#rf [name=name]").value.trim() || "%Name%";
    if (p.save_template) $("#rf [name=save_path]").value = p.save_template.replaceAll("%Name%", name);
    if (p.finish_template) $("#rf [name=finish_path]").value = p.finish_template.replaceAll("%Name%", name);
    $("#rf [name=must_contain]").value = p.must_contain || "";
    $("#rf [name=must_not_contain]").value = p.must_not_contain || "";
    $("#rf [name=use_regex]").checked = !!p.use_regex;
  };

  $("#rf").onsubmit = async (e) => {
    e.preventDefault();
    const f = Object.fromEntries(new FormData(e.target));
    f.use_regex = !!e.target.use_regex.checked; f.auto_move = !!e.target.auto_move.checked;
    f.auto_encode = !!e.target.auto_encode.checked; f.auto_remove = !!e.target.auto_remove.checked;
    if (editing) f.name = editing;
    if (await act(() => api("/api/rss", { method: "POST", body: f }),
        editing ? "Feed updated" : "Feed added – qBittorrent checks it every 15 min")) { resetForm(); list(); }
  };

  $("#pf").onsubmit = async (e) => {
    e.preventDefault();
    const f = Object.fromEntries(new FormData(e.target)); f.use_regex = !!e.target.use_regex.checked;
    if (await act(() => api("/api/rss/presets", { method: "POST", body: f }), "Preset saved")) { e.target.reset(); loadPresets(); }
  };

  async function loadPresets() {
    presets = await api("/api/rss/presets");
    $("#rf [name=preset]").innerHTML = '<option value="">(none – fill in manually)</option>' +
      presets.map((p) => `<option value="${esc(p.name)}">${esc(p.name)}</option>`).join("");
    $("#pl").innerHTML = presets.length ? presets.map((p) => `<div class="row">
      <span style="flex:1">${esc(p.name)}</span><span class="muted small">${esc(p.save_template)}</span>
      <button class="link danger" data-pdel="${esc(p.name)}">delete</button></div>`).join("")
      : '<div class="muted">No presets yet.</div>';
    $$("[data-pdel]").forEach((b) => (b.onclick = () => confirm(`Delete preset "${b.dataset.pdel}"? Feeds already using it keep their current settings.`) &&
      act(() => api(`/api/rss/presets/${encodeURIComponent(b.dataset.pdel)}`, { method: "DELETE" }), "Deleted").then(loadPresets)));
  }

  async function list() {
    let d;
    try { d = await api("/api/rss"); } catch (e) { $("#rl").innerHTML = `<div class="err">${esc(e.message)}</div>`; return; }
    $("#rl").innerHTML = d.rules.length ? d.rules.map((r) => `<div class="job">
      <div class="row"><b style="flex:1">${esc(r.name)}</b>${r.has_error ? '<span class="pill bad">feed error</span>' : ""}
        ${r.auto_move ? '<span class="pill">auto-move</span>' : ""}${r.auto_encode ? '<span class="pill">auto-encode</span>' : ""}${r.auto_remove ? '<span class="pill">auto-remove</span>' : ""}
        <span class="pill">${r.articles} items</span>
        <button class="link" data-edit="${esc(r.name)}">edit</button>
        <button class="link" data-prev="${esc(r.name)}">preview</button><button class="link danger" data-del="${esc(r.name)}">delete</button></div>
      <div class="kv small" style="margin-top:6px"><span class="k">Folder</span><span>${esc(r.save_path)}</span>
        ${r.finish_path ? `<span class="k">Moves to</span><span>${esc(r.finish_path)}</span>` : ""}
        <span class="k">Feed</span><span style="word-break:break-all">${esc(r.feed_url)}</span>
        ${r.must_contain ? `<span class="k">Contains</span><span>${esc(r.must_contain)}</span>` : ""}
        ${r.must_not_contain ? `<span class="k">Excludes</span><span>${esc(r.must_not_contain)}</span>` : ""}
        <span class="k">Last match</span><span>${esc(r.last_match || "–")}</span></div>
      <div class="small" data-out="${esc(r.name)}"></div></div>`).join("")
      : '<div class="muted">No feeds yet.</div>';
    $$("[data-del]").forEach((b) => (b.onclick = () => confirm(`Delete feed "${b.dataset.del}"? Downloaded files stay.`) &&
      act(() => api(`/api/rss/${encodeURIComponent(b.dataset.del)}`, { method: "DELETE" }), "Deleted").then(list)));
    $$("[data-edit]").forEach((b) => (b.onclick = () => {
      const r = d.rules.find((x) => x.name === b.dataset.edit);
      if (!r) return;
      editing = r.name;
      const feedUrlInput = $("#rf [name=url]");
      $("#rf [name=name]").value = r.name; $("#rf [name=name]").disabled = true;
      feedUrlInput.value = r.feed_url;
      $("#rf [name=save_path]").value = r.save_path;
      $("#rf [name=finish_path]").value = r.finish_path || "";
      $("#rf [name=must_contain]").value = r.must_contain || "";
      $("#rf [name=must_not_contain]").value = r.must_not_contain || "";
      $("#rf [name=use_regex]").checked = r.use_regex;
      $("#rf [name=preset]").value = r.preset || "";
      $("#rf [name=auto_move]").checked = r.auto_move;
      $("#rf [name=auto_encode]").checked = r.auto_encode;
      $("#rf [name=auto_remove]").checked = r.auto_remove;
      $("#rf-title").textContent = `Edit feed: ${r.name}`;
      $("#rf button[type=submit]").textContent = "Save changes";
      $("#rf-cancel").classList.remove("hidden");
      $("#rf").scrollIntoView({ behavior: "smooth" });
    }));
    $$("[data-prev]").forEach((b) => (b.onclick = async () => {
      const out = $(`[data-out="${CSS.escape(b.dataset.prev)}"]`); out.textContent = "Checking feed…";
      const r = await act(() => api(`/api/rss/${encodeURIComponent(b.dataset.prev)}/preview`, { method: "POST" }));
      if (!r) { out.textContent = ""; return; }
      const items = Object.values(r.matches).flat();
      out.innerHTML = items.length ? `<div class="muted" style="margin-top:6px">Matching items (${items.length}):</div>` + items.slice(0, 15).map((x) => `<div>• ${esc(x)}</div>`).join("")
        : '<div class="muted" style="margin-top:6px">No items match the filters right now.</div>';
    }));
  }
  loadPresets();
  list();
};

// ---------------------------------------------------------------- downloads
views.downloads = async () => {
  const s = await api("/api/settings");
  main.innerHTML = `
  <div class="card"><h2>Add magnet / torrent URL</h2><form id="tf" class="form">
    <div class="full"><input name="magnet" required placeholder="magnet:?xt=urn:btih:…"></div>
    <div class="full"><label>Save to</label><input name="save_path" value="${esc(s.default_save_root)}/"></div>
    <div><button class="primary" type="submit">Add</button></div></form></div>
  <div class="card"><div class="row" id="xfer"><span class="muted">…</span></div></div>
  <div class="card"><div class="table-wrap" id="tl"></div></div>`;
  folderInput($("#tf [name=save_path]"));
  const host = location.hostname;
  async function xfer() {
    let x; try { x = await api("/api/qbit/transfer"); } catch (e) { $("#xfer").innerHTML = `<span class="err">${esc(e.message)}</span>`; return; }
    if (view !== "downloads") return;
    const lim = (n) => n ? rate(n) : "∞";
    $("#xfer").innerHTML = `<b>↓ ${rate(x.dl_info_speed)}</b><span class="muted small">limit ${lim(x.dl_rate_limit)}</span>
      <b>↑ ${rate(x.up_info_speed)}</b><span class="muted small">limit ${lim(x.up_rate_limit)}</span>
      <span class="pill ${x.connection_status === "connected" ? "ok" : "warn"}" title="firewalled = incoming connections don't reach the torrent port; forward it on your router">${esc(x.connection_status)}</span>
      <span class="spacer"></span>
      <button id="alt" class="${x.alt_speed ? "primary" : ""}" title="qBittorrent's alternative speed limits">🐢 Slow mode ${x.alt_speed ? "on" : "off"}</button>
      <a href="#settings" class="small">limits & seeding…</a>
      <a href="http://${host}:${(await api("/api/settings"))._qbit_port}/" target="_blank" class="small">qBittorrent UI ↗</a>`;
    $("#alt").onclick = () => act(() => api("/api/qbit/altspeed", { method: "POST" })).then(xfer);
  }
  xfer();
  $("#tf").onsubmit = async (e) => {
    e.preventDefault();
    if (await act(() => api("/api/torrents", { method: "POST", body: Object.fromEntries(new FormData(e.target)) }), "Added")) e.target.magnet.value = "";
  };
  const stopped = (st) => /paused|stopped/i.test(st);
  let tick = 0;
  every(3000, async () => {
    if (++tick % 2 === 0) xfer();
    let t;
    try { t = await api("/api/torrents"); } catch (e) { $("#tl").innerHTML = `<div class="err">${esc(e.message)}</div>`; return; }
    if (view !== "downloads") return;
    $("#tl").innerHTML = t.length ? `<table><tr><th>Name</th><th style="width:22%">Progress</th><th class="hide-sm">State</th>
      <th class="num">↓ / ↑</th><th class="num hide-sm">Size</th><th class="num hide-sm">ETA</th><th></th></tr>
      ${t.map((x) => `<tr><td class="path">${esc(x.name)}<div class="dir">${esc(x.save_path)}</div></td>
        <td>${pctBar(x.progress * 100, x.progress >= 1 ? "ok" : "")}<span class="small muted">${(x.progress * 100).toFixed(1)}%</span></td>
        <td class="hide-sm"><span class="pill">${esc(x.state)}</span></td>
        <td class="num small">${rate(x.dlspeed)}<br>${rate(x.upspeed)}</td><td class="num hide-sm">${bytes(x.size)}</td>
        <td class="num hide-sm">${x.eta < 8640000 && x.progress < 1 ? dur(x.eta) : "–"}</td>
        <td style="white-space:nowrap"><button class="link" data-h="${x.hash}" data-a="${stopped(x.state) ? "resume" : "pause"}">${stopped(x.state) ? "resume" : "pause"}</button>
          <button class="link danger" data-h="${x.hash}" data-a="delete">remove</button></td></tr>`).join("")}</table>`
      : '<div class="empty">No torrents.</div>';
    $$("#tl [data-a]").forEach((b) => (b.onclick = () => {
      let a = b.dataset.a;
      if (a === "delete") {
        if (!confirm("Remove this torrent from qBittorrent?")) return;
        if (confirm("Also delete the downloaded files? (Cancel = keep files)")) a = "delete-files";
      }
      act(() => api(`/api/torrents/${b.dataset.h}/${a}`, { method: "POST" }));
    }));
  });
};

// ---------------------------------------------------------------- file browser
const FILE_ICONS = { dir: "📁", video: "🎬", audio: "🎵", image: "🖼️", archive: "🗜️", subtitle: "💬", file: "📄" };
const FILE_EXT = {
  mkv: "video", mp4: "video", avi: "video", mov: "video", webm: "video", ts: "video", m2ts: "video",
  wmv: "video", mpg: "video", mpeg: "video", flv: "video", m4v: "video",
  mp3: "audio", flac: "audio", aac: "audio", ogg: "audio", wav: "audio", m4a: "audio",
  jpg: "image", jpeg: "image", png: "image", gif: "image", webp: "image", bmp: "image", svg: "image",
  zip: "archive", rar: "archive", "7z": "archive", tar: "archive", gz: "archive",
  srt: "subtitle", ass: "subtitle", ssa: "subtitle", vtt: "subtitle", sub: "subtitle",
};
const fileIcon = (name, isDir) => FILE_ICONS[isDir ? "dir" : FILE_EXT[name.split(".").pop().toLowerCase()]] || FILE_ICONS.file;

let browseState = { path: "/srv/media" };
views.browse = async () => {
  main.innerHTML = `
  <div class="card">
    <div id="broots" class="row small" style="margin-bottom:10px"></div>
    <div class="row">
      <input id="bpath" placeholder="/srv/media" style="flex:1">
      <button id="bgo">Go</button>
    </div>
    <div id="bcrumbs" class="muted small row" style="margin-top:10px"></div>
    <div class="row" style="margin-top:10px">
      <input id="bsearch" placeholder="Filter this folder…" style="flex:1">
      <select id="bsort" style="width:auto">
        <option value="name">Name</option><option value="size">Size</option><option value="mtime">Date</option></select>
    </div>
  </div>
  <div class="card row" id="bencode" style="display:none">
    <span id="bcount" class="muted small"></span><span class="spacer"></span>
    <button type="button" id="bcheck">Check if worth encoding</button>
    <button type="button" id="bqueue">Add to encode queue</button>
    <button type="button" id="bmove">Move selected…</button>
    <button type="button" class="danger" id="bdelsel">Delete selected</button>
  </div>
  <div class="card hidden" id="bmoveprogress">
    <div class="row"><span id="bmovelabel" class="small"></span><span class="spacer"></span>
      <button type="button" class="link danger" id="bmovecancel">Cancel remaining</button></div>
    <div id="bmovebar" style="margin-top:8px"></div>
  </div>
  <div class="card"><div id="blist" class="filelist"></div></div>`;
  folderInput($("#bpath"));
  const selected = new Set();

  function updateToolbar() {
    $("#bencode").style.display = selected.size ? "flex" : "none";
    $("#bcount").textContent = `${selected.size} file(s) selected`;
  }
  $("#bcheck").onclick = async () => {
    const paths = [...selected];
    const r = await act(() => api("/api/browse/check", { method: "POST", body: { paths } }));
    if (!r) return;
    for (const res of r.results) {
      const el = $(`[data-verdict="${CSS.escape(res.path)}"]`);
      if (!el) continue;
      el.innerHTML = res.error ? `<span class="pill bad" title="${esc(res.error)}">error</span>`
        : res.worth_encoding ? `<span class="pill ok">worth encoding</span>`
        : `<span class="pill" title="${esc(res.reason || "")}">${esc(res.reason || "not worth it")}</span>`;
    }
  };
  $("#bqueue").onclick = async () => {
    const paths = [...selected];
    const checked = await act(() => api("/api/browse/check", { method: "POST", body: { paths } }));
    if (!checked) return;
    const ok = checked.results.filter((r) => !r.error).map((r) => r.path);
    const bad = checked.results.length - ok.length;
    const r = await act(() => api("/api/queue", { method: "POST", body: { paths: ok } }));
    if (r) {
      toast(`${r.added} queued${bad ? `, ${bad} skipped (not a readable video file)` : ""}`, !!bad && !r.added);
      selected.clear();
      load(browseState.path);
    }
  };
  $("#bmove").onclick = async () => {
    const paths = [...selected];
    const dest = prompt(`Move ${paths.length} file(s) to folder (full path):`, dirName(browseState.path));
    if (!dest) return;
    const r = await act(() => api("/api/files/move-batch", { method: "POST", body: { paths, dest_dir: dest } }));
    if (!r) return;
    selected.clear();
    updateToolbar();
    await trackMoveBatch(r.job_ids);
    load(browseState.path);
  };
  $("#bdelsel").onclick = async () => {
    const paths = [...selected];
    if (!confirm(`Permanently delete ${paths.length} file(s)? This can't be undone.`)) return;
    let ok = 0;
    for (const p of paths) {
      // sequential, same reasoning as the move batch - deletes are usually near-instant, but
      // still one at a time so a slow one (a big file on a slow NAS) doesn't pile up with others.
      if (await api(`/api/files?path=${encodeURIComponent(p)}`, { method: "DELETE" }).then(() => true).catch(() => false)) ok++;
    }
    toast(`${ok} deleted${ok < paths.length ? `, ${paths.length - ok} failed` : ""}`, ok < paths.length);
    selected.clear();
    load(browseState.path);
  };
  $("#bsearch").addEventListener("input", renderList);
  $("#bsort").onchange = renderList;
  let moveBatchIds = [];
  $("#bmovecancel").onclick = async () => {
    if (!moveBatchIds.length) return;
    await Promise.all(moveBatchIds.map((jid) => api(`/api/duplicates/resolve-jobs/${jid}/cancel`, { method: "POST" }).catch(() => {})));
  };
  async function trackMoveBatch(jobIds) {
    moveBatchIds = jobIds;
    $("#bmoveprogress").classList.remove("hidden");
    while (true) {
      if (view !== "browse") return;  // navigated away - the move itself keeps running server-side
      let st;
      try { st = await api(`/api/files/move-jobs?ids=${jobIds.join(",")}`); } catch { break; }
      const jobs = st.jobs;
      const done = jobs.filter((j) => j.status !== "queued" && j.status !== "running" && j.status !== "canceling").length;
      const running = jobs.find((j) => j.status === "running");
      $("#bmovelabel").textContent = `Moving… ${done}/${jobs.length}${running ? ` – ${running.step || "working…"}` : ""}`;
      $("#bmovebar").innerHTML = pctBar((done / jobs.length) * 100, "ok");
      if (done === jobs.length) {
        const failed = jobs.filter((j) => j.status === "failed");
        const canceled = jobs.filter((j) => j.status === "canceled");
        toast(`${jobs.length - failed.length - canceled.length} moved` +
          (failed.length ? `, ${failed.length} failed` : "") + (canceled.length ? `, ${canceled.length} canceled` : ""),
          !!failed.length);
        await Promise.all(jobIds.map((jid) => api(`/api/duplicates/resolve-jobs/${jid}`, { method: "DELETE" }).catch(() => {})));
        moveBatchIds = [];
        $("#bmoveprogress").classList.add("hidden");
        break;
      }
      await new Promise((res) => setTimeout(res, 700));
    }
  }

  async function renameFile(path) {
    const name = prompt("New name:", fileName(path));
    if (!name || name === fileName(path)) return;
    if (await act(() => api("/api/files/rename", { method: "POST", body: { path, new_name: name } }), "Renamed")) {
      load(browseState.path);
    }
  }
  async function moveFile(path) {
    const dest = prompt("Move to folder (full path):", dirName(browseState.path));
    if (!dest) return;
    if (await act(() => api("/api/files/move", { method: "POST", body: { path, dest_dir: dest } }), "Moved")) {
      load(browseState.path);
    }
  }
  async function deleteFile(path) {
    if (!confirm(`Permanently delete "${fileName(path)}"? This can't be undone.`)) return;
    if (await act(() => api(`/api/files?path=${encodeURIComponent(path)}`, { method: "DELETE" }), "Deleted")) {
      load(browseState.path);
    }
  }
  $("#bgo").onclick = () => load($("#bpath").value || "/srv");
  $("#bpath").addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); load($("#bpath").value || "/srv"); } });

  // The drives/shares worth jumping straight to: the two well-known local folders, plus whatever
  // is actually mounted under /mnt right now (named shares/disks, and USB drives one level deeper).
  async function loadRoots() {
    const roots = ["/srv/media", "/srv/downloads"];
    try {
      const mnt = await api("/api/browse?path=/mnt");
      for (const e of mnt.entries.filter((x) => x.dir)) {
        if (e.name !== "usb") { roots.push(`/mnt/${e.name}`); continue; }
        try {
          const usb = await api("/api/browse?path=/mnt/usb");
          usb.entries.filter((u) => u.dir).forEach((u) => roots.push(`/mnt/usb/${u.name}`));
        } catch { /* nothing mounted under /mnt/usb right now */ }
      }
    } catch { /* /mnt not reachable - skip */ }
    $("#broots").innerHTML = roots.map((p) => `<button type="button" data-root="${esc(p)}">${esc(p)}</button>`).join("");
    $$("#broots [data-root]").forEach((b) => (b.onclick = () => load(b.dataset.root)));
  }

  let lastEntries = [], lastDirPath = "";

  function renderList() {
    const q = $("#bsearch").value.trim().toLowerCase();
    const sort = $("#bsort").value;
    let entries = q ? lastEntries.filter((e) => e.name.toLowerCase().includes(q)) : lastEntries.slice();
    const sizeKey = (e) => e.size ?? e.sizeChecked ?? null;  // sizeChecked: filled in once "size" is clicked for a folder
    const cmp = sort === "size" ? (a, b) => (sizeKey(b) ?? -1) - (sizeKey(a) ?? -1)
      : sort === "mtime" ? (a, b) => (b.mtime ?? 0) - (a.mtime ?? 0)
      : (a, b) => a.name.localeCompare(b.name);
    entries.sort((a, b) => (sort === "name" ? (!!b.dir) - (!!a.dir) : 0) || cmp(a, b));
    $("#blist").innerHTML = entries.length ? entries.map((e) => { const full = lastDirPath + "/" + e.name; return `<div class="fitem${e.dir ? " fdir" : ""}" ${e.dir ? `data-dir="${esc(full)}"` : ""}>
      ${e.dir ? "" : `<input type="checkbox" data-pick="${esc(full)}" ${selected.has(full) ? "checked" : ""}>`}
      <span class="ficon">${fileIcon(e.name, e.dir)}</span><span class="fname">${esc(e.name)}</span>
      ${e.dir ? `<span class="muted small" data-fsize="${esc(full)}">${e.sizeChecked ? bytes(e.sizeChecked) : '<button type="button" class="link" data-szbtn="' + esc(full) + '">size</button>'}</span>`
        : `<span class="muted small">${bytes(e.size)}</span>`}
      ${e.dir ? "" : `<span data-verdict="${esc(full)}"></span>`}<span class="spacer"></span>
      <button class="link" data-rename="${esc(full)}">rename</button>
      <button class="link" data-move="${esc(full)}">move</button>
      <button class="link danger" data-fdel="${esc(full)}">delete</button></div>`; }).join("")
      : `<div class="empty">${q ? "Nothing matches." : "Empty folder."}</div>`;
    $$("#blist [data-dir]").forEach((el) => (el.onclick = () => load(el.dataset.dir)));
    $$("#blist [data-pick]").forEach((cb) => {
      cb.onclick = (e) => e.stopPropagation();
      cb.onchange = (e) => {
        e.target.checked ? selected.add(cb.dataset.pick) : selected.delete(cb.dataset.pick);
        updateToolbar();
      };
    });
    $$("#blist [data-szbtn]").forEach((b) => (b.onclick = async (e) => {
      e.stopPropagation();
      const full = b.dataset.szbtn;
      b.textContent = "…";
      const r = await api(`/api/browse/size?path=${encodeURIComponent(full)}`).catch(() => null);
      const entry = lastEntries.find((x) => lastDirPath + "/" + x.name === full);
      if (entry) entry.sizeChecked = r ? r.size : 0;
      const cell = $(`[data-fsize="${CSS.escape(full)}"]`);
      if (cell) cell.textContent = r ? bytes(r.size) : "?";
    }));
    $$("#blist [data-rename]").forEach((b) => (b.onclick = (e) => { e.stopPropagation(); renameFile(b.dataset.rename); }));
    $$("#blist [data-move]").forEach((b) => (b.onclick = (e) => { e.stopPropagation(); moveFile(b.dataset.move); }));
    $$("#blist [data-fdel]").forEach((b) => (b.onclick = (e) => { e.stopPropagation(); deleteFile(b.dataset.fdel); }));
    updateToolbar();
  }

  async function load(path) {
    let d;
    try { d = await api(`/api/browse?path=${encodeURIComponent(path)}`); }
    catch (e) { $("#blist").innerHTML = `<div class="err">${esc(e.message)}</div>`; return; }
    browseState.path = d.path;
    lastDirPath = d.path;
    lastEntries = d.entries;
    $("#bsearch").value = "";
    $("#bpath").value = d.path;
    const parts = d.path.split("/").filter(Boolean);
    let acc = "";
    const crumbs = parts.map((p) => { acc += "/" + p; return `<a href="#" data-p="${esc(acc)}">${esc(p)}</a>`; });
    $("#bcrumbs").innerHTML = `<span class="crumbs">/ ${crumbs.join(" / ")}</span>`;
    $$("#bcrumbs a").forEach((a) => (a.onclick = (e) => { e.preventDefault(); load(a.dataset.p); }));
    renderList();
  }
  loadRoots();
  await load(browseState.path);
};

// ---------------------------------------------------------------- housekeeping
views.housekeeping = async () => {
  main.innerHTML = `
  <div class="card" id="unidCard"><h2>Unidentified by Jellyfin</h2><div id="unidList" class="muted">Loading…</div></div>
  <div class="card"><div class="row"><h2 style="flex:1">Empty folders</h2><button type="button" id="edscan">Scan now</button></div>
    <div class="help" style="margin-top:6px">Folders left over after moving or deleting the last file out of them - anywhere under a configured library folder. A folder empty only because its subfolders are already empty counts too.</div>
    <div id="edList" class="muted" style="margin-top:10px">Click "Scan now".</div></div>`;

  function showInFiles(path) {
    browseState.path = dirName(path);
    location.hash = "#browse";
  }

  async function renameFromHere(path) {
    const name = prompt("New name:", fileName(path));
    if (!name || name === fileName(path)) return;
    if (await act(() => api("/api/files/rename", { method: "POST", body: { path, new_name: name } }), "Renamed")) loadUnidentified();
  }

  async function loadUnidentified() {
    let d;
    try { d = await api("/api/unidentified"); } catch (e) { $("#unidList").innerHTML = `<div class="err">${esc(e.message)}</div>`; return; }
    if (!d.has_jellyfin_key) {
      $("#unidList").innerHTML = '<div class="muted small">Add a Jellyfin API key in <a href="#settings">Settings</a> to check for these.</div>';
      return;
    }
    $("#unidList").innerHTML = d.items.length
      ? `<div class="muted small" style="margin-bottom:8px">Jellyfin has these in its library but couldn't match them to an online metadata source - usually a folder name it doesn't recognize (missing year, odd punctuation, a release-group tag in the way, …). Auto-suggesting a better name is planned for later - for now, rename by hand.</div>
        <div class="filelist">${d.items.map((it) => `<div class="fitem">
          <span class="ficon">${it.type === "Movie" ? "🎬" : "📁"}</span>
          <span class="fname">${esc(it.name)}<div class="muted small">${esc(it.path)}</div></span><span class="spacer"></span>
          <button class="link" data-urename="${esc(it.path)}">rename</button>
          <button class="link" data-ushow="${esc(it.path)}">show in files</button></div>`).join("")}</div>`
      : '<div class="muted small">Nothing unidentified right now.</div>';
    $$("#unidList [data-urename]").forEach((b) => (b.onclick = () => renameFromHere(b.dataset.urename)));
    $$("#unidList [data-ushow]").forEach((b) => (b.onclick = () => showInFiles(b.dataset.ushow)));
  }

  async function loadEmptyDirs() {
    $("#edList").innerHTML = "Scanning…";
    let d;
    try { d = await api("/api/empty-dirs"); } catch (e) { $("#edList").innerHTML = `<div class="err">${esc(e.message)}</div>`; return; }
    $("#edList").innerHTML = d.dirs.length
      ? `<div class="filelist">${d.dirs.map((p) => `<div class="fitem">
          <span class="ficon">📁</span><span class="fname">${esc(p)}</span><span class="spacer"></span>
          <button class="link" data-edshow="${esc(p)}">show in files</button>
          <button class="link danger" data-eddel="${esc(p)}">delete</button></div>`).join("")}</div>`
      : '<div class="muted small">None found.</div>';
    $$("#edList [data-edshow]").forEach((b) => (b.onclick = () => showInFiles(b.dataset.edshow)));
    $$("#edList [data-eddel]").forEach((b) => (b.onclick = async () => {
      if (!confirm(`Permanently delete "${b.dataset.eddel}"? This can't be undone.`)) return;
      if (await act(() => api(`/api/files?path=${encodeURIComponent(b.dataset.eddel)}`, { method: "DELETE" }), "Deleted")) loadEmptyDirs();
    }));
  }
  $("#edscan").onclick = loadEmptyDirs;
  loadUnidentified();
};

// ---------------------------------------------------------------- hashcat
const HC_ATTACK_MODES = [[0, "Straight (wordlist)"], [1, "Combinator (two wordlists)"],
  [3, "Brute-force (mask)"], [6, "Hybrid: wordlist + mask"], [7, "Hybrid: mask + wordlist"]];
// Mirrors hashcat.py's NEEDS_WORDLIST/NEEDS_WORDLIST2/NEEDS_MASK - which fields an attack mode
// needs is a small, stable fact about hashcat itself, so it's duplicated here rather than fetched,
// same as e.g. dupKindLabel above.
const HC_NEEDS_WORDLIST = new Set([0, 1, 6, 7]);
const HC_NEEDS_WORDLIST2 = new Set([1]);
const HC_NEEDS_MASK = new Set([3, 6, 7]);
let hcHistoryExpanded = new Set();
let hcHashesExpanded = new Set();
let hcEditingId = null;

views.hashcat = async () => {
  const [devices, algos, wl, settings] = await Promise.all([
    api("/api/hashcat/devices"), api("/api/hashcat/algorithms"),
    api("/api/hashcat/wordlists"), api("/api/settings"),
  ]);
  if (view !== "hashcat") return;
  if (!settings.hashcat_enabled) {
    main.innerHTML = `<div class="empty">Hashcat is turned off. Enable it in <a href="#settings">Settings</a>.</div>`;
    return;
  }
  hcEditingId = null;
  const algoName = (mode) => algos.algorithms.find((a) => a.mode === mode)?.name || `mode ${mode}`;
  const attackName = (mode) => HC_ATTACK_MODES.find(([m]) => m === mode)?.[1] || `mode ${mode}`;
  const algoOptions = algos.algorithms.map((a) => `<option value="${a.mode}">${a.mode} - ${esc(a.name)}</option>`).join("");
  const wlOptions = () => `<option value="">– choose –</option>` + wl.wordlists.map((n) => `<option value="${esc(n)}">${esc(n)}</option>`).join("");
  const ruleOptions = `<option value="">(none)</option>` + wl.rules.map((n) => `<option value="${esc(n)}">${esc(n)}</option>`).join("");

  main.innerHTML = `
  <div class="card"><h2>Wordlists</h2>
    <div class="form">
      <div><label>URL, magnet link, or .torrent URL (e.g. a weakpass.com link)</label>
        <input id="hcDlUrl" placeholder="https://... or magnet:?xt=urn:btih:…"></div>
      <div><label>Save as (optional, ignored for a torrent)</label><input id="hcDlName" placeholder="leave blank to use the URL's own name"></div>
      <div class="full"><button class="primary" id="hcDlSubmit">Download</button>
        <div class="help">A direct link is downloaded in the background by the worker, so a large
          file over a slow connection won't block the dashboard; a compressed one (.gz/.bz2/.xz/.zst)
          is kept compressed - hashcat reads it straight through a pipe, no decompressing it yourself.
          A magnet or .torrent link instead goes through qBittorrent, saved to this same folder -
          track its progress on the <a href="#downloads">Downloads</a> page.</div>
      </div>
    </div>
    <div id="hcDownloads"></div>
  </div>
  <div class="card"><h2>New job</h2><div class="form">
    <div><label>Name (optional)</label><input id="hcName" placeholder="e.g. router config backup"></div>
    <div><label>Algorithm</label><select id="hcAlgo">${algoOptions}</select></div>
    <div><label>…or custom mode # </label><input id="hcAlgoCustom" type="number" min="0" placeholder="e.g. 22000"></div>
    <div><label>Attack mode</label><select id="hcAttack">${HC_ATTACK_MODES.map(([m, l]) => `<option value="${m}">${esc(l)}</option>`).join("")}</select></div>
    <div><label>Device</label><div class="row small" style="gap:14px;margin-top:6px">
      <label><input type="radio" name="hc_device" value="auto" checked> Auto</label>
      <label><input type="radio" name="hc_device" value="cpu"> CPU</label>
      <label title="${devices.has_gpu ? "" : "No GPU device found"}"><input type="radio" name="hc_device" value="gpu" ${devices.has_gpu ? "" : "disabled"}> GPU</label>
    </div></div>
    <div class="hc-field" data-field="wordlist"><label>Wordlist</label><select id="hcWordlist">${wlOptions()}</select></div>
    <div class="hc-field" data-field="wordlist2"><label>Second wordlist (combinator)</label><select id="hcWordlist2">${wlOptions()}</select></div>
    <div class="hc-field" data-field="mask"><label>Mask</label><input id="hcMask" placeholder="?l?l?l?l?l?l?l?l">
      <div class="help">hashcat mask syntax: ?l lowercase, ?u uppercase, ?d digit, ?s symbol, ?a any.</div></div>
    <div><label>Rules (optional)</label><select id="hcRules">${ruleOptions}</select></div>
    <div><label style="margin-top:22px"><input type="checkbox" id="hcUsername"> Hash lines include a username (user:hash)</label></div>
    <div class="full"><label>Extra hashcat arguments (advanced)</label><input id="hcExtra" placeholder="--force -O"></div>
    <div class="full"><label>Hashes (one per line, all the same algorithm)</label>
      <textarea id="hcHashes" rows="6" placeholder="5f4dcc3b5aa765d61d8327deb882cf99"></textarea>
      <div class="help">${wl.wordlists.length === 0 ? `No wordlists found in <code>${esc(settings.hashcat_wordlists_dir)}</code> - add some there, or change the folder in <a href="#settings">Settings</a>.` : ""}</div></div>
    <div class="full row">
      <button class="primary" id="hcSubmit">Queue job</button>
      <button class="link" id="hcCancelEdit" style="display:none">cancel edit</button>
    </div>
  </div></div>
  <div id="hcLive"></div>`;

  const updateFields = () => {
    const mode = Number($("#hcAttack").value);
    $$(".hc-field").forEach((el) => {
      const need = { wordlist: HC_NEEDS_WORDLIST, wordlist2: HC_NEEDS_WORDLIST2, mask: HC_NEEDS_MASK }[el.dataset.field];
      el.style.display = need.has(mode) ? "" : "none";
    });
  };
  $("#hcAttack").onchange = updateFields;
  updateFields();

  function renderWordlistOptions() {
    const rOptions = `<option value="">(none)</option>` + wl.rules.map((n) => `<option value="${esc(n)}">${esc(n)}</option>`).join("");
    for (const [sel, html] of [[$("#hcWordlist"), wlOptions()], [$("#hcWordlist2"), wlOptions()], [$("#hcRules"), rOptions]]) {
      if (!sel) continue;
      const v = sel.value;
      sel.innerHTML = html;
      if ([...sel.options].some((o) => o.value === v)) sel.value = v;
    }
  }

  $("#hcDlSubmit").onclick = async () => {
    const url = $("#hcDlUrl").value.trim();
    if (!url) return;
    const r = await act(() => api("/api/hashcat/wordlists/download", {
      method: "POST", body: { url, filename: $("#hcDlName").value.trim() },
    }));
    if (r) {
      toast(r.torrent ? "Sent to qBittorrent - see the Downloads page" : "Download queued");
      $("#hcDlUrl").value = ""; $("#hcDlName").value = ""; refreshHcLive();
    }
  };

  function dlSizeLine(d) {
    const mb = (n) => (n / 1e6).toFixed(1) + " MB";
    if (d.status === "downloading" && d.bytes_total) {
      const pct = (100 * d.bytes_done / d.bytes_total).toFixed(1);
      return `${pctBar(Number(pct), "ok")}<span class="small">${pct}% · ${mb(d.bytes_done)} / ${mb(d.bytes_total)}</span>`;
    }
    if (d.status === "downloading") return `<span class="small">${mb(d.bytes_done)} downloaded (size unknown)</span>`;
    if (d.status === "done") return `<span class="small">${mb(d.bytes_done)}</span>`;
    return "";
  }

  function dlLine(d) {
    const statusPill = { done: "ok", failed: "bad", canceled: "", canceling: "warn" };
    return `<div class="job">
      <div class="row"><b style="flex:1">${esc(d.filename)}</b>
        <span class="pill ${statusPill[d.status] || "acc"}">${esc(d.status)}</span>
        ${["queued", "downloading"].includes(d.status) ? `<button class="link danger" data-dlcancel="${d.id}">cancel</button>` : ""}
        ${["done", "failed", "canceled"].includes(d.status) ? `<button class="link danger" data-dldelete="${d.id}">clear</button>` : ""}
      </div>
      <div class="muted small" style="word-break:break-all">${esc(d.url)}</div>
      ${dlSizeLine(d)}
      ${d.message ? `<div class="muted small">${esc(d.message)}</div>` : ""}
    </div>`;
  }

  const toPath = (dir, name) => name ? dir.replace(/\/$/, "") + "/" + name : null;
  const fromPath = (dir, path) => path && path.startsWith(dir.replace(/\/$/, "") + "/") ? path.slice(dir.replace(/\/$/, "").length + 1) : "";

  function resetHcForm() {
    hcEditingId = null;
    $("#hcSubmit").textContent = "Queue job";
    $("#hcCancelEdit").style.display = "none";
    $("#hcName").value = ""; $("#hcAlgoCustom").value = ""; $("#hcMask").value = "";
    $("#hcUsername").checked = false; $("#hcExtra").value = ""; $("#hcHashes").value = "";
    $("#hcWordlist").value = ""; $("#hcWordlist2").value = ""; $("#hcRules").value = "";
    document.querySelector("input[name=hc_device][value=auto]").checked = true;
    updateFields();
  }
  $("#hcCancelEdit").onclick = resetHcForm;

  function populateHcFormForEdit(j) {
    hcEditingId = j.id;
    $("#hcName").value = j.name || "";
    const known = algos.algorithms.some((a) => a.mode === j.hash_mode);
    $("#hcAlgo").value = known ? j.hash_mode : $("#hcAlgo").value;
    $("#hcAlgoCustom").value = known ? "" : j.hash_mode;
    $("#hcAttack").value = j.attack_mode;
    document.querySelector(`input[name=hc_device][value="${j.device_mode}"]`).checked = true;
    $("#hcWordlist").value = fromPath(settings.hashcat_wordlists_dir, j.wordlist);
    $("#hcWordlist2").value = fromPath(settings.hashcat_wordlists_dir, j.wordlist2);
    $("#hcRules").value = fromPath(settings.hashcat_rules_dir, j.rules);
    $("#hcMask").value = j.mask || "";
    $("#hcUsername").checked = !!j.username;
    $("#hcExtra").value = j.extra_args || "";
    $("#hcHashes").value = j.hashes || "";
    updateFields();
    $("#hcSubmit").textContent = "Save changes";
    $("#hcCancelEdit").style.display = "";
    main.scrollIntoView({ behavior: "smooth" });
  }

  $("#hcSubmit").onclick = async () => {
    const attack_mode = Number($("#hcAttack").value);
    const hash_mode = $("#hcAlgoCustom").value !== "" ? Number($("#hcAlgoCustom").value) : Number($("#hcAlgo").value);
    const device_mode = $("input[name=hc_device]:checked").value;
    const wordlistName = $("#hcWordlist").value, wordlist2Name = $("#hcWordlist2").value, rulesName = $("#hcRules").value;
    const body = {
      name: $("#hcName").value, hash_mode, attack_mode, device_mode,
      hashes: $("#hcHashes").value,
      wordlist: toPath(settings.hashcat_wordlists_dir, wordlistName),
      wordlist2: toPath(settings.hashcat_wordlists_dir, wordlist2Name),
      rules: toPath(settings.hashcat_rules_dir, rulesName),
      mask: $("#hcMask").value || null,
      username: $("#hcUsername").checked,
      extra_args: $("#hcExtra").value,
    };
    const editing = hcEditingId;
    const r = editing
      ? await act(() => api(`/api/hashcat/jobs/${editing}`, { method: "PUT", body }), "Saved")
      : await act(() => api("/api/hashcat/jobs", { method: "POST", body }), "Queued");
    if (r) { resetHcForm(); refreshHcLive(); }
  };

  async function loadHcResults(id) {
    const box = $(`[data-hcresults="${id}"]`);
    if (!box) return;
    box.innerHTML = '<div class="muted small">Loading…</div>';
    const r = await api(`/api/hashcat/jobs/${id}`);
    const box2 = $(`[data-hcresults="${id}"]`);
    if (!box2) return;
    box2.innerHTML = r.results.length
      ? `<div class="table-wrap" style="margin-top:8px"><table><tr><th>Hash</th><th>Plaintext</th><th></th></tr>
          ${r.results.map((x) => `<tr><td class="path">${esc(x.hash)}</td><td>${esc(x.plaintext)}</td>
            <td><button class="link" data-hccopy="${esc(x.plaintext)}">copy</button></td></tr>`).join("")}</table></div>`
      : '<div class="muted small">Nothing cracked.</div>';
    $$("[data-hccopy]", box2).forEach((b) => (b.onclick = () => navigator.clipboard.writeText(b.dataset.hccopy).then(() => toast("Copied"))));
  }

  function hashesPreview(j) {
    const all = (j.hashes || "").split("\n").filter(Boolean);
    if (!all.length) return "";
    const isOpen = hcHashesExpanded.has(j.id);
    const shown = isOpen ? all : all.slice(0, 3);
    const extra = all.length - shown.length;
    return `<div class="muted small" style="margin-top:4px">
      <div class="path" style="white-space:pre-wrap;word-break:break-all">${shown.map(esc).join("\n")}</div>
      ${extra > 0 ? `<button class="link" data-hctoggle="${j.id}">+${extra} more</button>`
        : isOpen && all.length > 3 ? `<button class="link" data-hctoggle="${j.id}">show less</button>` : ""}
    </div>`;
  }

  function hcJobLine(j) {
    let devicesLine = "";
    if (j.devices_json) {
      try {
        const ds = JSON.parse(j.devices_json);
        devicesLine = ds.map((dv) => `${esc(dv.name || "")}${dv.speed ? " " + dv.speed + " H/s" : ""}${dv.temp != null ? " " + dv.temp + "°C" : ""}`).join(" · ");
      } catch { /* not parseable yet */ }
    }
    return `<div class="job">
      <div class="row"><div class="name" style="flex:1">${esc(j.name || "job #" + j.id)}
        <div class="muted small">${esc(algoName(j.hash_mode))} · ${esc(attackName(j.attack_mode))} · ${esc(j.device_mode)}</div></div>
      <span class="pill ${j.status === "running" ? "ok" : j.status === "paused" ? "warn" : "acc"}">${esc(j.status)}</span>
      ${j.status === "queued" ? `<button class="link" data-hcedit="${j.id}">edit</button>` : ""}
      <button class="link danger" data-hccancel="${j.id}">cancel</button></div>
      ${["running", "paused"].includes(j.status) ? `<div class="row" style="margin-top:8px"><div style="flex:1">${pctBar(j.progress, "ok")}</div>
        <span class="small">${(j.progress || 0).toFixed(1)}% · ${esc(j.speed || "")} · cracked ${j.cracked_count}/${j.total_hashes}</span></div>` : ""}
      ${j.message ? `<div class="muted small">${esc(j.message)}</div>` : ""}
      ${devicesLine ? `<div class="muted small">${devicesLine}</div>` : ""}
      ${hashesPreview(j)}
    </div>`;
  }

  function hcHistoryRow(j) {
    const open = hcHistoryExpanded.has(j.id);
    const statusPill = { done: "ok", failed: "bad", canceled: "" };
    return `<div class="job"><div class="row" style="cursor:pointer" data-hchgroup="${j.id}">
        <b style="flex:1">${esc(j.name || "job #" + j.id)}
          <div class="muted small" style="font-weight:normal">${esc(algoName(j.hash_mode))} · ${esc(attackName(j.attack_mode))}</div></b>
        <span class="pill ${statusPill[j.status] || ""}">${esc(j.status)}</span>
        <span class="muted small">${ago(j.finished)}</span>
        <button class="link">${open ? "hide" : "show"}</button></div>
      ${j.message ? `<div class="muted small">${esc(j.message)}</div>` : ""}
      ${hashesPreview(j)}
      <div data-hcresults="${j.id}"></div>
      <div class="row" style="margin-top:6px"><button class="link danger" data-hcdelete="${j.id}">delete</button></div>
    </div>`;
  }

  async function refreshHcLive() {
    if (view !== "hashcat") return;
    const [d, dl, freshWl] = await Promise.all([
      api("/api/hashcat/jobs"), api("/api/hashcat/wordlists/downloads"), api("/api/hashcat/wordlists"),
    ]);
    if (view !== "hashcat" || !$("#hcLive")) return;
    wl.wordlists = freshWl.wordlists;
    wl.rules = freshWl.rules;
    renderWordlistOptions();
    if ($("#hcDownloads")) {
      $("#hcDownloads").innerHTML = dl.downloads.length
        ? dl.downloads.map(dlLine).join("") : '<div class="muted small">No downloads yet.</div>';
      $$("[data-dlcancel]").forEach((b) => (b.onclick = () =>
        act(() => api(`/api/hashcat/wordlists/downloads/${b.dataset.dlcancel}/cancel`, { method: "POST" }), "Canceling…").then(refreshHcLive)));
      $$("[data-dldelete]").forEach((b) => (b.onclick = () =>
        act(() => api(`/api/hashcat/wordlists/downloads/${b.dataset.dldelete}`, { method: "DELETE" }), "Cleared").then(refreshHcLive)));
    }
    const activeAndQueued = [...d.running, ...d.queued];
    $("#hcLive").innerHTML = `
    <div class="card"><h2>Running / Queued <span class="muted small">${activeAndQueued.length}</span></h2>
      ${activeAndQueued.length ? activeAndQueued.map(hcJobLine).join("") : '<div class="empty">No hashcat jobs running or queued.</div>'}
    </div>
    <div class="card"><h2>History <span class="muted small">${d.history.length}</span></h2>
      ${d.history.length ? d.history.map(hcHistoryRow).join("") : '<div class="muted">Nothing finished yet.</div>'}
    </div>`;
    $$("[data-hccancel]").forEach((b) => (b.onclick = () => act(() => api(`/api/hashcat/jobs/${b.dataset.hccancel}/cancel`, { method: "POST" }), "Canceling…").then(refreshHcLive)));
    $$("[data-hcdelete]").forEach((b) => (b.onclick = () => confirm("Delete this job and its results?") &&
      act(() => api(`/api/hashcat/jobs/${b.dataset.hcdelete}`, { method: "DELETE" }), "Deleted").then(refreshHcLive)));
    $$("[data-hchgroup]").forEach((el) => (el.onclick = () => {
      const id = Number(el.dataset.hchgroup);
      if (hcHistoryExpanded.has(id)) hcHistoryExpanded.delete(id); else hcHistoryExpanded.add(id);
      refreshHcLive();
    }));
    $$("[data-hcedit]").forEach((b) => (b.onclick = () => {
      const j = activeAndQueued.find((x) => x.id === Number(b.dataset.hcedit));
      if (j) populateHcFormForEdit(j);
    }));
    $$("[data-hctoggle]").forEach((b) => (b.onclick = () => {
      const id = Number(b.dataset.hctoggle);
      if (hcHashesExpanded.has(id)) hcHashesExpanded.delete(id); else hcHashesExpanded.add(id);
      refreshHcLive();
    }));
    for (const id of hcHistoryExpanded) loadHcResults(id);
  }
  await refreshHcLive();
  timer = setInterval(() => { if (!document.hidden) refreshHcLive(); }, 2000);
};

// ---------------------------------------------------------------- settings
views.settings = async () => {
  const s = await api("/api/settings");
  const opt = (name, values) => values.map((v) => `<option ${s[name] === v[0] ? "selected" : ""} value="${v[0]}">${v[1]}</option>`).join("");
  const QUICK_NAV = [["sec-library", "Library"], ["sec-storage", "Storage"], ["sec-encoding", "Encoding"],
    ["sec-remote", "Remote workers"], ["sec-hashcat", "Hashcat"], ["sec-notify", "Notifications"],
    ["sec-services", "Services"], ["sec-system", "System"], ["af", "Account"], ["qf", "qBittorrent"]];
  main.innerHTML = `
  <div class="card" style="margin-bottom:14px"><div class="row small" id="setnav">
    ${QUICK_NAV.map(([id, label]) => `<button type="button" class="link" data-jump="${id}">${esc(label)}</button>`).join("")}
  </div></div>
  <form id="sf">
  <div class="card" id="sec-library"><h2>Library</h2><div class="form">
    <div class="full"><label>Library folders to scan (one per line)</label><textarea name="library_roots">${esc(s.library_roots.join("\n"))}</textarea>
      <div class="help">Local: /srv/media. Network drives appear under /mnt/&lt;name&gt; - add one below.</div></div>
    <div><label>Rescan every (hours)</label><input type="number" name="scan_interval_hours" min="1" value="${s.scan_interval_hours}"></div>
    <div><label>Check for duplicates every (hours, 0 = off)</label><input type="number" name="dedup_scan_interval_hours" min="0" value="${s.dedup_scan_interval_hours}">
      <div class="help">Hashes whole files to find exact copies - much heavier than the regular scan, so it runs on its own, slower schedule (or click "Scan now" on the <a href="#duplicates">Duplicates</a> page).</div></div>
    <div><label>Duplicate frame match threshold (%)</label><input type="number" name="dedup_similarity_threshold" min="0" max="100" value="${s.dedup_similarity_threshold}">
      <div class="help">How similar sampled frames need to be to flag two differently-named files as the same video. Lower catches more but risks false matches; nothing is ever deleted without you reviewing it either way.</div></div>
    <div><label>Duplicate scan: parallel comparisons (0 = auto)</label><input type="number" name="dedup_parallel_workers" min="0" value="${s.dedup_parallel_workers}">
      <div class="help">How many ffmpeg frame comparisons run at once during the slow visual pass. Auto uses all but one CPU core - lower this if a scan competes too much with an active stream/encode.</div></div>
    <div><label>Ignore files smaller than (MB)</label><input type="number" name="min_size_mb" min="0" value="${s.min_size_mb}"></div>
    <div><label>Default download folder</label><input name="default_save_root" value="${esc(s.default_save_root)}"></div>
    <div class="full"><label><input type="checkbox" name="auto_queue" ${s.auto_queue ? "checked" : ""}> Automatically queue new files found by scans that are worth encoding</label>
      <div class="help">Same rule as the Library's "Worth encoding" filter: skips HEVC/AV1, anything under the minimum size, and anything already efficient for its resolution/frame rate (see Encoding below).</div></div>
  </div></div>
  <div class="card" id="sec-encoding"><h2>Encoding</h2><div class="form">
    <div><label>Encoder</label><select name="encoder">${opt("encoder", [["qsv", "Intel Quick Sync (fast)"], ["x265", "x265 on CPU (slow, smallest)"]])}</select></div>
    <div><label>Quality (lower = better, bigger)</label><input type="number" name="quality" min="1" max="51" value="${s.quality}">
      <div class="help">Quick Sync: 21–25 is a good range. x265: 20–24.</div></div>
    <div><label>Preset</label><select name="preset">${opt("preset", ["veryfast", "faster", "fast", "medium", "slow", "slower", "veryslow"].map((x) => [x, x]))}</select></div>
    <div><label>10-bit output</label><select name="ten_bit">${opt("ten_bit", [["auto", "Match source"], ["always", "Always (less banding)"], ["never", "Never (old TVs)"]])}</select></div>
    <div><label>Skip files already this efficient (kbps at 1080p24 h264, 0 = off)</label><input type="number" name="skip_efficient_kbps_1080p" min="0" value="${s.skip_efficient_kbps_1080p}">
      <div class="help">Files whose bitrate - scaled for their actual resolution, frame rate and source codec - is already at or below this are left alone, even if not HEVC yet. E.g. a well-compressed 300 MB H.264 episode has nothing worth re-encoding.</div></div>
    <div><label>Keep result only if it saves at least (%)</label><input type="number" name="min_saving_pct" min="0" value="${s.min_saving_pct}"></div>
    <div><label>Keep originals for (days, 0 = delete)</label><input type="number" name="keep_originals_days" min="0" value="${s.keep_originals_days}"></div>
    <div><label>Scratch folder (temp files)</label><input name="scratch_dir" value="${esc(s.scratch_dir)}"></div>
  </div></div>
  <div class="card"><h2>When to encode</h2><div class="form">
    <div><label>Schedule</label><select name="schedule_mode">${opt("schedule_mode", [["always", "Any time"], ["window", "Only in a time window"]])}</select></div>
    <div><label>From</label><input name="window_start" value="${esc(s.window_start)}" placeholder="01:00"></div>
    <div><label>To</label><input name="window_end" value="${esc(s.window_end)}" placeholder="08:00"></div>
    <div class="full"><label><input type="checkbox" name="pause_while_streaming" ${s.pause_while_streaming ? "checked" : ""}> Pause encoding while someone is watching (needs the API key below)</label></div>
  </div></div>
  <div class="card" id="sec-remote"><h2>Remote encode workers</h2><div class="form">
    <div class="full"><label><input type="checkbox" name="remote_workers_enabled" ${s.remote_workers_enabled ? "checked" : ""}> Let another computer on this network help with encoding</label>
      <div class="help">On that computer (needs Python 3 and ffmpeg), run:<br><code>python3 nyaworker.py --server ${esc(location.hostname)}</code><br>
      and enter this dashboard's password when it asks - no separate account to set up, no SMB share involved. It picks up queued encode jobs whenever it's running, downloading and uploading straight over the same connection. You can stop it any time; its current job just goes back in the queue.
      <br>Got a GPU on that computer (AMD or Intel, Linux only)? Add <code>--encoder vaapi</code> to use it instead of software encoding.</div></div>
  </div></div>
  <div class="card" id="sec-hashcat"><h2>Hashcat</h2><div class="form">
    <div class="full"><label><input type="checkbox" name="hashcat_enabled" ${s.hashcat_enabled ? "checked" : ""}> Enable the hashcat cracking panel</label>
      <div class="help">Off by default - a resource-hungry feature most installs never touch. Turn this on to use the <a href="#hashcat">Hashcat</a> page.</div></div>
    <div><label>While a duplicate scan is running</label><select name="hashcat_during_dedup">${opt("hashcat_during_dedup", [["pause", "Pause hashcat"], ["low_priority", "Keep running, lower priority"], ["always", "Run at full priority (concurrent)"]])}</select></div>
    <div><label>While an encode job is running</label><select name="hashcat_during_encode">${opt("hashcat_during_encode", [["pause", "Pause hashcat"], ["low_priority", "Keep running, lower priority"], ["always", "Run at full priority (concurrent)"]])}</select></div>
    <div><label>Wordlists folder</label><input name="hashcat_wordlists_dir" value="${esc(s.hashcat_wordlists_dir)}"></div>
    <div><label>Rules folder</label><input name="hashcat_rules_dir" value="${esc(s.hashcat_rules_dir)}"></div>
    <div class="full"><label><input type="checkbox" name="hashcat_remote_workers_enabled" ${s.hashcat_remote_workers_enabled ? "checked" : ""}> Let other computers on this network help crack jobs too</label>
      <div class="help">On each of those computers (needs Python 3 and hashcat), run:<br><code>python3 nyahashworker.py --server ${esc(location.hostname)}</code><br>
      and enter this dashboard's password when it asks. A job's keyspace is split into slices that this box's own worker and every connected nyahashworker instance each claim a piece of, so they all crack the same job at once - the actual speed-up. A wordlist/rules file is only ever downloaded once per machine, then cached there for every future job that reuses it.
      <br>Add <code>--device-mode gpu</code> (or <code>cpu</code>) to pick that computer's own hashcat backend; it defaults to auto.</div></div>
  </div></div>
  <div class="card" id="sec-notify" style="margin-bottom:14px"><h2>Notifications</h2><div class="form">
    <div class="full"><label>Webhook URL</label><input name="notify_webhook_url" value="${esc(s.notify_webhook_url)}" placeholder="https://ntfy.sh/your-topic-here">
      <div class="help">Pinged when the duplicate scan finishes or the encode queue empties out - either can now run for hours unattended. Works directly with <a href="https://ntfy.sh" target="_blank">ntfy</a> (self-hosted or ntfy.sh); for anything else, it's a plain POST with the message as the body and a Title header. Leave empty to turn off.</div>
      <button type="button" id="notifytest" style="margin-top:8px">Send test notification</button></div>
  </div></div>
  <div class="card" id="sec-services"><h2>Jellyfin & qBittorrent</h2><div class="form">
    <div class="full"><label>Jellyfin API key</label><input name="jellyfin_api_key" value="${esc(s.jellyfin_api_key)}" placeholder="Jellyfin → Dashboard → API Keys → +">
      <div class="help">Created automatically on first start. Used to see who's watching, pause encoding during playback and refresh the library after encodes.</div></div>
    <div class="full kv small"><span class="k">qBittorrent login</span><span><code>${esc(s._qbit_user)}</code> / <code>${esc(s._qbit_password)}</code>
      · <a href="http://${location.hostname}:${s._qbit_port}/" target="_blank">open qBittorrent ↗</a> · change below</span></div>
    <div class="full kv small"><span class="k">Jellyfin login</span><span><code>${esc(s._jellyfin_user)}</code>
      · <a href="http://${location.hostname}:${s._jellyfin_port}/" target="_blank">open Jellyfin ↗</a> · change below</span></div>
  </div></div>
  <div class="row" style="margin-top:14px"><button class="primary" type="submit">Save settings</button></div>
  </form>
  <div class="card" id="sec-storage" style="margin-top:14px"><h2>Network drives</h2><div id="stb" class="muted">Loading…</div></div>
  <div class="card"><h2>Sharing</h2><div id="shb" class="muted">Loading…</div></div>
  <div class="card" id="sec-system" style="margin-top:14px"><h2>System</h2>
    <div class="row">
      <button type="button" id="sysUpdate">Check for updates</button><span class="spacer"></span>
      <button type="button" id="sysReboot">Reboot</button>
      <button type="button" class="danger" id="sysPoweroff">Power off</button>
    </div>
    <div id="sysUpdateOut" class="muted small" style="margin-top:8px"></div>
  </div>
  <form id="af" class="card" style="margin-top:14px"><h2>Account</h2><div class="form">
    <div><label>New dashboard password</label><input type="password" name="admin_password" autocomplete="new-password" placeholder="leave empty to keep it"></div>
    <div><label>qBittorrent username</label><input name="qbit_username" value="${esc(s._qbit_user)}" autocomplete="username"></div>
    <div><label>New qBittorrent password</label><input type="password" name="qbit_password" autocomplete="new-password" placeholder="leave empty to keep it"></div>
    <div><label>New Jellyfin password (username: ${esc(s._jellyfin_user)})</label><input type="password" name="jellyfin_password" autocomplete="new-password" placeholder="leave empty to keep it"></div>
    <div class="full"><label>Limited/VPN login ${s._viewer_enabled ? '<span class="pill ok">enabled</span>' : '<span class="pill">disabled</span>'}</label>
      <input type="password" name="viewer_password" autocomplete="new-password" placeholder="leave empty to keep it">
      <div class="help">A second, separate password with read-only access (plus adding torrents/RSS feeds) - meant to be handed out to someone connecting over the VPN instead of the real dashboard password.</div></div>
    <div><label><input type="checkbox" name="viewer_disable"> Disable the limited/VPN login</label></div>
    <div class="full"><button class="primary" type="submit">Update credentials</button></div>
  </div></form>
  <form id="qf" class="card" style="margin-top:14px"><h2>qBittorrent</h2><div id="qfb" class="muted">Loading…</div></form>`;
  $$("#setnav [data-jump]").forEach((b) => (b.onclick = () => $("#" + b.dataset.jump)?.scrollIntoView({ behavior: "smooth", block: "start" })));
  qbitSettings();
  storageSettings();
  shareSettings();
  folderInput($("#sf [name=scratch_dir]")); folderInput($("#sf [name=default_save_root]"));
  folderInput($("#sf [name=hashcat_wordlists_dir]")); folderInput($("#sf [name=hashcat_rules_dir]"));
  $("#sf").onsubmit = async (e) => {
    e.preventDefault();
    const f = new FormData(e.target), body = {};
    for (const k of Object.keys(s)) {
      if (k.startsWith("_")) continue;
      const el = e.target.elements[k];
      if (!el) continue;
      body[k] = el.type === "checkbox" ? el.checked : el.type === "number" ? Number(f.get(k)) : f.get(k);
    }
    body.library_roots = String(body.library_roots).split("\n").map((x) => x.trim()).filter(Boolean);
    await act(() => api("/api/settings", { method: "PUT", body }), "Saved");
  };
  $("#notifytest").onclick = async () => {
    const url = $("#sf [name=notify_webhook_url]").value.trim();
    await act(() => api("/api/notify/test", { method: "POST", body: { url } }), "Sent - check your phone/device");
  };
  $("#af").onsubmit = async (e) => {
    e.preventDefault();
    const el = e.target.elements;
    await act(() => api("/api/account/credentials", { method: "POST", body: {
      admin_password: el.admin_password.value, qbit_username: el.qbit_username.value, qbit_password: el.qbit_password.value,
      jellyfin_password: el.jellyfin_password.value,
      viewer_password: el.viewer_disable.checked ? "" : (el.viewer_password.value || null),
    } }), "Credentials updated");
    el.admin_password.value = ""; el.qbit_password.value = ""; el.jellyfin_password.value = ""; el.viewer_password.value = ""; el.viewer_disable.checked = false;
    views.settings();
  };
  $("#sysPoweroff").onclick = () => confirm("Power off the server now? Everyone loses access until you turn it back on.") &&
    requestPower("poweroff", "Powering off…");
  $("#sysReboot").onclick = () => confirm("Reboot the server now? It'll be unreachable for a minute or two.") &&
    requestPower("reboot", "Rebooting…");
  $("#sysUpdate").onclick = () => confirm("Update NyaBox now? This pulls the latest version and restarts the stack - a minute or two of downtime.") &&
    requestPower("update", "Update started…").then(() => pollUpdate());
  pollUpdate();
};

async function requestPower(action, okMsg) {
  return act(() => api("/api/power", { method: "POST", body: { action } }), okMsg);
}

// Shows the result of the last update, even if the page was reloaded while it was running.
async function pollUpdate() {
  const out = $("#sysUpdateOut");
  for (;;) {
    let r;
    try { r = await api("/api/update"); } catch { return; }
    if (view !== "settings" || !$("#sysUpdateOut")) return;
    if (!r || !r.running) {
      if (r && r.started) {
        $("#sysUpdateOut").innerHTML = r.ok === false ? `<span class="err">Update failed: ${esc((r.message || "").slice(-500))}</span>`
          : r.ok ? "Last update finished - the stack may still be restarting." : "";
      }
      return;
    }
    if (out) out.textContent = "Updating… (git pull, redeploy, restart - this can take a minute or two)";
    await new Promise((res) => setTimeout(res, 3000));
  }
}

// ---------------------------------------------------------------- qBittorrent settings card
async function qbitSettings() {
  let p;
  try { p = await api("/api/qbit/prefs"); } catch (e) { $("#qfb").innerHTML = `<span class="err">${esc(e.message)}</span>`; return; }
  const kib = (n) => Math.round((n || 0) / 1024);
  const hm = (h, m) => `${String(h ?? 0).padStart(2, "0")}:${String(m ?? 0).padStart(2, "0")}`;
  const chk = (k, label) => `<label><input type="checkbox" name="${k}" ${p[k] ? "checked" : ""}> ${label}</label>`;
  const num = (k, label, v, help = "") => `<div><label>${label}</label><input type="number" min="0" step="any" name="${k}" value="${v}">${help ? `<div class="help">${help}</div>` : ""}</div>`;
  const sel = (k, label, opts) => `<div><label>${label}</label><select name="${k}">${opts.map(([v, t]) => `<option value="${v}" ${p[k] == v ? "selected" : ""}>${t}</option>`).join("")}</select></div>`;
  $("#qfb").outerHTML = `<div class="form">
    <h3 class="full">Speed limits (KiB/s, 0 = unlimited)</h3>
    ${num("dl_limit", "Download", kib(p.dl_limit))}${num("up_limit", "Upload", kib(p.up_limit))}
    ${num("alt_dl_limit", "Slow mode download", kib(p.alt_dl_limit))}${num("alt_up_limit", "Slow mode upload", kib(p.alt_up_limit))}
    <div class="full">${chk("scheduler_enabled", "Switch to slow mode automatically")}</div>
    <div><label>From</label><input name="sched_from" value="${hm(p.schedule_from_hour, p.schedule_from_min)}"></div>
    <div><label>To</label><input name="sched_to" value="${hm(p.schedule_to_hour, p.schedule_to_min)}"></div>
    ${sel("scheduler_days", "Days", [[0, "Every day"], [1, "Weekdays"], [2, "Weekends"], [3, "Monday"], [4, "Tuesday"], [5, "Wednesday"], [6, "Thursday"], [7, "Friday"], [8, "Saturday"], [9, "Sunday"]])}
    <h3 class="full">Queue</h3>
    <div class="full">${chk("queueing_enabled", "Limit how many torrents run at once")}</div>
    ${num("max_active_downloads", "Active downloads", p.max_active_downloads)}${num("max_active_uploads", "Active uploads", p.max_active_uploads)}
    ${num("max_active_torrents", "Active torrents", p.max_active_torrents)}
    <h3 class="full">Seeding</h3>
    <div>${chk("max_ratio_enabled", "Stop at ratio")}<input type="number" min="0" step="0.1" name="max_ratio" value="${p.max_ratio < 0 ? 2 : p.max_ratio}"></div>
    <div>${chk("max_seeding_time_enabled", "Stop after (minutes)")}<input type="number" min="0" name="max_seeding_time" value="${p.max_seeding_time < 0 ? 1440 : p.max_seeding_time}"></div>
    ${sel("max_ratio_act", "Then", [[0, "Stop torrent"], [1, "Remove torrent (keep files)"], [3, "Remove torrent and files"], [2, "Super seeding"]])}
    <h3 class="full">Network</h3>
    <div><label>Listening port</label><input value="${p.listen_port}" disabled><div class="help">Change TORRENT_PORT in /etc/nyabox/nyabox.conf, then <code>nyabox apply</code> (keeps firewall + port mapping in sync).</div></div>
    ${sel("encryption", "Encryption", [[0, "Prefer encryption"], [1, "Require encryption"], [2, "Disable encryption"]])}
    ${num("max_connec", "Max connections", p.max_connec)}
    <div class="full row">${chk("upnp", "UPnP / NAT-PMP (ask the router to open the port)")} ${chk("dht", "DHT")} ${chk("pex", "PeX")} ${chk("lsd", "Local peer discovery")}</div>
    <div class="full"><button class="primary" type="submit">Save qBittorrent settings</button></div></div>`;
  $("#qf").onsubmit = async (e) => {
    e.preventDefault();
    const el = e.target.elements, b = {};
    for (const k of ["dl_limit", "up_limit", "alt_dl_limit", "alt_up_limit"]) b[k] = Math.round(Number(el[k].value) * 1024);
    for (const k of ["max_active_downloads", "max_active_uploads", "max_active_torrents", "max_seeding_time", "max_connec", "scheduler_days", "max_ratio_act", "encryption"]) b[k] = Number(el[k].value);
    b.max_ratio = Number(el.max_ratio.value);
    for (const k of ["scheduler_enabled", "queueing_enabled", "max_ratio_enabled", "max_seeding_time_enabled", "upnp", "dht", "pex", "lsd"]) b[k] = el[k].checked;
    const t = (v) => { const m = /^(\d{1,2}):(\d{2})$/.exec(v.trim()); if (!m) throw new Error("time must look like 01:30"); return [Number(m[1]), Number(m[2])]; };
    try { [b.schedule_from_hour, b.schedule_from_min] = t(el.sched_from.value); [b.schedule_to_hour, b.schedule_to_min] = t(el.sched_to.value); }
    catch (err) { toast(err.message, true); return; }
    await act(() => api("/api/qbit/prefs", { method: "PUT", body: b }), "qBittorrent settings saved");
  };
}

// ---------------------------------------------------------------- network drives card
async function storageSettings() {
  let shares;
  try { shares = await api("/api/storage"); } catch (e) { $("#stb").innerHTML = `<span class="err">${esc(e.message)}</span>`; return; }
  const rows = shares.length
    ? shares.map((s) => `<div class="full kv small"><span class="k">${esc(s.name)}</span><span>
        //${esc(s.server)}/${esc(s.share)} · ${s.mounted ? "mounted at /mnt/" + esc(s.name) : "mounting… (reopen this page to check again)"}
        · <button type="button" class="link" data-rm="${esc(s.name)}">remove</button></span></div>`).join("")
    : `<div class="full muted">No network drives added yet.</div>`;
  $("#stb").outerHTML = `<div class="form" id="stb">
    ${rows}
    <h3 class="full">Add an SMB/CIFS network drive</h3>
    <div class="full help">For a NAS share over the network, not a USB drive plugged into this machine - those mount themselves automatically under /mnt/usb/&lt;name&gt; (see <code>nyabox storage list</code> on the server).</div>
    <div><label>Name (mounted at /mnt/&lt;name&gt;)</label><input name="st_name" pattern="[a-z0-9][a-z0-9_]{0,30}" placeholder="nas" required></div>
    <div><label>Server address</label><input name="st_server" placeholder="192.168.1.110" required></div>
    <div><label>Share name</label><input name="st_share" placeholder="Videos" required></div>
    <div><label>Username (empty = guest)</label><input name="st_user" autocomplete="off"></div>
    <div><label>Password</label><input type="password" name="st_pass" autocomplete="new-password"></div>
    <div><label>SMB version</label><select name="st_vers">
      <option value="3.0" selected>3.0 (most NAS)</option><option value="2.1">2.1</option><option value="2.0">2.0 (older NAS)</option><option value="1.0">1.0 (very old NAS)</option>
    </select></div>
    <div class="full"><label><input type="checkbox" name="st_lib" checked> Add it as a library to scan for encoding</label></div>
    <div class="full"><button class="primary" type="button" id="stadd">Test connection & add</button></div>
  </div>`;
  const box = $("#stb");
  for (const btn of box.querySelectorAll("[data-rm]")) {
    btn.onclick = async () => {
      if (!confirm(`Remove ${btn.dataset.rm}? Files on the share itself are untouched.`)) return;
      await act(() => api(`/api/storage/${btn.dataset.rm}`, { method: "DELETE" }), "Removed");
      storageSettings();
    };
  }
  box.querySelector("#stadd").onclick = async () => {
    const v = (name) => box.querySelector(`[name=${name}]`).value;
    const body = {
      name: v("st_name").trim(), server: v("st_server").trim(), share: v("st_share").trim(),
      username: v("st_user"), password: v("st_pass"), smb_version: v("st_vers"),
      library: box.querySelector("[name=st_lib]").checked,
    };
    // Only re-render (which rebuilds this form, clearing it) on success - on failure the toast
    // alone is easy to miss, and the user needs the fields as typed to see/fix what was wrong.
    if (await act(() => api("/api/storage", { method: "POST", body }), "Added - mounting now")) storageSettings();
  };
}

// ---------------------------------------------------------------- sharing (SMB/FTP export) card
async function shareSettings() {
  let s;
  try { s = await api("/api/share"); } catch (e) { $("#shb").innerHTML = `<span class="err">${esc(e.message)}</span>`; return; }
  const host = location.hostname;
  $("#shb").outerHTML = `<div class="form" id="shb">
    <div class="full"><label><input type="checkbox" name="sh_enabled" ${s.enabled ? "checked" : ""}> Share the folders below over the network (SMB)</label>
      <div class="help">Connect with this dashboard's login - Windows: <code>\\\\${esc(host)}\\nyabox</code> · macOS/Linux: <code>smb://${esc(host)}/nyabox</code></div></div>
    <div class="full"><label><input type="checkbox" name="sh_ftp_enabled" ${s.ftp_enabled ? "checked" : ""}> Also share them over FTP</label>
      <div class="help">Same login, same folders - connect with <code>ftp://${esc(host)}/</code>. Useful for a file whose name SMB can't carry as-is (a colon especially - Windows reads it as something else entirely) and shows up there as a mangled short name instead; FTP has no such restriction and shows every name exactly as it is on disk. LAN only - reach it remotely with <code>nyabox vpn</code> instead, same as Jellyfin.</div></div>
    <div class="full"><label>Folders to share (one per line)</label><textarea name="sh_paths" placeholder="/srv/media&#10;/mnt/nas_kacper_anime">${esc(s.paths.join("\n"))}</textarea>
      <div class="help">Each one appears as its own subfolder in that one shared location - e.g. /mnt/nas_kacper_anime shows up as "nas_kacper_anime". Must be under /srv or /mnt. Shared the same way for both protocols above.</div></div>
    <div class="full"><button class="primary" type="button" id="shsave">Save sharing settings</button></div>
  </div>`;
  const box = $("#shb");
  box.querySelector("#shsave").onclick = async () => {
    const body = {
      enabled: box.querySelector("[name=sh_enabled]").checked,
      ftp_enabled: box.querySelector("[name=sh_ftp_enabled]").checked,
      paths: box.querySelector("[name=sh_paths]").value.split("\n").map((x) => x.trim()).filter(Boolean),
    };
    // Only re-render (which rebuilds this form, clearing it) on success - same reason as the
    // network-drive form above: on failure the user needs to see/fix what was actually typed.
    if (await act(() => api("/api/share", { method: "PUT", body }), "Sharing settings saved")) shareSettings();
  };
}

afterAuth();
