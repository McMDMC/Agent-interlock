"""Live machine state as a condition for a tool call.

    [quantities.pressure]
    unit = "bar"
    range = [0, 250]

    [signals.pressure_ma]
    measures = "pressure"
    type = "analog"
    scale = [4, 20]            # raw value at range low / high

    [signals.pressure_low]
    measures = "pressure"
    type = "switch"
    below = 5                  # true while the pressure is below 5 bar

    [[tools.reset_fault.require]]
    quantity = "pressure"
    max = 5
    signals = 2                # this many signals must each prove it

A condition names the physical quantity, not a sensor. Every signal says
which values of the quantity are possible given what it reads: an interval.
From that:

* A signal that is missing, too old, flagged bad, not a number or outside
  its electrical band refuses the call (rule ``signal:<name>``).
* Signals whose intervals do not overlap contradict each other. One of them
  is wrong, nobody knows which, the call is refused (``plausibility:<q>``).
* The condition holds only if the required number of signals each prove it
  alone (``require:<q>``).

The values come from the machine through a read-only source the operator
wires up, never from the agent's arguments. A refusal here is not counted
as a violation of the agent: it did not break the machine's sensor.

``interlock faults`` breaks these signals one by one and shows which fault
would let a call through.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from ._toml import PolicyError, _finite, _is_number, _known, _number, _pair, _table

KINDS = ("analog", "switch", "heartbeat")
SHARED = "shared"  # the source of every signal that does not name one


@dataclass(frozen=True, slots=True)
class Reading:
    """One value from the machine. ``ts`` is on the interlock's clock (default: monotonic).

    For a heartbeat, ``ts`` is when the counter last *changed*. For everything
    else it is when the source last knew the value to be accurate.
    """

    value: Any
    ts: float
    good: bool = True  # e.g. OPC UA StatusCode severity Good


# Called with the interlock's lock held: return what you have, don't block.
SignalSource = Callable[[], Mapping[str, Reading]]


@dataclass(frozen=True, slots=True)
class Quantity:
    name: str
    unit: str
    lo: float
    hi: float

    def show(self, v: float) -> str:
        return f"{v:.6g} {self.unit}".strip()


@dataclass(frozen=True, slots=True)
class Signal:
    name: str
    kind: str
    max_age_s: float
    quantity: Quantity | None = None  # None only for a heartbeat
    source: str = SHARED  # signals of one source fail together
    max_skew_s: float = 0.0  # a timestamp this far ahead of our clock is still fine
    tolerance: float = 0.0  # measuring error, in the quantity's unit
    scale: tuple[float, float] | None = None  # raw at range low / high; None: raw is the value
    valid: tuple[float, float] = (0.0, 0.0)  # raw values outside mean a broken loop
    below: float | None = None  # switch: true while the quantity is below this ...
    above: float | None = None  # ... or above this

    # ------------------------------------------------------------- reading it

    def problem(self, r: Reading | None, now: float) -> str | None:
        """Why this reading cannot be used, or None."""
        if r is None:
            return "no value"
        age = now - r.ts
        if not -self.max_skew_s <= age <= self.max_age_s:  # also refuses a nan timestamp
            if age < 0:
                return f"timestamp lies {-age:.3g} s ahead of our clock (max_skew_s)"
            if self.kind == "heartbeat":
                return f"counter stands still for {age:.3g} s (max {self.max_age_s:g} s)"
            return f"value is {age:.3g} s old (max {self.max_age_s:g} s)"
        if r.good is not True:
            return "source marks the value as bad"
        if self.kind == "heartbeat":
            return None
        if self.kind == "switch":
            return None if isinstance(r.value, bool) else f"not a switch state: {r.value!r:.40}"
        # The one place where nan, inf, None and text are told from a measurement.
        if not _is_number(r.value) or not _finite(r.value):
            return f"not a finite number: {r.value!r:.40}"
        lo, hi = self.valid
        if not lo <= r.value <= hi:
            return f"raw value {r.value:g} outside {lo:g}..{hi:g} (broken loop?)"
        return None

    def interval(self, value: Any) -> tuple[float, float]:
        """Values of the quantity that are possible given this (usable) raw value."""
        t, q = self.tolerance, self.quantity
        assert q is not None
        if self.kind == "switch":
            limit = self.below if self.below is not None else self.above
            assert limit is not None
            is_low = value if self.below is not None else not value
            return (-math.inf, limit + t) if is_low else (limit - t, math.inf)
        v = self.physical(value)
        # A transmitter at the end of its range says "at least" or "at most".
        return (-math.inf if v <= q.lo else v - t, math.inf if v >= q.hi else v + t)

    def physical(self, raw: float) -> float:
        q = self.quantity
        assert q is not None
        if self.scale is None:
            return float(raw)
        s0, s1 = self.scale
        return q.lo + (raw - s0) / (s1 - s0) * (q.hi - q.lo)

    def raw(self, v: float) -> float:
        """Inverse of ``physical``, cut to the band a working transmitter stays in."""
        q = self.quantity
        assert q is not None
        if self.scale is not None:
            s0, s1 = self.scale
            v = s0 + (v - q.lo) / (q.hi - q.lo) * (s1 - s0)
        return min(max(v, self.valid[0]), self.valid[1])


@dataclass(frozen=True, slots=True)
class Require:
    """A condition on a quantity that must hold when the call runs."""

    quantity: Quantity
    min: float | None
    max: float | None
    signals: int  # how many signals must each prove it alone

    def proven_by(self, interval: tuple[float, float]) -> bool:
        lo, hi = interval
        return (self.min is None or lo >= self.min) and (self.max is None or hi <= self.max)

    def holds(self, v: float) -> bool:
        return self.proven_by((v, v))

    def __str__(self) -> str:
        q = self.quantity
        if self.min is not None and self.max is not None:
            return f"{q.name} {self.min:g} to {q.show(self.max)}"
        if self.max is not None:
            return f"{q.name} <= {q.show(self.max)}"
        return f"{q.name} >= {q.show(self.min or 0.0)}"


def judge(
    requires: tuple[Require, ...],
    signals: Mapping[str, Signal],
    readings: Mapping[str, Reading],
    now: float,
) -> tuple[str, str] | None:
    """(rule, reason) of the first condition that is not proven, or None if all are."""
    for req in requires:
        q = req.quantity
        mine = [s for s in signals.values() if s.quantity is not None and s.quantity.name == q.name]
        sources = {s.source for s in mine}
        beats = [s for s in signals.values() if s.kind == "heartbeat" and s.source in sources]
        for s in (*beats, *mine):
            if (why := s.problem(readings.get(s.name), now)) is not None:
                return f"signal:{s.name}", f"{s.name}: {why}"
        seen = {s.name: s.interval(readings[s.name].value) for s in mine}
        low = max(seen, key=lambda n: seen[n][0])  # says it is at least this much
        high = min(seen, key=lambda n: seen[n][1])  # says it is at most this much
        if seen[low][0] > seen[high][1]:
            return (
                f"plausibility:{q.name}",
                f"{low} says {q.name} >= {q.show(seen[low][0])}, "
                f"{high} says <= {q.show(seen[high][1])}",
            )
        proofs = sum(map(req.proven_by, seen.values()))
        if proofs < req.signals:
            said = ", ".join(f"{n}: {_span(q, iv)}" for n, iv in seen.items())
            return (
                f"require:{q.name}",
                f"needs {req}, proven by {proofs} of {req.signals} signals ({said})",
            )
    return None


STATE_RULES = ("signal", "plausibility", "require")


def is_state_rule(rule: str) -> bool:
    """The machine's state refused the call, not something the agent did."""
    return rule.partition(":")[0] in STATE_RULES


