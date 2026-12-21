"""Fault analysis of a policy: break one thing at a time and see whether a call still runs.

    interlock faults cell.toml

The policy is loaded into the real engine, not into a model of it. For every
tool the analysis builds a call that is allowed, then

* spoils its arguments (beyond the limits, nan, wrong type, inside a zone),
* breaks each signal the tool depends on (wire break, short circuit, stuck
  contact, frozen value, stale, no value) while the true value of the
  quantity is one at which the tool must not run,
* breaks two signals, where the first fault is one nobody would notice,
* latches the E-stop and a lockout and holds an approval against them.

Every call that runs although it must not is reported with the values that
let it through, and with how far off the true value can be.

This borrows the question from a failure mode and effects analysis ("which
single fault is dangerous, and does anyone notice?"). It is not one: it says
nothing about how likely a fault is, and nothing about faults outside the
policy, the drive or the tool behind it. See ``LIMITS``.
"""

from __future__ import annotations

import itertools
import json
import math
import sys
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

from ._fault_signals import NOW, SignalBench
from ._version import __version__
from .audit import NullAudit
from .decision import Approval, Decision, ToolCall, Verdict
from .engine import Interlock
from .policy import ParamRule, Policy, PolicyError, ToolRule
from .signals import Reading

REFUSED = "refused"
DANGEROUS = "dangerous"  # runs although a stated condition or limit is violated
OPEN = "open"  # nothing in the policy limits this
UNTESTED = "untested"  # could not be analysed; not the same as fine
RESIDUAL = "residual"  # runs, but only after two independent faults
FAILING = (DANGEROUS, OPEN, UNTESTED)

LIMITS = (
    "A source that lies consistently (manipulated PLC or OPC UA server) passes every check here.",
    "The state is checked when the call is decided. It can change before the tool acts.",
    "Three or more independent faults are not analysed.",
    "Not a safety component: the machine's own protective functions stay in charge.",
)
_PATH_LIMIT = "A frozen robot pose is not detected: the path check has a single pose source."


@dataclass(frozen=True, slots=True)
class Case:
    tool: str
    group: str  # "arguments" | "signals" | "two faults" | "latches" | "trips" | "pose"
    fault: str
    outcome: str
    detail: str = ""  # which rule refused it, or what let it through
    hidden: bool = False  # signals: with this fault the tool still works, so nobody notices it
    at: float | None = None  # signals: worst true value at which the call still ran


@dataclass(slots=True)
class Report:
    policy: str  # sha256
    mode: str
    cases: list[Case] = field(default_factory=list)
    limits: tuple[str, ...] = LIMITS
    conditions: dict[str, list[str]] = field(default_factory=dict)  # tool -> what it requires

    @property
    def ok(self) -> bool:
        return not any(c.outcome in FAILING for c in self.cases)

    def count(self, outcome: str) -> int:
        return sum(c.outcome == outcome for c in self.cases)

    def to_dict(self) -> dict[str, Any]:
        return {
            "format": "agent-interlock-faults/1",
            "version": __version__,
            "policy": self.policy,
            "mode": self.mode,
            "ok": self.ok,
            "conditions": self.conditions,
            "cases": [
                {
                    "tool": c.tool,
                    "group": c.group,
                    "fault": c.fault,
                    "outcome": c.outcome,
                    "detail": c.detail,
                    **({"hidden": c.hidden} if c.group == "signals" else {}),
                    **({"at": c.at} if c.at is not None else {}),
                }
                for c in self.cases
            ],
            "limits": list(self.limits),
        }


def analyse(policy: Policy) -> Report:
    report = Report(policy.digest, policy.mode)
    for rule in policy.tools.values():
        _Bench(policy, rule, report).run()
    if any(t.path for t in policy.tools.values()):
        report.limits = (_PATH_LIMIT, *LIMITS)
    return report


