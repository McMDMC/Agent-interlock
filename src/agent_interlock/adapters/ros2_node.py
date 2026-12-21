"""ROS 2 node: puts the interlock between an agent and the robot's topics and actions.

    interlock ros2 --policy cell.toml --state latch.json --audit audit.jsonl

Needs rclpy (ROS 2 Jazzy or newer, sourced environment). The decisions are
made in ``ros2.py``; this module only moves messages.

Velocity: subscribes ``input`` (depth 1, reliable: only the newest command
counts, nothing queues up), publishes allowed commands on ``output``, a stop
burst (zero velocity for ``stop_hold_s``) when it refuses, times out or a
latch trips, and zero on shutdown.

Actions: an action server on ``input`` that forwards accepted goals to the
real server on ``output`` and relays feedback and result. Cancels are always
accepted and forwarded. A latched E-stop or lockout cancels running goals
upstream. A goal that went out and gets no result within
``result_timeout_s``, or whose server disappears, is a fault (E-stop for
classes in ``estop_on_fault``). So is a cancel the robot refuses or does not
answer; it is repeated every second while the goal runs. A goal the robot
accepts only after ``server_timeout_s`` is cancelled as soon as it does. On
shutdown, running goals are cancelled.

Signals: rclpy's own SIGINT/SIGTERM handlers close the ROS context before
any Python code runs, and nothing can be published after that: no zero
velocity, no cancel. ``run()`` therefore installs its own and closes the
context last.

The agent must not be able to reach ``output`` directly. Enforce that with
SROS2 access control (the agent's enclave may publish ``input`` topics
only), not by convention.
"""

from __future__ import annotations

import threading
import time
from typing import Any

from ..engine import Interlock
from .ros2 import ActionGate, Out, Ros2Config, VelocityGate

_CANCEL_TERMINATED = 3  # action_msgs/srv/CancelGoal: the goal had already ended
_CANCEL_RETRY_S = 1.0
_STATUS = {4: "succeeded", 5: "canceled", 6: "aborted"}  # action_msgs/msg/GoalStatus


def _wait(future: Any, timeout: float) -> Any:
    done = threading.Event()
    future.add_done_callback(lambda _: done.set())
    return future.result() if done.wait(timeout) else None


