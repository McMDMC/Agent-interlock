# Operating it: E-stop, lockouts, reload

Lockouts and the E-stop are *latches*. Pass `state_path=` (Python) or
`--state` (CLI) and they are stored in a JSON file:

* **Survives restarts.** Restarting the agent process does not clear a lockout.
* **Shared.** Every gateway pointing at the same file sees a change on its
  next check. One E-stop stops every agent on the host.
* **Fail safe.** An unreadable state file latches the E-stop. Deleting the
  file (or the Firestore document) clears nothing in a running gateway: it
  keeps its latches and writes them back. With no gateway running, a deleted
  file is a cleared E-stop, so only operators should be able to write there.

**Across hosts (Firestore).** `--state firestore://latches/cell-1` (or
`store=open_store("firestore://...")` in Python) puts the latches in one
Firestore document. Every gateway and Cloud Run instance on that document
is one E-stop domain. Install with the `gcp` extra (see [Install](../README.md#install));
credentials come from ADC, the project from the environment or
`?project=...&database=...` in the URL.

* `check()` never waits on the network: a background thread reads the
  document every 0.5 s, so an E-stop reaches other hosts within about that.
* Each latch is its own field, written without a transaction: hosts that
  latch at the same moment neither overwrite nor block each other.
* No successful read for 5 s → the E-stop reads as latched
  (`state backend unreachable`) until the document is readable again.
* A lockout or E-stop that can't be written applies locally at once and is
  retried until it lands. A reset or release that can't be written fails:
  clearing a stop is never assumed. The CLI only reports `done` once the
  write committed.

```bash
interlock estop   --state latch.json --source light_curtain --reason "beam broken"
interlock status  --state latch.json
interlock reset   --state latch.json --operator m.mcmorris
interlock release --state latch.json --agent planner-01 --operator m.mcmorris
interlock estop   --state firestore://latches/cell-1 --source plc --reason "door open"
```

Policy hot-reload: `Interlock.reload(policy, operator=...)`, or SIGHUP for
the gateway. Every audit log starts with the gateway version and the
SHA-256 of the active policy, and every reload records the old and new
hash. For any decision you can prove which code and which policy made it.

## Audit records: export, write-once storage, pseudonyms

```bash
interlock audit-export audit.jsonl --out /srv/audit-archive --profile 5y
interlock audit-export audit.jsonl --out /srv/audit-archive --profile 5y \
    --since-manifest /srv/audit-archive/<previous>.manifest.json \
    --s3 s3://cell-audit/cell-1 --s3-endpoint https://s3.plant.local   # pip install boto3
interlock verify-export /srv/audit-archive/<segment>.manifest.json
```

An export checks the hash chain first (a broken chain is never exported),
then writes a read-only segment and a manifest: SHA-256, first and last
record, the hash it continues from, versions and policy hashes inside,
`retain_until`. Segments chain together, so the archive can be verified
without the live log. `--s3` stores both with S3 Object Lock (COMPLIANCE
mode) until `retain_until`, on AWS or an on-prem S3-compatible store, and
refuses a bucket without Object Lock.

Operator names are personal data. With `INTERLOCK_OPERATOR_KEY_FILE` set,
every operator is stored as `op-<HMAC-SHA256>`, in the log, in decision
reasons and in the latch file; `interlock operator-id "Name"` recomputes an
id for whoever holds the key. Which period applies (`1y`, `5y`) and who
holds the key: [COMPLIANCE.md](../COMPLIANCE.md).


---
[← README](../README.md)
