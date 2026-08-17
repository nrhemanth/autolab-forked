"""TCP/IP control for a Dobot Magician E6 robot arm.

Generic Dobot CR-series documentation describes two plain-text ASCII TCP
ports -- 29999 ("dashboard": enable/disable, clear errors, mode/pose/IO
queries) and 30003 ("motion": MovJ/MovL/JointMovJ) -- but on this bench's
actual E6 controller only port 29999 is open; 30003 refuses connections
(confirmed both by live testing and by the vendor `DobotTCP` package --
`dobottcp` in pyproject.toml's [hardware] extra, the library this repo's own
proven-working reference scripts under robot_protocols/protocols/transfer/ use --
which sends every command, motion included, over a single socket on 29999
and never references 30003 at all). So: one socket, one port, for
everything, dashboard and motion commands alike.

Every command is a line like "EnableRobot()\\n" and the reply is a line like
"0,{},EnableRobot();\\n" where the leading integer is an error code (0 = ok).

Factory default network config on the controller is a static IP of
192.168.5.1 / 255.255.255.0, so set your PC's ethernet adapter to something
like 192.168.5.100/24 before connecting, unless it's been reconfigured
(check the "Ethernet" / network settings on the teach pendant or DobotStudio).

This module is self-contained (raw sockets only, no external Dobot SDK
dependency) and combines:
  - DobotE6:       low-level protocol wrapper (was dobot_e6.py)
  - utility fns:   convenience wrappers for common ops (was dobot_utils.py)
  - DobotShell:    interactive CLI (was dobot_cli.py)
  - DobotTransfer: waypoint-driven pick-and-place workflow (ported from a
                    script that used the external DobotTCP library, see
                    that class's docstring below for details), rewritten
                    against DobotE6 so the whole module stays dependency-free
"""

from __future__ import annotations

import cmd
import json
import re
import socket
import sys
import time
from pathlib import Path

DASHBOARD_PORT = 29999
TIMEOUT = 5

DEFAULT_IP = "192.168.1.106"

VACUUM_TOOL_DO = 1   # ToolDO channel driving the vacuum solenoid valve
BLOWOFF_TOOL_DO = 2  # ToolDO channel driving the release/blow-off valve
# ToolDO channel driving the (mechanical) gripper solenoid. 1 = closed/grip,
# 0 = open/release -- that polarity matches how the old vacuum channel used
# 1 for "on" (grip), but hasn't been separately verified against the real
# gripper; confirm on the bench before trusting it on a real transfer.
GRIPPER_TOOL_DO = 1


