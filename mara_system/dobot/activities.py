"""Dobot-facing activities.

transfer_film wires to the real Dobot E6 driver (dobot.py, this package).
There is no dry-run/simulated mode here -- `live=False` (MARA_SKIP_DOBOT in
worker.py) doesn't fake a result, it just skips touching the arm entirely
and returns a StageResult labeled "skipped" -- for testing Tsubame/heaters in
isolation when the arm isn't reachable or isn't needed for what's being
tested, same rationale as TsubameActivities' spectrometer_live.

The Dobot connection is opened once per worker process (see worker.py) and
reused across every film in a run, not reconnected per activity call --
reconnecting per call would be slow.

See mara_system/Tsubame/activities.py for the Tsubame gantry/Ocean HDX
counterpart (characterize_film).
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone

from temporalio import activity

from mara_system.models import StageResult
from mara_system.dobot.dobot import DobotTransfer

# Formerly: wells where the Dobot's drop-off motion physically collided
# with the Tsubame probe's resting position (near the A1 side of the plate)
# unless Tsubame parked out of the way first (transfer_film/
# transfer_to_external_heater/transfer_from_external_heater called
# TsubameActivities.park_for_transfer under arm_lock before moving into one
# of these). Carried over from the Kamome rig's geometry. Confirmed
# 2026-08-17 that the current rig's geometry no longer puts the Dobot
# anywhere near the Tsubame probe on any transfer leg, so that guard was
# removed -- if the physical layout changes again, re-add an equivalent
# gantry-parking call (see git history) before trusting transfers into
# these wells live again.
DANGER_WELLS = {"A1", "A2", "B1", "B2"}


def _skipped(well: str, detail: str) -> StageResult:
    now = datetime.now(timezone.utc).isoformat()
    activity.logger.info(f"[DOBOT] skipped (MARA_SKIP_DOBOT) {well}")
    return StageResult(well=well, start_time=now, end_time=now, duration_seconds=0.0, detail=f"skipped ({detail})")


class DobotActivities:
    """Owns one persistent Dobot E6 connection for the whole worker process.

    Used to also share a `tsubame`/`arm_lock` pair with TsubameActivities, so
    transfer_to_characterization could park the Tsubame gantry and hold it
    parked for the whole Dobot move -- back when the characterization plate
    sat on the gantry itself. The characterization plate is now its own
    separate, human-placed plate (not gantry-mounted), so that leg -- like
    every other transfer leg here -- no longer touches the gantry or takes
    any lock at all. See DANGER_WELLS's comment in this module for the
    similar history behind the other legs."""

    def __init__(self, ip: str, live: bool = True):
        self._transfer = DobotTransfer(ip=ip) if live else None

    def connect(self) -> None:
        if self._transfer is not None:
            self._transfer.connect()

    def close(self) -> None:
        if self._transfer is not None:
            self._transfer.close()

    async def _do_transfer(self, well: str) -> StageResult:
        if self._transfer is None:
            return _skipped(well, "transferred")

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
        return await self._do_transfer(well)

    async def _do_transfer_to_external_heater(self, well: str) -> StageResult:
        if self._transfer is None:
            return _skipped(well, "transferred to external heater")

        start = datetime.now(timezone.utc)
        activity.logger.info(f"[DOBOT] starting {well} -> external heater")
        await asyncio.to_thread(self._transfer.transfer_to_external_heater, well)
        end = datetime.now(timezone.utc)
        activity.logger.info(f"[DOBOT] finished {well} -> external heater")
        return StageResult(
            well=well,
            start_time=start.isoformat(),
            end_time=end.isoformat(),
            duration_seconds=(end - start).total_seconds(),
            detail="transferred to external heater",
        )

    async def _do_transfer_from_external_heater(self, well: str) -> StageResult:
        if self._transfer is None:
            return _skipped(well, "transferred to internal hotplate")

        start = datetime.now(timezone.utc)
        activity.logger.info(f"[DOBOT] starting {well} external heater -> internal hotplate")
        await asyncio.to_thread(self._transfer.transfer_from_external_heater, well)
        end = datetime.now(timezone.utc)
        activity.logger.info(f"[DOBOT] finished {well} external heater -> internal hotplate")
        return StageResult(
            well=well,
            start_time=start.isoformat(),
            end_time=end.isoformat(),
            duration_seconds=(end - start).total_seconds(),
            detail="transferred to internal hotplate",
        )

    @activity.defn(name="transfer_to_external_heater")
    async def transfer_to_external_heater(self, well: str) -> StageResult:
        """TwoStepFilmWorkflow only (see workflows.py): deck (inline) ->
        external heater, right after dropcast. The external heater is
        physically the same "{well}_external" position transfer_film already
        uses -- see DobotTransfer.transfer_to_external_heater's docstring --
        so this needs no new waypoints, just its own activity name for
        TwoStepFilmWorkflow's status tracking. No longer takes arm_lock/
        park_for_transfer here -- see DANGER_WELLS's comment above."""
        return await self._do_transfer_to_external_heater(well)

    @activity.defn(name="transfer_from_external_heater")
    async def transfer_from_external_heater(self, well: str) -> StageResult:
        """No longer TwoStepSynthesisWorkflow's own per-film leg -- see
        transfer_to_characterization -- kept as a manual escape hatch
        (dashboard's "Transfer from external heater"/"Test all: external ->
        internal" actions). External heater -> internal hotplate
        (deck/inline), the reverse of transfer_film. No longer takes
        arm_lock/park_for_transfer here -- see DANGER_WELLS's comment
        above."""
        return await self._do_transfer_from_external_heater(well)

    async def _do_transfer_to_characterization(self, well: str) -> StageResult:
        if self._transfer is None:
            return _skipped(well, "transferred to characterization plate")

        start = datetime.now(timezone.utc)
        activity.logger.info(f"[DOBOT] starting {well} external heater -> characterization plate")
        await asyncio.to_thread(self._transfer.transfer_to_characterization, well)
        end = datetime.now(timezone.utc)
        activity.logger.info(f"[DOBOT] finished {well} external heater -> characterization plate")
        return StageResult(
            well=well,
            start_time=start.isoformat(),
            end_time=end.isoformat(),
            duration_seconds=(end - start).total_seconds(),
            detail="transferred to characterization plate",
        )

    @activity.defn(name="transfer_to_characterization")
    async def transfer_to_characterization(self, well: str) -> StageResult:
        """TwoStepFilmWorkflow only (see workflows.py): external heater ->
        characterization plate, once anneal is done. The characterization
        plate is now a separate, human-placed plate rather than something
        mounted on the Tsubame gantry, so this leg needs no gantry
        coordination at all -- no park, no arm_lock -- same as every other
        transfer leg in this class. A human moves that plate onto the
        gantry and confirms it themselves afterward (TwoStepFilmWorkflow's
        mark_characterize_ready signal) before PL characterization starts."""
        return await self._do_transfer_to_characterization(well)