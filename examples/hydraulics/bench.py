"""Turn the knobs of the simulated station: break a sensor, start the pump.

docker compose exec station python bench.py pump=on pt1=frozen
    pump = on | off        pt1 = ok | wire_break | frozen
    plc  = ok | frozen     ps1 = ok | open | welded
Without arguments it prints what is really going on.
"""

import asyncio
import logging
import os
import sys

from asyncua import Client, ua


async def main(*settings: str) -> None:
    async with Client(os.environ.get("STATION", "opc.tcp://127.0.0.1:4840")) as c:
        for name, value in (s.split("=", 1) for s in settings):
            node = c.get_node(ua.NodeId(f"HP01.sim.{name}", 2))
            await node.write_value(value == "on" if name == "pump" else value)
        for name in ("true_bar", "harm", "pump", "pt1", "ps1", "plc"):
            value = await c.get_node(ua.NodeId(f"HP01.sim.{name}", 2)).read_value()
            print(f"{name:9} {value:.1f}" if name == "true_bar" else f"{name:9} {value}")


if __name__ == "__main__":
    logging.getLogger("asyncua").setLevel(logging.ERROR)
    asyncio.run(main(*sys.argv[1:]))
