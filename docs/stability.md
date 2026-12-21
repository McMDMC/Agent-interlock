# Stability and support (1.x)

From 1.0.0 the project follows [Semantic Versioning](https://semver.org/).
This page says what that promise covers, so an integrator can pin a major
version and update minors without re-assessing the machine.

## Covered: will not break within 1.x

| Interface | Promise |
|---|---|
| **Policy file** (`[interlock]`, `[tools]`, `[ros2]`; from 1.1 `[quantities]`, `[signals]`, `[opcua]`) | A policy that loads in 1.0 loads in every 1.x and gives the same verdict for the same call. New keys are optional and default to the 1.0 behaviour. |
| **Audit log** (`agent-interlock-audit/1`) | Record layout, the `kind` values that exist in 1.0, their fields, and the chaining rule (SHA-256 over the previous hash and the canonical JSON body). New fields and new `kind`s may be added; readers must ignore what they don't know. The `start` record names the format. |
| **Audit export** (`agent-interlock-audit-export/1`) | Segment and manifest layout, `retain_until`, chaining between segments. |
| **CLI** | Command names, flags and exit codes: `0` ok, `1` invalid input or failed verification, `2` `interlock check` denied the call. |
| **Fault report** (`agent-interlock-faults/1`, `interlock faults --json`) | Field names and the `outcome` values. New faults and new outcomes may be added. |
| **Python API** | Everything in `agent_interlock.__all__`, plus the public classes of the adapters (`InterlockPlugin`, `McpGateway`, `HttpGateway`, `VelocityGate`, `ActionGate`, `IdTokenSource`) and the `rule` values on decisions. |
| **Latch state** | File and `firestore://` layouts: a 1.x process reads latches written by any other 1.x process. Run mixed versions against the same latch document during a rolling update. |

## Not covered

* `reason` texts in decisions and log records. They are for people; match
  on `rule` and `kind`, not on wording.
* Anything starting with `_`, and module-level helpers not listed above.
* Performance numbers and the timing of retries and polls.
* Which faults `interlock faults` and `--self-test` know. A later release may
  add some, and a policy that passed can then fail. Tool calls are decided as
  before.
* The layout of the permit file. Use `interlock permit`.
* The example policies in `policies/` (illustrative limits, not defaults).

## The one exception: fail-open fixes

If a 1.x release finds that a policy or input was accepted where it should
have been refused (a fail-open bug), the fix ships in a minor or patch
release even though it can refuse something 1.0 allowed. Such changes are
marked **Safety fix** in the CHANGELOG. Read those entries before
updating.

## Deprecation

A feature to be removed is deprecated first: it keeps working for at least
one minor release and warns (CLI on stderr, Python `DeprecationWarning`,
audit `start` record). It is removed only in the next major version.

## Tested platforms

| | Versions in CI |
|---|---|
| Python | 3.11, 3.12, 3.13, 3.14 |
| ROS 2 | Jazzy, Lyrical (rclpy, `ros:<distro>-ros-base`) |
| MCP | Spec 2026-07-28 (stateless) and the earlier session-based revisions; MCP Python SDK 2.3 |
| Google ADK | 2.16 |
| Firestore | Official emulator |
| OPC UA | asyncua 2.2 and 3.0, against its own server. No PLC of any vendor has been tested. |

## Breaking changes from 0.x

* **Strict policy parsing.** Unknown keys anywhere in `[interlock]`,
  `[tools.*]`, `params`, `rate` and at the top level are refused, and
  booleans must be `true`/`false`, not strings or numbers. In 0.x a
  misspelt `require_aproval = true` was silently ignored and the tool ran
  without approval. Run `interlock validate` on every policy before
  updating.
