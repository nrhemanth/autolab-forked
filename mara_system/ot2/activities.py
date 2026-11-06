"""OT-2 activities: the only place that does real I/O against the robot (HTTP).

Upload and play are separate activities so DemoWorkflow can pause for the
deck-photo approval signal in between.
"""

from __future__ import annotations

from pathlib import Path

from temporalio import activity

from mara_system.ot2.preflight import snap_deck_photo
from mara_system.ot2.runtime import MaraClient
from mara_system.ot2.shared import (
    DemoInput,
    PreflightHandle,
    RunHandle,
    RunStatusInput,
    StartRunInput,
)

# Must match the variable_name mara_drop_cast.py's add_parameters() registers.
# The two can't share a constant: that file is uploaded to the robot, not
# imported here.
BATCH_CSV_PARAMETER_NAME = "batch_csv"

# MaraClient's 30s default is too short for upload_protocol/create_run: both
# trigger a protocol analysis on the OT-2's own slow compute. Confirmed by a
# real httpx.ReadTimeout during a live run.
SLOW_HTTP_TIMEOUT_SECONDS = 180.0


@activity.defn(name="upload_and_snap_preflight")
def upload_and_snap_preflight(input: DemoInput) -> PreflightHandle:
    """Upload the protocol and film CSV, then save a deck photo for the human
    approving the run. Doesn't play anything. Called with maximum_attempts=1:
    a retry would re-upload and re-snap from scratch."""
    with MaraClient(input.robot_url, timeout=SLOW_HTTP_TIMEOUT_SECONDS) as client:
        client.health()
        protocol = client.upload_protocol(Path(input.protocol_path))
        activity.logger.info(f"uploaded protocol {protocol.id}")

        data_file = client.upload_data_file(Path(input.samples_csv_path))
        activity.logger.info(f"uploaded film CSV as data file {data_file.id}")

        snap_deck_photo(client, image_path=Path(input.preflight_image_path))
        return PreflightHandle(
            protocol_id=protocol.id,
            image_path=input.preflight_image_path,
            batch_csv_file_id=data_file.id,
        )


@activity.defn(name="start_confirmed_run")
def start_confirmed_run(input: StartRunInput) -> RunHandle:
    """Create and play one run of the approved protocol. Called with
    maximum_attempts=1: retrying "play" after an ambiguous failure could
    double-play a run."""
    with MaraClient(input.robot_url, timeout=SLOW_HTTP_TIMEOUT_SECONDS) as client:
        run = client.create_run(
            input.protocol_id,
            run_time_parameters=input.run_time_parameters,
            run_time_parameter_files={BATCH_CSV_PARAMETER_NAME: input.batch_csv_file_id},
        )
        client.run_action(run.id, "play")
        return RunHandle(protocol_id=input.protocol_id, run_id=run.id)


@activity.defn(name="get_run_status")
def get_run_status(input: RunStatusInput) -> str:
    with MaraClient(input.robot_url) as client:
        return client.get_run(input.run_id).status
