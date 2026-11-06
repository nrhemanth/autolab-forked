"""TCP control for the Dobot Magician E6, and its waypoint-driven film transfer.

Every command, motion included, goes over one plain-text socket on port 29999.
A command is a line like "EnableRobot()\\n" and the reply is a line like
"0,{},EnableRobot();\\n", where the leading integer is an error code (0 = ok).
"""

from __future__ import annotations

import json
import re
import socket
import time
from pathlib import Path

DASHBOARD_PORT = 29999
TIMEOUT = 5
DEFAULT_IP = "192.168.1.106"

# ToolDO channel driving the gripper solenoid: 1 = closed, 0 = open.
GRIPPER_TOOL_DO = 1

# Merged by load_waypoints(). waypoints.json has the fixed transit points; the
# other two hold every well's "{cell}_inline"/"{cell}_external" position.
WAYPOINTS_FILES = [
    Path(__file__).parent / "waypoints.json",
    Path(__file__).parent / "inline_A1toD4.json",
    Path(__file__).parent / "external_A1toD4.json",
]
HOME_NAME = "start_pos"
SAFE_TRANSIT_NAME = "safe1"  # transit point between pick and place
TOP_NAME = "top_safe"  # clears the housing after an external drop-off
HOVER_HEIGHT = 50.0  # mm above the recorded pose to approach/retreat from
# Hard physical ceiling on this bench, confirmed after a real collision. Clamps
# the commanded Z of the MovL approach to a well. _move_to_home uses MovJ, which
# is NOT covered: per-joint interpolation can swing Z past either endpoint.
MAX_Z_MM = 280.0
SETTLE_SECONDS = 0.3  # pause after opening the gripper before moving again
GRIP_SETTLE_SECONDS = 1.0  # longer pause after gripping, before lifting
# The drives need to spin up after PowerOn() before EnableRobot() will succeed.
POWER_ON_SETTLE_SECONDS = 8.0
IDLE_MODE = "5"  # ROBOT_MODE_ENABLE: enabled, queued motion has finished
# ROBOT_MODE_ERROR: faulted mid-move, e.g. a collision-detect trip. The arm never
# reaches IDLE_MODE from here, so _wait_until_idle checks for it explicitly.
ERROR_MODE = "9"
MOVE_POLL_SECONDS = 0.1
MOVE_TIMEOUT_SECONDS = 15.0


class DobotE6:
    """Low-level protocol wrapper."""

    def __init__(self, ip, timeout=TIMEOUT):
        self._socket = socket.create_connection((ip, DASHBOARD_PORT), timeout=timeout)

    def close(self):
        self._socket.close()

    def _command(self, command):
        self._socket.sendall(f"{command}\n".encode("ascii"))
        response = self._socket.recv(4096).decode("ascii", errors="replace").strip()
        error_id, _, _ = response.partition(",")
        if error_id.strip() not in ("0", ""):
            raise RuntimeError(f"{command} -> {response}")
        return response

    def power_on(self):
        return self._command("PowerOn()")

    def enable(self):
        return self._command("EnableRobot()")

    def get_error_id(self):
        return self._command("GetErrorID()")

    def get_robot_mode_value(self):
        """Just the numeric mode code from RobotMode(), e.g. "5"."""
        match = re.search(r"\{([^}]*)\}", self._command("RobotMode()"))
        return match.group(1).strip() if match else None

    def tool_do(self, index, status):
        return self._command(f"ToolDO({index},{status})")

    def move_joint(self, j1, j2, j3, j4, j5, j6):
        """Joint-space move: each axis interpolates independently."""
        return self._command(f"MovJ(joint={{{j1},{j2},{j3},{j4},{j5},{j6}}})")

    def move_linear(self, x, y, z, rx, ry, rz):
        """Straight-line Cartesian move."""
        return self._command(f"MovL(pose={{{x},{y},{z},{rx},{ry},{rz}}})")

    def move_relative_linear_user(self, x, y, z, rx, ry, rz):
        """Relative straight-line move in the active user coordinate frame."""
        return self._command(f"RelMovLUser({x},{y},{z},{rx},{ry},{rz})")


def load_waypoints(paths: list[Path] = WAYPOINTS_FILES) -> dict:
    """Merge all of `paths` into one name -> waypoint dict."""
    merged: dict = {}
    for path in paths:
        with open(path) as f:
            for wp in json.load(f):
                merged[wp["name"]] = wp
    return merged


