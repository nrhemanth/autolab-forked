"""Atomic JSON file writes shared by the workers and the web app.

The workers write status/run files that the web app polls. On Windows,
os.replace() onto a file another process has open at that instant fails
with PermissionError (WinError 5), so the replace is retried briefly:
readers only hold these files open for a moment.
"""

from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path

REPLACE_ATTEMPTS = 40
REPLACE_RETRY_SECONDS = 0.05

log = logging.getLogger(__name__)


def write_json(path: Path, data: dict) -> None:
    """Atomic write, so a reader never sees a half-written file. Raises if
    the file still can't be replaced after ~2 s."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, indent=2))
    for attempt in range(REPLACE_ATTEMPTS):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if attempt == REPLACE_ATTEMPTS - 1:
                tmp.unlink(missing_ok=True)
                raise
            time.sleep(REPLACE_RETRY_SECONDS)


def write_status(path: Path, data: dict) -> None:
    """For status files only: never raises. A status file the web app reads
    must not be able to fail a hardware action."""
    try:
        write_json(path, data)
    except OSError as exc:
        log.warning(f"could not write {path}: {exc}")
