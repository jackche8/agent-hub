"""Bidirectional JSON lines for a single local Codex app-server process."""

from __future__ import annotations

import asyncio
import json
import os
import signal
from contextlib import suppress
from typing import Self

from ..common import HubError, Object

EXIT_GRACE = 1.0  # Seconds to read output the CLI wrote before it exited.


class _Protocol(asyncio.subprocess.SubprocessStreamProtocol):
    """Reports the CLI exit itself. Process.wait() can also wait for every pipe to close."""

    def __init__(self, limit: int, loop: asyncio.AbstractEventLoop) -> None:
        super().__init__(limit=limit, loop=loop)
        self.exited = asyncio.Event()

    def process_exited(self) -> None:
        super().process_exited()
        self.exited.set()


class Rpc:
    def __init__(
        self, argv: list[str], cwd: str, env: dict[str, str], *, acp: bool = False
    ) -> None:
        self.argv, self.cwd, self.env, self.acp = argv, cwd, env, acp
        self._seq = 0
        self._pending: dict[int, asyncio.Future[Object]] = {}
        self._markers: dict[int, object] = {}
        self._events: asyncio.Queue[object] = asyncio.Queue()
        self._fatal: HubError | None = None
        self._final = False

    async def __aenter__(self) -> Self:
        loop = asyncio.get_running_loop()
        try:
            transport, protocol = await loop.subprocess_exec(
                lambda: _Protocol(32 * 1024 * 1024, loop),
                *self.argv,
                cwd=self.cwd,
                env=self.env,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                # Never mix CLI diagnostics with the MCP client's stdout or tool results.
                stderr=asyncio.subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError as exc:
            raise HubError("CLI_START_FAILED", f"Could not start CLI. {exc}") from exc
        self._transport = transport
        self.proc = asyncio.subprocess.Process(transport, protocol, loop)
        self._exited = protocol.exited
        self._reader = asyncio.create_task(self._read())
        self._watcher = asyncio.create_task(self._watch())
        try:
            params: Object = {"clientInfo": {"name": "agent-hub", "version": "0.1.0"}}
            if self.acp:
                params.update(protocolVersion=1, clientCapabilities={})
            else:
                params["capabilities"] = {"experimentalApi": True}
            self.hello = await self.request("initialize", params)
            if not self.acp:
                await self._send({"method": "initialized", "params": {}})
        except BaseException:
            await self.close()
            raise
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.close()

    def final[T](self, value: T) -> T:
        """Marks value as the caller's final result. A cancel during close no longer applies."""
        self._final = True
        return value

    async def close(self) -> None:
        # Stopping and reaping the CLI always runs to the end. A cancel that arrives meanwhile
        # is raised afterwards, unless the caller already has its final result.
        stopping = asyncio.create_task(self._stop())
        cancels: list[asyncio.CancelledError] = []
        while not stopping.done():
            try:
                await asyncio.shield(stopping)
            except asyncio.CancelledError as exc:
                cancels.append(exc)
        stopping.result()
        if cancels and not self._final:
            raise cancels[0]
        for _ in cancels:
            asyncio.current_task().uncancel()

    async def _stop(self) -> None:
        if self.proc.stdin:
            self.proc.stdin.close()
        for sig in (signal.SIGTERM, signal.SIGKILL):
            try:
                await asyncio.wait_for(self.proc.wait(), 1.5)
                break
            except TimeoutError:
                with suppress(ProcessLookupError):
                    os.killpg(self.proc.pid, sig)
        # proc.wait() started before the exit also waits for pipes a descendant may hold.
        await self._exited.wait()
        self._transport.close()  # Release our pipe ends even if a descendant still holds them.
        for task in (self._watcher, self._reader):
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    async def _send(self, payload: Object) -> None:
        if self.acp:
            payload["jsonrpc"] = "2.0"
        stream = self.proc.stdin
        if not stream or stream.is_closing():
            raise HubError("CLI_EXITED", "The CLI input stream is closed.")
        try:
            stream.write(json.dumps(payload, ensure_ascii=False).encode() + b"\n")
            await stream.drain()
        except OSError as exc:
            raise HubError("CLI_EXITED", "The CLI input stream closed.") from exc

    async def request(
        self,
        method: str,
        params: Object,
        timeout: float | None = 30,
        *,
        marker: object | None = None,
    ) -> Object:
        if self._fatal:
            raise self._fatal
        self._seq += 1
        key = self._seq
        fut: asyncio.Future[Object] = asyncio.get_running_loop().create_future()
        self._pending[key] = fut
        if marker is not None:
            self._markers[key] = marker
        try:
            async with asyncio.timeout(timeout):
                await self._send({"id": key, "method": method, "params": params})
                return await fut
        except TimeoutError as exc:
            raise HubError("RPC_TIMEOUT", f"CLI did not respond to {method} in time.") from exc
        finally:
            self._pending.pop(key, None)
            self._markers.pop(key, None)

    async def notify(self, method: str, params: Object, timeout: float | None = None) -> None:
        try:
            async with asyncio.timeout(timeout):
                await self._send({"method": method, "params": params})
        except TimeoutError as exc:
            raise HubError("RPC_TIMEOUT", f"CLI did not accept {method} in time.") from exc

    def drain_updates(self, *, stop_at: object | None = None):
        while not self._events.empty():
            event = self._events.get_nowait()
            if stop_at is not None and event is stop_at:
                return
            if isinstance(event, HubError):
                raise event
            if isinstance(event, dict) and "params" in event:
                yield event["params"]

    async def event(self) -> object:
        event = await self._events.get()
        if isinstance(event, HubError):
            raise event
        return event

    async def _watch(self) -> None:
        # A descendant may inherit stdout, so EOF alone cannot show that the CLI exited.
        await self._exited.wait()
        await asyncio.wait({self._reader}, timeout=EXIT_GRACE)
        self._reader.cancel()  # The reader then fails pending requests and events with CLI_EXITED.

    async def _read(self) -> None:
        stream = self.proc.stdout
        assert stream is not None
        failure = HubError("CLI_EXITED", "后端已结束，请检查 CLI 安装和登录状态。")
        try:
            while line := await stream.readline():
                msg = json.loads(line)
                if not isinstance(msg, dict):
                    raise ValueError("Invalid response")
                if "method" in msg:
                    if "id" in msg:
                        await self._respond(msg)
                    elif msg["method"] in {
                        "session/update",
                        "turn/started",
                        "turn/completed",
                        "item/started",
                        "item/agentMessage/delta",
                        "item/completed",
                        "thread/tokenUsage/updated",
                        "error",
                    }:
                        self._events.put_nowait(msg)
                    continue
                msg_id = msg.get("id", -1)
                waiter = self._pending.get(msg_id)
                if waiter is None or waiter.done():
                    continue
                if (marker := self._markers.pop(msg_id, None)) is not None:
                    self._events.put_nowait(marker)
                if err := msg.get("error"):
                    detail = err.get("message") if isinstance(err, dict) else str(err)
                    waiter.set_exception(HubError("CLI_RPC_ERROR", str(detail)))
                else:
                    result = msg.get("result")
                    waiter.set_result(result if isinstance(result, dict) else {})
        except (ValueError, OSError, HubError, TypeError):
            failure = HubError("PROTOCOL_ERROR", "Invalid or oversized CLI JSON-RPC message.")
        finally:
            self._fatal = failure
            for waiter in self._pending.values():
                if not waiter.done():
                    waiter.set_exception(failure)
            self._events.put_nowait(failure)

    async def _respond(self, request: Object) -> None:
        # Unattended runs never grant additional permissions or answer user questions.
        method = request["method"]
        response: Object = {"id": request["id"]}
        if method == "session/request_permission":
            response["result"] = {"outcome": {"outcome": "cancelled"}}
        elif method in {"item/commandExecution/requestApproval", "item/fileChange/requestApproval"}:
            response["result"] = {"decision": "decline"}
        elif method == "item/permissions/requestApproval":
            response["result"] = {"permissions": {}, "scope": "turn"}
        elif method == "mcpServer/elicitation/request":
            response["result"] = {"action": "decline", "content": None, "_meta": None}
        else:
            response["error"] = {"code": -32601, "message": "No interactive user available"}
        await self._send(response)
