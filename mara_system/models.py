"""DTOs shared by the workflows, the Tsubame activities and the web app.
No hardware imports here."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

SINGLE = "single"
GRID = "grid"
SCAN_MODES = (SINGLE, GRID)

# Default Thinfilm_16 layout. The web app/worker use the real plate geometry
# from tsubame_sdk.config when it's importable (see plate_wells()).
DEFAULT_ROWS = 4
DEFAULT_COLS = 4

_SAFE_NAME = re.compile(r"[^A-Za-z0-9_.-]+")


def plate_wells(rows: int = DEFAULT_ROWS, cols: int = DEFAULT_COLS) -> list[str]:
    """Row-major well labels, e.g. A1..D4 for a 4x4 plate."""
    return [f"{chr(ord('A') + r)}{c}" for r in range(rows) for c in range(1, cols + 1)]


def safe_name(value: str) -> str:
    """Filesystem-safe token for run folders and sample ids (no path
    separators, no '..')."""
    cleaned = _SAFE_NAME.sub("-", value.strip()).strip("-.")
    return cleaned[:80]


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
