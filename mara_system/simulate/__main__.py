"""mara-simulate: dry-run DemoWorkflow's robot motion into an HTML timeline you
can play, pause and scrub before running the show on real hardware.

    uv run python -m mara_system.simulate
    uv run python -m mara_system.simulate my_films.csv --first-tip 5
    uv run python -m mara_system.simulate --out sim.html --no-open

Nothing here opens a socket, a serial port or an HTTP connection. The real
motion code runs against recorders instead of robots:

- Dobot:   DobotTransfer.transfer() drives a DobotE6 whose _command() records
           each command line instead of sending it.
- Tsubame: TsubameGantry.scan_grid() drives a tsubame_sdk.Tsubame whose serial
           connection records each line instead of writing it.
- OT-2:    mara_drop_cast.py's run() executes against a stub of the opentrons
           API, once per film with that film's runtime parameters.

time.sleep() is recorded, not slept. The workflow around those calls mirrors
DemoWorkflow.run, using the constants from workflows.py.

What is exact: the command strings, their order, the waypoints and gantry
targets, and every sleep/dwell. What is estimated: how long each move takes
(see the *_ESTIMATE constants), so the clock is only a guide.
"""

from __future__ import annotations

import argparse
import csv
import importlib.util
import json
import math
import re
import sys
import types
import webbrowser
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from io import StringIO
from pathlib import Path
from unittest import mock

from mara_system.cli.demo_starter import DEFAULT_CSV, PROTOCOL_PATH, build_demo_input
from mara_system.models import all_wells
from mara_system.workflows import TERMINAL_RUN_STATUSES, TRANSFER_START_DELAY

TEMPLATE = Path(__file__).with_name("template.html")
DATA_MARKER = "/*__SIM_DATA__*/null"

# ── Timing estimates (seconds). Only the clock depends on these. ────────────
PREFLIGHT_ESTIMATE = 60.0  # upload + protocol analysis + CSV upload + deck photo
CREATE_AND_PLAY_ESTIMATE = 30.0  # create_run triggers another analysis on the OT-2
OT2_STEP_ESTIMATE = {"pick_up_tip": 6.0, "aspirate": 4.0, "move_to": 3.0, "dispense": 2.0, "drop_tip": 6.0}
DOBOT_MM_PER_S_ESTIMATE = 100.0  # the controller's global speed factor isn't set by this code
DOBOT_MOVE_OVERHEAD_ESTIMATE = 0.3
DOBOT_IO_ESTIMATE = 0.05
GANTRY_COMMAND_ESTIMATE = 0.05

# Copied from Tsubame_Firmware.ino setup(): setMaxSpeed(1700), setAcceleration(1700),
# 0.02 mm per microstep, and probeHolder = "Other" -> probeHolderX/Y = 0. X and Y
# are separate steppers started together, so a diagonal move is a dog-leg.
GANTRY_MM_PER_STEP = 0.02
GANTRY_V_MAX = 1700 * GANTRY_MM_PER_STEP
GANTRY_ACCEL = 1700 * GANTRY_MM_PER_STEP
PROBE_HOLDER_XY = (0.0, 0.0)

# Standard OT-2 slot origins (front-left corner, mm), for drawing the deck.
OT2_SLOTS = {
    1: (0.0, 0.0), 2: (132.5, 0.0), 3: (265.0, 0.0),
    4: (0.0, 90.5), 5: (132.5, 90.5), 6: (265.0, 90.5),
    7: (0.0, 181.0), 8: (132.5, 181.0), 9: (265.0, 181.0),
    10: (0.0, 271.5), 11: (132.5, 271.5), 12: (265.0, 271.5),
}
SLOT_SIZE = (127.76, 85.48)
# opentrons_96_wellplate_200ul_pcr_full_skirt and opentrons_96_tiprack_20ul both
# put A1 at (14.38, 74.24) in the labware frame, with a 9 mm pitch.
WELL_A1 = (14.38, 74.24)
WELL_PITCH = 9.0
TRASH_XY = (265.0 + 64.0, 271.5 + 43.0)
PIPETTE_START_XY = (330.0, 340.0)  # roughly where the gantry homes; drawing only


class SimulationFailure(Exception):
    """The real code raised: the hardware run would stop here too."""


# ── Timeline ────────────────────────────────────────────────────────────────


