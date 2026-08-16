"""Tsuru-facing activities.

characterize_film/characterize_film_grid wire to the real Tsuru gantry +
Ocean HDX spectrometer drivers (this package); camera_capture wires to a USB
webcam via camera.py. All are gated by a `live` flag so the exact same
workflow code can run as a safe dry-run simulation or drive real hardware.

All real hardware connections are opened once per worker process (see
worker.py) and reused across every film in a run, not reconnected per
activity call -- reconnecting per call is actively wrong for Tsuru (resets
the Arduino's calibrated state, see tsuru_gantry.py) and for Ocean HDX
(would lose the captured background).

See mara_system/dobot/activities.py for the Dobot counterpart
(transfer_film) and mara_system/activities.py for the OT2 synthesize_film
stub.
"""

from __future__ import annotations

import asyncio
import csv
import random
import time
from datetime import datetime, timezone
from pathlib import Path

import cv2
from temporalio import activity

from mara_system.models import StageResult
from mara_system._robots.tests import tsuru_test
from mara_system.tsuru.camera import DEFAULT_CAMERA_INDEX, WARMUP_SECONDS, LiveFrameGrabber, apply_zoom, open_camera
from mara_system.tsuru.tsuru_gantry import TsuruCharacterize
from mara_system.tsuru.ocean_hdx import OceanHDX, format_oceanview_txt


async def _simulate_stage(well: str, robot: str, min_seconds: float, max_seconds: float, detail: str) -> StageResult:
    start = datetime.now(timezone.utc)
    duration = random.uniform(min_seconds, max_seconds)
    activity.logger.info(f"[{robot}] (simulated) starting {well} (est {duration:.1f}s)")
    await asyncio.sleep(duration)
    end = datetime.now(timezone.utc)
    activity.logger.info(f"[{robot}] (simulated) finished {well} in {duration:.1f}s")
    return StageResult(
        well=well,
        start_time=start.isoformat(),
        end_time=end.isoformat(),
        duration_seconds=duration,
        detail=detail,
    )


