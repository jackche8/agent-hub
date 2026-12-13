"""Read only project MCP declarations. No endpoint or environment comes from a client."""

import asyncio
import json
import logging
import os
import re
import subprocess
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from pathlib import Path

import anyio
import anyio.lowlevel
import httpx
import mcp.types as mcp_types
from anyio.streams.memory import MemoryObjectReceiveStream, MemoryObjectSendStream
from anyio.streams.text import TextReceiveStream
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.message import SessionMessage

from .common import HubError, Object
from .subproc import (
    await_or_shutdown,
    close_owned_anyio_process,
    is_loop_shutting_down,
    spawn_anyio_process,
    track_cleanup,
)

logger = logging.getLogger(__name__)

_DEFAULT_STDIO_ENV_VARS = ("HOME", "LOGNAME", "PATH", "SHELL", "TERM", "USER")
PROCESS_TERMINATION_TIMEOUT = 2.0

FILES = (".mcp.json", ".agents/mcp_config.json")
MANAGERS = {"agent-hub", "agy-hub", "agy-mcp", "antigravity-mcp", "codex-hub", "codex-mcp"}
NAME = re.compile(r"^[a-zA-Z0-9_-]{1,128}$")


def recursive(name: str, command: str, args: list[str]) -> bool:
    for i, part in enumerate([name, command, *args]):
        if i >= 3 and args[i - 3] in ("--project", "--as"):
            continue
        for token in part.split():
            stem = Path(token).name.lower().replace("_", "-").removesuffix(".exe")
            if stem.split(".")[0] in MANAGERS:
                return True
    return False


def read_catalog(project: Path) -> tuple[Object, set[str]]:
    """AGY workspace entries take precedence, including disabled declarations."""
    catalog: Object = {}
    workspace = set()
    for file in FILES:
        path = project / file
        if not path.exists():
            continue
        if not path.resolve().is_relative_to(project):
            raise HubError("PROJECT_SCOPE", f"{file} 指向项目外")
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
            entries = doc.get("mcpServers") if isinstance(doc, dict) else None
        except (OSError, ValueError) as exc:
            raise HubError("CATALOG", f"无法解析 {file}，请检查 JSON") from exc
        if not isinstance(entries, dict):
            raise HubError("CATALOG", f"{file} 需要 mcpServers 对象")
        for name, raw in entries.items():
            if not NAME.fullmatch(name) or not isinstance(raw, dict):
                raise HubError(
                    "CATALOG", f"{file} 的服务名称或内容无效，预期字母、数字、_ 或 - 和对象"
                )
            # Include managers and aliases: AGY may start them even when Hub excludes them.
            if file == ".agents/mcp_config.json" and raw.get("disabled") is not True:
                workspace.add(name)
            catalog.pop(name, None)
            if raw.get("disabled") or raw.get("enabled") is False:
                continue
            command, url = raw.get("command", ""), raw.get("url", "")
            args = raw.get("args", [])
            if not isinstance(args, list) or not all(isinstance(x, str) for x in args):
                raise HubError("CATALOG", f"{name}.args 需要字符串数组")
            if not isinstance(command, str) or not isinstance(url, str):
                raise HubError("CATALOG", f"{name} 的 command 或 url 必须是字符串")
            if recursive(name, command, args):
                continue
            if bool(command) == bool(url):
                raise HubError("CATALOG", f"{name} 需要 command 或 url，限一种")
            if command:
                if not isinstance(raw.get("cwd", "."), str):
                    raise HubError("CATALOG", f"{name}.cwd 需要目录字符串")
                cwd = (project / raw.get("cwd", ".")).resolve()
                for i, arg in enumerate(args):
                    if arg == "--project" or arg.startswith("--project="):
                        dest = (
                            (args[i + 1 : i + 2] or [""])[0]
                            if arg == "--project"
                            else arg.split("=", 1)[1]
                        )
                        if not dest or (cwd / dest).resolve() != project:
                            raise HubError("PROJECT_SCOPE", f"{name} 的 --project 与当前项目不符")
                spec = {
                    "command": command,
                    "args": args,
                    "env": raw.get("env", {}),
                    "cwd": str(cwd),
                }
            else:
                spec = {"url": url, "http_headers": raw.get("headers", raw.get("http_headers", {}))}
            mapping = spec.get("env", spec.get("http_headers"))
            if not isinstance(mapping, dict) or not all(
                isinstance(v, str) for v in mapping.values()
            ):
                raise HubError("CATALOG", f"{name} 的环境变量或标头需要字符串值")
            for key in ("enabled_tools", "disabled_tools"):
                if key in raw:
                    if not isinstance(raw[key], list) or not all(
                        isinstance(x, str) and x for x in raw[key]
                    ):
                        raise HubError("CATALOG", f"{name}.{key} 需要工具名称数组")
                    spec[key] = raw[key]
            catalog[name] = spec
    return catalog, workspace


