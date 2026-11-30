import json

import csv
import re
from typing import List, Dict, Any, Tuple
from dataclasses import dataclass
from io import StringIO

from opentrons.protocol_api import RuntimeParameterRequiredError
from opentrons import protocol_api
from opentrons.protocol_api import SINGLE, ALL


# ---------------------------------------------------------------------------
# Experiment parameters
# Anything you might want to change between runs lives here at the top,
# not buried in the run() function.
# ---------------------------------------------------------------------------

# Number of mix strokes applied to each well during Step 2 mixing.
MIX_CYCLES = 20

# 8 unique formulations, each repeated across 2 drop-cast wells (see
# theoretical_stoichometry.csv-style batch CSVs: A2/B2 both get formulation
# #1's PbI2/MAI/BAAc ratios, C2/D2 formulation #2, ... -- 8 formulations x 2
# repeats = 16 unique plate_96 wells, the max validate_well_labels allows).
# transfer_precursor always runs single-H1-channel, one tip picked up once
# per precursor and reused serially across every formulation/repeat in the
# whole batch -- not one tip per plate_96 column the way this used to
# chunk. There's no batched/gang dispense for transfers anymore, so
# there's no separate "pair size" to track: every dest well always gets
# its own aspirate straight from the shared reservoir well. Mixing is
# different -- mix_wells_column engages all 8 channels at once per
# physical column, since mixing (unlike aspirating precursor) is safe and
# much faster to do for a whole column simultaneously.

# Pre-set which steps to run. Edit these before uploading to the robot: on a
# real run through the Opentrons App there's no terminal for input() to read
# from, so these booleans are the only way to skip a step there.
RUN_TRANSFER_PBI2 = True
RUN_TRANSFER_MAI = True
RUN_TRANSFER_BAAC = True
RUN_MIXING = True

# Destination wells are addressed *literally* from the CSV's own "well"
# column (e.g. "A2") -- plate_96[well] directly, no repositioning. This
# used to be computed positionally from a START_INDEX constant plus each
# well's arrival order in the CSV, duplicated independently in both this
# file and mara_drop_cast.py -- the two copies silently drifted out of
# sync (2 here vs. 0 there), causing mara_drop_cast.py's own run to
# aspirate from the wrong physical well with no error, since it recomputed
# a *different* position from the *same* CSV instead of reading the
# address this run actually filled. Literal addressing removes that whole
# failure mode: both files read the same CSV column, so there's nothing
# left to go out of sync.

# Sample batch data (sample_id, film_num, film_well, well, anneal_time,
# anneal_temperature, hotcast_temperature, PbI2_vol, MAI_vol, BAAc_vol,
# PbI2_ratio, MAI_ratio, BAAc_ratio) comes from a CSV runtime parameter (see
# add_parameters below) instead of a pasted-in string -- pick a CSV in the
# Opentrons App/touchscreen at run setup, or point two_step_starter.py at
# one (it uploads it automatically). anneal_temperature/hotcast_temperature
# are two independent setpoints -- the external anneal hotplate's target and
# the internal/deck hotplate's target, respectively (see
# ot2/timers.py::anneal_heater_setpoint/hotcast_heater_setpoint, read by
# TwoStepSynthesisWorkflow before either OT2 upload -- this file's own run()
# doesn't set either itself). The same CSV also drives mara_drop_cast.py's
# run, uploaded as a separate protocol immediately after this one finishes --
# see workflows.py's TwoStepSynthesisWorkflow docstring.
# FALLBACK_BATCH_CSV is only ever read during parameter-less protocol
# analysis (e.g. right after upload, before a CSV is selected) -- see run()
# and the CSVParameter docs' RuntimeParameterRequiredError pattern. It is
# never used for an actual run.
FALLBACK_BATCH_CSV = """sample_id,film_num,film_well,well,anneal_time,anneal_temperature,hotcast_temperature,PbI2_vol,MAI_vol,BAAc_vol,PbI2_ratio,MAI_ratio,BAAc_ratio
FALLBACK1,1,A1,A9,5,150,100,60.0,120.0,120.0,1.0,2.0,2.0
FALLBACK2,2,A2,B9,5,150,100,60.0,120.0,120.0,1.0,2.0,2.0
"""

