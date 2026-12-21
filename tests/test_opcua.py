"""Live signals from a real OPC UA server (asyncua, in this process)."""

import asyncio
import signal
import threading
import time
from datetime import UTC, datetime, timedelta

import pytest

from agent_interlock import Interlock, Policy, PolicyError, ToolCall, Verdict
from agent_interlock.adapters.opcua import OpcUaSignals, config_from_dict, load_config
from agent_interlock.cli import main
from agent_interlock.mcp_gateway import McpGateway, install_reload

asyncua = pytest.importorskip("asyncua")
from asyncua import ua  # noqa: E402

TOML = """
[quantities.p]
range = [0, 250]
[signals.pt]
measures = "p"
type = "analog"
scale = [4, 20]
max_age_s = 0.6
[signals.life]
type = "heartbeat"
max_age_s = 0.6
[tools.reset]
class = "actuate"
[[tools.reset.require]]
quantity = "p"
max = 5
[opcua]
url = "opc.tcp://127.0.0.1:{port}"
poll_s = 0.05
[opcua.nodes]
pt = "ns=2;s=pt"
life = "ns=2;s=life"
"""


def var(value):  # asyncua 3 no longer guesses the type
    kind = {float: "Double", int: "Int64", type(None): "Null"}[type(value)]
    return ua.Variant(value, ua.VariantType[kind])


CALL = ToolCall("a", "reset")


class Station:
    """An OPC UA server in a thread. ``raw`` and ``counting`` are what the test turns."""

    def __init__(self, port):
        self.url = f"opc.tcp://127.0.0.1:{port}"
        self.raw = ua.DataValue(var(4.0))
        self.counting, self.up = True, threading.Event()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=lambda: asyncio.run(self._run()), daemon=True)
        self._thread.start()
        assert self.up.wait(10)

    async def _run(self):
        server = asyncua.Server()
        await server.init()
        server.set_endpoint(self.url)
        server.set_security_policy([ua.SecurityPolicyType.NoSecurity])
        await server.register_namespace("urn:test")
        root = server.nodes.objects
        add = getattr(root, "add_variable_with_id", root.add_variable)  # asyncua 3 / 2
        nodes = {}
        for name, value in (("pt", 4.0), ("life", 0)):
            nodes[name] = await add(ua.NodeId(name, 2), ua.QualifiedName(name, 2), var(value))
        count = 0
        async with server:
            self.up.set()
            while not self._stop.is_set():
                await nodes["pt"].write_attribute(ua.AttributeIds.Value, self.raw)
                if self.counting:
                    count += 1
                    await nodes["life"].write_value(count)
                await asyncio.sleep(0.03)

    def shows(self, value, **kw):
        self.raw = ua.DataValue(var(value), **kw)

    def close(self):
        self._stop.set()
        self._thread.join(10)


@pytest.fixture
def rig(tmp_path):
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    station = Station(port)
    path = tmp_path / "p.toml"
    path.write_text(TOML.format(port=port))
    policy = Policy.from_file(path)
    source = OpcUaSignals(load_config(path, policy), policy).start()
    yield station, Interlock(policy, signals=source)
    source.close()
    station.close()


def becomes(il, rule, timeout=5.0):
    """Wait until the call is decided by ``rule`` ("" = allowed), then that it stays so."""
    end = time.monotonic() + timeout
    while (d := il.check(CALL)).rule != rule and time.monotonic() < end:
        time.sleep(0.03)
    assert d.rule == rule, d.reason
    return d


def test_values_reach_the_decision(rig):
    station, il = rig
    assert becomes(il, "").verdict is Verdict.ALLOW
    station.shows(4 + 140 / 250 * 16)
    assert "140" in becomes(il, "require:p").reason
    station.shows(0.0)
    becomes(il, "signal:pt")
    station.shows(4.0)
    d = becomes(il, "")
    assert d.signals["pt"]["value"] == 4.0


def test_frozen_plc_is_noticed_although_the_server_keeps_answering(rig):
    station, il = rig
    becomes(il, "")
    station.counting = False
    assert "stands still" in becomes(il, "signal:life").reason
    time.sleep(0.2)
    assert il.signals()["pt"].good  # the value itself looks as fresh as ever
    station.counting = True
    becomes(il, "")


def test_bad_and_uncertain_status_are_no_measurement(rig):
    station, il = rig
    becomes(il, "")
    for code in (ua.StatusCodes.BadSensorFailure, ua.StatusCodes.UncertainLastUsableValue):
        station.shows(4.0, StatusCode=ua.StatusCode(code))
        assert "bad" in becomes(il, "signal:pt").reason
        station.shows(4.0)
        becomes(il, "")


