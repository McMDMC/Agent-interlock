"""Google ADK integration (checked against google-adk 2.16.0).

Two ways in:

* ``InterlockPlugin`` – register once on the App/Runner; gates every tool of
  every agent. This is the recommended path and the only one that also
  covers what happens *after* a call (trips and faults, see below).
* ``before_tool_callback(interlock)`` – per-agent callback for
  ``LlmAgent(before_tool_callback=...)``. Gate only.

Before the call (``before_tool_callback``): ADK skips the real tool when the
callback returns a dict and hands that dict to the model as the tool result,
so the model sees why it was stopped and can re-plan.

HOLD (``require_approval = true``) uses ADK's own tool confirmation when the
Interlock has no ``approver``: the callback calls
``tool_context.request_confirmation()``, ADK pauses the run and emits an
``adk_request_confirmation`` call to the client (Dev UI, your app). When the
answer comes back, ADK re-runs the same call and the interlock evaluates it
again in full before applying the answer, so an E-stop or lockout latched in
the meantime still wins. Who answered comes from the confirmation payload
(``{"operator": "..."}``), falling back to ``user:<session user_id>``, and is
written to the audit trail. The digest of the held arguments is kept in
session state under ``interlock:held:<function_call_id>``; an answer is only
applied to a call with exactly those arguments, and only once. With an ``approver`` set, that
approver decides instead, as before.

After the call, the plugin closes the loop the way a safety circuit does:

* ``after_tool_callback`` runs the tool's ``trip`` rules on its result. A
  light curtain that reports "breached" latches the E-stop, and the model
  gets the result back with the E-stop reason attached.
* ``on_tool_error_callback`` records the fault. If the tool's class is in
  ``estop_on_fault`` (default: ``actuate``), the E-stop latches and the model
  gets a fault result instead of the run crashing. Other faults re-raise as
  before.

ADK also runs ``after_tool_callback`` when a before-callback answered the
call or an error callback produced the result. Trips are only evaluated for
calls the interlock let through and that returned normally; otherwise a
blocked call's reason dict ("no sensor value") would trip the E-stop.
"""

from __future__ import annotations

import hashlib
import json
from collections import OrderedDict
from typing import Any

from ..decision import Approval, Decision, ToolCall, Verdict
from ..engine import Interlock

_MAX_PENDING = 10_000  # calls cancelled mid-run never reach after/error; bound the map


def _blocked_result(d: Decision) -> dict[str, Any]:
    return {
        "status": "blocked_by_interlock",
        "verdict": d.verdict.value,
        "rule": d.rule,
        "reason": d.reason,
    }


def _call(tool: Any, args: dict[str, Any], ctx: Any) -> ToolCall:
    agent = getattr(ctx, "agent_name", None) or "unknown"
    return ToolCall(agent, tool.name, dict(args))


_HELD = "interlock:held:"  # session-state key prefix: function_call_id -> args digest


