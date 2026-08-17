# Reference copy of a manual homing script from the real Mara repo -- not used
# by this pipeline; imports (move_to_home/move_to_safe_outer) don't resolve
# here -- dobot.py only exposes these as DobotTransfer instance methods.
# Move to safe outer waypointand back home
from mara_system.dobot.dobot import move_to_home, move_to_safe_outer

move_to_safe_outer()
move_to_home()