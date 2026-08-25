"""OT2 orchestration activities: the only place allowed to do real I/O against
the robot (HTTP). Adapted from the real Mara repo's mara.temporal.activities,
dropping the heater step (this pipeline doesn't drive the IKA hotplate -- see
mara_ot2.py) and adding the preflight camera-confirm gate (preflight_manual.py
does this synchronously before play; mara.temporal's version skips it
entirely) -- split across upload_and_snap_preflight and start_confirmed_run so
MaraBatchWorkflow can pause for a human-approval signal in between instead of
blocking a terminal on stdin.

These always make real HTTP calls -- there's no simulated branch. To dry-run
without touching a physical robot, point ROBOT_URL at mara-mock-robot (the
FastAPI mock in the real Mara repo) instead of a real IP; it speaks the same
HTTP API.
"""

from __future__ import annotations

from pathlib import Path

from temporalio import activity

from mara_system.ot2.preflight import snap_deck_photo
from mara_system.ot2.runtime import MaraClient
from mara_system.ot2.shared import (
    BatchRunInput,
    ListMarkersInput,
    MarkerPage,
    PreflightHandle,
    RunHandle,
    RunStatusInput,
    StartRunInput,
)
from mara_system.ot2.timers import TIMER_START_RE
from mara_system.ot2.shared import CommandMarker

# Must match the variable_name mara_ot2.py's add_parameters() registers via
# parameters.add_csv_file(...) -- the two can't share a Python constant since
# mara_ot2.py is uploaded standalone and runs on the robot, not imported here.
BATCH_CSV_PARAMETER_NAME = "batch_csv"

# MaraClient's own default (30s, ot2/runtime.py) is too short for
# upload_protocol/create_run specifically -- both trigger a fresh
# server-side protocol analysis on the OT-2's own (Raspberry Pi-class)
# compute, which routinely takes longer than 30s for a protocol that parses/
# validates a full CSV, and create_run's analysis can't be cached across
# calls since TwoStepSynthesisWorkflow calls it once per film with a
# different target_film_id/tip_index each time. Confirmed by a real
# httpx.ReadTimeout on create_run during a live run. Both activities are
# start_to_close_timeout'd generously at the Temporal layer already (30 min,
# see workflows.py's StartRunInput calls) and use maximum_attempts=1
# deliberately (see their own docstrings), so a timeout here loses real
# progress with no retry -- this just needs to be long enough that the HTTP
# layer isn't the thing giving up first.
SLOW_HTTP_TIMEOUT_SECONDS = 180.0


@activity.defn(name="upload_and_snap_preflight")
def upload_and_snap_preflight(input: BatchRunInput) -> PreflightHandle:
    """Upload the protocol, upload the batch CSV as a data file (referenced
    by id in start_confirmed_run's runTimeParameterFiles -- see
    MaraClient.upload_data_file), and snap a deck photo (same gate
    preflight_manual.py uses). Doesn't play yet -- MaraBatchWorkflow pauses
    on a workflow signal (approve_run) between this and start_confirmed_run
    so approval can come from a human via the Temporal UI/CLI or a
    dashboard, not a blocking terminal prompt.

    Don't let Temporal auto-retry this -- a retry would re-upload and
    re-snap from scratch.
    """
    with MaraClient(input.robot_url, timeout=SLOW_HTTP_TIMEOUT_SECONDS) as Mara:
        Mara.health()
        protocol = Mara.upload_protocol(
            Path(input.protocol_path),
            labware_paths=[Path(p) for p in input.labware_paths],
        )
        activity.logger.info(f"uploaded protocol {protocol.id}")

        data_file = Mara.upload_data_file(Path(input.samples_csv_path))
        activity.logger.info(f"uploaded batch CSV as data file {data_file.id}")

        snap_deck_photo(Mara, image_path=Path(input.preflight_image_path))
        return PreflightHandle(
            protocol_id=protocol.id,
            image_path=input.preflight_image_path,
            batch_csv_file_id=data_file.id,
        )


@activity.defn(name="start_confirmed_run")
def start_confirmed_run(input: StartRunInput) -> RunHandle:
    """Create + play a run for an already-uploaded, human-approved protocol,
    pointing its batch_csv runtime parameter at the CSV uploaded in
    upload_and_snap_preflight, plus any value parameters (e.g.
    mara_drop_cast.py's target_film_id -- see StartRunInput.run_time_parameters)
    the caller passes. Safe to call more than once against the same
    protocol_id/batch_csv_file_id with different run_time_parameters --
    TwoStepSynthesisWorkflow does exactly that, once per film, since the
    OT-2 only allows one active run at a time. Don't let Temporal auto-retry
    this -- retrying "play" after an ambiguous failure risks double-playing
    a run.
    """
    with MaraClient(input.robot_url, timeout=SLOW_HTTP_TIMEOUT_SECONDS) as Mara:
        run = Mara.create_run(
            input.protocol_id,
            run_time_parameters=input.run_time_parameters,
            run_time_parameter_files={BATCH_CSV_PARAMETER_NAME: input.batch_csv_file_id},
        )
        for labware_path in input.labware_paths:
            definition_uri = Mara.attach_labware_definition(run.id, Path(labware_path))
            activity.logger.info(f"attached labware {definition_uri} to run {run.id}")
        Mara.run_action(run.id, "play")
        return RunHandle(protocol_id=input.protocol_id, run_id=run.id)


@activity.defn(name="get_run_status")
def get_run_status(input: RunStatusInput) -> str:
    with MaraClient(input.robot_url) as Mara:
        return Mara.get_run(input.run_id).status


@activity.defn(name="list_new_markers")
def list_new_markers(input: ListMarkersInput) -> MarkerPage:
    """One page of TIMER_START markers starting at `cursor`. Checks both
    params.message (real Opentrons API) and params.text (mock) -- the
    real-vs-mock command shape difference documented in the Mara repo's
    CLAUDE.md.

    The cursor only advances past commands that have already reached a
    terminal status (succeeded/failed) -- a command still queued/running
    when polled is left for the next poll instead of being counted past,
    since OT-2 commands execute in order: if command N isn't resolved yet,
    N+1 onward can't be either. Advancing past an unresolved command would
    permanently skip it once it does succeed. In practice this race is only
    reachable when polling faster than a command resolves (a fast mock plus
    a short poll interval); real OT-2 commands resolve in well under a
    second, far faster than any real poll_interval_seconds.
    """
    with MaraClient(input.robot_url) as Mara:
        page = Mara.list_commands(input.run_id, cursor=input.cursor)

    markers: list[CommandMarker] = []
    resolved_count = 0
    for cmd in page.data:
        if cmd.status in ("queued", "running"):
            break  # not resolved yet -- recheck this one on the next poll
        resolved_count += 1
        if cmd.status != "succeeded":
            continue
        params = getattr(cmd, "params", {}) or {}
        text = params.get("message") or params.get("text") or ""
        match = TIMER_START_RE.search(text)
        if not match:
            continue
        sample_id = match.group(1)
        completed_at = getattr(cmd, "completedAt", None)
        if completed_at is None:
            continue  # marker command hasn't recorded a completion timestamp yet
        markers.append(CommandMarker(sample_id=sample_id, fired_at=completed_at))

    return MarkerPage(markers=markers, next_cursor=input.cursor + resolved_count)
