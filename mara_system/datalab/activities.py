"""Datalab-facing activities: updates a sample item's status field in
Datalab (https://docs.datalab-org.io) via the `datalab-api` client.

This is the only place in this codebase that talks to Datalab directly --
PL spectra and camera photos reach Datalab out-of-band, via the standalone
datalab-beholder executable watching results/ for new files (see
config.yaml / README.md's "datalab beholder" section). Item ids are
SampleRow.sample_id, the same opaque id (e.g. "OYEWNS") beholder already
uses as item_id when it uploads a sample's files -- keeping one identity
across both paths. Items are expected to already exist in Datalab before a
batch starts (created upstream of this pipeline, before formulation), so
update_sample_status only ever updates an existing item -- it never
creates one.
"""

from __future__ import annotations

import asyncio

from datalab_api import DatalabClient
from temporalio import activity


class DatalabActivities:
    """Owns one persistent DatalabClient session for the whole worker
    process, same reuse-across-calls pattern as every other *Activities
    class in this codebase. DatalabClient's own __init__ makes a blocking
    network call (get_info(), to detect the server's API version) before
    it's usable, so constructing a fresh client per activity call would add
    that round trip to every single status update -- connect() pays it
    once at worker startup instead."""

    def __init__(self, url: str):
        self.url = url
        self._client: DatalabClient | None = None

    def connect(self) -> None:
        self._client = DatalabClient(self.url)

    def close(self) -> None:
        if self._client is not None:
            self._client.__exit__(None, None, None)
            self._client = None

    @activity.defn(name="update_sample_status")
    async def update_sample_status(self, sample_id: str, status: str) -> str:
        """Sets item `sample_id`'s status field to `status` (e.g. "active",
        "completed"). Raises if the item doesn't already exist in Datalab --
        see this module's own docstring for why this never creates one."""
        if self._client is None:
            raise RuntimeError("Not connected - call connect() first.")
        await asyncio.to_thread(self._client.update_item, sample_id, {"status": status})
        activity.logger.info(f"[Datalab] {sample_id} -> status={status}")
        return status
