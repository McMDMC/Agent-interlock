"""One tool call through the gateway, for the Docker setup.

docker compose run --rm agent reset_fault '{"station": "HP-01"}'
"""

import asyncio
import json
import os
import sys

from mcp import Client


async def main(tool: str, args: str = "{}") -> int:
    async with Client(os.environ.get("GATEWAY", "http://127.0.0.1:8080/mcp")) as c:
        result = await c.call_tool(tool, json.loads(args))
    print(result.content[0].text)
    return int(bool(result.is_error))


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main(*sys.argv[1:])))
