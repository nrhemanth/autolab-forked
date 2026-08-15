"""
Open and close the IO gripper, with a pause in between so you can see it move.

"""

import time

from newt_sdk.dobot_utils import DEFAULT_IP, connect, enable, gripper_close, gripper_open

SETTLE_SECONDS = 3.0  # pause after (de)activating the gripper so it finishes moving

robot = connect(DEFAULT_IP)
enable(robot)

print("Opening gripper...")
gripper_open(robot)
time.sleep(SETTLE_SECONDS)

print("Closing gripper...")
gripper_close(robot)
time.sleep(SETTLE_SECONDS)

robot.Disconnect()
