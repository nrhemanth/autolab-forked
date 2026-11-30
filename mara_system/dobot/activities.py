"""Dobot E6 activities. Every activity drives the real arm; there is no
simulated mode.

The connection is opened once per worker process (worker.py) and reused.
The DobotE6 socket is not thread-safe, so nothing polls the arm in the
background: the status file is only refreshed after an action, or when the
web app asks for it (dobot_status).

Files written under results_dir:

    _dobot_status.json                 worker/arm state, read by the web app
    transfers/<run_folder>/run.json    the request + status (running/completed/stopped/failed)
    transfers/<run_folder>/moves.jsonl one TransferRecord per finished move, appended live

The Dobot and the Tsubame gantry don't coordinate. The Q2D runs confirmed
(2026-08-17) that no transfer leg comes near the gantry probe, and the
characterization plate is placed on the gantry by hand. If the layout
changes, that has to be re-checked before running both at once.
"""

from __future__ import annotations

import asyncio
import json
import os
import threading
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

from temporalio import activity

from mara_system.dobot.dobot import ROBOT_MODES, DobotTransfer
from mara_system.jsonio import write_json, write_status
from mara_system.models import (
    FILM_WELLS,
    MAX_TRANSFER_DELAY_SECONDS,
    TRANSFER_MOVES,
    TransferRecord,
    TransferRequest,
    TransferResult,
    safe_name,
)

STATUS_FILE = "_dobot_status.json"
HEARTBEAT_EVERY_SECONDS = 1.0


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()




class _StopRequested(Exception):
    pass