# ----------------------------------------------------------------------
# Low-level protocol wrapper
# ----------------------------------------------------------------------
class DobotE6:
    def __init__(self, ip, timeout=TIMEOUT):
        self.ip = ip
        self.timeout = timeout
        self._dashboard = socket.create_connection((ip, DASHBOARD_PORT), timeout=timeout)

    def close(self):
        self._dashboard.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()

    @staticmethod
    def _send(sock, command):
        sock.sendall(f"{command}\n".encode("ascii"))
        response = sock.recv(4096).decode("ascii", errors="replace").strip()
        error_id, _, _ = response.partition(",")
        if error_id.strip() not in ("0", ""):
            raise RuntimeError(f"{command} -> {response}")
        return response

    def _dashboard_cmd(self, command):
        return self._send(self._dashboard, command)

    # Motion commands (MovJ/MovL/JointMovJ/RelMovLUser) go over the same
    # dashboard socket as everything else on this controller -- see the
    # module docstring.
    _motion_cmd = _dashboard_cmd

    # ------------------------------------------------------------------
    # Power / state
    # ------------------------------------------------------------------
    def power_on(self):
        return self._dashboard_cmd("PowerOn()")

    def enable(self):
        return self._dashboard_cmd("EnableRobot()")

    def disable(self):
        return self._dashboard_cmd("DisableRobot()")

    def clear_error(self):
        return self._dashboard_cmd("ClearError()")

    def get_error_id(self):
        return self._dashboard_cmd("GetErrorID()")

    def reset(self):
        return self._dashboard_cmd("ResetRobot()")

    def emergency_stop(self):
        return self._dashboard_cmd("EmergencyStop()")

    def robot_mode(self):
        return self._dashboard_cmd("RobotMode()")

    def get_robot_mode_value(self):
        """Just the numeric mode code from RobotMode(), e.g. "5" for
        ROBOT_MODE_ENABLE (enabled and idle / queued motion finished)."""
        match = re.search(r"\{([^}]*)\}", self.robot_mode())
        return match.group(1).strip() if match else None

    def set_speed_factor(self, percent):
        return self._dashboard_cmd(f"SpeedFactor({round(percent)})")

    def set_tool(self, index):
        return self._dashboard_cmd(f"Tool({index})")

    def set_user(self, index):
        return self._dashboard_cmd(f"User({index})")

    def start_drag(self):
        """Enter drag/free-drive mode — servos stay compliant so the arm
        can be moved by hand (used for manual jogging / teaching points)."""
        return self._dashboard_cmd("StartDrag()")

    def stop_drag(self):
        """Exit drag mode and return to normal (stiff) servo control."""
        return self._dashboard_cmd("StopDrag()")

    # ------------------------------------------------------------------
    # I/O
    # ------------------------------------------------------------------
    def tool_do(self, index, status):
        """Set a tool digital output channel (0/1) — used for vacuum
        solenoids, IO grippers, etc."""
        return self._dashboard_cmd(f"ToolDO({index},{status})")

    # ------------------------------------------------------------------
    # Pose queries
    # ------------------------------------------------------------------
    def get_pose(self):
        """Cartesian pose as (x, y, z, rx, ry, rz) in mm / degrees."""
        return self._parse_floats(self._dashboard_cmd("GetPose()"))

    def get_angles(self):
        """Joint angles as (j1..j6) in degrees."""
        return self._parse_floats(self._dashboard_cmd("GetAngle()"))

    # ------------------------------------------------------------------
    # Motion
    # ------------------------------------------------------------------
    def move_joint(self, j1, j2, j3, j4, j5, j6):
        """Joint-space move (each axis interpolates independently). There's
        no standalone JointMovJ command on this controller (confirmed by the
        vendor DobotTCP library, see the module docstring) -- joint moves go
        through MovJ with a joint={...} argument instead of the pose={...}
        this class's other MovJ/MovL calls use."""
        return self._motion_cmd(f"MovJ(joint={{{j1},{j2},{j3},{j4},{j5},{j6}}})")

    def move_to_pose(self, x, y, z, rx, ry, rz):
        """Point-to-point Cartesian move (fastest path, not straight-line)."""
        return self._motion_cmd(f"MovJ(pose={{{x},{y},{z},{rx},{ry},{rz}}})")

    def move_linear(self, x, y, z, rx, ry, rz):
        """Straight-line Cartesian move."""
        return self._motion_cmd(f"MovL(pose={{{x},{y},{z},{rx},{ry},{rz}}})")

    def move_relative_linear_user(self, x, y, z, rx, ry, rz):
        """Relative straight-line move, offset from the current pose in
        the active user coordinate frame."""
        return self._motion_cmd(f"RelMovLUser({x},{y},{z},{rx},{ry},{rz})")

    def sync(self):
        """Block until all queued motion commands finish. Unused by
        DobotTransfer (which polls RobotMode() instead) and, like
        JointMovJ, not confirmed to actually exist on this controller --
        the vendor DobotTCP library has no Sync() call at all."""
        return self._motion_cmd("Sync()")

    @staticmethod
    def _parse_floats(response):
        # Reply looks like "0,{1.0,2.0,3.0,4.0,5.0,6.0},GetPose();"
        match = re.search(r"\{([^}]*)\}", response)
        return tuple(float(v) for v in match.group(1).split(","))


# ----------------------------------------------------------------------
# Convenience wrappers
# ----------------------------------------------------------------------
def connect(ip=DEFAULT_IP):
    return DobotE6(ip)


def clear_alarm(robot):
    print("Errors before:", robot.get_error_id())
    print(robot.clear_error())
    print("Errors after:", robot.get_error_id())


def power_on(robot):
    print(robot.power_on())


def enable(robot):
    print("Enable:", robot.enable())


def disable(robot):
    print(robot.disable())


def status(robot):
    print("Robot mode:", robot.robot_mode())
    print("Errors:", robot.get_error_id())


