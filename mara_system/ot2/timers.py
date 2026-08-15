"""Pure, I/O-free helpers for reading sample data and interpreting TIMER_START
markers. Ported from the real Mara repo's src/mara/timers.py (heater_setpoint
dropped -- this pipeline doesn't drive the IKA hotplate).
"""

from __future__ import annotations

import csv
import re
from datetime import datetime
from pathlib import Path

TIMER_START_RE = re.compile(r"TIMER_START sample=(\S+) anneal_min=([\d.]+)")


def read_sample_data(csv_path: Path) -> list[dict]:
    """Read sample_id/temperature/anneal_min rows from a CSV. Accepts
    anneal_time as an alias for anneal_min -- mara_ot2.py's own batch CSV
    (the same file this is now pointed at, uploaded as its CSV runtime
    parameter -- see batch_starter.py) names that column anneal_time; both
    mean the same real-world quantity."""
    with csv_path.open(newline="") as fh:
        rows = list(csv.DictReader(fh))
    if not rows:
        raise ValueError(f"{csv_path} has no data rows")
    if "anneal_min" not in rows[0] and "anneal_time" in rows[0]:
        for row in rows:
            row["anneal_min"] = row["anneal_time"]
    for col in ("sample_id", "temperature", "anneal_min"):
        if col not in rows[0]:
            raise ValueError(f"{csv_path} is missing required column '{col}'")
    return rows


def parse_timestamp(value: str) -> datetime:
    """Parse an ISO-8601 timestamp from the Opentrons HTTP API (or the mock)."""
    return datetime.fromisoformat(value.replace("Z", "+00:00"))
