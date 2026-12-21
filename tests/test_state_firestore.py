"""firestore:// latch state, against the Firestore emulator.

gcloud emulators firestore start --host-port=127.0.0.1:8095
FIRESTORE_EMULATOR_HOST=127.0.0.1:8095 pytest tests/test_state_firestore.py
"""

import os
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

import pytest

firestore = pytest.importorskip("google.cloud.firestore")
pytestmark = pytest.mark.skipif(
    not os.environ.get("FIRESTORE_EMULATOR_HOST"), reason="needs FIRESTORE_EMULATOR_HOST"
)

from agent_interlock import Interlock, Policy, ToolCall, Verdict  # noqa: E402
from agent_interlock.state import open_store  # noqa: E402
from agent_interlock.state_firestore import (  # noqa: E402
    UNREACHABLE,
    FirestoreLatchStore,
    LatchWriteError,
)

CELL = Path(__file__).resolve().parent.parent / "policies" / "robot_cell.toml"
MOVE = ToolCall("planner-01", "move_arm", {"x": 0.1, "y": 0.1, "z": 0.4, "speed": 0.1})
PROJECT = "demo-agent-interlock"


@pytest.fixture
def doc():
    return f"latches/cell-{uuid.uuid4().hex[:8]}"


def client():
    return firestore.Client(project=PROJECT)


def store(doc, **kw):
    return FirestoreLatchStore(doc, client=client(), poll_s=kw.pop("poll_s", 0.05), **kw)


def eventually(pred, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.02)
    return pred()


class Flaky:
    """Wraps a real client; while ``down`` every read and write fails like a lost network."""

    def __init__(self, real):
        self.real, self.down = real, False
        outer = self

        class Ref:
            def __init__(self, ref):
                self._ref = ref

            def get(self, *a, **kw):
                if outer.down:
                    raise ConnectionError("network down")
                return self._ref.get(*a, **kw)

            def __getattr__(self, name):
                return getattr(self._ref, name)

        self._Ref = Ref

    def document(self, *path):
        return self._Ref(self.real.document(*path))

    def transaction(self, **kw):
        return self.real.transaction(**kw)


# --------------------------------------------------------------- sharing


def test_estop_on_one_host_stops_the_other(doc):
    a = Interlock(Policy.from_file(CELL), store=store(doc))
    b = Interlock(Policy.from_file(CELL), store=store(doc))
    assert b.check(MOVE).verdict is Verdict.ALLOW
    a.estop(source="plc", reason="door open")
    # poll the latch, not check(): move_arm is rate limited and would lock the agent out
    assert eventually(lambda: b.estop_latched)
    assert "door open" in b.check(MOVE).reason
    b.reset_estop(operator="alice")
    assert eventually(lambda: not a.estop_latched)
    assert a.check(MOVE).verdict is Verdict.ALLOW


def test_latch_survives_restart(doc):
    Interlock(Policy.from_file(CELL), store=store(doc)).estop(source="t")
    fresh = Interlock(Policy.from_file(CELL), store=store(doc))
    assert fresh.check(MOVE).verdict is Verdict.LOCKOUT


def test_deleting_the_document_does_not_clear_the_estop(doc):
    a, b = (Interlock(Policy.from_file(CELL), store=store(doc)) for _ in range(2))
    a.estop(source="plc", reason="door open")
    assert eventually(lambda: b.estop_latched)
    client().document(doc).delete()
    a.lockout("rogue", operator="m")  # a write that would create the document anew
    assert eventually(lambda: "rogue" in store(doc, poll_s=0).load()[0])
    assert "door open" in store(doc, poll_s=0).load()[1]
    client().document(doc).delete()  # and with nobody writing, the poller restores it
    assert eventually(lambda: "door open" in (store(doc, poll_s=0).load()[1] or ""))
    assert a.estop_latched and b.estop_latched
    a.reset_estop(operator="m")
    assert eventually(lambda: not b.estop_latched)


def test_concurrent_lockouts_are_not_lost(doc):
    stores = [store(doc, poll_s=0) for _ in range(8)]
    for s in stores:
        s.load()

    def lock(i):
        stores[i].update(lambda locked, e: ({**locked, f"agent-{i}": "x"}, e))

    threads = [threading.Thread(target=lock, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(store(doc, poll_s=0).load()[0]) == [f"agent-{i}" for i in range(8)]


# --------------------------------------------------------------- failures


def test_backend_loss_blocks_actuation_and_recovers(doc):
    flaky = Flaky(client())
    s = FirestoreLatchStore(doc, client=flaky, poll_s=0.05, max_stale_s=0.3, timeout_s=1)
    il = Interlock(Policy.from_file(CELL), store=s)
    assert il.check(MOVE).verdict is Verdict.ALLOW
    flaky.down = True
    assert eventually(lambda: il.estop_reason == UNREACHABLE)
    assert il.check(MOVE).verdict is Verdict.LOCKOUT
    flaky.down = False
    assert eventually(lambda: not il.estop_latched)
    assert il.check(MOVE).verdict is Verdict.ALLOW


def test_estop_during_outage_latches_now_and_is_written_later(doc):
    flaky = Flaky(client())
    s = FirestoreLatchStore(doc, client=flaky, poll_s=0.05, max_stale_s=60, timeout_s=1)
    il = Interlock(Policy.from_file(CELL), store=s)
    flaky.down = True
    il.estop(source="plc", reason="guard open")
    assert "guard open" in il.estop_reason  # local, immediate
    with pytest.raises(LatchWriteError):
        il.reset_estop(operator="alice")  # a reset that cannot be written is refused
    flaky.down = False
    other = store(doc)
    assert eventually(lambda: "guard open" in (other.load()[1] or ""))


def test_unreachable_at_start_is_latched(doc, monkeypatch):
    monkeypatch.setenv("FIRESTORE_EMULATOR_HOST", "127.0.0.1:1")
    s = FirestoreLatchStore(doc, client=client(), poll_s=0, timeout_s=0.3)
    assert s.load()[1] == UNREACHABLE


# ------------------------------------------------------------------- CLI


def test_cli_estop_and_status_via_url(doc):
    url = f"firestore://{doc}?project={PROJECT}"
    run = [sys.executable, "-m", "agent_interlock.cli"]
    subprocess.run([*run, "estop", "--state", url, "--reason", "e-stop button"], check=True)
    out = subprocess.run([*run, "status", "--state", url], check=True, capture_output=True)
    assert b"e-stop button" in out.stdout
    assert "e-stop button" in open_store(url).load()[1]


def test_slow_poll_cannot_undo_a_fresh_estop(doc):
    """A poll that read the old state must not overwrite an E-stop written meanwhile."""
    s = store(doc, poll_s=0)
    s.load()
    real_get, started = s._get, threading.Event()

    def slow_get():
        snap = real_get()
        started.set()
        time.sleep(0.3)
        return snap

    s._get = slow_get
    poll = threading.Thread(target=s._poll_once)
    poll.start()
    started.wait(5)
    s._get = real_get
    s.update(lambda locked, _: (locked, "stop (from t)"))
    poll.join()
    assert s.refresh() is None or s.refresh()[1] == "stop (from t)"
    assert s._view()[1] == "stop (from t)"
