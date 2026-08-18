import csv
from typing import List, Dict, Any, Tuple
from dataclasses import dataclass
from io import StringIO
from datetime import datetime, timedelta
import time
import threading

from opentrons.protocol_api import RuntimeParameterRequiredError
from opentrons import protocol_api
from opentrons.protocol_api import SINGLE, PARTIAL_COLUMN
from opentrons.types import Point

# ---------------------------------------------------------------------------
# Experiment parameters
# Anything you might want to change between runs lives here at the top,
# not buried in the run() function.
# ---------------------------------------------------------------------------
# Drop-casting volumes (µL)
DROP_VOL = 5  # how much to deposit on the substrate

# How long (seconds) the pipette arm holds position over each freshly
# dropped spot before moving on to the next one -- keeps the OT2 fully
# clear so the Dobot can reach in and transfer that film to the external
# anneal heater without a collision. The two-step workflow
# (workflows.py's TwoStepSynthesisWorkflow) starts that transfer
# TRANSFER_START_DELAY (50s) after this drop's TIMER_START marker (fired
# right when the drop lands, see drop_cast_single); the transfer itself
# takes ~30s (7s to pick up, ~11s to drop off at the external heater, the
# rest is travel), so it lands well inside this 100s window with margin
# on both ends.
HOT_CAST_SECONDS = 100

# Film-plate drop-cast grid, tuned via dropcast_position.py's position-check script.
GRID_COLS = 4          # spots across (X) per row
GRID_ROWS = 4          # spots deep (Y), within the film plate's own footprint
GRID_PITCH = (115.0 - 22.0) / 3  # mm between adjacent spots -- 4x 22mm films spanning 12cm total edge-to-edge
GRID_X_OFFSET = None   # mm from anchor's A1 in X; None = center on GRID_PITCH
GRID_Y_OFFSET = None   # mm from anchor's A1 in Y; None = center on GRID_PITCH
GRID_Z_OFFSET = -11.5   # mm added to the heater-top Z (80 mm, set in set_film_plate_16) Set at -13.0 when glass + holder
HOVER_HEIGHT = 1.5     # mm above each spot to hover at for a visual check

DROPCAST_Z_OFFSET = 1.8 # mm added to the heater-top Z (80 mm, set in set_film_plate_16) Set at -13.0 when glass + holder

# Pre-set which steps to run. Edit these before uploading to the robot: on a
# real run through the Opentrons App there's no terminal for input() to read
# from, so these booleans are the only way to skip a step there.
RUN_DROP_CASTING = False

# Well plate starting column -- must match mara_formulate.py's own
# START_INDEX, since this file reads precursor out of the same plate_96
# column that run mixed.
START_INDEX = 0  # 0-indexed plate column to start filling from (e.g. 2 = column 3, 4 = column 5, etc.) -- must be 0-11 and leave enough room for all samples to fit in the 12-column plate_96

# Sample batch data (sample_id, film_num, film_well, well, anneal_time,
# temperature, PbI2_vol, MAI_vol, BAAc_vol, PbI2_ratio, MAI_ratio, BAAc_ratio)
# comes from a CSV runtime parameter (see add_parameters below) instead of a
# pasted-in string -- pick a CSV in the Opentrons App/touchscreen at run
# setup, or point two_step_starter.py at one (it uploads it automatically).
# This is the same CSV mara_formulate.py's own run reads -- see
# workflows.py's TwoStepSynthesisWorkflow docstring for the full sequence.
# FALLBACK_BATCH_CSV is only ever read during parameter-less protocol
# analysis (e.g. right after upload, before a CSV is selected) -- see run()
# and the CSVParameter docs' RuntimeParameterRequiredError pattern. It is
# never used for an actual run.
FALLBACK_BATCH_CSV = """sample_id,film_num,film_well,well,anneal_time,temperature,PbI2_vol,MAI_vol,BAAc_vol,PbI2_ratio,MAI_ratio,BAAc_ratio
FALLBACK,1,A1,A9,5,150,60.0,120.0,120.0,1.0,2.0,2.0
"""


