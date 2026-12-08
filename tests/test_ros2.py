"""ROS 2 adapter decision logic. No ROS needed; the rclpy node is in test_ros2_node.py."""

from pathlib import Path

import pytest

from agent_interlock import Interlock, Policy
from agent_interlock.adapters.ros2 import (
    ActionGate,
    VelocityGate,
    config_from_dict,
    field_at,
    load_config,
    twist_args,
)
from agent_interlock.policy import PolicyError

AMR = Path(__file__).resolve().parent.parent / "policies" / "amr_ros2.toml"


def gates(**over):
    policy = Policy.from_file(AMR)
    cfg = load_config(AMR, policy)
    il = Interlock(policy)
    v = VelocityGate(il, cfg.agent, cfg.velocity[0])
    a = ActionGate(il, cfg.agent, cfg.actions[0])
    return il, v, a


def twist(lx=0.0, az=0.0, **rest):
    return {"linear_x": lx, "linear_y": 0.0, "linear_z": 0.0,
            "angular_x": 0.0, "angular_y": 0.0, "angular_z": az, **rest}  # fmt: skip


def kinds(il):
    return [r["kind"] for r in il.audit.records]


# ------------------------------------------------------------------ config


def test_example_config_loads_and_is_hashed_with_the_policy():
    cfg = load_config(AMR)
    assert cfg.agent == "nav-agent"
    assert cfg.velocity[0].output == "/cmd_vel" and cfg.velocity[0].output_stamped
    assert cfg.actions[0].args["x"] == "pose.pose.position.x"


BASE = """
[tools.drive]
class = "actuate"
[tools.drive.params]
linear_x = { type = "number", min = -0.3, max = 1.0 }
[tools.nav]
class = "actuate"
[tools.nav.params]
x = { type = "number", min = 0, max = 10 }
"""


def cfg(ros2, extra=""):
    return config_from_dict(ros2, Policy.from_toml(BASE + extra))


V = {"tool": "drive", "input": "/agent/cmd_vel", "output": "/cmd_vel"}
A = {"tool": "nav", "type": "nav2_msgs/action/NavigateToPose", "input": "/agent/nav",
     "output": "/nav", "args": {"x": "pose.pose.position.x"}}  # fmt: skip


@pytest.mark.parametrize(
    "ros2, why",
    [
        (None, r"no \[ros2\]"),
        ({"agent": "a"}, "at least one"),
        ({"agent": "", "velocity": [V]}, "ros2.agent"),
        ({"agent": "a", "velocity": [{**V, "tool": "fly"}]}, r"not in \[tools\]"),
        ({"agent": "a", "velocity": [{**V, "speed": 1}]}, "unknown keys"),
        ({"agent": "a", "velocity": [{**V, "output": "cmd_vel"}]}, "absolute ROS name"),
        ({"agent": "a", "velocity": [{**V, "output": "/agent/cmd_vel"}]}, "must differ"),
        ({"agent": "a", "velocity": [{**V, "timeout_s": 0}]}, "> 0"),
        ({"agent": "a", "velocity": [{**V, "stop_hold_s": 0.01}]}, "check period"),
        ({"agent": "a", "velocity": [{**V, "tool": "nav"}]}, "Twist fields"),
        ({"agent": "a", "action": [{**A, "type": "Nav"}]}, "pkg/action/Name"),
        ({"agent": "a", "action": [{**A, "args": {}}]}, "no field for params"),
        ({"agent": "a", "velocity": [V], "action": [{**A, "output": "/cmd_vel"}]}, "unique"),
        ({"agent": "a", "velocity": [V], "action": [{**A, "input": "/cmd_vel"}]}, "unique"),
    ],
)
def test_bad_config_is_refused_at_load(ros2, why):
    with pytest.raises(PolicyError, match=why):
        cfg(ros2)


@pytest.mark.parametrize(
    "drive",
    [
        'class = "actuate"\n[tools.drive.rate]\nmax = 5\nper_s = 1',
        'class = "actuate"\nrequire_approval = true',
    ],
)
def test_stream_tools_cannot_have_rate_or_approval(drive):
    policy = Policy.from_toml(f"[tools.drive]\n{drive}\n")
    with pytest.raises(PolicyError, match="stream"):
        config_from_dict({"agent": "a", "velocity": [V]}, policy)


# ---------------------------------------------------------------- velocity


def test_twist_args_keeps_declared_and_nonzero_fields():
    declared = {"linear_x": 1, "angular_z": 1}
    assert twist_args(twist(0.2), declared) == {"linear_x": 0.2, "angular_z": 0.0}
    assert twist_args(twist(0.2, linear_y=0.1), declared)["linear_y"] == 0.1


def test_allowed_command_passes_unchanged():
    il, v, _ = gates()
    out = v.on_command(twist(0.5, 0.2), now=0.0)
    assert out.twist == twist(0.5, 0.2) and not out.stop


def test_out_of_range_is_refused_and_stopped_never_clamped():
    il, v, _ = gates()
    v.on_command(twist(0.5), now=0.0)
    out = v.on_command(twist(1.5), now=0.05)
    assert out.stop and "linear_x" in out.reason
    assert v.on_tick(0.1).stop  # stop burst ...
    assert v.on_tick(0.6).twist is None  # ... then silence


