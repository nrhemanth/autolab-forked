"""Dataclasses passed between DemoWorkflow and its OT-2 activities.

Plain, JSON-serializable dataclasses (no datetime/Path objects), since Temporal
serializes every activity/workflow argument and return value into workflow
history.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass
class SampleRow:
    sample_id: str
    # Film-plate position, 1-16 in row-major order (all_wells()[film_id - 1]).
    film_id: int


@dataclass
class DemoInput:
    robot_url: str
    protocol_path: str
    samples_csv_path: str
    samples: list[SampleRow]
    preflight_image_path: str
    # First tiprack_20 tip this run uses; each film takes the next one. Raise
    # it between rehearsals unless the tiprack has been replaced.
    first_tip: int = 1
    poll_interval_seconds: float = 3.0


@dataclass
class PreflightHandle:
    protocol_id: str
    image_path: str
    batch_csv_file_id: str


@dataclass
class StartRunInput:
    robot_url: str
    protocol_id: str
    batch_csv_file_id: str
    # target_film_id and tip_index: the same uploaded protocol is played once
    # per film with different values.
    run_time_parameters: dict[str, Any]


@dataclass
class RunHandle:
    protocol_id: str
    run_id: str


@dataclass
class RunStatusInput:
    robot_url: str
    run_id: str
