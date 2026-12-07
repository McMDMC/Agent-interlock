"""Audit hardening: version + policy in the chain, operator pseudonyms, retention export."""

import json
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

from agent_interlock import Approval, AuditLog, Interlock, Policy, ToolCall, __version__, audit
from agent_interlock.retention import (
    ExportError,
    export,
    parse_s3_url,
    retain_until,
    upload_locked,
    verify_export,
)

CELL = Path(__file__).resolve().parent.parent / "policies" / "robot_cell.toml"
KEY = b"works-council-key-0123456789"
LOAD = ToolCall("planner-01", "load_program", {"name": "pick_place_v2"})


def run_cell(log: AuditLog) -> Interlock:
    il = Interlock(Policy.from_file(CELL), audit=log)
    il.check(LOAD, approval=Approval(approved=True, operator="Anna Schmidt"))
    il.lockout("planner-01", operator="Anna Schmidt", reason="manual")
    il.release("planner-01", operator="Anna Schmidt")
    il.estop(source="plc", reason="door")
    il.reset_estop(operator="Ben Weber")
    return il


# ------------------------------------------------------------ chain header


def test_start_record_names_version_policy_and_id_scheme():
    log = AuditLog()
    Interlock(Policy.from_file(CELL), audit=log)
    start = log.records[0]
    assert start["version"] == __version__
    assert start["policy"] == Policy.from_file(CELL).digest
    assert start["operator_ids"] == "plain" and start["operator_key"] is None


# ----------------------------------------------------------- pseudonyms


def test_operator_names_never_reach_the_log_or_latches(tmp_path):
    path = tmp_path / "a.jsonl"
    log = AuditLog(path, operator_key=KEY)
    il = Interlock(Policy.from_file(CELL), audit=log, state_path=tmp_path / "latch.json")
    run_cell(log)
    il.lockout("agent-x", operator="Anna Schmidt")
    log.close()
    text = path.read_text() + (tmp_path / "latch.json").read_text()
    assert "Anna" not in text and "Ben" not in text
    anna = log.operator_id("Anna Schmidt")
    ops = [r["operator"] for r in audit.load(path) if "operator" in r]
    assert anna in ops and log.operator_id("Ben Weber") in ops
    assert anna.startswith("op-") and len(anna) == 19
    assert audit.verify(audit.load(path))[0]


def test_pseudonyms_are_stable_and_key_bound():
    a, b = AuditLog(operator_key=KEY), AuditLog(operator_key=KEY)
    other = AuditLog(operator_key=b"another-key-0123456789")
    assert a.operator_id("Anna") == b.operator_id("Anna") != other.operator_id("Anna")
    assert a.operator_id(a.operator_id("Anna")) == a.operator_id("Anna")  # not hashed twice
    assert a.operator_id("unidentified") == "unidentified"
    with pytest.raises(ValueError):
        AuditLog(operator_key=b"short")


def test_cli_operator_id_matches_the_log(tmp_path):
    keyfile = tmp_path / "op.key"
    keyfile.write_bytes(KEY)
    env = {**os.environ, "INTERLOCK_OPERATOR_KEY_FILE": str(keyfile)}
    out = subprocess.run(
        [sys.executable, "-m", "agent_interlock.cli", "operator-id", "Anna Schmidt"],
        env=env, capture_output=True, text=True, check=True,
    )  # fmt: skip
    assert out.stdout.strip() == AuditLog(operator_key=KEY).operator_id("Anna Schmidt")


# --------------------------------------------------------------- export


def make_log(tmp_path, n_more=0):
    path = tmp_path / "audit.jsonl"
    log = AuditLog(path, operator_key=KEY)
    il = run_cell(log)
    for _ in range(n_more):
        il.check(ToolCall("planner-01", "read_joint_states", {}))
    log.close()
    return path


