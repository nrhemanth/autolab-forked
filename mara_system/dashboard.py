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
from fastapi import FastAPI, Form, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from temporalio.client import Client

from mara_system.ot2.shared import BatchRunInput
from mara_system.ot2.timers import build_sample_rows, parse_timestamp, read_sample_data
from mara_system.workflows import MaraBatchWorkflow

ORCHESTRATION_QUEUE = "mara-orchestration"

# Wells where a Dobot transfer collides with the Tsuru probe unless it parks
# first -- duplicated from activities.py's DANGER_WELLS rather than
# imported, since dashboard.py must stay free of mara_system.activities'
# hardware imports (dobottcp/tsuru_sdk -- see the [hardware] extra split in
# pyproject.toml and dashboard.Dockerfile). Purely cosmetic here (a hazard
# marker on the plate map), so a stale copy is a display nit, not a safety
# issue -- the real collision-avoidance logic lives only in activities.py.
DANGER_WELLS = {"A1", "A2", "B1", "B2"}

STAGE_COLORS = {
    "pending": "#9aa1b2",
    "annealing": "#c98a1e",
    "queued": "#c98a1e",
    "transferring": "#1e8f82",
    "characterizing": "#c81e3a",
    "done": "#1e9e5a",
    "failed": "#b3261e",
}

UPLOAD_DIR = Path(os.environ.get("MARA_UPLOAD_DIR", "uploads"))
# What to tell the workflow/worker the CSV's path is -- see module docstring.
# Defaults to UPLOAD_DIR itself (today's same-filesystem case).
UPLOAD_DIR_FOR_WORKER = Path(os.environ.get("MARA_UPLOAD_DIR_FOR_WORKER", UPLOAD_DIR))
DEFAULT_PROTOCOL_PATH = "mara_system/_robots/protocols/"
DEFAULT_ROBOT_URL = os.environ.get("ROBOT_URL", "http://192.168.1.102:31950")


@asynccontextmanager
async def lifespan(app: FastAPI):
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    app.state.client = await Client.connect(os.environ.get("TEMPORAL_ADDRESS", "localhost:7233"))
    yield


app = FastAPI(title="Mara batch dashboard", lifespan=lifespan)

STYLE = """
body { font-family: system-ui, sans-serif; max-width: 760px; margin: 40px auto; padding: 0 16px; color: #1a1a1a; }
h1 { font-size: 1.3rem; }
label { display: block; margin-top: 12px; font-size: 0.9rem; color: #444; }
input[type=text], input[type=file] { width: 100%; padding: 6px; margin-top: 4px; box-sizing: border-box; }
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
.hazard { position: absolute; top: -1px; right: -1px; width: 0; height: 0; border-style: solid; border-width: 0 10px 10px 0; border-color: transparent #c98a1e transparent transparent; border-top-right-radius: 6px; }
.legend { display: flex; flex-wrap: wrap; gap: 10px; margin-top: 10px; font-size: 0.8rem; color: #555; }
.legend-item { display: flex; align-items: center; gap: 5px; }
.legend-swatch { width: 10px; height: 10px; border-radius: 3px; }
.hazard-mini { width: 10px; height: 10px; background: linear-gradient(135deg, transparent 45%, #c98a1e 45%); border-radius: 2px; }
img { max-width: 100%; border: 1px solid #ddd; margin-top: 8px; }
"""


def _page(body: str) -> HTMLResponse:
    return HTMLResponse(f"<!doctype html><html><head><title>Mara batch runs</title>"
                         f"<style>{STYLE}</style></head><body>{body}</body></html>")


def _fmt_clock(seconds: float) -> str:
    seconds = max(0, int(seconds))
    return f"{seconds // 60:02d}:{seconds % 60:02d}"


