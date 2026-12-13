"""Resident CLI process pool and short-lock concurrency kernel (L2 S3a)."""

from __future__ import annotations

import asyncio
import os
import signal
import time
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any, Literal

from ..logic.common import Engine, HubError, Object
from ..logic.sessions import Sessions
from ..logic.tool_policy import Plan, spec_digest
from .events import EventBus
from .runtime import driver, plan_for, require_files

DEFAULT_IDLE_MINUTES = 5.0
REAP_INTERVAL_SEC = 30.0
CANCEL_GRACE_SEC = 5.0
FINALIZE_WAIT_SEC = 12.0
COMMANDS_WAIT_SEC = 5.0

type SlotKey = tuple[str, str]
type SlotState = Literal["IDLE", "PREPARING", "RUNNING", "FINALIZING", "EXCLUSIVE"]
type OpKind = Literal[
    "send",
    "compact",
    "rollback",
    "switch",
    "lifecycle",
    "restrict",
    "evict",
    "idle_reap",
]
type TurnOpKind = Literal["send", "compact"]
type ExclusiveOpKind = Literal["rollback", "switch", "lifecycle", "restrict", "evict", "idle_reap"]


async def _await_cancellable[T](coro: Awaitable[T], cancel_event: asyncio.Event) -> T:
    """Await coro while immediately aborting if cancel_event fires."""
    if cancel_event.is_set():
        if asyncio.iscoroutine(coro):
            coro.close()
        raise asyncio.CancelledError()
    main = asyncio.ensure_future(coro)
    watcher = asyncio.create_task(cancel_event.wait())
    try:
        done, _ = await asyncio.wait({main, watcher}, return_when=asyncio.FIRST_COMPLETED)
        if main in done:
            return main.result()
        main.cancel()
        with suppress(BaseException):
            await main
        raise asyncio.CancelledError()
    finally:
        if not watcher.done():
            watcher.cancel()
        with suppress(asyncio.CancelledError):
            await watcher


async def _default_force_kill(rpc: Any) -> None:
    """Kill the CLI process group with SIGKILL and close its Rpc wrapper."""
    proc = getattr(rpc, "proc", None)
    pid = getattr(proc, "pid", None)
    if isinstance(pid, int) and pid > 0:
        with suppress(ProcessLookupError, PermissionError, OSError):
            os.killpg(pid, signal.SIGKILL)
    with suppress(Exception):
        await rpc.close()


@dataclass
class PooledCli:
    """One resident CLI process bound to a single (project_key, agent_id) slot."""

    project_key: str
    agent_id: str
    backend: Engine
    rpc: Any
    launch_config: tuple[Any, ...]
    native_session_id: str | None
    last_used: float
    seen_turn_ids: set[str] = field(default_factory=set)
    commands: list[Object] | None = None
    commands_ready: asyncio.Event = field(default_factory=asyncio.Event)
    dirty: bool = False

    def is_reusable(self, launch_config: tuple[Any, ...], session_id: str | None) -> bool:
        return (
            not self.dirty
            and bool(self.rpc.is_alive)
            and self.launch_config == launch_config
            and self.native_session_id == session_id
        )


@dataclass
class OpHandle:
    """Ownership token for a single active slot operation."""

    kind: OpKind
    state: SlotState
    turn_id: str | None = None
    session_id: str | None = None
    native_turn_id: str | None = None
    cli: PooledCli | None = None
    cancel_event: asyncio.Event = field(default_factory=asyncio.Event)
    finalizing_or_done: asyncio.Event = field(default_factory=asyncio.Event)
    done_event: asyncio.Event = field(default_factory=asyncio.Event)
    cancel_task: asyncio.Task[None] | None = None
    cancel_persisted: bool = False


@dataclass
class Slot:
    """Per-agent concurrency slot guarded by a short lock (never held across any await)."""

    key: SlotKey
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    owner: OpHandle | None = None
    pooled: PooledCli | None = None
    # Reserved for S3b persistence compensation; S3a keeps them None.
    dirty_finish: Any = None
    flush_task: asyncio.Task[Any] | None = None

    @property
    def state(self) -> SlotState:
        return "IDLE" if self.owner is None else self.owner.state


