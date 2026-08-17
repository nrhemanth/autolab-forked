"""Minimal OT-2 protocol for exercising MaraBatchWorkflow end-to-end without
running the real batch (no precursor transfers, no drop-casting -- no
pipette, tiprack, or labware is loaded at all). Loads no labware; just homes
the gantry, then for each sample row in the uploaded batch_csv, waits out
DROP_CAST_DELAY_SECONDS (standing in for the real drop-cast dwell time -- see
hover_seconds in robots/protocols/mara_ot2.py::Quasi2DProtocol.drop_cast_single
-- without actually moving a pipette) and emits a TIMER_START marker -- so the
real anneal-timer polling in workflows.py, and then a real PickupWorkflow
child (transfer_film + characterize_film) per sample, fire on real hardware
shortly after upload, instead of waiting through a full mara_ot2.py run.

Reads the same "batch_csv" runtime parameter as mara_ot2.py, but only needs
the minimal sample_id/temperature/anneal_min columns that
mara_system.ot2.timers.read_sample_data requires (anneal_time also accepted
as an alias) -- e.g. robots/home/sample.csv -- not mara_ot2.py's full
film_num/well/PbI2_vol/... schema.
"""

import csv
from io import StringIO

from opentrons.protocol_api import RuntimeParameterRequiredError, ParameterContext

requirements = {"robotType": "OT-2", "apiLevel": "2.20"}

# Stand-in for the per-drop hover/dwell time in the real protocol (see
# hover_seconds in mara_ot2.py::drop_cast_single) -- no drop is actually cast.
DROP_CAST_DELAY_SECONDS = 3

# Only used during parameter-less protocol analysis (e.g. right after
# upload, before a CSV is selected) -- see run() -- never during an actual
# run. Matches robots/home/sample.csv.
FALLBACK_BATCH_CSV = """sample_id,temperature,anneal_min
1,60,1
"""


def add_parameters(parameters: ParameterContext) -> None:
    """Registers the batch_csv runtime parameter -- same variable_name as
    mara_ot2.py's add_parameters (must match: see
    ot2/activities.py::BATCH_CSV_PARAMETER_NAME), so batch_starter.py can
    upload the same samples CSV to either protocol."""
    parameters.add_csv_file(
        variable_name="batch_csv",
        display_name="Batch CSV",
        description="sample_id,temperature,anneal_min (anneal_time also accepted)",
    )


def _load_sample_rows(csv_text: str) -> list[dict]:
    rows = list(csv.DictReader(StringIO(csv_text)))
    if rows and "anneal_min" not in rows[0] and "anneal_time" in rows[0]:
        for row in rows:
            row["anneal_min"] = row["anneal_time"]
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

    for row in rows:
        protocol.delay(seconds=DROP_CAST_DELAY_SECONDS)
        protocol.comment(f"TIMER_START sample={row['sample_id']} anneal_min={row['anneal_min']}")
