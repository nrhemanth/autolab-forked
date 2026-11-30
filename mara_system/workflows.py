"""Workflows for operating each robot on its own from the web app.

No pyserial/USB/HTTP/file I/O/datetime.now() here: workflow code must stay
deterministic and replayable. All hardware I/O lives in the activities
(Tsubame/, ot2/, dobot/), invoked by name on each robot's own task queue.

    PL gantry (TSUBAME_QUEUE)
      PLScanWorkflow            single-point or 3x3-grid PL over a set of wells
      CaptureBackgroundWorkflow Ocean HDX dark spectrum (human caps the probe first)
      ParkGantryWorkflow        home waypoint -> (0, 0) park
    OT-2 (OT2_QUEUE)
      OT2BatchWorkflow          formulate and/or drop-cast a batch CSV, with a
                                deck-photo approval before each protocol
      OT2ActionWorkflow         home / lights
    Dobot (DOBOT_QUEUE)
      TransferWorkflow          move films between deck, hot plate and characterization plate
      DobotActionWorkflow       home / clear alarm / gripper / read status

Every robot worker also polls ORCHESTRATION_QUEUE with all of these
registered, so any running worker can run any workflow; the activities only
run once that robot's own worker is up.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ApplicationError
from temporalio.workflow import ActivityCancellationType

with workflow.unsafe.imports_passed_through():
    from mara_system.models import (
        DROP_CAST_PROTOCOL,
        FORMULATE_PROTOCOLS,
        GRID,
        OT2BatchRequest,
        ScanRequest,
        ScanResult,
        SynthesisRequest,
        TRANSFER_MOVES,
        TransferRequest,
        TransferResult,
    )
    from mara_system.ot2.shared import (
        ListMarkersInput,
        MarkerPage,
        PrepareInput,
        PreflightHandle,
        RunState,
        StartRunInput,
    )

ORCHESTRATION_QUEUE = "mara-orchestration"
# One queue per physical robot; each worker runs its queue with
# max_concurrent_activities=1.
TSUBAME_QUEUE = "mara-tsubame"
OT2_QUEUE = "mara-ot2"
DOBOT_QUEUE = "mara-dobot"

ACTIVITY_TIMEOUT = timedelta(minutes=10)
# The scan/transfer activities heartbeat every second; if the worker dies
# mid-run the activity fails after this instead of hanging until its
# overall timeout.
HEARTBEAT_TIMEOUT = timedelta(seconds=30)
SCAN_HEARTBEAT_TIMEOUT = HEARTBEAT_TIMEOUT
# Never auto-retry a hardware action: a retry would move hardware (or
# re-capture a background, re-upload a protocol, re-play a run) without a
# human deciding to.
NO_RETRY = RetryPolicy(maximum_attempts=1)
# Read-only OT-2 polls (run status, command list) may retry: they move nothing.
POLL_RETRY = RetryPolicy(maximum_attempts=10)
POLL_TIMEOUT = timedelta(seconds=30)
FORMULATE_POLL_SECONDS = 15
DROP_CAST_POLL_SECONDS = 5
# One transfer is a few tens of seconds; this is a generous ceiling.
PER_TRANSFER_TIMEOUT = timedelta(minutes=5)
TERMINAL_RUN_STATUSES = {"stopped", "failed", "succeeded"}


# -- PL gantry -------------------------------------------------------------------


@workflow.defn
class PLScanWorkflow:
    """Cancelling this workflow (the web app's Stop button) cancels the scan
    activity, which stops after the current point and returns the gantry home
    (and parks, for grid) before the workflow ends as cancelled. Points
    collected before the stop stay on disk."""

    @workflow.run
    async def run(self, req: ScanRequest) -> ScanResult:
        per_well = ACTIVITY_TIMEOUT * (3 if req.mode == GRID else 1)
        return await workflow.execute_activity(
            "pl_scan",
            req,
            task_queue=TSUBAME_QUEUE,
            result_type=ScanResult,
            start_to_close_timeout=per_well * max(len(req.wells), 1),
            heartbeat_timeout=SCAN_HEARTBEAT_TIMEOUT,
            retry_policy=NO_RETRY,
            cancellation_type=ActivityCancellationType.WAIT_CANCELLATION_COMPLETED,
        )


@workflow.defn
class CaptureBackgroundWorkflow:
    """Must only be started after a human has capped the probe / blocked
    excitation. pl_scan refuses to collect until this has succeeded."""

    @workflow.run
    async def run(self, integration_time_us: int | None = None) -> dict:
        return await workflow.execute_activity(
            "capture_background",
            integration_time_us,
            task_queue=TSUBAME_QUEUE,
            result_type=dict,
            start_to_close_timeout=ACTIVITY_TIMEOUT,
            retry_policy=NO_RETRY,
        )


@workflow.defn
class ParkGantryWorkflow:
    @workflow.run
    async def run(self) -> str:
        return await workflow.execute_activity(
            "park_gantry",
            task_queue=TSUBAME_QUEUE,
            result_type=str,
            start_to_close_timeout=ACTIVITY_TIMEOUT,
            retry_policy=NO_RETRY,
        )


# -- OT-2 ------------------------------------------------------------------------


@workflow.defn
class OT2BatchWorkflow:
    """Formulate and/or drop-cast one batch CSV on the OT-2. Nothing else
    moves: no hotplates, no Dobot, no gantry.

    Step 1, formulate (mara_formulate.py or mara_pair_formulate.py): upload,
    take a deck photo, wait for approve(True), play, wait for the run to end.

    Step 2, drop-cast (mara_drop_cast.py): upload once, take a deck photo,
    wait for approve(True), then one OT-2 run per film in req.films order
    (target_film_id / tip_index runtime parameters). The OT-2 allows one
    active run at a time, so films are strictly sequential. With
    req.pause_between_films the workflow waits for continue_next() before
    every film after the first.

    With req.batch_temperatures, films are cast batch by batch. Before the
    first film of each batch (after the deck photo is approved) the workflow
    stops at stage "set_temperature" until temperature_ready(): the deck
    hotplate is set by hand to that batch's temperature. That gate replaces
    the pause_between_films pause at a batch boundary.

    approve(False) ends the workflow as failed before anything plays.
    Cancelling (the web app's Stop button) sends "stop" to the OT-2 run in
    progress, if any, then ends as cancelled. A run that ends anything other
    than succeeded fails the workflow; later films are not attempted.
    """

    def __init__(self) -> None:
        self._stage = "starting"
        self._step: str | None = None
        self._photo: str | None = None
        self._approval: bool | None = None
        self._continue = False
        self._run_id: str | None = None
        self._run_status: str | None = None
        self._formulate: dict = {"status": "skipped"}
        self._films: list[dict] = []
        self._batches: list[dict] = []
        self._target_temperature: float | None = None
        self._temperature_ready = False
        self._error: str | None = None

    @workflow.signal
    def approve(self, approved: bool) -> None:
        if self._stage == "awaiting_approval":
            self._approval = approved

    @workflow.signal
    def temperature_ready(self) -> None:
        if self._stage == "set_temperature":
            self._temperature_ready = True

    @workflow.signal
    def continue_next(self) -> None:
        if self._stage == "paused":
            self._continue = True

    @workflow.query
    def status(self) -> dict:
        return {
            "stage": self._stage,
            "step": self._step,
            "photo": self._photo,
            "run_id": self._run_id,
            "run_status": self._run_status,
            "formulate": self._formulate,
            "films": self._films,
            "batches": self._batches,
            "target_temperature": self._target_temperature,
            "error": self._error,
        }

    def _now(self) -> str:
        return workflow.now().isoformat()

    async def _prepare_and_approve(self, req: OT2BatchRequest, step: str, protocol: str, labware: list[str]) -> PreflightHandle:
        self._step, self._stage, self._photo, self._approval = step, "uploading", None, None
        handle: PreflightHandle = await workflow.execute_activity(
            "ot2_prepare",
            PrepareInput(run_folder=req.run_folder, protocol=protocol, photo_name=f"preflight_{step}.jpg", labware=labware),
            task_queue=OT2_QUEUE,
            result_type=PreflightHandle,
            start_to_close_timeout=timedelta(minutes=8),
            retry_policy=NO_RETRY,
        )
        self._photo = handle.photo_name
        self._stage = "awaiting_approval"
        await workflow.wait_condition(lambda: self._approval is not None)
        if not self._approval:
            self._stage = "rejected"
            raise ApplicationError(f"Deck photo for {step.replace('_', '-')} rejected; nothing was played.", non_retryable=True)
        return handle

    async def _play(self, inp: StartRunInput, poll_seconds: int, on_poll=None) -> RunState:
        """Start a run and poll it until it ends. on_poll(run_id) is awaited
        on every poll (used to pick up the TIMER_START marker)."""
        self._run_status = "starting"
        # WAIT_CANCELLATION_COMPLETED: if Stop lands while this is in flight,
        # the run may already be playing by the time it returns, so the
        # cancel handler waits for it and then stops the robot's current run.
        started: RunState = await workflow.execute_activity(
            "ot2_start_run",
            inp,
            task_queue=OT2_QUEUE,
            result_type=RunState,
            start_to_close_timeout=timedelta(minutes=8),
            retry_policy=NO_RETRY,
            cancellation_type=ActivityCancellationType.WAIT_CANCELLATION_COMPLETED,
        )
        self._run_id, self._run_status = started.run_id, started.status
        state = started
        while True:
            await asyncio.sleep(poll_seconds)
            if on_poll is not None:
                await on_poll(started.run_id)
            state = await workflow.execute_activity(
                "ot2_run_state",
                started.run_id,
                task_queue=OT2_QUEUE,
                result_type=RunState,
                start_to_close_timeout=POLL_TIMEOUT,
                retry_policy=POLL_RETRY,
            )
            self._run_status = state.status
            if state.status in TERMINAL_RUN_STATUSES:
                break
        if on_poll is not None:
            await on_poll(started.run_id)  # a marker from the last stretch of the run
        return state

    @workflow.run
    async def run(self, req: OT2BatchRequest) -> dict:
        if req.formulate and req.formulate_protocol not in FORMULATE_PROTOCOLS:
            raise ApplicationError(f"unknown formulate protocol {req.formulate_protocol!r}", non_retryable=True)
        if req.formulate:
            self._formulate = {"status": "pending", "protocol": req.formulate_protocol, "run_id": None, "started_at": None, "ended_at": None}
        temps = list(req.batch_temperatures or []) if req.drop_cast else []
        films = req.films if req.drop_cast else []
        if temps:
            seq = [f.batch for f in films]
            if any(not 0 <= b < len(temps) for b in seq) or seq != sorted(seq):
                raise ApplicationError("drop-cast films must be grouped by batch, in batch order", non_retryable=True)
        self._films = [
            {"well": f.well, "film_id": f.film_id, "sample_id": f.sample_id, "tip_index": f.tip_index,
             "batch": f.batch if temps else None, "temperature_c": temps[f.batch] if temps else None,
             "status": "pending", "run_id": None, "started_at": None, "dropped_at": None, "ended_at": None, "error": None}
            for f in films
        ]
        self._batches = [
            {"index": i, "temperature_c": t, "wells": [f.well for f in films if f.batch == i],
             "status": "pending", "confirmed_at": None}
            for i, t in enumerate(temps)
        ]
        try:
            if req.formulate:
                await self._run_formulate(req)
            if req.drop_cast:
                await self._run_drop_cast(req)
        except asyncio.CancelledError:
            self._stage = "stopping"
            if self._run_status == "starting" or (self._run_id and self._run_status not in TERMINAL_RUN_STATUSES):
                # A run id of "" stops whatever run is active on the robot:
                # the start was in flight, so its id never came back.
                await workflow.execute_activity(
                    "ot2_stop_run",
                    "" if self._run_status == "starting" else self._run_id,
                    task_queue=OT2_QUEUE,
                    result_type=str,
                    start_to_close_timeout=POLL_TIMEOUT,
                    retry_policy=POLL_RETRY,
                )
                self._run_status = "stop-requested"
            for film in self._films:
                if film["status"] in ("pending", "casting"):
                    film["status"] = "stopped" if film["status"] == "casting" else "not run"
            for batch in self._batches:
                if batch["status"] in ("pending", "casting"):
                    batch["status"] = "stopped" if batch["status"] == "casting" else "not run"
            if self._formulate.get("status") in ("pending", "running"):
                self._formulate["status"] = "stopped"
            self._stage = "stopped"
            raise
        except Exception as exc:
            self._error = str(exc)
            if self._stage != "rejected":
                self._stage = "failed"
            for film in self._films:
                if film["status"] == "pending":
                    film["status"] = "not run"
                elif film["status"] == "casting":
                    film["status"] = "failed"
            for batch in self._batches:
                if batch["status"] in ("pending", "casting"):
                    batch["status"] = "failed" if batch["status"] == "casting" else "not run"
            if self._formulate.get("status") in ("pending", "running"):
                self._formulate["status"] = "failed"
            raise
        self._stage = "done"
        return self.status()

    async def _run_formulate(self, req: OT2BatchRequest) -> None:
        labware = FORMULATE_PROTOCOLS[req.formulate_protocol]
        handle = await self._prepare_and_approve(req, "formulate", req.formulate_protocol, labware)
        self._stage = "formulating"
        self._formulate.update(status="running", started_at=self._now())
        state = await self._play(
            StartRunInput(protocol_id=handle.protocol_id, batch_csv_file_id=handle.batch_csv_file_id, labware=labware),
            FORMULATE_POLL_SECONDS,
        )
        self._formulate.update(status=state.status, run_id=state.run_id, ended_at=self._now())
        self._run_id = None
        if state.status != "succeeded":
            detail = f": {'; '.join(state.errors)}" if state.errors else ""
            raise ApplicationError(f"Formulate run {state.run_id} ended {state.status}{detail}", non_retryable=True)

    async def _run_drop_cast(self, req: OT2BatchRequest) -> None:
        if not self._films:
            return
        handle = await self._prepare_and_approve(req, "drop_cast", DROP_CAST_PROTOCOL, [])
        current_batch: int | None = None
        for i, film in enumerate(self._films):
            if self._batches and film["batch"] != current_batch:
                # Human gate: the hotplate is set by hand, then confirmed here.
                if current_batch is not None:
                    self._batches[current_batch]["status"] = "done"
                current_batch = film["batch"]
                self._target_temperature = self._batches[current_batch]["temperature_c"]
                self._stage, self._temperature_ready = "set_temperature", False
                await workflow.wait_condition(lambda: self._temperature_ready)
                self._batches[current_batch].update(status="casting", confirmed_at=self._now())
            elif i > 0 and req.pause_between_films:
                self._stage, self._continue = "paused", False
                await workflow.wait_condition(lambda: self._continue)
            self._stage = "drop_casting"
            film.update(status="casting", started_at=self._now())
            cursor = 0

            async def pick_marker(run_id: str, film=film) -> None:
                nonlocal cursor
                if film["dropped_at"]:
                    return
                page: MarkerPage = await workflow.execute_activity(
                    "ot2_list_markers",
                    ListMarkersInput(run_id=run_id, cursor=cursor),
                    task_queue=OT2_QUEUE,
                    result_type=MarkerPage,
                    start_to_close_timeout=POLL_TIMEOUT,
                    retry_policy=POLL_RETRY,
                )
                cursor = page.next_cursor
                for marker in page.markers:
                    if marker.sample_id == film["sample_id"]:
                        film["dropped_at"] = marker.fired_at

            state = await self._play(
                StartRunInput(
                    protocol_id=handle.protocol_id,
                    batch_csv_file_id=handle.batch_csv_file_id,
                    run_time_parameters={"target_film_id": film["film_id"], "tip_index": film["tip_index"]},
                ),
                DROP_CAST_POLL_SECONDS,
                on_poll=pick_marker,
            )
            film.update(status="cast" if state.status == "succeeded" else state.status, run_id=state.run_id, ended_at=self._now())
            self._run_id = None
            if state.status != "succeeded":
                film["error"] = "; ".join(state.errors) or None
                detail = f": {film['error']}" if film["error"] else ""
                raise ApplicationError(f"Drop-cast run for {film['well']} ended {state.status}{detail}", non_retryable=True)
        if current_batch is not None:
            self._batches[current_batch]["status"] = "done"


@workflow.defn
class OT2ActionWorkflow:
    """One manual OT-2 action: "home", "lights_on", "lights_off", or
    "stop_current" (stop whatever run the robot has active, e.g. one started
    from the Opentrons App, or one a failed workflow lost track of)."""

    @workflow.run
    async def run(self, action: str) -> str:
        if action == "stop_current":
            return await workflow.execute_activity(
                "ot2_stop_run", "", task_queue=OT2_QUEUE, result_type=str,
                start_to_close_timeout=POLL_TIMEOUT, retry_policy=POLL_RETRY,
            )
        if action == "home":
            return await workflow.execute_activity(
                "ot2_home", task_queue=OT2_QUEUE, result_type=str,
                start_to_close_timeout=timedelta(minutes=3), retry_policy=NO_RETRY,
            )
        if action in ("lights_on", "lights_off"):
            on = await workflow.execute_activity(
                "ot2_set_lights", action == "lights_on", task_queue=OT2_QUEUE, result_type=bool,
                start_to_close_timeout=POLL_TIMEOUT, retry_policy=NO_RETRY,
            )
            return "lights on" if on else "lights off"
        raise ApplicationError(f"unknown OT-2 action {action!r}", non_retryable=True)


# -- Film synthesis (OT-2 + Dobot, never moving at the same time) ------------------

# Guess for how long one drop-cast run takes, until this workflow has timed one.
FIRST_CAST_ESTIMATE_SECONDS = 120


@workflow.defn
class FilmSynthesisWorkflow:
    """Drop-cast films on the OT-2, anneal each in place on the deck hotplate,
    and have the Dobot move each one off the deck once its anneal ends.

    The OT-2 and the Dobot would collide if both moved, so only one ever
    moves at a time, and the other is always parked first:
      - at the start: home the OT-2, then send the Dobot to start_pos;
      - before every Dobot move: home the OT-2 (ot2_home refuses while an
        OT-2 run is active, so this also proves the OT-2 has stopped);
      - before every OT-2 cast: the Dobot is at start_pos (every Dobot
        transfer starts and ends there).
    Everything is awaited in sequence; nothing runs in the background.

    Per batch (one deck-hotplate temperature, set by hand and confirmed with
    temperature_ready): films are cast one OT-2 run each (longest anneal
    first, as ordered by the web app). A film's anneal clock starts when its
    TIMER_START marker is seen (the drop), or when its run ends if no marker
    shows up. Whenever a film's anneal has ended, it is moved off next. A
    new cast only starts if no annealing film comes due during it (judged by
    the longest cast so far), so films aren't over-annealed waiting for the
    OT-2. The next batch starts only once every film of this batch is off
    the hotplate, since its temperature is about to change.

    The deck photo must be approved (approve) once, before the first cast.
    Cancelling stops an OT-2 run in progress (mid-step, like
    OT2BatchWorkflow); a Dobot move in progress finishes its film first.
    Films still annealing are left on the hotplate either way."""

    # Shared with OT2BatchWorkflow, unchanged: they only use the attributes
    # set in __init__ (_stage, _step, _photo, _approval, _run_id, _run_status).
    _prepare_and_approve = OT2BatchWorkflow._prepare_and_approve
    _play = OT2BatchWorkflow._play
    _now = OT2BatchWorkflow._now

    def __init__(self) -> None:
        self._stage = "starting"
        self._step: str | None = None
        self._photo: str | None = None
        self._approval: bool | None = None
        self._run_id: str | None = None
        self._run_status: str | None = None
        self._films: list[dict] = []
        self._batches: list[dict] = []
        self._ends: dict[str, object] = {}  # well -> anneal end (datetime)
        self._target_temperature: float | None = None
        self._temperature_ready = False
        self._moving: str | None = None  # "ot2" / "dobot" / None: the one robot allowed to move
        self._ot2_homed = False
        self._cast_seconds: list[float] = []
        self._next_due: str | None = None
        self._error: str | None = None

    @workflow.signal
    def approve(self, approved: bool) -> None:
        if self._stage == "awaiting_approval":
            self._approval = approved

    @workflow.signal
    def temperature_ready(self) -> None:
        if self._stage == "set_temperature":
            self._temperature_ready = True

    @workflow.query
    def status(self) -> dict:
        return {
            "stage": self._stage,
            "step": self._step,
            "photo": self._photo,
            "run_id": self._run_id,
            "run_status": self._run_status,
            "moving": self._moving,
            "films": self._films,
            "batches": self._batches,
            "target_temperature": self._target_temperature,
            "next_due": self._next_due,
            "cast_estimate_s": max(self._cast_seconds, default=None),
            "error": self._error,
        }

    async def _ot2_home(self) -> None:
        self._moving, self._stage = "ot2", "homing_ot2"
        await workflow.execute_activity(
            "ot2_home", task_queue=OT2_QUEUE, result_type=str,
            start_to_close_timeout=timedelta(minutes=3), retry_policy=NO_RETRY,
        )
        self._ot2_homed, self._moving = True, None

    async def _dobot_home(self) -> None:
        self._moving, self._stage = "dobot", "homing_dobot"
        await workflow.execute_activity(
            "dobot_home", task_queue=DOBOT_QUEUE, result_type=str,
            start_to_close_timeout=timedelta(minutes=2), retry_policy=NO_RETRY,
        )
        self._moving = None

    async def _cast(self, handle: PreflightHandle, film: dict) -> None:
        self._moving, self._stage, self._ot2_homed = "ot2", "drop_casting", False
        film.update(status="casting", started_at=self._now())
        t0 = workflow.now()
        cursor = 0

        async def pick_marker(run_id: str) -> None:
            nonlocal cursor
            if film["anneal_from"]:
                return
            page: MarkerPage = await workflow.execute_activity(
                "ot2_list_markers",
                ListMarkersInput(run_id=run_id, cursor=cursor),
                task_queue=OT2_QUEUE,
                result_type=MarkerPage,
                start_to_close_timeout=POLL_TIMEOUT,
                retry_policy=POLL_RETRY,
            )
            cursor = page.next_cursor
            for marker in page.markers:
                if marker.sample_id == film["sample_id"]:
                    # The robot's own timestamp is kept for the record; the
                    # anneal clock uses this workflow's clock (seen within one poll).
                    film["dropped_at"] = marker.fired_at
                    film["anneal_from"] = self._now()

        state = await self._play(
            StartRunInput(
                protocol_id=handle.protocol_id,
                batch_csv_file_id=handle.batch_csv_file_id,
                run_time_parameters={"target_film_id": film["film_id"], "tip_index": film["tip_index"]},
            ),
            DROP_CAST_POLL_SECONDS,
            on_poll=pick_marker,
        )
        self._run_id, self._moving = None, None
        film.update(run_id=state.run_id, ended_at=self._now())
        if state.status != "succeeded":
            film.update(status="failed", error="; ".join(state.errors) or None)
            detail = f": {film['error']}" if film["error"] else ""
            raise ApplicationError(f"Drop-cast run for {film['well']} ended {state.status}{detail}", non_retryable=True)
        self._cast_seconds.append((workflow.now() - t0).total_seconds())
        start = film["anneal_from"] or film["ended_at"]
        end = datetime.fromisoformat(start) + timedelta(seconds=film["anneal_s"])
        self._ends[film["well"]] = end
        film.update(status="annealing", anneal_from=start, anneal_ends_at=end.isoformat())

    async def _move_off(self, req: SynthesisRequest, film: dict) -> None:
        if not self._ot2_homed:
            await self._ot2_home()  # the OT-2 must be parked before the arm moves
        self._moving, self._stage = "dobot", "moving_film"
        late = (workflow.now() - self._ends[film["well"]]).total_seconds()
        film.update(status="moving", move_started_at=self._now(), late_s=max(0.0, late))
        await workflow.execute_activity(
            "dobot_transfer",
            TransferRequest(move=req.move, wells=[film["well"]], run_folder=f"{req.run_folder}_{film['well']}", sample_ids=[film["sample_id"]]),
            task_queue=DOBOT_QUEUE,
            result_type=TransferResult,
            start_to_close_timeout=PER_TRANSFER_TIMEOUT,
            heartbeat_timeout=HEARTBEAT_TIMEOUT,
            retry_policy=NO_RETRY,
            cancellation_type=ActivityCancellationType.WAIT_CANCELLATION_COMPLETED,
        )
        film.update(status="moved", moved_at=self._now())
        self._moving = None

    @workflow.run
    async def run(self, req: SynthesisRequest) -> dict:
        temps = list(req.batch_temperatures)
        seq = [f.batch for f in req.films]
        if not req.films or not temps or any(not 0 <= b < len(temps) for b in seq) or seq != sorted(seq):
            raise ApplicationError("films must be grouped by batch, in batch order", non_retryable=True)
        if len(req.anneal_seconds) != len(req.films):
            raise ApplicationError("anneal_seconds must have one entry per film", non_retryable=True)
        if req.move not in TRANSFER_MOVES:
            raise ApplicationError(f"unknown Dobot move {req.move!r}", non_retryable=True)
        self._films = [
            {"well": f.well, "film_id": f.film_id, "sample_id": f.sample_id, "tip_index": f.tip_index,
             "batch": f.batch, "temperature_c": temps[f.batch], "anneal_s": float(a), "status": "pending",
             "run_id": None, "started_at": None, "dropped_at": None, "anneal_from": None, "ended_at": None,
             "anneal_ends_at": None, "move_started_at": None, "moved_at": None, "late_s": None, "error": None}
            for f, a in zip(req.films, req.anneal_seconds)
        ]
        self._batches = [
            {"index": i, "temperature_c": t, "wells": [f.well for f in req.films if f.batch == i], "status": "pending", "confirmed_at": None}
            for i, t in enumerate(temps)
        ]
        try:
            # Park both robots before anything else: OT-2 first, then the arm.
            await self._ot2_home()
            await self._dobot_home()
            handle = await self._prepare_and_approve(req, "drop_cast", DROP_CAST_PROTOCOL, [])
            for batch in self._batches:
                films = [f for f in self._films if f["batch"] == batch["index"]]
                self._target_temperature = batch["temperature_c"]
                self._stage, self._temperature_ready = "set_temperature", False
                await workflow.wait_condition(lambda: self._temperature_ready)
                batch.update(status="casting", confirmed_at=self._now())
                queue = list(films)
                while True:
                    annealing = [f for f in films if f["status"] == "annealing"]
                    if not queue and not annealing:
                        break
                    now = workflow.now()
                    due = sorted((f for f in annealing if self._ends[f["well"]] <= now), key=lambda f: self._ends[f["well"]])
                    if due:
                        await self._move_off(req, due[0])
                        continue
                    next_end = min((self._ends[f["well"]] for f in annealing), default=None)
                    est = timedelta(seconds=max(self._cast_seconds, default=FIRST_CAST_ESTIMATE_SECONDS))
                    if queue and (next_end is None or now + est <= next_end):
                        self._next_due = None
                        await self._cast(handle, queue.pop(0))
                        continue
                    # Nothing to do until the next film finishes annealing.
                    self._stage, self._next_due = "annealing", next_end.isoformat()
                    await asyncio.sleep(max(0.0, (next_end - workflow.now()).total_seconds()))
                batch["status"] = "done"
            self._next_due = None
        except asyncio.CancelledError:
            self._stage = "stopping"
            if self._run_status == "starting" or (self._run_id and self._run_status not in TERMINAL_RUN_STATUSES):
                await workflow.execute_activity(
                    "ot2_stop_run",
                    "" if self._run_status == "starting" else self._run_id,
                    task_queue=OT2_QUEUE,
                    result_type=str,
                    start_to_close_timeout=POLL_TIMEOUT,
                    retry_policy=POLL_RETRY,
                )
                self._run_status = "stop-requested"
            self._settle("stopped")
            self._stage = "stopped"
            raise
        except Exception as exc:
            self._error = str(exc)
            if self._stage != "rejected":
                self._stage = "failed"
            self._settle("failed")
            raise
        self._stage, self._moving = "done", None
        return self.status()

    def _settle(self, how: str) -> None:
        """Final film/batch statuses after a stop or failure."""
        self._moving = None
        for f in self._films:
            if f["status"] == "pending":
                f["status"] = "not run"
            elif f["status"] == "casting":
                f["status"] = how
            elif f["status"] == "annealing":
                f["status"] = "left on hotplate"
            elif f["status"] == "moving":
                # On Stop the arm finishes the film it is carrying; on a
                # failure we don't know where the film ended up.
                f["status"] = "moved" if how == "stopped" else "check by hand"
        for b in self._batches:
            if b["status"] in ("pending", "casting"):
                b["status"] = "not run" if b["status"] == "pending" else how


# -- Dobot -----------------------------------------------------------------------


@workflow.defn
class TransferWorkflow:
    """Cancelling (the web app's Stop button) lets the film in the gripper
    finish its move, then ends as cancelled. Moves done before the stop are
    logged on disk."""

    @workflow.run
    async def run(self, req: TransferRequest) -> TransferResult:
        return await workflow.execute_activity(
            "dobot_transfer",
            req,
            task_queue=DOBOT_QUEUE,
            result_type=TransferResult,
            # Timed runs also wait for the last film to come due.
            start_to_close_timeout=PER_TRANSFER_TIMEOUT * max(len(req.wells), 1)
            + timedelta(seconds=max(req.due_seconds or [0])),
            heartbeat_timeout=HEARTBEAT_TIMEOUT,
            retry_policy=NO_RETRY,
            cancellation_type=ActivityCancellationType.WAIT_CANCELLATION_COMPLETED,
        )


DOBOT_ACTIONS = {
    "status": ("dobot_status", None, dict),
    "home": ("dobot_home", None, str),
    "clear_alarm": ("dobot_clear_alarm", None, str),
    "gripper_open": ("dobot_gripper", True, str),
    "gripper_close": ("dobot_gripper", False, str),
}


@workflow.defn
class DobotActionWorkflow:
    """One manual Dobot action: "status", "home", "clear_alarm",
    "gripper_open" or "gripper_close"."""

    @workflow.run
    async def run(self, action: str) -> dict:
        if action not in DOBOT_ACTIONS:
            raise ApplicationError(f"unknown Dobot action {action!r}", non_retryable=True)
        name, arg, result_type = DOBOT_ACTIONS[action]
        args = [] if arg is None else [arg]
        result = await workflow.execute_activity(
            name,
            args=args,
            task_queue=DOBOT_QUEUE,
            result_type=result_type,
            start_to_close_timeout=timedelta(minutes=2),
            retry_policy=NO_RETRY,
        )
        return {"action": action, "result": result}


ALL_WORKFLOWS = [
    PLScanWorkflow,
    CaptureBackgroundWorkflow,
    ParkGantryWorkflow,
    OT2BatchWorkflow,
    OT2ActionWorkflow,
    FilmSynthesisWorkflow,
    TransferWorkflow,
    DobotActionWorkflow,
]
