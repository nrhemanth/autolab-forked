"""Dataclasses passed between MaraBatchWorkflow and its OT2 activities.

Kept plain-dataclass and JSON-serializable (no datetime/Path objects) since
Temporal serializes every activity/workflow argument and return value into
workflow history. Shapes mirror the real Mara repo's mara.temporal.shared.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from mara_system.models import StageResult


@dataclass
class SampleRow:
    sample_id: str
    anneal_min: float
    # Plate position, 1-16 (all_wells()[film_id - 1]) -- NOT the same as
    # sample_id. The real mara_ot2.py batch CSV's sample_id is an opaque id
    # like "FUXIIW"; film_num is its separate numeric position column. See
    # ot2/timers.py::build_sample_rows for how this gets derived.
    film_id: int


@dataclass
class BatchRunInput:
    robot_url: str
    protocol_path: str
    samples_csv_path: str
    samples: list[SampleRow]
    preflight_image_path: str = "preflight.jpg"
    poll_interval_seconds: float = 20.0
    # All samples in a batch share one physical hotplate -- see
    # ot2/timers.py::heater_setpoint. None skips heater activation entirely
    # (OT2ActivateWorkflow/SmokeTestWorkflow both reuse BatchRunInput but
    # don't set this -- heater activation is MaraBatchWorkflow-only).
    # For TwoStepSynthesisWorkflow specifically, this is the internal/deck
    # hotplate's setpoint (the CSV's hotcast_temperature column, via
    # ot2/timers.py::hotcast_heater_setpoint) -- see external_heater_celsius
    # below for the separate external one.
    heater_celsius: float | None = None
    # TwoStepSynthesisWorkflow only: the two-step pipeline uploads and plays
    # two separate OT2 protocols in sequence -- mara_formulate.py (via the
    # protocol_path/preflight_image_path fields above) first, then
    # mara_drop_cast.py (via these two) -- each with its own deck-confirm
    # photo and approve_run gate, since the deck physically changes between
    # them (fresh tips, film plate loaded). Both read the same
    # samples_csv_path. None for every other workflow that reuses
    # BatchRunInput, which only ever plays one protocol.
    drop_cast_protocol_path: str | None = None
    drop_cast_preflight_image_path: str = "preflight_drop_cast.jpg"
    # TwoStepSynthesisWorkflow only: the external anneal hotplate's own
    # setpoint (the CSV's anneal_temperature column, via
    # ot2/timers.py::anneal_heater_setpoint) -- independent from
    # heater_celsius above, since the two-step pipeline drives two physically
    # separate IKA RCT 5s at two different temperatures. None for every
    # other workflow that reuses BatchRunInput, which only ever has one
    # hotplate.
    external_heater_celsius: float | None = None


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
    # mara_drop_cast.py only: which film (1-16, row-major A1..D4) this
    # particular run should drop-cast -- see that protocol's own
    # target_film_id runtime parameter. TwoStepSynthesisWorkflow uploads
    # mara_drop_cast.py once (one protocol_id/batch_csv_file_id, one
    # deck-confirm gate) but creates+plays a separate run per film, each
    # with a different target_film_id here -- the OT-2 only allows one
    # active run at a time, so these plays are inherently sequential. None
    # for every other protocol, which doesn't declare this parameter at all.
    run_time_parameters: dict[str, Any] | None = None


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


@dataclass
class SmokeTestInput:
    """Input for SmokeTestWorkflow -- runs robot_protocols/tests/mara_ot2_test.py
    (a no-labware OT2 protocol) through the same upload/approve/play gate
    MaraBatchWorkflow uses, then the Dobot's tests/dobot_test.py
    inline->external transfer and the Tsuru's tests/tsuru_test.py park
    sequence. samples_csv_path just needs mara_ot2_test.py's minimal
    sample_id/temperature/anneal_min columns (e.g. robot_protocols/home/sample.csv),
    not the real batch CSV's full schema."""

    robot_url: str
    protocol_path: str
    samples_csv_path: str
    preflight_image_path: str = "smoke_test_preflight.jpg"
    poll_interval_seconds: float = 5.0
    dobot_test_cell: str = "A1"


@dataclass
class SmokeTestResult:
    ot2_status: str
    dobot: StageResult
    tsuru: StageResult