class TsuruActivities:
    """Owns one persistent Tsuru serial session, Ocean HDX USB session, and
    (optionally) a USB webcam session for the whole worker process. When
    live, connect() does the one-time interactive background calibration
    (cap the probe, press Enter) before any well is processed -- every
    characterize_film/characterize_film_grid call afterwards is
    dark-corrected against that background.

    `spectrometer_live` is independent of `live` so the gantry can be driven
    for real (moves, park) while the Ocean HDX -- a separate USB device --
    stays untouched: no connect(), no background-calibration prompt, no
    get_spectrum() call. Useful for testing the gantry/collision-avoidance
    wiring when the spectrometer isn't physically attached.

    `camera_live` is independent of both -- camera_capture only runs for
    real when it's set; otherwise it simulates like the other activities do
    when `live` is off."""

    def __init__(
        self,
        port: str,
        plate_type: str,
        live: bool,
        results_dir: Path,
        arm_lock: asyncio.Lock,
        integration_time_us: int = 500_000,
        spectrometer_live: bool = True,
        camera_live: bool = False,
        camera_index: int = DEFAULT_CAMERA_INDEX,
        camera_zoom: float | None = None,
    ):
        self.live = live
        self.results_dir = results_dir
        self._gantry = TsuruCharacterize(port=port, plate_type=plate_type) if live else None
        self._spectrometer = OceanHDX(integration_time_us=integration_time_us) if live and spectrometer_live else None
        self._wavelengths: list[float] | None = None
        self._arm_lock = arm_lock
        self._camera_live = live and camera_live
        self._camera_index = camera_index
        self._camera_zoom = camera_zoom
        self._camera: cv2.VideoCapture | None = None
        self._camera_grabber: LiveFrameGrabber | None = None

    def connect(self) -> None:
        if self._gantry is not None:
            self._gantry.connect()
        if self._spectrometer is not None:
            self._spectrometer.connect()
            input("Cap the probe / block excitation, then press Enter to capture background...")
            self._spectrometer.capture_background()
            self._wavelengths = self._spectrometer.get_wavelengths()
        if self._camera_live:
            self._camera = open_camera(self._camera_index)
            self._camera_grabber = LiveFrameGrabber(self._camera)
            self._camera_grabber.start()
            if self._camera_zoom is not None:
                apply_zoom(self._camera, self._camera_zoom)
            time.sleep(WARMUP_SECONDS)

    def close(self) -> None:
        if self._gantry is not None:
            self._gantry.close()
        if self._spectrometer is not None:
            self._spectrometer.close()
        if self._camera_grabber is not None:
            self._camera_grabber.stop()
        if self._camera is not None:
            self._camera.release()
            self._camera = None

    def _write_spectrum_csv(self, stem: str, intensities: list[float]) -> Path:
        self.results_dir.mkdir(parents=True, exist_ok=True)
        path = self.results_dir / f"{stem}.csv"
        with open(path, "w", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(["wavelength_nm", "intensity"])
            writer.writerows(zip(self._wavelengths, intensities))
        return path

    def _write_spectrum_txt(self, stem: str, intensities: list[float]) -> Path:
        """Companion OceanView-format .txt export alongside the CSV -- see
        ocean_hdx.py::format_oceanview_txt."""
        self.results_dir.mkdir(parents=True, exist_ok=True)
        path = self.results_dir / f"{stem}.txt"
        metadata = self._spectrometer.get_metadata()
        path.write_text(format_oceanview_txt(path.name, metadata, self._wavelengths, intensities))
        return path

    def park_for_transfer(self) -> None:
        """Called by DobotActivities (holding arm_lock) before transferring
        into a DANGER_WELLS well, so the probe is clear before the arm
        moves in."""
        self._gantry.park()

    @activity.defn(name="characterize_film")
    async def characterize_film(self, well: str) -> StageResult:
        if not self.live:
            return await _simulate_stage(well, "Tsuru", 3, 8, "characterized")

        start = datetime.now(timezone.utc)
        activity.logger.info(f"[Tsuru] starting {well}")

        if self._spectrometer is None:
            # No Ocean HDX attached -- move the gantry for real (still
            # shares arm_lock with DobotActivities.transfer_film) but skip
            # spectrum capture entirely.
            async with self._arm_lock:
                await asyncio.to_thread(self._gantry.characterize, well)
            end = datetime.now(timezone.utc)
            activity.logger.info(f"[Tsuru] finished {well} (no spectrometer attached, spectrum skipped)")
            return StageResult(
                well=well,
                start_time=start.isoformat(),
                end_time=end.isoformat(),
                duration_seconds=(end - start).total_seconds(),
                detail="characterized (no spectrometer)",
            )

        def _do() -> list[float]:
            self._gantry.characterize(well)
            return self._spectrometer.get_spectrum()

        # Shared with DobotActivities.transfer_film: don't move the probe
        # while the Dobot arm is mid-transfer into a DANGER_WELLS well.
        async with self._arm_lock:
            intensities = await asyncio.to_thread(_do)
        end = datetime.now(timezone.utc)

        spectrum_path = self._write_spectrum_csv(well, intensities)
        self._write_spectrum_txt(well, intensities)
        peak_intensity = max(intensities)
        peak_wavelength = self._wavelengths[intensities.index(peak_intensity)]
        activity.logger.info(
            f"[Tsuru] finished {well}: peak={peak_intensity:.1f} at {peak_wavelength:.1f} nm"
        )

        return StageResult(
            well=well,
            start_time=start.isoformat(),
            end_time=end.isoformat(),
            duration_seconds=(end - start).total_seconds(),
            detail="characterized",
            peak_wavelength_nm=peak_wavelength,
            peak_intensity=peak_intensity,
            spectrum_path=str(spectrum_path),
        )

    @activity.defn(name="characterize_film_grid")
    async def characterize_film_grid(self, well: str) -> list[StageResult]:
        """9-point 3x3 PL grid scan of `well` (10mm spacing, numbered 1-9
        like a numpad, 5 = center) -- for wells where the film doesn't
        reliably end up centered. Ported from the standalone
        characterize/tsuru_pl_grid_scan.py script; see
        TsuruCharacterize.characterize_grid for the scratch-PlateType
        mechanics. Returns one StageResult per grid point (well field is
        "{well}_{point}", e.g. "A1_5"), each with its own CSV/.txt file."""
        if not self.live:
            return [
                await _simulate_stage(f"{well}_{point}", "Tsuru-grid", 1, 3, "characterized")
                for point in range(1, 10)
            ]
        if self._spectrometer is None:
            raise RuntimeError("characterize_film_grid requires an attached Ocean HDX spectrometer.")

        results: list[StageResult] = []

        def _on_point(point: str) -> None:
            point_start = datetime.now(timezone.utc)
            stem = f"{well}_{point}"
            intensities = self._spectrometer.get_spectrum()
            point_end = datetime.now(timezone.utc)
            spectrum_path = self._write_spectrum_csv(stem, intensities)
            self._write_spectrum_txt(stem, intensities)
            peak_intensity = max(intensities)
            peak_wavelength = self._wavelengths[intensities.index(peak_intensity)]
            activity.logger.info(
                f"[Tsuru] {well} point {point}: peak={peak_intensity:.1f} at {peak_wavelength:.1f} nm"
            )
            results.append(
                StageResult(
                    well=stem,
                    start_time=point_start.isoformat(),
                    end_time=point_end.isoformat(),
                    duration_seconds=(point_end - point_start).total_seconds(),
                    detail="characterized",
                    peak_wavelength_nm=peak_wavelength,
                    peak_intensity=peak_intensity,
                    spectrum_path=str(spectrum_path),
                )
            )

        activity.logger.info(f"[Tsuru] starting {well} grid scan")
        # Shared with DobotActivities.transfer_film, same as characterize_film.
        async with self._arm_lock:
            await asyncio.to_thread(self._gantry.characterize_grid, well, _on_point)
        activity.logger.info(f"[Tsuru] finished {well} grid scan ({len(results)} points)")

        return results

    @activity.defn(name="camera_capture")
    async def camera_capture(self, well: str) -> StageResult:
        """Photograph `well` with the USB webcam, saving "{well}.jpg" into
        results_dir. Ported from the standalone
        characterize/tsuru_camera_scan.py script's per-well capture."""
        if not self.live or self._camera is None:
            return await _simulate_stage(well, "Tsuru-camera", 1, 3, "photographed")

        start = datetime.now(timezone.utc)
        activity.logger.info(f"[Tsuru-camera] starting {well}")

        def _do():
            self._gantry.position_camera(well)
            return self._camera_grabber.latest()

        # Shared with DobotActivities.transfer_film, same as characterize_film.
        async with self._arm_lock:
            frame = await asyncio.to_thread(_do)
        end = datetime.now(timezone.utc)

        self.results_dir.mkdir(parents=True, exist_ok=True)
        image_path = self.results_dir / f"{well}.jpg"
        cv2.imwrite(str(image_path), frame)
        activity.logger.info(f"[Tsuru-camera] finished {well}: saved {image_path.name}")

        return StageResult(
            well=well,
            start_time=start.isoformat(),
            end_time=end.isoformat(),
            duration_seconds=(end - start).total_seconds(),
            detail="photographed",
            image_path=str(image_path),
        )

    @activity.defn(name="tsuru_test_park")
    async def test_park(self) -> StageResult:
        """SmokeTestWorkflow only -- runs _robots/tests/tsuru_test.py's raw
        two-step park sequence (home, then explicit x=0,y=0 park) over the
        persistent gantry connection. Distinct from park_for_transfer
        (tsuru_sdk.Tsuru.home() alone) -- this exercises the same firmware
        path tsuru_test.py itself uses, not the production shortcut."""
        if not self.live:
            return await _simulate_stage("gantry", "Tsuru-TEST", 1, 3, "test-parked")

        start = datetime.now(timezone.utc)
        activity.logger.info("[Tsuru-TEST] parking")
        async with self._arm_lock:
            await asyncio.to_thread(tsuru_test.park_sequence, self._gantry.connection)
        end = datetime.now(timezone.utc)
        activity.logger.info("[Tsuru-TEST] parked")
        return StageResult(
            well="gantry",
            start_time=start.isoformat(),
            end_time=end.isoformat(),
            duration_seconds=(end - start).total_seconds(),
            detail="test-parked",
        )
