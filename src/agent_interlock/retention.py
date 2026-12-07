"""Audit export for retention: verified, write-once segments with a manifest.

    interlock audit-export audit.jsonl --out /srv/audit-archive --profile 5y
    interlock audit-export audit.jsonl --out /srv/audit-archive --profile 5y \\
        --since-manifest /srv/audit-archive/<last>.manifest.json \\
        --s3 s3://cell-audit/robot-cell-1 --s3-endpoint https://s3.plant.local

An export copies the hash chain (or the part after the last export) into a
segment file, after checking the chain. The manifest next to it records the
SHA-256 of the segment, the first and last record, the hash the segment
continues from, the gateway versions and policy hashes it contains, and a
``retain_until`` date. Segments from successive exports chain together, so
the archive as a whole can be verified without the live log.

What makes it write-once is the storage, not this code:

* local: segment and manifest are created exclusively and set read-only
  (0444). That stops accidents, not an administrator. Use a WORM volume or
  an object store for anything an auditor relies on.
* ``--s3``: each object is uploaded with S3 Object Lock in COMPLIANCE mode
  until ``retain_until`` (no one, including the root account, can delete or
  overwrite it before then). Needs a bucket created with Object Lock
  enabled; works with S3-compatible stores that implement Object Lock.

Which retention period a given log needs is a legal question, not a
software default. See COMPLIANCE.md.
"""

from __future__ import annotations

import base64
import calendar
import hashlib
import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import audit
from ._version import __version__

FORMAT = "agent-interlock-audit-export/1"
PROFILES = {"1y": 1, "5y": 5}  # names only; see COMPLIANCE.md for what each is meant for


class ExportError(RuntimeError):
    pass


def retain_until(start: datetime, years: int) -> datetime:
    """Same calendar date ``years`` later (29 Feb -> 28 Feb)."""
    year = start.year + years
    day = min(start.day, calendar.monthrange(year, start.month)[1])
    return start.replace(year=year, day=day)


def _stamp(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).strftime("%Y%m%dT%H%M%SZ")


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).isoformat()


def _complete_lines(raw: bytes) -> bytes:
    """Drop a trailing partial line: the live log may be mid-append."""
    end = raw.rfind(b"\n")
    return raw[: end + 1] if end >= 0 else b""


def _write_once(path: Path, data: bytes) -> None:
    with open(path, "xb") as f:  # never overwrite an earlier export
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    path.chmod(0o444)


def export(
    log_path: str | Path,
    out_dir: str | Path,
    years: int,
    since: str = audit.GENESIS,
    now: datetime | None = None,
) -> tuple[Path, Path, dict[str, Any]]:
    """Write the verified records after ``since`` (a chain hash) as a segment + manifest.

    Returns (segment path, manifest path, manifest).
    """
    if years < 1:
        raise ExportError("retention must be at least one year")
    now = now or datetime.now(UTC)
    raw = _complete_lines(Path(log_path).read_bytes())
    lines = [ln for ln in raw.splitlines(keepends=True) if ln.strip()]
    records = [json.loads(ln) for ln in lines]
    ok, bad = audit.verify(records)
    if not ok:
        raise ExportError(f"hash chain broken at record {bad}; not exporting a tampered log")

    if since != audit.GENESIS:
        idx = next((i for i, r in enumerate(records) if r["hash"] == since), None)
        if idx is None:
            raise ExportError(f"--since hash {since[:12]}... is not in this log")
        lines, records = lines[idx + 1 :], records[idx + 1 :]
    if not records:
        raise ExportError("nothing new to export")

    data = b"".join(lines)
    name = f"audit-{_stamp(records[0]['ts'])}-{records[-1]['hash'][:12]}.jsonl"
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    starts = [r for r in records if r.get("kind") == "start"]
    manifest: dict[str, Any] = {
        "format": FORMAT,
        "file": name,
        "sha256": hashlib.sha256(data).hexdigest(),
        "bytes": len(data),
        "records": len(records),
        "chain_prev": since,  # hash this segment continues from (GENESIS for a full log)
        "chain_tail": records[-1]["hash"],
        "first_ts": _iso(records[0]["ts"]),
        "last_ts": _iso(records[-1]["ts"]),
        "versions": sorted({str(r.get("version")) for r in starts if r.get("version")}),
        "policies": sorted(
            {r["policy"] for r in starts if r.get("policy")}
            | {r["new"] for r in records if r.get("kind") == "policy_reload" and r.get("new")}
        ),
        "operator_ids": sorted({str(r.get("operator_ids", "plain")) for r in starts}),
        "operator_keys": sorted({r["operator_key"] for r in starts if r.get("operator_key")}),
        "retention_years": years,
        "retain_until": retain_until(now, years).isoformat(),
        "exported_at": now.isoformat(),
        "exporter": f"agent-interlock {__version__}",
    }
    seg = out / name
    man = out / f"{name}.manifest.json"
    _write_once(seg, data)
    _write_once(man, (json.dumps(manifest, indent=1, sort_keys=True) + "\n").encode())
    return seg, man, manifest


