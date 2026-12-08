"""ROS 2: gate velocity commands and action goals. Decision logic, no rclpy.

The node that wires this into a ROS graph is ``ros2_node.py``; it imports
rclpy and only runs where ROS 2 is installed. Everything that decides is
here, so it can be tested without ROS.

Design rules, from how a machine builder would wire a drive enable:

* **Stopping is never gated.** Cancelling a goal always goes through. A
  latched E-stop or lockout actively cancels running goals and sends a
  stop burst on the velocity output; it does not just wait for the next
  command to be refused.
* **No silent correction.** An out-of-range command is refused and the
  drive is stopped. It is never clamped into range: the agent must see
  that it asked for something it may not have.
* **Dead man.** Velocity is only passed while commands keep arriving.
  No input for ``timeout_s`` stops the drive. Stamped commands older than
  ``max_age_s`` are refused (a queued command is a stale command).
* **Fail closed at start-up.** An unknown tool, a field path that does not
  exist in the goal, a velocity rule with a rate limit or approval: refused
  when the config is loaded, not at runtime.
* **One record per episode.** ``cmd_vel`` runs at 20-50 Hz. The audit log
  gets each change of state (passing, refused for which rule, timed out),
  with how many messages and how long the previous state lasted, and the
  peak value of each field. One out-of-range episode is one violation.

None of this is a safety function. Speed and separation monitoring, safe
zones and the stop category belong to the safety-rated controller and the
safety laser scanners (ISO 3691-4, ISO 10218-2). This layer keeps the
agent's commands inside the envelope the machine was assessed for.
"""

from __future__ import annotations

import math
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..decision import Decision, ToolCall, Verdict
from ..engine import Interlock
from ..policy import Policy, PolicyError

TWIST_FIELDS = (
    "linear_x", "linear_y", "linear_z", "angular_x", "angular_y", "angular_z",
)  # fmt: skip


# ------------------------------------------------------------------ config


@dataclass(frozen=True, slots=True)
class VelocityRoute:
    tool: str
    input: str
    output: str
    stamped: bool = False  # geometry_msgs/msg/TwistStamped on the input
    output_stamped: bool = False  # ... on the output (ros2_control expects stamped)
    frame_id: str = ""  # header.frame_id for a stamped output built from a Twist
    timeout_s: float = 0.5  # dead man: no input for this long -> stop
    max_age_s: float = 0.25  # stamped input older than this -> refused
    stop_hold_s: float = 0.5  # stop burst: publish zero this long after a stop
    check_hz: float = 20.0  # watchdog and latch check rate


@dataclass(frozen=True, slots=True)
class ActionRoute:
    tool: str
    type: str  # e.g. nav2_msgs/action/NavigateToPose
    input: str  # the agent sends goals here
    output: str  # the real action server
    args: dict[str, str] = field(default_factory=dict)  # policy param -> goal field path
    server_timeout_s: float = 2.0  # upstream must be there when the goal arrives
    result_timeout_s: float = 600.0  # no result in time: cancel, fault


@dataclass(frozen=True, slots=True)
class Ros2Config:
    agent: str
    velocity: tuple[VelocityRoute, ...] = ()
    actions: tuple[ActionRoute, ...] = ()
    node_name: str = "agent_interlock"


def _num(where: str, v: Any, positive: bool = True) -> float:
    if isinstance(v, bool) or not isinstance(v, int | float) or not math.isfinite(v):
        raise PolicyError(f"{where} must be a number")
    if positive and v <= 0:
        raise PolicyError(f"{where} must be > 0")
    return float(v)


def _name(where: str, v: Any) -> str:
    if not isinstance(v, str) or not v.startswith("/") or v.rstrip("/") != v or " " in v:
        raise PolicyError(f"{where} must be an absolute ROS name like /cmd_vel")
    return v


_V_KEYS = {
    "tool", "input", "output", "stamped", "output_stamped", "frame_id",
    "timeout_s", "max_age_s", "stop_hold_s", "check_hz",
}  # fmt: skip
_A_KEYS = {"tool", "type", "input", "output", "args", "server_timeout_s", "result_timeout_s"}


