"""Dataclasses passed between OT2BatchWorkflow and the OT-2 activities.

Plain JSON-serializable dataclasses (no datetime/Path objects): Temporal
records every activity argument and return value in workflow history.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class PrepareInput:
    """Upload `protocol` (+ `labware`) and the run folder's batch.csv, then
    save a deck photo as <run folder>/<photo_name>. protocol/labware are
    file names under robot_protocols/protocols/synthesis/ (and its labware/
    subfolder), resolved by the worker."""

    run_folder: str
    protocol: str
    photo_name: str
    labware: list[str] = field(default_factory=list)


@dataclass
class PreflightHandle:
    protocol_id: str
    batch_csv_file_id: str
    photo_name: str


@dataclass
class StartRunInput:
    protocol_id: str
    batch_csv_file_id: str
    # mara_drop_cast.py only: {"target_film_id": n, "tip_index": n}.
    run_time_parameters: dict[str, Any] | None = None
    # Custom labware the run itself needs attached (mara_formulate.py's
    # corning_48_reservoir_5000ul.json). Bundling it into the upload is only
    # enough for analysis, not for the run.
    labware: list[str] = field(default_factory=list)


@dataclass
class RunState:
    run_id: str
    status: str
    errors: list[str] = field(default_factory=list)


@dataclass
class ListMarkersInput:
    run_id: str
    cursor: int


@dataclass
class CommandMarker:
    sample_id: str
    fired_at: str  # ISO-8601


@dataclass
class MarkerPage:
    markers: list[CommandMarker] = field(default_factory=list)
    next_cursor: int = 0
