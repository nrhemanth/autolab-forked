"use strict";
// Shared helpers for the three tabs. Each tab script calls App.register().

const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const cls = (s) => String(s ?? "").toLowerCase().replace(/[^a-z0-9]+/g, "_");

async function api(path, opts = {}) {
  const res = await fetch(path, { headers: { "Content-Type": "application/json" }, ...opts });
  let body = null;
  try { body = await res.json(); } catch (e) {}
  if (!res.ok) throw new Error((body && (body.detail?.[0]?.msg || body.detail)) || res.statusText);
  return body;
}
const post = (path, body) => api(path, { method: "POST", body: body === undefined ? undefined : JSON.stringify(body) });

// In-page replacement for window.confirm(), which some browsers (e.g. VS Code's
// Simple Browser) block outright, making it return false without asking.
// Resolves true on OK, false on Cancel/Escape.
function ask(msg, okLabel = "OK") {
  return new Promise((resolve) => {
    const d = document.createElement("dialog");
    d.className = "ask";
    d.innerHTML = `<p></p><div class="row"><span class="spacer"></span><button data-v="0">Cancel</button><button class="primary" data-v="1"></button></div>`;
    d.querySelector("p").textContent = msg;
    d.querySelector("[data-v='1']").textContent = okLabel;
    let result = false;
    d.addEventListener("click", (e) => { const b = e.target.closest("button[data-v]"); if (b) { result = b.dataset.v === "1"; d.close(); } });
    d.addEventListener("close", () => { d.remove(); resolve(result); });
    document.body.appendChild(d);
    d.showModal();
    d.querySelector("[data-v='0']").focus();
  });
}

function toast(msg, kind = "") {
  const d = document.createElement("div");
  d.className = kind; d.textContent = msg;
  $("toast").appendChild(d);
  setTimeout(() => d.remove(), kind === "bad" ? 9000 : 5000);
}
async function waitWorkflow(id) {
  for (;;) {
    await new Promise((r) => setTimeout(r, 1000));
    const s = await api(`/api/workflows/${encodeURIComponent(id)}`);
    if (s.status !== "RUNNING") return s;
  }
}
function fmtTime(iso, seconds = false) {
  if (!iso) return "";
  const d = new Date(iso);
  const t = d.toLocaleTimeString([], seconds ? { hour: "2-digit", minute: "2-digit", second: "2-digit" } : { hour: "2-digit", minute: "2-digit" });
  return t + (new Date().toDateString() === d.toDateString() ? "" : " " + d.toLocaleDateString());
}
function fmtDur(sec) {
  if (sec == null || !isFinite(sec)) return "";
  sec = Math.max(0, Math.round(sec));
  const m = Math.floor(sec / 60), s = sec % 60;
  return m ? `${m} min ${String(s).padStart(2, "0")} s` : `${s} s`;
}
function chip(label, value, level) {
  return `<span class="chip"><span class="dot ${level}"></span>${esc(label)}${value ? ` <b>${esc(value)}</b>` : ""}</span>`;
}
function badge(status) {
  return `<span class="badge ${cls(status)}">${esc(String(status || "").replace(/_/g, " "))}</span>`;
}

// Run a one-shot action workflow from a button: start it, wait, toast.
async function runAction(btn, label, start, okMsg) {
  if (btn) btn.disabled = true;
  try {
    const { workflow_id } = await start();
    toast(`${label}…`);
    const r = await waitWorkflow(workflow_id);
    if (r.status === "COMPLETED") toast(typeof okMsg === "function" ? okMsg(r.result) : (okMsg || `${label}: done.`), "ok");
    else toast(`${label} ${r.status.toLowerCase()}: ${r.error || ""}`, "bad");
    return r;
  } catch (e) { toast(`${label} failed: ${e.message}`, "bad"); }
  finally { if (btn) btn.disabled = false; App.refreshStatus(); }
}

// Plate of round well buttons. opts: { labels: {well: "sub"}, enabled: Set|null, onChange }
function renderWellPicker(el, wells, selected, opts = {}) {
  const cols = Math.max(1, ...wells.map((w) => parseInt(w.slice(1), 10)));
  el.style.gridTemplateColumns = `repeat(${cols}, minmax(0, 1fr))`;
  el.innerHTML = wells.map((w) => {
    const off = opts.enabled && !opts.enabled.has(w);
    const sub = opts.labels && opts.labels[w];
    return `<button class="well" data-w="${w}" aria-pressed="${selected.has(w) && !off}" ${off ? "disabled" : ""}>${w}${sub ? `<small>${esc(sub)}</small>` : ""}</button>`;
  }).join("");
  if (!el.dataset.bound) {
    el.dataset.bound = "1";
    el.addEventListener("click", (e) => {
      const b = e.target.closest(".well"); if (!b || b.disabled) return;
      const w = b.dataset.w;
      const sel = el._selected;
      sel.has(w) ? sel.delete(w) : sel.add(w);
      b.setAttribute("aria-pressed", sel.has(w));
      el._onChange && el._onChange(w);
    });
  }
  el._selected = selected;
  el._onChange = opts.onChange;
}

