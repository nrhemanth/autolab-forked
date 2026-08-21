from newt_sdk.dobot_utils import DEFAULT_IP, connect, enable, power_on, status

robot = connect(DEFAULT_IP)
power_on(robot)
enable(robot)
status(robot)
robot.Disconnect()
