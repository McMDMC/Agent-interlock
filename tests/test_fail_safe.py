"""Ways the stop once got lost. Each test failed before 1.0.2."""

import json
import subprocess
import sys

import pytest

from agent_interlock import Approval, AuditLog, Interlock, Policy, PolicyError, ToolCall, Verdict
from agent_interlock.audit import load, verify
from agent_interlock.mcp_gateway import McpGateway
from agent_interlock.mcp_http import HttpGateway

MOVE = '[tools.move]\nclass = "actuate"\n'


def policy(tools: str = MOVE, head: str = "") -> Policy:
    return Policy.from_toml(f"[interlock]\n{head}\n{tools}")


class Clock:
    now = 100.0

    def __call__(self):
        return self.now


# ------------------------------------------------- approval and what happens meanwhile


@pytest.mark.parametrize("event", ["estop", "lockout"])
def test_latch_during_approval_beats_the_yes(event):
    def approver(_call):
        if event == "estop":
            il.estop("light_curtain", "beam broken")
        else:
            il.lockout("a", operator="m")
        return True

    il = Interlock(policy(MOVE + "require_approval = true"), approver=approver)
    d = il.check(ToolCall("a", "move"))
    assert d.verdict is Verdict.LOCKOUT and not d.allowed


def test_approval_does_not_use_up_a_second_request():
    clock = Clock()
    il = Interlock(
        policy(MOVE + "require_approval = true\nrate = { max = 1, per_s = 60 }"), clock=clock
    )
    call, yes = ToolCall("a", "move"), Approval(True, "m")
    assert il.check(call).verdict is Verdict.HOLD
    assert il.check(call, approval=yes).verdict is Verdict.ALLOW
    # ... but approved runs keep their distance too, and that is not the agent's violation
    clock.now += 61
    assert il.check(call).verdict is Verdict.HOLD
    clock.now += 1
    assert il.check(call, approval=yes).verdict is Verdict.ALLOW
    clock.now += 30
    d = il.check(call, approval=yes)
    assert (d.verdict, d.rule) == (Verdict.DENY, "rate")
    assert not il._violations["a"]


def test_rejected_call_does_not_count_as_a_run():
    il = Interlock(policy(MOVE + "require_approval = true\nrate = { max = 1, per_s = 60 }"))
    call = ToolCall("a", "move")
    il.check(call)
    assert il.check(call, approval=Approval(False, "m")).rule == "approval"
    assert il.check(call, approval=Approval(True, "m")).verdict is Verdict.ALLOW


# ------------------------------------------------- numbers that are none

ZONE = """[tools.move]
class = "actuate"
params.x = { type = "number" }
[[tools.move.keepout]]
name = "operator"
x = [0.0, 1.0]
"""


@pytest.mark.parametrize("raw", ["NaN", "Infinity", "-Infinity", "1e999", "1" + "0" * 400])
def test_non_finite_never_passes_even_without_bounds(raw):
    d = Interlock(policy(ZONE)).check(ToolCall("a", "move", json.loads(f'{{"x": {raw}}}')))
    assert (d.verdict, d.rule) == (Verdict.DENY, "param:x")


@pytest.mark.parametrize(
    "tools, msg",
    [
        (ZONE.replace("[0.0, 1.0]", "[nan, 1.0]"), "nan"),
        (MOVE + '[[tools.move.trip]]\nfield = "f"\nmax = nan', "finite"),
        (MOVE + "rate = { max = 1, per_s = nan }", "per_s"),
        (
            MOVE + 'params.s = { type = "string", required = false }\n'
            '[[tools.move.trip]]\nfield = "f"\nmax = 1\nwhen = { s = "x" }',
            "optional params",
        ),
    ],
)
def test_limits_that_would_switch_a_check_off_fail_at_load(tools, msg):
    with pytest.raises(PolicyError, match=msg):
        policy(tools)


def test_open_ended_zone_is_still_fine():
    p = policy(ZONE.replace("[0.0, 1.0]", "[-inf, 1.0]"))
    assert Interlock(p).check(ToolCall("a", "move", {"x": -9.0})).rule == "keepout:operator"


@pytest.mark.parametrize("reading", [None, [], {}, {"value": None}, {"value": ["ok"]}])
def test_trip_fires_on_an_unusable_reading(reading):
    il = Interlock(policy(MOVE + '[[tools.move.trip]]\nfield = "value"\nin = ["breached"]'))
    assert il.check_result(ToolCall("a", "move"), reading) and il.estop_latched


# ------------------------------------------------- latch file


def test_deleting_the_state_file_does_not_clear_the_estop_for_anyone(tmp_path):
    state = tmp_path / "latch.json"
    p = policy(head="lockout_after = 1")
    a, b = (Interlock(p, state_path=state) for _ in range(2))
    a.estop("plc", "door")
    assert b.estop_latched
    state.unlink()
    a.check(ToolCall("rogue", "nope"))  # a lockout writes the file anew
    assert a.estop_latched and b.estop_latched
    state.unlink()
    assert b.estop_latched  # any look at it restores the file ...
    assert Interlock(p, state_path=state).estop_latched  # ... for a restarted gateway too
    a.reset_estop(operator="m")
    assert not b.estop_latched


# ------------------------------------------------- audit log


