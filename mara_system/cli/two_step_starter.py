"""Starts a real TwoStepSynthesisWorkflow run: activate both hotplates
(internal deck + external anneal), upload + preflight-confirm + play
mara_formulate.py to fill/mix the precursor plate, then upload +
preflight-confirm + play mara_drop_cast.py to hot drop-cast the whole film
plate off that same precursor plate, moving each film to the external
heater as it's cast (longest anneal_min first) and back to the internal
hotplate once its own anneal is done -- see workflows.py's
TwoStepSynthesisWorkflow docstring for the full sequence.

Usage:
    $env:ROBOT_URL = "http://192.168.1.102:31950"
    uv run python -m mara_system.two_step_starter protocols/synthesis/mara_formulate.py protocols/synthesis/mara_drop_cast.py input\\0724_batch_1.csv

samples_csv needs sample_id, anneal_min/anneal_time, anneal_temperature,
hotcast_temperature, plus whatever mara_formulate.py/mara_drop_cast.py's own
_load_sample_data_from_csv expects -- both read the identical CSV
independently. Unlike batch_starter.py's single-hotplate CSV
(sample_id/temperature/anneal_min), this one carries two independent
setpoints: hotcast_temperature (internal/deck hotplate) and
anneal_temperature (external anneal hotplate). This script activates both
heaters -- all samples must share one value for each column (see
ot2/timers.py::hotcast_heater_setpoint/anneal_heater_setpoint), checked
before touching Temporal at all, same as dashboard.py's /runs handler for
MaraBatchWorkflow.

Requires the worker (mara_system.worker) already running. After uploading
each protocol and saving a deck snapshot, the workflow pauses for its own
approve_run signal -- once for mara_formulate.py, then again for
mara_drop_cast.py, e.g.:

    temporal workflow signal --workflow-id <run_id> --name approve_run --input true

Once each well anneals, it's transferred automatically onto its own
characterization plate (see workflows.py's transfer_to_characterization) --
a separate, human-placed plate, not mounted on the Tsubame gantry. Move that
plate onto the gantry by hand, then signal that well's own TwoStepFilmWorkflow
child so grid PL characterization can start:

    temporal workflow signal --workflow-id twostep-<well>-<run_id> --name mark_characterize_ready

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
from mara_system.ot2.timers import anneal_heater_setpoint, build_sample_rows, hotcast_heater_setpoint, read_sample_data
from mara_system.workflows import TwoStepSynthesisWorkflow

ORCHESTRATION_QUEUE = "mara-orchestration"

# mara_formulate.py's own load_labware("corning_48_reservoir_5000ul", ...,
# namespace="custom_beta") call needs this bundled into the upload -- see
# BatchRunInput.labware_paths.
FORMULATE_LABWARE_PATH = (
    Path(__file__).resolve().parents[1]
    / "robot_protocols" / "protocols" / "synthesis" / "labware" / "corning_48_reservoir_5000ul.json"
)


async def main(formulate_protocol_path: Path, drop_cast_protocol_path: Path, csv_path: Path) -> int:
    robot_url = os.environ.get("ROBOT_URL", "http://192.168.1.101:31950")
    rows = read_sample_data(csv_path)
    samples = build_sample_rows(rows)
    # fail fast, before touching Temporal at all
    hotcast_celsius = hotcast_heater_setpoint(rows)
    anneal_celsius = anneal_heater_setpoint(rows)

    batch_input = BatchRunInput(
        robot_url=robot_url,
        protocol_path=str(formulate_protocol_path),
        samples_csv_path=str(csv_path),
        samples=samples,
        heater_celsius=hotcast_celsius,
        drop_cast_protocol_path=str(drop_cast_protocol_path),
        external_heater_celsius=anneal_celsius,
        labware_paths=[str(FORMULATE_LABWARE_PATH)],
    )

    client = await Client.connect("localhost:7233")
    run_id = f"mara-twostep-{uuid.uuid4().hex[:8]}"
    print(
        f"Starting two-step synthesis run {run_id} against {robot_url} "
        f"(hotcast target {hotcast_celsius:.1f} C, anneal target {anneal_celsius:.1f} C)"
    )
    print("(will pause after each of the two uploads -- mara_formulate.py, then mara_drop_cast.py --")
    print(" for its own approve_run signal once you've checked that run's deck photo,")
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
    if len(sys.argv) < 4:
        print(
            "Usage: uv run python -m mara_system.two_step_starter <formulate_protocol_path> <drop_cast_protocol_path> <samples_csv>",
            file=sys.stderr,
        )
        sys.exit(2)
    formulate_protocol_path = Path(sys.argv[1])
    drop_cast_protocol_path = Path(sys.argv[2])
    csv_path = Path(sys.argv[3])
    if not formulate_protocol_path.is_file():
        raise SystemExit(f"File {formulate_protocol_path} not found")
    if not drop_cast_protocol_path.is_file():
        raise SystemExit(f"File {drop_cast_protocol_path} not found")
    if not csv_path.is_file():
        raise SystemExit(f"File {csv_path} not found")
    sys.exit(asyncio.run(main(formulate_protocol_path, drop_cast_protocol_path, csv_path)))