# change well index to change the well in the precusor reservoir.
# Reservoir is now a 48-well Corning plate (corning_48_wellplate_1.6ml_flat,
# 0-indexed 0-47 via reservoir.wells()) instead of the old nest_12_reservoir_22ml
# -- last 3 wells of the plate, same "last few wells" convention the old
# 12-well reservoir used (indices 11/10/9 out of 0-11).
# A1 = 0, F7 = 47

# Current locations: A8, A7, A6 = 42, 36, 30 
# New locations: A8, B8, C8 = 42, 43, 44 
PRECURSORS = json.loads("""{
    "PbI2": {"name": "PbI2", "well_index": 42, "volume": 1500, "concentration": 1.0, "solvent": "DMF:DMSO"},
    "MAI":  {"name": "MAI",  "well_index": 43, "volume": 1500, "concentration": 1.0, "solvent": "DMF:DMSO"},
    "BAAc": {"name": "BAAc", "well_index": 44, "volume": 1500, "concentration": 1.0, "solvent": "DMF:DMSO"}
}
""")

# Opentrons API version requirements
requirements = {"robotType": "OT-2", "apiLevel": "2.27"}


def add_parameters(parameters: protocol_api.ParameterContext) -> None:
    """Registers the batch_csv runtime parameter -- pick a CSV file for it
    in the Opentrons App/touchscreen at run setup (or via
    two_step_starter.py/MaraClient.upload_data_file + create_run's
    run_time_parameter_files, see mara_system/ot2/activities.py). Requires
    apiLevel >= 2.20 (this file declares 2.27)."""
    parameters.add_csv_file(
        variable_name="batch_csv",
        display_name="Batch CSV",
        # Opentrons rejects any CSV parameter description over 100
        # characters (ParameterNameError) -- the full column list
        # (sample_id,film_num,film_well,well,anneal_time,anneal_temperature,
        # hotcast_temperature,PbI2_vol,MAI_vol,BAAc_vol,PbI2_ratio,MAI_ratio,
        # BAAc_ratio) is well over 100 characters, so this is a shortened
        # human-readable summary instead.
        description="CSV with sample_id, well, anneal_time, anneal/hotcast temperature, and precursor volumes/ratios.",
    )


