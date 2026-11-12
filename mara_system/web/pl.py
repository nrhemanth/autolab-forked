"""PL gantry tab: capture a background, run single-point or 3x3-grid PL
scans, watch spectra come in, stop a scan, download the results.

Reads the files the gantry worker writes under MARA_RESULTS_DIR:
_gantry_status.json and <run_folder>/{run.json,points.jsonl,*.csv}.
"""

from __future__ import annotations

import csv
import io
import os
import uuid
import zipfile

from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from temporalio.service import RPCError

from mara_system.models import GRID, SCAN_MODES, ScanRequest, plate_wells, safe_name
from mara_system.web.common import (
    MAX_RUNS_LISTED,
    RESULTS_DIR,
    checked_folder,
    client,
    read_json,
    read_jsonl,
    unique_folder,
    workflow_state,
)
from mara_system.workflows import ORCHESTRATION_QUEUE, CaptureBackgroundWorkflow, ParkGantryWorkflow, PLScanWorkflow

PLATE_TYPE = os.environ.get("TSUBAME_PLATE_TYPE", "Thinfilm_16")
STATUS_FILE = "_gantry_status.json"

router = APIRouter(prefix="/api/pl")
# Scans started from this app but not yet picked up by the worker (no
# run.json on disk yet): folder -> request summary.
_pending: dict[str, dict] = {}


def _default_wells() -> list[str]:
    try:
        from tsubame_sdk.config import PLATE_TYPES

        plate = PLATE_TYPES[PLATE_TYPE]
        return plate_wells(plate.rows, plate.cols)
    except Exception:
        return plate_wells()


def gantry_status() -> dict | None:
    return read_json(RESULTS_DIR / STATUS_FILE)


def gantry_wells() -> list[str]:
    status = gantry_status()
    if status and status.get("wells"):
        return status["wells"]
    return _default_wells()


# -- one-shot actions ----------------------------------------------------------


class BackgroundBody(BaseModel):
    integration_time_ms: float = Field(gt=0, le=60_000)
    probe_capped: bool


@router.post("/background")
async def capture_background(body: BackgroundBody) -> dict:
    if not body.probe_capped:
        raise HTTPException(400, "Confirm the probe is capped / excitation is blocked first.")
    c = await client()
    wf_id = f"pl-background-{uuid.uuid4().hex[:8]}"
    await c.start_workflow(
        CaptureBackgroundWorkflow.run,
        int(round(body.integration_time_ms * 1000)),
        id=wf_id,
        task_queue=ORCHESTRATION_QUEUE,
    )
    return {"workflow_id": wf_id}


@router.post("/park")
async def park() -> dict:
    c = await client()
    wf_id = f"pl-park-{uuid.uuid4().hex[:8]}"
    await c.start_workflow(ParkGantryWorkflow.run, id=wf_id, task_queue=ORCHESTRATION_QUEUE)
    return {"workflow_id": wf_id}


# -- scans ---------------------------------------------------------------------


class ScanBody(BaseModel):
    mode: str
    wells: list[str]
    sample_ids: dict[str, str] = {}
    grid_step_mm: float = 15.0
    name: str = ""


@router.post("/scans")
async def start_scan(body: ScanBody) -> dict:
    if body.mode not in SCAN_MODES:
        raise HTTPException(400, f"mode must be one of {SCAN_MODES}")
    valid = gantry_wells()
    wells = [w for w in valid if w in set(body.wells)]  # plate order, deduped
    unknown = sorted(set(body.wells) - set(valid))
    if unknown:
        raise HTTPException(400, f"unknown well(s): {', '.join(unknown)}")
    if not wells:
        raise HTTPException(400, "select at least one well")
    max_step = (gantry_status() or {}).get("max_grid_step_mm", 15.0)
    if body.mode == GRID and not 0 < body.grid_step_mm <= max_step:
        raise HTTPException(400, f"grid step must be between 0 and {max_step} mm")

    folder = unique_folder(RESULTS_DIR, body.mode, body.name)
    sample_ids = [safe_name(body.sample_ids.get(w, "")) for w in wells]
    req = ScanRequest(mode=body.mode, wells=wells, run_folder=folder, sample_ids=sample_ids, grid_step_mm=body.grid_step_mm)
    c = await client()
    wf_id = f"pl-scan-{folder}"
    await c.start_workflow(PLScanWorkflow.run, req, id=wf_id, task_queue=ORCHESTRATION_QUEUE)
    _pending[folder] = {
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
    count = len(points) if points is not None else len(read_jsonl(RESULTS_DIR / folder / "points.jsonl"))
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
        wf = await workflow_state(info["workflow_id"])
        if wf["status"] not in ("RUNNING", "UNKNOWN"):
            info = {**info, "status": wf["status"].lower(), "error": info.get("error") or wf.get("error")}
            _pending.pop(folder, None)
    return info


@router.get("/scans")
async def list_scans() -> list[dict]:
    runs: dict[str, dict] = {}
    if RESULTS_DIR.is_dir():
        dirs = [d for d in RESULTS_DIR.iterdir() if d.is_dir() and (d / "run.json").is_file()]
        dirs.sort(key=lambda d: d.name, reverse=True)
        for d in dirs[:MAX_RUNS_LISTED]:
            info = read_json(d / "run.json")
            if info:
                runs[d.name] = info
                _pending.pop(d.name, None)
    for folder, info in list(_pending.items()):
        runs.setdefault(folder, info)
    out = []
    for folder in sorted(runs, reverse=True):
        info = await _reconcile(folder, runs[folder])
        out.append(_scan_summary(folder, info))
    return out


@router.get("/scans/{folder}")
async def get_scan(folder: str) -> dict:
    d = checked_folder(RESULTS_DIR, folder)
    info = read_json(d / "run.json") or _pending.get(folder)
    if info is None:
        raise HTTPException(404, "no such run")
    info = await _reconcile(folder, info)
    points = read_jsonl(d / "points.jsonl")
    return {
        **_scan_summary(folder, info, points),
        "sample_ids": info.get("sample_ids", []),
        "grid_step_mm": info.get("grid_step_mm"),
        "plate_type": info.get("plate_type"),
        "integration_time_us": info.get("integration_time_us"),
        "spectrometer_attached": info.get("spectrometer_attached", True),
        "points": points,
    }


@router.post("/scans/{folder}/stop")
async def stop_scan(folder: str) -> dict:
    d = checked_folder(RESULTS_DIR, folder)
    info = read_json(d / "run.json") or _pending.get(folder)
    if not info or not info.get("workflow_id"):
        raise HTTPException(404, "no such run")
    c = await client()
    try:
        await c.get_workflow_handle(info["workflow_id"]).cancel()
    except RPCError as exc:
        raise HTTPException(409, f"could not stop: {exc}")
    return {"stopping": True}


@router.get("/scans/{folder}/spectrum/{stem}")
async def spectrum(folder: str, stem: str) -> dict:
    d = checked_folder(RESULTS_DIR, folder)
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


@router.get("/scans/{folder}/download")
async def download(folder: str) -> StreamingResponse:
    d = checked_folder(RESULTS_DIR, folder)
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
