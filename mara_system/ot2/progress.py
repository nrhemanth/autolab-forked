"""Follow an OT-2 run's command log and summarise it for the web app's live
deck view. Pure: feed it command dicts (from GET /runs/{id}/commands) and it
keeps the state; nothing here talks to the robot.

What it tracks, per run:
  - which labware is in which slot (loadLabware) and which pipette is where
  - net liquid per well touched, in µL: dispense adds, aspirate removes, so
    a mix nets to zero. Air gaps (airGapInPlace) are tracked in the tip and
    expelled first on the next dispense, so they aren't counted as liquid.
  - tips used, whether a tip is on, the current/last command, recent steps

Volumes are what the robot was *told* to move, not measured.
"""

from __future__ import annotations

from collections import deque
from typing import Any

MAX_RECENT_STEPS = 12
# Commands that carry a labwareId + wellName and so set the pipette's location.
_LOCATED = {"aspirate", "dispense", "blowout", "touchTip", "moveToWell", "pickUpTip", "dropTip", "liquidProbe", "tryLiquidProbe"}


def _r1(v: float) -> float:
    return round(float(v), 1)


class RunTracker:
    def __init__(self, run_id: str):
        self.run_id = run_id
        self.cursor = 0  # index of the next command not yet folded in
        self.labware: dict[str, dict] = {}  # labwareId -> {slot, name, load_name}
        self.pipettes: dict[str, dict] = {}  # pipetteId -> {mount, name, air, liquid, has_tip, loc}
        self.wells: dict[str, dict[str, float]] = {}  # slot -> well -> net µL
        self.tips_used = 0
        self.counts: dict[str, int] = {}
        self.recent: deque = deque(maxlen=MAX_RECENT_STEPS)
        self.current: dict | None = None
        self.last_comment: str | None = None

    # -- helpers ---------------------------------------------------------------

    def _where(self, labware_id: str | None, well: str | None) -> dict:
        lw = self.labware.get(labware_id or "", {})
        return {"slot": lw.get("slot"), "labware": lw.get("name"), "well": well}

    def _place(self, p: dict) -> str:
        if not p.get("slot"):
            return p.get("well") or ""
        return f"slot {p['slot']} {p.get('labware') or ''} {p.get('well') or ''}".replace("  ", " ").strip()

    def _pip(self, pid: str | None) -> dict:
        return self.pipettes.setdefault(pid or "", {"mount": None, "name": None, "air": 0.0, "liquid": 0.0, "has_tip": False, "loc": None})

    def _add(self, loc: dict | None, ul: float) -> None:
        if not loc or not loc.get("slot") or not loc.get("well"):
            return
        slot = self.wells.setdefault(str(loc["slot"]), {})
        slot[loc["well"]] = _r1(slot.get(loc["well"], 0.0) + ul)

    # -- folding commands in -----------------------------------------------------

    def describe(self, cmd: dict) -> dict:
        """A display summary of one command (doesn't change state)."""
        t = cmd.get("commandType", "")
        p = cmd.get("params") or {}
        where = self._where(p.get("labwareId"), p.get("wellName"))
        vol = p.get("volume")
        if t in ("aspirate", "aspirateInPlace"):
            text = f"Aspirate {_r1(vol)} µL" + (f" from {self._place(where)}" if where["slot"] else "")
        elif t in ("dispense", "dispenseInPlace"):
            text = f"Dispense {_r1(vol)} µL" + (f" into {self._place(where)}" if where["slot"] else "")
        elif t == "airGapInPlace":
            text = f"Air gap {_r1(vol)} µL"
        elif t == "pickUpTip":
            text = f"Pick up tip at {self._place(where)}"
        elif t in ("dropTip", "dropTipInPlace", "moveToAddressableAreaForDropTip"):
            text = "Drop tip"
        elif t in ("blowout", "blowOutInPlace"):
            text = "Blow out"
        elif t == "comment":
            text = str(p.get("message", ""))
        elif t == "waitForDuration":
            text = f"Wait {p.get('seconds')} s"
        elif t == "loadLabware":
            text = f"Load {p.get('loadName')} in slot {(p.get('location') or {}).get('slotName')}"
        elif t == "home":
            text = "Home"
        else:
            text = t
        return {"type": t, "text": text, "status": cmd.get("status"), **where, "volume": vol}

    def fold(self, cmd: dict) -> None:
        """Apply one finished command (status succeeded/failed) to the state."""
        t = cmd.get("commandType", "")
        p = cmd.get("params") or {}
        res = cmd.get("result") or {}
        self.counts[t] = self.counts.get(t, 0) + 1
        ok = cmd.get("status") == "succeeded"
        if t == "loadLabware" and ok:
            loc = p.get("location") or {}
            slot = loc.get("slotName") or (loc if isinstance(loc, str) else None)
            meta = ((res.get("definition") or {}).get("metadata") or {})
            if res.get("labwareId"):
                self.labware[res["labwareId"]] = {"slot": str(slot) if slot else None, "name": p.get("displayName") or meta.get("displayName") or p.get("loadName"), "load_name": p.get("loadName")}
        elif t == "loadPipette" and ok:
            if res.get("pipetteId"):
                pip = self._pip(res["pipetteId"])
                pip.update(mount=p.get("mount"), name=p.get("pipetteName"))
        if ok:
            pip = self._pip(p.get("pipetteId")) if p.get("pipetteId") else None
            if t in _LOCATED and pip is not None:
                pip["loc"] = self._where(p.get("labwareId"), p.get("wellName"))
            vol = float(p.get("volume") or 0)
            if t in ("aspirate", "aspirateInPlace") and pip is not None:
                pip["liquid"] += vol
                self._add(pip["loc"], -vol)
            elif t == "airGapInPlace" and pip is not None:
                pip["air"] += vol
            elif t in ("dispense", "dispenseInPlace") and pip is not None:
                # The air gap sits at the tip opening, so it leaves first.
                air_out = min(pip["air"], vol)
                pip["air"] -= air_out
                liquid_out = min(pip["liquid"], vol - air_out)
                pip["liquid"] -= liquid_out
                self._add(pip["loc"], liquid_out)
            elif t == "pickUpTip" and pip is not None:
                self.tips_used += len(res.get("tipNames") or []) or self._tips_per_pickup(pip)
                pip["has_tip"], pip["air"], pip["liquid"] = True, 0.0, 0.0
            elif t in ("dropTip", "dropTipInPlace") and pip is not None:
                pip["has_tip"], pip["air"], pip["liquid"] = False, 0.0, 0.0
            elif t == "configureNozzleLayout" and pip is not None:
                cfg = (p.get("configurationParams") or {}).get("style")
                pip["nozzles"] = cfg
        if t == "comment":
            self.last_comment = str(p.get("message", ""))
        if t not in ("loadLabware", "loadPipette", "loadModule", "configureNozzleLayout", "moveToWell", "waitForDuration", "airGapInPlace"):
            self.recent.append(self.describe(cmd))

    @staticmethod
    def _tips_per_pickup(pip: dict) -> int:
        """Tips one pickUpTip takes, when the result doesn't list them: a
        multi-channel with all nozzles (the default) or a full column takes
        8; a single-nozzle layout or a single-channel pipette takes 1."""
        if "multi" not in (pip.get("name") or ""):
            return 1
        return 8 if pip.get("nozzles") in (None, "ALL", "COLUMN") else 1

    def feed(self, commands: list[dict], start_index: int) -> None:
        """Fold in a page of commands starting at start_index. Stops at the
        first unfinished command so it is re-read next time."""
        self.current = None
        for i, cmd in enumerate(commands):
            idx = start_index + i
            if idx < self.cursor:
                continue
            if cmd.get("status") not in ("succeeded", "failed"):
                self.current = {**self.describe(cmd), "index": idx}
                break
            self.fold(cmd)
            self.cursor = idx + 1
            self.current = {**self.describe(cmd), "index": idx}

    def snapshot(self) -> dict[str, Any]:
        tip_on = any(p.get("has_tip") for p in self.pipettes.values())
        return {
            "run_id": self.run_id,
            "commands_done": self.cursor,
            "current": self.current,
            "recent": list(self.recent),
            "labware": {lw["slot"]: {"name": lw["name"], "load_name": lw["load_name"]} for lw in self.labware.values() if lw.get("slot")},
            "wells": self.wells,
            "tips_used": self.tips_used,
            "tip_on": tip_on,
            "dispenses": self.counts.get("dispense", 0) + self.counts.get("dispenseInPlace", 0),
            "last_comment": self.last_comment,
        }
