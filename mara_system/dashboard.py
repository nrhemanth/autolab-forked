"""Minimal web dashboard: upload a batch CSV, start a MaraBatchWorkflow run,
and approve/reject its deck-confirm gate from a browser instead of the
Temporal CLI/UI. Thin wrapper over the same Temporal client calls
batch_starter.py/batch_status.py already use -- start_workflow instead of
execute_workflow (so the HTTP request returns immediately instead of
blocking for the whole multi-hour run), plus signal("approve_run", ...) for
the gate.

Usage:
    uv run python -m mara_system.dashboard
Then open http://localhost:8001 . Requires the worker (mara_system.worker)
and a Temporal dev server already running, same as batch_starter.py.

protocol_path and the uploaded CSV are resolved on whatever machine the
*worker* runs on, not this process -- upload_and_snap_preflight (ot2/
activities.py) opens them locally from its own filesystem, same as
batch_starter.py already requires. This app saves the uploaded CSV to
MARA_UPLOAD_DIR (default "uploads/") next to wherever it's run, so it only
works out of the box when the dashboard and worker share a filesystem --
e.g. both running natively, or (see docker/dashboard.Dockerfile) the
container's UPLOAD_DIR bind-mounted to the same host directory the worker
sees. If the dashboard runs in a container but the worker runs natively
(the expected split, since the worker needs USB/serial access for live
hardware -- see docker/docker-compose.yml's comment), set
MARA_UPLOAD_DIR_FOR_WORKER to the host-side path of that same bind mount,
since the container's own view of the path (e.g. /app/uploads/x.csv) isn't
what the native worker process can open.
"""

from __future__ import annotations

import os
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

import uvicorn
from a2wsgi import WSGIMiddleware
from fastapi import FastAPI, Form, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from temporalio.client import Client

from planner.app import app as planner_app

from mara_system.models import all_wells
from mara_system.ot2.shared import BatchRunInput
from mara_system.ot2.timers import (
    anneal_heater_setpoint,
    build_sample_rows,
    heater_setpoint,
    hotcast_heater_setpoint,
    parse_timestamp,
    read_sample_data,
)
from mara_system.workflows import (
    CameraCaptureMultiWorkflow,
    CaptureBackgroundWorkflow,
    CharacterizeFilmGridWorkflow,
    ExternalHeaterActivateWorkflow,
    HeaterActivateWorkflow,
    MaraBatchWorkflow,
    OT2ActivateWorkflow,
    ParkGantryWorkflow,
    TransferAllFromExternalHeaterWorkflow,
    TransferAllToCharacterizationWorkflow,
    TransferAllToExternalHeaterWorkflow,
    TransferFilmWorkflow,
    TransferFromExternalHeaterWorkflow,
    TransferToCharacterizationWorkflow,
    TransferToExternalHeaterWorkflow,
    TwoStepSynthesisWorkflow,
    ZeroGantryWorkflow,
)

ORCHESTRATION_QUEUE = "mara-orchestration"

# MaraBatchWorkflow/PickupWorkflow only: how long PickupWorkflow itself waits
# after a human clicks "Characterize" (mark_characterize_ready) before grid
# PL characterization actually starts, mirrored here just to compute the
# "starts in ..." countdown shown after the click. Must match workflows.py's
# CHARACTERIZE_START_DELAY. TwoStepSynthesisWorkflow's own characterization
# wait (POST_ANNEAL_COOLDOWN) has no equivalent dashboard countdown -- its
# characterization-plate transfer is fully automated now
# (transfer_to_characterization), with no human click to count down from.
CHARACTERIZE_START_DELAY = timedelta(minutes=5)

STAGE_COLORS = {
    "pending": "#9aa1b2",
    "annealing": "#c98a1e",
    "queued": "#c98a1e",
    "transferring": "#1e8f82",
    "characterizing": "#c81e3a",
    "done": "#1e9e5a",
    "failed": "#b3261e",
    # TwoStepSynthesisWorkflow/TwoStepFilmWorkflow-only stages.
    "annealing_external": "#c98a1e",
    "cooling": "#7c5cbf",
    "awaiting_camera": "#3f6fae",
    # MaraBatchWorkflow/PickupWorkflow only.
    "awaiting_characterize_confirm": "#7c5cbf",
}

UPLOAD_DIR = Path(os.environ.get("MARA_UPLOAD_DIR", "uploads"))
# What to tell the workflow/worker the CSV's path is -- see module docstring.
# Defaults to UPLOAD_DIR itself (today's same-filesystem case).
UPLOAD_DIR_FOR_WORKER = Path(os.environ.get("MARA_UPLOAD_DIR_FOR_WORKER", UPLOAD_DIR))
DEFAULT_PROTOCOL_PATH = "mara_system/robot_protocols/protocols/"
# TwoStepSynthesisWorkflow uploads and plays these as two separate OT2 runs
# -- see its own docstring.
DEFAULT_FORMULATE_PROTOCOL_PATH = "mara_system/robot_protocols/protocols/synthesis/mara_formulate.py"
DEFAULT_DROP_CAST_PROTOCOL_PATH = "mara_system/robot_protocols/protocols/synthesis/mara_drop_cast.py"
DEFAULT_ROBOT_URL = os.environ.get("ROBOT_URL", "http://192.168.1.102:31950")


@asynccontextmanager
async def lifespan(app: FastAPI):
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    # Don't let a missing/unreachable Temporal server take down the whole
    # process at startup -- the planner tab (mounted below, no Temporal
    # involved) should stay usable even when Temporal isn't running yet.
    # Routes that actually need app.state.client already handle it being
    # unavailable via their own try/except around each Temporal call.
    try:
        app.state.client = await Client.connect(os.environ.get("TEMPORAL_ADDRESS", "localhost:7233"))
    except Exception as exc:
        print(f"WARNING: could not connect to Temporal, dashboard routes will fail until it's reachable: {exc}")
        app.state.client = None
    yield


app = FastAPI(title="Mara batch dashboard", lifespan=lifespan)

# The deck/labware planner (robot-planning-app, folded in under planner/) is a
# separate Flask app -- mounted here as a WSGI sub-app (via a2wsgi) so both
# tools run in one process on one port, with a shared nav bar (NAV, below)
# tying them together as tabs instead of two unrelated apps on two ports.
app.mount("/planner", WSGIMiddleware(planner_app), name="planner")

NAV = """
<nav class="top-nav">
  <a href="/">Dashboard</a>
  <a href="/planner/">Planner</a>
</nav>
"""

