"""Starts a real TwoStepSynthesisWorkflow run: activate the internal hotplate,
upload + preflight-confirm + play mara_ot2.py to dropcast the whole plate,
then move every film to the external heater (longest anneal_min first),
anneal off-deck, and move each back to the internal hotplate once its own
anneal is done -- see workflows.py's TwoStepSynthesisWorkflow docstring for
the full sequence.

Usage (same argv shape as batch_starter.py):
    $env:ROBOT_URL = "http://192.168.1.102:31950"
    uv run python -m mara_system.two_step_starter protocols/mara_ot2.py input\\0724_batch_1.csv

samples_csv needs the same columns batch_starter.py's does (sample_id,
temperature, anneal_min/anneal_time, plus whatever mara_ot2.py's own
_load_sample_data_from_csv expects). Unlike batch_starter.py, this script
does activate the heater -- all samples must share one temperature value
(see ot2/timers.py::heater_setpoint), checked before touching Temporal at
all, same as dashboard.py's /runs handler for MaraBatchWorkflow.

Requires the worker (mara_system.worker) already running. After uploading
the protocol and saving a deck snapshot, the workflow pauses for an
approve_run signal, e.g.:

    temporal workflow signal --workflow-id <run_id> --name approve_run --input true

Once each well anneals and is moved back to the internal hotplate, it waits
for a human to move it onto the characterization plate by hand and confirm,
e.g.:

    temporal workflow signal --workflow-id twostep-A1-<run_id> --name mark_moved_to_characterization

Once every well's PL read is done, the run pauses again for a human to turn
the light on before the camera sweep:

    temporal workflow signal --workflow-id <run_id> --name confirm_lights_on

Use two_step_status.py to watch progress and know when each signal is due.
"""

from __future__ import annotations

import asyncio
import os
import sys
import uuid
from pathlib import Path

from temporalio.client import Client

from mara_system.ot2.shared import BatchRunInput
from mara_system.ot2.timers import build_sample_rows, heater_setpoint, read_sample_data
from mara_system.workflows import TwoStepSynthesisWorkflow

ORCHESTRATION_QUEUE = "mara-orchestration"


async def main(protocol_path: Path, csv_path: Path) -> int:
    robot_url = os.environ.get("ROBOT_URL", "http://192.168.1.101:31950")
    rows = read_sample_data(csv_path)
    samples = build_sample_rows(rows)
    heater_celsius = heater_setpoint(rows)  # fail fast, before touching Temporal at all

    batch_input = BatchRunInput(
        robot_url=robot_url,
        protocol_path=str(protocol_path),
        samples_csv_path=str(csv_path),
        samples=samples,
        heater_celsius=heater_celsius,
    )

    client = await Client.connect("localhost:7233")
    run_id = f"mara-twostep-{uuid.uuid4().hex[:8]}"
    print(f"Starting two-step synthesis run {run_id} against {robot_url} (heater target {heater_celsius:.1f} C)")
    print("(will pause after upload for an approve_run signal once you've checked the deck photo,")
    print(" then per-well for mark_moved_to_characterization once each film is on the internal hotplate,")
    print(" then once for confirm_lights_on once every well's PL read is done -- see two_step_status.py)")

    results = await client.execute_workflow(
        TwoStepSynthesisWorkflow.run,
        batch_input,
        id=run_id,
        task_queue=ORCHESTRATION_QUEUE,
    )

    for film in results:
        print(film)
    return 0


if __name__ == "__main__":
    if len(sys.argv) < 3:
        print("Usage: uv run python -m mara_system.two_step_starter <protocol_path> <samples_csv>", file=sys.stderr)
        sys.exit(2)
    protocol_path = Path(sys.argv[1])
    csv_path = Path(sys.argv[2])
    if not protocol_path.is_file():
        raise SystemExit(f"File {protocol_path} not found")
    if not csv_path.is_file():
        raise SystemExit(f"File {csv_path} not found")
    sys.exit(asyncio.run(main(protocol_path, csv_path)))
