"""Tsuru gantry positioning, wrapping the `tsuru_sdk` package (installed as
an editable local dependency from ../../Tsuru).

move_to_well() requires a session held open across every call in the run --
reopening the serial connection per well resets the Arduino's calibrated
state (see tsuru_sdk.tsuru.Tsuru). Connect once per worker process via
connect(), call characterize(well) per film, close() when the run is done.
"""

from __future__ import annotations

import time

from tsuru_sdk import Mode, Tsuru
from tsuru_sdk import config as tsuru_config
from tsuru_sdk.config import PLATE_TYPES, PlateType, ProbeOffset
from tsuru_sdk.connection import TsuruConnection
from tsuru_sdk.tsuru import _well_row_col

DEFAULT_PORT = "COM6"
DEFAULT_PLATE_TYPE = "Thinfilm_20"

# 3x3-grid PL scan (characterize_grid) -- see that method's docstring for the
# scratch-PlateType derivation this mirrors from the original
# characterize/tsuru_pl_grid_scan.py script.
GRID_STEP_MM = 15.0
GRID_COL_DIST = GRID_STEP_MM  # +X = further right, matching every real PlateType's convention
GRID_ROW_DIST = GRID_STEP_MM  # see "Sign caveat" in characterize_grid's docstring
GRID_KEY = "_pl_grid_scan_scratch"  # scratch PLATE_TYPES entry, overwritten per well
GRID_SETTLE_SECONDS = 0.4  # dwell after each grid point before the next move_well, see characterize_grid

# virtual-grid well label ("A1".."C3") -> numpad-style point label (1-9)
GRID_POINT_LABEL = {f"{row}{col}": (r - 1) * 3 + col for r, row in enumerate("ABC", 1) for col in (1, 2, 3)}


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

    def position_camera(self, well: str) -> None:
        """Move the probe/gantry to `well`'s calibrated camera position,
        for camera_capture -- unlike characterize()'s PL position, this uses
        Mode.CAMERA's own PLATE_OFFSETS anchor (see tsuru_sdk/config.py)."""
        if self._gantry is None:
            raise RuntimeError("Not connected - call connect() first.")
        self._gantry.move_to_well(Mode.CAMERA, self.plate_type, well)

    def _register_grid_plate_type(self, well: str) -> None:
        """Register a scratch 3x3, 15mm-spaced PlateType (plus its matching PL
        PLATE_OFFSETS entry) under GRID_KEY, whose center well (virtual "B2")
        lands on `well`'s calibrated PL center on self.plate_type.

        tsuru_sdk's Tsuru.move_well only knows how to target a labeled well on
        a *plate*, computed from a PlateType's geometry plus a
        PLATE_OFFSETS[plate_type][mode] anchor -- there's no lower-level
        "nudge by X/Y mm" primitive exposed. So each real well's 3x3 grid is
        modeled as a temporary, throwaway PlateType registered into
        tsuru_sdk.config.PLATE_TYPES under GRID_KEY, paired with a matching
        scratch PLATE_OFFSETS["PL"] entry, algebraically placed so the grid's
        center well lands exactly on the real well's calibrated PL center --
        then scanned with the ordinary Tsuru.scan_plate()."""
        plate = PLATE_TYPES[self.plate_type]
        offset = tsuru_config.PLATE_OFFSETS[self.plate_type]["PL"]
        well_row, well_col = _well_row_col(well)

        center_x = offset.offset_x + (well_col - 1) * plate.col_dist
        center_y = offset.offset_y + (plate.rows - well_row) * plate.row_dist

        PLATE_TYPES[GRID_KEY] = PlateType(
            col_dist=GRID_COL_DIST,
            row_dist=GRID_ROW_DIST,
            rows=3,
            cols=3,
        )
        tsuru_config.PLATE_OFFSETS[GRID_KEY] = {
            "PL": ProbeOffset(offset_x=center_x - GRID_COL_DIST, offset_y=center_y - GRID_ROW_DIST),
        }

    def characterize_grid(self, well: str, on_point) -> None:
        """9-point 3x3 PL grid scan centered on `well`'s calibrated PL
        center (10mm apart), for wells where the film doesn't reliably end
        up centered. Grid points are labeled 1-9 like a numpad, 5 = center:
            1 2 3
            4 5 6
            7 8 9
        Collection snakes per well: 1>2>3>6>5>4>7>8>9 (row-major serpentine).

        `on_point(point_label)` is called once per grid point after the
        gantry has arrived and settled -- point_label is "1".."9" (str).
        Caller is responsible for capturing/saving a spectrum inside it.

        Sign caveat: this assumes +Y (as sent to move_well) is physically
        "toward row A" / "up" on the bench, matching the assumption behind
        PLATE_OFFSETS' own offset_y calibration. That's unverified
        hardware-direction knowledge -- jog to grid point 2 (should read as
        "up"/toward row A from center) vs point 8 before trusting a real
        run, and flip GRID_ROW_DIST's sign above if it's backwards."""
        if self._gantry is None:
            raise RuntimeError("Not connected - call connect() first.")
        self._register_grid_plate_type(well)

        def _on_grid_well(grid_well: str) -> None:
            on_point(str(GRID_POINT_LABEL[grid_well]))
            time.sleep(GRID_SETTLE_SECONDS)

        self._gantry.scan_plate(Mode.PL, GRID_KEY, "A1", "C3", on_well=_on_grid_well)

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
        tsuru_sdk.Tsuru doesn't expose (e.g. _robots/tests/tsuru_test.py's
        raw park sequence) without opening a second connection on the same
        port."""
        if self._gantry is None:
            raise RuntimeError("Not connected - call connect() first.")
        return self._gantry.conn
