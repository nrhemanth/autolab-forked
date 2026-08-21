"""Starts all Mara workers.

For local development this runs five workers (orchestration + one per
robot/subsystem) in a single process. In a real deployment, each robot
worker would run as its own process next to that robot's controller
machine -- split the Worker() blocks below into separate scripts/processes
pointed at the same Temporal server address to do that; nothing else
changes.

By default transfer_film/characterize_film run as safe simulations (no
hardware touched). To drive the real Dobot E6 + Tsuru gantry + Ocean HDX,
set:

    MARA_LIVE_HARDWARE=1
    DOBOT_IP=192.168.1.106        (default shown; the arm's real IP -- 192.168.5.1
                                   is only the controller's factory-default address,
                                   see dobot/dobot.py's module docstring)
    TSURU_PORT=COM6               (default shown; the gantry's serial port)
    TSURU_PLATE_TYPE=Thinfilm_20
    TSURU_INTEGRATION_US=500000   (Ocean HDX integration time, microseconds)
    MARA_RESULTS_DIR=results      (where PL spectra + summaries get written)
    IKA_PORT=COM8                 (default shown; the internal/deck IKA RCT 5's serial port)
    IKA_EXTERNAL_PORT=COM9        (default shown; the separate external annealing IKA RCT 5's
                                   serial port, used by TwoStepSynthesisWorkflow only -- see
                                   workflows.py's EXTERNAL_HEATER_QUEUE)

Set MARA_SKIP_OCEAN_HDX=1 to drive the Tsuru gantry (and Dobot) for real
while leaving the Ocean HDX spectrometer untouched entirely -- no connect(),
no background capture, no spectrum capture -- for testing when the
spectrometer isn't physically attached. characterize_film still moves the
gantry to the well but returns a StageResult with no spectrum/peak data.

Set MARA_SKIP_HEATER=1 to drive Dobot/Tsuru/camera for real while leaving
both IKA hotplates (internal and external) untouched entirely -- no
connect(), activate_heater runs simulated on both (same as MARA_LIVE_HARDWARE
off) -- for testing everything else when the hotplates/their serial adapters
aren't working or aren't physically attached. MaraBatchWorkflow/
TwoStepSynthesisWorkflow still call activate_heater as normal; it just
completes instantly against a fake setpoint instead of a real one.

Set MARA_SKIP_DOBOT=1 to drive Tsuru (and the heaters, unless also skipped)
for real while leaving the Dobot E6 untouched entirely -- no connect(),
transfer_film/etc. run simulated -- for testing Tsuru gantry/PL/camera work
in isolation when the arm isn't reachable (e.g. powered off, wrong IP,
network down) or you just don't need it for what you're testing. Combine
with MARA_SKIP_HEATER and/or MARA_SKIP_OCEAN_HDX to isolate the gantry
alone.

synthesize_film always runs as a simulation -- it's only used by the older
fully-simulated MaraRunWorkflow/FilmWorkflow demo path. A real batch run
goes through MaraBatchWorkflow instead, which drives the real OT2 over HTTP
via upload_and_snap_preflight/start_confirmed_run/get_run_status/
list_new_markers (mara_system/ot2) -- point ROBOT_URL at either a real robot
or mara-mock-robot (the FastAPI mock in the real Mara repo) when starting
that workflow. MaraBatchWorkflow pauses between the first two, waiting for
an approve_run signal, instead of blocking a terminal on stdin.

Ocean HDX's SDK is a synchronous vendor library, and CapyClient's HTTP calls
are synchronous httpx -- both need to run off the asyncio event loop, hence
the ThreadPoolExecutor passed as activity_executor to the OT2 worker for its
sync activities (transfer_film/characterize_film already offload their own
blocking calls via asyncio.to_thread internally, so they don't need it).
"""

from __future__ import annotations

import asyncio
import logging
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from temporalio.client import Client
from temporalio.worker import Worker

from mara_system.activities import synthesize_film
from mara_system.dobot.activities import DobotActivities
from mara_system.hotplate.activities import HeaterActivities
from mara_system.tsuru.activities import TsuruActivities
from mara_system.ot2.activities import get_run_status, list_new_markers, start_confirmed_run, upload_and_snap_preflight
from mara_system.workflows import (
    DOBOT_QUEUE,
    EXTERNAL_HEATER_QUEUE,
    HEATER_QUEUE,
    OT2_QUEUE,
    TSURU_QUEUE,
    CameraCaptureMultiWorkflow,
    CameraCaptureWorkflow,
    CaptureBackgroundWorkflow,
    CharacterizeFilmGridWorkflow,
    CharacterizeFilmsWorkflow,
    CharacterizeFilmWorkflow,
    ExternalHeaterActivateWorkflow,
    FilmWorkflow,
    HeaterActivateWorkflow,
    ManualFilmWorkflow,
    ManualRunWorkflow,
    MaraBatchWorkflow,
    MaraRunWorkflow,
    OT2ActivateWorkflow,
    ParkGantryWorkflow,
    PickupWorkflow,
    SmokeTestWorkflow,
    TransferAllFromExternalHeaterWorkflow,
    TransferAllToCharacterizationWorkflow,
    TransferAllToExternalHeaterWorkflow,
    TransferFilmWorkflow,
    TransferFromExternalHeaterWorkflow,
    TransferToCharacterizationWorkflow,
    TransferToExternalHeaterWorkflow,
    TwoStepFilmWorkflow,
    TwoStepSynthesisWorkflow,
    ZeroGantryWorkflow,
)

