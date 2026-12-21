# Policy (TOML)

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
Optional per param: `example = ...` is a valid value for
[`interlock faults`](faults.md) to start from. It is only needed where a
`pattern` keeps the analysis from finding one itself.

## Conditions on the machine state

A tool can require a state of the machine. The values come from the machine
(over OPC UA, or from your own Python function), never from the agent's
arguments.

```toml
[quantities.pressure]          # what is measured, whoever measures it
unit = "bar"
range = [0, 250]

[signals.pt1]                  # a 4-20 mA transmitter
measures = "pressure"
type = "analog"
scale = [4, 20]                # raw value at 0 and at 250 bar
tolerance = 1.25               # in bar
max_age_s = 1.0

[signals.ps1]                  # a pressure switch, closed below 4 bar
measures = "pressure"
type = "switch"
below = 4                      # or above = 4 for the other contact
tolerance = 0.5
max_age_s = 1.0

[signals.plc_life]             # a counter in the PLC program
type = "heartbeat"
max_age_s = 1.0

[[tools.reset_fault.require]]
quantity = "pressure"
max = 5
signals = 2                    # so many signals must each prove it alone
```

A condition names the quantity. Every signal contributes the range of values
that are possible given its reading, and the call is refused if

| Rule | Because |
|---|---|
| `signal:<name>` | The value is missing, too old, from the future, flagged bad, not a number or outside its electrical band; or a heartbeat stands still |
| `plausibility:<quantity>` | Two signals contradict each other. One is wrong, nobody knows which |
| `require:<quantity>` | Fewer than `signals` of them prove the condition on their own |
| `signal:source` | There is no signal source, or it failed |

These refusals do not count towards a lockout. The agent did not break the
sensor. The readings behind a decision are stored in its audit record.

| Key | Meaning |
|---|---|
| `valid = [lo, hi]` | Raw values outside mean a broken loop. Default for `scale = [4, 20]` is 3.8 to 20.5 mA (NAMUR NE 43), otherwise the ends of the scale |
| `tolerance` | Measuring error in the unit of the quantity. "Closed below 4 bar" with 0.5 proves no more than 4.5 bar |
| `source` | Signals with the same source fail together. Without it, all signals share one. Give different names only to signals that share no PLC, no power supply and no gateway |
| `max_skew_s` | How far a timestamp may lie ahead of our clock (default 0). A value can be that much older than `max_age_s` allows |

A signal at the end of its range proves nothing beyond it: 20 mA means "250
bar or more".

**OPC UA** (extra `opcua`), read by the gateways and the ROS 2 node:

```toml
[opcua]
url = "opc.tcp://192.168.10.5:4840"     # INTERLOCK_OPCUA_URL overrides it
poll_s = 0.2
security = "Basic256Sha256,SignAndEncrypt,cert.pem,key.pem,server.pem"

[opcua.nodes]                            # one node per signal
pt1 = "ns=2;s=HP01.PT1.raw_mA"
ps1 = "ns=2;s=HP01.PS1.below_4bar"
plc_life = "ns=2;s=HP01.life"
```

**Python:**

```python
from agent_interlock import Interlock, Reading

il = Interlock(policy, signals=lambda: {"pt1": Reading(4.2, ts), ...})  # ts: time.monotonic()
```

The function is called while the interlock is locked. It must return what is
there and not wait for a network.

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
interlock faults   policies/robot_cell.toml [-v] [--json] [--markdown FILE]     # see docs/faults.md
interlock permit   list|approve|reject [P-...] --permits FILE [--operator NAME]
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


---
[← README](../README.md)
