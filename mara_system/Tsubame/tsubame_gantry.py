"""Tsubame gantry positioning for PL collection, wrapping the `tsubame_sdk`
package (installed editable from ../Tsubame).

The serial session must be held open across every call in a run. Reopening
it resets the Arduino, and with it the firmware's stepper counters (see
tsubame_sdk.connection.TsubameConnection.open). Connect once per worker
process via connect(), sweep wells, close() on shutdown.

Two positions that are easy to confuse:

- home(): the physically verified safe waypoint,
  tsubame_sdk.config.HOME_POSITIONS["home"], sent as the raw
  "park,home,{X},{Y}" command. Every sweep enters and exits through it.
- park(): home() first, then the true mechanical origin (0, 0) via
  "park,park,0,0". Full clearance; also the only place zero() is trusted.

Neither is tsubame_sdk.Tsubame.home(). That raw firmware command moves
straight to the firmware's hardcoded (0, 0) from wherever the gantry is,
which caused a real near-collision on the bench. Don't call it.
"""

from __future__ import annotations

import time
from collections.abc import Callable

from tsubame_sdk import Mode, Tsubame
from tsubame_sdk import config as tsubame_config
from tsubame_sdk.config import PLATE_TYPES, PlateType, ProbeOffset
from tsubame_sdk.connection import TsubameConnection
from tsubame_sdk.tsubame import _well_row_col, iter_wells

DEFAULT_PORT = "COM6"
DEFAULT_PLATE_TYPE = "Thinfilm_16"

# 3x3 grid scan. 15 mm is the spacing that has been run on the real rig; the
# web app and the activity refuse anything larger.
GRID_STEP_MM = 15.0
MAX_GRID_STEP_MM = 15.0
GRID_KEY = "_pl_grid_scan_scratch"  # scratch PLATE_TYPES entry, overwritten per well
# Dwell after each grid point before the next move.
GRID_SETTLE_SECONDS = 0.4
# The firmware's "At park: ..." ack confirms a move was accepted, not that
# the gantry has arrived. Without a dwell the next move blends into this one.
HOME_SETTLE_SECONDS = 0.5
PARK_SETTLE_SECONDS = 0.5

# virtual-grid well label ("A1".."C3") -> numpad-style point label (1-9)
#   1 2 3
#   4 5 6
#   7 8 9
GRID_POINT_LABEL = {f"{row}{col}": (r - 1) * 3 + col for r, row in enumerate("ABC", 1) for col in (1, 2, 3)}

# Called between points/wells; returning True ends the sweep early (the
# gantry still returns home, and parks if the sweep would have).
StopCheck = Callable[[], bool]


def _never_stop() -> bool:
    return False


class StopRequested(Exception):
    """Raised by a sweep that ended early because should_stop() returned True.
    Raised only after the gantry has been returned home (and parked, for grid
    sweeps)."""


