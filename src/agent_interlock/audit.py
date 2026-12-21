"""Tamper-evident audit trail.

Every record carries the SHA-256 of the previous record, so editing a line,
or deleting one from the start or the middle, breaks the chain from that
point on. Two things the file alone cannot show: that the *last* lines were
cut off, and that someone rewrote the whole file. This is tamper-evident,
not tamper-proof: ship the log off the box (Cloud Logging, a WORM bucket)
or export it regularly (``interlock audit-export``), so the hash of the last
record is known somewhere else.
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import os
import threading
import time
from pathlib import Path
from typing import IO, Any

from .decision import Decision

GENESIS = "0" * 64
# Record layout and chaining rule. Changes only with a major version; readers
# should refuse a log whose start record names a format they do not know.
FORMAT = "agent-interlock-audit/1"


def _digest(prev: str, body: dict[str, Any]) -> str:
    payload = prev + json.dumps(body, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(payload.encode()).hexdigest()


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class AuditLog:
    """Append-only, hash-chained JSONL log. Pass path=None to keep it in memory.

    ``stream=`` writes to an open text stream instead (e.g. ``sys.stdout`` on
    Cloud Run, where each JSON line becomes a structured Cloud Logging entry).
    A stream starts a fresh chain and is never closed by the log.
    """

    def __init__(
        self,
        path: str | Path | None = None,
        stream: IO[str] | None = None,
        operator_key: bytes | None = None,
    ) -> None:
        if path and stream:
            raise ValueError("give path or stream, not both")
        if operator_key is not None and len(operator_key) < 16:
            raise ValueError("operator_key must be at least 16 bytes")
        self.path = Path(path) if path else None
        self._key = operator_key
        self._issued: set[str] = set()
        self.records: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        self._prev = GENESIS
        self._stream = stream
        if stream is not None:
            self._file: IO[str] | None = stream
            return
        torn = None
        if self.path and self.path.exists():
            torn = self._set_torn_line_aside()
            # Resume the chain from the last line of an existing log.
            last = None
            with self.path.open(encoding="utf-8") as f:
                for line in f:
                    if line.strip():
                        last = line
            if last:
                self._prev = json.loads(last)["hash"]
        # Line-buffered: each record reaches the OS as soon as it is written.
        self._file = self.path.open("a", buffering=1, encoding="utf-8") if self.path else None
        if torn is not None:
            self.event("audit_torn", **torn)

    def _set_torn_line_aside(self) -> dict[str, Any] | None:
        """A crash or power cut can leave half a record at the end of the log.

        It was never a complete record, so it is moved (not deleted) to
        ``<log>.torn-<time>`` and the chain goes on from the last complete
        one. The move is itself recorded. Without this the gateway would not
        start again after a power cut.
        """
        assert self.path is not None
        raw = self.path.read_bytes()
        end = raw.rfind(b"\n") + 1
        tail = raw[end:]
        if not tail.strip():
            return None
        aside = self.path.with_name(f"{self.path.name}.torn-{time.time_ns()}")
        with aside.open("xb") as f:
            f.write(tail)
            f.flush()
            os.fsync(f.fileno())
        os.truncate(self.path, end)
        return {"moved_to": aside.name, "bytes": len(tail), "sha256": _sha256(tail)}

    # ------------------------------------------------------------ operators

    @property
    def pseudonymous(self) -> bool:
        return self._key is not None

    @property
    def key_fingerprint(self) -> str | None:
        """Identifies the key (not secret): lets an auditor tell which key a log used."""
        return hashlib.sha256(self._key).hexdigest()[:16] if self._key else None

    def operator_id(self, name: str | None) -> str | None:
        """The identifier stored for an operator.

        Without a key: the name as given. With ``operator_key``: a keyed hash
        (HMAC-SHA256), ``op-`` plus 16 hex digits. The same person always
        gets the same id, so records stay linkable; turning an id back into a
        person needs the key (``interlock operator-id NAME``). Where the key
        lives and who may use it is for the works agreement to decide.
        """
        if self._key is None or name is None or name == "unidentified" or name in self._issued:
            return name
        pid = "op-" + hmac.new(self._key, name.encode(), hashlib.sha256).hexdigest()[:16]
        self._issued.add(pid)
        return pid

    # -------------------------------------------------------------- records

    def event(self, kind: str, **fields: Any) -> dict[str, Any]:
        if "operator" in fields:
            fields["operator"] = self.operator_id(fields["operator"])
        body = {"ts": time.time(), "kind": kind, **fields}
        with self._lock:
            record = {**body, "prev": self._prev, "hash": _digest(self._prev, body)}
            if self._file:
                self._write(json.dumps(record, default=str) + "\n")
            else:
                self.records.append(record)
            self._prev = record["hash"]  # only once it is written: a full disk must not fork it
        return record

    def _write(self, line: str) -> None:
        assert self._file is not None
        if self._stream is not None:
            self._file.write(line)
            self._file.flush()
            return
        assert self.path is not None
        size = os.stat(self.path).st_size
        try:
            self._file.write(line)
            self._file.flush()
        except OSError:
            # Half a record may be on disk and the rest in the buffer. Drop both,
            # so the next record that fits continues the chain.
            with contextlib.suppress(OSError):
                self._file.close()
            os.truncate(self.path, size)
            self._file = self.path.open("a", buffering=1, encoding="utf-8")
            raise

    def close(self) -> None:
        if self._file and self._stream is None:
            self._file.close()
        self._file = None

    def decision(self, d: Decision) -> dict[str, Any]:
        extra: dict[str, Any] = {"operator": d.operator} if d.operator is not None else {}
        if d.signals:
            extra["signals"] = d.signals
        return self.event(
            "decision",
            agent=d.call.agent,
            tool=d.call.tool,
            args=d.call.args,
            verdict=d.verdict.value,
            rule=d.rule,
            reason=d.reason,
            enforced=d.enforced,
            **extra,
        )


class NullAudit(AuditLog):
    """Discards everything. For benchmarks only."""

    def __init__(self) -> None:
        super().__init__(None)

    def event(self, kind: str, **fields: Any) -> dict[str, Any]:
        return {}


def verify(records: list[dict[str, Any]], prev: str = GENESIS) -> tuple[bool, int | None]:
    """Check the hash chain. Returns (ok, index of first bad record or None).

    ``prev`` is the hash the records continue from: GENESIS for a whole log,
    the previous segment's last hash for an exported segment.
    """
    for i, rec in enumerate(records):
        body = {k: v for k, v in rec.items() if k not in ("prev", "hash")}
        if rec.get("prev") != prev or rec.get("hash") != _digest(prev, body):
            return False, i
        prev = rec["hash"]
    return True, None


def load(path: str | Path) -> list[dict[str, Any]]:
    with open(path) as f:
        return [json.loads(line) for line in f if line.strip()]


OPERATOR_KEY_ENV = "INTERLOCK_OPERATOR_KEY_FILE"


def operator_key_from_env() -> bytes | None:
    """Read the pseudonymisation key from the file named in ``INTERLOCK_OPERATOR_KEY_FILE``."""
    path = os.environ.get(OPERATOR_KEY_ENV)
    if not path:
        return None
    key = Path(path).read_bytes().strip()
    if len(key) < 16:
        raise ValueError(f"{OPERATOR_KEY_ENV}: key must be at least 16 bytes")
    return key
