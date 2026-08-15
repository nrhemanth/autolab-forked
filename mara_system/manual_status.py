"""Prints a live status table for a manual (human-operated) run started via
manual_starter.py -- ManualFilmWorkflow instances advanced by signals, not
driven by robot activities (see status.py/batch_status.py for the
simulated-demo and real-batch equivalents).

Usage: uv run python -m mara_system.manual_status <run_id>
(run_id is the id printed by manual_starter.py, e.g. mara-manual-3f9a1c2b)
"""

from __future__ import annotations

import asyncio
import sys

from temporalio.client import Client

from mara_system.models import all_wells


def _fmt(value: float | None) -> str:
    return f"{value:.1f}" if value is not None else "-"


def _yn(value: str | None) -> str:
    return "yes" if value else "no"


async def main() -> None:
    if len(sys.argv) < 2:
        print("Usage: uv run python -m mara_system.manual_status <run_id>")
        return
    run_id = sys.argv[1]
    client = await Client.connect("localhost:7233")

    print(f"{'Well':<6}{'Status':<16}{'PL':>5}{'Camera':>8}{'Peak(nm)':>10}{'Peak(int)':>11}  {'Image'}")
    for well in all_wells():
        handle = client.get_workflow_handle(f"manual-{well}-{run_id}")
        try:
            state = await handle.query("status")
        except Exception:
            print(f"{well:<6}{'not started':<16}")
            continue

        timings = state["timings"]
        row = (
            f"{well:<6}"
            f"{state['status']:<16}"
            f"{_yn(timings.get('pl_characterize_at')):>5}"
            f"{_yn(timings.get('camera_characterize_at')):>8}"
            f"{_fmt(state.get('peak_wavelength_nm')):>10}"
            f"{_fmt(state.get('peak_intensity')):>11}  "
            f"{state.get('camera_image_path') or '-'}"
        )
        print(row)


if __name__ == "__main__":
    asyncio.run(main())