class Runner:
    """Process pool and short-lock concurrency kernel shared across projects."""

    def __init__(
        self,
        events: EventBus | None = None,
        *,
        idle_minutes: float = DEFAULT_IDLE_MINUTES,
        reap_interval_sec: float = REAP_INTERVAL_SEC,
        cancel_grace_sec: float = CANCEL_GRACE_SEC,
        finalize_wait_sec: float = FINALIZE_WAIT_SEC,
        commands_wait_sec: float = COMMANDS_WAIT_SEC,
        clock: Callable[[], float] = time.monotonic,
        backend_factory: Callable[[Sessions, Engine, str], Any] = driver,
        plan_compiler: Callable[[Sessions, Object], Plan] = plan_for,
        files_verifier: Callable[[Plan, Sessions], Awaitable[None]] = require_files,
        force_killer: Callable[[Any], Awaitable[None]] | None = None,
    ) -> None:
        if idle_minutes < 0:
            raise ValueError("idle_minutes must be >= 0 (0 disables idle reaping)")
        self.events = events
        self._idle_minutes = float(idle_minutes)
        self._reap_interval_sec = float(reap_interval_sec)
        self._cancel_grace_sec = float(cancel_grace_sec)
        self._finalize_wait_sec = float(finalize_wait_sec)
        self._commands_wait_sec = float(commands_wait_sec)
        self._clock = clock
        self._backend_factory = backend_factory
        self._plan_compiler = plan_compiler
        self._files_verifier = files_verifier
        self._force_killer = force_killer or _default_force_kill
        self._slots: dict[SlotKey, Slot] = {}
        self._draining = False
        self._reaper_stop = asyncio.Event()
        self._reaper_task: asyncio.Task[None] | None = None

    @property
    def idle_minutes(self) -> float:
        return self._idle_minutes

    @property
    def draining(self) -> bool:
        return self._draining

    @property
    def interrupt_wait_sec(self) -> float:
        return self._cancel_grace_sec + self._finalize_wait_sec

    @property
    def active_ops(self) -> int:
        return sum(1 for slot in self._slots.values() if slot.owner is not None)

    @property
    def running_turns(self) -> int:
        return sum(
            1
            for slot in self._slots.values()
            if slot.owner is not None and slot.owner.kind in ("send", "compact")
        )

    @property
    def pooled_processes(self) -> int:
        return sum(1 for slot in self._slots.values() if slot.pooled is not None)

    @property
    def pending_finishes(self) -> int:
        return sum(1 for slot in self._slots.values() if slot.dirty_finish is not None)

    def start_drain(self) -> None:
        self._draining = True

    def resume_drain(self) -> None:
        self._draining = False

    def slot(self, key: SlotKey) -> Slot:
        existing = self._slots.get(key)
        if existing is None:
            existing = Slot(key=key)
            self._slots[key] = existing
        return existing

    def pooled_for(self, key: SlotKey) -> PooledCli | None:
        slot = self._slots.get(key)
        return slot.pooled if slot is not None else None

    def check_compact_fast_reject(self, key: SlotKey) -> None:
        """Reject AGY structured compact pre-reservation if warm pool already lacks `compact`."""
        slot = self._slots.get(key)
        if slot is None or slot.pooled is None:
            return
        pooled = slot.pooled
        if pooled.backend != "agy" or pooled.dirty or not pooled.rpc.is_alive:
            return
        cmds = (
            pooled.rpc.commands_for(pooled.native_session_id)
            if pooled.native_session_id and hasattr(pooled.rpc, "commands_for")
            else None
        )
        if cmds is None and pooled.commands_ready.is_set():
            cmds = pooled.commands
        if cmds is not None and not any(c.get("name") == "compact" for c in cmds):
            raise HubError("COMPACT_UNAVAILABLE", "当前 AGY Agent 不支持原生 /compact 命令")

    # ------------------------------------------------------------------
    # Short-lock slot acquisition, state transitions, and EXCLUSIVE ops
    # ------------------------------------------------------------------

    async def acquire_turn(
        self,
        key: SlotKey,
        kind: TurnOpKind,
        *,
        turn_id: str | None = None,
        session_id: str | None = None,
        interrupt: bool = False,
        persist_cancel: Callable[[str | None], None] | None = None,
    ) -> OpHandle:
        """Reserve a slot in PREPARING; optionally interrupt an active turn and re-check draining."""
        slot = self.slot(key)
        deadline = self._clock() + self.interrupt_wait_sec
        while True:
            wait_for_owner: OpHandle | None = None
            async with slot.lock:
                if self._draining:
                    raise HubError("SERVICE_DRAINING", "服务正在发布排空或即将重启，暂停接收新操作")
                if slot.owner is None:
                    handle = OpHandle(
                        kind=kind, state="PREPARING", turn_id=turn_id, session_id=session_id
                    )
                    slot.owner = handle
                    return handle
                if not interrupt or slot.owner.state == "EXCLUSIVE":
                    raise HubError("AGENT_BUSY", "该 Agent 正在执行操作，请稍候或先取消当前回合")
                wait_for_owner = slot.owner
                self._trigger_cancel_locked(slot, wait_for_owner, persist_cancel=persist_cancel)

            remaining = deadline - self._clock()
            if remaining <= 0:
                raise HubError("CANCEL_TIMEOUT", "等待旧回合收敛超时，未启动新回合")
            try:
                await asyncio.wait_for(wait_for_owner.done_event.wait(), timeout=remaining)
            except TimeoutError as exc:
                raise HubError("CANCEL_TIMEOUT", "等待旧回合收敛超时，未启动新回合") from exc

    async def acquire_exclusive(
        self,
        key: SlotKey,
        kind: ExclusiveOpKind,
        *,
        allow_during_drain: bool = False,
    ) -> OpHandle:
        """Reserve an IDLE slot in EXCLUSIVE (short lock only)."""
        slot = self.slot(key)
        async with slot.lock:
            if not allow_during_drain and self._draining:
                raise HubError("SERVICE_DRAINING", "服务正在发布排空或即将重启，暂停接收新操作")
            if slot.owner is not None:
                raise HubError("AGENT_BUSY", "该 Agent 正在执行操作，请稍候或先取消当前回合")
            handle = OpHandle(kind=kind, state="EXCLUSIVE")
            slot.owner = handle
            return handle

    async def transition_to_finalizing(self, key: SlotKey, handle: OpHandle) -> None:
        slot = self.slot(key)
        async with slot.lock:
            if slot.owner is not handle:
                raise RuntimeError("OpHandle no longer owns slot during transition_to_finalizing")
            handle.state = "FINALIZING"
            handle.finalizing_or_done.set()

    async def release_op(self, key: SlotKey, handle: OpHandle) -> None:
        slot = self.slot(key)
        async with slot.lock:
            if slot.owner is handle:
                slot.owner = None
                handle.finalizing_or_done.set()
                handle.done_event.set()

    async def run_exclusive[T](
        self,
        key: SlotKey,
        kind: ExclusiveOpKind,
        action: Callable[[], Awaitable[T] | T],
        *,
        evict_process: bool = False,
        allow_during_drain: bool = False,
    ) -> T:
        """Run an exclusive operation (rollback/switch/lifecycle/restrict) with optional process close."""
        handle = await self.acquire_exclusive(key, kind, allow_during_drain=allow_during_drain)
        slot = self.slot(key)
        try:
            if evict_process:
                await self._close_pooled_while_owned(slot, handle)
            result = action()
            return await result if asyncio.iscoroutine(result) else result
        finally:
            await self.release_op(key, handle)

    async def evict_slot(
        self,
        key: SlotKey,
        *,
        kind: Literal["evict", "idle_reap"] = "evict",
        only_if_idle_for: float | None = None,
        allow_during_drain: bool = True,
    ) -> bool:
        """Evict an idle slot's pooled CLI via EXCLUSIVE; never releases slot before rpc.close() finishes."""
        slot = self._slots.get(key)
        if slot is None:
            return False
        async with slot.lock:
            if not allow_during_drain and self._draining:
                return False
            if slot.owner is not None or slot.pooled is None:
                return False
            target = slot.pooled
            if (
                only_if_idle_for is not None
                and (self._clock() - target.last_used) < only_if_idle_for
            ):
                return False
            handle = OpHandle(kind=kind, state="EXCLUSIVE")
            slot.owner = handle

        try:
            target.dirty = True
            with suppress(Exception):
                await target.rpc.close()
        finally:
            async with slot.lock:
                if slot.pooled is target:
                    slot.pooled = None
                if slot.owner is handle:
                    slot.owner = None
                    handle.finalizing_or_done.set()
                    handle.done_event.set()
        return True

    async def evict_all_idle(self) -> int:
        """Evict all currently IDLE pooled processes via EXCLUSIVE (used after global Settings change)."""
        evicted = 0
        for key in list(self._slots):
            if await self.evict_slot(key, kind="evict", allow_during_drain=True):
                evicted += 1
        return evicted

    # ------------------------------------------------------------------
    # R2-2 Cancellation (3 boundaries + single coalesced cancel_task)
    # ------------------------------------------------------------------

    async def request_cancel(
        self,
        key: SlotKey,
        *,
        persist_cancel: Callable[[str | None], None] | None = None,
    ) -> str | None:
        """Cancel an active turn under R2-2 boundaries; always permitted during drain."""
        slot = self._slots.get(key)
        if slot is None:
            return None
        async with slot.lock:
            owner = slot.owner
            if owner is None or owner.kind not in ("send", "compact"):
                return None
            return self._trigger_cancel_locked(slot, owner, persist_cancel=persist_cancel)

    def _trigger_cancel_locked(
        self,
        slot: Slot,
        owner: OpHandle,
        *,
        persist_cancel: Callable[[str | None], None] | None = None,
    ) -> str | None:
        # Must be called while holding slot.lock (zero await inside).
        if owner.state == "FINALIZING":
            # Boundary #2: FINALIZING only waits; never rewrites cancel_requested, cancels, or kills.
            return owner.turn_id
        if not owner.cancel_persisted and persist_cancel is not None:
            persist_cancel(owner.turn_id)
            owner.cancel_persisted = True
        owner.cancel_event.set()
        if owner.state == "PREPARING":
            # Boundary #1: PREPARING never force-kills an existing healthy pooled CLI.
            return owner.turn_id
        if owner.state == "RUNNING" and owner.cancel_task is None:
            # Boundary #3: coalesce repeated cancels into one 5s-bounded send + converge watchdog.
            owner.cancel_task = asyncio.create_task(self._run_cancel(slot, owner))
        return owner.turn_id

    async def _run_cancel(self, slot: Slot, owner: OpHandle) -> None:
        target = owner.cli
        if target is None:
            return
        try:
            # The 5s grace window wraps BOTH sending the native cancel notification/request AND
            # waiting for convergence into FINALIZING/done so a blocked stdin pipe still kills on time.
            async with asyncio.timeout(self._cancel_grace_sec):
                await self._send_native_cancel(target, owner, timeout=self._cancel_grace_sec)
                await owner.finalizing_or_done.wait()
        except (TimeoutError, HubError):
            await self._force_kill_if_still_running(slot, owner, target)

    async def _send_native_cancel(
        self, target: PooledCli, owner: OpHandle, *, timeout: float
    ) -> None:
        if target.backend == "agy":
            await target.rpc.notify(
                "session/cancel",
                {"sessionId": target.native_session_id},
                timeout=timeout,
            )
            return
        # Codex: turn/interrupt requires native_turn_id (known immediately for turn/start, or once
        # claimed for compact). If compact has not yet claimed turn_id, fall through to grace wait.
        if owner.native_turn_id:
            await target.rpc.request(
                "turn/interrupt",
                {
                    "threadId": target.native_session_id,
                    "turnId": owner.native_turn_id,
                },
                timeout=min(3.0, timeout),
            )

    async def _force_kill_if_still_running(
        self, slot: Slot, owner: OpHandle, target: PooledCli
    ) -> None:
        # By-instance CAS: only kill if this exact owner is still RUNNING on this exact PooledCli.
        async with slot.lock:
            if slot.owner is not owner or owner.state != "RUNNING" or owner.cli is not target:
                return
            target.dirty = True
            if slot.pooled is target:
                slot.pooled = None
        await self._force_killer(target.rpc)

    # ------------------------------------------------------------------
    # Process pool lifecycle, R2-1 prepare-and-commit, B1/B4 execution guard
    # ------------------------------------------------------------------

    async def _close_pooled_while_owned(self, slot: Slot, handle: OpHandle) -> None:
        async with slot.lock:
            if slot.owner is not handle:
                raise RuntimeError("OpHandle no longer owns slot")
            target = slot.pooled
        if target is None:
            return
        target.dirty = True
        with suppress(Exception):
            await target.rpc.close()
        async with slot.lock:
            if slot.pooled is target:
                slot.pooled = None

    def _on_cli_exit(self, key: SlotKey, box: list[PooledCli | None], _err: HubError) -> None:
        target = box[0]
        if target is None:
            return
        target.dirty = True
        slot = self._slots.get(key)
        if slot is not None and slot.pooled is target:
            slot.pooled = None

    def _on_cli_commands(
        self,
        key: SlotKey,
        box: list[PooledCli | None],
        session_id: str,
        commands: list[Object],
    ) -> None:
        target = box[0]
        if target is None or target.native_session_id != session_id:
            return
        target.commands = [dict(c) for c in commands]
        target.commands_ready.set()
        if self.events is not None:
            self.events.publish(
                "agent.commands",
                {
                    "project_key": key[0],
                    "agent_id": key[1],
                    "backend": target.backend,
                    "commands": [dict(c) for c in commands],
                },
            )

    async def ensure_process(
        self,
        slot: Slot,
        handle: OpHandle,
        store: Sessions,
        agent: Object,
        plan: Plan,
        session_id: str | None,
        *,
        bind_session: Callable[[str], None] | None = None,
    ) -> tuple[Any, PooledCli]:
        """Return a warm reusable PooledCli or close the old one before starting a fresh process."""
        if handle.cancel_event.is_set():
            raise asyncio.CancelledError()
        backend_name: Engine = agent["backend"]
        backend = self._backend_factory(store, backend_name, agent["agent_id"])
        desired_config = backend.launch_config(plan, session_id)

        async with slot.lock:
            if slot.owner is not handle:
                raise RuntimeError("OpHandle no longer owns slot in ensure_process")
            existing = slot.pooled
            if existing is not None and existing.is_reusable(desired_config, session_id):
                existing.last_used = self._clock()
                return backend, existing

        # Single-process invariant: close incompatible/dead old process BEFORE spawning a new one.
        if existing is not None:
            await self._close_pooled_while_owned(slot, handle)

        if handle.cancel_event.is_set():
            raise asyncio.CancelledError()

        box: list[PooledCli | None] = [None]
        if backend_name == "agy":
            cli = backend.connect_resident(
                plan,
                on_commands=lambda sid, cmds: self._on_cli_commands(slot.key, box, sid, cmds),
                on_exit=lambda err: self._on_cli_exit(slot.key, box, err),
            )
        else:
            cli = backend.connect_resident(
                on_exit=lambda err: self._on_cli_exit(slot.key, box, err),
            )

        entered = False
        try:
            await _await_cancellable(cli.__aenter__(), handle.cancel_event)
            entered = True
            if backend_name == "agy":
                native_sid = await _await_cancellable(
                    backend.open_session(cli, plan, session_id), handle.cancel_event
                )
                if handle.cancel_event.is_set():
                    raise asyncio.CancelledError()
                if not session_id and bind_session is not None:
                    bind_session(native_sid)
            else:
                native_sid = await _await_cancellable(
                    backend.open_thread(cli, plan, session_id, bind_session=bind_session),
                    handle.cancel_event,
                )
        except BaseException:
            if entered:
                with suppress(Exception):
                    await cli.close()
            raise

        actual_config = backend.launch_config(plan, native_sid)
        pooled = PooledCli(
            project_key=slot.key[0],
            agent_id=slot.key[1],
            backend=backend_name,
            rpc=cli,
            launch_config=actual_config,
            native_session_id=native_sid,
            last_used=self._clock(),
        )
        box[0] = pooled
        if backend_name == "agy" and hasattr(cli, "commands_for"):
            if (cached := cli.commands_for(native_sid)) is not None:
                pooled.commands = cached
                pooled.commands_ready.set()

        async with slot.lock:
            if slot.owner is not handle or handle.cancel_event.is_set() or not cli.is_alive:
                # Discard unready connection if cancelled/exited right before install.
                must_close = True
            else:
                slot.pooled = pooled
                must_close = False
        if must_close:
            pooled.dirty = True
            with suppress(Exception):
                await cli.close()
            if handle.cancel_event.is_set():
                raise asyncio.CancelledError()
            raise HubError("CLI_EXITED", "后端已结束，请检查 CLI 安装和登录状态。")
        return backend, pooled

    def _final_verify_and_commit_sync(
        self,
        slot: Slot,
        handle: OpHandle,
        store: Sessions,
        agent_id: str,
        backend: Any,
        pooled: PooledCli,
        verified_myai_digest: str | None,
    ) -> tuple[Literal["ok", "config_changed", "dead"], Plan | None]:
        """R2-1 ZERO-AWAIT final synchronous gate before transitioning PREPARING -> RUNNING."""
        # Single-threaded asyncio loop + zero await inside all slot.lock sections guarantees
        # this synchronous check-and-commit step is atomic with every slot.lock critical section.
        assert not slot.lock.locked()
        if handle.cancel_event.is_set():
            raise asyncio.CancelledError()
        if slot.owner is not handle:
            raise RuntimeError("OpHandle no longer owns slot at final verification")
        if pooled.dirty or not pooled.rpc.is_alive:
            return "dead", None
        fresh_agent = store.agent(agent_id)
        final_plan = self._plan_compiler(store, fresh_agent)
        final_digest = (
            spec_digest(final_plan.servers["myai_tools"]) if final_plan.mcp_only else None
        )
        final_config = backend.launch_config(final_plan, pooled.native_session_id)
        if final_config != pooled.launch_config or final_digest != verified_myai_digest:
            return "config_changed", None
        # Exact same event-loop step: transition to RUNNING and bind active cli (zero await!).
        handle.state = "RUNNING"
        handle.cli = pooled
        pooled.last_used = self._clock()
        return "ok", final_plan

    async def prepare_and_run_turn[T](
        self,
        key: SlotKey,
        handle: OpHandle,
        store: Sessions,
        agent_id: str,
        session_id: str | None,
        send_turn: Callable[[Any, PooledCli, Plan, dict[str, bool]], Awaitable[T]],
        *,
        compact: bool = False,
        verified_myai_digest: str | None = None,
        bind_session: Callable[[str], None] | None = None,
    ) -> T:
        """Run R2-1 prepare-and-ensure (max 2 tries), zero-await final gate, B1 no-replay, and B4 eviction.

        No turn-level timeout is applied (#29). Caller owns acquiring/releasing `handle` and
        transitioning to FINALIZING in S3b.
        """
        slot = self.slot(key)
        current_sid = session_id
        current_digest = verified_myai_digest

        def on_bind(new_sid: str) -> None:
            nonlocal current_sid
            current_sid = new_sid
            if bind_session is not None:
                bind_session(new_sid)

        committed: tuple[Any, PooledCli, Plan] | None = None
        for attempt in range(2):
            if handle.cancel_event.is_set():
                raise asyncio.CancelledError()
            agent = store.agent(agent_id)
            try:
                plan = self._plan_compiler(store, agent)
            except BaseException:
                await self._close_pooled_while_owned(slot, handle)
                raise

            if plan.mcp_only:
                digest = spec_digest(plan.servers["myai_tools"])
                if digest != current_digest:
                    await _await_cancellable(self._files_verifier(plan, store), handle.cancel_event)
                    current_digest = digest
            else:
                current_digest = None

            backend, pooled = await self.ensure_process(
                slot, handle, store, agent, plan, current_sid, bind_session=on_bind
            )
            current_sid = pooled.native_session_id

            # R4-1 / R5: Wait for AGY commands_ready BEFORE the zero-await final verification gate.
            if compact and agent["backend"] == "agy":
                await backend.ensure_compact_supported(
                    pooled.rpc,
                    pooled.native_session_id,
                    timeout=self._commands_wait_sec,
                    cancel_event=handle.cancel_event,
                )

            # R2-1: ZERO-AWAIT synchronous final verification + commit to RUNNING.
            try:
                verdict, final_plan = self._final_verify_and_commit_sync(
                    slot, handle, store, agent_id, backend, pooled, current_digest
                )
            except BaseException:
                # Evict stale pooled process if config became invalid (keep healthy pool on cancel).
                if slot.owner is handle and not handle.cancel_event.is_set():
                    await self._close_pooled_while_owned(slot, handle)
                raise

            if verdict == "ok":
                assert final_plan is not None
                committed = (backend, pooled, final_plan)
                break

            # Config changed or process died before send: close old process and retry once.
            await self._close_pooled_while_owned(slot, handle)
            if attempt == 1:
                if verdict == "dead":
                    raise HubError("CLI_EXITED", "后端已结束，请检查 CLI 安装和登录状态。")
                raise HubError(
                    "CONFIG_CHANGED", "准备回合期间权限配置连续变更，未发出原生请求，请重试"
                )

        assert committed is not None
        backend, pooled, final_plan = committed

        # B1: Once committed to RUNNING and sent, NEVER retry or replay on any error/exit.
        # B4: If boundary is not confirmed (or process died/marked dirty), evict & close before return.
        boundary_state: dict[str, bool] = {"confirmed": False}
        failed = False
        try:
            return await send_turn(backend, pooled, final_plan, boundary_state)
        except BaseException:
            failed = True
            raise
        finally:
            await self.transition_to_finalizing(key, handle)
            await self.finalize_turn_cli(
                key,
                handle,
                pooled,
                boundary_confirmed=boundary_state.get("confirmed", False),
                failed=failed,
            )

    async def finalize_turn_cli(
        self,
        key: SlotKey,
        handle: OpHandle,
        target: PooledCli,
        *,
        boundary_confirmed: bool,
        failed: bool,
    ) -> None:
        """Evict and close pooled CLI when boundary is unconfirmed or process is unhealthy (B4)."""
        slot = self.slot(key)
        must_evict = not boundary_confirmed or failed or target.dirty or not target.rpc.is_alive
        if not must_evict:
            target.last_used = self._clock()
            return
        target.dirty = True
        async with slot.lock:
            if slot.pooled is target:
                slot.pooled = None
        with suppress(Exception):
            await target.rpc.close()

    # ------------------------------------------------------------------
    # Decision #28: --idle-minutes idle reaping (no LRU cap)
    # ------------------------------------------------------------------

    async def reap_idle_once(self) -> int:
        """Close idle pooled processes exceeding idle_minutes via EXCLUSIVE (0 = never reap)."""
        if self._idle_minutes <= 0 or self._draining:
            return 0
        ttl_sec = self._idle_minutes * 60.0
        reaped = 0
        for key in list(self._slots):
            if await self.evict_slot(
                key,
                kind="idle_reap",
                only_if_idle_for=ttl_sec,
                allow_during_drain=False,
            ):
                reaped += 1
        return reaped

    def start_reaper(self) -> None:
        if self._reaper_task is not None and not self._reaper_task.done():
            return
        self._reaper_stop.clear()
        self._reaper_task = asyncio.create_task(self._reaper_loop())

    async def stop_reaper(self) -> None:
        self._reaper_stop.set()
        if self._reaper_task is not None:
            task = self._reaper_task
            self._reaper_task = None
            with suppress(asyncio.CancelledError):
                await task

    async def _reaper_loop(self) -> None:
        while not self._reaper_stop.is_set():
            try:
                await asyncio.wait_for(self._reaper_stop.wait(), timeout=self._reap_interval_sec)
                break
            except TimeoutError:
                await self.reap_idle_once()