# ---------------------------------------------------------------------------
# Pickup timer -- inlined here (rather than imported from mara.utils) so this
# protocol file has no dependency on the rest of the repo being installed.
# Only tracks wall-clock time in this local Python process, so it's only
# meaningful when running via opentrons_execute with a terminal attached --
# not when uploaded through the Opentrons App.
# ---------------------------------------------------------------------------
active_timers = {}

class TimerThread(threading.Thread):
    def __init__(self, material_id, duration_min):
        super().__init__()
        self.material_id = material_id
        self.duration = timedelta(minutes=duration_min)
        self.start_time = datetime.now()
        self.end_time = self.start_time + self.duration

    def run(self):
        time.sleep(self.duration.total_seconds())
        print(f"[{datetime.now().strftime('%H:%M:%S')}] Material {self.material_id} is done!")

def add_material(material_id, duration_min):
    print(f"[{datetime.now().strftime('%H:%M:%S')}] Timer started for {material_id} ({duration_min} min)")
    thread = TimerThread(material_id, duration_min)
    active_timers[material_id] = thread
    thread.start()


# Opentrons API version requirements
requirements = {"robotType": "OT-2", "apiLevel": "2.27"}


def add_parameters(parameters: protocol_api.ParameterContext) -> None:
    """Registers the batch_csv runtime parameter -- pick a CSV file for it
    in the Opentrons App/touchscreen at run setup (or via
    two_step_starter.py/MaraClient.upload_data_file + create_run's
    run_time_parameter_files, see mara_system/ot2/activities.py). Requires
    apiLevel >= 2.20 (this file declares 2.27).

    Also registers target_film_id -- this run only ever drop-casts ONE
    film-plate position (1-16, row-major A1..D4, same numbering
    set_film_plate_16 uses), not the whole plate; see run()'s own comment.
    The two-step workflow re-uploads and re-plays this same protocol once
    per film, passing a different target_film_id each time via
    run_time_parameter_values (see ot2/activities.py)."""
    parameters.add_csv_file(
        variable_name="batch_csv",
        display_name="Batch CSV",
        # Opentrons rejects any CSV parameter description over 100
        # characters (ParameterNameError) -- the full column list
        # (sample_id,film_num,film_well,well,anneal_time,temperature,
        # PbI2_vol,MAI_vol,BAAc_vol,PbI2_ratio,MAI_ratio,BAAc_ratio) is 115
        # characters, so this is a shortened human-readable summary instead.
        description="CSV with sample_id, well, anneal_time, temperature, and precursor volumes/ratios per film.",
    )
    parameters.add_int(
        variable_name="target_film_id",
        display_name="Target film ID",
        description="Which film-plate position (1-16, row-major A1..D4) to drop-cast this run.",
        default=1,
        minimum=1,
        maximum=16,
    )


def _load_sample_data_from_csv(csv_text: str) -> List[Dict[str, Any]]:
    """Parse the batch CSV (ID, film_num, film_well, well, anneal_time,
    temperature, PbI2_vol, MAI_vol, BAAc_vol, ...) into SampleParameters'
    shape. film_well (e.g. "A1") is just film_num's human-readable equivalent
    under set_film_plate_16's row-major numbering -- film_num is what's
    actually used as the film_wells lookup key, film_well is ignored.
    vol_PbI2/vol_BAAc/vol_MAI aren't used by this file's own run() (they only
    matter to mara_formulate.py's own copy of this same parser), but are
    parsed and validated here too since both files read the identical CSV
    independently -- see the module docstring's no-shared-dependency
    rationale."""
    reader = csv.DictReader(StringIO(csv_text))
    return [
        {
            "sample_id": row["sample_id"],
            "film_id": int(row["film_num"]),
            "well": row["well"],
            "temperature": float(row["temperature"]),
            "anneal_min": float(row["anneal_time"]),
            "vol_PbI2": float(row["PbI2_vol"]),
            "vol_BAAc": float(row["BAAc_vol"]),
            "vol_MAI": float(row["MAI_vol"]),
        }
        for row in reader
    ]


