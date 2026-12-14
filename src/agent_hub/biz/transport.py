"""Thin adapters. Local requests still require business-layer permission checks."""

import asyncio
import hmac
import importlib.metadata
import os
import secrets
import sqlite3
import sys
from contextlib import asynccontextmanager, suppress
from pathlib import Path

from starlette.applications import Starlette
from starlette.datastructures import MutableHeaders
from starlette.requests import Request
from starlette.responses import JSONResponse, StreamingResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from ..logic.common import HubError, Object
from ..logic.projects import choose_directory
from .projects import Projects
from .service import OPS, Service

_SECURITY_HEADERS: tuple[tuple[str, str], ...] = (
    ("X-Content-Type-Options", "nosniff"),
    (
        "Content-Security-Policy",
        "default-src 'self'; img-src 'self' https:; style-src 'self' 'unsafe-inline'; "
        "frame-ancestors 'none'; object-src 'none'; base-uri 'none'",
    ),
    ("Referrer-Policy", "no-referrer"),
)


def _package_version() -> str:
    try:
        return importlib.metadata.version("agent-hub")
    except importlib.metadata.PackageNotFoundError:
        return "0.1.0"


def _release_commit() -> str | None:
    """Read the installed commit stamp once at startup (immutable for this process lifetime)."""
    stamp = Path(sys.prefix) / "agent-hub-release"
    try:
        lines = stamp.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    first = lines[0].strip() if lines else ""
    return first or None


def _write_token_file(path: Path, token: str) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(token)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
        raise


def _error_status(exc: Exception) -> int:
    if isinstance(exc, HubError):
        if exc.code == "AGENT_BUSY":
            return 409
        if exc.code in ("SERVICE_DRAINING", "CANCEL_TIMEOUT", "STORAGE_UNAVAILABLE"):
            return 503
        if exc.code in ("INVALID_TOKEN", "PROJECT_NOT_REGISTERED"):
            return 403
        return 400
    return 503


