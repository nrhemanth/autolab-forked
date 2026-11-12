"""Starts the gantry worker: the orchestration queue (workflows) and the
Tsubame queue (gantry + Ocean HDX activities, one at a time).

This always drives real hardware. Starting it opens the gantry's serial port
(which resets the Arduino) and the Ocean HDX; stopping it parks the gantry.

    uv run python -m mara_system.worker

Configure via environment (or .env at the repo root):

    TEMPORAL_ADDRESS=localhost:7233
    TSUBAME_PORT=COM6               gantry serial port
    TSUBAME_PLATE_TYPE=Thinfilm_16  key into tsubame_sdk.config.PLATE_TYPES
    TSUBAME_INTEGRATION_US=500000   initial Ocean HDX integration time (us)
    MARA_RESULTS_DIR=results        where spectra are written
    MARA_SKIP_OCEAN_HDX=1           leave the spectrometer untouched; scans
                                    still move the gantry, but record no spectra
"""

from __future__ import annotations

import asyncio
import logging
import os
from datetime import timedelta
from pathlib import Path

from dotenv import load_dotenv
from temporalio.client import Client
from temporalio.worker import Worker

from mara_system.Tsubame.activities import TsubameActivities
from mara_system.workflows import (
    ORCHESTRATION_QUEUE,
    TSUBAME_QUEUE,
    CaptureBackgroundWorkflow,
    ParkGantryWorkflow,
    PLScanWorkflow,
)

load_dotenv()

TEMPORAL_ADDRESS = os.environ.get("TEMPORAL_ADDRESS", "localhost:7233")
TSUBAME_PORT = os.environ.get("TSUBAME_PORT", "COM6")
TSUBAME_PLATE_TYPE = os.environ.get("TSUBAME_PLATE_TYPE", "Thinfilm_16")
TSUBAME_INTEGRATION_US = int(os.environ.get("TSUBAME_INTEGRATION_US", "500000"))
RESULTS_DIR = Path(os.environ.get("MARA_RESULTS_DIR", "results"))
SKIP_OCEAN_HDX = os.environ.get("MARA_SKIP_OCEAN_HDX", "0") == "1"


async def main() -> None:
    logging.basicConfig(level=logging.INFO)
    client = await Client.connect(TEMPORAL_ADDRESS)

    # Print exactly what was resolved, to catch a stale env value, wrong
    # plate type, or an unexpected tsubame_sdk install.
    from tsubame_sdk import config as tsubame_config

    print("Gantry worker starting -- this drives real hardware.")
    print(f"[Tsubame] port={TSUBAME_PORT} MARA_SKIP_OCEAN_HDX={SKIP_OCEAN_HDX} results={RESULTS_DIR.resolve()}")
    print(f"[Tsubame] tsubame_sdk resolved from: {tsubame_config.__file__}")
    print(f"[Tsubame] TSUBAME_PLATE_TYPE={TSUBAME_PLATE_TYPE} -> {tsubame_config.PLATE_TYPES.get(TSUBAME_PLATE_TYPE)}")
    print(f"[Tsubame] PL offset -> {tsubame_config.PLATE_OFFSETS.get(TSUBAME_PLATE_TYPE, {}).get('PL')}")

    tsubame = TsubameActivities(
        port=TSUBAME_PORT,
        plate_type=TSUBAME_PLATE_TYPE,
        results_dir=RESULTS_DIR,
        integration_time_us=TSUBAME_INTEGRATION_US,
        spectrometer_live=not SKIP_OCEAN_HDX,
    )
    tsubame.connect()
    try:
        orchestration_worker = Worker(
            client,
            task_queue=ORCHESTRATION_QUEUE,
            workflows=[PLScanWorkflow, CaptureBackgroundWorkflow, ParkGantryWorkflow],
        )
        tsubame_worker = Worker(
            client,
            task_queue=TSUBAME_QUEUE,
            activities=[
                tsubame.pl_scan,
                tsubame.capture_background,
                tsubame.park_gantry,
                tsubame.zero_gantry,
            ],
            max_concurrent_activities=1,
            # pl_scan heartbeats every second; send them (and pick up Stop
            # requests) at most 2 s apart instead of the 30 s default.
            max_heartbeat_throttle_interval=timedelta(seconds=2),
            default_heartbeat_throttle_interval=timedelta(seconds=2),
        )
        print("Gantry worker started: orchestration + Tsubame queues.")
        await asyncio.gather(orchestration_worker.run(), tsubame_worker.run())
    finally:
        tsubame.close()


if __name__ == "__main__":
    asyncio.run(main())