class DobotTransfer:
    """Persistent Dobot E6 session: connect() once, transfer(cell) per film,
    close() when done."""

    def __init__(self, ip: str = DEFAULT_IP):
        self.ip = ip
        self._robot: DobotE6 | None = None
        self._waypoints: dict | None = None

    def connect(self) -> None:
        self._robot = DobotE6(self.ip)
        self._robot.power_on()
        time.sleep(POWER_ON_SETTLE_SECONDS)
        self._robot.enable()  # raises RuntimeError on failure
        self._waypoints = load_waypoints()

    def close(self) -> None:
        if self._robot is not None:
            self._robot.close()
            self._robot = None

    def _wait_until_idle(self) -> None:
        elapsed = 0.0
        mode = None
        while elapsed < MOVE_TIMEOUT_SECONDS:
            mode = self._robot.get_robot_mode_value()
            if mode == IDLE_MODE:
                return
            if mode == ERROR_MODE:
                raise RuntimeError(
                    f"Robot entered an error state mid-move (mode={ERROR_MODE}); "
                    f"GetErrorID()={self._robot.get_error_id()!r}. Clear the alarm "
                    "on the pendant/DobotStudio (or via clear_alarm.py) and confirm "
                    "the arm didn't actually collide with anything before retrying."
                )
            time.sleep(MOVE_POLL_SECONDS)
            elapsed += MOVE_POLL_SECONDS
        raise TimeoutError(f"Robot did not report idle within {MOVE_TIMEOUT_SECONDS}s (last mode={mode})")

    def _pick_up_film(self) -> None:
        self._robot.tool_do(GRIPPER_TOOL_DO, 0)
        time.sleep(SETTLE_SECONDS)
        self._robot.move_relative_linear_user(0.0, 0.0, -HOVER_HEIGHT, 0.0, 0.0, 0.0)
        self._wait_until_idle()
        self._robot.tool_do(GRIPPER_TOOL_DO, 1)
        time.sleep(GRIP_SETTLE_SECONDS)
        self._robot.move_relative_linear_user(0.0, 0.0, HOVER_HEIGHT, 0.0, 0.0, 0.0)
        self._wait_until_idle()

    def _drop_off_film(self) -> None:
        self._robot.move_relative_linear_user(0.0, 0.0, -HOVER_HEIGHT, 0.0, 0.0, 0.0)
        self._wait_until_idle()
        self._robot.tool_do(GRIPPER_TOOL_DO, 0)
        time.sleep(SETTLE_SECONDS)
        self._robot.move_relative_linear_user(0.0, 0.0, HOVER_HEIGHT, 0.0, 0.0, 0.0)
        self._wait_until_idle()

    def _move_to_home(self) -> None:
        # MovJ, not MovL: the arm's starting position here is arbitrary, and a
        # real MovL to start_pos from an unverified pose was rejected outright
        # (error -1) on the bench. MovJ only needs the target to be reachable.
        self._robot.move_joint(*self._waypoints[HOME_NAME]["joints"])
        self._wait_until_idle()

    def _move_to_safe_transit(self) -> None:
        # MovL: safe1 only has a pose, with no recorded joint angles.
        self._robot.move_linear(*self._waypoints[SAFE_TRANSIT_NAME]["pose"])
        self._wait_until_idle()

    def _move_to_waypoint(self, name: str) -> None:
        x, y, z, rx, ry, rz = self._waypoints[name]["pose"]
        self._robot.move_linear(x, y, min(z + HOVER_HEIGHT, MAX_Z_MM), rx, ry, rz)
        self._wait_until_idle()

    def _clear_liquid_handler_housing(self, place_name: str) -> None:
        """Pull straight back in Y to start_pos's Y before any other move, so
        the arm doesn't sweep across the housing on a diagonal."""
        x, _, z, rx, ry, rz = self._waypoints[place_name]["pose"]
        clear_y = self._waypoints[HOME_NAME]["pose"][1]
        self._robot.move_linear(x, clear_y, min(z + HOVER_HEIGHT, MAX_Z_MM), rx, ry, rz)
        self._wait_until_idle()

    def _clear_housing_external(self) -> None:
        """top_safe only has a pose, so this has to be move_linear: passing its
        pose to move_joint would send those values as raw joint angles."""
        self._robot.move_linear(*self._waypoints[TOP_NAME]["pose"])
        self._wait_until_idle()

    def transfer(self, cell: str) -> None:
        """Move one film, e.g. cell="A1", from the OT-2 deck ("A1_inline") to
        its off-deck position ("A1_external")."""
        if self._robot is None:
            raise RuntimeError("Not connected - call connect() first.")
        place_name = f"{cell}_external"

        self._move_to_home()
        self._move_to_waypoint(f"{cell}_inline")
        self._pick_up_film()
        self._move_to_safe_transit()
        self._move_to_waypoint(place_name)
        self._drop_off_film()
        self._clear_liquid_handler_housing(place_name)
        self._clear_housing_external()
        self._move_to_home()
