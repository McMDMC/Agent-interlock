# Google ADK (tested against google-adk 2.16.0)

One plugin on the `App` gates every tool of every agent. A blocked call
returns its reason to the model as the tool result, so the agent can
re-plan.

```python
from google.adk.apps import App
from agent_interlock.adapters.adk import InterlockPlugin

app = App(name="robot_cell", root_agent=agent, plugins=[InterlockPlugin(il)])
```

The plugin also closes the loop *after* a call, the way a safety circuit does:

| ADK hook | What the interlock does |
|---|---|
| `before_tool_callback` | Policy check. Blocked calls never reach the tool. |
| `after_tool_callback` | Runs the tool's `trip` rules on its result. A trip latches the E-stop; the model gets the result with the reason attached. |
| `on_tool_error_callback` | Logs the fault. If the tool's class is in `estop_on_fault` (default `actuate`), latches the E-stop and returns a fault result. Other faults re-raise as before. |

ADK runs `after_tool_callback` even when a before-callback blocked the call.
Trips are only evaluated for calls the interlock let through and that
returned normally, so a blocked call cannot trip a false E-stop
(`tests/test_adk_e2e.py` runs this through a real ADK Runner with a scripted model).

```toml
[[tools.read_sensor.trip]]
name = "light_curtain"
when = { sensor = "light_curtain" }   # only for this sensor; keys must be declared params
field = "value"                       # dotted path into the result, e.g. "reading.force_n"
in = ["breached", "fault"]            # and/or min = ..., max = ...
```

A missing field, or a non-numeric value for a `min`/`max` trip, also trips.
That is normally-closed wiring: no signal is a stop signal. Trips latch in
observe mode too, like every E-stop.

Per-agent alternative (gate only, no trips/faults):
`LlmAgent(before_tool_callback=before_tool_callback(il))`.
For a full runnable example, see `examples/adk_robot_agent.py` (needs `pip install -e ".[adk]"`
and a Gemini API key or Vertex AI). `CELL_LIGHT_CURTAIN=breached` simulates a broken beam.

## Spend ceiling for ADK (tested against google-adk 2.16.0)

A cost budget works like a fuse. It trips once per session, and every charge and refusal goes into the same hash-chained audit trail as the tool decisions.

```python
from google.adk.agents import RunConfig
from agent_interlock.budget import Budget, Price, PriceTable
from agent_interlock.adapters.adk_budget import BudgetPlugin

prices = PriceTable(
    {"gemini-2.5-flash": Price(input=0.30, output=2.50, cached_input=0.03)}
)  # EUR / 1M tokens
budget = Budget(max_eur=0.50, prices=prices, audit=il.audit)  # same chain as the interlock
app = App(name="cell", root_agent=agent, plugins=[InterlockPlugin(il), BudgetPlugin(budget)])
# keep ADK's own call limit as a second, independent stop
runner.run_async(..., run_config=RunConfig(max_llm_calls=50))
```

- **Fails closed.** A model that isn't in the price table is refused before it is called, unless you set an explicit `default=` price. A response without usage numbers trips the session.
- **One scope per root session.** `AgentTool` sub-agents inherit it through session state, so their spend counts against the same ceiling. `AgentTool(include_plugins=False)` runs without the plugin, so don't use it under a budget.
- **Overshoot is at most one call.** The check runs before a call and the charge after it. The `budget_exceeded` record holds the exact `spent_eur`, `max_eur` and `scope`.
- Streamed partial chunks are skipped, so nothing is counted twice. Prices are yours to keep current: check your provider's price list.


---
[← README](../README.md)
