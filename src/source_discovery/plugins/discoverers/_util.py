"""Small helpers shared by the built-in discoverers."""

from __future__ import annotations

import math
import re
from typing import Any

_PLACEHOLDER = re.compile(r"\{([A-Za-z0-9_.\-]+)\}")
# A count, alone or followed by "+" (at least) or by words: "1000", "1,000", "1000+", "1000 rows".
_COUNT = re.compile(r"\s*(\d{1,3}(?:,\d{3}){1,6}|\d{1,19})(?=\+|\s+\D|\s*$)")
_MAX_COUNT = 10**19  # a larger "count" is a mistake


def get_path(obj: Any, path: str | None, default: Any = None) -> Any:
    """Resolve a dotted path (``a.b.0.c``) in nested dicts/lists."""
    if not path:
        return obj
    current = obj
    for part in path.split("."):
        if isinstance(current, dict):
            if part not in current:
                return default
            current = current[part]
        elif isinstance(current, list) and part.lstrip("-").isdigit():
            index = int(part)
            if not -len(current) <= index < len(current):
                return default
            current = current[index]
        else:
            return default
    return current


def render(template: str, item: Any) -> str | None:
    """Fill ``{field}`` / ``{a.b}`` placeholders from *item*; ``None`` if one is missing."""
    missing = False

    def replace(match: re.Match[str]) -> str:
        nonlocal missing
        value = get_path(item, match.group(1))
        if value is None or isinstance(value, (dict, list)):
            missing = True
            return ""
        return str(value)

    result = _PLACEHOLDER.sub(replace, template)
    return None if missing else result


def log_hint(value: float | int | None, scale: float) -> float:
    """Map a count onto [0, 1] logarithmically; *scale* maps to 1.0."""
    if not value or value <= 0 or scale <= 1:
        return 0.0
    return max(0.0, min(1.0, math.log10(1 + float(value)) / math.log10(1 + scale)))


def as_count(value: Any) -> int:
    """A count from metadata written by people, or 0 when the value does not say one.

    ``1000``, ``"1,000"``, ``"1000 rows"`` and ``"1000+"`` (at least 1000) are 1000. Rather than
    a guess, 0 for ``"10K"``, ``"1.5M"``, ``"~1000"``, ``"1 000"``, ``"12.000"`` (a thousands
    separator or a decimal point?), a negative, infinite or absurdly large number, a list …
    """
    if isinstance(value, bool):
        return 0
    if isinstance(value, float):
        value = int(value) if math.isfinite(value) else 0
    elif isinstance(value, str):
        match = _COUNT.match(value)
        value = int(match.group(1).replace(",", "")) if match else 0
    elif not isinstance(value, int):
        return 0
    return value if 0 <= value < _MAX_COUNT else 0


def as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    return value if isinstance(value, list) else [value]
