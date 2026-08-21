"""Prints a live status/timing table for all films in a real two-step
synthesis run started via two_step_starter.py (TwoStepFilmWorkflow
instances, not PickupWorkflow -- see batch_status.py for the single-hotplate
real-pipeline equivalent).

Usage: uv run python -m mara_system.two_step_status <run_id>
(run_id is the id printed by two_step_starter.py, e.g. mara-twostep-3f9a1c2b)
"""

from __future__ import annotations

import asyncio
import sys
from datetime import datetime

from temporalio.client import Client

from mara_system.models import all_wells


def _duration(timings: dict, start_key: str, end_key: str) -> float | None:
    start, end = timings.get(start_key), timings.get(end_key)
    if start is None or end is None:
        return None
    return (datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds()


def _fmt(seconds: float | None) -> str:
    return f"{seconds:.1f}" if seconds is not None else "-"


async def main() -> None:
    if len(sys.argv) < 2:
        print("Usage: uv run python -m mara_system.two_step_status <run_id>")
        return
    run_id = sys.argv[1]
    client = await Client.connect("localhost:7233")

    parent_handle = client.get_workflow_handle(run_id)
    stage = None
    try:
        status = await parent_handle.query("status")
        stage = status.get("stage")
        print(f"Run stage: {stage}")
    except Exception as exc:
        print(f"Run not queryable yet ({exc})")

    # TwoStepFilmWorkflow's own child status caps out at "awaiting_camera" --
    # the batch-level camera sweep runs in the parent, after every child has
    # already returned, so camera_start/camera_end/final "done" status only
    # ever show up in the parent's own return value, not the child's live
    # queryable state. Once the run is done, prefer that final result so
    # camera timing/status isn't silently missing from this table.
    final_by_well: dict[str, dict] | None = None
    if stage == "done":
        try:
            results = await parent_handle.result()
            final_by_well = {r["well"]: r for r in results}
        except Exception:
            final_by_well = None

    print(
        f"{'Well':<6}{'Status':<32}{'ExtXfer(s)':>11}{'Anneal(s)':>11}"
        f"{'CharXfer(s)':>12}{'Char(s)':>9}{'Camera(s)':>10}{'Peak(nm)':>10}{'Peak(int)':>11}"
    )
    for well in all_wells():
        if final_by_well is not None and well in final_by_well:
            state = final_by_well[well]
        else:
            handle = client.get_workflow_handle(f"twostep-{well}-{run_id}")
            try:
                state = await handle.query("status")
            except Exception:
                print(f"{well:<6}{'not started':<32}")
                continue

        timings = state["timings"]
        peak_wavelength = state.get("peak_wavelength_nm")
        peak_intensity = state.get("peak_intensity")
        row = (
            f"{well:<6}"
            f"{state['status']:<32}"
            f"{_fmt(_duration(timings, 'ext_heater_transfer_start', 'ext_heater_transfer_end')):>11}"
            f"{_fmt(_duration(timings, 'anneal_start', 'anneal_end')):>11}"
            f"{_fmt(_duration(timings, 'characterization_transfer_start', 'characterization_transfer_end')):>12}"
            f"{_fmt(_duration(timings, 'characterize_start', 'characterize_end')):>9}"
            f"{_fmt(_duration(timings, 'camera_start', 'camera_end')):>10}"
            f"{_fmt(peak_wavelength):>10}"
            f"{_fmt(peak_intensity):>11}"
        )
        print(row)


if __name__ == "__main__":
    asyncio.run(main())
