"""Private stdio bridge for AGY, whose generic call_mcp_tool cannot enforce per-tool ACLs."""

import asyncio
import json
import os
import signal
import sys
from contextlib import suppress
from pathlib import Path

from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server
from mcp.types import CallToolResult, TextContent

from .mcp_catalog import allowed, connect, list_tools
from .subproc import owned_pgids_lockfree

# Shorter inner budgets so the proxy reaps stubborn upstreams within the outer 2s EOF grace.
_PROXY_EOF_GRACE = 0.5
_PROXY_TERM_GRACE = 0.5


def _on_sigterm(_signum: int, _frame: object) -> None:
    for pgid in owned_pgids_lockfree():
        with suppress(OSError):
            os.killpg(pgid, signal.SIGKILL)
    os._exit(143)


async def serve(path: Path):
    spec = json.loads(path.read_text())
    server = Server("agent-hub-filter")
    prev_handler = None
    installed = False
    with suppress(ValueError):
        prev_handler = signal.signal(signal.SIGTERM, _on_sigterm)
        installed = True
    try:
        async with connect(
            spec,
            eof_grace=_PROXY_EOF_GRACE,
            term_grace=_PROXY_TERM_GRACE,
        ) as upstream:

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
    finally:
        if installed and prev_handler is not None:
            with suppress(ValueError):
                signal.signal(signal.SIGTERM, prev_handler)


if __name__ == "__main__":
    asyncio.run(serve(Path(sys.argv[1])))
