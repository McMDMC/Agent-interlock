"""Approvals through the gateway: one answer, one attempt, the state as it is then."""

import json
import subprocess
import sys

import pytest

from agent_interlock import Interlock, Policy, Reading, ToolCall, Verdict
from agent_interlock.mcp_gateway import McpGateway
from agent_interlock.permit import MAX_WAITING, PermitStore

TOML = """
[quantities.p]
range = [0, 250]
[signals.pt]
measures = "p"
type = "analog"
max_age_s = 1
[tools.reset]
class = "actuate"
require_approval = true
params.station = { type = "string", enum = ["HP-01", "HP-02"] }
[[tools.reset.require]]
quantity = "p"
max = 5
"""


class Rig:
    def __init__(self, path):
        self.now, self.pressure = 1000.0, 0.0
        self.store = PermitStore(path, ttl_s=60, clock=lambda: self.now)
        self.il = Interlock(
            Policy.from_toml(TOML),
            clock=lambda: self.now,
            signals=lambda: {"pt": Reading(self.pressure, self.now)},
        )
        self.gw = McpGateway(self.il, agent="a", permits=self.store)

    def call(self, station="HP-01", gw=None):
        """(forwarded to the server?, what the agent reads)"""
        params = {"name": "reset", "arguments": {"station": station}}
        msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}
        fwd, reply = (gw or self.gw).from_client(json.dumps(msg).encode())
        return fwd is not None, "" if fwd else json.loads(reply)["result"]["content"][0]["text"]

    def only(self):
        (id_,) = self.store.waiting()
        return id_


@pytest.fixture
def rig(tmp_path):
    return Rig(tmp_path / "permits.json")


def test_hold_ask_approve_run_once(rig):
    ran, text = rig.call()
    assert not ran and rig.only() in text
    assert not rig.call()[0] and rig.only() in text  # asking again is the same request
    rig.store.answer(rig.only(), True, "m.mustermann")
    assert rig.call()[0]
    assert rig.il.audit.records[-1]["operator"] == "m.mustermann"
    assert not rig.call()[0]  # used up


def test_reject(rig):
    rig.call()
    rig.store.answer(rig.only(), False, "m")
    ran, text = rig.call()
    assert not ran and "rejected by m" in text and not rig.store.waiting()


def test_yes_is_void_when_the_pressure_came_back(rig):
    rig.call()
    rig.store.answer(rig.only(), True, "m")
    rig.pressure = 140.0
    ran, text = rig.call()
    assert not ran and "require:p" in text
    rig.pressure = 0.0
    assert not rig.call()[0]  # the operator agreed to another situation: ask again


def test_yes_does_not_beat_the_estop(rig):
    rig.call()
    rig.store.answer(rig.only(), True, "m")
    rig.il.estop("plc", "door open")
    ran, text = rig.call()
    assert not ran and "door open" in text


def test_yes_is_for_these_arguments_this_agent_this_policy(rig):
    rig.call()
    rig.store.answer(rig.only(), True, "m")
    assert not rig.call("HP-02")[0]
    assert not rig.call(gw=McpGateway(rig.il, agent="b", permits=rig.store))[0]
    old = rig.il.policy
    rig.il.reload(Policy.from_toml(TOML.replace("max = 5", "max = 200")), operator="m")
    assert not rig.call()[0]
    rig.il.reload(old, operator="m")
    assert rig.call()[0]


def test_answers_expire_and_a_clock_set_back_does_not_revive_them(rig):
    rig.call()
    rig.store.answer(rig.only(), True, "m")
    rig.now += 61
    assert not rig.call()[0]
    rig.store.answer(rig.only(), True, "m")
    rig.now -= 30
    assert not rig.call()[0]


def test_operator_sees_the_state_and_cannot_answer_twice(rig):
    rig.call()
    assert rig.store.waiting()[rig.only()]["signals"]["pt"]["value"] == 0.0
    rig.store.answer(rig.only(), False, "m")
    with pytest.raises(KeyError, match="answered by m"):
        rig.store.answer(rig.only(), True, "x")
    with pytest.raises(KeyError, match="no open request"):
        rig.store.answer("P-nope", True, "m")
    with pytest.raises(ValueError, match="named operator"):
        rig.store.answer(rig.only(), True, "")


def test_requests_are_capped(rig):
    d = rig.il.check(ToolCall("a", "reset", {"station": "HP-01"}))
    assert d.verdict is Verdict.HOLD
    for i in range(MAX_WAITING):
        assert rig.store.request(d, f"policy {i}")
    assert rig.store.request(d, "one more") is None
    assert "Too many" in rig.call()[1]


@pytest.mark.parametrize("junk", ["", "{", "[]", '{"P-1": {"approved": true}}', '{"P-1": 7}'])
def test_unreadable_file_approves_nothing(rig, junk):
    rig.store.path.write_text(junk)
    ran, text = rig.call()
    assert not ran and "waiting for an operator" in text


def test_cli(tmp_path):
    path = tmp_path / "permits.json"
    rig = Rig(path)
    rig.store = rig.gw.permits = PermitStore(path)  # wall clock, like the CLI
    rig.call()
    id_ = rig.only()

    def cli(*args):
        cmd = [sys.executable, "-m", "agent_interlock.cli", "permit", *args, "--permits", str(path)]
        return subprocess.run(cmd, capture_output=True, text=True, timeout=30)

    out = cli("list").stdout
    assert id_ in out and "waiting" in out and "pt = 0.0" in out
    assert cli("approve", id_).returncode == 2  # nobody named
    assert cli("approve", id_, "--operator", "m").returncode == 0
    assert cli("approve", id_, "--operator", "m").returncode == 1
    assert rig.call()[0]