@dataclass
class SampleParameters:
    """Container for a single sample's parameters."""
    sample_id: str
    film_id: int     # key into film_wells (from set_film_plate_16) -- where this sample gets drop-cast
    well: str        # source well label (e.g. "A1") -- samples sharing a well are drawn from the same physical precursor mix
    vol_PbI2: float  # not used by this file's own run() -- kept so the CSV row shape/validation matches mara_formulate.py's, which does use it
    vol_BAAc: float
    vol_MAI: float
    temperature: float  # Temperature in °C
    anneal_min: float  # How long after drop-casting this sample can be picked up, in minutes

#--- Functions for sample parameter validation and conversion ---#
def validate_sample_parameters(samples: List[SampleParameters]) -> Tuple[bool, str]:
    """Validate sample parameters."""
    if not samples:
        return False, "No samples provided"

    for sample in samples:
        vol_pbi2 = sample.vol_PbI2
        vol_baac = sample.vol_BAAc
        vol_mai = sample.vol_MAI
        temp = sample.temperature
        sid = sample.sample_id
        anneal_min = sample.anneal_min

        if vol_pbi2 < 0 or vol_pbi2 > 290:
            return False, f"Sample {sid}: vol_PbI2 must be 0-290 µL, got {vol_pbi2}"
        if vol_baac < 0 or vol_baac > 290:
            return False, f"Sample {sid}: vol_BAAc must be 0-290 µL, got {vol_baac}"
        if vol_mai < 0 or vol_mai > 290:
            return False, f"Sample {sid}: vol_MAI must be 0-290 µL, got {vol_mai}"
        if temp < 0 or temp > 150:
            return False, f"Sample {sid}: temperature must be 0-150°C, got {temp}"
        if anneal_min < 0 or anneal_min > 60:
            return False, f"Sample {sid}: anneal_min must be 0-60 min, got {anneal_min}"
        if sample.film_id < 1:
            return False, f"Sample {sid}: film_id must be >= 1, got {sample.film_id}"

    film_ids = [s.film_id for s in samples]
    dupes = sorted({fid for fid in film_ids if film_ids.count(fid) > 1})
    if dupes:
        return False, f"Duplicate film_ID(s) assigned to more than one sample: {dupes}"

    return True, "All samples valid"


def validate_wells_fit_column(n_wells: int, start_index: int = 0) -> Tuple[bool, str]:
    """Validate that the unique source wells fit in one plate_96 column (8
    rows) starting at start_index."""
    if start_index < 0 or start_index > 11:
        return False, f"START_INDEX must be 0-11, got {start_index}"
    if n_wells <= 0 or n_wells > 8:
        return False, f"Need 1-8 unique source wells to fit in one plate_96 column, got {n_wells}"
    return True, "wells fit"


def group_samples_by_well(samples: List[SampleParameters]) -> List[str]:
    """Unique well labels in first-seen order (e.g. ["A1", "A2"]) -- each one
    was filled with precursor and mixed once by mara_formulate.py's own run,
    and drop-cast here draws repeatedly from that same physical well for
    every sample assigned to it."""
    return list(dict.fromkeys(s.well for s in samples))

