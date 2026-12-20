"""Call the audit_python_spec tool of `custodes mcp`, the way a coding agent does."""

import sys
import textwrap
from pathlib import Path

import anyio
from mcp import Client
from mcp.client.stdio import StdioServerParameters, stdio_client


async def main(path: str) -> None:
    server = StdioServerParameters(command="custodes", args=["mcp"])
    async with Client(stdio_client(server)) as agent:
        tools = await agent.list_tools()
        print("tools:", ", ".join(tool.name for tool in tools.tools))
        call = await agent.call_tool(
            "audit_python_spec", {"source_code": Path(path).read_text(), "min_mks": 1.0}
        )
    answer = call.structured_content or {}
    steps = answer["next_steps"]
    print("passed:", answer["passed"])
    print("next_steps:", len(steps))
    for number, step in enumerate(steps, start=1):
        print(textwrap.fill(step, 76, initial_indent=f"  {number}. ", subsequent_indent="     "))


anyio.run(main, sys.argv[1])
