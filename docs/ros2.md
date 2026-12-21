# ROS 2: velocity and action goals (Jazzy, Lyrical)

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
| Robot refuses a cancel or does not answer it | Fault as above; the cancel is repeated every second while the goal runs |
| Robot accepts a goal only after `server_timeout_s` | Fault, and the goal is cancelled as soon as it is accepted |
| Interlock shuts down (Ctrl-C, SIGTERM) | Zero velocity, running goals cancelled. Not after `kill -9` or a power cut: the drive needs its own command timeout. |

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

Right after start-up, ROS 2 may already show the agent the action server while
the interlock has not discovered the agent yet. The answer to a goal sent in
that moment is lost, although the goal can be running. An agent that gets no
answer must ask for the state or cancel, not send the goal again.

---
[← README](../README.md)
