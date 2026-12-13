"""Bidirectional JSON lines for a single local CLI process (Codex app-server or AGY ACP)."""

from __future__ import annotations

import asyncio
import json
import os
import signal
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager, suppress
from typing import Self

from ..common import HubError, Object

_TURN_METHODS = frozenset(
    {
        "session/update",
        "turn/started",
        "turn/completed",
        "item/started",
        "item/agentMessage/delta",
        "item/completed",
        "thread/tokenUsage/updated",
        "error",
    }
)


_ACTIVE_CLEANUPS: set[asyncio.Task[None]] = set()


def _pgid_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def track_cleanup(coro: Awaitable[None]) -> asyncio.Task[None]:
    """Run an uninterruptible cleanup coroutine and register it for shutdown drain."""
    task = asyncio.create_task(coro)
    _ACTIVE_CLEANUPS.add(task)

    def _done(t: asyncio.Task[None]) -> None:
        _ACTIVE_CLEANUPS.discard(t)
        if not t.cancelled():
            t.exception()

    task.add_done_callback(_done)
    return task


async def drain_cleanups() -> None:
    """Await all in-flight process-group cleanups on the current event loop."""
    loop = asyncio.get_running_loop()
    while True:
        pending = [t for t in list(_ACTIVE_CLEANUPS) if not t.done() and t.get_loop() is loop]
        if not pending:
            break
        await asyncio.gather(*pending, return_exceptions=True)


async def converge_process_group(
    pgid: int,
    *,
    term_sent: bool = False,
    kill_sent: bool = False,
    term_grace: float = 1.5,
    kill_grace: float = 1.5,
) -> None:
    """Ensure every process remaining in `pgid` has exited (SIGTERM -> grace -> SIGKILL)."""
    if not _pgid_alive(pgid):
        return
    loop = asyncio.get_running_loop()
    if not kill_sent:
        if not term_sent:
            with suppress(ProcessLookupError, PermissionError, OSError):
                os.killpg(pgid, signal.SIGTERM)
        deadline = loop.time() + term_grace
        while _pgid_alive(pgid) and loop.time() < deadline:
            await asyncio.sleep(0.02)
    if _pgid_alive(pgid):
        with suppress(ProcessLookupError, PermissionError, OSError):
            os.killpg(pgid, signal.SIGKILL)
        deadline = loop.time() + kill_grace
        while _pgid_alive(pgid) and loop.time() < deadline:
            with suppress(ProcessLookupError, PermissionError, OSError):
                os.killpg(pgid, signal.SIGKILL)
            await asyncio.sleep(0.02)


class _RpcProtocol(asyncio.subprocess.SubprocessStreamProtocol):
    """Stream protocol that signals child exit immediately even if a descendant holds stdout open."""

    def __init__(self, limit: int, loop: asyncio.AbstractEventLoop, exited: asyncio.Event) -> None:
        super().__init__(limit=limit, loop=loop)
        self._exited = exited

    def process_exited(self) -> None:
        super().process_exited()
        self._exited.set()


