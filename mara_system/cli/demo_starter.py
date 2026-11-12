"""Runs the show from one terminal: start the demo, ask a human to approve the
deck photo, then print live progress until every film is done. Needs
mara_system.worker already running.

    uv run python -m mara_system.cli.demo_starter
    uv run python -m mara_system.cli.demo_starter my_films.csv --first-tip 5
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import os
import re
import sys
import uuid
from pathlib import Path

from temporalio.client import Client, WorkflowFailureError

from mara_system.models import all_wells
from mara_system.ot2.shared import DemoInput, SampleRow
from mara_system.workflows import ORCHESTRATION_QUEUE, DemoWorkflow

REPO_ROOT = Path(__file__).resolve().parents[2]
PROTOCOL_PATH = REPO_ROOT / "mara_system" / "robot_protocols" / "protocols" / "synthesis" / "mara_drop_cast.py"
DEFAULT_CSV = REPO_ROOT / "demo_films.csv"
SOURCE_WELL_RE = re.compile(r"^[A-H](?:[1-9]|1[0-2])$")
TIPS_IN_RACK = 96
STATUS_POLL_SECONDS = 1.0

STAGE_LABELS = {
    "drop_casting": "OT-2 drop-casting",
    "transferring": "Dobot transferring",
    "gantry_scan": "Tsubame scanning",
}


def read_films(csv_path: Path) -> list[SampleRow]:
    """Reject a bad CSV here, before anything is uploaded or moved."""
    with csv_path.open(newline="") as f:
        rows = list(csv.DictReader(f))
    if not rows:
        raise ValueError(f"{csv_path} has no films")

    samples = []
    for row in rows:
        film_id = int(row["film_num"])
        if not 1 <= film_id <= len(all_wells()):
            raise ValueError(f"film_num must be 1-{len(all_wells())}, got {film_id}")
        if not SOURCE_WELL_RE.match(row["well"]):
            raise ValueError(f"well must be a plate_96 address like A1, got {row['well']!r}")
        samples.append(SampleRow(sample_id=row["sample_id"], film_id=film_id))

    film_ids = [s.film_id for s in samples]
    if len(set(film_ids)) != len(film_ids):
        raise ValueError(f"film_num values must be unique, got {film_ids}")
    return samples


def build_demo_input(csv_path: Path, first_tip: int) -> DemoInput:
    """Everything that's checked before a run starts, shared with the web UI."""
    samples = read_films(csv_path)
    last_tip = first_tip + len(samples) - 1
    if first_tip < 1 or last_tip > TIPS_IN_RACK:
        raise ValueError(f"tips {first_tip}-{last_tip} don't fit in a {TIPS_IN_RACK}-tip rack")
    return DemoInput(
        robot_url=os.environ.get("ROBOT_URL", "http://192.168.1.102:31950"),
        protocol_path=str(PROTOCOL_PATH),
        samples_csv_path=str(csv_path.resolve()),
        samples=samples,
        preflight_image_path=str(Path("preflight.jpg").resolve()),
        first_tip=first_tip,
    )


async def wait_for_stage_past_upload(handle) -> dict:
    while True:
        status = await handle.query(DemoWorkflow.status)
        if status["stage"] != "uploading":
            return status
        await asyncio.sleep(STATUS_POLL_SECONDS)


async def print_progress(handle) -> None:
    last_line = None
    while True:
        status = await handle.query(DemoWorkflow.status)
        label = STAGE_LABELS.get(status["stage"])
        if label is not None:
            line = f"[film {status['completed'] + 1}/{status['total']}] {label} {status['well']}"
            # A drop-cast stuck on e.g. "paused" or "blocked-by-open-door" needs
            # a human, so show it rather than hiding it behind "drop-casting".
            if status["stage"] == "drop_casting" and status["run_status"]:
                line += f" (OT-2: {status['run_status']})"
            if line != last_line:
                print(line)
                last_line = line
        await asyncio.sleep(STATUS_POLL_SECONDS)


async def main(csv_path: Path, first_tip: int) -> int:
    demo_input = build_demo_input(csv_path, first_tip)
    samples = demo_input.samples
    last_tip = first_tip + len(samples) - 1

    client = await Client.connect("localhost:7233")
    run_id = f"mara-demo-{uuid.uuid4().hex[:8]}"
    wells = ", ".join(all_wells()[s.film_id - 1] for s in samples)
    print(f"Starting {run_id}: films {wells}, tips {first_tip}-{last_tip}, OT-2 at {demo_input.robot_url}")
    print("Uploading protocol and taking the deck photo...")

    handle = await client.start_workflow(
        DemoWorkflow.run,
        demo_input,
        id=run_id,
        task_queue=ORCHESTRATION_QUEUE,
    )

    # Stop waiting on the query if the workflow dies during upload, otherwise
    # e.g. an unreachable OT-2 would leave this polling forever.
    result_task = asyncio.create_task(handle.result())
    stage_task = asyncio.create_task(wait_for_stage_past_upload(handle))
    await asyncio.wait({result_task, stage_task}, return_when=asyncio.FIRST_COMPLETED)

    progress_task = None
    try:
        if not result_task.done():
            status = await stage_task
            print(f"\nCheck the deck photo: {status['image_path']}")
            answer = await asyncio.to_thread(input, "Deck looks right, start the robots? [y/N] ")
            approved = answer.strip().lower() == "y"
            await handle.signal(DemoWorkflow.approve_run, approved)
            if approved:
                progress_task = asyncio.create_task(print_progress(handle))
        results = await result_task
    except WorkflowFailureError as exc:
        print(f"\nDemo stopped: {exc.cause}", file=sys.stderr)
        return 1
    finally:
        stage_task.cancel()
        if progress_task is not None:
            progress_task.cancel()

    print(f"\nDone: {len(samples)} film(s).")
    for result in results:
        print(f"  {result.well}  {result.detail}  {result.duration_seconds:.0f}s")
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Run the three-robot demo.")
    parser.add_argument("csv", nargs="?", type=Path, default=DEFAULT_CSV, help="films CSV (default: demo_films.csv)")
    parser.add_argument("--first-tip", type=int, default=1, help="first tiprack_20 tip to use, 1-96 (default: 1)")
    args = parser.parse_args()
    sys.exit(asyncio.run(main(args.csv, args.first_tip)))