def _velocity(i: int, spec: Any, policy: Policy) -> VelocityRoute:
    where = f"ros2.velocity[{i}]"
    if not isinstance(spec, dict):
        raise PolicyError(f"{where} must be a table")
    if extra := set(spec) - _V_KEYS:
        raise PolicyError(f"{where}: unknown keys {sorted(extra)}")
    tool = spec.get("tool")
    rule = policy.tools.get(tool) if isinstance(tool, str) else None
    if rule is None:
        raise PolicyError(f"{where}.tool {tool!r} is not in [tools]")
    if bad := set(rule.params) - set(TWIST_FIELDS):
        raise PolicyError(f"{where}: tools.{tool} params must be Twist fields, not {sorted(bad)}")
    if rule.rate is not None or rule.require_approval or rule.path is not None:
        raise PolicyError(
            f"{where}: tools.{tool} is a stream; rate, require_approval and path do not apply"
        )
    for b in ("stamped", "output_stamped"):
        if not isinstance(spec.get(b, False), bool):
            raise PolicyError(f"{where}.{b} must be true or false")
    if not isinstance(spec.get("frame_id", ""), str):
        raise PolicyError(f"{where}.frame_id must be a string")
    r = VelocityRoute(
        tool=tool,
        input=_name(f"{where}.input", spec.get("input")),
        output=_name(f"{where}.output", spec.get("output")),
        stamped=spec.get("stamped", False),
        output_stamped=spec.get("output_stamped", False),
        frame_id=spec.get("frame_id", ""),
        **{
            k: _num(f"{where}.{k}", spec[k])
            for k in ("timeout_s", "max_age_s", "stop_hold_s", "check_hz")
            if k in spec
        },
    )
    if r.input == r.output:
        raise PolicyError(f"{where}: input and output must differ")
    if r.stop_hold_s < 1.0 / r.check_hz:
        raise PolicyError(f"{where}: stop_hold_s must cover at least one check period")
    return r


def _action(i: int, spec: Any, policy: Policy) -> ActionRoute:
    where = f"ros2.action[{i}]"
    if not isinstance(spec, dict):
        raise PolicyError(f"{where} must be a table")
    if extra := set(spec) - _A_KEYS:
        raise PolicyError(f"{where}: unknown keys {sorted(extra)}")
    tool = spec.get("tool")
    rule = policy.tools.get(tool) if isinstance(tool, str) else None
    if rule is None:
        raise PolicyError(f"{where}.tool {tool!r} is not in [tools]")
    type_ = spec.get("type")
    if not isinstance(type_, str) or type_.count("/") != 2 or "/action/" not in type_:
        raise PolicyError(f"{where}.type must look like pkg/action/Name")
    args = spec.get("args", {})
    if not isinstance(args, dict) or not all(
        isinstance(k, str) and isinstance(v, str) and v for k, v in args.items()
    ):
        raise PolicyError(f"{where}.args must map param names to goal field paths")
    if missing := set(rule.params) - set(args):
        # A declared param with no source would be "missing" on every goal.
        raise PolicyError(f"{where}.args has no field for params {sorted(missing)}")
    r = ActionRoute(
        tool=tool,
        type=type_,
        input=_name(f"{where}.input", spec.get("input")),
        output=_name(f"{where}.output", spec.get("output")),
        args=dict(args),
        **{
            k: _num(f"{where}.{k}", spec[k])
            for k in ("server_timeout_s", "result_timeout_s")
            if k in spec
        },
    )
    if r.input == r.output:
        raise PolicyError(f"{where}: input and output must differ")
    return r


def load_config(policy_path: str | Path, policy: Policy | None = None) -> Ros2Config:
    """Read ``[ros2]`` from the policy file, so the routing is covered by the policy hash."""
    text = Path(policy_path).read_text(encoding="utf-8")
    policy = policy or Policy.from_toml(text)
    return config_from_dict(tomllib.loads(text).get("ros2"), policy)


