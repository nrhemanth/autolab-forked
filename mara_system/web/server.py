"""PL gantry web app: capture a background, run single-point or 3x3-grid PL
scans, watch spectra come in, stop a scan, download the results.

    uv run python -m mara_system.web          -> http://localhost:8001

Needs a Temporal server and mara_system.worker running. The app never talks
to hardware itself; it starts workflows and reads the files the worker writes
under MARA_RESULTS_DIR, so it must run on the same machine (or see the same
results folder) as the worker.
"""

from __future__ import annotations

import csv
import io
import json
import os
import uuid
import zipfile
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field
from temporalio.api.enums.v1 import TaskQueueType
from temporalio.api.taskqueue.v1 import TaskQueue
from temporalio.api.workflowservice.v1 import DescribeTaskQueueRequest
from temporalio.client import Client, WorkflowExecutionStatus, WorkflowFailureError
from temporalio.service import RPCError

from mara_system.models import GRID, SCAN_MODES, ScanRequest, plate_wells, safe_name
from mara_system.workflows import (
    ORCHESTRATION_QUEUE,
    TSUBAME_QUEUE,
    CaptureBackgroundWorkflow,
    ParkGantryWorkflow,
    PLScanWorkflow,
)

load_dotenv()

TEMPORAL_ADDRESS = os.environ.get("TEMPORAL_ADDRESS", "localhost:7233")
RESULTS_DIR = Path(os.environ.get("MARA_RESULTS_DIR", "results"))
PLATE_TYPE = os.environ.get("TSUBAME_PLATE_TYPE", "Thinfilm_16")
STATUS_FILE = "_gantry_status.json"
INDEX_HTML = Path(__file__).with_name("index.html")
# A worker counts as online if it polled the Tsubame queue this recently.
POLLER_FRESH = timedelta(minutes=2)
MAX_RUNS_LISTED = 40


def _default_wells() -> list[str]:
    try:
        from tsubame_sdk.config import PLATE_TYPES

        plate = PLATE_TYPES[PLATE_TYPE]
        return plate_wells(plate.rows, plate.cols)
    except Exception:
        return plate_wells()


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.client = None
    # Scans started from this app but not yet picked up by the worker (no
    # run.json on disk yet): folder -> request summary.
    app.state.pending = {}
    yield


app = FastAPI(title="PL Gantry", lifespan=lifespan)


async def _client() -> Client:
    if app.state.client is None:
        try:
            app.state.client = await Client.connect(TEMPORAL_ADDRESS)
        except Exception as exc:
            raise HTTPException(503, f"Temporal server not reachable at {TEMPORAL_ADDRESS}: {exc}")
    return app.state.client


