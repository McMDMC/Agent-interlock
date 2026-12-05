"""Spend ceiling for LLM calls, in euros. Stdlib only; framework adapters stay thin.

The machine-safety reading: a cost budget is a fuse. It trips once, stays
tripped for that scope, and everything it does is written to the same
hash-chained audit trail as the tool decisions.

* Fail closed on what can't be priced. A model that is not in the price table
  (and no explicit ``default`` price) is refused *before* it is called, and a
  response that arrives without usage numbers trips the fuse for its scope:
  spend you can't measure is spend you can't bound.
* The check is before the call, the charge after it. The call that crosses the
  ceiling has already run when its usage arrives, so the overshoot is at most
  one call's cost. The audit record carries the exact figures. Bound a single
  call with the model's ``max_output_tokens`` if that matters.
* ``charge`` has no await and takes a lock, so parallel agents charging the
  same scope can't lose an update.
"""

from __future__ import annotations

import math
import threading
from collections import OrderedDict
from collections.abc import Mapping
from dataclasses import dataclass

from .audit import AuditLog

_PER = 1_000_000


@dataclass(frozen=True, slots=True)
class Price:
    """EUR per 1M tokens. ``cached_input=None`` bills cached tokens at ``input``."""

    input: float
    output: float
    cached_input: float | None = None

    def __post_init__(self) -> None:
        for name in ("input", "output", "cached_input"):
            v = getattr(self, name)
            if v is None and name == "cached_input":
                continue
            if not isinstance(v, int | float) or isinstance(v, bool):
                raise TypeError(f"price {name} must be a number, got {v!r}")
            if not math.isfinite(v) or v < 0:
                raise ValueError(f"price {name} must be finite and >= 0, got {v!r}")


@dataclass(frozen=True, slots=True)
class Usage:
    """Token counts for one model call, normalised across providers.

    ``input_tokens`` is every token billed as input, cached ones included;
    ``cached_tokens`` is the part of it billed at the cached rate.
    ``output_tokens`` includes reasoning/thinking tokens.
    """

    input_tokens: int = 0
    cached_tokens: int = 0
    output_tokens: int = 0

    def __post_init__(self) -> None:
        for name in ("input_tokens", "cached_tokens", "output_tokens"):
            v = getattr(self, name)
            if not isinstance(v, int) or isinstance(v, bool) or v < 0:
                raise ValueError(f"{name} must be a non-negative int, got {v!r}")
        if self.cached_tokens > self.input_tokens:
            raise ValueError("cached_tokens cannot exceed input_tokens")


class UnpricedModel(LookupError):
    """The model has no price and the table has no default."""


class PriceTable:
    """Model name -> Price.

    Lookup: exact name, then the longest key the name starts with (so
    ``gemini-2.5-flash`` also prices ``gemini-2.5-flash-001``), then
    ``default``. With no default, an unknown model raises ``UnpricedModel``.
    """

    def __init__(self, prices: Mapping[str, Price], default: Price | None = None) -> None:
        if not prices and default is None:
            raise ValueError("price table is empty and has no default")
        self._prices = dict(prices)
        self.default = default

    def price(self, model: str | None) -> Price:
        name = (model or "").strip()
        if name in self._prices:
            return self._prices[name]
        prefixes = [k for k in self._prices if k and name.startswith(k)]
        if prefixes:
            return self._prices[max(prefixes, key=len)]
        if self.default is not None:
            return self.default
        raise UnpricedModel(f"no price for model {model!r}")

    def cost(self, model: str | None, usage: Usage) -> float:
        p = self.price(model)
        cached_rate = p.input if p.cached_input is None else p.cached_input
        fresh = usage.input_tokens - usage.cached_tokens
        return (
            fresh * p.input + usage.cached_tokens * cached_rate + usage.output_tokens * p.output
        ) / _PER