ORCHESTRATION_QUEUE = "mara-orchestration"

LIVE_HARDWARE = os.environ.get("MARA_LIVE_HARDWARE", "0") == "1"
DOBOT_IP = os.environ.get("DOBOT_IP", "192.168.1.106")
TSURU_PORT = os.environ.get("TSURU_PORT", "COM6")
TSURU_PLATE_TYPE = os.environ.get("TSURU_PLATE_TYPE", "Thinfilm_20")
TSURU_INTEGRATION_US = int(os.environ.get("TSURU_INTEGRATION_US", "500000"))
RESULTS_DIR = Path(os.environ.get("MARA_RESULTS_DIR", "results"))
# Set to skip the Ocean HDX spectrometer specifically (no connect(), no
# background-calibration prompt, no spectrum capture) while still driving
# the Tsuru gantry (and Dobot) for real -- for testing when the
# spectrometer isn't physically attached.
SKIP_OCEAN_HDX = os.environ.get("MARA_SKIP_OCEAN_HDX", "0") == "1"
# Set to skip the IKA hotplate specifically (no connect(), activate_heater
# runs simulated) while still driving Dobot/Tsuru/camera for real -- for
# testing when the hotplate/its serial adapter isn't working or attached.
SKIP_HEATER = os.environ.get("MARA_SKIP_HEATER", "0") == "1"
# Set to skip the Dobot E6 specifically (no connect(), transfer_film/etc.
# run simulated) while still driving Tsuru/camera/heaters for real -- for
# testing the gantry in isolation when the arm isn't reachable or isn't
# needed for what's being tested.
SKIP_DOBOT = os.environ.get("MARA_SKIP_DOBOT", "0") == "1"
# camera_capture only drives a real USB webcam when explicitly opted into --
# unlike the spectrometer, there's no existing pipeline step that already
# needs it live, so it defaults off even under MARA_LIVE_HARDWARE.
CAMERA_LIVE = os.environ.get("MARA_CAMERA_LIVE", "0") == "1"
CAMERA_INDEX = int(os.environ.get("CAMERA_INDEX", "0"))
CAMERA_ZOOM = float(os.environ["CAMERA_ZOOM"]) if "CAMERA_ZOOM" in os.environ else None
IKA_PORT = os.environ.get("IKA_PORT", "COM8")
IKA_EXTERNAL_PORT = os.environ.get("IKA_EXTERNAL_PORT", "COM9")


