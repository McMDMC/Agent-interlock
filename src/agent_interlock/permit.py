"""Permits: a human answers a HOLD for an agent behind the MCP gateway.

    interlock permit list    --permits permits.json
    interlock permit approve --permits permits.json P-3f9a1c --operator m.mustermann

A tool with ``require_approval`` puts the call on hold. The gateway writes a
request to the permit file and tells the agent to call again. The operator
answers from a shell the agent cannot reach. When the agent repeats the call,
the gateway takes the answer out of the file and decides the call again from
scratch: an E-stop, a limit or a machine state that changed since the request
still wins over the yes.

A permit is good for one attempt at exactly this call (agent, tool,
arguments) under exactly this policy, for a limited time. An attempt that is
refused uses it up as well: the operator agreed to a machine in another state.

Whoever can write the file can approve. It belongs to the operator, not to
the agent: no shell, no file tool and no shared volume for the agent there.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import secrets
import tempfile
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from .decision import Approval, Decision, ToolCall

try:
    import fcntl
except ImportError:  # Windows: no cross-process lock, single writer assumed
    fcntl = None  # type: ignore[assignment]

MAX_WAITING = 100  # an agent must not be able to bury the operator, or fill the disk


def call_key(call: ToolCall, policy_digest: str) -> str:
    text = json.dumps([call.agent, call.tool, call.args, policy_digest], sort_keys=True)
    return hashlib.sha256(text.encode()).hexdigest()


class PermitStore:
    def __init__(
        self, path: str | Path, ttl_s: float = 300.0, clock: Callable[[], float] = time.time
    ) -> None:
        self.path, self.ttl_s, self._clock = Path(path), ttl_s, clock

    # ------------------------------------------------------------- gateway

    def request(self, d: Decision, policy_digest: str) -> str | None:
        """Note that this call waits for an answer. Returns its id, or None if too many wait."""
        key, now = call_key(d.call, policy_digest), self._clock()
        with self._open() as permits:
            for id_, p in permits.items():
                if p["key"] == key and p["approved"] is None:
                    p.update(asked=now, signals=d.signals)  # show the operator the latest state
                    return id_
            if len(permits) >= MAX_WAITING:
                return None
            id_ = f"P-{secrets.token_hex(3)}"
            permits[id_] = {
                "key": key,
                "agent": d.call.agent,
                "tool": d.call.tool,
                "args": d.call.args,
                "signals": d.signals,
                "asked": now,
                "ttl_s": self.ttl_s,
                "approved": None,
                "operator": None,
            }
            return id_

    def take(self, call: ToolCall, policy_digest: str) -> Approval | None:
        """The operator's answer to this call, if there is one. It is gone afterwards."""
        if not self.path.exists():
            return None
        key = call_key(call, policy_digest)
        with self._open() as permits:
            for id_, p in permits.items():
                if p["key"] == key and p["approved"] is not None:
                    del permits[
                        id_
                    ]  # before the call is decided: a crash loses it, never reuses it
                    return Approval(p["approved"] is True, p["operator"])
        return None

    # ------------------------------------------------------------ operator

    def waiting(self) -> dict[str, dict[str, Any]]:
        with self._open() as permits:
            return dict(permits)

    def answer(self, id_: str, approved: bool, operator: str) -> dict[str, Any]:
        if not operator:
            raise ValueError("a permit needs a named operator")
        with self._open() as permits:
            if id_ not in permits:
                raise KeyError(f"no open request {id_} (unknown, used or expired)")
            if permits[id_]["approved"] is not None:
                raise KeyError(f"{id_} has been answered by {permits[id_]['operator']}")
            permits[id_].update(approved=approved, operator=operator, asked=self._clock())
            return permits[id_]

    # ---------------------------------------------------------------- file

    @contextlib.contextmanager
    def _open(self) -> Iterator[dict[str, dict[str, Any]]]:
        """The permits, locked; expired ones are dropped, changes are written back."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._exclusive():
            stored = self._read()
            before, now = json.dumps(stored), self._clock()
            # A clock that was set back must not extend a permit: refuse those from the future.
            permits = {k: p for k, p in stored.items() if 0 <= now - p["asked"] <= p["ttl_s"]}
            yield permits
            if json.dumps(permits) != before:
                self._write(permits)

    def _read(self) -> dict[str, dict[str, Any]]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            wanted = ("key", "asked", "ttl_s", "approved", "operator")
            return {k: p for k, p in data.items() if all(w in p for w in wanted)}
        except FileNotFoundError:
            return {}
        except (OSError, ValueError, AttributeError, TypeError):
            return {}  # unreadable: nobody has approved anything

    def _write(self, permits: dict[str, dict[str, Any]]) -> None:
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".permit-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(permits, f, indent=1)
            os.replace(tmp, self.path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    @contextlib.contextmanager
    def _exclusive(self) -> Iterator[None]:
        if fcntl is None:
            yield
            return
        with open(self.path.with_name(self.path.name + ".lock"), "w") as lf:
            fcntl.flock(lf, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lf, fcntl.LOCK_UN)