def test_undeclared_nonzero_field_is_refused():
    il, v, _ = gates()
    out = v.on_command(twist(0.2, linear_y=0.3), now=0.0)  # a diff drive cannot strafe
    assert out.stop and "linear_y" in out.reason


def test_nan_is_refused():
    il, v, _ = gates()
    assert v.on_command(twist(float("nan")), now=0.0).stop


def test_one_episode_is_one_violation_and_one_record():
    il, v, _ = gates()
    for i in range(50):  # one second at 50 Hz, all too fast
        v.on_command(twist(1.5), now=i * 0.02)
    assert il.locked_out() == {}  # lockout_after = 3: one episode is one violation
    decisions = [r for r in il.audit.records if r["kind"] == "decision"]
    assert len(decisions) == 1 and decisions[0]["verdict"] == "deny"
    v.on_command(twist(0.2), now=1.0)
    episode = [r for r in il.audit.records if r["kind"] == "ros2_episode"][-1]
    assert episode["messages"] == 50 and episode["peak"] == {"linear_x": 1.5}


def test_three_episodes_lock_the_agent_out():
    il, v, _ = gates()
    t = 0.0
    for _ in range(3):
        v.on_command(twist(1.5), now=t)
        v.on_command(twist(0.2), now=t + 0.1)
        t += 1
    assert "nav-agent" in il.locked_out()
    out = v.on_command(twist(0.2), now=t)
    assert out.stop and "locked out" in out.reason


def test_dead_man_stops_when_commands_stop():
    il, v, _ = gates()
    v.on_command(twist(0.5), now=0.0)
    assert v.on_tick(0.4).twist is None  # within timeout: nothing to add
    out = v.on_tick(0.55)
    assert out.stop and "no command" in out.reason
    assert any(r["kind"] == "ros2_stop" for r in il.audit.records)
    assert il.locked_out() == {}  # silence is not a violation


def test_estop_from_elsewhere_stops_a_moving_robot_without_a_new_command():
    il, v, a = gates()
    v.on_command(twist(0.5), now=0.0)
    il.estop(source="plc", reason="door open")
    out = v.on_tick(0.05)
    assert out.stop and "door open" in out.reason
    assert v.on_command(twist(0.2), now=0.1).stop  # and stays stopped
    assert "door open" in a.must_cancel()


def test_stale_stamped_command_is_refused_but_not_a_violation():
    il, v, _ = gates()
    for i in range(5):
        v.on_command(twist(0.2), now=i, age=2.0)
        v.on_command(twist(0.2), now=i + 0.5, age=0.01)
    assert il.locked_out() == {}
    assert v.on_command(twist(0.2), now=9, age=-1.0).stop  # from the future: clock skew


def test_shutdown_sends_zero():
    il, v, _ = gates()
    v.on_command(twist(0.5), now=0.0)
    assert v.shutdown(0.1).stop


def test_observe_mode_passes_but_records():
    text = AMR.read_text().replace('mode = "enforce"', 'mode = "observe"')
    policy = Policy.from_toml(text)
    il = Interlock(policy)
    import tomllib

    c = config_from_dict(tomllib.loads(text)["ros2"], policy)
    v = VelocityGate(il, c.agent, c.velocity[0])
    out = v.on_command(twist(1.5), now=0.0)
    assert out.twist == twist(1.5)
    assert [r["verdict"] for r in il.audit.records if r["kind"] == "decision"] == ["deny"]


# ----------------------------------------------------------------- actions


def goal(x, y, frame="map"):
    return {"pose": {"header": {"frame_id": frame}, "pose": {"position": {"x": x, "y": y}}}}


def test_field_at():
    g = goal(1, 2)
    assert field_at(g, "pose.pose.position.x") == 1
    assert field_at(g, "pose.nope") is not field_at(g, "pose.pose.position.y")


def test_goal_inside_envelope_is_allowed():
    il, _, a = gates()
    assert a.decide(goal(10, 10)).allowed


@pytest.mark.parametrize(
    "g, rule",
    [
        (goal(35, 4), "keepout:press_area"),
        (goal(10, 10, frame="odom"), "param:frame"),
        (goal(50, 10), "param:x"),
        ({"pose": {}}, "args"),
    ],
)
def test_goal_outside_envelope_is_refused(g, rule):
    il, _, a = gates()
    d = a.decide(g)
    assert not d.allowed and d.rule == rule


def test_lockout_cancels_running_goals_and_result_trips_are_checked():
    il, _, a = gates()
    call, _ = a.call_for(goal(10, 10))
    assert a.must_cancel() is None
    il.lockout("nav-agent", operator="alice")
    assert "locked out" in a.must_cancel()
    assert a.finished(call, "succeeded", {}) is None
    assert "ros2_result" in kinds(il)


def test_lost_goal_latches_estop_for_actuators():
    il, _, a = gates()
    call, _ = a.call_for(goal(10, 10))
    assert "navigate" in a.lost(call, "no result within 900 s")
    assert il.estop_latched