class TsubameCharacterize:
    def __init__(self, port: str = DEFAULT_PORT, plate_type: str = DEFAULT_PLATE_TYPE):
        self.port = port
        self.plate_type = plate_type
        self._gantry: Tsubame | None = None
        # Last waypoint this class commanded: "home", "park", "well", or None
        # (fresh connect(), or a manual push software can't observe).
        self._last_position: str | None = None

    # -- session -------------------------------------------------------------

    def connect(self) -> None:
        self._gantry = Tsubame(self.port)
        self._gantry.connect()
        self._last_position = None

    def close(self) -> None:
        """Parks before disconnecting (unless already parked), so the gantry
        is left fully clear on worker shutdown."""
        if self._gantry is not None:
            if self._last_position != "park":
                self.park()
            self._gantry.disconnect()
            self._gantry = None

    @property
    def last_position(self) -> str | None:
        return self._last_position

    @property
    def connection(self) -> TsubameConnection:
        return self._require().conn

    def _require(self) -> Tsubame:
        if self._gantry is None:
            raise RuntimeError("Not connected - call connect() first.")
        return self._gantry

    # -- waypoints -----------------------------------------------------------

    def home(self) -> None:
        """Move to the verified safe waypoint HOME_POSITIONS["home"] (see the
        module docstring; this is NOT tsubame_sdk.Tsubame.home())."""
        gantry = self._require()
        home_x, home_y = tsubame_config.HOME_POSITIONS["home"]
        gantry.conn.send(f"park,home,{home_x},{home_y}")
        gantry.conn.read_until("At park: home")
        time.sleep(HOME_SETTLE_SECONDS)
        self._last_position = "home"

    def park(self) -> None:
        """Two-step park: the safe home waypoint, then the true (0, 0)."""
        gantry = self._require()
        conn = gantry.conn
        if not conn.ping():
            raise RuntimeError(f"No response from Tsubame firmware on {conn.port}")
        home_x, home_y = tsubame_config.HOME_POSITIONS["home"]
        conn.send(f"park,home,{home_x},{home_y}")
        conn.read_until("At park: home")
        time.sleep(PARK_SETTLE_SECONDS)
        conn.send("park,park,0,0")
        conn.read_until("At park: park")
        time.sleep(PARK_SETTLE_SECONDS)
        self._last_position = "park"

    def zero(self) -> None:
        """Re-anchor the firmware origin where the gantry physically is now
        (no motion). Only meaningful right after the gantry was pushed by hand
        to its true hard-stop corner. Refuses unless the last commanded
        position was park() or unknown: zeroing anywhere else silently shifts
        every later absolute move."""
        gantry = self._require()
        if self._last_position not in (None, "park"):
            raise RuntimeError(
                f"Refusing to zero: last commanded gantry position was "
                f"{self._last_position!r}, not park(). Park first, or push the "
                f"gantry by hand to its hard-stop corner before zeroing."
            )
        gantry.conn.send("zero")
        gantry.conn.read_until("Zeroed")
        self._last_position = "park"

    def move_to_well(self, well: str) -> None:
        """Direct move to `well`'s calibrated PL position, with no home()
        first. Only safe from home or from another well on this plate
        (direct well-to-well single-point moves are verified on this rig)."""
        self._require().move_to_well(Mode.PL, self.plate_type, well)
        self._last_position = "well"

    # -- sweeps --------------------------------------------------------------

    def sweep_single(
        self,
        wells: list[str],
        on_point: Callable[[str], None],
        should_stop: StopCheck = _never_stop,
    ) -> None:
        """Single-point (well center) sweep: home -> well -> well ... -> home.
        `on_point(well)` is called once the gantry is at each well."""
        gantry = self._require()
        self.home()
        stopped = False
        try:
            for well in wells:
                if should_stop():
                    stopped = True
                    break
                gantry.move_to_well(Mode.PL, self.plate_type, well)
                self._last_position = "well"
                on_point(well)
        finally:
            self.home()
        if stopped:
            raise StopRequested()

    def sweep_grid(
        self,
        wells: list[str],
        on_point: Callable[[str, str], None],
        step_mm: float = GRID_STEP_MM,
        should_stop: StopCheck = _never_stop,
    ) -> None:
        """3x3 grid sweep of each well, `step_mm` apart, centered on the well's
        calibrated PL center. Serpentine order per well: 1>2>3>6>5>4>7>8>9.
        Homes before the first well and after every well, parks once at the
        end. `on_point(well, point_label)` is called at each grid point.

        Sign caveat: +Y is assumed to be "toward row A". Unverified; point 2
        should read as "up" from the center (point 5) on the bench."""
        if not 0 < step_mm <= MAX_GRID_STEP_MM:
            raise ValueError(f"grid step must be in (0, {MAX_GRID_STEP_MM}] mm, got {step_mm}")
        gantry = self._require()
        self.home()
        stopped = False
        try:
            for well in wells:
                if should_stop():
                    stopped = True
                    break
                self._register_grid_plate_type(well, step_mm)
                for grid_well in iter_wells("A1", "C3"):
                    if should_stop():
                        stopped = True
                        break
                    gantry.move_to_well(Mode.PL, GRID_KEY, grid_well)
                    self._last_position = "well"
                    on_point(well, str(GRID_POINT_LABEL[grid_well]))
                    time.sleep(GRID_SETTLE_SECONDS)
                self.home()
                if stopped:
                    break
        finally:
            if self._last_position == "well":
                self.home()
            self.park()
        if stopped:
            raise StopRequested()

    def _register_grid_plate_type(self, well: str, step_mm: float) -> None:
        """tsubame_sdk can only target labeled wells on a plate (geometry +
        PLATE_OFFSETS anchor); there's no relative-nudge primitive. So each
        well's 3x3 grid is a throwaway 3x3 PlateType under GRID_KEY, offset so
        its center (virtual "B2") lands on `well`'s calibrated PL center."""
        plate = PLATE_TYPES[self.plate_type]
        offset = tsubame_config.PLATE_OFFSETS[self.plate_type]["PL"]
        well_row, well_col = _well_row_col(well)

        center_x = offset.offset_x + (well_col - 1) * plate.col_dist
        center_y = offset.offset_y + (plate.rows - well_row) * plate.row_dist

        PLATE_TYPES[GRID_KEY] = PlateType(col_dist=step_mm, row_dist=step_mm, rows=3, cols=3)
        tsubame_config.PLATE_OFFSETS[GRID_KEY] = {
            "PL": ProbeOffset(offset_x=center_x - step_mm, offset_y=center_y - step_mm),
        }
