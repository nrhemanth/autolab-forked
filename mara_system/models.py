from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum

ROWS = ["A", "B", "C", "D"]
COLS = [1, 2, 3, 4]


def all_wells() -> list[str]:
    return [f"{row}{col}" for row in ROWS for col in COLS]


class FilmStatus(str, Enum):
    QUEUED = "queued"
    SYNTHESIZING = "synthesizing"
    TRANSFERRING = "transferring"
    CHARACTERIZING = "characterizing"
    DONE = "done"
    FAILED = "failed"
    # TwoStepFilmWorkflow only (see workflows.py) -- the real film physically
    # leaves the OT2 deck for an external heater immediately after dropcast,
    # anneals there, then comes back to the internal hotplate plate to wait
    # (characterization-plate transfer isn't automated yet). TRANSFERRING is
    # reused for both Dobot legs (deck -> external heater, external heater ->
    # internal hotplate) -- ANNEALING_EXTERNAL and
    # AWAITING_CHARACTERIZATION_TRANSFER are the two states that don't exist
    # in the single-hotplate pipelines.
    ANNEALING_EXTERNAL = "annealing_external"
    # TwoStepFilmWorkflow only: set for POST_ANNEAL_COOLDOWN (workflows.py)
    # right after the film's moved back to the internal hotplate, before it
    # waits for a human to move it to the characterization plate -- gives it
    # time to cool off the external heater before anyone touches it.
    COOLING = "cooling"
    AWAITING_CHARACTERIZATION_TRANSFER = "awaiting_characterization_transfer"
    # PickupWorkflow only: set once the Dobot's transferred the film onto the
    # characterization plate, while it waits for a human to click
    # "Characterize" (mark_characterize_ready) confirming the film is
    # actually prepared there -- grid PL characterization starts
    # CHARACTERIZE_START_DELAY after that click, not immediately. See
    # PickupWorkflow's own docstring.
    AWAITING_CHARACTERIZE_CONFIRM = "awaiting_characterize_confirm"
    # Set once a well's PL read is done but before the batch-level camera
    # sweep (gated on the lights_on signal) has run for it -- see
    # MaraBatchWorkflow.run()/TwoStepSynthesisWorkflow.run().
    AWAITING_CAMERA = "awaiting_camera"


@dataclass
class StageResult:
    """Returned by a robot activity once its physical action completes.
    peak_wavelength_nm/peak_intensity/spectrum_path are only populated by a
    real characterize_film call that captured a PL spectrum (Ocean HDX).
    image_path is only populated by a real camera_capture call."""

    well: str
    start_time: str
    end_time: str
    duration_seconds: float
    detail: str = ""
    peak_wavelength_nm: float | None = None
    peak_intensity: float | None = None
    spectrum_path: str | None = None
    image_path: str | None = None


@dataclass
class HeaterResult:
    """Returned by activate_heater (mara_system.hotplate.activities) once the
    IKA hotplate reaches its setpoint, or the activity gives up waiting --
    see TEMPERATURE_TIMEOUT/TEMPERATURE_TOLERANCE_C there. `reached` is
    False only for a real (live) call that timed out; simulated calls
    always report reached=True after a short sleep, like the other robot
    activities' _simulate_stage."""

    target_celsius: float
    reached_celsius: float
    start_time: str
    end_time: str
    duration_seconds: float
    reached: bool = True


@dataclass
class FilmTimings:
    synthesize_start: str | None = None
    synthesize_end: str | None = None
    transfer_start: str | None = None
    transfer_end: str | None = None
    characterize_start: str | None = None
    characterize_end: str | None = None
    # Only set by ManualFilmWorkflow: a human marking a stage done is a
    # single point in time, not a start/end pair, and PL vs. camera can be
    # marked in either order, so each gets its own timestamp rather than
    # reusing characterize_start/end (which stay PL-specific to the
    # automated PickupWorkflow's single characterize_film activity call).
    pl_characterize_at: str | None = None
    camera_characterize_at: str | None = None
    # Only set by TwoStepFilmWorkflow/TwoStepSynthesisWorkflow (see
    # workflows.py): the deck -> external heater Dobot leg, the anneal dwell
    # on the external heater itself, the external heater -> internal
    # hotplate Dobot leg back, when a human signalled the film had been
    # moved to the characterization plate, and the batch-level camera sweep
    # that runs once for every well after the lights_on signal.
    ext_heater_transfer_start: str | None = None
    ext_heater_transfer_end: str | None = None
    anneal_start: str | None = None
    anneal_end: str | None = None
    internal_transfer_start: str | None = None
    internal_transfer_end: str | None = None
    characterization_transfer_at: str | None = None
    camera_start: str | None = None
    camera_end: str | None = None
    # PickupWorkflow only: when a human clicked "Characterize"
    # (mark_characterize_ready) confirming the film is prepared on the
    # characterization plate -- grid PL characterization itself starts
    # CHARACTERIZE_START_DELAY later, not at this timestamp.
    characterize_confirmed_at: str | None = None

    def duration(self, start_key: str, end_key: str) -> float | None:
        start = getattr(self, start_key)
        end = getattr(self, end_key)
        if start is None or end is None:
            return None
        return (datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds()


@dataclass
class FilmState:
    """status is a plain str (not FilmStatus) because Temporal's default data
    converter can't reconstruct a str-subclassed Enum from JSON on a
    dataclass field -- it silently degrades to list("done") instead of
    FilmStatus.DONE. FilmStatus members are themselves str values, so
    assigning e.g. `state.status = FilmStatus.DONE` still works fine."""

    well: str
    status: str = FilmStatus.QUEUED.value
    timings: FilmTimings = field(default_factory=FilmTimings)
    peak_wavelength_nm: float | None = None
    peak_intensity: float | None = None
    spectrum_path: str | None = None
    # Only set by ManualFilmWorkflow's mark_camera_characterized signal --
    # there's no automated camera-characterization activity (see workflows.py).
    camera_image_path: str | None = None
