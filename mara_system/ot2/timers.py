"""Pure, I/O-free helpers for reading sample data and interpreting TIMER_START
markers. Ported from the real Mara repo's src/mara/timers.py.
"""

from __future__ import annotations

import csv
import re
from datetime import datetime
from pathlib import Path

from mara_system.ot2.shared import SampleRow

TIMER_START_RE = re.compile(r"TIMER_START sample=(\S+) anneal_min=([\d.]+)")


def read_sample_data(csv_path: Path) -> list[dict]:
    """Read sample_id/temperature/anneal_min rows from a CSV. Accepts
    anneal_time as an alias for anneal_min -- mara_ot2.py's own batch CSV
    (the same file this is now pointed at, uploaded as its CSV runtime
    parameter -- see batch_starter.py) names that column anneal_time; both
    mean the same real-world quantity.

    Accepts either temperature schema: a single 'temperature' column
    (MaraBatchWorkflow's single-hotplate CSV, read by heater_setpoint), or
    both 'anneal_temperature'/'hotcast_temperature' (TwoStepSynthesisWorkflow's
    two-hotplate CSV, read by anneal_heater_setpoint/hotcast_heater_setpoint)
    -- see those functions' own docstrings."""
    with csv_path.open(newline="") as fh:
        rows = list(csv.DictReader(fh))
    if not rows:
        raise ValueError(f"{csv_path} has no data rows")
    if "anneal_min" not in rows[0] and "anneal_time" in rows[0]:
        for row in rows:
            row["anneal_min"] = row["anneal_time"]
    for col in ("sample_id", "anneal_min"):
        if col not in rows[0]:
            raise ValueError(f"{csv_path} is missing required column '{col}'")
    has_single_temp = "temperature" in rows[0]
    has_two_step_temps = "anneal_temperature" in rows[0] and "hotcast_temperature" in rows[0]
    if not has_single_temp and not has_two_step_temps:
        raise ValueError(
            f"{csv_path} is missing a temperature column -- need either 'temperature' "
            "(single-hotplate pipelines) or both 'anneal_temperature' and "
            "'hotcast_temperature' (TwoStepSynthesisWorkflow's two-hotplate CSV)"
        )
    return rows


def heater_setpoint(rows: list[dict]) -> float:
    """MaraBatchWorkflow/single-hotplate pipelines only. All samples in a
    batch share one physical hotplate, so every row's temperature must
    agree -- ported verbatim from the real Mara repo's src/mara/timers.py.
    Called before starting a batch run (see dashboard.py's /runs handler and
    MaraBatchWorkflow's heater activation) so a CSV with inconsistent
    temperatures fails fast, before anything physical happens. See
    anneal_heater_setpoint/hotcast_heater_setpoint for
    TwoStepSynthesisWorkflow's two-hotplate equivalent."""
    temps = {float(r["temperature"]) for r in rows}
    if len(temps) > 1:
        raise ValueError(f"batch CSV has inconsistent temperatures for one hotplate: {sorted(temps)}")
    return temps.pop()


def hotcast_heater_setpoint(rows: list[dict]) -> float:
    """TwoStepSynthesisWorkflow only: the internal/deck hotplate's setpoint,
    from the hotcast_temperature column -- same one-value-per-batch
    validation as heater_setpoint(), just reading a differently-named column
    since the two-step CSV carries two independent setpoints (see
    anneal_heater_setpoint for the external one)."""
    temps = {float(r["hotcast_temperature"]) for r in rows}
    if len(temps) > 1:
        raise ValueError(f"batch CSV has inconsistent hotcast_temperature values: {sorted(temps)}")
    return temps.pop()


def anneal_heater_setpoint(rows: list[dict]) -> float:
    """TwoStepSynthesisWorkflow only: the external anneal hotplate's
    setpoint, from the anneal_temperature column -- see
    hotcast_heater_setpoint's own docstring."""
    temps = {float(r["anneal_temperature"]) for r in rows}
    if len(temps) > 1:
        raise ValueError(f"batch CSV has inconsistent anneal_temperature values: {sorted(temps)}")
    return temps.pop()


def parse_timestamp(value: str) -> datetime:
    """Parse an ISO-8601 timestamp from the Opentrons HTTP API (or the mock)."""
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def build_sample_rows(rows: list[dict]) -> list[SampleRow]:
    """Turn read_sample_data's rows into SampleRows, deriving film_id (the
    plate position, 1-16) from the film_num column when present -- the real
    mara_ot2.py batch CSV schema, where sample_id is an opaque id like
    "FUXIIW", not a position. Falls back to parsing sample_id itself as the
    position for the older preflight_manual.py-style minimal CSVs
    (sample_id, temperature, anneal_min only), where sample_id IS the
    numeric plate position."""
    return [
        SampleRow(
            sample_id=row["sample_id"],
            anneal_min=float(row["anneal_min"]),
            film_id=int(row["film_num"]) if row.get("film_num") else int(row["sample_id"]),
        )
        for row in rows
    ]