class Budget:
    """Per-scope spend ledger with a hard ceiling.

    A scope is whatever one budget should cover: a session, a user, one run.
    The ADK plugin uses one scope per root session, inherited by AgentTool
    sub-runs. At most ``max_scopes`` scopes are tracked; the least recently
    used is dropped beyond that (its spend starts over), so size it above
    your number of concurrently active sessions.
    """

    def __init__(
        self,
        max_eur: float,
        prices: PriceTable,
        audit: AuditLog | None = None,
        max_scopes: int = 100_000,
    ) -> None:
        if not isinstance(max_eur, int | float) or not math.isfinite(max_eur) or max_eur <= 0:
            raise ValueError(f"max_eur must be a finite number > 0, got {max_eur!r}")
        self.max_eur = float(max_eur)
        self.prices = prices
        self.audit = audit if audit is not None else AuditLog()
        self._max_scopes = max_scopes
        self._lock = threading.Lock()
        self._spent: OrderedDict[str, float] = OrderedDict()
        self._tripped: dict[str, str] = {}  # scope -> reason (fail-closed latches)

    # ---------------------------------------------------------------- queries

    def spent(self, scope: str) -> float:
        with self._lock:
            return self._spent.get(scope, 0.0)

    def refusal(self, scope: str, model: str | None) -> str | None:
        """Why the next call in ``scope`` must not run, or None if it may."""
        with self._lock:
            if scope in self._tripped:
                return self._tripped[scope]
            spent = self._spent.get(scope, 0.0)
        if spent >= self.max_eur:
            return f"budget spent: {spent:.6f} of {self.max_eur:.6f} EUR"
        try:
            self.prices.price(model)
        except UnpricedModel as e:
            return str(e)
        return None

    def refuse(self, scope: str, model: str | None, agent: str = "unknown") -> str | None:
        """``refusal`` plus the audit record. Call this right before a model call."""
        reason = self.refusal(scope, model)
        if reason is not None:
            self.audit.event(
                "budget_exceeded",
                scope=scope,
                agent=agent,
                model=model,
                spent_eur=round(self.spent(scope), 9),
                max_eur=self.max_eur,
                reason=reason,
            )
        return reason

    # ---------------------------------------------------------------- updates

    def charge(self, scope: str, model: str | None, usage: Usage, agent: str = "unknown") -> float:
        """Add one call's cost to ``scope``. Returns the scope's new total.

        An unpriced model trips the scope instead of counting as free.
        """
        try:
            cost = self.prices.cost(model, usage)
        except UnpricedModel as e:
            self.trip(scope, str(e), agent=agent, model=model)
            return self.spent(scope)
        with self._lock:  # no await inside: read-add-write is one step
            total = self._spent.pop(scope, 0.0) + cost
            self._spent[scope] = total
            while len(self._spent) > self._max_scopes:
                self._spent.popitem(last=False)
        self.audit.event(
            "budget_charge",
            scope=scope,
            agent=agent,
            model=model,
            input_tokens=usage.input_tokens,
            cached_tokens=usage.cached_tokens,
            output_tokens=usage.output_tokens,
            cost_eur=round(cost, 9),
            spent_eur=round(total, 9),
            max_eur=self.max_eur,
        )
        return total

    def trip(
        self, scope: str, reason: str, agent: str = "unknown", model: str | None = None
    ) -> None:
        """Latch ``scope`` closed. Used when spend can't be measured."""
        with self._lock:
            first = scope not in self._tripped
            self._tripped.setdefault(scope, reason)
        if first:
            self.audit.event("budget_tripped", scope=scope, agent=agent, model=model, reason=reason)

    def reset(self, scope: str, operator: str) -> None:
        """Clear a scope's spend and latch. Needs a named operator, like an E-stop reset."""
        with self._lock:
            self._spent.pop(scope, None)
            self._tripped.pop(scope, None)
        self.audit.event("budget_reset", scope=scope, operator=operator)