def _read_json(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def _gantry_status() -> dict | None:
    return _read_json(RESULTS_DIR / STATUS_FILE)


def _wells() -> list[str]:
    status = _gantry_status()
    if status and status.get("wells"):
        return status["wells"]
    return _default_wells()


def _run_dir(folder: str) -> Path:
    if not folder or safe_name(folder) != folder:
        raise HTTPException(400, "bad run folder")
    return RESULTS_DIR / folder


def _read_points(folder: Path) -> list[dict]:
    points = []
    try:
        with open(folder / "points.jsonl") as f:
            for line in f:
                line = line.strip()
                if line:
                    try:
                        points.append(json.loads(line))
                    except ValueError:
                        pass  # partially written last line
    except OSError:
        pass
    return points


async def _workflow_state(workflow_id: str) -> dict:
    """Temporal's view of a workflow: status name plus failure message."""
    try:
        client = await _client()
        handle = client.get_workflow_handle(workflow_id)
        desc = await handle.describe()
    except HTTPException:
        return {"status": "UNKNOWN", "error": "Temporal not reachable"}
    except RPCError:
        return {"status": "NOT_FOUND", "error": None}
    status = desc.status.name if desc.status else "UNKNOWN"
    out: dict = {"status": status, "error": None}
    if desc.status == WorkflowExecutionStatus.COMPLETED:
        try:
            out["result"] = await handle.result()
        except Exception:
            pass
    elif desc.status in (WorkflowExecutionStatus.FAILED, WorkflowExecutionStatus.TIMED_OUT, WorkflowExecutionStatus.TERMINATED):
        try:
            await handle.result()
        except WorkflowFailureError as exc:
            cause = exc.cause
            while getattr(cause, "cause", None) is not None:
                cause = cause.cause
            out["error"] = str(cause or exc)
        except Exception as exc:
            out["error"] = str(exc)
    return out


# -- pages ---------------------------------------------------------------------


@app.get("/")
async def index() -> FileResponse:
    return FileResponse(INDEX_HTML)


# -- status --------------------------------------------------------------------


@app.get("/api/status")
async def status() -> dict:
    temporal_ok = True
    worker_online = False
    try:
        client = await _client()
        resp = await client.workflow_service.describe_task_queue(
            DescribeTaskQueueRequest(
                namespace=client.namespace,
                task_queue=TaskQueue(name=TSUBAME_QUEUE),
                task_queue_type=TaskQueueType.TASK_QUEUE_TYPE_ACTIVITY,
            )
        )
        now = datetime.now(timezone.utc)
        for poller in resp.pollers:
            seen = poller.last_access_time.ToDatetime(tzinfo=timezone.utc)
            if now - seen < POLLER_FRESH:
                worker_online = True
    except HTTPException:
        temporal_ok = False
    except RPCError:
        temporal_ok = False
        app.state.client = None
    gantry = _gantry_status()
    return {
        "temporal": temporal_ok,
        "temporal_address": TEMPORAL_ADDRESS,
        "worker_online": worker_online,
        "gantry": gantry if worker_online else (gantry and {**gantry, "stale": True}),
        "wells": _wells(),
        "results_dir": str(RESULTS_DIR.resolve()),
    }


# -- one-shot actions ----------------------------------------------------------


class BackgroundBody(BaseModel):
    integration_time_ms: float = Field(gt=0, le=60_000)
    probe_capped: bool


@app.post("/api/background")
async def capture_background(body: BackgroundBody) -> dict:
    if not body.probe_capped:
        raise HTTPException(400, "Confirm the probe is capped / excitation is blocked first.")
    client = await _client()
    wf_id = f"pl-background-{uuid.uuid4().hex[:8]}"
    await client.start_workflow(
        CaptureBackgroundWorkflow.run,
        int(round(body.integration_time_ms * 1000)),
        id=wf_id,
        task_queue=ORCHESTRATION_QUEUE,
    )
    return {"workflow_id": wf_id}


@app.post("/api/park")
async def park() -> dict:
    client = await _client()
    wf_id = f"pl-park-{uuid.uuid4().hex[:8]}"
    await client.start_workflow(ParkGantryWorkflow.run, id=wf_id, task_queue=ORCHESTRATION_QUEUE)
    return {"workflow_id": wf_id}


@app.get("/api/workflows/{workflow_id}")
async def workflow_state(workflow_id: str) -> dict:
    if not workflow_id.startswith("pl-"):
        raise HTTPException(400, "unknown workflow")
    return await _workflow_state(workflow_id)


# -- scans ---------------------------------------------------------------------


class ScanBody(BaseModel):
    mode: str
    wells: list[str]
    sample_ids: dict[str, str] = {}
    grid_step_mm: float = 15.0
    name: str = ""


@app.post("/api/scans")
async def start_scan(body: ScanBody) -> dict:
    if body.mode not in SCAN_MODES:
        raise HTTPException(400, f"mode must be one of {SCAN_MODES}")
    valid = _wells()
    wells = [w for w in valid if w in set(body.wells)]  # plate order, deduped
    unknown = sorted(set(body.wells) - set(valid))
    if unknown:
        raise HTTPException(400, f"unknown well(s): {', '.join(unknown)}")
    if not wells:
        raise HTTPException(400, "select at least one well")
    gantry = _gantry_status() or {}
    max_step = gantry.get("max_grid_step_mm", 15.0)
    if body.mode == GRID and not 0 < body.grid_step_mm <= max_step:
        raise HTTPException(400, f"grid step must be between 0 and {max_step} mm")

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    name = safe_name(body.name)
    folder = safe_name(f"{stamp}_{body.mode}" + (f"_{name}" if name else ""))
    if (RESULTS_DIR / folder).exists():
        folder = safe_name(f"{folder}-{uuid.uuid4().hex[:4]}")
    sample_ids = [safe_name(body.sample_ids.get(w, "")) for w in wells]
    req = ScanRequest(
        mode=body.mode,
        wells=wells,
        run_folder=folder,
        sample_ids=sample_ids,
        grid_step_mm=body.grid_step_mm,
    )
    client = await _client()
    wf_id = f"pl-scan-{folder}"
    await client.start_workflow(PLScanWorkflow.run, req, id=wf_id, task_queue=ORCHESTRATION_QUEUE)
    app.state.pending[folder] = {
        "workflow_id": wf_id,
        "mode": body.mode,
        "wells": wells,
        "sample_ids": sample_ids,
        "grid_step_mm": body.grid_step_mm if body.mode == GRID else None,
        "total_points": len(wells) * (9 if body.mode == GRID else 1),
        "start_time": None,
        "status": "queued",
    }
    return {"folder": folder, "workflow_id": wf_id}


def _scan_summary(folder: str, info: dict, points: list[dict] | None = None) -> dict:
    count = len(points) if points is not None else len(_read_points(RESULTS_DIR / folder))
    return {
        "folder": folder,
        "workflow_id": info.get("workflow_id"),
        "mode": info.get("mode"),
        "wells": info.get("wells", []),
        "total_points": info.get("total_points"),
        "captured_points": count,
        "status": info.get("status"),
        "start_time": info.get("start_time"),
        "end_time": info.get("end_time"),
        "error": info.get("error"),
    }


async def _reconcile(folder: str, info: dict) -> dict:
    """run.json says "running"/"queued" until the worker finishes; if the
    worker died or the workflow was killed it never gets updated, so ask
    Temporal for anything that still looks live."""
    if info.get("status") in ("running", "queued") and info.get("workflow_id"):
        wf = await _workflow_state(info["workflow_id"])
        if wf["status"] not in ("RUNNING", "UNKNOWN"):
            info = {**info, "status": wf["status"].lower(), "error": info.get("error") or wf.get("error")}
            app.state.pending.pop(folder, None)
    return info


@app.get("/api/scans")
async def list_scans() -> list[dict]:
    runs: dict[str, dict] = {}
    if RESULTS_DIR.is_dir():
        dirs = [d for d in RESULTS_DIR.iterdir() if d.is_dir() and (d / "run.json").is_file()]
        dirs.sort(key=lambda d: d.name, reverse=True)
        for d in dirs[:MAX_RUNS_LISTED]:
            info = _read_json(d / "run.json")
            if info:
                runs[d.name] = info
                app.state.pending.pop(d.name, None)
    for folder, info in list(app.state.pending.items()):
        runs.setdefault(folder, info)
    out = []
    for folder in sorted(runs, reverse=True):
        info = await _reconcile(folder, runs[folder])
        out.append(_scan_summary(folder, info))
    return out


@app.get("/api/scans/{folder}")
async def get_scan(folder: str) -> dict:
    d = _run_dir(folder)
    info = _read_json(d / "run.json") or app.state.pending.get(folder)
    if info is None:
        raise HTTPException(404, "no such run")
    info = await _reconcile(folder, info)
    points = _read_points(d)
    return {
        **_scan_summary(folder, info, points),
        "sample_ids": info.get("sample_ids", []),
        "grid_step_mm": info.get("grid_step_mm"),
        "plate_type": info.get("plate_type"),
        "integration_time_us": info.get("integration_time_us"),
        "spectrometer_attached": info.get("spectrometer_attached", True),
        "points": points,
    }


@app.post("/api/scans/{folder}/stop")
async def stop_scan(folder: str) -> dict:
    d = _run_dir(folder)
    info = _read_json(d / "run.json") or app.state.pending.get(folder)
    if not info or not info.get("workflow_id"):
        raise HTTPException(404, "no such run")
    client = await _client()
    try:
        await client.get_workflow_handle(info["workflow_id"]).cancel()
    except RPCError as exc:
        raise HTTPException(409, f"could not stop: {exc}")
    return {"stopping": True}


@app.get("/api/scans/{folder}/spectrum/{stem}")
async def spectrum(folder: str, stem: str) -> dict:
    d = _run_dir(folder)
    if safe_name(stem) != stem:
        raise HTTPException(400, "bad spectrum name")
    path = d / f"{stem}.csv"
    if not path.is_file():
        raise HTTPException(404, "spectrum not found")
    wl, inten = [], []
    with open(path, newline="") as f:
        reader = csv.reader(f)
        next(reader, None)
        for row in reader:
            if len(row) >= 2:
                try:
                    wl.append(float(row[0]))
                    inten.append(float(row[1]))
                except ValueError:
                    pass
    return {"stem": stem, "wavelength_nm": wl, "intensity": inten}


@app.get("/api/scans/{folder}/download")
async def download(folder: str) -> StreamingResponse:
    d = _run_dir(folder)
    if not d.is_dir():
        raise HTTPException(404, "no such run")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for p in sorted(d.iterdir()):
            if p.is_file() and not p.name.endswith(".tmp"):
                zf.write(p, arcname=f"{folder}/{p.name}")
    buf.seek(0)
    return StreamingResponse(
        buf,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{folder}.zip"'},
    )