STYLE = """
body { font-family: system-ui, sans-serif; max-width: 760px; margin: 40px auto; padding: 0 16px; color: #1a1a1a; }
.top-nav { max-width: 760px; margin: 0 auto 24px; display: flex; gap: 16px; }
.top-nav a { padding: 6px 14px; border-radius: 999px; background: #eee; color: #1a1a1a; text-decoration: none; font-size: 0.9rem; }
.top-nav a:hover { background: #ddd; }
h1 { font-size: 1.3rem; }
label { display: block; margin-top: 12px; font-size: 0.9rem; color: #444; }
input[type=text], input[type=file], input[type=number] { width: 100%; padding: 6px; margin-top: 4px; box-sizing: border-box; }
button { margin-top: 16px; padding: 8px 16px; cursor: pointer; }
.stage { display: inline-block; padding: 2px 10px; border-radius: 999px; background: #eee; font-size: 0.85rem; }
table { border-collapse: collapse; width: 100%; margin-top: 12px; overflow-x: auto; display: block; }
td, th { text-align: left; padding: 4px 8px; border-bottom: 1px solid #eee; font-size: 0.9rem; white-space: nowrap; }
a { color: #2557a7; }

/* plate map -- design carried over from the earlier static mockup, adapted
   to this system's real 4x4 well grid (A1..D4, models.py::all_wells) */
.plate { display: grid; grid-template-columns: repeat(4, 1fr); gap: 8px; margin-top: 12px; }
.well {
  position: relative;
  border-radius: 8px;
  border: 1.5px solid var(--stage-color, #ccc);
  background: color-mix(in srgb, var(--stage-color, #ccc) 12%, white);
  padding: 8px;
  min-height: 76px;
  display: flex; flex-direction: column; gap: 2px; justify-content: center;
}
.well.empty { background: repeating-linear-gradient(135deg, #f5f5f5, #f5f5f5 4px, #fff 4px, #fff 8px); border-style: dashed; }
.well-id { font-weight: 700; font-size: 0.85rem; }
.well-sample { font-size: 0.75rem; color: #444; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.well-stage { font-size: 0.7rem; text-transform: uppercase; letter-spacing: 0.03em; color: #555; }
.well-timer { font-size: 0.75rem; font-weight: 600; color: var(--stage-color); font-variant-numeric: tabular-nums; }
.well.active-glow { box-shadow: 0 0 0 3px color-mix(in srgb, var(--stage-color) 45%, transparent); animation: well-pulse 1.8s ease-in-out infinite; }
@keyframes well-pulse {
  0%, 100% { box-shadow: 0 0 0 2px color-mix(in srgb, var(--stage-color) 35%, transparent); }
  50% { box-shadow: 0 0 0 4px color-mix(in srgb, var(--stage-color) 55%, transparent); }
}
@media (prefers-reduced-motion: reduce) { .well.active-glow { animation: none; } }
.legend { display: flex; flex-wrap: wrap; gap: 10px; margin-top: 10px; font-size: 0.8rem; color: #555; }
.legend-item { display: flex; align-items: center; gap: 5px; }
.legend-swatch { width: 10px; height: 10px; border-radius: 3px; }
img { max-width: 100%; border: 1px solid #ddd; margin-top: 8px; }
h2 { font-size: 1.05rem; margin-top: 28px; }
.manual-actions { display: flex; flex-wrap: wrap; gap: 16px; margin-top: 8px; }
.manual-actions form { flex: 1 1 200px; border: 1px solid #eee; border-radius: 8px; padding: 10px 12px; }
"""

WELL_OPTIONS = "".join(f'<option value="{w}">{w}</option>' for w in all_wells())


def _page(body: str) -> HTMLResponse:
    return HTMLResponse(f"<!doctype html><html><head><title>Mara batch runs</title>"
                         f"<style>{STYLE}</style></head><body>{NAV}{body}</body></html>")


def _fmt_clock(seconds: float) -> str:
    seconds = max(0, int(seconds))
    return f"{seconds // 60:02d}:{seconds % 60:02d}"


async def _sample_states(client: Client, run_id: str) -> list[dict]:
    """One entry per sample_id -- its well, current stage, anneal countdown
    (while annealing), characterize-start countdown (once the "Characterize"
    button's been clicked -- see characterize_start_remaining_seconds below),
    and PL peak data (once characterized). Base data (well, anneal_min,
    whether/when its TIMER_START marker fired) comes from
    MaraBatchWorkflow.samples(); once a sample's timer has fired, its
    PickupWorkflow child (queried by well, same pattern batch_status.py
    already uses) fills in the transfer/characterize detail once that child
    workflow actually exists (it doesn't until the anneal window elapses)."""
    handle = client.get_workflow_handle(run_id)
    try:
        samples = await handle.query("samples")
    except Exception:
        return []

    now = datetime.now(timezone.utc)
    states = []
    for s in samples:
        state = {
            "sample_id": s["sample_id"],
            "well": s["well"],
            "stage": "pending",
            "remaining_seconds": None,
            "characterize_start_remaining_seconds": None,
            "peak_wavelength_nm": None,
            "peak_intensity": None,
        }
        if s["fired_at"] is not None:
            anneal_end = parse_timestamp(s["fired_at"]) + timedelta(minutes=s["anneal_min"])
            state["stage"] = "annealing"
            state["remaining_seconds"] = max(0.0, (anneal_end - now).total_seconds())

            pickup_handle = client.get_workflow_handle(f"pickup-{s['well']}-{run_id}")
            try:
                film_state = await pickup_handle.query("status")
            except Exception:
                film_state = None  # child hasn't started yet -- still annealing
            if film_state is not None:
                state["stage"] = film_state.get("status") or "annealing"
                state["peak_wavelength_nm"] = film_state.get("peak_wavelength_nm")
                state["peak_intensity"] = film_state.get("peak_intensity")
                if state["stage"] == "awaiting_characterize_confirm":
                    confirmed_at = (film_state.get("timings") or {}).get("characterize_confirmed_at")
                    if confirmed_at is not None:
                        starts_at = parse_timestamp(confirmed_at) + CHARACTERIZE_START_DELAY
                        state["characterize_start_remaining_seconds"] = max(0.0, (starts_at - now).total_seconds())

        states.append(state)
    return states


def _render_samples(run_id: str, states: list[dict]) -> str:
    by_well = {s["well"]: s for s in states}
    cells = []
    for row in "ABCD":
        for col in range(1, 5):
            well = f"{row}{col}"
            s = by_well.get(well)
            if s is None:
                cells.append('<div class="well empty"></div>')
                continue
            color = STAGE_COLORS.get(s["stage"], "#999")
            glow = " active-glow" if s["stage"] in ("transferring", "characterizing") else ""
            if s["stage"] == "annealing" and s["remaining_seconds"] is not None:
                timer = f'<div class="well-timer">{_fmt_clock(s["remaining_seconds"])}</div>'
            elif s["stage"] == "awaiting_characterize_confirm" and s["characterize_start_remaining_seconds"] is not None:
                timer = f'<div class="well-timer">starts in {_fmt_clock(s["characterize_start_remaining_seconds"])}</div>'
            else:
                timer = ""
            cells.append(f"""<div class="well{glow}" style="--stage-color:{color}">
<div class="well-id">{well}</div>
<div class="well-sample">{s["sample_id"]}</div>
<div class="well-stage">{s["stage"]}</div>
{timer}</div>""")

    legend_stages = [
        "pending", "annealing", "transferring", "awaiting_characterize_confirm",
        "characterizing", "awaiting_camera", "done", "failed",
    ]
    legend = "".join(
        f'<span class="legend-item"><span class="legend-swatch" style="background:{STAGE_COLORS.get(stage, "#999")}"></span>{stage}</span>'
        for stage in legend_stages
    )

    def _action_cell(s: dict) -> str:
        if s["stage"] != "awaiting_characterize_confirm":
            return "-"
        remaining = s["characterize_start_remaining_seconds"]
        if remaining is not None:
            return f'<span class="stage">starts in {_fmt_clock(remaining)}</span>'
        return (
            f'<form method="post" action="/runs/{run_id}/{s["well"]}/mark-characterize">'
            f'<button>Characterize</button></form>'
        )

    table_rows = "".join(
        f"""<tr>
<td>{s["sample_id"]}</td><td>{s["well"]}</td>
<td><span class="stage" style="background:{STAGE_COLORS.get(s["stage"], "#999")}33">{s["stage"]}</span></td>
<td>{_fmt_clock(s["remaining_seconds"]) if s["remaining_seconds"] is not None else "-"}</td>
<td>{f"{s['peak_wavelength_nm']:.1f}" if s["peak_wavelength_nm"] is not None else "-"}</td>
<td>{f"{s['peak_intensity']:.1f}" if s["peak_intensity"] is not None else "-"}</td>
<td>{_action_cell(s)}</td>
</tr>"""
        for s in sorted(states, key=lambda s: s["sample_id"])
    )

    return f"""
<h1>Samples</h1>
<div class="plate">{"".join(cells)}</div>
<div class="legend">{legend}</div>
<table>
<tr><th>Sample ID</th><th>Well</th><th>Stage</th><th>Anneal left</th><th>Peak (nm)</th><th>Peak (int)</th><th>Action</th></tr>
{table_rows}
</table>
"""


