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
# and there's no need for it, unlike Tsubame's serial port which loses its
# calibrated state if reopened mid-run (see tsubame_gantry.py).

# Four files, merged -- mirrors the reference transfer_film.py script's own
# WAYPOINTS_FILES list this class was ported from. waypoints.json only has
# the three fixed named points (start_pos/safe_outer, moved via MovJ and so
# need "joints"; safe1, moved via MovL since 2026-08-17 and so only has
# "pose" -- see _move_to_safe_transit's own comment); inline_A1toD4.json/
# external_A1toD4.json/characterize_A1toD4.json are
# where every well's real "{cell}_inline"/"{cell}_external"/"characterize_{cell}"
# pick/place position actually lives (pose-only, which is all
# _move_to_waypoint needs) -- the single source of truth for those, not
# duplicated in waypoints.json (a redundant A1 copy used to live there too;
# it silently drifted out of sync with these files during a real
# recalibration and was removed). characterize_A1toD4.json records the
# characterization plate's own drop-off points -- named "characterize_{cell}"
# (not "{cell}_characterize") since that's how it was recorded; see
# transfer_to_characterization, the only place these get looked up. Loading
# only waypoints.json here (as this file used to) silently limited every
# real transfer to A1 -- any other well raised a plain KeyError.
WAYPOINTS_FILES = [
    Path(__file__).parent / "waypoints.json",
    Path(__file__).parent / "inline_A1toD4.json",
    Path(__file__).parent / "external_A1toD4.json",
    Path(__file__).parent / "characterize_A1toD4.json",
]
HOME_NAME = "start_pos"
SAFE_OUTER_NAME = "safe_outer"  # always transit through this before reaching any pick/place waypoint
SAFE_TRANSIT_NAME = "safe1"  # transit point used between pick and place, see transfer()
HOVER_HEIGHT = 50.0  # mm above the recorded pose to approach/retreat from
# Hard physical ceiling on this bench -- confirmed after a real collision.
# The commanded absolute Z in _move_to_waypoint's final approach is clamped
# to this, regardless of what a waypoint file records or what HOVER_HEIGHT
# adds on top of it. That approach leg (safe_outer -> a specific well) uses
# DobotE6.move_linear (straight-line MovL) as of 2026-08-17, so its swept Z
# is bounded by the greater of its two endpoint Z's and this cap actually
# holds along the whole path, not just at the target.
# _move_to_home/_move_to_safe_outer/_move_to_safe_transit stay on
# move_joint (point-to-point MovJ) instead, deliberately NOT covered by this
# cap or by any Z-path guarantee -- MovJ is what actually gets the arm to a
# known point reliably from an arbitrary starting position (a real MovL to
# start_pos from an unverified start was rejected outright, error -1, on
# the bench the same day; see _move_to_home's own comment). MovJ's
# independent per-joint interpolation can swing Z well past either
# endpoint mid-move -- confirmed the cause of a second real top collision
# even with this cap in place, so treat those three legs as still carrying
# that risk if start_pos/safe_outer/safe1 are ever re-taught closer to
# MAX_Z_MM than they are today.
MAX_Z_MM = 280.0
SETTLE_SECONDS = 0.3  # pause after (de)activating the gripper before moving again
GRIP_SETTLE_SECONDS = 1.0  # longer pause after gripping, to let the gripper fully close before lifting
# The real controller's drives need to spin up after PowerOn() before
# EnableRobot() will succeed -- calling enable() immediately after power_on()
# raises RuntimeError on the real arm. Not empirically tuned against this
# bench; increase if EnableRobot() still fails right after power-on.
POWER_ON_SETTLE_SECONDS = 8.0
IDLE_MODE = "5"  # ROBOT_MODE_ENABLE: enabled and idle (queued motion has finished)
# ROBOT_MODE_ERROR: the controller faulted mid-move (e.g. a collision-detect
# trip -- see robot_protocols/protocols/transfer/clear_alarm.py, which clears
# exactly this by calling ClearError()/SetCollisionLevel()/EnableRobot()
# again). Once here the arm will never reach IDLE_MODE on its own, so
# _wait_until_idle checks for it explicitly instead of spinning out the full
# MOVE_TIMEOUT_SECONDS and raising an opaque "did not report idle" error.
ERROR_MODE = "9"
MOVE_POLL_SECONDS = 0.1
MOVE_TIMEOUT_SECONDS = 15.0

