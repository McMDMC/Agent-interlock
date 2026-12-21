"""Live machine state as a condition: readings, contradictions, proofs, the engine around them."""

import json
import math

import pytest

from agent_interlock import Approval, Interlock, Policy, PolicyError, Reading, ToolCall, Verdict
from agent_interlock.audit import NullAudit

HEAD = """
[quantities.pressure]
unit = "bar"
range = [0, 250]
"""
MA = """
[signals.pt]
measures = "pressure"
type = "analog"
scale = [4, 20]
max_age_s = 1
"""
SWITCH = """
[signals.sw]
measures = "pressure"
type = "switch"
below = 5
max_age_s = 1
"""
LIFE = """
[signals.life]
type = "heartbeat"
max_age_s = 2
"""
TOOL = """
[tools.reset]
class = "actuate"
[[tools.reset.require]]
quantity = "pressure"
max = 5
"""
TWO = HEAD + MA + SWITCH + TOOL + "signals = 2\n"
CALL = ToolCall("a", "reset")


def ma(bar):
    return 4 + bar / 250 * 16


def decide(toml, readings, now=100.0, **kw):
    got = {k: r if isinstance(r, Reading) else Reading(r, now) for k, r in readings.items()}
    il = Interlock(Policy.from_toml(toml), clock=lambda: now, signals=lambda: got, **kw)
    return il.check(CALL)


# ------------------------------------------------------------------ decisions


def test_both_signals_prove_it():
    assert decide(TWO, {"pt": ma(0), "sw": True}).verdict is Verdict.ALLOW


@pytest.mark.parametrize(
    "readings, rule",
    [
        ({"pt": ma(140), "sw": False}, "require:pressure"),
        ({"pt": ma(0), "sw": False}, "plausibility:pressure"),  # frozen sensor or open contact
        ({"pt": ma(140), "sw": True}, "plausibility:pressure"),
        ({"pt": 0.0, "sw": True}, "signal:pt"),  # wire break
        ({"pt": 21.6, "sw": True}, "signal:pt"),
        ({"pt": math.nan, "sw": True}, "signal:pt"),
        ({"pt": 10**400, "sw": True}, "signal:pt"),
        ({"pt": None, "sw": True}, "signal:pt"),
        ({"pt": "4.0", "sw": True}, "signal:pt"),
        ({"pt": True, "sw": True}, "signal:pt"),
        ({"pt": ma(0), "sw": 1}, "signal:sw"),
        ({"pt": ma(0)}, "signal:sw"),
        ({"pt": Reading(ma(0), 98.9), "sw": True}, "signal:pt"),  # 1.1 s old
        ({"pt": Reading(ma(0), 100.1), "sw": True}, "signal:pt"),  # from the future
        ({"pt": Reading(ma(0), math.nan), "sw": True}, "signal:pt"),
        ({"pt": Reading(ma(0), 100, good=False), "sw": True}, "signal:pt"),
    ],
)
def test_refusals(readings, rule):
    d = decide(TWO, readings)
    assert (d.verdict, d.rule) == (Verdict.DENY, rule), d.reason


def test_skew_allowance_covers_a_clock_that_runs_ahead():
    toml = TWO.replace("below = 5\nmax_age_s = 1", "below = 5\nmax_age_s = 1\nmax_skew_s = 0.2")
    readings = {"pt": ma(0), "sw": Reading(True, 100.15)}
    assert decide(toml, readings).verdict is Verdict.ALLOW


def test_tolerance_counts_against_the_condition():
    toml = HEAD + MA + "tolerance = 1.5\n" + TOOL
    assert decide(toml, {"pt": ma(3.4)}).verdict is Verdict.ALLOW
    assert decide(toml, {"pt": ma(3.6)}).rule == "require:pressure"  # may be 5.1 bar


def test_transmitter_at_its_end_says_at_least():
    """20.4 mA is no measurement of 256 bar. It means 250 bar or anything above."""
    need = TOOL.replace("max = 5", "min = 200\nmax = 260")
    assert decide(HEAD + MA + need, {"pt": ma(249)}).verdict is Verdict.ALLOW
    assert decide(HEAD + MA + need, {"pt": 20.4}).rule == "require:pressure"


def test_heartbeat_of_the_same_source_is_required():
    toml = HEAD + MA + LIFE + TOOL
    assert decide(toml, {"pt": ma(0), "life": 7}).verdict is Verdict.ALLOW
    d = decide(toml, {"pt": ma(0), "life": Reading(7, 97)})
    assert d.rule == "signal:life" and "stands still" in d.reason
    other = toml.replace('type = "heartbeat"', 'type = "heartbeat"\nsource = "plc2"')
    assert decide(other, {"pt": ma(0)}).verdict is Verdict.ALLOW


