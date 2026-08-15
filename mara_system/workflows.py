"""Workflows.

No CapyClient/pyserial/socket/stdin/print/datetime.now() in this module --
workflow code must stay deterministic and replayable. All real I/O lives in
activities.py / mara_system/ot2/activities.py; activities are invoked by
name string so this module's imports stay limited to shared DTOs and the
SDK itself.

Two independent entry points:
  - MaraRunWorkflow -> FilmWorkflow: the fully-simulated (or, with `live`
    workers, real Dobot/Tsuru but stubbed OT2) demo path from the first
    pass at this system. Every stage -- including synthesis -- is a
    per-well activity call.
  - MaraBatchWorkflow -> PickupWorkflow: the real pipeline. OT2 synthesizes
    the whole plate in one continuous run (not a per-well activity call);
    MaraBatchWorkflow polls that run's TIMER_START markers and, as each
    sample's anneal timer fires, spawns a PickupWorkflow child to transfer
    + characterize just that well.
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


async def _transfer_and_characterize(well: str, state: FilmState) -> None:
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
        await _transfer_and_characterize(well, state)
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
    async def run(self, input: BatchRunInput) -> list[FilmState]:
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

            # sample_id N -> the Nth well in row-major plate order (see
            # mara_ot2.py's set_film_plate_16 / BATCH_CSV: sample 1 -> A1,
            # sample 6 -> B2, ... sample 16 -> D4).
            well = all_wells()[int(sample_id) - 1]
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