async def _twostep_sample_states(client: Client, run_id: str) -> list[dict]:
    """One entry per sample_id for a TwoStepSynthesisWorkflow run -- its
    well, current stage, external-heater anneal countdown (while annealing),
    and PL peak data (once characterized). Base data (well, anneal_min, when
    its external-heater transfer finished) comes from
    TwoStepSynthesisWorkflow.samples(); once that transfer is done, its
    TwoStepFilmWorkflow child (queried by well, "twostep-{well}-{run_id}" --
    the same id pattern the workflow itself uses) fills in the rest."""
    handle = client.get_workflow_handle(run_id)
    try:
        samples = await handle.query("samples")
    except Exception:
        return []

    now = datetime.now(timezone.utc)
    states = []
    for s in samples:
        state = {
            "sample_id": s["sample_id"],
            "well": s["well"],
            "stage": "pending",
            "remaining_seconds": None,
            "peak_wavelength_nm": None,
            "peak_intensity": None,
        }
        if s["ext_transfer_end"] is not None:
            state["stage"] = "annealing_external"
            anneal_deadline = parse_timestamp(s["ext_transfer_end"]) + timedelta(minutes=s["anneal_min"])
            state["remaining_seconds"] = max(0.0, (anneal_deadline - now).total_seconds())

            child_handle = client.get_workflow_handle(f"twostep-{s['well']}-{run_id}")
            try:
                film_state = await child_handle.query("status")
            except Exception:
                film_state = None  # child hasn't started yet -- transfer just finished
            if film_state is not None:
                state["stage"] = film_state.get("status") or state["stage"]
                state["peak_wavelength_nm"] = film_state.get("peak_wavelength_nm")
                state["peak_intensity"] = film_state.get("peak_intensity")

        states.append(state)
    return states


def _render_twostep_samples(run_id: str, states: list[dict]) -> str:
    by_well = {s["well"]: s for s in states}
    cells = []
    for row in "ABCD":
        for col in range(1, 5):
            well = f"{row}{col}"
            s = by_well.get(well)
            if s is None:
                cells.append('<div class="well empty"></div>')
                continue
            color = STAGE_COLORS.get(s["stage"], "#999")
            glow = " active-glow" if s["stage"] in ("transferring", "characterizing") else ""
            if s["stage"] == "annealing_external" and s["remaining_seconds"] is not None:
                timer = f'<div class="well-timer">{_fmt_clock(s["remaining_seconds"])}</div>'
            else:
                timer = ""
            cells.append(f"""<div class="well{glow}" style="--stage-color:{color}">
<div class="well-id">{well}</div>
<div class="well-sample">{s["sample_id"]}</div>
<div class="well-stage">{s["stage"]}</div>
{timer}</div>""")

    legend_stages = [
        "pending", "annealing_external", "transferring", "cooling",
        "characterizing", "awaiting_camera", "done", "failed",
    ]
    legend = "".join(
        f'<span class="legend-item"><span class="legend-swatch" style="background:{STAGE_COLORS.get(stage, "#999")}"></span>{stage}</span>'
        for stage in legend_stages
    )

    table_rows = "".join(
        f"""<tr>
<td>{s["sample_id"]}</td><td>{s["well"]}</td>
<td><span class="stage" style="background:{STAGE_COLORS.get(s["stage"], "#999")}33">{s["stage"]}</span></td>
<td>{_fmt_clock(s["remaining_seconds"]) if s["remaining_seconds"] is not None else "-"}</td>
<td>{f"{s['peak_wavelength_nm']:.1f}" if s["peak_wavelength_nm"] is not None else "-"}</td>
<td>{f"{s['peak_intensity']:.1f}" if s["peak_intensity"] is not None else "-"}</td>
</tr>"""
        for s in sorted(states, key=lambda s: s["sample_id"])
    )

    return f"""
<h1>Samples</h1>
<div class="plate">{"".join(cells)}</div>
<div class="legend">{legend}</div>
<table>
<tr><th>Sample ID</th><th>Well</th><th>Stage</th><th>Anneal left</th><th>Peak (nm)</th><th>Peak (int)</th></tr>
{table_rows}
</table>
"""