// ---------- tabs + status loop ----------
const App = {
  tabs: {}, order: [], active: null, status: null,
  register(id, tab) { this.tabs[id] = tab; this.order.push(id); },
  // Hash: #<tab> or #<tab>/run=<folder>. The PL tab's old "#run=<folder>"
  // links (pl_gantry branch) still open the PL tab.
  parseHash() {
    let h = decodeURIComponent(location.hash.replace(/^#/, ""));
    if (h.startsWith("run=")) h = "pl/" + h;
    const [tab, rest] = h.split("/", 2);
    const run = rest && rest.startsWith("run=") ? rest.slice(4) : null;
    return { tab: this.tabs[tab] ? tab : null, run };
  },
  setHash(tab, run) {
    const h = "#" + tab + (run ? "/run=" + encodeURIComponent(run) : "");
    if (location.hash !== h) history.replaceState(null, "", h);
  },
  show(id, run = null) {
    if (!this.tabs[id]) id = this.order[0];
    this.active = id;
    for (const t of this.order) {
      $("panel-" + t).hidden = t !== id;
      document.querySelector(`.tabs a[data-tab="${t}"]`).setAttribute("aria-current", t === id ? "page" : "false");
    }
    try { localStorage.setItem("mara-tab", id); } catch (e) {}
    const tab = this.tabs[id];
    if (run && tab.openRun) tab.openRun(run);
    else this.setHash(id, tab.currentRun ? tab.currentRun() : null);
    tab.onShow && tab.onShow();
    this.renderChips();
  },
  async refreshStatus() {
    try { this.status = await api("/api/status"); }
    catch (e) { this.status = { temporal: false, workers: {}, gantry: null, ot2: null, dobot: null, wells: [], film_wells: [] }; }
    const s = this.status;
    for (const t of this.order) {
      const dot = document.querySelector(`.tabs a[data-tab="${t}"] .dot`);
      // A tab can need several workers (Film synthesis needs the OT-2 and the Dobot).
      const online = [].concat(this.tabs[t].worker).every((w) => !!(s.workers || {})[w]);
      dot.className = "dot " + (online ? "ok" : "bad");
      dot.title = online ? "worker online" : "worker offline";
    }
    for (const t of this.order) this.tabs[t].onStatus && this.tabs[t].onStatus(s);
    this.renderChips();
  },
  renderChips() {
    const s = this.status; if (!s) return;
    const chips = [chip("Temporal", s.temporal ? "" : "offline", s.temporal ? "ok" : "bad")];
    const tab = this.tabs[this.active];
    if (tab && tab.chips) chips.push(...tab.chips(s));
    $("chips").innerHTML = chips.join("");
  },
  start() {
    try { const t = localStorage.getItem("mara-theme"); if (t) document.documentElement.dataset.theme = t; } catch (e) {}
    $("themeBtn").onclick = () => {
      const dark = matchMedia("(prefers-color-scheme: dark)").matches;
      const cur = document.documentElement.dataset.theme || (dark ? "dark" : "light");
      const next = cur === "dark" ? "light" : "dark";
      document.documentElement.dataset.theme = next;
      try { localStorage.setItem("mara-theme", next); } catch (e) {}
      for (const t of this.order) this.tabs[t].onTheme && this.tabs[t].onTheme();
    };
    document.querySelectorAll(".tabs a").forEach((a) => a.addEventListener("click", (e) => { e.preventDefault(); this.show(a.dataset.tab); }));
    for (const t of this.order) this.tabs[t].init && this.tabs[t].init();
    const { tab, run } = this.parseHash();
    let saved = null; try { saved = localStorage.getItem("mara-tab"); } catch (e) {}
    this.show(tab || (this.tabs[saved] ? saved : this.order[0]), run);
    this.refreshStatus();
    setInterval(() => this.refreshStatus(), 3000);
    for (const t of this.order) {
      const tick = this.tabs[t].tick;
      if (tick) setInterval(() => tick(this.active === t), 2000);
    }
  },
};
