"""Parse and validate a batch CSV before it goes to the OT-2. Pure (no I/O,
no hardware), so the web app can use it for the preview table.

The checks mirror what mara_formulate.py / mara_drop_cast.py do themselves
on the robot (_load_sample_data_from_csv, validate_sample_parameters,
validate_well_labels). Catching them here means a bad CSV fails in the
browser instead of after an upload and a deck photo. The protocols stay the
source of truth: if you change a limit there, change it here too.
"""

from __future__ import annotations

import csv
import io
import re

from mara_system.models import FILM_WELLS, film_well

REQUIRED_COLUMNS = (
    "sample_id",
    "film_num",
    "well",
    "anneal_time",
    "anneal_temperature",
    "hotcast_temperature",
    "PbI2_vol",
    "MAI_vol",
    "BAAc_vol",
)
MAX_VOLUME_UL = 290.0
MAX_TEMPERATURE_C = 150.0
MAX_ANNEAL_MIN = 60.0
MAX_SOURCE_WELLS = 16
_SOURCE_WELL_RE = re.compile(r"^[A-H](?:[1-9]|1[0-2])$")


def parse_batch_csv(text: str) -> tuple[list[dict], list[str]]:
    """Returns (rows, errors). Each row has: sample_id, film_id, film_well,
    source_well, anneal_min, anneal_temperature, hotcast_temperature,
    vol_PbI2, vol_MAI, vol_BAAc. Rows are returned even when there are
    errors, so the preview can show what was read."""
    text = text.lstrip("﻿")  # Excel's UTF-8 BOM
    reader = csv.DictReader(io.StringIO(text))
    header = [h.strip() for h in (reader.fieldnames or [])]
    missing = [c for c in REQUIRED_COLUMNS if c not in header]
    if missing:
        return [], [f"Missing column(s): {', '.join(missing)}"]

    rows: list[dict] = []
    errors: list[str] = []
    for line_no, raw in enumerate(reader, start=2):
        raw = {(k or "").strip(): (v or "").strip() for k, v in raw.items()}
        if not any(raw.values()):
            continue  # blank line
        sid = raw["sample_id"] or f"(line {line_no})"
        try:
            row = {
                "sample_id": raw["sample_id"],
                "film_id": int(raw["film_num"]),
                "source_well": raw["well"].upper(),
                "anneal_min": float(raw["anneal_time"]),
                "anneal_temperature": float(raw["anneal_temperature"]),
                "hotcast_temperature": float(raw["hotcast_temperature"]),
                "vol_PbI2": float(raw["PbI2_vol"]),
                "vol_MAI": float(raw["MAI_vol"]),
                "vol_BAAc": float(raw["BAAc_vol"]),
            }
        except ValueError as exc:
            errors.append(f"Line {line_no} ({sid}): {exc}")
            continue
        row["film_well"] = film_well(row["film_id"]) if 1 <= row["film_id"] <= len(FILM_WELLS) else None
        rows.append(row)

        if not row["sample_id"]:
            errors.append(f"Line {line_no}: sample_id is empty")
        if row["film_well"] is None:
            errors.append(f"{sid}: film_num must be 1-{len(FILM_WELLS)}, got {row['film_id']}")
        for key, label in (("vol_PbI2", "PbI2_vol"), ("vol_MAI", "MAI_vol"), ("vol_BAAc", "BAAc_vol")):
            if not 0 <= row[key] <= MAX_VOLUME_UL:
                errors.append(f"{sid}: {label} must be 0-{MAX_VOLUME_UL:g} µL, got {row[key]:g}")
        for key in ("anneal_temperature", "hotcast_temperature"):
            if not 0 <= row[key] <= MAX_TEMPERATURE_C:
                errors.append(f"{sid}: {key} must be 0-{MAX_TEMPERATURE_C:g} °C, got {row[key]:g}")
        if not 0 <= row["anneal_min"] <= MAX_ANNEAL_MIN:
            errors.append(f"{sid}: anneal_time must be 0-{MAX_ANNEAL_MIN:g} min, got {row['anneal_min']:g}")
        if not _SOURCE_WELL_RE.match(row["source_well"]):
            errors.append(f"{sid}: well {row['source_well']!r} is not a 96-well plate address (A1-H12)")

    if not rows and not errors:
        errors.append("The CSV has no data rows.")

    film_ids = [r["film_id"] for r in rows]
    dupes = sorted({f for f in film_ids if film_ids.count(f) > 1})
    if dupes:
        errors.append(f"film_num used by more than one sample: {', '.join(map(str, dupes))}")
    sample_ids = [r["sample_id"] for r in rows if r["sample_id"]]
    dupe_ids = sorted({s for s in sample_ids if sample_ids.count(s) > 1})
    if dupe_ids:
        errors.append(f"sample_id used more than once: {', '.join(dupe_ids)}")
    sources = list(dict.fromkeys(r["source_well"] for r in rows))
    if len(sources) > MAX_SOURCE_WELLS:
        errors.append(f"At most {MAX_SOURCE_WELLS} unique source wells, got {len(sources)}")
    return rows, errors
