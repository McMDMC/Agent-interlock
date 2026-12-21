"""Framework-agnostic wrapper: put the interlock in front of any Python callable."""

from __future__ import annotations

import functools
import inspect
from collections.abc import Callable
from typing import Any, TypeVar

from .decision import Decision, ToolCall
from .engine import Interlock

F = TypeVar("F", bound=Callable[..., Any])


class InterlockBlocked(PermissionError):
    def __init__(self, decision: Decision) -> None:
        super().__init__(f"[{decision.verdict.value}] {decision.call.tool}: {decision.reason}")
        self.decision = decision


def guarded(interlock: Interlock, agent: str, name: str | None = None) -> Callable[[F], F]:
    """Decorator. Raises InterlockBlocked instead of running the tool when not allowed.

    Positional arguments are mapped to parameter names, so the policy always
    sees the call as ``{arg_name: value}``.

    This is the gate only. It does not look at the function's own defaults: an
    optional param the caller leaves out is not checked, the default runs. Give
    such params ``required = true`` in the policy or keep the default inside the
    limits. Results and exceptions are not evaluated either; for ``trip`` and
    ``estop_on_fault`` call ``check_result()`` / ``fault()``, or use an adapter.
    """

    def wrap(fn: F) -> F:
        tool = name or fn.__name__
        sig = inspect.signature(fn)

        def gate(args: tuple[Any, ...], kwargs: dict[str, Any]) -> None:
            bound = sig.bind(*args, **kwargs)
            d = interlock.check(ToolCall(agent, tool, dict(bound.arguments)))
            if not d.allowed:
                raise InterlockBlocked(d)

        if inspect.iscoroutinefunction(fn):

            @functools.wraps(fn)
            async def async_wrapper(*args: Any, **kwargs: Any) -> Any:
                gate(args, kwargs)
                return await fn(*args, **kwargs)

            return async_wrapper  # type: ignore[return-value]

        @functools.wraps(fn)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            gate(args, kwargs)
            return fn(*args, **kwargs)

        return wrapper  # type: ignore[return-value]

    return wrap