class Timeline:
    def __init__(self) -> None:
        self.t = 0.0
        self.events: list[dict] = []
        self.tracks: dict[str, list[dict]] = {"ot2": [], "dobot": [], "gantry": []}
        self.status: list[dict] = []
        self.marks: list[dict] = []
        self.checks: list[dict] = []

    def event(self, robot: str, dur: float, cmd: str, phase: str = "", note: str = "", film: int | None = None) -> None:
        self.events.append(
            {"t": round(self.t, 3), "d": round(dur, 3), "r": robot, "cmd": cmd, "phase": phase, "note": note, "film": film}
        )

    def key(self, robot: str, t: float, **state) -> None:
        self.tracks[robot].append({"t": round(t, 3), **state})

    def set_status(self, **status) -> None:
        self.status.append({"t": round(self.t, 3), **status})

    def mark(self, kind: str, **extra) -> None:
        self.marks.append({"t": round(self.t, 3), "kind": kind, **extra})

    def check(self, level: str, text: str) -> None:
        if not any(c["text"] == text for c in self.checks):
            self.checks.append({"level": level, "text": text})


@contextmanager
def recorded_sleep(log: list):
    """Every time.sleep() in the motion code becomes a log entry."""
    import time

    with mock.patch.object(time, "sleep", lambda s: log.append(("sleep", float(s), None))):
        yield


def wrap_phases(obj, names: list[str], log: list) -> None:
    """Tag the log with which method of `obj` emitted each command, by wrapping
    the instance's own methods (calls through self.* see the wrapper)."""
    stack: list[str] = []

    for name in names:
        original = getattr(obj, name)

        def wrapper(*args, _original=original, _name=name, **kwargs):
            stack.append(_name)
            log.append(("phase", _name, None))
            try:
                return _original(*args, **kwargs)
            finally:
                stack.pop()
                log.append(("phase", stack[-1] if stack else "", None))

        setattr(obj, name, wrapper)


# ── Dobot ───────────────────────────────────────────────────────────────────


