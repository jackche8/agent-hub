"""Read only project MCP declarations. No endpoint or environment comes from a client."""

import asyncio
import codecs
import json
import os
import re
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from pathlib import Path

import anyio
import httpx
import mcp.types as mcp_types
from anyio.streams.memory import MemoryObjectReceiveStream, MemoryObjectSendStream
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.message import SessionMessage

from .common import HubError, Object
from .subproc import (
    await_or_shutdown,
    close_owned_process,
    is_loop_shutting_down,
    spawn_async,
    track_cleanup,
)

_DEFAULT_STDIO_ENV_VARS = ("HOME", "LOGNAME", "PATH", "SHELL", "TERM", "USER")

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
async def owned_stdio_client(spec: Object):
    """MCP stdio transport launched via logic.subproc so PGID ownership and shutdown convergence apply."""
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
        proc = await spawn_async(
            spec["command"],
            *args,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            env=env,
            cwd=cwd,
        )
    except OSError:
        with anyio.CancelScope(shield=True):
            for stream in (read_stream, write_stream, read_stream_writer, write_stream_reader):
                with suppress(Exception):
                    await stream.aclose()
        raise

    async def stdout_reader() -> None:
        assert proc.stdout is not None
        decoder = codecs.getincrementaldecoder(encoding)(errors)
        buf = ""
        try:
            async with read_stream_writer:
                while True:
                    chunk = await proc.stdout.read(65536)
                    if not chunk:
                        tail = decoder.decode(b"", final=True)
                        if tail:
                            buf += tail
                        if buf.strip():
                            try:
                                msg = mcp_types.JSONRPCMessage.model_validate_json(buf)
                                await read_stream_writer.send(SessionMessage(msg))
                            except Exception as exc:
                                await read_stream_writer.send(exc)
                        break
                    buf += decoder.decode(chunk)
                    lines = buf.split("\n")
                    buf = lines.pop()
                    for line in lines:
                        if not line:
                            continue
                        try:
                            msg = mcp_types.JSONRPCMessage.model_validate_json(line)
                        except Exception as exc:
                            await read_stream_writer.send(exc)
                            continue
                        await read_stream_writer.send(SessionMessage(msg))
        except (anyio.ClosedResourceError, asyncio.CancelledError):
            return

    async def stdin_writer() -> None:
        assert proc.stdin is not None
        try:
            async with write_stream_reader:
                async for session_message in write_stream_reader:
                    raw = session_message.message.model_dump_json(by_alias=True, exclude_none=True)
                    proc.stdin.write((raw + "\n").encode(encoding=encoding, errors=errors))
                    await proc.stdin.drain()
        except (
            anyio.ClosedResourceError,
            BrokenPipeError,
            ConnectionResetError,
            OSError,
            asyncio.CancelledError,
        ):
            return

    reader_task = asyncio.create_task(stdout_reader())
    writer_task = asyncio.create_task(stdin_writer())
    try:
        yield read_stream, write_stream
    finally:
        reader_task.cancel()
        writer_task.cancel()
        cleanup = track_cleanup(close_owned_process(proc, eof_grace=0.5, term_grace=1.0))
        with anyio.CancelScope(shield=True):
            await asyncio.gather(reader_task, writer_task, return_exceptions=True)
            await asyncio.shield(cleanup)
            for stream in (read_stream, write_stream, read_stream_writer, write_stream_reader):
                with suppress(Exception):
                    await stream.aclose()


@asynccontextmanager
async def connect(spec: Object):
    async with AsyncExitStack() as stack:
        if "command" in spec:
            read, write = await stack.enter_async_context(owned_stdio_client(spec))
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
