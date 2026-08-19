"""Dobot-facing activities.

transfer_film wires to the real Dobot E6 driver (dobot.py, this package),
gated by a `live` flag so the exact same workflow code can run as a safe
dry-run simulation or drive real hardware.

The Dobot connection is opened once per worker process (see worker.py) and
reused across every film in a run, not reconnected per activity call --
reconnecting per call would be slow.

See mara_system/tsuru/activities.py for the Tsuru gantry/Ocean HDX
counterpart (characterize_film) and mara_system/activities.py for the
OT2 synthesize_film stub.
"""

from __future__ import annotations

import asyncio
import random
from datetime import datetime, timezone

from temporalio import activity

from mara_system.models import StageResult
from mara_system.dobot.dobot import DobotTransfer
from mara_system.robot_protocols.tests import dobot_test
from mara_system.tsuru.activities import TsuruActivities

# Formerly: wells where the Dobot's drop-off motion physically collided
# with the Tsuru probe's resting position (near the A1 side of the plate)
# unless Tsuru parked out of the way first (transfer_film/
# transfer_to_external_heater/transfer_from_external_heater called
# TsuruActivities.park_for_transfer under arm_lock before moving into one
# of these). Carried over from the Kamome rig's geometry. Confirmed
# 2026-08-17 that the current rig's geometry no longer puts the Dobot
# anywhere near the Tsuru probe on any transfer leg, so that guard was
# removed -- if the physical layout changes again, re-add the
# park_for_transfer call (see git history) before trusting transfers into
# these wells live again.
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


class DobotActivities:
    """Owns one persistent Dobot E6 connection for the whole worker process.

    `tsuru`/`arm_lock` used to also guard every transfer leg, holding the
    Tsuru probe clear of DANGER_WELLS during a transfer -- removed for those
    legs once the rig's geometry no longer put the Dobot near the probe on
    any of them (see DANGER_WELLS's comment in this module). They're wired
    back in here for transfer_to_characterization specifically: the
    characterization plate sits on the Tsuru gantry itself, so that leg
    needs the gantry parked *and held there* (not just clear of one danger
    well) for the whole Dobot move, not merely during setup."""

    def __init__(self, ip: str, live: bool, tsuru: TsuruActivities, arm_lock: asyncio.Lock):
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
        return await self._do_transfer(well)

    async def _do_transfer_to_external_heater(self, well: str) -> StageResult:
        if not self.live:
            return await _simulate_stage(well, "DOBOT", 2, 5, "transferred to external heater")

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
        if not self.live:
            return await _simulate_stage(well, "DOBOT", 2, 5, "transferred to internal hotplate")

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
        if not self.live:
            return await _simulate_stage(well, "DOBOT", 2, 5, "transferred to characterization plate")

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
        characterization plate, once anneal is done -- the characterization
        plate sits on the Tsuru gantry, so unlike every other transfer leg
        in this class this one holds arm_lock across both parking the
        gantry (TsuruActivities.park_for_transfer, a direct in-process call,
        not a separate Temporal activity -- doing it that way, under the
        same lock, is the only way to guarantee nothing on TSURU_QUEUE
        (e.g. another well's characterize_film_grid) can move the gantry
        again in the gap between "parked" and "Dobot actually done
        placing the film") and the Dobot move itself, live only."""
        if not self.live:
            return await self._do_transfer_to_characterization(well)

        async with self._arm_lock:
            await asyncio.to_thread(self._tsuru.park_for_transfer)
            return await self._do_transfer_to_characterization(well)

    @activity.defn(name="dobot_test_transfer")
    async def test_transfer(self, cell: str) -> StageResult:
        """SmokeTestWorkflow only -- runs robot_protocols/tests/dobot_test.py's
        inline->external pick-and-place directly against the persistent
        connection, using its inline_A1toD4.json/external_A1toD4.json
        waypoints. Never called TsuruActivities.park_for_transfer, same as
        transfer_film/transfer_to_external_heater/transfer_from_external_heater
        no longer do either now that the rig's geometry doesn't put the
        Dobot near the Tsuru probe on any leg (see DANGER_WELLS's comment
        above).

        Since the gripper transition, production's own waypoints.json
        records "{cell}_inline"/"{cell}_external" points that are
        byte-identical to this file's coordinates for A1 (verified
        2026-08-16) -- i.e. this activity moves the real Dobot into the
        same physical position transfer_film uses for a real well."""
        if not self.live:
            return await _simulate_stage(cell, "DOBOT-TEST", 2, 5, "test-transferred (inline->external)")

        start = datetime.now(timezone.utc)
        activity.logger.info(f"[DOBOT-TEST] starting {cell}")
        self._transfer._waypoints.update(dobot_test._load_extra_waypoints())
        try:
            await asyncio.to_thread(dobot_test.transfer_inline_to_external, self._transfer, cell)
        except SystemExit as exc:
            raise ValueError(str(exc)) from exc
        end = datetime.now(timezone.utc)
        activity.logger.info(f"[DOBOT-TEST] finished {cell}")
        return StageResult(
            well=cell,
            start_time=start.isoformat(),
            end_time=end.isoformat(),
            duration_seconds=(end - start).total_seconds(),
            detail="test-transferred (inline->external)",
        )