"""``interlock faults``: does it name the dangerous fault, and only that one?"""

import json
import signal
import subprocess
import sys
from pathlib import Path

import pytest

from agent_interlock import Interlock, Policy, PolicyError
from agent_interlock.faults import (
    DANGEROUS,
    OPEN,
    REFUSED,
    RESIDUAL,
    UNTESTED,
    analyse,
    require_pass,
    to_markdown,
    to_text,
)
from agent_interlock.mcp_gateway import McpGateway, install_reload

ROOT = Path(__file__).resolve().parent.parent

HEAD = '[quantities.p]\nunit = "bar"\nrange = [0, 250]\n'


def analog(name="pt", scale="[4, 20]", **extra):
    more = "".join(f"{k} = {json.dumps(v)}\n" for k, v in extra.items())
    return (
        f'[signals.{name}]\nmeasures = "p"\ntype = "analog"\nmax_age_s = 1\nscale = {scale}\n{more}'
    )


def switch(side="below", name="sw", **extra):
    more = "".join(f"{k} = {json.dumps(v)}\n" for k, v in extra.items())
    return f'[signals.{name}]\nmeasures = "p"\ntype = "switch"\nmax_age_s = 1\n{side} = 5\n{more}'


def life(**extra):
    more = "".join(f"{k} = {json.dumps(v)}\n" for k, v in extra.items())
    return f'[signals.life]\ntype = "heartbeat"\nmax_age_s = 2\n{more}'


def tool(n=1, limit="max = 5"):
    return (
        '[tools.t]\nclass = "actuate"\n'
        f'[[tools.t.require]]\nquantity = "p"\n{limit}\nsignals = {n}\n'
    )


def run(*parts):
    return analyse(Policy.from_toml("\n".join(parts)))


def found(report, outcome):
    return {c.fault: c for c in report.cases if c.outcome == outcome}


# ------------------------------------------------------------------- signals


def test_one_transmitter_a_frozen_value_is_dangerous():
    r = run(HEAD, analog(), tool())
    bad = found(r, DANGEROUS)
    assert list(bad) == ["pt: frozen or wrong by an offset"]
    case = bad["pt: frozen or wrong by an offset"]
    assert case.at == 250 and case.hidden  # any pressure, and nobody notices beforehand
    assert not r.ok


def test_live_zero_finds_the_wire_break_dead_zero_does_not():
    """4-20 mA: 0 mA is no measurement. 0-10 V: a broken wire reads 0 V, i.e. no pressure."""
    assert "pt: wire break (0 mA)" in found(run(HEAD, analog(), tool()), REFUSED)
    bad = found(run(HEAD, analog(scale="[0, 10]"), tool()), DANGEROUS)
    assert bad["pt: wire break (0)"].at == 250


def test_second_signal_of_another_source_covers_every_single_fault():
    parts = (HEAD, analog(source="a"), switch(source="b"), tool(2))
    r = run(*parts)
    assert r.ok
    # What is left takes two faults. The contact opens above 5 bar, so a broken
    # wire reads as pressure and is noticed at once; a welded contact is not.
    assert [f for f in found(r, RESIDUAL)] == [
        "pt: frozen or wrong by an offset + sw: contact welded or short circuit"
    ]
    # The other way round, the likelier fault is the one nobody notices.
    r = run(HEAD, analog(source="a"), switch("above", source="b"), tool(2))
    assert r.ok
    assert [f for f in found(r, RESIDUAL)] == [
        "pt: frozen or wrong by an offset + sw: wire break or contact stuck open"
    ]


def test_two_sensors_on_one_plc_are_one_source():
    frozen = "source 'shared': all values frozen, timestamps fresh"
    r = run(HEAD, analog(), switch(), tool(2))
    assert list(found(r, DANGEROUS)) == [frozen] and found(r, DANGEROUS)[frozen].at == 250
    r = run(HEAD, analog(), switch(), life(), tool(2))
    assert r.ok and found(r, REFUSED)[frozen].detail == "signal:life"


def test_worst_case_is_a_number_you_can_work_with():
    """One proof is enough, the second sensor only has to agree: off by twice its tolerance."""
    two = analog("a", source="1"), analog("b", source="2", tolerance=2)
    bad = found(run(HEAD, *two, tool()), DANGEROUS)
    assert bad["a: frozen or wrong by an offset"].at == pytest.approx(5 + 2 * 2, abs=1e-3)


def test_a_valid_band_set_too_wide_is_found():
    r = run(HEAD, analog(valid=[0, 24]), tool())
    assert "pt: wire break (0 mA)" in found(r, DANGEROUS)
    r = run(HEAD, analog(valid=[0, 24]), tool(limit="min = 100"))
    assert "pt: short circuit or over-range (21.6 mA)" in found(r, DANGEROUS)


def test_every_condition_of_a_tool_is_analysed():
    more = (
        '[quantities.t]\nrange = [0, 100]\n[signals.temp]\nmeasures = "t"\ntype = "analog"\n'
        'max_age_s = 1\n[[tools.t.require]]\nquantity = "t"\nmin = 20\nmax = 60\n'
    )
    bad = found(run(HEAD, analog(), tool(), more), DANGEROUS)
    assert set(bad) == {"pt: frozen or wrong by an offset", "temp: frozen or wrong by an offset"}


def test_an_approval_does_not_hide_a_fault():
    """The operator sees the same broken sensor. HOLD is not counted as caught."""
    text = tool().replace('"actuate"', '"actuate"\nrequire_approval = true')
    assert found(run(HEAD, analog(), text), DANGEROUS)


# ----------------------------------------------------------------- arguments

