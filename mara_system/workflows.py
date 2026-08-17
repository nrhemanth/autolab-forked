"""Workflows.

No MaraClient/pyserial/socket/stdin/print/datetime.now() in this module --
workflow code must stay deterministic and replayable. All real I/O lives in
activities.py / mara_system/ot2/activities.py; activities are invoked by
name string so this module's imports stay limited to shared DTOs and the
SDK itself.

Four independent entry points:
  - MaraRunWorkflow -> FilmWorkflow: the fully-simulated (or, with `live`
    workers, real Dobot/Tsuru but stubbed OT2) demo path from the first
    pass at this system. Every stage -- including synthesis -- is a
    per-well activity call.
  - MaraBatchWorkflow -> PickupWorkflow: the real pipeline. OT2 synthesizes
    the whole plate in one continuous run (not a per-well activity call);
    MaraBatchWorkflow polls that run's TIMER_START markers and, as each
    sample's anneal timer fires, spawns a PickupWorkflow child to transfer
    + characterize just that well.
  - TwoStepSynthesisWorkflow -> TwoStepFilmWorkflow: a second real pipeline
    where annealing happens off the OT2 deck. OT2 dropcasts the whole plate
    same as MaraBatchWorkflow, but instead of annealing in place, every film
    is moved to a separate external heater immediately after (longest
    anneal_min first), anneals there, then moves back to the internal
    hotplate to wait once its own anneal is done -- the characterization-
    plate transfer isn't automated yet, so a human moves it there by hand
    and signals the child workflow once done. PL characterization runs per
    well as each is ready; once every well's PL read is done, the parent
    waits for a human to turn the light on before running the real camera
    sweep.
  - ManualRunWorkflow -> ManualFilmWorkflow: no robot activities at all --
    a human does synthesis, transfer, PL characterization, and camera
    characterization entirely by hand, and advances each well's workflow
    via signals (mark_synthesized/mark_pl_characterized/
    mark_camera_characterized) so status/dashboard queries still show
    per-well progress next to the automated runs.

SmokeTestWorkflow is a fourth, standalone entry point (no children): a
quick real-hardware sanity check wired straight to robot_protocols/tests/ -- plays
mara_ot2_test.py, then dobot_test.py's inline->external transfer, then
tsuru_test.py's park sequence, once each.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ApplicationError

with workflow.unsafe.imports_passed_through():
    from mara_system.models import FilmState, FilmStatus, HeaterResult, StageResult, all_wells
    from mara_system.ot2.shared import (
        BatchRunInput,
        ListMarkersInput,
        MarkerPage,
        PreflightHandle,
        RunHandle,
        RunStatusInput,
        SampleRow,
        SmokeTestInput,
        SmokeTestResult,
        StartRunInput,
    )
    from mara_system.ot2.timers import parse_timestamp

# Each robot gets its own task queue. A worker listening on that queue with
# max_concurrent_activities=1 serializes calls to that physical device,
# while different films still progress through other robots concurrently.
OT2_QUEUE = "mara-ot2"
DOBOT_QUEUE = "mara-dobot"
TSURU_QUEUE = "mara-tsuru"
HEATER_QUEUE = "mara-heater"

ACTIVITY_TIMEOUT = timedelta(minutes=10)
TERMINAL_RUN_STATUSES = {"stopped", "failed", "succeeded"}
# PickupWorkflow only: real film needs to settle on the characterization
# plate before its PL read is meaningful. Not applied to FilmWorkflow's
# simulated demo timing -- that path stays fast (seconds) as a quick sanity
# check of the Temporal wiring, not a physical-timing simulation.
POST_TRANSFER_CHARACTERIZE_DELAY = timedelta(minutes=10)
# Longer than hotplate/activities.py's own internal TEMPERATURE_TIMEOUT_SECONDS
# (20 min) so that activity's own clear TimeoutError message is what
# surfaces on a stuck heater, not a generic Temporal activity timeout.
HEATER_ACTIVATE_TIMEOUT = timedelta(minutes=25)


async def _transfer_and_characterize(
    well: str, state: FilmState, *, post_transfer_delay: timedelta = timedelta(), sample_id: str | None = None
) -> None:
    """Shared by FilmWorkflow (after its own synthesize stage) and
    PickupWorkflow (whose synthesis already happened as part of the real
    OT2 run) -- everything from "pick up the film" onward is identical.
    sample_id is optional and purely for naming characterize_film's saved
    spectrum files ("{well}-{sample_id}.csv"/".txt") -- FilmWorkflow's
    simulated demo wells have no real sample_id, so it stays None there."""
    state.status = FilmStatus.TRANSFERRING
    transfer: StageResult = await workflow.execute_activity(
        "transfer_film",
        well,
        task_queue=DOBOT_QUEUE,
        result_type=StageResult,
        start_to_close_timeout=ACTIVITY_TIMEOUT,
    )
    state.timings.transfer_start = transfer.start_time
    state.timings.transfer_end = transfer.end_time

    if post_transfer_delay:
        await asyncio.sleep(post_transfer_delay.total_seconds())

    state.status = FilmStatus.CHARACTERIZING
    char: StageResult = await workflow.execute_activity(
        "characterize_film",
        args=[well, sample_id],
        task_queue=TSURU_QUEUE,
        result_type=StageResult,
        start_to_close_timeout=ACTIVITY_TIMEOUT,
    )
    state.timings.characterize_start = char.start_time
    state.timings.characterize_end = char.end_time
    state.peak_wavelength_nm = char.peak_wavelength_nm
    state.peak_intensity = char.peak_intensity
    state.spectrum_path = char.spectrum_path

    state.status = FilmStatus.DONE


@workflow.defn
class FilmWorkflow:
    def __init__(self) -> None:
        self._state: FilmState | None = None

    @workflow.run
    async def run(self, well: str) -> FilmState:
        state = FilmState(well=well)
        self._state = state

        state.status = FilmStatus.SYNTHESIZING
        synth: StageResult = await workflow.execute_activity(
            "synthesize_film",
            well,
            task_queue=OT2_QUEUE,
            result_type=StageResult,
            start_to_close_timeout=ACTIVITY_TIMEOUT,
        )
        state.timings.synthesize_start = synth.start_time
        state.timings.synthesize_end = synth.end_time

        await _transfer_and_characterize(well, state)
        return state

    @workflow.query
    def status(self) -> FilmState:
        return self._state


@workflow.defn
class MaraRunWorkflow:
    """Orchestrates one full simulated/demo batch: one FilmWorkflow child per well."""

    @workflow.run
    async def run(self, wells: list[str] | None = None) -> list[FilmState]:
        wells = wells or all_wells()
        run_id = workflow.info().workflow_id
        orchestration_queue = workflow.info().task_queue

        handles = []
        for well in wells:
            handle = await workflow.start_child_workflow(
                FilmWorkflow.run,
                well,
                id=f"film-{well}-{run_id}",
                task_queue=orchestration_queue,
            )
            handles.append(handle)

        return list(await asyncio.gather(*handles))


@workflow.defn
class PickupWorkflow:
    """One film that's already synthesized (by the real OT2 run) and is now
    ready for pickup: transfer off the film plate, then characterize.
    sample_id is optional and purely for naming characterize_film's saved
    spectrum files -- see _transfer_and_characterize's docstring."""

    def __init__(self) -> None:
        self._state: FilmState | None = None

    @workflow.run
    async def run(self, well: str, sample_id: str | None = None) -> FilmState:
        state = FilmState(well=well)
        self._state = state
        await _transfer_and_characterize(
            well, state, post_transfer_delay=POST_TRANSFER_CHARACTERIZE_DELAY, sample_id=sample_id
        )
        return state

    @workflow.query
    def status(self) -> FilmState:
        return self._state


