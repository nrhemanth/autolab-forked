"""Dataclasses passed between MaraBatchWorkflow and its OT2 activities.

Kept plain-dataclass and JSON-serializable (no datetime/Path objects) since
Temporal serializes every activity/workflow argument and return value into
workflow history. Shapes mirror the real Mara repo's mara.temporal.shared so
the two stay easy to compare, minus the heater fields (this pipeline doesn't
drive the IKA hotplate -- see mara_ot2.py / preflight_manual.py).
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class SampleRow:
    sample_id: str
    anneal_min: float


@dataclass
class BatchRunInput:
    robot_url: str
    protocol_path: str
    samples_csv_path: str
    samples: list[SampleRow]
    preflight_image_path: str = "preflight.jpg"
    poll_interval_seconds: float = 20.0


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


@dataclass
class RunHandle:
    protocol_id: str
    run_id: str


@dataclass
class RunStatusInput:
    robot_url: str
    run_id: str


@dataclass
class CommandMarker:
    sample_id: str
    fired_at: str  # ISO-8601 string


@dataclass
class MarkerPage:
    markers: list[CommandMarker] = field(default_factory=list)
    next_cursor: int = 0


@dataclass
class ListMarkersInput:
    robot_url: str
    run_id: str
    cursor: int
