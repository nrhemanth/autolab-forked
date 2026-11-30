"""OT-2 activities: the only code that talks HTTP to the robot.

Every call is a real request to ROBOT_URL; there is no simulated mode. To
dry-run without a physical robot, point ROBOT_URL at mara-mock-robot (the
FastAPI mock in the Mara repo), which speaks the same HTTP API.

Files written under results_dir:

    _ot2_status.json                 robot reachability/lights/current run, read by the web app
    ot2/<run_folder>/<photo_name>    deck photo taken before each protocol is played

The web app writes ot2/<run_folder>/batch.csv and request.json; this module
only reads the CSV.
"""

from __future__ import annotations

import asyncio
import os
import threading
from datetime import datetime, timezone
from pathlib import Path

from temporalio import activity

from mara_system.jsonio import write_status
from mara_system.models import DROP_CAST_PROTOCOL, FORMULATE_PROTOCOLS, safe_name
from mara_system.ot2.progress import RunTracker
from mara_system.ot2.runtime import TERMINAL_STATUSES, MaraClient
from mara_system.ot2.shared import (
    CommandMarker,
    ListMarkersInput,
    MarkerPage,
    PreflightHandle,
    PrepareInput,
    RunState,
    StartRunInput,
)
from mara_system.ot2.timers import TIMER_START_RE

STATUS_FILE = "_ot2_status.json"
PROTOCOL_DIR = Path(__file__).resolve().parents[1] / "robot_protocols" / "protocols" / "synthesis"
LABWARE_DIR = PROTOCOL_DIR / "labware"
ALLOWED_PROTOCOLS = set(FORMULATE_PROTOCOLS) | {DROP_CAST_PROTOCOL}
ALLOWED_LABWARE = {name for names in FORMULATE_PROTOCOLS.values() for name in names}
# Must match the variable_name the protocols register with add_csv_file().
BATCH_CSV_PARAMETER_NAME = "batch_csv"
# Protocol upload and create_run both trigger an analysis on the robot's own
# Raspberry Pi-class computer, which routinely takes longer than the
# client's 30 s default (a real httpx.ReadTimeout on create_run, Q2D runs).
SLOW_HTTP_TIMEOUT_SECONDS = 180.0
STATUS_POLL_SECONDS = 10.0
# While a run is playing, poll faster so the web app's live deck view keeps up.
ACTIVE_STATUS_POLL_SECONDS = 2.0
COMMAND_PAGE_LENGTH = 200
MAX_COMMAND_PAGES_PER_POLL = 10


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()




def _run_errors(run) -> list[str]:
    return [str(e.get("detail") or e.get("errorType") or e) for e in (run.errors or [])]


