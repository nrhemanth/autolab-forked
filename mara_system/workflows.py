"""Workflows.

No MaraClient/pyserial/socket/stdin/print/datetime.now() in this module --
workflow code must stay deterministic and replayable. All real I/O lives in
activities.py / mara_system/ot2/activities.py; activities are invoked by
name string so this module's imports stay limited to shared DTOs and the
SDK itself.

Three independent entry points:
  - MaraBatchWorkflow -> PickupWorkflow: the real pipeline. OT2 synthesizes
    the whole plate in one continuous run (not a per-well activity call);
    MaraBatchWorkflow polls that run's TIMER_START markers and, as each
    sample's anneal timer fires, spawns a PickupWorkflow child to transfer
    that well onto the characterization plate, then wait for a human to
    click "Characterize" confirming it's prepared there -- grid PL
    characterization starts CHARACTERIZE_START_DELAY after that click. Once
    every well's PL read is done, the parent waits for a human to turn the
    light on before running the real camera sweep, same gate as
    TwoStepSynthesisWorkflow below.
  - TwoStepSynthesisWorkflow -> TwoStepFilmWorkflow: a second real pipeline
    where annealing happens off the OT2 deck. OT2 dropcasts the whole plate
    same as MaraBatchWorkflow, but instead of annealing in place, every film
    is moved to a separate external heater immediately after (longest
    anneal_min first), anneals there, then transfers onto its own
    characterization plate once its own anneal is done
    (transfer_to_characterization -- the Dobot doesn't touch the Tsuru
    gantry for this leg; the plate is a separate, human-placed item, not
    gantry-mounted). Each film then waits for a human to confirm that plate
    is on the gantry (mark_characterize_ready) before grid PL
    characterization runs; once every well's PL read is done, the parent
    waits for a human to turn the light on before running the real camera
    sweep.
  - ManualRunWorkflow -> ManualFilmWorkflow: no robot activities at all --
    a human does synthesis, transfer, PL characterization, and camera
    characterization entirely by hand, and advances each well's workflow
    via signals (mark_synthesized/mark_pl_characterized/
    mark_camera_characterized) so status/dashboard queries still show
    per-well progress next to the automated runs.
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
# TwoStepSynthesisWorkflow only: the external heater is a second, physically
# separate IKA RCT 5 (its own serial port -- see worker.py's IKA_EXTERNAL_PORT),
# not the same device as HEATER_QUEUE's internal/deck hotplate -- each gets its
# own queue/concurrency slot like every other physical device in this file.
EXTERNAL_HEATER_QUEUE = "mara-heater-external"
# TwoStepSynthesisWorkflow only: marks each sample's status in Datalab
# (active at formulation start, completed once PL + camera are both done)
# -- see mara_system/datalab/activities.py. Its own queue since a slow/
# flaky Datalab call shouldn't be able to block any real hardware activity.
DATALAB_QUEUE = "mara-datalab"

ACTIVITY_TIMEOUT = timedelta(minutes=10)
TERMINAL_RUN_STATUSES = {"stopped", "failed", "succeeded"}
# PickupWorkflow only: how long after a human clicks "Characterize"
# (mark_characterize_ready, confirming the film is actually prepared on the
# characterization plate) before grid PL characterization actually starts --
# gives the film time to settle on the new plate. Not applied to
# FilmWorkflow's simulated demo timing -- that path stays fast (seconds) as
# a quick sanity check of the Temporal wiring, not a physical-timing
# simulation, and has no human-in-the-loop confirm step at all.
CHARACTERIZE_START_DELAY = timedelta(minutes=5)
# activate_heater itself only ever takes ~HEATER_WARMUP_SECONDS (5 min, see
# hotplate/activities.py) plus serial I/O -- this is just a generous outer
# ceiling for that call.
HEATER_ACTIVATE_TIMEOUT = timedelta(minutes=25)
# TwoStepSynthesisWorkflow only: how long after a film's own drop-cast run
# has gone fully terminal (not the TIMER_START marker -- that fires much
# earlier, the instant mara_drop_cast.py's drop_cast_single dispenses --
# but after the run itself, including its HOT_CAST_SECONDS hold and
# drop_tip, has completely finished) before the Dobot starts transferring
# it to the external heater.
TRANSFER_START_DELAY = timedelta(seconds=20)
# TwoStepSynthesisWorkflow/TwoStepFilmWorkflow only: how long a film rests
# on the internal hotplate after coming off the external heater before a
# human is asked to move it to the characterization plate -- gives it time
# to cool so it isn't handled hot.
POST_ANNEAL_COOLDOWN = timedelta(minutes=5)
# TwoStepSynthesisWorkflow only: timeout for a single update_sample_status
# call -- a plain HTTPS POST, not a physical action, so a short ceiling is
# plenty.
DATALAB_ACTIVITY_TIMEOUT = timedelta(seconds=30)
# Turning a hotplate off on the way out (success, failure, rejection, cancel). Bounded so a workflow whose heater worker
# is gone still finishes instead of waiting forever; the hotplate's own watchdog (IKA_WATCHDOG_S) covers that case.
HEATER_OFF_TIMEOUT = timedelta(minutes=2)
HEATER_OFF_PATCH = "heater-off-on-exit"


async def _heaters_off(queues: list[str]) -> None:
    """Best effort, never raises: every queue gets its own deactivate_heater, even if another one fails."""
    for queue in queues:
        try:
            await workflow.execute_activity(
                "deactivate_heater",
                task_queue=queue,
                schedule_to_close_timeout=HEATER_OFF_TIMEOUT,
                retry_policy=RetryPolicy(maximum_attempts=5),
            )
        except Exception as exc:  # logged; the original error (if any) is what the workflow reports
            workflow.logger.error(f"could not turn off the heater on {queue}: {exc}")


def _summarize_characterize_grid(points: list[StageResult]) -> StageResult:
    """Collapses characterize_film_grid's one-StageResult-per-grid-point list
    down to a single representative result, for callers (PickupWorkflow,
    TwoStepFilmWorkflow) that store one peak/spectrum per well, same as
    characterize_film's single-point return. The point with the strongest
    signal stands in for the well -- not necessarily the grid's center point
    (well field "{well}_5") -- since the strongest PL response is the best
    evidence of where the film actually settled. start_time/end_time span
    the earliest point's start to the latest point's end, so the recorded
    duration covers the whole grid sweep rather than just the winning
    point."""
    best = max(points, key=lambda p: p.peak_intensity if p.peak_intensity is not None else float("-inf"))
    return StageResult(
        well=best.well,
        start_time=min(p.start_time for p in points),
        end_time=max(p.end_time for p in points),
        duration_seconds=sum(p.duration_seconds for p in points),
        detail=best.detail,
        peak_wavelength_nm=best.peak_wavelength_nm,
        peak_intensity=best.peak_intensity,
        spectrum_path=best.spectrum_path,
    )


@workflow.defn
class PickupWorkflow:
    """One film that's already synthesized (by the real OT2 run) and is now
    ready for pickup: the Dobot arm transfers it off the internal hotplate
    onto the external characterization plate (transfer_film -- the same
    inline -> external leg PickupWorkflow always used), then waits for a
    human to click "Characterize" (mark_characterize_ready) confirming the
    film is actually prepared there. Grid PL characterization
    (characterize_film_grid, a 9-point 3x3 scan -- see
    _summarize_characterize_grid) starts CHARACTERIZE_START_DELAY after that
    click, not immediately, giving the film time to settle on the new plate.

    Stops at FilmStatus.AWAITING_CAMERA once its PL read is done -- the
    batch-level camera sweep (gated on a human turning the light on, once
    every well's PL read is done) is MaraBatchWorkflow's job, not this
    workflow's, since it happens once for the whole batch rather than per
    well (same split as TwoStepFilmWorkflow/TwoStepSynthesisWorkflow).

    sample_id is optional and purely for naming characterize_film_grid's
    saved spectrum files ("{well}-{sample_id}_{point}.csv"/".txt") --
    FilmWorkflow's simulated demo wells have no real sample_id, but this
    workflow (the real pipeline) always has one from the batch CSV."""

    def __init__(self) -> None:
        self._state: FilmState | None = None
        self._characterize_ready = False

    @workflow.signal
    def mark_characterize_ready(self) -> None:
        """A human sends this (e.g. the dashboard's "Characterize" button)
        once they've confirmed the film is prepared on the characterization
        plate. Idempotent -- a resend shouldn't restart the
        CHARACTERIZE_START_DELAY wait. (TwoStepFilmWorkflow has no
        equivalent signal -- its own characterization-plate transfer is
        automated, see transfer_to_characterization.)"""
        if self._characterize_ready:
            return
        self._characterize_ready = True
        self._state.timings.characterize_confirmed_at = workflow.now().isoformat()

    @workflow.run
    async def run(self, well: str, sample_id: str | None = None) -> FilmState:
        state = FilmState(well=well)
        self._state = state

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

        state.status = FilmStatus.AWAITING_CHARACTERIZE_CONFIRM
        await workflow.wait_condition(lambda: self._characterize_ready)
        await asyncio.sleep(CHARACTERIZE_START_DELAY.total_seconds())

        state.status = FilmStatus.CHARACTERIZING
        grid: list[StageResult] = await workflow.execute_activity(
            "characterize_film_grid",
            args=[well, sample_id],
            task_queue=TSURU_QUEUE,
            result_type=list[StageResult],
            start_to_close_timeout=ACTIVITY_TIMEOUT * 3,
        )
        char = _summarize_characterize_grid(grid)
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

    Once every PickupWorkflow child has finished its PL read (each stopping
    at FilmStatus.AWAITING_CAMERA -- see that workflow's docstring), this
    workflow calls park_gantry (a real hardware move -- see its own
    docstring) to clear the gantry before doing anything camera-related,
    then waits for a human to physically turn the light on and send
    confirm_lights_on, then runs a single camera_captures sweep activity
    call across every well continuously (park -> home -> A1..D4 -> home ->
    park, see that activity's own docstring) instead of one camera_capture
    activity call per well -- same batch-level camera sweep, gated the same
    way, as TwoStepSynthesisWorkflow.run(). Unlike MaraBatchWorkflow's
    previous behavior, this no longer also calls zero_gantry -- gantry
    zeroing is a one-time-per-session manual calibration step, not
    something any workflow in this file triggers itself (there's currently
    no workflow wired to the zero_gantry activity at all -- see
    TsuruActivities.zero_gantry's own docstring); park_gantry doesn't
    require a fresh zero this session either way (see TsuruActivities'
    own class docstring).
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
        # True once every PickupWorkflow child has returned (all PL reads
        # done) -- see the status() query below and run()'s tail.
        self._pl_complete = False
        # True once park_gantry has run, after PL and before the camera
        # sweep -- see the status() query below and run()'s tail.
        self._gantry_ready = False
        self._lights_on = False
        self._done = False

    @workflow.signal
    def approve_run(self, approved: bool) -> None:
        self._approval = approved

    @workflow.signal
    def confirm_lights_on(self) -> None:
        """A human sends this once they've physically turned the light on
        for the batch-level camera sweep -- see the class docstring, same
        as TwoStepSynthesisWorkflow's own confirm_lights_on."""
        self._lights_on = True

    @workflow.query
    def status(self) -> dict:
        if self._heater_target is not None and self._heater_result is None:
            return {"stage": "heating", "heater_celsius": self._heater_target}
        if self._preflight is None:
            return {"stage": "uploading"}
        if self._approval is None:
            return {"stage": "awaiting_approval", "image_path": self._preflight.image_path}
        if not self._pl_complete:
            return {"stage": "running"}
        if not self._gantry_ready:
            return {"stage": "parking_gantry"}
        if not self._lights_on:
            return {"stage": "awaiting_lights"}
        if not self._done:
            return {"stage": "capturing_camera"}
        return {"stage": "done"}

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
        """The batch, with the hotplate turned off on EVERY way out: success, failure, a rejected deck photo, or a
        cancel (STOP). A hot plate nobody tracks is a hazard."""
        try:
            return await self._run_batch(input)
        finally:
            if workflow.patched(HEATER_OFF_PATCH) and self._heater_target is not None:
                await _heaters_off([HEATER_QUEUE])

    async def _run_batch(self, input: BatchRunInput) -> list[FilmState]:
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
        if len(results) != len(input.samples):
            raise ApplicationError(
                f"expected PL results for all {len(input.samples)} uploaded samples, got {len(results)}; aborting run",
                non_retryable=True,
            )
        self._pl_complete = True

        await workflow.execute_activity(
            "park_gantry",
            task_queue=TSURU_QUEUE,
            result_type=str,
            start_to_close_timeout=ACTIVITY_TIMEOUT,
        )
        self._gantry_ready = True

        await workflow.wait_condition(lambda: self._lights_on)

        sample_id_by_well = {all_wells()[s.film_id - 1]: s.sample_id for s in input.samples}
        wells_in_order = list(results.keys())
        camera_results: list[StageResult] = await workflow.execute_activity(
            "camera_captures",
            args=[wells_in_order, [sample_id_by_well.get(well) for well in wells_in_order]],
            task_queue=TSURU_QUEUE,
            result_type=list[StageResult],
            start_to_close_timeout=ACTIVITY_TIMEOUT * max(len(wells_in_order), 1),
        )
        for camera in camera_results:
            state = results[camera.well]
            state.timings.camera_start = camera.start_time
            state.timings.camera_end = camera.end_time
            state.camera_image_path = camera.image_path
            state.status = FilmStatus.DONE

        self._done = True
        return list(results.values())


@workflow.defn
class TwoStepFilmWorkflow:
    """One film in the two-step synthesis pipeline (see
    TwoStepSynthesisWorkflow's docstring for the full sequence). By the time
    this child starts, the parent has already: hot-transferred this well to
    the external heater and started its anneal timer
    (transfer_to_external_heater, ext_transfer), waited out that anneal,
    confirmed the OT2 drop-cast run itself is fully done, and transferred it
    onto its own characterization plate (transfer_to_characterization,
    char_transfer) -- both those Dobot legs' own StageResults are passed in
    so their timing is visible from the moment this child's status is first
    queryable, not just once the child gets around to recording it itself.
    This child only owns what's left after that: cooling, waiting for a
    human to confirm the film's plate is actually on the Tsuru gantry, and
    PL characterization.

    Waits out whatever's left of POST_ANNEAL_COOLDOWN (5 min) counted from
    when the film actually landed on its characterization plate
    (char_transfer.end_time), then waits for a human to click "Characterize"
    (mark_characterize_ready) confirming they've physically placed that
    plate onto the Tsuru gantry -- the plate is no longer mounted on the
    gantry itself (see transfer_to_characterization's own docstring in
    dobot/activities.py), so nothing here can know that's happened on its
    own. Grid PL characterization starts immediately on that click, not
    after a further delay like PickupWorkflow's CHARACTERIZE_START_DELAY --
    the human's own act of placing the plate already serves as the settle
    time. Then runs a real grid PL characterize_film_grid scan (9-point
    3x3, collapsed to one representative StageResult via
    _summarize_characterize_grid -- same as PickupWorkflow). Stops there at
    FilmStatus.AWAITING_CAMERA -- the batch-level camera sweep (gated on a
    human turning the light on, once every well's PL read is done) is
    TwoStepSynthesisWorkflow's job, not this workflow's, since it happens
    once for the whole batch rather than per well.
    """

    def __init__(self) -> None:
        self._state: FilmState | None = None
        self._characterize_ready = False

    @workflow.signal
    def mark_characterize_ready(self) -> None:
        """A human sends this (e.g. the dashboard's "Characterize" button)
        once they've physically placed this film's characterization plate
        onto the Tsuru gantry. Idempotent -- a resend shouldn't reset the
        recorded confirmation time. See PickupWorkflow's own
        mark_characterize_ready for the equivalent single-hotplate-pipeline
        signal -- unlike that one, grid characterization here starts right
        on this click, with no further CHARACTERIZE_START_DELAY."""
        if self._characterize_ready:
            return
        self._characterize_ready = True
        self._state.timings.characterize_confirmed_at = workflow.now().isoformat()

    @workflow.run
    async def run(
        self,
        well: str,
        sample_id: str | None,
        ext_transfer: StageResult,
        char_transfer: StageResult,
        characterize: bool = True,
    ) -> FilmState:
        state = FilmState(well=well)
        self._state = state
        state.timings.ext_heater_transfer_start = ext_transfer.start_time
        state.timings.ext_heater_transfer_end = ext_transfer.end_time
        state.timings.anneal_start = ext_transfer.end_time
        # The parent's own anneal-deadline wait ends right where it kicks
        # off transfer_to_characterization -- char_transfer.start_time is
        # that moment, recorded by the parent's own workflow.now() at
        # activity-call time, same precision the old in-child
        # workflow.now() snapshot had.
        state.timings.anneal_end = char_transfer.start_time
        state.timings.characterization_transfer_start = char_transfer.start_time
        state.timings.characterization_transfer_end = char_transfer.end_time

        # Guarantee at least POST_ANNEAL_COOLDOWN since the film actually
        # landed on its characterization plate.
        cooldown_deadline = parse_timestamp(char_transfer.end_time) + POST_ANNEAL_COOLDOWN
        remaining = (cooldown_deadline - workflow.now()).total_seconds()
        if remaining > 0:
            state.status = FilmStatus.COOLING
            await asyncio.sleep(remaining)

        if not characterize:
            # BatchRunInput.characterize=False (e.g. Tsubame not available): the film is on its plate and
            # cooled; nothing more is done to it here. Its phase is checked by a camera photo (Sakaki).
            state.status = FilmStatus.DONE
            return state

        state.status = FilmStatus.AWAITING_CHARACTERIZE_CONFIRM
        await workflow.wait_condition(lambda: self._characterize_ready)

        state.status = FilmStatus.CHARACTERIZING
        grid: list[StageResult] = await workflow.execute_activity(
            "characterize_film_grid",
            args=[well, sample_id],
            task_queue=TSURU_QUEUE,
            result_type=list[StageResult],
            start_to_close_timeout=ACTIVITY_TIMEOUT * 3,
        )
        char = _summarize_characterize_grid(grid)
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
    """Real end-to-end batch using the two-step synthesis process. Uploads
    and plays two separate OT2 protocols in sequence, each with its own
    deck-confirm photo and approve_run gate since the deck physically
    changes between them (fresh tips, film plate loaded):

      1. mara_formulate.py (input.protocol_path) -- fills + mixes plate_96
         with precursor. No film plate, no drop-casting.
      2. mara_drop_cast.py (input.drop_cast_protocol_path) -- reads that
         same plate_96 (left in place from step 1) and hot drop-casts one
         film per run, longest anneal_min first.

    mara_drop_cast.py is uploaded once (one deck-confirm gate for the whole
    plate), but each film gets its own create+play of that same uploaded
    protocol -- its target_film_id runtime parameter picks which one --
    rather than one continuous run looping through every well itself, since
    the Dobot has to reach in and pick up each film hot. Each film's own
    cast-and-transfer cycle is fully sequential, start to finish, before the
    next film's even begins: start_confirmed_run (drop-cast this film) ->
    poll for its single TIMER_START marker (fired the instant that drop
    lands -- tracked for status/dashboard visibility, not used to trigger
    anything) and for the run itself to go fully terminal (including its
    own HOT_CAST_SECONDS hold and drop_tip -- see drop_cast_single) -> wait
    TRANSFER_START_DELAY *after that run is fully done* -> await
    transfer_to_external_heater (starting that film's anneal timer) --
    only then does the next film's start_confirmed_run run. The Dobot never
    moves for a *drop-cast* transfer until the OT-2 has completely finished
    with this film and stopped moving itself, so there's no timing window
    to protect the way there would be if the transfer started mid-run;
    TRANSFER_START_DELAY is just a flat settle/grace period after the run
    ends. This drop-cast loop's own steps don't overlap across films: each
    transfer_to_external_heater is fully awaited before the next film's
    start_confirmed_run, on top of the OT-2's own hard constraint that it
    can't accept a new run while one's still active anyway.

    Annealing is the time-critical side, though, and does run concurrently
    with this loop rather than waiting for it: the instant a film's own
    transfer_to_external_heater completes, its anneal-timer-then-pickup
    wait (anneal_and_finish -- waits out that film's own anneal_min, then
    calls transfer_to_characterization) is spawned as a background task
    right there, not queued up to start only once every film has been
    drop-cast. A short-anneal_min film cast late in this loop has little
    slack, and a film that's already finished annealing needs its pickup
    off the external heater as soon as it's ready -- not delayed behind
    however many other films this loop still has left to cast. Both this
    loop's own transfer_to_external_heater calls and every spawned
    anneal_and_finish's transfer_to_characterization calls share
    DOBOT_QUEUE's single concurrency slot (one physical arm), so an
    already-annealed film's pickup fires the moment its wait resolves,
    ahead of this loop's own next transfer_to_external_heater call if that
    one's still mid-wait -- the arm effectively prioritizes clearing an
    annealed film off the heater over starting the next film's own anneal
    clock. transfer_to_characterization lands the film on its own
    characterization plate (see its own docstring in dobot/activities.py;
    that plate is a separate, human-placed item now, not mounted on the
    Tsuru gantry, so this leg doesn't park or coordinate with the gantry at
    all).

    Once every film has been drop-cast and transferred out to the external
    heater, the internal/deck hotplate (HEATER_QUEUE) is turned off -- nothing
    is left on it. And -- the instant every sample has been transferred off
    the external heater -- that heater (EXTERNAL_HEATER_QUEUE, its own
    physical IKA RCT 5, see worker.py's IKA_EXTERNAL_PORT) is turned off
    too, automatically, no human confirmation step. Both heaters are
    activated concurrently before the formulate upload, each to its own
    independent setpoint -- input.heater_celsius (the CSV's
    hotcast_temperature column) for the internal hotplate,
    input.external_heater_celsius (anneal_temperature) for the external one
    -- since drop-casting and annealing don't necessarily happen at the
    same temperature.

    Each film's own TwoStepFilmWorkflow child takes it from there: waits out
    whatever's left of POST_ANNEAL_COOLDOWN since the film landed on its
    characterization plate, then waits for a human to click "Characterize"
    (mark_characterize_ready) confirming they've physically placed that
    plate onto the Tsuru gantry, then PL-characterizes immediately. Once
    every well's PL read is done, this workflow
    calls park_gantry (a real hardware move -- see MaraBatchWorkflow's own
    docstring for the same step and why zero_gantry isn't also called here),
    then waits for a human to physically turn the light on and send
    confirm_lights_on, then runs a single camera_captures sweep activity
    call across every well
    continuously (park -> home -> A1..D4 -> home -> park, see that
    activity's own docstring) instead of one camera_capture activity call
    per well -- passing each well's real sample_id from the batch CSV
    alongside it (camera_captures takes a per-well sample_ids list precisely
    so a continuous sweep doesn't lose that, unlike the dashboard's ad hoc
    multi-well picker which only ever has one shared sample_id, or none,
    for its whole selection).

    Also marks each sample's status in Datalab (see datalab/activities.py):
    "active" for every sample at once, right as formulation (Step 1)
    begins, and "completed" per well, right after that well's own
    camera_captures result lands (i.e. once PL characterization AND camera
    imaging are both done for it) -- items are expected to already exist in
    Datalab before a batch starts, so these only ever update, never create.

    Physically, the external heater is the same "{well}_external" Dobot
    position transfer_film already uses (see
    dobot/dobot.py::DobotTransfer.transfer_to_external_heater's docstring),
    not a separate waypoint; the characterization plate is its own separate
    "characterize_{well}" waypoint set (characterize_A1toD4.json). Same
    deck-confirm gate and single-attempt retry policy on every upload/play
    activity call, for the same reasons as MaraBatchWorkflow.
    """

    def __init__(self) -> None:
        self._preflight: PreflightHandle | None = None
        self._approval: bool | None = None
        self._samples: list[SampleRow] = []
        # Internal/deck hotplate target (hotcast_temperature) and external
        # anneal hotplate target (anneal_temperature) -- independent
        # setpoints, see BatchRunInput.heater_celsius/external_heater_celsius.
        self._heater_target: float | None = None
        self._external_heater_target: float | None = None
        self._heater_result: HeaterResult | None = None
        self._external_heater_result: HeaterResult | None = None
        # True once the formulate run (step 1) has reached a terminal
        # status -- see status()/run(). self._preflight/self._approval get
        # reset to None right after, so the same generic "uploading"/
        # "awaiting_approval" branches serve the drop-cast run's own gate
        # too.
        self._formulate_done = False
        # True once every film's own drop-cast run (step 2, one run per
        # film) has gone terminal AND every sample has been transferred out
        # to the external heater -- the point at which the internal
        # hotplate gets turned off.
        self._drop_cast_done = False
        self._run_status: str | None = None
        # sample_id -> its TIMER_START marker's fired_at once seen -- same
        # purpose as MaraBatchWorkflow's own _marker_fired_at.
        self._marker_fired_at: dict[str, str] = {}
        # well -> its transfer_to_external_heater StageResult, filled in as
        # each well's TRANSFER_START_DELAY elapses (concurrently across
        # wells, not in drop order).
        self._ext_transferred: dict[str, StageResult] = {}
        # well -> its transfer_to_characterization StageResult, filled in
        # as each well's own anneal timer elapses -- once this covers every
        # sample, the external heater gets turned off (see run()'s tail).
        self._char_transferred: dict[str, StageResult] = {}
        self._ext_heater_off = False
        self._heater_off = False
        self._pl_done: list[FilmState] = []
        # True once park_gantry has run, after PL and before the camera
        # sweep -- see the status() query below and run()'s tail.
        self._gantry_ready = False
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
        if self._heater_target is not None and (
            self._heater_result is None or self._external_heater_result is None
        ):
            return {
                "stage": "heating",
                "heater_celsius": self._heater_target,
                "external_heater_celsius": self._external_heater_target,
            }
        if not self._formulate_done:
            if self._preflight is None:
                return {"stage": "uploading"}
            if self._approval is None:
                return {"stage": "awaiting_approval", "image_path": self._preflight.image_path}
            return {"stage": "formulating", "run_status": self._run_status}
        if not self._drop_cast_done:
            if self._preflight is None:
                return {"stage": "uploading"}
            if self._approval is None:
                return {"stage": "awaiting_approval", "image_path": self._preflight.image_path}
            return {
                "stage": "dropcasting_and_transferring",
                "run_status": self._run_status,
                "transferred": len(self._ext_transferred),
                "total": len(self._samples),
            }
        if len(self._pl_done) < len(self._samples):
            # Annealing, transferring-back, and PL-characterizing all
            # happen concurrently per well (see run()) -- report whichever
            # counts are furthest along instead of a single linear stage.
            return {
                "stage": "annealing_and_transferring_to_characterization",
                "transferred_to_characterization": len(self._char_transferred),
                "pl_done": len(self._pl_done),
                "total": len(self._samples),
            }
        if not self._gantry_ready:
            return {"stage": "parking_gantry"}
        if not self._lights_on:
            return {"stage": "awaiting_lights"}
        if not self._done:
            return {"stage": "capturing_camera"}
        return {"stage": "done"}

    @workflow.query
    def samples(self) -> list[dict]:
        """Per-sample_id tracking info, same shape as MaraBatchWorkflow.samples
        -- which well it's assigned to, when its TIMER_START marker fired
        (the drop-cast dispense), and, once transferred, when its
        external-heater transfer out and back finished (its own
        TwoStepFilmWorkflow child's status() has the rest from there)."""
        return [
            {
                "sample_id": s.sample_id,
                "well": (well := all_wells()[s.film_id - 1]),
                "anneal_min": s.anneal_min,
                "fired_at": self._marker_fired_at.get(s.sample_id),
                "ext_transfer_end": (
                    self._ext_transferred[well].end_time if well in self._ext_transferred else None
                ),
                "char_transfer_end": (
                    self._char_transferred[well].end_time if well in self._char_transferred else None
                ),
            }
            for s in self._samples
        ]

    @workflow.run
    async def run(self, input: BatchRunInput) -> list[FilmState]:
        """The batch, with both hotplates turned off on EVERY way out (success, failure, a rejected deck photo,
        or a cancel/STOP) -- unless the normal path already turned that one off."""
        try:
            return await self._run_batch(input)
        finally:
            if workflow.patched(HEATER_OFF_PATCH):
                queues = []
                if self._heater_target is not None and not self._heater_off:
                    queues.append(HEATER_QUEUE)
                if self._external_heater_target is not None and not self._ext_heater_off:
                    queues.append(EXTERNAL_HEATER_QUEUE)
                await _heaters_off(queues)

    async def _run_batch(self, input: BatchRunInput) -> list[FilmState]:
        self._samples = input.samples

        if input.heater_celsius is not None:
            self._heater_target = input.heater_celsius
            self._external_heater_target = input.external_heater_celsius
            # Both physical hotplates need to be at temperature before any
            # film exists to put on either of them -- activate them
            # concurrently (two independent devices, two queues/concurrency
            # slots) rather than serially, so the slower of the two sets the
            # wait instead of their sum. Independent setpoints: the internal
            # hotplate targets hotcast_temperature (this run's drop-cast/
            # hot-transfer temperature), the external one targets
            # anneal_temperature -- see BatchRunInput's own docstring.
            self._heater_result, self._external_heater_result = await asyncio.gather(
                workflow.execute_activity(
                    "activate_heater",
                    input.heater_celsius,
                    task_queue=HEATER_QUEUE,
                    result_type=HeaterResult,
                    start_to_close_timeout=HEATER_ACTIVATE_TIMEOUT,
                ),
                workflow.execute_activity(
                    "activate_heater",
                    input.external_heater_celsius,
                    task_queue=EXTERNAL_HEATER_QUEUE,
                    result_type=HeaterResult,
                    start_to_close_timeout=HEATER_ACTIVATE_TIMEOUT,
                ),
            )

        # --- Step 1: formulate (mara_formulate.py) -- fills + mixes
        # plate_96, no film plate/drop-casting involved yet. Mark every
        # sample active in Datalab right as formulation begins -- items are
        # expected to already exist there (created upstream of this
        # pipeline), so this only ever updates, never creates (see
        # datalab/activities.py's own docstring).
        await asyncio.gather(
            *[
                workflow.execute_activity(
                    "update_sample_status",
                    args=[s.sample_id, "active"],
                    task_queue=DATALAB_QUEUE,
                    result_type=str,
                    start_to_close_timeout=DATALAB_ACTIVITY_TIMEOUT,
                )
                for s in input.samples
            ]
        )

        self._preflight = await workflow.execute_activity(
            "upload_and_snap_preflight",
            input,
            task_queue=OT2_QUEUE,
            result_type=PreflightHandle,
            start_to_close_timeout=timedelta(minutes=3),
            retry_policy=RetryPolicy(maximum_attempts=1),
        )

        await workflow.wait_condition(lambda: self._approval is not None)
        if not self._approval:
            raise ApplicationError("formulate preflight not confirmed; aborting run", non_retryable=True)

        formulate_run: RunHandle = await workflow.execute_activity(
            "start_confirmed_run",
            StartRunInput(
                robot_url=input.robot_url,
                protocol_id=self._preflight.protocol_id,
                batch_csv_file_id=self._preflight.batch_csv_file_id,
                labware_paths=input.labware_paths,
            ),
            task_queue=OT2_QUEUE,
            result_type=RunHandle,
            start_to_close_timeout=timedelta(minutes=40),
            retry_policy=RetryPolicy(maximum_attempts=1),
        )

        # No TIMER_START marker polling here -- mara_formulate.py doesn't
        # drop-cast, so this workflow only needs "formulate finished for the
        # whole plate", i.e. the run reaching a terminal status.
        self._run_status = "unknown"
        while self._run_status not in TERMINAL_RUN_STATUSES:
            await asyncio.sleep(input.poll_interval_seconds)
            self._run_status = await workflow.execute_activity(
                "get_run_status",
                RunStatusInput(robot_url=input.robot_url, run_id=formulate_run.run_id),
                task_queue=OT2_QUEUE,
                result_type=str,
                start_to_close_timeout=timedelta(seconds=15),
                retry_policy=RetryPolicy(maximum_attempts=10),
            )
        self._formulate_done = True
        # Clear the formulate gate's own preflight/approval so the generic
        # "uploading"/"awaiting_approval" branches in status() (and the
        # dashboard's approve/reject buttons, which only special-case those
        # exact stage strings) correctly re-fire for the drop-cast run's own
        # deck-confirm photo below, instead of showing formulate's stale one.
        self._preflight = None
        self._approval = None

        # --- Step 2: hot drop-cast (mara_drop_cast.py) -- plate_96 is the
        # same physical labware the formulate run just filled+mixed; the
        # deck still needs reconfirming since fresh tips/the film plate get
        # loaded before this run.
        drop_cast_input = BatchRunInput(
            robot_url=input.robot_url,
            protocol_path=input.drop_cast_protocol_path,
            samples_csv_path=input.samples_csv_path,
            samples=input.samples,
            preflight_image_path=input.drop_cast_preflight_image_path,
            poll_interval_seconds=input.poll_interval_seconds,
        )
        self._preflight = await workflow.execute_activity(
            "upload_and_snap_preflight",
            drop_cast_input,
            task_queue=OT2_QUEUE,
            result_type=PreflightHandle,
            start_to_close_timeout=timedelta(minutes=5),
            retry_policy=RetryPolicy(maximum_attempts=1),
        )

        await workflow.wait_condition(lambda: self._approval is not None)
        if not self._approval:
            raise ApplicationError("drop-cast preflight not confirmed; aborting run", non_retryable=True)

        # mara_drop_cast.py only ever drop-casts ONE film per run (its own
        # target_film_id runtime parameter -- see that file's own
        # add_parameters/run()) -- there's no single continuous run looping
        # through the whole plate anymore. The OT-2 only allows one active
        # run at a time, so this can't be a concurrent per-film loop the way
        # the Dobot's own transfer scheduling below is: each film's
        # start_confirmed_run has to wait for the *previous* film's run to
        # go fully terminal (including its own HOT_CAST_SECONDS hold and
        # drop_tip) before it can even be created. Longest anneal_min first,
        # same ordering guarantee the old single-run design got for free
        # from mara_drop_cast.py's own internal sort -- enforced here
        # instead now that each film is its own separate run.
        samples_by_anneal = sorted(input.samples, key=lambda s: s.anneal_min, reverse=True)
        well_by_sample = {s.sample_id: all_wells()[s.film_id - 1] for s in input.samples}
        results: dict[str, FilmState] = {}

        async def anneal_and_finish(sample_id: str, well: str, anneal_min: float, ext_transfer: StageResult) -> None:
            anneal_start = parse_timestamp(ext_transfer.end_time)
            deadline = anneal_start + timedelta(minutes=anneal_min)
            anneal_delay = (deadline - workflow.now()).total_seconds()
            if anneal_delay > 0:
                await asyncio.sleep(anneal_delay)

            # maximum_attempts=1, like MaraBatchWorkflow's OT2 upload/play
            # activities: an auto-retry of a physical robot transfer that
            # failed partway through risks re-attempting a move against an
            # arm that may already be in an unknown state -- better to fail
            # once and surface it to a human than retry blind. This leg
            # (transfer_to_characterization) lands the film on its own
            # characterization plate, not on the Tsuru gantry -- see its own
            # docstring in dobot/activities.py -- so it no longer needs to
            # park or otherwise coordinate with the gantry.
            char_transfer: StageResult = await workflow.execute_activity(
                "transfer_to_characterization",
                well,
                task_queue=DOBOT_QUEUE,
                result_type=StageResult,
                start_to_close_timeout=ACTIVITY_TIMEOUT,
                retry_policy=RetryPolicy(maximum_attempts=1),
            )
            self._char_transferred[well] = char_transfer

            if (
                self._external_heater_result is not None
                and not self._ext_heater_off
                and len(self._char_transferred) == len(input.samples)
            ):
                # The last sample just came off the external heater -- for
                # safety, turn it off the instant that's true rather than
                # waiting for characterization, which could still take a
                # while.
                self._ext_heater_off = True
                await workflow.execute_activity(
                    "deactivate_heater",
                    task_queue=EXTERNAL_HEATER_QUEUE,
                    start_to_close_timeout=ACTIVITY_TIMEOUT,
                )

            handle = await workflow.start_child_workflow(
                TwoStepFilmWorkflow.run,
                args=[well, sample_id, ext_transfer, char_transfer, input.characterize],
                id=f"twostep-{well}-{workflow.info().workflow_id}",
                task_queue=workflow.info().task_queue,
            )
            results[well] = await handle

        # Every film's own anneal-timer-then-pickup wait (anneal_and_finish)
        # is spawned the instant that film lands on the external heater --
        # concurrently with this loop casting/transferring every *other*
        # film -- not batched up and started only once every film has been
        # drop-cast. Annealing is the time-critical side: a short-anneal_min
        # film cast near the end of this loop has little slack, and an
        # already-annealed film waiting on the external heater needs its
        # transfer_to_characterization pickup as soon as it's ready, not
        # delayed behind however many films are still left to drop-cast.
        # Both this loop's own transfer_to_external_heater calls and every
        # spawned anneal_and_finish's transfer_to_characterization calls
        # share DOBOT_QUEUE's single concurrency slot (one physical arm),
        # so whichever becomes ready first (i.e. whichever film's wait
        # resolves first) is the one whose activity actually gets sent to
        # the queue first -- an already-elapsed anneal deadline fires
        # immediately once its task is created, ahead of this loop's own
        # next transfer_to_external_heater call if that one's still waiting
        # out its own run/TRANSFER_START_DELAY.
        #
        # Guarded by workflow.patched(): a real batch was already mid-flight
        # (mid drop-cast loop) when this concurrent-scheduling change was
        # deployed, and its history had no record of ever branching on this
        # change_id -- replaying that history against the new, unconditional
        # scheduling produced a different command order than what was
        # already recorded (a Timer where the history expected an
        # ActivityTaskScheduled), which is a hard nondeterminism error
        # ([TMPRL1100]) that permanently wedges the workflow (every replay
        # attempt fails at the same point, forever, even though already-
        # dispatched activities keep running physically). workflow.patched()
        # fixes this going forward: replaying a pre-existing history with no
        # marker for this change_id returns False (old/batched path below),
        # deterministically matching what that run already did; any run
        # starting fresh (no history yet) returns True and takes the fixed,
        # concurrent path. Once no TwoStepSynthesisWorkflow older than this
        # patch is still open, the old branch and this patched() call can be
        # removed (see workflow.patched()'s own docs on "deprecating" a
        # patch) -- until then, keep both branches in sync with any further
        # changes to anneal_and_finish's own body.
        use_concurrent_pickup = workflow.patched("two-step-concurrent-anneal-pickup")

        finish_pending: list[asyncio.Task] = []
        # Only populated (and only consulted) on the pre-patch path -- see
        # use_concurrent_pickup above.
        cast_results: list[tuple[str, str, float, StageResult]] = []

        for sample in samples_by_anneal:
            well = well_by_sample[sample.sample_id]
            # Each film's drop-cast run picks up exactly one tip, at the
            # exact position film_id maps to deterministically -- tip_index
            # here (film 1 -> A1, film 2 -> B1, ..., film 8 -> H1, film 9 ->
            # A2, ..., film 16 -> H2), consumed in column-major order across
            # the whole tiprack_20 (96 tips, far more than the 16 films a
            # batch can ever have). The pipette's single active channel is
            # always the H1 nozzle (the only one geometrically clear on the
            # physical rig -- see mara_drop_cast.py's _get_tips_config), but
            # pick_up_tip() itself can target any row once given an explicit
            # well (confirmed live), so tip_index isn't limited to H-row
            # positions the way the old tip_column scheme was. Computed from
            # film_id directly rather than a running count so it's correct
            # regardless of cast order (longest anneal_min first).
            tip_index = sample.film_id
            run_handle: RunHandle = await workflow.execute_activity(
                "start_confirmed_run",
                StartRunInput(
                    robot_url=input.robot_url,
                    protocol_id=self._preflight.protocol_id,
                    batch_csv_file_id=self._preflight.batch_csv_file_id,
                    run_time_parameters={"target_film_id": sample.film_id, "tip_index": tip_index},
                ),
                task_queue=OT2_QUEUE,
                result_type=RunHandle,
                start_to_close_timeout=timedelta(minutes=30),
                retry_policy=RetryPolicy(maximum_attempts=1),
            )

            # Poll this film's own run (a fresh command list/cursor, since
            # it's a new run_id) for its single TIMER_START marker -- fired
            # the instant drop_cast_single dispenses (see that method's own
            # docstring; kept only for status/dashboard visibility via
            # self._marker_fired_at, not used to trigger the transfer below)
            # -- and for the run itself to go fully terminal, including its
            # own HOT_CAST_SECONDS hold and drop_tip.
            marker_fired_at: str | None = None
            cursor = 0
            run_terminal = False
            while marker_fired_at is None or not run_terminal:
                if marker_fired_at is None:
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
                        if marker.sample_id == sample.sample_id:
                            marker_fired_at = marker.fired_at
                            self._marker_fired_at[sample.sample_id] = marker.fired_at
                            break

                self._run_status = await workflow.execute_activity(
                    "get_run_status",
                    RunStatusInput(robot_url=input.robot_url, run_id=run_handle.run_id),
                    task_queue=OT2_QUEUE,
                    result_type=str,
                    start_to_close_timeout=timedelta(seconds=15),
                    retry_policy=RetryPolicy(maximum_attempts=10),
                )
                run_terminal = self._run_status in TERMINAL_RUN_STATUSES

                if marker_fired_at is None or not run_terminal:
                    await asyncio.sleep(input.poll_interval_seconds)

            # This film's drop-cast run has now fully finished -- wait
            # TRANSFER_START_DELAY, then transfer. Awaited here, not fired
            # as a background task, so the next film's drop-cast can never
            # start while this transfer is still in flight (see the class
            # docstring).
            await asyncio.sleep(TRANSFER_START_DELAY.total_seconds())

            # maximum_attempts=1 -- same reasoning as anneal_and_finish's own
            # transfer_to_characterization call above, see its own comment.
            ext_transfer: StageResult = await workflow.execute_activity(
                "transfer_to_external_heater",
                well,
                task_queue=DOBOT_QUEUE,
                result_type=StageResult,
                start_to_close_timeout=ACTIVITY_TIMEOUT,
                retry_policy=RetryPolicy(maximum_attempts=1),
            )
            self._ext_transferred[well] = ext_transfer
            if use_concurrent_pickup:
                finish_pending.append(
                    asyncio.create_task(anneal_and_finish(sample.sample_id, well, sample.anneal_min, ext_transfer))
                )
            else:
                cast_results.append((sample.sample_id, well, sample.anneal_min, ext_transfer))

        self._drop_cast_done = True

        if self._heater_result is not None:
            # Every sample is now off the internal deck plate (cast and
            # transferred out to the external heater) -- nothing left needs
            # the internal hotplate hot for this batch.
            await workflow.execute_activity(
                "deactivate_heater",
                task_queue=HEATER_QUEUE,
                start_to_close_timeout=ACTIVITY_TIMEOUT,
            )
            self._heater_off = True

        if not use_concurrent_pickup:
            # Pre-patch path: spawn every anneal_and_finish task only after
            # the whole drop-cast loop (and the internal heater's own
            # deactivate_heater call above) is done -- matching the exact
            # command order already recorded in a pre-patch history, so a
            # workflow that was already mid-loop when this patch shipped
            # keeps replaying deterministically instead of hitting
            # [TMPRL1100] again.
            finish_pending = [
                asyncio.create_task(anneal_and_finish(sample_id, well, anneal_min, ext_transfer))
                for sample_id, well, anneal_min, ext_transfer in cast_results
            ]

        if finish_pending:
            await asyncio.gather(*finish_pending)
        if len(results) != len(input.samples):
            raise ApplicationError(
                f"expected PL results for all {len(input.samples)} uploaded samples, got {len(results)}; aborting run",
                non_retryable=True,
            )
        self._pl_done = list(results.values())
        if not input.characterize:
            # No PL / camera sweep in this batch (BatchRunInput.characterize=False): every film is on its plate.
            self._gantry_ready = self._lights_on = self._done = True
            return self._pl_done

        await workflow.execute_activity(
            "park_gantry",
            task_queue=TSURU_QUEUE,
            result_type=str,
            start_to_close_timeout=ACTIVITY_TIMEOUT,
        )
        self._gantry_ready = True

        await workflow.wait_condition(lambda: self._lights_on)

        sample_id_by_well = {all_wells()[s.film_id - 1]: s.sample_id for s in self._samples}
        wells_in_order = [state.well for state in self._pl_done]
        camera_results: list[StageResult] = await workflow.execute_activity(
            "camera_captures",
            args=[wells_in_order, [sample_id_by_well.get(well) for well in wells_in_order]],
            task_queue=TSURU_QUEUE,
            result_type=list[StageResult],
            start_to_close_timeout=ACTIVITY_TIMEOUT * max(len(wells_in_order), 1),
        )
        camera_by_well = {camera.well: camera for camera in camera_results}
        for state in self._pl_done:
            camera = camera_by_well[state.well]
            state.timings.camera_start = camera.start_time
            state.timings.camera_end = camera.end_time
            state.camera_image_path = camera.image_path
            state.status = FilmStatus.DONE
            # Mark completed in Datalab now that PL characterization AND
            # camera imaging are both done for this well -- see run()'s own
            # "mark active" call at the start of Step 1 for the matching
            # bookend.
            sample_id = sample_id_by_well.get(state.well)
            if sample_id is not None:
                await workflow.execute_activity(
                    "update_sample_status",
                    args=[sample_id, "completed"],
                    task_queue=DATALAB_QUEUE,
                    result_type=str,
                    start_to_close_timeout=DATALAB_ACTIVITY_TIMEOUT,
                )

        self._done = True
        return self._pl_done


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
    starting one, or general standalone heater control/testing. Targets the
    internal/deck hotplate (HEATER_QUEUE) -- see ExternalHeaterActivateWorkflow
    for the separate external annealing heater."""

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
class ExternalHeaterActivateWorkflow:
    """Same one-shot manual activation as HeaterActivateWorkflow, but for the
    external annealing heater (its own physical IKA RCT 5, EXTERNAL_HEATER_QUEUE
    -- see TwoStepSynthesisWorkflow's docstring) instead of the internal/deck
    one. Independent of any batch run -- e.g. for preheating it ahead of a
    TwoStepSynthesisWorkflow run, or standalone control/testing."""

    @workflow.run
    async def run(self, celsius: float) -> HeaterResult:
        return await workflow.execute_activity(
            "activate_heater",
            celsius,
            task_queue=EXTERNAL_HEATER_QUEUE,
            result_type=HeaterResult,
            start_to_close_timeout=HEATER_ACTIVATE_TIMEOUT,
        )


@workflow.defn
class TransferToExternalHeaterWorkflow:
    """One-shot manual Dobot transfer of a single well from the OT2 deck to
    the external heater, triggered directly from the dashboard -- e.g. to
    resume a TwoStepSynthesisWorkflow run whose parent workflow died after
    the dropcast finished, without re-running the OT2 upload/preflight/play
    sequence. Not part of TwoStepSynthesisWorkflow/TwoStepFilmWorkflow's own
    sequence (which calls transfer_to_external_heater directly)."""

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
    dashboard. No longer part of TwoStepSynthesisWorkflow/TwoStepFilmWorkflow's
    own sequence (see TransferToCharacterizationWorkflow) -- kept as a manual
    recovery action for a film that needs to land back on the internal plate
    instead."""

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
class TransferToCharacterizationWorkflow:
    """One-shot manual Dobot transfer of a single well from the external
    heater onto the characterization plate, triggered directly from the
    dashboard -- e.g. to resume a TwoStepSynthesisWorkflow run whose parent
    workflow died after a film's anneal finished, without redoing the OT2
    upload/preflight/play sequence. Not part of TwoStepSynthesisWorkflow/
    TwoStepFilmWorkflow's own sequence (which calls transfer_to_characterization
    directly). Doesn't touch the Tsuru gantry -- see that activity's own
    docstring in dobot/activities.py."""

    @workflow.run
    async def run(self, well: str) -> StageResult:
        return await workflow.execute_activity(
            "transfer_to_characterization",
            well,
            task_queue=DOBOT_QUEUE,
            result_type=StageResult,
            start_to_close_timeout=ACTIVITY_TIMEOUT,
        )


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
class ParkGantryWorkflow:
    """One-shot manual gantry park, triggered directly from the dashboard --
    moves the gantry clear via TsuruCharacterize.park()'s two-step sequence
    (home waypoint, then true (0, 0) park), without an actual Dobot transfer
    attached."""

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
    camera_capture's per-well calls): park, then home, then move directly
    well-to-well with no home in between (confirmed physically safe on this
    rig under camera positioning too, same as characterize_films's PL
    confirmation), then home and park again once every well is done.
    Timeout scales with well count since it's all one activity call now.
    sample_id (if given) is shared across every well in the selection --
    camera_captures itself takes a per-well sample_ids list, but this
    picker has no per-well identity to give it, unlike
    MaraBatchWorkflow/TwoStepSynthesisWorkflow's own batch-level sweep."""

    @workflow.run
    async def run(self, wells: list[str], sample_id: str | None = None) -> list[StageResult]:
        return await workflow.execute_activity(
            "camera_captures",
            args=[wells, [sample_id] * len(wells) if sample_id else None],
            task_queue=TSURU_QUEUE,
            result_type=list[StageResult],
            start_to_close_timeout=ACTIVITY_TIMEOUT * max(len(wells), 1),
        )


@workflow.defn
class ScanPlPlateGridWorkflow:
    """Standalone, CSV-driven 9-point 3x3 PL grid scan of every well in a
    batch CSV -- for re-running just the PL characterization stage on a
    plate that already has films sitting on it (e.g. after cancelling a
    MaraBatchWorkflow/TwoStepSynthesisWorkflow run partway through
    characterization, such as a collision on the Tsuru gantry), without
    redoing synthesis/transfer/heater activation. Takes the same
    `list[SampleRow]` a batch run does (build_sample_rows(read_sample_data(csv))
    -- see batch_starter.py/scan_pl_starter.py) and derives each well's real
    sample_id from film_id, same well_by_sample mapping MaraBatchWorkflow/
    TwoStepSynthesisWorkflow use -- unlike CharacterizeFilmGridWorkflow's
    dashboard picker, which only ever has one sample_id shared across every
    selected well. Scans in film_id order (A1..D4, not CSV row order) for a
    predictable plate sweep.

    Single characterize_films_grid activity call (not a loop of
    characterize_film_grid's per-well calls): home once, then for each well
    walk its own 9-point grid and home again before the next one, parking
    only once at the very end -- unlike CharacterizeFilmGridWorkflow's own
    per-well park -> home -> [9pt] -> home -> park loop, which exists
    because PickupWorkflow/TwoStepFilmWorkflow interleave each well's grid
    scan with that well's own Dobot transfer (needing the gantry parked in
    between). Nothing else touches the gantry mid-sweep here, so repeating
    that park after every single well was pure overhead. See
    TsuruCharacterize.characterize_grid_multi's own docstring. No progress
    query -- it's one activity call now, not N, so there's no per-well
    checkpoint to report until the whole sweep returns. The CSV itself is
    only read client-side (by whatever starts this workflow) to build the
    SampleRow list -- the worker never needs to open the file, so this
    doesn't share batch_starter.py's same-filesystem requirement."""

    @workflow.run
    async def run(self, samples: list[SampleRow]) -> list[StageResult]:
        ordered = sorted(samples, key=lambda s: s.film_id)
        wells = [all_wells()[s.film_id - 1] for s in ordered]
        sample_ids = [s.sample_id for s in ordered]
        return await workflow.execute_activity(
            "characterize_films_grid",
            args=[wells, sample_ids],
            task_queue=TSURU_QUEUE,
            result_type=list[StageResult],
            start_to_close_timeout=ACTIVITY_TIMEOUT * 3 * max(len(wells), 1),
        )


@workflow.defn
class ScanCameraPlateWorkflow:
    """Standalone, CSV-driven camera sweep of every well in a batch CSV --
    the camera counterpart of ScanPlPlateGridWorkflow, for the same
    already-transferred-but-not-yet-characterized recovery scenario, and
    the same film_id-derived per-well sample_id (unlike
    CameraCaptureMultiWorkflow's dashboard picker, which only has one
    sample_id shared across every selected well). Unlike
    ScanPlPlateGridWorkflow's per-well loop, this is a single camera_captures
    activity call -- one continuous park -> home -> well.. -> home -> park
    sweep, same as MaraBatchWorkflow/TwoStepSynthesisWorkflow's own
    batch-level camera sweep (well-to-well with no park/home in between has
    been confirmed safe under camera positioning), just triggered standalone
    here instead of chained after a batch run's own PL stage. Scans in
    film_id order (A1..D4), same as ScanPlPlateGridWorkflow."""

    @workflow.run
    async def run(self, samples: list[SampleRow]) -> list[StageResult]:
        ordered = sorted(samples, key=lambda s: s.film_id)
        wells = [all_wells()[s.film_id - 1] for s in ordered]
        sample_ids = [s.sample_id for s in ordered]
        return await workflow.execute_activity(
            "camera_captures",
            args=[wells, sample_ids],
            task_queue=TSURU_QUEUE,
            result_type=list[StageResult],
            start_to_close_timeout=ACTIVITY_TIMEOUT * max(len(wells), 1),
        )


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