def _load_sample_data_from_csv(csv_text: str) -> List[Dict[str, Any]]:
    """Parse the batch CSV (ID, film_num, film_well, well, anneal_time,
    anneal_temperature, hotcast_temperature, PbI2_vol, MAI_vol, BAAc_vol,
    ...) into SampleParameters' shape. film_num/anneal_time/
    anneal_temperature/hotcast_temperature aren't used by this file's own
    run() (they only matter to TwoStepSynthesisWorkflow's own heater
    activation, and to mara_drop_cast.py's own copy of this same parser),
    but are parsed and validated here too since both files read the
    identical CSV independently -- see the module docstring's
    no-shared-dependency rationale."""
    reader = csv.DictReader(StringIO(csv_text))
    return [
        {
            "sample_id": row["sample_id"],
            "film_id": int(row["film_num"]),
            "well": row["well"],
            "anneal_temperature": float(row["anneal_temperature"]),
            "hotcast_temperature": float(row["hotcast_temperature"]),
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
    film_id: int     # not used by this file's own run() -- kept so the CSV row shape/validation matches mara_drop_cast.py's, which does use it
    well: str        # source well label (e.g. "A1") -- samples sharing a well are drawn from the same physical precursor mix
    vol_PbI2: float  # Volume of PbI2 precursor in µL
    vol_BAAc: float  # Volume of BAAc precursor in µL
    vol_MAI: float   # Volume of MAI precursor in µL
    anneal_temperature: float  # External anneal hotplate target, °C -- not used by this file's own run(), see TwoStepSynthesisWorkflow
    hotcast_temperature: float  # Internal/deck hotplate target, °C -- see anneal_temperature
    anneal_min: float  # not used by this file's own run() -- see film_id

@dataclass
class Precursor:
    """Container for a single precursor's parameters."""
    name: str
    well_index: int  # Index of the well in the reservoir (0-based)
    volume: float  # Volume in µL
    concentration: float  # Concentration in Molarity (M)
    solvent: str  # Solvent used for the precursor

def get_precursor(name: str) -> Precursor:
    """Look up a precursor by name."""
    if name not in PRECURSORS:
        raise ValueError(f"Unknown precursor: {name}. Available: {list(PRECURSORS)}")
    return Precursor(**PRECURSORS[name])

#--- Functions for sample parameter validation and conversion ---#
def validate_sample_parameters(samples: List[SampleParameters]) -> Tuple[bool, str]:
    """Validate sample parameters."""
    if not samples:
        return False, "No samples provided"

    for sample in samples:
        vol_pbi2 = sample.vol_PbI2
        vol_baac = sample.vol_BAAc
        vol_mai = sample.vol_MAI
        anneal_temp = sample.anneal_temperature
        hotcast_temp = sample.hotcast_temperature
        sid = sample.sample_id
        anneal_min = sample.anneal_min

        if vol_pbi2 < 0 or vol_pbi2 > 290:
            return False, f"Sample {sid}: vol_PbI2 must be 0-290 µL, got {vol_pbi2}"
        if vol_baac < 0 or vol_baac > 290:
            return False, f"Sample {sid}: vol_BAAc must be 0-290 µL, got {vol_baac}"
        if vol_mai < 0 or vol_mai > 290:
            return False, f"Sample {sid}: vol_MAI must be 0-290 µL, got {vol_mai}"
        if anneal_temp < 0 or anneal_temp > 150:
            return False, f"Sample {sid}: anneal_temperature must be 0-150°C, got {anneal_temp}"
        if hotcast_temp < 0 or hotcast_temp > 150:
            return False, f"Sample {sid}: hotcast_temperature must be 0-150°C, got {hotcast_temp}"
        if anneal_min < 0 or anneal_min > 60:
            return False, f"Sample {sid}: anneal_min must be 0-60 min, got {anneal_min}"
        if sample.film_id < 1:
            return False, f"Sample {sid}: film_id must be >= 1, got {sample.film_id}"

    film_ids = [s.film_id for s in samples]
    dupes = sorted({fid for fid in film_ids if film_ids.count(fid) > 1})
    if dupes:
        return False, f"Duplicate film_ID(s) assigned to more than one sample: {dupes}"

    return True, "All samples valid"


_WELL_LABEL_RE = re.compile(r"^[A-H](?:[1-9]|1[0-2])$")


def validate_well_labels(wells_in_order: List[str]) -> Tuple[bool, str]:
    """Validate that each unique destination well label (the CSV's own
    "well" column, e.g. "A2") is a real, syntactically valid plate_96
    address -- row A-H, column 1-12. These are used as literal
    plate_96[well] addresses now (see the module comment near where
    START_INDEX used to live), so a malformed label needs to fail loudly
    here rather than raising an opaque Opentrons KeyError deep inside a
    run."""
    if not wells_in_order:
        return False, "No unique destination wells found"
    if len(wells_in_order) > 16:
        return False, f"Need 1-16 unique destination wells (max 2 plate_96 columns worth), got {len(wells_in_order)}"
    bad = [w for w in wells_in_order if not _WELL_LABEL_RE.match(w)]
    if bad:
        return False, f"Invalid plate_96 well label(s) {bad} -- expected e.g. 'A2' (row A-H, column 1-12)"
    return True, "wells valid"


def group_samples_by_well(samples: List[SampleParameters]) -> List[str]:
    """Unique well labels in first-seen order (e.g. ["A1", "A2"]) -- each one
    is filled with precursor and mixed once."""
    return list(dict.fromkeys(s.well for s in samples))

#--- Formulation-only pipette helper ---#
class Quasi2DProtocol:
    def __init__(self, protocol, pip300):
        self.protocol = protocol
        self.pip300 = pip300

    def _use_single_channel(self, tiprack) -> None:
        """Fix the pipette to its single H1 physical channel -- the only one
        geometrically clear on this rig (same nozzle every other protocol
        file in this pipeline uses for single-tip work)."""
        self.pip300.configure_nozzle_layout(style=SINGLE, start="H1", tip_racks=[tiprack])

    def transfer_precursor(self,
        dest_wells: list,
        volumes: List[float],
        source_reservoir,
        tiprack,
        source_well_index: int = 0,
        air_gap_vol: float = 5,
    ) -> None:
        """Transfer one precursor's volume into every dest well in turn, one
        H1-channel tip picked up once and reused serially across the whole
        batch -- every formulation/repeat gets its own fresh aspirate from
        the shared reservoir well, but only a single tip is ever engaged for
        this precursor across all of them."""
        if len(volumes) != len(dest_wells):
            raise ValueError(f"volumes must match dest_wells length ({len(dest_wells)}), got {len(volumes)}")

        self._use_single_channel(tiprack)

        # z=1: 1mm above the labware definition's own modeled bottom. The
        # old z=-4 here was compensating for corning_48_wellplate_1.6ml_flat
        # being the wrong (much shallower) labware for these real vials --
        # now that the reservoir is corning_48_reservoir_5000ul (a custom
        # definition built from this rack's real measurements), .bottom()
        # should already be close to the true physical floor, so this only
        # needs a small positive clearance to avoid the tip opening
        # crashing into/sealing against the actual bottom -- not a large
        # negative offset compensating for a mismatched model. Unverified
        # against the real rack -- jog to this position (or run
        # Labware Position Check) and watch the tip's actual clearance
        # above the true bottom before trusting this live; adjust if it's
        # sitting too high (drawing air on low volumes) or too low
        # (touching bottom).
        source = source_reservoir.wells()[source_well_index].bottom(z=1)

        self.pip300.pick_up_tip()
        for dest, vol in zip(dest_wells, volumes):
            if vol > 0:
                self.pip300.aspirate(vol, source)
                self.pip300.air_gap(air_gap_vol) # traps a pocket of air below the tip opening so residual liquid can't drip out between wells
                self.protocol.delay(seconds = 1) # to prevent dripping
                self.pip300.dispense(vol + air_gap_vol, dest.top(z=-3))
                self.pip300.blow_out(dest.top(z=-5)) # to prevent dripping
        self.pip300.drop_tip()

    def _get_wells(self, plate, index: int = 0) -> list:
        """Return the target wells -- one physical plate column (A-H) -- at
        the given 0-based column index."""
        return plate.columns()[index]

    def mix_wells_column(
        self,
        dest_plate,
        cycles: int,
        tiprack,
        mix_volume: float = 150,
        dest_index: int = 0,
    ) -> None:
        """Pick up all 8 tips and mix a whole physical column (A-H) at
        once, `cycles` times, in a single pip300.mix() call -- every row
        engaged simultaneously, not one well at a time."""
        col_wells = self._get_wells(dest_plate, dest_index)
        self.pip300.configure_nozzle_layout(style=ALL, tip_racks=[tiprack])

        self.pip300.pick_up_tip()
        self.pip300.mix(cycles, mix_volume, col_wells[0])
        self.pip300.drop_tip()


def run(protocol):
    # Working Layout (formulation only -- no film plate, no p20/tiprack_20;
    # see mara_drop_cast.py for the hot-cast step's own layout)
    '''
    [ 10 empty   ]  [ 11 empty   ]  [ trash  ]
    [  7 precursor_reservoir (corning_48_wellplate)  ]  [  8 plate_96  ]  [  9 empty  ]
    [  4 empty    ]  [  5 empty   ]  [  6 empty ]
    [  1 empty    ]  [  2 empty   ]  [  3 tiprack_300 ] ]

    '''
    # -----------------------
    # Tipracks — slot 1: tiprack_300
    # -----------------------
    tiprack_300 = protocol.load_labware("opentrons_96_tiprack_300ul", "1")

    # -----------------------
    # INSTRUMENT
    # -----------------------
    pip300 = protocol.load_instrument('p300_multi_gen2', mount='left', tip_racks=[tiprack_300])

    film = Quasi2DProtocol(protocol, pip300) # set class for quasi 2D protocol

    # -----------------------
    # Plates and Reservoirs — slot 8: plate_96, slot 7: reservoir
    # -----------------------
    plate_96 = protocol.load_labware("opentrons_96_wellplate_200ul_pcr_full_skirt", "8")
    plate_96.set_offset(x=0, y=0, z=5)

    #reservoir = protocol.load_labware("opentrons_tough_4_reservoir_72ml", "8")
    # Custom labware, matching the real physical tube rack (taller/deeper
    # vials than a standard flat 48-well plate -- see transfer_precursor's
    # own aspirate-depth comment). Uploaded to the Opentrons App's custom
    # labware library as "corning_48_reservoir_5000ul". No set_offset here
    # -- unlike the old carried-over flat-plate offset (removed), this
    # definition's own dimensions should already be accurate since it was
    # built from real measurements of this rack; use the Opentrons App's
    # Labware Position Check to dial in any small residual slot-registration
    # offset on the actual robot instead of hardcoding a guess here.
    # namespace="custom_beta": the default Opentrons assigns to labware
    # uploaded through the App's custom labware library -- load_labware()
    # without it only searches the built-in "opentrons" namespace, which is
    # exactly what raised FileNotFoundError here. If this JSON's own
    # "namespace" field was manually edited to something else, match that
    # instead.
    reservoir = protocol.load_labware("corning_48_reservoir_5000ul", "7", namespace="custom_beta")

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

    # Group samples by source well ("A1", "A2", ...) -- each unique well is
    # filled with precursor and mixed once, then mara_drop_cast.py's own run
    # draws repeatedly from that same physical well for every sample
    # assigned to it.
    wells_in_order = group_samples_by_well(samples)
    is_valid, msg = validate_well_labels(wells_in_order)
    if not is_valid:
        raise ValueError(msg)

    pbi2 = get_precursor("PbI2")
    mai = get_precursor("MAI")
    baac = get_precursor("BAAc")

    # Literal plate_96 address per label now (see the module comment above
    # FALLBACK_BATCH_CSV) -- plate_96[well], not a position computed from
    # START_INDEX. No more column-chunking: transfer_precursor/mix_wells
    # each run single-H1-channel now, so they don't need dest_wells grouped
    # by physical plate_96 column/row-order the way the old 8-channel gang
    # calls did -- the full flat list (all 16 wells across both formulation
    # repeats) is handled in one pass, one tip, per precursor/mix step.
    dest_wells = [plate_96[w] for w in wells_in_order]

    def _volumes_by_well(attr: str) -> List[float]:
        # Every sample sharing a well must use the same stoichiometry, since
        # they're all drawn from that one physical mix -- take it from the
        # first sample seen for each well.
        return [getattr(next(s for s in samples if s.well == w), attr) for w in wells_in_order]

    vol_pbi2_list = _volumes_by_well("vol_PbI2")
    vol_mai_list = _volumes_by_well("vol_MAI")
    vol_baac_list = _volumes_by_well("vol_BAAc")

    protocol.comment("=== Starting Formulation Protocol ===")
    if RUN_TRANSFER_PBI2:
        film.transfer_precursor(
            dest_wells, vol_pbi2_list, reservoir, tiprack_300, source_well_index=pbi2.well_index,
        )
        protocol.comment(f"Transfer {pbi2.name} completed!")
    else:
        protocol.comment(f"Skipped {pbi2.name} transfer")

    if RUN_TRANSFER_MAI:
        film.transfer_precursor(
            dest_wells, vol_mai_list, reservoir, tiprack_300, source_well_index=mai.well_index,
        )
        protocol.comment(f"Transfer {mai.name} completed!")
    else:
        protocol.comment(f"Skipped {mai.name} transfer")

    if RUN_TRANSFER_BAAC:
        film.transfer_precursor(
            dest_wells, vol_baac_list, reservoir, tiprack_300, source_well_index=baac.well_index,
        )
        protocol.comment(f"Transfer {baac.name} completed!")
    else:
        protocol.comment(f"Skipped {baac.name} transfer")

    if RUN_MIXING:
        # Mix each physical plate_96 column (A-H) that has destination
        # wells in it, all 8 rows at once in a single mix() call per
        # column -- not well-by-well, unlike transfer_precursor's
        # single-H1-channel approach above. wells_in_order is normally
        # exactly 1-2 full columns (see the module comment near
        # FALLBACK_BATCH_CSV), so this is usually 1-2 mix() calls total.
        columns_to_mix = sorted({int(w[1:]) - 1 for w in wells_in_order})
        for col_index in columns_to_mix:
            film.mix_wells_column(plate_96, MIX_CYCLES, tiprack_300, mix_volume=150, dest_index=col_index)
        protocol.comment("Mixing completed!")
    else:
        protocol.comment("Skipped mixing")

    protocol.comment("=== Formulation Complete -- leave plate_96 in place for mara_drop_cast.py ===")
