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
    TSURU_PORT=COM6               (default shown; the gantry's serial port)
    TSURU_PLATE_TYPE=Thinfilm_16
    TSURU_INTEGRATION_US=500000   (Ocean HDX integration time, microseconds)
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
                             capture -- but the Tsuru gantry (and Dobot)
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
from mara_system.devices import try_connect
from mara_system.dobot.activities import DobotActivities
from mara_system.hotplate.activities import HeaterActivities
from mara_system.ot2.activities import get_run_status, list_new_markers, start_confirmed_run, upload_and_snap_preflight
from mara_system.workflows import (
    DATALAB_QUEUE,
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
TSURU_PORT = os.environ.get("TSURU_PORT", "COM6")
TSURU_PLATE_TYPE = os.environ.get("TSURU_PLATE_TYPE", "Thinfilm_16")
TSURU_INTEGRATION_US = int(os.environ.get("TSURU_INTEGRATION_US", "500000"))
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


# MARA_REQUIRE: comma-separated devices that MUST connect or the worker refuses to start (e.g. "dobot,heater").
# Every other device is optional: if it does not connect, its task queue simply has no worker, so any workflow step
# that needs it waits in Temporal (never a fake result) and Sakaki refuses to start a batch that needs it.
# MARA_SKIP_TSURU=1 leaves the Tsuru/Tsubame gantry (and its spectrometer and webcam) untouched entirely.
REQUIRE = {d.strip() for d in os.environ.get("MARA_REQUIRE", "").split(",") if d.strip()}
SKIP_TSURU = os.environ.get("MARA_SKIP_TSURU", "0") == "1"
# IKA_WATCHDOG_S=60: the hotplates switch themselves off if this worker stops refreshing them for 60 s (crash, PC
# off). Unset = off, until verified on the bench (see hotplate/hp_rct5.py).
IKA_WATCHDOG_S = float(os.environ["IKA_WATCHDOG_S"]) if os.environ.get("IKA_WATCHDOG_S") else None


async def main() -> None:
    logging.basicConfig(level=logging.INFO)
    client = await Client.connect("localhost:7233")
    print(f"[Heater watchdog] IKA_WATCHDOG_S={IKA_WATCHDOG_S or 'off'}")
    print(f"[Skip flags] MARA_SKIP_DOBOT={SKIP_DOBOT} MARA_SKIP_HEATER={SKIP_HEATER} "
          f"MARA_SKIP_OCEAN_HDX={SKIP_OCEAN_HDX} MARA_SKIP_TSURU={SKIP_TSURU}  MARA_REQUIRE={sorted(REQUIRE) or '-'}")

    devices: dict[str, str] = {}
    connected: dict[str, object] = {}

    dobot_activities = DobotActivities(ip=DOBOT_IP, live=not SKIP_DOBOT)
    if try_connect("dobot", dobot_activities, devices):
        connected["dobot"] = dobot_activities

    if SKIP_TSURU:
        devices["tsuru"] = "skipped (MARA_SKIP_TSURU=1)"
    else:
        try:
            # imported here, not at the top: the Tsuru driver (tsuru_sdk) and the OceanDirect SDK are only installed
            # when Tsubame is present (Start-Lab installs ../Tsuru if that folder exists)
            from mara_system.tsuru.activities import TsuruActivities
            from tsuru_sdk import config as _tsuru_config
            print(f"[Tsuru] tsuru_sdk resolved from: {_tsuru_config.__file__}")
            print(f"[Tsuru] TSURU_PLATE_TYPE={TSURU_PLATE_TYPE} -> {_tsuru_config.PLATE_TYPES.get(TSURU_PLATE_TYPE)}")
            tsuru_activities = TsuruActivities(
                port=TSURU_PORT,
                plate_type=TSURU_PLATE_TYPE,
                results_dir=RESULTS_DIR,
                arm_lock=asyncio.Lock(),
                integration_time_us=TSURU_INTEGRATION_US,
                spectrometer_live=not SKIP_OCEAN_HDX,
                camera_index=CAMERA_INDEX,
                camera_zoom=CAMERA_ZOOM,
            )
            if try_connect("tsuru", tsuru_activities, devices):
                connected["tsuru"] = tsuru_activities
        except Exception as exc:
            devices["tsuru"] = f"NOT connected: {type(exc).__name__}: {str(exc)[:160]}"

    heater_activities = HeaterActivities(port=IKA_PORT, live=not SKIP_HEATER, watchdog_s=IKA_WATCHDOG_S)
    if try_connect("heater", heater_activities, devices):
        connected["heater"] = heater_activities
    external_heater_activities = HeaterActivities(port=IKA_EXTERNAL_PORT, live=not SKIP_HEATER,
                                                  watchdog_s=IKA_WATCHDOG_S)
    if try_connect("heater_external", external_heater_activities, devices):
        connected["heater_external"] = external_heater_activities

    datalab_activities = DatalabActivities(url=DATALAB_URL)
    if try_connect("datalab", datalab_activities, devices):
        connected["datalab"] = datalab_activities

    print("\n[Devices] (the OT-2 is reached over HTTP for each run, not held here)")
    for name, state in devices.items():
        print(f"  {name:16s} {state}")
    missing = sorted(d for d in REQUIRE if d not in connected)
    if missing:
        for a in connected.values():
            a.close()
        raise SystemExit(f"required device(s) not connected: {', '.join(missing)} (MARA_REQUIRE)")

    workers = []
    try:
        with ThreadPoolExecutor(max_workers=10) as ot2_pool:
            workers.append(Worker(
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
            ))
            workers.append(Worker(
                client,
                task_queue=OT2_QUEUE,
                activities=[upload_and_snap_preflight, start_confirmed_run, get_run_status, list_new_markers],
                activity_executor=ot2_pool,
                max_concurrent_activities=1,
            ))
            if "dobot" in connected:
                workers.append(Worker(
                    client,
                    task_queue=DOBOT_QUEUE,
                    activities=[
                        dobot_activities.transfer_film,
                        dobot_activities.transfer_to_external_heater,
                        dobot_activities.transfer_from_external_heater,
                        dobot_activities.transfer_to_characterization,
                    ],
                    max_concurrent_activities=1,
                ))
            if "tsuru" in connected:
                t = connected["tsuru"]
                workers.append(Worker(
                    client,
                    task_queue=TSURU_QUEUE,
                    activities=[
                        t.characterize_film,
                        t.characterize_films,
                        t.characterize_film_grid,
                        t.characterize_films_grid,
                        t.camera_capture,
                        t.camera_captures,
                        t.capture_background,
                        t.zero_gantry,
                        t.park_gantry,
                    ],
                    max_concurrent_activities=1,
                ))
            for name, queue in (("heater", HEATER_QUEUE), ("heater_external", EXTERNAL_HEATER_QUEUE)):
                if name in connected:
                    h = connected[name]
                    workers.append(Worker(
                        client,
                        task_queue=queue,
                        activities=[h.activate_heater, h.deactivate_heater],
                        max_concurrent_activities=1,
                    ))
            if "datalab" in connected:
                workers.append(Worker(
                    client,
                    task_queue=DATALAB_QUEUE,
                    activities=[datalab_activities.update_sample_status],
                ))
            queues = [w.task_queue for w in workers]
            print(f"Mara workers started on: {', '.join(queues)}")
            await asyncio.gather(*(w.run() for w in workers))
    finally:
        for a in connected.values():
            try:
                a.close()
            except Exception as exc:
                print(f"WARNING: closing {type(a).__name__} failed: {exc}")


if __name__ == "__main__":
    asyncio.run(main())
