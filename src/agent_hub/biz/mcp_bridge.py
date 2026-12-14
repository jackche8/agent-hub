"""Thin stdio MCP shell forwarding calls over loopback HTTP to the resident serve daemon."""

import asyncio
import json
import math
import signal
import time
from collections.abc import Awaitable, Callable
from contextlib import suppress
from pathlib import Path

import httpx
from mcp.server.fastmcp import FastMCP
from mcp.types import CallToolResult, TextContent

from ..logic.common import Engine, HubError, Object
from ..logic.subproc import (
    close_process_pipes,
    release_owned_pgid,
    signal_owned_pgid,
    spawn_async,
)
from .service import AgentOp, HubOp, McpOp, SessionOp

DEFAULT_PORT = 4320
DEFAULT_DATA_DIR = Path.home() / ".local/state/agent-hub"
_CONNECT_TIMEOUT = 5.0
_WRITE_TIMEOUT = 10.0
_POOL_TIMEOUT = 10.0
_SYSTEMCTL_TIMEOUT = 10.0
_HEALTH_POLL_TIMEOUT = 10.0
_HEALTH_POLL_INTERVAL = 0.1

_MEDIUM_READ_OPS: set[tuple[str, str]] = {
    ("hub", "preset_create"),
    ("hub", "preset_update"),
    ("hub", "preset_import"),
    ("hub", "usage"),
    ("hub", "models"),
    ("session", "rollback"),
    ("mcp", "tools"),
}


def _coerce_timeout_sec(raw: object, default: float = 120.0) -> float:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return default
    val = float(raw)
    if not math.isfinite(val) or val <= 0:
        return default
    return val


def read_timeout_for(domain: str, op: str, params: Object | None) -> float:
    """Compute HTTP read timeout covering desktop confirmation (60s), discovery (20s), cancel (17s)."""
    p = params if isinstance(params, dict) else {}
    if (domain == "agent" and op in ("send", "run")) or (domain == "session" and op == "compact"):
        if p.get("wait") is False:
            return 90.0
        return max(_coerce_timeout_sec(p.get("timeout_sec"), 120.0) + 60.0, 120.0)
    if domain == "agent" and op == "wait":
        return max(_coerce_timeout_sec(p.get("timeout_sec"), 120.0) + 30.0, 90.0)
    if (domain, op) in _MEDIUM_READ_OPS:
        return 90.0
    return 30.0


def _http_timeout(read_sec: float) -> httpx.Timeout:
    return httpx.Timeout(
        connect=_CONNECT_TIMEOUT,
        read=read_sec,
        write=_WRITE_TIMEOUT,
        pool=_POOL_TIMEOUT,
    )


def _error_payload(code: str, message: str) -> Object:
    return {"status": "error", "error": {"code": code, "message": message}}


def _parse_json_response(resp: httpx.Response) -> Object:
    try:
        body = resp.json()
    except Exception:
        return _error_payload(
            "UNAVAILABLE", f"Agent Hub 返回了非 JSON 响应 (HTTP {resp.status_code})"
        )
    if isinstance(body, dict):
        if resp.status_code >= 400 and body.get("status") != "error":
            err = body.get("error") if isinstance(body.get("error"), dict) else {}
            return _error_payload(
                str(err.get("code") or f"HTTP_{resp.status_code}"),
                str(err.get("message") or f"Agent Hub 请求失败 (HTTP {resp.status_code})"),
            )
        return body
    return _error_payload("UNAVAILABLE", f"Agent Hub 返回了非法响应 (HTTP {resp.status_code})")


