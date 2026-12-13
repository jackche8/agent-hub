"""Read only project MCP declarations. No endpoint or environment comes from a client."""

import asyncio
import json
import os
import re
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path

import httpx
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamable_http_client

from .common import HubError, Object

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


@asynccontextmanager
async def connect(spec: Object):
    async with AsyncExitStack() as stack:
        if "command" in spec:
            options = StdioServerParameters(**spec)
            errors = stack.enter_context(open(os.devnull, "w"))
            read, write = await stack.enter_async_context(stdio_client(options, errlog=errors))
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
    try:
        async with asyncio.timeout(20), connect(spec) as client:
            return sorted(t.name for t in await list_tools(client, spec))
    except Exception as exc:
        raise HubError(
            "MCP_CONNECT", f"{name} 无法获取工具，请检查项目 MCP 设置和服务状态"
        ) from exc
