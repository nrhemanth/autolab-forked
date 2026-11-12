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
from datetime import timedelta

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
        self._error: str | None = None

    @workflow.signal
    def approve(self, approved: bool) -> None:
        if self._stage == "awaiting_approval":
            self._approval = approved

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
        self._films = [
            {"well": f.well, "film_id": f.film_id, "sample_id": f.sample_id, "tip_index": f.tip_index,
             "status": "pending", "run_id": None, "started_at": None, "dropped_at": None, "ended_at": None, "error": None}
            for f in (req.films if req.drop_cast else [])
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
        for i, film in enumerate(self._films):
            if i > 0 and req.pause_between_films:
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
            start_to_close_timeout=PER_TRANSFER_TIMEOUT * max(len(req.wells), 1),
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
    TransferWorkflow,
    DobotActionWorkflow,
]
