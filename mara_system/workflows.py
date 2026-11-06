"""DemoWorkflow: the show. All three robots run for real, one at a time.

No I/O in this module: workflow code must stay deterministic and replayable.
All real I/O lives in the activities, which are invoked by name so these
imports stay limited to shared dataclasses and the SDK.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ApplicationError

with workflow.unsafe.imports_passed_through():
    from mara_system.models import StageResult, all_wells
    from mara_system.ot2.shared import (
        DemoInput,
        PreflightHandle,
        RunHandle,
        RunStatusInput,
        StartRunInput,
    )

# One queue per robot, each worker capped at one concurrent activity, matching
# the physical limit of one arm per robot. Named separately from the production
# pipelines' mara-* queues so tasks left on a server by an earlier run can't
# start moving hardware when the demo worker comes up.
ORCHESTRATION_QUEUE = "demo-orchestration"
OT2_QUEUE = "demo-ot2"
DOBOT_QUEUE = "demo-dobot"
TSUBAME_QUEUE = "demo-tsubame"

ACTIVITY_TIMEOUT = timedelta(minutes=10)
# Pause after the OT-2 fully stops, before the Dobot reaches in.
TRANSFER_START_DELAY = timedelta(seconds=5)
TERMINAL_RUN_STATUSES = {"stopped", "failed", "succeeded"}
# Physical moves are never retried automatically: the arm or gantry may be in
# an unknown state after a failure, so a human should look first.
NO_RETRY = RetryPolicy(maximum_attempts=1)


@workflow.defn
class DemoWorkflow:
    """Upload the drop-cast protocol, wait for a human to approve the deck
    photo, then for each film in CSV order: OT-2 drop-casts it, the Dobot moves
    it off the deck, and the Tsubame gantry runs a grid scan motion."""

    def __init__(self) -> None:
        self._preflight: PreflightHandle | None = None
        self._approval: bool | None = None
        self._stage = "uploading"
        self._well: str | None = None
        self._run_status: str | None = None
        self._completed = 0
        self._total = 0

    @workflow.signal
    def approve_run(self, approved: bool) -> None:
        self._approval = approved

    @workflow.query
    def status(self) -> dict:
        return {
            "stage": self._stage,
            "well": self._well,
            "run_status": self._run_status,
            "completed": self._completed,
            "total": self._total,
            "image_path": self._preflight.image_path if self._preflight else None,
        }

    async def _drop_cast(self, input: DemoInput, film_id: int, tip_index: int) -> None:
        """Play one film's run and wait until the OT-2 has stopped moving, so
        the Dobot never reaches in while the pipette is still active."""
        self._run_status = None
        run: RunHandle = await workflow.execute_activity(
            "start_confirmed_run",
            StartRunInput(
                robot_url=input.robot_url,
                protocol_id=self._preflight.protocol_id,
                batch_csv_file_id=self._preflight.batch_csv_file_id,
                run_time_parameters={"target_film_id": film_id, "tip_index": tip_index},
            ),
            task_queue=OT2_QUEUE,
            result_type=RunHandle,
            start_to_close_timeout=ACTIVITY_TIMEOUT,
            retry_policy=NO_RETRY,
        )
        while self._run_status not in TERMINAL_RUN_STATUSES:
            await asyncio.sleep(input.poll_interval_seconds)
            self._run_status = await workflow.execute_activity(
                "get_run_status",
                RunStatusInput(robot_url=input.robot_url, run_id=run.run_id),
                task_queue=OT2_QUEUE,
                result_type=str,
                start_to_close_timeout=timedelta(seconds=15),
                retry_policy=RetryPolicy(maximum_attempts=10),
            )
        if self._run_status != "succeeded":
            raise ApplicationError(
                f"OT-2 run {run.run_id} ended as {self._run_status!r}; stopping before the Dobot moves",
                non_retryable=True,
            )

    @workflow.run
    async def run(self, input: DemoInput) -> list[StageResult]:
        self._total = len(input.samples)

        self._preflight = await workflow.execute_activity(
            "upload_and_snap_preflight",
            input,
            task_queue=OT2_QUEUE,
            result_type=PreflightHandle,
            start_to_close_timeout=ACTIVITY_TIMEOUT,
            retry_policy=NO_RETRY,
        )

        self._stage = "awaiting_approval"
        await workflow.wait_condition(lambda: self._approval is not None)
        if not self._approval:
            self._stage = "rejected"
            raise ApplicationError("deck photo not approved; nothing moved", non_retryable=True)

        results: list[StageResult] = []
        for index, sample in enumerate(input.samples):
            self._well = all_wells()[sample.film_id - 1]

            self._stage = "drop_casting"
            await self._drop_cast(input, sample.film_id, input.first_tip + index)
            await asyncio.sleep(TRANSFER_START_DELAY.total_seconds())

            self._stage = "transferring"
            results.append(
                await workflow.execute_activity(
                    "transfer_film",
                    self._well,
                    task_queue=DOBOT_QUEUE,
                    result_type=StageResult,
                    start_to_close_timeout=ACTIVITY_TIMEOUT,
                    retry_policy=NO_RETRY,
                )
            )

            self._stage = "gantry_scan"
            results.append(
                await workflow.execute_activity(
                    "gantry_scan",
                    self._well,
                    task_queue=TSUBAME_QUEUE,
                    result_type=StageResult,
                    start_to_close_timeout=ACTIVITY_TIMEOUT,
                    retry_policy=NO_RETRY,
                )
            )
            self._completed += 1

        self._stage = "done"
        return results