@app.get("/", response_class=HTMLResponse)
async def index() -> HTMLResponse:
    client: Client = app.state.client
    if client is None:
        return _page("<h1>Mara batch dashboard</h1>"
                      "<p>Not connected to Temporal (is <code>temporal server start-dev</code> "
                      "or the Docker stack running?). The Planner tab above works independently.</p>")
    rows = []
    async for run in client.list_workflows(query="WorkflowType='MaraBatchWorkflow'"):
        status = run.status.name if run.status else "unknown"
        rows.append(f'<tr><td><a href="/runs/{run.id}">{run.id}</a></td><td>{status}</td></tr>')
    runs_table = (
        "<table><tr><th>Run</th><th>Status</th></tr>" + "".join(rows) + "</table>"
        if rows
        else "<p>No runs yet.</p>"
    )

    twostep_rows = []
    async for run in client.list_workflows(query="WorkflowType='TwoStepSynthesisWorkflow'"):
        status = run.status.name if run.status else "unknown"
        twostep_rows.append(f'<tr><td><a href="/twostep/runs/{run.id}">{run.id}</a></td><td>{status}</td></tr>')
    twostep_runs_table = (
        "<table><tr><th>Run</th><th>Status</th></tr>" + "".join(twostep_rows) + "</table>"
        if twostep_rows
        else "<p>No runs yet.</p>"
    )

    return _page(f"""
<h1>Start a batch run</h1>
<p>The hotplate is activated automatically from the CSV's shared <code>temperature</code>
column -- the run won't upload/play until it's actually reached that temperature.</p>
<form method="post" action="/runs" enctype="multipart/form-data">
  <label>Batch CSV<input type="file" name="csv_file" accept=".csv" required></label>
  <label>Protocol path (on the worker's machine)
    <input type="text" name="protocol_path" value="{DEFAULT_PROTOCOL_PATH}" required></label>
  <label>Robot URL
    <input type="text" name="robot_url" value="{DEFAULT_ROBOT_URL}" required></label>
  <button type="submit">Start run</button>
</form>
<h1>Recent runs</h1>
{runs_table}

<h1>Start a two-step synthesis run</h1>
<p>Uploads and plays two separate OT2 runs -- mara_formulate.py to fill/mix the
precursor plate, then mara_drop_cast.py to hot drop-cast off it -- each with
its own deck-confirm photo, and anneals every film on a separate external
heater instead of in place -- see workflows.py's TwoStepSynthesisWorkflow
docstring. The external heater is the same physical "{{well}}_external" Dobot
position transfer_film already uses.</p>
<form method="post" action="/twostep/runs" enctype="multipart/form-data">
  <label>Batch CSV<input type="file" name="csv_file" accept=".csv" required></label>
  <label>Formulate protocol path (on the worker's machine)
    <input type="text" name="protocol_path" value="{DEFAULT_FORMULATE_PROTOCOL_PATH}" required></label>
  <label>Drop-cast protocol path (on the worker's machine)
    <input type="text" name="drop_cast_protocol_path" value="{DEFAULT_DROP_CAST_PROTOCOL_PATH}" required></label>
  <label>Robot URL
    <input type="text" name="robot_url" value="{DEFAULT_ROBOT_URL}" required></label>
  <button type="submit">Start run</button>
</form>
<h1>Recent two-step synthesis runs</h1>
{twostep_runs_table}

<h1>Manual robot controls</h1>
<h2>Activate OT2 protocol</h2>
<p>Uploads a protocol + batch CSV and plays it directly, with the same deck-confirm
photo gate as a batch run -- but without per-well anneal timer tracking or
PickupWorkflow children.</p>
<form method="post" action="/ot2/activate" enctype="multipart/form-data">
  <label>Batch CSV<input type="file" name="csv_file" accept=".csv" required></label>
  <label>Protocol path (on the worker's machine)
    <input type="text" name="protocol_path" value="{DEFAULT_PROTOCOL_PATH}" required></label>
  <label>Robot URL
    <input type="text" name="robot_url" value="{DEFAULT_ROBOT_URL}" required></label>
  <button type="submit">Activate OT2</button>
</form>

<h2>Zero gantry</h2>
<p><strong>Push the gantry by hand to its true hard-stop corner first</strong> --
probe fully left, plate fully away from the motor -- before clicking this. It does
no motion itself, just tells the firmware "position 0 is here." Every worker restart
resets the Arduino's internal position tracking (a fresh serial connection resets it),
so this needs to be redone once per worker session, as part of calibration before
starting a run -- nothing else here refuses to run live for lack of it anymore.</p>
<form method="post" action="/manual/zero-gantry">
  <button type="submit">Zero gantry</button>
</form>

<h2>Park gantry</h2>
<p>Moves the gantry clear (same two-step sequence a danger-well Dobot transfer
uses to park first) without an actual transfer attached -- e.g. before reaching
into the rig by hand.</p>
<form method="post" action="/manual/park-gantry">
  <button type="submit">Park gantry</button>
</form>

<h2>Manual heater setup</h2>
<p>Sets the internal/deck IKA hotplate's setpoint, starts heating, and waits until it
actually reaches that temperature -- independent of any batch run, e.g. for preheating
the plate ahead of time.</p>
<form method="post" action="/manual/heater">
  <label>Target temperature (C)
    <input type="number" name="celsius" step="0.1" min="0" placeholder="e.g. 150" required></label>
  <button type="submit">Activate heater</button>
</form>

<h2>Manual external heater setup</h2>
<p>Same as above, but for the separate external annealing IKA hotplate
TwoStepSynthesisWorkflow uses -- its own physical device on its own serial port,
independent of any batch run, e.g. for preheating it ahead of time.</p>
<form method="post" action="/manual/heater-external">
  <label>Target temperature (C)
    <input type="number" name="celsius" step="0.1" min="0" placeholder="e.g. 150" required></label>
  <button type="submit">Activate external heater</button>
</form>

<h2>Ocean HDX calibration</h2>
<p>Cap the probe / block excitation on the bench <strong>before</strong> clicking this --
it captures the dark/background spectrum every PL characterization is corrected
against. Required at least once before "Characterize PL" will run live.</p>
<form method="post" action="/manual/capture-background">
  <button type="submit">Capture background</button>
</form>

<h2>Manual well actions</h2>
<div class="manual-actions">
  <form method="post" action="/manual/transfer">
    <label>Well<select name="well">{WELL_OPTIONS}</select></label>
    <button type="submit">Transfer film</button>
  </form>
  <form method="post" action="/manual/transfer-ext">
    <label>Well<select name="well">{WELL_OPTIONS}</select></label>
    <button type="submit">Transfer to external heater</button>
  </form>
  <form method="post" action="/manual/transfer-from-ext">
    <label>Well<select name="well">{WELL_OPTIONS}</select></label>
    <button type="submit">Transfer from external heater</button>
  </form>
  <form method="post" action="/manual/transfer-char">
    <label>Well<select name="well">{WELL_OPTIONS}</select></label>
    <button type="submit">Transfer to characterization plate</button>
  </form>
  <form method="post" action="/manual/transfer-all-ext">
    <p>Tests every well A1-D4 in order, deck -> external heater. Stops at the
    first failure rather than continuing through the rest -- watch it closely.</p>
    <button type="submit">Test all: inline -&gt; external</button>
  </form>
  <form method="post" action="/manual/transfer-all-from-ext">
    <p>Tests every well A1-D4 in order, external heater -> internal hotplate.
    Stops at the first failure rather than continuing through the rest -- watch it closely.</p>
    <button type="submit">Test all: external -&gt; internal</button>
  </form>
  <form method="post" action="/manual/transfer-all-char">
    <p>Tests every well A1-D4 in order, external heater -> characterization plate.
    Stops at the first failure rather than continuing through the rest -- watch it closely.</p>
    <button type="submit">Test all: external -&gt; characterization</button>
  </form>
  <form method="post" action="/manual/characterize">
    <label>Wells (ctrl/cmd-click for multiple -- scanned in order, e.g. A1 then A2)
      <select name="wells" multiple size="8">{WELL_OPTIONS}</select></label>
    <label>Sample ID (optional -- names the saved files "well-sampleID_point.csv")
      <input type="text" name="sample_id" placeholder="e.g. FUXIIW"></label>
    <button type="submit">Characterize PL (9-point grid)</button>
  </form>
  <form method="post" action="/manual/camera">
    <label>Wells (ctrl/cmd-click for multiple -- photographed in order, e.g. A1 then A2)
      <select name="wells" multiple size="8">{WELL_OPTIONS}</select></label>
    <label>Sample ID (optional -- names the saved files "well-sampleID.jpg")
      <input type="text" name="sample_id" placeholder="e.g. FUXIIW"></label>
    <button type="submit">Characterize camera</button>
  </form>
</div>
""")


@app.post("/runs")
async def create_run(
    csv_file: UploadFile,
    protocol_path: str = Form(...),
    robot_url: str = Form(...),
):
    run_id = f"mara-batch-{uuid.uuid4().hex[:8]}"
    filename = f"{run_id}.csv"
    csv_path = UPLOAD_DIR / filename  # where THIS process reads/writes it
    csv_path.write_bytes(await csv_file.read())

    rows = read_sample_data(csv_path)
    samples = build_sample_rows(rows)
    try:
        heater_celsius = heater_setpoint(rows)  # fail fast, before touching Temporal at all
    except ValueError as exc:
        return _page(f"<h1>Start a batch run</h1><p>{exc}</p><p><a href=\"/\">&larr; back</a></p>")
    batch_input = BatchRunInput(
        robot_url=robot_url,
        protocol_path=protocol_path,
        samples_csv_path=str(UPLOAD_DIR_FOR_WORKER / filename),  # what the worker should open
        samples=samples,
        heater_celsius=heater_celsius,
    )

    client: Client = app.state.client
    await client.start_workflow(
        MaraBatchWorkflow.run,
        batch_input,
        id=run_id,
        task_queue=ORCHESTRATION_QUEUE,
    )
    return RedirectResponse(f"/runs/{run_id}", status_code=303)


@app.get("/runs/{run_id}", response_class=HTMLResponse)
async def run_status(run_id: str) -> HTMLResponse:
    client: Client = app.state.client
    handle = client.get_workflow_handle(run_id)
    try:
        status = await handle.query("status")
    except Exception as exc:
        return _page(f"<h1>{run_id}</h1><p>Not queryable yet ({exc}). This page refreshes automatically.</p>"
                      '<script>setTimeout(() => location.reload(), 5000)</script>')

    stage = status.get("stage", "unknown")
    body = f'<h1>{run_id}</h1><p>Stage: <span class="stage">{stage}</span></p>'
    body += f"""
<h2>Ocean HDX calibration</h2>
<p>Cap the probe / block excitation on the bench <strong>before</strong> clicking this --
it captures the dark/background spectrum every PL characterization is corrected
against. Required at least once before PL characterization will run live.</p>
<form method="post" action="/runs/{run_id}/capture-background"><button>Capture background</button></form>
"""

    if stage == "awaiting_approval":
        body += f"""
<img src="/runs/{run_id}/preflight.jpg" alt="deck photo">
<p>Check the deck photo above against the protocol's expected initial state, then:</p>
<form method="post" action="/runs/{run_id}/approve" style="display:inline"><button>Approve</button></form>
<form method="post" action="/runs/{run_id}/reject" style="display:inline"><button>Reject</button></form>
"""
    elif stage == "awaiting_lights":
        body += f"""
<p>Every well's PL read is done. <strong>Turn the light on</strong>, then:</p>
<form method="post" action="/runs/{run_id}/lights-on"><button>Confirm lights on</button></form>
"""
    else:
        body += '<p><a href="/">&larr; back</a></p>'

    sample_states = await _sample_states(client, run_id)
    if sample_states:
        body += _render_samples(run_id, sample_states)

    if stage not in ("awaiting_approval", "awaiting_lights", "done"):
        body += '<script>setTimeout(() => location.reload(), 5000)</script>'

    return _page(body)


