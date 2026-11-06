"""Dobot activity for the demo. The connection is opened once per worker process
(see worker.py) and reused for every film, since reconnecting per call is slow."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone

from temporalio import activity

from mara_system.dobot.dobot import DobotTransfer
from mara_system.models import StageResult


class DobotActivities:
    def __init__(self, ip: str):
        self._transfer = DobotTransfer(ip=ip)

    def connect(self) -> None:
        self._transfer.connect()

    def close(self) -> None:
        self._transfer.close()

    @activity.defn(name="transfer_film")
    async def transfer_film(self, well: str) -> StageResult:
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
