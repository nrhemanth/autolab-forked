from DobotTCP import Dobot

# robot = Dobot(ip="192.168.5.1", port=29999)
robot = Dobot(ip="192.168.1.106", port=29999)
robot.Connect()

print("Errors before:", robot.GetErrorID())

print("Clearing alarm...")
print(robot.ClearError())

print("Resetting collision level...")
print(robot.SetCollisionLevel(3))

err, rsp, cmd = robot.EnableRobot()
print("Enable:", err, rsp)

print("Errors after:", robot.GetErrorID())

robot.Disconnect()
