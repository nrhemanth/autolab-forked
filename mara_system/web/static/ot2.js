"use strict";
// Formulation & drop-cast tab: OT-2 only.
(() => {
const O = (id) => document.getElementById("ot-" + id);
const LIVE_STAGES = new Set(["starting", "uploading", "awaiting_approval", "formulating", "drop_casting", "paused", "stopping", "queued"]);
// Deck layout, from the protocols' load_labware() calls (not their ASCII diagrams).
const CHECKLIST = {
  formulate: "p300 multi on the left mount; 300 µL tips in slot 1; precursor reservoir (PbI2, MAI, BAAc) in slot 7; empty 96-well plate in slot 8.",
  drop_cast: "p20 multi on the right mount; 20 µL tips in slot 2; mixed precursor plate in slot 8; film plate on the hotplate in slot 6, at temperature.",
};
const STEP_LABEL = { formulate: "formulate", drop_cast: "drop-cast" };

const st = {
  s: null, opts: null, csvText: "", csvName: "", preview: null,
  films: new Set(), order: "anneal_desc", current: null, detail: null, runs: [], photoBust: {},
};
const online = () => !!(st.s && st.s.workers && st.s.workers.ot2);
const robot = () => (st.s && online() && st.s.ot2 && !st.s.ot2.stale ? st.s.ot2 : null);
const tipWell = (n) => "ABCDEFGH"[(n - 1) % 8] + (Math.floor((n - 1) / 8) + 1);
const fmtNum = (v) => (v == null ? "–" : String(+Number(v).toFixed(1)));

// ---------- status / robot card ----------
function onStatus(s) {
  st.s = s;
  const r = robot();
  const rows = [];
  if (!online()) {
    O("robot").innerHTML = "";
    O("robotNote").textContent = "OT-2 worker is offline. Start it with: uv run python -m mara_system.worker ot2";
  } else if (r) {
    rows.push(["Address", r.robot_url]);
    rows.push(["Robot", r.reachable ? `${r.robot_name || "OT-2"} <span class="lit">● reachable</span>` : `<span style="color:var(--bad)">● not reachable</span>`]);
    rows.push(["Current run", r.current_run ? `${badge(r.current_run.status)} <span class="mono" style="color:var(--muted)">${esc(r.current_run.id.slice(0, 8))}</span>` : "none"]);
    rows.push(["Lights", r.lights == null ? "–" : r.lights ? "on" : "off"]);
    O("robot").innerHTML = rows.map(([k, v]) => `<dt>${k}</dt><dd>${k === "Address" ? esc(v) : v}</dd>`).join("");
    O("robotNote").textContent = r.reachable ? `Checked ${fmtTime(r.updated_at, true)}.` : (r.error || "");
    O("lightsBtn").textContent = r.lights ? "Lights off" : "Lights on";
  }
  updateControls();
}
function chips(s) {
  const r = robot();
  const out = [chip("OT-2 worker", online() ? "online" : "offline", online() ? "ok" : "bad")];
  if (r) {
    out.push(chip("OT-2", r.reachable ? (r.busy || (r.current_run && !["succeeded", "stopped", "failed"].includes(r.current_run.status) ? r.current_run.status : "idle")) : "unreachable", r.reachable ? "" : "bad"));
  }
  return out;
}
function robotActive() {
  const r = robot();
  return !!(r && r.current_run && !["succeeded", "stopped", "failed"].includes(r.current_run.status));
}

// ---------- CSV ----------
async function loadCsv(file) {
  if (!file) return;
  if (file.size > 1_000_000) return toast("That file is over 1 MB; is it the right CSV?", "bad");
  st.csvText = await file.text();
  st.csvName = file.name;
  O("dropText").textContent = file.name;
  try { st.preview = await post("/api/ot2/csv/preview", { csv_text: st.csvText }); }
  catch (e) { st.preview = null; toast(`Could not read CSV: ${e.message}`, "bad"); }
  st.films = new Set((st.preview?.rows || []).map((r) => r.film_well).filter(Boolean));
  renderCsv();
}
function renderCsv() {
  const p = st.preview;
  O("csvStep").classList.toggle("done", !!(p && !p.errors.length));
  O("csvStep").textContent = p && !p.errors.length ? "✓" : "1";
  if (!p) { O("csvInfo").innerHTML = ""; O("preview").innerHTML = ""; renderFilms(); return; }
  const sources = new Set(p.rows.map((r) => r.source_well));
  O("csvInfo").innerHTML = `<p class="note"><b>${p.rows.length}</b> sample${p.rows.length === 1 ? "" : "s"}, <b>${sources.size}</b> source well${sources.size === 1 ? "" : "s"} on the 96-well plate.</p>`
    + (p.errors.length ? `<ul class="errors">${p.errors.map((e) => `<li>${esc(e)}</li>`).join("")}</ul>` : "");
  O("preview").innerHTML = p.rows.length ? `<table class="pts"><thead><tr><th>Film</th><th>Sample</th><th>Source</th><th>PbI2 µL</th><th>MAI µL</th><th>BAAc µL</th><th>Anneal min</th><th>Hot-cast °C</th></tr></thead><tbody>
    ${[...p.rows].sort((a, b) => a.film_id - b.film_id).map((r) => `<tr><td><b>${esc(r.film_well || r.film_id)}</b></td><td>${esc(r.sample_id)}</td><td>${esc(r.source_well)}</td>
      <td class="mono">${fmtNum(r.vol_PbI2)}</td><td class="mono">${fmtNum(r.vol_MAI)}</td><td class="mono">${fmtNum(r.vol_BAAc)}</td>
      <td class="mono">${fmtNum(r.anneal_min)}</td><td class="mono">${fmtNum(r.hotcast_temperature)}</td></tr>`).join("")}
  </tbody></table>` : "";
  renderFilms();
}

// ---------- films ----------
function csvRowsByWell() { return Object.fromEntries((st.preview?.rows || []).filter((r) => r.film_well).map((r) => [r.film_well, r])); }
function renderFilms() {
  const wells = (st.s && st.s.film_wells && st.s.film_wells.length) ? st.s.film_wells : ["A1","A2","A3","A4","B1","B2","B3","B4","C1","C2","C3","C4","D1","D2","D3","D4"];
  const byWell = csvRowsByWell();
  const labels = Object.fromEntries(Object.entries(byWell).map(([w, r]) => [w, (r.sample_id || "").slice(0, 7)]));
  renderWellPicker(O("films"), wells, st.films, { enabled: new Set(Object.keys(byWell)), labels, onChange: updateControls });
  updateControls();
}
function plannedFilms() {
  const byWell = csvRowsByWell();
  const rows = [...st.films].map((w) => byWell[w]).filter(Boolean);
  rows.sort(st.order === "anneal_desc" ? (a, b) => b.anneal_min - a.anneal_min || a.film_id - b.film_id : (a, b) => a.film_id - b.film_id);
  const off = parseInt(O("tipOffset").value, 10) || 0;
  return rows.map((r) => ({ ...r, tip: r.film_id + off }));
}
function setOrder(o) {
  st.order = o;
  O("order").querySelectorAll("button").forEach((b) => b.setAttribute("aria-pressed", b.dataset.o === o));
  updateControls();
}

function updateControls() {
  const s = st.s || {}, p = st.preview;
  const doForm = O("doForm").checked, doCast = O("doCast").checked;
  O("optForm").classList.toggle("off", !doForm);
  O("optCast").classList.toggle("off", !doCast);
  O("homeBtn").disabled = !online() || !robot()?.reachable || robotActive();
  O("lightsBtn").disabled = !online() || !robot()?.reachable;
  O("stopCurrentBtn").hidden = !(online() && robotActive());

  const films = plannedFilms();
  const maxTip = st.opts ? st.opts.max_tip_index : 96;
  const lastTip = films.length ? Math.max(...films.map((f) => f.tip)) : 0;
  O("tipNote").innerHTML = films.length
    ? `Tips: ${films.map((f) => `${esc(f.film_well)}→<b>${tipWell(Math.min(f.tip, maxTip))}</b>`).join(", ")}${lastTip > maxTip ? ` <span style="color:var(--bad)">(past the end of the rack)</span>` : ""}`
    : "Film n uses tip n of the 20 µL rack in slot 2 (A1, B1 … H1, A2 …). Add an offset if those tips are used.";
  const hot = p ? p.hotcast_temperatures : [];
  O("heatNote").textContent = doCast && hot.length
    ? `This tab doesn't control the hotplate. Set the deck hotplate to ${hot.map(fmtNum).join(" / ")} °C (hotcast_temperature) by hand before approving the drop-cast photo.`
    : "";

  const parts = [];
  if (doForm && p) parts.push(`Formulate <b>${new Set(p.rows.map((r) => r.source_well)).size}</b> source wells with ${esc(O("protocol").value)}`);
  if (doCast && films.length) parts.push(`drop-cast <b>${films.length}</b> film${films.length > 1 ? "s" : ""}: ${films.map((f) => esc(f.film_well)).join(" → ")}${O("pause").checked ? " (pausing between films)" : ""}`);
  O("summary").innerHTML = parts.length ? parts.join(", then ") + "." : "Load a batch CSV, then choose what to run.";

  let why = "";
  if (!s.temporal) why = "Temporal server is not reachable.";
  else if (!online()) why = "OT-2 worker is offline.";
  else if (!p) why = "Load a batch CSV first.";
  else if (p.errors.length) why = "Fix the errors in the batch CSV first.";
  else if (!doForm && !doCast) why = "Choose formulate, drop-cast, or both.";
  else if (doCast && !films.length) why = "Select at least one film to drop-cast.";
  else if (doCast && lastTip > maxTip) why = "Lower the tip offset: some films would run past the end of the tip rack.";
  else if (!robot()?.reachable) why = "The OT-2 is not reachable from the worker.";
  else if (robotActive()) why = "The OT-2 already has an active run.";
  O("startBtn").disabled = !!why;
  O("startNote").textContent = why || "Nothing moves until you approve the deck photo.";
  O("startNote").className = "note" + (why ? " warn" : "");
}

async function start() {
  O("startBtn").disabled = true;
  try {
    const r = await post("/api/ot2/runs", {
      csv_text: st.csvText, csv_name: st.csvName, name: O("runName").value,
      formulate: O("doForm").checked, formulate_protocol: O("protocol").value,
      drop_cast: O("doCast").checked, film_ids: plannedFilms().map((f) => f.film_id), order: st.order,
      tip_offset: parseInt(O("tipOffset").value, 10) || 0, pause_between_films: O("pause").checked,
    });
    toast(`Started ${r.folder}. Uploading and taking a deck photo…`, "ok");
    selectRun(r.folder);
    refreshRuns();
  } catch (e) { toast(`Could not start: ${e.message}`, "bad"); }
  updateControls();
}

// ---------- runs ----------
async function refreshRuns() {
  try { st.runs = await api("/api/ot2/runs"); } catch (e) { return; }
  O("runsEmpty").hidden = st.runs.length > 0;
  O("runs").innerHTML = st.runs.map((r) => {
    const what = [r.formulate ? "Formulate" : "", r.drop_cast ? `Drop-cast ${r.films_cast}/${r.films_total}` : ""].filter(Boolean).join(" + ");
    const shown = r.status === "running" ? r.stage : r.status;
    return `<tr data-f="${esc(r.folder)}" class="${r.folder === st.current ? "sel" : ""}">
      <td class="mono">${esc(r.folder)}</td><td>${esc(what)}</td><td>${badge(shown)}</td></tr>`;
  }).join("");
}
function selectRun(folder) {
  if (st.current !== folder) { st.current = folder; st.detail = null; }
  O("runs").querySelectorAll("tr").forEach((tr) => tr.classList.toggle("sel", tr.dataset.f === folder));
  if (App.active === "ot2") App.setHash("ot2", folder);
  refreshDetail();
}
async function refreshDetail() {
  if (!st.current) return;
  const folder = st.current;
  let d;
  try { d = await api(`/api/ot2/runs/${encodeURIComponent(folder)}`); } catch (e) { return; }
  if (folder !== st.current) return;
  const prev = st.detail;
  st.detail = d;
  // Re-render only when something changed, so the approval checkbox isn't reset.
  if (!prev || JSON.stringify(prev) !== JSON.stringify(d)) renderDetail();
}
const isLive = (d) => d.status === "running";
function photoUrl(d, name) { return `/api/ot2/runs/${encodeURIComponent(d.folder)}/photo/${name}?v=${encodeURIComponent(d.live?.photo === name ? d.stage : "x")}`; }

function renderDetail() {
  const d = st.detail; if (!d) return;
  const L = d.live || {}, req = d.request || {};
  const stage = isLive(d) ? d.stage : d.status;
  const films = L.films && L.films.length ? L.films : (req.films || []).map((f) => ({ ...f, status: isLive(d) ? "pending" : "not run" }));
  const form = L.formulate || (req.formulate ? { status: isLive(d) ? "pending" : "not run", protocol: req.formulate_protocol } : null);
  let gate = "";
  if (isLive(d) && L.stage === "awaiting_approval" && L.photo) {
    const step = L.step;
    gate = `<div class="gate">
      <h3>Check the deck before ${STEP_LABEL[step] || step}</h3>
      <a href="${photoUrl(d, L.photo)}" target="_blank" rel="noopener"><img class="photo" src="${photoUrl(d, L.photo)}" alt="OT-2 deck photo before ${esc(step)}"></a>
      <p class="note">${esc(CHECKLIST[step] || "")}</p>
      ${step === "drop_cast" && req.hotcast_temperatures?.length ? `<p class="note warn">Hotplate should be at ${req.hotcast_temperatures.map(fmtNum).join(" / ")} °C.</p>` : ""}
      <label class="check"><input type="checkbox" id="ot-deckOk"> <span>I checked the deck in this photo and it is ready.</span></label>
      <div class="row"><button class="primary" id="ot-approveBtn" disabled>Approve and play ${STEP_LABEL[step] || step}</button><button class="danger" id="ot-rejectBtn">Reject</button></div>
    </div>`;
  } else if (isLive(d) && L.stage === "paused") {
    const done = films.filter((f) => f.status === "cast");
    const next = films.find((f) => f.status === "pending");
    const last = done[done.length - 1];
    gate = `<div class="gate">
      <h3>Paused after ${esc(last ? last.well : "the last film")}</h3>
      <p class="note">${last && last.dropped_at ? `Dropped at ${fmtTime(last.dropped_at, true)}. ` : ""}Move the film if needed (by hand or from the Transfer tab). Next: <b>${esc(next ? `${next.well} (${next.sample_id})` : "–")}</b>.</p>
      <div class="row"><button class="primary" id="ot-continueBtn">Drop-cast next film</button></div>
    </div>`;
  } else if (isLive(d) && (L.stage === "uploading" || !L.stage || L.stage === "starting")) {
    gate = `<p class="note">${online() ? "Uploading the protocol and taking a deck photo…" : "Waiting for the OT-2 worker…"}</p>`;
  }

  const filmRows = films.map((f, i) => `<tr>
    <td class="mono">${i + 1}</td><td><b>${esc(f.well)}</b></td><td>${esc(f.sample_id)}</td><td class="mono">${tipWell(f.tip_index)}</td>
    <td>${badge(f.status)}${f.error ? ` <span class="note bad">${esc(f.error)}</span>` : ""}</td>
    <td class="mono">${f.dropped_at ? fmtTime(f.dropped_at, true) : ""}</td><td class="mono">${f.ended_at ? fmtTime(f.ended_at, true) : ""}</td></tr>`).join("");

  O("detail").innerHTML = `
    <div class="detail-head">
      <div><h2 class="mono">${esc(d.folder)}</h2></div>
      <div class="row">${badge(stage)}${isLive(d) ? `<button class="danger" id="ot-stopBtn">Stop</button>` : ""}</div>
    </div>
    <div class="meta">
      ${d.created_at ? `<span>Started <b>${fmtTime(d.created_at)}</b></span>` : ""}
      <span>CSV <b>${esc(req.csv_name || "batch.csv")}</b></span>
      ${req.drop_cast ? `<span>Order <b>${req.order === "plate" ? "plate" : "longest anneal first"}</b></span>` : ""}
      ${req.pause_between_films ? `<span><b>Pauses between films</b></span>` : ""}
      ${L.run_id && isLive(d) ? `<span>OT-2 run <b class="mono">${esc(L.run_id.slice(0, 8))}</b> ${badge(L.run_status)}</span>` : ""}
    </div>
    ${d.error ? `<p class="note bad">${esc(d.error)}</p>` : ""}
    ${gate}
    <ul class="steps">
      ${form ? `<li><b>1. Formulate</b><span style="color:var(--muted)">${esc(form.protocol || "")}</span><span class="spacer"></span>
        ${form.started_at ? `<span class="mono" style="font-size:12px">${fmtTime(form.started_at, true)}${form.ended_at ? " – " + fmtTime(form.ended_at, true) : ""}</span>` : ""}${badge(form.status)}</li>` : ""}
      ${req.drop_cast ? `<li><b>${form ? "2" : "1"}. Drop-cast</b><span style="color:var(--muted)">${films.filter((f) => f.status === "cast").length}/${films.length} films</span></li>` : ""}
    </ul>
    ${films.length ? `<div class="tablewrap"><table class="pts"><thead><tr><th>#</th><th>Film</th><th>Sample</th><th>Tip</th><th>Status</th><th>Dropped</th><th>Done</th></tr></thead><tbody>${filmRows}</tbody></table></div>
      <p class="note">"Dropped" is the TIMER_START marker, when the film's anneal clock starts.</p>` : ""}
    ${d.photos && d.photos.length ? `<div class="thumbs">${d.photos.map((p) => `<a href="/api/ot2/runs/${encodeURIComponent(d.folder)}/photo/${p}" target="_blank" rel="noopener"><img src="/api/ot2/runs/${encodeURIComponent(d.folder)}/photo/${p}" alt="">${esc(p.replace(".jpg", "").replace("preflight_", "deck before ").replace("_", "-"))}</a>`).join("")}</div>` : ""}`;

  const ok = O("deckOk"), approve = O("approveBtn"), reject = O("rejectBtn"), cont = O("continueBtn"), stop = O("stopBtn");
  if (ok) ok.onchange = () => { approve.disabled = !ok.checked; };
  if (approve) approve.onclick = () => signal("approve", { approved: true }, approve, "Approved. Playing…");
  if (reject) reject.onclick = () => { if (confirm("Reject the deck photo? The run ends and nothing plays.")) signal("approve", { approved: false }, reject, "Rejected."); };
  if (cont) cont.onclick = () => signal("continue", undefined, cont, "Continuing with the next film…");
  if (stop) stop.onclick = async () => {
    if (!confirm("Stop this run? Any OT-2 run in progress is stopped immediately (mid-step), and no further films are cast.")) return;
    stop.disabled = true;
    try { await post(`/api/ot2/runs/${encodeURIComponent(d.folder)}/stop`); toast("Stopping…"); }
    catch (e) { toast(`Could not stop: ${e.message}`, "bad"); stop.disabled = false; }
  };
}
async function signal(name, body, btn, msg) {
  btn.disabled = true;
  try { await post(`/api/ot2/runs/${encodeURIComponent(st.current)}/${name}`, body); toast(msg, "ok"); }
  catch (e) { toast(`Could not send: ${e.message}`, "bad"); btn.disabled = false; }
  setTimeout(refreshDetail, 600);
}

App.register("ot2", {
  worker: "ot2",
  async init() {
    O("file").addEventListener("change", (e) => loadCsv(e.target.files[0]));
    const drop = O("drop");
    drop.addEventListener("dragover", (e) => { e.preventDefault(); drop.classList.add("over"); });
    drop.addEventListener("dragleave", () => drop.classList.remove("over"));
    drop.addEventListener("drop", (e) => { e.preventDefault(); drop.classList.remove("over"); loadCsv(e.dataTransfer.files[0]); });
    ["doForm", "doCast", "pause", "protocol"].forEach((id) => O(id).addEventListener("change", updateControls));
    O("tipOffset").addEventListener("input", updateControls);
    O("order").querySelectorAll("button").forEach((b) => (b.onclick = () => setOrder(b.dataset.o)));
    O("allBtn").onclick = () => { Object.keys(csvRowsByWell()).forEach((w) => st.films.add(w)); renderFilms(); };
    O("noneBtn").onclick = () => { st.films.clear(); renderFilms(); };
    O("startBtn").onclick = start;
    O("homeBtn").onclick = () => runAction(O("homeBtn"), "Homing OT-2", () => post("/api/ot2/action", { action: "home" }), "OT-2 homed.");
    O("lightsBtn").onclick = () => {
      const on = !(robot()?.lights);
      runAction(O("lightsBtn"), on ? "Lights on" : "Lights off", () => post("/api/ot2/action", { action: on ? "lights_on" : "lights_off" }), (r) => `OT-2 ${r}.`);
    };
    O("stopCurrentBtn").onclick = () => {
      if (!confirm("Stop the run the OT-2 is executing right now? It halts mid-step. Use the Stop button on a run below if it was started from this page.")) return;
      runAction(O("stopCurrentBtn"), "Stopping OT-2 run", () => post("/api/ot2/action", { action: "stop_current" }), (r) => `OT-2: ${r}.`);
    };
    O("runs").addEventListener("click", (e) => { const tr = e.target.closest("tr[data-f]"); if (tr) selectRun(tr.dataset.f); });
    renderFilms(); setOrder("anneal_desc"); refreshRuns();
    try {
      st.opts = await api("/api/ot2/options");
      O("protocol").innerHTML = st.opts.formulate_protocols.map((p) => `<option ${p === st.opts.default_formulate_protocol ? "selected" : ""}>${esc(p)}</option>`).join("");
      O("tipOffset").max = st.opts.max_tip_index - 1;
    } catch (e) {}
    updateControls();
  },
  onStatus, chips,
  openRun: selectRun,
  currentRun: () => st.current,
  onShow() { refreshRuns(); refreshDetail(); },
  tick(active) {
    if (!active) return;
    refreshRuns();
    if (st.detail && isLive(st.detail)) refreshDetail();
  },
});
})();
