"""The ROS 2 node against real rclpy: topics, a real action server, E-stop, cancel.

Runs where ROS 2 is sourced (CI: ros:jazzy and ros:lyrical containers);
skipped elsewhere. Needs example_interfaces for the Fibonacci action.
"""

import itertools
import threading
import time

import pytest

rclpy = pytest.importorskip("rclpy")
pytest.importorskip("example_interfaces")

from example_interfaces.action import Fibonacci  # noqa: E402
from geometry_msgs.msg import Twist  # noqa: E402
from rclpy.action import ActionClient, ActionServer, CancelResponse, GoalResponse  # noqa: E402
from rclpy.callback_groups import ReentrantCallbackGroup  # noqa: E402
from rclpy.executors import MultiThreadedExecutor  # noqa: E402
from rclpy.node import Node  # noqa: E402

from agent_interlock import Interlock, Policy  # noqa: E402
from agent_interlock.adapters.ros2 import load_config  # noqa: E402
from agent_interlock.adapters.ros2_node import _wait, build_node  # noqa: E402

POLICY = """
[interlock]
lockout_after = 0

[tools.drive]
class = "actuate"
[tools.drive.params]
linear_x = {{ type = "number", min = -0.2, max = 0.5 }}
angular_z = {{ type = "number", min = -1.0, max = 1.0 }}

[tools.fib]
class = "actuate"
[tools.fib.params]
order = {{ type = "int", min = 1, max = 10 }}

[ros2]
agent = "agent"
node_name = "interlock_{n}"

[[ros2.velocity]]
tool = "drive"
input = "{p}/agent/cmd_vel"
output = "{p}/cmd_vel"
timeout_s = 0.3
stop_hold_s = 0.3

[[ros2.action]]
tool = "fib"
type = "example_interfaces/action/Fibonacci"
input = "{p}/agent/fib"
output = "{p}/fib"
args = {{ order = "order" }}
result_timeout_s = 20
"""

_n = itertools.count()


class Harness(Node):
    """Plays the agent (publisher, action client) and the robot (subscriber, action server)."""

    def __init__(self, n: int, p: str) -> None:
        super().__init__(f"harness_{n}")
        group = ReentrantCallbackGroup()
        self.pub = self.create_publisher(Twist, f"{p}/agent/cmd_vel", 10)
        self.got: list[tuple[float, float]] = []
        self.create_subscription(
            Twist, f"{p}/cmd_vel", lambda m: self.got.append((m.linear.x, m.angular.z)), 10
        )
        self.goals: list[int] = []
        self.slow = False
        self.cancelled = threading.Event()
        self._server = ActionServer(
            self, Fibonacci, f"{p}/fib",
            execute_callback=self.execute,
            goal_callback=lambda _g: GoalResponse.ACCEPT,
            cancel_callback=lambda _h: CancelResponse.ACCEPT,
            callback_group=group,
        )  # fmt: skip
        self.client = ActionClient(self, Fibonacci, f"{p}/agent/fib", callback_group=group)

    def execute(self, handle):
        self.goals.append(handle.request.order)
        end = time.monotonic() + (10 if self.slow else 0)
        while time.monotonic() < end:
            if handle.is_cancel_requested:
                self.cancelled.set()
                handle.canceled()
                return Fibonacci.Result()
            time.sleep(0.02)
        handle.succeed()
        result = Fibonacci.Result()
        result.sequence = [0, 1, 1]
        return result

    def twist(self, x: float, z: float = 0.0) -> None:
        t = Twist()
        t.linear.x, t.angular.z = x, z
        self.pub.publish(t)

    def goal(self, order: int):
        g = Fibonacci.Goal()
        g.order = order
        return _wait(self.client.send_goal_async(g), 5)


def eventually(pred, timeout=5.0, every=None):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if every:
            every()
        if pred():
            return True
        time.sleep(0.05)
    return pred()


@pytest.fixture(scope="module")
def ros():
    rclpy.init()
    yield
    rclpy.shutdown()