#--- Drop-cast-only pipette helper ---#
class Quasi2DProtocol:
    def __init__(self, protocol, pip20):
        self.protocol = protocol
        self.pip20 = pip20
        self.n_wells = 8

    def _get_wells(self, plate, index: int = 0) -> list:
        """Return the target wells (one plate column) at the given index."""
        return plate.columns()[index]

    def _get_tips_config(self, n, tiprack):
        """Return tip pickup configuration based on number of tips.
        start nozzle: H1
        Possible end nozzles are: G1, F1, E1, D1, C1, B1 | 2, 3, 4, 5, 6, 7

        """
        if n == 1:
            return {"style": SINGLE, "start": "H1", "tip_racks": [tiprack]}
        elif n == 2:
             return {"style": PARTIAL_COLUMN, "start": "H1", "end": "G1", "tip_racks": [tiprack]}
        elif n == 3:
             return {"style": PARTIAL_COLUMN, "start": "H1", "end": "F1", "tip_racks": [tiprack]}
        elif n == 4:
            return {"style": PARTIAL_COLUMN, "start": "H1", "end": "E1", "tip_racks": [tiprack]}
        elif n == 5:
            return {"style": PARTIAL_COLUMN, "start": "H1", "end": "D1", "tip_racks": [tiprack]}
        elif n == 6:
            return {"style": PARTIAL_COLUMN, "start": "H1", "end": "C1", "tip_racks": [tiprack]}
        elif n == 7:
            return {"style": PARTIAL_COLUMN, "start": "H1", "end": "B1", "tip_racks": [tiprack]}
        else:
            raise ValueError(f"Unsupported batch size for tip configuration: {n}")

    def drop_cast_single(
        self,
        protocol,
        source_wells: list,
        film_wells: Dict[int, Any],
        film_ids: list,
        tiprack,
        volume: float = 10,
        hot_cast_seconds: float = HOT_CAST_SECONDS,
        sample_ids: list = None,
        anneal_mins: list = None,
    ) -> None:
        """Drop cast one film-plate spot at a time. film_ids gives each drop's
        target spot explicitly (the sample's film_ID from the batch CSV) -- the
        order of source_wells/film_ids controls execution order (e.g.
        longest anneal_min first), independent of where each drop physically
        lands. A tip is only picked up when source_wells moves to a
        different well than the previous drop -- consecutive drops sharing
        the same source well reuse the same tip instead of picking a fresh
        one each time. Holds position over each spot for hot_cast_seconds
        right after dispensing -- both letting the drop settle and, for real
        batch runs, keeping the pipette arm out of the Dobot's way for its
        hot-cast transfer (see HOT_CAST_SECONDS).

        If sample_ids/anneal_mins are given (one entry per source well, same
        order), immediately after each sample's drop is dispensed -- before
        the hot_cast_seconds hold, so the marker's timestamp actually marks
        the moment the drop landed, not when the hold ends -- this:
          1. starts a local background pickup timer (print-only; only visible
             when running via opentrons_execute with a terminal attached), and
          2. calls protocol.comment() with a TIMER_START marker, which IS
             visible remotely -- it shows up in this run's command list via
             the Opentrons HTTP API, which is how preruns/preflight_films.py
             (and, for the two-step pipeline, TwoStepSynthesisWorkflow)
             computes each sample's pickup time from the instrument PC."""
        if len(film_ids) != len(source_wells):
            raise ValueError(f"film_ids must match source_wells length ({len(source_wells)}), got {len(film_ids)}")
        missing = sorted(set(film_ids) - set(film_wells.keys()))
        if missing:
            raise ValueError(f"film_ID(s) {missing} not found on the film plate grid (valid: {sorted(film_wells.keys())})")
        if sample_ids is not None and len(sample_ids) != len(source_wells):
            raise ValueError(f"sample_ids must have {len(source_wells)} items, got {len(sample_ids)}")
        if anneal_mins is not None and len(anneal_mins) != len(source_wells):
            raise ValueError(f"anneal_mins must have {len(source_wells)} items, got {len(anneal_mins)}")

        self.pip20.configure_nozzle_layout(**self._get_tips_config(1, tiprack))

        current_well = None
        for i, (well, film_id) in enumerate(zip(source_wells, film_ids)):
            anchor, (ox, oy, oz) = film_wells[film_id]
            location = anchor.top(z=oz).move(Point(ox, oy, 0))

            if well is not current_well:
                if current_well is not None:
                    self.pip20.drop_tip()
                self.pip20.pick_up_tip()
                current_well = well

            self.pip20.aspirate(volume, well)
            self.pip20.move_to(location)
            self.pip20.dispense(volume)

            if sample_ids is not None and anneal_mins is not None:
                add_material(sample_ids[i], anneal_mins[i])
                protocol.comment(f"TIMER_START sample={sample_ids[i]} anneal_min={anneal_mins[i]}")

            protocol.delay(seconds=hot_cast_seconds)

        if current_well is not None:
            self.pip20.drop_tip()

    def test_film_plate_positions(
        self,
        protocol,
        plate_film,
        film_wells: Dict[int, Any],
        tiprack,
        hover_height: float = HOVER_HEIGHT,
        pause: bool = True,
    ) -> None:
        """Pick up a single tip and step through every film-plate spot, pausing at
        each one so the position can be checked against the physical hot plate
        before running a real drop cast. Tune the offsets in film_wells (from
        set_film_plate_16) between runs based on what you see. Set pause=False
        to just delay 3s at each spot instead of blocking for manual resume
        (e.g. for an unattended simulate/dry-run pass)."""
        self.pip20.configure_nozzle_layout(**self._get_tips_config(1, tiprack))
        self.pip20.pick_up_tip()

        for key in sorted(film_wells.keys()):
            anchor, (ox, oy, oz) = film_wells[key]
            location = anchor.top(z=hover_height + oz).move(Point(ox, oy, 0))
            self.pip20.move_to(location)
            if pause:
                protocol.pause(
                    f"Spot {key}/{len(film_wells)}: hovering at x={ox:.1f}, y={oy:.1f}, "
                    f"z={hover_height + oz:.1f} above A1. Check alignment, then resume."
                )
            else:
                protocol.delay(seconds=3)

        self.pip20.drop_tip()

