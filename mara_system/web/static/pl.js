"use strict";
// PL gantry tab (ported from the pl_gantry branch's single-page app).
(() => {
const P = (id) => document.getElementById("pl-" + id);
const PALETTE = ["#2f6fdb", "#e0631a", "#1f8a4c", "#b8379d", "#8a6d00", "#0f8b8d", "#c4352b", "#6b4fd3"];
const GRID_ORDER = ["1", "2", "3", "4", "5", "6", "7", "8", "9"];
const LIVE = new Set(["running", "queued"]);
// Plot window: excludes the excitation line so it doesn't dominate the y-scale.
const PLOT_MIN_NM = 450, PLOT_MAX_NM = 800;

const state = {
  s: null, wells: [], selected: new Set(), mode: "single", sampleIds: {},
  current: null, detail: null, overlay: [], spectra: new Map(), runs: [], busyAction: null, autoFollow: false,
};
const online = () => !!(state.s && state.s.workers && state.s.workers.gantry);
const gantry = () => (state.s && online() && state.s.gantry && !state.s.gantry.stale ? state.s.gantry : null);

// ---------- status ----------
function onStatus(s) {
  state.s = s;
  const g = gantry();
  if (s.wells && s.wells.length && s.wells.join() !== state.wells.join()) { state.wells = s.wells; renderPlate(); }
  const bgDone = g && g.spectrometer_attached && g.background_captured;
  P("bgStep").classList.toggle("done", !!bgDone);
  P("bgStep").textContent = bgDone ? "✓" : "1";
  let note = "";
  if (!online()) note = "Gantry worker is offline. Start it with: uv run python -m mara_system.worker gantry";
  else if (g && !g.spectrometer_attached) note = "Worker was started with MARA_SKIP_OCEAN_HDX=1: scans move the gantry but record no spectra.";
  else if (bgDone) note = `Captured ${fmtTime(g.background_captured_at)} at ${g.integration_time_us / 1000} ms. Changing the integration time needs a new background.`;
  else note = "Required before collecting. The background is lost if the worker restarts.";
  P("bgNote").textContent = note;
  if (g && document.activeElement !== P("intMs") && !P("intMs").dataset.touched) P("intMs").value = g.integration_time_us / 1000;
  if (g && g.max_grid_step_mm) P("stepMm").max = g.max_grid_step_mm;
  updateControls();
}
function chips(s) {
  const g = gantry();
  const out = [chip("Gantry worker", online() ? "online" : "offline", online() ? "ok" : "bad")];
  if (g) {
    out.push(chip("Plate", g.plate_type, ""));
    if (!g.spectrometer_attached) out.push(chip("Spectrometer", "skipped", "warn"));
    else out.push(chip("Background", g.background_captured ? `${g.integration_time_us / 1000} ms` : "not captured", g.background_captured ? "ok" : "warn"));
    out.push(chip("Gantry", g.busy ? "scanning" : (g.last_position || "unknown"), g.busy ? "warn" : ""));
  }
  return out;
}

// ---------- background / park ----------
function bindActions() {
  P("intMs").addEventListener("input", () => { P("intMs").dataset.touched = "1"; });
  P("capped").addEventListener("change", updateControls);
  P("bgBtn").onclick = async () => {
    const ms = parseFloat(P("intMs").value);
    if (!(ms > 0)) return toast("Enter an integration time in ms.", "bad");
    state.busyAction = "background"; updateControls();
    try {
      const { workflow_id } = await post("/api/pl/background", { integration_time_ms: ms, probe_capped: P("capped").checked });
      toast("Capturing background…");
      const r = await waitWorkflow(workflow_id);
      if (r.status === "COMPLETED") { toast(`Background captured at ${r.result.integration_time_us / 1000} ms. Uncap the probe before collecting.`, "ok"); P("capped").checked = false; delete P("intMs").dataset.touched; }
      else toast(`Background capture ${r.status.toLowerCase()}: ${r.error || ""}`, "bad");
    } catch (e) { toast(`Background capture failed: ${e.message}`, "bad"); }
    state.busyAction = null; App.refreshStatus();
  };
  P("parkBtn").onclick = async () => {
    state.busyAction = "park"; updateControls();
    try {
      const { workflow_id } = await post("/api/pl/park");
      toast(gantry()?.busy ? "Park queued: it runs after the current scan." : "Parking gantry…");
      const r = await waitWorkflow(workflow_id);
      if (r.status === "COMPLETED") toast("Gantry parked.", "ok");
      else toast(`Park ${r.status.toLowerCase()}: ${r.error || ""}`, "bad");
    } catch (e) { toast(`Park failed: ${e.message}`, "bad"); }
    state.busyAction = null; App.refreshStatus();
  };
}

// ---------- mode / plate / samples ----------
function setMode(m) {
  state.mode = m;
  P("modeSingle").setAttribute("aria-pressed", m === "single");
  P("modeGrid").setAttribute("aria-pressed", m === "grid");
  P("gridOpts").hidden = m !== "grid";
  P("singleOpts").hidden = m !== "single";
  updateControls();
}
function plateShape(wells) {
  const rows = [...new Set(wells.map((w) => w[0]))];
  const cols = Math.max(1, ...wells.map((w) => parseInt(w.slice(1), 10)));
  return { rows, cols };
}
function renderPlate() {
  for (const s of [...state.selected]) if (!state.wells.includes(s)) state.selected.delete(s);
  renderWellPicker(P("plate"), state.wells, state.selected, { onChange: renderSamples });
  renderSamples();
}
function orderedSelection() { return state.wells.filter((w) => state.selected.has(w)); }
function renderSamples() {
  const sel = orderedSelection();
  P("samplesBox").hidden = P("samplesNote").hidden = sel.length === 0;
  P("samples").innerHTML = sel.map((w) => `<tr><td>${w}</td><td><input type="text" data-w="${w}" placeholder="sample id" value="${esc(state.sampleIds[w] || "")}" aria-label="Sample id for ${w}"></td></tr>`).join("");
  updateControls();
}
function bindSamples() {
  P("samples").addEventListener("input", (e) => { if (e.target.dataset.w) state.sampleIds[e.target.dataset.w] = e.target.value; });
  P("samples").addEventListener("paste", (e) => {
    // Paste a column of ids (e.g. from a spreadsheet) to fill from this well down.
    const text = e.clipboardData.getData("text");
    if (!text.includes("\n")) return;
    e.preventDefault();
    const ids = text.split(/\r?\n/).map((s) => s.trim()).filter((s, i, a) => s || i < a.length - 1);
    const sel = orderedSelection();
    let i = sel.indexOf(e.target.dataset.w);
    for (const id of ids) { if (i >= sel.length) break; state.sampleIds[sel[i++]] = id; }
    renderSamples();
  });
}

function updateControls() {
  const s = state.s || {}, g = gantry();
  const busy = !!state.busyAction;
  P("bgBtn").disabled = busy || !online() || !P("capped").checked || (g && !g.spectrometer_attached);
  P("parkBtn").disabled = busy || !online();
  const sel = orderedSelection();
  const per = state.mode === "grid" ? 9 : 1;
  const step = parseFloat(P("stepMm").value);
  P("summary").innerHTML = sel.length
    ? `<b>${sel.length}</b> well${sel.length > 1 ? "s" : ""} × ${per} point${per > 1 ? "s" : ""} = <b>${sel.length * per}</b> spectra` + (g ? ` at ${g.integration_time_us / 1000} ms` : "")
    : "Select wells on the plate.";
  let why = "";
  if (!s.temporal) why = "Temporal server is not reachable.";
  else if (!online()) why = "Gantry worker is offline.";
  else if (!sel.length) why = "Select at least one well.";
  else if (g && g.spectrometer_attached && !g.background_captured) why = "Capture a background first.";
  else if (state.mode === "grid" && !(step > 0 && step <= parseFloat(P("stepMm").max))) why = `Grid spacing must be between 0 and ${P("stepMm").max} mm.`;
  else if (g && g.busy) why = "A scan is running; this one will queue behind it.";
  P("startBtn").disabled = !!why && !why.startsWith("A scan is running");
  P("startNote").textContent = why;
  P("startNote").className = "note" + (why && !why.startsWith("A scan") ? " warn" : "");
}

async function startScan() {
  const wells = orderedSelection();
  const sample_ids = {};
  wells.forEach((w) => { if (state.sampleIds[w]) sample_ids[w] = state.sampleIds[w]; });
  P("startBtn").disabled = true;
  try {
    const r = await post("/api/pl/scans", {
      mode: state.mode, wells, sample_ids, grid_step_mm: parseFloat(P("stepMm").value) || 15, name: P("runName").value,
    });
    toast(`Started ${r.folder}`, "ok");
    selectRun(r.folder);
    refreshRuns();
  } catch (e) { toast(`Could not start: ${e.message}`, "bad"); }
  updateControls();
}

// ---------- runs list ----------
async function refreshRuns() {
  try { state.runs = await api("/api/pl/scans"); } catch (e) { return; }
  P("runsEmpty").hidden = state.runs.length > 0;
  const cur = state.runs.find((r) => r.folder === state.current);
  if (cur && state.detail && cur.status !== state.detail.status) refreshDetail();
  P("runs").innerHTML = state.runs.map((r) => {
    const pct = r.total_points ? Math.round((100 * r.captured_points) / r.total_points) : 0;
    return `<tr data-f="${esc(r.folder)}" class="${r.folder === state.current ? "sel" : ""}">
      <td class="mono">${esc(r.folder)}</td>
      <td>${r.mode === "grid" ? "3×3 grid" : "Single"}</td>
      <td>${r.wells.length}</td>
      <td><div class="row" style="flex-wrap:nowrap"><div class="bar" style="flex:1"><i style="width:${pct}%"></i></div><span class="mono" style="font-size:12px">${r.captured_points}/${r.total_points ?? "?"}</span></div></td>
      <td>${badge(r.status)}</td></tr>`;
  }).join("");
}

// ---------- run detail ----------
function selectRun(folder) {
  if (state.current !== folder) { state.current = folder; state.overlay = []; state.detail = null; state.autoFollow = true; }
  P("runs").querySelectorAll("tr").forEach((tr) => tr.classList.toggle("sel", tr.dataset.f === folder));
  if (App.active === "pl") App.setHash("pl", folder);
  refreshDetail();
}
async function refreshDetail() {
  if (!state.current) return;
  const folder = state.current;
  let d;
  try { d = await api(`/api/pl/scans/${encodeURIComponent(folder)}`); } catch (e) { return; }
  if (folder !== state.current) return;
  state.detail = d;
  const withSpectra = d.points.filter((p) => p.spectrum_path);
  // While a run is live, follow the newest point until the user picks their own.
  if (state.autoFollow && withSpectra.length) state.overlay = [withSpectra[withSpectra.length - 1].stem];
  if (!state.overlay.length && withSpectra.length) state.overlay = [bestPoint(withSpectra).stem];
  await loadSpectra(folder, state.overlay);
  renderDetail();
}
function bestPoint(pts) { return pts.reduce((a, b) => ((b.peak_intensity ?? -Infinity) > (a.peak_intensity ?? -Infinity) ? b : a)); }
async function loadSpectra(folder, stems) {
  await Promise.all(stems.map(async (stem) => {
    const key = folder + "/" + stem;
    if (state.spectra.has(key)) return;
    try { state.spectra.set(key, await api(`/api/pl/scans/${encodeURIComponent(folder)}/spectrum/${encodeURIComponent(stem)}`)); } catch (e) {}
  }));
}
function toggleOverlay(stem) {
  state.autoFollow = false;
  const i = state.overlay.indexOf(stem);
  if (i >= 0) { if (state.overlay.length > 1) state.overlay.splice(i, 1); }
  else { state.overlay.push(stem); if (state.overlay.length > PALETTE.length) state.overlay.shift(); }
  loadSpectra(state.current, state.overlay).then(renderDetail);
}
function colorOf(stem) { const i = state.overlay.indexOf(stem); return i >= 0 ? PALETTE[i % PALETTE.length] : null; }
const fmt = (v, dp = 1) => (v == null ? "–" : Number(v).toFixed(dp));
const ptLabel = (p) => (p.point === "0" ? p.well : `${p.well}·${p.point}`);

function renderDetail() {
  const d = state.detail; if (!d) return;
  const live = LIVE.has(d.status);
  const pct = d.total_points ? Math.round((100 * d.captured_points) / d.total_points) : 0;
  const series = state.overlay.map((stem) => {
    const sp = state.spectra.get(d.folder + "/" + stem);
    const p = d.points.find((q) => q.stem === stem);
    if (!sp || !p) return null;
    const x = [], y = [];
    sp.wavelength_nm.forEach((w, i) => { if (w >= PLOT_MIN_NM && w <= PLOT_MAX_NM) { x.push(w); y.push(sp.intensity[i]); } });
    return x.length ? { name: ptLabel(p) + (p.sample_id ? ` (${p.sample_id})` : ""), color: colorOf(stem), x, y } : null;
  }).filter(Boolean);

  P("detail").innerHTML = `
    <div class="detail-head">
      <div><h2 class="mono">${esc(d.folder)}</h2></div>
      <div class="row">
        ${badge(d.status)}
        ${live ? `<button class="danger" id="pl-stopBtn">Stop</button>` : ""}
        <a href="/api/pl/scans/${encodeURIComponent(d.folder)}/download"><button>Download .zip</button></a>
      </div>
    </div>
    <div class="meta">
      <span>Mode <b>${d.mode === "grid" ? `3×3 grid, ${d.grid_step_mm} mm` : "single point"}</b></span>
      ${d.integration_time_us ? `<span>Integration <b>${d.integration_time_us / 1000} ms</b></span>` : ""}
      ${d.plate_type ? `<span>Plate <b>${esc(d.plate_type)}</b></span>` : ""}
      <span>Spectra <b class="mono">${d.captured_points}/${d.total_points ?? "?"}</b></span>
      ${d.start_time ? `<span>Started <b>${fmtTime(d.start_time)}</b></span>` : ""}
    </div>
    ${live ? `<div class="bar" style="margin-bottom:10px"><i style="width:${pct}%"></i></div>` : ""}
    ${d.status === "queued" ? `<p class="note">Waiting for the gantry worker to pick this up…</p>` : ""}
    ${d.error ? `<p class="note bad">${esc(d.error)}</p>` : ""}
    ${d.spectrometer_attached === false ? `<p class="note warn">No spectrometer attached for this run: positions only, no spectra.</p>` : ""}
    <div class="split">
      <div>
        ${series.length ? chartSVG(series) : `<div class="empty">${live ? "Waiting for the first spectrum…" : "No spectra in this run."}</div>`}
        <div class="legend">${series.map((s) => `<span><i style="background:${s.color}"></i>${esc(s.name)}</span>`).join("")}</div>
        <p class="note">Click points in the plate map or table to overlay up to ${PALETTE.length} spectra.</p>
      </div>
      <div>${heatmap(d)}</div>
    </div>
    <div class="tablewrap">${pointsTable(d)}</div>`;
  const stop = P("stopBtn");
  if (stop) stop.onclick = async () => {
    if (!(await ask("Stop this scan? It finishes the current point, then returns the gantry home" + (d.mode === "grid" ? " and parks." : "."), "Stop"))) return;
    stop.disabled = true;
    try { await post(`/api/pl/scans/${encodeURIComponent(d.folder)}/stop`); toast("Stopping after the current point…"); }
    catch (e) { toast(`Could not stop: ${e.message}`, "bad"); stop.disabled = false; }
  };
  P("detail").querySelectorAll("[data-stem]").forEach((el) => el.addEventListener("click", () => toggleOverlay(el.dataset.stem)));
}

function heatmap(d) {
  const byWell = {};
  d.points.forEach((p) => { (byWell[p.well] ||= {})[p.point] = p; });
  const vals = d.points.map((p) => p.peak_intensity).filter((v) => v != null);
  const lo = Math.min(...vals), hi = Math.max(...vals);
  const shade = (v) => {
    if (v == null || !vals.length) return "var(--surface-2)";
    const t = hi > lo ? (v - lo) / (hi - lo) : 1;
    return `color-mix(in srgb, var(--heat) ${Math.round(12 + 88 * t)}%, var(--surface))`;
  };
  const wells = state.wells.length ? state.wells : d.wells;
  const { cols } = plateShape(wells);
  const cell = (p, label) => p
    ? `<button class="hcell ${colorOf(p.stem) ? "on" : ""} ${p.spectrum_path ? "" : "none"}" ${p.spectrum_path ? `data-stem="${esc(p.stem)}"` : ""} style="background:${shade(p.peak_intensity)}" title="${esc(ptLabel(p))}: ${fmt(p.peak_wavelength_nm)} nm, ${fmt(p.peak_intensity, 0)}">${label}</button>`
    : `<span class="hcell none"></span>`;
  const html = wells.map((w) => {
    const pts = byWell[w];
    if (!d.wells.includes(w)) return `<div class="hwell off"><div class="lbl"><b>${w}</b></div></div>`;
    let inner;
    const best = pts ? bestPoint(Object.values(pts)) : null;
    if (d.mode === "grid") inner = `<div class="hcells" style="grid-template-columns:repeat(3,1fr)">${GRID_ORDER.map((k) => cell(pts?.[k], "")).join("")}</div>`;
    else inner = `<div class="hcells">${cell(pts?.["0"], "")}</div>`;
    return `<div class="hwell"><div class="lbl"><b>${w}</b><span class="mono">${best && best.peak_wavelength_nm != null ? fmt(best.peak_wavelength_nm, 0) + " nm" : ""}</span></div>${inner}</div>`;
  }).join("");
  const scale = vals.length ? `<div class="row" style="font-size:11px;color:var(--muted);margin-top:8px;flex-wrap:nowrap">
      <span class="mono">${fmt(lo, 0)}</span><div style="flex:1;height:8px;border-radius:4px;background:linear-gradient(90deg,color-mix(in srgb,var(--heat) 12%,var(--surface)),var(--heat))"></div><span class="mono">${fmt(hi, 0)}</span></div>
      <p class="note" style="margin-top:2px">Peak intensity (counts). Label: peak wavelength of the brightest point.</p>` : "";
  return `<div class="heat" style="grid-template-columns:repeat(${cols},minmax(0,1fr))">${html}</div>${scale}`;
}

function pointsTable(d) {
  if (!d.points.length) return "";
  const best = bestPoint(d.points);
  return `<table class="pts"><thead><tr><th>Well</th><th>Point</th><th>Sample</th><th>Peak λ (nm)</th><th>Peak intensity</th><th>Time</th><th>File</th></tr></thead><tbody>
    ${d.points.map((p) => `<tr class="${colorOf(p.stem) ? "on" : ""}" ${p.spectrum_path ? `data-stem="${esc(p.stem)}"` : ""}>
      <td>${colorOf(p.stem) ? `<span class="swatch" style="background:${colorOf(p.stem)}"></span>` : ""}<b>${esc(p.well)}</b></td>
      <td>${p.point === "0" ? "center" : esc(p.point)}</td><td>${esc(p.sample_id || "")}</td>
      <td class="mono">${fmt(p.peak_wavelength_nm)}</td>
      <td class="mono">${fmt(p.peak_intensity, 0)}${p === best && d.points.length > 1 && p.peak_intensity != null ? " ★" : ""}</td>
      <td class="mono">${new Date(p.captured_at).toLocaleTimeString()}</td>
      <td class="mono" style="color:var(--muted)">${esc(p.stem)}</td></tr>`).join("")}
  </tbody></table>`;
}

// ---------- chart ----------
function niceTicks(lo, hi, n = 6) {
  if (!(hi > lo)) { hi = lo + 1; }
  const raw = (hi - lo) / n, mag = Math.pow(10, Math.floor(Math.log10(raw)));
  const step = [1, 2, 2.5, 5, 10].map((m) => m * mag).find((s) => s >= raw);
  const out = [];
  for (let v = Math.ceil(lo / step) * step; v <= hi + 1e-9; v += step) out.push(+v.toFixed(10));
  return out;
}
function fmtTick(v) { return Math.abs(v) >= 1e4 ? +(v / 1000).toFixed(1) + "k" : String(+v.toFixed(2)); }
function chartSVG(series) {
  const W = 560, H = 300, m = { l: 50, r: 10, t: 10, b: 38 };
  let x0 = Infinity, x1 = -Infinity, y0 = Infinity, y1 = -Infinity;
  series.forEach((s) => s.x.forEach((x, i) => { const y = s.y[i]; if (x < x0) x0 = x; if (x > x1) x1 = x; if (y < y0) y0 = y; if (y > y1) y1 = y; }));
  const pad = (y1 - y0) * 0.05 || 1; y0 = Math.min(0, y0); y1 += pad;
  const X = (x) => m.l + ((x - x0) / (x1 - x0 || 1)) * (W - m.l - m.r);
  const Y = (y) => H - m.b - ((y - y0) / (y1 - y0 || 1)) * (H - m.t - m.b);
  const xt = niceTicks(x0, x1, 8), yt = niceTicks(y0, y1, 5);
  const grid = yt.map((v) => `<line class="grid" x1="${m.l}" x2="${W - m.r}" y1="${Y(v)}" y2="${Y(v)}"/><text x="${m.l - 6}" y="${Y(v) + 4}" text-anchor="end">${fmtTick(v)}</text>`).join("")
    + xt.map((v) => `<text x="${X(v)}" y="${H - m.b + 16}" text-anchor="middle">${fmtTick(v)}</text>`).join("");
  const paths = series.map((s) => {
    let dpath = "";
    for (let i = 0; i < s.x.length; i++) dpath += (i ? "L" : "M") + X(s.x[i]).toFixed(1) + "," + Y(s.y[i]).toFixed(1);
    return `<path d="${dpath}" fill="none" stroke="${s.color}" stroke-width="1.5" stroke-linejoin="round"/>`;
  }).join("");
  return `<svg class="chart" viewBox="0 0 ${W} ${H}" role="img" aria-label="PL spectra">
    ${grid}<line class="axis" x1="${m.l}" x2="${W - m.r}" y1="${H - m.b}" y2="${H - m.b}"/>
    <g>${paths}</g>
    <text x="${(m.l + W - m.r) / 2}" y="${H - 4}" text-anchor="middle">Wavelength (nm)</text>
    <text transform="translate(12 ${(m.t + H - m.b) / 2}) rotate(-90)" text-anchor="middle">Intensity (counts)</text>
  </svg>`;
}

App.register("pl", {
  worker: "gantry",
  init() {
    bindActions(); bindSamples();
    P("modeSingle").onclick = () => setMode("single");
    P("modeGrid").onclick = () => setMode("grid");
    P("allBtn").onclick = () => { state.wells.forEach((w) => state.selected.add(w)); renderPlate(); };
    P("noneBtn").onclick = () => { state.selected.clear(); renderPlate(); };
    P("stepMm").addEventListener("input", updateControls);
    P("startBtn").onclick = startScan;
    P("runs").addEventListener("click", (e) => { const tr = e.target.closest("tr[data-f]"); if (tr) selectRun(tr.dataset.f); });
    renderPlate(); setMode("single"); refreshRuns();
  },
  onStatus, chips,
  onTheme() { if (state.detail) renderDetail(); },
  openRun: selectRun,
  currentRun: () => state.current,
  onShow() { refreshRuns(); refreshDetail(); },
  tick(active) {
    if (!active) return;
    refreshRuns();
    if (state.detail && LIVE.has(state.detail.status)) refreshDetail();
  },
});
})();
