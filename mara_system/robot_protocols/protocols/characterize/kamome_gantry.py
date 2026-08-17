"""Kamome gantry positioning, wrapping the `kamome_sdk` package (installed
as an editable local dependency from ../../Kamome-sdk).

`move_to_well()` requires a session held open across every call in the
run -- reopening the serial connection per well resets the Arduino and
loses track of the gantry's physical position (see kamome_sdk.Kamome's
docstring). Connect once per worker process via connect(), call
characterize(well) per film, close() when the run is done.
"""

from __future__ import annotations

from kamome_sdk import Kamome

DEFAULT_PORT = "COM3"
DEFAULT_PLATE_TYPE = "Thinfilm_20"


class KamomeCharacterize:
    def __init__(self, port: str = DEFAULT_PORT, plate_type: str = DEFAULT_PLATE_TYPE):
        self.port = port
        self.plate_type = plate_type
        self._gantry: Kamome | None = None

    def connect(self) -> None:
        self._gantry = Kamome(self.port).open()
        self._gantry.check_connection()

    def close(self) -> None:
        if self._gantry is not None:
            self._gantry.home()
            self._gantry.close()
            self._gantry = None

    def __enter__(self) -> "KamomeCharacterize":
        self.connect()
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    def characterize(self, well: str) -> None:
        if self._gantry is None:
            raise RuntimeError("Not connected - call connect() first.")
        self._gantry.move_to_well(self.plate_type, well)

    def park(self, side: str) -> None:
        """Move the probe out of the way so the Dobot can drop off a film
        without colliding with it. "right" clears columns 1-2 (A1/A2/B1/B2
        on Thinfilm_20) -- see kamome_sdk.move.park."""
        if self._gantry is None:
            raise RuntimeError("Not connected - call connect() first.")
        self._gantry.park(side)
