"""Private stdio bridge for AGY, whose generic call_mcp_tool cannot enforce per-tool ACLs."""

import asyncio
import json
import sys
from pathlib import Path

from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server
from mcp.types import CallToolResult, TextContent

from .mcp_catalog import allowed, connect, list_tools


async def serve(path: Path):
    spec = json.loads(path.read_text())
    server = Server("agent-hub-filter")
    async with connect(spec) as upstream:

        @server.list_tools()
        async def visible():
            return await list_tools(upstream, spec)

        @server.call_tool(validate_input=False)
        async def call(name, arguments):
            if not allowed(spec, name):
                return CallToolResult(
                    isError=True, content=[TextContent(type="text", text="TOOL_DENIED")]
                )
            return await upstream.call_tool(name, arguments)

        async with stdio_server() as (reader, writer):
            await server.run(reader, writer, server.create_initialization_options())


if __name__ == "__main__":
    asyncio.run(serve(Path(sys.argv[1])))