@pytest.fixture
def rig(ros, tmp_path):
    n = next(_n)
    p = f"/t{n}"
    path = tmp_path / "policy.toml"
    path.write_text(POLICY.format(n=n, p=p))
    policy = Policy.from_file(path)
    il = Interlock(policy)
    gw = build_node(il, load_config(path, policy))
    h = Harness(n, p)
    ex = MultiThreadedExecutor(num_threads=8)
    ex.add_node(gw)
    ex.add_node(h)
    thread = threading.Thread(target=ex.spin, daemon=True)
    thread.start()
    yield il, h, gw
    ex.shutdown()
    gw.destroy_node()
    h.destroy_node()


def test_velocity_passes_refuses_and_dead_man(rig):
    il, h, _ = rig
    assert eventually(lambda: (0.2, 0.1) in h.got, every=lambda: h.twist(0.2, 0.1))
    n = len(h.got)
    for _ in range(10):  # 2.0 m/s: over the limit
        h.twist(2.0)
        time.sleep(0.02)
    assert eventually(lambda: (0.0, 0.0) in h.got[n:])
    assert all(x <= 0.5 for x, _ in h.got)  # never forwarded, never clamped to 0.5
    rules = [r["rule"] for r in il.audit.records if r["kind"] == "decision"]
    assert rules.count("param:linear_x") == 1  # one episode, one record

    # a fresh value: late copies of (0.2, 0.1) from the first phase must not count
    assert eventually(lambda: (0.25, 0.1) in h.got[n:], every=lambda: h.twist(0.25, 0.1))
    m = len(h.got)
    # agent goes quiet: dead man. Nothing is published from here on, so any
    # zero is the dead man's. Wait for it instead of a fixed sleep: on a busy
    # CI runner executor latency alone can exceed timeout_s.
    assert eventually(lambda: (0.0, 0.0) in h.got[m:], timeout=3.0)
    assert any(r["kind"] == "ros2_stop" for r in il.audit.records)


def test_estop_stops_moving_robot(rig):
    il, h, _ = rig
    assert eventually(lambda: (0.3, 0.0) in h.got, every=lambda: h.twist(0.3))
    n = len(h.got)
    il.estop(source="plc", reason="door open")
    assert eventually(lambda: (0.0, 0.0) in h.got[n:], timeout=1.0)


def test_goal_inside_envelope_runs_outside_never_reaches_robot(rig):
    il, h, _ = rig
    assert h.client.wait_for_server(timeout_sec=5)
    gh = h.goal(5)
    assert gh is not None and gh.accepted
    res = _wait(gh.get_result_async(), 10)
    assert res.status == 4 and list(res.result.sequence) == [0, 1, 1]
    rejected = h.goal(50)
    assert rejected is not None and not rejected.accepted
    assert h.goals == [5]
    assert [r["status"] for r in il.audit.records if r["kind"] == "ros2_result"] == ["succeeded"]


def test_estop_cancels_running_goal_upstream(rig):
    il, h, _ = rig
    assert h.client.wait_for_server(timeout_sec=5)
    h.slow = True
    gh = h.goal(3)
    assert gh.accepted and eventually(lambda: h.goals == [3])
    il.estop(source="plc", reason="light curtain")
    assert h.cancelled.wait(3)
    res = _wait(gh.get_result_async(), 5)
    assert res.status == 6  # aborted towards the agent: it did not ask to stop
    assert any("light curtain" in r.get("by", "") for r in il.audit.records)


def test_agent_cancel_always_goes_through(rig):
    il, h, _ = rig
    assert h.client.wait_for_server(timeout_sec=5)
    h.slow = True
    gh = h.goal(3)
    assert gh.accepted and eventually(lambda: h.goals == [3])
    _wait(gh.cancel_goal_async(), 5)
    assert h.cancelled.wait(3)
    res = _wait(gh.get_result_async(), 5)
    assert res.status == 5  # canceled, as the agent asked
    assert any(r.get("by") == "agent" for r in il.audit.records if r["kind"] == "ros2_cancel")
