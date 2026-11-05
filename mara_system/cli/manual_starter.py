"""Starts a ManualRunWorkflow: one ManualFilmWorkflow child per well, with
no robot activities involved -- synthesis, transfer, PL characterization,
and camera characterization are all done by hand.

Doesn't block waiting for the run to finish (that could take hours/days) --
it starts the workflow, prints the signal commands for each well, and
returns. Send each well's signals as you physically complete that stage,
and check progress any time with manual_status.py.

Usage: uv run python -m mara_system.manual_starter [well ...]
(no wells given -> all 16, A1..D4)
"""

from __future__ import annotations

import asyncio
import sys
import uuid

from temporalio.client import Client

from mara_system.models import all_wells
from mara_system.workflows import ManualRunWorkflow

ORCHESTRATION_QUEUE = "mara-orchestration"


async def main(wells: list[str]) -> None:
    client = await Client.connect("localhost:7233")
    run_id = f"mara-manual-{uuid.uuid4().hex[:8]}"
    print(f"Starting manual run {run_id} for wells: {', '.join(wells)}")

    await client.start_workflow(
        ManualRunWorkflow.run,
        wells,
        id=run_id,
        task_queue=ORCHESTRATION_QUEUE,
    )

    print("\nSignal each well as you complete its stage by hand, e.g.:")
    for well in wells:
        child_id = f"manual-{well}-{run_id}"
        print(f"  temporal workflow signal --workflow-id {child_id} --name mark_synthesized")
        print(f"  temporal workflow signal --workflow-id {child_id} --name mark_pl_characterized "
              f"--input '{{\"peak_wavelength_nm\": 512.3}}'")
        print(f"  temporal workflow signal --workflow-id {child_id} --name mark_camera_characterized "
              f"--input '{{\"image_path\": \"C:/photos/{well}.jpg\"}}'")
    print(f"\nCheck progress any time with: uv run python -m mara_system.manual_status {run_id}")


if __name__ == "__main__":
    wells = sys.argv[1:] or all_wells()
    invalid = [w for w in wells if w not in all_wells()]
    if invalid:
        raise SystemExit(f"Unknown well(s): {', '.join(invalid)}")
    asyncio.run(main(wells))
