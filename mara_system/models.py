from dataclasses import dataclass

ROWS = ["A", "B", "C", "D"]
COLS = [1, 2, 3, 4]


def all_wells() -> list[str]:
    return [f"{row}{col}" for row in ROWS for col in COLS]


@dataclass
class StageResult:
    """Returned by a robot activity once its physical action completes."""

    well: str
    start_time: str
    end_time: str
    duration_seconds: float
    detail: str = ""