class Rpc:
    _EXIT_GRACE = 0.1

    def __init__(
        self,
        argv: list[str],
        cwd: str,
        env: dict[str, str],
        *,
        acp: bool = False,
        resident: bool = False,
        on_commands: Callable[[str, list[Object]], None] | None = None,
        on_exit: Callable[[HubError], None] | None = None,
    ) -> None:
        self.argv, self.cwd, self.env, self.acp = argv, cwd, env, acp
        self.resident = resident
        self.on_commands = on_commands
        self.on_exit = on_exit
        self._seq = 0
        self._pending: dict[int, asyncio.Future[Object]] = {}
        self._markers: dict[int, tuple[object, asyncio.Queue[object]]] = {}
        self._events: asyncio.Queue[object] = asyncio.Queue()
        self._active_sink: asyncio.Queue[object] | None = None
        self._commands_by_session: dict[str, list[Object]] = {}
        self._commands_events: dict[str, asyncio.Event] = {}
        self._exit_event = asyncio.Event()
        self._fatal: HubError | None = None
        self._close_task: asyncio.Task[None] | None = None

    @property
    def is_alive(self) -> bool:
        return (
            self._fatal is None
            and hasattr(self, "proc")
            and self.proc.returncode is None
            and self.proc.stdin is not None
            and not self.proc.stdin.is_closing()
        )

    async def __aenter__(self) -> Self:
        loop = asyncio.get_running_loop()
        self._proc_exited = asyncio.Event()
        try:
            transport, protocol = await loop.subprocess_exec(
                lambda: _RpcProtocol(limit=32 * 1024 * 1024, loop=loop, exited=self._proc_exited),
                *self.argv,
                cwd=self.cwd,
                env=self.env,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                # Never mix CLI diagnostics with the MCP client's stdout or tool results.
                stderr=asyncio.subprocess.DEVNULL,
                start_new_session=True,
            )
            self._transport = transport
            self.proc = asyncio.subprocess.Process(transport, protocol, loop)
        except OSError as exc:
            raise HubError("CLI_START_FAILED", f"Could not start CLI. {exc}") from exc
        self._reader = asyncio.create_task(self._read())
        self._waiter = asyncio.create_task(self._watch_exit())
        try:
            params: Object = {"clientInfo": {"name": "agent-hub", "version": "0.1.0"}}
            if self.acp:
                params.update(protocolVersion=1, clientCapabilities={})
            else:
                params["capabilities"] = {"experimentalApi": True}
            self.hello = await self.request("initialize", params)
            if not self.acp:
                await self._send({"method": "initialized", "params": {}}, timeout=30)
        except BaseException:
            await self.close()
            raise
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.close()

    async def close(self) -> None:
        if not hasattr(self, "proc"):
            return
        if self._close_task is None:
            self._close_task = track_cleanup(self._close_impl())
        await asyncio.shield(self._close_task)

    async def _close_impl(self) -> None:
        pgid = self.proc.pid
        if self.proc.stdin:
            with suppress(OSError):
                self.proc.stdin.close()
        term_sent = False
        kill_sent = False
        for sig in (signal.SIGTERM, signal.SIGKILL):
            try:
                await asyncio.wait_for(self._proc_exited.wait(), 1.5)
                break
            except TimeoutError:
                if sig == signal.SIGTERM:
                    term_sent = True
                else:
                    kill_sent = True
                with suppress(ProcessLookupError, PermissionError, OSError):
                    os.killpg(pgid, sig)
        await self._proc_exited.wait()
        await converge_process_group(pgid, term_sent=term_sent, kill_sent=kill_sent)
        for task in (getattr(self, "_waiter", None), getattr(self, "_reader", None)):
            if task is not None:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
        if (transport := getattr(self, "_transport", None)) is not None:
            transport.close()

    async def wait_exit(self) -> None:
        await self._exit_event.wait()

    def attach_sink(self) -> asyncio.Queue[object]:
        """Register an exclusive per-turn event sink before sending a turn request."""
        if self._active_sink is not None:
            raise RuntimeError("An active turn sink is already attached to this Rpc.")
        sink: asyncio.Queue[object] = asyncio.Queue()
        self._active_sink = sink
        if self._fatal is not None:
            sink.put_nowait(self._fatal)
        return sink

    def detach_sink(self, sink: asyncio.Queue[object]) -> None:
        if self._active_sink is sink:
            self._active_sink = None

    @contextmanager
    def turn_sink(self) -> Iterator[asyncio.Queue[object]]:
        sink = self.attach_sink()
        try:
            yield sink
        finally:
            self.detach_sink(sink)

    def reset_commands(self, session_id: str | None = None) -> None:
        """Clear cached slash commands and readiness for a session before opening/resuming it."""
        if session_id is None:
            self._commands_by_session.clear()
            for ev in self._commands_events.values():
                ev.clear()
            return
        self._commands_by_session.pop(session_id, None)
        if ev := self._commands_events.get(session_id):
            ev.clear()

    def commands_for(self, session_id: str) -> list[Object] | None:
        cmds = self._commands_by_session.get(session_id)
        return [dict(c) for c in cmds] if cmds is not None else None

    def commands_ready(self, session_id: str) -> asyncio.Event:
        return self._commands_events.setdefault(session_id, asyncio.Event())

    async def wait_commands(
        self,
        session_id: str,
        *,
        timeout: float = 5.0,
        cancel_event: asyncio.Event | None = None,
    ) -> list[Object] | None:
        """Wait for available_commands_update for session_id with finite control timeout."""
        if (cmds := self.commands_for(session_id)) is not None:
            return cmds
        if cancel_event is not None and cancel_event.is_set():
            raise asyncio.CancelledError()
        if self._fatal is not None:
            raise self._fatal
        ready_task = asyncio.create_task(self.commands_ready(session_id).wait())
        exit_task = asyncio.create_task(self._exit_event.wait())
        tasks: set[asyncio.Task[bool]] = {ready_task, exit_task}
        cancel_task: asyncio.Task[bool] | None = None
        if cancel_event is not None:
            cancel_task = asyncio.create_task(cancel_event.wait())
            tasks.add(cancel_task)
        try:
            await asyncio.wait(tasks, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for t in tasks:
                if not t.done():
                    t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        if (cmds := self.commands_for(session_id)) is not None:
            return cmds
        if cancel_event is not None and cancel_event.is_set():
            raise asyncio.CancelledError()
        if self._fatal is not None:
            raise self._fatal
        return None

    def _write_now(self, payload: Object) -> asyncio.StreamWriter:
        if self.acp:
            payload["jsonrpc"] = "2.0"
        stream = self.proc.stdin
        if not stream or stream.is_closing():
            raise HubError("CLI_EXITED", "The CLI input stream is closed.")
        data = json.dumps(payload, ensure_ascii=False).encode() + b"\n"
        try:
            stream.write(data)
        except OSError as exc:
            raise HubError("CLI_EXITED", "The CLI input stream closed.") from exc
        return stream

    async def _send(self, payload: Object, *, timeout: float | None = None) -> None:
        stream = self._write_now(payload)
        try:
            if timeout is None:
                await stream.drain()
            else:
                async with asyncio.timeout(timeout):
                    await stream.drain()
        except TimeoutError as exc:
            raise HubError("RPC_TIMEOUT", "Timed out writing to the CLI input stream.") from exc
        except OSError as exc:
            raise HubError("CLI_EXITED", "The CLI input stream closed.") from exc

    def start_request(
        self,
        method: str,
        params: Object,
        timeout: float | None = 30,
        *,
        marker: object | None = None,
        sink: asyncio.Queue[object] | None = None,
    ) -> Awaitable[Object]:
        """Synchronously register request/marker and write to stdin in the current event-loop tick."""
        if self._fatal:
            raise self._fatal
        self._seq += 1
        key = self._seq
        fut: asyncio.Future[Object] = asyncio.get_running_loop().create_future()
        self._pending[key] = fut
        if marker is not None:
            target = sink if sink is not None else (self._active_sink or self._events)
            self._markers[key] = (marker, target)
        try:
            stream = self._write_now({"id": key, "method": method, "params": params})
        except BaseException:
            self._pending.pop(key, None)
            self._markers.pop(key, None)
            raise

        async def _finish() -> Object:
            try:
                async with asyncio.timeout(timeout):
                    try:
                        await stream.drain()
                    except OSError as exc:
                        raise HubError("CLI_EXITED", "The CLI input stream closed.") from exc
                    return await fut
            except TimeoutError as exc:
                raise HubError("RPC_TIMEOUT", f"CLI did not respond to {method} in time.") from exc
            finally:
                self._pending.pop(key, None)
                self._markers.pop(key, None)
                if fut.done() and not fut.cancelled():
                    fut.exception()

        return _finish()

    async def request(
        self,
        method: str,
        params: Object,
        timeout: float | None = 30,
        *,
        marker: object | None = None,
        sink: asyncio.Queue[object] | None = None,
    ) -> Object:
        return await self.start_request(method, params, timeout, marker=marker, sink=sink)

    async def notify(self, method: str, params: Object, *, timeout: float | None = None) -> None:
        await self._send({"method": method, "params": params}, timeout=timeout)

    @staticmethod
    async def read_sink(sink: asyncio.Queue[object]) -> object:
        event = await sink.get()
        if isinstance(event, HubError):
            raise event
        return event

    @staticmethod
    def drain_sink(
        sink: asyncio.Queue[object],
        *,
        stop_at: object | None = None,
        on_stop: Callable[[], None] | None = None,
    ):
        while not sink.empty():
            event = sink.get_nowait()
            if stop_at is not None and event is stop_at:
                if on_stop is not None:
                    on_stop()
                return
            if isinstance(event, HubError):
                raise event
            if isinstance(event, dict) and "params" in event:
                yield event["params"]

    def drain_updates(
        self, *, stop_at: object | None = None, on_stop: Callable[[], None] | None = None
    ):
        queue = getattr(self, "_active_sink", None) or self._events
        yield from Rpc.drain_sink(queue, stop_at=stop_at, on_stop=on_stop)

    async def event(self) -> object:
        queue = self._active_sink if self._active_sink is not None else self._events
        return await self.read_sink(queue)

    def _handle_commands(self, msg: Object) -> bool:
        if msg.get("method") != "session/update":
            return False
        params = msg.get("params")
        if not isinstance(params, dict):
            return False
        update = params.get("update")
        if (
            not isinstance(update, dict)
            or update.get("sessionUpdate") != "available_commands_update"
        ):
            return False
        sid = params.get("sessionId")
        raw = update.get("availableCommands")
        if isinstance(sid, str) and sid and isinstance(raw, list):
            cmds = [dict(c) for c in raw if isinstance(c, dict)]
            self._commands_by_session[sid] = cmds
            self._commands_events.setdefault(sid, asyncio.Event()).set()
            if self.on_commands is not None:
                self.on_commands(sid, [dict(c) for c in cmds])
        return True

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
                    elif self._handle_commands(msg):
                        continue
                    elif msg["method"] in _TURN_METHODS:
                        if self._active_sink is not None:
                            self._active_sink.put_nowait(msg)
                        elif not self.resident:
                            self._events.put_nowait(msg)
                    continue
                msg_id = msg.get("id", -1)
                waiter = self._pending.get(msg_id)
                if waiter is None or waiter.done():
                    continue
                if (bound := self._markers.pop(msg_id, None)) is not None:
                    marker, target = bound
                    target.put_nowait(marker)
                if err := msg.get("error"):
                    detail = err.get("message") if isinstance(err, dict) else str(err)
                    waiter.set_exception(HubError("CLI_RPC_ERROR", str(detail)))
                else:
                    result = msg.get("result")
                    waiter.set_result(result if isinstance(result, dict) else {})
        except (ValueError, OSError, HubError, TypeError):
            failure = HubError("PROTOCOL_ERROR", "Invalid or oversized CLI JSON-RPC message.")
        finally:
            self._fail(failure)

    def _fail(self, failure: HubError) -> None:
        if self._fatal is not None:
            return
        self._fatal = failure
        self._exit_event.set()
        for waiter in self._pending.values():
            if not waiter.done():
                waiter.set_exception(failure)
        if self._active_sink is not None:
            self._active_sink.put_nowait(failure)
        if not self.resident:
            self._events.put_nowait(failure)
        if self.on_exit is not None:
            self.on_exit(failure)

    async def _watch_exit(self) -> None:
        await self._proc_exited.wait()
        if not self._reader.done():
            # Allow a brief drain window for final stdout lines buffered before exit, then fail
            # promptly even when a surviving descendant keeps stdout open without EOF.
            await asyncio.wait({self._reader}, timeout=self._EXIT_GRACE)
        if not self._reader.done():
            self._fail(HubError("CLI_EXITED", "后端已结束，请检查 CLI 安装和登录状态。"))
            self._reader.cancel()
            with suppress(asyncio.CancelledError):
                await self._reader
            if (transport := getattr(self, "_transport", None)) is not None:
                transport.close()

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
        await self._send(response, timeout=5)