def snapshot(readings: Mapping[str, Reading], now: float) -> dict[str, Any]:
    """What the decision was based on, for the audit log (always valid JSON)."""
    out: dict[str, Any] = {}
    for name, r in readings.items():
        plain = isinstance(r.value, bool) or (_is_number(r.value) and _finite(r.value))
        entry: dict[str, Any] = {"value": r.value if plain else repr(r.value)[:40]}
        age = now - r.ts
        entry["age_s"] = round(age, 3) if math.isfinite(age) else None
        if r.good is not True:
            entry["good"] = False
        out[name] = entry
    return out


def _span(q: Quantity, iv: tuple[float, float]) -> str:
    lo, hi = iv
    if lo == hi:
        return q.show(lo)
    if math.isinf(lo):
        return f"<= {q.show(hi)}"
    if math.isinf(hi):
        return f">= {q.show(lo)}"
    return f"{lo:.6g}..{q.show(hi)}"


# --------------------------------------------------------------------- parsing


def parse_quantities(data: Any) -> dict[str, Quantity]:
    out = {}
    for name, spec in _table("quantities", data).items():
        where = f"quantities.{name}"
        _known(where, _table(where, spec), {"unit", "range"})
        unit = spec.get("unit", "")
        if not isinstance(unit, str):
            raise PolicyError(f"{where}.unit must be a string")
        lo, hi = _pair(f"{where}.range", spec.get("range"))
        out[name] = Quantity(name, unit, lo, hi)
    return out