def vacuum_grip(robot):
    """Turn on vacuum suction to pick up / hold a part."""
    print(robot.tool_do(BLOWOFF_TOOL_DO, 0))
    print(robot.tool_do(VACUUM_TOOL_DO, 1))


def vacuum_release(robot):
    """Turn off vacuum and blow off to release the part."""
    print(robot.tool_do(VACUUM_TOOL_DO, 0))
    print(robot.tool_do(BLOWOFF_TOOL_DO, 1))


def vacuum_neutral(robot):
    """Turn off both vacuum and blow-off."""
    print(robot.tool_do(VACUUM_TOOL_DO, 0))
    print(robot.tool_do(BLOWOFF_TOOL_DO, 0))


def gripper_open(robot):
    """Open the IO gripper (release ToolDO -> Group 1 / open)."""
    print(robot.tool_do(GRIPPER_TOOL_DO, 0))


def gripper_close(robot):
    """Close the IO gripper (drive ToolDO high -> Group 2 / closed)."""
    print(robot.tool_do(GRIPPER_TOOL_DO, 1))


# ----------------------------------------------------------------------
# Waypoint-driven pick-and-place workflow
# ----------------------------------------------------------------------
# Ported from the DOBOT demo repo (transfer_film.py + dobot_utils.py, see
# mara_system/robot_protocols/protocols/transfer/), originally written against the
# external DobotTCP library. Rewritten here against DobotE6 so the whole
# module has no external Dobot SDK dependency.
#
# Sequence per film: home -> hover over inline (pickup) waypoint -> pick up
# (gripper close) -> safe1 transit -> hover over external (drop-off)
# waypoint -> drop off (gripper open) -> home. Waypoints (joint + cartesian
# pose per named point) come from waypoints.json, recorded via the DOBOT
# repo's waypoint_recorder.py against the real arm.
#
# This replaces the vacuum-cup end effector (VACUUM_TOOL_DO/BLOWOFF_TOOL_DO,
# two channels) used elsewhere in this module -- the physical tool for this
# workflow is a mechanical gripper on a single ToolDO channel instead.
#
# The connection is meant to be opened once per worker process and reused
# across every film in a run -- connecting/enabling per call would be slow
# and there's no need for it, unlike Tsuru's serial port which loses its
# calibrated state if reopened mid-run (see tsuru_gantry.py).

WAYPOINTS_FILE = Path(__file__).parent / "waypoints.json"
HOME_NAME = "start_pos"
SAFE_OUTER_NAME = "safe_outer"  # always transit through this before reaching any pick/place waypoint
SAFE_TRANSIT_NAME = "safe1"  # transit point used between pick and place, see transfer()
HOVER_HEIGHT = 50.0  # mm above the recorded pose to approach/retreat from
SETTLE_SECONDS = 0.3  # pause after (de)activating the gripper before moving again
GRIP_SETTLE_SECONDS = 1.0  # longer pause after gripping, to let the gripper fully close before lifting
# The real controller's drives need to spin up after PowerOn() before
# EnableRobot() will succeed -- calling enable() immediately after power_on()
# raises RuntimeError on the real arm. Not empirically tuned against this
# bench; increase if EnableRobot() still fails right after power-on.
POWER_ON_SETTLE_SECONDS = 8.0
IDLE_MODE = "5"  # ROBOT_MODE_ENABLE: enabled and idle (queued motion has finished)
MOVE_POLL_SECONDS = 0.1
MOVE_TIMEOUT_SECONDS = 15.0


def load_waypoints(path: Path = WAYPOINTS_FILE) -> dict:
    with open(path) as f:
        return {wp["name"]: wp for wp in json.load(f)}