async def _sample_states(client: Client, run_id: str) -> list[dict]:
    """One entry per sample_id -- its well, current stage, anneal countdown
    (while annealing), and PL peak data (once characterized). Base data
    (well, anneal_min, whether/when its TIMER_START marker fired) comes from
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

        states.append(state)
    return states


def _render_samples(states: list[dict]) -> str:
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
            hazard = '<span class="hazard" title="Dobot/Tsuru collision zone"></span>' if well in DANGER_WELLS else ""
            glow = " active-glow" if s["stage"] in ("transferring", "characterizing") else ""
            timer = (
                f'<div class="well-timer">{_fmt_clock(s["remaining_seconds"])}</div>'
                if s["stage"] == "annealing" and s["remaining_seconds"] is not None
                else ""
            )
            cells.append(f"""<div class="well{glow}" style="--stage-color:{color}">{hazard}
<div class="well-id">{well}</div>
<div class="well-sample">{s["sample_id"]}</div>
<div class="well-stage">{s["stage"]}</div>
{timer}</div>""")

    legend_stages = ["pending", "annealing", "transferring", "characterizing", "done", "failed"]
    legend = "".join(
        f'<span class="legend-item"><span class="legend-swatch" style="background:{STAGE_COLORS[stage]}"></span>{stage}</span>'
        for stage in legend_stages
    )
    legend += '<span class="legend-item"><span class="hazard-mini"></span>Dobot/Tsuru collision zone</span>'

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
    rows = []
    async for run in client.list_workflows(query="WorkflowType='MaraBatchWorkflow'"):
        status = run.status.name if run.status else "unknown"
        rows.append(f'<tr><td><a href="/runs/{run.id}">{run.id}</a></td><td>{status}</td></tr>')
    runs_table = (
        "<table><tr><th>Run</th><th>Status</th></tr>" + "".join(rows) + "</table>"
        if rows
        else "<p>No runs yet.</p>"
    )
    return _page(f"""
<h1>Start a batch run</h1>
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
""")


@app.post("/runs")
async def create_run(
    csv_file: UploadFile,
    protocol_path: str = Form(...),
    robot_url: str = Form(...),
) -> RedirectResponse:
    run_id = f"mara-batch-{uuid.uuid4().hex[:8]}"
    filename = f"{run_id}.csv"
    csv_path = UPLOAD_DIR / filename  # where THIS process reads/writes it
    csv_path.write_bytes(await csv_file.read())

    samples = build_sample_rows(read_sample_data(csv_path))
    batch_input = BatchRunInput(
        robot_url=robot_url,
        protocol_path=protocol_path,
        samples_csv_path=str(UPLOAD_DIR_FOR_WORKER / filename),  # what the worker should open
        samples=samples,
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

    if stage == "awaiting_approval":
        body += f"""
<img src="/runs/{run_id}/preflight.jpg" alt="deck photo">
<p>Check the deck photo above against the protocol's expected initial state, then:</p>
<form method="post" action="/runs/{run_id}/approve" style="display:inline"><button>Approve</button></form>
<form method="post" action="/runs/{run_id}/reject" style="display:inline"><button>Reject</button></form>
"""
    else:
        body += '<p><a href="/">&larr; back</a></p>'

    sample_states = await _sample_states(client, run_id)
    if sample_states:
        body += _render_samples(sample_states)

    still_in_progress = any(s["stage"] not in ("done", "failed") for s in sample_states)
    if stage in ("running", "uploading") or (stage != "awaiting_approval" and still_in_progress):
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


async def _send_approval(run_id: str, approved: bool):
    client: Client = app.state.client
    try:
        await client.get_workflow_handle(run_id).signal("approve_run", approved)
    except Exception as exc:
        # Most likely the run already finished (someone clicked twice, or it
        # failed/was rejected elsewhere) -- signaling a completed workflow is
        # a Temporal-side error, not a bug here, so show it instead of 500ing.
        return _page(f'<h1>{run_id}</h1><p>Could not send approval: {exc}</p>'
                     f'<p><a href="/runs/{run_id}">&larr; back</a></p>')
    return RedirectResponse(f"/runs/{run_id}", status_code=303)


@app.post("/runs/{run_id}/approve")
async def approve(run_id: str):
    return await _send_approval(run_id, True)


@app.post("/runs/{run_id}/reject")
async def reject(run_id: str):
    return await _send_approval(run_id, False)


if __name__ == "__main__":
    uvicorn.run("mara_system.dashboard:app", host="0.0.0.0", port=8001)
