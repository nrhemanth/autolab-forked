"""
Safe pickup of a film

Home --> Hover over Drop cast location --> Pick up --> Move back to Home --> Drop off at film plate location

"""

import json
import sys
import time

from dobot_utils import DEFAULT_IP, connect, enable, vacuum_grip, vacuum_neutral, vacuum_release

WAYPOINTS_FILE = "waypoints.json"
HOME_NAME = "[home]"
SAFE_OUTER_NAME = "[safe outer]"  # validated clearance point -- always transit through this, never straight home<->target
HOVER_HEIGHT = 50.0  # mm above the recorded pose to approach/retreat from -- tune this to clear your obstacles
PICK_EXTRA_DEPTH = 5.0  # mm further down than the recorded pose, to make sure the vacuum cup seals on the film
SETTLE_SECONDS = 0.3  # pause after (de)activating the vacuum before moving again
GRIP_SETTLE_SECONDS = 1.0  # longer pause after gripping, to let the vacuum seal build before lifting
NUDGE_DISTANCE = 4.0  # mm, small side-to-side shake to break a stuck film loose on release
MOTION_SPEED_FACTOR = 100  # global speed factor (1-100) for all moves; gripper timing above is unaffected
IDLE_MODE = "5"  # ROBOT_MODE_ENABLE: enabled and idle (queued motion has finished)
MOVE_POLL_SECONDS = 0.1
MOVE_TIMEOUT_SECONDS = 15.0

robot = None
waypoints = None


def load_waypoints(path=WAYPOINTS_FILE):
    with open(path) as f:
        return {wp["name"]: wp for wp in json.load(f)}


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


def _nudge():
    """
    Small side-to-side shake in place, to knock a light film loose that's
    still clinging to the cup by static or residual suction after release.
    """
    print(robot.RelMovLUser(NUDGE_DISTANCE, 0.0, 0.0, 0.0, 0.0, 0.0))
    _wait_until_idle()
    print(robot.RelMovLUser(-2 * NUDGE_DISTANCE, 0.0, 0.0, 0.0, 0.0, 0.0))
    _wait_until_idle()
    print(robot.RelMovLUser(NUDGE_DISTANCE, 0.0, 0.0, 0.0, 0.0, 0.0))
    _wait_until_idle()


def pick_up_film():
    """
    robot move down to pick up film

    """
    pick_depth = HOVER_HEIGHT + PICK_EXTRA_DEPTH
    print(robot.RelMovLUser(0.0, 0.0, -pick_depth, 0.0, 0.0, 0.0))
    _wait_until_idle()
    vacuum_grip(robot)
    time.sleep(GRIP_SETTLE_SECONDS)
    print(robot.RelMovLUser(0.0, 0.0, pick_depth, 0.0, 0.0, 0.0))
    _wait_until_idle()

def drop_off_film():
    """
    robot move down to drop off film

    """
    print(robot.RelMovLUser(0.0, 0.0, -HOVER_HEIGHT, 0.0, 0.0, 0.0))
    _wait_until_idle()
    vacuum_release(robot)
    time.sleep(SETTLE_SECONDS)
    _nudge()
    print(robot.RelMovLUser(0.0, 0.0, HOVER_HEIGHT, 0.0, 0.0, 0.0))
    _wait_until_idle()
    vacuum_neutral(robot)

def move_to_home():
    """
    robot move to home position

    """
    print(robot.MoveJJ(*waypoints[HOME_NAME]["joints"]))
    _wait_until_idle()

def move_to_safe_outer():
    """
    robot move to the validated outer clearance point, well clear of the neighboring robot's frame

    """
    print(robot.MoveJJ(*waypoints[SAFE_OUTER_NAME]["joints"]))
    _wait_until_idle()

def move_to_waypoint(name):
    """
    robot move to a specific point (hover height above it, not touching down).
    Always transits via the safe-outer point first rather than going direct.

    """
    move_to_safe_outer()
    pose = waypoints[name]["pose"]
    print(robot.MovJ(_pose_str(pose, pose[2] + HOVER_HEIGHT)))
    _wait_until_idle()

def transfer_film(cell):
    """
    Full pick-and-place sequence for one film: cell like 'A1'.

    """
    pick_name = f"[{cell} drop cast]"
    place_name = f"[{cell} film plate]"

    move_to_home()
    move_to_waypoint(pick_name)
    pick_up_film()
    move_to_safe_outer()
    move_to_waypoint(place_name)
    drop_off_film()
    move_to_home()

##main function
if __name__ == "__main__":
    cell = sys.argv[1] if len(sys.argv) > 1 else "A1"
    robot = connect(DEFAULT_IP)
    enable(robot)
    print(robot.SpeedFactor(MOTION_SPEED_FACTOR))
    waypoints = load_waypoints()
    transfer_film(cell)
    robot.Disconnect()