@workflow.defn
class MaraBatchWorkflow:
    """Real end-to-end batch: activate the hotplate + wait for it to reach
    temperature, upload + preflight-confirm + play the real OT2 protocol,
    poll its run for TIMER_START markers, and for each sample's anneal timer
    as it fires, spawn a PickupWorkflow child to transfer + characterize
    that well. Ported/adapted from the real Mara repo's FilmAnnealWorkflow
    -- same polling shape and heater-first ordering (the reference
    implementation only sets the setpoint and starts heating, fire-and-
    forget, before moving on; this one also waits for the plate to actually
    reach temperature first -- see hotplate/activities.py's activate_heater)
    -- and notify_pickup_activity's print/beep stub replaced with a real
    transfer+characterize child workflow, exactly as that stub's own
    docstring anticipated.

    The deck-confirm gate is a workflow-level pause (wait_condition on
    approve_run), not a blocking terminal prompt: after the deck photo is
    saved, the workflow waits for a human to send the approve_run signal --
    from Temporal's own Web UI/CLI, or a dashboard built on top of it -- so
    approval doesn't require a terminal attached to the worker process.
    """

    def __init__(self) -> None:
        self._preflight: PreflightHandle | None = None
        self._approval: bool | None = None
        self._samples: list[SampleRow] = []
        # sample_id -> the TIMER_START marker's fired_at once seen. Lets a
        # dashboard distinguish "anneal timer hasn't started" from "counting
        # down" from "picked up" (once a PickupWorkflow child exists) for a
        # sample that has no query of its own before its child workflow
        # starts -- see the samples() query below.
        self._marker_fired_at: dict[str, str] = {}
        # None if this batch's BatchRunInput.heater_celsius was None --
        # heater activation is skipped entirely in that case (see run()).
        self._heater_target: float | None = None
        self._heater_result: HeaterResult | None = None

    @workflow.signal
    def approve_run(self, approved: bool) -> None:
        self._approval = approved

    @workflow.query
    def status(self) -> dict:
        if self._heater_target is not None and self._heater_result is None:
            return {"stage": "heating", "heater_celsius": self._heater_target}
        if self._preflight is None:
            return {"stage": "uploading"}
        if self._approval is None:
            return {"stage": "awaiting_approval", "image_path": self._preflight.image_path}
        return {"stage": "running"}

    @workflow.query
    def samples(self) -> list[dict]:
        """Per-sample_id tracking info: which well it's assigned to (its
        plate position, film_id -- not the same as sample_id, see
        SampleRow) and when its anneal timer started, if it has. A
        PickupWorkflow child's own status() (queried separately, by well --
        see dashboard.py) has the rest once transfer/characterize begins."""
        return [
            {
                "sample_id": s.sample_id,
                "well": all_wells()[s.film_id - 1],
                "anneal_min": s.anneal_min,
                "fired_at": self._marker_fired_at.get(s.sample_id),
            }
            for s in self._samples
        ]

    @workflow.run
    async def run(self, input: BatchRunInput) -> list[FilmState]:
        self._samples = input.samples

        if input.heater_celsius is not None:
            self._heater_target = input.heater_celsius
            self._heater_result = await workflow.execute_activity(
                "activate_heater",
                input.heater_celsius,
                task_queue=HEATER_QUEUE,
                result_type=HeaterResult,
                start_to_close_timeout=HEATER_ACTIVATE_TIMEOUT,
            )

        self._preflight = await workflow.execute_activity(
            "upload_and_snap_preflight",
            input,
            task_queue=OT2_QUEUE,
            result_type=PreflightHandle,
            start_to_close_timeout=timedelta(minutes=5),
            retry_policy=RetryPolicy(maximum_attempts=1),
        )

        await workflow.wait_condition(lambda: self._approval is not None)
        if not self._approval:
            raise ApplicationError("preflight not confirmed; aborting run", non_retryable=True)

        run_handle: RunHandle = await workflow.execute_activity(
            "start_confirmed_run",
            StartRunInput(
                robot_url=input.robot_url,
                protocol_id=self._preflight.protocol_id,
                batch_csv_file_id=self._preflight.batch_csv_file_id,
            ),
            task_queue=OT2_QUEUE,
            result_type=RunHandle,
            start_to_close_timeout=timedelta(minutes=30),
            retry_policy=RetryPolicy(maximum_attempts=1),
        )

        anneal_by_sample = {s.sample_id: s.anneal_min for s in input.samples}
        # sample_id -> its assigned well, from each sample's film_id (plate
        # position, 1-16 -- see mara_ot2.py's set_film_plate_16). NOT
        # int(sample_id): the real mara_ot2.py batch CSV's sample_id is an
        # opaque id like "FUXIIW", not a position -- film_id is what's
        # actually positional, sourced from the CSV's film_num column (see
        # ot2/timers.py::build_sample_rows).
        well_by_sample = {s.sample_id: all_wells()[s.film_id - 1] for s in input.samples}
        seen: set[str] = set()
        pending: list[asyncio.Task] = []
        results: dict[str, FilmState] = {}
        cursor = 0
        run_terminal = False

        async def handle_sample(sample_id: str, fired_at: str, anneal_min: float) -> None:
            fire_at = parse_timestamp(fired_at) + timedelta(minutes=anneal_min)
            delay = (fire_at - workflow.now()).total_seconds()
            if delay > 0:
                await asyncio.sleep(delay)

            well = well_by_sample[sample_id]
            handle = await workflow.start_child_workflow(
                PickupWorkflow.run,
                args=[well, sample_id],
                id=f"pickup-{well}-{workflow.info().workflow_id}",
                task_queue=workflow.info().task_queue,
            )
            results[well] = await handle

        while not run_terminal or len(seen) < len(anneal_by_sample):
            page: MarkerPage = await workflow.execute_activity(
                "list_new_markers",
                ListMarkersInput(robot_url=input.robot_url, run_id=run_handle.run_id, cursor=cursor),
                task_queue=OT2_QUEUE,
                result_type=MarkerPage,
                start_to_close_timeout=timedelta(seconds=15),
                retry_policy=RetryPolicy(maximum_attempts=10),
            )
            cursor = page.next_cursor
            for marker in page.markers:
                if marker.sample_id in seen:
                    continue
                if marker.sample_id not in anneal_by_sample:
                    workflow.logger.warning(f"TIMER_START for unknown sample {marker.sample_id!r}, skipping")
                    seen.add(marker.sample_id)
                    continue
                seen.add(marker.sample_id)
                self._marker_fired_at[marker.sample_id] = marker.fired_at
                pending.append(
                    asyncio.create_task(
                        handle_sample(marker.sample_id, marker.fired_at, anneal_by_sample[marker.sample_id])
                    )
                )

            if not run_terminal:
                status: str = await workflow.execute_activity(
                    "get_run_status",
                    RunStatusInput(robot_url=input.robot_url, run_id=run_handle.run_id),
                    task_queue=OT2_QUEUE,
                    result_type=str,
                    start_to_close_timeout=timedelta(seconds=15),
                    retry_policy=RetryPolicy(maximum_attempts=10),
                )
                run_terminal = status in TERMINAL_RUN_STATUSES

            await asyncio.sleep(input.poll_interval_seconds)

        if pending:
            await asyncio.gather(*pending)
        return list(results.values())


