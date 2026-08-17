"""Starts a SmokeTestWorkflow run: plays robot_protocols/tests/mara_ot2_test.py on
the real OT-2 (upload + preflight-confirm + play, same gate
batch_starter.py uses), then runs the Dobot's tests/dobot_test.py
inline->external transfer and the Tsuru's tests/tsuru_test.py park
sequence -- a quick real-hardware sanity check of all three robots' Temporal
wiring, without a full anneal run or drop-cast waypoints.

Usage:
    $env:ROBOT_URL = "http://192.168.1.102:31950"
    uv run python -m mara_system.smoke_test_starter [cell]

cell is the Dobot test waypoint pair to use (default A1; see
inline_A1toD4.json/external_A1toD4.json for valid cells). Always uses
robot_protocols/tests/mara_ot2_test.py and robot_protocols/home/sample.csv -- unlike
batch_starter.py, this isn't meant to run arbitrary protocols/CSVs.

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

from mara_system.ot2.shared import SmokeTestInput
from mara_system.workflows import SmokeTestWorkflow

ORCHESTRATION_QUEUE = "mara-orchestration"

PROTOCOL_PATH = Path(__file__).parent / "robots" / "tests" / "mara_ot2_test.py"
CSV_PATH = Path(__file__).parent / "robots" / "home" / "sample.csv"


async def main(cell: str) -> int:
    robot_url = os.environ.get("ROBOT_URL", "http://192.168.1.101:31950")

    smoke_input = SmokeTestInput(
        robot_url=robot_url,
        protocol_path=str(PROTOCOL_PATH),
        samples_csv_path=str(CSV_PATH),
        dobot_test_cell=cell,
    )

    client = await Client.connect("localhost:7233")
    run_id = f"mara-smoke-{uuid.uuid4().hex[:8]}"
    print(f"Starting smoke test {run_id} against {robot_url} (dobot cell={cell})")
    print("(will pause after upload for an approve_run signal once you've checked the deck photo)")

    result = await client.execute_workflow(
        SmokeTestWorkflow.run,
        smoke_input,
        id=run_id,
        task_queue=ORCHESTRATION_QUEUE,
    )

    print(result)
    return 0


if __name__ == "__main__":
    if not PROTOCOL_PATH.is_file():
        raise SystemExit(f"File {PROTOCOL_PATH} not found")
    if not CSV_PATH.is_file():
        raise SystemExit(f"File {CSV_PATH} not found")
    cell = sys.argv[1] if len(sys.argv) > 1 else "A1"
    sys.exit(asyncio.run(main(cell)))
