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
from tsuru_sdk.tsuru import _well_row_col, iter_wells

from mara_system.robot_protocols.tests.tsuru_test import park_sequence

DEFAULT_PORT = "COM6"
DEFAULT_PLATE_TYPE = "Thinfilm_16"

# 3x3-grid PL scan (characterize_grid) -- see that method's docstring for the
# scratch-PlateType derivation this mirrors from the original
# characterize/tsuru_pl_grid_scan.py script.
GRID_STEP_MM = 15.0
GRID_COL_DIST = GRID_STEP_MM  # +X = further right, matching every real PlateType's convention
GRID_ROW_DIST = GRID_STEP_MM  # see "Sign caveat" in characterize_grid's docstring
GRID_KEY = "_pl_grid_scan_scratch"  # scratch PLATE_TYPES entry, overwritten per well
GRID_SETTLE_SECONDS = 0.4  # dwell after each grid point before the next move_well, see characterize_grid
# Dwell after home()'s own move before the caller's next command goes out --
# the firmware's "At park: home" ack apparently confirms the move was
# *accepted*, not that the gantry has physically arrived/settled, so a
# characterize()/characterize_grid() call right after home() could still
# send its move_to_well while the home move was still in flight, blending
# the two into one continuous park -> well path with no visible stop at
# home. Same class of issue GRID_SETTLE_SECONDS already guards against
# between grid points.
HOME_SETTLE_SECONDS = 0.5

# virtual-grid well label ("A1".."C3") -> numpad-style point label (1-9)
GRID_POINT_LABEL = {f"{row}{col}": (r - 1) * 3 + col for r, row in enumerate("ABC", 1) for col in (1, 2, 3)}


