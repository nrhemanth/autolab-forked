"""Starts the demo workers. There is no simulated mode: starting this connects
to the real hardware.

On startup this powers on and enables the Dobot and opens the gantry's serial
port. Opening that port resets the Arduino, which makes the gantry's current
physical position the new origin, so push the gantry to its hard-stop corner
BEFORE starting this (see README.md). On shutdown the gantry parks itself.

Optional configuration:

    DOBOT_IP=192.168.1.106
    TSUBAME_PORT=COM6
    TSUBAME_PLATE_TYPE=Thinfilm_16
"""

from __future__ import annotations

import asyncio
import logging
import os
from concurrent.futures import ThreadPoolExecutor

from temporalio.client import Client
from temporalio.worker import Worker

from mara_system.dobot.activities import DobotActivities
from mara_system.ot2.activities import get_run_status, start_confirmed_run, upload_and_snap_preflight
from mara_system.Tsubame.activities import TsubameActivities
from mara_system.workflows import (
    DOBOT_QUEUE,
    ORCHESTRATION_QUEUE,
    OT2_QUEUE,
    TSUBAME_QUEUE,
    DemoWorkflow,
)

DOBOT_IP = os.environ.get("DOBOT_IP", "192.168.1.106")
TSUBAME_PORT = os.environ.get("TSUBAME_PORT", "COM6")
TSUBAME_PLATE_TYPE = os.environ.get("TSUBAME_PLATE_TYPE", "Thinfilm_16")


async def main() -> None:
    logging.basicConfig(level=logging.INFO)
    client = await Client.connect("localhost:7233")

    dobot = DobotActivities(ip=DOBOT_IP)
    tsubame = TsubameActivities(port=TSUBAME_PORT, plate_type=TSUBAME_PLATE_TYPE)

    dobot.connect()
    tsubame.connect()
    try:
        # The OT-2 activities are synchronous httpx calls, so they need a
        # thread pool. The Dobot and gantry activities offload their own
        # blocking calls with asyncio.to_thread.
        with ThreadPoolExecutor(max_workers=4) as ot2_pool:
            workers = [
                Worker(client, task_queue=ORCHESTRATION_QUEUE, workflows=[DemoWorkflow]),
                Worker(
                    client,
                    task_queue=OT2_QUEUE,
                    activities=[upload_and_snap_preflight, start_confirmed_run, get_run_status],
                    activity_executor=ot2_pool,
                    max_concurrent_activities=1,
                ),
                Worker(
                    client,
                    task_queue=DOBOT_QUEUE,
                    activities=[dobot.transfer_film],
                    max_concurrent_activities=1,
                ),
                Worker(
                    client,
                    task_queue=TSUBAME_QUEUE,
                    activities=[tsubame.gantry_scan],
                    max_concurrent_activities=1,
                ),
            ]
            print("Demo workers started: OT-2, Dobot, Tsubame. Waiting for a run.")
            await asyncio.gather(*(worker.run() for worker in workers))
    finally:
        dobot.close()
        tsubame.close()


if __name__ == "__main__":
    asyncio.run(main())
