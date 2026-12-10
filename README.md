# agent-interlock

A deterministic gate for AI agent tool calls. It is built for agents that
move real hardware (robot arms, conveyors, PLC-driven cells) but works the
same way for any tool an agent calls.

> **Not a safety component.** agent-interlock keeps an agent inside the
> limits the machine was assessed for and records every decision. It has
> no Performance Level or SIL and does not replace the machine's
> safety-related control (E-stop circuit, safe zones, STO). Layering,
> Machinery Regulation notes and records: [COMPLIANCE.md](COMPLIANCE.md).

Every tool call goes through `Interlock.check()` before it runs. The call is
checked against a declared policy and gets one of four verdicts: **allow**,
**deny**, **hold** (needs a human) or **lockout**. Every decision lands in a
hash-chained audit log.

```
LLM agent ──tool_call──▶  INTERLOCK  ──allow──▶  tool / device
                           │  policy envelope (types, ranges, enums, regex)
                           │  keep-out zones
                           │  rate limits
                           │  operator approval (hold)
                           │  lockout/tagout + E-stop
                           └─▶ audit.jsonl (SHA-256 chain)
```

Architecture diagrams (modules, check pipeline, MCP session): [docs/architecture.md](docs/architecture.md) ·
What 1.x promises: [docs/stability.md](docs/stability.md) ·
Reporting vulnerabilities: [SECURITY.md](SECURITY.md)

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
| Two-person rule / permit to work | `require_approval = true` → `HOLD` until an approver says yes |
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
not install this one.** Extras: `gcp`, `s3`, `adk`, `mcp`.

```bash
pip install "mcm-agent-interlock[gcp]"
# or from a tagged release:
pip install "mcm-agent-interlock[gcp] @ git+https://github.com/McMDMC/Agent-interlock@v1.0.1"
# or the wheel from the GitHub release, after checking it:
gh attestation verify mcm_agent_interlock-1.0.1-py3-none-any.whl --repo McMDMC/Agent-interlock
pip install mcm_agent_interlock-1.0.1-py3-none-any.whl
```

1.0.0 was published under the distribution name `agent-interlock` (GitHub
release only). Upgrading from it: `pip uninstall agent-interlock`, then
install `mcm-agent-interlock`.

## Quickstart

```bash
pip install -e ".[dev]"            # core is stdlib-only, Python 3.11+
python examples/robot_cell_demo.py
pytest -q
```

```python
from agent_interlock import Interlock, ToolCall, guarded

il = Interlock.from_file("policies/robot_cell.toml")

d = il.check(ToolCall("planner-01", "move_arm", {"x": 0.45, "y": 0, "z": 0.4, "speed": 0.1}))
d.verdict, d.reason  # (Verdict.DENY, "target inside keep-out zone 'operator_station'")


@guarded(il, agent="planner-01")  # raises InterlockBlocked instead of running
def move_arm(x: float, y: float, z: float, speed: float): ...
```

### Google ADK (tested against google-adk 2.14.0)

One plugin on the `App` gates every tool of every agent. A blocked call
returns its reason to the model as the tool result, so the agent can
re-plan.

```python
from google.adk.apps import App
from agent_interlock.adapters.adk import InterlockPlugin

app = App(name="robot_cell", root_agent=agent, plugins=[InterlockPlugin(il)])
```

The plugin also closes the loop *after* a call, the way a safety circuit does:

| ADK hook | What the interlock does |
|---|---|
| `before_tool_callback` | Policy check. Blocked calls never reach the tool. |
| `after_tool_callback` | Runs the tool's `trip` rules on its result. A trip latches the E-stop; the model gets the result with the reason attached. |
| `on_tool_error_callback` | Logs the fault. If the tool's class is in `estop_on_fault` (default `actuate`), latches the E-stop and returns a fault result. Other faults re-raise as before. |

ADK runs `after_tool_callback` even when a before-callback blocked the call.
Trips are only evaluated for calls the interlock let through and that
returned normally, so a blocked call cannot trip a false E-stop
(`tests/test_adk_e2e.py` runs this through a real ADK Runner with a scripted model).