class TsuruCharacterize:
    def __init__(self, port: str = DEFAULT_PORT, plate_type: str = DEFAULT_PLATE_TYPE):
        self.port = port
        self.plate_type = plate_type
        self._gantry: Tsuru | None = None
        # Last waypoint this class itself commanded the gantry to -- "home",
        # "park", "well", or None (fresh connect(), or a manual physical
        # push that software can't observe). zero() only trusts "park" or
        # None (the latter covers the human-verified-by-hand case); see
        # zero()'s own docstring for why "home" specifically must never be
        # trusted for a zero.
        self._last_position: str | None = None

    def connect(self) -> None:
        self._gantry = Tsuru(self.port)
        self._gantry.connect()
        self._last_position = None

    def close(self) -> None:
        """Parks (not just homes) before disconnecting -- home() is only a
        safe mid-move waypoint (see its own docstring), not full clearance;
        leaving the gantry there as the final resting state on worker
        shutdown/cancel defeats the reason park() exists as the separate,
        further step. park() also leaves _last_position as "park", which is
        what zero() trusts on the next session anyway.

        Skips the park move entirely if the gantry is already parked --
        park() unconditionally re-runs the full home -> park sequence
        (see its own docstring), so calling it on an already-parked gantry
        just re-homes and re-parks for no reason. Anything else -- "home",
        "well", or unknown/None -- still gets a real park() call, since
        those aren't full Dobot clearance."""
        if self._gantry is not None:
            if self._last_position != "park":
                self.park()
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
        # Always route through home first -- a direct move straight to an
        # arbitrary well from wherever the gantry previously sat was
        # clipping the rig. Caller (activities.py) calls home() again after
        # capturing the spectrum, completing the home -> well -> home trip;
        # not split out here since the caller needs to read the spectrometer
        # while still at the well, before that return move.
        self.home()
        self._gantry.move_to_well(Mode.PL, self.plate_type, well)

    def move_to_well(self, well: str) -> None:
        """Move directly to `well`'s calibrated PL position -- no leading
        home(), unlike characterize(). Only safe when the caller already
        knows a direct move from wherever the gantry currently sits won't
        clip anything -- e.g. well-to-well within one multi-well
        characterize_films sweep, confirmed physically safe on this rig
        (unlike an arbitrary previous position, which characterize()'s own
        home-first behavior exists to guard against)."""
        if self._gantry is None:
            raise RuntimeError("Not connected - call connect() first.")
        self._gantry.move_to_well(Mode.PL, self.plate_type, well)
        self._last_position = "well"

    def home(self) -> None:
        """Move to the physically-verified-safe waypoint
        (tsuru_sdk.config.HOME_POSITIONS["home"], "measured on the physical
        rig" per that module's own comment) -- NOT tsuru_sdk.Tsuru's raw
        "home" firmware command (tsuru_sdk.Tsuru.home()). That command moves
        straight to the firmware's own hardcoded (0, 0)
        (Tsuru_Firmware.ino's `homex = 0, homey = 0`), a position that has
        never been verified clear from an arbitrary well -- confirmed the
        hard way when a live characterize_film run moving straight there
        nearly collided and the gantry had to be powered off. Sends the
        same raw "park,home,{X},{Y}" command park_sequence()'s first leg
        uses (tsuru_sdk.Tsuru doesn't expose this as a method of its own),
        landing at HOME_POSITIONS["home"] instead of the firmware's (0, 0).

        Sleeps HOME_SETTLE_SECONDS after the firmware's "At park: home" ack
        -- that ack confirms the move was accepted, not that the gantry has
        physically arrived, so without this dwell a caller's very next move
        command (e.g. characterize()'s move_to_well) could go out while the
        gantry was still travelling to home, blending the two moves into one
        continuous path with no visible stop at home. Confirmed on real
        hardware: a live characterize_film_grid run went straight from
        park() to well A1 with no pause at home."""
        if self._gantry is None:
            raise RuntimeError("Not connected - call connect() first.")
        home_x, home_y = tsuru_config.HOME_POSITIONS["home"]
        self._gantry.conn.send(f"park,home,{home_x},{home_y}")
        self._gantry.conn.read_until("At park: home")
        time.sleep(HOME_SETTLE_SECONDS)
        self._last_position = "home"

    def position_camera(self, well: str) -> None:
        """Move the probe/gantry to `well`'s calibrated camera position,
        for camera_capture -- unlike characterize()'s PL position, this uses
        Mode.CAMERA's own PLATE_OFFSETS anchor (see tsuru_sdk/config.py)."""
        if self._gantry is None:
            raise RuntimeError("Not connected - call connect() first.")
        self.home()
        self._gantry.move_to_well(Mode.CAMERA, self.plate_type, well)

    def move_to_well_camera(self, well: str) -> None:
        """Move directly to `well`'s calibrated camera position -- no
        leading home(), unlike position_camera(). Only safe when the
        caller already knows a direct move from wherever the gantry
        currently sits won't clip anything -- e.g. well-to-well within one
        multi-well camera_captures sweep, confirmed physically safe on
        this rig under camera positioning too (same confirmation PL's
        move_to_well already had)."""
        if self._gantry is None:
            raise RuntimeError("Not connected - call connect() first.")
        self._gantry.move_to_well(Mode.CAMERA, self.plate_type, well)
        self._last_position = "well"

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
        then walked point by point in characterize_grid()'s own move_to_well()
        loop."""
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

        Full trip is home -> [9-point scan] -> home -> park -- park only on
        exit, not entry. Entry only needs home(): that's already documented
        as safe from an arbitrary prior position (see home()'s own
        docstring), so a leading park() there added nothing but three
        wasted moves (park() is itself a two-leg home-then-park sequence,
        so "park() then home()" was actually home -> park -> home before
        the scan even started -- confirmed live: back-to-back grid scans
        were re-homing and re-parking every single call regardless of
        where the gantry already was, since neither park() nor this
        entry had an "already there" check). Exit still parks, though --
        each film's grid characterize runs one-by-one, in between which the
        Dobot needs the gantry fully parked to move the next film onto/off
        the characterization plate (transfer_to_characterization holds
        arm_lock across its own park_for_transfer call, but this method
        can't assume it's still parked from that by the time this
        particular call runs, nor that nothing else moved it in between)
        -- so this still leaves the gantry parked on exit, just no longer
        requires it parked (or re-parks it) on entry too.

        Walks the 9 points with our own loop over move_to_well() rather than
        tsuru_sdk.Tsuru.scan_plate() -- scan_plate() (and by extension this
        method, before this rewrite) has never actually been exercised
        against real hardware anywhere in the Tsuru repo; only the single-
        call move_to_well() primitive it would loop has (testing/
        move_to_well.py sends the identical move_well wire command). Same
        well order (iter_wells' serpentine 1>2>3>6>5>4>7>8>9) and per-point
        callback timing scan_plate's on_well gave us, just without routing
        through that untested wrapper.

        Sign caveat: this assumes +Y (as sent to move_well) is physically
        "toward row A" / "up" on the bench, matching the assumption behind
        PLATE_OFFSETS' own offset_y calibration. That's unverified
        hardware-direction knowledge -- jog to grid point 2 (should read as
        "up"/toward row A from center) vs point 8 before trusting a real
        run, and flip GRID_ROW_DIST's sign above if it's backwards."""
        if self._gantry is None:
            raise RuntimeError("Not connected - call connect() first.")
        self._register_grid_plate_type(well)

        # home -> [9-point scan] -> home -> park -- see this method's own
        # docstring for why entry only homes (no leading park) while exit
        # still parks.
        self.home()
        for grid_well in iter_wells("A1", "C3"):
            self._gantry.move_to_well(Mode.PL, GRID_KEY, grid_well)
            on_point(str(GRID_POINT_LABEL[grid_well]))
            time.sleep(GRID_SETTLE_SECONDS)
        self.home()
        self.park()

    def characterize_grid_multi(self, wells: list[str], on_point) -> None:
        """Multi-well version of characterize_grid for a continuous,
        plate-wide scan (e.g. ScanPlPlateGridWorkflow) where every well is
        scanned back-to-back with no Dobot transfer interleaved in between.

        characterize_grid's own park -> home -> [9pt] -> home -> park per
        call exists because PickupWorkflow/TwoStepFilmWorkflow spread
        separate wells' grid scans out over time, each interleaved with
        that well's own Dobot transfer -- which needs the gantry parked
        clear before/after. Here, nothing else touches the gantry mid-
        sweep, so parking after every single well is pure overhead (and
        extra unnecessary motion) -- this only parks once, right at the
        very end. It still homes before the first well and again after
        every well's own 9-point scan (including the last, right before
        that final park), same as characterize_grid -- well-to-well with no
        home in between has only been confirmed safe for a single-point
        read (see characterize_films), not specifically verified after a
        full grid scan, so each well's grid still gets its own clean
        entry/exit through the safe home waypoint.

        `on_point(well, point_label)` is called once per grid point, same
        timing guarantee as characterize_grid's own on_point -- just with
        `well` added since one call now spans multiple wells."""
        if self._gantry is None:
            raise RuntimeError("Not connected - call connect() first.")
        self.home()
        for well in wells:
            self._register_grid_plate_type(well)
            for grid_well in iter_wells("A1", "C3"):
                self._gantry.move_to_well(Mode.PL, GRID_KEY, grid_well)
                on_point(well, str(GRID_POINT_LABEL[grid_well]))
                time.sleep(GRID_SETTLE_SECONDS)
            self.home()
        self.park()

    def park(self) -> None:
        """Move the probe fully out of the way -- e.g. so the Dobot can drop
        off a film without colliding with it -- via the real two-step park
        sequence: first to the verified-safe HOME_POSITIONS["home"] waypoint
        (same "park,home,{X},{Y}" this class's own home() sends), then on to
        the true x=0,y=0 park position, via
        robot_protocols/tests/tsuru_test.py's park_sequence(). Does NOT call
        tsuru_sdk.Tsuru's raw home() command first -- that goes straight to
        the firmware's own hardcoded (0, 0)
        (Tsuru_Firmware.ino's `homex = 0, homey = 0`), which is a different,
        unverified position that risked a real collision when tried
        directly from a well (see home()'s own docstring); adding it here
        would just reintroduce that same unsafe direct jump before the
        actually-safe staged sequence even started.

        park_sequence() itself sleeps PARK_SETTLE_SECONDS after each leg's
        own ack before returning -- same reasoning as this class's own
        home()'s HOME_SETTLE_SECONDS dwell (the ack only confirms the move
        was accepted, not physically completed). Matters most for callers
        like dobot/activities.py's transfer_to_characterization, which
        starts the actual Dobot move the instant this method returns -- the
        characterization plate sits on this gantry, so without that dwell
        the Dobot could start moving in before the plate has physically
        finished arriving."""
        if self._gantry is None:
            raise RuntimeError("Not connected - call connect() first.")
        park_sequence(self._gantry.conn)
        self._last_position = "park"

    def zero(self) -> None:
        """Re-anchors the firmware's coordinate origin at wherever the
        gantry physically is right now -- no motion at all, just tells the
        steppers "position 0 is here" (Tsuru_Firmware.ino's zeroPosition()).
        Only call this immediately after physically pushing the gantry by
        hand to its true hard-stop corner (probe fully left, plate fully
        away from the motor) -- calling it anywhere else silently makes
        every subsequent absolute-coordinate move (home/park/well/grid
        point) wrong. Every new serial connection resets the Arduino (see
        tsuru_sdk.connection.TsuruConnection.open's reset_delay), which
        resets the stepper position counters too -- so this needs to be
        redone once per worker session, not once ever. Sends the raw
        "zero" command directly since tsuru_sdk.Tsuru doesn't expose it as
        a method of its own.

        Refuses to run if the last commanded move this class knows about
        was home() -- HOME_POSITIONS["home"] is a verified-safe waypoint,
        not the true hard-stop corner (see home()'s own docstring), and
        zeroing there would silently corrupt every later absolute move.
        Only park() (the real hard-stop corner) or an unknown/fresh
        position (None -- a new connect(), or a human physically pushing
        the gantry by hand, which this class can't observe in software) are
        trusted."""
        if self._gantry is None:
            raise RuntimeError("Not connected - call connect() first.")
        if self._last_position not in (None, "park"):
            raise RuntimeError(
                f"Refusing to zero: last commanded gantry position was "
                f"{self._last_position!r}, not park(). Zeroing anywhere but "
                f"the true hard-stop corner silently corrupts every later "
                f"absolute move -- call park() first, or physically push "
                f"the gantry by hand to its hard-stop corner before zeroing."
            )
        self._gantry.conn.send("zero")
        self._gantry.conn.read_until("Zeroed")
        # Zeroing is a no-motion re-anchor at the current physical spot,
        # which -- per the guard above -- is now known to be the true
        # hard-stop corner, i.e. the same place park() lands.
        self._last_position = "park"

    @property
    def connection(self) -> TsuruConnection:
        """The raw serial connection, for callers that need commands
        tsuru_sdk.Tsuru doesn't expose (e.g. robot_protocols/tests/tsuru_test.py's
        raw park sequence) without opening a second connection on the same
        port."""
        if self._gantry is None:
            raise RuntimeError("Not connected - call connect() first.")
        return self._gantry.conn