def config_from_dict(data: Any, policy: Policy) -> Ros2Config:
    if not isinstance(data, dict):
        raise PolicyError("policy has no [ros2] table")
    if extra := set(data) - {"agent", "node_name", "velocity", "action"}:
        raise PolicyError(f"ros2: unknown keys {sorted(extra)}")
    agent = data.get("agent")
    if not isinstance(agent, str) or not agent:
        raise PolicyError("ros2.agent must name the agent identity used in the policy")
    node_name = data.get("node_name", "agent_interlock")
    if not isinstance(node_name, str) or not node_name.isidentifier():
        raise PolicyError("ros2.node_name must be a valid node name")
    vel = data.get("velocity", [])
    act = data.get("action", [])
    if not isinstance(vel, list) or not isinstance(act, list):
        raise PolicyError("ros2.velocity and ros2.action must be arrays of tables")
    cfg = Ros2Config(
        agent=agent,
        velocity=tuple(_velocity(i, v, policy) for i, v in enumerate(vel)),
        actions=tuple(_action(i, a, policy) for i, a in enumerate(act)),
        node_name=node_name,
    )
    if not cfg.velocity and not cfg.actions:
        raise PolicyError("ros2 needs at least one [[ros2.velocity]] or [[ros2.action]]")
    outputs = [r.output for r in (*cfg.velocity, *cfg.actions)]
    inputs = [r.input for r in (*cfg.velocity, *cfg.actions)]
    if len(set(outputs)) != len(outputs) or set(inputs) & set(outputs):
        raise PolicyError("ros2: every output must be unique and no input may be an output")
    return cfg


# ---------------------------------------------------------------- velocity


@dataclass(frozen=True, slots=True)
class Out:
    """What the node publishes now. ``twist`` None means publish nothing."""

    twist: dict[str, float] | None
    reason: str = ""

    @property
    def stop(self) -> bool:
        return self.twist is not None and not any(self.twist.values())


ZERO = {f: 0.0 for f in TWIST_FIELDS}
_SILENT = Out(None)


def twist_args(fields: Mapping[str, float], declared: Any) -> dict[str, float]:
    """Declared fields always; any other field only if non-zero (strict policy then refuses it)."""
    return {f: float(v) for f, v in fields.items() if f in declared or v != 0.0}


class VelocityGate:
    """One velocity route. Call ``on_command`` per message and ``on_tick`` at ``check_hz``.

    Not thread-safe: the node calls both from one executor thread.
    """

    def __init__(self, interlock: Interlock, agent: str, route: VelocityRoute) -> None:
        self.il = interlock
        self.agent = agent
        self.route = route
        self._state: tuple[str, str] = ("idle", "")  # (verdict or idle/timeout/stale, rule)
        self._since = 0.0
        self._count = 0
        self._peak: dict[str, float] = {}
        self._last_input: float | None = None
        self._passing = False  # the last command was forwarded
        self._stop_until = float("-inf")

    # ---- state bookkeeping

    def _enter(self, state: tuple[str, str], now: float, d: Decision | None, **extra: Any) -> bool:
        """Switch state; write the previous episode's summary and this one's first decision."""
        if state == self._state:
            return False
        if self._count:
            self.il.audit.event(
                "ros2_episode",
                agent=self.agent,
                tool=self.route.tool,
                state=self._state[0],
                rule=self._state[1],
                messages=self._count,
                seconds=round(now - self._since, 3),
                peak={k: round(v, 4) for k, v in self._peak.items()},
            )
        self._state, self._since, self._count, self._peak = state, now, 0, {}
        if d is not None:
            self.il.record(d, violation=extra.pop("violation", True))
        elif extra:
            self.il.audit.event("ros2_stop", agent=self.agent, tool=self.route.tool, **extra)
        return True

    def _count_msg(self, fields: Mapping[str, float]) -> None:
        self._count += 1
        for k, v in fields.items():
            if v != 0.0:
                self._peak[k] = max(self._peak.get(k, 0.0), abs(v))

    def _stop(self, now: float, reason: str) -> Out:
        self._passing = False
        self._stop_until = now + self.route.stop_hold_s
        return Out(dict(ZERO), reason)

    # ---- inputs

    def on_command(self, fields: Mapping[str, float], now: float, age: float | None = None) -> Out:
        """A velocity command from the agent. ``age`` (s) only for stamped input."""
        self._last_input = now
        call = ToolCall(self.agent, self.route.tool, twist_args(fields, self._declared()))
        if age is not None and not (-self.route.max_age_s <= age <= self.route.max_age_s):
            reason = f"command {age:.3f} s old, limit {self.route.max_age_s} s"
            d = Decision(Verdict.DENY, reason, call, rule="stale")
            self._enter(("deny", "stale"), now, d, violation=False)  # the network's fault
            self._count_msg(call.args)
            return self._stop(now, reason)
        d = self.il.check(call, record=False)
        state = (d.verdict.value, d.rule)
        self._enter(state, now, d)
        self._count_msg(call.args)
        if d.verdict is Verdict.HOLD:
            return self._stop(now, "a stream cannot wait for approval")
        if d.allowed:
            self._passing = True
            self._stop_until = float("-inf")
            return Out({k: float(fields.get(k, 0.0)) for k in TWIST_FIELDS}, "ok")
        return self._stop(now, d.reason)

    def on_tick(self, now: float) -> Out:
        """Dead man, latched stops, and the stop burst. Call at ``check_hz``."""
        if self._passing:
            if (latch := latched(self.il, self.agent, self.route.tool)) is not None:
                rule, why = latch
                self._enter(("lockout", rule), now, None, reason=why)
                return self._stop(now, why)
            if self._last_input is not None and now - self._last_input > self.route.timeout_s:
                why = f"no command for {self.route.timeout_s} s"
                self._enter(("timeout", ""), now, None, reason=why)
                return self._stop(now, why)
        if now < self._stop_until:
            return Out(dict(ZERO), "stop burst")
        return _SILENT

    def shutdown(self, now: float) -> Out:
        self._enter(("idle", ""), now, None, reason="interlock shutting down")
        return Out(dict(ZERO), "shutdown")

    def _declared(self) -> Any:
        rule = self.il.policy.tools.get(self.route.tool)
        return rule.params if rule else {}