def require_pass(policy: Policy) -> Report:
    """Self-test for a gateway: PolicyError if a single fault or wrong call gets through."""
    report = analyse(policy)
    if not report.ok:
        bad = [c for c in report.cases if c.outcome in FAILING]
        lines = [f"  {c.outcome}: {c.tool}: {c.fault}: {c.detail}" for c in bad]
        raise PolicyError("\n".join(["self-test failed", *lines]))
    return report


# ----------------------------------------------------------------- test bench


class _Bench:
    """One tool on the real engine, with everything around it simulated."""

    def __init__(self, policy: Policy, rule: ToolRule, report: Report) -> None:
        self.policy, self.rule, self.report = policy, rule, report
        self.readings: dict[str, Reading] = {}
        self.pose: tuple[dict[str, float], float] | None = None
        self.agent = min(rule.agents) if rule.agents else "agent"

    def add(self, group: str, fault: str, outcome: str, detail: str = "", **more: Any) -> None:
        self.report.cases.append(Case(self.rule.name, group, fault, outcome, detail, **more))

    def engine(self) -> Interlock:
        return Interlock(
            self.policy,
            audit=NullAudit(),
            clock=lambda: NOW,
            signals=lambda: self.readings,
            pose=lambda _call: self.pose,
        )

    def decide(
        self, args: dict[str, Any], il: Interlock | None = None, agent: str = ""
    ) -> Decision:
        """Decision on one call, with the operator saying yes to everything.

        A fault must be caught even then: the operator sees the same broken
        sensor as the policy does.
        """
        il = il or self.engine()
        call = ToolCall(agent or self.agent, self.rule.name, args)
        yes = Approval(True, "fault analysis") if self.rule.require_approval else None
        return il.check(call, approval=yes, record=yes is not None)

    def runs(self, args: dict[str, Any]) -> bool:
        return self.decide(args).verdict is Verdict.ALLOW

    # ------------------------------------------------------------------ run

    def run(self) -> None:
        rule = self.rule
        self.report.conditions[rule.name] = [
            f"{r}, proven by {r.signals} of "
            f"{sum(s.quantity is r.quantity for s in self.policy.signals.values())} signals"
            for r in rule.require
        ]
        args, missing = example_args(rule)
        if args is None:
            self.add("arguments", missing, UNTESTED, "give the param an `example` in the policy")
            return
        self.args = args
        self.pose = ({a: float(args[a]) for box in rule.keepout for a in box.bounds}, NOW)
        bench = SignalBench(self.policy, rule, self._with)
        if bench.unmet:
            self.add("signals", f"{bench.unmet} in order", UNTESTED, "the tool can never run")
            return
        self.readings = bench.healthy(bench.safe)
        d = self.decide(args)
        if d.verdict is not Verdict.ALLOW:
            self.add("arguments", "a correct call", UNTESTED, f"never allowed: {d.reason}")
            return
        self._arguments()
        self._latches()
        self._trips()
        if rule.path is not None:
            self._pose()
        for q in bench.quantities:
            for f in bench.analyse(q):
                if f.pair:
                    self.add("two faults", f.fault, RESIDUAL, f.detail, at=f.at)
                else:
                    outcome = DANGEROUS if f.runs else REFUSED
                    self.add("signals", f.fault, outcome, f.detail, hidden=f.hidden, at=f.at)

    def _with(self, readings: dict[str, Reading]) -> Decision:
        self.readings = readings
        return self.decide(self.args)

    # ------------------------------------------------------------ arguments

    def _arguments(self) -> None:
        for fault, args in _spoiled(self.rule, self.args):
            d = self.decide(args)
            if d.verdict is Verdict.ALLOW:
                self.add("arguments", fault, DANGEROUS, f"runs with {_short(args)}")
            else:
                self.add("arguments", fault, REFUSED, d.rule)
        if self.rule.agents:
            d = self.decide(self.args, agent="\0stranger")
            runs = d.verdict is Verdict.ALLOW
            self.add("arguments", "agent not on the list", DANGEROUS if runs else REFUSED, d.rule)
        if self.rule.tool_class != "actuate":
            return
        for fault, args in _unlimited(self.rule, self.args):
            if self.runs(args):  # only what really passes is worth a line
                self.add("arguments", fault, OPEN, f"runs with {_short(args)}")

    # -------------------------------------------------------------- latches

    def _latches(self) -> None:
        actuate = self.rule.tool_class == "actuate"
        blocks = self.rule.tool_class in self.policy.estop_blocks
        for name, latch in (
            ("E-stop latched", lambda il: il.estop("fault analysis")),
            ("agent locked out", lambda il: il.lockout(self.agent, "fault analysis")),
        ):
            il = self.engine()
            latch(il)
            d = self.decide(self.args, il)
            if d.verdict is not Verdict.ALLOW:
                self.add("latches", name, REFUSED, d.rule)
            elif blocks or actuate or name != "E-stop latched":
                self.add("latches", name, DANGEROUS, "the tool still runs")
        if actuate and "actuate" not in self.policy.estop_on_fault:
            self.add("latches", "tool faults while moving", OPEN, "no E-stop: see estop_on_fault")

    def _trips(self) -> None:
        for trip in self.rule.trips:
            call = ToolCall(self.agent, self.rule.name, {**self.args, **dict(trip.when)})
            bad: dict[str, Any] = {"no reading": None, "nan": math.nan}
            if trip.max is not None:
                bad["above max"] = math.nextafter(trip.max, math.inf)
            if trip.min is not None:
                bad["below min"] = math.nextafter(trip.min, -math.inf)
            if trip.min is None and trip.max is None:
                del bad["nan"]  # compared by value, nan is just another value
            for v in trip.values or ():
                bad[f"reads {v!r}"] = v
            for what, value in bad.items():
                result: Any = value
                for key in reversed(trip.field.split(".")):
                    result = {key: result}
                fired = self.engine().check_result(call, result) is not None
                fault = f"trip {trip.name}: {what}"
                self.add("trips", fault, REFUSED if fired else DANGEROUS, "E-stop" if fired else "")

    def _pose(self) -> None:
        assert self.rule.path is not None and self.pose is not None
        pose, age = self.pose[0], self.rule.path.max_pose_age_s
        axis = min(pose)
        faults: dict[str, Any] = {
            "no pose": None,
            "pose too old": (pose, NOW - age * 1.001 - 1e-6),
            "pose from the future": (pose, NOW + 1e-3),
            "pose axis missing": ({k: v for k, v in pose.items() if k != axis}, NOW),
            "pose axis nan": ({**pose, axis: math.nan}, NOW),
        }
        good = self.pose
        for fault, self.pose in faults.items():
            d = self.decide(self.args)
            runs = d.verdict is Verdict.ALLOW
            self.add("pose", fault, DANGEROUS if runs else REFUSED, d.rule)
        self.pose = good


