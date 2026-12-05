"""BudgetPlugin through a real ADK Runner, with scripted models that report usage."""

import pytest

pytest.importorskip("google.adk")

from google.adk.agents import Agent, RunConfig  # noqa: E402
from google.adk.agents.invocation_context import LlmCallsLimitExceededError  # noqa: E402
from google.adk.apps import App  # noqa: E402
from google.adk.models.base_llm import BaseLlm  # noqa: E402
from google.adk.models.llm_response import LlmResponse  # noqa: E402
from google.adk.runners import InMemoryRunner  # noqa: E402
from google.adk.tools.agent_tool import AgentTool  # noqa: E402
from google.genai import types  # noqa: E402

from agent_interlock import verify  # noqa: E402
from agent_interlock.adapters.adk_budget import BudgetPlugin  # noqa: E402
from agent_interlock.budget import Budget, Price, PriceTable  # noqa: E402

PRICES = PriceTable({"gemini-2.5-flash": Price(input=0.30, output=2.50)})
USAGE = types.GenerateContentResponseUsageMetadata(
    prompt_token_count=10_000, candidates_token_count=2_000
)  # 0.003 + 0.005 = 0.008 EUR per call


class LoopingLlm(BaseLlm):
    """Calls the `ping` tool forever: a runaway agent. Counts real model calls."""

    calls: int = 0
    usage: object = USAGE
    partial_first: bool = False

    async def generate_content_async(self, llm_request, stream=False):
        self.calls += 1
        part = types.Part(function_call=types.FunctionCall(name="ping", args={}))
        if self.partial_first:  # a streamed chunk that also carries usage
            yield LlmResponse(
                content=types.Content(role="model", parts=[types.Part(text="…")]),
                partial=True,
                usage_metadata=self.usage,
            )
        yield LlmResponse(
            content=types.Content(role="model", parts=[part]), usage_metadata=self.usage
        )


def ping() -> dict:
    """Do nothing."""
    return {"ok": True}


async def _run(agent, budget, run_config=None, **plugin_kw):
    app = App(name="b", root_agent=agent, plugins=[BudgetPlugin(budget, **plugin_kw)])
    runner = InMemoryRunner(app=app)
    s = await runner.session_service.create_session(app_name="b", user_id="u")
    texts = []
    msg = types.Content(role="user", parts=[types.Part(text="go")])
    kw = {"run_config": run_config} if run_config else {}
    async for ev in runner.run_async(user_id="u", session_id=s.id, new_message=msg, **kw):
        if ev.content:
            texts += [p.text for p in ev.content.parts or [] if p.text]
    return s.id, texts


def _kinds(budget):
    return [r["kind"] for r in budget.audit.records]


async def test_runaway_loop_stops_at_the_ceiling():
    llm = LoopingLlm(model="gemini-2.5-flash")
    budget = Budget(0.03, PRICES)
    sid, texts = await _run(Agent(name="tech", model=llm, tools=[ping]), budget)
    assert llm.calls == 4  # 4 * 0.008 = 0.032 crosses 0.03; the 5th is refused
    assert texts[-1].startswith("Stopped by budget interlock: budget spent")
    exceeded = [r for r in budget.audit.records if r["kind"] == "budget_exceeded"]
    assert len(exceeded) == 1
    assert exceeded[0]["scope"] == sid and exceeded[0]["agent"] == "tech"
    assert exceeded[0]["spent_eur"] == pytest.approx(0.032) and exceeded[0]["max_eur"] == 0.03
    assert "budget_tripped" not in _kinds(budget)  # our own refusal is not "missing usage"
    assert verify(budget.audit.records) == (True, None)


async def test_partial_chunks_are_not_counted_twice():
    llm = LoopingLlm(model="gemini-2.5-flash", partial_first=True)
    budget = Budget(0.03, PRICES)
    await _run(Agent(name="tech", model=llm, tools=[ping]), budget)
    assert llm.calls == 4
    assert _kinds(budget).count("budget_charge") == 4


async def test_unpriced_model_is_never_called():
    llm = LoopingLlm(model="some-new-model")
    budget = Budget(1.0, PRICES)
    _, texts = await _run(Agent(name="tech", model=llm, tools=[ping]), budget)
    assert llm.calls == 0
    assert "no price for model 'some-new-model'" in texts[-1]


async def test_missing_usage_trips_the_scope():
    llm = LoopingLlm(model="gemini-2.5-flash", usage=None)
    budget = Budget(1.0, PRICES)
    _, texts = await _run(Agent(name="tech", model=llm, tools=[ping]), budget)
    assert llm.calls == 1
    assert "without usage metadata" in texts[-1]
    assert _kinds(budget).count("budget_tripped") == 1


async def test_missing_usage_can_be_ignored_explicitly():
    llm = LoopingLlm(model="gemini-2.5-flash", usage=None)
    budget = Budget(1.0, PRICES)
    agent = Agent(name="tech", model=llm, tools=[ping])
    # The budget can't see this spend, so only the call-count backstop stops it.
    with pytest.raises(LlmCallsLimitExceededError):
        await _run(agent, budget, RunConfig(max_llm_calls=20), on_missing_usage="ignore")
    assert llm.calls == 20
    assert "budget_tripped" not in _kinds(budget)


class DelegatingLlm(BaseLlm):
    """Parent: calls the specialist AgentTool once per turn, forever."""

    calls: int = 0

    async def generate_content_async(self, llm_request, stream=False):
        self.calls += 1
        call = types.FunctionCall(name="specialist", args={"request": "check pump P-12"})
        yield LlmResponse(
            content=types.Content(role="model", parts=[types.Part(function_call=call)]),
            usage_metadata=USAGE,
        )


class AnsweringLlm(BaseLlm):
    calls: int = 0

    async def generate_content_async(self, llm_request, stream=False):
        self.calls += 1
        yield LlmResponse(
            content=types.Content(role="model", parts=[types.Part(text="pump ok")]),
            usage_metadata=USAGE,
        )


async def test_agent_tool_spend_counts_against_the_parent_scope():
    parent_llm = DelegatingLlm(model="gemini-2.5-flash")
    child_llm = AnsweringLlm(model="gemini-2.5-flash")
    specialist = Agent(name="specialist", model=child_llm, description="Checks assets.")
    parent = Agent(name="planner", model=parent_llm, tools=[AgentTool(agent=specialist)])
    budget = Budget(0.03, PRICES)
    sid, texts = await _run(parent, budget)
    charges = [r for r in budget.audit.records if r["kind"] == "budget_charge"]
    assert {r["scope"] for r in charges} == {sid}  # nested session, same scope
    assert {r["agent"] for r in charges} == {"planner", "specialist"}
    # 4 charges of 0.008 cross 0.03 across parent and child together.
    assert len(charges) == 4 and parent_llm.calls + child_llm.calls == 4
    assert texts[-1].startswith("Stopped by budget interlock")
