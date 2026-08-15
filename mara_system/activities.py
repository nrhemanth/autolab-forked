"""Robot-facing activities.

synthesize_film stays a simulated stub, used only by the older fully-simulated
MaraRunWorkflow/FilmWorkflow demo path. Real OT2 orchestration for an actual
batch run goes through MaraBatchWorkflow (workflows.py) and mara_system/ot2/,
which drives the real robot over HTTP -- there's no per-well "synthesize"
activity call in that path, since OT2 synthesizes the whole plate in one
continuous run and TIMER_START markers report each film's readiness.

transfer_film and characterize_film wire to the real Dobot E6, Tsuru
gantry, and Ocean HDX spectrometer drivers in mara_system/robots/, gated by
a `live` flag so the exact same workflow code can run as a safe dry-run
simulation or drive real hardware.

All three real hardware connections are opened once per worker process (see
worker.py) and reused across every film in a run, not reconnected per
activity call -- reconnecting per call would be slow for Dobot and actively
wrong for Tsuru (resets the Arduino's calibrated state, see
robots/protocols/tsuru_gantry.py) and Ocean HDX (would lose the captured background).
"""

from __future__ import annotations

import asyncio
import csv
import random
from datetime import datetime, timezone
from pathlib import Path

from temporalio import activity

from mara_system.models import StageResult
from mara_system.robots.dobot.dobot import DobotTransfer
from mara_system.robots.protocols.tsuru_gantry import TsuruCharacterize
from mara_system.robots.tsuru.ocean_hdx import OceanHDX

# Wells where the Dobot's drop-off motion physically collides with the
# Tsuru probe's resting position (near the A1 side of the plate) unless
# Tsuru parks out of the way first. Guarded by DobotActivities/
# TsuruActivities sharing one arm_lock (see worker.py) so Tsuru can't
# move again until the Dobot transfer into one of these wells is done.
# Carried over from the Kamome rig's geometry -- tsuru_sdk's own
# HOME_POSITIONS comment ("clears the probe head... for a robot arm") implies
# the same physical layout, but this hasn't been re-verified on the Tsuru
# bench; confirm before trusting it for a real danger-well transfer.
DANGER_WELLS = {"A1", "A2", "B1", "B2"}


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
    """Owns one persistent Dobot E6 connection for the whole worker process.

    `tsuru`/`arm_lock` are only used to keep the Tsuru probe clear of
    DANGER_WELLS while transferring -- see TsuruActivities."""

    def __init__(self, ip: str, live: bool, tsuru: "TsuruActivities", arm_lock: asyncio.Lock):
        self.live = live
        self._transfer = DobotTransfer(ip=ip) if live else None
        self._tsuru = tsuru
        self._arm_lock = arm_lock

    def connect(self) -> None:
        if self._transfer is not None:
            self._transfer.connect()

    def close(self) -> None:
        if self._transfer is not None:
            self._transfer.close()

    async def _do_transfer(self, well: str) -> StageResult:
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

    @activity.defn(name="transfer_film")
    async def transfer_film(self, well: str) -> StageResult:
        if well not in DANGER_WELLS:
            return await self._do_transfer(well)

        # Hold arm_lock for the park + the whole transfer, so Tsuru can't
        # start moving again (characterize_film also takes this lock) until
        # the Dobot arm is clear of the film plate.
        async with self._arm_lock:
            await asyncio.to_thread(self._tsuru.park_for_transfer)
            return await self._do_transfer(well)


class TsuruActivities:
    """Owns one persistent Tsuru serial session and Ocean HDX USB session
    for the whole worker process. When live, connect() does the one-time
    interactive background calibration (cap the probe, press Enter) before
    any well is processed -- every characterize_film call afterwards is
    dark-corrected against that background.

    `spectrometer_live` is independent of `live` so the gantry can be driven
    for real (moves, park) while the Ocean HDX -- a separate USB device --
    stays untouched: no connect(), no background-calibration prompt, no
    get_spectrum() call. Useful for testing the gantry/collision-avoidance
    wiring when the spectrometer isn't physically attached."""

    def __init__(
        self,
        port: str,
        plate_type: str,
        live: bool,
        results_dir: Path,
        arm_lock: asyncio.Lock,
        integration_time_us: int = 500_000,
        spectrometer_live: bool = True,
    ):
        self.live = live
        self.results_dir = results_dir
        self._gantry = TsuruCharacterize(port=port, plate_type=plate_type) if live else None
        self._spectrometer = OceanHDX(integration_time_us=integration_time_us) if live and spectrometer_live else None
        self._wavelengths: list[float] | None = None
        self._arm_lock = arm_lock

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
