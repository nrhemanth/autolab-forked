"use strict";
// Film synthesis tab: drop-cast on the OT-2, anneal on the deck, then the
// Dobot moves each film off. One robot moves at a time (FilmSynthesisWorkflow).
(() => {
const Y = (id) => document.getElementById("sy-" + id);
const WELLS = ["A1","A2","A3","A4","B1","B2","B3","B4","C1","C2","C3","C4","D1","D2","D3","D4"];
const MAX_TEMP_C = 150;
const TIP_ROWS = "ABCDEFGH";
const tipWell = (n) => TIP_ROWS[(n - 1) % 8] + (Math.floor((n - 1) / 8) + 1);
const fmtNum = (v) => (v == null || v === "" ? "–" : String(+Number(v).toFixed(1)));
const clock = (s) => { s = Math.max(0, Math.round(s)); const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60); return h ? `${h} h ${String(m).padStart(2, "0")} min` : `${m} min ${String(s % 60).padStart(2, "0")} s`; };
const STAGE_TEXT = {
  starting: "Starting…", homing_ot2: "Homing the OT-2 (Dobot parked)", homing_dobot: "Sending the Dobot to its start position (OT-2 homed)",
  uploading: "Uploading the drop-cast protocol and taking a deck photo…", awaiting_approval: "Waiting for you to approve the deck photo",
  set_temperature: "Waiting for you to set the hotplate", drop_casting: "OT-2 drop-casting (Dobot parked)",
  annealing: "Films annealing; both robots parked", moving_film: "Dobot moving a film off (OT-2 homed)",
  stopping: "Stopping…", done: "Done", stopped: "Stopped", failed: "Failed", rejected: "Deck photo rejected",
};

const st = {
  s: null, opts: null, runs: [], current: null, detail: null, sourcesSig: "",
  source: "", preview: null, csvName: "",
  batches: [{ temp: "" }], active: 0, films: {}, // well -> {batch, source, anneal}
  brush: "",
};
const workersUp = () => !!(st.s && st.s.workers && st.s.workers.ot2 && st.s.workers.dobot);

// ---------- robots card ----------
function onStatus(s) {
  st.s = s;
  const o = s.ot2, d = s.dobot;
  const ot2Run = o && o.current_run && !["succeeded", "stopped", "failed"].includes(o.current_run.status) ? o.current_run.status : null;
  const rows = [
    ["OT-2", !s.workers?.ot2 ? `<span style="color:var(--bad)">worker offline</span>` : !o?.reachable ? `<span style="color:var(--bad)">not reachable</span>` : ot2Run ? `running (${esc(ot2Run)})` : "idle"],
    ["Dobot", !s.workers?.dobot ? `<span style="color:var(--bad)">worker offline</span>` : d?.arm?.mode === "9" ? `<span style="color:var(--bad)">error, clear the alarm</span>` : d?.busy ? `busy: ${esc(d.busy)}` : esc(d?.arm?.mode_label || "idle")],
  ];
  Y("robots").innerHTML = rows.map(([k, v]) => `<dt>${k}</dt><dd>${v}</dd>`).join("");
  updateControls();
}
function chips() {
  const s = st.s || {};
  const live = st.runs.find((r) => r.status === "running");
  return [
    chip("OT-2 worker", s.workers?.ot2 ? "online" : "offline", s.workers?.ot2 ? "ok" : "bad"),
    chip("Dobot worker", s.workers?.dobot ? "online" : "offline", s.workers?.dobot ? "ok" : "bad"),
    ...(live ? [chip("Synthesis", live.stage, "warn")] : []),
  ];
}

// ---------- plan ----------
function renderSources() {
  const runs = st.formRuns || [];
  const sig = JSON.stringify(runs.map((r) => [r.folder, r.status]));
  if (sig === st.sourcesSig) return;
  st.sourcesSig = sig;
  const opt = (v, label) => `<option value="${esc(v)}" ${v === st.source ? "selected" : ""}>${esc(label)}</option>`;
  Y("source").innerHTML = opt("", runs.length ? "Choose a formulation run…" : "No formulation runs yet (OT-2 tab)")
    + runs.map((r) => opt(r.folder, `${r.folder}${r.csv_name ? ` (${r.csv_name})` : ""} · ${r.status === "running" ? r.stage : r.status}`)).join("");
}
async function setSource(v) {
  st.source = v; st.preview = null; st.films = {};
  if (v) {
    try { const p = await api(`/api/ot2/runs/${encodeURIComponent(v)}/csv`); if (st.source !== v) return; st.preview = p; st.csvName = p.csv_name; }
    catch (e) { toast(`Could not read that run's CSV: ${e.message}`, "bad"); }
  }
  // Defaults: every CSV film, one batch per hotcast_temperature, anneal from the CSV.
  const rows = (st.preview?.rows || []).filter((r) => r.film_well);
  const temps = [...new Set(rows.map((r) => r.hotcast_temperature))].sort((a, b) => a - b);
  st.batches = temps.length ? temps.map((t) => ({ temp: String(t) })) : [{ temp: "" }];
  for (const r of rows) st.films[r.film_well] = { batch: temps.indexOf(r.hotcast_temperature), source: r.source_well, anneal: String(r.anneal_min) };
  st.brush = [...sourceRows().keys()][0] || "";
  st.active = 0;
  renderPlan();
}
function sourceRows() {
  const m = new Map();
  for (const r of st.preview?.rows || []) if (!m.has(r.source_well)) m.set(r.source_well, r);
  return m;
}
const csvRow = (w) => (st.preview?.rows || []).find((r) => r.film_well === w);
function sampleId(w) {
  const f = st.films[w], row = csvRow(w), tpl = sourceRows().get(f.source);
  return row && row.source_well === f.source ? row.sample_id : `${tpl?.sample_id || f.source}_${w}`;
}
const batchTemp = (b) => { const v = String(b?.temp ?? "").trim(); const n = Number(v); return v !== "" && isFinite(n) && n >= 0 && n <= MAX_TEMP_C ? n : null; };
const annealMin = (w) => { const n = Number(st.films[w]?.anneal); return String(st.films[w]?.anneal ?? "").trim() !== "" && isFinite(n) && n >= 0 && n <= (st.opts?.max_anneal_min ?? 1440) ? n : null; };
const sourceLabel = (w, r) => `${w} · ${r.sample_id} (${fmtNum(r.vol_PbI2)}/${fmtNum(r.vol_MAI)}/${fmtNum(r.vol_BAAc)} µL)`;

// Films in cast order: batch by batch, longest anneal first (as the server orders them).
function castOrder() {
  return Object.keys(st.films).sort((a, b) => {
    const fa = st.films[a], fb = st.films[b];
    return fa.batch - fb.batch || (annealMin(b) ?? 0) - (annealMin(a) ?? 0) || WELLS.indexOf(a) - WELLS.indexOf(b);
  });
}

function renderPlan() {
  const srcs = sourceRows();
  Y("sourceInfo").innerHTML = !st.source ? "Pick the formulation run that made the plate in slot 8."
    : !st.preview ? "Reading the CSV…"
    : `<b>${esc(st.csvName)}</b>: ${srcs.size} source well${srcs.size === 1 ? "" : "s"}.` + (st.preview.errors.length ? ` <span style="color:var(--bad)">${esc(st.preview.errors.slice(0, 3).join("; "))}</span>` : "");
  Y("batches").innerHTML = st.batches.map((b, i) => {
    const wells = castOrder().filter((w) => st.films[w].batch === i);
    return `<div class="batch ${i === st.active ? "active" : ""}" data-b="${i}">
      <b>Batch ${i + 1}</b>
      <input type="number" min="0" max="${MAX_TEMP_C}" step="1" data-temp="${i}" value="${esc(b.temp)}" placeholder="°C" aria-label="Batch ${i + 1} hotplate temperature, °C"> °C
      <span class="wells">${wells.length ? esc(wells.join(", ")) : "no films: click positions below"}</span>
      ${st.batches.length > 1 ? `<button class="link" data-del="${i}">Remove</button>` : ""}
    </div>`;
  }).join("");
  Y("brush").innerHTML = srcs.size ? [...srcs].map(([w, r]) => `<option value="${esc(w)}" ${w === st.brush ? "selected" : ""}>${esc(sourceLabel(w, r))}</option>`).join("") : `<option value="">Pick a formulation run first</option>`;
  const labels = Object.fromEntries(Object.entries(st.films).map(([w, f]) => [w, `${f.source} B${f.batch + 1}`]));
  renderWellPicker(Y("films"), WELLS, new Set(Object.keys(st.films)), {
    enabled: srcs.size ? new Set(WELLS) : new Set(), labels,
    onChange: (w) => {
      if (st.films[w] && st.films[w].batch === st.active) delete st.films[w];
      else {
        const row = csvRow(w);
        const src = st.films[w]?.source || row?.source_well || st.brush;
        st.films[w] = { batch: st.active, source: src, anneal: st.films[w]?.anneal ?? String(row?.anneal_min ?? sourceRows().get(src)?.anneal_min ?? "") };
      }
      renderPlan();
    },
  });
  const order = castOrder();
  Y("tableBox").hidden = !order.length;
  Y("table").innerHTML = order.map((w) => {
    const f = st.films[w];
    return `<tr><td><b>${w}</b></td>
      <td><select data-batch="${w}" aria-label="Batch for ${w}">${st.batches.map((b, i) => `<option value="${i}" ${i === f.batch ? "selected" : ""}>${i + 1}${batchTemp(b) !== null ? ` · ${fmtNum(batchTemp(b))} °C` : ""}</option>`).join("")}</select></td>
      <td><select data-src="${w}" aria-label="Source well for ${w}">${[...srcs].map(([sw, r]) => `<option value="${esc(sw)}" ${sw === f.source ? "selected" : ""}>${esc(sourceLabel(sw, r))}</option>`).join("")}</select></td>
      <td><input type="number" min="0" step="0.5" data-anneal="${w}" value="${esc(f.anneal)}" style="width:5.5em" aria-label="Anneal minutes for ${w}"></td>
      <td class="mono">${esc(sampleId(w))}</td></tr>`;
  }).join("");
  updateControls();
}

// The same scheduling rules as FilmSynthesisWorkflow, on estimated durations.
function simulate(castS, moveS, homeS) {
  const order = castOrder();
  const out = {}; let t = homeS + 30; // home OT-2, Dobot to start
  const gates = [];
  st.batches.forEach((b, bi) => {
    const queue = order.filter((w) => st.films[w].batch === bi);
    if (!queue.length) return;
    gates.push({ t, batch: bi });
    const ann = new Map(); let homed = true;
    while (queue.length || ann.size) {
      const due = [...ann].filter(([, end]) => end <= t).sort((a, b) => a[1] - b[1]);
      if (due.length) {
        const [w, end] = due[0];
        if (!homed) { t += homeS; homed = true; }
        out[w].move = t; out[w].late = t - end; t += moveS; ann.delete(w);
        continue;
      }
      const next = ann.size ? Math.min(...ann.values()) : null;
      if (queue.length && (next === null || t + castS <= next)) {
        const w = queue.shift();
        out[w] = { cast: t }; t += castS; homed = false;
        out[w].end = t + 60 * (annealMin(w) ?? 0); ann.set(w, out[w].end);
        continue;
      }
      t = next;
    }
  });
  return { films: out, gates, total: t };
}
function renderPreview() {
  const order = castOrder();
  if (!order.length || order.some((w) => annealMin(w) === null)) { Y("preview").innerHTML = `<p class="note">Add films with anneal times to see the schedule.</p>`; return; }
  const castS = 60 * Math.max(0.5, Number(Y("castMin").value) || 2), moveS = 60 * Math.max(0.2, Number(Y("moveMin").value) || 1);
  const sim = simulate(castS, moveS, 20);
  const late = order.filter((w) => sim.films[w].late > 60);
  const rows = [];
  st.batches.forEach((b, bi) => {
    const g = sim.gates.find((x) => x.batch === bi);
    if (!g) return;
    rows.push(`<tr><td colspan="5"><b>+${clock(g.t)}</b>: set the hotplate to ${batchTemp(b) === null ? "?" : fmtNum(batchTemp(b))} °C (batch ${bi + 1})</td></tr>`);
    for (const w of order.filter((x) => st.films[x].batch === bi)) {
      const f = sim.films[w];
      rows.push(`<tr><td><b>${w}</b></td><td class="mono">+${clock(f.cast)}</td><td class="mono">${fmtNum(annealMin(w))} min</td><td class="mono">+${clock(f.move)}</td>
        <td>${f.late > 60 ? `<span style="color:var(--bad)">${clock(f.late)} over</span>` : "on time"}</td></tr>`);
    }
  });
  Y("preview").innerHTML = `<div class="tablewrap"><table class="pts"><thead><tr><th>Film</th><th>Cast</th><th>Anneal</th><th>Moved off</th><th></th></tr></thead><tbody>${rows.join("")}</tbody></table></div>
    <p class="note">Estimate: about <b>${clock(sim.total)}</b> plus the time you take at each gate.${late.length ? ` <span style="color:var(--bad)">${late.join(", ")} would sit on the hotplate past their anneal time, because a cast or another move is in the way. Longer casts than estimated make this worse.</span>` : " Every film is moved off within a minute of its anneal ending."}</p>`;
}

function updateControls() {
  const s = st.s || {};
  const order = castOrder();
  const off = parseInt(Y("tipOffset").value, 10) || 0;
  const maxTip = st.opts?.max_tip_index ?? 96;
  const tips = order.map((w) => ({ w, tip: WELLS.indexOf(w) + 1 + off }));
  Y("tipNote").innerHTML = tips.length ? `Tips: ${tips.map((x) => `${x.w}→<b>${x.tip <= maxTip ? tipWell(x.tip) : "past rack"}</b>`).join(", ")}` : "Film n uses tip n of the 20 µL rack (slot 2), plus the offset.";
  const used = st.batches.map((b, i) => ({ b, i })).filter(({ i }) => order.some((w) => st.films[w].batch === i));
  Y("summary").innerHTML = order.length
    ? used.map(({ b, i }) => `Batch ${i + 1} at <b>${batchTemp(b) === null ? "?" : fmtNum(batchTemp(b))} °C</b>: ${order.filter((w) => st.films[w].batch === i).map((w) => `${w} (${fmtNum(annealMin(w))} min)`).join(", ")}`).join("<br>")
      + `<br>Then: ${esc((st.opts?.moves || {})[Y("move").value] || "")}.`
    : "Pick a formulation run and the films to make.";
  const live = st.runs.find((r) => r.status === "running");
  const ot2Run = s.ot2?.current_run && !["succeeded", "stopped", "failed"].includes(s.ot2.current_run.status);
  const why = !s.temporal ? "Temporal server is not reachable."
    : !workersUp() ? "Both the OT-2 and the Dobot workers must be online."
    : live ? `Synthesis run ${live.folder} is still going.`
    : !st.preview ? "Pick the formulation run first."
    : st.preview.errors.length ? "That batch CSV has errors."
    : !order.length ? "Add at least one film."
    : used.some(({ b }) => batchTemp(b) === null) ? `Set a temperature (0 to ${MAX_TEMP_C} °C) for every batch with films.`
    : order.some((w) => annealMin(w) === null) ? "Set an anneal time for every film."
    : tips.some((x) => x.tip > maxTip) ? "Lower the tip offset: some films would run past the end of the tip rack."
    : !s.ot2?.reachable ? "The OT-2 is not reachable from its worker."
    : ot2Run ? "The OT-2 has an active run."
    : s.dobot?.busy ? "The Dobot is busy."
    : s.dobot?.arm?.mode === "9" ? "The Dobot is in an error state. Clear its alarm (Transfer tab) first."
    : "";
  Y("startBtn").disabled = !!why;
  Y("startNote").textContent = why || "Nothing is cast until you approve the deck photo and confirm the hotplate temperature.";
  Y("startNote").className = "note" + (why ? " warn" : "");
  renderPreview();
}

async function start() {
  const order = castOrder();
  const dest = (st.opts?.moves || {})[Y("move").value] || Y("move").value;
  const msg = `Start film synthesis: ${order.length} film(s), then move each to the ${dest.split("→").pop().trim()} when its anneal ends?\n\n`
    + `First the OT-2 homes and the Dobot moves to its start position. Make sure both paths are clear, and that the destination positions (${order.join(", ")}) are empty.`;
  if (!(await ask(msg, "Start"))) return;
  Y("startBtn").disabled = true;
  try {
    const r = await post("/api/synthesis/runs", {
      source_run: st.source, name: Y("runName").value, move: Y("move").value,
      tip_offset: parseInt(Y("tipOffset").value, 10) || 0,
      batches: st.batches.map((b) => batchTemp(b) ?? 0),
      films: order.map((w) => ({ film_well: w, source_well: st.films[w].source, anneal_min: annealMin(w), batch: st.films[w].batch })),
    });
    toast(`Started ${r.folder}. Homing the robots, then the deck photo…`, "ok");
    selectRun(r.folder); refreshRuns();
  } catch (e) { toast(`Could not start: ${e.message}`, "bad"); }
  updateControls();
}

// ---------- runs ----------
async function refreshRuns() {
  try {
    const [runs, ot2runs] = await Promise.all([api("/api/synthesis/runs"), api("/api/ot2/runs")]);
    st.runs = runs; st.formRuns = ot2runs.filter((r) => r.formulate);
  } catch (e) { return; }
  renderSources();
  Y("runsEmpty").hidden = st.runs.length > 0;
  Y("runs").innerHTML = st.runs.map((r) => `<tr data-f="${esc(r.folder)}" class="${r.folder === st.current ? "sel" : ""}">
    <td class="mono">${esc(r.folder)}</td><td>${r.films_cast}/${r.films_total} cast, ${r.films_moved} moved</td><td>${badge(r.status === "running" ? r.stage : r.status)}</td></tr>`).join("");
  updateControls();
  App.renderChips();
}
function selectRun(folder) {
  if (st.current !== folder) { st.current = folder; st.detail = null; }
  Y("runs").querySelectorAll("tr").forEach((tr) => tr.classList.toggle("sel", tr.dataset.f === folder));
  if (App.active === "synth") App.setHash("synth", folder);
  refreshDetail();
}
async function refreshDetail() {
  if (!st.current) return;
  const folder = st.current;
  let d;
  try { d = await api(`/api/synthesis/runs/${encodeURIComponent(folder)}`); } catch (e) { return; }
  if (folder !== st.current) return;
  const prev = st.detail; st.detail = d;
  if (!prev || JSON.stringify(prev) !== JSON.stringify(d) || d.status === "running") renderDetail();
}
function renderDetail() {
  const d = st.detail; if (!d) return;
  // Don't wipe a half-ticked gate checkbox on the periodic refresh.
  const ticked = document.activeElement && document.activeElement.closest && document.activeElement.closest("#sy-detail .gate");
  const live = d.status === "running";
  const L = d.live || {}, req = d.request || {};
  const films = L.films && L.films.length ? L.films : (req.films || []).map((f) => ({ ...f, status: live ? "pending" : "not run" }));
  const batches = L.batches && L.batches.length ? L.batches : (req.batches || []).map((b, i) => ({ ...b, index: i, status: live ? "pending" : "not run" }));
  const photo = (name) => `/api/ot2/runs/${encodeURIComponent(d.folder)}/photo/${name}?v=${encodeURIComponent(L.photo === name ? d.stage : "x")}`;
  let gate = "";
  if (live && L.stage === "awaiting_approval" && L.photo) {
    gate = `<div class="gate"><h3>Check the deck before drop-casting</h3>
      <a href="${photo(L.photo)}" target="_blank" rel="noopener"><img class="photo" src="${photo(L.photo)}" alt="OT-2 deck photo"></a>
      <p class="note">p20 multi-channel on the right mount; 20 µL tips in slot 2; formulated plate in slot 8; film plate on the hotplate in slot 6. The Dobot is at its start position.</p>
      <label class="check"><input type="checkbox" id="sy-deckOk"> <span>I checked the deck in this photo and it is ready.</span></label>
      <div class="row"><button class="primary" id="sy-approveBtn" disabled>Approve</button><button class="danger" id="sy-rejectBtn">Reject</button></div></div>`;
  } else if (live && L.stage === "set_temperature") {
    const b = batches.find((x) => x.status === "pending") || {};
    const t = fmtNum(L.target_temperature);
    gate = `<div class="gate"><h3>Set the deck hotplate to ${t} °C</h3>
      <p class="note">Batch ${(b.index ?? 0) + 1} of ${batches.length}: <b>${esc((b.wells || []).join(", "))}</b>. Set it by hand and wait until it reads ${t} °C. The films anneal on it, so keep it there until this batch is moved off.</p>
      <label class="check"><input type="checkbox" id="sy-tempOk"> <span>The hotplate reads ${t} °C.</span></label>
      <div class="row"><button class="primary" id="sy-tempBtn" disabled>Cast batch ${(b.index ?? 0) + 1}</button></div></div>`;
  }
  if (gate && ticked && Y("detail").querySelector(".gate")) { updateLiveBits(d, films); return; }
  const now = Date.now();
  const rows = films.map((f, i) => {
    const ends = f.anneal_ends_at ? new Date(f.anneal_ends_at).getTime() : null;
    const left = ends ? (ends - now) / 1000 : null;
    return `<tr><td class="mono">${i + 1}</td><td><b>${esc(f.well)}</b></td><td>${esc(f.sample_id)}</td><td class="mono">${(f.batch ?? 0) + 1} · ${fmtNum(f.temperature_c ?? batches[f.batch]?.temperature_c)} °C</td>
      <td class="mono">${fmtNum((f.anneal_s ?? (f.anneal_min ?? 0) * 60) / 60)} min</td>
      <td>${badge(f.status)}${f.error ? ` <span class="note bad">${esc(f.error)}</span>` : ""}</td>
      <td class="mono" data-ends="${ends ?? ""}">${f.status === "annealing" && left !== null ? (left > 0 ? `${clock(left)} left` : "due now") : f.moved_at ? fmtTime(f.moved_at, true) + (f.late_s > 30 ? ` <span style="color:var(--bad)">(+${clock(f.late_s)})</span>` : "") : ""}</td></tr>`;
  }).join("");
  Y("detail").innerHTML = `
    <div class="detail-head"><div><h2 class="mono">${esc(d.folder)}</h2></div>
      <div class="row">${badge(live ? d.stage : d.status)}${live ? `<button class="danger" id="sy-stopBtn">Stop</button>` : ""}</div></div>
    <div class="meta">
      ${d.created_at ? `<span>Started <b>${fmtTime(d.created_at)}</b></span>` : ""}
      ${req.source_run ? `<span>Plate from <b class="mono">${esc(req.source_run)}</b></span>` : ""}
      <span>Then <b>${esc(req.move_label || req.move || "")}</b></span>
    </div>
    ${live ? `<p class="nowline" id="sy-now">${esc(STAGE_TEXT[L.stage] || L.stage || "")}${L.stage === "annealing" && L.next_due ? `: next film due in ${clock((new Date(L.next_due).getTime() - now) / 1000)}` : ""}</p>
      <p class="note" style="margin:0">Moving now: <b>${L.moving === "ot2" ? "OT-2 only" : L.moving === "dobot" ? "Dobot only" : "neither"}</b>${L.cast_estimate_s ? ` · a cast takes ~${clock(L.cast_estimate_s)}` : ""}</p>` : ""}
    ${d.error ? `<p class="note bad">${esc(d.error)}</p>` : ""}
    ${!live && films.some((f) => f.status === "left on hotplate") ? `<p class="note warn">Films marked "left on hotplate" are still on the deck: move them by hand or from the Transfer tab.</p>` : ""}
    ${gate}
    <ul class="steps">${batches.map((b) => `<li><span>Batch ${b.index + 1} · <b>${fmtNum(b.temperature_c)} °C</b></span><span style="color:var(--muted)">${esc((b.wells || []).join(", "))}</span><span class="spacer"></span>${b.confirmed_at ? `<span class="mono" style="font-size:12px">set ${fmtTime(b.confirmed_at, true)}</span>` : ""}${badge(b.status)}</li>`).join("")}</ul>
    <div class="tablewrap"><table class="pts"><thead><tr><th>#</th><th>Film</th><th>Sample</th><th>Batch</th><th>Anneal</th><th>Status</th><th>Off at / left</th></tr></thead><tbody>${rows}</tbody></table></div>
    <p class="note">Anneal starts when the drop lands (the protocol's TIMER_START). "+…" after a time is how long a film sat past its anneal.</p>`;
  const ok = Y("deckOk"), approve = Y("approveBtn"), reject = Y("rejectBtn"), tempOk = Y("tempOk"), tempBtn = Y("tempBtn"), stop = Y("stopBtn");
  if (ok) ok.onchange = () => { approve.disabled = !ok.checked; };
  if (approve) approve.onclick = () => signal("approve", { approved: true }, approve, "Approved.");
  if (reject) reject.onclick = async () => { if (await ask("Reject the deck photo? The run ends and nothing is cast.", "Reject")) signal("approve", { approved: false }, reject, "Rejected."); };
  if (tempOk) tempOk.onchange = () => { tempBtn.disabled = !tempOk.checked; };
  if (tempBtn) tempBtn.onclick = () => signal("temperature_ready", undefined, tempBtn, "Hotplate confirmed. Casting…");
  if (stop) stop.onclick = async () => {
    if (!(await ask("Stop this synthesis run? An OT-2 cast in progress is stopped mid-step; a Dobot move in progress finishes its film first. Films still annealing stay on the hotplate.", "Stop"))) return;
    stop.disabled = true;
    try { await post(`/api/ot2/runs/${encodeURIComponent(d.folder)}/stop`); toast("Stopping…"); }
    catch (e) { toast(`Could not stop: ${e.message}`, "bad"); stop.disabled = false; }
  };
}
// Refresh only the countdowns/now-line, leaving an open gate alone.
function updateLiveBits(d, films) {
  const now = Date.now();
  Y("detail").querySelectorAll("td[data-ends]").forEach((td, i) => {
    const f = films[i];
    if (f && f.status === "annealing" && td.dataset.ends) { const left = (Number(td.dataset.ends) - now) / 1000; td.textContent = left > 0 ? `${clock(left)} left` : "due now"; }
  });
}
async function signal(name, body, btn, msg) {
  btn.disabled = true;
  try { await post(`/api/ot2/runs/${encodeURIComponent(st.current)}/${name}`, body); toast(msg, "ok"); }
  catch (e) { toast(`Could not send: ${e.message}`, "bad"); btn.disabled = false; }
  setTimeout(() => { st.detail = null; refreshDetail(); }, 600);
}

App.register("synth", {
  worker: ["ot2", "dobot"],
  async init() {
    Y("source").addEventListener("change", (e) => setSource(e.target.value));
    Y("brush").addEventListener("change", (e) => { st.brush = e.target.value; });
    Y("addBatchBtn").onclick = () => { st.batches.push({ temp: "" }); st.active = st.batches.length - 1; renderPlan(); };
    Y("batches").addEventListener("click", (e) => {
      const del = e.target.closest("[data-del]");
      if (del) {
        const i = +del.dataset.del;
        st.batches.splice(i, 1);
        for (const [w, f] of Object.entries(st.films)) { if (f.batch === i) delete st.films[w]; else if (f.batch > i) f.batch--; }
        st.active = Math.min(st.active, st.batches.length - 1);
        return renderPlan();
      }
      const row = e.target.closest(".batch");
      if (row && +row.dataset.b !== st.active) { st.active = +row.dataset.b; renderPlan(); }
    });
    Y("batches").addEventListener("input", (e) => { if (e.target.dataset.temp !== undefined) { st.batches[+e.target.dataset.temp].temp = e.target.value; updateControls(); } });
    Y("table").addEventListener("change", (e) => {
      const t = e.target;
      if (t.dataset.batch) st.films[t.dataset.batch].batch = +t.value;
      else if (t.dataset.src) st.films[t.dataset.src].source = t.value;
      else if (t.dataset.anneal) st.films[t.dataset.anneal].anneal = t.value;
      else return;
      renderPlan();
    });
    Y("table").addEventListener("input", (e) => { if (e.target.dataset.anneal) { st.films[e.target.dataset.anneal].anneal = e.target.value; updateControls(); } });
    ["tipOffset", "castMin", "moveMin"].forEach((id) => Y(id).addEventListener("input", updateControls));
    Y("move").addEventListener("change", updateControls);
    Y("startBtn").onclick = () => start().catch((e) => toast(`Could not start: ${e.message}`, "bad"));
    Y("runs").addEventListener("click", (e) => { const tr = e.target.closest("tr[data-f]"); if (tr) selectRun(tr.dataset.f); });
    try {
      st.opts = await api("/api/synthesis/options");
      Y("move").innerHTML = Object.entries(st.opts.moves).map(([k, v]) => `<option value="${esc(k)}">${esc(v)}</option>`).join("");
      Y("tipOffset").max = st.opts.max_tip_index - 1;
    } catch (e) {}
    renderPlan(); refreshRuns();
  },
  onStatus, chips,
  openRun: selectRun,
  currentRun: () => st.current,
  onShow() { refreshRuns(); refreshDetail(); },
  tick(active) {
    if (!active) return;
    refreshRuns();
    if (st.detail && st.detail.status === "running") refreshDetail();
  },
});
})();