class OT2Activities:
    def __init__(self, robot_url: str, results_dir: Path):
        self.robot_url = robot_url
        self.results_dir = results_dir
        self._started_at = _now()
        self._status_lock = threading.Lock()
        self._busy: str | None = None
        # Live deck view: one tracker for the robot's current run.
        self._tracker_lock = threading.Lock()
        self._tracker: RunTracker | None = None

    def _client(self, slow: bool = False) -> MaraClient:
        return MaraClient(self.robot_url, timeout=SLOW_HTTP_TIMEOUT_SECONDS if slow else 30.0)

    def _run_folder(self, run_folder: str) -> Path:
        if not run_folder or safe_name(run_folder) != run_folder:
            raise ValueError(f"invalid run folder {run_folder!r}")
        return self.results_dir / "ot2" / run_folder

    # -- status file ---------------------------------------------------------

    def write_status(self, online: bool = True) -> dict:
        """Ask the robot for health, lights and its current run, and write
        _ot2_status.json. Read-only on the robot. Called from a background
        thread every STATUS_POLL_SECONDS and after every action."""
        info: dict = {
            "online": online,
            "worker_pid": os.getpid(),
            "worker_started_at": self._started_at,
            "updated_at": _now(),
            "robot_url": self.robot_url,
            "busy": self._busy,
            "reachable": False,
            "robot_name": None,
            "lights": None,
            "current_run": None,
            "error": None,
        }
        if online:
            try:
                with MaraClient(self.robot_url, timeout=5.0) as c:
                    health = c.health()
                    info["robot_name"] = health.get("name")
                    info["reachable"] = True
                    info["lights"] = c.get_lights()
                    run = c.get_current_run()
                    if run is not None:
                        info["current_run"] = {"id": run.id, "status": run.status}
                        # Best effort: the live deck view must never break the status file.
                        try:
                            info["run_progress"] = self._track(c, run.id)
                        except Exception as exc:
                            info["run_progress_error"] = f"{type(exc).__name__}: {exc}"
            except Exception as exc:
                info["error"] = f"{type(exc).__name__}: {exc}"
        with self._status_lock:
            write_status(self.results_dir / STATUS_FILE, info)
        return info

    def _track(self, c: MaraClient, run_id: str) -> dict:
        """Fold the run's new commands into its RunTracker (read-only:
        GET /runs/{id}/commands) and return the live-view snapshot."""
        with self._tracker_lock:
            if self._tracker is None or self._tracker.run_id != run_id:
                self._tracker = RunTracker(run_id)
            t = self._tracker
            for _ in range(MAX_COMMAND_PAGES_PER_POLL):
                start = t.cursor
                page = c.list_commands(run_id, cursor=start, page_length=COMMAND_PAGE_LENGTH)
                t.feed([cmd.model_dump() for cmd in page.data], start)
                total = int(page.meta.get("totalLength") or 0)
                if t.cursor == start or t.cursor >= total:
                    break
            snap = t.snapshot()
            snap["commands_total"] = total
            return snap

    async def poll_status_forever(self) -> None:
        while True:
            info = await asyncio.to_thread(self.write_status)
            run = info.get("current_run") or {}
            active = run and run.get("status") not in TERMINAL_STATUSES and run.get("status") != "idle"
            await asyncio.sleep(ACTIVE_STATUS_POLL_SECONDS if active else STATUS_POLL_SECONDS)

    def _require_idle(self, c: MaraClient) -> None:
        run = c.get_current_run()
        if run is not None and run.status not in TERMINAL_STATUSES:
            raise RuntimeError(
                f"The OT-2 already has an active run ({run.id}, {run.status}). "
                "Stop it from this app or the Opentrons App first."
            )

    # -- protocol runs -------------------------------------------------------

    @activity.defn(name="ot2_prepare")
    async def prepare(self, inp: PrepareInput) -> PreflightHandle:
        """Upload the protocol and the batch CSV, then take a deck photo. Does
        not play anything: the workflow waits for a human to approve the
        photo first. Not retried: a retry would upload and photograph again."""
        if inp.protocol not in ALLOWED_PROTOCOLS:
            raise ValueError(f"unknown protocol {inp.protocol!r}")
        bad = [name for name in inp.labware if name not in ALLOWED_LABWARE]
        if bad:
            raise ValueError(f"unknown labware {bad}")
        if safe_name(inp.photo_name) != inp.photo_name:
            raise ValueError(f"invalid photo name {inp.photo_name!r}")
        folder = self._run_folder(inp.run_folder)
        csv_path = folder / "batch.csv"
        if not csv_path.is_file():
            raise FileNotFoundError(f"batch CSV not found: {csv_path}")

        def _do() -> PreflightHandle:
            with self._client(slow=True) as c:
                c.health()
                protocol = c.upload_protocol(PROTOCOL_DIR / inp.protocol, labware_paths=[LABWARE_DIR / n for n in inp.labware])
                activity.logger.info(f"[OT-2] uploaded {inp.protocol} as {protocol.id}")
                data_file = c.upload_data_file(csv_path)
                activity.logger.info(f"[OT-2] uploaded batch CSV as {data_file.id}")
                (folder / inp.photo_name).write_bytes(c.take_picture())
                return PreflightHandle(protocol_id=protocol.id, batch_csv_file_id=data_file.id, photo_name=inp.photo_name)

        self._busy = f"preparing {inp.protocol}"
        try:
            return await asyncio.to_thread(_do)
        finally:
            self._busy = None
            await asyncio.to_thread(self.write_status)

    @activity.defn(name="ot2_start_run")
    async def start_run(self, inp: StartRunInput) -> RunState:
        """Create and play a run of an uploaded, human-approved protocol.
        Refuses if the robot already has an active run. Not retried: retrying
        "play" after an ambiguous failure could play a run twice."""

        def _do() -> RunState:
            with self._client(slow=True) as c:
                self._require_idle(c)
                run = c.create_run(
                    inp.protocol_id,
                    run_time_parameters=inp.run_time_parameters,
                    run_time_parameter_files={BATCH_CSV_PARAMETER_NAME: inp.batch_csv_file_id},
                )
                for name in inp.labware:
                    if name not in ALLOWED_LABWARE:
                        raise ValueError(f"unknown labware {name!r}")
                    uri = c.attach_labware_definition(run.id, LABWARE_DIR / name)
                    activity.logger.info(f"[OT-2] attached {uri} to run {run.id}")
                c.run_action(run.id, "play")
                activity.logger.info(f"[OT-2] playing run {run.id} {inp.run_time_parameters or ''}")
                return RunState(run_id=run.id, status="running")

        try:
            return await asyncio.to_thread(_do)
        finally:
            await asyncio.to_thread(self.write_status)

    @activity.defn(name="ot2_run_state")
    async def run_state(self, run_id: str) -> RunState:
        def _do() -> RunState:
            with self._client() as c:
                run = c.get_run(run_id)
                return RunState(run_id=run.id, status=run.status, errors=_run_errors(run))

        return await asyncio.to_thread(_do)

    @activity.defn(name="ot2_list_markers")
    async def list_markers(self, inp: ListMarkersInput) -> MarkerPage:
        """One page of TIMER_START markers from `cursor` on. The cursor only
        moves past commands that have finished: OT-2 commands run in order,
        so skipping a queued/running one would lose its marker for good.
        Reads params.message (real robot) and params.text (mock)."""

        def _do() -> MarkerPage:
            with self._client() as c:
                page = c.list_commands(inp.run_id, cursor=inp.cursor)
            markers: list[CommandMarker] = []
            resolved = 0
            for cmd in page.data:
                if cmd.status in ("queued", "running"):
                    break
                resolved += 1
                if cmd.status != "succeeded":
                    continue
                params = getattr(cmd, "params", {}) or {}
                match = TIMER_START_RE.search(params.get("message") or params.get("text") or "")
                completed_at = getattr(cmd, "completedAt", None)
                if match and completed_at:
                    markers.append(CommandMarker(sample_id=match.group(1), fired_at=completed_at))
            return MarkerPage(markers=markers, next_cursor=inp.cursor + resolved)

        return await asyncio.to_thread(_do)

    @activity.defn(name="ot2_stop_run")
    async def stop_run(self, run_id: str) -> str:
        """Stop a run (the OT-2 halts, it does not finish the current step).
        run_id "" means the robot's current run. No-op if the run already
        ended or there is none."""

        def _do() -> str:
            with self._client() as c:
                run = c.get_run(run_id) if run_id else c.get_current_run()
                if run is None:
                    return "no active run"
                if run.status in TERMINAL_STATUSES:
                    return run.status
                c.run_action(run.id, "stop")
                activity.logger.info(f"[OT-2] stop requested for run {run.id}")
                return "stop-requested"

        try:
            return await asyncio.to_thread(_do)
        finally:
            await asyncio.to_thread(self.write_status)

    # -- manual controls -----------------------------------------------------

    @activity.defn(name="ot2_home")
    async def home(self) -> str:
        """Home every axis. Refuses while a run is active."""

        def _do() -> None:
            with self._client(slow=True) as c:
                self._require_idle(c)
                c.home()

        self._busy = "homing"
        try:
            await asyncio.to_thread(_do)
        finally:
            self._busy = None
            await asyncio.to_thread(self.write_status)
        activity.logger.info("[OT-2] homed")
        return "homed"

    @activity.defn(name="ot2_set_lights")
    async def set_lights(self, on: bool) -> bool:
        def _do() -> bool:
            with self._client() as c:
                return c.set_lights(on)

        try:
            return await asyncio.to_thread(_do)
        finally:
            await asyncio.to_thread(self.write_status)