class DobotTransfer:
    """Persistent Dobot E6 session for the whole run. Call connect() once,
    then transfer(cell) per film, then close() when the run is done."""

    def __init__(self, ip: str = DEFAULT_IP):
        self.ip = ip
        self._robot: DobotE6 | None = None
        self._waypoints: dict | None = None

    def connect(self) -> None:
        self._robot = DobotE6(self.ip)
        self._robot.power_on()
        time.sleep(POWER_ON_SETTLE_SECONDS)
        self._robot.enable()  # raises RuntimeError on failure (see DobotE6._send)
        self._waypoints = load_waypoints()

    def close(self) -> None:
        if self._robot is not None:
            self._robot.close()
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
            mode = self._robot.get_robot_mode_value()
            if mode == IDLE_MODE:
                return
            time.sleep(MOVE_POLL_SECONDS)
            elapsed += MOVE_POLL_SECONDS
        raise TimeoutError(f"Robot did not report idle within {MOVE_TIMEOUT_SECONDS}s (last mode={mode})")

    def _gripper_close(self) -> None:
        self._robot.tool_do(GRIPPER_TOOL_DO, 1)

    def _gripper_open(self) -> None:
        self._robot.tool_do(GRIPPER_TOOL_DO, 0)

    def _pick_up_film(self) -> None:
        self._gripper_open()
        time.sleep(SETTLE_SECONDS)
        self._robot.move_relative_linear_user(0.0, 0.0, -HOVER_HEIGHT, 0.0, 0.0, 0.0)
        self._wait_until_idle()
        self._gripper_close()
        time.sleep(GRIP_SETTLE_SECONDS)
        self._robot.move_relative_linear_user(0.0, 0.0, HOVER_HEIGHT, 0.0, 0.0, 0.0)
        self._wait_until_idle()

    def _drop_off_film(self) -> None:
        self._robot.move_relative_linear_user(0.0, 0.0, -HOVER_HEIGHT, 0.0, 0.0, 0.0)
        self._wait_until_idle()
        self._gripper_open()
        time.sleep(SETTLE_SECONDS)
        self._robot.move_relative_linear_user(0.0, 0.0, HOVER_HEIGHT, 0.0, 0.0, 0.0)
        self._wait_until_idle()

    def _move_to_home(self) -> None:
        self._robot.move_joint(*self._waypoints[HOME_NAME]["joints"])
        self._wait_until_idle()

    def _move_to_safe_outer(self) -> None:
        self._robot.move_joint(*self._waypoints[SAFE_OUTER_NAME]["joints"])
        self._wait_until_idle()

    def _move_to_safe_transit(self) -> None:
        self._robot.move_joint(*self._waypoints[SAFE_TRANSIT_NAME]["joints"])
        self._wait_until_idle()

    def _move_to_waypoint(self, name: str) -> None:
        self._move_to_safe_outer()
        x, y, z, rx, ry, rz = self._waypoints[name]["pose"]
        self._robot.move_to_pose(x, y, z + HOVER_HEIGHT, rx, ry, rz)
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


# ----------------------------------------------------------------------
# Interactive CLI
# ----------------------------------------------------------------------
class DobotShell(cmd.Cmd):
    intro = "Dobot control shell. Type help or ? to list commands.\n"
    prompt = "dobot> "

    def __init__(self, ip=DEFAULT_IP):
        super().__init__()
        print(f"Connecting to {ip}...")
        self.robot = connect(ip)

    def do_clear(self, arg):
        "Clear the robot's active alarm."
        clear_alarm(self.robot)

    def do_poweron(self, arg):
        "Power on the robot."
        power_on(self.robot)

    def do_enable(self, arg):
        "Enable the robot."
        enable(self.robot)

    def do_disable(self, arg):
        "Disable the robot."
        disable(self.robot)

    def do_status(self, arg):
        "Show robot mode and current errors."
        status(self.robot)

    def do_grip(self, arg):
        "Turn on vacuum suction to pick up / hold a part."
        vacuum_grip(self.robot)

    def do_release(self, arg):
        "Turn off vacuum and blow off to release the part."
        vacuum_release(self.robot)

    def do_neutral(self, arg):
        "Turn off both vacuum and blow-off."
        vacuum_neutral(self.robot)

    def do_gripopen(self, arg):
        "Open the IO gripper."
        gripper_open(self.robot)

    def do_gripclose(self, arg):
        "Close the IO gripper."
        gripper_close(self.robot)

    def do_pose(self, arg):
        "Show the current Cartesian pose."
        print(self.robot.get_pose())

    def do_angles(self, arg):
        "Show the current joint angles."
        print(self.robot.get_angles())

    def do_quit(self, arg):
        "Disconnect and exit."
        self.robot.close()
        return True

    do_exit = do_quit
    do_EOF = do_quit


if __name__ == "__main__":
    ip = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_IP
    DobotShell(ip).cmdloop()
