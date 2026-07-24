"""Robot-facing activities.

synthesize_film stays a simulated stub, used only by the older fully-simulated
MaraRunWorkflow/FilmWorkflow demo path. Real OT2 orchestration for an actual
batch run goes through MaraBatchWorkflow (workflows.py) and mara_system/ot2/,
which drives the real robot over HTTP -- there's no per-well "synthesize"
activity call in that path, since OT2 synthesizes the whole plate in one
continuous run and TIMER_START markers report each film's readiness.

transfer_film and characterize_film wire to the real Dobot E6, Kamome
gantry, and Ocean HDX spectrometer drivers in mara_system/robots/, gated by
a `live` flag so the exact same workflow code can run as a safe dry-run
simulation or drive real hardware.

All three real hardware connections are opened once per worker process (see
worker.py) and reused across every film in a run, not reconnected per
activity call -- reconnecting per call would be slow for Dobot and actively
wrong for Kamome (resets the Arduino's position tracking, see
robots/kamome_gantry.py) and Ocean HDX (would lose the captured background).
"""

from __future__ import annotations

import asyncio
import csv
import random
from datetime import datetime, timezone
from pathlib import Path

from temporalio import activity

from mara_system.models import StageResult
from mara_system.robots.dobot import DobotTransfer
from mara_system.robots.kamome_gantry import KamomeCharacterize
from mara_system.robots.ocean_hdx import OceanHDX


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


@activity.defn(name="synthesize_film")
async def synthesize_film(well: str) -> StageResult:
    return await _simulate_stage(well, "OT2", 5, 15, "synthesized")


class DobotActivities:
    """Owns one persistent Dobot E6 connection for the whole worker process."""

    def __init__(self, ip: str, live: bool):
        self.live = live
        self._transfer = DobotTransfer(ip=ip) if live else None

    def connect(self) -> None:
        if self._transfer is not None:
            self._transfer.connect()

    def close(self) -> None:
        if self._transfer is not None:
            self._transfer.close()

    @activity.defn(name="transfer_film")
    async def transfer_film(self, well: str) -> StageResult:
        if not self.live:
            return await _simulate_stage(well, "DOBOT", 2, 5, "transferred")

        start = datetime.now(timezone.utc)
        activity.logger.info(f"[DOBOT] starting {well}")
        await asyncio.to_thread(self._transfer.transfer, well)
        end = datetime.now(timezone.utc)
        activity.logger.info(f"[DOBOT] finished {well}")
        return StageResult(
            well=well,
            start_time=start.isoformat(),
            end_time=end.isoformat(),
            duration_seconds=(end - start).total_seconds(),
            detail="transferred",
        )


class KamomeActivities:
    """Owns one persistent Kamome serial session and Ocean HDX USB session
    for the whole worker process. When live, connect() does the one-time
    interactive background calibration (cap the probe, press Enter) before
    any well is processed -- every characterize_film call afterwards is
    dark-corrected against that background."""

    def __init__(
        self,
        port: str,
        plate_type: str,
        live: bool,
        results_dir: Path,
        integration_time_us: int = 500_000,
    ):
        self.live = live
        self.results_dir = results_dir
        self._gantry = KamomeCharacterize(port=port, plate_type=plate_type) if live else None
        self._spectrometer = OceanHDX(integration_time_us=integration_time_us) if live else None
        self._wavelengths: list[float] | None = None

    def connect(self) -> None:
        if self._gantry is not None:
            self._gantry.connect()
        if self._spectrometer is not None:
            self._spectrometer.connect()
            input("Cap the probe / block excitation, then press Enter to capture background...")
            self._spectrometer.capture_background()
            self._wavelengths = self._spectrometer.get_wavelengths()

    def close(self) -> None:
        if self._gantry is not None:
            self._gantry.close()
        if self._spectrometer is not None:
            self._spectrometer.close()

    def _write_spectrum_csv(self, well: str, intensities: list[float]) -> Path:
        self.results_dir.mkdir(parents=True, exist_ok=True)
        path = self.results_dir / f"{well}.csv"
        with open(path, "w", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(["wavelength_nm", "intensity"])
            writer.writerows(zip(self._wavelengths, intensities))
        return path

    @activity.defn(name="characterize_film")
    async def characterize_film(self, well: str) -> StageResult:
        if not self.live:
            return await _simulate_stage(well, "Kamome", 3, 8, "characterized")

        start = datetime.now(timezone.utc)
        activity.logger.info(f"[Kamome] starting {well}")

        def _do() -> list[float]:
            self._gantry.characterize(well)
            return self._spectrometer.get_spectrum()

        intensities = await asyncio.to_thread(_do)
        end = datetime.now(timezone.utc)

        spectrum_path = self._write_spectrum_csv(well, intensities)
        peak_intensity = max(intensities)
        peak_wavelength = self._wavelengths[intensities.index(peak_intensity)]
        activity.logger.info(
            f"[Kamome] finished {well}: peak={peak_intensity:.1f} at {peak_wavelength:.1f} nm"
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
