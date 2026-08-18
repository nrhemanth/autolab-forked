"""Minimal OT-2 protocol for exercising MaraBatchWorkflow/TwoStepSynthesisWorkflow
against a real batch CSV without running the real batch (no precursor
transfers -- no pipette, tiprack, or labware is loaded at all). Loads no
labware; just homes the gantry, then mocks a drop-cast pass over the
uploaded batch_csv using mara_ot2.py's real batch CSV schema (sample_id,
film_num, film_well, well, anneal_time, temperature, PbI2_vol, MAI_vol,
BAAc_vol, PbI2_ratio, MAI_ratio, BAAc_ratio -- see
mara_drop_cast.py::_load_sample_data_from_csv/FALLBACK_BATCH_CSV) -- the same
real CSV batch_starter.py/two_step_starter.py already read to build each
SampleRow, not the older minimal sample_id/temperature/anneal_min-only
schema this fixture used to accept.

Processes samples longest anneal_time first (same order mara_drop_cast.py's
real RUN_DROP_CASTING branch and TwoStepSynthesisWorkflow's external-heater
transfer loop use, see workflows.py). For each sample: a "drop-casting"
comment naming both its sample_id and its film_well (the actual plate
position that will need picking up), a DROP_CAST_DELAY_SECONDS wait
standing in for the real per-drop dwell (hot_cast_seconds in
mara_drop_cast.py::Quasi2DProtocol.drop_cast_single -- no pipette actually
moves or drops anything), a TIMER_START marker (consumed by both
MaraBatchWorkflow's and TwoStepSynthesisWorkflow's own marker-polling loops
so a real PickupWorkflow child, or TwoStepSynthesisWorkflow's
transfer_to_external_heater scheduling, fires shortly after upload instead
of waiting through a full real drop-cast run), and a "pickup due"
comment plus a running "N/total films drop-cast" status comment -- so the
run's command list shows, live, which film is being "drop-cast" and which
one needs picking up next once its own anneal_time elapses.
"""

import csv
from io import StringIO

from opentrons.protocol_api import RuntimeParameterRequiredError, ParameterContext

requirements = {"robotType": "OT-2", "apiLevel": "2.20"}

# Stand-in for the per-drop hover/dwell time in the real protocol (see
# hot_cast_seconds in mara_drop_cast.py::drop_cast_single) -- no drop is actually cast.
DROP_CAST_DELAY_SECONDS = 1

# Same real batch CSV schema as mara_drop_cast.py's FALLBACK_BATCH_CSV -- only
# used during parameter-less protocol analysis (e.g. right after upload,
# before a CSV is selected), never during an actual run.
FALLBACK_BATCH_CSV = """sample_id,film_num,film_well,well,anneal_time,temperature,PbI2_vol,MAI_vol,BAAc_vol,PbI2_ratio,MAI_ratio,BAAc_ratio
FALLBACK,1,A1,A9,5,150,60.0,120.0,120.0,1.0,2.0,2.0
"""

# Columns this fixture actually reads -- the rest of the real schema
# (temperature, PbI2_vol/MAI_vol/BAAc_vol, *_ratio) is uploaded along with
# these but unused here since nothing is really drop-cast.
REQUIRED_COLUMNS = ("sample_id", "film_num", "film_well", "anneal_time")


def add_parameters(parameters: ParameterContext) -> None:
    """Registers the batch_csv runtime parameter -- same variable_name as
    mara_ot2.py's add_parameters (must match: see
    ot2/activities.py::BATCH_CSV_PARAMETER_NAME), so batch_starter.py/
    two_step_starter.py can upload the same real batch CSV to either
    protocol."""
    parameters.add_csv_file(
        variable_name="batch_csv",
        display_name="Batch CSV",
        description="CSV with sample_id, well, anneal_time, temperature, and precursor volumes/ratios per film.",
    )


def _load_sample_rows(csv_text: str) -> list[dict]:
    rows = list(csv.DictReader(StringIO(csv_text)))
    if not rows:
        return rows
    missing = [c for c in REQUIRED_COLUMNS if c not in rows[0]]
    if missing:
        raise ValueError(f"batch_csv is missing required column(s): {missing}")
    return rows


def run(protocol):
    protocol.home()

    protocol.comment("=== Loading Sample Parameters ===")
    try:
        batch_csv_text = protocol.params.batch_csv.contents
    except RuntimeParameterRequiredError:
        protocol.comment("No batch CSV selected yet -- using fallback data for analysis")
        batch_csv_text = FALLBACK_BATCH_CSV
    rows = _load_sample_rows(batch_csv_text)
    protocol.comment(f"Loaded {len(rows)} samples from CSV")

    # Longest anneal_time first -- mirrors mara_drop_cast.py's real drop-cast
    # order and TwoStepSynthesisWorkflow's external-heater transfer order
    # (see that workflow's docstring), even though nothing physical is cast
    # here.
    rows_by_anneal = sorted(rows, key=lambda r: float(r["anneal_time"]), reverse=True)
    total = len(rows_by_anneal)

    protocol.comment("=== Starting mock drop cast (no pipette movement) ===")
    protocol.comment(f"Status: 0/{total} films drop-cast")
    for i, row in enumerate(rows_by_anneal, start=1):
        protocol.comment(
            f"Drop-casting film {row['film_well']} (sample={row['sample_id']}, film_num={row['film_num']})"
        )
        protocol.delay(seconds=DROP_CAST_DELAY_SECONDS)
        protocol.comment(f"TIMER_START sample={row['sample_id']} anneal_min={row['anneal_time']}")
        protocol.comment(
            f"Pickup due: film {row['film_well']} (sample={row['sample_id']}) in {row['anneal_time']} min"
        )
        protocol.comment(f"Status: {i}/{total} films drop-cast")

    protocol.comment("=== Mock drop cast complete ===")
