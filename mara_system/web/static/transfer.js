"use strict";
// Transfer tab: Dobot arm only.
(() => {
const T = (id) => document.getElementById("tr-" + id);
const LIVE = new Set(["running", "queued"]);
const MOVES = [
  { id: "deck_to_heater", from: "OT-2 deck", to: "external hot plate" },
  { id: "heater_to_deck", from: "External hot plate", to: "OT-2 deck" },
  { id: "heater_to_characterization", from: "External hot plate", to: "characterization plate" },
];
const MAX_DELAY_MIN = 24 * 60; // models.MAX_TRANSFER_DELAY_SECONDS
const WELLS = ["A1","A2","A3","A4","B1","B2","B3","B4","C1","C2","C3","C4","D1","D2","D3","D4"];

const st = { s: null, move: "deck_to_heater", selected: new Set(), picks: [], sampleIds: {}, keepOrder: false, timed: false, pickup: {}, current: null, detail: null, runs: [] };
const online = () => !!(st.s && st.s.workers && st.s.workers.dobot);
const dobot = () => (st.s && online() && st.s.dobot && !st.s.dobot.stale ? st.s.dobot : null);
const moveOf = (id) => MOVES.find((m) => m.id === id) || { from: id, to: "" };

function onStatus(s) {
  st.s = s;
  const g = dobot();
  if (!online()) {
    T("arm").innerHTML = "";
    T("armNote").textContent = "Dobot worker is offline. Start it with: uv run python -m mara_system.worker dobot";
  } else if (g) {
    const a = g.arm || {};
    const mode = a.mode ? `${esc(a.mode_label || "")} <span class="mono" style="color:var(--muted)">(${esc(a.mode)})</span>` : "–";
    const rows = [
      ["Address", esc(g.ip)],
      ["Mode", a.mode === "9" ? `<span style="color:var(--bad)">${mode}</span>` : mode],
      ["Errors", armErrors(a.error_id)],
      ["Pose", a.pose ? `<span class="mono">${a.pose.map((v) => v.toFixed(1)).join(", ")}</span>` : "–"],
      ["Doing", g.busy ? esc(g.busy) : "nothing"],
      ["Last", esc(g.last_action || "–")],
    ];
    T("arm").innerHTML = rows.map(([k, v]) => `<dt>${k}</dt><dd>${v}</dd>`).join("");
    T("armNote").innerHTML = (g.last_error ? `<span style="color:var(--bad)">${esc(g.last_error)}</span> ` : "") + (a.read_at ? `Read ${fmtTime(a.read_at, true)}.` : "");
  }
  updateControls();
}
// GetErrorID() reply, e.g. "0,{[[],[],[],[],[],[],[]]},GetErrorID();" (no errors).
function armErrors(raw) {
  if (!raw) return "–";
  const m = raw.match(/\{(.*)\}/);
  const body = m ? m[1] : raw;
  const codes = (body.match(/-?\d+/g) || []);
  return codes.length ? `<span style="color:var(--bad)">${esc(codes.join(", "))}</span>` : "none";
}
function chips() {
  const g = dobot();
  const out = [chip("Dobot worker", online() ? "online" : "offline", online() ? "ok" : "bad")];
  if (g) {
    const err = g.arm && g.arm.mode === "9";
    out.push(chip("Arm", g.busy ? "moving" : err ? "error" : (g.arm && g.arm.mode_label) || "unknown", g.busy ? "warn" : err ? "bad" : ""));
  }
  return out;
}

function setMove(id) {
  st.move = id;
  T("moves").querySelectorAll("button").forEach((b) => b.setAttribute("aria-pressed", b.dataset.m === id));
  updateControls();
}
function renderPlate() {
  renderWellPicker(T("plate"), WELLS, st.selected, {
    onChange: (w) => {
      if (st.selected.has(w)) st.picks.push(w); else st.picks = st.picks.filter((x) => x !== w);
      renderSamples();
    },
  });
  renderSamples();
}
// Pickup time in minutes for well w, or null if unset/invalid.
function pickupMin(w) {
  const v = st.pickup[w];
  if (v === undefined || v === null || String(v).trim() === "") return null;
  const n = Number(v);
  return isFinite(n) && n >= 0 && n <= MAX_DELAY_MIN ? n : null;
}
function baseOrder() {
  return st.keepOrder ? st.picks.filter((w) => st.selected.has(w)) : WELLS.filter((w) => st.selected.has(w));
}
function orderedWells() {
  const base = baseOrder();
  if (!st.timed) return base;
  // Same order the server uses: by time (stable), unset times last.
  const key = (w) => { const m = pickupMin(w); return m === null ? Infinity : m; };
  return base.slice().sort((a, b) => key(a) - key(b));
}
const fmtMin = (m) => (m === null ? "?" : `${+m.toFixed(2)} min`);
function renderSamples() {
  const sel = orderedWells();
  const numbered = st.keepOrder || st.timed;
  T("samplesBox").hidden = sel.length === 0;
  T("samples").innerHTML = sel.map((w, i) => `<tr><td>${numbered ? `${i + 1}. ` : ""}${w}</td>` +
    (st.timed ? `<td style="width:9em;white-space:nowrap"><input type="number" min="0" max="${MAX_DELAY_MIN}" step="0.5" data-t="${w}" value="${esc(st.pickup[w] ?? "")}" placeholder="min" style="width:5.5em" aria-label="Pickup time for ${w}, minutes after start"> min</td>` : "") +
    `<td><input type="text" data-w="${w}" placeholder="sample id (optional)" value="${esc(st.sampleIds[w] || "")}" aria-label="Sample id for ${w}"></td></tr>`).join("");
  updateControls();
}
function setTiming(timed) {
  st.timed = timed;
  T("timing").querySelectorAll("button").forEach((b) => b.setAttribute("aria-pressed", (b.dataset.t === "timed") === timed));
  T("fillBox").hidden = !timed;
  renderSamples();
}
function fillTimes() {
  const first = Number(T("fillFirst").value), step = Number(T("fillStep").value);
  if (!isFinite(first) || first < 0 || !isFinite(step) || step < 0) { toast("Enter minutes of 0 or more.", "bad"); return; }
  // Fill in plate/click order, ignoring existing times (sorting by them would reshuffle the order).
  baseOrder().forEach((w, i) => { st.pickup[w] = String(+(first + i * step).toFixed(2)); });
  renderSamples();
}
function setOrder(keep) {
  st.keepOrder = keep;
  T("order").querySelectorAll("button").forEach((b) => b.setAttribute("aria-pressed", (b.dataset.o === "click") === keep));
  renderSamples();
}

function updateControls() {
  const s = st.s || {}, g = dobot();
  const busy = !!(g && g.busy);
  ["statusBtn", "homeBtn", "clearBtn", "openBtn", "closeBtn"].forEach((id) => { T(id).disabled = !online() || busy; });
  const sel = orderedWells();
  const m = moveOf(st.move);
  const missing = st.timed ? sel.filter((w) => pickupMin(w) === null) : [];
  const films = `<b>${sel.length}</b> film${sel.length > 1 ? "s" : ""} from the ${esc(m.from.toLowerCase())} to the ${esc(m.to)}`;
  T("summary").innerHTML = !sel.length
    ? "Select the wells to move on the plate."
    : st.timed
    ? `Move ${films}, minutes after Start: ${sel.map((w) => `${w} at ${fmtMin(pickupMin(w))}`).join(" → ")}.`
    : `Move ${films}: ${sel.join(" → ")}.`;
  let why = "";
  if (!s.temporal) why = "Temporal server is not reachable.";
  else if (!online()) why = "Dobot worker is offline.";
  else if (!sel.length) why = "Select at least one well.";
  else if (missing.length) why = `Set a pickup time (0 to ${MAX_DELAY_MIN} min) for ${missing.join(", ")}.`;
  else if (g && g.arm && g.arm.mode === "9") why = "The arm is in an error state. Check it, then Clear alarm.";
  else if (busy) why = "The arm is busy; this will queue behind it.";
  T("startBtn").disabled = !!why && !why.startsWith("The arm is busy");
  T("startNote").textContent = why || "Each film: start position → pick up → safe transit → drop off → start position. Make sure every destination is empty.";
  T("startNote").className = "note" + (why && !why.startsWith("The arm is busy") ? " warn" : "");
}

async function start() {
  const wells = orderedWells();
  const sample_ids = {};
  wells.forEach((w) => { if (st.sampleIds[w]) sample_ids[w] = st.sampleIds[w]; });
  const m = moveOf(st.move);
  if (!wells.length) { toast("Select at least one well first.", "bad"); return; }
  const pickup_min = {};
  if (st.timed) {
    const missing = wells.filter((w) => pickupMin(w) === null);
    if (missing.length) { toast(`Set a pickup time for ${missing.join(", ")}.`, "bad"); return; }
    wells.forEach((w) => { pickup_min[w] = pickupMin(w); });
  }
  const plan = st.timed ? wells.map((w) => `${w} at ${fmtMin(pickup_min[w])}`).join("\n") : wells.join(", ");
  if (!(await ask(`Move ${wells.length} film(s) from the ${m.from.toLowerCase()} to the ${m.to}?${st.timed ? " Times are minutes after you click Start." : ""}\n\n${plan}\n\nCheck the arm's path and every destination are clear.`, "Start transfer"))) {
    toast("Transfer cancelled.");
    return;
  }
  T("startBtn").disabled = true;
  try {
    const r = await post("/api/transfer/runs", { move: st.move, wells, sample_ids, name: T("runName").value, keep_order: st.keepOrder, timed: st.timed, pickup_min });
    toast(`Started ${r.folder}`, "ok");
    selectRun(r.folder);
    refreshRuns();
  } catch (e) { toast(`Could not start: ${e.message}`, "bad"); }
  updateControls();
}

// ---------- runs ----------
async function refreshRuns() {
  try { st.runs = await api("/api/transfer/runs"); } catch (e) { return; }
  T("runsEmpty").hidden = st.runs.length > 0;
  const cur = st.runs.find((r) => r.folder === st.current);
  if (cur && st.detail && (cur.status !== st.detail.status || cur.done !== st.detail.done)) refreshDetail();
  T("runs").innerHTML = st.runs.map((r) => {
    const pct = r.total ? Math.round((100 * r.done) / r.total) : 0;
    return `<tr data-f="${esc(r.folder)}" class="${r.folder === st.current ? "sel" : ""}">
      <td class="mono">${esc(r.folder)}</td><td>${esc(r.move_label)}</td>
      <td><div class="row" style="flex-wrap:nowrap"><div class="bar" style="flex:1"><i style="width:${pct}%"></i></div><span class="mono" style="font-size:12px">${r.done}/${r.total ?? "?"}</span></div></td>
      <td>${badge(r.status)}</td></tr>`;
  }).join("");
}
function selectRun(folder) {
  if (st.current !== folder) { st.current = folder; st.detail = null; }
  T("runs").querySelectorAll("tr").forEach((tr) => tr.classList.toggle("sel", tr.dataset.f === folder));
  if (App.active === "transfer") App.setHash("transfer", folder);
  refreshDetail();
}
async function refreshDetail() {
  if (!st.current) return;
  const folder = st.current;
  let d;
  try { d = await api(`/api/transfer/runs/${encodeURIComponent(folder)}`); } catch (e) { return; }
  if (folder !== st.current) return;
  st.detail = d;
  renderDetail();
}
function renderDetail() {
  const d = st.detail; if (!d) return;
  const live = LIVE.has(d.status);
  const done = Object.fromEntries(d.moves.map((m) => [m.well, m]));
  const pct = d.total ? Math.round((100 * d.done) / d.total) : 0;
  const timed = !!(d.due_seconds && d.due_seconds.length);
  const now = Date.now();
  const rows = d.wells.map((w, i) => {
    const m = done[w];
    const cur = w === d.current_well && live;
    const status = m ? "done" : cur ? (d.phase === "waiting" ? "waiting" : "moving") : live || d.status === "queued" ? "pending" : "not run";
    let dueCell = "";
    if (timed) {
      const dueIso = d.due_times && d.due_times[i];
      if (m && (m.due_time || dueIso)) {
        dueCell = fmtTime(m.due_time || dueIso, true) + (m.late_seconds > 30 ? ` <span style="color:var(--bad)">(${fmtDur(m.late_seconds)} late)</span>` : "");
      } else if (dueIso && live) {
        const left = (new Date(dueIso).getTime() - now) / 1000;
        dueCell = `${fmtTime(dueIso, true)} <span style="color:var(--muted)">${left > 0 ? `in ${fmtDur(left)}` : "due now"}</span>`;
      } else dueCell = `+${fmtMin(d.due_seconds[i] / 60)}`;
    }
    return `<tr><td class="mono">${i + 1}</td><td><b>${esc(w)}</b></td><td>${esc(d.sample_ids[i] || "")}</td>${timed ? `<td class="mono">${dueCell}</td>` : ""}<td>${badge(status)}</td>
      <td class="mono">${m ? fmtTime(m.end_time, true) : ""}</td><td class="mono">${m ? fmtDur(m.duration_seconds) : ""}</td></tr>`;
  }).join("");
  T("detail").innerHTML = `
    <div class="detail-head">
      <div><h2 class="mono">${esc(d.folder)}</h2></div>
      <div class="row">${badge(d.status)}${live ? `<button class="danger" id="tr-stopBtn">Stop</button>` : ""}</div>
    </div>
    <div class="meta">
      <span>Move <b>${esc(d.move_label)}</b></span>
      <span>Films <b class="mono">${d.done}/${d.total ?? "?"}</b></span>
      ${d.start_time ? `<span>Started <b>${fmtTime(d.start_time)}</b></span>` : ""}
    </div>
    ${live ? `<div class="bar" style="margin-bottom:10px"><i style="width:${pct}%"></i></div>` : ""}
    ${d.status === "queued" ? `<p class="note">Waiting for the Dobot worker to pick this up…</p>` : ""}
    ${d.error ? `<p class="note bad">${esc(d.error)}</p>` : ""}
    <div class="tablewrap"><table class="pts"><thead><tr><th>#</th><th>Well</th><th>Sample</th>${timed ? "<th>Pick up at</th>" : ""}<th>Status</th><th>Done at</th><th>Took</th></tr></thead><tbody>${rows}</tbody></table></div>`;
  const stop = T("stopBtn");
  if (stop) stop.onclick = async () => {
    const msg = d.phase === "waiting"
      ? "Stop this run? The arm is waiting for the next film, so it stops now. Films not yet moved stay where they are."
      : "Stop after the current film? The film in the gripper finishes its move and the arm returns to its start position.";
    if (!(await ask(msg, "Stop"))) return;
    stop.disabled = true;
    try { await post(`/api/transfer/runs/${encodeURIComponent(d.folder)}/stop`); toast("Stopping after the current film…"); }
    catch (e) { toast(`Could not stop: ${e.message}`, "bad"); stop.disabled = false; }
  };
}

async function action(btn, name, label, ok, confirmMsg) {
  if (confirmMsg && !(await ask(confirmMsg))) return;
  runAction(btn, label, () => post("/api/transfer/action", { action: name }), ok);
}

App.register("transfer", {
  worker: "dobot",
  init() {
    T("moves").innerHTML = MOVES.map((m) => `<button data-m="${m.id}" aria-pressed="false">${esc(m.from)} → ${esc(m.to)}</button>`).join("");
    T("moves").querySelectorAll("button").forEach((b) => (b.onclick = () => setMove(b.dataset.m)));
    T("order").querySelectorAll("button").forEach((b) => (b.onclick = () => setOrder(b.dataset.o === "click")));
    T("allBtn").onclick = () => { WELLS.forEach((w) => { if (!st.selected.has(w)) { st.selected.add(w); st.picks.push(w); } }); renderPlate(); };
    T("noneBtn").onclick = () => { st.selected.clear(); st.picks = []; renderPlate(); };
    T("samples").addEventListener("input", (e) => {
      if (e.target.dataset.w) st.sampleIds[e.target.dataset.w] = e.target.value;
      if (e.target.dataset.t) { st.pickup[e.target.dataset.t] = e.target.value; updateControls(); }
    });
    // Re-sort the rows by time once a time field is left, not while typing.
    T("samples").addEventListener("change", (e) => { if (e.target.dataset.t) renderSamples(); });
    T("timing").querySelectorAll("button").forEach((b) => (b.onclick = () => setTiming(b.dataset.t === "timed")));
    T("fillBtn").onclick = fillTimes;
    T("startBtn").onclick = () => start().catch((e) => toast(`Could not start: ${e.message}`, "bad"));
    T("statusBtn").onclick = () => action(T("statusBtn"), "status", "Reading arm status", "Arm status updated.");
    T("homeBtn").onclick = () => action(T("homeBtn"), "home", "Moving arm to start position", "Arm at start position.",
      "Move the arm to its start position (joint move)? Check its path is clear.");
    T("clearBtn").onclick = () => action(T("clearBtn"), "clear_alarm", "Clearing alarm", "Alarm cleared and arm enabled.",
      "Clear the alarm and re-enable the arm? Check it didn't actually hit anything first.");
    T("openBtn").onclick = () => action(T("openBtn"), "gripper_open", "Opening gripper", "Gripper open.",
      "Open the gripper? If it is holding a film, the film will drop.");
    T("closeBtn").onclick = () => action(T("closeBtn"), "gripper_close", "Closing gripper", "Gripper closed.");
    T("runs").addEventListener("click", (e) => { const tr = e.target.closest("tr[data-f]"); if (tr) selectRun(tr.dataset.f); });
    setMove("deck_to_heater"); setOrder(false); setTiming(false); renderPlate(); refreshRuns();
  },
  onStatus, chips,
  openRun: selectRun,
  currentRun: () => st.current,
  onShow() { refreshRuns(); refreshDetail(); },
  tick(active) {
    if (!active) return;
    refreshRuns();
    if (st.detail && LIVE.has(st.detail.status)) refreshDetail();
  },
});
})();
