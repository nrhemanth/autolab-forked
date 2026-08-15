"""Starts a real MaraBatchWorkflow run: upload + preflight-confirm + play
mara_ot2.py on the real OT-2, then transfer + characterize each film as its
anneal timer fires. Temporal-orchestrated replacement for the 3-step manual
sequence (preflight_manual.py -> safe_pickup.py -> pl_characterize.py).

Usage (mirrors preflight_manual.py's argv shape):
    $env:ROBOT_URL = "http://192.168.1.102:31950"
    uv run python -m mara_system.batch_starter protocols/mara_ot2.py input\\0724_batch_1.csv

samples_csv needs sample_id, temperature, anneal_min columns (temperature
isn't used here -- this pipeline doesn't drive a heater -- but the column is
required for compatibility with the same CSVs preflight_manual.py reads).

Requires the worker (mara_system.worker) already running, and a terminal
attached here: preflight_and_start_run blocks on a real "Proceed with run?
[y/N]" prompt after saving a deck snapshot, same as preflight_manual.py.
"""

from __future__ import annotations

import asyncio
import os
import sys
import uuid
from pathlib import Path

from temporalio.client import Client

from mara_system.ot2.shared import BatchRunInput, SampleRow
from mara_system.ot2.timers import read_sample_data
from mara_system.workflows import MaraBatchWorkflow

ORCHESTRATION_QUEUE = "mara-orchestration"


async def main(protocol_path: Path, csv_path: Path) -> int:
    robot_url = os.environ.get("ROBOT_URL", "http://192.168.1.101:31950")
    rows = read_sample_data(csv_path)
    samples = [SampleRow(sample_id=row["sample_id"], anneal_min=float(row["anneal_min"])) for row in rows]

    batch_input = BatchRunInput(
        robot_url=robot_url,
        protocol_path=str(protocol_path),
        samples=samples,
    )

    client = await Client.connect("localhost:7233")
    run_id = f"mara-batch-{uuid.uuid4().hex[:8]}"
    print(f"Starting batch run {run_id} against {robot_url}")
    print("(preflight_and_start_run will block on a deck-confirm prompt -- check the worker's terminal)")

    results = await client.execute_workflow(
        MaraBatchWorkflow.run,
        batch_input,
        id=run_id,
        task_queue=ORCHESTRATION_QUEUE,
    )

    for film in results:
        print(film)
    return 0


if __name__ == "__main__":
    if len(sys.argv) < 3:
        print("Usage: uv run python -m mara_system.batch_starter <protocol_path> <samples_csv>", file=sys.stderr)
        sys.exit(2)
    protocol_path = Path(sys.argv[1])
    csv_path = Path(sys.argv[2])
    if not protocol_path.is_file():
        raise SystemExit(f"File {protocol_path} not found")
    if not csv_path.is_file():
        raise SystemExit(f"File {csv_path} not found")
    sys.exit(asyncio.run(main(protocol_path, csv_path)))
