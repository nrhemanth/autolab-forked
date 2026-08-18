from tsuru_sdk import config
from tsuru_sdk.connection import TsuruConnection

PORT = "COM6"
HOME_X, HOME_Y = config.HOME_POSITIONS["home"]

with TsuruConnection(PORT) as conn:
    if not conn.ping():
        raise RuntimeError(f"No response from Tsuru firmware on {PORT}")
    print("connected, pong received")

    # Clears the plate from the collision pillar. Distinct from the
    # firmware's own hardcoded `home`; this is a park move under an
    # arbitrary label so we can wait on a matching sentinel.
    conn.send(f"park,home,{HOME_X},{HOME_Y}")
    for line in conn.read_until("At park: home"):
        print(line)
