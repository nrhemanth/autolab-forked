"use strict";
// Formulation & drop-cast tab: OT-2 only. Formulate and drop-cast are separate
// runs; a drop-cast reuses the batch CSV of the formulation that made the plate.
(() => {
const O = (id) => document.getElementById("ot-" + id);
const LIVE_STAGES = new Set(["starting", "uploading", "awaiting_approval", "formulating", "set_temperature", "drop_casting", "paused", "stopping", "queued"]);
const WELLS16 = ["A1","A2","A3","A4","B1","B2","B3","B4","C1","C2","C3","C4","D1","D2","D3","D4"];
const MAX_TEMP_C = 150; // ot2/batch_csv.py MAX_TEMPERATURE_C
const UPLOADED = "__uploaded__";
// Deck layout, from the protocols' load_labware() calls (not their ASCII diagrams).
const CHECKLIST = {
  formulate: "p300 multi on the left mount; 300 µL tips in slot 1; precursor reservoir (PbI2, MAI, BAAc) in slot 7; empty 96-well plate in slot 8.",
  drop_cast: "p20 multi on the right mount; 20 µL tips in slot 2; mixed precursor plate in slot 8; film plate on the hotplate in slot 6.",
};
const STEP_LABEL = { formulate: "formulate", drop_cast: "drop-cast" };

const st = {
  s: null, opts: null, current: null, detail: null, runs: [], sourcesSig: "",
  // Formulate card
  csvText: "", csvName: "", preview: null,
  // Drop-cast card
  source: "", castPreview: null, castCsvName: "",
  batches: [{ temp: "", wells: [] }], active: 0, order: "anneal_desc",
  filmSource: {}, brush: "", setupFor: "form", // film well -> source well overrides; source for newly added films
  // Deck view
  deckMode: "setup", deckPinned: false, layout: null, deckHtml: "", planFor: null, plan: null,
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
// Why no run can start right now, or "".
function robotBlock() {
  const s = st.s || {};
  if (!s.temporal) return "Temporal server is not reachable.";
  if (!online()) return "OT-2 worker is offline.";
  if (!robot()?.reachable) return "The OT-2 is not reachable from the worker.";
  if (robotActive()) return "The OT-2 already has an active run.";
  return "";
}

// ---------- formulate card ----------
async function loadCsv(file) {
  if (!file) return;
  if (file.size > 1_000_000) return toast("That file is over 1 MB; is it the right CSV?", "bad");
  st.csvText = await file.text();
  st.csvName = file.name;
  O("dropText").textContent = file.name;
  try { st.preview = await post("/api/ot2/csv/preview", { csv_text: st.csvText }); }
  catch (e) { st.preview = null; toast(`Could not read CSV: ${e.message}`, "bad"); }
  st.setupFor = "form";
  renderCsv();
  renderSources();
  loadLayout();
  if (st.source === UPLOADED) setSource(UPLOADED);
}
function renderCsv() {
  const p = st.preview;
  O("csvStep").classList.toggle("done", !!(p && !p.errors.length));
  O("csvStep").textContent = p && !p.errors.length ? "✓" : "1";
  if (!p) { O("csvInfo").innerHTML = ""; O("preview").innerHTML = ""; updateControls(); return; }
  const sources = new Set(p.rows.map((r) => r.source_well));
  O("csvInfo").innerHTML = `<p class="note"><b>${p.rows.length}</b> sample${p.rows.length === 1 ? "" : "s"}, <b>${sources.size}</b> source well${sources.size === 1 ? "" : "s"} on the 96-well plate.</p>`
    + (p.errors.length ? `<ul class="errors">${p.errors.map((e) => `<li>${esc(e)}</li>`).join("")}</ul>` : "");
  O("preview").innerHTML = p.rows.length ? `<table class="pts"><thead><tr><th>Film</th><th>Sample</th><th>Source</th><th>PbI2 µL</th><th>MAI µL</th><th>BAAc µL</th><th>Anneal min</th><th>Hot-cast °C</th></tr></thead><tbody>
    ${[...p.rows].sort((a, b) => a.film_id - b.film_id).map((r) => `<tr><td><b>${esc(r.film_well || r.film_id)}</b></td><td>${esc(r.sample_id)}</td><td>${esc(r.source_well)}</td>
      <td class="mono">${fmtNum(r.vol_PbI2)}</td><td class="mono">${fmtNum(r.vol_MAI)}</td><td class="mono">${fmtNum(r.vol_BAAc)}</td>
      <td class="mono">${fmtNum(r.anneal_min)}</td><td class="mono">${fmtNum(r.hotcast_temperature)}</td></tr>`).join("")}
  </tbody></table>` : "";
  updateControls();
}
async function startFormulate() {
  O("formStartBtn").disabled = true;
  try {
    const r = await post("/api/ot2/runs", {
      csv_text: st.csvText, csv_name: st.csvName, name: O("formName").value,
      formulate: true, formulate_protocol: O("protocol").value, drop_cast: false,
    });
    toast(`Started ${r.folder}. Uploading and taking a deck photo…`, "ok");
    selectRun(r.folder);
    await refreshRuns();
    setSource(r.folder); // the plate this makes is the one to drop-cast from next
  } catch (e) { toast(`Could not start: ${e.message}`, "bad"); }
  updateControls();
}

// ---------- drop-cast card: CSV source ----------
function formulationRuns() { return st.runs.filter((r) => r.formulate); }
function renderSources() {
  const runs = formulationRuns();
  const sig = JSON.stringify([runs.map((r) => [r.folder, r.status, r.stage]), !!st.preview]);
  if (sig === st.sourcesSig) return; // don't rebuild (and close) the dropdown for nothing
  st.sourcesSig = sig;
  const opt = (v, label) => `<option value="${esc(v)}" ${v === st.source ? "selected" : ""}>${esc(label)}</option>`;
  O("castSource").innerHTML = opt("", runs.length ? "Choose a formulation run…" : "No formulation runs yet")
    + runs.map((r) => opt(r.folder, `${r.folder}${r.csv_name ? ` (${r.csv_name})` : ""} · ${r.status === "running" ? r.stage : r.status}`)).join("")
    + (st.preview ? opt(UPLOADED, `CSV loaded under Formulate: ${st.csvName}`) : "");
}
async function setSource(v) {
  st.source = v;
  st.sourcesSig = ""; renderSources();
  st.castPreview = null; st.castCsvName = "";
  if (v === UPLOADED) { st.castPreview = st.preview; st.castCsvName = st.csvName; }
  else if (v) {
    try { const p = await api(`/api/ot2/runs/${encodeURIComponent(v)}/csv`); if (st.source !== v) return; st.castPreview = p; st.castCsvName = p.csv_name; }
    catch (e) { toast(`Could not read that run's CSV: ${e.message}`, "bad"); }
  }
  st.filmSource = {};
  st.brush = [...sourceWells().keys()][0] || "";
  defaultBatches();
  renderCast();
}
function castRows() { return (st.castPreview?.rows || []).filter((r) => r.film_well); }
function castRowsByWell() { return Object.fromEntries(castRows().map((r) => [r.film_well, r])); }
// Formulated source wells -> the first CSV row using each (its composition).
function sourceWells() {
  const m = new Map();
  for (const r of st.castPreview?.rows || []) if (!m.has(r.source_well)) m.set(r.source_well, r);
  return m;
}
function filmSource(w) { return st.filmSource[w] || castRowsByWell()[w]?.source_well || null; }
// What film w will be: its CSV row if it keeps the CSV's source, otherwise a
// copy of the source's first row (same rule as batch_csv.assign_sources).
function filmInfo(w) {
  const row = castRowsByWell()[w], src = filmSource(w), tpl = sourceWells().get(src);
  if (row && row.source_well === src) return { ...row, changed: false };
  if (!tpl) return null;
  return { ...tpl, film_id: WELLS16.indexOf(w) + 1, film_well: w, sample_id: `${tpl.sample_id || src}_${w}`, changed: true };
}
const sourceLabel = (w, r) => `${w} · ${r.sample_id} (${fmtNum(r.vol_PbI2)}/${fmtNum(r.vol_MAI)}/${fmtNum(r.vol_BAAc)} µL)`;
// One batch per hotcast_temperature in the CSV, as a starting point.
function defaultBatches() {
  const groups = new Map();
  for (const r of castRows().sort((a, b) => a.film_id - b.film_id)) {
    const t = r.hotcast_temperature;
    if (!groups.has(t)) groups.set(t, []);
    groups.get(t).push(r.film_well);
  }
  st.batches = groups.size ? [...groups].sort((a, b) => a[0] - b[0]).map(([t, wells]) => ({ temp: String(t), wells })) : [{ temp: "", wells: [] }];
  st.active = 0;
}

// ---------- drop-cast card: batches + plate ----------
function batchTemp(b) {
  const v = String(b.temp ?? "").trim();
  if (v === "") return null;
  const n = Number(v);
  return isFinite(n) && n >= 0 && n <= MAX_TEMP_C ? n : null;
}
function batchOf(w) { return st.batches.findIndex((b) => b.wells.includes(w)); }
function renderBatches() {
  O("batches").innerHTML = st.batches.map((b, i) => `
    <div class="batch ${i === st.active ? "active" : ""}" data-b="${i}">
      <b>Batch ${i + 1}</b>
      <input type="number" min="0" max="${MAX_TEMP_C}" step="1" data-temp="${i}" value="${esc(b.temp)}" placeholder="°C" aria-label="Batch ${i + 1} hotplate temperature, °C"> °C
      <span class="wells">${b.wells.length ? esc(orderWells(b.wells).join(", ")) : "no films: click wells below"}</span>
      ${st.batches.length > 1 ? `<button class="link" data-del="${i}" title="Remove batch ${i + 1}">Remove</button>` : ""}
    </div>`).join("");
}
function renderPlateCast() {
  const srcs = sourceWells();
  const assigned = new Set(st.batches.flatMap((b) => b.wells));
  const labels = {};
  for (const w of WELLS16) {
    const i = batchOf(w);
    if (i >= 0) labels[w] = `${filmSource(w) || "?"} B${i + 1}`;
    else if (castRowsByWell()[w]) labels[w] = castRowsByWell()[w].source_well;
  }
  renderWellPicker(O("films"), WELLS16, assigned, {
    enabled: srcs.size ? new Set(WELLS16) : new Set(), labels,
    onChange: (w) => {
      const i = batchOf(w);
      if (i >= 0) st.batches[i].wells = st.batches[i].wells.filter((x) => x !== w);
      if (i !== st.active) {
        // Films not in the CSV take the source picked above.
        if (!filmSource(w)) st.filmSource[w] = st.brush;
        st.batches[st.active].wells.push(w);
      }
      renderCast();
    },
  });
  // Source picker for newly added films
  O("brush").innerHTML = srcs.size
    ? [...srcs].map(([w, r]) => `<option value="${esc(w)}" ${w === st.brush ? "selected" : ""}>${esc(sourceLabel(w, r))}</option>`).join("")
    : `<option value="">Pick a formulation run first</option>`;
  // One row per film to cast, in cast order, each with its own source.
  const films = st.batches.flatMap((b, i) => orderWells(b.wells).map((w) => ({ w, i })));
  O("filmTableBox").hidden = !films.length;
  O("filmTable").innerHTML = films.map(({ w, i }) => {
    const f = filmInfo(w), src = filmSource(w);
    return `<tr><td><b>${w}</b></td><td>${i + 1}</td>
      <td><select data-src="${w}" aria-label="Source well for film ${w}">${[...srcs].map(([sw, r]) => `<option value="${esc(sw)}" ${sw === src ? "selected" : ""}>${esc(sourceLabel(sw, r))}</option>`).join("")}</select></td>
      <td class="mono">${esc(f ? f.sample_id : "")}${f && f.changed ? ` <span class="note" style="margin:0">(new)</span>` : ""}</td></tr>`;
  }).join("");
}
function orderWells(wells) {
  const rows = wells.map(filmInfo).filter(Boolean);
  rows.sort(st.order === "anneal_desc" ? (a, b) => b.anneal_min - a.anneal_min || a.film_id - b.film_id : (a, b) => a.film_id - b.film_id);
  return rows.map((r) => r.film_well);
}
// Films in cast order (batch by batch), with tip and batch.
function plannedFilms() {
  const off = parseInt(O("tipOffset").value, 10) || 0;
  return st.batches.flatMap((b, i) => orderWells(b.wells).map((w) => { const f = filmInfo(w); return { ...f, tip: f.film_id + off, batch: i }; }));
}
function renderCast() {
  const p = st.castPreview;
  if (p) st.setupFor = "cast";
  O("castInfo").innerHTML = !st.source
    ? "Pick the formulation run that made the plate in slot 8. Its CSV says which source well each film is cast from."
    : !p ? "Reading the CSV…"
    : `<b>${esc(st.castCsvName || "batch.csv")}</b>: ${castRows().length} film${castRows().length === 1 ? "" : "s"}.` + (p.errors.length ? ` <span style="color:var(--bad)">${esc(p.errors.slice(0, 3).join("; "))}</span>` : "");
  renderBatches();
  renderPlateCast();
  updateControls();
}
function setOrder(o) {
  st.order = o;
  O("order").querySelectorAll("button").forEach((b) => b.setAttribute("aria-pressed", b.dataset.o === o));
  renderBatches();
  updateControls();
}
async function startDropCast() {
  const films = plannedFilms();
  const used = st.batches.filter((b) => b.wells.length);
  const plan = used.map((b) => `${fmtNum(batchTemp(b))} °C: ${orderWells(b.wells).map((w) => `${w}←${filmSource(w)}`).join(", ")}`).join("\n");
  if (!(await ask(`Drop-cast ${films.length} film(s) in ${used.length} batch(es)?\n\n${plan}\n\nBefore each batch the run stops so you can set the deck hotplate by hand.`, "Start drop-cast"))) return;
  O("castStartBtn").disabled = true;
  const body = {
    name: O("castName").value, formulate: false, drop_cast: true,
    batches: used.map((b) => ({ temperature_c: batchTemp(b), film_ids: orderWells(b.wells).map((w) => filmInfo(w).film_id) })),
    sources: Object.fromEntries(films.filter((f) => f.changed).map((f) => [f.film_well, f.source_well])),
    order: st.order, tip_offset: parseInt(O("tipOffset").value, 10) || 0, pause_between_films: O("pause").checked,
  };
  if (st.source === UPLOADED) Object.assign(body, { csv_text: st.csvText, csv_name: st.csvName });
  else body.source_run = st.source;
  try {
    const r = await post("/api/ot2/runs", body);
    toast(`Started ${r.folder}. Uploading and taking a deck photo…`, "ok");
    selectRun(r.folder);
    refreshRuns();
  } catch (e) { toast(`Could not start: ${e.message}`, "bad"); }
  updateControls();
}

function updateControls() {
  O("homeBtn").disabled = !online() || !robot()?.reachable || robotActive();
  O("lightsBtn").disabled = !online() || !robot()?.reachable;
  O("stopCurrentBtn").hidden = !(online() && robotActive());
  const block = robotBlock();

  // Formulate
  const p = st.preview;
  O("formSummary").innerHTML = p ? `Formulate <b>${new Set(p.rows.map((r) => r.source_well)).size}</b> source wells with ${esc(O("protocol").value)}.` : "Load a batch CSV to formulate.";
  let why = !p ? "Load a batch CSV first." : p.errors.length ? "Fix the errors in the batch CSV first." : block;
  O("formStartBtn").disabled = !!why;
  O("formNote").textContent = why || "Nothing moves until you approve the deck photo.";
  O("formNote").className = "note" + (why ? " warn" : "");

  // Drop-cast
  const films = plannedFilms();
  const maxTip = st.opts ? st.opts.max_tip_index : 96;
  const lastTip = films.length ? Math.max(...films.map((f) => f.tip)) : 0;
  O("tipNote").innerHTML = films.length
    ? `Tips: ${films.map((f) => `${esc(f.film_well)}→<b>${tipWell(Math.min(f.tip, maxTip))}</b>`).join(", ")}${lastTip > maxTip ? ` <span style="color:var(--bad)">(past the end of the rack)</span>` : ""}`
    : "Film n uses tip n of the 20 µL rack in slot 2 (A1, B1 … H1, A2 …). Add an offset if those tips are used.";
  const used = st.batches.map((b, i) => ({ b, i })).filter(({ b }) => b.wells.length);
  const badTemp = used.filter(({ b }) => batchTemp(b) === null);
  O("castSummary").innerHTML = films.length
    ? used.map(({ b, i }) => `Batch ${i + 1} at <b>${batchTemp(b) === null ? "?" : fmtNum(batchTemp(b))} °C</b>: ${orderWells(b.wells).join(" → ")}`).join("<br>") + (O("pause").checked ? "<br>Pausing after each film." : "")
    : "Pick a plate and add films to a batch.";
  const cp = st.castPreview;
  why = !st.source ? "Pick the formulation run (or CSV) for this plate."
    : !cp ? "Reading the CSV…"
    : cp.errors.length ? "That batch CSV has errors."
    : !films.length ? "Add at least one film to a batch."
    : badTemp.length ? `Set a temperature (0 to ${MAX_TEMP_C} °C) for batch ${badTemp.map(({ i }) => i + 1).join(", ")}.`
    : lastTip > maxTip ? "Lower the tip offset: some films would run past the end of the tip rack."
    : block;
  O("castStartBtn").disabled = !!why;
  O("castNote").textContent = why || "Nothing moves until you approve the deck photo and confirm the hotplate temperature.";
  O("castNote").className = "note" + (why ? " warn" : "");
  const srcRun = st.runs.find((r) => r.folder === st.source);
  if (!why && srcRun && srcRun.status !== "completed") {
    O("castNote").textContent = `Note: formulation run ${srcRun.folder} is ${srcRun.status === "running" ? srcRun.stage : srcRun.status}, not completed. Check the plate before casting.`;
    O("castNote").className = "note warn";
  }
  O("castStep").classList.toggle("done", !!(films.length && !badTemp.length && cp && !cp.errors.length));
  O("castStep").textContent = O("castStep").classList.contains("done") ? "✓" : "2";
  renderDeck();
}

// ---------- deck view: setup check + live robot ----------
// Reservoir wells, loaded volumes and mix cycles come from the protocol file
// itself (GET /api/ot2/formulate_layout), so editing mara_formulate.py shows up
// here. Slots and the plate's well size are from its load_labware() calls.
const REAGENT_COLS = [
  { key: "PbI2", col: "vol_PbI2", c: "var(--warn)" },
  { key: "MAI", col: "vol_MAI", c: "var(--accent)" },
  { key: "BAAc", col: "vol_BAAc", c: "var(--ok)" },
];
const reagents = () => REAGENT_COLS.map((g) => {
  const l = (st.layout?.reagents || []).find((r) => r.key === g.key) || {};
  return { ...g, res: l.well || "?", loaded: l.loaded_ul ?? 1500 };
});
const mixCycles = () => st.layout?.mix_cycles ?? "?";
const MIX_UL = 150;
const PLATE_WELL_CAP_UL = 200; // opentrons_96_wellplate_200ul_pcr_full_skirt, slot 8
async function loadLayout() {
  const proto = O("protocol").value || st.opts?.default_formulate_protocol || "mara_formulate.py";
  try { st.layout = await api(`/api/ot2/formulate_layout?protocol=${encodeURIComponent(proto)}`); } catch (e) { st.layout = null; }
  st.deckHtml = "";
  renderDeck();
}
const DECK_ROWS = [[10, 11, 12], [7, 8, 9], [4, 5, 6], [1, 2, 3]];
const LIVE_RUN = new Set(["running", "paused", "finishing", "stop-requested", "blocked-by-open-door", "awaiting-recovery"]);
const ROWS96 = "ABCDEFGH", ROWS48 = "ABCDEF";

function formulationPlan(rows) {
  const first = new Map();
  for (const r of rows) if (!first.has(r.source_well)) first.set(r.source_well, r);
  const wells = [...first.values()].map((r) => {
    const same = rows.filter((x) => x.source_well === r.source_well);
    const mismatch = same.some((x) => reagents().some((g) => x[g.col] !== r[g.col]));
    const v = Object.fromEntries(reagents().map((g) => [g.key, r[g.col]]));
    return { well: r.source_well, ...v, total: reagents().reduce((s, g) => s + r[g.col], 0), samples: same.map((x) => x.sample_id), mismatch };
  });
  const need = Object.fromEntries(reagents().map((g) => [g.key, wells.reduce((s, w) => s + w[g.key], 0)]));
  const columns = [...new Set(wells.map((w) => parseInt(w.well.slice(1), 10)))].sort((a, b) => a - b);
  const reagentsUsed = reagents().filter((g) => need[g.key] > 0).length;
  return { wells, need, columns, tips: reagentsUsed + 8 * columns.length, byWell: Object.fromEntries(wells.map((w) => [w.well, w])) };
}

// A row-major grid of dots. dot(well) -> {c, title, cur}
function miniPlate(rows, cols, dot) {
  let h = `<div class="mini" style="grid-template-columns:repeat(${cols},1fr);max-width:${cols * 22}px">`;
  for (const r of rows) for (let c = 1; c <= cols; c++) {
    const w = r + c, d = dot(w) || {};
    h += `<i${d.cur ? ' class="cur"' : ""} style="${d.c ? `background:${d.c}` : ""}" title="${esc(d.title || w)}"></i>`;
  }
  return h + "</div>";
}
function deckGrid(slots, curSlot) {
  return `<div class="deck">${DECK_ROWS.flat().map((n) => {
    const s = slots[n];
    if (!s) return `<div class="slot"><span class="n">${n}</span>${n === 12 ? "trash" : ""}</div>`;
    return `<div class="slot used${String(curSlot) === String(n) ? " cur" : ""}"><span class="n">${n}</span><b title="${esc(s.title)}">${esc(s.title)}</b>${s.sub ? `<div>${s.sub}</div>` : ""}${s.body || ""}</div>`;
  }).join("")}</div>`;
}
const fill = (frac, color = "var(--accent)") => `color-mix(in srgb, ${color} ${Math.round(15 + 85 * Math.max(0, Math.min(1, frac)))}%, var(--surface))`;
const reagentLegend = () => `<div class="legend">${reagents().map((g) => `<span style="--c:${g.c}">${g.key} (reservoir ${g.res})</span>`).join("")}</div>`;

function setupFormulate(p) {
  const plan = formulationPlan(p.rows);
  const checks = [];
  if (!st.layout || st.layout.error || !st.layout.reagents?.some((r) => r.well)) {
    checks.push({ warn: true, t: `Couldn't read the reservoir wells from ${esc(O("protocol").value || "the protocol")}${st.layout?.error ? ` (${esc(st.layout.error)})` : st.layout ? " (it doesn't use the 48-well reservoir)" : ". If the web app was started before this feature, restart it"}. Check the protocol's PRECURSORS for where each reagent goes.` });
  }
  for (const g of reagents()) {
    const n = plan.need[g.key];
    if (!n) continue;
    checks.push(n > g.loaded
      ? { warn: true, t: `${g.key}: this batch needs ${fmtNum(n)} µL, more than the ${g.loaded} µL the protocol assumes is in reservoir ${g.res}.` }
      : { t: `${g.key}: load reservoir <b>${g.res}</b> (slot 7). This batch uses <b>${fmtNum(n)} µL</b> of the ${g.loaded} µL the protocol assumes.` });
  }
  const over = plan.wells.filter((w) => w.total > PLATE_WELL_CAP_UL);
  checks.push(over.length
    ? { warn: true, t: `${over.map((w) => `${w.well} gets ${fmtNum(w.total)} µL`).join(", ")}: more than the ${PLATE_WELL_CAP_UL} µL wells of the plate the protocol loads (opentrons_96_wellplate_200ul_pcr_full_skirt). Check your plate holds it.` }
    : { t: `Every source well stays within ${PLATE_WELL_CAP_UL} µL.` });
  const mism = plan.wells.filter((w) => w.mismatch);
  if (mism.length) checks.push({ warn: true, t: `Rows sharing source well ${mism.map((w) => w.well).join(", ")} have different volumes. The protocol uses the first row's volumes for each well.` });
  checks.push({ t: `Slot 8: an <b>empty</b> 96-well plate. Source wells: ${plan.wells.map((w) => `<b>${w.well}</b>`).join(", ")}.` });
  checks.push({ t: `Slot 1: 300 µL tips. Uses ~<b>${plan.tips}</b>: ${reagents().filter((g) => plan.need[g.key] > 0).length} single tips (H1 nozzle) for the transfers, then a full column of 8 per mixed column (${plan.columns.map((c) => `column ${c}`).join(", ")}).` });
  checks.push({ t: `Left mount: p300 multi-channel (GEN2).` });

  const slots = {
    1: { title: "300 µL tips", sub: `~${plan.tips} used` },
    7: { title: "48-well reservoir", body: miniPlate(ROWS48, 8, (w) => { const g = reagents().find((x) => x.res === w); return g && plan.need[g.key] ? { c: g.c, title: `${w}: ${g.key}, ${fmtNum(plan.need[g.key])} µL needed` } : null; }) },
    8: { title: "96-well plate (empty)", body: miniPlate(ROWS96, 12, (w) => { const s = plan.byWell[w]; return s ? { c: s.total > PLATE_WELL_CAP_UL ? "var(--bad)" : "var(--accent)", title: `${w}: ${reagents().map((g) => `${g.key} ${fmtNum(s[g.key])}`).join(" + ")} = ${fmtNum(s.total)} µL (${s.samples.join(", ")})` } : null; }) },
  };
  const steps = [
    ...reagents().filter((g) => plan.need[g.key] > 0).map((g) => `${g.key} from ${g.res} into ${plan.wells.filter((w) => w[g.key] > 0).map((w) => w.well).join(", ")} (one tip, fresh aspirate per well)`),
    `Mix ${plan.columns.map((c) => `column ${c}`).join(", ")}: 8 tips, ${mixCycles()} × ${MIX_UL} µL`,
  ];
  return `<p class="note">For the CSV loaded under Formulate (<b>${esc(st.csvName)}</b>). Hover a well for volumes.</p>
    ${deckGrid(slots)}${reagentLegend()}
    <ul class="checks">${checks.map((c) => `<li class="${c.warn ? "warn" : ""}"><span>${c.t}</span></li>`).join("")}</ul>
    <label class="field">What the robot will do</label>
    <ol style="margin:4px 0 0;padding-left:20px;font-size:13px">${steps.map((s) => `<li>${esc(s)}</li>`).join("")}</ol>`;
}
function setupDropCast() {
  const films = plannedFilms();
  const drop = st.layout?.drop_ul ?? null;
  const srcs = sourceWells();
  // Drops taken from each source well vs what the formulation put in it.
  const bySource = new Map();
  for (const f of films) bySource.set(f.source_well, [...(bySource.get(f.source_well) || []), f.film_well]);
  const checks = [];
  for (const [w, list] of bySource) {
    const r = srcs.get(w);
    const have = r ? r.vol_PbI2 + r.vol_MAI + r.vol_BAAc : null;
    const need = drop ? list.length * drop : null;
    checks.push(need && have !== null && need > have
      ? { warn: true, t: `Source <b>${w}</b>: ${list.length} drops × ${fmtNum(drop)} µL = ${fmtNum(need)} µL, more than the ${fmtNum(have)} µL formulated into it.` }
      : { t: `Source <b>${w}</b> → ${list.join(", ")}${need ? ` (${fmtNum(need)} µL of ~${fmtNum(have)} µL)` : ""}.` });
  }
  const maxTip = st.opts ? st.opts.max_tip_index : 96;
  const lastTip = films.length ? Math.max(...films.map((f) => f.tip)) : 0;
  checks.push(lastTip > maxTip
    ? { warn: true, t: `Tips run past the end of the 20 µL rack (tip ${lastTip} of ${maxTip}). Lower the tip offset.` }
    : { t: `Slot 2: 20 µL tips ${films.map((f) => tipWell(f.tip)).join(", ")} must be present (p20 multi-channel, right mount).` });
  const noTemp = st.batches.filter((b) => b.wells.length && batchTemp(b) === null).length;
  if (noTemp) checks.push({ warn: true, t: `${noTemp} batch${noTemp > 1 ? "es have" : " has"} no temperature yet.` });

  const slots = {
    2: { title: "20 µL tips", sub: `${films.length} used` },
    6: { title: "Film plate on hotplate", body: miniPlate("ABCD", 4, (w) => { const f = films.find((x) => x.film_well === w); return f ? { c: "var(--accent)", title: `${w}: batch ${f.batch + 1}, from ${f.source_well}` } : null; }) },
    8: { title: "Precursor plate (formulated)", body: miniPlate(ROWS96, 12, (w) => bySource.has(w) ? { c: "var(--accent)", title: `${w}: source for ${bySource.get(w).join(", ")}` } : srcs.has(w) ? { c: "var(--border)", title: `${w}: formulated, not used` } : null) },
  };
  // Step-by-step preview of what the run will do.
  const steps = [];
  let n = 0;
  st.batches.forEach((b, i) => {
    const bf = films.filter((f) => f.batch === i);
    if (!bf.length) return;
    steps.push(`<li class="gate-step"><b>Set the hotplate to ${batchTemp(b) === null ? "?" : fmtNum(batchTemp(b))} °C</b>, then confirm (batch ${i + 1})</li>`);
    for (const f of bf) {
      n++;
      steps.push(`<li>${n}. <b>${f.film_well}</b>: pick up tip ${tipWell(f.tip)} → aspirate ${drop ? `${fmtNum(drop)} µL` : "a drop"} from <b>${f.source_well}</b> → drop onto film ${f.film_well} → drop tip${O("pause").checked && n < films.length ? " → pause" : ""}</li>`);
    }
  });
  return `<p class="note">For the drop-cast planned under Drop-cast.${st.preview ? ` <a href="#" data-setup="form">Show the formulation check instead</a>` : ""}</p>${deckGrid(slots)}
    <ul class="checks">${checks.map((c) => `<li class="${c.warn ? "warn" : ""}"><span>${c.t}</span></li>`).join("")}</ul>
    <label class="field">What the robot will do (one OT-2 run per film, after you approve the deck photo)</label>
    <ul class="recent" style="max-height:none">${steps.join("")}</ul>`;
}
function renderSetup() {
  const formOk = st.preview && !st.preview.errors.length;
  const castOk = st.castPreview && plannedFilms().length;
  if (castOk && (st.setupFor === "cast" || !formOk)) return setupDropCast();
  if (formOk) return setupFormulate(st.preview) + (castOk ? `<p class="note"><a href="#" data-setup="cast">Show the drop-cast check instead</a></p>` : "");
  if (st.preview) return `<p class="note warn">Fix the errors in the batch CSV to see the setup check.</p>`;
  return `<p class="note">Load a batch CSV under Formulate, or plan a drop-cast, to check how the deck should be set up.</p>`;
}

// The plan for the run the robot is playing, if it's the run open below.
async function livePlan(prog) {
  const d = st.detail;
  if (!d || !d.live || d.live.run_id !== prog.run_id || !d.formulate || d.live.stage !== "formulating") return null;
  if (st.planFor !== d.folder) {
    st.planFor = d.folder; st.plan = null;
    try { st.plan = formulationPlan((await api(`/api/ot2/runs/${encodeURIComponent(d.folder)}/csv`)).rows); } catch (e) {}
  }
  return st.plan;
}
function renderLive(prog, runStatus, plan) {
  if (!prog) return `<p class="note">${robot()?.current_run ? "Waiting for the worker to read the run's steps…" : "The OT-2 has no run. Start one and this view follows it (updates every 2 s while it plays)."}</p>`;
  const cur = prog.current || {};
  const curWell = (slot, w) => String(cur.slot) === String(slot) && cur.well === w && LIVE_RUN.has(runStatus);
  const plate = (prog.wells || {});
  const lw = prog.labware || {};
  const slots = {};
  for (const [slot, l] of Object.entries(lw)) {
    const name = l.load_name || "";
    const vols = plate[slot] || {};
    let body = "";
    if (/96_tiprack|tiprack/.test(name)) body = `<div>${slot === String(cur.slot) && cur.well ? `tip ${esc(cur.well)}` : ""}</div>`;
    else if (/48/.test(name)) body = miniPlate(ROWS48, 8, (w) => {
      const g = reagents().find((x) => x.res === w);
      const used = -(vols[w] || 0);
      if (!g && !used) return curWell(slot, w) ? { cur: true } : null;
      return { c: g ? fill(1 - used / g.loaded, g.c) : "var(--accent)", cur: curWell(slot, w), title: `${w}${g ? ` ${g.key}` : ""}: ${fmtNum(used)} µL taken${g ? `, ~${fmtNum(g.loaded - used)} µL left of ${g.loaded}` : ""}` };
    });
    else if (/96|pcr|plate/.test(name)) body = miniPlate(ROWS96, 12, (w) => {
      const v = vols[w] || 0, target = plan && slot === "8" ? plan.byWell[w]?.total : null;
      if (!v && !target) return curWell(slot, w) ? { cur: true } : null;
      return { c: fill(target ? v / target : v > 0 ? 1 : 0), cur: curWell(slot, w), title: `${w}: ${fmtNum(v)} µL${target ? ` of ${fmtNum(target)}` : ""}` };
    });
    slots[slot] = { title: l.name || name, body };
  }
  let pct = null;
  if (plan) {
    const want = plan.wells.reduce((s, w) => s + w.total, 0);
    const got = plan.wells.reduce((s, w) => s + Math.min(w.total, Math.max(0, (plate["8"] || {})[w.well] || 0)), 0);
    pct = want ? Math.round((100 * got) / want) : null;
  }
  return `
    <div class="row">${badge(runStatus)}<span class="note" style="margin:0">${prog.commands_done} steps done · ${prog.tips_used} tips used${prog.tip_on ? " · tip on" : ""}${plan ? ` of ~${plan.tips}` : ""}</span></div>
    <div class="nowline">${LIVE_RUN.has(runStatus) ? "Now: " : "Last: "}${esc(cur.text || "–")}</div>
    ${prog.last_comment ? `<p class="note" style="margin:0">${esc(prog.last_comment)}</p>` : ""}
    ${pct !== null ? `<div class="row" style="margin-top:6px"><div class="bar" style="flex:1"><i style="width:${pct}%"></i></div><span class="mono" style="font-size:12px">${pct}% dispensed</span></div>` : ""}
    ${deckGrid(slots, LIVE_RUN.has(runStatus) ? cur.slot : null)}
    ${reagentLegend()}
    <label class="field">Recent steps</label>
    <ul class="recent">${[...(prog.recent || [])].reverse().map((s) => `<li>${esc(s.text)}</li>`).join("")}</ul>
    <p class="note">Volumes are what the robot was told to move (from its command log), not measured.</p>`;
}
async function renderDeck() {
  const r = robot();
  const prog = r && r.run_progress && r.current_run && r.run_progress.run_id === r.current_run.id ? r.run_progress : null;
  const runStatus = r?.current_run?.status;
  // Jump to the live view when a run starts playing, unless the user picked a view.
  if (!st.deckPinned && prog && LIVE_RUN.has(runStatus) && st.deckMode !== "live") setDeckMode("live", false);
  let html;
  if (st.deckMode === "live") html = renderLive(prog, runStatus, prog ? await livePlan(prog) : null);
  else html = renderSetup();
  if (html !== st.deckHtml) { st.deckHtml = html; O("deck").innerHTML = html; }
}
function setDeckMode(m, pinned = true) {
  st.deckMode = m;
  if (m === "setup" && pinned) loadLayout();
  if (pinned) st.deckPinned = true;
  O("deckMode").querySelectorAll("button").forEach((b) => b.setAttribute("aria-pressed", b.dataset.m === m));
  renderDeck();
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
  renderSources();
  updateControls();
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
  if (!prev || JSON.stringify(prev) !== JSON.stringify(d)) { renderDetail(); renderDeck(); }
}
const isLive = (d) => d.status === "running";
function photoUrl(d, name) { return `/api/ot2/runs/${encodeURIComponent(d.folder)}/photo/${name}?v=${encodeURIComponent(d.live?.photo === name ? d.stage : "x")}`; }

function renderDetail() {
  const d = st.detail; if (!d) return;
  const L = d.live || {}, req = d.request || {};
  const stage = isLive(d) ? d.stage : d.status;
  const films = L.films && L.films.length ? L.films : (req.films || []).map((f) => ({ ...f, status: isLive(d) ? "pending" : "not run" }));
  const batches = L.batches && L.batches.length ? L.batches
    : (req.batches || []).map((b, i) => ({ ...b, index: i, status: isLive(d) ? "pending" : "not run" }));
  const form = L.formulate || (req.formulate ? { status: isLive(d) ? "pending" : "not run", protocol: req.formulate_protocol } : null);
  let gate = "";
  if (isLive(d) && L.stage === "awaiting_approval" && L.photo) {
    const step = L.step;
    const heat = step !== "drop_cast" ? ""
      : batches.length ? `<p class="note">After you approve, you'll be asked to set the hotplate before each batch (${batches.map((b) => `${fmtNum(b.temperature_c)} °C`).join(", ")}).</p>`
      : req.hotcast_temperatures?.length ? `<p class="note warn">Hotplate should be at ${req.hotcast_temperatures.map(fmtNum).join(" / ")} °C.</p>` : "";
    gate = `<div class="gate">
      <h3>Check the deck before ${STEP_LABEL[step] || step}</h3>
      <a href="${photoUrl(d, L.photo)}" target="_blank" rel="noopener"><img class="photo" src="${photoUrl(d, L.photo)}" alt="OT-2 deck photo before ${esc(step)}"></a>
      <p class="note">${esc(CHECKLIST[step] || "")}</p>
      ${heat}
      <label class="check"><input type="checkbox" id="ot-deckOk"> <span>I checked the deck in this photo and it is ready.</span></label>
      <div class="row"><button class="primary" id="ot-approveBtn" disabled>Approve and play ${STEP_LABEL[step] || step}</button><button class="danger" id="ot-rejectBtn">Reject</button></div>
    </div>`;
  } else if (isLive(d) && L.stage === "set_temperature") {
    const b = batches.find((x) => x.status === "pending") || {};
    const t = fmtNum(L.target_temperature);
    gate = `<div class="gate">
      <h3>Set the deck hotplate to ${t} °C</h3>
      <p class="note">Batch ${(b.index ?? 0) + 1} of ${batches.length}: <b>${esc((b.wells || []).join(", "))}</b>. This app doesn't control the hotplate: set it by hand (slot 6) and wait until it reads ${t} °C. Nothing is drop-cast until you confirm.</p>
      <label class="check"><input type="checkbox" id="ot-tempOk"> <span>The hotplate reads ${t} °C.</span></label>
      <div class="row"><button class="primary" id="ot-tempBtn" disabled>Cast batch ${(b.index ?? 0) + 1}</button></div>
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

  const hasBatches = batches.length > 0;
  const filmRows = films.map((f, i) => `<tr>
    <td class="mono">${i + 1}</td><td><b>${esc(f.well)}</b></td><td>${esc(f.sample_id)}</td>
    ${hasBatches ? `<td class="mono">${f.batch != null ? `${f.batch + 1} · ${fmtNum(f.temperature_c ?? batches[f.batch]?.temperature_c)} °C` : ""}</td>` : ""}
    <td class="mono">${tipWell(f.tip_index)}</td>
    <td>${badge(f.status)}${f.error ? ` <span class="note bad">${esc(f.error)}</span>` : ""}</td>
    <td class="mono">${f.dropped_at ? fmtTime(f.dropped_at, true) : ""}</td><td class="mono">${f.ended_at ? fmtTime(f.ended_at, true) : ""}</td></tr>`).join("");
  const batchItems = batches.map((b) => `<li><span>Batch ${b.index + 1} · <b>${fmtNum(b.temperature_c)} °C</b></span><span style="color:var(--muted)">${esc((b.wells || []).join(", "))}</span><span class="spacer"></span>
    ${b.confirmed_at ? `<span class="mono" style="font-size:12px">set ${fmtTime(b.confirmed_at, true)}</span>` : ""}${badge(b.status)}</li>`).join("");

  O("detail").innerHTML = `
    <div class="detail-head">
      <div><h2 class="mono">${esc(d.folder)}</h2></div>
      <div class="row">${badge(stage)}${isLive(d) ? `<button class="danger" id="ot-stopBtn">Stop</button>` : ""}</div>
    </div>
    <div class="meta">
      ${d.created_at ? `<span>Started <b>${fmtTime(d.created_at)}</b></span>` : ""}
      <span>CSV <b>${esc(req.csv_name || "batch.csv")}</b></span>
      ${req.source_run ? `<span>Plate from <b class="mono">${esc(req.source_run)}</b></span>` : ""}
      ${req.drop_cast ? `<span>Order <b>${req.order === "plate" ? "plate" : "longest anneal first"}</b></span>` : ""}
      ${req.pause_between_films ? `<span><b>Pauses between films</b></span>` : ""}
      ${L.run_id && isLive(d) ? `<span>OT-2 run <b class="mono">${esc(L.run_id.slice(0, 8))}</b> ${badge(L.run_status)}</span>` : ""}
    </div>
    ${d.error ? `<p class="note bad">${esc(d.error)}</p>` : ""}
    ${gate}
    <ul class="steps">
      ${form ? `<li><b>Formulate</b><span style="color:var(--muted)">${esc(form.protocol || "")}</span><span class="spacer"></span>
        ${form.started_at ? `<span class="mono" style="font-size:12px">${fmtTime(form.started_at, true)}${form.ended_at ? " – " + fmtTime(form.ended_at, true) : ""}</span>` : ""}${badge(form.status)}</li>` : ""}
      ${req.drop_cast ? `<li><b>Drop-cast</b><span style="color:var(--muted)">${films.filter((f) => f.status === "cast").length}/${films.length} films</span></li>` : ""}
      ${batchItems}
    </ul>
    ${films.length ? `<div class="tablewrap"><table class="pts"><thead><tr><th>#</th><th>Film</th><th>Sample</th>${hasBatches ? "<th>Batch</th>" : ""}<th>Tip</th><th>Status</th><th>Dropped</th><th>Done</th></tr></thead><tbody>${filmRows}</tbody></table></div>
      <p class="note">"Dropped" is the TIMER_START marker, when the film's anneal clock starts.</p>` : ""}
    ${d.photos && d.photos.length ? `<div class="thumbs">${d.photos.map((p) => `<a href="/api/ot2/runs/${encodeURIComponent(d.folder)}/photo/${p}" target="_blank" rel="noopener"><img src="/api/ot2/runs/${encodeURIComponent(d.folder)}/photo/${p}" alt="">${esc(p.replace(".jpg", "").replace("preflight_", "deck before ").replace("_", "-"))}</a>`).join("")}</div>` : ""}`;

  const ok = O("deckOk"), approve = O("approveBtn"), reject = O("rejectBtn"), cont = O("continueBtn"), stop = O("stopBtn");
  const tempOk = O("tempOk"), tempBtn = O("tempBtn");
  if (ok) ok.onchange = () => { approve.disabled = !ok.checked; };
  if (approve) approve.onclick = () => signal("approve", { approved: true }, approve, "Approved. Playing…");
  if (reject) reject.onclick = async () => { if (await ask("Reject the deck photo? The run ends and nothing plays.", "Reject")) signal("approve", { approved: false }, reject, "Rejected."); };
  if (tempOk) tempOk.onchange = () => { tempBtn.disabled = !tempOk.checked; };
  if (tempBtn) tempBtn.onclick = () => signal("temperature_ready", undefined, tempBtn, "Hotplate confirmed. Casting the batch…");
  if (cont) cont.onclick = () => signal("continue", undefined, cont, "Continuing with the next film…");
  if (stop) stop.onclick = async () => {
    if (!(await ask("Stop this run? Any OT-2 run in progress is stopped immediately (mid-step), and no further films are cast.", "Stop"))) return;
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
    O("protocol").addEventListener("change", () => { updateControls(); loadLayout(); });
    O("formStartBtn").onclick = startFormulate;

    O("castSource").addEventListener("change", (e) => setSource(e.target.value));
    O("brush").addEventListener("change", (e) => { st.brush = e.target.value; });
    O("filmTable").addEventListener("change", (e) => {
      const w = e.target.dataset.src;
      if (!w) return;
      st.filmSource[w] = e.target.value;
      renderCast();
    });
    O("deckMode").querySelectorAll("button").forEach((b) => (b.onclick = () => setDeckMode(b.dataset.m)));
    O("deck").addEventListener("click", (e) => {
      const a = e.target.closest("[data-setup]");
      if (!a) return;
      e.preventDefault();
      st.setupFor = a.dataset.setup;
      renderDeck();
    });
    O("addBatchBtn").onclick = () => { st.batches.push({ temp: "", wells: [] }); st.active = st.batches.length - 1; renderCast(); };
    O("batches").addEventListener("click", (e) => {
      const del = e.target.closest("[data-del]");
      if (del) {
        st.batches.splice(+del.dataset.del, 1);
        st.active = Math.min(st.active, st.batches.length - 1);
        return renderCast();
      }
      const row = e.target.closest(".batch");
      if (row && +row.dataset.b !== st.active) { st.active = +row.dataset.b; renderBatches(); }
    });
    O("batches").addEventListener("input", (e) => {
      if (e.target.dataset.temp === undefined) return;
      st.batches[+e.target.dataset.temp].temp = e.target.value;
      renderPlateCast(); updateControls();
    });
    O("pause").addEventListener("change", updateControls);
    O("tipOffset").addEventListener("input", updateControls);
    O("order").querySelectorAll("button").forEach((b) => (b.onclick = () => setOrder(b.dataset.o)));
    O("castStartBtn").onclick = () => startDropCast().catch((e) => toast(`Could not start: ${e.message}`, "bad"));

    O("homeBtn").onclick = () => runAction(O("homeBtn"), "Homing OT-2", () => post("/api/ot2/action", { action: "home" }), "OT-2 homed.");
    O("lightsBtn").onclick = () => {
      const on = !(robot()?.lights);
      runAction(O("lightsBtn"), on ? "Lights on" : "Lights off", () => post("/api/ot2/action", { action: on ? "lights_on" : "lights_off" }), (r) => `OT-2 ${r}.`);
    };
    O("stopCurrentBtn").onclick = async () => {
      if (!(await ask("Stop the run the OT-2 is executing right now? It halts mid-step. Use the Stop button on a run below if it was started from this page.", "Stop"))) return;
      runAction(O("stopCurrentBtn"), "Stopping OT-2 run", () => post("/api/ot2/action", { action: "stop_current" }), (r) => `OT-2: ${r}.`);
    };
    O("runs").addEventListener("click", (e) => { const tr = e.target.closest("tr[data-f]"); if (tr) selectRun(tr.dataset.f); });
    setOrder("anneal_desc"); renderCast(); refreshRuns();
    try {
      st.opts = await api("/api/ot2/options");
      O("protocol").innerHTML = st.opts.formulate_protocols.map((p) => `<option ${p === st.opts.default_formulate_protocol ? "selected" : ""}>${esc(p)}</option>`).join("");
      O("tipOffset").max = st.opts.max_tip_index - 1;
      loadLayout();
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