def build_node(il: Interlock, cfg: Ros2Config) -> Any:
    """Create the node. rclpy must be initialised. Spin it with a MultiThreadedExecutor."""
    from geometry_msgs.msg import Twist, TwistStamped
    from rclpy.action import ActionClient, ActionServer, CancelResponse, GoalResponse
    from rclpy.callback_groups import MutuallyExclusiveCallbackGroup, ReentrantCallbackGroup
    from rclpy.node import Node
    from rclpy.qos import HistoryPolicy, QoSProfile, ReliabilityPolicy
    from rclpy.time import Time
    from rosidl_runtime_py.convert import message_to_ordereddict
    from rosidl_runtime_py.utilities import get_action

    newest_only = QoSProfile(
        depth=1, history=HistoryPolicy.KEEP_LAST, reliability=ReliabilityPolicy.RELIABLE
    )

    def fields_of(t: Any) -> dict[str, float]:
        return {
            "linear_x": t.linear.x, "linear_y": t.linear.y, "linear_z": t.linear.z,
            "angular_x": t.angular.x, "angular_y": t.angular.y, "angular_z": t.angular.z,
        }  # fmt: skip

    def twist_of(f: dict[str, float]) -> Any:
        t = Twist()
        t.linear.x, t.linear.y, t.linear.z = f["linear_x"], f["linear_y"], f["linear_z"]
        t.angular.x, t.angular.y, t.angular.z = f["angular_x"], f["angular_y"], f["angular_z"]
        return t

    class InterlockNode(Node):
        def __init__(self) -> None:
            super().__init__(cfg.node_name)
            self._publish_fns: list[tuple[VelocityGate, Any]] = []
            # upstream goal handles still running, by id() (ClientGoalHandle is not hashable)
            self._active: dict[int, Any] = {}
            self._active_lock = threading.Lock()
            for route in cfg.velocity:
                self._add_velocity(route)
            for route in cfg.actions:
                self._add_action(route)

        # ---------------------------------------------------------- velocity

        def _add_velocity(self, route: Any) -> None:
            gate = VelocityGate(il, cfg.agent, route)
            group = MutuallyExclusiveCallbackGroup()  # one gate, one thread at a time
            out_type = TwistStamped if route.output_stamped else Twist
            pub = self.create_publisher(out_type, route.output, newest_only)

            def publish(out: Out) -> None:
                if out.twist is None:
                    return
                t = twist_of(out.twist)
                if route.output_stamped:
                    msg = TwistStamped()
                    msg.header.stamp = self.get_clock().now().to_msg()
                    msg.header.frame_id = route.frame_id
                    msg.twist = t
                    pub.publish(msg)
                else:
                    pub.publish(t)

            def on_msg(msg: Any) -> None:
                if route.stamped:
                    age = (self.get_clock().now() - Time.from_msg(msg.header.stamp)).nanoseconds
                    publish(gate.on_command(fields_of(msg.twist), time.monotonic(), age / 1e9))
                else:
                    publish(gate.on_command(fields_of(msg), time.monotonic()))

            in_type = TwistStamped if route.stamped else Twist
            self.create_subscription(
                in_type, route.input, on_msg, newest_only, callback_group=group
            )
            self.create_timer(
                1.0 / route.check_hz,
                lambda: publish(gate.on_tick(time.monotonic())),
                callback_group=group,
            )
            self._publish_fns.append((gate, publish))

        # ----------------------------------------------------------- actions

        def _add_action(self, route: Any) -> None:
            atype = get_action(route.type)
            gate = ActionGate(il, cfg.agent, route)
            group = ReentrantCallbackGroup()
            client = ActionClient(self, atype, route.output, callback_group=group)

            def on_goal(goal: Any) -> Any:
                if not client.server_is_ready():
                    il.audit.event(
                        "ros2_upstream_unavailable", agent=cfg.agent, tool=route.tool,
                        server=route.output,
                    )  # fmt: skip
                    return GoalResponse.REJECT
                d = gate.decide(message_to_ordereddict(goal))
                return GoalResponse.ACCEPT if d.allowed else GoalResponse.REJECT

            def on_cancel(_handle: Any) -> Any:
                return CancelResponse.ACCEPT  # stopping is never gated

            def execute(handle: Any) -> Any:
                call, _ = gate.call_for(message_to_ordereddict(handle.request))
                if gate.must_cancel() is not None:  # latched between accept and execute
                    handle.abort()
                    return atype.Result()

                def relay(fb: Any) -> None:
                    handle.publish_feedback(fb.feedback)

                sent = client.send_goal_async(handle.request, feedback_callback=relay)
                upstream = _wait(sent, route.server_timeout_s)
                if upstream is None:  # the request may have arrived: state unknown
                    sent.add_done_callback(lambda f: self._cancel_late(f, route))
                    gate.lost(call, f"no answer to the goal request in {route.server_timeout_s} s")
                    handle.abort()
                    return atype.Result()
                if not upstream.accepted:
                    gate.finished(call, "rejected_upstream", {})
                    handle.abort()
                    return atype.Result()
                with self._active_lock:
                    self._active[id(upstream)] = upstream
                try:
                    return self._follow(gate, call, client, handle, upstream, atype, route)
                except Exception as e:  # noqa: BLE001 - the goal is out there: stop it
                    upstream.cancel_goal_async()
                    gate.lost(call, f"interlock error while following the goal: {e!r}"[:300])
                    if handle.is_active:
                        handle.abort()
                    return atype.Result()
                finally:
                    with self._active_lock:
                        self._active.pop(id(upstream), None)

            ActionServer(
                self,
                atype,
                route.input,
                execute_callback=execute,
                goal_callback=on_goal,
                cancel_callback=on_cancel,
                callback_group=group,
            )

        def _cancel_late(self, sent: Any, route: Any) -> None:
            """The robot accepted a goal we had already given up on: nobody follows it. Stop it."""
            late = None if sent.exception() else sent.result()
            if late is not None and late.accepted:
                il.audit.event(
                    "ros2_cancel", agent=cfg.agent, tool=route.tool, by="accepted too late"
                )
                late.cancel_goal_async()

        def _follow(self, gate, call, client, handle, upstream, atype, route) -> Any:  # noqa: ANN001
            result_future = upstream.get_result_async()
            deadline = time.monotonic() + route.result_timeout_s
            server_gone_since: float | None = None
            cancel: Any = None  # the cancel request under way
            asked = next_ask = 0.0  # when it was sent, when to repeat it
            refused = False
            while not result_future.done():
                now = time.monotonic()
                why = None
                if cancel is None and now >= next_ask:
                    if handle.is_cancel_requested:
                        why = "agent"
                    elif (latch := gate.must_cancel()) is not None:
                        why = latch
                if why is not None:
                    if next_ask == 0.0:  # one record, not one per repeat
                        gate.cancel_requested(call, by=why)
                    cancel, asked = upstream.cancel_goal_async(), now
                    next_ask = now + _CANCEL_RETRY_S
                problem = None
                if cancel is not None and cancel.done():
                    answer = None if cancel.exception() else cancel.result()
                    if answer is None or not (
                        answer.goals_canceling or answer.return_code == _CANCEL_TERMINATED
                    ):
                        problem, cancel = "robot refused to cancel the goal", None
                elif cancel is not None and now - asked > route.server_timeout_s:
                    problem, cancel = "robot did not answer the cancel request", None
                if problem is not None and not refused and not result_future.done():
                    refused = True
                    gate.lost(call, problem)  # it was told to stop and moves on
                if client.server_is_ready():
                    server_gone_since = None
                elif server_gone_since is None:
                    server_gone_since = now
                lost = None
                if now > deadline:
                    lost = f"no result within {route.result_timeout_s} s"
                elif (
                    server_gone_since is not None
                    and now - server_gone_since > route.server_timeout_s
                ):
                    lost = "action server disappeared while the goal was running"
                if lost is not None:
                    upstream.cancel_goal_async()
                    gate.lost(call, lost)
                    handle.abort()
                    return atype.Result()
                time.sleep(0.02)
            res = result_future.result()
            gate.finished(
                call, _STATUS.get(res.status, f"status {res.status}"),
                message_to_ordereddict(res.result),
            )  # fmt: skip
            if res.status == 4:
                handle.succeed()
            elif res.status == 5 and handle.is_cancel_requested:
                handle.canceled()
            else:
                handle.abort()
            return res.result

        # ---------------------------------------------------------- shutdown

        def stop_everything(self) -> None:
            """Zero on every velocity output, cancel every running goal upstream."""
            now = time.monotonic()
            for gate, publish in self._publish_fns:
                out = gate.shutdown(now)
                for _ in range(3):
                    publish(out)
            with self._active_lock:
                handles = list(self._active.values())
            for h in handles:
                h.cancel_goal_async()

    return InterlockNode()


