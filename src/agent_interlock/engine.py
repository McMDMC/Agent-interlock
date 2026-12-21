"""The interlock: every tool call goes through check() before it runs.

Machine-safety semantics, applied to agents:

* Fail closed. Unknown tool, undeclared argument, out-of-envelope value: deny.
* Lockout/tagout. Repeated violations quarantine the agent. Only a named
  operator can release it; the release is written to the audit trail.
* E-stop. A latched stop blocks every tool of the classes in
  ``estop_blocks`` (default: ``actuate``) for all agents until reset.
* Observe mode. Policy decisions are computed and logged but do not block,
  so a new policy can be tuned against real traffic before it is enforced.
  Lockouts and the E-stop are still enforced in observe mode.
"""

from __future__ import annotations

import math
import threading
import time
from collections import defaultdict, deque
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from ._version import __version__
from .audit import FORMAT as AUDIT_FORMAT
from .audit import AuditLog
from .decision import Approval, Decision, ToolCall, Verdict
from .policy import Policy, ToolRule, segment_hits_box
from .signals import SignalSource, is_state_rule, judge, snapshot
from .state import open_store

Approver = Callable[[ToolCall], bool]
# Returns (axis -> value, timestamp on the interlock's clock), or None if unknown.
# Called with the interlock's lock held: return a cached pose, don't block.
PoseSource = Callable[[ToolCall], "tuple[Mapping[str, float], float] | None"]
_KEEP = object()