```toml
[[tools.read_sensor.trip]]
name = "light_curtain"
when = { sensor = "light_curtain" }   # only for this sensor; keys must be declared params
field = "value"                       # dotted path into the result, e.g. "reading.force_n"
in = ["breached", "fault"]            # and/or min = ..., max = ...
```

A missing field, or a non-numeric value for a `min`/`max` trip, also trips.
That is normally-closed wiring: no signal is a stop signal. Trips latch in
observe mode too, like every E-stop.

Per-agent alternative (gate only, no trips/faults):
`LlmAgent(before_tool_callback=before_tool_callback(il))`.
For a full runnable example, see `examples/adk_robot_agent.py` (needs `pip install -e ".[adk]"`
and a Gemini API key or Vertex AI). `CELL_LIGHT_CURTAIN=breached` simulates a broken beam.

### Spend ceiling for ADK (tested against google-adk 2.16.0)

A cost budget works like a fuse. It trips once per session, and every charge and refusal goes into the same hash-chained audit trail as the tool decisions.

```python
from google.adk.agents import RunConfig
from agent_interlock.budget import Budget, Price, PriceTable
from agent_interlock.adapters.adk_budget import BudgetPlugin

prices = PriceTable(
    {"gemini-2.5-flash": Price(input=0.30, output=2.50, cached_input=0.03)}
)  # EUR / 1M tokens
budget = Budget(max_eur=0.50, prices=prices, audit=il.audit)  # same chain as the interlock
app = App(name="cell", root_agent=agent, plugins=[InterlockPlugin(il), BudgetPlugin(budget)])
# keep ADK's own call limit as a second, independent stop
runner.run_async(..., run_config=RunConfig(max_llm_calls=50))
```

- **Fails closed.** A model that isn't in the price table is refused before it is called, unless you set an explicit `default=` price. A response without usage numbers trips the session.
- **One scope per root session.** `AgentTool` sub-agents inherit it through session state, so their spend counts against the same ceiling. `AgentTool(include_plugins=False)` runs without the plugin, so don't use it under a budget.
- **Overshoot is at most one call.** The check runs before a call and the charge after it. The `budget_exceeded` record holds the exact `spent_eur`, `max_eur` and `scope`.
- Streamed partial chunks are skipped, so nothing is counted twice. Prices are yours to keep current: check your provider's price list.

### MCP gateway (any MCP server, any language)

`interlock mcp-proxy` sits between an MCP client and a stdio MCP server
(spec 2026-07-28). It changes two things and relays the rest untouched:

* **`tools/call`** is checked first. A blocked call never reaches the server.
  The client gets a normal tool result with `isError: true` and the reason,
  so the model can correct itself.
* **`tools/list`** is cut down to the tools the policy declares. The model
  never sees a tool it may not use. `--show-all` turns this off.
* **Results** of calls it let through run the policy's `trip` rules against
  `structuredContent`, the same rules the ADK plugin uses. An `isError`
  result from a tool class in `estop_on_fault` latches the E-stop. Either
  way the reason is appended to the result so the model sees it.

Every forwarded message is re-serialised from what the gateway parsed, never
passed through as raw bytes. A trick like duplicate JSON keys
(`{"name":"format_disk","name":"read_sensor"}`) therefore cannot show the
server a different call from the one that was checked.

```bash
interlock mcp-proxy --policy policies/robot_cell.toml --agent planner-01 \
    --state /var/lib/interlock/latch.json --audit audit.jsonl \
    -- python examples/mcp_robot_server.py
```

Claude Code `.mcp.json`, or any client config: point the server entry at the gateway.

```json
{
  "mcpServers": {
    "robot-cell": {
      "command": "interlock",
      "args": ["mcp-proxy", "--policy", "policies/robot_cell.toml", "--agent", "claude",
               "--state", "/tmp/cell-latch.json", "--", "python", "examples/mcp_robot_server.py"]
    }
  }
}
```

Tested with the official MCP Python SDK 2.3.0 on both sides
(`tests/test_mcp_sdk_interop.py`). `kill -HUP <pid>` reloads the policy
without dropping the session. A broken policy is rejected, the old one stays
active, and both outcomes are written to the audit log.

### MCP gateway over Streamable HTTP (Cloud Run)

`interlock mcp-http` is a reverse proxy for one MCP endpoint. It applies the
same gating, filtering and trips, and relays JSON and SSE responses one
re-serialised message at a time.