async def main() -> None:
    logging.basicConfig(level=logging.INFO)
    client = await Client.connect("localhost:7233")

    mode = "LIVE HARDWARE" if LIVE_HARDWARE else "dry run (simulated)"
    print(f"Mara workers starting in {mode} mode.")
    # Diagnostic: print exactly what this process resolved TSURU_PLATE_TYPE's
    # geometry/offsets to, straight from tsuru_sdk.config -- to catch a stale
    # worker process, a wrong TSURU_PLATE_TYPE, or an unexpected tsuru_sdk
    # install (e.g. not the editable ../Tsuru checkout) without guessing.
    from tsuru_sdk import config as _tsuru_config
    print(f"[Tsuru] tsuru_sdk resolved from: {_tsuru_config.__file__}")
    print(f"[Tsuru] TSURU_PLATE_TYPE={TSURU_PLATE_TYPE} -> {_tsuru_config.PLATE_TYPES.get(TSURU_PLATE_TYPE)}")
    print(f"[Tsuru] PL offset -> {_tsuru_config.PLATE_OFFSETS.get(TSURU_PLATE_TYPE, {}).get('PL')}")
    print(f"[Tsuru] Camera offset -> {_tsuru_config.PLATE_OFFSETS.get(TSURU_PLATE_TYPE, {}).get('Camera')}")

    # Used to be shared with DobotActivities for every DANGER_WELLS transfer
    # leg (holding Tsuru parked via park_for_transfer while the arm moved in)
    # -- removed 2026-08-17 for those legs once the rig's geometry no longer
    # put the Dobot near the Tsuru probe on any of them (see DANGER_WELLS's
    # comment in dobot/activities.py). Wired back into DobotActivities below
    # for transfer_to_characterization specifically -- the characterization
    # plate sits on the Tsuru gantry, so that leg needs the gantry parked and
    # held there (via this same lock, shared with TsuruActivities) for the
    # whole Dobot move.
    arm_lock = asyncio.Lock()

    tsuru_activities = TsuruActivities(
        port=TSURU_PORT,
        plate_type=TSURU_PLATE_TYPE,
        live=LIVE_HARDWARE,
        results_dir=RESULTS_DIR,
        arm_lock=arm_lock,
        integration_time_us=TSURU_INTEGRATION_US,
        spectrometer_live=not SKIP_OCEAN_HDX,
        camera_live=CAMERA_LIVE,
        camera_index=CAMERA_INDEX,
        camera_zoom=CAMERA_ZOOM,
    )
    dobot_activities = DobotActivities(
        ip=DOBOT_IP, live=LIVE_HARDWARE and not SKIP_DOBOT, tsuru=tsuru_activities, arm_lock=arm_lock
    )
    heater_activities = HeaterActivities(port=IKA_PORT, live=LIVE_HARDWARE and not SKIP_HEATER)
    # Second, physically separate IKA RCT 5 -- the external annealing heater
    # TwoStepSynthesisWorkflow drives on EXTERNAL_HEATER_QUEUE. Same
    # HeaterActivities class, its own serial connection/port, gated by the
    # same live/skip flags as the internal one.
    external_heater_activities = HeaterActivities(port=IKA_EXTERNAL_PORT, live=LIVE_HARDWARE and not SKIP_HEATER)

    dobot_activities.connect()
    tsuru_activities.connect()  # opens the Ocean HDX session; background capture is a separate on-demand activity
    heater_activities.connect()
    external_heater_activities.connect()
    try:
        with ThreadPoolExecutor(max_workers=10) as ot2_pool:
            orchestration_worker = Worker(
                client,
                task_queue=ORCHESTRATION_QUEUE,
                workflows=[
                    MaraRunWorkflow,
                    FilmWorkflow,
                    MaraBatchWorkflow,
                    PickupWorkflow,
                    TwoStepSynthesisWorkflow,
                    TwoStepFilmWorkflow,
                    ManualRunWorkflow,
                    ManualFilmWorkflow,
                    SmokeTestWorkflow,
                    OT2ActivateWorkflow,
                    TransferFilmWorkflow,
                    TransferToExternalHeaterWorkflow,
                    TransferFromExternalHeaterWorkflow,
                    TransferToCharacterizationWorkflow,
                    TransferAllToExternalHeaterWorkflow,
                    TransferAllFromExternalHeaterWorkflow,
                    TransferAllToCharacterizationWorkflow,
                    CharacterizeFilmWorkflow,
                    CharacterizeFilmsWorkflow,
                    CharacterizeFilmGridWorkflow,
                    CameraCaptureWorkflow,
                    CameraCaptureMultiWorkflow,
                    CaptureBackgroundWorkflow,
                    HeaterActivateWorkflow,
                    ExternalHeaterActivateWorkflow,
                    ZeroGantryWorkflow,
                    ParkGantryWorkflow,
                ],
            )
            ot2_worker = Worker(
                client,
                task_queue=OT2_QUEUE,
                activities=[
                    synthesize_film,
                    upload_and_snap_preflight,
                    start_confirmed_run,
                    get_run_status,
                    list_new_markers,
                ],
                activity_executor=ot2_pool,
                max_concurrent_activities=1,
            )
            dobot_worker = Worker(
                client,
                task_queue=DOBOT_QUEUE,
                activities=[
                    dobot_activities.transfer_film,
                    dobot_activities.test_transfer,
                    dobot_activities.transfer_to_external_heater,
                    dobot_activities.transfer_from_external_heater,
                    dobot_activities.transfer_to_characterization,
                ],
                max_concurrent_activities=1,
            )
            tsuru_worker = Worker(
                client,
                task_queue=TSURU_QUEUE,
                activities=[
                    tsuru_activities.characterize_film,
                    tsuru_activities.characterize_films,
                    tsuru_activities.characterize_film_grid,
                    tsuru_activities.camera_capture,
                    tsuru_activities.camera_captures,
                    tsuru_activities.capture_background,
                    tsuru_activities.zero_gantry,
                    tsuru_activities.park_gantry,
                    tsuru_activities.test_park,
                ],
                max_concurrent_activities=1,
            )
            heater_worker = Worker(
                client,
                task_queue=HEATER_QUEUE,
                activities=[
                    heater_activities.activate_heater,
                    heater_activities.deactivate_heater,
                ],
                max_concurrent_activities=1,
            )
            external_heater_worker = Worker(
                client,
                task_queue=EXTERNAL_HEATER_QUEUE,
                activities=[
                    external_heater_activities.activate_heater,
                    external_heater_activities.deactivate_heater,
                ],
                max_concurrent_activities=1,
            )

            print("Mara workers started: orchestration, OT2, DOBOT, Tsuru, Heater (internal), Heater (external).")
            await asyncio.gather(
                orchestration_worker.run(),
                ot2_worker.run(),
                dobot_worker.run(),
                tsuru_worker.run(),
                heater_worker.run(),
                external_heater_worker.run(),
            )
    finally:
        dobot_activities.close()
        tsuru_activities.close()
        heater_activities.close()
        external_heater_activities.close()


if __name__ == "__main__":
    asyncio.run(main())