TOP_NAME = "top_safe"

def load_waypoints(paths: list[Path] = WAYPOINTS_FILES) -> dict:
    """Merges all of `paths` into one name -> waypoint dict, later files
    winning on a name collision -- see WAYPOINTS_FILES's own comment for why
    this needs to be a merge, not a single-file load."""
    merged: dict = {}
    for path in paths:
        with open(path) as f:
            for wp in json.load(f):
                merged[wp["name"]] = wp
    return merged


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
        # MovJ (joint-space), not MovL -- the arm's position before this call
        # is arbitrary (fresh connect, e-stop recovery, manual jog, etc.), and
        # MovL requires the whole straight-line Cartesian path to be solvable,
        # not just the target. A real MovL to start_pos from an unverified
        # starting pose was rejected outright (error -1) on the bench
        # (2026-08-17) rather than actually moving -- MovJ only needs the
        # target joint angles to be reachable, regardless of path.
        self._robot.move_joint(*self._waypoints[HOME_NAME]["joints"])
        self._wait_until_idle()

    def _move_to_safe_outer(self) -> None:
        # MovJ for the same reason as _move_to_home -- see its comment.
        self._robot.move_joint(*self._waypoints[SAFE_OUTER_NAME]["joints"])
        self._wait_until_idle()

    def _move_to_safe_transit(self) -> None:
        # MovL (straight-line), not MovJ -- safe1's pose was hand-edited to a
        # lower Z (2026-08-17) without a corresponding real joint-angle
        # reading from the arm (there's no valid IK solution recorded for
        # it), so move_joint isn't usable here anymore. This leg is called
        # right after _pick_up_film, i.e. from a known hover position above
        # a specific well -- not an arbitrary starting pose like
        # _move_to_home's -- so it's a much shorter, better-defined hop, but
        # it hasn't been verified reachable/clear as a straight line on the
        # bench. Test cautiously (e.g. via DobotShell's `speed`+manual jog)
        # before trusting it in an unattended run.
        x, y, z, rx, ry, rz = self._waypoints[SAFE_TRANSIT_NAME]["pose"]
        self._robot.move_linear(x, y, z, rx, ry, rz)
        self._wait_until_idle()

    def _move_to_waypoint(self, name: str) -> None:
        # self._move_to_safe_outer()
        x, y, z, rx, ry, rz = self._waypoints[name]["pose"]
        target_z = min(z + HOVER_HEIGHT, MAX_Z_MM)
        self._robot.move_linear(x, y, target_z, rx, ry, rz)
        self._wait_until_idle()

    def _clear_liquid_handler_housing(self, place_name: str) -> None:
        """After dropping a film back onto the liquid handler (OT2) deck,
        pull straight back in Y to start_pos's Y (-76.8085) before any other
        move, so the arm doesn't sweep back across the housing on a
        diagonal line to safe1/home. X/Z/rotation stay at wherever
        _drop_off_film left the arm (place_name's approach pose, the same
        hover position _move_to_waypoint put it at); only Y changes."""
        x, y, z, rx, ry, rz = self._waypoints[place_name]["pose"]
        target_z = min(z + HOVER_HEIGHT, MAX_Z_MM)
        clear_y = self._waypoints[HOME_NAME]["pose"][1]
        self._robot.move_linear(x, clear_y, target_z, rx, ry, rz)
        self._wait_until_idle()

    def _clear_housing_external(self) -> None:
        """After dropping a film at the external heater, move to top_safe to
        clear the housing before continuing -- top_safe only has "pose"
        (no "joints"), so this must go through move_linear (MovL), not
        move_joint. Passing pose values to move_joint would send them
        straight through as raw joint angles instead of a Cartesian
        target -- a real bug fixed 2026-08-17 before this ever ran live."""
        x, y, z, rx, ry, rz = self._waypoints[TOP_NAME]["pose"]
        self._robot.move_linear(x, y, z, rx, ry, rz)
        self._wait_until_idle()
    # ------------------------------------------------------------------
    def _transfer_between(self, cell: str, pick_suffix: str, place_suffix: str) -> None:
        """Shared pick-and-place sequence: home -> pick waypoint -> pick up
        -> safe transit -> place waypoint -> drop off -> home. `cell` plus
        each suffix names the waypoint in the merged waypoints set (e.g.
        "A1_inline") -- see WAYPOINTS_FILES. When place_suffix is "inline"
        (i.e. dropping back onto the liquid handler deck -- the
        external->inline leg), _clear_liquid_handler_housing runs right
        after drop-off, before the safe1/home transit -- see its own
        docstring."""
        if self._robot is None:
            raise RuntimeError("Not connected - call connect() first.")
        pick_name = f"{cell}_{pick_suffix}"
        place_name = f"{cell}_{place_suffix}"
        

        self._move_to_home()
        self._move_to_waypoint(pick_name)
        self._pick_up_film()
        self._move_to_safe_transit()
        self._move_to_waypoint(place_name)
        self._drop_off_film()
        # This used to read `if place_suffix == "inline" or "external":`,
        # which is always true, so the Y pull-back has always run for both
        # inline and external drop-offs on the bench. Written out explicitly
        # so the motion stays exactly as tested; the docstring above
        # describes the inline-only intent, which was never what ran.
        if place_suffix in ("inline", "external"):
            self._clear_liquid_handler_housing(place_name)
        if place_suffix == "external":
            self._clear_housing_external()
        self._move_to_home()

    # -- manual controls (web app Transfer tab) -----------------------------

    def _require(self) -> DobotE6:
        if self._robot is None:
            raise RuntimeError("Not connected - call connect() first.")
        return self._robot

    def home(self) -> None:
        """MovJ to start_pos, the same first/last step of every transfer."""
        self._require()
        self._move_to_home()

    def clear_alarm(self) -> None:
        """ClearError() then EnableRobot(), the recovery after a collision
        trip (same as robot_protocols' old clear_alarm.py, minus changing the
        collision level). Doesn't move the arm."""
        robot = self._require()
        robot.clear_error()
        robot.enable()

    def set_gripper(self, open_: bool) -> None:
        robot = self._require()
        robot.tool_do(GRIPPER_TOOL_DO, 0 if open_ else 1)

    def read_status(self) -> dict:
        """Robot mode, error ids and pose. Read-only."""
        robot = self._require()
        mode = robot.get_robot_mode_value()
        try:
            pose = list(robot.get_pose())
        except Exception:
            pose = None
        return {"mode": mode, "error_id": robot.get_error_id(), "pose": pose}

    def run_move(self, move: str, cell: str) -> None:
        """One named transfer (see mara_system.models.TRANSFER_MOVES)."""
        try:
            method = self.MOVES[move]
        except KeyError:
            raise ValueError(f"unknown move {move!r}") from None
        method(self, cell)

    def transfer(self, cell: str) -> None:
        """Full pick-and-place sequence for one film, e.g. cell='A1': deck
        (inline) -> external heater / characterization plate (external) --
        the same physical "{cell}_external" position doubles as both, see
        transfer_to_external_heater/transfer_from_external_heater."""
        self._transfer_between(cell, "inline", "external")

    def transfer_to_external_heater(self, cell: str) -> None:
        """TwoStepFilmWorkflow only (see workflows.py): deck (inline) ->
        external heater, immediately after dropcast. The external heater is
        physically the same "{cell}_external" position transfer() already
        uses -- there's no separate waypoint for it, so this is functionally
        identical to transfer() today, just under its own activity name for
        TwoStepFilmWorkflow's own status tracking."""
        self._transfer_between(cell, "inline", "external")

    def transfer_from_external_heater(self, cell: str) -> None:
        """External heater -> internal hotplate (deck/inline), the reverse
        of transfer(). No longer used by TwoStepSynthesisWorkflow's own
        per-film pipeline (see transfer_to_characterization) now that the
        characterization plate itself is reachable directly -- kept as a
        manual escape hatch (dashboard's "Transfer from external heater"/
        "Test all: external -> internal" actions) for recovering a film
        that still needs to land back on the internal plate for some
        reason."""
        self._transfer_between(cell, "external", "inline")

    def transfer_to_characterization(self, cell: str) -> None:
        """TwoStepFilmWorkflow only: external heater -> characterization
        plate, once anneal is done -- replaces the old external heater ->
        internal hotplate leg (transfer_from_external_heater) now that the
        characterization plate is ready. The characterization plate is its
        own separate, human-placed plate -- not mounted on the Tsubame gantry,
        the OT2 deck, or the external heater's housing -- so neither
        _clear_liquid_handler_housing nor _clear_housing_external applies
        here the way they do for an inline/external drop-off, and the
        caller (DobotActivities.transfer_to_characterization) doesn't need
        to park the Tsubame gantry or hold any lock before calling this. A
        human moves that plate onto the gantry themselves afterward, once
        the film's on it."""
        if self._robot is None:
            raise RuntimeError("Not connected - call connect() first.")
        pick_name = f"{cell}_external"
        place_name = f"characterize_{cell}"

        self._move_to_home()
        self._move_to_waypoint(pick_name)
        self._pick_up_film()
        self._move_to_safe_transit()
        self._move_to_waypoint(place_name)
        self._drop_off_film()
        self._move_to_home()

    # Keys match mara_system.models.TRANSFER_MOVES.
    MOVES = {
        "deck_to_heater": transfer_to_external_heater,
        "heater_to_deck": transfer_from_external_heater,
        "heater_to_characterization": transfer_to_characterization,
    }