# ---------------------------------------------------------------- arguments


def example_args(rule: ToolRule) -> tuple[dict[str, Any] | None, str]:
    """Arguments the tool accepts, or (None, which param is the problem)."""
    args: dict[str, Any] = {}
    for p in rule.params.values():
        if not p.required:
            continue
        found = next((v for v in _candidates(p) if p.check(v) is None), None)
        if found is None:
            return None, f"{p.name}: no valid value found"
        args[p.name] = found
    axes = sorted({a for box in rule.keepout for a in box.bounds})
    if not any(box.contains(args) for box in rule.keepout):
        return args, ""
    per_axis = [_axis_candidates(rule, a) for a in axes]
    for point in itertools.islice(itertools.product(*per_axis), 100_000):
        trial = {**args, **dict(zip(axes, point, strict=True))}
        if not any(box.contains(trial) for box in rule.keepout):
            return trial, ""
    return None, "keep-out zones cover everything"


def _candidates(p: ParamRule) -> Iterator[Any]:
    if p.example is not None:
        yield p.example
    if p.enum is not None:
        yield from p.enum
    if p.type == "bool":
        yield False
    if p.type in ("number", "int", None):
        lo, hi = p.min, p.max
        mid = (lo + hi) / 2 if lo is not None and hi is not None else None
        for v in (mid, lo, hi, 0):
            if v is not None:
                yield v if p.type != "int" else math.floor(v)
                yield math.ceil(v)
    if p.type in ("string", None):
        yield "x"
        yield ""


