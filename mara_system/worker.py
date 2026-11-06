"""Starts all Mara workers.

For local development this runs five workers (orchestration + one per
robot/subsystem) in a single process. In a real deployment, each robot
worker would run as its own process next to that robot's controller
machine -- split the Worker() blocks below into separate scripts/processes
pointed at the same Temporal server address to do that; nothing else
changes.

There is no dry-run/simulated mode -- transfer_film/characterize_film/
activate_heater/camera_capture always drive real hardware, no fake results.
Configure:

    DOBOT_IP=192.168.1.106        (default shown; the arm's real IP -- 192.168.5.1
                                   is only the controller's factory-default address,
                                   see dobot/dobot.py's module docstring)
    TSUBAME_PORT=COM6               (default shown; the gantry's serial port)
    TSUBAME_PLATE_TYPE=Thinfilm_16
    TSUBAME_INTEGRATION_US=500000   (Ocean HDX integration time, microseconds)
    MARA_RESULTS_DIR=results      (where PL spectra + summaries get written)
    IKA_PORT=COM8                 (default shown; the internal/deck IKA RCT 5's serial port)
    IKA_EXTERNAL_PORT=COM9        (default shown; the separate external annealing IKA RCT 5's
                                   serial port, used by TwoStepSynthesisWorkflow only -- see
                                   workflows.py's EXTERNAL_HEATER_QUEUE)
    CAMERA_INDEX=0                (default shown; USB webcam index for camera_capture)
    CAMERA_ZOOM                   (unset by default; optional zoom level)

Per-device skip flags let you leave one physical device untouched while
everything else stays live -- for testing the rest of the rig in isolation
when one device isn't reachable or isn't needed for what's being tested.
None of these fake a result; they just skip touching that device and
return early (StageResult/HeaterResult labeled "skipped", or a real but
reduced result for the spectrometer specifically -- see below):

    MARA_SKIP_DOBOT=1       no connect(), transfer_film/etc. skip the arm
    MARA_SKIP_HEATER=1      no connect(), activate_heater/deactivate_heater
                             skip both IKA hotplates (internal and external)
    MARA_SKIP_OCEAN_HDX=1   no connect(), no background capture, no spectrum
                             capture -- but the Tsubame gantry (and Dobot)
                             still move for real; characterize_film still
                             moves to the well, just returns a StageResult
                             with no spectrum/peak data instead of skipping
                             outright, since the gantry move itself doesn't
                             depend on the spectrometer being attached.

There's no MARA_SKIP_OT2 yet -- upload_and_snap_preflight/start_confirmed_run
feed the deck-confirm-photo gate that MaraBatchWorkflow/OT2ActivateWorkflow/
TwoStepSynthesisWorkflow all pause on, so a stub result there needs more
thought than the leaf-hardware skips above. Point ROBOT_URL at
mara-mock-robot (the FastAPI mock in the real Mara repo) in the meantime if
you need to exercise the pipeline without a real OT-2.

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

from dotenv import load_dotenv
from temporalio.client import Client
from temporalio.worker import Worker

from mara_system.datalab.activities import DatalabActivities
from mara_system.dobot.activities import DobotActivities
from mara_system.hotplate.activities import HeaterActivities
from mara_system.Tsubame.activities import TsubameActivities
from mara_system.ot2.activities import get_run_status, list_new_markers, start_confirmed_run, upload_and_snap_preflight
from mara_system.workflows import (
    DATALAB_QUEUE,
    DOBOT_QUEUE,
    EXTERNAL_HEATER_QUEUE,
    HEATER_QUEUE,
    OT2_QUEUE,
    TSUBAME_QUEUE,
    CameraCaptureMultiWorkflow,
    CameraCaptureWorkflow,
    CaptureBackgroundWorkflow,
    CharacterizeFilmGridWorkflow,
    CharacterizeFilmsWorkflow,
    CharacterizeFilmWorkflow,
    ExternalHeaterActivateWorkflow,
    HeaterActivateWorkflow,
    ManualFilmWorkflow,
    ManualRunWorkflow,
    MaraBatchWorkflow,
    OT2ActivateWorkflow,
    ParkGantryWorkflow,
    PickupWorkflow,
    ScanCameraPlateWorkflow,
    ScanPlPlateGridWorkflow,
    TransferFromExternalHeaterWorkflow,
    TransferToCharacterizationWorkflow,
    TransferToExternalHeaterWorkflow,
    TwoStepFilmWorkflow,
    TwoStepSynthesisWorkflow,
)

ORCHESTRATION_QUEUE = "mara-orchestration"

# Loads .env (gitignored, repo root) into this process's environment before
# any of the os.environ.get() calls below run -- e.g. DATALAB_API_KEY, read
# internally by the datalab-api client itself (see datalab/activities.py),
# not by this file. Doesn't override an already-set real env var (default
# override=False), so `$env:DATALAB_API_KEY = "..."` still wins if set
# directly. A missing .env file is a silent no-op, not an error.
load_dotenv()

DOBOT_IP = os.environ.get("DOBOT_IP", "192.168.1.106")
TSUBAME_PORT = os.environ.get("TSUBAME_PORT", "COM6")
TSUBAME_PLATE_TYPE = os.environ.get("TSUBAME_PLATE_TYPE", "Thinfilm_16")
TSUBAME_INTEGRATION_US = int(os.environ.get("TSUBAME_INTEGRATION_US", "500000"))
RESULTS_DIR = Path(os.environ.get("MARA_RESULTS_DIR", "results"))
# Per-device skip flags -- see this module's own docstring for what each
# one actually does (never a fake result, just "don't touch this device").
SKIP_OCEAN_HDX = os.environ.get("MARA_SKIP_OCEAN_HDX", "0") == "1"
SKIP_HEATER = os.environ.get("MARA_SKIP_HEATER", "0") == "1"
SKIP_DOBOT = os.environ.get("MARA_SKIP_DOBOT", "0") == "1"
CAMERA_INDEX = int(os.environ.get("CAMERA_INDEX", "0"))
CAMERA_ZOOM = float(os.environ["CAMERA_ZOOM"]) if "CAMERA_ZOOM" in os.environ else None
IKA_PORT = os.environ.get("IKA_PORT", "COM8")
IKA_EXTERNAL_PORT = os.environ.get("IKA_EXTERNAL_PORT", "COM9")
# TwoStepSynthesisWorkflow's Datalab status updates (see
# datalab/activities.py) -- defaults to the same instance config.yaml
# points datalab-beholder at. Auth is DATALAB_API_KEY, read automatically
# by the datalab-api client itself (not read here) -- see config.yaml's own
# "# or set DATALAB_API_KEY env var" comment.
DATALAB_URL = os.environ.get("DATALAB_URL", "https://datalab.camsunlab.com")


async def main() -> None:
    logging.basicConfig(level=logging.INFO)
    client = await Client.connect("localhost:7233")

    print("Mara workers starting -- all activities drive real hardware.")
    # Diagnostic: print exactly what this process resolved every skip flag
    # to -- catches a stale/leftover $env: value from an earlier session, or
    # a stale duplicate worker process still running elsewhere with an old
    # value, without having to guess from activity logs after the fact.
    print(f"[Skip flags] MARA_SKIP_DOBOT={SKIP_DOBOT} MARA_SKIP_HEATER={SKIP_HEATER} MARA_SKIP_OCEAN_HDX={SKIP_OCEAN_HDX}")
    # Diagnostic: print exactly what this process resolved TSUBAME_PLATE_TYPE's
    # geometry/offsets to, straight from tsubame_sdk.config -- to catch a stale
    # worker process, a wrong TSUBAME_PLATE_TYPE, or an unexpected tsubame_sdk
    # install (e.g. not the editable ../Tsubame checkout) without guessing.
    from tsubame_sdk import config as _tsubame_config
    print(f"[Tsubame] tsubame_sdk resolved from: {_tsubame_config.__file__}")
    print(f"[Tsubame] TSUBAME_PLATE_TYPE={TSUBAME_PLATE_TYPE} -> {_tsubame_config.PLATE_TYPES.get(TSUBAME_PLATE_TYPE)}")
    print(f"[Tsubame] PL offset -> {_tsubame_config.PLATE_OFFSETS.get(TSUBAME_PLATE_TYPE, {}).get('PL')}")
    print(f"[Tsubame] Camera offset -> {_tsubame_config.PLATE_OFFSETS.get(TSUBAME_PLATE_TYPE, {}).get('Camera')}")

    # Used to be shared with DobotActivities too -- every DANGER_WELLS
    # transfer leg held Tsubame parked via park_for_transfer while the arm
    # moved in, and later just transfer_to_characterization alone (parking
    # the gantry for the whole move, since the characterization plate used
    # to sit on it). Both removed: DANGER_WELLS's legs once the rig's
    # geometry no longer put the Dobot near the Tsubame probe (see
    # DANGER_WELLS's comment in dobot/activities.py), transfer_to_characterization
    # once the characterization plate became its own separate, human-placed
    # plate instead of a gantry-mounted one. DobotActivities no longer takes
    # this lock (or a TsubameActivities reference) at all -- it's kept here
    # only for TsubameActivities' own internal use, serializing its activities
    # against each other.
    arm_lock = asyncio.Lock()

    tsubame_activities = TsubameActivities(
        port=TSUBAME_PORT,
        plate_type=TSUBAME_PLATE_TYPE,
        results_dir=RESULTS_DIR,
        arm_lock=arm_lock,
        integration_time_us=TSUBAME_INTEGRATION_US,
        spectrometer_live=not SKIP_OCEAN_HDX,
        camera_index=CAMERA_INDEX,
        camera_zoom=CAMERA_ZOOM,
    )
    dobot_activities = DobotActivities(ip=DOBOT_IP, live=not SKIP_DOBOT)
    heater_activities = HeaterActivities(port=IKA_PORT, live=not SKIP_HEATER)
    # Second, physically separate IKA RCT 5 -- the external annealing heater
    # TwoStepSynthesisWorkflow drives on EXTERNAL_HEATER_QUEUE. Same
    # HeaterActivities class, its own serial connection/port, gated by the
    # same MARA_SKIP_HEATER flag as the internal one.
    external_heater_activities = HeaterActivities(port=IKA_EXTERNAL_PORT, live=not SKIP_HEATER)
    datalab_activities = DatalabActivities(url=DATALAB_URL)

    dobot_activities.connect()
    tsubame_activities.connect()  # opens the Ocean HDX session; background capture is a separate on-demand activity
    heater_activities.connect()
    external_heater_activities.connect()
    try:
        datalab_activities.connect()
    except Exception as exc:
        # Best-effort, like the webcam in TsubameActivities.connect() -- an
        # unreachable Datalab instance or a missing/bad DATALAB_API_KEY
        # shouldn't take down OT2/Dobot/Tsubame/Heater along with it.
        # update_sample_status will simply fail (self._client stays None)
        # if TwoStepSynthesisWorkflow tries to call it later.
        print(
            f"WARNING: could not connect to Datalab at {DATALAB_URL}: {exc} -- "
            "TwoStepSynthesisWorkflow's status updates will fail until this is fixed. "
            "Check DATALAB_URL/DATALAB_API_KEY and restart the worker to pick up a fix."
        )
    try:
        with ThreadPoolExecutor(max_workers=10) as ot2_pool:
            orchestration_worker = Worker(
                client,
                task_queue=ORCHESTRATION_QUEUE,
                workflows=[
                    MaraBatchWorkflow,
                    PickupWorkflow,
                    TwoStepSynthesisWorkflow,
                    TwoStepFilmWorkflow,
                    ManualRunWorkflow,
                    ManualFilmWorkflow,
                    OT2ActivateWorkflow,
                    TransferToExternalHeaterWorkflow,
                    TransferFromExternalHeaterWorkflow,
                    TransferToCharacterizationWorkflow,
                    CharacterizeFilmWorkflow,
                    CharacterizeFilmsWorkflow,
                    CharacterizeFilmGridWorkflow,
                    CameraCaptureWorkflow,
                    CameraCaptureMultiWorkflow,
                    CaptureBackgroundWorkflow,
                    HeaterActivateWorkflow,
                    ExternalHeaterActivateWorkflow,
                    ParkGantryWorkflow,
                    ScanPlPlateGridWorkflow,
                    ScanCameraPlateWorkflow,
                ],
            )
            ot2_worker = Worker(
                client,
                task_queue=OT2_QUEUE,
                activities=[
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
                    dobot_activities.transfer_to_external_heater,
                    dobot_activities.transfer_from_external_heater,
                    dobot_activities.transfer_to_characterization,
                ],
                max_concurrent_activities=1,
            )
            tsubame_worker = Worker(
                client,
                task_queue=TSUBAME_QUEUE,
                activities=[
                    tsubame_activities.characterize_film,
                    tsubame_activities.characterize_films,
                    tsubame_activities.characterize_film_grid,
                    tsubame_activities.characterize_films_grid,
                    tsubame_activities.camera_capture,
                    tsubame_activities.camera_captures,
                    tsubame_activities.capture_background,
                    tsubame_activities.zero_gantry,
                    tsubame_activities.park_gantry,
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
            # No max_concurrent_activities cap -- unlike every queue above,
            # this isn't a single physical device with a one-at-a-time
            # constraint, just an HTTPS API call.
            datalab_worker = Worker(
                client,
                task_queue=DATALAB_QUEUE,
                activities=[
                    datalab_activities.update_sample_status,
                ],
            )

            print("Mara workers started: orchestration, OT2, DOBOT, Tsubame, Heater (internal), Heater (external), Datalab.")
            await asyncio.gather(
                orchestration_worker.run(),
                ot2_worker.run(),
                dobot_worker.run(),
                tsubame_worker.run(),
                heater_worker.run(),
                external_heater_worker.run(),
                datalab_worker.run(),
            )
    finally:
        dobot_activities.close()
        tsubame_activities.close()
        heater_activities.close()
        datalab_activities.close()
        external_heater_activities.close()


if __name__ == "__main__":
    asyncio.run(main())

