# Fault analysis: `interlock faults`

"No fault reset above 5 bar" is a good rule until the pressure transmitter
freezes at 0 bar. Then the rule says yes at 140. `interlock faults` looks for
such holes before the machine does. It breaks every input of a policy, one at
a time, and reports the worst true value at which the call would still run.

```console
$ interlock faults examples/hydraulics/1_one_transmitter.toml
...
reset_fault
  needs pressure <= 5 bar, proven by 1 of 1 signals
    9 wrong arguments refused
    2 latches against an approved call refused
  signal faults:
      pt1: wire break (0 mA)                      refused  signal:pt1
      ...
  DANGEROUS  pt1: frozen or wrong by an offset
      runs at 250 bar (allowed: pressure <= 5 bar): pt1 shows 0 bar

FAIL: 1 dangerous of 60 faults and wrong calls
```

The policy runs in the real engine, the one the gateway uses. No LLM is
involved, no machine is needed, and the result is the same every time.

## What gets broken

| Group | Faults |
|---|---|
| Arguments | Just beyond each limit, `NaN`, infinite, an integer no float can hold, wrong type, missing, undeclared; a target inside or on the edge of a keep-out zone; an agent that is not on the list |
| Signals | Wire break, failure signal, short circuit, frozen or offset value, welded or stuck contact, value too old, timestamp in the future, no value, `NaN`, text, flagged bad by the source |
| Common source | All signals of one source frozen at once while their timestamps stay fresh |
| Two faults | Every pair whose first fault nobody would notice |
| Latches | E-stop or lockout set while an approval is waiting |
| Trips, pose | Readings beyond the trip limit, no reading; robot pose missing, old or incomplete |

The operator always says yes in this analysis. They look at the same broken
sensor as the policy, so their approval is no protection against it.

## Reading the result

| Outcome | Meaning | Fails? |
|---|---|---|
| `refused` | The call does not run. The rule that stopped it is named. | no |
| `dangerous` | The call runs although a condition or limit is violated. | yes |
| `open` | An actuator argument has no limit, or a faulting tool does not latch the E-stop. | yes |
| `untested` | No valid call could be built. Give the param an `example`. | yes |
| `residual` | The call runs, but only after two independent faults, the first one unnoticed. | no |

"Nobody notices it before" marks a fault that changes nothing as long as the
machine is in order. Such a fault can sit there for years until the second
one arrives. A periodic function test of that sensor is the answer to it, and
the list tells you which sensors need one.

Exit code `0` is a pass, `1` a policy that failed or did not load. `-v` lists
every single case, `--json` prints them for a machine, `--markdown FILE`
writes a table to put next to the risk assessment.

## Two signals through one PLC

[`2_second_signal.toml`](../examples/hydraulics/2_second_signal.toml) adds a
pressure switch, and the frozen transmitter is caught: the two contradict each
other. The analysis still fails:

```
  DANGEROUS  source 'shared': all values frozen, timestamps fresh
      runs at 250 bar (allowed: pressure <= 5 bar): every value of 'shared' still shows 0 bar
```

Both values come through one PLC. When its program stops, the OPC UA server
may go on answering with the last values and a current timestamp. Signals
therefore belong to one common source unless the policy gives them different
`source` names. A `heartbeat` signal closes the hole: a counter in the PLC
program that has to keep changing. With it,
[`policy.toml`](../examples/hydraulics/policy.toml) passes. One pair of
faults remains and is listed as residual.

## How it finds the worst case

To the engine, a reading is a range: the pressures that are possible given
the value, the tolerance and the end of the measuring range. The analysis
looks for a true value that violates the condition and still gets the call
through. Working signals show what they would show at that value. The broken
one shows whatever the fault allows.

The answer can only change at finitely many points: limits, switching points
and range ends, each shifted by the tolerances. Those are all checked, so
within this model a single fault that lets a call through is found. The claim
is tested, not proven: `tests/test_faults_random.py` builds random policies,
breaks their signals at random and compares every call that runs with the
report. During development that comparison did find a miss (a stuck switch
with its own tolerance), which is fixed.

## In CI and before the gateway starts

```bash
interlock faults policies/cell.toml --markdown faults.md    # exit code 1 stops the pipeline
interlock mcp-http --policy policies/cell.toml --self-test --upstream ...
```

`--self-test` (`mcp-proxy`, `mcp-http`, `ros2`) runs the analysis first and
does not start with a policy that fails. A reload with `SIGHUP` is held to
the same test, and the old policy stays if the new one fails.

A later release may know more faults than this one. A policy that passes in
1.1 can then fail `--self-test` in 1.2. The verdicts on tool calls stay under
the [1.x promise](stability.md).

## What it cannot tell you

* **It is not an FMEA** and says nothing about how likely a fault is, what
  harm follows, or which Performance Level you reach. It answers one question
  of such an analysis for one component: does this fault let the call through?
* **A source that lies consistently passes.** Someone who controls the PLC or
  the OPC UA server can fake both signals and the counter.
* **Wrong entries stay wrong.** A mistyped scale, a tolerance taken from the
  wrong data sheet, or two `source` names for sensors on one power supply
  give a wrong answer.
* The state is checked when the call is decided. It can change before the
  tool acts.
* Three or more independent faults are not analysed. The robot pose has one
  source, so a frozen pose is not detected.

The machine's own protective functions stay in charge. See
[COMPLIANCE.md](../COMPLIANCE.md).

## What exists elsewhere

Gates that read live machine values are not new, and neither are approvals or
hash-chained logs. The closest projects we found, going by their public
documentation in December 2026:

| | [otgate](https://github.com/alikup-ai/otgate) | [plcgate](https://github.com/249384428-cpu/plcgate) | [safe-agentic-mcp-opcua](https://github.com/nikspolaroid/safe-agentic-mcp-opcua) | [Veto](https://veto.so/use-cases/manufacturing-agents) | agent-interlock |
|---|---|---|---|---|---|
| Rules on live values | yes | yes | machine states | yes | yes |
| State checked again after an approval | yes | yes | yes | not mentioned | yes |
| Hash-chained log | not mentioned | yes | yes | not mentioned | yes |
| Two signals compared, wire break detected | not mentioned | not mentioned | not mentioned | not mentioned | yes |
| Policy tested against broken sensors | not mentioned | not mentioned | not mentioned | not mentioned | yes |

Testing agent policies is a field of its own, for example
[Gauntlet](https://github.com/NSEVEjk0/gauntlet), which attacks the policy
through the agent's requests. We found no tool that breaks the sensors behind
the policy. If you know one, please open an issue.

---
[← README](../README.md)
