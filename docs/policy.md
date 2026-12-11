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


---
[← README](../README.md)
