"""Read the policy's signals from an OPC UA server.

    [opcua]
    url = "opc.tcp://127.0.0.1:4840"
    poll_s = 0.2

    [opcua.nodes]
    pressure_ma = "ns=2;s=HP01.PT1.raw_mA"
    plc_alive   = "ns=2;s=HP01.life"

``OpcUaSignals`` polls the nodes in a background thread and keeps the last
answer; ``Interlock.check`` never waits for the network. It only reads. If
the server goes away, the values grow old and the calls that need them are
refused.

How old is a value? OPC UA has two timestamps (Part 4, 7.11):

* SourceTimestamp tells when the value last *changed*. A pressure that sits
  at 0 bar for an hour has an hour-old one. Useless as an age.
* ServerTimestamp tells when the server last knew the value to be accurate.
  That is the age used here.

Many servers put the current time there on every read, whether or not the
PLC behind them still delivers. A value can therefore be fresh and frozen.
Against that, let the PLC count and declare the counter as a signal of
``type = "heartbeat"``: it is alive only while its value changes.

Environment: ``INTERLOCK_OPCUA_URL`` overrides the URL,
``INTERLOCK_OPCUA_USER`` / ``INTERLOCK_OPCUA_PASSWORD`` log in. Give that
user read access only.
"""

from __future__ import annotations

import asyncio
import os
import sys
import threading
import time
import tomllib
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .._toml import PolicyError, _known, _number, _table
from ..policy import Policy
from ..signals import Reading

RETRY_S = 1.0


@dataclass(frozen=True, slots=True)
class OpcUaConfig:
    url: str
    nodes: dict[str, str]  # signal -> node id
    poll_s: float = 0.2
    security: str = ""  # "Basic256Sha256,SignAndEncrypt,cert.pem,key.pem[,server.pem]"


def load_config(policy_path: str | Path, policy: Policy) -> OpcUaConfig | None:
    """``[opcua]`` from the policy file, so the wiring is covered by the policy hash."""
    data = tomllib.loads(Path(policy_path).read_text(encoding="utf-8")).get("opcua")
    return None if data is None else config_from_dict(data, policy)


def config_from_dict(data: Any, policy: Policy) -> OpcUaConfig:
    spec = _table("opcua", data)
    _known("opcua", spec, {"url", "nodes", "poll_s", "security"})
    url = os.environ.get("INTERLOCK_OPCUA_URL") or spec.get("url")
    if not isinstance(url, str) or not url.startswith("opc.tcp://"):
        raise PolicyError("opcua.url must start with opc.tcp://")
    nodes = _table("opcua.nodes", spec.get("nodes", {}))
    if not all(isinstance(n, str) and n for n in nodes.values()):
        raise PolicyError("opcua.nodes must map signals to node ids")
    if len(set(nodes.values())) < len(nodes):
        # Two names for one sensor would count as two proofs.
        raise PolicyError("opcua.nodes: every signal needs a node of its own")
    if missing := set(policy.signals) - set(nodes):
        raise PolicyError(f"opcua.nodes: no node for {sorted(missing)}")
    if extra := set(nodes) - set(policy.signals):
        raise PolicyError(f"opcua.nodes: no such signals {sorted(extra)}")
    poll = _number("opcua.poll_s", spec.get("poll_s", 0.2))
    fastest = min((s.max_age_s for s in policy.signals.values()), default=1.0)
    if not 0 < poll < fastest:
        raise PolicyError(f"opcua.poll_s must be > 0 and below every max_age_s ({fastest:g})")
    security = spec.get("security", "")
    if not isinstance(security, str):
        raise PolicyError("opcua.security must be a string")
    return OpcUaConfig(url, dict(nodes), poll, security)


def _beats(policy: Policy) -> set[str]:
    return {n for n, s in policy.signals.items() if s.kind == "heartbeat"}


class OpcUaSignals:
    """Pass an instance as ``Interlock(signals=...)``."""

    def __init__(
        self,
        cfg: OpcUaConfig,
        policy: Policy,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.cfg = cfg
        self._beats = _beats(policy)
        self._clock = clock
        self._now: dict[str, Reading] = {}
        self._count: dict[str, Any] = {}  # last value of each heartbeat
        self._stop = threading.Event()
        self._said = ""
        self._thread = threading.Thread(target=self._main, name="opcua-signals", daemon=True)

    def __call__(self) -> dict[str, Reading]:
        return self._now  # replaced as a whole, never changed

    def check_reload(self, policy_path: str | Path, policy: Policy) -> None:
        """PolicyError if the new policy file wires the signals differently than we read them."""
        if load_config(policy_path, policy) != self.cfg or _beats(policy) != self._beats:
            raise PolicyError("[opcua] or a heartbeat changed: restart the gateway to apply it")

    def start(self) -> OpcUaSignals:
        self._thread.start()
        return self

    def close(self) -> None:
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout=5)

    # ------------------------------------------------------- background thread

    def _main(self) -> None:
        asyncio.run(self._run())

    async def _run(self) -> None:
        from asyncua import Client, ua

        while not self._stop.is_set():
            try:
                client = Client(self.cfg.url, timeout=4)
                if self.cfg.security:
                    await client.set_security_string(self.cfg.security)
                if user := os.environ.get("INTERLOCK_OPCUA_USER"):
                    client.set_user(user)
                    client.set_password(os.environ.get("INTERLOCK_OPCUA_PASSWORD", ""))
                async with client:
                    self._say(f"reading {len(self.cfg.nodes)} signals from {self.cfg.url}")
                    ask = ua.ReadParameters(
                        MaxAge=0,  # not from the server's cache
                        TimestampsToReturn=ua.TimestampsToReturn.Both,
                        NodesToRead=[
                            ua.ReadValueId(
                                NodeId=ua.NodeId.from_string(n), AttributeId=ua.AttributeIds.Value
                            )
                            for n in self.cfg.nodes.values()
                        ],
                    )
                    while not self._stop.is_set():
                        self.take(await client.uaclient.read(ask))
                        await asyncio.sleep(self.cfg.poll_s)
            except Exception as e:  # noqa: BLE001 - whatever it is, the values are growing old
                self._say(f"no signals from {self.cfg.url}: {type(e).__name__}: {e}"[:200])
                await asyncio.sleep(RETRY_S)

    def _say(self, text: str) -> None:
        if text != self._said:  # once per change, not once per retry
            self._said = text
            print(f"interlock: {text}", file=sys.stderr)

    def take(self, values: list[Any]) -> None:
        """Turn one answer of the server (a DataValue per node) into readings."""
        now, utc = self._clock(), datetime.now(UTC)
        out: dict[str, Reading] = {}
        for name, dv in zip(self.cfg.nodes, values, strict=True):
            value = dv.Value.Value if dv.Value is not None else None
            good = dv.StatusCode is not None and dv.StatusCode.is_good()
            if name in self._beats:
                if good and self._count.get(name, value) != value:
                    out[name] = Reading(value, now)  # seen to change just now
                elif name in self._now:
                    out[name] = Reading(value, self._now[name].ts, good)
                # else: never seen to change yet, so not known to be alive
                if good:
                    self._count[name] = value
                continue
            stamp = dv.ServerTimestamp
            if stamp is None:
                continue  # age unknown: as good as no value
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=UTC)
            out[name] = Reading(value, now - (utc - stamp).total_seconds(), good)
        self._now = out