@app.get("/runs/{run_id}/preflight.jpg")
async def preflight_image(run_id: str):
    client: Client = app.state.client
    handle = client.get_workflow_handle(run_id)
    status = await handle.query("status")
    image_path = status.get("image_path")
    if not image_path or not Path(image_path).is_file():
        return HTMLResponse("No deck photo available yet.", status_code=404)
    return FileResponse(image_path)


async def _send_approval(run_id: str, approved: bool, status_path: str = "/runs"):
    client: Client = app.state.client
    try:
        await client.get_workflow_handle(run_id).signal("approve_run", approved)
    except Exception as exc:
        # Most likely the run already finished (someone clicked twice, or it
        # failed/was rejected elsewhere) -- signaling a completed workflow is
        # a Temporal-side error, not a bug here, so show it instead of 500ing.
        return _page(f'<h1>{run_id}</h1><p>Could not send approval: {exc}</p>'
                     f'<p><a href="{status_path}/{run_id}">&larr; back</a></p>')
    return RedirectResponse(f"{status_path}/{run_id}", status_code=303)


@app.post("/runs/{run_id}/approve")
async def approve(run_id: str):
    return await _send_approval(run_id, True)


@app.post("/runs/{run_id}/reject")
async def reject(run_id: str):
    return await _send_approval(run_id, False)


async def _capture_background_for_run(run_id: str, status_path: str = "/runs"):
    """Same CaptureBackgroundWorkflow the dashboard's standalone "Ocean HDX
    calibration" control (the index page's global button) runs -- this is
    just the per-run version, redirecting back to the run's own status page
    afterward instead of the index, so an operator doesn't have to leave the
    run they're watching to (re-)capture a background mid-run."""
    client: Client = app.state.client
    background_run_id = f"manual-capture-background-{uuid.uuid4().hex[:8]}"
    try:
        await client.execute_workflow(
            CaptureBackgroundWorkflow.run,
            id=background_run_id,
            task_queue=ORCHESTRATION_QUEUE,
        )
    except Exception as exc:
        return _page(f'<h1>{run_id}</h1><p>Capture background failed: {exc}</p>'
                     f'<p><a href="{status_path}/{run_id}">&larr; back</a></p>')
    return RedirectResponse(f"{status_path}/{run_id}", status_code=303)


@app.post("/runs/{run_id}/capture-background")
async def capture_background_for_run(run_id: str):
    return await _capture_background_for_run(run_id)


@app.post("/runs/{run_id}/lights-on")
async def lights_on(run_id: str):
    """Only click this once the light is actually physically on -- see
    MaraBatchWorkflow's confirm_lights_on signal docstring. Every well's
    camera_capture activity runs right after this fires."""
    client: Client = app.state.client
    try:
        await client.get_workflow_handle(run_id).signal("confirm_lights_on")
    except Exception as exc:
        return _page(f'<h1>{run_id}</h1><p>Could not send signal: {exc}</p>'
                     f'<p><a href="/runs/{run_id}">&larr; back</a></p>')
    return RedirectResponse(f"/runs/{run_id}", status_code=303)


@app.post("/runs/{run_id}/{well}/mark-characterize")
async def mark_characterize(run_id: str, well: str):
    """Only click this once the film has actually been confirmed prepared
    on the characterization plate -- see PickupWorkflow's
    mark_characterize_ready signal docstring. Grid PL characterization
    starts CHARACTERIZE_START_DELAY after this fires."""
    if well not in all_wells():
        return HTMLResponse("Unknown well.", status_code=400)
    client: Client = app.state.client
    try:
        await client.get_workflow_handle(f"pickup-{well}-{run_id}").signal("mark_characterize_ready")
    except Exception as exc:
        return _page(f'<h1>{run_id}</h1><p>Could not send signal for {well}: {exc}</p>'
                     f'<p><a href="/runs/{run_id}">&larr; back</a></p>')
    return RedirectResponse(f"/runs/{run_id}", status_code=303)


@app.post("/twostep/runs")
async def create_twostep_run(
    csv_file: UploadFile,
    protocol_path: str = Form(...),
    drop_cast_protocol_path: str = Form(...),
    robot_url: str = Form(...),
):
    run_id = f"mara-twostep-{uuid.uuid4().hex[:8]}"
    filename = f"{run_id}.csv"
    csv_path = UPLOAD_DIR / filename  # where THIS process reads/writes it
    csv_path.write_bytes(await csv_file.read())

    rows = read_sample_data(csv_path)
    samples = build_sample_rows(rows)
    try:
        # Two independent setpoints -- hotcast_temperature (internal/deck
        # hotplate) and anneal_temperature (external anneal hotplate) --
        # unlike /runs' single-hotplate heater_setpoint above.
        hotcast_celsius = hotcast_heater_setpoint(rows)
        anneal_celsius = anneal_heater_setpoint(rows)
    except ValueError as exc:
        return _page(f"<h1>Start a two-step synthesis run</h1><p>{exc}</p><p><a href=\"/\">&larr; back</a></p>")
    batch_input = BatchRunInput(
        robot_url=robot_url,
        protocol_path=protocol_path,
        samples_csv_path=str(UPLOAD_DIR_FOR_WORKER / filename),  # what the worker should open
        samples=samples,
        heater_celsius=hotcast_celsius,
        drop_cast_protocol_path=drop_cast_protocol_path,
        external_heater_celsius=anneal_celsius,
    )

    client: Client = app.state.client
    await client.start_workflow(
        TwoStepSynthesisWorkflow.run,
        batch_input,
        id=run_id,
        task_queue=ORCHESTRATION_QUEUE,
    )
    return RedirectResponse(f"/twostep/runs/{run_id}", status_code=303)


@app.get("/twostep/runs/{run_id}", response_class=HTMLResponse)
async def twostep_run_status(run_id: str) -> HTMLResponse:
    client: Client = app.state.client
    handle = client.get_workflow_handle(run_id)
    try:
        status = await handle.query("status")
    except Exception as exc:
        return _page(f"<h1>{run_id}</h1><p>Not queryable yet ({exc}). This page refreshes automatically.</p>"
                      '<script>setTimeout(() => location.reload(), 5000)</script>')

    stage = status.get("stage", "unknown")
    body = f'<h1>{run_id} (two-step synthesis)</h1><p>Stage: <span class="stage">{stage}</span></p>'
    body += f"""
<h2>Ocean HDX calibration</h2>
<p>Cap the probe / block excitation on the bench <strong>before</strong> clicking this --
it captures the dark/background spectrum every PL characterization is corrected
against. Required at least once before PL characterization will run live.</p>
<form method="post" action="/twostep/runs/{run_id}/capture-background"><button>Capture background</button></form>
"""

    if stage == "awaiting_approval":
        body += f"""
<img src="/twostep/runs/{run_id}/preflight.jpg" alt="deck photo">
<p>Check the deck photo above against the protocol's expected initial state, then:</p>
<form method="post" action="/twostep/runs/{run_id}/approve" style="display:inline"><button>Approve</button></form>
<form method="post" action="/twostep/runs/{run_id}/reject" style="display:inline"><button>Reject</button></form>
"""
    elif stage == "awaiting_lights":
        body += f"""
<p>Every well's PL read is done. <strong>Turn the light on</strong>, then:</p>
<form method="post" action="/twostep/runs/{run_id}/lights-on"><button>Confirm lights on</button></form>
"""
    else:
        body += '<p><a href="/">&larr; back</a></p>'

    sample_states = await _twostep_sample_states(client, run_id)
    if sample_states:
        body += _render_twostep_samples(run_id, sample_states)

    if stage not in ("awaiting_approval", "awaiting_lights", "done"):
        body += '<script>setTimeout(() => location.reload(), 5000)</script>'

    return _page(body)


