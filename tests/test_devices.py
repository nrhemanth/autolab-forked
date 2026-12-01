"""Worker start-up with missing devices, and the hotplate watchdog refresher (fake serial port, no hardware)."""
import asyncio
import time

import pytest

from mara_system.hotplate import activities as heater_mod
from mara_system.hotplate import hp_rct5


class FakeSerial:
    writes = []

    def __init__(self, **kw):
        self.port = kw.get("port")

    def write(self, data):
        FakeSerial.writes.append((self.port, data.decode().strip()))

    def reset_input_buffer(self):
        pass

    def readline(self):
        return b"IKA RCT 5\r\n"

    def close(self):
        pass


@pytest.fixture(autouse=True)
def fake_serial(monkeypatch):
    FakeSerial.writes = []
    monkeypatch.setattr(hp_rct5.serial, "Serial", FakeSerial)
    monkeypatch.setattr(heater_mod, "HEATER_WARMUP_SECONDS", 0)


def test_heater_watchdog_is_armed_refreshed_and_stopped_with_the_heater():
    h = heater_mod.HeaterActivities(port="COM8", watchdog_s=3)
    h.connect()

    # call the activity bodies directly (no Temporal needed for this check)
    from unittest import mock
    with mock.patch.object(heater_mod.activity, "logger"):
        asyncio.run(heater_mod.HeaterActivities.activate_heater(h, 100.0))
        time.sleep(2.3)                                          # refresh period = max(1, 3/3) = 1 s
        cmds = [c for _, c in FakeSerial.writes if c != "IN_NAME"]
        assert cmds[:2] == ["OUT_SP_1 100.0", "START_1"]
        assert cmds.count("OUT_WD1@3") >= 3                      # armed, then refreshed
        asyncio.run(heater_mod.HeaterActivities.deactivate_heater(h))
        n = len(FakeSerial.writes)
        time.sleep(1.5)
        assert FakeSerial.writes[n - 1][1] == "STOP_1" and len(FakeSerial.writes) == n   # refresh stopped
    h.close()


def test_no_watchdog_unless_asked():
    h = heater_mod.HeaterActivities(port="COM9")
    h.connect()
    from unittest import mock
    with mock.patch.object(heater_mod.activity, "logger"):
        asyncio.run(heater_mod.HeaterActivities.activate_heater(h, 80.0))
    assert not any(c.startswith("OUT_WD1") for _, c in FakeSerial.writes)
    h.close()


def test_a_device_that_does_not_connect_is_left_out_and_closed():
    from mara_system.devices import try_connect as _try_connect

    class Dev:
        def __init__(self, fail):
            self.fail, self.closed = fail, False

        def connect(self):
            if self.fail:
                raise OSError("could not open port COM6")

        def close(self):
            self.closed = True
    devices = {}
    ok, bad = Dev(False), Dev(True)
    assert _try_connect("dobot", ok, devices) is True
    assert _try_connect("tsuru", bad, devices) is False and bad.closed
    assert devices["dobot"] == "connected" and devices["tsuru"].startswith("NOT connected: OSError")
