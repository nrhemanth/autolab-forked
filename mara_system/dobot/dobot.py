"""Dobot Magician E6 pick-and-place, ported from the DOBOT demo repo
(transfer_film.py + dobot_utils.py, see mara_system/_robots/protocols/transfer/)
into a reusable class, using DobotTCP instead of that script's newt_sdk
(not available in this repo/environment).

Sequence per film: home -> hover over inline (pickup) waypoint -> pick up
(gripper close) -> safe1 transit -> hover over external (drop-off) waypoint
-> drop off (gripper open) -> home. Waypoints (joint + cartesian pose per
named point) come from waypoints.json, recorded via the DOBOT repo's
waypoint_recorder.py against the real arm.

Replaces this class's previous vacuum-cup end effector (VACUUM_TOOL_DO/
BLOWOFF_TOOL_DO, two channels) -- the physical tool is now a mechanical
gripper on a single ToolDO channel instead.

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
# ToolDO channel driving the gripper solenoid. 1 = closed/grip, 0 = open/
# release -- that polarity matches how the old vacuum channel used 1 for
# "on" (grip), but hasn't been separately verified against the real gripper;
# confirm on the bench before trusting it on a real transfer.
GRIPPER_TOOL_DO = 1

WAYPOINTS_FILE = Path(__file__).parent / "waypoints.json"
HOME_NAME = "start_pos"
SAFE_OUTER_NAME = "safe_outer"  # always transit through this before reaching any pick/place waypoint
SAFE_TRANSIT_NAME = "safe1"  # transit point used between pick and place, see transfer()
HOVER_HEIGHT = 50.0  # mm above the recorded pose to approach/retreat from
SETTLE_SECONDS = 0.3  # pause after (de)activating the gripper before moving again
GRIP_SETTLE_SECONDS = 1.0  # longer pause after gripping, to let the gripper fully close before lifting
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

    def _gripper_close(self) -> None:
        self._robot.ToolDO(GRIPPER_TOOL_DO, 1)

    def _gripper_open(self) -> None:
        self._robot.ToolDO(GRIPPER_TOOL_DO, 0)

    def _pick_up_film(self) -> None:
        self._gripper_open()
        time.sleep(SETTLE_SECONDS)
        self._robot.RelMovLUser(0.0, 0.0, -HOVER_HEIGHT, 0.0, 0.0, 0.0)
        self._wait_until_idle()
        self._gripper_close()
        time.sleep(GRIP_SETTLE_SECONDS)
        self._robot.RelMovLUser(0.0, 0.0, HOVER_HEIGHT, 0.0, 0.0, 0.0)
        self._wait_until_idle()

    def _drop_off_film(self) -> None:
        self._robot.RelMovLUser(0.0, 0.0, -HOVER_HEIGHT, 0.0, 0.0, 0.0)
        self._wait_until_idle()
        self._gripper_open()
        time.sleep(SETTLE_SECONDS)
        self._robot.RelMovLUser(0.0, 0.0, HOVER_HEIGHT, 0.0, 0.0, 0.0)
        self._wait_until_idle()

    def _move_to_home(self) -> None:
        self._robot.MoveJJ(*self._waypoints[HOME_NAME]["joints"])
        self._wait_until_idle()

    def _move_to_safe_outer(self) -> None:
        self._robot.MoveJJ(*self._waypoints[SAFE_OUTER_NAME]["joints"])
        self._wait_until_idle()

    def _move_to_safe_transit(self) -> None:
        self._robot.MoveJJ(*self._waypoints[SAFE_TRANSIT_NAME]["joints"])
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
        pick_name = f"{cell}_inline"
        place_name = f"{cell}_external"

        self._move_to_home()
        self._move_to_waypoint(pick_name)
        self._pick_up_film()
        self._move_to_safe_transit()
        self._move_to_waypoint(place_name)
        self._drop_off_film()
        self._move_to_home()
