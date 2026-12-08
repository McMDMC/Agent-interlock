"""Google ADK spend ceiling (checked against google-adk 2.16.0). Thin wrapper over ``Budget``.

Register on the App/Runner, not on an agent: an agent-level callback only sees
that agent's model calls, a Runner plugin sees every agent's.

* ``before_model_callback`` asks ``Budget.refuse``. If the scope is spent, tripped
  or the model has no price, it returns an ``LlmResponse`` instead of calling the
  model. ADK then skips the model and the agent's own callbacks, and the turn
  ends with that text. The refusal is written to the audit trail.
* ``after_model_callback`` charges the final response's usage. Partial
  (streamed) chunks are skipped so nothing is counted twice. A complete response
  without usage numbers trips the scope (``on_missing_usage="trip"``, default),
  because spend you can't measure is spend you can't bound.

Scope: one per root session. The first model call writes the session id to
state under ``interlock:budget_scope``. ``AgentTool`` runs its agent in a fresh
nested session but copies the caller's state into it, so the nested run keeps
the parent's scope and its spend counts against the same ceiling.
``AgentTool(include_plugins=False)`` runs without this plugin, so its spend is
not counted: don't use it under a budget.

Usage mapping (``GenerateContentResponseUsageMetadata``): input =
``prompt_token_count`` (cached tokens included) + ``tool_use_prompt_token_count``;
cached = ``cached_content_token_count``; output = ``candidates_token_count`` +
``thoughts_token_count``.

Keep ``RunConfig(max_llm_calls=...)`` as a second, independent limit on calls.
"""

from __future__ import annotations

from typing import Any

from ..budget import Budget, Usage

SCOPE_KEY = "interlock:budget_scope"
_MARK = "agent_interlock_budget"  # custom_metadata key on refusals we produce
_MAX_PENDING = 10_000


def _scope(ctx: Any) -> str:
    state = ctx.state
    scope = state.get(SCOPE_KEY)
    if not scope:
        scope = ctx.session.id
        state[SCOPE_KEY] = scope
    return str(scope)


def _model_name(model: Any) -> str | None:
    if model is None:
        return None
    return model if isinstance(model, str) else getattr(model, "model", None)


def usage_from_metadata(meta: Any) -> Usage:
    """Map ADK/GenAI usage metadata to ``Usage``. Missing counts read as 0."""

    def n(field: str) -> int:
        return int(getattr(meta, field, None) or 0)

    prompt, tools, cached = (
        n("prompt_token_count"),
        n("tool_use_prompt_token_count"),
        n("cached_content_token_count"),
    )
    return Usage(
        input_tokens=prompt + tools,
        cached_tokens=min(cached, prompt + tools),
        output_tokens=n("candidates_token_count") + n("thoughts_token_count"),
    )


def BudgetPlugin(  # noqa: N802
    budget: Budget,
    name: str = "agent_interlock_budget",
    on_missing_usage: str = "trip",
):
    """Build an ADK plugin instance. Requires the ``adk`` extra (see README, Install)."""
    if on_missing_usage not in ("trip", "ignore"):
        raise ValueError("on_missing_usage must be 'trip' or 'ignore'")
    from google.adk.models.llm_response import LlmResponse
    from google.adk.plugins.base_plugin import BasePlugin
    from google.genai import types

    class _BudgetPlugin(BasePlugin):
        def __init__(self, name: str) -> None:
            super().__init__(name=name)
            # (invocation_id, agent) -> model of the request in flight.
            self._model: dict[tuple[str, str], str | None] = {}

        async def before_model_callback(self, *, callback_context, llm_request):
            scope = _scope(callback_context)
            agent = callback_context.agent_name
            model = _model_name(llm_request.model)
            reason = budget.refuse(scope, model, agent=agent)
            if reason is not None:
                text = f"Stopped by budget interlock: {reason}"
                return LlmResponse(
                    content=types.Content(role="model", parts=[types.Part(text=text)]),
                    turn_complete=True,
                    custom_metadata={_MARK: "refused"},
                )
            self._model[(callback_context.invocation_id, agent)] = model
            while len(self._model) > _MAX_PENDING:  # calls that never reached after_model
                self._model.pop(next(iter(self._model)))
            return None

        async def after_model_callback(self, *, callback_context, llm_response):
            if llm_response.partial:
                return None  # the final, aggregated response carries the usage
            if (llm_response.custom_metadata or {}).get(_MARK):
                return None  # our own refusal: no model was called
            key = (callback_context.invocation_id, callback_context.agent_name)
            model = self._model.pop(key, None) or llm_response.model_version
            scope = _scope(callback_context)
            agent = callback_context.agent_name
            meta = llm_response.usage_metadata
            if meta is None:
                # An error response with no content is a failed call, not unmetered spend.
                failed = bool(llm_response.error_code) and llm_response.content is None
                if not failed and on_missing_usage == "trip":
                    budget.trip(scope, "model response without usage metadata", agent, model)
                return None
            budget.charge(scope, model, usage_from_metadata(meta), agent=agent)
            return None

    return _BudgetPlugin(name=name)
