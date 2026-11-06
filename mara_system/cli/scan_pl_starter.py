"""Starts a standalone ScanPlPlateGridWorkflow run: a 9-point 3x3 PL grid
scan of every well in a batch CSV, using each well's real sample_id --
for re-running just PL characterization on a plate that already has films
sitting on it (e.g. after cancelling a MaraBatchWorkflow/
TwoStepSynthesisWorkflow run partway through characterization, such as a
collision on the Tsubame gantry), without redoing synthesis/transfer/heater
activation.

Usage:
    uv run python -m mara_system.cli.scan_pl_starter input\\0724_batch_1.csv

Requires the worker (mara_system.worker) already running, and
capture_background to have succeeded at least once this worker session
(e.g. the dashboard's "Capture background" button, after capping the probe)
-- characterize_film_grid refuses to run live otherwise. The CSV is only
read here, client-side, to build the sample list -- the worker never opens
the file itself, so this doesn't need to share a filesystem with it the way
batch_starter.py does.
"""

from __future__ import annotations

import asyncio
import sys
import uuid
from pathlib import Path

from temporalio.client import Client

from mara_system.ot2.timers import build_sample_rows, read_sample_data
from mara_system.workflows import ScanPlPlateGridWorkflow

ORCHESTRATION_QUEUE = "mara-orchestration"


async def main(csv_path: Path) -> int:
    samples = build_sample_rows(read_sample_data(csv_path))

    client = await Client.connect("localhost:7233")
    run_id = f"scan-pl-{uuid.uuid4().hex[:8]}"
    print(f"Starting {run_id}: PL grid scan of {len(samples)} well(s) from {csv_path}")

    results = await client.execute_workflow(
        ScanPlPlateGridWorkflow.run,
        samples,
        id=run_id,
        task_queue=ORCHESTRATION_QUEUE,
    )

    for r in results:
        peak = f"{r.peak_wavelength_nm:.1f}nm @ {r.peak_intensity:.1f}" if r.peak_wavelength_nm is not None else "-"
        print(f"{r.well:>10}  {peak}  {r.duration_seconds:.1f}s")
    return 0


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Usage: uv run python -m mara_system.cli.scan_pl_starter <samples_csv>", file=sys.stderr)
        sys.exit(2)
    csv_path = Path(sys.argv[1])
    if not csv_path.is_file():
        raise SystemExit(f"File {csv_path} not found")
    sys.exit(asyncio.run(main(csv_path)))