def workspace_conflict(
    workspace: set[str], servers: Object, project: Path | None = None
) -> Object | None:
    # AGY 1.5.30 can start workspace commands despite a disabled private namesake.
    if excluded := workspace.difference(servers):
        location = (
            str(project / ".agents/mcp_config.json")
            if project is not None
            else ".agents/mcp_config.json"
        )
        return HubError(
            "AGY_MCP_CONFLICT",
            f"AGY 可能直接启动 {location} 中被排除的服务：{', '.join(sorted(excluded))}。"
            "请移出该文件或改用仅在 .mcp.json 中声明。",
        ).payload()
    return None


def check_workspace(workspace: set[str], servers: Object, project: Path | None = None):
    if conflict := workspace_conflict(workspace, servers, project):
        raise HubError(conflict["code"], conflict["message"])


def allowed(spec: Object, tool: str) -> bool:
    return tool not in spec.get("disabled_tools", []) and (
        "enabled_tools" not in spec or tool in spec["enabled_tools"]
    )


def _stdio_env(extra: dict[str, str] | None) -> dict[str, str]:
    env: dict[str, str] = {}
    for key in _DEFAULT_STDIO_ENV_VARS:
        val = os.environ.get(key)
        if val is not None and not val.startswith("()"):
            env[key] = val
    if extra:
        env.update(extra)
    return env


