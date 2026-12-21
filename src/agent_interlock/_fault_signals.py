"""Signal part of ``interlock faults``: break sensors, look for calls that still run.

The question for every fault is: which true value of the quantity, among
those at which the tool must not run, still gets a call through, and how far
off is the worst of them?

This does not sample. Whether a call runs is a set of comparisons between
the readings, the limits and the switching points, so the answer can only
change at finitely many true values: at a limit, a switching point or the
end of a range, shifted by the tolerances, and where the interval of a good
signal parts from that of the broken one. Those points and both sides of
them are evaluated. ``tests/test_faults_random.py`` checks that claim
against brute force.

The comparisons are the engine's own (``signals.judge``). Every "runs" and
at least one refusal per fault are decided by the complete engine.
"""

from __future__ import annotations

import itertools
import math
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, replace
from typing import Any

from .decision import Decision, Verdict
from .policy import Policy, ToolRule
from .signals import Quantity, Reading, Signal, judge

NOW = 1_000_000.0  # the clock of the whole analysis stands still

Readings = dict[str, "Reading | None"]  # None: no value at all


@dataclass(frozen=True, slots=True)
class Mode:
    """One way to break one signal, or all signals of one source."""

    label: str
    signals: frozenset[str]
    variants: tuple[tuple[Readings, str], ...]  # what the broken ones deliver, in words
    pairs: bool = True  # worth combining; faults that are refused outright are not


@dataclass(frozen=True, slots=True)
class Finding:
    fault: str
    runs: bool
    detail: str  # the counterexample, or the rule that refused
    at: float | None = None  # worst true value at which the call ran
    hidden: bool = False  # nobody notices the fault while the machine is in order
    pair: bool = False


