from tsuru_sdk.connection import TsuruConnection

from mara_system.robot_protocols.tests.tsuru_test import park_sequence

PORT = "COM6"

with TsuruConnection(PORT) as conn:
    park_sequence(conn)
