"""Standalone smoke test: park the gantry.

Moves to home, then to the gantry's park position (x=0, y=0) -- out of the
way of everything, e.g. so a robot arm can drop off a film. Talks straight to
the firmware's raw `park,<label>,<x>,<y>` serial command (see
tsuru_sdk/connection.py), not tsuru_sdk.Tsuru.home() -- that command isn't
exposed on the Tsuru class (see tsuru/tsuru_gantry.py::park's
docstring), so this is the only place that two-step park sequence lives.

park_sequence() takes an already-open TsuruConnection so it can be reused
against a persistent connection -- mara_system.tsuru.tsuru_gantry.TsuruCharacterize.park()
calls it directly over the worker-owned serial session instead of opening a
second one on the same COM port. Running this file directly opens its own
connection instead.

Usage:
    uv run python -m mara_system.robot_protocols.tests.tsuru_test
"""

from __future__ import annotations

import time

from tsuru_sdk import config
from tsuru_sdk.connection import TsuruConnection

PORT = "COM6"
HOME_X, HOME_Y = config.HOME_POSITIONS["home"]

# Dwell after each leg's own "At park: ..." ack before sending/returning --
# same fix as tsuru_gantry.py's HOME_SETTLE_SECONDS, for the same reason:
# the ack apparently confirms the move was *accepted*, not that the gantry
# has physically arrived. Matters most on the final "At park: park" leg,
# since park_for_transfer (tsuru_gantry.py's park(), called from
# dobot/activities.py's transfer_to_characterization) returns control to
# the Dobot transfer immediately after this function returns -- the
# characterization plate sits on the gantry itself, so without this dwell
# the Dobot could start moving in before the plate has physically finished
# arriving at the park position it's expected to be dropped onto.
PARK_SETTLE_SECONDS = 0.5


def park_sequence(conn: TsuruConnection) -> None:
    if not conn.ping():
        raise RuntimeError(f"No response from Tsuru firmware on {conn.port}")
    print("connected, pong received")

    conn.send(f"park,home,{HOME_X},{HOME_Y}")
    for line in conn.read_until("At park: home"):
        print(line)
    time.sleep(PARK_SETTLE_SECONDS)

    # Park position (x=0, y=0) - out of the way of everything, e.g. for a
    # robot arm to drop off a film.
    conn.send("park,park,0,0")
    for line in conn.read_until("At park: park"):
        print(line)
    time.sleep(PARK_SETTLE_SECONDS)


def main(port: str = PORT) -> None:
    with TsuruConnection(port) as conn:
        park_sequence(conn)


if __name__ == "__main__":
    main()