class Interlock:
    def __init__(
        self,
        policy: Policy,
        audit: AuditLog | None = None,
        approver: Approver | None = None,
        clock: Callable[[], float] = time.monotonic,
        state_path: str | Path | None = None,
        store: Any = None,
        pose: PoseSource | None = None,
        signals: SignalSource | None = None,
    ) -> None:
        self.policy = policy
        self.audit = audit if audit is not None else AuditLog()
        self.approver = approver
        self._clock = clock
        self.pose = pose
        self.signals = signals
        # tool -> (last allowed target, when): that move may still be running
        self._inflight: dict[str, tuple[dict[str, float], float]] = {}
        self._lock = threading.Lock()
        self._calls: dict[tuple[str, str], deque[float]] = defaultdict(deque)
        # approved runs, counted apart from the requests that led to them
        self._runs: dict[tuple[str, str], deque[float]] = defaultdict(deque)
        self._violations: dict[str, deque[float]] = defaultdict(deque)
        # Shared latches: a JSON file (one host) or firestore://... (many hosts).
        self._store = store or (open_store(state_path) if state_path else None)
        self._locked_out: dict[str, str] = {}  # agent -> reason
        self._estop: str | None = None
        if self._store:
            self._locked_out, self._estop = self._store.load()
        # The first record says which code and which policy made the decisions that follow.
        self.audit.event(
            "start",
            format=AUDIT_FORMAT,
            version=__version__,
            policy=policy.digest,
            mode=policy.mode,
            operator_ids="hmac-sha256" if self.audit.pseudonymous else "plain",
            operator_key=self.audit.key_fingerprint,
            locked_out=sorted(self._locked_out),
            estop=self._estop,
        )

    @classmethod
    def from_file(cls, path: str | Path, **kw: Any) -> Interlock:
        return cls(Policy.from_file(path), **kw)

    # ------------------------------------------------------------------ check

    def check(
        self, call: ToolCall, approval: Approval | None = None, *, record: bool = True
    ) -> Decision:
        """Decide one call.

        ``approval`` is a human's answer collected by the caller, for example
        through ADK's tool confirmation. The call is evaluated in full again
        first, so an approval never overrides a lockout, an E-stop or a policy
        violation that appeared while the human was deciding; it only resolves
        a HOLD. Without ``approval``, a HOLD goes to the configured approver,
        if there is one; the call is evaluated in full again after it said yes.

        Rate limits count twice where a human is involved: requests when they
        are made, and approved runs when they are approved. An approval does
        not use up a second request, but two approvals given at once still
        cannot run closer together than the limit allows.

        ``record=False`` is for message streams (``cmd_vel`` at 50 Hz): the
        decision is computed but neither written to the audit log nor counted
        as a violation. The caller passes the first decision of each new
        state to ``record()``, so one out-of-range episode is one violation,
        not fifty. A HOLD is returned as is (streams cannot wait for a human).
        """
        t0 = time.perf_counter()
        seen: dict[str, Any] = {}  # machine state the decision is based on
        with self._lock:
            self._sync()
            verdict, rule, reason = self._evaluate(call, approval and approval.approved, seen)
            enforced = self._enforced(verdict)
            if record and verdict is Verdict.DENY and enforced and not is_state_rule(rule):
                if approval is None or rule != "rate":  # the operator's timing, not the agent's
                    self._record_violation(call.agent, reason)
        latency_us = (time.perf_counter() - t0) * 1e6
        if not record:
            return Decision(verdict, reason, call, rule, enforced, latency_us, signals=seen)
        operator: str | None = None
        if verdict is Verdict.HOLD and approval is not None:
            operator = self.audit.operator_id(approval.operator or "unidentified")
            if approval.approved:
                verdict, rule, reason = Verdict.ALLOW, "approval", f"approved by {operator}"
            else:
                # A human said no. That holds in observe mode too.
                verdict, rule, reason = Verdict.DENY, "approval", f"rejected by {operator}"
                enforced = True
        elif verdict is Verdict.HOLD and self.approver is not None:
            # Approver runs outside the lock: it may block on a human.
            if self.approver(call):
                # Minutes may have passed. An E-stop, a lockout or a stale pose
                # that appeared meanwhile beats the yes.
                with self._lock:
                    self._sync()
                    verdict, rule, reason = self._evaluate(call, True, seen)
                    enforced = self._enforced(verdict)
                if verdict is Verdict.HOLD:
                    verdict, rule, reason = Verdict.ALLOW, "approval", "approved by operator"
            else:
                # A human said no. That holds in observe mode too.
                verdict, rule, reason = Verdict.DENY, "approval", "rejected by operator"
                enforced = True
        d = Decision(
            verdict=verdict,
            reason=reason,
            call=call,
            rule=rule,
            enforced=enforced,
            latency_us=latency_us,
            operator=operator,
            signals=seen,
        )
        self.audit.decision(d)
        if d.allowed and d.verdict is Verdict.ALLOW:
            tool = self.policy.tools.get(call.tool)
            if tool is not None and tool.path is not None:
                axes = {a for box in tool.keepout for a in box.bounds}
                with self._lock:
                    self._inflight[call.tool] = (
                        {a: float(call.args[a]) for a in axes},
                        self._clock(),
                    )
        return d

    def _enforced(self, verdict: Verdict) -> bool:
        # Lockouts and E-stops are hard stops: observe mode never overrides them.
        return self.policy.mode == "enforce" or verdict is Verdict.LOCKOUT

    def record(self, d: Decision, violation: bool = True) -> None:
        """Audit a decision made with ``check(record=False)``; count it as a violation if it is one.

        ``violation=False`` for denials that are not the agent's doing (a
        stale message delayed by the network).
        """
        self.audit.decision(d)
        if violation and d.verdict is Verdict.DENY and d.enforced and not is_state_rule(d.rule):
            with self._lock:
                self._record_violation(d.call.agent, d.reason)

    def _evaluate(
        self, call: ToolCall, answer: bool | None, seen: dict[str, Any]
    ) -> tuple[Verdict, str, str]:
        """``answer``: what a human said to this call's HOLD, or None if nobody was asked yet.

        ``seen`` receives the signal values the decision was based on.
        """
        if call.agent in self._locked_out:
            return Verdict.LOCKOUT, "lockout", f"agent locked out: {self._locked_out[call.agent]}"

        rule = self.policy.tools.get(call.tool)
        if rule is None:
            return Verdict.DENY, "unknown_tool", f"tool {call.tool!r} is not in the policy"

        if self._estop is not None and rule.tool_class in self.policy.estop_blocks:
            return Verdict.LOCKOUT, "estop", f"E-stop latched: {self._estop}"

        if rule.agents is not None and call.agent not in rule.agents:
            return Verdict.DENY, "agent", f"agent {call.agent!r} may not call {call.tool!r}"

        args = call.args
        if rule.strict and (extra := set(args) - set(rule.params)):
            return Verdict.DENY, "args", f"undeclared arguments {sorted(extra)}"
        for p in rule.params.values():
            if p.name not in args:
                if p.required:
                    return Verdict.DENY, f"param:{p.name}", f"missing required argument {p.name!r}"
                continue
            if (msg := p.check(args[p.name])) is not None:
                return Verdict.DENY, f"param:{p.name}", msg

        for box in rule.keepout:
            if box.contains(args):
                reason = f"target inside keep-out zone {box.name!r}"
                return Verdict.DENY, f"keepout:{box.name}", reason

        if rule.path is not None and (hit := self._path_violation(call, rule)) is not None:
            return Verdict.DENY, hit[0], hit[1]

        if rule.require and (hit := self._state_violation(rule, seen)) is not None:
            return Verdict.DENY, hit[0], hit[1]

        if rule.rate is not None:
            now = self._clock()
            windows = self._calls if answer is None else self._runs
            window = windows[(call.agent, call.tool)]
            while window and now - window[0] >= rule.rate.per_s:
                window.popleft()
            if len(window) >= rule.rate.max_calls:
                return (
                    Verdict.DENY,
                    "rate",
                    f"rate limit {rule.rate.max_calls}/{rule.rate.per_s}s exceeded",
                )
            if answer is not False:  # a rejected call does not run
                window.append(now)

        if rule.require_approval:
            return Verdict.HOLD, "approval", "requires operator approval"
        return Verdict.ALLOW, "", "ok"

    def _state_violation(self, rule: ToolRule, seen: dict[str, Any]) -> tuple[str, str] | None:
        """Is the machine provably in the state this tool needs? See ``signals``."""
        seen.clear()
        if self.signals is None:
            return "signal:source", "tool needs live signals but the interlock has no signal source"
        try:
            got = self.signals()
            now = self._clock()  # after the source answered: nothing it returns is "future"
            seen.update(snapshot(got, now))
            return judge(rule.require, self.policy.signals, got, now)
        except Exception as e:  # noqa: BLE001 - a broken source is a deny, not a crash
            return "signal:source", f"signal source failed: {type(e).__name__}: {e}"[:200]

    def _path_violation(self, call: ToolCall, rule: ToolRule) -> tuple[str, str] | None:
        """Straight-segment plausibility check against the inflated keep-out boxes.

        Fails closed: no pose source, no pose, a stale or incomplete pose all deny.
        """
        pc = rule.path
        assert pc is not None
        axes = {a for box in rule.keepout for a in box.bounds}
        target = {a: float(call.args[a]) for a in axes}  # validated: required numbers
        if self.pose is None:
            return "path:pose", "path check configured but the interlock has no pose source"
        try:
            got = self.pose(call)
        except Exception as e:  # noqa: BLE001 - a broken sensor feed is a deny, not a crash
            return "path:pose", f"pose source failed: {type(e).__name__}: {e}"[:200]
        if got is None:
            return "path:pose", "no current pose"
        pose, ts = got
        age = self._clock() - ts
        if not 0 <= age <= pc.max_pose_age_s:
            return "path:pose", f"pose is {age:.3f} s old (max {pc.max_pose_age_s} s)"
        try:
            start = {a: float(pose[a]) for a in axes}
        except (KeyError, TypeError, ValueError):
            return "path:pose", f"pose lacks axes {sorted(axes - set(pose))} or is not numeric"
        if not all(map(math.isfinite, start.values())):
            return "path:pose", "pose has non-finite values"

        starts = [("current pose", start)]
        prev = self._inflight.get(call.tool)
        if prev is not None and self._clock() - prev[1] <= pc.inflight_s:
            # The previous move may still be running: check from its target too.
            starts.append(("previous target", prev[0]))
        for box in rule.keepout:
            bounds = pc.inflate(box)
            for label, a in starts:
                if all(lo <= a[ax] <= hi for ax, (lo, hi) in bounds.items()):
                    return (
                        f"path:{box.name}",
                        f"{label} is inside keep-out zone {box.name!r} (+{pc.margin} m margin); "
                        "recover under operator control",
                    )
                if segment_hits_box(a, target, bounds):
                    return (
                        f"path:{box.name}",
                        f"straight path from {label} crosses keep-out zone {box.name!r} "
                        f"(+{pc.margin} m margin; {pc.motion}-move plausibility check)",
                    )
        return None

    def _record_violation(self, agent: str, reason: str) -> None:
        limit = self.policy.lockout_after
        if limit == 0:
            return
        now = self._clock()
        v = self._violations[agent]
        v.append(now)
        while v and now - v[0] > self.policy.violation_window_s:
            v.popleft()
        if len(v) >= limit:
            why = f"{len(v)} violations, last: {reason}"
            v.clear()
            self._latch(lock=(agent, why))
            self.audit.event("lockout", agent=agent, reason=why)

    # The two helpers below are called with self._lock held.

    def _sync(self) -> None:
        """Pick up latch changes made by other processes sharing the state file."""
        if self._store and (latches := self._store.refresh()) is not None:
            self._locked_out, self._estop = latches

    def _latch(
        self,
        lock: tuple[str, str] | None = None,
        unlock: str | None = None,
        estop: str | None | object = _KEEP,
    ) -> None:
        def apply(locked: dict[str, str], current: str | None) -> tuple[dict[str, str], str | None]:
            if lock:
                locked[lock[0]] = lock[1]
            if unlock:
                locked.pop(unlock, None)
            return locked, current if estop is _KEEP else estop  # type: ignore[return-value]

        if self._store:
            self._locked_out, self._estop = self._store.update(apply)
        else:
            self._locked_out, self._estop = apply(self._locked_out, self._estop)

    # ------------------------------------------------------ after the call

    def check_result(self, call: ToolCall, result: Any) -> str | None:
        """Evaluate the tool's ``trip`` rules against what it returned.

        Call this only for calls that actually ran. If a trip fires, the
        E-stop latches (in observe mode too, like every E-stop) and the reason
        is returned. Returns None when nothing tripped.
        """
        rule = self.policy.tools.get(call.tool)
        if rule is None:
            return None
        for trip in rule.trips:
            if trip.applies(call.args) and (why := trip.check(result)) is not None:
                reason = f"trip {trip.name!r}: {why}"
                self.audit.event("trip", agent=call.agent, tool=call.tool, trip=trip.name, why=why)
                self.estop(source=f"{call.agent}/{call.tool}", reason=reason)
                return reason
        return None

    def fault(self, call: ToolCall, error: BaseException) -> str | None:
        """Record that a tool raised. Latch the E-stop if its class is in ``estop_on_fault``.

        A drive that faults mid-move is in an unknown state, so the machine
        stops. Returns the E-stop reason, or None if the fault did not latch it.
        """
        rule = self.policy.tools.get(call.tool)
        tool_class = rule.tool_class if rule else None
        err = f"{type(error).__name__}: {error}"[:300]
        self.audit.event("tool_fault", agent=call.agent, tool=call.tool, error=err)
        if tool_class not in self.policy.estop_on_fault:
            return None
        reason = f"{tool_class} tool {call.tool!r} faulted: {err}"
        self.estop(source=f"{call.agent}/{call.tool}", reason=reason)
        return reason

    # ------------------------------------------------------- operator actions

    def reload(self, policy: Policy, operator: str) -> None:
        """Swap in a new policy without a restart. Lockouts and the E-stop stay latched."""
        if not operator:
            raise ValueError("policy reload needs a named operator")
        with self._lock:
            old = self.policy.digest
            self.policy = policy
            self.audit.event("policy_reload", operator=operator, old=old, new=policy.digest)

    def locked_out(self) -> dict[str, str]:
        with self._lock:
            self._sync()
            return dict(self._locked_out)

    def lockout(self, agent: str, operator: str, reason: str = "manual") -> None:
        with self._lock:
            operator = self.audit.operator_id(operator)  # the latch reason must not leak the name
            self._latch(lock=(agent, f"{reason} (by {operator})"))
            self.audit.event("lockout", agent=agent, operator=operator, reason=reason)

    def release(self, agent: str, operator: str) -> bool:
        """Remove an agent's lockout. Returns False if it was not locked out."""
        if not operator:
            raise ValueError("release needs a named operator")
        with self._lock:
            self._sync()
            if agent not in self._locked_out:
                return False
            self._latch(unlock=agent)
            self._violations.pop(agent, None)
            self.audit.event("release", agent=agent, operator=operator)
            return True

    @property
    def estop_latched(self) -> bool:
        with self._lock:
            self._sync()
            return self._estop is not None

    @property
    def estop_reason(self) -> str | None:
        """Why the E-stop is latched, or None if it is not."""
        with self._lock:
            self._sync()
            return self._estop

    def estop(self, source: str, reason: str = "") -> None:
        with self._lock:
            self._latch(estop=f"{reason or 'stop'} (from {source})")
            self.audit.event("estop", source=source, reason=reason)

    def reset_estop(self, operator: str) -> None:
        if not operator:
            raise ValueError("E-stop reset needs a named operator")
        with self._lock:
            self._latch(estop=None)
            self.audit.event("estop_reset", operator=operator)
