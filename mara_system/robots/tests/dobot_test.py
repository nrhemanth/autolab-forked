"""Standalone smoke test: pick up a film at a cell's inline pickup point and
place it at that cell's external drop point. Reuses the real pipeline's
DobotTransfer (robots/dobot/dobot.py) for the DobotTCP connection, vacuum
tool DOs, hover/settle timings, and [home]/[safe outer] transit points --
just pointed at robots/dobot/inline_A1toD4.json + external_A1toD4.json
(A1_inline/A1_external/...) instead of the drop-cast/film-plate waypoints
(waypoints.json) the real pipeline uses.

Drives the physical arm directly -- there's no simulated mode here, unlike
the Temporal-orchestrated pipeline's transfer_film activity.

Usage:
    uv run python -m mara_system.robots.tests.dobot_test [CELL]   (default: A1)
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from mara_system.robots.dobot.dobot import DobotTransfer

DOBOT_DIR = Path(__file__).parent.parent / "dobot"
INLINE_FILE = DOBOT_DIR / "inline_A1toD4.json"
EXTERNAL_FILE = DOBOT_DIR / "external_A1toD4.json"


def _load_extra_waypoints() -> dict:
    merged = {}
    for path in (INLINE_FILE, EXTERNAL_FILE):
        with open(path) as f:
            for wp in json.load(f):
                merged[wp["name"]] = wp
    return merged


def transfer_inline_to_external(dobot: DobotTransfer, cell: str) -> None:
    """{cell}_inline -> [home]/[safe outer] transit -> {cell}_external,
    using DobotTransfer's own pick/drop choreography (hover -> descend ->
    vacuum -> hover)."""
    pick_name = f"{cell}_inline"
    place_name = f"{cell}_external"
    if pick_name not in dobot._waypoints or place_name not in dobot._waypoints:
        valid = sorted(name[: -len("_inline")] for name in dobot._waypoints if name.endswith("_inline"))
        raise SystemExit(f"Unknown cell {cell!r}. Valid cells: {', '.join(valid)}")

    dobot._move_to_home()
    dobot._move_to_waypoint(pick_name)
    dobot._pick_up_film()
    dobot._move_to_safe_outer()
    dobot._move_to_waypoint(place_name)
    dobot._drop_off_film()
    dobot._move_to_home()


def main() -> int:
    cell = sys.argv[1] if len(sys.argv) > 1 else "A1"
    dobot = DobotTransfer()
    dobot.connect()
    dobot._waypoints.update(_load_extra_waypoints())
    try:
        transfer_inline_to_external(dobot, cell)
    finally:
        dobot.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
