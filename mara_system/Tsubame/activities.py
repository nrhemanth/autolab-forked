"""Tsubame gantry activity for the demo. The serial session is opened once per
worker process (see worker.py) and reused for every film: reopening it resets
the Arduino, and with it the gantry's coordinate origin."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone

from temporalio import activity

from mara_system.models import StageResult
from mara_system.Tsubame.tsubame_gantry import TsubameGantry


class TsubameActivities:
    def __init__(self, port: str, plate_type: str):
        self._gantry = TsubameGantry(port=port, plate_type=plate_type)

    def connect(self) -> None:
        self._gantry.connect()

    def close(self) -> None:
        self._gantry.close()

    @activity.defn(name="gantry_scan")
    async def gantry_scan(self, well: str) -> StageResult:
        start = datetime.now(timezone.utc)
        activity.logger.info(f"[Tsubame] scan motion starting {well}")
        await asyncio.to_thread(self._gantry.scan_grid, well)
        end = datetime.now(timezone.utc)
        activity.logger.info(f"[Tsubame] scan motion finished {well}")
        return StageResult(
            well=well,
            start_time=start.isoformat(),
            end_time=end.isoformat(),
            duration_seconds=(end - start).total_seconds(),
            detail="grid scan motion",
        )
