"""Gantry-only workflows for PL collection.

No pyserial/USB/file I/O/datetime.now() here: workflow code must stay
deterministic and replayable. All hardware I/O lives in
mara_system/Tsubame/activities.py, invoked by activity name.

    PLScanWorkflow            single-point or 3x3-grid PL over a set of wells
    CaptureBackgroundWorkflow Ocean HDX dark spectrum (human caps the probe first)
    ParkGantryWorkflow        home waypoint -> (0, 0) park
"""

from __future__ import annotations

from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.workflow import ActivityCancellationType

with workflow.unsafe.imports_passed_through():
    from mara_system.models import GRID, ScanRequest, ScanResult

ORCHESTRATION_QUEUE = "mara-orchestration"
# One physical gantry: the worker runs this queue with max_concurrent_activities=1.
TSUBAME_QUEUE = "mara-tsubame"

ACTIVITY_TIMEOUT = timedelta(minutes=10)
# The scan activity heartbeats every second; if the worker dies mid-scan the
# activity fails after this instead of hanging until its overall timeout.
SCAN_HEARTBEAT_TIMEOUT = timedelta(seconds=30)
# Never auto-retry a hardware action: a retry would re-run gantry moves (or
# re-capture a background) without a human deciding to.
NO_RETRY = RetryPolicy(maximum_attempts=1)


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