@workflow.defn
class TwoStepFilmWorkflow:
    """One film in the two-step synthesis pipeline (see
    TwoStepSynthesisWorkflow's docstring for the full sequence). The parent
    has already dropcast this well and moved it to the external heater by
    the time this child starts -- ext_transfer is that Dobot leg's own
    StageResult, passed in so the timing is visible from the moment this
    child's status is first queryable, not just once the child gets around
    to recording it itself.

    Anneals on the external heater for anneal_min minutes (timed from
    ext_transfer.end_time, not from when this child happens to start), moves
    back to the internal hotplate, waits for a human to signal
    mark_moved_to_characterization once they've moved the film onto the
    characterization plate by hand (that leg isn't automated yet), then runs
    the real PL characterize_film activity. Stops there at
    FilmStatus.AWAITING_CAMERA -- the batch-level camera sweep (gated on a
    human turning the light on, once every well's PL read is done) is
    TwoStepSynthesisWorkflow's job, not this workflow's, since it happens
    once for the whole batch rather than per well.
    """

    def __init__(self) -> None:
        self._state: FilmState | None = None
        self._moved_to_characterization = False

    @workflow.signal
    def mark_moved_to_characterization(self) -> None:
        """A human sends this once they've physically moved the film from
        the internal hotplate onto the characterization plate by hand.
        Idempotent, same as ManualFilmWorkflow's mark_* signals -- a resend
        shouldn't restart the wait."""
        self._moved_to_characterization = True

    @workflow.run
    async def run(
        self, well: str, anneal_min: float, ext_transfer: StageResult, sample_id: str | None = None
    ) -> FilmState:
        state = FilmState(well=well)
        self._state = state
        state.timings.ext_heater_transfer_start = ext_transfer.start_time
        state.timings.ext_heater_transfer_end = ext_transfer.end_time

        state.status = FilmStatus.ANNEALING_EXTERNAL
        anneal_start = parse_timestamp(ext_transfer.end_time)
        state.timings.anneal_start = anneal_start.isoformat()
        deadline = anneal_start + timedelta(minutes=anneal_min)
        delay = (deadline - workflow.now()).total_seconds()
        if delay > 0:
            await asyncio.sleep(delay)
        state.timings.anneal_end = workflow.now().isoformat()

        state.status = FilmStatus.TRANSFERRING
        # maximum_attempts=1, like MaraBatchWorkflow's OT2 upload/play
        # activities: an auto-retry of a physical robot transfer that failed
        # partway through risks re-parking the gantry and re-attempting a
        # move against an arm that may already be in an unknown state --
        # better to fail once and surface it to a human than retry blind.
        internal_transfer: StageResult = await workflow.execute_activity(
            "transfer_from_external_heater",
            well,
            task_queue=DOBOT_QUEUE,
            result_type=StageResult,
            start_to_close_timeout=ACTIVITY_TIMEOUT,
            retry_policy=RetryPolicy(maximum_attempts=1),
        )
        state.timings.internal_transfer_start = internal_transfer.start_time
        state.timings.internal_transfer_end = internal_transfer.end_time

        state.status = FilmStatus.AWAITING_CHARACTERIZATION_TRANSFER
        await workflow.wait_condition(lambda: self._moved_to_characterization)
        state.timings.characterization_transfer_at = workflow.now().isoformat()

        state.status = FilmStatus.CHARACTERIZING
        char: StageResult = await workflow.execute_activity(
            "characterize_film",
            args=[well, sample_id],
            task_queue=TSURU_QUEUE,
            result_type=StageResult,
            start_to_close_timeout=ACTIVITY_TIMEOUT,
        )
        state.timings.characterize_start = char.start_time
        state.timings.characterize_end = char.end_time
        state.peak_wavelength_nm = char.peak_wavelength_nm
        state.peak_intensity = char.peak_intensity
        state.spectrum_path = char.spectrum_path

        state.status = FilmStatus.AWAITING_CAMERA
        return state

    @workflow.query
    def status(self) -> FilmState:
        return self._state