def test_export_is_verified_read_only_and_chains(tmp_path):
    path = make_log(tmp_path)
    arch = tmp_path / "archive"
    now = datetime(2027, 1, 20, 8, 0, tzinfo=UTC)
    seg, man, m = export(path, arch, 5, now=now)
    assert m["retain_until"].startswith("2032-01-20")
    assert m["versions"] == [__version__] and m["operator_ids"] == ["hmac-sha256"]
    assert m["policies"] == [Policy.from_file(CELL).digest]
    assert oct(seg.stat().st_mode & 0o777) == "0o444" and oct(man.stat().st_mode & 0o777) == "0o444"
    assert verify_export(man)["records"] == m["records"]

    # the live log keeps growing; the next export continues the chain
    log = AuditLog(path)
    Interlock(Policy.from_file(CELL), audit=log).check(ToolCall("cli", "read_joint_states", {}))
    log.close()
    _, man2, m2 = export(path, arch, 5, since=m["chain_tail"], now=now)
    assert m2["chain_prev"] == m["chain_tail"] and m2["records"] == 2
    assert verify_export(man2)
    with pytest.raises(ExportError, match="nothing new"):
        export(path, arch, 5, since=m2["chain_tail"], now=now)


def test_tampered_log_is_not_exported(tmp_path):
    path = make_log(tmp_path)
    lines = path.read_text().splitlines()
    rec = json.loads(lines[2])
    rec["verdict"] = "allow" if rec.get("verdict") != "allow" else "deny"
    lines[2] = json.dumps(rec)
    path.write_text("\n".join(lines) + "\n")
    with pytest.raises(ExportError, match="chain broken at record 2"):
        export(path, tmp_path / "archive", 1)


def test_tampered_segment_fails_verification(tmp_path):
    seg, man, _ = export(make_log(tmp_path), tmp_path / "archive", 1)
    seg.chmod(0o644)
    seg.write_bytes(seg.read_bytes().replace(b'"estop"', b'"estoq"', 1))
    with pytest.raises(ExportError, match="SHA-256"):
        verify_export(man)


def test_partial_last_line_is_left_for_next_time(tmp_path):
    path = make_log(tmp_path)
    with path.open("a") as f:
        f.write('{"ts": 1, "kind": "decis')  # writer mid-append
    full = len(path.read_text().splitlines()) - 1
    _, _, m = export(path, tmp_path / "archive", 1)
    assert m["records"] == full


def test_retain_until_handles_leap_day():
    assert retain_until(datetime(2028, 2, 29, tzinfo=UTC), 1).date().isoformat() == "2029-02-28"


def test_cli_export_and_verify(tmp_path):
    path = make_log(tmp_path)
    run = [sys.executable, "-m", "agent_interlock.cli"]
    cmd = [*run, "audit-export", str(path), "--out", str(tmp_path / "ar"), "--profile", "1y"]
    out = subprocess.run(cmd, capture_output=True, text=True, check=True)
    man = next((tmp_path / "ar").glob("*.manifest.json"))
    assert "retain until" in out.stdout
    assert subprocess.run([*run, "verify-export", str(man)], capture_output=True).returncode == 0


# ------------------------------------------------------------ Object Lock


def test_s3_upload_uses_compliance_lock_and_refuses_unlocked_bucket(tmp_path):
    boto3 = pytest.importorskip("boto3")
    moto = pytest.importorskip("moto")
    seg, man, m = export(make_log(tmp_path), tmp_path / "archive", 5)
    until = datetime.fromisoformat(m["retain_until"])
    with moto.mock_aws():
        s3 = boto3.client("s3", region_name="eu-central-1")
        cfg = {"LocationConstraint": "eu-central-1"}
        s3.create_bucket(Bucket="plain", CreateBucketConfiguration=cfg)
        with pytest.raises(ExportError, match="Object Lock"):
            upload_locked(s3, "plain", "cell", [seg], until)
        s3.create_bucket(
            Bucket="worm", CreateBucketConfiguration=cfg, ObjectLockEnabledForBucket=True
        )
        keys = upload_locked(s3, "worm", "cell-1", [seg, man], until)
        head = s3.head_object(Bucket="worm", Key=keys[0])
        assert head["ObjectLockMode"] == "COMPLIANCE"
        assert head["ObjectLockRetainUntilDate"].date() == until.date()
        versions = s3.list_object_versions(Bucket="worm")["Versions"]
        from botocore.exceptions import ClientError

        with pytest.raises(ClientError, match="AccessDenied"):  # COMPLIANCE: locked
            s3.delete_object(Bucket="worm", Key=keys[0], VersionId=versions[0]["VersionId"])


def test_s3_url_parsing():
    assert parse_s3_url("s3://bucket/a/b/") == ("bucket", "a/b")
    with pytest.raises(ExportError):
        parse_s3_url("https://bucket")
