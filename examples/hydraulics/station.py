"""Simulated hydraulic power unit HP-01 behind an OPC UA server.

    python examples/hydraulics/station.py [opc.tcp://127.0.0.1:4840]

What is simulated: a pump that builds up 140 bar, a pressure that decays when
it stops, a 4-20 mA transmitter (PT1), a pressure switch at 4 bar with both
kinds of contact (PS1), the PLC's life counter, and a fault that waits to be
reset. Resetting it starts the axis. Above 5 bar the axis jerks, and
``sim.harm`` counts that.

Everything under ``sim`` is the test bench, not the plant: it breaks sensors
and tells the truth. The gateway must not use it.
"""

import asyncio
import logging
import sys

from asyncua import Server, ua

STEP_S = 0.05
LIMIT_BAR = 5.0


async def main(url: str) -> None:
    server = Server()
    await server.init()
    server.set_endpoint(url.replace("//localhost", "//127.0.0.1"))
    server.set_server_name("Hydraulic station simulator")
    server.set_security_policy([ua.SecurityPolicyType.NoSecurity])  # a simulator on its own network
    ns = await server.register_namespace("urn:agent-interlock:hydraulics")
    assert ns == 2, "node ids in the policies use ns=2"
    root = server.nodes.objects
    # asyncua 3 has methods of their own for nodes with a given id, 2.x does not
    add = getattr(root, "add_object_with_id", root.add_object)
    unit = await add(ua.NodeId("HP01", ns), ua.QualifiedName("HP01", ns))
    add_var = getattr(unit, "add_variable_with_id", unit.add_variable)

    async def node(name: str, value: object, kind: ua.VariantType, writable: bool = False):
        id_, label = ua.NodeId(f"HP01.{name}", ns), ua.QualifiedName(name, ns)
        var = await add_var(id_, label, ua.Variant(value, kind))
        if writable:
            await var.set_writable()
        return var

    real, flag, text = ua.VariantType.Double, ua.VariantType.Boolean, ua.VariantType.String
    pt1 = await node("PT1.raw_mA", 4.0, real)
    ps1_nc = await node("PS1.below_4bar", True, flag)  # closed without pressure
    ps1_no = await node("PS1.above_4bar", False, flag)  # open without pressure
    life = await node("life", 0, ua.VariantType.UInt32)
    fault = await node("fault_code", "F012", text)
    reset = await node("reset", False, flag, writable=True)
    pump = await node("sim.pump", False, flag, writable=True)
    true_bar = await node("sim.true_bar", 0.0, real)
    harm = await node("sim.harm", 0, ua.VariantType.UInt32)
    # ok | wire_break | frozen        ok | open | welded        ok | frozen
    pt1_is = await node("sim.pt1", "ok", text, writable=True)
    ps1_is = await node("sim.ps1", "ok", text, writable=True)
    plc_is = await node("sim.plc", "ok", text, writable=True)

    bar, count, jerks, shown = 0.0, 0, 0, 4.0
    async with server:
        print(f"station: {url}", flush=True)
        while True:
            await asyncio.sleep(STEP_S)
            goal = 140.0 if await pump.read_value() else 0.0
            bar += (goal - bar) * 0.25
            await true_bar.write_value(bar, real)
            if await reset.read_value():
                await reset.write_value(False)
                await fault.write_value("")
                if bar > LIMIT_BAR:
                    jerks += 1
                    await harm.write_value(jerks, ua.VariantType.UInt32)
                    print(f"station: AXIS JERKED, fault reset at {bar:.0f} bar", flush=True)
                else:
                    print(f"station: fault reset at {bar:.1f} bar, axis starts softly", flush=True)
            if await plc_is.read_value() == "frozen":
                continue  # the server keeps answering, the process image stands still
            count += 1
            await life.write_value(count % 2**32, ua.VariantType.UInt32)
            how = await pt1_is.read_value()
            if how != "frozen":
                shown = 0.0 if how == "wire_break" else 4.0 + bar / 250.0 * 16.0
            await pt1.write_value(shown, real)
            how = await ps1_is.read_value()
            stuck = {"open": False, "welded": True}
            await ps1_nc.write_value(stuck.get(how, bar < 4.0))
            await ps1_no.write_value(stuck.get(how, bar > 4.0))


if __name__ == "__main__":
    logging.basicConfig(level=logging.ERROR)
    try:
        asyncio.run(main(sys.argv[1] if len(sys.argv) > 1 else "opc.tcp://127.0.0.1:4840"))
    except KeyboardInterrupt:
        pass