@workflow.defn
class TwoStepSynthesisWorkflow:
    """Real end-to-end batch using the two-step synthesis process: dropcast
    the whole plate on the OT2 (same upload/preflight/approve/play gate as
    MaraBatchWorkflow), then -- instead of annealing in place on the deck --
    move every film to a separate external heater immediately after the
    dropcast run finishes, longest anneal_min first. Moving longest-anneal
    films first isn't just a nicety: the Dobot can only move one film at a
    time (DOBOT_QUEUE has max_concurrent_activities=1), so without this
    ordering the last film transferred would also be the last to start
    annealing on top of already having the longest anneal -- this ordering
    keeps every film's anneal finishing closer together instead of
    compounding the two delays. The loop below -- not the queue -- is what
    guarantees the order, since it awaits each transfer_to_external_heater
    call before moving to the next well.

    Each film's own TwoStepFilmWorkflow child takes it from there: anneal on
    the external heater, move back to the internal hotplate once done (the
    characterization-plate transfer isn't automated yet), wait for a human
    to move it there by hand and signal, then PL-characterize. Once every
    well's PL read is done, this workflow waits for a human to physically
    turn the light on and send confirm_lights_on, then runs the real
    camera_capture activity once per well (not the camera_captures sweep --
    that would lose each well's own sample_id in the saved filename, and
    this workflow already knows each well's real sample_id from the batch
    CSV, unlike the dashboard's ad hoc multi-well picker that activity was
    built for).

    The external heater's own temperature isn't Temporal-controlled -- no
    live driver exists for it yet in this codebase, unlike the internal IKA
    hotplate's activate_heater; it's assumed to already be at anneal
    temperature by the time any film is transferred to it. Physically, the
    external heater is the same "{well}_external" Dobot position
    transfer_film already uses (see
    dobot/dobot.py::DobotTransfer.transfer_to_external_heater's docstring),
    not a separate waypoint. Same deck-confirm gate and single-attempt
    retry policy on the upload/play activities as MaraBatchWorkflow, for the
    same reasons.
    """

    def __init__(self) -> None:
        self._preflight: PreflightHandle | None = None
        self._approval: bool | None = None
        self._samples: list[SampleRow] = []
        self._heater_target: float | None = None
        self._heater_result: HeaterResult | None = None
        self._run_status: str | None = None
        # well -> its transfer_to_external_heater StageResult, filled in as
        # the parent works through wells longest-anneal-first -- lets a
        # dashboard see that leg's progress before any TwoStepFilmWorkflow
        # child (which only starts, and becomes queryable, once its own
        # transfer is done) exists.
        self._ext_transferred: dict[str, StageResult] = {}
        self._pl_done: list[FilmState] = []
        self._lights_on = False
        self._done = False

    @workflow.signal
    def approve_run(self, approved: bool) -> None:
        self._approval = approved

    @workflow.signal
    def confirm_lights_on(self) -> None:
        """A human sends this once they've physically turned the light on
        for the batch-level camera sweep -- see the class docstring."""
        self._lights_on = True

    @workflow.query
    def status(self) -> dict:
        if self._heater_target is not None and self._heater_result is None:
            return {"stage": "heating", "heater_celsius": self._heater_target}
        if self._preflight is None:
            return {"stage": "uploading"}
        if self._approval is None:
            return {"stage": "awaiting_approval", "image_path": self._preflight.image_path}
        if self._run_status is None or self._run_status not in TERMINAL_RUN_STATUSES:
            return {"stage": "dropcasting", "run_status": self._run_status}
        if len(self._ext_transferred) < len(self._samples):
            return {
                "stage": "transferring_to_external_heater",
                "transferred": len(self._ext_transferred),
                "total": len(self._samples),
            }
        if len(self._pl_done) < len(self._samples):
            return {"stage": "annealing_and_characterizing", "pl_done": len(self._pl_done), "total": len(self._samples)}
        if not self._lights_on:
            return {"stage": "awaiting_lights"}
        if not self._done:
            return {"stage": "capturing_camera"}
        return {"stage": "done"}

    @workflow.query
    def samples(self) -> list[dict]:
        """Per-sample_id tracking info, same shape as MaraBatchWorkflow.samples
        -- which well it's assigned to and, once transferred, when its
        external-heater transfer finished (its own TwoStepFilmWorkflow
        child's status() has the rest from there)."""
        return [
            {
                "sample_id": s.sample_id,
                "well": (well := all_wells()[s.film_id - 1]),
                "anneal_min": s.anneal_min,
                "ext_transfer_end": (
                    self._ext_transferred[well].end_time if well in self._ext_transferred else None
                ),
            }
            for s in self._samples
        ]

    @workflow.run
    async def run(self, input: BatchRunInput) -> list[FilmState]:
        self._samples = input.samples

        if input.heater_celsius is not None:
            self._heater_target = input.heater_celsius
            self._heater_result = await workflow.execute_activity(
                "activate_heater",
                input.heater_celsius,
                task_queue=HEATER_QUEUE,
                result_type=HeaterResult,
                start_to_close_timeout=HEATER_ACTIVATE_TIMEOUT,
            )

        self._preflight = await workflow.execute_activity(
            "upload_and_snap_preflight",
            input,
            task_queue=OT2_QUEUE,
            result_type=PreflightHandle,
            start_to_close_timeout=timedelta(minutes=5),
            retry_policy=RetryPolicy(maximum_attempts=1),
        )

        await workflow.wait_condition(lambda: self._approval is not None)
        if not self._approval:
            raise ApplicationError("preflight not confirmed; aborting run", non_retryable=True)

        run_handle: RunHandle = await workflow.execute_activity(
            "start_confirmed_run",
            StartRunInput(
                robot_url=input.robot_url,
                protocol_id=self._preflight.protocol_id,
                batch_csv_file_id=self._preflight.batch_csv_file_id,
            ),
            task_queue=OT2_QUEUE,
            result_type=RunHandle,
            start_to_close_timeout=timedelta(minutes=30),
            retry_policy=RetryPolicy(maximum_attempts=1),
        )

        # No TIMER_START marker polling here, unlike MaraBatchWorkflow --
        # annealing no longer happens on the OT2 deck under its own timer,
        # so all this workflow needs from the OT2 run is "dropcast finished
        # for the whole plate", i.e. the run reaching a terminal status.
        self._run_status = "unknown"
        while self._run_status not in TERMINAL_RUN_STATUSES:
            await asyncio.sleep(input.poll_interval_seconds)
            self._run_status = await workflow.execute_activity(
                "get_run_status",
                RunStatusInput(robot_url=input.robot_url, run_id=run_handle.run_id),
                task_queue=OT2_QUEUE,
                result_type=str,
                start_to_close_timeout=timedelta(seconds=15),
                retry_policy=RetryPolicy(maximum_attempts=10),
            )

        ordered = sorted(self._samples, key=lambda s: s.anneal_min, reverse=True)
        child_handles = []
        for sample in ordered:
            well = all_wells()[sample.film_id - 1]
            # maximum_attempts=1 -- same reasoning as transfer_from_external_heater
            # in TwoStepFilmWorkflow.run(), see its comment.
            ext_transfer: StageResult = await workflow.execute_activity(
                "transfer_to_external_heater",
                well,
                task_queue=DOBOT_QUEUE,
                result_type=StageResult,
                start_to_close_timeout=ACTIVITY_TIMEOUT,
                retry_policy=RetryPolicy(maximum_attempts=1),
            )
            self._ext_transferred[well] = ext_transfer
            handle = await workflow.start_child_workflow(
                TwoStepFilmWorkflow.run,
                args=[well, sample.anneal_min, ext_transfer, sample.sample_id],
                id=f"twostep-{well}-{workflow.info().workflow_id}",
                task_queue=workflow.info().task_queue,
            )
            child_handles.append(handle)

        results: list[FilmState] = list(await asyncio.gather(*child_handles))
        self._pl_done = results

        await workflow.wait_condition(lambda: self._lights_on)

        sample_id_by_well = {all_wells()[s.film_id - 1]: s.sample_id for s in self._samples}
        for state in results:
            camera: StageResult = await workflow.execute_activity(
                "camera_capture",
                args=[state.well, sample_id_by_well.get(state.well)],
                task_queue=TSURU_QUEUE,
                result_type=StageResult,
                start_to_close_timeout=ACTIVITY_TIMEOUT,
            )
            state.timings.camera_start = camera.start_time
            state.timings.camera_end = camera.end_time
            state.camera_image_path = camera.image_path
            state.status = FilmStatus.DONE

        self._done = True
        return results


