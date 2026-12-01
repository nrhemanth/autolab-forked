"""The real batch workflows on a real Temporal test server, with stand-in activities that record every call.
Checks the hotplates are turned off on every way out, and that a batch can run without the PL station.

    pip install temporalio pytest && python -m pytest -q tests/test_safety_workflows.py
(the Temporal SDK downloads its test server once)
"""
import asyncio
import uuid
from datetime import datetime, timezone

import pytest
from temporalio import activity
from temporalio.client import WorkflowFailureError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from mara_system.models import HeaterResult, StageResult
from mara_system.ot2.shared import (BatchRunInput, ListMarkersInput, MarkerPage, CommandMarker, PreflightHandle,
                                    RunHandle, RunStatusInput, SampleRow, StartRunInput)
from mara_system.workflows import (DATALAB_QUEUE, DOBOT_QUEUE, EXTERNAL_HEATER_QUEUE, HEATER_QUEUE, OT2_QUEUE,
                                   MaraBatchWorkflow, TwoStepFilmWorkflow, TwoStepSynthesisWorkflow)

ORCH = "test-orchestration"


class Lab:
    """Stand-in devices. `calls` is what the workflow asked each device to do, in order."""

    def __init__(self, samples):
        self.calls = []
        self.samples = samples
        self.run_count = 0

    def _now(self):
        return datetime.now(timezone.utc).isoformat()

    def stage(self, well, detail):
        t = self._now()
        return StageResult(well=well, start_time=t, end_time=t, duration_seconds=0.0, detail=detail)

    def activities(self):
        lab = self

        @activity.defn(name="activate_heater")
        async def activate_heater(celsius: float) -> HeaterResult:
            lab.calls.append(("heater_on", activity.info().task_queue, celsius))
            t = lab._now()
            return HeaterResult(target_celsius=celsius, reached_celsius=celsius, start_time=t, end_time=t,
                                duration_seconds=0.0, reached=True)

        @activity.defn(name="deactivate_heater")
        async def deactivate_heater() -> None:
            lab.calls.append(("heater_off", activity.info().task_queue))

        @activity.defn(name="update_sample_status")
        async def update_sample_status(sample_id: str, status: str) -> str:
            return status

        @activity.defn(name="upload_and_snap_preflight")
        async def upload_and_snap_preflight(inp: BatchRunInput) -> PreflightHandle:
            lab.calls.append(("upload", inp.protocol_path))
            return PreflightHandle(protocol_id="p1", image_path="deck.jpg", batch_csv_file_id="f1")

        @activity.defn(name="start_confirmed_run")
        async def start_confirmed_run(inp: StartRunInput) -> RunHandle:
            lab.run_count += 1
            lab.calls.append(("play", (inp.run_time_parameters or {}).get("target_film_id")))
            return RunHandle(protocol_id=inp.protocol_id, run_id=f"run{lab.run_count}")

        @activity.defn(name="get_run_status")
        async def get_run_status(inp: RunStatusInput) -> str:
            return "succeeded"

        @activity.defn(name="list_new_markers")
        async def list_new_markers(inp: ListMarkersInput) -> MarkerPage:
            if inp.cursor:
                return MarkerPage(markers=[], next_cursor=inp.cursor)
            n = int(inp.run_id.removeprefix("run"))
            sid = lab.samples[n - 2].sample_id if n >= 2 else lab.samples[0].sample_id   # run1 = formulate
            return MarkerPage(markers=[CommandMarker(sample_id=sid, fired_at=lab._now())], next_cursor=1)

        @activity.defn(name="transfer_to_external_heater")
        async def transfer_to_external_heater(well: str) -> StageResult:
            lab.calls.append(("to_external", well))
            return lab.stage(well, "transferred")

        @activity.defn(name="transfer_to_characterization")
        async def transfer_to_characterization(well: str) -> StageResult:
            lab.calls.append(("to_char_plate", well))
            return lab.stage(well, "transferred")

        return {
            HEATER_QUEUE: [activate_heater, deactivate_heater],
            EXTERNAL_HEATER_QUEUE: [activate_heater, deactivate_heater],
            DATALAB_QUEUE: [update_sample_status],
            OT2_QUEUE: [upload_and_snap_preflight, start_confirmed_run, get_run_status, list_new_markers],
            DOBOT_QUEUE: [transfer_to_external_heater, transfer_to_characterization],
        }