_COMMON = {"type", "max_age_s", "max_skew_s", "source"}
_KEYS = {
    "analog": _COMMON | {"measures", "tolerance", "scale", "valid"},
    "switch": _COMMON | {"measures", "tolerance", "below", "above"},
    "heartbeat": _COMMON,
}
_NE43 = (3.8, 20.5)  # NAMUR NE 43: measuring range of a 4-20 mA loop; outside is a failure signal


def parse_signals(data: Any, quantities: dict[str, Quantity]) -> dict[str, Signal]:
    return {
        name: _signal(f"signals.{name}", name, _table(f"signals.{name}", spec), quantities)
        for name, spec in _table("signals", data).items()
    }


def _signal(where: str, name: str, spec: dict[str, Any], quantities: dict[str, Quantity]) -> Signal:
    kind = spec.get("type")
    if kind not in KINDS:
        raise PolicyError(f"{where}.type must be one of {KINDS}, got {kind!r}")
    _known(where, spec, _KEYS[kind])
    age = _number(f"{where}.max_age_s", spec.get("max_age_s"))  # required: no silent default
    skew = _number(f"{where}.max_skew_s", spec.get("max_skew_s", 0))
    tol = _number(f"{where}.tolerance", spec.get("tolerance", 0))
    if age <= 0 or skew < 0 or tol < 0:
        raise PolicyError(f"{where}: need max_age_s > 0, max_skew_s >= 0, tolerance >= 0")
    source = spec.get("source", SHARED)
    if not isinstance(source, str) or not source:
        raise PolicyError(f"{where}.source must be a name")
    if kind == "heartbeat":
        return Signal(name, kind, age, source=source, max_skew_s=skew)
    q = quantities.get(spec.get("measures", ""))
    if q is None:
        raise PolicyError(f"{where}.measures must name one of the [quantities]")
    base = {"quantity": q, "source": source, "max_skew_s": skew, "tolerance": tol}
    if kind == "switch":
        limits = {k: _number(f"{where}.{k}", spec[k]) for k in ("below", "above") if k in spec}
        if len(limits) != 1:
            raise PolicyError(f"{where} needs either below or above")
        if not all(q.lo < v < q.hi for v in limits.values()):
            raise PolicyError(f"{where}: the switching point must lie inside {q.name}'s range")
        return Signal(name, kind, age, **base, **limits)
    scale = _pair(f"{where}.scale", spec["scale"]) if "scale" in spec else None
    if "valid" in spec:
        valid = _pair(f"{where}.valid", spec["valid"])
    else:
        valid = _NE43 if scale == (4.0, 20.0) else scale or (q.lo, q.hi)
    return Signal(name, kind, age, **base, scale=scale, valid=valid)


def parse_requires(
    where: str, data: Any, quantities: dict[str, Quantity], signals: dict[str, Signal]
) -> tuple[Require, ...]:
    if not isinstance(data, list):
        raise PolicyError(f"{where} must be an array of tables ([[{where}]])")
    out = []
    for i, spec in enumerate(data):
        w = f"{where}[{i}]"
        _known(w, _table(w, spec), {"quantity", "min", "max", "signals"})
        q = quantities.get(spec.get("quantity", ""))
        if q is None:
            raise PolicyError(f"{w}.quantity must name one of the [quantities]")
        lo, hi = (_number(f"{w}.{k}", spec[k]) if k in spec else None for k in ("min", "max"))
        if lo is None and hi is None:
            raise PolicyError(f"{w} needs min or max")
        if lo is not None and hi is not None and lo > hi:
            raise PolicyError(f"{w}: min {lo:g} > max {hi:g}")
        n = spec.get("signals", 1)
        if not isinstance(n, int) or isinstance(n, bool) or n < 1:
            raise PolicyError(f"{w}.signals must be an integer >= 1")
        req = Require(q, lo, hi, n)
        able = [s.name for s in signals.values() if s.quantity is q and _can_prove(s, req)]
        if len(able) < n:
            raise PolicyError(
                f"{w}: {len(able)} of the required {n} signals can prove {req} ({able or 'none'}); "
                "the tool could never run"
            )
        out.append(req)
    return tuple(out)


def _can_prove(s: Signal, req: Require) -> bool:
    if s.kind == "switch":
        return any(req.proven_by(s.interval(state)) for state in (True, False))
    q = req.quantity
    ends = [v for v in (req.min, req.max) if v is not None]
    middle = sum(ends) / len(ends) if len(ends) == 2 else None
    points = [q.lo, q.hi, middle, *(e + d for e in ends for d in (-s.tolerance, s.tolerance))]
    return any(
        req.proven_by(s.interval(s.raw(v))) for v in points if v is not None and q.lo <= v <= q.hi
    )
