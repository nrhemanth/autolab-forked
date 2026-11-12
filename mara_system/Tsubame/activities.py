"""Tsubame gantry + Ocean HDX activities. Every activity drives real hardware;
there is no simulated mode.

Hardware sessions are opened once per worker process (worker.py) and reused.
Reconnecting per call would reset the Arduino's stepper counters (Tsubame) and
drop the captured background (Ocean HDX).

Files written under results_dir:

    _gantry_status.json          worker/gantry state, read by the web app
    <run_folder>/run.json        the scan request + status (running/completed/stopped/failed)
    <run_folder>/points.jsonl    one PLPoint per captured spectrum, appended live
    <run_folder>/<stem>.csv      wavelength_nm,intensity
    <run_folder>/<stem>.txt      same spectrum in OceanView's .txt export format

stem is PL_{well}_{sample_id}_{point} (or PL_{well}_{point} without a sample
id); point is 0 for single-point reads and 1-9 for grid points.
"""

from __future__ import annotations

import asyncio
import csv
import json
import os
import threading
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

from temporalio import activity

from mara_system.models import GRID, SCAN_MODES, SINGLE, PLPoint, ScanRequest, ScanResult, plate_wells, safe_name
from mara_system.Tsubame.ocean_hdx import OceanHDX, format_oceanview_txt
from mara_system.Tsubame.tsubame_gantry import MAX_GRID_STEP_MM, StopRequested, TsubameCharacterize