@app.get("/twostep/runs/{run_id}/preflight.jpg")
async def twostep_preflight_image(run_id: str):
    client: Client = app.state.client
    handle = client.get_workflow_handle(run_id)
    status = await handle.query("status")
    image_path = status.get("image_path")
    if not image_path or not Path(image_path).is_file():
        return HTMLResponse("No deck photo available yet.", status_code=404)
    return FileResponse(image_path)


@app.post("/twostep/runs/{run_id}/approve")
async def twostep_approve(run_id: str):
    return await _send_approval(run_id, True, status_path="/twostep/runs")


@app.post("/twostep/runs/{run_id}/reject")
async def twostep_reject(run_id: str):
    return await _send_approval(run_id, False, status_path="/twostep/runs")


@app.post("/twostep/runs/{run_id}/capture-background")
async def twostep_capture_background_for_run(run_id: str):
    return await _capture_background_for_run(run_id, status_path="/twostep/runs")


@app.post("/twostep/runs/{run_id}/lights-on")
async def twostep_lights_on(run_id: str):
    """Only click this once the light is actually physically on -- see
    TwoStepSynthesisWorkflow's confirm_lights_on signal docstring. Every
    well's camera_capture activity runs right after this fires."""
    client: Client = app.state.client
    try:
        await client.get_workflow_handle(run_id).signal("confirm_lights_on")
    except Exception as exc:
        return _page(f'<h1>{run_id}</h1><p>Could not send signal: {exc}</p>'
                     f'<p><a href="/twostep/runs/{run_id}">&larr; back</a></p>')
    return RedirectResponse(f"/twostep/runs/{run_id}", status_code=303)


@app.post("/ot2/activate")
async def activate_ot2(
    csv_file: UploadFile,
    protocol_path: str = Form(...),
    robot_url: str = Form(...),
) -> RedirectResponse:
    """Same upload-then-deck-confirm-then-play flow as /runs, minus the
    sample rows -- OT2ActivateWorkflow doesn't poll TIMER_START markers or
    spawn PickupWorkflow children, so it has no per-well anneal timers to
    track."""
    run_id = f"mara-ot2-activate-{uuid.uuid4().hex[:8]}"
    filename = f"{run_id}.csv"
    csv_path = UPLOAD_DIR / filename
    csv_path.write_bytes(await csv_file.read())

    samples = build_sample_rows(read_sample_data(csv_path))
    batch_input = BatchRunInput(
        robot_url=robot_url,
        protocol_path=protocol_path,
        samples_csv_path=str(UPLOAD_DIR_FOR_WORKER / filename),
        samples=samples,
    )

    client: Client = app.state.client
    await client.start_workflow(
        OT2ActivateWorkflow.run,
        batch_input,
        id=run_id,
        task_queue=ORCHESTRATION_QUEUE,
    )
    return RedirectResponse(f"/ot2/activate/{run_id}", status_code=303)


def _render_ot2_samples(samples: list[dict]) -> str:
    rows = "".join(
        f"""<tr>
<td>{s["sample_id"]}</td><td>{s["well"]}</td>
<td><span class="stage" style="background:{'#1e9e5a33' if s['dropped'] else '#eee'}">
{"dropped" if s["dropped"] else "not yet"}</span></td>
<td>{s["fired_at"] or "-"}</td>
<td>{s.get("pickup_at") or "-"}</td>
</tr>"""
        for s in sorted(samples, key=lambda s: s["sample_id"])
    )
    return f"""
<h2>Samples</h2>
<table>
<tr><th>Sample ID</th><th>Well</th><th>Status</th><th>Dropped at</th><th>Pick up at</th></tr>
{rows}
</table>
"""


@app.get("/ot2/activate/{run_id}", response_class=HTMLResponse)
async def ot2_activate_status(run_id: str) -> HTMLResponse:
    client: Client = app.state.client
    handle = client.get_workflow_handle(run_id)
    try:
        status = await handle.query("status")
    except Exception as exc:
        return _page(f"<h1>OT2 activation: {run_id}</h1><p>Not queryable yet ({exc}). "
                      "This page refreshes automatically.</p>"
                      '<script>setTimeout(() => location.reload(), 5000)</script>')

    stage = status.get("stage", "unknown")
    body = f'<h1>OT2 activation: {run_id}</h1><p>Stage: <span class="stage">{stage}</span></p>'

    if stage == "awaiting_approval":
        body += f"""
<img src="/ot2/activate/{run_id}/preflight.jpg" alt="deck photo">
<p>Check the deck photo above against the protocol's expected initial state, then:</p>
<form method="post" action="/ot2/activate/{run_id}/approve" style="display:inline"><button>Approve</button></form>
<form method="post" action="/ot2/activate/{run_id}/reject" style="display:inline"><button>Reject</button></form>
"""
    else:
        if stage in ("running", "done"):
            body += f'<p>OT2 run status: {status.get("run_status", "unknown")}</p>'
        body += '<p><a href="/">&larr; back</a></p>'

    if stage in ("running", "done"):
        try:
            samples = await handle.query("samples")
        except Exception:
            samples = []
        if samples:
            body += _render_ot2_samples(samples)

    if stage in ("uploading", "running"):
        body += '<script>setTimeout(() => location.reload(), 5000)</script>'

    return _page(body)


@app.get("/ot2/activate/{run_id}/preflight.jpg")
async def ot2_activate_preflight_image(run_id: str):
    client: Client = app.state.client
    handle = client.get_workflow_handle(run_id)
    status = await handle.query("status")
    image_path = status.get("image_path")
    if not image_path or not Path(image_path).is_file():
        return HTMLResponse("No deck photo available yet.", status_code=404)
    return FileResponse(image_path)


@app.post("/ot2/activate/{run_id}/approve")
async def ot2_activate_approve(run_id: str):
    return await _send_approval(run_id, True, status_path="/ot2/activate")


@app.post("/ot2/activate/{run_id}/reject")
async def ot2_activate_reject(run_id: str):
    return await _send_approval(run_id, False, status_path="/ot2/activate")


@app.post("/manual/capture-background", response_class=HTMLResponse)
async def manual_capture_background() -> HTMLResponse:
    """No well involved -- this calibrates the Ocean HDX itself. Registered
    ahead of the generic /manual/{action} route below (which requires a
    `well` form field) since it'd otherwise shadow this exact path."""
    run_id = f"manual-capture-background-{uuid.uuid4().hex[:8]}"
    client: Client = app.state.client
    try:
        result = await client.execute_workflow(
            CaptureBackgroundWorkflow.run,
            id=run_id,
            task_queue=ORCHESTRATION_QUEUE,
        )
    except Exception as exc:
        return _page(f'<h1>Capture background</h1><p>Failed: {exc}</p>'
                     '<p><a href="/">&larr; back</a></p>')
    return _page(f'<h1>Capture background</h1><p>{result}</p><p><a href="/">&larr; back</a></p>')


