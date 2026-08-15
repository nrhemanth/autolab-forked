"""Tsuru gantry positioning, wrapping the `tsuru_sdk` package (installed as
an editable local dependency from ../../Tsuru).

move_to_well() requires a session held open across every call in the run --
reopening the serial connection per well resets the Arduino's calibrated
state (see tsuru_sdk.tsuru.Tsuru). Connect once per worker process via
connect(), call characterize(well) per film, close() when the run is done.
"""

from __future__ import annotations

from tsuru_sdk import Mode, Tsuru
from tsuru_sdk.connection import TsuruConnection

DEFAULT_PORT = "COM6"
DEFAULT_PLATE_TYPE = "Thinfilm_20"


class TsuruCharacterize:
    def __init__(self, port: str = DEFAULT_PORT, plate_type: str = DEFAULT_PLATE_TYPE):
        self.port = port
        self.plate_type = plate_type
        self._gantry: Tsuru | None = None

    def connect(self) -> None:
        self._gantry = Tsuru(self.port)
        self._gantry.connect()

    def close(self) -> None:
        if self._gantry is not None:
            self._gantry.home()
            self._gantry.disconnect()
            self._gantry = None

    def __enter__(self) -> "TsuruCharacterize":
        self.connect()
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    def characterize(self, well: str) -> None:
        if self._gantry is None:
            raise RuntimeError("Not connected - call connect() first.")
        self._gantry.move_to_well(Mode.PL, self.plate_type, well)

    def park(self) -> None:
        """Move the probe out of the way so the Dobot can drop off a film
        without colliding with it. tsuru_sdk.Tsuru has no dedicated park()
        (only a raw "park,park,0,0" serial command used by testing/park.py,
        not exposed on the Tsuru class) -- home() is what tsuru_sdk/config.py
        itself documents as clearing the probe head for a robot arm, so it's
        reused here instead of adding a new method to the sibling SDK."""
        if self._gantry is None:
            raise RuntimeError("Not connected - call connect() first.")
        self._gantry.home()

    @property
    def connection(self) -> TsuruConnection:
        """The raw serial connection, for callers that need commands
        tsuru_sdk.Tsuru doesn't expose (e.g. robots/tests/tsuru_test.py's
        raw park sequence) without opening a second connection on the same
        port."""
        if self._gantry is None:
            raise RuntimeError("Not connected - call connect() first.")
        return self._gantry.conn