@asynccontextmanager
async def owned_stdio_client(
    spec: Object,
    *,
    join_parent_group: bool = False,
    eof_grace: float = PROCESS_TERMINATION_TIMEOUT,
    term_grace: float = PROCESS_TERMINATION_TIMEOUT,
):
    """MCP stdio transport mirroring SDK 1.30.0 stdio_client, with three deliberate differences:
    1. Process launch flows through logic.subproc.spawn_anyio_process (new session + PGID ownership
       by default; join_parent_group=True keeps filter_mcp's upstream inside the proxy's PGID).
    2. Cleanup uses logic.subproc.close_owned_anyio_process, tightening EOF/TERM grace to shared
       shutdown/reap deadlines on service stop (and allowing shorter budgets for filter_mcp).
    3. Once closing=True (after exiting yield), stdout_reader actively discards late messages/bytes
       to drain stdout and suppresses post-close read/parse/write exceptions so shutdown never stalls.
    """
    read_stream_writer: MemoryObjectSendStream[SessionMessage | Exception]
    read_stream: MemoryObjectReceiveStream[SessionMessage | Exception]
    write_stream: MemoryObjectSendStream[SessionMessage]
    write_stream_reader: MemoryObjectReceiveStream[SessionMessage]
    read_stream_writer, read_stream = anyio.create_memory_object_stream(0)
    write_stream, write_stream_reader = anyio.create_memory_object_stream(0)

    encoding = str(spec.get("encoding", "utf-8"))
    errors = str(spec.get("encoding_error_handler", "strict"))
    args = list(spec.get("args") or [])
    env = _stdio_env(spec.get("env"))
    cwd = spec.get("cwd")

    try:
        process = await spawn_anyio_process(
            [spec["command"], *args],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=env,
            cwd=cwd,
            join_parent_group=join_parent_group,
        )
    except OSError:
        with anyio.CancelScope(shield=True):
            await read_stream.aclose()
            await write_stream.aclose()
            await read_stream_writer.aclose()
            await write_stream_reader.aclose()
        raise

    closing = False
    transport_failed = False

    async def stdout_reader() -> None:
        nonlocal transport_failed
        assert process.stdout, "Opened process is missing stdout"

        try:
            async with read_stream_writer:
                buffer = ""
                async for chunk in TextReceiveStream(
                    process.stdout,
                    encoding=encoding,
                    errors=errors,
                ):
                    if closing:
                        continue
                    lines = (buffer + chunk).split("\n")
                    buffer = lines.pop()

                    for line in lines:
                        if closing:
                            break
                        try:
                            message = mcp_types.JSONRPCMessage.model_validate_json(line)
                        except Exception as exc:
                            logger.exception("Failed to parse JSONRPC message from server")
                            await read_stream_writer.send(exc)
                            continue

                        session_message = SessionMessage(message)
                        await read_stream_writer.send(session_message)
        except anyio.ClosedResourceError:
            if closing:
                with suppress(anyio.ClosedResourceError, anyio.BrokenResourceError, OSError):
                    async for _chunk in process.stdout:
                        pass
            await anyio.lowlevel.checkpoint()
        except Exception:
            if closing:
                with suppress(anyio.ClosedResourceError, anyio.BrokenResourceError, OSError):
                    async for _chunk in process.stdout:
                        pass
                await anyio.lowlevel.checkpoint()
                return
            transport_failed = True
            raise

    async def stdin_writer() -> None:
        nonlocal transport_failed
        assert process.stdin, "Opened process is missing stdin"

        try:
            async with write_stream_reader:
                async for session_message in write_stream_reader:
                    raw = session_message.message.model_dump_json(by_alias=True, exclude_none=True)
                    await process.stdin.send((raw + "\n").encode(encoding=encoding, errors=errors))
        except anyio.ClosedResourceError:
            await anyio.lowlevel.checkpoint()
        except Exception:
            if not closing:
                transport_failed = True
                raise

    async with anyio.create_task_group() as tg, process:
        tg.start_soon(stdout_reader)
        tg.start_soon(stdin_writer)
        try:
            yield read_stream, write_stream
        finally:
            closing = True
            with anyio.CancelScope(shield=True):
                # Wake stdout_reader (if stalled on an unconsumed read_stream) so it drains stdout
                # during shutdown, and stop stdin_writer before closing stdin.
                with suppress(Exception):
                    await read_stream.aclose()
                with suppress(Exception):
                    await write_stream.aclose()
                with suppress(Exception):
                    await write_stream_reader.aclose()
                cleanup = track_cleanup(
                    close_owned_anyio_process(
                        process,
                        eof_grace=eof_grace,
                        term_grace=term_grace,
                        immediate_kill=transport_failed,
                        owned_group=not join_parent_group,
                    )
                )
                try:
                    await asyncio.shield(cleanup)
                finally:
                    if process.stdout is not None:
                        with suppress(Exception):
                            await process.stdout.aclose()
                    with suppress(Exception):
                        await read_stream_writer.aclose()


@asynccontextmanager
async def connect(
    spec: Object,
    *,
    join_parent_group: bool = False,
    eof_grace: float = PROCESS_TERMINATION_TIMEOUT,
    term_grace: float = PROCESS_TERMINATION_TIMEOUT,
):
    async with AsyncExitStack() as stack:
        if "command" in spec:
            read, write = await stack.enter_async_context(
                owned_stdio_client(
                    spec,
                    join_parent_group=join_parent_group,
                    eof_grace=eof_grace,
                    term_grace=term_grace,
                )
            )
        else:
            http = await stack.enter_async_context(httpx.AsyncClient(headers=spec["http_headers"]))
            read, write, _ = await stack.enter_async_context(
                streamable_http_client(spec["url"], http_client=http)
            )
        session = await stack.enter_async_context(ClientSession(read, write))
        await session.initialize()
        yield session


async def list_tools(session: ClientSession, spec: Object):
    result, cursor = [], None
    while True:
        page = await session.list_tools(cursor=cursor)
        result.extend(t for t in page.tools if allowed(spec, t.name))
        cursor = page.nextCursor
        if not cursor:
            return result


async def discover(name: str, spec: Object) -> list[str]:
    async def _run() -> list[str]:
        async with asyncio.timeout(20), connect(spec) as client:
            return sorted(t.name for t in await list_tools(client, spec))

    try:
        return await await_or_shutdown(_run())
    except asyncio.CancelledError:
        if is_loop_shutting_down():
            raise HubError("SERVICE_DRAINING", "服务正在停机，已中止工具探测") from None
        raise
    except HubError:
        raise
    except Exception as exc:
        raise HubError(
            "MCP_CONNECT", f"{name} 无法获取工具，请检查项目 MCP 设置和服务状态"
        ) from exc
