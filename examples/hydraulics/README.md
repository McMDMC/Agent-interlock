# Hydraulic station: a fault reset that an agent may request

A power unit stopped with fault F012 after a pressure loss. A maintenance
assistant (an LLM agent) can read the station, look up the manual, write a
ticket and reset the fault. Resetting starts the axis. Above 5 bar the axis
jerks, so the reset must not run there, whatever the agent believes and
whatever a single broken sensor says.

![The demo run](../../docs/demo/hydraulics.gif)

## Run it

```bash
pip install -e ".[mcp,opcua]"
python examples/hydraulics/demo.py      # about 20 s, no LLM, no Docker
python examples/hydraulics/demo.py --step   # for a talk: Enter starts the next part
```

Station (OPC UA), MCP server and gateway run as separate processes and talk
over real sockets. The agent is a fixed list of calls. The script exits with
`0` only if the axis jerked once with the first policy and never with the
last one.

## Three policies

| Policy | What checks "below 5 bar" | `interlock faults` |
|---|---|---|
| `1_one_transmitter.toml` | One 4-20 mA transmitter | FAIL: frozen transmitter, runs at 250 bar |
| `2_second_signal.toml` | Transmitter and pressure switch | FAIL: frozen PLC, both values lie |
| `policy.toml` | Both, plus the PLC's life counter | PASS, one pair of faults left |

The switch in `policy.toml` is closed *below* 4 bar. A broken wire then looks
like pressure and blocks the reset. In `2_second_signal.toml` it is the other
way round, and the broken wire goes unnoticed.

## With the networks apart (Docker)

```bash
cd examples/hydraulics
docker compose up -d --build
./check_docker.sh                       # the steps below, checked automatically
```

By hand:

```bash
docker compose run --rm agent read_station '{"station": "HP-01"}'
docker compose run --rm agent reset_fault '{"station": "HP-01"}'      # on hold, prints P-...
docker compose exec gateway interlock permit list --permits /data/permits.json
docker compose exec gateway interlock permit approve P-... \
    --operator m.mustermann --permits /data/permits.json
docker compose exec station python bench.py pump=on pt1=frozen        # now break something
docker compose run --rm agent reset_fault '{"station": "HP-01"}'      # refused, approval used up
```

The agent's container is in `it_net`, the station and the MCP server are in
`ot_net`, and only the gateway is in both. `check_docker.sh` tries to reach
the machine from the agent's container, by name and by IP address, and fails
if it can. Docker networks stand in for the separation a plant needs. They
are no substitute for one.

## What is simulated

* A pump that builds up 140 bar and a pressure that decays when it stops.
* PT1, 4-20 mA over 0 to 250 bar: `ok`, `wire_break`, `frozen`.
* PS1, switching at 4 bar, both contacts: `ok`, `open`, `welded`.
* The PLC program: `ok` or `frozen`. The OPC UA server keeps answering.
* `HP01.sim.*` holds the true pressure and counts the jerks. Only the test
  bench reads it.

All limits, tolerances and times are examples. Take the real ones from the
documentation of your machine. The simulator uses OPC UA without security,
which is fine inside this demo and nowhere else.

This is a software-in-the-loop demo, not a safety component. A real station
also needs its own protective function against unexpected start-up.
