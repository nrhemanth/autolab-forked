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
from mara_system.robot_protocols.tests import tsuru_test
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
    live, connect() opens the Ocean HDX session but does NOT capture its
    background -- that's the separate capture_background activity, run
    on demand (e.g. from the dashboard's "Capture background" button) once
    a human has actually capped the probe / blocked excitation. This used
    to be a blocking terminal input() prompt inside connect() itself; moving
    it to its own activity means the worker doesn't block startup on it, but
    the human action it represents -- physically capping the probe before
    confirming -- is still just as deliberate, only confirmed by a button
    click instead of an Enter keypress. Every characterize_film/
    characterize_film_grid call is dark-corrected against whatever
    background was captured most recently; both refuse to run live
    (self._wavelengths is None) until capture_background has succeeded at
    least once.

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
        # True once zero_gantry has succeeded this worker session. Every new
        # serial connection resets the Arduino (see
        # tsuru_sdk.connection.TsuruConnection.open's reset_delay), which
        # resets its stepper position counters -- so a zero from a previous
        # session doesn't carry over. park_for_transfer/park_gantry/
        # camera_capture/camera_captures refuse to run live until this is
        # True again for the current session (see _require_zeroed); characterize_film/
        # characterize_films/characterize_film_grid deliberately don't
        # guard on it -- operator zeroes manually before every session as a
        # matter of routine, and the extra hard block was just friction.
        self._zeroed = False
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
            # No background capture here anymore -- see capture_background
            # activity below. self._wavelengths stays None (and
            # characterize_film/characterize_film_grid stay refused) until
            # that's been run at least once.
        if self._camera_live:
            # Best-effort: the webcam is the one piece of hardware here with
            # no existing pipeline step that already depends on it (see the
            # module docstring), so a bad/disconnected/driver-broken camera
            # shouldn't take down Dobot+Tsuru+OT2 along with it. Falls back
            # to camera_capture's simulated branch (self._camera stays None)
            # instead of crashing worker startup.
            try:
                self._camera = open_camera(self._camera_index)
                self._camera_grabber = LiveFrameGrabber(self._camera)
                self._camera_grabber.start()
                if self._camera_zoom is not None:
                    apply_zoom(self._camera, self._camera_zoom)
                time.sleep(WARMUP_SECONDS)
            except Exception as exc:
                print(
                    f"WARNING: could not open live camera at index {self._camera_index}: {exc} "
                    "-- camera_capture will run simulated instead. Check the camera "
                    "index/driver/connection and restart the worker to pick up a fix."
                )
                self._camera = None
                self._camera_grabber = None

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

    def _require_zeroed(self) -> None:
        """Guards camera_capture/camera_captures/park_for_transfer/park_gantry -- see
        zero_gantry's own docstring for why a fresh worker session can't
        trust absolute coordinates until this has run at least once against
        the current serial connection. characterize_film/characterize_films/
        characterize_film_grid deliberately don't call this -- see
        TsuruActivities.__init__'s comment on self._zeroed for why."""
        if not self._zeroed:
            raise RuntimeError(
                "Gantry not zeroed yet this session -- push it by hand to its "
                "hard-stop corner and run zero_gantry (e.g. the dashboard's "
                '"Zero gantry" button) before trusting any gantry move.'
            )

    def park_for_transfer(self) -> None:
        """Called by DobotActivities (holding arm_lock) before transferring
        into a DANGER_WELLS well, so the probe is clear before the arm
        moves in."""
        self._require_zeroed()
        self._gantry.park()

    @activity.defn(name="zero_gantry")
    async def zero_gantry(self) -> str:
        """Re-anchors the gantry's coordinate origin at wherever it
        physically is right now -- a real hardware action, meant to be
        triggered explicitly (e.g. the dashboard's "Zero gantry" button)
        only after a human has physically pushed the gantry by hand to its
        true hard-stop corner (probe fully left, plate fully away from the
        motor -- see TsuruCharacterize.zero()'s own docstring). Every new
        serial connection resets the Arduino, and with it the stepper
        position counters, so this must be redone once per worker session
        -- camera_capture/camera_captures/park_for_transfer/park_gantry all
        refuse to run live until this has succeeded at least once this session
        (characterize_film/characterize_films/characterize_film_grid don't
        guard on it -- operator zeroes manually as routine before every
        session, so the extra hard block there was just friction).
        TsuruCharacterize.zero() itself additionally refuses to run at all
        if this class's own last commanded gantry move was home() -- only
        park() or an untracked/fresh position (a manual push, or a new
        connect()) are trusted; see that method's docstring."""
        if not self.live or self._gantry is None:
            return "simulated (no live gantry attached)"
        await asyncio.to_thread(self._gantry.zero)
        self._zeroed = True
        activity.logger.info("[Tsuru] gantry zeroed")
        return "zeroed"

    @activity.defn(name="park_gantry")
    async def park_gantry(self) -> str:
        """Moves the gantry through the same two-step sequence
        park_for_transfer uses (home waypoint, then true (0, 0) park) --
        a real hardware action, meant to be triggered explicitly (e.g. the
        dashboard's "Park gantry" button) for clearing the gantry by hand
        outside of an actual transfer, since park_for_transfer itself is
        only ever called internally by DobotActivities right before a
        DANGER_WELLS transfer. Refuses to run live until zero_gantry has
        succeeded this session, same as park_for_transfer/camera_capture/
        camera_captures (see _require_zeroed) -- park() ends at an absolute
        coordinate, so it's just as dependent on a fresh zero as those are."""
        if not self.live or self._gantry is None:
            return "simulated (no live gantry attached)"
        self._require_zeroed()
        await asyncio.to_thread(self._gantry.park)
        activity.logger.info("[Tsuru] gantry parked")
        return "parked"

    @activity.defn(name="capture_background")
    async def capture_background(self) -> str:
        """Captures the Ocean HDX's dark/background spectrum for later
        dark-correction -- a real hardware action, meant to be triggered
        explicitly (e.g. the dashboard's "Capture background" button) only
        after a human has physically capped the probe / blocked excitation.
        Replaces what used to be a blocking terminal input() prompt in
        connect(); characterize_film/characterize_films/characterize_film_grid
        still refuse to run live until this has succeeded at least once (this
        is the background-capture guard, separate from -- and unaffected by
        the removal of -- the zeroing guard; see _require_zeroed)."""
        if not self.live or self._spectrometer is None:
            return "simulated (no live spectrometer attached)"

        await asyncio.to_thread(self._spectrometer.capture_background)
        self._wavelengths = self._spectrometer.get_wavelengths()
        activity.logger.info("[Tsuru] Ocean HDX background captured")
        return "background captured"

    @activity.defn(name="characterize_film")
    async def characterize_film(self, well: str, sample_id: str | None = None) -> StageResult:
        """Saves as "PL_{well}_{sample_id}_0.csv"/".txt" if sample_id is given,
        else "{well}_0.csv"/".txt" -- point is always 0 here (a single-point
        read), distinct from characterize_film_grid's 1-9 numbered points."""
        if not self.live:
            return await _simulate_stage(well, "Tsuru", 3, 8, "characterized")

        start = datetime.now(timezone.utc)
        activity.logger.info(f"[Tsuru] starting {well}")
        # point is always 0 here -- a single-point read, distinct from
        # characterize_film_grid's 1-9 numbered points.
        stem = f"PL_{well}_{sample_id}_0" if sample_id else f"{well}_0"

        if self._spectrometer is not None and self._wavelengths is None:
            raise RuntimeError(
                "Ocean HDX background not captured yet -- run capture_background "
                "(e.g. the dashboard's \"Capture background\" button) after capping "
                "the probe, before characterizing any well."
            )

        if self._spectrometer is None:
            # No Ocean HDX attached -- move the gantry for real (still
            # shares arm_lock with DobotActivities.transfer_film) but skip
            # spectrum capture entirely.
            def _do_no_spectrometer() -> None:
                # home -> well -> home. characterize() does the first leg
                # (home -> well); home() completes the trip back.
                self._gantry.characterize(well)
                self._gantry.home()

            async with self._arm_lock:
                await asyncio.to_thread(_do_no_spectrometer)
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
            # home -> well -> home. characterize() does the first leg (home
            # -> well); the spectrum has to be read while still at the well,
            # before home() completes the trip back.
            self._gantry.characterize(well)
            spectrum = self._spectrometer.get_spectrum()
            self._gantry.home()
            return spectrum

        # Shared with DobotActivities.transfer_film: don't move the probe
        # while the Dobot arm is mid-transfer into a DANGER_WELLS well.
        async with self._arm_lock:
            intensities = await asyncio.to_thread(_do)
        end = datetime.now(timezone.utc)

        spectrum_path = self._write_spectrum_csv(stem, intensities)
        self._write_spectrum_txt(stem, intensities)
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

    @activity.defn(name="characterize_films")
    async def characterize_films(self, wells: list[str], sample_id: str | None = None) -> list[StageResult]:
        """PL-characterizes several wells in one continuous sweep: home
        once, then move directly well-to-well (no home in between --
        confirmed physically safe on this rig for direct well-to-well
        moves, unlike characterize_film's single-well home -> well -> home
        round trip, which exists to guard against an arbitrary *previous*
        position that isn't known to be safe), then home once at the end.
        Used by CharacterizeFilmsWorkflow for the dashboard's multi-well
        picker. sample_id, if given, is shared across every well's saved
        file the same way characterize_film's is -- not very meaningful
        across different wells/samples, but kept for parity."""
        if not self.live:
            return [await _simulate_stage(well, "Tsuru", 3, 8, "characterized") for well in wells]

        if self._spectrometer is not None and self._wavelengths is None:
            raise RuntimeError(
                "Ocean HDX background not captured yet -- run capture_background "
                "(e.g. the dashboard's \"Capture background\" button) after capping "
                "the probe, before characterizing any well."
            )

        results: list[StageResult] = []

        def _do() -> None:
            self._gantry.home()
            for well in wells:
                start = datetime.now(timezone.utc)
                activity.logger.info(f"[Tsuru] starting {well}")
                self._gantry.move_to_well(well)

                if self._spectrometer is None:
                    end = datetime.now(timezone.utc)
                    activity.logger.info(f"[Tsuru] finished {well} (no spectrometer attached, spectrum skipped)")
                    results.append(StageResult(
                        well=well,
                        start_time=start.isoformat(),
                        end_time=end.isoformat(),
                        duration_seconds=(end - start).total_seconds(),
                        detail="characterized (no spectrometer)",
                    ))
                    continue

                # point is always 0 -- each well here is a single-point read,
                # same as characterize_film.
                stem = f"PL_{well}_{sample_id}_0" if sample_id else f"PL_{well}_0"
                intensities = self._spectrometer.get_spectrum()
                end = datetime.now(timezone.utc)
                spectrum_path = self._write_spectrum_csv(stem, intensities)
                self._write_spectrum_txt(stem, intensities)
                peak_intensity = max(intensities)
                peak_wavelength = self._wavelengths[intensities.index(peak_intensity)]
                activity.logger.info(
                    f"[Tsuru] finished {well}: peak={peak_intensity:.1f} at {peak_wavelength:.1f} nm"
                )
                results.append(StageResult(
                    well=well,
                    start_time=start.isoformat(),
                    end_time=end.isoformat(),
                    duration_seconds=(end - start).total_seconds(),
                    detail="characterized",
                    peak_wavelength_nm=peak_wavelength,
                    peak_intensity=peak_intensity,
                    spectrum_path=str(spectrum_path),
                ))
            self._gantry.home()

        # Shared with DobotActivities.transfer_film, same as characterize_film.
        async with self._arm_lock:
            await asyncio.to_thread(_do)

        return results

    @activity.defn(name="characterize_film_grid")
    async def characterize_film_grid(self, well: str, sample_id: str | None = None) -> list[StageResult]:
        """9-point 3x3 PL grid scan of `well` (10mm spacing, numbered 1-9
        like a numpad, 5 = center) -- for wells where the film doesn't
        reliably end up centered. Ported from the standalone
        characterize/tsuru_pl_grid_scan.py script; see
        TsuruCharacterize.characterize_grid for the scratch-PlateType
        mechanics. Returns one StageResult per grid point (well field is
        "{well}_{point}", e.g. "A1_5"), each with its own CSV/.txt file --
        sample_id, if given, is folded into that file's stem the same way
        characterize_film's is (e.g. "A1_FUXIIW_5.csv")."""
        if not self.live:
            return [
                await _simulate_stage(f"{well}_{point}", "Tsuru-grid", 1, 3, "characterized")
                for point in range(1, 10)
            ]
        if self._spectrometer is None:
            raise RuntimeError("characterize_film_grid requires an attached Ocean HDX spectrometer.")
        if self._wavelengths is None:
            raise RuntimeError(
                "Ocean HDX background not captured yet -- run capture_background "
                "(e.g. the dashboard's \"Capture background\" button) after capping "
                "the probe, before characterizing any well."
            )

        results: list[StageResult] = []

        def _on_point(point: str) -> None:
            point_start = datetime.now(timezone.utc)
            stem = f"PL_{well}_{sample_id}_{point}" if sample_id else f"PL_{well}_{point}"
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

        def _do_grid() -> None:
            # characterize_grid() itself does the full home -> [9-point scan]
            # -> home trip -- no separate park() call needed/wanted here.
            self._gantry.characterize_grid(well, _on_point)

        activity.logger.info(f"[Tsuru] starting {well} grid scan")
        # Shared with DobotActivities.transfer_film, same as characterize_film.
        async with self._arm_lock:
            await asyncio.to_thread(_do_grid)
        activity.logger.info(f"[Tsuru] finished {well} grid scan ({len(results)} points)")

        return results

    @activity.defn(name="camera_capture")
    async def camera_capture(self, well: str, sample_id: str | None = None) -> StageResult:
        """Photograph `well` with the USB webcam, saving into results_dir as
        "{well}.jpg" if no sample_id is given, or "{well}-{sample_id}.jpg"
        if one is (e.g. "A1-FUXIIW.jpg") -- lets a manually-triggered
        capture (see the dashboard's "Characterize camera" button) tag the
        photo with whichever sample is actually in that well right now,
        since this activity has no other way to know that on its own.
        Ported from the standalone characterize/tsuru_camera_scan.py
        script's per-well capture."""
        if not self.live or self._camera is None:
            return await _simulate_stage(well, "Tsuru-camera", 1, 3, "photographed")
        self._require_zeroed()

        start = datetime.now(timezone.utc)
        activity.logger.info(f"[Tsuru-camera] starting {well}")

        def _do():
            # home -> well -> home. position_camera() does the first leg
            # (home -> well); the frame has to be grabbed while still at the
            # well, before home() completes the trip back.
            self._gantry.position_camera(well)
            frame = self._camera_grabber.latest()
            self._gantry.home()
            return frame

        # Shared with DobotActivities.transfer_film, same as characterize_film.
        async with self._arm_lock:
            frame = await asyncio.to_thread(_do)
        end = datetime.now(timezone.utc)

        stem = f"PL_{well}-{sample_id}" if sample_id else f"PL_{well}"
        self.results_dir.mkdir(parents=True, exist_ok=True)
        image_path = self.results_dir / f"{stem}.jpg"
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

    @activity.defn(name="camera_captures")
    async def camera_captures(
        self, wells: list[str], sample_ids: list[str | None] | None = None
    ) -> list[StageResult]:
        """Photographs several wells in one continuous sweep: park, then
        home, then move directly well-to-well (no home in between --
        confirmed physically safe on this rig for direct well-to-well moves
        under camera positioning, same as characterize_films's PL
        confirmation), then home and park again once every well is done --
        leaving the gantry fully clear at the end, the same safe state
        park_for_transfer leaves it in before a Dobot transfer. sample_ids,
        if given, is matched positionally to `wells` so each well's saved
        file keeps its own real sample_id -- e.g. MaraBatchWorkflow/
        TwoStepSynthesisWorkflow's batch-level camera sweep, which know each
        well's actual sample_id from the run's CSV, unlike the dashboard's
        ad hoc multi-well picker (CameraCaptureMultiWorkflow) which only
        ever has one shared sample_id (or none) for the whole selection."""
        ids = sample_ids if sample_ids is not None else [None] * len(wells)
        if not self.live or self._camera is None:
            return [await _simulate_stage(well, "Tsuru-camera", 1, 3, "photographed") for well in wells]
        self._require_zeroed()

        results: list[StageResult] = []

        def _do() -> None:
            self._gantry.park()
            self._gantry.home()
            for well, sample_id in zip(wells, ids):
                start = datetime.now(timezone.utc)
                activity.logger.info(f"[Tsuru-camera] starting {well}")
                self._gantry.move_to_well_camera(well)
                frame = self._camera_grabber.latest()
                end = datetime.now(timezone.utc)

                stem = f"CAMERA_{well}_{sample_id}" if sample_id else f"CAMERA_{well}"
                self.results_dir.mkdir(parents=True, exist_ok=True)
                image_path = self.results_dir / f"{stem}.jpg"
                cv2.imwrite(str(image_path), frame)
                activity.logger.info(f"[Tsuru-camera] finished {well}: saved {image_path.name}")

                results.append(StageResult(
                    well=well,
                    start_time=start.isoformat(),
                    end_time=end.isoformat(),
                    duration_seconds=(end - start).total_seconds(),
                    detail="photographed",
                    image_path=str(image_path),
                ))
            self._gantry.home()
            self._gantry.park()

        # Shared with DobotActivities.transfer_film, same as camera_capture.
        async with self._arm_lock:
            await asyncio.to_thread(_do)

        return results

    @activity.defn(name="tsuru_test_park")
    async def test_park(self) -> StageResult:
        """SmokeTestWorkflow only -- runs _robots/tests/tsuru_test.py's raw
        two-step park sequence (home, then explicit x=0,y=0 park) directly
        over the persistent gantry connection, the same way
        TsuruCharacterize.park() itself now does (see its docstring) --
        kept as its own activity/StageResult for SmokeTestWorkflow's
        one-shot real-hardware sanity check rather than reusing park()."""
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
