"""Heater-facing activities: real I/O against the IKA RCT 5 hotplate over
serial. Gated by a `live` flag, same simulate/real split as Dobot/Tsuru --
see mara_system/dobot/activities.py and mara_system/tsuru/activities.py for
the counterparts.

The connection is opened once per worker process (see worker.py) and reused
for the life of the process, not reconnected per activity call.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone

from temporalio import activity

from mara_system.hotplate.hp_rct5 import IkaRct5
from mara_system.models import HeaterResult

TEMPERATURE_TOLERANCE_C = 2.0  # within this many degrees counts as "at temperature"
POLL_SECONDS = 5.0
TEMPERATURE_TIMEOUT_SECONDS = 20 * 60  # give up and raise if still short of setpoint after this long


class HeaterActivities:
    """Owns one persistent IKA RCT 5 serial connection for the whole worker
    process, like DobotActivities/TsuruActivities own their own devices."""

    def __init__(self, port: str, live: bool):
        self.live = live
        self.port = port
        self._heater: IkaRct5 | None = None

    def connect(self) -> None:
        if self.live:
            self._heater = IkaRct5(self.port)

    def close(self) -> None:
        if self._heater is not None:
            self._heater.close()
            self._heater = None

    @activity.defn(name="activate_heater")
    async def activate_heater(self, celsius: float) -> HeaterResult:
        """Sets the hotplate's setpoint, starts heating, and blocks until the
        measured hotplate temperature is within TEMPERATURE_TOLERANCE_C of
        the setpoint -- the drop-cast can't start on a plate that isn't
        actually at temperature yet. Raises TimeoutError if it's still short
        after TEMPERATURE_TIMEOUT_SECONDS (the caller's own
        start_to_close_timeout should be set a bit longer than that, so this
        message -- not a generic Temporal timeout -- is what actually
        surfaces)."""
        start = datetime.now(timezone.utc)

        if not self.live:
            activity.logger.info(f"[Heater] (simulated) setting {celsius:.1f} C")
            await asyncio.sleep(2)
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

        elapsed = 0.0
        current = await asyncio.to_thread(self._heater.get_hotplate_temperature)
        while abs(current - celsius) > TEMPERATURE_TOLERANCE_C:
            if elapsed >= TEMPERATURE_TIMEOUT_SECONDS:
                raise TimeoutError(
                    f"IKA hotplate did not reach {celsius:.1f} C within "
                    f"{TEMPERATURE_TIMEOUT_SECONDS / 60:.0f} min (stuck at {current:.1f} C)"
                )
            await asyncio.sleep(POLL_SECONDS)
            elapsed += POLL_SECONDS
            current = await asyncio.to_thread(self._heater.get_hotplate_temperature)
            activity.logger.info(f"[Heater] current={current:.1f} C, target={celsius:.1f} C")

        end = datetime.now(timezone.utc)
        activity.logger.info(f"[Heater] at temperature ({current:.1f} C)")
        return HeaterResult(
            target_celsius=celsius,
            reached_celsius=current,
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
        if not self.live:
            return
        await asyncio.to_thread(self._heater.stop_heating)