@workflow.defn
class OT2ActivateWorkflow:
    """Runs just the OT2 half of MaraBatchWorkflow: upload the given
    protocol + CSV, wait for a human to approve the deck photo, play the
    run, then poll until it reaches a terminal status -- tracking each
    sample's TIMER_START marker along the way so a dashboard can show
    per-sample drop status ("dropped" once the OT2 has synthesized/released
    that film onto the plate). Unlike MaraBatchWorkflow, that's as far as
    the tracking goes: no anneal countdown and no PickupWorkflow children --
    for manually activating a protocol without committing to tracking the
    whole pickup pipeline. Same deck-confirm gate and single-attempt retry
    policy on the upload/play activities as MaraBatchWorkflow, for the same
    reasons."""

    def __init__(self) -> None:
        self._preflight: PreflightHandle | None = None
        self._approval: bool | None = None
        self._run_status: str | None = None
        self._samples: list[SampleRow] = []
        # sample_id -> the TIMER_START marker's fired_at once seen -- same
        # shape as MaraBatchWorkflow._marker_fired_at, just without the
        # anneal-countdown/PickupWorkflow-spawning that dict also drives there.
        self._marker_fired_at: dict[str, str] = {}

    @workflow.signal
    def approve_run(self, approved: bool) -> None:
        self._approval = approved

    @workflow.query
    def status(self) -> dict:
        if self._preflight is None:
            return {"stage": "uploading"}
        if self._approval is None:
            return {"stage": "awaiting_approval", "image_path": self._preflight.image_path}
        if self._run_status is None or self._run_status not in TERMINAL_RUN_STATUSES:
            return {"stage": "running", "run_status": self._run_status}
        return {"stage": "done", "run_status": self._run_status}

    @workflow.query
    def samples(self) -> list[dict]:
        """Per-sample_id drop status: which well it's assigned to (see
        MaraBatchWorkflow.samples for the film_id -> well mapping), whether
        its TIMER_START marker has fired yet, and -- once it has -- when its
        anneal window ends (fired_at + anneal_min) so a human knows when to
        physically pick that film up. This workflow still doesn't spawn a
        PickupWorkflow to act on that timing itself; pickup_at is exposed
        for display only."""
        return [
            {
                "sample_id": s.sample_id,
                "well": all_wells()[s.film_id - 1],
                "dropped": s.sample_id in self._marker_fired_at,
                "fired_at": self._marker_fired_at.get(s.sample_id),
                "pickup_at": (
                    (parse_timestamp(fired_at) + timedelta(minutes=s.anneal_min)).isoformat()
                    if (fired_at := self._marker_fired_at.get(s.sample_id)) is not None
                    else None
                ),
            }
            for s in self._samples
        ]

    @workflow.run
    async def run(self, input: BatchRunInput) -> str:
        self._samples = input.samples

        self._preflight = await workflow.execute_activity(
            "upload_and_snap_preflight",
            input,
            task_queue=OT2_QUEUE,
            result_type=PreflightHandle,
            start_to_close_timeout=timedelta(minutes=5),
            retry_policy=RetryPolicy(maximum_attempts=1),
        )

        await workflow.wait_condition(lambda: self._approval is not None)
        if not self._approval:
            raise ApplicationError("preflight not confirmed; aborting activation", non_retryable=True)

        run_handle: RunHandle = await workflow.execute_activity(
            "start_confirmed_run",
            StartRunInput(
                robot_url=input.robot_url,
                protocol_id=self._preflight.protocol_id,
                batch_csv_file_id=self._preflight.batch_csv_file_id,
            ),
            task_queue=OT2_QUEUE,
            result_type=RunHandle,
            start_to_close_timeout=timedelta(minutes=30),
            retry_policy=RetryPolicy(maximum_attempts=1),
        )

        cursor = 0

        async def poll_markers() -> None:
            nonlocal cursor
            page: MarkerPage = await workflow.execute_activity(
                "list_new_markers",
                ListMarkersInput(robot_url=input.robot_url, run_id=run_handle.run_id, cursor=cursor),
                task_queue=OT2_QUEUE,
                result_type=MarkerPage,
                start_to_close_timeout=timedelta(seconds=15),
                retry_policy=RetryPolicy(maximum_attempts=10),
            )
            cursor = page.next_cursor
            for marker in page.markers:
                self._marker_fired_at.setdefault(marker.sample_id, marker.fired_at)

        self._run_status = "unknown"
        while self._run_status not in TERMINAL_RUN_STATUSES:
            await poll_markers()
            self._run_status = await workflow.execute_activity(
                "get_run_status",
                RunStatusInput(robot_url=input.robot_url, run_id=run_handle.run_id),
                task_queue=OT2_QUEUE,
                result_type=str,
                start_to_close_timeout=timedelta(seconds=15),
                retry_policy=RetryPolicy(maximum_attempts=10),
            )
            if self._run_status not in TERMINAL_RUN_STATUSES:
                await asyncio.sleep(input.poll_interval_seconds)

        # One last poll to catch any marker whose command resolved between
        # the second-to-last check and the run going terminal.
        await poll_markers()
        return self._run_status