@app.post("/manual/zero-gantry", response_class=HTMLResponse)
async def manual_zero_gantry() -> HTMLResponse:
    """No well involved -- this re-anchors the gantry's own coordinate
    origin. Only meaningful right after physically pushing the gantry by
    hand to its true hard-stop corner (see the index page's own warning
    text above this button)."""
    run_id = f"manual-zero-gantry-{uuid.uuid4().hex[:8]}"
    client: Client = app.state.client
    try:
        result = await client.execute_workflow(
            ZeroGantryWorkflow.run,
            id=run_id,
            task_queue=ORCHESTRATION_QUEUE,
        )
    except Exception as exc:
        return _page(f'<h1>Zero gantry</h1><p>Failed: {exc}</p>'
                     '<p><a href="/">&larr; back</a></p>')
    return _page(f'<h1>Zero gantry</h1><p>{result}</p><p><a href="/">&larr; back</a></p>')


@app.post("/manual/park-gantry", response_class=HTMLResponse)
async def manual_park_gantry() -> HTMLResponse:
    """No well involved -- moves the gantry clear via the same two-step
    sequence TsuruActivities.park_for_transfer uses (no longer called
    automatically from a Dobot transfer -- see dobot/activities.py's
    DANGER_WELLS comment -- but still available here as a manual action)."""
    run_id = f"manual-park-gantry-{uuid.uuid4().hex[:8]}"
    client: Client = app.state.client
    try:
        result = await client.execute_workflow(
            ParkGantryWorkflow.run,
            id=run_id,
            task_queue=ORCHESTRATION_QUEUE,
        )
    except Exception as exc:
        return _page(f'<h1>Park gantry</h1><p>Failed: {exc}</p>'
                     '<p><a href="/">&larr; back</a></p>')
    return _page(f'<h1>Park gantry</h1><p>{result}</p><p><a href="/">&larr; back</a></p>')


@app.post("/manual/heater", response_class=HTMLResponse)
async def manual_heater(celsius: float = Form(...)) -> HTMLResponse:
    """No well involved -- this activates the hotplate itself, independent
    of any batch run. Blocks for a fixed HEATER_WARMUP_SECONDS (5 min, see
    hotplate/activities.py) regardless of starting temperature -- it no
    longer polls the IKA's own measured temperature to decide readiness."""
    run_id = f"manual-heater-{uuid.uuid4().hex[:8]}"
    client: Client = app.state.client
    try:
        result = await client.execute_workflow(
            HeaterActivateWorkflow.run,
            celsius,
            id=run_id,
            task_queue=ORCHESTRATION_QUEUE,
        )
    except Exception as exc:
        return _page(f'<h1>Activate heater</h1><p>Failed: {exc}</p>'
                     '<p><a href="/">&larr; back</a></p>')

    details = f"""
<p>Target: {result.target_celsius:.1f} C</p>
<p>Reached: {result.reached_celsius:.1f} C</p>
<p>Started: {result.start_time}</p>
<p>Finished: {result.end_time}</p>
<p>Duration: {result.duration_seconds:.1f}s</p>
"""
    return _page(f'<h1>Activate heater</h1>{details}<p><a href="/">&larr; back</a></p>')


@app.post("/manual/heater-external", response_class=HTMLResponse)
async def manual_heater_external(celsius: float = Form(...)) -> HTMLResponse:
    """Same as manual_heater above, but for the separate external annealing
    IKA hotplate (its own serial connection -- see worker.py's
    IKA_EXTERNAL_PORT) instead of the internal/deck one."""
    run_id = f"manual-heater-external-{uuid.uuid4().hex[:8]}"
    client: Client = app.state.client
    try:
        result = await client.execute_workflow(
            ExternalHeaterActivateWorkflow.run,
            celsius,
            id=run_id,
            task_queue=ORCHESTRATION_QUEUE,
        )
    except Exception as exc:
        return _page(f'<h1>Activate external heater</h1><p>Failed: {exc}</p>'
                     '<p><a href="/">&larr; back</a></p>')

    details = f"""
<p>Target: {result.target_celsius:.1f} C</p>
<p>Reached: {result.reached_celsius:.1f} C</p>
<p>Started: {result.start_time}</p>
<p>Finished: {result.end_time}</p>
<p>Duration: {result.duration_seconds:.1f}s</p>
"""
    return _page(f'<h1>Activate external heater</h1>{details}<p><a href="/">&larr; back</a></p>')


@app.post("/manual/characterize", response_class=HTMLResponse)
async def manual_characterize(wells: list[str] = Form(...), sample_id: str = Form("")) -> HTMLResponse:
    """9-point 3x3 PL grid scan of one or more wells (e.g. A1 then A2) via
    CharacterizeFilmGridWorkflow -- registered ahead of the generic
    /manual/{action} route below since it needs a `wells` list (from a
    multi-select picker), not a single `well`. sample_id is shared across
    every selected well's saved files the same way CharacterizeFilmGridWorkflow's
    own does -- not very meaningful across different wells/samples, but
    kept for parity with the single-well case."""
    invalid = [w for w in wells if w not in all_wells()]
    if not wells or invalid:
        return HTMLResponse(f"Unknown well(s): {', '.join(invalid) or '(none selected)'}", status_code=400)

    well_desc = ", ".join(wells)
    run_id = f"manual-characterize-{uuid.uuid4().hex[:8]}"
    client: Client = app.state.client
    try:
        results = await client.execute_workflow(
            CharacterizeFilmGridWorkflow.run,
            args=[wells, sample_id.strip() or None],
            id=run_id,
            task_queue=ORCHESTRATION_QUEUE,
        )
    except Exception as exc:
        return _page(f'<h1>Characterize PL (grid) &ndash; {well_desc}</h1><p>Failed: {exc}</p>'
                     '<p><a href="/">&larr; back</a></p>')

    rows = "".join(f"""<tr>
<td>{r.well}</td><td>{r.detail}</td>
<td>{f"{r.peak_wavelength_nm:.1f}" if r.peak_wavelength_nm is not None else "-"}</td>
<td>{f"{r.peak_intensity:.1f}" if r.peak_intensity is not None else "-"}</td>
<td>{r.duration_seconds:.1f}s</td>
</tr>""" for r in results)
    return _page(f"""
<h1>Characterize PL (grid) &ndash; {well_desc}</h1>
<table>
<tr><th>Well</th><th>Detail</th><th>Peak (nm)</th><th>Peak (int)</th><th>Duration</th></tr>
{rows}
</table>
<p><a href="/">&larr; back</a></p>
""")


@app.post("/manual/camera", response_class=HTMLResponse)
async def manual_camera(wells: list[str] = Form(...), sample_id: str = Form("")) -> HTMLResponse:
    """Photographs one or more wells in sequence (e.g. A1 then A2) via
    CameraCaptureMultiWorkflow -- registered ahead of the generic
    /manual/{action} route below since it needs a `wells` list (from a
    multi-select picker), not a single `well`. sample_id is shared across
    every selected well's saved file the same way CameraCaptureMultiWorkflow's
    own does -- not very meaningful across different wells/samples, but
    kept for parity with the single-well case."""
    invalid = [w for w in wells if w not in all_wells()]
    if not wells or invalid:
        return HTMLResponse(f"Unknown well(s): {', '.join(invalid) or '(none selected)'}", status_code=400)

    well_desc = ", ".join(wells)
    run_id = f"manual-camera-{uuid.uuid4().hex[:8]}"
    client: Client = app.state.client
    try:
        results = await client.execute_workflow(
            CameraCaptureMultiWorkflow.run,
            args=[wells, sample_id.strip() or None],
            id=run_id,
            task_queue=ORCHESTRATION_QUEUE,
        )
    except Exception as exc:
        return _page(f'<h1>Characterize camera &ndash; {well_desc}</h1><p>Failed: {exc}</p>'
                     '<p><a href="/">&larr; back</a></p>')

    rows = "".join(f"""<tr>
<td>{r.well}</td><td>{r.detail}</td>
<td>{r.image_path or "-"}</td>
<td>{r.duration_seconds:.1f}s</td>
</tr>""" for r in results)
    return _page(f"""
<h1>Characterize camera &ndash; {well_desc}</h1>
<table>
<tr><th>Well</th><th>Detail</th><th>Image file</th><th>Duration</th></tr>
{rows}
</table>
<p><a href="/">&larr; back</a></p>
""")


