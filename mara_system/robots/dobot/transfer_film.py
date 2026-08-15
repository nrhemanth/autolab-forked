"""
Transfer a film from its inline pickup position to the external heater.

Usage: python transfer_film.py [CELL]   (e.g. A1, B3, D4 -- defaults to A1)

Hover over {CELL}_inline --> Open, descend, close, hover (pick up)
--> Move to safe1 --> Hover over {CELL}_external --> descend, open, hover (drop off)
--> Move to safe_outer

"""

import json
import os
import sys
import time

from newt_sdk.dobot_utils import DEFAULT_IP, connect, enable, gripper_close, gripper_open

DEV_DIR = os.path.join(os.path.dirname(__file__), "..", "development")
WAYPOINTS_FILES = [
    os.path.join(DEV_DIR, "hotplate_A1toA1.json"),  # safe1 / safe_outer / start_pos
    os.path.join(DEV_DIR, "inline_A1toD4.json"),
    os.path.join(DEV_DIR, "external_A1toD4.json"),
]
SAFE_NAME = "safe_outer"
SAFE_TRANSIT_NAME = "safe1"  # validated clearance point -- transit through this between pick and place
HOVER_HEIGHT = 10.0  # mm above the recorded pose to approach/retreat from -- tune this to clear your obstacles
SAFE_Z = 230.0  # mm, absolute Z the arm must clear when traveling to avoid hitting anything below it
SETTLE_SECONDS = 0.3  # pause after (de)activating the gripper before moving again
GRIP_SETTLE_SECONDS = 1.0  # longer pause after gripping, to let the gripper fully close before lifting
MOTION_SPEED_FACTOR = 100  # global speed factor (1-100) for all moves; gripper timing above is unaffected
IDLE_MODE = "5"  # ROBOT_MODE_ENABLE: enabled and idle (queued motion has finished)
MOVE_POLL_SECONDS = 0.1
MOVE_TIMEOUT_SECONDS = 15.0

robot = None
waypoints = None


def load_waypoints(paths=WAYPOINTS_FILES):
    merged = {}
    for path in paths:
        with open(path) as f:
            for wp in json.load(f):
                merged[wp["name"]] = wp
    return merged


def _pose_str(pose, z=None):
    x, y, pz, rx, ry, rz = pose
    if z is not None:
        pz = z
    return f"pose={{{x},{y},{pz},{rx},{ry},{rz}}}"


def _wait_until_idle():
    """
    Motion commands (MovJ/MovL/RelMovLUser/...) return as soon as they're queued,
    not once the arm has actually arrived. Poll RobotMode() until the queue has
    really drained, so a following gripper action or sleep() applies to a
    stationary arm instead of racing the still-moving one.
    """
    elapsed = 0.0
    mode = None
    while elapsed < MOVE_TIMEOUT_SECONDS:
        _, mode, _ = robot.RobotMode()
        if mode == IDLE_MODE:
            return
        time.sleep(MOVE_POLL_SECONDS)
        elapsed += MOVE_POLL_SECONDS
    print(f"Warning: robot did not report idle within {MOVE_TIMEOUT_SECONDS}s (last mode={mode})")


def hover_over(name):
    """
    robot move to a specific point, hover height above it, not touching down.
    Never travels below SAFE_Z, even if the hover height for this point would.

    """
    pose = waypoints[name]["pose"]
    z = max(pose[2] + HOVER_HEIGHT, SAFE_Z)
    print(robot.MovJ(_pose_str(pose, z)))
    _wait_until_idle()

def descend_to(name):
    """
    robot move down to the recorded pose of a specific point.

    """
    pose = waypoints[name]["pose"]
    print(robot.MovJ(_pose_str(pose)))
    _wait_until_idle()

def _travel_at_safe_z(name):
    """
    Move horizontally toward the given point's X/Y while holding Z at SAFE_Z
    (a straight-line MovL, not a joint move), so lateral transit clears at the
    safe height instead of dipping through whatever Z the point itself sits at.

    """
    x, y, _, rx, ry, rz = waypoints[name]["pose"]
    print(robot.MovL(_pose_str([x, y, SAFE_Z, rx, ry, rz])))
    _wait_until_idle()

def move_to_safe():
    """
    robot move to the validated outer clearance point, traveling at SAFE_Z first.

    """
    _travel_at_safe_z(SAFE_NAME)
    print(robot.MoveJJ(*waypoints[SAFE_NAME]["joints"]))
    _wait_until_idle()

def move_to_safe_transit():
    """
    robot move to the validated inner clearance point, passed through when
    traveling between the pick and place points, traveling at SAFE_Z first.

    """
    _travel_at_safe_z(SAFE_TRANSIT_NAME)
    print(robot.MoveJJ(*waypoints[SAFE_TRANSIT_NAME]["joints"]))
    _wait_until_idle()

def pick_up_film(pick_name):
    """
    Safe pick up motion: hover, open gripper, descend, close gripper, hover.

    """
    hover_over(pick_name)
    gripper_open(robot)
    time.sleep(SETTLE_SECONDS)
    descend_to(pick_name)
    gripper_close(robot)
    time.sleep(GRIP_SETTLE_SECONDS)
    hover_over(pick_name)

def drop_off_film(place_name):
    """
    Drop off motion: hover, descend, open gripper, hover.

    """
    hover_over(place_name)
    descend_to(place_name)
    gripper_open(robot)
    time.sleep(SETTLE_SECONDS)
    hover_over(place_name)

def transfer_film(cell):
    """
    Full pick-and-place sequence for one cell (e.g. 'A1'):
    {cell}_inline -> safe1 -> {cell}_external -> safe_outer.

    """
    pick_name = f"{cell}_inline"
    place_name = f"{cell}_external"
    if pick_name not in waypoints or place_name not in waypoints:
        valid = sorted(name[: -len("_inline")] for name in waypoints if name.endswith("_inline"))
        raise SystemExit(f"Unknown cell '{cell}'. Valid cells: {', '.join(valid)}")

    pick_up_film(pick_name)
    move_to_safe_transit()
    drop_off_film(place_name)
    move_to_safe()

##main function
if __name__ == "__main__":
    cell = sys.argv[1] if len(sys.argv) > 1 else "A1"
    robot = connect(DEFAULT_IP)
    enable(robot)
    print(robot.SpeedFactor(MOTION_SPEED_FACTOR))
    waypoints = load_waypoints()
    transfer_film(cell)
    robot.Disconnect()