class DobotActivities:
    def __init__(self, ip: str, results_dir: Path):
        self.ip = ip
        self.results_dir = results_dir
        self._arm = DobotTransfer(ip=ip)
        self._started_at = _now()
        self._busy: str | None = None
        self._last_action: str | None = None
        self._last_error: str | None = None
        self._arm_state: dict = {}
        # max_concurrent_activities=1 already serializes this queue; the lock
        # is a second guard in case that ever changes.
        self._lock = asyncio.Lock()

    # -- lifecycle -----------------------------------------------------------

    def connect(self) -> None:
        """PowerOn + EnableRobot. Doesn't move the arm."""
        self._arm.connect()
        self._refresh_arm_state()
        self._write_status()

    def close(self) -> None:
        try:
            self._arm.close()
        finally:
            self._busy = None
            self._write_status(online=False)

    def _refresh_arm_state(self) -> None:
        try:
            state = self._arm.read_status()
            state["mode_label"] = ROBOT_MODES.get(state.get("mode") or "", "unknown")
            state["read_at"] = _now()
            self._arm_state = state
        except Exception as exc:
            self._arm_state = {"error": f"{type(exc).__name__}: {exc}", "read_at": _now()}

    def _write_status(self, online: bool = True) -> None:
        write_status(
            self.results_dir / STATUS_FILE,
            {
                "online": online,
                "worker_pid": os.getpid(),
                "worker_started_at": self._started_at,
                "updated_at": _now(),
                "ip": self.ip,
                "busy": self._busy,
                "last_action": self._last_action,
                "last_error": self._last_error,
                "arm": self._arm_state,
                "wells": FILM_WELLS,
            },
        )

    async def _single(self, label: str, fn) -> None:
        """Run one short arm action in a thread, then refresh the status."""
        async with self._lock:
            self._busy = label
            self._write_status()
            try:
                await asyncio.to_thread(fn)
                self._last_action, self._last_error = f"{label} ({_now()})", None
            except Exception as exc:
                self._last_error = f"{label}: {type(exc).__name__}: {exc}"
                raise
            finally:
                self._busy = None
                await asyncio.to_thread(self._refresh_arm_state)
                self._write_status()

    # -- manual controls -----------------------------------------------------

    @activity.defn(name="dobot_status")
    async def status(self) -> dict:
        async with self._lock:
            await asyncio.to_thread(self._refresh_arm_state)
            self._write_status()
            return self._arm_state

    @activity.defn(name="dobot_home")
    async def home(self) -> str:
        await self._single("home", self._arm.home)
        return "home"

    @activity.defn(name="dobot_clear_alarm")
    async def clear_alarm(self) -> str:
        await self._single("clear alarm", self._arm.clear_alarm)
        return "cleared"

    @activity.defn(name="dobot_gripper")
    async def gripper(self, open_: bool) -> str:
        await self._single("open gripper" if open_ else "close gripper", lambda: self._arm.set_gripper(open_))
        return "open" if open_ else "closed"

    # -- transfers -----------------------------------------------------------

    @activity.defn(name="dobot_transfer")
    async def transfer(self, req: TransferRequest) -> TransferResult:
        """Run req.move for each well, in the order given. Cancelling (the web
        app's Stop button) lets the current film finish its move (the arm
        can't be interrupted safely mid-transfer, and every move ends at
        start_pos), then reports cancelled."""
        folder_name = safe_name(req.run_folder)
        if not folder_name or folder_name != req.run_folder:
            raise ValueError(f"invalid run folder {req.run_folder!r}")
        if req.move not in TRANSFER_MOVES:
            raise ValueError(f"unknown move {req.move!r}")
        if not req.wells:
            raise ValueError("no wells selected")
        bad = [w for w in req.wells if w not in FILM_WELLS]
        if bad:
            raise ValueError(f"unknown well(s): {', '.join(bad)}")
        if len(set(req.wells)) != len(req.wells):
            raise ValueError("duplicate wells in request")
        due = [float(s) for s in (req.due_seconds or [])]
        if due:
            if len(due) != len(req.wells):
                raise ValueError("due_seconds must have one entry per well")
            if any(not (0 <= s <= MAX_TRANSFER_DELAY_SECONDS) for s in due):
                raise ValueError(f"pickup times must be between 0 and {MAX_TRANSFER_DELAY_SECONDS} s")
            if any(b < a for a, b in zip(due, due[1:])):
                raise ValueError("wells must be in pickup-time order")

        sample_ids = [safe_name(s) for s in (req.sample_ids or [])]
        sample_ids += [""] * (len(req.wells) - len(sample_ids))
        folder = self.results_dir / "transfers" / folder_name
        folder.mkdir(parents=True, exist_ok=True)
        t_start = datetime.now(timezone.utc)
        start = t_start.isoformat()
        due_at = [t_start + timedelta(seconds=s) for s in due] if due else [None] * len(req.wells)
        run_info = {
            "workflow_id": activity.info().workflow_id,
            "move": req.move,
            "move_label": TRANSFER_MOVES[req.move],
            "wells": req.wells,
            "sample_ids": sample_ids,
            "total": len(req.wells),
            "start_time": start,
            "end_time": None,
            "status": "running",
            "current_well": None,
            # Timed runs: per-well due times, and "waiting"/"moving" for current_well.
            "due_seconds": due or None,
            "due_times": [d.isoformat() for d in due_at] if due else None,
            "phase": None,
            "error": None,
        }
        write_json(folder / "run.json", run_info)

        records: list[TransferRecord] = []
        progress = {"done": 0, "total": len(req.wells), "well": None, "phase": None}
        stop = threading.Event()

        def _set_phase(well: str, phase: str, busy: str) -> None:
            progress.update(well=well, phase=phase)
            run_info.update(current_well=well, phase=phase)
            write_json(folder / "run.json", run_info)
            self._busy = busy
            self._write_status()

        def _do() -> None:
            for well, sample_id, due_time in zip(req.wells, sample_ids, due_at):
                if stop.is_set():
                    raise _StopRequested()
                if due_time is not None and datetime.now(timezone.utc) < due_time:
                    # No film in the gripper while waiting, so Stop ends the run at once.
                    _set_phase(well, "waiting", f"{folder_name}: waiting for {well} (due {due_time.isoformat()})")
                    activity.logger.info(f"[DOBOT] {req.move} {well}: waiting until {due_time.isoformat()}")
                    while (left := (due_time - datetime.now(timezone.utc)).total_seconds()) > 0:
                        if stop.wait(min(left, 1.0)):
                            raise _StopRequested()
                _set_phase(well, "moving", folder_name)
                t0 = datetime.now(timezone.utc)
                activity.logger.info(f"[DOBOT] {req.move} {well}: starting")
                self._arm.run_move(req.move, well)
                t1 = datetime.now(timezone.utc)
                rec = TransferRecord(
                    well=well,
                    sample_id=sample_id,
                    move=req.move,
                    start_time=t0.isoformat(),
                    end_time=t1.isoformat(),
                    duration_seconds=(t1 - t0).total_seconds(),
                    due_time=due_time.isoformat() if due_time else None,
                    late_seconds=max(0.0, (t0 - due_time).total_seconds()) if due_time else None,
                )
                records.append(rec)
                with open(folder / "moves.jsonl", "a") as f:
                    f.write(json.dumps(asdict(rec)) + "\n")
                progress["done"] = len(records)
                activity.logger.info(f"[DOBOT] {req.move} {well}: done in {rec.duration_seconds:.1f} s")

        def _finish(status: str, error: str | None = None) -> None:
            run_info.update(status=status, end_time=_now(), error=error, done=len(records), current_well=None, phase=None)
            write_json(folder / "run.json", run_info)
            self._busy = None
            self._last_action = f"{TRANSFER_MOVES[req.move]}: {len(records)}/{len(req.wells)} ({status})"
            self._last_error = error
            self._refresh_arm_state()
            self._write_status()

        async with self._lock:
            self._busy = folder_name
            self._write_status()
            task = asyncio.ensure_future(asyncio.to_thread(_do))
            try:
                while not task.done():
                    activity.heartbeat(dict(progress))
                    await asyncio.wait({task}, timeout=HEARTBEAT_EVERY_SECONDS)
                task.result()
            except asyncio.CancelledError:
                stop.set()
                while not task.done():
                    try:
                        await asyncio.wait({task})
                    except asyncio.CancelledError:
                        continue
                exc = task.exception()
                if exc is not None and not isinstance(exc, _StopRequested):
                    _finish("failed", f"{type(exc).__name__}: {exc}")
                    raise exc
                _finish("stopped")
                raise
            except Exception as exc:
                _finish("failed", f"{type(exc).__name__}: {exc}")
                raise
        _finish("completed")
        return TransferResult(run_folder=folder_name, move=req.move, records=records, start_time=start, end_time=_now())