class DobotSim:
    def __init__(self, tl: Timeline):
        from mara_system.dobot import dobot as dobot_module

        self.m = dobot_module
        self.tl = tl
        self.waypoints = dobot_module.load_waypoints()
        home = self.waypoints[dobot_module.HOME_NAME]["pose"]
        # Unknown until the first MovJ; assume the arm was left at start_pos.
        self.pose = list(home[:3])
        self.gripper = 0
        self.carrying: int | None = None
        tl.key("dobot", 0.0, x=self.pose[0], y=self.pose[1], z=self.pose[2], g=0, c=None)

        log = self.log = []

        class RecordingDobot(dobot_module.DobotE6):
            def __init__(self) -> None:  # no socket
                pass

            def close(self) -> None:
                pass

            def _command(self, command):
                if command == "RobotMode()":
                    return f"0,{{{dobot_module.IDLE_MODE}}},RobotMode();"
                log.append(("cmd", command, None))
                return f"0,{{}},{command};"

        self.robot = RecordingDobot()

    def startup(self) -> None:
        """Mirrors DobotTransfer.connect(), minus the socket."""
        with recorded_sleep(self.log):
            self.robot.power_on()
            self.m.time.sleep(self.m.POWER_ON_SETTLE_SECONDS)
            self.robot.enable()
        self._play(film=None, phase="connect (worker start)")

    def transfer(self, well: str, film: int) -> None:
        transfer = self.m.DobotTransfer(ip="SIMULATED")
        transfer._robot = self.robot
        transfer._waypoints = self.waypoints
        wrap_phases(
            transfer,
            [n for n in vars(self.m.DobotTransfer) if n.startswith("_") and not n.startswith("__") and n != "_wait_until_idle"],
            self.log,
        )
        try:
            with recorded_sleep(self.log):
                transfer.transfer(well)
        except Exception as exc:
            self._play(film)
            raise SimulationFailure(f"DobotTransfer.transfer({well!r}) raised {type(exc).__name__}: {exc}") from exc
        self._play(film)

    def _name_for(self, xyz: list[float]) -> str:
        hover = self.m.HOVER_HEIGHT
        for name, wp in self.waypoints.items():
            p = wp["pose"]
            if all(abs(a - b) < 1e-6 for a, b in zip(p[:3], xyz)):
                return name
        for name, wp in self.waypoints.items():
            p = wp["pose"]
            if abs(p[0] - xyz[0]) < 1e-6 and abs(p[1] - xyz[1]) < 1e-6:
                return f"{name} +{xyz[2] - p[2]:.1f} mm Z"
        return ""

    def _play(self, film: int | None, phase: str = "") -> None:
        tl, m = self.tl, self.m
        for kind, payload, _ in self.log:
            if kind == "phase":
                phase = payload
                continue
            if kind == "sleep":
                tl.event("dobot", payload, f"sleep({payload:g})", phase, film=film)
                tl.key("dobot", tl.t, **self._state())
                tl.t += payload
                tl.key("dobot", tl.t, **self._state())
                continue

            cmd = payload
            name, _, args = cmd.partition("(")
            nums = [float(v) for v in re.findall(r"-?\d+(?:\.\d+)?", args)]
            target, note, joint = None, "", False

            if name == "MovJ":
                joints = nums[:6]
                match = next((n for n, wp in self.waypoints.items() if wp.get("joints") and
                              all(abs(a - b) < 1e-6 for a, b in zip(wp["joints"], joints))), None)
                if match is None:
                    raise SimulationFailure(f"{cmd}: joints match no recorded waypoint, can't place the arm")
                target, joint = list(self.waypoints[match]["pose"][:3]), True
                note = f"→ {match} (joint move: path is NOT Z-bounded by MAX_Z_MM)"
            elif name == "MovL":
                target = nums[:3]
                label = self._name_for(target)
                note = f"→ {label}" if label else ""
                if abs(target[2] - m.MAX_Z_MM) < 1e-6:
                    note += f" (Z clamped to MAX_Z_MM={m.MAX_Z_MM:g})"
                    tl.check("warn", f"A MovL Z was clamped to MAX_Z_MM={m.MAX_Z_MM:g} during {phase}")
            elif name == "RelMovLUser":
                target = [self.pose[0] + nums[0], self.pose[1] + nums[1], self.pose[2] + nums[2]]
                note = f"ΔZ {nums[2]:+g} mm (user frame assumed = base frame)"
            elif name == "ToolDO":
                self.gripper = int(nums[1])
                if self.gripper == 1 and self.carrying is None:
                    self.carrying = film
                    tl.mark("pick", film=film)
                    note = "gripper closed: film picked off the deck"
                elif self.gripper == 0 and self.carrying is not None:
                    tl.mark("drop", film=film)
                    self.carrying = None
                    note = "gripper open: film released off-deck"
                else:
                    note = "gripper open" if self.gripper == 0 else "gripper closed"
                tl.event("dobot", DOBOT_IO_ESTIMATE, cmd, phase, note, film)
                tl.key("dobot", tl.t, **self._state())
                tl.t += DOBOT_IO_ESTIMATE
                continue
            else:  # PowerOn / EnableRobot
                tl.event("dobot", DOBOT_IO_ESTIMATE, cmd, phase, film=film)
                tl.t += DOBOT_IO_ESTIMATE
                continue

            dist = math.dist(self.pose, target)
            dur = dist / DOBOT_MM_PER_S_ESTIMATE + DOBOT_MOVE_OVERHEAD_ESTIMATE
            tl.event("dobot", dur, cmd, phase, note, film)
            tl.key("dobot", tl.t, **self._state())
            self.pose = target
            tl.t += dur
            tl.key("dobot", tl.t, j=1 if joint else 0, **self._state())
        self.log.clear()

    def _state(self) -> dict:
        return {"x": round(self.pose[0], 3), "y": round(self.pose[1], 3), "z": round(self.pose[2], 3),
                "g": self.gripper, "c": self.carrying}

    def geometry(self) -> dict:
        m = self.m
        return {
            "waypoints": {n: [round(v, 2) for v in wp["pose"][:3]] for n, wp in self.waypoints.items()},
            "max_z": m.MAX_Z_MM,
            "hover": m.HOVER_HEIGHT,
            "home": m.HOME_NAME,
        }


# ── Tsubame gantry ──────────────────────────────────────────────────────────


def _trapezoid_time(d: float) -> float:
    d = abs(d)
    if d == 0:
        return 0.0
    ta = GANTRY_V_MAX / GANTRY_ACCEL
    da = 0.5 * GANTRY_ACCEL * ta * ta
    if d >= 2 * da:
        return 2 * ta + (d - 2 * da) / GANTRY_V_MAX
    return 2 * math.sqrt(d / GANTRY_ACCEL)