def test_no_source_or_a_broken_one_is_a_no():
    policy = Policy.from_toml(TWO)
    assert Interlock(policy).check(CALL).rule == "signal:source"

    def broken():
        raise ConnectionError("gone")

    d = Interlock(policy, signals=broken).check(CALL)
    assert d.rule == "signal:source" and "gone" in d.reason


# ---------------------------------------------------------- engine around it


def test_a_broken_sensor_does_not_lock_the_agent_out():
    il = Interlock(Policy.from_toml(TWO), clock=lambda: 0.0, signals=lambda: {})
    for _ in range(10):
        assert il.check(CALL).verdict is Verdict.DENY
    assert not il.locked_out()


def test_state_is_checked_again_when_the_approval_arrives():
    now = {"pt": Reading(ma(0), 0.0), "sw": Reading(True, 0.0)}
    toml = TWO.replace('class = "actuate"', 'class = "actuate"\nrequire_approval = true')
    il = Interlock(Policy.from_toml(toml), clock=lambda: 0.0, signals=lambda: now)
    assert il.check(CALL).verdict is Verdict.HOLD
    now = {"pt": Reading(ma(140), 0.0), "sw": Reading(False, 0.0)}
    d = il.check(CALL, approval=Approval(True, "m"))
    assert (d.verdict, d.rule) == (Verdict.DENY, "require:pressure")
    # the same for an approver that blocks while the pressure comes back
    now = {"pt": Reading(ma(0), 0.0), "sw": Reading(True, 0.0)}

    def slow_yes(_call):
        nonlocal now
        now = {"pt": Reading(ma(140), 0.0), "sw": Reading(False, 0.0)}
        return True

    il.approver = slow_yes
    assert il.check(CALL).rule == "require:pressure"


def test_audit_says_what_the_decision_was_based_on():
    d = decide(TWO, {"pt": math.nan, "sw": Reading(True, 99.5, good=False)})
    assert d.signals["sw"] == {"value": True, "age_s": 0.5, "good": False}
    assert d.signals["pt"]["value"] == "nan"
    json.dumps(d.signals, allow_nan=False)
    il = Interlock(Policy.from_toml(TWO), clock=lambda: 0.0, signals=lambda: {})
    il.check(CALL)
    assert "signals" not in il.audit.records[-1]  # nothing read, nothing claimed


# ------------------------------------------------------------------- loading


@pytest.mark.parametrize(
    "toml, msg",
    [
        (HEAD + MA.replace("max_age_s = 1", "") + TOOL, "max_age_s"),
        (HEAD + MA.replace("max_age_s = 1", "max_age_s = nan") + TOOL, "finite"),
        (HEAD + MA + "tolerence = 1\n" + TOOL, "unknown keys"),
        (HEAD + MA.replace('"pressure"', '"presure"') + TOOL, "measures"),
        (HEAD + SWITCH + "above = 6\n" + TOOL, "either below or above"),
        (HEAD + SWITCH.replace("below = 5", "below = 300") + TOOL, "inside"),
        (HEAD + MA + TOOL + "signals = 2\n", "could never run"),
        (HEAD + SWITCH.replace("5", "10") + TOOL, "could never run"),  # < 10 bar is not <= 5
        (HEAD + MA + TOOL.replace("max = 5", ""), "needs min or max"),
        (HEAD.replace("[0, 250]", "[250, 0]") + MA + TOOL, "low < high"),
        (MA + TOOL, "measures"),
        ('[tools.t]\nclass="read"\nparams.s={type="int", max=3, example=4}', "own rule"),
    ],
)
def test_bad_wiring_fails_at_load(toml, msg):
    with pytest.raises(PolicyError, match=msg):
        Policy.from_toml(toml)


def test_checks_stay_fast():
    """A condition on three signals costs microseconds, not milliseconds."""
    import time

    got = {"pt": Reading(ma(0), 0.0), "sw": Reading(True, 0.0), "life": Reading(1, 0.0)}
    toml = TWO + LIFE
    il = Interlock(
        Policy.from_toml(toml), audit=NullAudit(), clock=lambda: 0.0, signals=lambda: got
    )
    t = time.perf_counter()
    for _ in range(1000):
        il.check(CALL)
    assert (time.perf_counter() - t) / 1000 < 0.002