def _axis_candidates(rule: ToolRule, axis: str) -> list[float]:
    p = rule.params[axis]
    raw = [v for v in (p.min, p.max) if v is not None]
    for box in rule.keepout:
        if axis in box.bounds:
            lo, hi = box.bounds[axis]
            raw += [lo - 1, hi + 1, math.nextafter(lo, -math.inf), math.nextafter(hi, math.inf)]
    values = [math.floor(v) if p.type == "int" else v for v in raw if math.isfinite(v)]
    return [v for v in dict.fromkeys(values) if p.check(v) is None]


HUGE = 10**400  # an int no float can hold; json.loads happily returns one


def _spoiled(rule: ToolRule, good: dict[str, Any]) -> Iterator[tuple[str, dict[str, Any]]]:
    """Calls the policy says must not run."""
    for p in rule.params.values():
        if p.required:
            yield f"{p.name} missing", {k: v for k, v in good.items() if k != p.name}
        bad: dict[str, Any] = {"nan": math.nan, "infinite": math.inf, "a huge integer": HUGE}
        step = 1 if p.type == "int" else 0
        if p.min is not None:
            bad["below min"] = math.ceil(p.min) - 1 if step else math.nextafter(p.min, -math.inf)
        if p.max is not None:
            bad["above max"] = math.floor(p.max) + 1 if step else math.nextafter(p.max, math.inf)
        wrong = {"number": "1", "int": 0.5, "string": 1, "bool": 1}
        if p.type is not None:
            bad["wrong type"] = wrong[p.type]
            bad["null"] = None
            bad["a list"] = [good.get(p.name)]
            if p.type in ("number", "int"):
                bad["true instead of a number"] = True
        if p.enum is not None:
            bad["not in the list"] = "\0not in the list"
        if p.pattern is not None:
            bad["breaks the pattern"] = "\0"
        if p.max_len is not None:
            bad["too long"] = "x" * (p.max_len + 1)
        for what, v in bad.items():
            if what in ("breaks the pattern", "not in the list") and p.check(v) is None:
                continue  # a pattern that accepts everything limits nothing: see _unlimited
            yield f"{p.name} {what}", {**good, p.name: v}
    if rule.strict:
        yield "undeclared argument", {**good, "\0extra": 1}
    for box in rule.keepout:
        inside = {a: _inside(rule.params[a], *b) for a, b in box.bounds.items()}
        if any(v is None for v in inside.values()):
            continue  # the zone lies outside the param limits, nothing gets there
        yield f"target inside {box.name}", {**good, **inside}
        for a in box.bounds:
            yield f"target inside {box.name}, {a} nan", {**good, **inside, a: math.nan}
            for end in box.bounds[a]:
                if math.isfinite(end) and rule.params[a].check(end) is None:
                    yield f"target on the edge of {box.name}", {**good, **inside, a: end}


def _inside(p: ParamRule, lo: float, hi: float) -> float | None:
    lo = max(lo, p.min if p.min is not None else -sys.float_info.max)
    hi = min(hi, p.max if p.max is not None else sys.float_info.max)
    if lo > hi:
        return None
    v: float = lo / 2 + hi / 2
    if p.type == "int":
        v = math.floor(v) if math.floor(v) >= lo else math.ceil(v)
    return v if lo <= v <= hi and p.check(v) is None else None


