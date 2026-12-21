"""Does ``interlock faults`` miss anything? Compare it with brute force.

Random policies, random true values, random measuring errors, random faults,
simulated here without using any helper of the analysis. Whenever a call
runs although the true value forbids it, the analysis must have named that
fault, with a worst case at least as bad.
"""

import random

import pytest

from agent_interlock import Interlock, Policy, PolicyError, Reading, ToolCall, Verdict
from agent_interlock.audit import NullAudit
from agent_interlock.faults import DANGEROUS, RESIDUAL, analyse

LO, HI = 0.0, 100.0


def random_policy(rng):
    signals = {}
    for i in range(rng.choice([1, 2, 2, 2, 3])):
        tol = rng.choice([0, 0, 1, 2.5])
        base = {"measures": "q", "max_age_s": 1, "tolerance": tol, "source": f"s{i}"}
        if rng.random() < 0.5:
            scale = rng.choice([[4, 20], [0, 10], None])
            signals[f"a{i}"] = {**base, "type": "analog", **({"scale": scale} if scale else {})}
        else:
            side = rng.choice(["below", "above"])
            signals[f"d{i}"] = {**base, "type": "switch", side: rng.choice([5, 20, 50, 80])}
    limits = rng.choice([{"max": 20}, {"max": 7}, {"min": 50}, {"min": 20, "max": 60}])
    need = {"quantity": "q", "signals": rng.randint(1, len(signals)), **limits}
    return {
        "quantities": {"q": {"range": [LO, HI]}},
        "signals": signals,
        "tools": {"t": {"class": "actuate", "require": [need]}},
    }


def excess(need, v):
    return max(v - need.get("max", HI), need.get("min", LO) - v)


class World:
    """An independent little plant: what do the sensors show, and what breaks?"""

    def __init__(self, rng, data):
        self.rng, self.signals, self.need = rng, data["signals"], data["tools"]["t"]["require"][0]
        marks = [LO, HI, *(self.need[k] for k in ("min", "max") if k in self.need)]
        self.marks = marks + [
            s[k] for s in self.signals.values() for k in ("below", "above") if k in s
        ]

    def value(self):
        """Anywhere, but more often close to where something changes."""
        if self.rng.random() < 0.3:
            return self.rng.uniform(LO, HI)
        near = self.rng.choice(self.marks) + self.rng.uniform(-9, 9) * self.rng.choice([0, 0.1, 1])
        return min(max(near, LO), HI)

    def shows(self, s, v):
        err = self.rng.choice([-1, 1, self.rng.uniform(-1, 1)]) * s["tolerance"]
        if s["type"] == "switch":
            return v + err < s["below"] if "below" in s else v + err > s["above"]
        return self.wire(s, v + err)

    def wire(self, s, v):
        v = min(max(v, LO), HI)
        a, b = s.get("scale", (LO, HI))
        return a + (v - LO) / (HI - LO) * (b - a)

    def fault(self, name):
        s = self.signals[name]
        if s["type"] == "switch":
            if self.rng.random() < 0.5:
                return f"{name}: wire break or contact stuck open", False
            return f"{name}: contact welded or short circuit", True
        if "scale" in s and self.rng.random() < 0.2:
            return f"{name}: wire break (0{' mA' if s['scale'] == [4, 20] else ''})", 0.0
        return f"{name}: frozen or wrong by an offset", self.wire(s, self.value())


def check(rng, tries):
    data = random_policy(rng)
    try:
        policy = Policy.from_dict(data)
    except PolicyError:
        return 0  # e.g. a switch that can never prove the condition
    report = analyse(policy)
    single = {c.fault: c for c in report.cases if c.group == "signals"}
    pairs = {frozenset(c.fault.split(" + ")): c for c in report.cases if c.group == "two faults"}
    readings = {}
    il = Interlock(policy, audit=NullAudit(), clock=lambda: 0.0, signals=lambda: readings)
    world, call, hits = World(rng, data), ToolCall("a", "t"), 0

    def runs(v, broken):
        for name, s in world.signals.items():
            raw = broken[name][1] if name in broken else world.shows(s, v)
            readings[name] = Reading(raw, 0.0)
        return il.check(call, record=False).verdict is Verdict.ALLOW

    for _ in range(tries):
        v = world.value()
        n = rng.choice([0, 1, 1, 2]) if len(world.signals) > 1 else rng.choice([0, 1])
        broken = {name: world.fault(name) for name in rng.sample(sorted(world.signals), n)}
        over = excess(world.need, v)
        if over <= 1e-9 or not runs(v, broken):
            continue
        hits += 1
        labels = [label for label, _ in broken.values()]
        assert labels, f"runs at {v} with every signal healthy: {data}"
        alone = [single[x] for x in labels if single[x].outcome == DANGEROUS]
        if len(labels) == 1:
            assert alone, f"missed {labels} at {v}: {data}"
            assert excess(world.need, alone[0].at) >= over - 1e-3, (labels, v, alone[0], data)
        elif not alone:
            case = pairs.get(frozenset(labels))
            if case is None:  # only fine if the first fault of the two would have been noticed
                assert not any(single[x].hidden for x in labels), f"missed {labels}: {data}"
            else:
                assert case.outcome == RESIDUAL
    return hits


@pytest.mark.parametrize("seed", range(60))
def test_brute_force_finds_nothing_the_analysis_missed(seed):
    check(random.Random(seed), tries=400)


def test_the_comparison_has_teeth():
    """The random world does produce dangerous runs, so the test above can fail."""
    assert sum(check(random.Random(seed), tries=400) for seed in range(20)) > 100
