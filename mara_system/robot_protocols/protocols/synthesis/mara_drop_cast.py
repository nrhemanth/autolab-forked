"""OT-2 protocol for the demo: drop-cast exactly one film per run.

Uploaded to the robot, not imported by the pipeline. DemoWorkflow plays it once
per film, passing target_film_id and tip_index as runtime parameters.
"""

import csv
from io import StringIO
from typing import Any, Dict, List

from opentrons import protocol_api
from opentrons.protocol_api import SINGLE, RuntimeParameterRequiredError
from opentrons.types import Point

DROP_VOL = 5  # µL to deposit on the substrate
SETTLE_SECONDS = 1  # pipette holds over the fresh drop before moving away

# Film-plate drop-cast grid
GRID_COLS = 4  # spots across (X) per row
GRID_ROWS = 4  # spots deep (Y), within the film plate's own footprint
GRID_PITCH = (115.0 - 22.0) / 3  # mm between spots: 4x 22mm films spanning 12cm edge-to-edge
GRID_Z_OFFSET = -11.5  # mm relative to the plate's calibrated top
DROPCAST_Z_OFFSET = 1.8  # mm added to the heater-top Z (80 mm) in set_film_plate_16

# Only read during parameter-less protocol analysis right after upload, before a
# CSV is selected. Never used for an actual run.
FALLBACK_FILMS_CSV = """sample_id,film_num,well
FALLBACK,1,A9
"""

requirements = {"robotType": "OT-2", "apiLevel": "2.27"}


def add_parameters(parameters: protocol_api.ParameterContext) -> None:
    parameters.add_csv_file(
        variable_name="batch_csv",
        display_name="Films CSV",
        description="CSV with sample_id, film_num (film position, 1-16), and well (plate_96 source well).",
    )
    parameters.add_int(
        variable_name="target_film_id",
        display_name="Target film ID",
        description="Which film-plate position (1-16, row-major A1..D4) to drop-cast this run.",
        default=1,
        minimum=1,
        maximum=16,
    )
    parameters.add_int(
        variable_name="tip_index",
        display_name="Tip index",
        description="Which tiprack_20 tip (1-96) this run picks up, row by row: A1,A2,...,A12,B1,...",
        default=1,
        minimum=1,
        maximum=96,
    )


def load_films(csv_text: str) -> List[Dict[str, Any]]:
    return [
        {"sample_id": row["sample_id"], "film_id": int(row["film_num"]), "well": row["well"]}
        for row in csv.DictReader(StringIO(csv_text))
    ]


def set_film_plate_16(protocol, slot):
    """4x4 drop-cast grid, anchored off a PCR plate loaded purely as a stable
    deck reference frame: there's no labware definition for the hot plate
    itself, so set_offset plus the grid offsets align it to the physical plate.
    Film positions are row-major, so 1 = A1, 6 = B2, 16 = D4."""
    x_offset = GRID_PITCH / 2
    y_offset = GRID_PITCH / 2

    plate_film = protocol.load_labware("opentrons_96_wellplate_200ul_pcr_full_skirt", slot)
    plate_film.set_offset(x=3, y=1.5, z=80 + DROPCAST_Z_OFFSET)

    anchor = plate_film["A1"]
    film_wells = {}
    key = 1
    for row in range(GRID_ROWS):
        for col in range(GRID_COLS):
            x = x_offset + col * GRID_PITCH
            y = y_offset - row * GRID_PITCH  # negative = toward the front of the deck
            film_wells[key] = (anchor, (x, y, GRID_Z_OFFSET))
            key += 1
    return plate_film, film_wells


def drop_cast(protocol, pip20, source_well, film_wells, film_id, tiprack, tip_index) -> None:
    anchor, (ox, oy, oz) = film_wells[film_id]
    location = anchor.top(z=oz).move(Point(ox, oy, 0))

    # Each film is its own run and Opentrons' tip tracking resets every run, so
    # tip_index picks the tip explicitly. The order has to be row-major: with one
    # active nozzle, the seven empty ones can cling to tips left in the same
    # column, and column-major order was confirmed live to pick up tips in twos.
    row_index = (tip_index - 1) // 12
    col_index = (tip_index - 1) % 12
    tip_well = tiprack.columns()[col_index][row_index]

    # The H1 nozzle is the only channel geometrically clear on this rig. An
    # explicit tip well is still required: confirmed live that without one it
    # grabs every tip under the gang.
    pip20.configure_nozzle_layout(style=SINGLE, start="H1", tip_racks=[tiprack])
    pip20.pick_up_tip(tip_well)

    pip20.aspirate(DROP_VOL, source_well)
    pip20.move_to(location)
    pip20.dispense(DROP_VOL)
    protocol.delay(seconds=SETTLE_SECONDS)

    pip20.drop_tip()


def run(protocol):
    """
    Deck layout:
    [ 10 empty ]  [ 11 empty ]              [ trash ]
    [  7 empty ]  [  8 plate_96 (source) ]  [  9 heater, off ]
    [  4 empty ]  [  5 empty ]              [  6 film plate on heater, off ]
    [  1 empty ]  [  2 tiprack_20 ]         [  3 heater, off ]
    """
    tiprack_20 = protocol.load_labware("opentrons_96_tiprack_20ul", "2")
    pip20 = protocol.load_instrument("p20_multi_gen2", mount="right", tip_racks=[tiprack_20])

    plate_96 = protocol.load_labware("opentrons_96_wellplate_200ul_pcr_full_skirt", "8")
    plate_96.set_offset(x=0, y=0, z=5)
    _, film_wells = set_film_plate_16(protocol, "6")

    try:
        films_csv = protocol.params.batch_csv.contents
    except RuntimeParameterRequiredError:
        films_csv = FALLBACK_FILMS_CSV  # protocol analysis only, see above
    films = load_films(films_csv)

    target_film_id = protocol.params.target_film_id
    try:
        target = next(f for f in films if f["film_id"] == target_film_id)
    except StopIteration:
        raise ValueError(
            f"No film with film_num={target_film_id} in the CSV "
            f"(valid values: {sorted(f['film_id'] for f in films)})"
        )

    protocol.comment(f"Drop-casting film {target_film_id} (sample {target['sample_id']})")
    drop_cast(
        protocol,
        pip20,
        plate_96[target["well"]],
        film_wells,
        target_film_id,
        tiprack_20,
        protocol.params.tip_index,
    )
