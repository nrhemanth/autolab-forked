"""Prints a live status/timing table for all films in a run.

Usage: uv run python -m mara_system.status <run_id>
(run_id is the id printed by starter.py, e.g. mara-run-3f9a1c2b)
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
        print("Usage: uv run python -m mara_system.status <run_id>")
        return
    run_id = sys.argv[1]
    client = await Client.connect("localhost:7233")

    print(f"{'Well':<6}{'Status':<16}{'Synth(s)':>10}{'Transfer(s)':>13}{'Char(s)':>10}")
    for well in all_wells():
        handle = client.get_workflow_handle(f"film-{well}-{run_id}")
        try:
            state = await handle.query("status")
        except Exception:
            print(f"{well:<6}{'not started':<16}")
            continue

        timings = state["timings"]
        row = (
            f"{well:<6}"
            f"{state['status']:<16}"
            f"{_fmt(_duration(timings, 'synthesize_start', 'synthesize_end')):>10}"
            f"{_fmt(_duration(timings, 'transfer_start', 'transfer_end')):>13}"
            f"{_fmt(_duration(timings, 'characterize_start', 'characterize_end')):>10}"
        )
        print(row)


if __name__ == "__main__":
    asyncio.run(main())