```bash
python examples/mcp_robot_server.py --http 8081           # the real server
interlock mcp-http --policy policies/robot_cell.toml --agent planner-01 \
    --upstream http://127.0.0.1:8081/mcp --listen 127.0.0.1:8080 \
    --state latch.json --audit audit.jsonl                # clients use :8080/mcp
```

Spec 2026-07-28 mirrors body fields into headers (`Mcp-Method`, `Mcp-Name`,
`Mcp-Param-*`) so load balancers and WAFs can route without reading JSON.
That allows a split-brain bypass: the body says `read_sensor`, the header
says `format_disk`, and whatever trusts the header acts on the wrong call.
The gateway validates every mirrored header against the body *before* the
policy check (spec: any server that processes the body MUST). A mismatch,
a duplicated routing header or malformed base64 gets
`400` / `-32020 HeaderMismatch`, is written to the audit log and is never
forwarded. Upstream gets routing headers the gateway regenerated from the
body it checked. `Mcp-Param-*` are checked against the tool's
`x-mcp-header` schema, learned from `tools/list` (fetched on demand).

Other guards: binds `127.0.0.1` by default; a request with an `Origin` not
in `--allow-origin` gets `403` (DNS rebinding); bodies over `--max-body`
get `413`; batches are refused. `Authorization` is passed through and
`401` / `WWW-Authenticate` relayed, so OAuth flows still work. Earlier
protocol revisions (`initialize`, `Mcp-Session-Id`, `GET` streams,
`DELETE`) are relayed with the same gating. `GET /healthz` reports E-stop
and lockout state.

**No answer = fault.** If an allowed call goes out and no valid answer comes
back (upstream drops the connection, answers `200` with something that is
not JSON-RPC, a 2026-07-28 event stream ends early, the stdio server exits),
the result was never checked. The gateway returns `502` / `-32603` instead
of relaying anything unchecked, and records a `tool_fault`. For classes in
`estop_on_fault` (`actuate` by default) that latches the E-stop: the command
may have reached the drive, so its state is unknown. A refused connection is
not a fault; the request never left. `--audit -` writes the hash chain to stdout as JSON
lines, which Cloud Logging stores as structured `jsonPayload`.

Tested with the official MCP Python SDK 2.3.0 client and server over real
HTTP, both in 2026-07-28 mode and in legacy session mode
(`tests/test_mcp_sdk_interop.py`). Header smuggling cases are in
`tests/test_mcp_http.py`.

**Cloud Run:** `deploy/cloudrun/service.yaml` runs the gateway as the
ingress container and the MCP server as a sidecar on `127.0.0.1:8081`. The
server has no route of its own, so every call goes through the interlock.
The policy is mounted from Secret Manager. Callers authenticate with Cloud
Run IAM. Latches live in Firestore, so the service can scale out and still
has one E-stop: give the service account `roles/datastore.user`.

```bash
docker build -t REGION-docker.pkg.dev/PROJECT_ID/agent-interlock/gateway:1.0.0 .
gcloud run services replace deploy/cloudrun/service.yaml --region REGION
```

**MCP server as its own Cloud Run service.** If the server cannot run as a
sidecar, deploy it with authentication required and let the gateway prove
its identity:

```bash
interlock mcp-http --policy cell.toml --agent planner-01 \
  --upstream https://robot-mcp-HASH-REGION.a.run.app/mcp --upstream-id-token
```

The gateway fetches a Google-signed ID token from the metadata server
(audience: the upstream's origin URL, or `--upstream-audience` for a custom
audience), caches it until 5 min before `exp`, and sends it as
`X-Serverless-Authorization: Bearer ...`. Cloud Run checks that header
instead of `Authorization` when both are present, so the client's own
`Authorization` still reaches the server. A client-supplied
`X-Serverless-Authorization` is replaced. No token, no request: the gateway
answers `502`, audits `mcp_upstream_error`, and nothing reaches the
upstream (so no fault, no E-stop). Only `https://` upstreams are accepted.

The upstream now has a route of its own, so the "one way in" property
depends on IAM:

* Grant `roles/run.invoker` on the upstream to the gateway's service
  account **only**. Anyone else with that role bypasses the interlock.