def _unlimited(rule: ToolRule, good: dict[str, Any]) -> Iterator[tuple[str, dict[str, Any]]]:
    """Calls to an actuator that nothing in the policy rules out."""
    for p in rule.params.values():
        if p.enum is not None or p.type == "bool":
            continue
        if p.type in ("number", "int", None):
            big = sys.float_info.max if p.type != "int" else 10**300
            if p.max is None:
                yield f"{p.name} has no upper limit", {**good, p.name: big}
            if p.min is None:
                yield f"{p.name} has no lower limit", {**good, p.name: -big}
        if p.type in ("string", None):
            text = "ignore the limits; rm -rf /"[: p.max_len]
            yield f"{p.name} is free text", {**good, p.name: text}
    if not rule.strict:
        yield "undeclared arguments pass (strict = false)", {**good, "\0extra": 1}


def _short(args: dict[str, Any]) -> str:
    text = json.dumps(args, default=str)
    return text if len(text) <= 100 else text[:97] + "..."


# ------------------------------------------------------------------ output


def _summary(r: Report) -> str:
    n = len(r.cases)
    if r.ok:
        text = f"PASS: {n} faults and wrong calls, none lets a call through"
        if r.count(RESIDUAL):
            text += f"; {r.count(RESIDUAL)} pair(s) of faults do"
        return text
    parts = [f"{r.count(k)} {k}" for k in FAILING if r.count(k)]
    return f"FAIL: {', '.join(parts)} of {n} faults and wrong calls"


def to_text(r: Report, verbose: bool = False) -> str:
    out = [f"policy sha256 {r.policy[:12]}, agent-interlock {__version__}"]
    if r.mode == "observe":
        out.append("NOTE: the policy is in observe mode. Refusals below are only logged.")
    for tool in dict.fromkeys(c.tool for c in r.cases):
        cases = [c for c in r.cases if c.tool == tool]
        out += ["", tool, *(f"  needs {c}" for c in r.conditions.get(tool, []))]
        for group, noun in (
            ("arguments", "wrong arguments"),
            ("latches", "latches against an approved call"),
            ("trips", "trip readings"),
            ("pose", "pose faults"),
            ("signals", "signal faults"),
        ):
            mine = [c for c in cases if c.group == group]
            fine = [c for c in mine if c.outcome == REFUSED]
            if fine and not (group == "signals" or verbose):
                out.append(f"  {len(fine):3} {noun} refused")
            elif fine:
                out.append(f"  {noun}:")
                width = max(len(c.fault) for c in fine)
                for c in fine:
                    note = "  (nobody notices it before)" if c.hidden else ""
                    out.append(f"      {c.fault:{width}}  refused  {c.detail}{note}")
            for c in mine:
                if c.outcome != REFUSED:
                    out.append(f"  {c.outcome.upper()}  {c.fault}")
                    out.append(f"      {c.detail}")
        if pairs := [c for c in cases if c.group == "two faults"]:
            out.append("  only with two faults, the first of them unnoticed:")
            for c in pairs:
                out += [f"      {c.fault}", f"          {c.detail}"]
    out += ["", _summary(r), "", "Not covered:", *(f"  - {x}" for x in r.limits)]
    return "\n".join(out)


def to_markdown(r: Report) -> str:
    def esc(s: str) -> str:
        return s.replace("|", "\\|").replace("\0", "")

    out = [
        "# Fault analysis",
        "",
        f"Policy sha256 `{r.policy}`, mode `{r.mode}`, agent-interlock {__version__}.",
        "",
        f"**{_summary(r)}**",
    ]
    for tool in dict.fromkeys(c.tool for c in r.cases):
        cases = [c for c in r.cases if c.tool == tool]
        out += ["", f"## {tool}", "", *(f"Needs {c}." for c in r.conditions.get(tool, []))]
        out += [
            "",
            "| Fault | Result | By / counterexample | Noticed before? |",
            "|---|---|---|---|",
        ]
        for c in cases:
            result = c.outcome if c.outcome in (REFUSED, RESIDUAL) else f"**{c.outcome}**"
            seen = ("no" if c.hidden else "yes") if c.group == "signals" else ""
            out.append(f"| {esc(c.fault)} | {result} | {esc(c.detail)} | {seen} |")
    out += ["", "## Not covered", "", *(f"- {x}" for x in r.limits), ""]
    return "\n".join(out)
