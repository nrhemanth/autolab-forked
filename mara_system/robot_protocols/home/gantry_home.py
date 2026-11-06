from tsubame_sdk.connection import TsubameConnection

from mara_system.robot_protocols.tests.tsubame_test import park_sequence

PORT = "COM6"

with TsubameConnection(PORT) as conn:
    park_sequence(conn)
