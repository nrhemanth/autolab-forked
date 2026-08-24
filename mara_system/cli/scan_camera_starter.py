"""Starts a standalone ScanCameraPlateWorkflow run: a single continuous
camera sweep of every well in a batch CSV, using each well's real
sample_id -- the camera counterpart of scan_pl_starter.py, for the same
already-transferred-but-not-yet-characterized recovery scenario.

Usage:
    uv run python -m mara_system.cli.scan_camera_starter input\\0724_batch_1.csv

Requires the worker (mara_system.worker) already running with a working USB
webcam (see worker.py's CAMERA_INDEX). Make sure the light is on before
running this -- there's no lights_on gate here, unlike
MaraBatchWorkflow/TwoStepSynthesisWorkflow's batch-level camera sweep, since
this is a manually-triggered one-shot run. The CSV is only read here,
client-side, to build the sample list -- the worker never opens the file
itself.
"""

from __future__ import annotations

import asyncio
import sys
import uuid
from pathlib import Path

from temporalio.client import Client

from mara_system.ot2.timers import build_sample_rows, read_sample_data
from mara_system.workflows import ScanCameraPlateWorkflow

ORCHESTRATION_QUEUE = "mara-orchestration"


async def main(csv_path: Path) -> int:
    samples = build_sample_rows(read_sample_data(csv_path))

    client = await Client.connect("localhost:7233")
    run_id = f"scan-camera-{uuid.uuid4().hex[:8]}"
    print(f"Starting {run_id}: camera sweep of {len(samples)} well(s) from {csv_path}")

    results = await client.execute_workflow(
        ScanCameraPlateWorkflow.run,
        samples,
        id=run_id,
        task_queue=ORCHESTRATION_QUEUE,
    )

    for r in results:
        print(f"{r.well:>10}  {r.image_path or '-'}  {r.duration_seconds:.1f}s")
    return 0


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Usage: uv run python -m mara_system.cli.scan_camera_starter <samples_csv>", file=sys.stderr)
        sys.exit(2)
    csv_path = Path(sys.argv[1])
    if not csv_path.is_file():
        raise SystemExit(f"File {csv_path} not found")
    sys.exit(asyncio.run(main(csv_path)))
