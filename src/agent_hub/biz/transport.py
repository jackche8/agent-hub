"""Thin adapters. Local requests still require business-layer permission checks."""

import asyncio
import json
import sqlite3
from contextlib import asynccontextmanager
from pathlib import Path

from mcp.server.fastmcp import FastMCP
from mcp.types import CallToolResult, TextContent
from starlette.applications import Starlette
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from ..logic.common import Engine, HubError, Object
from ..logic.projects import choose_directory
from .projects import Projects
from .service import AgentOp, HubOp, McpOp, Service, SessionOp


def failure(exc):
    if isinstance(exc, HubError):
        return {"status": "error", "error": exc.payload()}
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
        message = "后端超时，请确认登录及服务状态"
    elif isinstance(exc, (OSError, sqlite3.Error)):
        message = "无法访问 CLI 或本机数据，请确认安装与文件权限"
    else:
        message = f"操作失败 ({type(exc).__name__})"
    return {"status": "error", "error": {"code": "UNAVAILABLE", "message": message}}


def mcp_server(service: Service):
    server = FastMCP(
        "agent-hub",
        log_level="WARNING",
        instructions=(
            "Use agent(op='run',backend='agy' or 'codex',params={'prompt':..., 'preset_id':...}) to delegate. "
            "Continue using send with agent_id. A running result can be polled with wait. "
            "Use op=help for exact parameters. Every ID belongs to this project."
        ),
    )

    async def call(domain, op, backend, params):
        try:
            payload = await service.call(domain, op, backend, params, source="mcp")
        except Exception as exc:
            payload = failure(exc)
        return CallToolResult(
            content=[TextContent(type="text", text=json.dumps(payload, ensure_ascii=False))],
            structuredContent=payload,
            isError=payload.get("status") == "error",
        )

    @server.tool()
    async def agent(op: AgentOp, backend: Engine, params: Object | None = None) -> CallToolResult:
        """Run a task or create, send, wait, cancel and inspect project agents. Use permissions to narrow tools."""
        return await call("agent", op, backend, params)

    @server.tool()
    async def session(
        op: SessionOp, backend: Engine, params: Object | None = None
    ) -> CallToolResult:
        """Switch or compact sessions. rollback takes agent_id and turn_id, returns the original draft."""
        return await call("session", op, backend, params)

    @server.tool()
    async def mcp(op: McpOp, backend: Engine, params: Object | None = None) -> CallToolResult:
        """Inspect project servers and tools or restrict an agent's permissions."""
        return await call("mcp", op, backend, params)

    @server.tool()
    async def hub(op: HubOp, backend: Engine, params: Object | None = None) -> CallToolResult:
        """List models, usage and settings. Manage presets or import global Claude agents."""
        return await call("hub", op, backend, params)

    return server


def http_app(start: Service):
    projects = Projects(start)
    pending_usage: dict[str, asyncio.Task] = {}

    async def quota(service, backend):
        # Changing projects reloads the console. Share only in-flight quota queries,
        # never a prior result, and always read fresh data after completion.
        task = pending_usage.get(backend)
        if not task or task.done():
            task = asyncio.create_task(service.call("hub", "usage", backend, source="console"))
            pending_usage[backend] = task
        try:
            return await asyncio.shield(task)
        finally:
            if task.done() and pending_usage.get(backend) is task:
                pending_usage.pop(backend)

    @asynccontextmanager
    async def lifespan(app):
        try:
            yield
        finally:
            pending = list(pending_usage.values())
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            projects.close()

    async def api(request):
        try:
            if request.headers.get("content-type", "").split(";")[0] != "application/json":
                raise HubError("JSON", "需要 application/json")
            try:
                body = await request.json()
            except ValueError as exc:
                raise HubError("JSON", "请提供有效 JSON") from exc
            if not isinstance(body, dict):
                raise HubError("JSON", "请提供 JSON 对象")
            domain, op = request.path_params["domain"], request.path_params["op"]
            if domain == "operator" and op == "projects":
                return JSONResponse(projects.list())
            if domain == "operator" and op == "project_add":
                return JSONResponse(await projects.add(body.get("path")))
            if domain == "operator" and op == "project_candidates":
                return JSONResponse(
                    projects.candidates(body.get("name"), body.get("size"), body.get("modified"))
                )
            if domain == "operator" and op == "project_pick":
                return JSONResponse({"path": await choose_directory(projects.start.project)})
            service = projects.resolve(request.headers.get("X-Agent-Project"))
            if (
                domain == "hub"
                and op == "usage"
                and body.get("backend") in ("agy", "codex")
                and not body.get("params")
            ):
                result = await quota(service, body["backend"])
            elif domain == "operator" and op == "settings":
                result = await service.operator(body.get("settings"))
            elif domain == "operator" and op.startswith("preset_"):
                result = await service.operator_preset(op, body)
            elif domain == "operator" and op == "tools" and isinstance(body.get("server"), str):
                result = await service.operator_preview(body)
            else:
                result = await service.call(
                    domain, op, body.get("backend"), body.get("params"), source="console"
                )
            return JSONResponse(result)
        except Exception as exc:
            return JSONResponse(failure(exc), status_code=400 if isinstance(exc, HubError) else 503)

    routes = [Route("/api/{domain}/{op}", api, methods=["POST"])]
    web = Path(__file__).parents[1] / "web"
    if web.is_dir():
        routes.append(Mount("/", app=StaticFiles(directory=web, html=True)))
    app = Starlette(routes=routes, lifespan=lifespan)

    async def local_only(request, call_next):
        origin = request.headers.get("origin")
        host = request.headers.get("host", "")
        if request.url.hostname not in ("localhost", "127.0.0.1", "::1") or (
            origin and origin != "http://" + host
        ):
            return JSONResponse({"error": {"message": "仅接受本机同源请求"}}, status_code=403)
        response = await call_next(request)
        response.headers.update(
            {
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": "default-src 'self'; img-src 'self' https:; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'; object-src 'none'; base-uri 'none'",
                "Referrer-Policy": "no-referrer",
            }
        )
        return response

    app.add_middleware(BaseHTTPMiddleware, dispatch=local_only)
    return app