@workflow.defn
class HeaterActivateWorkflow:
    """One-shot manual IKA hotplate activation, triggered directly from the
    dashboard: sets the setpoint, starts heating, and waits until the plate
    reaches that temperature (see hotplate/activities.py's activate_heater).
    Independent of any batch run -- e.g. for preheating the plate before
    starting one, or general standalone heater control/testing."""

    @workflow.run
    async def run(self, celsius: float) -> HeaterResult:
        return await workflow.execute_activity(
            "activate_heater",
            celsius,
            task_queue=HEATER_QUEUE,
            result_type=HeaterResult,
            start_to_close_timeout=HEATER_ACTIVATE_TIMEOUT,
        )


@workflow.defn
class TransferFilmWorkflow:
    """One-shot manual Dobot transfer of a single well, triggered directly
    from the dashboard -- not part of FilmWorkflow/PickupWorkflow's
    synthesize-then-transfer-then-characterize sequence."""

    @workflow.run
    async def run(self, well: str) -> StageResult:
        return await workflow.execute_activity(
            "transfer_film",
            well,
            task_queue=DOBOT_QUEUE,
            result_type=StageResult,
            start_to_close_timeout=ACTIVITY_TIMEOUT,
        )


@workflow.defn
class TransferToExternalHeaterWorkflow:
    """One-shot manual Dobot transfer of a single well from the OT2 deck to
    the external heater, triggered directly from the dashboard -- e.g. to
    resume a TwoStepSynthesisWorkflow run whose parent workflow died after
    the dropcast finished, without re-running the OT2 upload/preflight/play
    sequence. Not part of TwoStepSynthesisWorkflow/TwoStepFilmWorkflow's own
    sequence (which calls transfer_to_external_heater directly) -- same
    rationale as TransferFilmWorkflow."""

    @workflow.run
    async def run(self, well: str) -> StageResult:
        return await workflow.execute_activity(
            "transfer_to_external_heater",
            well,
            task_queue=DOBOT_QUEUE,
            result_type=StageResult,
            start_to_close_timeout=ACTIVITY_TIMEOUT,
        )


@workflow.defn
class TransferFromExternalHeaterWorkflow:
    """One-shot manual Dobot transfer of a single well from the external
    heater back to the internal hotplate, triggered directly from the
    dashboard -- the reverse leg's own escape hatch, same rationale as
    TransferToExternalHeaterWorkflow."""

    @workflow.run
    async def run(self, well: str) -> StageResult:
        return await workflow.execute_activity(
            "transfer_from_external_heater",
            well,
            task_queue=DOBOT_QUEUE,
            result_type=StageResult,
            start_to_close_timeout=ACTIVITY_TIMEOUT,
        )


@workflow.defn
class TransferAllToExternalHeaterWorkflow:
    """Dobot transfer of every given well (deck -> external heater), one at
    a time in order -- triggered from the dashboard's "Test all: inline ->
    external" button, for exercising every well's waypoints/motion across
    the whole grid before trusting a real batch run. Each well gets its own
    independent transfer_to_external_heater activity call, looped rather
    than chained well-to-well -- an unhandled activity failure on any well
    stops the workflow (and the loop) immediately rather than plowing
    through the remaining wells, so a real collision doesn't compound."""

    @workflow.run
    async def run(self, wells: list[str]) -> list[StageResult]:
        results: list[StageResult] = []
        for well in wells:
            result = await workflow.execute_activity(
                "transfer_to_external_heater",
                well,
                task_queue=DOBOT_QUEUE,
                result_type=StageResult,
                start_to_close_timeout=ACTIVITY_TIMEOUT,
            )
            results.append(result)
        return results


@workflow.defn
class TransferAllFromExternalHeaterWorkflow:
    """Reverse leg's own version of TransferAllToExternalHeaterWorkflow,
    same rationale -- one transfer_from_external_heater activity call per
    well, looped, stopping immediately on the first failure."""

    @workflow.run
    async def run(self, wells: list[str]) -> list[StageResult]:
        results: list[StageResult] = []
        for well in wells:
            result = await workflow.execute_activity(
                "transfer_from_external_heater",
                well,
                task_queue=DOBOT_QUEUE,
                result_type=StageResult,
                start_to_close_timeout=ACTIVITY_TIMEOUT,
            )
            results.append(result)
        return results


@workflow.defn
class CharacterizeFilmWorkflow:
    """One-shot manual Tsuru/Ocean HDX PL characterization of a single well.
    sample_id is optional and purely for naming the saved spectrum file
    ("{well}-{sample_id}.csv"/".txt" instead of just "{well}.csv"/".txt") --
    see CameraCaptureWorkflow's own docstring for the same pattern."""

    @workflow.run
    async def run(self, well: str, sample_id: str | None = None) -> StageResult:
        return await workflow.execute_activity(
            "characterize_film",
            args=[well, sample_id],
            task_queue=TSURU_QUEUE,
            result_type=StageResult,
            start_to_close_timeout=ACTIVITY_TIMEOUT,
        )


