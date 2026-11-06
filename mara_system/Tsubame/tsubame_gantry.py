"""Tsubame gantry motion, wrapping the `tsubame_sdk` package (an editable local
dependency from ../Tsubame).

The serial session stays open for the whole worker process: reopening it resets
the Arduino, which makes wherever the gantry physically sits the new origin.
"""

from __future__ import annotations

import time

from tsubame_sdk import Mode, Tsubame
from tsubame_sdk import config as tsubame_config
from tsubame_sdk.config import PLATE_TYPES, PlateType, ProbeOffset
from tsubame_sdk.tsubame import _well_row_col, iter_wells

DEFAULT_PORT = "COM6"
DEFAULT_PLATE_TYPE = "Thinfilm_16"

GRID_STEP_MM = 15.0
GRID_KEY = "_pl_grid_scan_scratch"  # scratch PLATE_TYPES entry, overwritten per well
GRID_DWELL_SECONDS = 1.0  # visible stop at each grid point
# The firmware's "At park: ..." ack confirms a move was accepted, not that the
# gantry has arrived. Without this dwell the next move blends into this one.
PARK_SETTLE_SECONDS = 0.5


class TsubameGantry:
    def __init__(self, port: str = DEFAULT_PORT, plate_type: str = DEFAULT_PLATE_TYPE):
        self.port = port
        self.plate_type = plate_type
        self._gantry: Tsubame | None = None
        self._parked = False

    def connect(self) -> None:
        self._gantry = Tsubame(self.port)
        self._gantry.connect()
        self._parked = False

    def close(self) -> None:
        """Parks before disconnecting, unless already parked."""
        if self._gantry is not None:
            if not self._parked:
                self.park()
            self._gantry.disconnect()
            self._gantry = None

    def home(self) -> None:
        """Move to the measured-safe waypoint HOME_POSITIONS["home"]. This is
        NOT tsubame_sdk.Tsubame's raw "home" firmware command, which goes
        straight to the firmware's own (0, 0): a direct move there from a well
        nearly caused a real collision on the bench."""
        if self._gantry is None:
            raise RuntimeError("Not connected - call connect() first.")
        home_x, home_y = tsubame_config.HOME_POSITIONS["home"]
        self._gantry.conn.send(f"park,home,{home_x},{home_y}")
        self._gantry.conn.read_until("At park: home")
        time.sleep(PARK_SETTLE_SECONDS)
        self._parked = False

    def park(self) -> None:
        """Clear the gantry out of the way: the safe home waypoint first, then
        the true (0, 0) park position."""
        if self._gantry is None:
            raise RuntimeError("Not connected - call connect() first.")
        conn = self._gantry.conn
        if not conn.ping():
            raise RuntimeError(f"No response from Tsubame firmware on {conn.port}")
        self.home()
        conn.send("park,park,0,0")
        conn.read_until("At park: park")
        time.sleep(PARK_SETTLE_SECONDS)
        self._parked = True

    def _register_grid_plate_type(self, well: str) -> None:
        """tsubame_sdk can only target a labeled well on a plate, with no "nudge
        by X/Y mm" primitive. So each well's 3x3 grid is modeled as a throwaway
        PlateType whose center well (virtual "B2") lands on `well`'s calibrated
        PL center on self.plate_type."""
        plate = PLATE_TYPES[self.plate_type]
        offset = tsubame_config.PLATE_OFFSETS[self.plate_type]["PL"]
        well_row, well_col = _well_row_col(well)

        center_x = offset.offset_x + (well_col - 1) * plate.col_dist
        center_y = offset.offset_y + (plate.rows - well_row) * plate.row_dist

        PLATE_TYPES[GRID_KEY] = PlateType(
            col_dist=GRID_STEP_MM,
            row_dist=GRID_STEP_MM,
            rows=3,
            cols=3,
        )
        tsubame_config.PLATE_OFFSETS[GRID_KEY] = {
            "PL": ProbeOffset(offset_x=center_x - GRID_STEP_MM, offset_y=center_y - GRID_STEP_MM),
        }

    def scan_grid(self, well: str) -> None:
        """The production 3x3 PL grid scan's motion around `well`, with no
        spectrometer: home -> 9 points in a serpentine -> home -> park."""
        if self._gantry is None:
            raise RuntimeError("Not connected - call connect() first.")
        self._register_grid_plate_type(well)

        self.home()
        for grid_well in iter_wells("A1", "C3"):
            self._gantry.move_to_well(Mode.PL, GRID_KEY, grid_well)
            time.sleep(GRID_DWELL_SECONDS)
        self.home()
        self.park()