* Optionally set the upstream's ingress to `internal` and send the
  gateway's egress through the VPC (Direct VPC egress, all traffic, Private
  Google Access). Requests from another Cloud Run service count as internal
  only on that path.

```bash
gcloud run services add-iam-policy-binding robot-mcp --region REGION \
  --member serviceAccount:GATEWAY_SA@PROJECT_ID.iam.gserviceaccount.com \
  --role roles/run.invoker
```

### ROS 2: velocity and action goals (Jazzy, Lyrical)

```bash
source /opt/ros/jazzy/setup.bash
pip install mcm-agent-interlock
interlock ros2 --policy policies/amr_ros2.toml --check-only   # validate, no ROS needed
interlock ros2 --policy policies/amr_ros2.toml --state latch.json --audit audit.jsonl
```

The agent publishes on `/agent/cmd_vel` and sends goals to
`/agent/navigate_to_pose`. The interlock forwards what the policy allows
to `/cmd_vel` and `/navigate_to_pose`. Routing lives in the `[ros2]` table
of the policy file, so it is covered by the policy hash in the audit log:

```toml
[tools.drive.params]                      # every Twist field not listed must be 0
linear_x = { type = "number", min = -0.3, max = 1.0 }
angular_z = { type = "number", min = -0.8, max = 0.8 }

[ros2]
agent = "nav-agent"

[[ros2.velocity]]
tool = "drive"
input = "/agent/cmd_vel"
output = "/cmd_vel"
output_stamped = true                     # ros2_control takes TwistStamped
timeout_s = 0.5                           # dead man
stop_hold_s = 0.5                         # zero velocity after every stop

[[ros2.action]]
tool = "navigate"
type = "nav2_msgs/action/NavigateToPose"
input = "/agent/navigate_to_pose"
output = "/navigate_to_pose"
args = { x = "pose.pose.position.x", y = "pose.pose.position.y", frame = "pose.header.frame_id" }
```

Behaviour, chosen the way a drive enable is wired:

| Situation | What the interlock does |
|---|---|
| Command inside the envelope | Forwarded unchanged |
| Out of range, NaN, undeclared non-zero field (a diff drive asked to strafe) | Refused, zero velocity for `stop_hold_s`. **Never clamped**: the agent must see that it asked for too much. |
| No command for `timeout_s` | Dead man: zero velocity |
| Stamped command older than `max_age_s` (or from the future) | Refused, stop; not counted against the agent |
| E-stop or lockout latched (here, on another host, from the PLC via `interlock estop`) | Moving robot is stopped on the next check tick, without waiting for a command; running goals are cancelled upstream |
| Goal outside the envelope or keep-out zone, or a mapped field missing | Rejected; never reaches the action server |
| Goal needs approval (`require_approval`) | Rejected (no approval channel on ROS actions yet) |
| Agent cancels a goal | Always forwarded, even when locked out. Stopping is never gated. |
| Goal sent, no result in `result_timeout_s`, or the server vanishes | Fault: cancel upstream, E-stop for `estop_on_fault` classes |
| Interlock shuts down | Zero velocity, running goals cancelled |

`cmd_vel` runs at 20-50 Hz. The audit log gets one record per *episode*
(state change), plus how many messages and how long the previous state
lasted and the peak value of each field. One out-of-range burst is one
violation, so `lockout_after = 3` means three episodes, not three
messages. The input subscription keeps only the newest message (depth 1,
reliable): a queued command is a stale command.

**The agent must not reach `/cmd_vel` or the real action server.** Run it
in its own SROS2 enclave whose permissions allow publishing the
`/agent/...` topics only (DDS access control, default deny). Without that,
the interlock is a suggestion. If the interlock process is killed, the
drive controller's own command timeout stops the base, but a running
navigation goal continues: supervise the process (systemd, launch with
`respawn = false` and a shutdown handler) and keep the safety scanners in
charge of people.

Tested against rclpy on `ros:jazzy-ros-base` and `ros:lyrical-ros-base`
in CI (`tests/test_ros2_node.py`), decision logic without ROS in
`tests/test_ros2.py`.

## Operating it: E-stop, lockouts, reload