SAMPLES = [SampleRow(sample_id="FA01", anneal_min=0.05, film_id=1),
           SampleRow(sample_id="FA02", anneal_min=0.02, film_id=2)]


def batch_input(**kw):
    base = dict(robot_url="http://mock", protocol_path="formulate.py", samples_csv_path="b.csv", samples=SAMPLES,
                heater_celsius=100.0, poll_interval_seconds=0.1)
    base.update(kw)
    return BatchRunInput(**base)


async def with_lab(body):
    lab = Lab(SAMPLES)
    async with await WorkflowEnvironment.start_time_skipping() as env:
        workers = [Worker(env.client, task_queue=ORCH,
                          workflows=[MaraBatchWorkflow, TwoStepSynthesisWorkflow, TwoStepFilmWorkflow])]
        workers += [Worker(env.client, task_queue=q, activities=acts) for q, acts in lab.activities().items()]
        for w in workers:
            asyncio.get_running_loop().create_task(w.run())
        try:
            await body(env, lab)
        finally:
            for w in workers:
                await w.shutdown()
    return lab


async def wait_stage(handle, stage, tries=200):
    for _ in range(tries):
        st = await handle.query(MaraBatchWorkflow.status if "mara" in handle.id else TwoStepSynthesisWorkflow.status)
        if st.get("stage") == stage:
            return st
        await asyncio.sleep(0.05)
    raise AssertionError(f"never reached {stage}, last {st}")


def offs(lab):
    return [c[1] for c in lab.calls if c[0] == "heater_off"]


def test_rejected_deck_photo_turns_the_heater_off():
    async def body(env, lab):
        h = await env.client.start_workflow(MaraBatchWorkflow.run, batch_input(), id=f"mara-{uuid.uuid4()}",
                                            task_queue=ORCH)
        await wait_stage(h, "awaiting_approval")
        await h.signal(MaraBatchWorkflow.approve_run, False)
        with pytest.raises(WorkflowFailureError):
            await h.result()
    lab = asyncio.run(with_lab(body))
    assert ("heater_on", HEATER_QUEUE, 100.0) in lab.calls and offs(lab) == [HEATER_QUEUE]


def test_stop_cancel_while_waiting_turns_both_heaters_off():
    async def body(env, lab):
        h = await env.client.start_workflow(
            TwoStepSynthesisWorkflow.run,
            batch_input(external_heater_celsius=150.0, drop_cast_protocol_path="drop.py"),
            id=f"twostep-{uuid.uuid4()}", task_queue=ORCH)
        await wait_stage(h, "awaiting_approval")
        await h.cancel()
        with pytest.raises(WorkflowFailureError):
            await h.result()
    lab = asyncio.run(with_lab(body))
    assert sorted(offs(lab)) == sorted([HEATER_QUEUE, EXTERNAL_HEATER_QUEUE])


def test_two_step_batch_without_the_pl_station_finishes_and_each_heater_goes_off_once():
    async def body(env, lab):
        h = await env.client.start_workflow(
            TwoStepSynthesisWorkflow.run,
            batch_input(external_heater_celsius=150.0, drop_cast_protocol_path="drop.py", characterize=False),
            id=f"twostep-{uuid.uuid4()}", task_queue=ORCH)
        await wait_stage(h, "awaiting_approval")
        await h.signal(TwoStepSynthesisWorkflow.approve_run, True)          # formulate deck photo
        for _ in range(400):                                               # then the drop-cast deck photo
            st = await h.query(TwoStepSynthesisWorkflow.status)
            if st.get("stage") == "awaiting_approval" and any(c[0] == "upload" and c[1] == "drop.py"
                                                              for c in lab.calls):
                break
            await asyncio.sleep(0.05)
        await h.signal(TwoStepSynthesisWorkflow.approve_run, True)
        films = await h.result()
        assert {f.well for f in films} == {"A1", "A2"} and all(f.status == "done" for f in films)
        assert (await h.query(TwoStepSynthesisWorkflow.status))["stage"] == "done"
    lab = asyncio.run(with_lab(body))
    assert sorted(offs(lab)) == sorted([HEATER_QUEUE, EXTERNAL_HEATER_QUEUE])   # once each, no extra
    assert [c[1] for c in lab.calls if c[0] == "play"] == [None, 1, 2]           # formulate, then film 1 (longest anneal), film 2
