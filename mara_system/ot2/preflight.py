"""Snap a still from the OT-2's onboard camera so a human can check the deck
before anything plays. Approval itself is DemoWorkflow's approve_run signal."""

from __future__ import annotations

from pathlib import Path

from mara_system.ot2.runtime import MaraClient


def snap_deck_photo(client: MaraClient, *, image_path: Path) -> None:
    image_path.write_bytes(client.take_picture())