class SignalBench:
    """The live conditions of one tool. ``decide`` asks the real engine."""

    def __init__(
        self, policy: Policy, rule: ToolRule, decide: Callable[[dict[str, Reading]], Decision]
    ) -> None:
        self.rule, self.signals, self.decide = rule, policy.signals, decide
        self.quantities = list({r.quantity.name: r.quantity for r in rule.require}.values())
        self.safe: dict[str, float] = {}
        self.unmet = ""  # quantity that has no value at which the tool may run
        for q in self.quantities:
            mine = tuple(r for r in rule.require if r.quantity is q)
            works = [
                v
                for v in self.points(q)
                if self.holds(q, v)
                and judge(mine, self.signals, self.healthy({q.name: v}), NOW) is None
            ]
            if not works:
                self.unmet = q.name
                return
            self.safe[q.name] = works[len(works) // 2]

    def healthy(self, true: dict[str, float]) -> dict[str, Reading]:
        """Every signal works and shows exactly what is true."""
        return {
            s.name: Reading(shown(s, true[s.quantity.name])[0] if s.quantity else 0, NOW)
            for s in self.signals.values()
            if s.quantity is None or s.quantity.name in true
        }

    def measuring(self, q: Quantity) -> list[Signal]:
        return [s for s in self.signals.values() if s.quantity is q]

    def holds(self, q: Quantity, v: float) -> bool:
        return all(r.holds(v) for r in self.rule.require if r.quantity is q)

    def excess(self, q: Quantity, v: float | None) -> float:
        """How far v is outside of what the tool allows."""
        d = 0.0
        for r in self.rule.require:
            if r.quantity is q and v is not None:
                d = max(d, v - r.max if r.max is not None else 0.0)
                d = max(d, r.min - v if r.min is not None else 0.0)
        return d

    # ------------------------------------------------------ where to look

    def points(self, q: Quantity, shifts: Iterable[float] = (0.0,)) -> list[float]:
        """Values at which a comparison changes (shifted), both sides, one in every gap."""
        marks = {q.lo, q.hi}
        for r in self.rule.require:
            if r.quantity is q:
                marks |= {v for v in (r.min, r.max) if v is not None}
        for s in self.measuring(q):
            if s.kind == "switch":
                marks.add(_limit(s))
            else:
                marks |= {s.physical(end) for end in s.valid}
        ordered = sorted({m + s for m in marks for s in shifts})
        out = _around(q, ordered) | {(a + b) / 2 for a, b in itertools.pairwise(ordered)}
        return sorted(v for v in out if q.lo <= v <= q.hi)

    # -------------------------------------------------------------- search

    def analyse(self, q: Quantity) -> Iterator[Finding]:
        unseen: dict[str, Mode] = {}  # the variants of a fault that nobody would notice
        left = []
        for mode in list(self.modes(q)):
            text, at, rule = self.worst(q, mode)
            hidden = tuple(v for v in mode.variants if self.unnoticed(q, v[0]))
            if text is not None:
                yield Finding(mode.label, True, text, at, bool(hidden))
                continue  # dangerous by itself: combining it says nothing new
            yield Finding(mode.label, False, rule, hidden=bool(hidden))
            if mode.pairs:
                left.append(mode)
                unseen[mode.label] = replace(mode, variants=hidden)
        # Two faults, of which the first went unnoticed.
        for a, b in itertools.combinations(left, 2):
            if a.signals & b.signals:
                continue
            found = []
            for first, second in ((unseen[a.label], b), (unseen[b.label], a)):
                text, at, _ = self.worst(q, first, second)
                if text is not None:
                    label = f"{first.label} + {second.label}"
                    found.append(Finding(label, True, text, at, pair=True))
            if found:
                yield max(found, key=lambda f: self.excess(q, f.at))

    def unnoticed(self, q: Quantity, broken: Readings) -> bool:
        """The fault is there, the machine is in order, the tool runs."""
        for v in self.points(q):
            if self.holds(q, v):
                readings = _merge(self.healthy({**self.safe, q.name: v}), broken)
                if judge(self.rule.require, self.signals, readings, NOW) is None:
                    return True
        return False

    def worst(self, q: Quantity, *faults: Mode) -> tuple[str | None, float | None, str]:
        """The true value furthest outside the limit at which the call still runs.

        (counterexample, that value, "") or (None, None, rule that refused the call).
        """
        names = frozenset().union(*(m.signals for m in faults))
        good = [s for s in self.measuring(q) if s.name not in names]
        shifts = {k * s.tolerance for s in good for k in (-2, -1, 0, 1, 2)} | {0.0}
        # With every signal broken, the readings no longer depend on the true value.
        base = set(self.points(q, shifts) if good else (q.lo, q.hi))
        rest = self.healthy(self.safe)
        shows = {v: list(_combinations(good, v)) for v in base}
        best, text, at, rule = 0.0, None, None, ""
        for combo in itertools.product(*(m.variants for m in faults)):
            broken = {k: r for part, _ in combo for k, r in part.items()}
            if rule and not self.could_run(q, broken):
                continue
            true = set(base)
            if good:
                # A good signal contradicts the broken one where their intervals part:
                # at an end of the broken one's, shifted by the good one's tolerance.
                for name, r in broken.items():
                    s = self.signals[name]
                    if s.quantity is q and r is not None and s.problem(r, NOW) is None:
                        ends = [v for v in s.interval(r.value) if math.isfinite(v)]
                        true |= _around(q, [v + t for v in ends for t in shifts])
            for excess, v in sorted(((self.excess(q, v), v) for v in true), reverse=True):
                if excess <= best:
                    break  # sorted: nothing worse follows
                if not q.lo <= v <= q.hi:
                    continue
                for good_ones in shows.get(v) or _combinations(good, v):
                    readings = _merge({**rest, **good_ones}, broken)
                    hit = judge(self.rule.require, self.signals, readings, NOW)
                    if hit is not None and rule:
                        continue
                    d = self.decide(readings)
                    if d.verdict is not Verdict.ALLOW:
                        rule = rule or d.rule
                        continue
                    best, at = excess, v
                    limits = " and ".join(str(r) for r in self.rule.require if r.quantity is q)
                    said = " and ".join(what for _, what in combo if what)
                    text = f"runs at {q.show(v)} (allowed: {limits})" + (said and f": {said}")
                    break
        return text, at, rule

    def could_run(self, q: Quantity, broken: Readings) -> bool:
        """Do the broken signals agree, and prove enough without any good one?"""
        seen = []
        for name, r in broken.items():
            s = self.signals[name]
            if s.problem(r, NOW) is not None:
                return False
            if s.quantity is q and r is not None:
                seen.append(s.interval(r.value))
        if max(lo for lo, _ in seen) > min(hi for _, hi in seen):
            return False
        needs = [r for r in self.rule.require if r.quantity is q]
        return all(sum(map(need.proven_by, seen)) >= need.signals for need in needs)

    # -------------------------------------------------------------- faults

    def modes(self, q: Quantity) -> Iterator[Mode]:
        mine = self.measuring(q)
        sources = {s.source for s in mine}
        beats = [s for s in self.signals.values() if s.quantity is None and s.source in sources]
        for s in mine:
            yield from self._electrical(q, s)
        for s in (*mine, *beats):
            yield from self._transmission(s)
        for source in sorted(sources):
            group = [s for s in (*mine, *beats) if s.source == source]
            if len(group) > 1:
                yield self._frozen_source(q, source, group)

    def _electrical(self, q: Quantity, s: Signal) -> Iterator[Mode]:
        def always(value: Any, what: str) -> tuple[Readings, str]:
            return {s.name: Reading(value, NOW)}, f"{s.name} {what}"

        def mode(label: str, *variants: tuple[Readings, str]) -> Mode:
            return Mode(f"{s.name}: {label}", frozenset({s.name}), variants)

        if s.kind == "switch":
            yield mode("wire break or contact stuck open", always(False, "is open"))
            yield mode("contact welded or short circuit", always(True, "is closed"))
            return
        if s.scale is not None:
            s0, s1 = s.scale
            loop = s.scale == (4.0, 20.0)
            unit = " mA" if loop else ""
            yield mode(f"wire break (0{unit})", always(0.0, f"reads 0{unit}"))
            if loop:
                yield mode("failure signal low (3.6 mA)", always(3.6, "reads 3.6 mA"))
            top = s1 + (s1 - s0) / 10
            name = f"short circuit or over-range ({top:g}{unit})"
            yield mode(name, always(top, f"reads {top:g}{unit}"))
        tol = {t.tolerance for t in self.measuring(q)}
        shifts = {a * t + b * s.tolerance for a in (-1, 0, 1) for t in tol for b in (-1, 0, 1)}
        frozen = [always(s.raw(v), f"shows {q.show(v)}") for v in self.points(q, shifts)]
        yield mode("frozen or wrong by an offset", *frozen)

    def _transmission(self, s: Signal) -> Iterator[Mode]:
        """What a network, a server or a driver does to a value. Carries a value that would pass."""
        good = shown(s, self.safe[s.quantity.name])[0] if s.quantity else 0
        old = "value too old" if s.quantity else "counter stands still"
        faults: dict[str, Reading | None] = {
            "no value": None,
            old: Reading(good, _too_old(s)),
            "timestamp from the future": Reading(good, NOW + s.max_skew_s + 1e-3),
            "marked bad by the source": Reading(good, NOW, good=False),
        }
        if s.kind == "analog":
            faults["nan"] = Reading(math.nan, NOW)
            faults["infinite"] = Reading(-math.inf, NOW)
            faults["text instead of a number"] = Reading(str(good), NOW)
        elif s.kind == "switch":
            faults["number instead of a switch state"] = Reading(int(good), NOW)
        for label, r in faults.items():
            yield Mode(f"{s.name}: {label}", frozenset({s.name}), (({s.name: r}, ""),), pairs=False)

    def _frozen_source(self, q: Quantity, source: str, group: list[Signal]) -> Mode:
        """The PLC image or the server stands still: old values, fresh timestamps, no life bit."""
        variants = []
        for v in self.points(q):
            if self.holds(q, v):
                part: Readings = {
                    s.name: Reading(shown(s, v)[0], NOW) if s.quantity else Reading(0, _too_old(s))
                    for s in group
                }
                variants.append((part, f"every value of {source!r} still shows {q.show(v)}"))
        names = frozenset(s.name for s in group)
        label = f"source {source!r}: all values frozen, timestamps fresh"
        return Mode(label, names, tuple(variants))


def shown(s: Signal, v: float) -> list[Any]:
    """Raw values a working signal may show at true value v. The first is the exact one."""
    if s.kind == "switch":
        limit = _limit(s)
        state = v < limit if s.below is not None else v > limit
        return [state, not state] if abs(v - limit) <= s.tolerance else [state]
    return list(dict.fromkeys(s.raw(v + e) for e in (0.0, -s.tolerance, s.tolerance)))


def _combinations(good: list[Signal], v: float) -> Iterator[dict[str, Reading]]:
    """What the good signals may show together at true value v. Only the extremes matter."""
    options = [shown(s, v) for s in good]
    options = [
        o[1:] if s.kind == "analog" and len(o) > 1 else o
        for s, o in zip(good, options, strict=True)
    ]
    for values in itertools.product(*options):
        yield {s.name: Reading(value, NOW) for s, value in zip(good, values, strict=True)}


def _merge(readings: dict[str, Reading], broken: Readings) -> dict[str, Reading]:
    return {k: r for k, r in {**readings, **broken}.items() if r is not None}


def _around(q: Quantity, values: Iterable[float]) -> set[float]:
    eps = (q.hi - q.lo) * 1e-6
    return {v + e for v in values for e in (-eps, 0.0, eps)}


def _limit(s: Signal) -> float:
    limit = s.below if s.below is not None else s.above
    assert limit is not None
    return limit


def _too_old(s: Signal) -> float:
    return NOW - s.max_age_s * 1.001 - 1e-6