def _trapezoid_pos(d: float, t: float) -> float:
    """Signed distance covered after t seconds of a move of signed length d."""
    sign, d = (1 if d >= 0 else -1), abs(d)
    total = _trapezoid_time(d)
    if d == 0 or t >= total:
        return sign * d
    a = GANTRY_ACCEL
    ta = min(GANTRY_V_MAX / a, total / 2)
    v = a * ta
    if t < ta:
        s = 0.5 * a * t * t
    elif t < total - ta:
        s = 0.5 * a * ta * ta + v * (t - ta)
    else:
        r = total - t
        s = d - 0.5 * a * r * r
    return sign * s


class GantrySim:
    def __init__(self, tl: Timeline, plate_type: str):
        from tsubame_sdk import Tsubame
        from tsubame_sdk import config as tsubame_config

        from mara_system.Tsubame import tsubame_gantry as gantry_module

        self.m = gantry_module
        self.cfg = tsubame_config
        self.tl = tl
        self.plate_type = plate_type
        self.pos = [0.0, 0.0]  # opening the port makes the current spot (0, 0)
        tl.key("gantry", 0.0, x=0.0, y=0.0)

        log = self.log = []

        class RecordingConn:
            port = "SIMULATED"

            def send(self, line):
                log.append(("send", line, None))

            def read_until(self, *args, **kwargs):
                return args[0] if args else ""

            def ping(self):
                log.append(("send", "ping", None))
                return True

            def close(self):
                log.append(("close", "", None))

        sdk = Tsubame("SIMULATED")
        sdk._conn = RecordingConn()
        self.gantry = gantry_module.TsubameGantry(port="SIMULATED", plate_type=plate_type)
        self.gantry._gantry = sdk
        wrap_phases(self.gantry, ["home", "park"], log)

    def scan(self, well: str, film: int) -> None:
        try:
            with recorded_sleep(self.log):
                self.gantry.scan_grid(well)
        except Exception as exc:
            self._play(film, "scan_grid")
            raise SimulationFailure(f"TsubameGantry.scan_grid({well!r}) raised {type(exc).__name__}: {exc}") from exc
        self._play(film, "scan_grid")

    def shutdown(self) -> None:
        """TsubameActivities.close() on worker shutdown: parks unless already parked."""
        with recorded_sleep(self.log):
            self.gantry.close()
        self._play(None, "close (worker shutdown)")

    def _target(self, line: str) -> tuple[list[float] | None, str]:
        parts = line.split(",")
        if parts[0] == "park":
            return [float(parts[2]), float(parts[3])], f"→ {parts[1]}"
        if parts[0] == "move_well":
            ox, oy, cd, rd = map(float, parts[1:5])
            rows, well = int(parts[5]), parts[6].strip().upper()
            row, col = ord(well[0]) - ord("A") + 1, int(well[1:])
            # Same formula as the firmware's startMoveWell().
            x = PROBE_HOLDER_XY[0] + ox + (col - 1) * cd
            y = PROBE_HOLDER_XY[1] + oy + (rows - row) * rd
            return [x, y], f"→ grid point {well}"
        return None, ""

    def _play(self, film: int | None, phase: str) -> None:
        tl = self.tl
        base_phase = phase
        for kind, payload, _ in self.log:
            if kind == "phase":
                phase = payload or base_phase
                continue
            if kind == "sleep":
                tl.event("gantry", payload, f"sleep({payload:g})", phase, film=film)
                tl.key("gantry", tl.t, x=self.pos[0], y=self.pos[1])
                tl.t += payload
                tl.key("gantry", tl.t, x=self.pos[0], y=self.pos[1])
                continue
            if kind == "close":
                tl.event("gantry", 0.0, "serial port closed", phase, film=film)
                continue
            target, note = self._target(payload)
            if target is None:
                tl.event("gantry", GANTRY_COMMAND_ESTIMATE, payload, phase, film=film)
                tl.t += GANTRY_COMMAND_ESTIMATE
                continue
            if target[0] < 0 or target[1] < 0:
                tl.check("fail", f"Gantry target {target} is past the hard-stop origin (negative mm)")
            dx, dy = target[0] - self.pos[0], target[1] - self.pos[1]
            dur = max(_trapezoid_time(dx), _trapezoid_time(dy)) + GANTRY_COMMAND_ESTIMATE
            tl.event("gantry", dur, payload, phase, f"{note} ({target[0]:.1f}, {target[1]:.1f}) mm", film)
            start, t0 = list(self.pos), tl.t
            steps = 12
            for i in range(steps + 1):
                ti = dur * i / steps
                tl.key("gantry", t0 + ti, x=round(start[0] + _trapezoid_pos(dx, ti), 3),
                       y=round(start[1] + _trapezoid_pos(dy, ti), 3))
            self.pos = target
            tl.t += dur
        self.log.clear()

    def geometry(self) -> dict:
        plate = self.cfg.PLATE_TYPES[self.plate_type]
        offset = self.cfg.PLATE_OFFSETS[self.plate_type]["PL"]
        wells = {}
        for r in range(plate.rows):
            for c in range(plate.cols):
                wells[f"{chr(65 + r)}{c + 1}"] = [
                    offset.offset_x + c * plate.col_dist,
                    offset.offset_y + (plate.rows - (r + 1)) * plate.row_dist,
                ]
        return {
            "wells": wells,
            "home": list(self.cfg.HOME_POSITIONS["home"]),
            "park": list(self.cfg.PARK_POSITIONS["park"]),
            "grid_step": self.m.GRID_STEP_MM,
            "plate_type": self.plate_type,
        }


