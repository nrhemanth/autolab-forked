"""Worker start-up with whatever devices are connected (see worker.py: MARA_REQUIRE)."""
from __future__ import annotations


def try_connect(name: str, activities, devices: dict) -> bool:
    """Connect one device; record "connected" or why not in `devices`. A device that fails is closed and left out,
    so its task queue has no worker: any workflow step that needs it waits in Temporal (never a fake result)."""
    try:
        activities.connect()
        devices[name] = "connected"
        return True
    except Exception as exc:  # a device that is off, unplugged or on the wrong port
        devices[name] = f"NOT connected: {type(exc).__name__}: {str(exc)[:160]}"
        try:
            activities.close()
        except Exception:
            pass
        return False