def latched(il: Interlock, agent: str, tool: str) -> tuple[str, str] | None:
    """(rule, reason) if a latch blocks ``tool`` for ``agent`` right now. Same rules as check()."""
    if (why := il.locked_out().get(agent)) is not None:
        return "lockout", f"agent locked out: {why}"
    rule = il.policy.tools.get(tool)
    if rule is not None and rule.tool_class in il.policy.estop_blocks:
        if (why := il.estop_reason) is not None:
            return "estop", f"E-stop latched: {why}"
    return None


# ------------------------------------------------------------------ actions


_MISSING = object()


def field_at(msg: Mapping[str, Any], path: str) -> Any:
    node: Any = msg
    for key in path.split("."):
        if not isinstance(node, Mapping) or key not in node:
            return _MISSING
        node = node[key]
    return node


class ActionGate:
    """One action route: decide goals, say when running goals must be cancelled."""

    def __init__(self, interlock: Interlock, agent: str, route: ActionRoute) -> None:
        self.il = interlock
        self.agent = agent
        self.route = route

    def call_for(self, goal: Mapping[str, Any]) -> tuple[ToolCall, str | None]:
        """Policy args from the goal. Returns an error if a mapped field is absent."""
        args: dict[str, Any] = {}
        for param, path in self.route.args.items():
            value = field_at(goal, path)
            if value is _MISSING:
                return ToolCall(self.agent, self.route.tool, args), f"goal has no field {path!r}"
            args[param] = value
        return ToolCall(self.agent, self.route.tool, args), None

    def decide(self, goal: Mapping[str, Any]) -> Decision:
        call, err = self.call_for(goal)
        if err is not None:
            d = Decision(Verdict.DENY, err, call, rule="args")
            self.il.record(d)
            return d
        d = self.il.check(call)
        if d.verdict is Verdict.HOLD:  # no approval channel on a ROS action (yet): refuse
            d = Decision(Verdict.DENY, "requires operator approval", call, rule="approval")
            self.il.audit.decision(d)
        return d

    def must_cancel(self) -> str | None:
        """Reason to cancel this agent's running goals now, or None."""
        latch = latched(self.il, self.agent, self.route.tool)
        return latch[1] if latch else None

    def cancel_requested(self, call: ToolCall, by: str) -> None:
        """Audit a cancel. Cancels are never refused."""
        self.il.audit.event("ros2_cancel", agent=self.agent, tool=call.tool, by=by)

    def finished(self, call: ToolCall, status: str, result: Mapping[str, Any]) -> str | None:
        """Audit the outcome and run the tool's trips on the result. Returns an E-stop reason."""
        self.il.audit.event("ros2_result", agent=self.agent, tool=call.tool, status=status)
        return self.il.check_result(call, dict(result))

    def lost(self, call: ToolCall, why: str) -> str | None:
        """The goal went out and no result came back: state unknown, treat as a fault."""
        return self.il.fault(call, TimeoutError(why))


__all__ = [
    "ActionGate",
    "ActionRoute",
    "Out",
    "Ros2Config",
    "TWIST_FIELDS",
    "VelocityGate",
    "VelocityRoute",
    "config_from_dict",
    "field_at",
    "load_config",
    "twist_args",
]
