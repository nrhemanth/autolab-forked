"""Mara manual web app: one tab per robot.

    PL gantry               Tsubame gantry + Ocean HDX (web/pl.py)
    Formulation & drop-cast OT-2 liquid handler        (web/ot2.py)
    Transfer                Dobot arm                  (web/transfer.py)

    uv run python -m mara_system.web          -> http://localhost:8001

Needs a Temporal server, plus the worker for each robot you want to use
(uv run python -m mara_system.worker gantry|ot2|dobot). The app never talks
to hardware itself: it starts workflows and reads the files the workers
write under MARA_RESULTS_DIR, so it must run on the same machine (or see the
same results folder) as the workers.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from temporalio.service import RPCError

from mara_system.models import FILM_WELLS
from mara_system.web import ot2, pl, synthesis, transfer
from mara_system.web.common import RESULTS_DIR, TEMPORAL_ADDRESS, queue_online, reset_client, workflow_state
from mara_system.workflows import DOBOT_QUEUE, OT2_QUEUE, TSUBAME_QUEUE

WEB_DIR = Path(__file__).parent
QUEUES = {"gantry": TSUBAME_QUEUE, "ot2": OT2_QUEUE, "dobot": DOBOT_QUEUE}
WORKFLOW_PREFIXES = ("pl-", "ot2-", "dobot-")

app = FastAPI(title="Mara manual")
app.include_router(pl.router)
app.include_router(ot2.router)
app.include_router(transfer.router)
app.include_router(synthesis.router)
app.mount("/static", StaticFiles(directory=WEB_DIR / "static"), name="static")


@app.get("/")
async def index() -> FileResponse:
    return FileResponse(WEB_DIR / "index.html", headers={"Cache-Control": "no-cache"})


def _with_staleness(status: dict | None, online: bool) -> dict | None:
    if status is None:
        return None
    return status if online else {**status, "stale": True}


@app.get("/api/status")
async def status() -> dict:
    temporal_ok = True
    workers = dict.fromkeys(QUEUES, False)
    try:
        results = await asyncio.gather(*(queue_online(q) for q in QUEUES.values()))
        workers = dict(zip(QUEUES, results))
    except HTTPException:
        temporal_ok = False
    except RPCError:
        temporal_ok = False
        reset_client()
    return {
        "temporal": temporal_ok,
        "temporal_address": TEMPORAL_ADDRESS,
        "workers": workers,
        "gantry": _with_staleness(pl.gantry_status(), workers["gantry"]),
        "ot2": _with_staleness(ot2.ot2_status(), workers["ot2"]),
        "dobot": _with_staleness(transfer.dobot_status(), workers["dobot"]),
        "wells": pl.gantry_wells(),
        "film_wells": FILM_WELLS,
        "results_dir": str(RESULTS_DIR.resolve()),
    }


@app.get("/api/workflows/{workflow_id}")
async def workflow(workflow_id: str) -> dict:
    """Poll a one-shot action (background, park, home, lights, ...)."""
    if not workflow_id.startswith(WORKFLOW_PREFIXES):
        raise HTTPException(400, "unknown workflow")
    return await workflow_state(workflow_id)
