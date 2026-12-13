"""Private stdio bridge for AGY, whose generic call_mcp_tool cannot enforce per-tool ACLs."""

import asyncio
import json
import signal
import sys
from contextlib import suppress
from pathlib import Path

from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server
from mcp.types import CallToolResult, TextContent

from .mcp_catalog import allowed, connect, list_tools
from .subproc import drain_cleanups, set_loop_shutdown_deadline

# Shorter inner budgets so the proxy finishes reaping stubborn upstreams inside the outer 2s EOF grace.
_PROXY_EOF_GRACE = 0.5
_PROXY_TERM_GRACE = 0.5
_PROXY_SIGTERM_DEADLINE = 0.3
_STDIN_LINE_LIMIT = 32 * 1024 * 1024


class _AsyncStdinLines:
    """Event-loop-backed stdin line reader so SIGTERM cancels stdio_server() immediately even with open stdin."""

    def __init__(self, reader: asyncio.StreamReader, transport: asyncio.ReadTransport) -> None:
        self._reader = reader
        self._transport = transport

    def __aiter__(self):
        return self

    async def __anext__(self) -> str:
        raw = await self._reader.readline()
        if not raw:
            raise StopAsyncIteration
        return raw.decode("utf-8", errors="replace")

    def close(self) -> None:
        with suppress(OSError):
            self._transport.close()


async def _open_async_stdin() -> _AsyncStdinLines | None:
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader(limit=_STDIN_LINE_LIMIT, loop=loop)
    protocol = asyncio.StreamReaderProtocol(reader, loop=loop)
    try:
        transport, _ = await loop.connect_read_pipe(lambda: protocol, sys.stdin.buffer)
    except (OSError, ValueError, NotImplementedError):
        return None
    return _AsyncStdinLines(reader, transport)


async def serve(path: Path):
    spec = json.loads(path.read_text())
    server = Server("agent-hub-filter")
    loop = asyncio.get_running_loop()
    task = asyncio.current_task()
    sigterm_received = False

    def _on_sigterm() -> None:
        nonlocal sigterm_received
        set_loop_shutdown_deadline(loop.time() + _PROXY_SIGTERM_DEADLINE, loop, reap_grace=0.2)
        if not sigterm_received:
            sigterm_received = True
            if task is not None and not task.done():
                task.cancel()

    with suppress(NotImplementedError, ValueError):
        loop.add_signal_handler(signal.SIGTERM, _on_sigterm)
    try:
        # Keep upstream in the proxy's process group (join_parent_group=True) so outer PGID termination
        # atomically reaps both proxy and upstream even if the proxy is killed directly.
        async with connect(
            spec,
            join_parent_group=True,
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

            async_stdin = await _open_async_stdin()
            try:
                async with stdio_server(stdin=async_stdin) as (reader, writer):  # type: ignore[arg-type]
                    await server.run(reader, writer, server.create_initialization_options())
            finally:
                if async_stdin is not None:
                    async_stdin.close()
    except asyncio.CancelledError:
        if not sigterm_received:
            raise
    finally:
        with suppress(NotImplementedError, ValueError):
            loop.remove_signal_handler(signal.SIGTERM)
        await drain_cleanups()


if __name__ == "__main__":
    asyncio.run(serve(Path(sys.argv[1])))