@workflow.defn
class CharacterizeFilmsWorkflow:
    """One-shot manual Tsuru/Ocean HDX PL characterization of several wells
    in one continuous sweep, e.g. A1 then A2 -- triggered from the
    dashboard's multi-select well picker. Single characterize_films
    activity call (not a loop of characterize_film's per-well calls): home
    once, move directly well-to-well with no home in between (confirmed
    physically safe on this rig for direct well-to-well moves -- see
    characterize_films's own docstring), then home once at the end.
    Timeout scales with well count since it's all one activity call now."""

    @workflow.run
    async def run(self, wells: list[str], sample_id: str | None = None) -> list[StageResult]:
        return await workflow.execute_activity(
            "characterize_films",
            args=[wells, sample_id],
            task_queue=TSURU_QUEUE,
            result_type=list[StageResult],
            start_to_close_timeout=ACTIVITY_TIMEOUT * max(len(wells), 1),
        )


@workflow.defn
class CharacterizeFilmGridWorkflow:
    """One-shot manual 9-point 3x3 PL grid scan of one or more wells --
    what the dashboard's "Characterize PL" button actually drives now
    (switched from the single-point characterize_films sweep). Each well
    gets its own independent characterize_film_grid activity call (full
    home -> 9-point scan -> home), looped rather than chained well-to-well
    like CharacterizeFilmsWorkflow's single-point sweep -- direct
    well-to-well has only been confirmed safe for regular single-point
    characterize, not specifically verified after a full grid scan.
    Timeout is generous per well (9 points, not 1)."""

    @workflow.run
    async def run(self, wells: list[str], sample_id: str | None = None) -> list[StageResult]:
        results: list[StageResult] = []
        for well in wells:
            well_results = await workflow.execute_activity(
                "characterize_film_grid",
                args=[well, sample_id],
                task_queue=TSURU_QUEUE,
                result_type=list[StageResult],
                start_to_close_timeout=ACTIVITY_TIMEOUT * 3,
            )
            results.extend(well_results)
        return results


@workflow.defn
class CaptureBackgroundWorkflow:
    """One-shot manual Ocean HDX background/dark-spectrum capture, triggered
    directly from the dashboard once a human has physically capped the
    probe -- replaces what used to be a blocking terminal input() prompt in
    TsuruActivities.connect(). Must succeed at least once before any live
    characterize_film/characterize_film_grid call (both refuse otherwise)."""

    @workflow.run
    async def run(self) -> str:
        return await workflow.execute_activity(
            "capture_background",
            task_queue=TSURU_QUEUE,
            result_type=str,
            start_to_close_timeout=ACTIVITY_TIMEOUT,
        )


@workflow.defn
class ZeroGantryWorkflow:
    """One-shot manual gantry zero, triggered directly from the dashboard
    once a human has physically pushed the gantry by hand to its true
    hard-stop corner (probe fully left, plate fully away from the motor --
    see TsuruCharacterize.zero()'s own docstring). Every new serial
    connection resets the Arduino (and with it, its stepper position
    counters), so this must be redone once per worker session --
    camera_capture/camera_captures/park_for_transfer/park_gantry all refuse
    to run live until this has succeeded at least once this session
    (characterize_film/characterize_films/characterize_film_grid don't
    guard on it -- see TsuruActivities._require_zeroed's docstring)."""

    @workflow.run
    async def run(self) -> str:
        return await workflow.execute_activity(
            "zero_gantry",
            task_queue=TSURU_QUEUE,
            result_type=str,
            start_to_close_timeout=ACTIVITY_TIMEOUT,
        )


@workflow.defn
class ParkGantryWorkflow:
    """One-shot manual gantry park, triggered directly from the dashboard --
    moves the gantry clear via the same two-step sequence
    park_for_transfer uses (home waypoint, then true (0, 0) park), without
    an actual Dobot transfer attached. Requires zero_gantry to have
    succeeded this session first, same as park_for_transfer."""

    @workflow.run
    async def run(self) -> str:
        return await workflow.execute_activity(
            "park_gantry",
            task_queue=TSURU_QUEUE,
            result_type=str,
            start_to_close_timeout=ACTIVITY_TIMEOUT,
        )


@workflow.defn
class CameraCaptureWorkflow:
    """One-shot manual Tsuru camera photo of a single well. sample_id is
    optional and purely for naming the saved file ("{well}-{sample_id}.jpg"
    instead of just "{well}.jpg") -- see camera_capture's own docstring."""

    @workflow.run
    async def run(self, well: str, sample_id: str | None = None) -> StageResult:
        return await workflow.execute_activity(
            "camera_capture",
            args=[well, sample_id],
            task_queue=TSURU_QUEUE,
            result_type=StageResult,
            start_to_close_timeout=ACTIVITY_TIMEOUT,
        )


@workflow.defn
class CameraCaptureMultiWorkflow:
    """One-shot manual USB webcam photo of several wells in one continuous
    sweep, e.g. A1 then A2 -- triggered from the dashboard's multi-select
    well picker. Single camera_captures activity call (not a loop of
    camera_capture's per-well calls): home once, move directly well-to-well
    with no home in between (confirmed physically safe on this rig under
    camera positioning too, same as characterize_films's PL confirmation),
    then home once at the end. Timeout scales with well count since it's
    all one activity call now."""

    @workflow.run
    async def run(self, wells: list[str], sample_id: str | None = None) -> list[StageResult]:
        return await workflow.execute_activity(
            "camera_captures",
            args=[wells, sample_id],
            task_queue=TSURU_QUEUE,
            result_type=list[StageResult],
            start_to_close_timeout=ACTIVITY_TIMEOUT * max(len(wells), 1),
        )