# ── OT-2 ────────────────────────────────────────────────────────────────────


class RuntimeParameterRequiredError(Exception):
    pass


@dataclass(frozen=True)
class Point:
    x: float = 0.0
    y: float = 0.0
    z: float = 0.0

    def __add__(self, other: "Point") -> "Point":
        return Point(self.x + other.x, self.y + other.y, self.z + other.z)


@dataclass(frozen=True)
class Location:
    point: Point
    label: str

    def move(self, delta: Point) -> "Location":
        return Location(self.point + delta, f"{self.label} + ({delta.x:.2f}, {delta.y:.2f}, {delta.z:.2f})")


class FakeWell:
    def __init__(self, labware: "FakeLabware", name: str, rel: Point):
        self.labware, self.name, self.rel = labware, name, rel

    @property
    def xyz(self) -> Point:
        sx, sy = OT2_SLOTS[int(self.labware.slot)]
        return Point(sx, sy, 0) + self.labware.offset + self.rel

    def top(self, z: float = 0.0) -> Location:
        return Location(self.xyz + Point(0, 0, z), f"{self.labware.short}[{self.name}].top(z={z:g})")

    def __str__(self) -> str:
        return f"{self.name} of {self.labware.short} on slot {self.labware.slot}"


class FakeLabware:
    def __init__(self, load_name: str, slot: str):
        self.load_name, self.slot, self.offset = load_name, slot, Point()
        self.short = load_name.replace("opentrons_96_", "")
        self._wells = {
            f"{chr(65 + r)}{c + 1}": FakeWell(self, f"{chr(65 + r)}{c + 1}",
                                             Point(WELL_A1[0] + c * WELL_PITCH, WELL_A1[1] - r * WELL_PITCH, 0))
            for c in range(12) for r in range(8)
        }

    def set_offset(self, x: float, y: float, z: float) -> None:
        self.offset = Point(x, y, z)

    def __getitem__(self, name: str) -> FakeWell:
        return self._wells[name]

    def columns(self) -> list[list[FakeWell]]:
        return [[self._wells[f"{chr(65 + r)}{c + 1}"] for r in range(8)] for c in range(12)]


class FakePipette:
    def __init__(self, protocol: "FakeProtocol", name: str, mount: str):
        self.p, self.name, self.mount = protocol, name, mount

    def _op(self, kind, cmd, xyz=None, **extra):
        self.p.ops.append({"kind": kind, "cmd": cmd, "xyz": xyz, **extra})

    def configure_nozzle_layout(self, style, start, tip_racks=None):
        self._op("config", f"configure_nozzle_layout(style={style}, start={start!r})")

    def pick_up_tip(self, well):
        self._op("pick_up_tip", f"pick_up_tip({well.labware.short}[{well.name}])", well.top().point, tip=well.name)

    def aspirate(self, volume, well):
        self._op("aspirate", f"aspirate({volume:g} µL, {well.labware.short}[{well.name}])", well.top().point,
                 vol=volume, source=well.name)

    def move_to(self, location):
        self._op("move_to", f"move_to({location.label})", location.point)

    def dispense(self, volume):
        self._op("dispense", f"dispense({volume:g} µL)", None, vol=-volume)

    def drop_tip(self):
        self._op("drop_tip", "drop_tip() → trash", Point(*TRASH_XY, 0))