def run(il: Interlock, cfg: Ros2Config, ros_args: list[str] | None = None) -> None:
    import signal

    import rclpy
    from rclpy.executors import ExternalShutdownException, MultiThreadedExecutor
    from rclpy.signals import SignalHandlerOptions

    stop = threading.Event()

    def on_signal(signum: int, _frame: Any) -> None:
        if stop.is_set():  # second Ctrl-C: do not make anyone wait
            raise KeyboardInterrupt
        stop.set()

    # See the module docstring: with rclpy's handlers the stop would never leave.
    rclpy.init(
        args=["interlock", *(ros_args or [])], signal_handler_options=SignalHandlerOptions.NO
    )
    for s in (signal.SIGINT, signal.SIGTERM):
        signal.signal(s, on_signal)
    node = build_node(il, cfg)
    executor = MultiThreadedExecutor(num_threads=max(4, 2 * len(cfg.actions) + 2))
    executor.add_node(node)
    try:
        while rclpy.ok() and not stop.is_set():
            executor.spin_once(timeout_sec=0.1)  # bounded, so a signal is seen without traffic
    except (KeyboardInterrupt, ExternalShutdownException):
        pass
    finally:
        try:
            node.stop_everything()
            # let the cancels and the stop burst leave before the context goes away
            end = time.monotonic() + 0.3
            while time.monotonic() < end and rclpy.ok():
                executor.spin_once(timeout_sec=0.05)
        finally:
            node.destroy_node()
            if rclpy.ok():
                rclpy.shutdown()
