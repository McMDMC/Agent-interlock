"""HOLD through ADK's own tool confirmation, end to end with a scripted model.

Pass 1: the interlock returns HOLD, the plugin asks ADK for confirmation and
the run pauses. Pass 2: the client answers, ADK re-runs the same call, the
interlock re-evaluates it and applies the answer. No API key or network.
"""

from pathlib import Path

import pytest

pytest.importorskip("google.adk")

from google.adk.agents import Agent  # noqa: E402
from google.adk.apps import App  # noqa: E402
from google.adk.models.base_llm import BaseLlm  # noqa: E402
from google.adk.models.llm_response import LlmResponse  # noqa: E402
from google.adk.runners import InMemoryRunner  # noqa: E402
from google.genai import types  # noqa: E402

from agent_interlock import Interlock, verify  # noqa: E402
from agent_interlock.adapters.adk import InterlockPlugin  # noqa: E402

CELL = Path(__file__).resolve().parent.parent / "policies" / "robot_cell.toml"
CONFIRM = "adk_request_confirmation"


class OneCallLlm(BaseLlm):
    """Asks for load_program once; answers with text after any tool result."""

    async def generate_content_async(self, llm_request, stream=False):
        last = (llm_request.contents or [])[-1]
        if any(p.function_response for p in last.parts or []):
            part = types.Part(text="done")
        else:
            call = types.FunctionCall(name="load_program", args={"name": "weld_v2"})
            part = types.Part(function_call=call)
        yield LlmResponse(content=types.Content(role="model", parts=[part]))


class Cell:
    def __init__(self, il: Interlock):
        self.loaded: list[str] = []

        def load_program(name: str) -> dict:
            """Load a robot program."""
            self.loaded.append(name)
            return {"status": "loaded", "name": name}

        agent = Agent(name="cell_operator", model=OneCallLlm(model="s"), tools=[load_program])
        self.runner = InMemoryRunner(
            app=App(name="cell", root_agent=agent, plugins=[InterlockPlugin(il)])
        )

    async def start(self):
        svc = self.runner.session_service
        self.session = await svc.create_session(app_name="cell", user_id="op-7")
        msg = types.Content(role="user", parts=[types.Part(text="load weld_v2")])
        return await self._run(msg)

    async def answer(self, request, confirmed, payload=None):
        resp = {"confirmed": confirmed}
        if payload is not None:
            resp["payload"] = payload
        fr = types.FunctionResponse(id=request.id, name=CONFIRM, response=resp)
        return await self._run(types.Content(role="user", parts=[types.Part(function_response=fr)]))

    async def _run(self, msg):
        requests, results = [], []
        async for ev in self.runner.run_async(
            user_id="op-7", session_id=self.session.id, new_message=msg
        ):
            requests += [fc for fc in ev.get_function_calls() if fc.name == CONFIRM]
            results += [fr.response for fr in ev.get_function_responses() if fr.name != CONFIRM]
        return requests, results


def _decisions(il, tool="load_program"):
    return [r for r in il.audit.records if r["kind"] == "decision" and r["tool"] == tool]


async def test_hold_pauses_and_approval_runs_the_call():
    il = Interlock.from_file(CELL)
    cell = Cell(il)
    requests, results = await cell.start()
    assert len(requests) == 1 and cell.loaded == []
    assert results[0]["status"] == "awaiting_operator_approval"

    _, results = await cell.answer(requests[0], True, {"operator": "M. McMorris"})
    assert cell.loaded == ["weld_v2"]
    assert results[-1]["status"] == "loaded"
    hold, ok = _decisions(il)
    assert hold["verdict"] == "hold" and "operator" not in hold
    assert ok["verdict"] == "allow" and ok["operator"] == "M. McMorris"
    assert verify(il.audit.records) == (True, None)


async def test_rejection_never_runs_the_call():
    il = Interlock.from_file(CELL)
    cell = Cell(il)
    requests, _ = await cell.start()
    _, results = await cell.answer(requests[0], False, {"operator": "shift lead"})
    assert cell.loaded == []
    assert results[-1]["status"] == "blocked_by_interlock"
    assert _decisions(il)[-1]["reason"] == "rejected by shift lead"


async def test_answer_without_name_falls_back_to_session_user():
    il = Interlock.from_file(CELL)
    cell = Cell(il)
    requests, _ = await cell.start()
    await cell.answer(requests[0], True)
    assert _decisions(il)[-1]["operator"] == "user:op-7"


async def test_lockout_while_waiting_beats_the_approval():
    il = Interlock.from_file(CELL)
    cell = Cell(il)
    requests, _ = await cell.start()
    il.lockout("cell_operator", operator="safety", reason="cell opened")
    _, results = await cell.answer(requests[0], True, {"operator": "M. McMorris"})
    assert cell.loaded == []
    assert results[-1]["verdict"] == "lockout"


async def test_changed_arguments_discard_the_approval():
    il = Interlock.from_file(CELL)
    cell = Cell(il)
    requests, _ = await cell.start()
    # Simulate drift: the held digest no longer matches the call being resumed.
    session = await cell.runner.session_service.get_session(
        app_name="cell", user_id="op-7", session_id=cell.session.id
    )
    key = next(k for k in session.state if k.startswith("interlock:held:"))
    from google.adk.events import Event, EventActions

    await cell.runner.session_service.append_event(
        session,
        Event(author="test", actions=EventActions(state_delta={key: "0" * 64})),
    )
    requests2, results = await cell.answer(requests[0], True, {"operator": "M. McMorris"})
    assert cell.loaded == []
    assert requests2 == []  # ADK does not re-ask a resumed call...
    assert results[-1]["status"] == "blocked_by_interlock"  # ...so it is blocked, not left hanging
    assert "call the tool again" in results[-1]["reason"]
    assert any(r["kind"] == "approval_discarded" for r in il.audit.records)


class TwoCallLlm(BaseLlm):
    """One turn, two calls to the same tool with different arguments."""

    async def generate_content_async(self, llm_request, stream=False):
        last = (llm_request.contents or [])[-1]
        if any(p.function_response for p in last.parts or []):
            parts = [types.Part(text="done")]
        else:
            parts = [
                types.Part(function_call=types.FunctionCall(name="load_program", args={"name": n}))
                for n in ("weld_v2", "paint_v9")
            ]
        yield LlmResponse(content=types.Content(role="model", parts=parts))


async def test_parallel_calls_to_one_tool_are_held_and_answered_separately():
    il = Interlock.from_file(CELL)
    cell = Cell(il)
    cell.runner.app.root_agent.model = TwoCallLlm(model="s")
    requests, _ = await cell.start()
    assert len(requests) == 2 and cell.loaded == []

    def held_name(req):
        return req.args["originalFunctionCall"]["args"]["name"]

    by_name = {held_name(r): r for r in requests}
    answers = [
        types.Part(
            function_response=types.FunctionResponse(
                id=by_name[name].id,
                name=CONFIRM,
                response={"confirmed": ok, "payload": {"operator": "lead"}},
            )
        )
        for name, ok in (("weld_v2", True), ("paint_v9", False))
    ]
    await cell._run(types.Content(role="user", parts=answers))
    assert cell.loaded == ["weld_v2"]
    final = {r["args"]["name"]: r["verdict"] for r in _decisions(il)[-2:]}
    assert final == {"weld_v2": "allow", "paint_v9": "deny"}