def test_gateway_starts_again_after_a_torn_last_line(tmp_path):
    path = tmp_path / "audit.jsonl"
    log = AuditLog(path)
    log.event("a")
    log.event("b")
    log.close()
    whole = path.read_bytes()
    path.write_bytes(whole[:-20])  # power cut in the middle of the second record
    log = AuditLog(path)
    log.event("c")
    log.close()
    records = load(path)
    assert [r["kind"] for r in records] == ["a", "audit_torn", "c"]
    assert verify(records) == (True, None)
    aside = tmp_path / records[1]["moved_to"]
    assert aside.read_bytes() == whole.splitlines(True)[1][:-20]  # moved, not deleted


def test_failed_write_does_not_fork_the_chain(tmp_path):
    path = tmp_path / "audit.jsonl"
    log = AuditLog(path)
    log.event("a")
    real = log._file

    class FullDisk:
        def write(self, text):
            real.write(text[:10])
            real.flush()
            raise OSError(28, "No space left on device")

        def close(self):
            real.close()

    log._file = FullDisk()
    with pytest.raises(OSError):
        log.event("b")
    log.event("c")
    log.close()
    assert [r["kind"] for r in load(path)] == ["a", "c"]
    assert verify(load(path)) == (True, None)


# ------------------------------------------------- MCP gateway

FORCE = MOVE + '[[tools.move.trip]]\nname = "force"\nfield = "force"\nmax = 100'


def request(id_=1, **args):
    params = {"name": "move", "arguments": args}
    return json.dumps({"jsonrpc": "2.0", "id": id_, "method": "tools/call", "params": params})


def test_half_an_emoji_in_a_result_does_not_blind_the_gateway():
    gw = McpGateway(Interlock(policy(FORCE)), agent="a")
    gw.from_client(request().encode())
    line = (
        rb'{"jsonrpc":"2.0","id":1,"result":{"content":[{"type":"text","text":"\ud83d"}],'
        rb'"structuredContent":{"force":999}}}'
    )
    out = json.loads(gw.from_server(line))
    assert out["result"]["content"][0]["text"] == "\ud83d"  # passed on unchanged
    assert gw.interlock.estop_latched


def broken(*_a, **_k):
    raise RuntimeError("bug")


def test_result_that_cannot_be_checked_is_a_fault(monkeypatch):
    gw = McpGateway(Interlock(policy(FORCE)), agent="a")
    gw.from_client(request().encode())
    monkeypatch.setattr(gw.interlock, "check_result", broken)
    out = json.loads(gw.from_server(b'{"jsonrpc":"2.0","id":1,"result":{"content":[]}}'))
    assert out["error"]["code"] == -32603 and gw.interlock.estop_latched


def test_http_gateway_treats_an_uncheckable_result_the_same(monkeypatch):
    core = McpGateway(Interlock(policy(FORCE)), agent="a")
    gw = HttpGateway(core, upstream="http://127.0.0.1:1/mcp")
    monkeypatch.setattr(core.interlock, "check_result", broken)
    out = gw.process({"jsonrpc": "2.0", "id": 1, "result": {}}, ToolCall("a", "move"))
    assert "error" in out and core.interlock.estop_latched


def test_call_is_blocked_when_the_check_itself_fails(monkeypatch):
    gw = McpGateway(Interlock(policy()), agent="a")
    monkeypatch.setattr(gw.interlock, "check", broken)
    fwd, reply = gw.from_client(request().encode())
    assert fwd is None and json.loads(reply)["error"]["code"] == -32603


def test_absurd_nesting_is_a_parse_error():
    gw = McpGateway(Interlock(policy()), agent="a")
    fwd, reply = gw.from_client(b'{"x":' + b"[" * 200_000 + b"]" * 200_000 + b"}")
    assert fwd is None and json.loads(reply)["error"]["code"] == -32700


SERVER = """
import json, sys
for line in sys.stdin:
    m = json.loads(line)
    open(sys.argv[1], "a").write(f"{m['id']}\\n")
    print(json.dumps({"jsonrpc": "2.0", "id": m["id"], "result": {"content": []}}), flush=True)
"""

BLIND = """
import sys
from agent_interlock import Interlock, Policy
from agent_interlock.mcp_gateway import McpGateway, run_stdio
gw = McpGateway(Interlock(Policy.from_file(sys.argv[1])), agent="a")
def broken(line): raise RuntimeError("bug")
gw.from_server = broken
code = run_stdio(gw, [sys.executable, sys.argv[2], sys.argv[3]])
print("estop", gw.interlock.estop_latched, file=sys.stderr)
"""


def test_no_call_runs_once_results_can_no_longer_be_read(tmp_path):
    for name, text in (("p.toml", FORCE), ("srv.py", SERVER), ("gw.py", BLIND)):
        (tmp_path / name).write_text(text)
    ran = tmp_path / "ran"
    p = subprocess.Popen(
        [sys.executable, *(str(tmp_path / n) for n in ("gw.py", "p.toml", "srv.py")), str(ran)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )  # fmt: skip
    p.stdin.write(request(1) + "\n")
    p.stdin.flush()
    out, err = p.communicate(timeout=20)  # shuts down by itself: the server's stdin is closed
    assert ran.read_text().split() == ["1"]
    assert "estop True" in err and json.loads(out)["error"]["code"] == -32603
