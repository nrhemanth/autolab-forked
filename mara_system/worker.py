"""Starts the worker for one robot (or several, if listed):

    uv run python -m mara_system.worker gantry   Tsubame gantry + Ocean HDX
    uv run python -m mara_system.worker ot2      OT-2 liquid handler
    uv run python -m mara_system.worker dobot    Dobot E6 arm

Each one drives real hardware; there is no simulation mode.
- gantry: opens the gantry's serial port (which resets the Arduino) and the
  Ocean HDX. Stopping it parks the gantry.
- ot2: makes no move on start. Polls the robot's /health every 10 s for the
  web app; every move comes from the web app.
- dobot: powers on and enables the arm, which doesn't move it.

Every worker also polls the orchestration queue with all workflows
registered, so whichever workers are running can serve the web app.

Configure via environment (or .env at the repo root):

    TEMPORAL_ADDRESS=localhost:7233
    MARA_RESULTS_DIR=results          shared with the web app
    gantry:  TSUBAME_PORT=COM6, TSUBAME_PLATE_TYPE=Thinfilm_16,
             TSUBAME_INTEGRATION_US=500000, MARA_SKIP_OCEAN_HDX=1 (gantry
             moves, no spectra)
    ot2:     ROBOT_URL=http://192.168.1.102:31950
    dobot:   DOBOT_IP=192.168.1.106
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import os
from datetime import timedelta
from pathlib import Path

from dotenv import load_dotenv
from temporalio.client import Client
from temporalio.worker import Worker

from mara_system.workflows import ALL_WORKFLOWS, DOBOT_QUEUE, ORCHESTRATION_QUEUE, OT2_QUEUE, TSUBAME_QUEUE

load_dotenv()

TEMPORAL_ADDRESS = os.environ.get("TEMPORAL_ADDRESS", "localhost:7233")
RESULTS_DIR = Path(os.environ.get("MARA_RESULTS_DIR", "results"))
ROBOTS = ("gantry", "ot2", "dobot")


def _gantry_worker(client: Client, stack: contextlib.ExitStack) -> Worker:
    from tsubame_sdk import config as tsubame_config

    from mara_system.Tsubame.activities import TsubameActivities

    port = os.environ.get("TSUBAME_PORT", "COM6")
    plate_type = os.environ.get("TSUBAME_PLATE_TYPE", "Thinfilm_16")
    integration_us = int(os.environ.get("TSUBAME_INTEGRATION_US", "500000"))
    skip_hdx = os.environ.get("MARA_SKIP_OCEAN_HDX", "0") == "1"

    # Print exactly what was resolved, to catch a stale env value, wrong
    # plate type, or an unexpected tsubame_sdk install.
    print(f"[Tsubame] port={port} MARA_SKIP_OCEAN_HDX={skip_hdx} results={RESULTS_DIR.resolve()}")
    print(f"[Tsubame] tsubame_sdk resolved from: {tsubame_config.__file__}")
    print(f"[Tsubame] TSUBAME_PLATE_TYPE={plate_type} -> {tsubame_config.PLATE_TYPES.get(plate_type)}")
    print(f"[Tsubame] PL offset -> {tsubame_config.PLATE_OFFSETS.get(plate_type, {}).get('PL')}")

    tsubame = TsubameActivities(
        port=port,
        plate_type=plate_type,
        results_dir=RESULTS_DIR,
        integration_time_us=integration_us,
        spectrometer_live=not skip_hdx,
    )
    tsubame.connect()
    stack.callback(tsubame.close)
    return Worker(
        client,
        task_queue=TSUBAME_QUEUE,
        activities=[tsubame.pl_scan, tsubame.capture_background, tsubame.park_gantry, tsubame.zero_gantry],
        max_concurrent_activities=1,
        # pl_scan heartbeats every second; send them (and pick up Stop
        # requests) at most 2 s apart instead of the 30 s default.
        max_heartbeat_throttle_interval=timedelta(seconds=2),
        default_heartbeat_throttle_interval=timedelta(seconds=2),
    )


def _ot2_worker(client: Client, stack: contextlib.ExitStack, background: list) -> Worker:
    from mara_system.ot2.activities import OT2Activities

    robot_url = os.environ.get("ROBOT_URL", "http://192.168.1.102:31950")
    ot2 = OT2Activities(robot_url=robot_url, results_dir=RESULTS_DIR)
    info = ot2.write_status()
    if info["reachable"]:
        print(f"[OT-2] {robot_url} reachable ({info['robot_name']}); current run: {info['current_run']}")
    else:
        print(f"[OT-2] WARNING: {robot_url} not reachable yet ({info['error']}). The worker keeps polling.")
    background.append(ot2.poll_status_forever())
    stack.callback(lambda: ot2.write_status(online=False))
    return Worker(
        client,
        task_queue=OT2_QUEUE,
        activities=[
            ot2.prepare,
            ot2.start_run,
            ot2.run_state,
            ot2.list_markers,
            ot2.stop_run,
            ot2.home,
            ot2.set_lights,
        ],
        max_concurrent_activities=1,
    )


def _dobot_worker(client: Client, stack: contextlib.ExitStack) -> Worker:
    from mara_system.dobot.activities import DobotActivities

    ip = os.environ.get("DOBOT_IP", "192.168.1.106")
    print(f"[DOBOT] connecting to {ip} (PowerOn + EnableRobot, no motion)...")
    dobot = DobotActivities(ip=ip, results_dir=RESULTS_DIR)
    dobot.connect()
    stack.callback(dobot.close)
    return Worker(
        client,
        task_queue=DOBOT_QUEUE,
        activities=[dobot.transfer, dobot.status, dobot.home, dobot.clear_alarm, dobot.gripper],
        max_concurrent_activities=1,
        max_heartbeat_throttle_interval=timedelta(seconds=2),
        default_heartbeat_throttle_interval=timedelta(seconds=2),
    )


async def main(robots: list[str]) -> None:
    logging.basicConfig(level=logging.INFO)
    client = await Client.connect(TEMPORAL_ADDRESS)
    print(f"Starting worker for: {', '.join(robots)} -- this drives real hardware.")

    background: list = []
    with contextlib.ExitStack() as stack:
        workers = []
        if "gantry" in robots:
            workers.append(_gantry_worker(client, stack))
        if "ot2" in robots:
            workers.append(_ot2_worker(client, stack, background))
        if "dobot" in robots:
            workers.append(_dobot_worker(client, stack))
        workers.append(Worker(client, task_queue=ORCHESTRATION_QUEUE, workflows=ALL_WORKFLOWS))
        print(f"Worker started: {', '.join(robots)} + orchestration queue.")
        await asyncio.gather(*(w.run() for w in workers), *background)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Start the Temporal worker for one or more robots (real hardware).")
    parser.add_argument("robots", nargs="+", choices=ROBOTS, help="which robot(s) this worker drives")
    args = parser.parse_args()
    try:
        asyncio.run(main(list(dict.fromkeys(args.robots))))
    except KeyboardInterrupt:
        pass