class FakeProtocol:
    def __init__(self, params):
        self.params = params
        self.ops: list[dict] = []
        self.labware: dict[str, FakeLabware] = {}

    def load_labware(self, name, slot):
        lw = FakeLabware(name, str(slot))
        self.labware[str(slot)] = lw
        return lw

    def load_instrument(self, name, mount, tip_racks=None):
        self.ops.append({"kind": "load", "cmd": f"load_instrument({name!r}, mount={mount!r})", "xyz": None})
        return FakePipette(self, name, mount)

    def comment(self, msg):
        self.ops.append({"kind": "comment", "cmd": f"comment({msg!r})", "xyz": None})

    def delay(self, seconds=0, minutes=0):
        self.ops.append({"kind": "delay", "cmd": f"delay(seconds={seconds:g})", "xyz": None, "secs": seconds + 60 * minutes})


def load_protocol_module():
    """Import mara_drop_cast.py with a stub opentrons package in place."""
    opentrons = types.ModuleType("opentrons")
    api = types.ModuleType("opentrons.protocol_api")
    api.ParameterContext = object
    api.SINGLE = "SINGLE"
    api.RuntimeParameterRequiredError = RuntimeParameterRequiredError
    typ = types.ModuleType("opentrons.types")
    typ.Point = Point
    opentrons.protocol_api, opentrons.types = api, typ
    stubs = {"opentrons": opentrons, "opentrons.protocol_api": api, "opentrons.types": typ}
    with mock.patch.dict(sys.modules, stubs):
        spec = importlib.util.spec_from_file_location("mara_drop_cast_sim", PROTOCOL_PATH)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    return module


class OT2Sim:
    def __init__(self, tl: Timeline, csv_text: str):
        self.tl = tl
        self.csv_text = csv_text
        self.protocol = load_protocol_module()
        self.xy = list(PIPETTE_START_XY)
        self.tip = None
        self.vol = 0.0
        self.labware: dict[str, FakeLabware] = {}
        tl.key("ot2", 0.0, x=self.xy[0], y=self.xy[1], tip=None, vol=0)

    def run(self, film_id: int, tip_index: int, film: int) -> dict:
        params = types.SimpleNamespace(
            batch_csv=types.SimpleNamespace(contents=self.csv_text), target_film_id=film_id, tip_index=tip_index
        )
        fake = FakeProtocol(params)
        try:
            self.protocol.run(fake)
        except Exception as exc:
            raise SimulationFailure(f"mara_drop_cast.run(target_film_id={film_id}, tip_index={tip_index}) "
                                    f"raised {type(exc).__name__}: {exc}") from exc
        self.labware = fake.labware
        tl, info = self.tl, {}
        for op in fake.ops:
            kind = op["kind"]
            dur = OT2_STEP_ESTIMATE.get(kind, op.get("secs", 0.0))
            if kind == "pick_up_tip":
                info["tip_well"] = op["tip"]
            if kind == "aspirate":
                info["source_well"] = op["source"]
            note = ""
            if op["xyz"] is not None:
                note = f"deck ({op['xyz'].x:.1f}, {op['xyz'].y:.1f}, {op['xyz'].z:.1f}) mm"
            tl.event("ot2", dur, op["cmd"], "mara_drop_cast.run", note, film)
            tl.key("ot2", tl.t, **self._state())
            if op["xyz"] is not None:
                self.xy = [op["xyz"].x, op["xyz"].y]
            if kind == "pick_up_tip":
                self.tip = op["tip"]
            tl.t += dur
            if kind == "aspirate":
                self.vol += op["vol"]
            elif kind == "dispense":
                self.vol = max(0.0, self.vol + op["vol"])
                tl.mark("cast", film=film)
            elif kind == "drop_tip":
                self.tip = None
            tl.key("ot2", tl.t, **self._state())
        return info

    def _state(self) -> dict:
        return {"x": round(self.xy[0], 3), "y": round(self.xy[1], 3), "tip": self.tip, "vol": self.vol}

    def geometry(self) -> dict:
        def wells(lw):
            return {n: [round(w.xyz.x, 2), round(w.xyz.y, 2)] for n, w in lw._wells.items()}

        film_spots = {}
        plate = self.labware.get("6")
        if plate is not None:
            anchor = plate["A1"]
            pitch = self.protocol.GRID_PITCH
            for i, name in enumerate(all_wells()):
                r, c = divmod(i, self.protocol.GRID_COLS)
                film_spots[name] = [round(anchor.xyz.x + pitch / 2 + c * pitch, 2),
                                    round(anchor.xyz.y + pitch / 2 - r * pitch, 2)]
        return {
            "slots": {str(k): v for k, v in OT2_SLOTS.items()},
            "slot_size": SLOT_SIZE,
            "tiprack": wells(self.labware["2"]) if "2" in self.labware else {},
            "source": wells(self.labware["8"]) if "8" in self.labware else {},
            "films": film_spots,
            "film_size": 22.0,
            "trash": TRASH_XY,
            "drop_vol": self.protocol.DROP_VOL,
        }