ARM = """
[tools.arm]
class = "actuate"
rate = { max = 1, per_s = 60 }
[tools.arm.params]
x = { type = "number", min = -1, max = 1 }
n = { type = "int", min = 1, max = 3 }
mode = { type = "string", enum = ["slow", "fast"] }
[[tools.arm.keepout]]
name = "operator"
x = [-0.2, 0.2]
"""


def test_arguments_within_the_policy_pass():
    r = run(ARM)
    assert r.ok and len(found(r, REFUSED)) > 25


@pytest.mark.parametrize(
    "old, new, fault",
    [
        ("min = -1, max = 1", "min = -1", "x has no upper limit"),
        ("min = 1, max = 3", "max = 3", "n has no lower limit"),
        ('enum = ["slow", "fast"]', "max_len = 9", "mode is free text"),
        ('class = "actuate"', 'class = "actuate"\nstrict = false', "undeclared arguments pass"),
    ],
)
def test_open_ends_of_an_actuator_are_named(old, new, fault):
    assert old in ARM
    open_ = found(run(ARM.replace(old, new)), OPEN)
    assert [f for f in open_ if f.startswith(fault)]


def test_the_same_open_end_in_a_read_tool_is_fine():
    assert run(ARM.replace("min = -1, max = 1", "min = -1").replace("actuate", "read")).ok


def test_estop_that_does_not_stop_the_actuator():
    r = run('[interlock]\nestop_blocks = ["write"]\nestop_on_fault = []', ARM)
    assert found(r, DANGEROUS)["E-stop latched"]
    assert "tool faults while moving" in found(r, OPEN)


def test_a_tool_that_cannot_be_analysed_is_not_passed_over():
    text = '[tools.t]\nclass="read"\nparams.id={type="string", pattern="HP-[0-9]{2}"%s}'
    r = run(text % "")
    assert found(r, UNTESTED) and not r.ok
    assert run(text % ', example="HP-01"').ok


@pytest.mark.parametrize("name", ["robot_cell.toml", "amr_ros2.toml"])
def test_shipped_policies_pass(name):
    r = analyse(Policy.from_file(ROOT / "policies" / name))
    assert r.ok, to_text(r)


def test_engine_bugs_would_show(monkeypatch):
    """The analysis asks the real engine. Break it, and the report turns red."""
    monkeypatch.setattr(Interlock, "_state_violation", lambda *_a: None)
    r = run(HEAD, analog(source="a"), switch(source="b"), tool(2))
    assert "pt: wire break (0 mA)" in found(r, DANGEROUS)


# ------------------------------------------------------------ CLI, self-test


def cli(*args, **kw):
    cmd = [sys.executable, "-m", "agent_interlock.cli", *map(str, args)]
    return subprocess.run(cmd, capture_output=True, text=True, timeout=30, **kw)


def test_cli_exit_codes_and_reports(tmp_path):
    bad, good = tmp_path / "bad.toml", tmp_path / "good.toml"
    bad.write_text(HEAD + analog() + tool())
    good.write_text(HEAD + analog(source="a") + switch(source="b") + tool(2))
    out = cli("faults", bad)
    assert out.returncode == 1
    assert "DANGEROUS  pt: frozen" in out.stdout and "runs at 250 bar" in out.stdout
    out = cli("faults", good, "--json", "--markdown", tmp_path / "r.md")
    assert out.returncode == 0
    data = json.loads(out.stdout)
    assert data["ok"] and data["policy"] == Policy.from_file(good).digest
    assert "| pt: wire break (0 mA) | refused | signal:pt |" in (tmp_path / "r.md").read_text()
    out = cli("faults", tmp_path / "none.toml")
    assert out.returncode == 1 and out.stderr.startswith("INVALID")


def test_report_texts_never_claim_too_much():
    r = run(HEAD, analog(source="a"), switch(source="b"), tool(2))
    for text in (to_text(r), to_markdown(r)):
        assert "Not a safety component" in text and "manipulated PLC" in text


def test_self_test_refuses_to_start_with_a_policy_that_fails(tmp_path):
    bad = tmp_path / "bad.toml"
    bad.write_text(ARM.replace("min = -1, max = 1", "min = -1"))
    args = ("mcp-proxy", "--policy", bad, "--audit", tmp_path / "a.jsonl", "--self-test")
    out = cli(*args, "--", sys.executable, "-c", "print('server started')")
    assert out.returncode != 0 and "server started" not in out.stdout
    assert "x has no upper limit" in out.stderr


def test_reload_keeps_the_old_policy_if_the_new_one_fails(tmp_path):
    path = tmp_path / "p.toml"
    path.write_text(ARM)
    gw = McpGateway(Interlock(require_pass_policy(path)), agent="a")
    old = signal.getsignal(signal.SIGHUP)
    try:
        install_reload(gw, path, self_test=True)
        before = gw.interlock.policy
        path.write_text(ARM.replace("min = -1, max = 1", "min = -1"))
        signal.raise_signal(signal.SIGHUP)
        assert gw.interlock.policy is before
        assert gw.interlock.audit.records[-1]["kind"] == "policy_reload_failed"
        path.write_text(ARM.replace("max = 1 }", "max = 0.5 }"))
        signal.raise_signal(signal.SIGHUP)
        assert gw.interlock.policy is not before
    finally:
        signal.signal(signal.SIGHUP, old)


def require_pass_policy(path):
    policy = Policy.from_file(path)
    require_pass(policy)
    return policy


def test_require_pass_names_the_fault():
    with pytest.raises(PolicyError, match="dangerous: t: pt: frozen"):
        require_pass(Policy.from_toml(HEAD + analog() + tool()))