def set_film_plate_16(
    protocol,
    slot,
    n_cols: int = GRID_COLS,
    n_rows: int = GRID_ROWS,
    pitch: float = GRID_PITCH,
    x_offset: float = GRID_X_OFFSET,
    y_offset: float = GRID_Y_OFFSET,
    z_offset: float = GRID_Z_OFFSET,
):
    """n_cols x n_rows (default 4x4, 16-spot) drop-cast grid, anchored off a PCR
    plate loaded in the given slot purely for a stable deck reference frame --
    there's no Opentrons labware definition for the hot plate itself, so
    set_offset plus x_offset/y_offset/z_offset are what actually align the grid
    to the physical plate. Row 0 sits at the anchor's A1; each following row
    steps forward (toward the front of the deck) by `pitch`.
    Use Quasi2DProtocol.test_film_plate_positions() (or dropcast_position.py) to
    dial these in. The plate sits on top of a heater, hence z=83 mm below.
    """
    if x_offset is None:
        x_offset = pitch / 2
    if y_offset is None:
        y_offset = pitch / 2

    plate_film = protocol.load_labware('opentrons_96_wellplate_200ul_pcr_full_skirt', slot)
    plate_film.set_offset(x=3, y=1.5, z=80+DROPCAST_Z_OFFSET)  # 80 mm is the heater top, plus z_offset to hover above it

    anchor = plate_film['A1']
    film_wells = {}
    key = 1
    for row in range(n_rows):
        for col in range(n_cols):
            x = x_offset + col * pitch
            y = y_offset - row * pitch  # negative = forward, toward the front of the deck
            film_wells[key] = (anchor, (x, y, z_offset))
            key += 1
    return plate_film, film_wells


