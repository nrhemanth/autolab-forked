"""Tsubame-facing activities.

characterize_film/characterize_film_grid wire to the real Tsubame gantry +
Ocean HDX spectrometer drivers (this package); camera_capture wires to a USB
webcam via camera.py. There is no dry-run/simulated mode here -- every
activity always drives real hardware.

All real hardware connections are opened once per worker process (see
worker.py) and reused across every film in a run, not reconnected per
activity call -- reconnecting per call is actively wrong for Tsubame (resets
the Arduino's calibrated state, see tsubame_gantry.py) and for Ocean HDX
(would lose the captured background).

See mara_system/dobot/activities.py for the Dobot counterpart
(transfer_film).
"""

from __future__ import annotations

import asyncio
import csv
import time
from datetime import datetime, timezone
from pathlib import Path

import cv2
from temporalio import activity

from mara_system.models import StageResult
from mara_system.Tsubame.camera import DEFAULT_CAMERA_INDEX, WARMUP_SECONDS, LiveFrameGrabber, apply_zoom, open_camera
from mara_system.Tsubame.tsubame_gantry import TsubameCharacterize
from mara_system.Tsubame.ocean_hdx import OceanHDX, format_oceanview_txt


class TsubameActivities:
    """Owns one persistent Tsubame serial session, Ocean HDX USB session, and
    USB webcam session for the whole worker process. connect() opens the
    Ocean HDX session but does NOT capture its background -- that's the
    separate capture_background activity, run on demand (e.g. from the
    dashboard's "Capture background" button) once a human has actually
    capped the probe / blocked excitation. This used to be a blocking
    terminal input() prompt inside connect() itself; moving it to its own
    activity means the worker doesn't block startup on it, but the human
    action it represents -- physically capping the probe before confirming
    -- is still just as deliberate, only confirmed by a button click instead
    of an Enter keypress. Every characterize_film/characterize_film_grid
    call is dark-corrected against whatever background was captured most
    recently; both refuse to run (self._wavelengths is None) until
    capture_background has succeeded at least once.

    `spectrometer_live` is the one remaining opt-out: it lets the gantry be
    driven for real (moves, park) while the Ocean HDX -- a separate USB
    device -- stays untouched entirely: no connect(), no background
    capture, no get_spectrum() call. Useful for testing the gantry/
    collision-avoidance wiring when the spectrometer isn't physically
    attached. It is not a dry-run/simulated mode -- characterize_film/
    characterize_films still move the gantry for real when the
    spectrometer is skipped, they just return a StageResult with no
    spectrum/peak data; characterize_film_grid has no meaningful reduced
    mode and refuses outright (see its own docstring).

    No activity here requires zero_gantry to have run first. That guard
    (self._zeroed / _require_zeroed) used to block park_for_transfer/
    park_gantry/camera_capture/camera_captures until zero_gantry succeeded
    this worker session -- removed since calibration now happens once,
    by hand, before a run is ever started, making a mid-session re-check
    redundant friction rather than a real safety backstop. zero_gantry
    itself is still a real activity (see its own docstring) but has no
    workflow wired to it anymore since ZeroGantryWorkflow was removed --
    triggering it today means writing a new one-off workflow/script that
    calls the "zero_gantry" activity by name."""

    def __init__(
        self,
        port: str,
        plate_type: str,
        results_dir: Path,
        arm_lock: asyncio.Lock,
        integration_time_us: int = 500_000,
        spectrometer_live: bool = True,
        camera_index: int = DEFAULT_CAMERA_INDEX,
        camera_zoom: float | None = None,
    ):
        self.results_dir = results_dir
        self._gantry = TsubameCharacterize(port=port, plate_type=plate_type)
        self._spectrometer = OceanHDX(integration_time_us=integration_time_us) if spectrometer_live else None
        self._wavelengths: list[float] | None = None
        self._arm_lock = arm_lock
        self._camera_index = camera_index
        self._camera_zoom = camera_zoom
        self._camera: cv2.VideoCapture | None = None
        self._camera_grabber: LiveFrameGrabber | None = None

    def connect(self) -> None:
        self._gantry.connect()
        if self._spectrometer is not None:
            self._spectrometer.connect()
            # No background capture here anymore -- see capture_background
            # activity below. self._wavelengths stays None (and
            # characterize_film/characterize_film_grid stay refused) until
            # that's been run at least once.
        # Best-effort: the webcam is the one piece of hardware here with no
        # existing pipeline step that already depends on it (see the module
        # docstring), so a bad/disconnected/driver-broken camera shouldn't
        # take down Dobot+Tsubame+OT2 along with it. camera_capture/
        # camera_captures raise if self._camera is still None when called.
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
                "-- camera_capture/camera_captures will fail until this is fixed. Check the "
                "camera index/driver/connection and restart the worker to pick up a fix."
            )
            self._camera = None
            self._camera_grabber = None

    def close(self) -> None:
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

    @activity.defn(name="zero_gantry")
    async def zero_gantry(self) -> str:
        """Re-anchors the gantry's coordinate origin at wherever it
        physically is right now -- a real hardware action, meant to be
        triggered explicitly, only after a human has physically pushed the
        gantry by hand to its true hard-stop corner (probe fully left,
        plate fully away from the motor -- see TsubameCharacterize.zero()'s
        own docstring). No workflow in this codebase currently calls this
        activity (ZeroGantryWorkflow, its former one-shot dashboard
        wrapper, was removed) -- reaching it today means writing a new
        one-off workflow/script that calls "zero_gantry" by name against
        TSUBAME_QUEUE. Nothing else in this class requires this to have run
        -- see TsubameActivities' own class docstring for why that
        requirement was removed. TsubameCharacterize.zero() itself still
        refuses to run at all if this class's own last commanded gantry
        move was home() -- only park() or an untracked/fresh position (a
        manual push, or a new connect()) are trusted; see that method's
        docstring."""
        await asyncio.to_thread(self._gantry.zero)
        activity.logger.info("[Tsubame] gantry zeroed")
        return "zeroed"

    @activity.defn(name="park_gantry")
    async def park_gantry(self) -> str:
        """Moves the gantry through TsubameCharacterize.park()'s two-step
        sequence (home waypoint, then true (0, 0) park) -- a real hardware
        action, meant to be triggered explicitly (e.g. the dashboard's
        "Park gantry" button, or automatically once every well's PL read is
        done -- see MaraBatchWorkflow/TwoStepSynthesisWorkflow) for clearing
        the gantry by hand or ahead of the camera sweep. No Dobot transfer
        leg calls this itself anymore -- none of them touch the gantry (see
        dobot/activities.py)."""
        await asyncio.to_thread(self._gantry.park)
        activity.logger.info("[Tsubame] gantry parked")
        return "parked"

    @activity.defn(name="capture_background")
    async def capture_background(self) -> str:
        """Captures the Ocean HDX's dark/background spectrum for later
        dark-correction -- a real hardware action, meant to be triggered
        explicitly (e.g. the dashboard's "Capture background" button) only
        after a human has physically capped the probe / blocked excitation.
        Replaces what used to be a blocking terminal input() prompt in
        connect(); characterize_film/characterize_films/characterize_film_grid
        still refuse to run until this has succeeded at least once -- a
        separate guard from gantry zeroing, and not affected by its
        removal. Raises if the spectrometer was skipped entirely (see
        spectrometer_live)."""
        if self._spectrometer is None:
            raise RuntimeError("capture_background requires an attached Ocean HDX spectrometer.")

        await asyncio.to_thread(self._spectrometer.capture_background)
        self._wavelengths = self._spectrometer.get_wavelengths()
        activity.logger.info("[Tsubame] Ocean HDX background captured")
        return "background captured"

    @activity.defn(name="characterize_film")
    async def characterize_film(self, well: str, sample_id: str | None = None) -> StageResult:
        """Saves as "PL_{well}_{sample_id}_0.csv"/".txt" if sample_id is given,
        else "{well}_0.csv"/".txt" -- point is always 0 here (a single-point
        read), distinct from characterize_film_grid's 1-9 numbered points."""
        start = datetime.now(timezone.utc)
        activity.logger.info(f"[Tsubame] starting {well}")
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
            # serialized via arm_lock against this class's other gantry
            # moves) but skip spectrum capture entirely.
            def _do_no_spectrometer() -> None:
                # home -> well -> home. characterize() does the first leg
                # (home -> well); home() completes the trip back.
                self._gantry.characterize(well)
                self._gantry.home()

            async with self._arm_lock:
                await asyncio.to_thread(_do_no_spectrometer)
            end = datetime.now(timezone.utc)
            activity.logger.info(f"[Tsubame] finished {well} (no spectrometer attached, spectrum skipped)")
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

        # No longer shared with DobotActivities (see dobot/activities.py) --
        # arm_lock now just serializes this class's own gantry moves.
        async with self._arm_lock:
            intensities = await asyncio.to_thread(_do)
        end = datetime.now(timezone.utc)

        spectrum_path = self._write_spectrum_csv(stem, intensities)
        self._write_spectrum_txt(stem, intensities)
        peak_intensity = max(intensities)
        peak_wavelength = self._wavelengths[intensities.index(peak_intensity)]
        activity.logger.info(
            f"[Tsubame] finished {well}: peak={peak_intensity:.1f} at {peak_wavelength:.1f} nm"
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
                activity.logger.info(f"[Tsubame] starting {well}")
                self._gantry.move_to_well(well)

                if self._spectrometer is None:
                    end = datetime.now(timezone.utc)
                    activity.logger.info(f"[Tsubame] finished {well} (no spectrometer attached, spectrum skipped)")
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
                    f"[Tsubame] finished {well}: peak={peak_intensity:.1f} at {peak_wavelength:.1f} nm"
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

        # No longer shared with DobotActivities -- arm_lock now just
        # serializes this class's own gantry moves against each other.
        async with self._arm_lock:
            await asyncio.to_thread(_do)

        return results

    @activity.defn(name="characterize_film_grid")
    async def characterize_film_grid(self, well: str, sample_id: str | None = None) -> list[StageResult]:
        """9-point 3x3 PL grid scan of `well` (10mm spacing, numbered 1-9
        like a numpad, 5 = center) -- for wells where the film doesn't
        reliably end up centered. Ported from the standalone
        characterize/tsubame_pl_grid_scan.py script; see
        TsubameCharacterize.characterize_grid for the scratch-PlateType
        mechanics. Returns one StageResult per grid point (well field is
        "{well}_{point}", e.g. "A1_5"), each with its own CSV/.txt file --
        sample_id, if given, is folded into that file's stem the same way
        characterize_film's is (e.g. "A1_FUXIIW_5.csv")."""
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
                f"[Tsubame] {well} point {point}: peak={peak_intensity:.1f} at {peak_wavelength:.1f} nm"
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
            # characterize_grid() itself does the full park -> home ->
            # [9-point scan] -> home -> park trip -- no separate park() call
            # needed here.
            self._gantry.characterize_grid(well, _on_point)

        activity.logger.info(f"[Tsubame] starting {well} grid scan")
        # No longer shared with DobotActivities -- arm_lock now just
        # serializes this class's own gantry moves against each other.
        async with self._arm_lock:
            await asyncio.to_thread(_do_grid)
        activity.logger.info(f"[Tsubame] finished {well} grid scan ({len(results)} points)")

        return results

    @activity.defn(name="characterize_films_grid")
    async def characterize_films_grid(
        self, wells: list[str], sample_ids: list[str | None] | None = None
    ) -> list[StageResult]:
        """9-point 3x3 PL grid scan of several wells in one continuous
        sweep -- home once, then for each well: register its scratch grid
        PlateType, walk its own 9-point grid, home again before the next
        well -- park only once, right at the very end, not after every
        well. Unlike characterize_film_grid's own per-call park -> home ->
        [9pt] -> home -> park (needed there since PickupWorkflow/
        TwoStepFilmWorkflow spread each well's own grid scan out over
        time, interleaved with a Dobot transfer that needs the gantry
        parked in between), this is for ScanPlPlateGridWorkflow's
        whole-plate scan, where nothing else touches the gantry mid-sweep.
        sample_ids, if given, is matched positionally to `wells` so each
        well's saved files keep their own real sample_id, same as
        camera_captures."""
        ids = sample_ids if sample_ids is not None else [None] * len(wells)
        if self._spectrometer is None:
            raise RuntimeError("characterize_films_grid requires an attached Ocean HDX spectrometer.")
        if self._wavelengths is None:
            raise RuntimeError(
                "Ocean HDX background not captured yet -- run capture_background "
                "(e.g. the dashboard's \"Capture background\" button) after capping "
                "the probe, before characterizing any well."
            )

        results: list[StageResult] = []
        sample_id_by_well = dict(zip(wells, ids))

        def _on_point(well: str, point: str) -> None:
            sample_id = sample_id_by_well[well]
            point_start = datetime.now(timezone.utc)
            stem = f"PL_{well}_{sample_id}_{point}" if sample_id else f"PL_{well}_{point}"
            intensities = self._spectrometer.get_spectrum()
            point_end = datetime.now(timezone.utc)
            spectrum_path = self._write_spectrum_csv(stem, intensities)
            self._write_spectrum_txt(stem, intensities)
            peak_intensity = max(intensities)
            peak_wavelength = self._wavelengths[intensities.index(peak_intensity)]
            activity.logger.info(
                f"[Tsubame] {well} point {point}: peak={peak_intensity:.1f} at {peak_wavelength:.1f} nm"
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
            self._gantry.characterize_grid_multi(wells, _on_point)

        activity.logger.info(f"[Tsubame] starting grid scan of {len(wells)} well(s)")
        # No longer shared with DobotActivities -- arm_lock now just
        # serializes this class's own gantry moves against each other.
        async with self._arm_lock:
            await asyncio.to_thread(_do_grid)
        activity.logger.info(f"[Tsubame] finished grid scan of {len(wells)} well(s) ({len(results)} points)")

        return results

    @activity.defn(name="camera_capture")
    async def camera_capture(self, well: str, sample_id: str | None = None) -> StageResult:
        """Photograph `well` with the USB webcam, saving into results_dir as
        "{well}.jpg" if no sample_id is given, or "{well}-{sample_id}.jpg"
        if one is (e.g. "A1-FUXIIW.jpg") -- lets a manually-triggered
        capture (see the dashboard's "Characterize camera" button) tag the
        photo with whichever sample is actually in that well right now,
        since this activity has no other way to know that on its own.
        Ported from the standalone characterize/tsubame_camera_scan.py
        script's per-well capture. Raises if the webcam failed to open at
        worker startup (see connect())."""
        if self._camera is None:
            raise RuntimeError("camera_capture requires a working USB webcam -- check CAMERA_INDEX and restart the worker.")

        start = datetime.now(timezone.utc)
        activity.logger.info(f"[Tsubame-camera] starting {well}")

        def _do():
            # home -> well -> home. position_camera() does the first leg
            # (home -> well); the frame has to be grabbed while still at the
            # well, before home() completes the trip back.
            self._gantry.position_camera(well)
            frame = self._camera_grabber.latest()
            self._gantry.home()
            return frame

        # No longer shared with DobotActivities -- arm_lock now just
        # serializes this class's own gantry moves against each other.
        async with self._arm_lock:
            frame = await asyncio.to_thread(_do)
        end = datetime.now(timezone.utc)

        stem = f"PL_{well}-{sample_id}" if sample_id else f"PL_{well}"
        self.results_dir.mkdir(parents=True, exist_ok=True)
        image_path = self.results_dir / f"{stem}.jpg"
        cv2.imwrite(str(image_path), frame)
        activity.logger.info(f"[Tsubame-camera] finished {well}: saved {image_path.name}")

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
        """Photographs several wells in one continuous sweep: home once,
        then move directly well-to-well (no home in between -- confirmed
        physically safe on this rig for direct well-to-well moves under
        camera positioning, same as characterize_films's PL confirmation),
        then home and park once every well is done -- leaving the gantry
        fully clear at the end, the same safe state park_for_transfer
        leaves it in before a Dobot transfer. Entry only homes, no leading
        park -- home() is already documented safe from an arbitrary prior
        position (see TsubameCharacterize.home()'s own docstring), so a
        leading park() there was pure overhead: park() is itself a two-leg
        home-then-park sequence, so "park() then home()" was actually
        home -> park -> home before the sweep even started, same redundant
        motion characterize_grid used to have on entry (see its own
        docstring for that fix). Exit still parks, though, since that's
        what actually leaves the gantry clear for the next Dobot transfer.
        sample_ids,
        if given, is matched positionally to `wells` so each well's saved
        file keeps its own real sample_id -- e.g. MaraBatchWorkflow/
        TwoStepSynthesisWorkflow's batch-level camera sweep, which know each
        well's actual sample_id from the run's CSV, unlike the dashboard's
        ad hoc multi-well picker (CameraCaptureMultiWorkflow) which only
        ever has one shared sample_id (or none) for the whole selection.
        Raises if the webcam failed to open at worker startup (see
        connect())."""
        ids = sample_ids if sample_ids is not None else [None] * len(wells)
        if self._camera is None:
            raise RuntimeError("camera_captures requires a working USB webcam -- check CAMERA_INDEX and restart the worker.")

        results: list[StageResult] = []

        def _do() -> None:
            self._gantry.home()
            for well, sample_id in zip(wells, ids):
                start = datetime.now(timezone.utc)
                activity.logger.info(f"[Tsubame-camera] starting {well}")
                self._gantry.move_to_well_camera(well)
                frame = self._camera_grabber.latest()
                end = datetime.now(timezone.utc)

                stem = f"CAMERA_{well}_{sample_id}" if sample_id else f"CAMERA_{well}"
                self.results_dir.mkdir(parents=True, exist_ok=True)
                image_path = self.results_dir / f"{stem}.jpg"
                cv2.imwrite(str(image_path), frame)
                activity.logger.info(f"[Tsubame-camera] finished {well}: saved {image_path.name}")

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

        # No longer shared with DobotActivities -- arm_lock now just
        # serializes this class's own gantry moves against each other.
        async with self._arm_lock:
            await asyncio.to_thread(_do)

        return results
