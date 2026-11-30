"""Film synthesis tab: drop-cast on the OT-2, anneal in place, then the Dobot
moves each film off once its anneal ends (FilmSynthesisWorkflow). Only one
robot ever moves at a time; see that workflow's docstring.

Runs live next to the OT-2 runs, in <results>/ot2/<folder>/ (the OT-2 worker
uploads batch.csv from there), with request.json "kind": "synthesis". Each
film's Dobot move is also logged under transfers/<folder>_<well>/. The
deck-photo approve, temperature_ready, stop and photo endpoints are the OT-2
tab's (/api/ot2/runs/<folder>/...), which work for these runs too.
"""

from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from mara_system.models import FILM_WELLS, MAX_TIP_INDEX, TRANSFER_MOVES, FilmCast, SynthesisRequest, safe_name
from mara_system.ot2.batch_csv import MAX_TEMPERATURE_C, assign_sources, parse_batch_csv
from mara_system.web.common import MAX_RUNS_LISTED, client, read_json, unique_folder, workflow_state, write_json
from mara_system.web.ot2 import MAX_CSV_BYTES, OT2_DIR, _read_csv, active_synthesis, ot2_status
from mara_system.web.transfer import dobot_status
from mara_system.workflows import ORCHESTRATION_QUEUE, FilmSynthesisWorkflow

router = APIRouter(prefix="/api/synthesis")
# Moves that take a film off the OT-2 deck.
DECK_MOVES = {k: v for k, v in TRANSFER_MOVES.items() if k.startswith("deck_")}
MAX_ANNEAL_MIN = 24 * 60
TERMINAL_OT2 = {"succeeded", "stopped", "failed"}


@router.get("/options")
async def options() -> dict:
    return {"moves": DECK_MOVES, "max_anneal_min": MAX_ANNEAL_MIN, "max_tip_index": MAX_TIP_INDEX}


class FilmBody(BaseModel):
    film_well: str
    source_well: str
    anneal_min: float = Field(ge=0, le=MAX_ANNEAL_MIN)
    batch: int = Field(ge=0)


class SynthesisBody(BaseModel):
    source_run: str = ""
    csv_text: str = Field(default="", max_length=MAX_CSV_BYTES)
    csv_name: str = ""
    name: str = ""
    films: list[FilmBody]
    batches: list[float]  # deck-hotplate °C per batch
    tip_offset: int = Field(default=0, ge=0, le=MAX_TIP_INDEX - 1)
    move: str = "deck_to_heater"