@app.post("/manual/transfer-all-ext", response_class=HTMLResponse)
async def manual_transfer_all_ext() -> HTMLResponse:
    """Dobot-transfers every well A1-D4, in order, deck -> external heater,
    via TransferAllToExternalHeaterWorkflow -- for exercising every well's
    waypoints/motion across the whole grid before trusting a real batch
    run. Registered ahead of the generic /manual/{action} route below since
    it takes no `well`/`wells` form input at all (always the full grid).
    Stops at the first activity failure -- if that happens, the failure
    page below shows only the error, not which wells before it succeeded;
    check the Temporal Web UI's event history for the run_id in the error
    to see exactly how far it got."""
    wells = all_wells()
    run_id = f"manual-transfer-all-ext-{uuid.uuid4().hex[:8]}"
    client: Client = app.state.client
    try:
        results = await client.execute_workflow(
            TransferAllToExternalHeaterWorkflow.run,
            wells,
            id=run_id,
            task_queue=ORCHESTRATION_QUEUE,
        )
    except Exception as exc:
        return _page(f'<h1>Test all: inline &rarr; external</h1><p>Failed: {exc}</p>'
                     '<p><a href="/">&larr; back</a></p>')

    rows = "".join(f"""<tr>
<td>{r.well}</td><td>{r.detail}</td><td>{r.duration_seconds:.1f}s</td>
</tr>""" for r in results)
    return _page(f"""
<h1>Test all: inline &rarr; external</h1>
<table>
<tr><th>Well</th><th>Detail</th><th>Duration</th></tr>
{rows}
</table>
<p><a href="/">&larr; back</a></p>
""")


@app.post("/manual/transfer-all-from-ext", response_class=HTMLResponse)
async def manual_transfer_all_from_ext() -> HTMLResponse:
    """Reverse leg of manual_transfer_all_ext -- every well A1-D4, in
    order, external heater -> internal hotplate, via
    TransferAllFromExternalHeaterWorkflow. Same rationale and same
    stops-at-first-failure behavior."""
    wells = all_wells()
    run_id = f"manual-transfer-all-from-ext-{uuid.uuid4().hex[:8]}"
    client: Client = app.state.client
    try:
        results = await client.execute_workflow(
            TransferAllFromExternalHeaterWorkflow.run,
            wells,
            id=run_id,
            task_queue=ORCHESTRATION_QUEUE,
        )
    except Exception as exc:
        return _page(f'<h1>Test all: external &rarr; internal</h1><p>Failed: {exc}</p>'
                     '<p><a href="/">&larr; back</a></p>')

    rows = "".join(f"""<tr>
<td>{r.well}</td><td>{r.detail}</td><td>{r.duration_seconds:.1f}s</td>
</tr>""" for r in results)
    return _page(f"""
<h1>Test all: external &rarr; internal</h1>
<table>
<tr><th>Well</th><th>Detail</th><th>Duration</th></tr>
{rows}
</table>
<p><a href="/">&larr; back</a></p>
""")


@app.post("/manual/transfer-all-char", response_class=HTMLResponse)
async def manual_transfer_all_char() -> HTMLResponse:
    """Characterization-plate leg's own version of manual_transfer_all_ext
    -- every well A1-D4, in order, external heater -> characterization
    plate, via TransferAllToCharacterizationWorkflow. Same rationale and
    same stops-at-first-failure behavior; each transfer parks (and holds
    parked) the Tsuru gantry, same as the single-well action below."""
    wells = all_wells()
    run_id = f"manual-transfer-all-char-{uuid.uuid4().hex[:8]}"
    client: Client = app.state.client
    try:
        results = await client.execute_workflow(
            TransferAllToCharacterizationWorkflow.run,
            wells,
            id=run_id,
            task_queue=ORCHESTRATION_QUEUE,
        )
    except Exception as exc:
        return _page(f'<h1>Test all: external &rarr; characterization</h1><p>Failed: {exc}</p>'
                     '<p><a href="/">&larr; back</a></p>')

    rows = "".join(f"""<tr>
<td>{r.well}</td><td>{r.detail}</td><td>{r.duration_seconds:.1f}s</td>
</tr>""" for r in results)
    return _page(f"""
<h1>Test all: external &rarr; characterization</h1>
<table>
<tr><th>Well</th><th>Detail</th><th>Duration</th></tr>
{rows}
</table>
<p><a href="/">&larr; back</a></p>
""")


# well -> (button label, workflow class, workflow-id prefix), keyed by the
# {action} path segment used in /manual/{action} and the index page's forms.
# "characterize" and "camera" moved to their own dedicated
# /manual/characterize, /manual/camera routes above once they gained
# multi-well support. transfer-ext/transfer-from-ext/transfer-char are the
# two-step pipeline's Dobot legs, exposed as their own escape hatch for
# resuming a TwoStepSynthesisWorkflow run whose parent died mid-run without
# redoing the OT2 upload/preflight/play sequence.
MANUAL_ACTIONS = {
    "transfer": ("Transfer film", TransferFilmWorkflow, "manual-transfer"),
    "transfer-ext": (
        "Transfer to external heater",
        TransferToExternalHeaterWorkflow,
        "manual-transfer-ext",
    ),
    "transfer-from-ext": (
        "Transfer from external heater",
        TransferFromExternalHeaterWorkflow,
        "manual-transfer-from-ext",
    ),
    "transfer-char": (
        "Transfer to characterization plate",
        TransferToCharacterizationWorkflow,
        "manual-transfer-char",
    ),
}


@app.post("/manual/{action}", response_class=HTMLResponse)
async def manual_action(action: str, well: str = Form(...)) -> HTMLResponse:
    """Runs a single Dobot activity for one well directly (not part of any
    FilmWorkflow/PickupWorkflow sequence) and blocks the request until it
    finishes -- transfer_film completes well under ACTIVITY_TIMEOUT
    (10 min), so a blocking manual dashboard action is simpler than
    building a second polling status page for this."""
    if action not in MANUAL_ACTIONS or well not in all_wells():
        return HTMLResponse("Unknown action or well.", status_code=400)
    label, workflow_cls, id_prefix = MANUAL_ACTIONS[action]
    run_id = f"{id_prefix}-{well}-{uuid.uuid4().hex[:8]}"

    client: Client = app.state.client
    try:
        result = await client.execute_workflow(
            workflow_cls.run,
            well,
            id=run_id,
            task_queue=ORCHESTRATION_QUEUE,
        )
    except Exception as exc:
        return _page(f'<h1>{label} &ndash; {well}</h1><p>Failed: {exc}</p>'
                     '<p><a href="/">&larr; back</a></p>')

    details = f"""
<p>Well: {result.well}</p>
<p>Detail: {result.detail}</p>
<p>Started: {result.start_time}</p>
<p>Finished: {result.end_time}</p>
<p>Duration: {result.duration_seconds:.1f}s</p>
"""
    if result.peak_wavelength_nm is not None:
        details += f"<p>Peak wavelength: {result.peak_wavelength_nm:.1f} nm</p>"
    if result.peak_intensity is not None:
        details += f"<p>Peak intensity: {result.peak_intensity:.1f}</p>"
    if result.spectrum_path:
        details += f"<p>Spectrum file: {result.spectrum_path}</p>"
    if result.image_path:
        details += f"<p>Image file: {result.image_path}</p>"

    return _page(f'<h1>{label} &ndash; {well}</h1>{details}<p><a href="/">&larr; back</a></p>')


if __name__ == "__main__":
    uvicorn.run("mara_system.dashboard:app", host="0.0.0.0", port=8001)
