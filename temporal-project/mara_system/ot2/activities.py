"""OT2 orchestration activities: the only place allowed to do real I/O against
the robot (HTTP) or a terminal (the preflight human-confirm prompt). Adapted
from the real Mara repo's mara.temporal.activities, dropping the heater step
(this pipeline doesn't drive the IKA hotplate -- see mara_ot2.py) and adding
the preflight camera-confirm gate inline (preflight_manual.py does this
synchronously before play; mara.temporal's version skips it entirely).

These always make real HTTP calls -- there's no simulated branch. To dry-run
without touching a physical robot, point ROBOT_URL at mara-mock-robot (the
FastAPI mock in the real Mara repo) instead of a real IP; it speaks the same
HTTP API.
"""

from __future__ import annotations

from pathlib import Path

from temporalio import activity

from mara_system.ot2.preflight import confirm_deck_state
from mara_system.ot2.runtime import CapyClient
from mara_system.ot2.shared import BatchRunInput, ListMarkersInput, MarkerPage, RunHandle, RunStatusInput
from mara_system.ot2.timers import TIMER_START_RE
from mara_system.ot2.shared import CommandMarker


@activity.defn(name="preflight_and_start_run")
def preflight_and_start_run(input: BatchRunInput) -> RunHandle:
    """Upload the protocol, snap a deck photo and block on human confirm
    (same gate preflight_manual.py uses), then create + play the run.

    This blocks on real terminal input, so give it a long
    start_to_close_timeout and don't let Temporal auto-retry it -- a retry
    would re-upload and re-prompt from scratch. See workflows.py.
    """
    with CapyClient(input.robot_url) as capy:
        capy.health()
        protocol = capy.upload_protocol(Path(input.protocol_path))
        activity.logger.info(f"uploaded protocol {protocol.id}")

        if not confirm_deck_state(capy, image_path=Path(input.preflight_image_path)):
            raise RuntimeError("preflight not confirmed; aborting run")

        run = capy.create_run(protocol.id)
        capy.run_action(run.id, "play")
        return RunHandle(protocol_id=protocol.id, run_id=run.id)


@activity.defn(name="get_run_status")
def get_run_status(input: RunStatusInput) -> str:
    with CapyClient(input.robot_url) as capy:
        return capy.get_run(input.run_id).status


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
    with CapyClient(input.robot_url) as capy:
        page = capy.list_commands(input.run_id, cursor=input.cursor)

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
