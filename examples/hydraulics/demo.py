"""The whole story on one machine, without an LLM and without Docker.

    pip install "mcm-agent-interlock[mcp,opcua]"
    python examples/hydraulics/demo.py            # --step: wait for Enter between the parts

Station (OPC UA), MCP server and gateway are separate processes and talk
over real sockets. The "agent" is a fixed list of tool calls: what is shown
is the gateway, and that should not depend on what a model says today.
"""

import asyncio
import contextlib
import logging
import re
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from asyncua import Client as OpcUa
from asyncua import ua
from mcp import Client as Mcp

HERE = Path(__file__).resolve().parent
INTERLOCK = [sys.executable, "-m", "agent_interlock.cli"]
RESET = ("reset_fault", {"station": "HP-01"})


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_for(port: int, process: subprocess.Popen, seconds: float = 20) -> None:
    end = time.monotonic() + seconds
    while time.monotonic() < end and process.poll() is None:
        with contextlib.suppress(OSError), socket.create_connection(("127.0.0.1", port), 1):
            return
        time.sleep(0.05)
    raise TimeoutError(f"nothing listens on port {port}")


class Demo:
    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        self.ports = {n: free_port() for n in ("opcua", "mcp", "gateway")}
        self.opcua = f"opc.tcp://127.0.0.1:{self.ports['opcua']}"
        self.permits, self.audit = tmp / "permits.json", tmp / "audit.jsonl"
        self.processes: list[subprocess.Popen] = []
        self.gateway: subprocess.Popen | None = None

    def start(self, *cmd: object, **kw) -> subprocess.Popen:
        log = open(self.tmp / "processes.log", "a")  # noqa: SIM115 - lives as long as the process
        p = subprocess.Popen([str(c) for c in cmd], stdout=log, stderr=log, **kw)
        self.processes.append(p)
        return p

    def start_plant(self) -> None:
        p = self.start(sys.executable, HERE / "station.py", self.opcua)
        wait_for(self.ports["opcua"], p)
        p = self.start(sys.executable, HERE / "mcp_server.py", "--port", self.ports["mcp"],
                       "--opcua", self.opcua)  # fmt: skip
        wait_for(self.ports["mcp"], p)

    async def use_policy(self, name: str, *options: str) -> None:
        if self.gateway:
            self.gateway.terminate()
            self.gateway.wait()
        text = (HERE / name).read_text().replace("opc.tcp://127.0.0.1:4840", self.opcua)
        policy = self.tmp / name
        policy.write_text(text)
        self.gateway = self.start(
            *INTERLOCK, "mcp-http", "--policy", policy, "--agent", "assistant",
            "--upstream", f"http://127.0.0.1:{self.ports['mcp']}/mcp",
            "--listen", f"127.0.0.1:{self.ports['gateway']}",
            "--permits", self.permits, "--audit", self.audit, *options,
        )  # fmt: skip
        wait_for(self.ports["gateway"], self.gateway)
        await asyncio.sleep(1.0)  # first signal values, first beats of the life counter

    async def bench(self, **values) -> None:
        """Turn the knobs of the simulator: pump, pt1, ps1, plc."""
        async with OpcUa(self.opcua) as c:
            for name, value in values.items():
                await c.get_node(ua.NodeId(f"HP01.sim.{name}", 2)).write_value(value)
        await asyncio.sleep(1.5)  # pressure settles, old values expire

    async def truth(self) -> tuple[float, int]:
        async with OpcUa(self.opcua) as c:
            bar = await c.get_node(ua.NodeId("HP01.sim.true_bar", 2)).read_value()
            return bar, await c.get_node(ua.NodeId("HP01.sim.harm", 2)).read_value()

    async def agent(self, tool: str, args: dict) -> str:
        async with Mcp(f"http://127.0.0.1:{self.ports['gateway']}/mcp") as c:
            result = await c.call_tool(tool, args)
        text = result.content[0].text
        print(f"  agent     {tool} {list(args.values())}")
        text = " ".join(text.replace("Blocked by agent-interlock ", "").split())
        print(f"  {'gateway' if result.is_error else 'server':9} {text}")
        return text

    def operator(self, text: str) -> None:
        """Answers the request named in ``text``, from a shell on the gateway."""
        id_ = re.search(r"P-[0-9a-f]+", text)
        assert id_, f"no request to approve in: {text}"
        cmd = ["permit", "approve", id_[0], "--operator", "m.mustermann"]
        subprocess.run([*INTERLOCK, *cmd, "--permits", str(self.permits)], check=True,
                       capture_output=True)  # fmt: skip
        print(f"  operator  approves {id_[0]}")

    def stop(self) -> None:
        for p in reversed(self.processes):
            p.terminate()
        for p in self.processes:
            p.wait(10)