def _digest(args: dict[str, Any]) -> str:
    blob = json.dumps(args, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(blob.encode()).hexdigest()


def _operator(ctx: Any, conf: Any) -> str | None:
    """Who answered. Convention: payload {"operator": "..."}; else the session's user."""
    payload = conf.payload if isinstance(conf.payload, dict) else {}
    name = payload.get("operator")
    if isinstance(name, str) and name.strip():
        return name.strip()[:128]
    user = getattr(ctx, "user_id", None)
    return f"user:{user}" if user else None  # None -> logged as "unidentified"


_DISCARDED = object()  # an answer came back but may not be applied to this call


def _approval(interlock: Interlock, call: ToolCall, ctx: Any) -> Any:
    """The human's answer for this exact call: an Approval, None, or _DISCARDED.

    The answer only counts if the arguments are the ones that were held when
    approval was requested, and only once. Anything else (no record of the
    request, different arguments) discards it, so the call can't run on an
    approval that was given for something else.
    """
    conf = getattr(ctx, "tool_confirmation", None)
    if conf is None:
        return None
    state = getattr(ctx, "state", None)
    key = _HELD + str(getattr(ctx, "function_call_id", "") or "")
    held = state.get(key) if state is not None else None
    if state is not None and held is not None:
        state[key] = None  # one answer, one use
    if held != _digest(call.args):
        interlock.audit.event(
            "approval_discarded",
            agent=call.agent,
            tool=call.tool,
            args=call.args,
            reason="no matching hold" if held is None else "arguments changed since hold",
        )
        return _DISCARDED
    return Approval(approved=bool(conf.confirmed), operator=_operator(ctx, conf))


def _ask(ctx: Any, d: Decision) -> bool:
    """Pause the call with ADK's own tool confirmation. False if ADK can't here."""
    request = getattr(ctx, "request_confirmation", None)
    state = getattr(ctx, "state", None)
    call_id = getattr(ctx, "function_call_id", None)
    if not callable(request) or state is None or not call_id:
        return False
    try:
        request(
            hint=(
                f"Operator approval required for {d.call.tool!r}: {d.reason}. "
                'Answer confirmed=true/false; put your name in payload {"operator": "..."}.'
            ),
            payload={"operator": None, "tool": d.call.tool, "args": d.call.args},
        )
    except ValueError:
        return False  # not a tool-call context
    state[_HELD + call_id] = _digest(d.call.args)
    return True


def _gate(interlock: Interlock, tool: Any, args: dict[str, Any], ctx: Any) -> dict | None:
    call = _call(tool, args, ctx)
    answer = _approval(interlock, call, ctx)
    d = interlock.check(call, approval=None if answer is _DISCARDED else answer)
    if d.allowed:
        return None
    if d.verdict is Verdict.HOLD and answer is _DISCARDED:
        # ADK does not ask again for a call that is being resumed. Block it and
        # let the model issue the call anew, which starts a fresh approval.
        return {
            **_blocked_result(d),
            "reason": "approval discarded: no matching hold for these arguments; "
            "call the tool again to request a new approval",
        }
    if d.verdict is Verdict.HOLD and _ask(ctx, d):
        return {"status": "awaiting_operator_approval", "rule": d.rule, "reason": d.reason}
    return _blocked_result(d)


def before_tool_callback(interlock: Interlock):
    """Return a callback for ``LlmAgent(before_tool_callback=...)``."""

    def callback(tool: Any, args: dict[str, Any], tool_context: Any) -> dict | None:
        return _gate(interlock, tool, args, tool_context)

    return callback


def InterlockPlugin(interlock: Interlock, name: str = "agent_interlock"):  # noqa: N802
    """Build an ADK plugin instance. Requires the ``adk`` extra (see README, Install)."""
    from google.adk.plugins.base_plugin import BasePlugin

    class _InterlockPlugin(BasePlugin):
        def __init__(self, name: str) -> None:
            super().__init__(name=name)
            # function_call_id -> True for calls we let through and that have not finished.
            self._running: OrderedDict[str, bool] = OrderedDict()

        def _mark(self, ctx: Any) -> None:
            call_id = getattr(ctx, "function_call_id", None)
            if call_id:
                self._running[call_id] = True
                while len(self._running) > _MAX_PENDING:
                    self._running.popitem(last=False)

        def _finish(self, ctx: Any) -> bool:
            call_id = getattr(ctx, "function_call_id", None)
            return bool(call_id) and self._running.pop(call_id, False)

        async def before_tool_callback(self, *, tool, tool_args, tool_context):
            blocked = _gate(interlock, tool, tool_args, tool_context)
            if blocked is None:
                self._mark(tool_context)
            return blocked

        async def on_tool_error_callback(self, *, tool, tool_args, tool_context, error):
            self._finish(tool_context)  # a faulted call has no result to check
            reason = interlock.fault(_call(tool, tool_args, tool_context), error)
            if reason is None:
                return None  # not a safety fault: let ADK raise as usual
            return {
                "status": "tool_fault",
                "error": f"{type(error).__name__}: {error}"[:300],
                "interlock": {"estop": "latched", "reason": reason},
            }

        async def after_tool_callback(self, *, tool, tool_args, tool_context, result):
            if not self._finish(tool_context):
                return None  # blocked, faulted, or answered by someone else
            reason = interlock.check_result(_call(tool, tool_args, tool_context), result)
            if reason is None:
                return None
            base = result if isinstance(result, dict) else {"result": result}
            return {**base, "interlock": {"estop": "latched", "reason": reason}}

    return _InterlockPlugin(name=name)