STATUS_FILE = "_gantry_status.json"
HEARTBEAT_EVERY_SECONDS = 1.0
# Peak search window: excludes the excitation line so the reported peak is the PL.
PEAK_MIN_NM = 450.0
PEAK_MAX_NM = 850.0


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _write_json(path: Path, data: dict) -> None:
    """Atomic write, so the web app never reads a half-written file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2))
    os.replace(tmp, path)


class TsubameActivities:
    """Owns the Tsubame serial session and the Ocean HDX USB session.

    connect() opens both but does NOT capture a background. That's the
    capture_background activity, triggered by a human (web app button) only
    after physically capping the probe / blocking excitation. pl_scan refuses
    to run with a spectrometer attached until a background exists at the
    current integration time.

    spectrometer_live=False (MARA_SKIP_OCEAN_HDX=1) leaves the Ocean HDX
    untouched; scans still move the gantry for real and record points with no
    spectrum, which is useful for checking positions."""

    def __init__(
        self,
        port: str,
        plate_type: str,
        results_dir: Path,
        integration_time_us: int = 500_000,
        spectrometer_live: bool = True,
    ):
        self.results_dir = results_dir
        self.plate_type = plate_type
        self.port = port
        self._gantry = TsubameCharacterize(port=port, plate_type=plate_type)
        self._spectrometer = OceanHDX(integration_time_us=integration_time_us) if spectrometer_live else None
        self._integration_time_us = integration_time_us
        self._wavelengths: list[float] | None = None
        self._background_at: str | None = None
        self._busy: str | None = None
        self._started_at = _now()
        # max_concurrent_activities=1 already serializes this queue; the lock
        # is a second guard in case that ever changes.
        self._lock = asyncio.Lock()
        try:
            from tsubame_sdk.config import PLATE_TYPES

            plate = PLATE_TYPES[plate_type]
            self._wells = plate_wells(plate.rows, plate.cols)
        except Exception:
            self._wells = plate_wells()

    # -- lifecycle -----------------------------------------------------------

    def connect(self) -> None:
        self._gantry.connect()
        if self._spectrometer is not None:
            self._spectrometer.connect()
        self._write_status()

    def close(self) -> None:
        try:
            self._gantry.close()
        finally:
            if self._spectrometer is not None:
                self._spectrometer.close()
            self._busy = None
            self._write_status(online=False)

    def _write_status(self, online: bool = True) -> None:
        _write_json(
            self.results_dir / STATUS_FILE,
            {
                "online": online,
                "worker_pid": os.getpid(),
                "worker_started_at": self._started_at,
                "updated_at": _now(),
                "port": self.port,
                "plate_type": self.plate_type,
                "wells": self._wells,
                "spectrometer_attached": self._spectrometer is not None,
                "background_captured": self._wavelengths is not None,
                "background_captured_at": self._background_at,
                "integration_time_us": self._integration_time_us,
                "last_position": self._gantry.last_position,
                "busy": self._busy,
                "max_grid_step_mm": MAX_GRID_STEP_MM,
            },
        )

    # -- spectrum helpers ----------------------------------------------------

    def _save_spectrum(self, folder: Path, stem: str, intensities: list[float]) -> Path:
        folder.mkdir(parents=True, exist_ok=True)
        csv_path = folder / f"{stem}.csv"
        with open(csv_path, "w", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(["wavelength_nm", "intensity"])
            writer.writerows(zip(self._wavelengths, intensities))
        txt_path = folder / f"{stem}.txt"
        metadata = self._spectrometer.get_metadata()
        txt_path.write_text(format_oceanview_txt(txt_path.name, metadata, self._wavelengths, intensities))
        return csv_path

    def _capture_point(self, folder: Path, well: str, point: str, sample_id: str) -> PLPoint:
        stem = f"PL_{well}_{sample_id}_{point}" if sample_id else f"PL_{well}_{point}"
        captured_at = _now()
        if self._spectrometer is None:
            return PLPoint(well=well, point=point, sample_id=sample_id, stem=stem, captured_at=captured_at)
        intensities = self._spectrometer.get_spectrum()
        path = self._save_spectrum(folder, stem, intensities)
        in_window = [i for i, w in enumerate(self._wavelengths) if PEAK_MIN_NM <= w <= PEAK_MAX_NM]
        if in_window:
            peak_i = max(in_window, key=lambda i: intensities[i])
            peak_intensity, peak_wavelength = intensities[peak_i], self._wavelengths[peak_i]
        else:
            peak_intensity, peak_wavelength = None, None
        return PLPoint(
            well=well,
            point=point,
            sample_id=sample_id,
            stem=stem,
            captured_at=captured_at,
            peak_wavelength_nm=peak_wavelength,
            peak_intensity=peak_intensity,
            spectrum_path=str(path),
        )

    # -- activities ----------------------------------------------------------

    @activity.defn(name="capture_background")
    async def capture_background(self, integration_time_us: int | None = None) -> dict:
        """Capture the Ocean HDX dark spectrum. Only run after a human has
        capped the probe / blocked excitation. If integration_time_us is
        given, the spectrometer is switched to it first (a background is only
        valid at the integration time it was taken at)."""
        if self._spectrometer is None:
            raise RuntimeError("capture_background needs the Ocean HDX (worker started with MARA_SKIP_OCEAN_HDX=1).")

        def _do() -> None:
            if integration_time_us and integration_time_us != self._spectrometer.integration_time_us:
                self._spectrometer.set_integration_time(int(integration_time_us))
            self._spectrometer.capture_background()

        async with self._lock:
            await asyncio.to_thread(_do)
        self._integration_time_us = self._spectrometer.integration_time_us
        self._wavelengths = self._spectrometer.get_wavelengths()
        self._background_at = _now()
        self._write_status()
        activity.logger.info(f"[Tsubame] background captured at {self._integration_time_us} us")
        return {"integration_time_us": self._integration_time_us, "captured_at": self._background_at}

    @activity.defn(name="park_gantry")
    async def park_gantry(self) -> str:
        """Home waypoint, then the true (0, 0) park position."""
        async with self._lock:
            await asyncio.to_thread(self._gantry.park)
        self._write_status()
        activity.logger.info("[Tsubame] gantry parked")
        return "parked"

    @activity.defn(name="zero_gantry")
    async def zero_gantry(self) -> str:
        """Re-anchor the gantry origin where it physically is (no motion).
        Only after pushing it by hand to the hard-stop corner. Not exposed in
        the web app; no workflow calls it."""
        async with self._lock:
            await asyncio.to_thread(self._gantry.zero)
        self._write_status()
        return "zeroed"

    @activity.defn(name="pl_scan")
    async def pl_scan(self, req: ScanRequest) -> ScanResult:
        """Single-point or 3x3-grid PL collection over req.wells, in the order
        given. Cancelling the activity (the web app's Stop button) stops after
        the current point; the gantry still returns home (and parks, for
        grid), then the activity reports cancelled."""
        folder_name = safe_name(req.run_folder)
        if not folder_name or folder_name != req.run_folder:
            raise ValueError(f"invalid run folder {req.run_folder!r}")
        if req.mode not in SCAN_MODES:
            raise ValueError(f"mode must be one of {SCAN_MODES}, got {req.mode!r}")
        if not req.wells:
            raise ValueError("no wells selected")
        bad = [w for w in req.wells if w not in self._wells]
        if bad:
            raise ValueError(f"unknown well(s) for {self.plate_type}: {', '.join(bad)}")
        if len(set(req.wells)) != len(req.wells):
            raise ValueError("duplicate wells in request")
        if req.mode == GRID and not 0 < req.grid_step_mm <= MAX_GRID_STEP_MM:
            raise ValueError(f"grid step must be in (0, {MAX_GRID_STEP_MM}] mm")
        if self._spectrometer is not None and (self._wavelengths is None or not self._spectrometer.has_background):
            raise RuntimeError(
                "Ocean HDX background not captured yet. Cap the probe and press "
                "'Capture background' before collecting PL."
            )

        sample_ids = [safe_name(s) for s in (req.sample_ids or [])]
        sample_ids += [""] * (len(req.wells) - len(sample_ids))
        sample_by_well = dict(zip(req.wells, sample_ids))
        folder = self.results_dir / folder_name
        folder.mkdir(parents=True, exist_ok=True)
        points_per_well = 9 if req.mode == GRID else 1
        total = points_per_well * len(req.wells)
        start = _now()
        run_info = {
            "workflow_id": activity.info().workflow_id,
            "mode": req.mode,
            "wells": req.wells,
            "sample_ids": sample_ids,
            "grid_step_mm": req.grid_step_mm if req.mode == GRID else None,
            "plate_type": self.plate_type,
            "integration_time_us": self._integration_time_us,
            "background_captured_at": self._background_at,
            "spectrometer_attached": self._spectrometer is not None,
            "total_points": total,
            "start_time": start,
            "end_time": None,
            "status": "running",
            "error": None,
        }
        _write_json(folder / "run.json", run_info)

        points: list[PLPoint] = []
        progress = {"done": 0, "total": total, "well": None, "point": None}
        stop = threading.Event()
        jsonl = folder / "points.jsonl"

        def _record(p: PLPoint) -> None:
            points.append(p)
            with open(jsonl, "a") as f:
                f.write(json.dumps(asdict(p)) + "\n")
            progress.update(done=len(points), well=p.well, point=p.point)
            peak = f"{p.peak_intensity:.1f} @ {p.peak_wavelength_nm:.1f} nm" if p.peak_intensity is not None else "no spectrum"
            activity.logger.info(f"[Tsubame] {p.well} point {p.point}: {peak}")

        def _do() -> None:
            if req.mode == SINGLE:
                self._gantry.sweep_single(
                    req.wells,
                    lambda well: _record(self._capture_point(folder, well, "0", sample_by_well[well])),
                    should_stop=stop.is_set,
                )
            else:
                self._gantry.sweep_grid(
                    req.wells,
                    lambda well, point: _record(self._capture_point(folder, well, point, sample_by_well[well])),
                    step_mm=req.grid_step_mm,
                    should_stop=stop.is_set,
                )

        def _finish(status: str, error: str | None = None) -> None:
            run_info.update(status=status, end_time=_now(), error=error, captured_points=len(points))
            _write_json(folder / "run.json", run_info)
            self._busy = None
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
                # Let the sweep stop at the next point boundary and bring the
                # gantry back home/park before reporting cancelled. The thread
                # can't be interrupted mid-move anyway.
                stop.set()
                while not task.done():
                    try:
                        await asyncio.wait({task})
                    except asyncio.CancelledError:
                        continue
                exc = task.exception()
                if exc is not None and not isinstance(exc, StopRequested):
                    _finish("failed", f"{type(exc).__name__}: {exc}")
                    raise exc
                _finish("stopped")
                raise
            except Exception as exc:
                _finish("failed", f"{type(exc).__name__}: {exc}")
                raise
        _finish("completed")
        return ScanResult(run_folder=folder_name, mode=req.mode, points=points, start_time=start, end_time=_now())
