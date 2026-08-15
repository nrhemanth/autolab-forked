# Reference copy of a manual homing script from the real Mara repo -- not used
# by this pipeline; imports (robots.dobot) don't resolve here.
# Move to safe outer waypointand back home
from mara_system.robots.dobot.dobot import move_to_home, move_to_safe_outer

move_to_safe_outer()
move_to_home()