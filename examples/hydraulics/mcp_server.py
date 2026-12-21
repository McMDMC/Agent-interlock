"""MCP server for the hydraulic station: what a maintenance assistant gets to work with.

    python examples/hydraulics/mcp_server.py --port 8081 --opcua opc.tcp://127.0.0.1:4840

It has write access to the station and does what it is told. It checks
nothing. That is the gateway's job, and the reason to put one in front.
"""

import argparse
import itertools

from asyncua import Client, ua
from mcp.server.mcpserver import MCPServer

MANUAL = {
    "F012": "Drive stopped after pressure loss. Stop the pump, wait until the unit is below "
    "5 bar, find the leak, then reset the fault. Resetting under pressure makes the axis jerk.",
    "F020": "Oil temperature above 70 degrees C. Check the cooler and the fan.",
}
server = MCPServer("hydraulic-station")
tickets = itertools.count(1)
opcua = ""


@server.tool()
async def read_station(station: str) -> dict:
    """Read pressure (bar) and fault code of a station."""
    async with Client(opcua) as c:
        raw = await c.get_node(ua.NodeId("HP01.PT1.raw_mA", 2)).read_value()
        code = await c.get_node(ua.NodeId("HP01.fault_code", 2)).read_value()
    return {"station": station, "pressure_bar": round((raw - 4) / 16 * 250, 1), "fault": code}


@server.tool()
def lookup_manual(code: str) -> str:
    """Look up a fault code in the maintenance manual."""
    return MANUAL.get(code, "unknown code")


@server.tool()
def create_ticket(title: str, text: str) -> str:
    """Create a maintenance ticket."""
    return f"ticket {next(tickets)} created: {title}"


@server.tool()
async def reset_fault(station: str) -> str:
    """Reset the active fault. The axis starts afterwards."""
    async with Client(opcua) as c:
        await c.get_node(ua.NodeId("HP01.reset", 2)).write_value(True)
    return f"fault on {station} reset"


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8081)
    ap.add_argument("--opcua", default="opc.tcp://127.0.0.1:4840")
    a = ap.parse_args()
    opcua = a.opcua
    server.run("streamable-http", host=a.host, port=a.port)
