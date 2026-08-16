"""Workflows.

No MaraClient/pyserial/socket/stdin/print/datetime.now() in this module --
workflow code must stay deterministic and replayable. All real I/O lives in
activities.py / mara_system/ot2/activities.py; activities are invoked by
name string so this module's imports stay limited to shared DTOs and the
SDK itself.

Three independent entry points:
  - MaraRunWorkflow -> FilmWorkflow: the fully-simulated (or, with `live`
    workers, real Dobot/Tsuru but stubbed OT2) demo path from the first
    pass at this system. Every stage -- including synthesis -- is a
    per-well activity call.
  - MaraBatchWorkflow -> PickupWorkflow: the real pipeline. OT2 synthesizes
    the whole plate in one continuous run (not a per-well activity call);
    MaraBatchWorkflow polls that run's TIMER_START markers and, as each
    sample's anneal timer fires, spawns a PickupWorkflow child to transfer
    + characterize just that well.
  - ManualRunWorkflow -> ManualFilmWorkflow: no robot activities at all --
    a human does synthesis, transfer, PL characterization, and camera
    characterization entirely by hand, and advances each well's workflow
    via signals (mark_synthesized/mark_pl_characterized/
    mark_camera_characterized) so status/dashboard queries still show
    per-well progress next to the automated runs.

SmokeTestWorkflow is a fourth, standalone entry point (no children): a
quick real-hardware sanity check wired straight to _robots/tests/ -- plays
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
    from mara_system.models import FilmState, FilmStatus, StageResult, all_wells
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

ACTIVITY_TIMEOUT = timedelta(minutes=10)
TERMINAL_RUN_STATUSES = {"stopped", "failed", "succeeded"}
# PickupWorkflow only: real film needs to settle on the characterization
# plate before its PL read is meaningful. Not applied to FilmWorkflow's
# simulated demo timing -- that path stays fast (seconds) as a quick sanity
# check of the Temporal wiring, not a physical-timing simulation.
POST_TRANSFER_CHARACTERIZE_DELAY = timedelta(minutes=10)


async def _transfer_and_characterize(well: str, state: FilmState, *, post_transfer_delay: timedelta = timedelta()) -> None:
    """Shared by FilmWorkflow (after its own synthesize stage) and
    PickupWorkflow (whose synthesis already happened as part of the real
    OT2 run) -- everything from "pick up the film" onward is identical."""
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
        well,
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
    ready for pickup: transfer off the film plate, then characterize."""

    def __init__(self) -> None:
        self._state: FilmState | None = None

    @workflow.run
    async def run(self, well: str) -> FilmState:
        state = FilmState(well=well)
        self._state = state
        await _transfer_and_characterize(well, state, post_transfer_delay=POST_TRANSFER_CHARACTERIZE_DELAY)
        return state

    @workflow.query
    def status(self) -> FilmState:
        return self._state


@workflow.defn
class MaraBatchWorkflow:
    """Real end-to-end batch: upload + preflight-confirm + play the real OT2
    protocol, poll its run for TIMER_START markers, and for each sample's
    anneal timer as it fires, spawn a PickupWorkflow child to transfer +
    characterize that well. Ported/adapted from the real Mara repo's
    FilmAnnealWorkflow -- same polling shape, minus the heater step (this
    pipeline doesn't drive the IKA hotplate), and notify_pickup_activity's
    print/beep stub replaced with a real transfer+characterize child
    workflow, exactly as that stub's own docstring anticipated.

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
                well,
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
class SmokeTestWorkflow:
    """End-to-end real-hardware smoke test, wired straight to
    _robots/tests/: plays mara_ot2_test.py (a no-labware OT2 protocol that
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
