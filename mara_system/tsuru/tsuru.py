"""
Modes: PL, UV-Vis, Camera

Tsuru is a Python package for controlling the Tsuru xy gantry and the Ocean optics HDX spectrometer.
It provides an interface to communicate with the device, allowing users to acquire spectral data, configure settings, and perform various operations.

The probes are attached above the gantry in which the xy stage and move the plate to the desired position to measure the sample.
The three modes (PL, UV-Vis, Camera) are locations where the probes are located
To measure a given mode, the gantry will move the plate to the corresponding location and acquire the data from the probe.

To measure a different mode, the gantry will simply move by an offset and collect the data from the corresponding probe.

"""

from collections.abc import Callable, Iterator
from enum import Enum

from tsuru_sdk import config
from tsuru_sdk.connection import TsuruConnection


class Mode(Enum):
    PL = "PL"
    UV_VIS = "UV-Vis"
    CAMERA = "Camera"


def _well_row_col(well: str) -> tuple[int, int]:
    """'B3' -> (2, 3), 1-indexed to match the firmware's own convention."""
    well = well.strip().upper()
    return ord(well[0]) - ord("A") + 1, int(well[1:])


def iter_wells(start_well: str, end_well: str, *, serpentine: bool = True) -> Iterator[str]:
    """
    Yield well labels from start_well to end_well inclusive, row by row.

    Serpentine (default) alternates direction each row - matches the
    firmware's own scan_select order and halves the X travel between rows.
    """
    start_row, start_col = _well_row_col(start_well)
    end_row, end_col = _well_row_col(end_well)

    going_right = True
    for row in range(start_row, end_row + 1):
        cols = range(start_col, end_col + 1) if (going_right or not serpentine) else range(end_col, start_col - 1, -1)
        row_letter = chr(ord("A") + row - 1)
        for col in cols:
            yield f"{row_letter}{col}"
        going_right = not going_right


class Tsuru:
    """
    Stateful wrapper around the Tsuru scanning gantry.

    A scan moves the plate well by well under whichever probe the requested
    Mode is calibrated for. Measurement itself (spectrometer read, camera
    capture) is the caller's responsibility - it's supplied as a per-well
    callback so the plate is guaranteed to have arrived and settled before
    it's invoked.
    """

    def __init__(self, port: str, baud_rate: int = 9600):
        self.port = port
        self.baud_rate = baud_rate
        self._conn: TsuruConnection | None = None

    def __enter__(self) -> "Tsuru":
        self.connect()
        return self

    def __exit__(self, *_exc):
        self.disconnect()

    def connect(self) -> None:
        conn = TsuruConnection(self.port, self.baud_rate)
        conn.open()
        if not conn.ping():
            conn.close()
            raise RuntimeError(f"No response from Tsuru firmware on {self.port}")
        self._conn = conn

    def disconnect(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    @property
    def conn(self) -> TsuruConnection:
        if self._conn is None:
            raise RuntimeError("Not connected - call connect() first (or use Tsuru as a context manager).")
        return self._conn

    def home(self) -> None:
        self.conn.send("home")
        self.conn.read_until("At home")

    def move_to_well(self, mode: Mode, plate_type: str, well: str) -> None:
        """Move the plate so `well` (on `plate_type`) sits under the probe for `mode`; blocks until arrived."""
        plate = config.PLATE_TYPES[plate_type]
        offset = config.PLATE_OFFSETS.get(plate_type, {}).get(mode.value)
        if offset is None:
            raise ValueError(
                f"{plate_type} has no calibrated {mode.value} offset yet - see tsuru_sdk/config.py"
            )

        self.conn.send(
            f"move_well,{offset.offset_x},{offset.offset_y},{plate.col_dist},{plate.row_dist},{plate.rows},{well}"
        )
        self.conn.read_until("At well")

    def scan_plate(
        self,
        mode: Mode,
        plate_type: str,
        start_well: str = "A1",
        end_well: str | None = None,
        on_well: Callable[[str], None] | None = None,
    ) -> None:
        """
        Sweep every well from start_well to end_well (on `plate_type`) under
        the probe for `mode`, calling on_well(well_label) once the plate is
        stationary at each one (e.g. to trigger a spectrometer read).
        """
        if end_well is None:
            plate = config.PLATE_TYPES[plate_type]
            end_well = f"{chr(ord('A') + plate.rows - 1)}{plate.cols}"

        for well in iter_wells(start_well, end_well):
            self.move_to_well(mode, plate_type, well)
            if on_well is not None:
                on_well(well)

    def scan_pl_then_uvvis(
        self,
        plate_type: str,
        start_well: str = "A1",
        end_well: str | None = None,
        on_pl_well: Callable[[str], None] | None = None,
        on_uvvis_well: Callable[[str], None] | None = None,
    ) -> None:
        """
        Scan the whole plate range under the PL probe, then move the plate
        by the calibrated PL -> UV-Vis delta and scan the same range again
        under the UV-Vis probe.
        """
        self.scan_plate(Mode.PL, plate_type, start_well, end_well, on_pl_well)
        self.scan_plate(Mode.UV_VIS, plate_type, start_well, end_well, on_uvvis_well)
