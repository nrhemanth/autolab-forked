"""Pre-flight deck snapshot before starting a protocol on the real OT-2: snap
a still from the onboard camera and save it locally so a human can eyeball
the deck before play. Approval itself is a workflow-level signal
(MaraBatchWorkflow.approve_run), not a prompt in this module -- see
workflows.py.
"""

from __future__ import annotations

from pathlib import Path

from mara_system.ot2.runtime import MaraClient


def snap_deck_photo(client: MaraClient, *, image_path: Path = Path("preflight.jpg")) -> None:
    """Snap a picture of the deck and save it to image_path."""
    image_bytes = client.take_picture()
    image_path.write_bytes(image_bytes)