# ── Workflow (mirrors DemoWorkflow.run) ─────────────────────────────────────


def simulate(csv_path: Path, first_tip: int) -> dict:
    demo_input = build_demo_input(csv_path, first_tip)
    csv_text = csv_path.read_text()
    source_wells = {int(r["film_num"]): r["well"] for r in csv.DictReader(StringIO(csv_text))}
    poll = demo_input.poll_interval_seconds
    delay = TRANSFER_START_DELAY.total_seconds()

    import os

    plate_type = os.environ.get("TSUBAME_PLATE_TYPE", "Thinfilm_16")
    tl = Timeline()
    ot2 = OT2Sim(tl, csv_text)
    dobot = DobotSim(tl)
    gantry = GantrySim(tl, plate_type)
    total = len(demo_input.samples)
    films: list[dict] = []
    failure = None
    gate_t = None

    try:
        tl.mark("phase", label="Worker start")
        tl.event("gantry", 0.0, "serial port opened", "connect (worker start)",
                 "Arduino resets: wherever the gantry sits is now (0, 0). It must be at the hard-stop corner.")
        dobot.startup()

        tl.mark("phase", label="Workflow")
        tl.set_status(stage="uploading", well=None, run_status=None, completed=0, total=total)
        tl.event("ot2", PREFLIGHT_ESTIMATE, "upload_and_snap_preflight", "activity",
                 "health, upload_protocol, upload_data_file (CSV), take_picture → preflight.jpg. Nothing moves.")
        tl.t += PREFLIGHT_ESTIMATE

        tl.set_status(stage="awaiting_approval", well=None, run_status=None, completed=0, total=total)
        gate_t = round(tl.t, 3)
        tl.mark("gate")
        tl.event("wf", 0.0, "wait_condition(approve_run)", "human gate",
                 "A person checks the deck photo and sends approve_run. Nothing has moved yet.")

        completed = 0
        for index, sample in enumerate(demo_input.samples):
            well = all_wells()[sample.film_id - 1]
            tip = demo_input.first_tip + index
            film = {"i": index, "well": well, "film_id": sample.film_id, "sample_id": sample.sample_id,
                    "tip": tip, "source_csv": source_wells.get(sample.film_id)}
            films.append(film)
            tl.mark("phase", label=f"Film {index + 1}/{total} · {well}")

            # drop_casting
            film["t0"] = round(tl.t, 3)
            tl.set_status(stage="drop_casting", well=well, run_status=None, completed=completed, total=total)
            params = {"target_film_id": sample.film_id, "tip_index": tip}
            tl.event("ot2", CREATE_AND_PLAY_ESTIMATE, f"start_confirmed_run run_time_parameters={json.dumps(params)}",
                     "activity", "create_run (+analysis), then run_action 'play'", index)
            tl.t += CREATE_AND_PLAY_ESTIMATE
            run_start = tl.t
            tl.set_status(stage="drop_casting", well=well, run_status="running", completed=completed, total=total)
            film.update(ot2.run(sample.film_id, tip, index))
            run_end = tl.t
            polls = math.floor((run_end - run_start) / poll) + 1
            tl.t = run_start + polls * poll
            tl.event("wf", 0.0, f"get_run_status → 'succeeded' (poll #{polls}, every {poll:g}s)", "drop_casting",
                     f"Terminal statuses: {sorted(TERMINAL_RUN_STATUSES)}. Anything but 'succeeded' stops "
                     "the workflow before the Dobot moves.", index)
            tl.set_status(stage="drop_casting", well=well, run_status="succeeded", completed=completed, total=total)
            tl.event("wf", delay, f"sleep({delay:g}) TRANSFER_START_DELAY", "drop_casting",
                     "Pause after the OT-2 stops, before the Dobot reaches in.", index)
            tl.t += delay

            # transferring
            tl.set_status(stage="transferring", well=well, run_status="succeeded", completed=completed, total=total)
            dobot.transfer(well, index)

            # gantry_scan
            tl.set_status(stage="gantry_scan", well=well, run_status="succeeded", completed=completed, total=total)
            film["scan_t0"] = round(tl.t, 3)
            gantry.scan(well, index)
            film["scan_t1"] = round(tl.t, 3)
            completed += 1

        tl.set_status(stage="done", well=all_wells()[demo_input.samples[-1].film_id - 1], run_status="succeeded",
                      completed=completed, total=total)
        tl.mark("phase", label="Worker shutdown")
        gantry.shutdown()
    except SimulationFailure as exc:
        failure = str(exc)
        tl.check("fail", failure)
        tl.set_status(stage="failed", well=None, run_status=None, completed=sum("scan_t1" in f for f in films),
                      total=total)
        tl.event("wf", 0.0, "workflow fails here", "", failure)

    # ── Checks that don't need the timeline ──
    last_tip = first_tip + total - 1
    tl.check("ok", f"CSV valid: {total} film(s), unique film_num, tips {first_tip}–{last_tip} fit the 96-tip rack")
    drop_vol = ot2.protocol.DROP_VOL
    per_source: dict[str, int] = {}
    for f in films:
        per_source[f.get("source_well") or f["source_csv"]] = per_source.get(f.get("source_well") or f["source_csv"], 0) + 1
    for w, n in per_source.items():
        tl.check("ok", f"Source well {w} on slot 8 is drawn from {n}× at {drop_vol:g} µL = {n * drop_vol:g} µL total")
    tl.check("warn", "MovJ to start_pos is a joint move: its path is not bounded by MAX_Z_MM")
    if not failure:
        tl.check("ok", "Every film's OT-2 run, transfer and scan ran through the real code without raising")

    gantry_pts = [(k["x"], k["y"]) for k in tl.tracks["gantry"]]
    xs, ys = [p[0] for p in gantry_pts], [p[1] for p in gantry_pts]
    tl.check("ok", f"Gantry travel used: X {min(xs):.1f}–{max(xs):.1f} mm, Y {min(ys):.1f}–{max(ys):.1f} mm")

    return {
        "meta": {
            "csv": str(csv_path),
            "first_tip": first_tip,
            "generated": datetime.now().strftime("%Y-%m-%d %H:%M"),
            "plate_type": plate_type,
            "poll": poll,
            "transfer_delay": delay,
            "robot_url": demo_input.robot_url,
            "dobot_speed": DOBOT_MM_PER_S_ESTIMATE,
            "gantry_speed": GANTRY_V_MAX,
        },
        "tracks": tl.tracks,
        "events": tl.events,
        "status": tl.status,
        "marks": tl.marks,
        "films": films,
        "gate_t": gate_t,
        "end_t": round(tl.t, 3),
        "checks": tl.checks,
        "failure": failure,
        "geometry": {"ot2": ot2.geometry(), "dobot": dobot.geometry(), "gantry": gantry.geometry()},
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Simulate the three-robot demo into an HTML timeline.")
    parser.add_argument("csv", nargs="?", type=Path, default=DEFAULT_CSV, help="films CSV (default: demo_films.csv)")
    parser.add_argument("--first-tip", type=int, default=1, help="first tiprack_20 tip, 1-96 (default: 1)")
    parser.add_argument("--out", type=Path, default=Path("mara_simulate.html"), help="output HTML file")
    parser.add_argument("--no-open", action="store_true", help="don't open the result in a browser")
    args = parser.parse_args()

    try:
        data = simulate(args.csv, args.first_tip)
    except ValueError as exc:  # build_demo_input's CSV / tip checks
        print(f"Can't simulate: {exc}", file=sys.stderr)
        return 1

    payload = json.dumps(data, separators=(",", ":")).replace("</", "<\\/")
    html = TEMPLATE.read_text(encoding="utf-8").replace(DATA_MARKER, payload)
    args.out.write_text(html, encoding="utf-8")

    # Windows consoles often can't print µ, ×, –: degrade them rather than mangle.
    console = str.maketrans({"µ": "u", "×": "x", "–": "-", "→": "->", "Δ": "d"})
    print(f"Wrote {args.out.resolve()}  ({len(data['films'])} film(s), ~{data['end_t'] / 60:.1f} min simulated)")
    for c in data["checks"]:
        print(f"  [{c['level'].upper():4}] {c['text'].translate(console)}")
    if not args.no_open:
        webbrowser.open(args.out.resolve().as_uri())
    return 1 if data["failure"] else 0


if __name__ == "__main__":
    sys.exit(main())
