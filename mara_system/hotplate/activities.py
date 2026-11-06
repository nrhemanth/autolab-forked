"""Heater-facing activities: real I/O against the IKA RCT 5 hotplate over
serial. There is no dry-run/simulated mode here -- `live=False`
(MARA_SKIP_HEATER in worker.py) doesn't fake a result, it just skips
touching the hotplate entirely and returns instantly -- for testing
Dobot/Tsubame in isolation when the hotplate/its serial adapter isn't
attached or working. See mara_system/dobot/activities.py and
mara_system/Tsubame/activities.py for the counterparts.

The connection is opened once per worker process (see worker.py) and reused
for the life of the process, not reconnected per activity call.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone

from temporalio import activity

from mara_system.hotplate.hp_rct5 import IkaRct5
from mara_system.models import HeaterResult

# Used to poll IkaRct5.get_hotplate_temperature() (IN_PV_1) until it read
# within TEMPERATURE_TOLERANCE_C of the setpoint -- dropped 2026-08-19 after
# a real run showed IN_PV_1 stuck reporting 0.0 C on both hotplates the
# whole time despite their own front panels correctly reading at setpoint --
# the query itself isn't trustworthy on this hardware, so activate_heater no
# longer blocks on it at all. HEATER_WARMUP_SECONDS below replaces it with a
# flat wait instead.
HEATER_WARMUP_SECONDS = 1 * 60  # fixed wait after start_heating() before considering the plate ready


class HeaterActivities:
    """Owns one persistent IKA RCT 5 serial connection for the whole worker
    process, like DobotActivities/TsubameActivities own their own devices."""

    def __init__(self, port: str, live: bool = True):
        self.port = port
        self._live = live
        self._heater: IkaRct5 | None = None

    def connect(self) -> None:
        if self._live:
            self._heater = IkaRct5(self.port)

    def close(self) -> None:
        if self._heater is not None:
            self._heater.close()
            self._heater = None

    @activity.defn(name="activate_heater")
    async def activate_heater(self, celsius: float) -> HeaterResult:
        """Sets the hotplate's setpoint, starts heating, and waits a flat
        HEATER_WARMUP_SECONDS before returning -- does NOT poll the IKA's own
        measured temperature to decide readiness (see HEATER_WARMUP_SECONDS's
        comment for why: IN_PV_1 read back 0.0 C the whole time on a real run
        even though the hotplate's own front panel correctly showed it at
        setpoint, so that readback isn't trustworthy on this hardware).
        reached_celsius is always just `celsius` and reached is always True
        as a result -- there's no live reading to report or fail against
        anymore, only the fixed wait."""
        start = datetime.now(timezone.utc)

        if self._heater is None:
            activity.logger.info(f"[Heater] skipped (MARA_SKIP_HEATER) setting {celsius:.1f} C")
            end = datetime.now(timezone.utc)
            return HeaterResult(
                target_celsius=celsius,
                reached_celsius=celsius,
                start_time=start.isoformat(),
                end_time=end.isoformat(),
                duration_seconds=(end - start).total_seconds(),
                reached=True,
            )

        def _start() -> None:
            activity.logger.info(
                f"[Heater] IKA on {self.port}: name={self._heater.get_name()!r}, setting {celsius:.1f} C"
            )
            self._heater.set_setpoint_temperature(celsius)
            self._heater.start_heating()

        await asyncio.to_thread(_start)

        activity.logger.info(
            f"[Heater] heating to {celsius:.1f} C, waiting {HEATER_WARMUP_SECONDS / 60:.0f} min "
            "(not polling the IKA's own temperature readback -- see HEATER_WARMUP_SECONDS)"
        )
        await asyncio.sleep(HEATER_WARMUP_SECONDS)

        end = datetime.now(timezone.utc)
        activity.logger.info(f"[Heater] warmup wait done, proceeding (target {celsius:.1f} C)")
        return HeaterResult(
            target_celsius=celsius,
            reached_celsius=celsius,
            start_time=start.isoformat(),
            end_time=end.isoformat(),
            duration_seconds=(end - start).total_seconds(),
            reached=True,
        )

    @activity.defn(name="deactivate_heater")
    async def deactivate_heater(self) -> None:
        """Turns the hotplate's heating element off. Not called automatically
        anywhere yet -- MaraBatchWorkflow doesn't turn the heater off at the
        end of a run (the real Mara repo's preflight_films.py has a
        heater_off_delay_min precedent for that); this exists for the
        dashboard's manual heater controls, and as a hook for that later."""
        if self._heater is None:
            return
        await asyncio.to_thread(self._heater.stop_heating)
