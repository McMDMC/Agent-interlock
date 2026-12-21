# agent-interlock

[![CI](https://github.com/McMDMC/Agent-interlock/actions/workflows/ci.yml/badge.svg)](https://github.com/McMDMC/Agent-interlock/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/mcm-agent-interlock)](https://pypi.org/project/mcm-agent-interlock/)
[![Python](https://img.shields.io/pypi/pyversions/mcm-agent-interlock)](https://pypi.org/project/mcm-agent-interlock/)
[![License](https://img.shields.io/github/license/McMDMC/Agent-interlock)](LICENSE)

An LLM agent that controls a machine can ask for anything. It might want
1.5 m/s on an axis rated for 0.25, a target inside the operator station,
or `NaN` as a coordinate. agent-interlock sits between the agent and the machine and
checks every tool call against a declared policy before it runs. No LLM
takes part in that decision.

It also asks the question a policy usually leaves open: **which single broken
sensor would let a dangerous call through?** `interlock faults` breaks them one
by one, before the machine does.

![Demo: with one pressure transmitter the fault analysis fails and the axis
jerks at 140 bar; with a second signal and a life counter the faults are refused](https://raw.githubusercontent.com/McMDMC/Agent-interlock/main/docs/demo/hydraulics.gif)

Each call gets one of four verdicts: **allow**, **deny**, **hold** (needs a
human) or **lockout**. Every decision goes into a hash-chained audit log, so
an edited record breaks verification.

```
LLM agent ──tool_call──▶  INTERLOCK  ──allow──▶  tool / device
                           │  policy envelope (types, ranges, enums, regex)
                           │  keep-out zones
                           │  live machine state (OPC UA), signals cross-checked
                           │  rate limits
                           │  operator approval (hold)
                           │  lockout/tagout + E-stop
                           └─▶ audit.jsonl (SHA-256 chain)
```

> **Not a safety component.** agent-interlock keeps an agent inside the
> limits the machine was assessed for and records every decision. It has
> no Performance Level or SIL and does not replace the machine's
> safety-related control (E-stop circuit, safe zones, STO). Layering,
> Machinery Regulation notes and records: [COMPLIANCE.md](COMPLIANCE.md).

Design rules, taken from machine building:

* **Fail closed.** An unknown tool, an undeclared argument, a missing
  value, an unreadable state file or a lost answer from the device is a
  refusal or a stop. Silence is never permission.
* **Refuse, don't clamp.** An out-of-range value is refused, never cut
  to the limit, so the agent sees that it asked for too much.
* **Stopping is never gated.** Cancels and E-stops always go through. Only
  a named operator clears a latch.

## A policy that survives a broken sensor

A maintenance agent may reset a fault on a hydraulic axis, but only below
5 bar. The obvious rule reads the pressure transmitter:

```console
$ interlock faults examples/hydraulics/1_one_transmitter.toml
  DANGEROUS  pt1: frozen or wrong by an offset
      runs at 250 bar (allowed: pressure <= 5 bar): pt1 shows 0 bar
FAIL: 1 dangerous of 60 faults and wrong calls
```

With a pressure switch as second signal, a frozen PLC still gets the call
through. With the PLC's life counter added, the analysis passes and names the
one pair of faults that is left. It runs the real engine and needs neither an
LLM nor a machine. In CI it fails the build, and with `--self-test` a gateway
does not start with such a policy.

```bash
pip install -e ".[mcp,opcua]"
python examples/hydraulics/demo.py     # the GIF above: OPC UA station, MCP server, gateway
```

Rules on live values, approvals and hash-chained logs exist elsewhere. We
found no other tool-call gate that tests its policy against broken sensors.
What was compared, and what the analysis cannot tell you:
[docs/faults.md](docs/faults.md). The station, also with separate Docker
networks: [examples/hydraulics](examples/hydraulics/README.md).

## Why

Prompt filters stop bad *text*. On a machine, what does the damage is the
*action*: a speed of 1.5 m/s, a target inside the operator station, a `NaN`
that slips past `min`/`max` checks. In industrial safety you don't trust the
controller to behave. You put an interlock between it and the hazard. This
project does the same for agents.

| Machine safety | agent-interlock |
|---|---|
| Safe operating envelope | `params` with `min`/`max`/`enum`/`pattern`, fail closed |
| Restricted zone (as a request filter, not a safeguard) | `keepout` boxes, optional path plausibility check |
| Lockout/tagout (LOTO) | Repeated violations quarantine the agent; only a named operator can `release()` |
| E-stop | `estop()` latches and blocks every `actuate` tool until `reset_estop(operator=...)` |
| Commissioning / test run | `mode = "observe"`: log only, no blocking (E-stop and lockouts are still enforced) |
| Permit to work | `require_approval = true` → `HOLD` until a named person approves this one call; everything is checked again when it runs |
| Plausibility check with a second signal | `[[tools.X.require]]` on a quantity, `[signals]` with wire-break band, age and life counter |
| "What if this sensor fails?" | `interlock faults` |
| Machine logbook | Hash-chained JSONL audit trail, `interlock verify-audit`, write-once export |

Inspired by the gateway pattern in Cisco's open-source
[DefenseClaw](https://siliconangle.com/2026/03/23/cisco-debuts-new-ai-agent-security-features-open-source-defenseclaw-tool/)
(policy on live tool calls, observe vs. action mode, quarantine, audit
trail). DefenseClaw governs software agents. This project focuses on
physical-world envelopes. It is independent, shares no code with
DefenseClaw and is not affiliated with Cisco.

## Install

On PyPI as **`mcm-agent-interlock`** from 1.0.1. The import name stays
`agent_interlock` and the CLI stays `interlock`. **The name `agent-interlock`
on PyPI belongs to an unrelated project; `pip install agent-interlock` does
not install this one.** Extras: `opcua`, `gcp`, `s3`, `adk`, `mcp`.

```bash
pip install "mcm-agent-interlock[gcp]"
# or from a tagged release:
pip install "mcm-agent-interlock[gcp] @ git+https://github.com/McMDMC/Agent-interlock@v1.1.0"
# or the wheel from the GitHub release, after checking it:
gh attestation verify mcm_agent_interlock-1.1.0-py3-none-any.whl --repo McMDMC/Agent-interlock
pip install mcm_agent_interlock-1.1.0-py3-none-any.whl
```

1.0.0 was published under the distribution name `agent-interlock` (GitHub
release only). Upgrading from it: `pip uninstall agent-interlock`, then
install `mcm-agent-interlock`.

## Quickstart

```bash
git clone https://github.com/McMDMC/Agent-interlock && cd Agent-interlock
pip install -e ".[dev]"            # core is stdlib-only, Python 3.11+
python examples/robot_cell_demo.py   # deny, lockout, E-stop
pytest -q
```

![Demo: a denied call, a lockout after three violations, an E-stop, and a
tampered audit log that fails verification](https://raw.githubusercontent.com/McMDMC/Agent-interlock/main/docs/demo/demo.gif)

```python
from agent_interlock import Interlock, ToolCall, guarded

il = Interlock.from_file("policies/robot_cell.toml")

d = il.check(ToolCall("planner-01", "move_arm", {"x": 0.45, "y": 0, "z": 0.4, "speed": 0.1}))
d.verdict, d.reason  # (Verdict.DENY, "target inside keep-out zone 'operator_station'")


@guarded(il, agent="planner-01")  # raises InterlockBlocked instead of running
def move_arm(x: float, y: float, z: float, speed: float): ...
```

## Integrations

| Where the agent runs | How | Guide |
|---|---|---|
| Python code | `Interlock.check()` or the `@guarded` decorator | [Quickstart](#quickstart) |
| Google ADK | One plugin on the `App`: gate, trips on results, faults, spend ceiling | [docs/adk.md](docs/adk.md) |
| Any MCP client and server | Gateway over stdio or Streamable HTTP, Cloud Run deployment, ID-token auth to the upstream | [docs/mcp.md](docs/mcp.md) |
| ROS 2 (Jazzy, Lyrical) | Node between the agent and `/cmd_vel` and action servers | [docs/ros2.md](docs/ros2.md) |
| Machine signals over OPC UA | Read-only source for conditions on the machine state | [docs/policy.md](docs/policy.md#conditions-on-the-machine-state) |

Running it (E-stop, lockouts, reload, audit export, Firestore latches):
[docs/operations.md](docs/operations.md). Approvals:
[docs/mcp.md](docs/mcp.md#approvals-interlock-permit). Policy format and CLI:
[docs/policy.md](docs/policy.md). Architecture diagrams:
[docs/architecture.md](docs/architecture.md). What 1.x promises:
[docs/stability.md](docs/stability.md). Reporting vulnerabilities:
[SECURITY.md](SECURITY.md).

## Performance

Measured with `interlock bench` (100k calls, full `check()` including the
lock, audit I/O excluded) on a shared cloud container running Python 3.13:

| Tool | p50 | p99 |
|---|---|---|
| `read_joint_states` (no params) | 2.9 µs | 7.7 µs |
| `set_gripper` (2 range checks) | 4.3 µs | 12.4 µs |
| `set_gripper` with shared `--state` file | 6.5 µs | 16 µs |

The shared state file costs one `stat()` per check (about 2 µs) to pick up
E-stops from other processes. The occasional max of around 1 ms comes from
GC and scheduler noise. With a file-backed audit log, each decision also
costs one append and one SHA-256.

## Limits

* **Not a safety component.** No Performance Level or SIL. It does not
  replace the safety-related control system, a hardware E-stop circuit or
  a risk assessment (ISO 12100, ISO 10218, IEC 62061 / ISO 13849). It is
  the layer in front of that, which keeps the agent from asking for
  something outside the assessed limits. See [COMPLIANCE.md](COMPLIANCE.md).
* The path check models a straight segment of one point (the TCP). Joint
  moves, links and tools are not covered.
* Live signals: a source that lies consistently (a manipulated PLC or OPC UA
  server) is believed. The state is checked when the call is decided and can
  change before the tool acts. Tested against asyncua's own server, not
  against a PLC.
* `interlock faults` covers single faults and hidden pairs in the inputs of
  the policy. It is not an FMEA and gives no probabilities.
* Policy limits in `policies/` and `examples/` are illustrative.
* The audit log is tamper-*evident*, not tamper-*proof*, and the file alone
  cannot show that its last lines were cut off. Export it to
  write-once storage (`audit-export --s3` with Object Lock) if an attacker
  could rewrite the whole file. Read-only local files stop accidents, not
  an administrator.
* Lockouts and the E-stop are shared through a local file (one host) or a
  Firestore document (many hosts; propagation ≈ poll interval, 0.5 s by
  default). Rate windows and violation counters are per process.
* In Firestore, each latch is one field and the last write to a field
  wins. A lockout and a release of the *same* agent sent at the same
  moment from two hosts (or an E-stop and a reset) end in whichever
  landed last. Different agents never overwrite each other. Resets and
  releases are operator actions: check `interlock status` after one.
* Write one audit file per process. Two processes appending to the same
  file would interleave two hash chains.
* One gateway = one agent identity (`--agent`). Run one gateway per agent
  if they need different rules.
* Trips run on final `tools/call` results. A result that arrives through
  the tasks extension (`tasks/result`) is not evaluated yet.
* ROS 2: velocity and action goals only (no services, no joint
  trajectories via topics yet). Goal arguments are checked when the goal
  is sent, not along the planned path; Nav2 decides the path. Keep-out
  zones for navigation also belong in Nav2's keepout filter and, for
  people, in the scanner fields.

## Roadmap

- [x] MCP gateway (stdio) in front of any MCP server
- [x] Latches that persist and are shared across processes on a host
- [x] Policy hot-reload with policy hash in the audit trail
- [x] MCP gateway for Streamable HTTP (Cloud Run deployment)
- [x] Trips and actuator faults on MCP results (stdio + HTTP)
- [x] Shared state backend for multi-host (Firestore)
- [x] Cloud Logging audit sink (`--audit -` → stdout → `jsonPayload`)
- [x] Gateway version, policy hash and operator id scheme in every chain
- [x] Retention export with Object Lock, operator pseudonyms
- [x] Path plausibility check (straight segment, pose age, in-flight target)
- [x] Gateway → upstream service-to-service auth (Cloud Run ID tokens)
- [x] ROS 2 adapter (gate `/cmd_vel`, action goals)
- [x] Conditions on live signals (OPC UA) with plausibility checks
- [x] Fault analysis of the policy, as CI check and gateway self-test
- [x] Approvals through the MCP gateways, one call and one attempt each
- [ ] Policy export to OPA/Rego

## License

Apache-2.0