Lockouts and the E-stop are *latches*. Pass `state_path=` (Python) or
`--state` (CLI) and they are stored in a JSON file:

* **Survives restarts.** Restarting the agent process does not clear a lockout.
* **Shared.** Every gateway pointing at the same file sees a change on its
  next check. One E-stop stops every agent on the host.
* **Fail safe.** An unreadable state file latches the E-stop. Deleting the
  file does not clear a latched E-stop in a running gateway.

**Across hosts (Firestore).** `--state firestore://latches/cell-1` (or
`store=open_store("firestore://...")` in Python) puts the latches in one
Firestore document. Every gateway and Cloud Run instance on that document
is one E-stop domain. Install with the `gcp` extra (see Install);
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

### Audit records: export, write-once storage, pseudonyms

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
holds the key: [COMPLIANCE.md](COMPLIANCE.md).

## Policy (TOML)

```toml
[interlock]
mode = "enforce"            # or "observe"
lockout_after = 3           # violations within the window → lockout (0 = off)
violation_window_s = 300
estop_blocks = ["actuate"]
estop_on_fault = ["actuate"]  # ADK plugin: a tool of these classes raising latches the E-stop

[tools.move_arm]
class = "actuate"           # read | write | actuate
rate = { max = 5, per_s = 1 }
params.speed = { type = "number", min = 0.0, max = 0.25 }
params.z     = { type = "number", min = 0.05, max = 0.90 }

[[tools.move_arm.keepout]]
name = "operator_station"
x = [0.30, 0.60]
y = [-0.20, 0.20]

[tools.load_program]
class = "write"
require_approval = true
params.name = { type = "string", pattern = "[A-Za-z0-9_\\-]{1,64}" }
```

Rules:

* A tool not in the policy is denied.
* Arguments not declared under `params` are denied (`strict = true` by default).
* Declared params are required unless `required = false`.
* `NaN`, `±inf` and booleans never pass a numeric check.
* Every keep-out axis must be a required numeric param. Otherwise an agent
  could skip the zone check by leaving the coordinate out.
* A malformed policy fails at load time, never mid-run.
* In observe mode, an operator's "no" on a `HOLD` is still enforced, like
  the E-stop and lockouts.

Optional per tool: `agents = ["name", ...]` restricts which agents may call it.

**Path plausibility check** (Python API, needs a pose source):

```toml
[tools.move_arm.path]
motion = "linear"        # "joint" (MoveJ) requires margin > 0
margin = 0.05            # m added to every keep-out box
max_pose_age_s = 0.2     # older pose -> deny
inflight_s = 5.0         # a target allowed this recently may still be under way
```

```python
il = Interlock(policy, pose=lambda call: (latest_tcp_pose, latest_pose_time))
```

Denies when the straight segment from the current pose, or from a target
allowed within `inflight_s`, crosses an inflated keep-out box, or when the
robot already sits inside one. No pose, a stale or incomplete pose: deny.
This is a plausibility check, not path supervision: a MoveJ arc, the
robot's links and the time between pose and command are not modelled.
Safe zones belong in the robot's safety controller.

## CLI

```bash
interlock validate policies/robot_cell.toml
interlock check    policies/robot_cell.toml --tool move_arm --args '{"x":0.1,"y":0.1,"z":0.4,"speed":0.9}'
interlock verify-audit audit.jsonl
interlock bench    policies/robot_cell.toml --tool move_arm --args '{"x":0.1,"y":0.1,"z":0.4,"speed":0.1}'
interlock mcp-proxy --policy ... -- <server command>
interlock mcp-http  --policy ... --upstream http://127.0.0.1:8081/mcp
interlock ros2      --policy policies/amr_ros2.toml [--check-only] [-- --ros-args ...]
interlock estop | reset | release | status --state latch.json
interlock audit-export audit.jsonl --out DIR --profile 1y|5y [--s3 s3://bucket/prefix]
interlock verify-export DIR/<segment>.manifest.json
interlock operator-id "Name"      # needs INTERLOCK_OPERATOR_KEY_FILE
```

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
* Policy limits in `policies/robot_cell.toml` are illustrative.
* The audit log is tamper-*evident*, not tamper-*proof*. Export it to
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
- [ ] Policy export to OPA/Rego

## License

Apache-2.0
