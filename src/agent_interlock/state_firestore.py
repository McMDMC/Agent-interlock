"""Latch state in Firestore: one E-stop domain across hosts and Cloud Run instances.

    interlock mcp-http --state firestore://agent-interlock/cell-1 ...

The file store (``state.py``) shares latches between processes on one host.
This store shares them between hosts: every gateway or agent pointing at the
same document sees an E-stop or lockout set by any of them, or by
``interlock estop --state firestore://...`` from an operator's shell.

How it stays fast and fail safe:

* ``check()`` never waits on the network. A background thread reads the
  document every ``poll_s`` (default 0.5 s) and ``refresh()`` hands the
  engine the cached result. Propagation delay between hosts is at most
  ``poll_s`` plus one read.
* Each latch is its own field (``locked_out.<agent>``, ``estop``), written
  without a transaction, so instances latching at once neither overwrite
  nor block each other.
* If no read has succeeded for ``max_stale_s`` (default 5 s), ``refresh()``
  tries one read itself (Cloud Run may have throttled the poller's CPU
  between requests). If that fails too, the E-stop reads as latched
  ("unreachable"). Actuation resumes once the document can be read again;
  real latches in it still hold.
* A latch that cannot be written (lockout, E-stop) still applies locally at
  once and is retried by the poller until it lands. A *release* that
  cannot be written raises: clearing a stop must never be assumed.

This is a software interlock, not a safety-rated stop function. The cell
still needs its hardwired E-stop circuit.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from typing import Any

from .state import UNREADABLE, Latches

UNREACHABLE = "state backend unreachable; latched for safety"

Apply = Callable[[dict[str, str], str | None], Latches]


class LatchWriteError(RuntimeError):
    """A release or reset could not be written to the shared store."""


def _parse(data: dict[str, Any] | None) -> Latches:
    if data is None:
        return {}, None
    locked = data.get("locked_out", {})
    estop = data.get("estop")
    if not isinstance(locked, dict) or not (estop is None or isinstance(estop, str)):
        return {}, UNREADABLE
    return {str(k): str(v) for k, v in locked.items()}, estop


def _tightens(before: Latches, after: Latches) -> bool:
    """True if ``after`` only adds latches (a new lockout or an E-stop)."""
    added = set(after[0]) - set(before[0])
    removed = set(before[0]) - set(after[0])
    if removed or (before[1] is not None and after[1] is None):
        return False
    return bool(added) or (after[1] is not None and after[1] != before[1])


class FirestoreLatchStore:
    """Same interface as ``LatchStore``: ``load``, ``refresh``, ``update``, ``commit``."""

    def __init__(
        self,
        document: str,
        client: Any = None,
        poll_s: float = 0.5,
        max_stale_s: float = 5.0,
        timeout_s: float = 2.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if client is None:
            from google.cloud import firestore  # optional extra: agent-interlock[gcp]

            client = firestore.Client()
        self._client = client
        self._ref = client.document(document)
        self.poll_s = poll_s
        self.max_stale_s = max_stale_s
        self.timeout_s = timeout_s
        self._clock = clock
        self._lock = threading.Lock()  # guards the fields below
        self._write = threading.Lock()  # one writer at a time: update vs. background flush
        self._remote: Latches = ({}, None)
        self._pending: list[Apply] = []  # latches applied locally, not yet written
        self._last_ok = float("-inf")  # clock() of the last successful read or write
        self._last_try = float("-inf")
        self._shown: Latches | None = None  # what refresh()/load() last handed out
        self._seen = False  # the document existed: if it is gone now, someone deleted it
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # ---------------------------------------------------------------- reads

    def _get(self) -> tuple[bool, Latches]:
        """(document exists, latches). A deleted document keeps the latches it last held."""
        # retry=None: the client's default retry runs for up to a minute; we poll anyway.
        snap = self._ref.get(retry=None, timeout=self.timeout_s)
        if snap.exists:
            self._seen = True
            return True, _parse(snap.to_dict())
        with self._lock:
            return False, (dict(self._remote[0]), self._remote[1]) if self._seen else ({}, None)

    def _poll_once(self) -> None:
        # Under the writer lock: a read that started before our own write must
        # not land after it and briefly un-latch an E-stop we just set.
        with self._write:
            with self._lock:
                self._last_try = self._clock()
            try:
                exists, remote = self._get()
                if not exists and self._seen:
                    # Deleting the document must not clear an E-stop: write it back.
                    self._transact([])
            except Exception:  # noqa: BLE001 - any client/transport error: "can't see the state"
                return
            with self._lock:
                self._remote = remote
                self._last_ok = self._clock()
        self._flush_pending()

    def _view(self) -> Latches:
        """Remote state with not-yet-written local latches on top. Call with the lock held."""
        locked, estop = dict(self._remote[0]), self._remote[1]
        for fn in self._pending:
            locked, estop = fn(locked, estop)
        if self._clock() - self._last_ok > self.max_stale_s:
            estop = estop or UNREACHABLE
        return locked, estop

    def load(self) -> Latches:
        self._poll_once()
        self._start()
        with self._lock:
            self._shown = self._view()
            return self._shown

    def refresh(self) -> Latches | None:
        """Return the current view if it changed since last handed out. No network normally."""
        with self._lock:
            now = self._clock()
            retry = now - self._last_ok > self.max_stale_s and now - self._last_try > self.poll_s
        if retry:
            self._poll_once()  # the poller may be starved (Cloud Run CPU throttling): try once
        with self._lock:
            view = self._view()
            if view == self._shown:
                return None
            self._shown = view
            return view

    # --------------------------------------------------------------- writes

    def _transact(self, fns: list[Apply]) -> None:
        """Apply ``fns`` to the current document with per-field writes, no transaction.

        Every latch owns one field (``locked_out.<agent>``, ``estop``). A
        read-modify-write transaction on the whole document makes hosts that
        latch at the same time block each other (Firestore server SDKs lock
        pessimistically; the losers abort on lock timeout). Field writes
        don't conflict: two lockouts both land, a lockout and an E-stop both
        land. The diff is taken against a fresh read, so a reset or release
        is written even if this host's cached view is behind.
        """
        from google.cloud import firestore
        from google.cloud.firestore_v1.field_path import FieldPath

        exists, before = self._get()
        locked, estop = before
        if estop == UNREADABLE:
            locked = {}
        for fn in fns:
            locked, estop = fn(dict(locked), estop)
        now = time.time()
        if not exists or before[1] == UNREADABLE:
            # merge=True: two hosts creating the document at once both keep their keys.
            doc = {"locked_out": locked, "estop": estop, "updated": now}
            self._ref.set(doc, merge=not exists, retry=None, timeout=self.timeout_s)
        else:
            changes: dict[str, Any] = {"updated": now}
            for agent, why in locked.items():
                if before[0].get(agent) != why:
                    changes[FieldPath("locked_out", agent).to_api_repr()] = why
            for agent in before[0].keys() - locked.keys():
                changes[FieldPath("locked_out", agent).to_api_repr()] = firestore.DELETE_FIELD
            if estop != before[1]:
                changes["estop"] = estop
            self._ref.update(changes, retry=None, timeout=self.timeout_s)
        with self._lock:
            self._remote = (locked, estop)
            self._seen = True
            self._last_ok = self._clock()

    def commit(self, fn: Apply) -> Latches:
        """Write or raise. For operator tools: a CLI that exits must not leave a latch unwritten."""
        with self._write:
            self._transact([fn])
        with self._lock:
            return self._remote

    def update(self, fn: Apply) -> Latches:
        """Write; if that fails, keep a new latch locally and retry it in the background."""
        with self._write:
            with self._lock:
                pending = list(self._pending)
            try:
                self._transact([*pending, fn])
            except Exception as e:  # noqa: BLE001
                with self._lock:
                    before = self._view()
                    after = fn(dict(before[0]), before[1])
                    if not _tightens(before, after):
                        raise LatchWriteError(f"could not write latch change: {e}") from e
                    self._pending.append(fn)
                    self._shown = self._view()
                    return self._shown
            with self._lock:
                self._pending.clear()
                self._shown = self._view()
                return self._shown

    def _flush_pending(self) -> None:
        with self._write:
            with self._lock:
                pending = list(self._pending)
            if not pending:
                return
            try:
                self._transact(pending)
            except Exception:  # noqa: BLE001 - try again next poll
                return
            with self._lock:
                self._pending.clear()

    # ----------------------------------------------------------- lifecycle

    def _start(self) -> None:
        if self._thread is None and self.poll_s > 0:
            self._thread = threading.Thread(target=self._run, name="latch-poll", daemon=True)
            self._thread.start()

    def _run(self) -> None:
        while not self._stop.wait(self.poll_s):
            self._poll_once()

    def close(self) -> None:
        self._stop.set()
