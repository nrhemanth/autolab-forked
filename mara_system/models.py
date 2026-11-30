"""DTOs shared by the workflows, the robot activities and the web app.
No hardware imports here."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

# -- plates ---------------------------------------------------------------------

# Default Thinfilm_16 layout. The web app/worker use the real plate geometry
# from tsubame_sdk.config when it's importable (see plate_wells()).
DEFAULT_ROWS = 4
DEFAULT_COLS = 4

_SAFE_NAME = re.compile(r"[^A-Za-z0-9_.-]+")


def plate_wells(rows: int = DEFAULT_ROWS, cols: int = DEFAULT_COLS) -> list[str]:
    """Row-major well labels, e.g. A1..D4 for a 4x4 plate."""
    return [f"{chr(ord('A') + r)}{c}" for r in range(rows) for c in range(1, cols + 1)]


# The 16-film plate shared by the OT-2 drop-cast protocol (film_num 1-16,
# row-major) and the Dobot waypoint files (A1..D4).
FILM_WELLS = plate_wells(4, 4)


def film_well(film_id: int) -> str:
    """film_num 1-16 -> A1..D4, the numbering mara_drop_cast.py's
    set_film_plate_16() uses."""
    return FILM_WELLS[film_id - 1]


def safe_name(value: str) -> str:
    """Filesystem-safe token for run folders and sample ids (no path
    separators, no '..')."""
    cleaned = _SAFE_NAME.sub("-", value.strip()).strip("-.")
    return cleaned[:80]


# -- PL gantry --------------------------------------------------------------------

SINGLE = "single"
GRID = "grid"
SCAN_MODES = (SINGLE, GRID)


@dataclass
class ScanRequest:
    """One PL collection run.

    mode: "single" (one spectrum at each well's center) or "grid" (3x3
    spectra per well, grid_step_mm apart, numbered 1-9 like a numpad).
    sample_ids is matched positionally to wells; "" means no sample id.
    run_folder is the subfolder of the worker's results dir that every file
    from this run goes into."""

    mode: str
    wells: list[str]
    run_folder: str
    sample_ids: list[str] = field(default_factory=list)
    grid_step_mm: float = 15.0


@dataclass
class PLPoint:
    """One captured spectrum. point is "0" for a single-point read, "1".."9"
    for a grid point."""

    well: str
    point: str
    sample_id: str
    stem: str
    captured_at: str
    peak_wavelength_nm: float | None = None
    peak_intensity: float | None = None
    spectrum_path: str | None = None


@dataclass
class ScanResult:
    run_folder: str
    mode: str
    points: list[PLPoint]
    start_time: str
    end_time: str


# -- OT-2 formulation / drop-cast -------------------------------------------------

# Protocol files live in mara_system/robot_protocols/protocols/synthesis/.
# The web app picks one of these by name; the worker resolves the path, so
# the browser never sends a file path. Each formulate protocol lists the
# custom labware definitions (under synthesis/labware/) it loads.
FORMULATE_PROTOCOLS: dict[str, list[str]] = {
    "mara_formulate.py": ["corning_48_reservoir_5000ul.json"],
    "mara_pair_formulate.py": [],
}
DEFAULT_FORMULATE_PROTOCOL = "mara_formulate.py"
DROP_CAST_PROTOCOL = "mara_drop_cast.py"
# tiprack_20 in mara_drop_cast.py: 96 tips, picked by tip_index 1-96.
MAX_TIP_INDEX = 96


@dataclass
class FilmCast:
    """One drop-cast run: mara_drop_cast.py's target_film_id + tip_index."""

    film_id: int
    well: str
    sample_id: str
    tip_index: int
    # Index into OT2BatchRequest.batch_temperatures (drop-cast batches only).
    batch: int = 0


@dataclass
class OT2BatchRequest:
    """Formulate and/or drop-cast one batch CSV on the OT-2.

    The batch CSV is saved by the web app as <results>/ot2/<run_folder>/batch.csv.
    films is the drop-cast order (one OT-2 run per film). With
    pause_between_films, the workflow waits for a continue_next signal
    before each film after the first, so a film can be moved by hand or
    from the Transfer tab in between.

    batch_temperatures (optional): one deck-hotplate temperature (°C) per
    drop-cast batch. films are grouped by FilmCast.batch, batches in order
    (the web app sorts them). Before the first film of each batch the
    workflow waits for a temperature_ready signal: the hotplate is set by
    hand, nothing here drives it."""

    run_folder: str
    formulate: bool
    drop_cast: bool
    formulate_protocol: str = DEFAULT_FORMULATE_PROTOCOL
    films: list[FilmCast] = field(default_factory=list)
    pause_between_films: bool = False
    batch_temperatures: list[float] = field(default_factory=list)


@dataclass
class SynthesisRequest:
    """Film synthesis: drop-cast on the OT-2, anneal each film in place on
    the deck hotplate, then have the Dobot move it off once its anneal ends.

    films is the cast order, grouped by FilmCast.batch (batches in order);
    batch_temperatures[b] is batch b's deck-hotplate temperature, set by
    hand. anneal_seconds is positional with films. move is the Dobot move
    used to take a film off the deck (a TRANSFER_MOVES key starting at the
    deck). The batch CSV is <results>/ot2/<run_folder>/batch.csv."""

    run_folder: str
    films: list[FilmCast]
    batch_temperatures: list[float]
    anneal_seconds: list[float]
    move: str = "deck_to_heater"


# -- Dobot transfers ----------------------------------------------------------

# Move name -> human label. The waypoint names behind each move are in
# dobot/dobot.py (DobotTransfer.MOVES).
DECK_TO_HEATER = "deck_to_heater"
HEATER_TO_DECK = "heater_to_deck"
HEATER_TO_CHARACTERIZATION = "heater_to_characterization"
TRANSFER_MOVES: dict[str, str] = {
    DECK_TO_HEATER: "OT-2 deck → external hot plate",
    HEATER_TO_DECK: "External hot plate → OT-2 deck",
    HEATER_TO_CHARACTERIZATION: "External hot plate → characterization plate",
}


@dataclass
class TransferRequest:
    """Move the film in each well, one after another, the same way.
    sample_ids is matched positionally to wells (only used for the log).

    due_seconds (optional, positional like sample_ids): when to pick up each
    film, in seconds after the run starts. The Dobot waits until a film is
    due before moving it; a film whose time has passed (because the previous
    move overran) goes immediately. Empty means no waiting. Wells must
    already be in due order (the web app sorts them)."""

    move: str
    wells: list[str]
    run_folder: str
    sample_ids: list[str] = field(default_factory=list)
    due_seconds: list[float] = field(default_factory=list)


# Longest pickup delay the Transfer tab accepts.
MAX_TRANSFER_DELAY_SECONDS = 24 * 3600


@dataclass
class TransferRecord:
    well: str
    sample_id: str
    move: str
    start_time: str
    end_time: str
    duration_seconds: float
    # Timed runs only: when the film was due, and how late the pickup started.
    due_time: str | None = None
    late_seconds: float | None = None


@dataclass
class TransferResult:
    run_folder: str
    move: str
    records: list[TransferRecord]
    start_time: str
    end_time: str