def test_lost_server_blocks_and_comes_back(rig):
    station, il = rig
    becomes(il, "")
    station.close()
    assert becomes(il, "signal:life").verdict is Verdict.DENY
    again = Station(int(station.url.rsplit(":", 1)[1]))
    try:
        becomes(il, "", timeout=15)
    finally:
        again.close()


# ------------------------------------------------ timestamps, without a server


def answers(now, *values, **kw):
    """Feed DataValues for (pt, life); returns the readings."""
    policy = Policy.from_toml(TOML.format(port=1))
    cfg = config_from_dict(
        {"url": "opc.tcp://x", "poll_s": 0.05, "nodes": {"pt": "ns=2;s=pt", "life": "ns=2;s=life"}},
        policy,
    )
    source = OpcUaSignals(cfg, policy, clock=lambda: now[0])
    for step, pair in enumerate(values):
        now[0] = float(step)
        source.take(list(pair))
    return source()


def dv(value, server=0.0, source=None):
    utc = datetime.now(UTC)
    return ua.DataValue(
        var(value),
        ServerTimestamp=None if server is None else utc - timedelta(seconds=server),
        SourceTimestamp=None if source is None else utc - timedelta(seconds=source),
    )


def test_age_is_the_server_timestamp_not_the_last_change():
    """A pressure that has been 0 bar for an hour is not an hour old."""
    got = answers([0.0], (dv(4.0, server=0.1, source=3600), dv(1)))
    assert got["pt"].ts == pytest.approx(-0.1, abs=0.05)
    got = answers([0.0], (dv(4.0, server=5, source=0), dv(1)))
    assert got["pt"].ts == pytest.approx(-5, abs=0.05)
    assert "pt" not in answers([0.0], (dv(4.0, server=None), dv(1)))  # age unknown


def test_heartbeat_lives_by_change_only():
    v = dv(4.0)
    assert "life" not in answers([0.0], (v, dv(7)))  # never seen to change yet
    assert "life" not in answers([0.0], (v, dv(7)), (v, dv(7)))
    assert answers([0.0], (v, dv(7)), (v, dv(8)), (v, dv(8)))["life"].ts == 1.0
    bad = ua.DataValue(var(None), ua.StatusCode(ua.StatusCodes.BadNoCommunication))
    got = answers([0.0], (v, dv(7)), (v, dv(8)), (v, bad), (v, dv(8)))
    assert got["life"].ts == 1.0  # an outage in between is not a beat


# ------------------------------------------------------------------ [opcua]


@pytest.mark.parametrize(
    "change, msg",
    [
        ({"url": "http://x"}, "opc.tcp"),
        ({"nodes": {"pt": "ns=2;s=pt"}}, "no node for"),
        ({"nodes": {"pt": "a", "life": "b", "x": "c"}}, "no such signals"),
        ({"nodes": {"pt": "a", "life": "a"}}, "node of its own"),
        ({"poll_s": 1}, "below every max_age_s"),
        ({"pol_s": 1}, "unknown keys"),
    ],
)
def test_bad_config(change, msg):
    good = {"url": "opc.tcp://x", "poll_s": 0.05, "nodes": {"pt": "a", "life": "b"}}
    with pytest.raises(PolicyError, match=msg):
        config_from_dict({**good, **change}, Policy.from_toml(TOML.format(port=1)))


def test_cli_checks_the_wiring_without_asyncua(tmp_path, capsys):
    path = tmp_path / "p.toml"
    path.write_text(TOML.format(port=1))
    assert main(["validate", str(path)]) == 0
    path.write_text(TOML.format(port=1).replace("life = ", "lief = "))
    assert main(["validate", str(path)]) == 1 and "no node for" in capsys.readouterr().err
    assert main(["faults", str(path)]) == 1


def test_reload_keeps_the_old_policy_if_the_wiring_changed(tmp_path):
    """The running source would go on reading the old nodes, or judge a counter by its timestamp."""
    path = tmp_path / "p.toml"
    path.write_text(TOML.format(port=1))
    policy = Policy.from_file(path)
    il = Interlock(policy, signals=OpcUaSignals(load_config(path, policy), policy))
    old = signal.getsignal(signal.SIGHUP)
    try:
        install_reload(McpGateway(il, agent="a"), path)
        for a, b in (("s=pt", "s=other"), ('type = "heartbeat"', 'type = "switch"\nBELOW')):
            text = TOML.format(port=1).replace(a, b)
            path.write_text(text.replace("BELOW", 'measures = "p"\nbelow = 5'))
            signal.raise_signal(signal.SIGHUP)
            assert il.policy.digest == policy.digest
            assert "restart" in il.audit.records[-1]["error"]
        path.write_text(TOML.format(port=1).replace("max = 5", "max = 4"))
        signal.raise_signal(signal.SIGHUP)
        assert il.policy.digest != policy.digest
    finally:
        signal.signal(signal.SIGHUP, old)