def verify_export(manifest_path: str | Path) -> dict[str, Any]:
    """Check a segment against its manifest: size, SHA-256 and the hash chain."""
    man_path = Path(manifest_path)
    manifest = json.loads(man_path.read_text())
    if manifest.get("format") != FORMAT:
        raise ExportError(f"unknown export format {manifest.get('format')!r}")
    data = (man_path.parent / manifest["file"]).read_bytes()
    if len(data) != manifest["bytes"] or hashlib.sha256(data).hexdigest() != manifest["sha256"]:
        raise ExportError("segment does not match its manifest (size or SHA-256)")
    records = [json.loads(ln) for ln in data.splitlines() if ln.strip()]
    ok, bad = audit.verify(records, prev=manifest["chain_prev"])
    if not ok:
        raise ExportError(f"hash chain broken at record {bad}")
    if not records or records[-1]["hash"] != manifest["chain_tail"]:
        raise ExportError("segment does not end at the manifest's chain_tail")
    return manifest


# ------------------------------------------------------------------- S3


def parse_s3_url(url: str) -> tuple[str, str]:
    if not url.startswith("s3://"):
        raise ExportError(f"expected s3://bucket/prefix, got {url!r}")
    bucket, _, prefix = url[5:].partition("/")
    if not bucket:
        raise ExportError("s3 URL has no bucket")
    return bucket, prefix.strip("/")


def upload_locked(
    client: Any, bucket: str, prefix: str, files: list[Path], until: datetime
) -> list[str]:
    """Upload files with Object Lock COMPLIANCE until ``until``. Refuses an unlocked bucket."""
    try:
        conf = client.get_object_lock_configuration(Bucket=bucket)
    except Exception as e:  # noqa: BLE001 - boto raises ClientError when lock was never enabled
        raise ExportError(f"bucket {bucket!r} has no Object Lock configuration: {e}") from e
    if conf.get("ObjectLockConfiguration", {}).get("ObjectLockEnabled") != "Enabled":
        raise ExportError(f"Object Lock is not enabled on bucket {bucket!r}")
    keys = []
    for path in files:
        body = path.read_bytes()
        key = f"{prefix}/{path.name}" if prefix else path.name
        client.put_object(
            Bucket=bucket,
            Key=key,
            Body=body,
            ChecksumAlgorithm="SHA256",  # S3 refuses Object Lock uploads without it
            ChecksumSHA256=base64.b64encode(hashlib.sha256(body).digest()).decode(),
            ObjectLockMode="COMPLIANCE",
            ObjectLockRetainUntilDate=until,
            IfNoneMatch="*",  # an existing export is never replaced
        )
        keys.append(key)
    return keys
