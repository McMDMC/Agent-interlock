# Changelog

## 1.1.0 (2026-12-21)

A policy can now require a state of the machine, and a new command shows which
broken sensor would let a call through anyway. Policies from 1.0 load and
decide as before.

**Added**

- `interlock faults POLICY`: breaks arguments, signals, latches, trips and the
  robot pose on the real engine and reports the worst true value at which a
  call would still run. Exit code 1 if a single fault gets one through.
  `--json` and `--markdown` for reports. [docs/faults.md](docs/faults.md)
- `--self-test` for `mcp-proxy`, `mcp-http` and `ros2`: the gateway does not
  start with a policy that fails the analysis, and does not reload one.
- `[quantities]`, `[signals]` and `[[tools.X.require]]`: conditions on a
  physical quantity, proven by one or more signals. Wire breaks (NAMUR NE 43
  band), old values, contradicting signals and a PLC whose life counter
  stands still are refusals. They do not count towards a lockout.
  [docs/policy.md](docs/policy.md#conditions-on-the-machine-state)
- `[opcua]` and the extra `opcua`: read the signals from an OPC UA server.
  Tested with asyncua 2.2 and 3.0.
- `interlock permit list|approve|reject` and `--permits FILE`: approvals
  through the MCP gateways. An approval covers one exact call and one
  attempt, and everything is checked again when the call runs.
- `examples/hydraulics`: a simulated station with OPC UA server, MCP server
  and three policies, as a script and as a Docker setup with separate
  networks.
- Python: `Interlock(signals=...)`, `Reading`, `Decision.signals`. Audit
  records of such decisions carry the readings they were based on.
- `example = ...` on a param, as a starting value for the analysis.

## 1.0.2 (2026-12-21)

A review of the code turned up ways to lose a stop or to pass a limit. Each
one is reproduced by a test. Nothing in the policy format changes; policies
that relied on the holes below are refused or denied now, as
[docs/stability.md](docs/stability.md) allows for fail-open fixes.

**Safety fixes**

- An E-stop or lockout that is latched while an operator is still deciding
  wins over their yes. Before, the approved call ran. The whole check is
  repeated after the approval.
- Deleting the state file or the Firestore document no longer clears an
  E-stop on running gateways. They keep the latch and write it back. (With
  no gateway running, a deleted file is still a cleared latch: protect it.)
- `NaN`, `Infinity` and numbers too large for a float are refused for every
  numeric param. Before, a param without `min`/`max` let them through and
  `NaN` is inside no keep-out zone.
- `nan` as a keep-out bound or trip limit, and a trip whose `when` names an
  optional param, are refused at load: they switched the check off.
- A trip fires when its field is `null`, a list or an object.
- MCP gateway: half a surrogate pair in a tool result killed the reader
  thread, and trips were never evaluated again while calls kept going out.
  Such text passes now. A result that cannot be checked is a fault, and if
  results can no longer be read, nothing more is forwarded.
- ROS 2: Ctrl-C and SIGTERM ended the node before the zero velocity and the
  cancels could leave. Both are sent now.
- ROS 2: a goal the robot accepts after `server_timeout_s` is cancelled; a
  cancel the robot refuses or ignores is a fault and is repeated.

**Fixes**

- `require_approval` with `rate = { max = 1 }` could never run: the approval
  counted as a second request.
- The gateway starts again after a power cut in the middle of an audit
  record. The torn piece is moved to `<log>.torn-<time>` and an `audit_torn`
  record says so. A failed write no longer forks the hash chain.
- Deeply nested JSON gets a parse error instead of an exception.
- README and COMPLIANCE no longer claim that every deletion in the audit log
  is noticed. Records cut off at the end are not, unless the last hash is
  kept elsewhere.

**Docs**


- README cut down to an overview with a demo GIF; the integration guides
  moved to `docs/adk.md`, `docs/mcp.md`, `docs/ros2.md`,
  `docs/operations.md` and `docs/policy.md` (content unchanged).
- `examples/robot_cell_demo.py` takes an optional audit log path.
- `docs/demo/make_demo.py` renders the GIF from real command output.

## 1.0.1

- **Distribution renamed to `mcm-agent-interlock` and published to PyPI.**
  The name `agent-interlock` on PyPI belongs to an unrelated project. The
  import name (`agent_interlock`), CLI (`interlock`), policy and audit
  formats are unchanged. Coming from 1.0.0: `pip uninstall agent-interlock`
  first, both distributions install the same package directory.
- Release workflow publishes the attested wheel and sdist from the GitHub
  release to PyPI via Trusted Publishing (OIDC, environment `pypi`, no API
  token stored).
- Release workflow fills in a release that was already created by hand in
  the web UI instead of failing with "already exists".

## 1.0.0 (2026-12-08)

First stable release. From here on the policy format, audit format, CLI
and public Python API follow semantic versioning; what that covers is in
[docs/stability.md](docs/stability.md).

**Breaking (Safety fix): strict policy parsing.** Unknown keys at the top
level, in `[interlock]`, `[tools.*]`, `params` and `rate` are refused, and
booleans (`require_approval`, `strict`, `required`) must be `true` or
`false`. In 0.x a misspelt `require_aproval = true` was ignored and the
tool ran without approval; `strict = "false"` read as true. `min`/`max`
must be finite numbers, `enum` a non-empty list, `rate.max` an integer,
`violation_window_s` > 0, `keepout` an array of tables. Run
`interlock validate` on every policy before updating.

- Audit `start` record names the format (`agent-interlock-audit/1`);
  `interlock verify-audit` refuses formats it does not know and reports
  the record count. Logs from 0.x (no `format` field) still verify.
- `SECURITY.md` (private reporting via GitHub, scope, supported versions),
  `docs/stability.md` (what 1.x promises, deprecation rule, tested
  platforms).
- Release workflow: tag `vX.Y.Z` must match the version and have a
  CHANGELOG section; builds sdist and wheel, runs the checks, writes
  `SHA256SUMS`, signs build provenance (`gh attestation verify`), creates
  the GitHub release.
- CI covers Python 3.11 to 3.14.
- Package description no longer says "safety interlock".
- README: install from the Git tag or the release wheel. The name
  `agent-interlock` on PyPI belongs to an unrelated project.

Since 0.6.0:

- **ROS 2 adapter** (`interlock ros2`, Jazzy and Lyrical): gates velocity
  topics (`Twist` / `TwistStamped`) and action goals (any action type,
  goal fields mapped to policy params in a `[ros2]` table of the policy
  file). Refuses and stops, never clamps; dead man on input timeout; stale
  stamped commands refused; latched E-stop or lockout stops a moving robot
  and cancels running goals; cancels always pass; lost goal = fault;
  zero velocity and goal cancel on shutdown. Audit and violations per
  episode, not per message. Example `policies/amr_ros2.toml`; CI runs the
  node against `ros:jazzy-ros-base` and `ros:lyrical-ros-base`.
- `Interlock.check(record=False)` and `Interlock.record()` for streams.

- **Gateway → upstream auth on Cloud Run:** `mcp-http --upstream-id-token`
  (and `--upstream-audience`) fetches a Google-signed ID token from the
  metadata server, caches it until 5 min before `exp`, and sends it as
  `X-Serverless-Authorization` so the client's `Authorization` passes
  through unchanged. No token: `502`, nothing sent upstream. Stdlib only
  (`idtoken.py`); `GCE_METADATA_HOST` overrides the host.
- **COMPLIANCE.md:** retention periods in Annex III 1.2.1 verified against
  the consolidated text (CELEX 02023R1230-20260727) and quoted; DE/EN
  wording difference, statutory purpose limitation (also in the works
  agreement template), storage location. Firestore last-write-wins per
  field documented.

## 0.6.0

- **Positioning:** README and new `COMPLIANCE.md` state plainly that this
  is not a safety component (no PL/SIL); layer model against the
  safety-related control system, notes on substantial modification,
  records under Annex III 1.1.9 / 1.2.1 (with verification status),
  EN 50742 status, works-council template.
- **Audit:** start record carries gateway version, policy hash and the
  operator id scheme. `INTERLOCK_OPERATOR_KEY_FILE` pseudonymises
  operators (HMAC-SHA256) in log, reasons and latch file;
  `interlock operator-id`. `interlock audit-export` writes verified,
  read-only, chained segments with a manifest and `retain_until`;
  `--s3` uploads with Object Lock COMPLIANCE; `interlock verify-export`.
- **Path plausibility check:** `[tools.X.path]` + `Interlock(pose=...)`.
  Straight segment from current pose and from an in-flight target against
  inflated keep-out boxes; fails closed on missing or stale pose.
- Optional extra `s3` (boto3).
- **Fix (Firestore latches):** concurrent lockouts from several hosts could
  fall back to the local retry queue and reach other hosts only on the next
  poll. Cause: read-modify-write transactions on one document block each
  other (pessimistic locks, 2 s lock timeout). Each latch is now written as
  its own field without a transaction; 0 of 80 concurrent writes deferred
  in the contention test, down from 55.

## 0.5.0

- **HOLD through ADK's own tool confirmation.** With no `approver` set,
  `InterlockPlugin` answers a HOLD with `tool_context.request_confirmation()`:
  ADK pauses the run and the client (Dev UI, your app) gets an
  `adk_request_confirmation` call. On resume the call is evaluated in full
  again before the answer is applied, so a lockout or violation that
  appeared while waiting still wins.
- **Who approved is in the audit trail.** Convention: the client sends
  `payload: {"operator": "..."}`; without it the session user is logged as
  `user:<user_id>`. `Decision.operator` and the audit record's `operator`
  field carry it. New `Approval` type and `Interlock.check(call, approval=)`
  for any caller that collects approvals itself.
- **Approval bound to the held arguments.** The plugin stores a digest of the
  held arguments in session state (`interlock:held:<function_call_id>`). An
  answer is applied once, and only to a call with the same arguments;
  otherwise it is discarded (`approval_discarded` audit event) and the call
  is blocked with a message telling the model to call again.
- Requires `google-adk>=2.16` for the `adk` extra (tested on 2.16.0).

## 0.4.0

- **Shared latches across hosts:** `--state firestore://collection/doc`
  (extra `agent-interlock[gcp]`). Background poll keeps `check()` off the
  network; writes are transactions; no read for 5 s reads as E-stop; a latch
  that can't be written applies locally and is retried, a reset or release
  that can't be written fails. Cloud Run manifest scales out again.
- **No answer = fault** in both MCP gateways: an allowed call whose result
  never arrives (connection drop, non-JSON-RPC `200`, early end of a
  2026-07-28 event stream, stdio server exit) goes through
  `Interlock.fault`; for `estop_on_fault` classes the E-stop latches. HTTP
  returns `502` instead of relaying anything unchecked, so an unparseable
  `tools/list` can't skip filtering. stdio answers pending requests with
  `-32603` instead of leaving the client hanging.
- Schema refetches for `Mcp-Param-*` checks are throttled (one per 5 s).
- `Interlock(store=...)`, `Interlock.estop_reason`, `state.open_store()`;
  unknown `scheme://` state specs are rejected instead of becoming files.
- CI job against the official Firestore emulator.

## 0.3.0

- Streamable HTTP MCP gateway (`interlock mcp-http`) with mirrored-header
  validation (spec 2026-07-28), Origin and body-size guards, JSON + SSE relay.
- Trips and actuator faults evaluated on MCP results (stdio + HTTP).
- Cloud Run deployment (gateway + MCP server sidecar), Dockerfile.
- `--audit -`: hash-chained audit as JSON lines on stdout (Cloud Logging).

## 0.2.0

- stdio MCP gateway (`interlock mcp-proxy`), persistent shared latches
  (JSON file + flock), policy hot-reload with policy hash in the audit log.
- ADK plugin: trips on tool results, E-stop on actuator faults.

## 0.1.0

- Policy engine: ALLOW / DENY / HOLD / LOCKOUT, lockout/tagout, latched
  E-stop, keep-out zones, rate limits, approvals, hash-chained audit log,
  Google ADK adapter, `guarded` decorator, CLI.
