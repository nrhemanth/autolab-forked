"""Starts a real MaraBatchWorkflow run: upload + preflight-confirm + play
mara_ot2.py on the real OT-2, then transfer + characterize each film as its
anneal timer fires. Temporal-orchestrated replacement for the 3-step manual
sequence (preflight_manual.py -> safe_pickup.py -> pl_characterize.py).

Usage (mirrors preflight_manual.py's argv shape):
    $env:ROBOT_URL = "http://192.168.1.102:31950"
    uv run python -m mara_system.batch_starter protocols/mara_ot2.py input\\0724_batch_1.csv

samples_csv needs sample_id, temperature, anneal_min columns (temperature
isn't used here -- this pipeline doesn't drive a heater -- but the column is
required for compatibility with the same CSVs preflight_manual.py reads;
anneal_time also works as an alias for anneal_min). The same file is
uploaded to the OT-2 as mara_ot2.py's batch_csv runtime parameter -- see
ot2/activities.py -- so it also needs whatever columns mara_ot2.py's own
_load_sample_data_from_csv expects (film_num, film_well, well, PbI2_vol,
MAI_vol, BAAc_vol, ...). One CSV, no more copy-pasting its contents into
mara_ot2.py's BATCH_CSV by hand.

Requires the worker (mara_system.worker) already running. After uploading
the protocol and saving a deck snapshot, the workflow pauses and waits for
an approve_run signal -- send it once you've checked the photo, e.g.:

    temporal workflow signal --workflow-id <run_id> --name approve_run --input true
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
        samples_csv_path=str(csv_path),
        samples=samples,
    )

    client = await Client.connect("localhost:7233")
    run_id = f"mara-batch-{uuid.uuid4().hex[:8]}"
    print(f"Starting batch run {run_id} against {robot_url}")
    print("(will pause after upload for an approve_run signal once you've checked the deck photo)")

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