async def _default_start_service() -> None:
    try:
        proc = await spawn_async(
            "systemctl",
            "--user",
            "start",
            "agent-hub.service",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
    except OSError as exc:
        raise HubError(
            "SERVICE_UNREACHABLE", f"无法自动拉起 agent-hub.service ({type(exc).__name__})"
        ) from exc
    pgid = proc.pid
    try:
        _, stderr = await asyncio.wait_for(proc.communicate(), timeout=_SYSTEMCTL_TIMEOUT)
    except TimeoutError as exc:
        close_process_pipes(proc)
        signal_owned_pgid(pgid, signal.SIGKILL)
        with suppress(ProcessLookupError):
            proc.kill()
        await proc.wait()
        raise HubError("SERVICE_UNREACHABLE", "自动拉起 agent-hub.service 超时") from exc
    finally:
        if proc.returncode is None:
            close_process_pipes(proc)
            signal_owned_pgid(pgid, signal.SIGKILL)
            with suppress(ProcessLookupError):
                proc.kill()
            await proc.wait()
        signal_owned_pgid(pgid, 0)
        release_owned_pgid(pgid)
    if proc.returncode != 0:
        detail = stderr.decode("utf-8", errors="replace").strip()
        msg = (
            f"自动拉起 agent-hub.service 失败：{detail}"
            if detail
            else "自动拉起 agent-hub.service 失败"
        )
        raise HubError("SERVICE_UNREACHABLE", msg)


class McpBridge:
    """Stateless-per-call HTTP forwarder with lazy project registration and safe B1/B7 retries."""

    def __init__(
        self,
        project: Path,
        data_dir: Path = DEFAULT_DATA_DIR,
        *,
        port: int = DEFAULT_PORT,
        autostart: bool = True,
        default_data_dir: Path | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        start_service: Callable[[], Awaitable[None]] | None = None,
        health_poll_timeout: float = _HEALTH_POLL_TIMEOUT,
        health_poll_interval: float = _HEALTH_POLL_INTERVAL,
    ):
        self.project = Path(project).resolve()
        self.data_dir = Path(data_dir).resolve()
        self.port = port
        self.autostart = autostart
        self._default_data_dir = (
            Path(default_data_dir).resolve()
            if default_data_dir is not None
            else DEFAULT_DATA_DIR.resolve()
        )
        self._transport = transport
        self._start_service = start_service or _default_start_service
        self._health_poll_timeout = health_poll_timeout
        self._health_poll_interval = health_poll_interval
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.token_path = self.data_dir / "service.token"
        self._registered_key: str | None = None
        self._start_lock = asyncio.Lock()
        self._register_lock = asyncio.Lock()

    def _can_autostart(self) -> bool:
        return (
            self.autostart and self.port == DEFAULT_PORT and self.data_dir == self._default_data_dir
        )

    def _read_token(self) -> str | None:
        try:
            text = self.token_path.read_text(encoding="utf-8").strip()
        except OSError:
            return None
        return text or None

    def _client(self, read_sec: float) -> httpx.AsyncClient:
        # Explicitly disable HTTP_PROXY/HTTPS_PROXY so loopback traffic never hits a proxy.
        kwargs: dict[str, object] = {
            "base_url": self.base_url,
            "trust_env": False,
            "timeout": _http_timeout(read_sec),
        }
        if self._transport is not None:
            kwargs["transport"] = self._transport
        return httpx.AsyncClient(**kwargs)  # type: ignore[arg-type]

    async def _health_ready(self) -> bool:
        try:
            async with self._client(2.0) as client:
                resp = await client.get("/api/health")
        except httpx.HTTPError:
            return False
        return resp.status_code == 200 and self._read_token() is not None

    async def _ensure_service_started(self) -> None:
        async with self._start_lock:
            if await self._health_ready():
                return
            await self._start_service()
            deadline = time.monotonic() + self._health_poll_timeout
            while time.monotonic() < deadline:
                if await self._health_ready():
                    return
                await asyncio.sleep(self._health_poll_interval)
            raise HubError(
                "SERVICE_UNREACHABLE",
                "已拉起 agent-hub.service，但等待 /api/health 就绪超时。",
            )

    async def _ensure_token(self) -> str:
        token = self._read_token()
        if token is not None:
            return token
        if self._can_autostart():
            await self._ensure_service_started()
            token = self._read_token()
            if token is not None:
                return token
        raise HubError(
            "SERVICE_UNREACHABLE",
            "Agent Hub 服务未运行或缺少 service.token，请先启动 agent-hub serve。",
        )

    async def _post(
        self,
        path: str,
        payload: Object,
        headers: dict[str, str],
        read_sec: float,
    ) -> tuple[httpx.Response, str]:
        """POST with ConnectError-only autostart recovery (B1: NEVER replay ReadTimeout/RemoteProtocolError)."""
        active_token = headers["X-Agent-Token"]
        for attempt in range(2):
            req_headers = {**headers, "X-Agent-Token": active_token}
            try:
                async with self._client(read_sec) as client:
                    resp = await client.post(path, json=payload, headers=req_headers)
                return resp, active_token
            except httpx.ConnectError as exc:
                if attempt == 0 and self._can_autostart():
                    await self._ensure_service_started()
                    fresh = self._read_token()
                    if fresh is None:
                        raise HubError(
                            "SERVICE_UNREACHABLE", "服务已启动但无法读取 service.token。"
                        ) from exc
                    active_token = fresh
                    continue
                raise HubError(
                    "SERVICE_UNREACHABLE",
                    f"无法连接 Agent Hub 服务 ({self.base_url})。",
                ) from exc
            except httpx.ReadTimeout as exc:
                # B1: Request may already have executed side effects on the server — NEVER replay.
                raise HubError(
                    "SERVICE_TIMEOUT",
                    "等待 Agent Hub 响应超时，请用 agent.get/messages 确认状态，切勿盲目重试。",
                ) from exc
            except httpx.HTTPError as exc:
                # B1: RemoteProtocolError / broken pipe after connect — NEVER replay.
                raise HubError(
                    "SERVICE_UNREACHABLE",
                    f"与 Agent Hub 的连接中断 ({type(exc).__name__})，请确认操作状态。",
                ) from exc
        raise HubError("SERVICE_UNREACHABLE", f"无法连接 Agent Hub 服务 ({self.base_url})。")

    async def _ensure_registered(self, token: str) -> tuple[str, str]:
        async with self._register_lock:
            if self._registered_key is not None:
                return token, self._registered_key
            active_token = token
            for attempt in range(2):
                resp, active_token = await self._post(
                    "/internal/mcp/register",
                    {"project": str(self.project)},
                    {"X-Agent-Token": active_token},
                    read_sec=90.0,
                )
                body = _parse_json_response(resp)
                if resp.status_code == 403 and attempt == 0:
                    err_code = (body.get("error") or {}).get("code")
                    if err_code == "INVALID_TOKEN":
                        fresh = self._read_token()
                        if fresh:
                            active_token = fresh
                            continue
                if resp.status_code == 200 and isinstance(body.get("key"), str):
                    self._registered_key = body["key"]
                    return active_token, self._registered_key
                err = body.get("error") if isinstance(body.get("error"), dict) else {}
                raise HubError(
                    str(err.get("code") or "PROJECT_REGISTER_FAILED"),
                    str(err.get("message") or f"项目登记失败 (HTTP {resp.status_code})"),
                )
            raise HubError("INVALID_TOKEN", "内部服务令牌校验失败。")

    async def call(
        self,
        domain: str,
        op: str,
        backend: str,
        params: Object | None = None,
    ) -> Object:
        try:
            token = await self._ensure_token()
            token, project_key = await self._ensure_registered(token)
            read_sec = read_timeout_for(domain, op, params)
            body_in: Object = {"backend": backend, "params": params or {}}
            token_retried = False
            project_retried = False
            while True:
                resp, token = await self._post(
                    f"/internal/mcp/{domain}/{op}",
                    body_in,
                    {"X-Agent-Token": token, "X-Agent-Project": project_key},
                    read_sec=read_sec,
                )
                body = _parse_json_response(resp)
                if resp.status_code == 403:
                    err_code = (body.get("error") or {}).get("code")
                    if err_code == "INVALID_TOKEN" and not token_retried:
                        token_retried = True
                        fresh = self._read_token()
                        if fresh:
                            token = fresh
                            continue
                    if err_code == "PROJECT_NOT_REGISTERED" and not project_retried:
                        project_retried = True
                        self._registered_key = None
                        token, project_key = await self._ensure_registered(token)
                        continue
                return body
        except HubError as exc:
            return {"status": "error", "error": exc.payload()}
        except Exception as exc:
            return _error_payload("UNAVAILABLE", f"MCP 转发失败 ({type(exc).__name__})")


def mcp_bridge_server(
    project: Path,
    data_dir: Path = DEFAULT_DATA_DIR,
    *,
    port: int = DEFAULT_PORT,
    autostart: bool = True,
    bridge: McpBridge | None = None,
) -> FastMCP:
    """Create the thin stdio FastMCP server backed by McpBridge."""
    client = bridge or McpBridge(project, data_dir, port=port, autostart=autostart)
    server = FastMCP(
        "agent-hub",
        log_level="WARNING",
        instructions=(
            "Use agent(op='run',backend='agy' or 'codex',params={'prompt':..., 'preset_id':...}) to delegate. "
            "Continue using send with agent_id. A running result can be polled with wait. "
            "Use op=help for exact parameters. Every ID belongs to this project."
        ),
    )

    async def forward(domain: str, op: str, backend: Engine, params: Object | None):
        payload = await client.call(domain, op, backend, params)
        return CallToolResult(
            content=[TextContent(type="text", text=json.dumps(payload, ensure_ascii=False))],
            structuredContent=payload,
            isError=payload.get("status") == "error",
        )

    @server.tool()
    async def agent(op: AgentOp, backend: Engine, params: Object | None = None) -> CallToolResult:
        r"""Run, create, send, wait, cancel and inspect project agents; use permissions to narrow tools. For Codex, a prompt starting with /cmd invokes /compact, /review, /new, /fork, /undo, /model, /mcp, /rename, or enabled skills (unsupported native commands error); everything else and AGY prompts are sent verbatim. To force literal text in JSON, write "\\/status"."""
        return await forward("agent", op, backend, params)

    @server.tool()
    async def session(
        op: SessionOp, backend: Engine, params: Object | None = None
    ) -> CallToolResult:
        """Switch or compact sessions. rollback takes agent_id and turn_id, returns the original draft."""
        return await forward("session", op, backend, params)

    @server.tool()
    async def mcp(op: McpOp, backend: Engine, params: Object | None = None) -> CallToolResult:
        """Inspect project servers and tools or restrict an agent's permissions."""
        return await forward("mcp", op, backend, params)

    @server.tool()
    async def hub(op: HubOp, backend: Engine, params: Object | None = None) -> CallToolResult:
        """List models, usage and settings. Manage presets or import global Claude agents."""
        return await forward("hub", op, backend, params)

    return server
