"""Transfer tab: drives the Dobot arm only.

Reads the files the Dobot worker writes under MARA_RESULTS_DIR:
_dobot_status.json and transfers/<run_folder>/{run.json,moves.jsonl}.
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel
from temporalio.service import RPCError

from mara_system.models import FILM_WELLS, MAX_TRANSFER_DELAY_SECONDS, TRANSFER_MOVES, TransferRequest, safe_name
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
from mara_system.web.ot2 import refuse_during_synthesis
from mara_system.workflows import DOBOT_ACTIONS, ORCHESTRATION_QUEUE, DobotActionWorkflow, TransferWorkflow

TRANSFER_DIR = RESULTS_DIR / "transfers"
STATUS_FILE = "_dobot_status.json"

router = APIRouter(prefix="/api/transfer")
_pending: dict[str, dict] = {}


def dobot_status() -> dict | None:
    return read_json(RESULTS_DIR / STATUS_FILE)


@router.get("/options")
async def options() -> dict:
    return {"moves": TRANSFER_MOVES, "wells": FILM_WELLS}


class TransferBody(BaseModel):
    move: str
    wells: list[str]
    sample_ids: dict[str, str] = {}
    name: str = ""
    # The browser's pick order; plate order if false.
    keep_order: bool = False
    # Timed run: pickup time per well, in minutes after Start. Every selected
    # well needs one; films then go in time order (ties keep the order above).
    timed: bool = False
    pickup_min: dict[str, float] = {}


@router.post("/runs")
async def start(body: TransferBody) -> dict:
    await refuse_during_synthesis("moving films with the Dobot")
    if body.move not in TRANSFER_MOVES:
        raise HTTPException(400, f"move must be one of {list(TRANSFER_MOVES)}")
    unknown = sorted(set(body.wells) - set(FILM_WELLS))
    if unknown:
        raise HTTPException(400, f"unknown well(s): {', '.join(unknown)}")
    wells = list(dict.fromkeys(body.wells)) if body.keep_order else [w for w in FILM_WELLS if w in set(body.wells)]
    if not wells:
        raise HTTPException(400, "select at least one well")
    due_seconds: list[float] = []
    if body.timed:
        missing = [w for w in wells if body.pickup_min.get(w) is None]
        if missing:
            raise HTTPException(400, f"set a pickup time for {', '.join(missing)}")
        max_min = MAX_TRANSFER_DELAY_SECONDS / 60
        bad = [w for w in wells if not (0 <= body.pickup_min[w] <= max_min)]
        if bad:
            raise HTTPException(400, f"pickup times must be 0 to {max_min:g} min ({', '.join(bad)})")
        wells = sorted(wells, key=lambda w: body.pickup_min[w])  # stable: ties keep their order
        due_seconds = [round(body.pickup_min[w] * 60, 1) for w in wells]
    folder = unique_folder(TRANSFER_DIR, body.move, body.name)
    sample_ids = [safe_name(body.sample_ids.get(w, "")) for w in wells]
    req = TransferRequest(move=body.move, wells=wells, run_folder=folder, sample_ids=sample_ids, due_seconds=due_seconds)
    c = await client()
    wf_id = f"dobot-transfer-{folder}"
    await c.start_workflow(TransferWorkflow.run, req, id=wf_id, task_queue=ORCHESTRATION_QUEUE)
    _pending[folder] = {
        "workflow_id": wf_id,
        "move": body.move,
        "move_label": TRANSFER_MOVES[body.move],
        "wells": wells,
        "sample_ids": sample_ids,
        "due_seconds": due_seconds or None,
        "total": len(wells),
        "start_time": None,
        "status": "queued",
    }
    return {"folder": folder, "workflow_id": wf_id}


async def _reconcile(folder: str, info: dict) -> dict:
    if info.get("status") in ("running", "queued") and info.get("workflow_id"):
        wf = await workflow_state(info["workflow_id"])
        if wf["status"] not in ("RUNNING", "UNKNOWN"):
            info = {**info, "status": wf["status"].lower(), "error": info.get("error") or wf.get("error")}
            _pending.pop(folder, None)
    return info


def _summary(folder: str, info: dict, moves: list[dict]) -> dict:
    return {
        "folder": folder,
        "workflow_id": info.get("workflow_id"),
        "move": info.get("move"),
        "move_label": info.get("move_label") or TRANSFER_MOVES.get(info.get("move"), info.get("move")),
        "wells": info.get("wells", []),
        "sample_ids": info.get("sample_ids", []),
        "total": info.get("total"),
        "done": len(moves),
        "current_well": info.get("current_well"),
        "phase": info.get("phase"),
        "due_seconds": info.get("due_seconds"),
        "due_times": info.get("due_times"),
        "status": info.get("status"),
        "start_time": info.get("start_time"),
        "end_time": info.get("end_time"),
        "error": info.get("error"),
    }


@router.get("/runs")
async def list_runs() -> list[dict]:
    runs: dict[str, dict] = {}
    if TRANSFER_DIR.is_dir():
        dirs = sorted((d for d in TRANSFER_DIR.iterdir() if (d / "run.json").is_file()), key=lambda d: d.name, reverse=True)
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
        out.append(_summary(folder, info, read_jsonl(TRANSFER_DIR / folder / "moves.jsonl")))
    return out


@router.get("/runs/{folder}")
async def get_run(folder: str) -> dict:
    d = checked_folder(TRANSFER_DIR, folder)
    info = read_json(d / "run.json") or _pending.get(folder)
    if info is None:
        raise HTTPException(404, "no such run")
    info = await _reconcile(folder, info)
    moves = read_jsonl(d / "moves.jsonl")
    return {**_summary(folder, info, moves), "moves": moves}


@router.post("/runs/{folder}/stop")
async def stop(folder: str) -> dict:
    d = checked_folder(TRANSFER_DIR, folder)
    info = read_json(d / "run.json") or _pending.get(folder)
    if not info or not info.get("workflow_id"):
        raise HTTPException(404, "no such run")
    c = await client()
    try:
        await c.get_workflow_handle(info["workflow_id"]).cancel()
    except RPCError as exc:
        raise HTTPException(409, f"could not stop: {exc}")
    return {"stopping": True}


class ActionBody(BaseModel):
    action: str


@router.post("/action")
async def action(body: ActionBody) -> dict:
    if body.action not in DOBOT_ACTIONS:
        raise HTTPException(400, "unknown action")
    if body.action in ("home", "gripper_open", "gripper_close"):  # status and clear_alarm don't move it
        await refuse_during_synthesis("moving the Dobot")
    c = await client()
    wf_id = f"dobot-{body.action.replace('_', '-')}-{uuid.uuid4().hex[:8]}"
    await c.start_workflow(DobotActionWorkflow.run, body.action, id=wf_id, task_queue=ORCHESTRATION_QUEUE)
    return {"workflow_id": wf_id}
