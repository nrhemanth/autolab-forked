"""TIMER_START marker parsing. mara_drop_cast.py comments
"TIMER_START sample=<id> anneal_min=<n>" the moment a drop lands, which is
when that film's anneal clock starts."""

from __future__ import annotations

import re

TIMER_START_RE = re.compile(r"TIMER_START sample=(\S+) anneal_min=([\d.]+)")
