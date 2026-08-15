"""Dobot Magician E6 pick-and-place, ported from the DOBOT demo repo
(safe_pickup.py + dobot_utils.py) into a reusable class.

Sequence per film: home -> hover over drop-cast waypoint -> pick up
(vacuum) -> safe-outer -> hover over film-plate waypoint -> drop off
(vacuum release + nudge) -> home. Waypoints (joint + cartesian pose per
named point) come from waypoints.json, recorded via the DOBOT repo's
waypoint_recorder.py against the real arm -- all 16 wells (A1-D4) already
have both a "[<cell> drop cast]" and "[<cell> film plate]" point recorded.

The connection is meant to be opened once per worker process and reused
across every film in a run -- connecting/enabling per call would be slow
and there's no need for it, unlike Tsuru's serial port which loses its
calibrated state if reopened mid-run (see tsuru_gantry.py).
"""

from __future__ import annotations

import json
import time
from pathlib import Path

from DobotTCP import Dobot

DEFAULT_IP = "192.168.1.106"
DEFAULT_PORT = 29999
VACUUM_TOOL_DO = 1  # ToolDO channel driving the vacuum solenoid valve
BLOWOFF_TOOL_DO = 2  # ToolDO channel driving the release/blow-off valve

WAYPOINTS_FILE = Path(__file__).parent / "waypoints.json"
HOME_NAME = "[home]"
SAFE_OUTER_NAME = "[safe outer]"  # always transit through this, never straight home<->target
HOVER_HEIGHT = 50.0  # mm above the recorded pose to approach/retreat from
PICK_EXTRA_DEPTH = 5.0  # mm further down than the recorded pose, so the vacuum cup seals
SETTLE_SECONDS = 0.3  # pause after (de)activating the vacuum before moving again
GRIP_SETTLE_SECONDS = 2.0  # longer pause after gripping, to let the vacuum seal build before lifting
NUDGE_DISTANCE = 4.0  # mm, small side-to-side shake to break a stuck film loose on release
IDLE_MODE = "5"  # ROBOT_MODE_ENABLE: enabled and idle (queued motion has finished)
MOVE_POLL_SECONDS = 0.1
MOVE_TIMEOUT_SECONDS = 15.0


def load_waypoints(path: Path = WAYPOINTS_FILE) -> dict:
    with open(path) as f:
        return {wp["name"]: wp for wp in json.load(f)}


def _pose_str(pose, z: float | None = None) -> str:
    x, y, pz, rx, ry, rz = pose
    if z is not None:
        pz = z
    return f"pose={{{x},{y},{pz},{rx},{ry},{rz}}}"


class DobotTransfer:
    """Persistent Dobot E6 session for the whole run. Call connect() once,
    then transfer(cell) per film, then close() when the run is done."""

    def __init__(self, ip: str = DEFAULT_IP, port: int = DEFAULT_PORT):
        self.ip = ip
        self.port = port
        self._robot: Dobot | None = None
        self._waypoints: dict | None = None

    def connect(self) -> None:
        self._robot = Dobot(ip=self.ip, port=self.port)
        self._robot.Connect()
        err, _rsp, _cmd = self._robot.EnableRobot()
        if not err.startswith("No error"):
            raise RuntimeError(f"EnableRobot failed: {err}")
        self._waypoints = load_waypoints()

    def close(self) -> None:
        if self._robot is not None:
            self._robot.Disconnect()
            self._robot = None

    def __enter__(self) -> "DobotTransfer":
        self.connect()
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    # ------------------------------------------------------------------
    def _wait_until_idle(self) -> None:
        elapsed = 0.0
        mode = None
        while elapsed < MOVE_TIMEOUT_SECONDS:
            _, mode, _ = self._robot.RobotMode()
            if mode == IDLE_MODE:
                return
            time.sleep(MOVE_POLL_SECONDS)
            elapsed += MOVE_POLL_SECONDS
        raise TimeoutError(f"Robot did not report idle within {MOVE_TIMEOUT_SECONDS}s (last mode={mode})")

    def _vacuum_grip(self) -> None:
        self._robot.ToolDO(BLOWOFF_TOOL_DO, 0)
        self._robot.ToolDO(VACUUM_TOOL_DO, 1)

    def _vacuum_release(self) -> None:
        self._robot.ToolDO(VACUUM_TOOL_DO, 0)
        self._robot.ToolDO(BLOWOFF_TOOL_DO, 1)

    def _vacuum_neutral(self) -> None:
        self._robot.ToolDO(VACUUM_TOOL_DO, 0)
        self._robot.ToolDO(BLOWOFF_TOOL_DO, 0)

    def _nudge(self) -> None:
        for dx in (NUDGE_DISTANCE, -2 * NUDGE_DISTANCE, NUDGE_DISTANCE):
            self._robot.RelMovLUser(dx, 0.0, 0.0, 0.0, 0.0, 0.0)
            self._wait_until_idle()

    def _pick_up_film(self) -> None:
        pick_depth = HOVER_HEIGHT + PICK_EXTRA_DEPTH
        self._robot.RelMovLUser(0.0, 0.0, -pick_depth, 0.0, 0.0, 0.0)
        self._wait_until_idle()
        self._vacuum_grip()
        time.sleep(GRIP_SETTLE_SECONDS)
        self._robot.RelMovLUser(0.0, 0.0, pick_depth, 0.0, 0.0, 0.0)
        self._wait_until_idle()

    def _drop_off_film(self) -> None:
        self._robot.RelMovLUser(0.0, 0.0, -HOVER_HEIGHT, 0.0, 0.0, 0.0)
        self._wait_until_idle()
        self._vacuum_release()
        time.sleep(SETTLE_SECONDS)
        self._nudge()
        self._robot.RelMovLUser(0.0, 0.0, HOVER_HEIGHT, 0.0, 0.0, 0.0)
        self._wait_until_idle()
        self._vacuum_neutral()

    def _move_to_home(self) -> None:
        self._robot.MoveJJ(*self._waypoints[HOME_NAME]["joints"])
        self._wait_until_idle()

    def _move_to_safe_outer(self) -> None:
        self._robot.MoveJJ(*self._waypoints[SAFE_OUTER_NAME]["joints"])
        self._wait_until_idle()

    def _move_to_waypoint(self, name: str) -> None:
        self._move_to_safe_outer()
        pose = self._waypoints[name]["pose"]
        self._robot.MovJ(_pose_str(pose, pose[2] + HOVER_HEIGHT))
        self._wait_until_idle()

    # ------------------------------------------------------------------
    def transfer(self, cell: str) -> None:
        """Full pick-and-place sequence for one film, e.g. cell='A1'."""
        if self._robot is None:
            raise RuntimeError("Not connected - call connect() first.")
        pick_name = f"[{cell} drop cast]"
        place_name = f"[{cell} film plate]"

        self._move_to_home()
        self._move_to_waypoint(pick_name)
        self._pick_up_film()
        self._move_to_safe_outer()
        self._move_to_waypoint(place_name)
        self._drop_off_film()
        self._move_to_home()
