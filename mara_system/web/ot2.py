"""Formulation & drop-cast tab: drives the OT-2 only.

Each run gets a folder under <results>/ot2/:

    batch.csv                  the uploaded batch CSV (written here)
    request.json               what was asked for (written here)
    preflight_formulate.jpg    deck photos (written by the OT-2 worker)
    preflight_drop_cast.jpg

Live progress comes from the OT2BatchWorkflow's status query.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from temporalio.service import RPCError

from mara_system.models import (
    DEFAULT_FORMULATE_PROTOCOL,
    DROP_CAST_PROTOCOL,
    FORMULATE_PROTOCOLS,
    MAX_TIP_INDEX,
    FilmCast,
    OT2BatchRequest,
    safe_name,
)
from mara_system.ot2.batch_csv import parse_batch_csv
from mara_system.web.common import (
    MAX_RUNS_LISTED,
    RESULTS_DIR,
    checked_folder,
    client,
    read_json,
    unique_folder,
    workflow_state,
    write_json,
)
from mara_system.workflows import ORCHESTRATION_QUEUE, OT2ActionWorkflow, OT2BatchWorkflow

OT2_DIR = RESULTS_DIR / "ot2"
STATUS_FILE = "_ot2_status.json"
MAX_CSV_BYTES = 1_000_000
PHOTOS = {"preflight_formulate.jpg", "preflight_drop_cast.jpg"}
ORDERS = {"anneal_desc": "Longest anneal first", "plate": "Plate order (A1 → D4)"}

router = APIRouter(prefix="/api/ot2")


def ot2_status() -> dict | None:
    return read_json(RESULTS_DIR / STATUS_FILE)


@router.get("/options")
async def options() -> dict:
    return {
        "formulate_protocols": list(FORMULATE_PROTOCOLS),
        "default_formulate_protocol": DEFAULT_FORMULATE_PROTOCOL,
        "drop_cast_protocol": DROP_CAST_PROTOCOL,
        "max_tip_index": MAX_TIP_INDEX,
        "orders": ORDERS,
    }


class CsvBody(BaseModel):
    csv_text: str = Field(max_length=MAX_CSV_BYTES)


def _summarize(rows: list[dict], errors: list[str]) -> dict:
    hotcast = sorted({r["hotcast_temperature"] for r in rows})
    anneal = sorted({r["anneal_temperature"] for r in rows})
    return {"rows": rows, "errors": errors, "hotcast_temperatures": hotcast, "anneal_temperatures": anneal}


@router.post("/csv/preview")
async def preview(body: CsvBody) -> dict:
    return _summarize(*parse_batch_csv(body.csv_text))


# -- runs ----------------------------------------------------------------------


class RunBody(BaseModel):
    csv_text: str = Field(max_length=MAX_CSV_BYTES)
    csv_name: str = ""
    name: str = ""
    formulate: bool = True
    formulate_protocol: str = DEFAULT_FORMULATE_PROTOCOL
    drop_cast: bool = True
    film_ids: list[int] = []
    order: str = "anneal_desc"
    tip_offset: int = Field(default=0, ge=0, le=MAX_TIP_INDEX - 1)
    pause_between_films: bool = False


def _plan_films(rows: list[dict], film_ids: list[int], order: str, tip_offset: int) -> list[FilmCast]:
    by_id = {r["film_id"]: r for r in rows}
    unknown = sorted(set(film_ids) - set(by_id))
    if unknown:
        raise HTTPException(400, f"film_num(s) not in the CSV: {', '.join(map(str, unknown))}")
    chosen = [by_id[f] for f in dict.fromkeys(film_ids)]
    if order == "anneal_desc":
        chosen.sort(key=lambda r: (-r["anneal_min"], r["film_id"]))
    else:
        chosen.sort(key=lambda r: r["film_id"])
    films = []
    for r in chosen:
        # Same tip mapping the Q2D runs used (tip = film_num), shifted by
        # tip_offset so a partly used rack can be reused.
        tip = r["film_id"] + tip_offset
        if tip > MAX_TIP_INDEX:
            raise HTTPException(400, f"tip {tip} for {r['film_well']} is past the end of the rack ({MAX_TIP_INDEX}); lower the tip offset")
        films.append(FilmCast(film_id=r["film_id"], well=r["film_well"], sample_id=r["sample_id"], tip_index=tip))
    return films


@router.post("/runs")
async def start_run(body: RunBody) -> dict:
    if not body.formulate and not body.drop_cast:
        raise HTTPException(400, "Choose formulate, drop-cast, or both.")
    if body.formulate and body.formulate_protocol not in FORMULATE_PROTOCOLS:
        raise HTTPException(400, f"unknown formulate protocol {body.formulate_protocol!r}")
    if body.order not in ORDERS:
        raise HTTPException(400, f"order must be one of {list(ORDERS)}")
    rows, errors = parse_batch_csv(body.csv_text)
    if errors:
        raise HTTPException(400, "Fix the batch CSV first: " + "; ".join(errors[:5]))
    films: list[FilmCast] = []
    if body.drop_cast:
        if not body.film_ids:
            raise HTTPException(400, "Select at least one film to drop-cast.")
        films = _plan_films(rows, body.film_ids, body.order, body.tip_offset)

    folder = unique_folder(OT2_DIR, "ot2", body.name)
    d = OT2_DIR / folder
    d.mkdir(parents=True)
    (d / "batch.csv").write_text(body.csv_text.lstrip("﻿"), encoding="utf-8")
    wf_id = f"ot2-batch-{folder}"
    req = OT2BatchRequest(
        run_folder=folder,
        formulate=body.formulate,
        drop_cast=body.drop_cast,
        formulate_protocol=body.formulate_protocol,
        films=films,
        pause_between_films=body.pause_between_films,
    )
    write_json(
        d / "request.json",
        {
            "workflow_id": wf_id,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "name": body.name,
            "csv_name": safe_name(body.csv_name) or "batch.csv",
            "formulate": body.formulate,
            "formulate_protocol": body.formulate_protocol if body.formulate else None,
            "drop_cast": body.drop_cast,
            "order": body.order if body.drop_cast else None,
            "tip_offset": body.tip_offset,
            "pause_between_films": body.pause_between_films,
            "films": [f.__dict__ for f in films],
            "samples": len(rows),
            "hotcast_temperatures": sorted({r["hotcast_temperature"] for r in rows}),
        },
    )
    c = await client()
    await c.start_workflow(OT2BatchWorkflow.run, req, id=wf_id, task_queue=ORCHESTRATION_QUEUE)
    return {"folder": folder, "workflow_id": wf_id}


async def _run_view(folder: str, info: dict, full: bool) -> dict:
    # The list only needs the live stage of runs still going; the detail
    # view also wants the per-film record of failed/stopped runs.
    wf = await workflow_state(info["workflow_id"], query="status" if full else None)
    if not full and wf["status"] == "RUNNING":
        wf = await workflow_state(info["workflow_id"], query="status")
    live = wf.get("query") or wf.get("result") or {}
    status = wf["status"].lower()
    view = {
        "folder": folder,
        "workflow_id": info["workflow_id"],
        "created_at": info.get("created_at"),
        "name": info.get("name"),
        "formulate": info.get("formulate"),
        "formulate_protocol": info.get("formulate_protocol"),
        "drop_cast": info.get("drop_cast"),
        "films_total": len(info.get("films", [])),
        "films_cast": sum(1 for f in live.get("films", []) if f.get("status") == "cast"),
        "status": status,
        "stage": live.get("stage") or ("queued" if status == "running" else status),
        "error": wf.get("error") or live.get("error"),
    }
    if full:
        view.update(
            request=info,
            live=live,
            photos=sorted(p.name for p in (OT2_DIR / folder).glob("preflight_*.jpg")),
        )
    return view


@router.get("/runs")
async def list_runs() -> list[dict]:
    if not OT2_DIR.is_dir():
        return []
    dirs = sorted((d for d in OT2_DIR.iterdir() if (d / "request.json").is_file()), key=lambda d: d.name, reverse=True)
    out = []
    for d in dirs[:MAX_RUNS_LISTED]:
        info = read_json(d / "request.json")
        if info and info.get("workflow_id"):
            out.append(await _run_view(d.name, info, full=False))
    return out


def _info(folder: str) -> dict:
    info = read_json(checked_folder(OT2_DIR, folder) / "request.json")
    if not info or not info.get("workflow_id"):
        raise HTTPException(404, "no such run")
    return info


@router.get("/runs/{folder}")
async def get_run(folder: str) -> dict:
    return await _run_view(folder, _info(folder), full=True)


@router.get("/runs/{folder}/photo/{name}")
async def photo(folder: str, name: str) -> FileResponse:
    if name not in PHOTOS:
        raise HTTPException(404, "no such photo")
    path = checked_folder(OT2_DIR, folder) / name
    if not path.is_file():
        raise HTTPException(404, "photo not taken yet")
    return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": "no-store"})


class ApproveBody(BaseModel):
    approved: bool


async def _signal(folder: str, name: str, *args) -> None:
    c = await client()
    try:
        await c.get_workflow_handle(_info(folder)["workflow_id"]).signal(name, *args)
    except RPCError as exc:
        raise HTTPException(409, f"could not send {name}: {exc}")


@router.post("/runs/{folder}/approve")
async def approve(folder: str, body: ApproveBody) -> dict:
    await _signal(folder, "approve", body.approved)
    return {"approved": body.approved}


@router.post("/runs/{folder}/continue")
async def continue_next(folder: str) -> dict:
    await _signal(folder, "continue_next")
    return {"continued": True}


@router.post("/runs/{folder}/stop")
async def stop(folder: str) -> dict:
    c = await client()
    try:
        await c.get_workflow_handle(_info(folder)["workflow_id"]).cancel()
    except RPCError as exc:
        raise HTTPException(409, f"could not stop: {exc}")
    return {"stopping": True}


# -- manual controls -------------------------------------------------------------


class ActionBody(BaseModel):
    action: str


@router.post("/action")
async def action(body: ActionBody) -> dict:
    if body.action not in ("home", "lights_on", "lights_off", "stop_current"):
        raise HTTPException(400, "unknown action")
    c = await client()
    wf_id = f"ot2-{body.action.replace('_', '-')}-{uuid.uuid4().hex[:8]}"
    await c.start_workflow(OT2ActionWorkflow.run, body.action, id=wf_id, task_queue=ORCHESTRATION_QUEUE)
    return {"workflow_id": wf_id}
