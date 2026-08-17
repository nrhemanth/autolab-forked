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


class DobotActivities:
    """Owns one persistent Dobot E6 connection for the whole worker process.

    `tsuru`/`arm_lock` are only used to keep the Tsuru probe clear of
    DANGER_WELLS while transferring -- see TsuruActivities."""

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
        if well not in DANGER_WELLS or not self.live:
            return await self._do_transfer(well)

        # Hold arm_lock for the park + the whole transfer, so Tsuru can't
        # start moving again (characterize_film also takes this lock) until
        # the Dobot arm is clear of the film plate.
        async with self._arm_lock:
            await asyncio.to_thread(self._tsuru.park_for_transfer)
            return await self._do_transfer(well)

    @activity.defn(name="dobot_test_transfer")
    async def test_transfer(self, cell: str) -> StageResult:
        """SmokeTestWorkflow only -- runs robot_protocols/tests/dobot_test.py's
        inline->external pick-and-place directly against the persistent
        connection, using its inline_A1toD4.json/external_A1toD4.json
        waypoints. NOT covered by DANGER_WELLS/arm_lock coordination and
        does not call TsuruActivities.park_for_transfer.

        WARNING: this assumed safety when dobot_test.py's inline/external
        cells were a separate physical fixture from the production plate --
        that's no longer true. Since the gripper transition, production's
        own waypoints.json now records "{cell}_inline"/"{cell}_external"
        points that are byte-identical to this file's coordinates for A1
        (verified 2026-08-16) -- i.e. this activity moves the real Dobot
        into the same physical position transfer_film uses for a real well.
        For any cell in DANGER_WELLS (A1 included), calling this without
        first confirming the Tsuru probe is parked risks a real collision.
        Confirm before running this against DANGER_WELLS cells live."""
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