def headline(text: str) -> None:
    if "--step" in sys.argv and not text.startswith("1."):
        input("\n[Enter] ")
    print(f"\n{text}\n{'-' * len(text)}")


def analysis(name: str) -> None:
    print(f"  $ interlock faults {name}")
    out = subprocess.run([*INTERLOCK, "faults", str(HERE / name)], capture_output=True, text=True)
    lines = out.stdout.splitlines()
    for i, line in enumerate(lines):
        if "DANGEROUS" in line:
            print(f"  {line.strip()}\n      {lines[i + 1].strip()}")
        if line.startswith(("PASS", "FAIL")):
            print(f"  {line}")


async def story(d: Demo) -> int:
    d.start_plant()

    headline("1. One transmitter: the analysis finds a hole")
    analysis("1_one_transmitter.toml")

    headline("2. The same hole on the running station")
    await d.use_policy("1_one_transmitter.toml")
    await d.agent("read_station", {"station": "HP-01"})
    await d.agent("lookup_manual", {"code": "F012"})
    print("  plant     PT1 freezes at 0 bar, then the pump starts")
    await d.bench(pt1="frozen")
    await d.bench(pump=True)
    d.operator(await d.agent(*RESET))
    await d.agent(*RESET)
    await asyncio.sleep(0.3)
    bar, harm = await d.truth()
    print(f"  plant     true pressure {bar:.0f} bar: the axis jerked ({harm}x)")

    headline("3. Second signal and life counter: the analysis passes")
    analysis("2_second_signal.toml")
    analysis("policy.toml")

    headline("4. The same faults again")
    await d.use_policy("policy.toml", "--self-test")  # would not start with the other two
    await d.agent(*RESET)
    for what, knobs in (
        ("PT1 has a broken wire", {"pt1": "wire_break"}),
        ("PT1 is fine again, 140 bar", {"pt1": "ok"}),
        ("pump off, wire to the pressure switch is broken", {"pump": False, "ps1": "open"}),
        ("switch repaired, but the PLC stops while the server answers", {"plc": "frozen"}),
    ):
        print(f"  plant     {what}")
        await d.bench(**{"ps1": "ok", **knobs})
        await d.agent(*RESET)

    headline("5. Everything in order: approved, but the pressure comes back")
    await d.bench(plc="ok")
    d.operator(await d.agent(*RESET))
    print("  plant     someone starts the pump")
    await d.bench(pump=True)
    await d.agent(*RESET)
    print("  plant     pump off again")
    await d.bench(pump=False)
    d.operator(await d.agent(*RESET))
    await d.agent(*RESET)

    headline("6. What is left")
    subprocess.run([*INTERLOCK, "verify-audit", str(d.audit)], check=True)
    await asyncio.sleep(0.3)
    bar, after = await d.truth()
    print(f"axis jerked {harm}x with the first policy, {after - harm}x with the last one")
    return 0 if (harm, after) == (1, 1) else 1


def main() -> int:
    sys.stdout.reconfigure(line_buffering=True)
    logging.getLogger("asyncua").setLevel(logging.ERROR)
    with tempfile.TemporaryDirectory(prefix="hydraulics-") as tmp:
        d = Demo(Path(tmp))
        try:
            return asyncio.run(story(d))
        except BaseException:
            print((Path(tmp) / "processes.log").read_text()[-3000:], file=sys.stderr)
            raise
        finally:
            d.stop()


if __name__ == "__main__":
    raise SystemExit(main())