@workflow.defn
class SmokeTestWorkflow:
    """End-to-end real-hardware smoke test, wired straight to
    robot_protocols/tests/: plays mara_ot2_test.py (a no-labware OT2 protocol that
    just homes and emits one TIMER_START marker per sample row -- see that
    file's docstring) through the same upload/approve/play gate
    MaraBatchWorkflow uses, then runs the Dobot's dobot_test.py
    inline->external pick-and-place and the Tsuru's tsuru_test.py two-step
    park sequence, in that order. Exercises all three robots' real Temporal
    wiring quickly without a full anneal run or drop-cast waypoints.

    Unlike MaraBatchWorkflow this doesn't poll TIMER_START markers or spawn
    PickupWorkflow children -- it just waits for the OT2 run to reach a
    terminal status, then runs the Dobot/Tsuru test activities once each.
    Same deck-confirm gate and single-attempt retry policy on the upload/play
    activities as MaraBatchWorkflow, for the same reasons (see its
    docstring).
    """

    def __init__(self) -> None:
        self._preflight: PreflightHandle | None = None
        self._approval: bool | None = None

    @workflow.signal
    def approve_run(self, approved: bool) -> None:
        self._approval = approved

    @workflow.query
    def status(self) -> dict:
        if self._preflight is None:
            return {"stage": "uploading"}
        if self._approval is None:
            return {"stage": "awaiting_approval", "image_path": self._preflight.image_path}
        return {"stage": "running"}

    @workflow.run
    async def run(self, input: SmokeTestInput) -> SmokeTestResult:
        self._preflight = await workflow.execute_activity(
            "upload_and_snap_preflight",
            BatchRunInput(
                robot_url=input.robot_url,
                protocol_path=input.protocol_path,
                samples_csv_path=input.samples_csv_path,
                samples=[],
                preflight_image_path=input.preflight_image_path,
            ),
            task_queue=OT2_QUEUE,
            result_type=PreflightHandle,
            start_to_close_timeout=timedelta(minutes=5),
            retry_policy=RetryPolicy(maximum_attempts=1),
        )

        await workflow.wait_condition(lambda: self._approval is not None)
        if not self._approval:
            raise ApplicationError("preflight not confirmed; aborting smoke test", non_retryable=True)

        run_handle: RunHandle = await workflow.execute_activity(
            "start_confirmed_run",
            StartRunInput(
                robot_url=input.robot_url,
                protocol_id=self._preflight.protocol_id,
                batch_csv_file_id=self._preflight.batch_csv_file_id,
            ),
            task_queue=OT2_QUEUE,
            result_type=RunHandle,
            start_to_close_timeout=timedelta(minutes=30),
            retry_policy=RetryPolicy(maximum_attempts=1),
        )

        ot2_status = "unknown"
        while ot2_status not in TERMINAL_RUN_STATUSES:
            await asyncio.sleep(input.poll_interval_seconds)
            ot2_status = await workflow.execute_activity(
                "get_run_status",
                RunStatusInput(robot_url=input.robot_url, run_id=run_handle.run_id),
                task_queue=OT2_QUEUE,
                result_type=str,
                start_to_close_timeout=timedelta(seconds=15),
                retry_policy=RetryPolicy(maximum_attempts=10),
            )

        dobot_result: StageResult = await workflow.execute_activity(
            "dobot_test_transfer",
            input.dobot_test_cell,
            task_queue=DOBOT_QUEUE,
            result_type=StageResult,
            start_to_close_timeout=ACTIVITY_TIMEOUT,
        )

        tsuru_result: StageResult = await workflow.execute_activity(
            "tsuru_test_park",
            task_queue=TSURU_QUEUE,
            result_type=StageResult,
            start_to_close_timeout=ACTIVITY_TIMEOUT,
        )

        return SmokeTestResult(ot2_status=ot2_status, dobot=dobot_result, tsuru=tsuru_result)


@workflow.defn
class ManualFilmWorkflow:
    """One film where synthesis, transfer, PL characterization, and camera
    characterization are all done by hand -- no robot activities are ever
    called. Exists purely so a human-operated well still shows up in
    status/dashboard queries next to FilmWorkflow/PickupWorkflow runs.
    Advanced entirely via signals (there's no activity result to await),
    e.g.:

        temporal workflow signal --workflow-id manual-A1-<run_id> --name mark_synthesized
        temporal workflow signal --workflow-id manual-A1-<run_id> --name mark_pl_characterized --input '{"peak_wavelength_nm": 512.3}'
        temporal workflow signal --workflow-id manual-A1-<run_id> --name mark_camera_characterized --input '{"image_path": "C:/photos/A1.jpg"}'

    Each signal is idempotent (a repeat is ignored) since a human resending
    one shouldn't reset an already-recorded timestamp. Order isn't
    enforced -- PL and camera can be marked in either order -- only that
    the workflow completes once both are done.
    """

    def __init__(self) -> None:
        self._state: FilmState | None = None
        self._synthesized = False
        self._pl_done = False
        self._camera_done = False

    @workflow.signal
    def mark_synthesized(self) -> None:
        if self._synthesized:
            return
        self._synthesized = True
        self._state.timings.synthesize_end = workflow.now().isoformat()
        self._state.status = FilmStatus.CHARACTERIZING
        self._maybe_finish()

    @workflow.signal
    def mark_pl_characterized(
        self,
        peak_wavelength_nm: float | None = None,
        peak_intensity: float | None = None,
        spectrum_path: str | None = None,
    ) -> None:
        if self._pl_done:
            return
        self._pl_done = True
        self._state.timings.pl_characterize_at = workflow.now().isoformat()
        self._state.peak_wavelength_nm = peak_wavelength_nm
        self._state.peak_intensity = peak_intensity
        self._state.spectrum_path = spectrum_path
        self._maybe_finish()

    @workflow.signal
    def mark_camera_characterized(self, image_path: str | None = None) -> None:
        if self._camera_done:
            return
        self._camera_done = True
        self._state.timings.camera_characterize_at = workflow.now().isoformat()
        self._state.camera_image_path = image_path
        self._maybe_finish()

    def _maybe_finish(self) -> None:
        if self._synthesized and self._pl_done and self._camera_done:
            self._state.status = FilmStatus.DONE

    @workflow.run
    async def run(self, well: str) -> FilmState:
        state = FilmState(well=well)
        self._state = state
        state.status = FilmStatus.SYNTHESIZING
        state.timings.synthesize_start = workflow.now().isoformat()

        await workflow.wait_condition(lambda: self._synthesized and self._pl_done and self._camera_done)
        return state

    @workflow.query
    def status(self) -> FilmState:
        return self._state


@workflow.defn
class ManualRunWorkflow:
    """Orchestrates one full manual (human-operated) batch: one
    ManualFilmWorkflow child per well, exactly like MaraRunWorkflow does
    for the simulated demo path -- just with no activities driving it."""

    @workflow.run
    async def run(self, wells: list[str] | None = None) -> list[FilmState]:
        wells = wells or all_wells()
        run_id = workflow.info().workflow_id
        orchestration_queue = workflow.info().task_queue

        handles = []
        for well in wells:
            handle = await workflow.start_child_workflow(
                ManualFilmWorkflow.run,
                well,
                id=f"manual-{well}-{run_id}",
                task_queue=orchestration_queue,
            )
            handles.append(handle)

        return list(await asyncio.gather(*handles))
