"""Starts all Mara workers.

For local development this runs five workers (orchestration + one per
robot/subsystem) in a single process. In a real deployment, each robot
worker would run as its own process next to that robot's controller
machine -- split the Worker() blocks below into separate scripts/processes
pointed at the same Temporal server address to do that; nothing else
changes.

By default transfer_film/characterize_film run as safe simulations (no
hardware touched). To drive the real Dobot E6 + Kamome gantry + Ocean HDX,
set:

    MARA_LIVE_HARDWARE=1
    DOBOT_IP=192.168.5.1          (default shown; the arm's real IP)
    KAMOME_PORT=COM3              (default shown; the gantry's serial port)
    KAMOME_PLATE_TYPE=Thinfilm_20
    KAMOME_INTEGRATION_US=500000  (Ocean HDX integration time, microseconds)
    MARA_RESULTS_DIR=results      (where PL spectra + summaries get written)

Set MARA_SKIP_OCEAN_HDX=1 to drive the Kamome gantry (and Dobot) for real
while leaving the Ocean HDX spectrometer untouched entirely -- no connect(),
no background-calibration prompt, no spectrum capture -- for testing when
the spectrometer isn't physically attached. characterize_film still moves
the gantry to the well but returns a StageResult with no spectrum/peak data.

synthesize_film always runs as a simulation -- it's only used by the older
fully-simulated MaraRunWorkflow/FilmWorkflow demo path. A real batch run
goes through MaraBatchWorkflow instead, which drives the real OT2 over HTTP
via preflight_and_start_run/get_run_status/list_new_markers (mara_system/ot2)
-- point ROBOT_URL at either a real robot or mara-mock-robot (the FastAPI
mock in the real Mara repo) when starting that workflow.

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

from mara_system.activities import DobotActivities, KamomeActivities, synthesize_film
from mara_system.ot2.activities import get_run_status, list_new_markers, preflight_and_start_run
from mara_system.workflows import (
    DOBOT_QUEUE,
    KAMOME_QUEUE,
    OT2_QUEUE,
    FilmWorkflow,
    MaraBatchWorkflow,
    MaraRunWorkflow,
    PickupWorkflow,
)

ORCHESTRATION_QUEUE = "mara-orchestration"

LIVE_HARDWARE = os.environ.get("MARA_LIVE_HARDWARE", "0") == "1"
DOBOT_IP = os.environ.get("DOBOT_IP", "192.168.5.1")
KAMOME_PORT = os.environ.get("KAMOME_PORT", "COM3")
KAMOME_PLATE_TYPE = os.environ.get("KAMOME_PLATE_TYPE", "Thinfilm_20")
KAMOME_INTEGRATION_US = int(os.environ.get("KAMOME_INTEGRATION_US", "500000"))
RESULTS_DIR = Path(os.environ.get("MARA_RESULTS_DIR", "results"))
# Set to skip the Ocean HDX spectrometer specifically (no connect(), no
# background-calibration prompt, no spectrum capture) while still driving
# the Kamome gantry (and Dobot) for real -- for testing when the
# spectrometer isn't physically attached.
SKIP_OCEAN_HDX = os.environ.get("MARA_SKIP_OCEAN_HDX", "0") == "1"


async def main() -> None:
    logging.basicConfig(level=logging.INFO)
    client = await Client.connect("localhost:7233")

    mode = "LIVE HARDWARE" if LIVE_HARDWARE else "dry run (simulated)"
    print(f"Mara workers starting in {mode} mode.")

    # Shared so DobotActivities can hold Kamome still (see park_for_transfer)
    # while the arm is transferring into a DANGER_WELLS well. Only works
    # because both robots' activities run in this one process/event loop --
    # if a robot is ever split into its own process (see module docstring),
    # this needs to become a cross-process/Temporal-level lock instead.
    arm_lock = asyncio.Lock()

    kamome_activities = KamomeActivities(
        port=KAMOME_PORT,
        plate_type=KAMOME_PLATE_TYPE,
        live=LIVE_HARDWARE,
        results_dir=RESULTS_DIR,
        arm_lock=arm_lock,
        integration_time_us=KAMOME_INTEGRATION_US,
        spectrometer_live=not SKIP_OCEAN_HDX,
    )
    dobot_activities = DobotActivities(ip=DOBOT_IP, live=LIVE_HARDWARE, kamome=kamome_activities, arm_lock=arm_lock)

    dobot_activities.connect()
    kamome_activities.connect()  # in live mode, blocks on the one-time background-calibration prompt
    try:
        with ThreadPoolExecutor(max_workers=10) as ot2_pool:
            orchestration_worker = Worker(
                client,
                task_queue=ORCHESTRATION_QUEUE,
                workflows=[MaraRunWorkflow, FilmWorkflow, MaraBatchWorkflow, PickupWorkflow],
            )
            ot2_worker = Worker(
                client,
                task_queue=OT2_QUEUE,
                activities=[synthesize_film, preflight_and_start_run, get_run_status, list_new_markers],
                activity_executor=ot2_pool,
                max_concurrent_activities=1,
            )
            dobot_worker = Worker(
                client,
                task_queue=DOBOT_QUEUE,
                activities=[dobot_activities.transfer_film],
                max_concurrent_activities=1,
            )
            kamome_worker = Worker(
                client,
                task_queue=KAMOME_QUEUE,
                activities=[kamome_activities.characterize_film],
                max_concurrent_activities=1,
            )

            print("Mara workers started: orchestration, OT2, DOBOT, Kamome.")
            await asyncio.gather(
                orchestration_worker.run(),
                ot2_worker.run(),
                dobot_worker.run(),
                kamome_worker.run(),
            )
    finally:
        dobot_activities.close()
        kamome_activities.close()


if __name__ == "__main__":
    asyncio.run(main())
