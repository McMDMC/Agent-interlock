"""Small helpers shared by the policy parsers."""

from __future__ import annotations

import math
from typing import Any


class PolicyError(ValueError):
    """Raised when a policy file is invalid."""


def _known(where: str, spec: dict[str, Any], keys: set[str]) -> None:
    if extra := set(spec) - keys:
        raise PolicyError(f"{where}: unknown keys {sorted(extra)}")


def _table(where: str, v: Any) -> dict[str, Any]:
    if not isinstance(v, dict):
        raise PolicyError(f"{where} must be a table")
    return v


def _is_number(v: Any) -> bool:
    return isinstance(v, int | float) and not isinstance(v, bool)


def _finite(v: int | float) -> bool:
    """math.isfinite, but False (not OverflowError) for an int no float can hold."""
    try:
        return math.isfinite(v)
    except OverflowError:
        return False


def _number(where: str, v: Any) -> float:
    if not _is_number(v) or not _finite(v):
        raise PolicyError(f"{where} must be a finite number")
    return float(v)


def _pair(where: str, v: Any) -> tuple[float, float]:
    if not isinstance(v, list) or len(v) != 2:
        raise PolicyError(f"{where} must be [low, high]")
    lo, hi = _number(where, v[0]), _number(where, v[1])
    if lo >= hi:
        raise PolicyError(f"{where} must be [low, high] with low < high")
    return lo, hi