# RobotMode() codes, as named in Dobot's TCP/IP protocol docs. Only 5 (idle)
# and 9 (error) are relied on by this module (see IDLE_MODE/ERROR_MODE); the
# rest are display labels for the web app, shown next to the raw code.
ROBOT_MODES = {
    "1": "initializing",
    "2": "brake open",
    "3": "powered off",
    "4": "disabled",
    "5": "enabled, idle",
    "6": "drag mode",
    "7": "running",
    "8": "single move",
    "9": "error",
    "10": "paused",
    "11": "collision",
}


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

    def do_drag(self, arg):
        "Enter drag/free-drive mode -- servos go compliant so the arm can be moved by hand (for jogging/teaching new waypoints). Run 'undrag' before commanding any move again."
        print(self.robot.start_drag())

    def do_undrag(self, arg):
        "Exit drag mode and return to normal (stiff) servo control."
        print(self.robot.stop_drag())

    def do_speed(self, arg):
        "Set SpeedFactor (1-100) for subsequent commanded moves, e.g. 'speed 10' for slow/cautious jogging while teaching a new waypoint."
        try:
            percent = float(arg)
        except ValueError:
            print("Usage: speed <1-100>")
            return
        print(self.robot.set_speed_factor(percent))

    def do_quit(self, arg):
        "Disconnect and exit."
        self.robot.close()
        return True

    do_exit = do_quit
    do_EOF = do_quit


if __name__ == "__main__":
    ip = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_IP
    DobotShell(ip).cmdloop()