def run(protocol):
    # Working Layout (hot drop-cast only -- plate_96 here is the same
    # physical labware mara_formulate.py's own run already filled+mixed in
    # slot 8; no reservoir/p300/tiprack_300 needed here)
    '''
    [ 10 empty   ]  [ 11 empty   ]  [ trash  ]
    [  7 empty  ]  [  8 plate_96 (pre-mixed)  ]  [  9 heater  ]
    [  4 empty    ]  [  5 empty   ]  [  6 film_plate on heater]
    [  1 empty ]  [  2 tiprack_20  ]  [  3 heater ] ]

    '''
    # -----------------------
    # Tipracks — slot 2: tiprack_20
    # -----------------------
    tiprack_20 = protocol.load_labware("opentrons_96_tiprack_20ul", "2")

    # -----------------------
    # INSTRUMENT
    # -----------------------
    pip20 = protocol.load_instrument('p20_multi_gen2', mount='right', tip_racks=[tiprack_20])

    film = Quasi2DProtocol(protocol, pip20) # set class for quasi 2D protocol

    # -----------------------
    # Plates — slot 8: plate_96 (pre-mixed by mara_formulate.py), slot 6: film_plate
    # -----------------------
    plate_96 = protocol.load_labware("opentrons_96_wellplate_200ul_pcr_full_skirt", "8")
    plate_96.set_offset(x=0, y=0, z=5)

    plate_film, film_wells = set_film_plate_16(protocol, "6")

    # -----------------------
    # MAIN
    # -----------------------
    protocol.comment("=== Loading Sample Parameters ===")
    try:
        batch_csv_text = protocol.params.batch_csv.contents
    except RuntimeParameterRequiredError:
        # No CSV selected yet -- only reachable during protocol analysis
        # (e.g. right after upload), never during an actual run. Falls back
        # to a single dummy row so analysis can complete; see add_parameters.
        protocol.comment("No batch CSV selected yet -- using fallback data for analysis")
        batch_csv_text = FALLBACK_BATCH_CSV
    sample_data = _load_sample_data_from_csv(batch_csv_text)
    samples = [SampleParameters(**s) for s in sample_data]
    is_valid, msg = validate_sample_parameters(samples)
    if not is_valid:
        raise ValueError(msg)
    protocol.comment(f"Loaded {len(samples)} samples from CSV")

    # This run only drop-casts ONE film -- target_film_id picks which one
    # (see add_parameters). The full CSV is still loaded/validated above
    # (and wells_in_order/dest_wells still computed for the whole batch
    # below) because the *source* precursor well a film draws from, and
    # that well's position in plate_96, both depend on every other sample's
    # well assignment too -- not just this one film's own row.
    try:
        target = next(s for s in samples if s.film_id == protocol.params.target_film_id)
    except StopIteration:
        raise ValueError(
            f"No sample with film_num={protocol.params.target_film_id} in the batch CSV "
            f"(valid film_num values: {sorted(s.film_id for s in samples)})"
        )
    protocol.comment(f"Targeting film {protocol.params.target_film_id} (sample {target.sample_id})")

    # Group samples by source well ("A1", "A2", ...) -- each unique well was
    # already filled with precursor and mixed once by mara_formulate.py's own
    # run; drop-cast draws repeatedly from that same physical well across
    # separate runs, one per film.
    wells_in_order = group_samples_by_well(samples)
    is_valid, msg = validate_wells_fit_column(len(wells_in_order), start_index=START_INDEX)
    if not is_valid:
        raise ValueError(msg)

    n_wells = len(wells_in_order)
    dest_wells = film._get_wells(plate_96, START_INDEX)[:n_wells]
    well_to_dest = dict(zip(wells_in_order, dest_wells))

    protocol.comment("=== Starting Hot Drop-Cast Protocol ===")
    if RUN_DROP_CASTING:
        film.drop_cast_single(
            protocol,
            [well_to_dest[target.well]],
            film_wells,
            [target.film_id],
            tiprack_20,
            volume=DROP_VOL,
            sample_ids=[target.sample_id],
            anneal_mins=[target.anneal_min],
        )
        protocol.comment(f"Drop casting film {target.film_id} completed!")
    else:
        protocol.comment("Skipped drop casting")

    protocol.comment("=== Protocol Complete ===")