@router.post("/runs")
async def start(body: SynthesisBody) -> dict:
    if await active_synthesis():
        raise HTTPException(409, "A film synthesis run is already in progress.")
    ot2 = ot2_status() or {}
    run = ot2.get("current_run") or {}
    if run and run.get("status") not in TERMINAL_OT2:
        raise HTTPException(409, f"The OT-2 has an active run ({run.get('status')}). Let it finish or stop it first.")
    if (dobot_status() or {}).get("busy"):
        raise HTTPException(409, "The Dobot is busy. Wait for it, or stop its transfer, first.")
    if body.move not in DECK_MOVES:
        raise HTTPException(400, f"move must be one of {list(DECK_MOVES)}")
    if not body.films:
        raise HTTPException(400, "Select at least one film.")
    if not body.batches or any(not 0 <= t <= MAX_TEMPERATURE_C for t in body.batches):
        raise HTTPException(400, f"Every batch needs a temperature from 0 to {MAX_TEMPERATURE_C:g} °C.")
    wells = [f.film_well.upper() for f in body.films]
    if len(set(wells)) != len(wells):
        raise HTTPException(400, "A film is listed twice.")
    bad = [w for w in wells if w not in FILM_WELLS]
    if bad:
        raise HTTPException(400, f"Not film positions: {', '.join(bad)}")
    if any(f.batch >= len(body.batches) for f in body.films):
        raise HTTPException(400, "A film is in a batch that doesn't exist.")

    csv_text, csv_name = body.csv_text, body.csv_name
    if body.source_run:
        src = read_json(OT2_DIR / safe_name(body.source_run) / "request.json") or {}
        csv_text, csv_name = _read_csv(body.source_run), src.get("csv_name") or "batch.csv"
    if not csv_text.strip():
        raise HTTPException(400, "Pick the formulation run (or a batch CSV) first.")
    csv_text, src_errors = assign_sources(csv_text, {f.film_well.upper(): f.source_well.upper() for f in body.films})
    if src_errors:
        raise HTTPException(400, "Source wells: " + "; ".join(src_errors[:5]))
    rows, errors = parse_batch_csv(csv_text)
    if errors:
        raise HTTPException(400, "Fix the batch CSV first: " + "; ".join(errors[:5]))
    by_well = {r["film_well"]: r for r in rows}

    # Cast order: batch by batch; within a batch, longest anneal first so the
    # films finish annealing as close together as possible.
    order = sorted(body.films, key=lambda f: (f.batch, -f.anneal_min, FILM_WELLS.index(f.film_well.upper())))
    films: list[FilmCast] = []
    for f in order:
        r = by_well[f.film_well.upper()]
        tip = r["film_id"] + body.tip_offset
        if tip > MAX_TIP_INDEX:
            raise HTTPException(400, f"tip {tip} for {r['film_well']} is past the end of the rack ({MAX_TIP_INDEX}); lower the tip offset")
        films.append(FilmCast(film_id=r["film_id"], well=r["film_well"], sample_id=r["sample_id"], tip_index=tip, batch=f.batch))
    used = sorted({f.batch for f in films})
    remap = {b: i for i, b in enumerate(used)}  # drop empty batches
    for f in films:
        f.batch = remap[f.batch]
    temps = [body.batches[b] for b in used]
    anneal_s = [round(f.anneal_min * 60, 1) for f in order]

    folder = unique_folder(OT2_DIR, "synthesis", body.name)
    d = OT2_DIR / folder
    d.mkdir(parents=True)
    (d / "batch.csv").write_text(csv_text, encoding="utf-8")
    wf_id = f"ot2-synth-{folder}"
    write_json(
        d / "request.json",
        {
            "kind": "synthesis",
            "workflow_id": wf_id,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "name": body.name,
            "csv_name": safe_name(csv_name) or "batch.csv",
            "source_run": body.source_run or None,
            "move": body.move,
            "move_label": DECK_MOVES[body.move],
            "tip_offset": body.tip_offset,
            "films": [{**f.__dict__, "anneal_min": a / 60} for f, a in zip(films, anneal_s)],
            "batches": [{"temperature_c": t, "wells": [f.well for f in films if f.batch == i]} for i, t in enumerate(temps)],
        },
    )
    req = SynthesisRequest(run_folder=folder, films=films, batch_temperatures=temps, anneal_seconds=anneal_s, move=body.move)
    c = await client()
    await c.start_workflow(FilmSynthesisWorkflow.run, req, id=wf_id, task_queue=ORCHESTRATION_QUEUE)
    return {"folder": folder, "workflow_id": wf_id}


async def _view(folder: str, info: dict, full: bool) -> dict:
    wf = await workflow_state(info["workflow_id"], query="status" if full else None)
    if not full and wf["status"] == "RUNNING":
        wf = await workflow_state(info["workflow_id"], query="status")
    live = wf.get("query") or wf.get("result") or {}
    status = wf["status"].lower()
    films = live.get("films") or []
    view = {
        "folder": folder,
        "workflow_id": info["workflow_id"],
        "created_at": info.get("created_at"),
        "name": info.get("name"),
        "status": status,
        "stage": live.get("stage") or ("queued" if status == "running" else status),
        "films_total": len(info.get("films", [])),
        "films_cast": sum(1 for f in films if f.get("status") in ("annealing", "moving", "moved", "left on hotplate")),
        "films_moved": sum(1 for f in films if f.get("status") == "moved"),
        "error": wf.get("error") or live.get("error"),
    }
    if full:
        view.update(request=info, live=live, photos=sorted(p.name for p in (OT2_DIR / folder).glob("preflight_*.jpg")))
    return view


def _info(folder: str) -> dict:
    info = read_json(OT2_DIR / safe_name(folder) / "request.json")
    if not info or info.get("kind") != "synthesis" or folder != safe_name(folder):
        raise HTTPException(404, "no such synthesis run")
    return info


@router.get("/runs")
async def list_runs() -> list[dict]:
    if not OT2_DIR.is_dir():
        return []
    out = []
    for d in sorted((d for d in OT2_DIR.iterdir() if (d / "request.json").is_file()), key=lambda d: d.name, reverse=True):
        info = read_json(d / "request.json")
        if info and info.get("kind") == "synthesis" and info.get("workflow_id"):
            out.append(await _view(d.name, info, full=False))
            if len(out) >= MAX_RUNS_LISTED:
                break
    return out


@router.get("/runs/{folder}")
async def get_run(folder: str) -> dict:
    return await _view(folder, _info(folder), full=True)