class _LocalOnlyMiddleware:
    """Pure ASGI loopback/same-origin guard and security header injector (zero SSE buffering)."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        request = Request(scope, receive)
        origin = request.headers.get("origin")
        host = request.headers.get("host", "")
        if request.url.hostname not in ("localhost", "127.0.0.1", "::1") or (
            origin and origin != "http://" + host
        ):
            resp = JSONResponse({"error": {"message": "仅接受本机同源请求"}}, status_code=403)
            await resp(scope, receive, send)
            return

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers.setdefault("Cache-Control", "no-store")
                for key, value in _SECURITY_HEADERS:
                    headers[key] = value
            await send(message)

        await self.app(scope, receive, send_with_headers)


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


def http_app(
    start: Service,
    *,
    token: str | None = None,
    write_token: bool = True,
):
    projects = Projects(start)
    auth_token = token if token is not None else secrets.token_hex(32)
    token_path = projects.start.data / "service.token"
    version = _package_version()
    release_commit = _release_commit()
    server_pid = os.getpid()
    pending_shared: dict[tuple[str, str, str], asyncio.Task] = {}
    pending_probes: set[asyncio.Task] = set()
    probes_shutting_down = False
    probes_shutdown_event = asyncio.Event()

    def health_payload() -> Object:
        r = projects.runner
        return {
            "status": "ok",
            "draining": r.draining,
            "running_turns": r.running_turns,
            "active_ops": r.active_ops,
            "pending_finishes": r.pending_finishes,
            "pooled_processes": r.pooled_processes,
            "version": version,
            "commit": release_commit,
            "boot_id": projects.events.boot_id,
            "pid": server_pid,
        }

    def require_internal_token(request: Request) -> None:
        provided = request.headers.get("X-Agent-Token", "")
        if not provided or not hmac.compare_digest(provided, auth_token):
            raise HubError("INVALID_TOKEN", "内部接口令牌无效或已轮换")

    async def parse_json_body(request: Request) -> Object:
        if request.headers.get("content-type", "").split(";")[0] != "application/json":
            raise HubError("JSON", "需要 application/json")
        try:
            body = await request.json()
        except ValueError as exc:
            raise HubError("JSON", "请提供有效 JSON") from exc
        if not isinstance(body, dict):
            raise HubError("JSON", "请提供 JSON 对象")
        return body

    async def _await_probe_or_shutdown(task: asyncio.Task, *, cancel_on_client_cancel: bool):
        """Await a probe task without blocking HTTP shutdown while its CLI cleans up in lifespan."""
        waiter = asyncio.shield(task)
        shutdown_waiter = asyncio.create_task(probes_shutdown_event.wait())
        try:
            done, _ = await asyncio.wait(
                {waiter, shutdown_waiter}, return_when=asyncio.FIRST_COMPLETED
            )
            if waiter in done:
                return await waiter
            raise HubError("SERVICE_DRAINING", "服务正在停机，已中止探测请求")
        except asyncio.CancelledError:
            if probes_shutting_down:
                raise HubError("SERVICE_DRAINING", "服务正在停机，已中止探测请求") from None
            if cancel_on_client_cancel and not task.done():
                task.cancel()
                with suppress(BaseException):
                    await task
            raise
        finally:
            for t in (waiter, shutdown_waiter):
                if not t.done():
                    t.cancel()
            await asyncio.gather(waiter, shutdown_waiter, return_exceptions=True)

    async def run_shared_probe(project_key: str, kind: str, backend: str, factory):
        # Share only in-flight CLI catalog/quota queries within the same project (README CLI isolation),
        # never across projects and never caching completed results.
        if probes_shutting_down:
            raise HubError("SERVICE_DRAINING", "服务正在停机，已中止探测请求")
        key = (project_key, kind, backend)
        task = pending_shared.get(key)
        if not task or task.done():
            task = asyncio.create_task(factory())
            pending_shared[key] = task
            pending_probes.add(task)

            def _done(t: asyncio.Task, k: tuple[str, str, str] = key) -> None:
                pending_probes.discard(t)
                if pending_shared.get(k) is t:
                    pending_shared.pop(k, None)
                if not t.cancelled():
                    t.exception()

            task.add_done_callback(_done)
        return await _await_probe_or_shutdown(task, cancel_on_client_cancel=False)

    async def run_probe(factory):
        if probes_shutting_down:
            raise HubError("SERVICE_DRAINING", "服务正在停机，已中止探测请求")
        task = asyncio.create_task(factory())
        pending_probes.add(task)

        def _done(t: asyncio.Task) -> None:
            pending_probes.discard(t)
            if not t.cancelled():
                t.exception()

        task.add_done_callback(_done)
        return await _await_probe_or_shutdown(task, cancel_on_client_cancel=True)

    def cancel_pending_probes() -> None:
        nonlocal probes_shutting_down
        if probes_shutting_down:
            return
        probes_shutting_down = True
        probes_shutdown_event.set()
        for task in list(pending_probes):
            task.cancel()

    async def wait_pending_probes() -> None:
        while True:
            pending = [t for t in list(pending_probes) if not t.done()]
            if not pending:
                break
            await asyncio.gather(*pending, return_exceptions=True)

    projects.runner.register_shutdown_hooks(
        on_begin=cancel_pending_probes,
        on_wait=wait_pending_probes,
    )

    @asynccontextmanager
    async def lifespan(app):
        if write_token:
            _write_token_file(token_path, auth_token)
        projects.recover_all_on_startup()
        projects.runner.start_reaper()
        try:
            yield
        finally:
            await projects.runner.shutdown()
            projects.close()

    async def health(_request: Request):
        return JSONResponse(health_payload())

    async def events_endpoint(request: Request):
        project_key = request.query_params.get("project")
        agent_id = request.query_params.get("agent_id")
        return StreamingResponse(
            projects.events.stream(project_key=project_key, agent_id=agent_id),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            },
        )

    async def internal_register(request: Request):
        try:
            require_internal_token(request)
            body = await parse_json_body(request)
            raw = body.get("project") if "project" in body else body.get("path")
            if projects.runner.draining:
                from ..logic.common import Paths as _Paths
                from ..logic.projects import directory as _directory

                path = _directory(raw)
                key = _Paths(path, projects.start.data).key
                if key not in projects.store.registered():
                    raise HubError("SERVICE_DRAINING", "服务正在排空或停机，暂不接受新项目登记。")
                return JSONResponse({"key": key, "name": path.name or str(path)})
            return JSONResponse(await projects.add(raw))
        except Exception as exc:
            return JSONResponse(failure(exc), status_code=_error_status(exc))

    async def internal_mcp(request: Request):
        try:
            require_internal_token(request)
            body = await parse_json_body(request)
            domain, op = request.path_params["domain"], request.path_params["op"]
            if domain not in OPS or op not in OPS[domain]:
                raise HubError("INVALID_OPERATION", f"没有 {domain}.{op} 操作，请用 help 查找")
            service = await projects.resolve_explicit(request.headers.get("X-Agent-Project"))
            if (
                domain == "hub"
                and op in ("usage", "models")
                and body.get("backend") in ("agy", "codex")
                and not body.get("params")
            ):
                backend = body["backend"]
                result = await run_shared_probe(
                    service.store.paths.key,
                    op,
                    backend,
                    lambda s=service, o=op, b=backend: s.call("hub", o, b, source="mcp"),
                )
            elif domain == "mcp" and op == "tools":
                result = await run_probe(
                    lambda s=service, b=body: s.call(
                        "mcp", "tools", b.get("backend"), b.get("params"), source="mcp"
                    )
                )
            else:
                result = await service.call(
                    domain, op, body.get("backend"), body.get("params"), source="mcp"
                )
            return JSONResponse(result)
        except asyncio.CancelledError:
            if projects.runner.shutting_down:
                exc = HubError("SERVICE_DRAINING", "服务正在停机，请求已中止。")
                return JSONResponse(failure(exc), status_code=_error_status(exc))
            raise
        except Exception as exc:
            return JSONResponse(failure(exc), status_code=_error_status(exc))

    async def internal_admin_drain(request: Request):
        try:
            require_internal_token(request)
            projects.runner.start_drain()
            return JSONResponse(health_payload())
        except Exception as exc:
            return JSONResponse(failure(exc), status_code=_error_status(exc))

    async def internal_admin_resume(request: Request):
        try:
            require_internal_token(request)
            projects.runner.resume_drain()
            return JSONResponse(health_payload())
        except Exception as exc:
            return JSONResponse(failure(exc), status_code=_error_status(exc))

    async def api(request: Request):
        try:
            body = await parse_json_body(request)
            domain, op = request.path_params["domain"], request.path_params["op"]
            if domain == "operator" and op == "projects":
                return JSONResponse(projects.list())
            if domain == "operator" and op == "project_add":
                if projects.runner.draining:
                    raise HubError("SERVICE_DRAINING", "服务正在排空或停机，暂不接受新变更。")
                return JSONResponse(await projects.add(body.get("path")))
            if domain == "operator" and op == "project_candidates":
                return JSONResponse(
                    projects.candidates(body.get("name"), body.get("size"), body.get("modified"))
                )
            if domain == "operator" and op == "project_pick":
                return JSONResponse({"path": await choose_directory(projects.start.project)})
            service = await projects.resolve(request.headers.get("X-Agent-Project"))
            if (
                domain == "hub"
                and op in ("usage", "models")
                and body.get("backend") in ("agy", "codex")
                and not body.get("params")
            ):
                backend = body["backend"]
                result = await run_shared_probe(
                    service.store.paths.key,
                    op,
                    backend,
                    lambda s=service, o=op, b=backend: s.call("hub", o, b, source="console"),
                )
            elif domain == "operator" and op == "settings":
                result = await service.operator(
                    body.get("settings"),
                    on_configured=projects.broadcast_agent_summaries,
                )
            elif domain == "operator" and op.startswith("preset_"):
                result = await service.operator_preset(op, body)
            elif domain == "operator" and op == "tools" and isinstance(body.get("server"), str):
                result = await run_probe(lambda s=service, b=body: s.operator_preview(b))
            elif domain == "mcp" and op == "tools":
                result = await run_probe(
                    lambda s=service, b=body: s.call(
                        "mcp", "tools", b.get("backend"), b.get("params"), source="console"
                    )
                )
            else:
                result = await service.call(
                    domain, op, body.get("backend"), body.get("params"), source="console"
                )
            return JSONResponse(result)
        except asyncio.CancelledError:
            if projects.runner.shutting_down:
                exc = HubError("SERVICE_DRAINING", "服务正在停机，请求已中止。")
                return JSONResponse(failure(exc), status_code=_error_status(exc))
            raise
        except Exception as exc:
            return JSONResponse(failure(exc), status_code=_error_status(exc))

    routes = [
        Route("/api/health", health, methods=["GET"]),
        Route("/api/events", events_endpoint, methods=["GET"]),
        Route("/internal/mcp/register", internal_register, methods=["POST"]),
        Route("/internal/mcp/{domain}/{op}", internal_mcp, methods=["POST"]),
        Route("/internal/admin/drain", internal_admin_drain, methods=["POST"]),
        Route("/internal/admin/resume", internal_admin_resume, methods=["POST"]),
        Route("/api/{domain}/{op}", api, methods=["POST"]),
    ]
    web = Path(__file__).parents[1] / "web"
    if web.is_dir():
        routes.append(Mount("/", app=StaticFiles(directory=web, html=True)))
    app = Starlette(routes=routes, lifespan=lifespan)
    app.state.projects = projects
    app.state.runner = projects.runner
    app.state.events = projects.events
    app.state.service_token = auth_token
    app.state.token_path = token_path
    app.state.cancel_pending_probes = cancel_pending_probes
    app.state.cancel_pending_usage = cancel_pending_probes
    app.add_middleware(_LocalOnlyMiddleware)
    return app
