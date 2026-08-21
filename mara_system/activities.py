"""OT2 (simulated) activity.

synthesize_film stays a simulated stub, used only by the older fully-simulated
MaraRunWorkflow/FilmWorkflow demo path. Real OT2 orchestration for an actual
batch run goes through MaraBatchWorkflow (workflows.py) and mara_system/ot2/,
which drives the real robot over HTTP -- there's no per-well "synthesize"
activity call in that path, since OT2 synthesizes the whole plate in one
continuous run and TIMER_START markers report each film's readiness. There's
no live version of this activity -- see mara_system/ot2/activities.py for
the real OT2 HTTP calls.

Dobot and Tsuru activities live in their own per-robot packages:
mara_system/dobot/activities.py (transfer_film) and
mara_system/tsuru/activities.py (characterize_film).
"""

from __future__ import annotations

import asyncio
import random
from datetime import datetime, timezone

from temporalio import activity

from mara_system.models import StageResult


async def _simulate_stage(well: str, robot: str, min_seconds: float, max_seconds: float, detail: str) -> StageResult:
    start = datetime.now(timezone.utc)
    duration = random.uniform(min_seconds, max_seconds)
    activity.logger.info(f"[{robot}] (simulated) starting {well} (est {duration:.1f}s)")
    await asyncio.sleep(duration)
    end = datetime.now(timezone.utc)
    activity.logger.info(f"[{robot}] (simulated) finished {well} in {duration:.1f}s")
    return StageResult(
        well=well,
        start_time=start.isoformat(),
        end_time=end.isoformat(),
        duration_seconds=duration,
        detail=detail,
    )


@activity.defn(name="synthesize_film")
async def synthesize_film(well: str) -> StageResult:
    return await _simulate_stage(well, "OT2", 5, 15, "synthesized")
