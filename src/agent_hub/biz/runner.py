"""Resident CLI process pool, concurrency kernel, turn execution, recovery, and shutdown (L2 S3)."""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
import signal
import sqlite3
import threading
import time
from collections.abc import Awaitable, Callable, Iterable, Sequence
from contextlib import contextmanager, nullcontext, suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from ..logic.backends.base import (
    AnswerOp,
    DeltaOp,
    ProjectionOp,
    Result,
    TraceSpliceOp,
    diff_trace_splice,
)
from ..logic.backends.codex import ThreadInfo
from ..logic.common import Engine, HubError, Object
from ..logic.sessions import Sessions, TraceMode, outline_trace
from ..logic.sessions import now as sessions_now
from ..logic.subproc import (
    clear_loop_shutdown_deadline,
    drain_cleanups,
    get_loop_reap_deadline,
    get_loop_shutdown_deadline,
    kill_remaining_owned_pgids,
    owned_pgids_snapshot,
    set_loop_shutdown_deadline,
    signal_owned_pgid,
)
from ..logic.tool_policy import Plan, spec_digest
from ..logic.workspace import (
    BUDGET_SEC,
    SHUTDOWN_REASON,
    TIMEOUT_REASON,
    Probe,
    compare,
    snapshot,
)
from .events import EventBus
from .runtime import driver, plan_for, require_files, summary_conflict
from .slash import (
    ResolvedSkills,
    SlashResult,
    codex_builtin_commands,
    normalize_agy_commands,
    resolve_codex_skills,
)
from .slash import classify_codex_prompt as _classify_codex_prompt

logger = logging.getLogger(__name__)

DEFAULT_IDLE_MINUTES = 5.0
REAP_INTERVAL_SEC = 30.0
CANCEL_GRACE_SEC = 5.0
FINALIZE_WAIT_SEC = 12.0
COMMANDS_WAIT_SEC = 5.0
SKILLS_DEBOUNCE_SEC = 0.3
PROGRESS_INTERVAL_SEC = 0.5
WORKSPACE_TIMEOUT_SEC = BUDGET_SEC
LOCK_RETRY_DELAYS: tuple[float, ...] = (0.05, 0.1, 0.2, 0.4, 0.8)
NON_LOCK_INITIAL_RETRY_SEC = 30.0
NON_LOCK_MAX_RETRY_SEC = 120.0
_EMPTY_RESOLVED_SKILLS = ResolvedSkills((), {}, {}, frozenset())

STORAGE_CONFLICT: Object = {
    "code": "STORAGE_UNAVAILABLE",
    "message": "上一回合终态写入本地数据库失败，正在等待存储恢复后自动补写。",
}
DAEMON_RESTARTED_ERROR: Object = {
    "code": "DAEMON_RESTARTED",
    "message": "Agent Hub 服务已重启，该回合已中断，可继续发送消息。",
}

type SlotKey = tuple[str, str]
type SlotState = Literal["IDLE", "PREPARING", "RUNNING", "FINALIZING", "EXCLUSIVE"]
TURN_OP_KINDS: frozenset[str] = frozenset({"send", "compact", "review"})
type TurnOpKind = Literal["send", "compact", "review"]
type ExclusiveOpKind = Literal[
    "rollback",
    "switch",
    "lifecycle",
    "restrict",
    "evict",
    "idle_reap",
    "fork",
    "rename",
    "model",
    "inspect",
]
type OpKind = Literal[
    "send",
    "compact",
    "review",
    "rollback",
    "switch",
    "lifecycle",
    "restrict",
    "evict",
    "idle_reap",
    "fork",
    "rename",
    "model",
    "inspect",
]


@dataclass(frozen=True)
class TurnDispatchPayload:
    """Pre-parsed Codex turn payload passed from Service to Runner (zero re-parsing; D4-3)."""

    input_items: Sequence[Object] | None = None
    review_target: Object | None = None
    skill_gen: int | None = None
    skill_name: str | None = None
    skill_path: str | None = None


@dataclass
class CodexSkillCache:
    """Per-project Codex skills cache with monotonic invalidation generation and pre-resolved views."""

    resolved: ResolvedSkills = field(default_factory=lambda: _EMPTY_RESOLVED_SKILLS)
    last_known_available_names: frozenset[str] = field(default_factory=frozenset)
    extra_roots_sig: tuple[str, ...] = ()
    gen: int = 0
    committed_gen: int = 0
    debounce_task: asyncio.Task[None] | None = None

    def valid(self, *, has_watcher: bool, extra_roots_sig: tuple[str, ...]) -> bool:
        """Only valid while a healthy resident Codex watcher exists, roots match, and gen is committed."""
        return (
            has_watcher
            and self.gen > 0
            and self.committed_gen == self.gen
            and self.extra_roots_sig == extra_roots_sig
        )


def _accepts_kwarg(fn: Any, name: str) -> bool:
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    if name in params:
        return True
    return any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())


async def _await_cancellable[T](coro: Awaitable[T], *cancel_events: asyncio.Event) -> T:
    """Await coro while immediately aborting if any cancel_event fires."""
    if any(ev.is_set() for ev in cancel_events):
        if asyncio.iscoroutine(coro):
            coro.close()
        raise asyncio.CancelledError()
    main = asyncio.ensure_future(coro)
    watchers = [asyncio.create_task(ev.wait()) for ev in cancel_events]
    try:
        done, _ = await asyncio.wait({main, *watchers}, return_when=asyncio.FIRST_COMPLETED)
        if main in done:
            return main.result()
        main.cancel()
        with suppress(BaseException):
            await main
        raise asyncio.CancelledError()
    finally:
        if not main.done():
            main.cancel()
            with suppress(BaseException):
                await main
        for w in watchers:
            if not w.done():
                w.cancel()
        if watchers:
            await asyncio.gather(*watchers, return_exceptions=True)


_FORCE_KILL_TERM_GRACE_SEC = 0.2


async def _default_force_kill(rpc: Any) -> None:
    """Briefly SIGTERM (~0.2s) so in-group filter_mcp proxies can kill upstream PGIDs, then SIGKILL and close."""
    proc = getattr(rpc, "proc", None)
    pid = getattr(proc, "pid", None)
    if isinstance(pid, int) and pid > 0:
        if signal_owned_pgid(pid, signal.SIGTERM):
            loop = asyncio.get_running_loop()
            until = loop.time() + _FORCE_KILL_TERM_GRACE_SEC
            while loop.time() < until and signal_owned_pgid(pid, 0):
                await asyncio.sleep(min(0.02, max(0.0, until - loop.time())))
        if not signal_owned_pgid(pid, signal.SIGKILL) and getattr(proc, "returncode", None) is None:
            with suppress(ProcessLookupError, PermissionError, OSError):
                os.kill(pid, signal.SIGKILL)
    with suppress(Exception):
        await rpc.close()


def _is_lock_error(exc: BaseException) -> bool:
    if isinstance(exc, sqlite3.OperationalError):
        msg = str(exc).lower()
        return "locked" in msg or "busy" in msg
    return False


def _fast_lock(store: Any, ms: int = 5):
    fn = getattr(store, "lock_timeout", None)
    return fn(ms) if fn is not None else nullcontext()


async def _run_bounded(func: Callable[..., Any], *args: Any, timeout: float) -> Any:
    loop = asyncio.get_running_loop()
    future: asyncio.Future[Any] = loop.create_future()

    def finish(setter: Callable[[Any], None], value: Any) -> None:
        if not future.done():
            setter(value)

    def worker() -> None:
        try:
            value = func(*args)
        except BaseException as exc:
            with suppress(RuntimeError):
                loop.call_soon_threadsafe(finish, future.set_exception, exc)
        else:
            with suppress(RuntimeError):
                loop.call_soon_threadsafe(finish, future.set_result, value)

    threading.Thread(target=worker, daemon=True).start()
    return await asyncio.wait_for(future, timeout=timeout)


async def _safe_snapshot(
    project: Path,
    *,
    budget: float | None = None,
    stop_event: threading.Event | None = None,
) -> Probe:
    eff_budget = WORKSPACE_TIMEOUT_SEC if budget is None else budget
    try:
        if stop_event is not None or budget is not None:
            try:
                return await _run_bounded(
                    lambda: snapshot(project, budget=eff_budget, stop_event=stop_event),
                    timeout=eff_budget,
                )
            except TypeError:
                return await _run_bounded(snapshot, project, timeout=eff_budget)
        return await _run_bounded(snapshot, project, timeout=eff_budget)
    except TimeoutError:
        if stop_event is not None and stop_event.is_set():
            return Probe(reason=SHUTDOWN_REASON)
        return Probe(reason=TIMEOUT_REASON)
    except Exception:
        return Probe(reason="工作区检测异常，未检测工作区变化")


async def _safe_compare(
    project: Path,
    before: Probe,
    *,
    budget: float | None = None,
    stop_event: threading.Event | None = None,
) -> tuple[list[str] | None, str | None]:
    eff_budget = WORKSPACE_TIMEOUT_SEC if budget is None else budget
    try:
        if stop_event is not None or budget is not None:
            try:
                return await _run_bounded(
                    lambda: compare(project, before, budget=eff_budget, stop_event=stop_event),
                    timeout=eff_budget,
                )
            except TypeError:
                return await _run_bounded(compare, project, before, timeout=eff_budget)
        return await _run_bounded(compare, project, before, timeout=eff_budget)
    except TimeoutError:
        if stop_event is not None and stop_event.is_set():
            return None, SHUTDOWN_REASON
        return None, TIMEOUT_REASON
    except Exception:
        return None, "工作区检测异常，未检测工作区变化"


class _ProgressReporter:
    """Throttle SQLite progress writes: single serialization, answer-only UPDATE when trace unchanged."""

    def __init__(
        self,
        store: Sessions,
        key: str,
        interval: float = PROGRESS_INTERVAL_SEC,
        *,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._store = store
        self._key = key
        self._interval = interval
        self._loop = asyncio.get_running_loop()
        self._clock = clock or self._loop.time
        self._last_write: float | None = None
        self._last_sent: tuple[str, str] = ("", "[]")
        self._last_trace: list[Object] | None = None
        self._pending: tuple[str, list[Object]] | None = None
        self._timer: asyncio.TimerHandle | None = None
        self._closed = False

    def __call__(self, answer: str, trace: list[Object]) -> None:
        if self._closed:
            return
        if self._pending is None and answer == self._last_sent[0] and trace is self._last_trace:
            return
        self._pending = (answer, trace)
        if self._timer is not None:
            return
        now_ts = self._clock()
        if self._last_write is None or now_ts - self._last_write >= self._interval:
            self._flush(now_ts, schedule_retry=True)
            return
        delay = max(0.0, self._interval - (now_ts - self._last_write))
        self._timer = self._loop.call_later(delay, self._on_timer)

    def _flush(self, ts: float, *, schedule_retry: bool) -> bool:
        pending = self._pending
        if pending is None:
            return True
        answer, trace = pending
        if answer == self._last_sent[0] and trace is self._last_trace:
            self._pending = None
            return True
        encoded = self._last_sent[1] if trace is self._last_trace else json.dumps(trace)
        if (answer, encoded) == self._last_sent:
            self._pending = None
            self._last_trace = trace
            return True
        trace_payload = encoded if encoded != self._last_sent[1] else None
        try:
            with _fast_lock(self._store):
                self._store.progress(self._key, answer=answer, trace=trace_payload)
        except sqlite3.Error as exc:
            if _is_lock_error(exc):
                if schedule_retry and not self._closed and self._timer is None:
                    self._timer = self._loop.call_later(self._interval, self._on_timer)
            else:
                # Non-transient DB error: stop retrying progress writes without blocking finish().
                self._closed = True
                self._pending = None
            return False
        self._pending = None
        self._last_write = ts
        self._last_sent = (answer, encoded)
        self._last_trace = trace
        return True

    def _on_timer(self) -> None:
        self._timer = None
        if self._closed or self._pending is None:
            return
        self._flush(self._clock(), schedule_retry=True)

    def close(self, *, flush: bool) -> None:
        if self._closed:
            return
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        self._closed = True
        if flush and self._pending is not None:
            self._flush(self._clock(), schedule_retry=False)
        self._pending = None


def _overlay_turn(
    record: Object, src: LiveTurn | PendingFinish, *, include_trace: TraceMode
) -> Object:
    merged = dict(record)
    merged["status"] = src.status
    merged["answer"] = src.answer
    merged["usage"] = src.usage
    merged["error"] = src.error
    merged["workspace_changed"] = src.workspace_changed
    merged["workspace_note"] = src.workspace_note
    merged["finished_at"] = src.finished_at
    if include_trace == "outline":
        merged["trace"] = outline_trace(src.trace)
    elif include_trace:
        merged["trace"] = [dict(e) for e in src.trace]
    return merged


@dataclass
class LiveTurn:
    """Authoritative in-memory projection for an active turn (merged synchronously into reads)."""

    project_key: str
    agent_id: str
    session_id: str
    turn_id: str
    action: str
    prompt: str
    source: str | None
    created_at: str
    status: str = "running"
    answer: str = ""
    trace: list[Object] = field(default_factory=list)
    usage: Object | None = None
    error: Object | None = None
    workspace_changed: list[str] | None = None
    workspace_note: str | None = None
    finished_at: str | None = None

    def apply_ops(self, ops: Iterable[ProjectionOp]) -> None:
        for op in ops:
            if isinstance(op, DeltaOp):
                self.answer += op.delta
            elif isinstance(op, AnswerOp):
                self.answer = op.answer
            elif isinstance(op, TraceSpliceOp):
                self.trace[op.index : op.index + op.delete_count] = [dict(e) for e in op.entries]
                if op.answer is not None:
                    self.answer = op.answer

    def overlay_on(self, record: Object, *, include_trace: TraceMode = True) -> Object:
        return _overlay_turn(record, self, include_trace=include_trace)


@dataclass
class PendingFinish:
    """Unpersisted authoritative terminal payload awaiting single-flight serial compensation (R3-5)."""

    store: Sessions
    project_key: str
    agent_id: str
    session_id: str
    turn_id: str
    status: str
    answer: str
    trace: list[Object]
    usage: Object | None
    error: Object | None
    workspace_changed: list[str] | None
    workspace_note: str | None
    finished_at: str
    is_lock_error: bool
    last_error: str
    next_retry_at: float
    retry_delay: float = NON_LOCK_INITIAL_RETRY_SEC
    native_turn: str | None = None

    def overlay_on(self, record: Object, *, include_trace: TraceMode = True) -> Object:
        return _overlay_turn(record, self, include_trace=include_trace)

    def matches_db_turn(self, row: Object) -> bool:
        return (
            row.get("status") == self.status
            and row.get("finished_at") == self.finished_at
            and row.get("answer") == self.answer
            and row.get("error") == self.error
        )


def _resolve_agent_model(agent: Object) -> str | None:
    model = agent.get("model")
    if model is None and isinstance(agent.get("profile"), dict):
        models = agent["profile"].get("models")
        if isinstance(models, dict):
            model = models.get(agent.get("backend"))
    return model


def _agent_summary_payload(
    project_key: str,
    agent: Object,
    *,
    conflict: Object | None,
    status: str | None = None,
    active_turn_id: str | None = None,
    active_started_at: str | None = None,
    last_finished_at: str | None = None,
    deleted: bool = False,
) -> Object:
    resolved_status = status if status is not None else agent.get("status", "idle")
    return {
        "project_key": project_key,
        "agent_id": agent["agent_id"],
        "backend": agent["backend"],
        "name": agent["name"],
        "model": _resolve_agent_model(agent),
        "source": agent.get("source"),
        "status": resolved_status,
        "active_session_id": agent["active_session_id"],
        "active_turn_id": active_turn_id,
        "active_started_at": active_started_at,
        "last_finished_at": (
            last_finished_at if last_finished_at is not None else agent.get("last_finished_at")
        ),
        "closed": resolved_status == "closed",
        "deleted": deleted,
        "conflict": conflict,
        "created_at": agent["created_at"],
    }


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
    commands_invalidated: bool = False
    dirty: bool = False
    installed: bool = False
    close_task: asyncio.Task[None] | None = None
    runtime_model: str | None = None
    runtime_effort: str | None = None

    def is_reusable(self, launch_config: tuple[Any, ...], session_id: str | None) -> bool:
        return (
            not self.dirty
            and self.close_task is None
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
    live_turn: LiveTurn | None = None
    task: asyncio.Task[Any] | None = None
    cancel_event: asyncio.Event = field(default_factory=asyncio.Event)
    native_turn_ready: asyncio.Event = field(default_factory=asyncio.Event)
    finalizing_or_done: asyncio.Event = field(default_factory=asyncio.Event)
    done_event: asyncio.Event = field(default_factory=asyncio.Event)
    cancel_task: asyncio.Task[None] | None = None
    cancel_persisted: bool = False
    native_cancel_sent: bool = False
    finished_at: str | None = None

    @property
    def is_turn(self) -> bool:
        return self.kind in TURN_OP_KINDS

    def bind_native_turn(self, native_turn_id: str) -> None:
        self.native_turn_id = native_turn_id
        self.native_turn_ready.set()


@dataclass
class Slot:
    """Per-agent concurrency slot guarded by a short lock (never held across any await)."""

    key: SlotKey
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    owner: OpHandle | None = None
    pooled: PooledCli | None = None
    dirty_finish: PendingFinish | None = None
    flush_task: asyncio.Task[bool] | None = None

    @property
    def state(self) -> SlotState:
        return "IDLE" if self.owner is None else self.owner.state


class Runner:
    """Resident CLI pool, concurrency kernel, turn execution, recovery, and graceful shutdown."""

    def __init__(
        self,
        events: EventBus | None = None,
        *,
        idle_minutes: float = DEFAULT_IDLE_MINUTES,
        reap_interval_sec: float = REAP_INTERVAL_SEC,
        cancel_grace_sec: float = CANCEL_GRACE_SEC,
        finalize_wait_sec: float = FINALIZE_WAIT_SEC,
        commands_wait_sec: float = COMMANDS_WAIT_SEC,
        skills_debounce_sec: float = SKILLS_DEBOUNCE_SEC,
        progress_interval_sec: float = PROGRESS_INTERVAL_SEC,
        lock_retry_delays: tuple[float, ...] = LOCK_RETRY_DELAYS,
        clock: Callable[[], float] = time.monotonic,
        now_fn: Callable[[], str] = sessions_now,
        backend_factory: Callable[[Sessions, Engine, str], Any] = driver,
        plan_compiler: Callable[[Sessions, Object], Plan] = plan_for,
        files_verifier: Callable[[Plan, Sessions], Awaitable[None]] = require_files,
        snapshot_fn: Callable[[Path], Awaitable[Probe]] = _safe_snapshot,
        compare_fn: Callable[[Path, Probe], Awaitable[tuple[list[str] | None, str | None]]] = (
            _safe_compare
        ),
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
        self._skills_debounce_sec = float(skills_debounce_sec)
        self._progress_interval_sec = float(progress_interval_sec)
        self._lock_retry_delays = tuple(lock_retry_delays)
        self._clock = clock
        self._now_fn = now_fn
        self._backend_factory = backend_factory
        self._plan_compiler = plan_compiler
        self._files_verifier = files_verifier
        self._snapshot_fn = snapshot_fn
        self._compare_fn = compare_fn
        self._force_killer = force_killer or _default_force_kill
        self._slots: dict[SlotKey, Slot] = {}
        self._draining = False
        self._shutting_down = False
        self._shutdown_event = asyncio.Event()
        self._shutdown_hard_killed = asyncio.Event()
        self._workspace_stop = threading.Event()
        self._shutdown_deadline: float | None = None
        self._turn_shutdown_deadline: float | None = None
        self._shutdown_kick_task: asyncio.Task[None] | None = None
        self._shutdown_watchdog_task: asyncio.Task[None] | None = None
        self._shutdown_begin_hooks: list[Callable[[], None]] = []
        self._shutdown_wait_hooks: list[Callable[[], Awaitable[None]]] = []
        self._reaper_stop = asyncio.Event()
        self._reaper_task: asyncio.Task[None] | None = None
        self._turn_tasks: set[asyncio.Task[Any]] = set()
        self._bg_close_tasks: set[asyncio.Task[None]] = set()
        self._pending_shared_probes: dict[tuple[str, str, str], asyncio.Task[Any]] = {}
        self._pending_probes: set[asyncio.Task[Any]] = set()
        self._skill_caches: dict[str, CodexSkillCache] = {}
        self._project_stores: dict[str, Sessions] = {}
        self._bg_skill_tasks: set[asyncio.Task[Any]] = set()
        self._pending_mutations: int = 0
        self.recovered_projects: set[str] = set()

    @property
    def idle_minutes(self) -> float:
        return self._idle_minutes

    @property
    def draining(self) -> bool:
        return self._draining

    @property
    def shutting_down(self) -> bool:
        return self._shutting_down

    @property
    def shutdown_event(self) -> asyncio.Event:
        return self._shutdown_event

    @property
    def interrupt_wait_sec(self) -> float:
        return self._cancel_grace_sec + self._finalize_wait_sec

    @property
    def active_ops(self) -> int:
        slot_ops = sum(1 for slot in self._slots.values() if slot.owner is not None)
        return slot_ops + self._pending_mutations

    @property
    def running_turns(self) -> int:
        return sum(
            1 for slot in self._slots.values() if slot.owner is not None and slot.owner.is_turn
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
        if self._shutting_down:
            raise HubError("SERVICE_DRAINING", "服务正在停机，不能重新开放派发")
        self._draining = False

    def require_not_draining(self) -> None:
        if self._draining or self._shutting_down:
            raise HubError("SERVICE_DRAINING", "服务正在发布排空或即将重启，暂停接收新变更。")

    @contextmanager
    def track_mutation(self):
        """Count an in-flight non-slot mutation (probe / desktop confirm / DB write) in active_ops."""
        self.require_not_draining()
        self._pending_mutations += 1
        try:
            yield
        finally:
            self._pending_mutations -= 1

    def slot(self, key: SlotKey) -> Slot:
        existing = self._slots.get(key)
        if existing is None:
            existing = Slot(key=key)
            self._slots[key] = existing
        return existing

    def pooled_for(self, key: SlotKey) -> PooledCli | None:
        slot = self._slots.get(key)
        return slot.pooled if slot is not None else None

    def _is_healthy_commands_owner(self, key: SlotKey, target: PooledCli) -> bool:
        slot = self._slots.get(key)
        return (
            slot is not None
            and slot.pooled is target
            and target.installed
            and not target.dirty
            and not target.commands_invalidated
            and target.close_task is None
            and bool(target.rpc.is_alive)
        )

    def agy_commands_for(self, key: SlotKey) -> list[Object] | None:
        """Return normalized AGY commands only if the pooled process is still the healthy active owner."""
        slot = self._slots.get(key)
        if slot is None or slot.pooled is None:
            return None
        pooled = slot.pooled
        if pooled.backend != "agy" or not self._is_healthy_commands_owner(key, pooled):
            return None
        cmds = (
            pooled.rpc.commands_for(pooled.native_session_id)
            if pooled.native_session_id and hasattr(pooled.rpc, "commands_for")
            else None
        )
        if cmds is None and pooled.commands_ready.is_set() and pooled.commands is not None:
            cmds = pooled.commands
        if cmds is None:
            return None
        return normalize_agy_commands(cmds)

    def check_compact_fast_reject(self, key: SlotKey) -> None:
        """Reject AGY structured compact pre-reservation if warm pool already lacks `compact`."""
        cmds = self.agy_commands_for(key)
        if cmds is not None and not any(c.get("name") == "compact" for c in cmds):
            raise HubError("COMPACT_UNAVAILABLE", "当前 AGY Agent 不支持原生 /compact 命令")

    # ------------------------------------------------------------------
    # L3-1b: Shared read-only probes tied directly to Runner shutdown
    # ------------------------------------------------------------------

    async def _await_probe_or_shutdown[T](
        self, task: asyncio.Task[T], *, cancel_on_client_cancel: bool
    ) -> T:
        """Await a probe task without blocking shutdown while its CLI cleans up."""
        if self._shutting_down:
            raise HubError("SERVICE_DRAINING", "服务正在停机，已中止探测请求")
        waiter = asyncio.shield(task)
        shutdown_waiter = asyncio.create_task(self._shutdown_event.wait())
        try:
            done, _ = await asyncio.wait(
                {waiter, shutdown_waiter}, return_when=asyncio.FIRST_COMPLETED
            )
            if waiter in done:
                try:
                    return await waiter
                except (asyncio.CancelledError, HubError):
                    if self._shutting_down:
                        raise HubError("SERVICE_DRAINING", "服务正在停机，已中止探测请求") from None
                    raise
            raise HubError("SERVICE_DRAINING", "服务正在停机，已中止探测请求")
        except asyncio.CancelledError:
            if self._shutting_down:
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

    async def run_shared_probe[T](
        self,
        project_key: str,
        kind: str,
        backend: str,
        factory: Callable[[], Awaitable[T]],
    ) -> T:
        """Share in-flight read-only CLI probes within one (project_key, kind, backend) scope."""
        if self._shutting_down:
            raise HubError("SERVICE_DRAINING", "服务正在停机，已中止探测请求")
        key = (project_key, kind, backend)
        task = self._pending_shared_probes.get(key)
        if task is None or task.done():

            async def _run() -> T:
                # §6.2 #1: re-check shutdown at coroutine entry before starting any CLI.
                if self._shutting_down:
                    raise HubError("SERVICE_DRAINING", "服务正在停机，已中止探测请求")
                return await factory()

            task = asyncio.create_task(_run())
            self._pending_shared_probes[key] = task
            self._pending_probes.add(task)

            def _done(t: asyncio.Task[Any], k: tuple[str, str, str] = key) -> None:
                self._pending_probes.discard(t)
                if self._pending_shared_probes.get(k) is t:
                    self._pending_shared_probes.pop(k, None)
                if not t.cancelled():
                    t.exception()

            task.add_done_callback(_done)
        return await self._await_probe_or_shutdown(task, cancel_on_client_cancel=False)

    async def run_probe[T](self, factory: Callable[[], Awaitable[T]]) -> T:
        """Run an isolated read-only probe tied to Runner's single shutdown convergence path."""
        if self._shutting_down:
            raise HubError("SERVICE_DRAINING", "服务正在停机，已中止探测请求")

        async def _run() -> T:
            if self._shutting_down:
                raise HubError("SERVICE_DRAINING", "服务正在停机，已中止探测请求")
            return await factory()

        task = asyncio.create_task(_run())
        self._pending_probes.add(task)

        def _done(t: asyncio.Task[Any]) -> None:
            self._pending_probes.discard(t)
            if not t.cancelled():
                t.exception()

        task.add_done_callback(_done)
        return await self._await_probe_or_shutdown(task, cancel_on_client_cancel=True)

    def cancel_pending_probes(self) -> None:
        """Cancel all in-flight shared/isolated probes and Codex skill background tasks."""
        for task in list(self._pending_probes):
            if not task.done():
                task.cancel()
        for cache in list(self._skill_caches.values()):
            if cache.debounce_task is not None and not cache.debounce_task.done():
                cache.debounce_task.cancel()
            cache.debounce_task = None
        for task in list(self._bg_skill_tasks):
            if not task.done():
                task.cancel()

    async def _wait_pending_probes(self) -> None:
        while True:
            pending = [
                t
                for t in (*list(self._pending_probes), *list(self._bg_skill_tasks))
                if not t.done()
            ]
            if not pending:
                break
            await asyncio.gather(*pending, return_exceptions=True)

    # ------------------------------------------------------------------
    # L3-1b: CodexSkillCache (D4-1 / D4-2 / §2.2 / §6.2 #4 & #5)
    # ------------------------------------------------------------------

    def _skill_cache(self, project_key: str) -> CodexSkillCache:
        return self._skill_caches.setdefault(project_key, CodexSkillCache())

    def _codex_watcher_count(self, project_key: str) -> int:
        count = 0
        for (pkey, _aid), slot in self._slots.items():
            if pkey != project_key:
                continue
            p = slot.pooled
            if (
                p is not None
                and p.backend == "codex"
                and p.installed
                and not p.dirty
                and p.close_task is None
                and bool(p.rpc.is_alive)
            ):
                count += 1
        return count

    def has_live_codex_watcher(self, project_key: str) -> bool:
        return self._codex_watcher_count(project_key) > 0

    def _pick_live_codex_watcher(self, project_key: str) -> PooledCli | None:
        for (pkey, _aid), slot in self._slots.items():
            if pkey != project_key:
                continue
            p = slot.pooled
            if (
                p is not None
                and p.backend == "codex"
                and p.installed
                and not p.dirty
                and p.close_task is None
                and bool(p.rpc.is_alive)
            ):
                return p
        return None

    def _codex_extra_roots_sig(self, store: Sessions) -> tuple[str, ...]:
        backend = self._backend_factory(store, "codex", "skills-probe")
        if hasattr(backend, "extra_skill_roots"):
            return tuple(backend.extra_skill_roots())
        return ()

    def invalidate_codex_skills(self, project_key: str, *, clear_last_known: bool = False) -> int:
        """Synchronously revoke dispatch eligibility and advance cache generation."""
        cache = self._skill_cache(project_key)
        cache.gen += 1
        cache.resolved = _EMPTY_RESOLVED_SKILLS
        if clear_last_known:
            cache.last_known_available_names = frozenset()
        return cache.gen

    def clear_codex_skill_cache(self, project_key: str) -> None:
        """Clear cache and cancel pending debounce work when a project is unloaded."""
        cache = self._skill_caches.pop(project_key, None)
        if cache is not None:
            if cache.debounce_task is not None and not cache.debounce_task.done():
                cache.debounce_task.cancel()
            cache.debounce_task = None
            cache.gen += 1
            cache.resolved = _EMPTY_RESOLVED_SKILLS
            cache.last_known_available_names = frozenset()
        self._project_stores.pop(project_key, None)

    def codex_skill_cache_snapshot(
        self, project_key: str, store: Sessions
    ) -> tuple[ResolvedSkills, bool]:
        """Return (cached ResolvedSkills, skills_loaded) for read-only snapshots (no probe)."""
        cache = self._skill_cache(project_key)
        valid = cache.valid(
            has_watcher=self.has_live_codex_watcher(project_key),
            extra_roots_sig=self._codex_extra_roots_sig(store),
        )
        return (cache.resolved if valid else _EMPTY_RESOLVED_SKILLS), valid

    def _broadcast_codex_commands(
        self, project_key: str, store: Sessions | None, *, skills_loaded: bool
    ) -> None:
        if self.events is None or store is None or self._shutting_down:
            return
        cache = self._skill_cache(project_key)
        skill_items = [dict(c) for c in cache.resolved.display_items] if skills_loaded else []
        try:
            agents = store.agents(include_closed=False)
        except (sqlite3.Error, HubError, OSError) as exc:
            logger.debug("Skipping Codex command broadcast for %s: %s", project_key, exc)
            return
        for agent in agents:
            if agent.get("backend") != "codex":
                continue
            aid = agent["agent_id"]
            sid = agent.get("active_session_id")
            has_thread = False
            undo_available = False
            undo_reason: str | None = None
            try:
                if sid:
                    sess = store.session(aid, sid)
                    has_thread = bool(sess.get("thread_id"))
                    undo_available, undo_reason = store.default_undo_state(aid, sid)
            except (sqlite3.Error, HubError, OSError):
                continue
            cmds = [
                *codex_builtin_commands(
                    has_thread=has_thread,
                    undo_available=undo_available,
                    undo_reason=undo_reason,
                ),
                *skill_items,
            ]
            self.events.publish(
                "agent.commands",
                {
                    "project_key": project_key,
                    "agent_id": aid,
                    "backend": "codex",
                    "commands": cmds,
                    "skills_loaded": skills_loaded,
                },
            )

    def _track_bg_skill_task(self, task: asyncio.Task[Any]) -> asyncio.Task[Any]:
        self._bg_skill_tasks.add(task)

        def _done(t: asyncio.Task[Any]) -> None:
            self._bg_skill_tasks.discard(t)
            if not t.cancelled():
                with suppress(Exception):
                    t.exception()

        task.add_done_callback(_done)
        return task

    def _on_codex_skills_changed(self, project_key: str, store: Sessions) -> None:
        """D3-1: immediately revoke dispatch eligibility; debounce ONLY the background refresh."""
        self._project_stores[project_key] = store
        cache = self._skill_cache(project_key)
        target_gen = self.invalidate_codex_skills(project_key)
        if cache.debounce_task is not None and not cache.debounce_task.done():
            cache.debounce_task.cancel()
            cache.debounce_task = None
        if self._shutting_down or not self.has_live_codex_watcher(project_key):
            return

        async def _debounce_refresh() -> None:
            current = asyncio.current_task()
            try:
                await _await_cancellable(
                    asyncio.sleep(self._skills_debounce_sec), self._shutdown_event
                )
            except asyncio.CancelledError:
                if cache.debounce_task is current:
                    cache.debounce_task = None
                return
            # §6.2 #4: clear self-reference BEFORE calling load_codex_skills so it never cancels itself.
            if cache.debounce_task is current:
                cache.debounce_task = None
            if (
                self._shutting_down
                or cache.gen != target_gen
                or not self.has_live_codex_watcher(project_key)
            ):
                return
            try:
                await self.load_codex_skills(project_key, store, background=True)
            except Exception as exc:
                logger.debug("Debounced Codex skills refresh failed for %s: %s", project_key, exc)
                if not self._shutting_down and cache.gen == target_gen:
                    self._broadcast_codex_commands(project_key, store, skills_loaded=False)

        cache.debounce_task = self._track_bg_skill_task(asyncio.create_task(_debounce_refresh()))

    def _schedule_codex_skills_refresh(self, project_key: str, store: Sessions) -> None:
        if self._shutting_down:
            return
        cache = self._skill_cache(project_key)
        target_gen = cache.gen

        async def _refresh() -> None:
            if (
                self._shutting_down
                or cache.gen != target_gen
                or not self.has_live_codex_watcher(project_key)
            ):
                return
            try:
                await self.load_codex_skills(project_key, store, background=True)
            except Exception as exc:
                logger.debug("Initial Codex skills refresh failed for %s: %s", project_key, exc)

        self._track_bg_skill_task(asyncio.create_task(_refresh()))

    async def _probe_codex_skills(
        self,
        project_key: str,
        store: Sessions,
        roots_sig: tuple[str, ...],
        *,
        background: bool = False,
    ) -> list[Object]:
        if self._shutting_down:
            raise HubError("SERVICE_DRAINING", "服务正在停机，已中止 skills 查询")
        backend = self._backend_factory(store, "codex", "skills-probe")
        if not hasattr(backend, "skills_list"):
            return []
        watcher = self._pick_live_codex_watcher(project_key)
        if watcher is not None:
            try:
                return await backend.skills_list(
                    watcher.rpc,
                    force_reload=True,
                    extra_roots=roots_sig,
                    configure_extra_roots=True,
                )
            except HubError as exc:
                if background or self._shutting_down or exc.code != "CLI_EXITED":
                    raise
        elif background:
            raise HubError("SKILLS_UNAVAILABLE", "无健康常驻 Codex 监听进程")
        return await backend.skills_list(
            None,
            force_reload=True,
            extra_roots=roots_sig,
            configure_extra_roots=True,
        )

    async def load_codex_skills(
        self,
        project_key: str,
        store: Sessions,
        *,
        force_reload: bool = False,
        background: bool = False,
    ) -> tuple[ResolvedSkills, int]:
        """Load/confirm Codex skills via gen-keyed shared probes; stale probes never pollute or return."""
        self._project_stores[project_key] = store
        for _ in range(3):
            if self._shutting_down:
                raise HubError("SERVICE_DRAINING", "服务正在停机，已中止 skills 查询")
            cache = self._skill_cache(project_key)
            roots_sig = self._codex_extra_roots_sig(store)
            has_watcher = self.has_live_codex_watcher(project_key)
            if not force_reload and cache.valid(has_watcher=has_watcher, extra_roots_sig=roots_sig):
                return cache.resolved, cache.committed_gen

            if force_reload:
                self.invalidate_codex_skills(project_key)
                force_reload = False
            elif cache.gen == 0:
                cache.gen = 1
            target_gen = cache.gen

            if cache.debounce_task is not None and not cache.debounce_task.done():
                cache.debounce_task.cancel()
                cache.debounce_task = None

            fresh_raw = await self.run_shared_probe(
                project_key,
                f"skills:{target_gen}",
                "codex",
                lambda r=roots_sig, bg=background: self._probe_codex_skills(
                    project_key, store, r, background=bg
                ),
            )

            # Zero-await check against current generation and extraRoots signature.
            cur_roots = self._codex_extra_roots_sig(store)
            cur_watcher = self.has_live_codex_watcher(project_key)
            if cache.gen == target_gen and cur_roots == roots_sig:
                resolved = resolve_codex_skills(fresh_raw)
                cache.last_known_available_names = resolved.available_names
                if cur_watcher:
                    cache.resolved = resolved
                    cache.extra_roots_sig = roots_sig
                    cache.committed_gen = target_gen
                    self._broadcast_codex_commands(project_key, store, skills_loaded=True)
                return resolved, target_gen

            # Stale probe: NEVER commit, broadcast, or return it. Reuse newer valid cache or retry.
            if cache.valid(has_watcher=cur_watcher, extra_roots_sig=cur_roots):
                return cache.resolved, cache.committed_gen

        raise HubError(
            "SKILLS_UNAVAILABLE", "Codex skills 正在连续变更，无法确认最新列表，请稍后重试"
        )

    async def classify_codex_prompt(
        self, project_key: str, store: Sessions, prompt: str
    ) -> tuple[SlashResult, int | None]:
        """Classify a Codex prompt using CodexSkillCache with D4-1 failure handling."""
        self._project_stores[project_key] = store
        loaded_gen: list[int | None] = [None]

        async def _load() -> ResolvedSkills:
            resolved, gen = await self.load_codex_skills(project_key, store)
            loaded_gen[0] = gen
            return resolved

        cache = self._skill_cache(project_key)
        result = await _classify_codex_prompt(
            prompt,
            load_skills=_load,
            last_known_available_names=cache.last_known_available_names,
        )
        return result, loaded_gen[0]

    def _check_skill_sync(
        self,
        project_key: str,
        store: Sessions,
        payload: TurnDispatchPayload,
        verified_gen: int | None,
    ) -> Literal["ok", "need_reload", "changed"]:
        """D4-3 zero-await validation of TurnDispatchPayload (skill_gen, skill_name, skill_path)."""
        assert payload.skill_name is not None
        cache = self._skill_cache(project_key)
        roots_sig = self._codex_extra_roots_sig(store)
        has_watcher = self.has_live_codex_watcher(project_key)
        if not cache.valid(has_watcher=has_watcher, extra_roots_sig=roots_sig):
            return "need_reload"
        meta = cache.resolved.dispatchable.get(payload.skill_name)
        if meta is not None and meta.path == payload.skill_path:
            return "ok"
        return "changed"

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
        """Reserve a slot in PREPARING; optionally interrupt ONLY the first observed owner."""
        slot = self.slot(key)
        deadline = self._clock() + self.interrupt_wait_sec
        initial_target: OpHandle | None = None
        while True:
            wait_for_owner: OpHandle | None = None
            need_flush = False
            async with slot.lock:
                if self._draining or self._shutting_down:
                    raise HubError("SERVICE_DRAINING", "服务正在发布排空或即将重启，暂停接收新操作")
                if slot.owner is None:
                    if slot.dirty_finish is not None:
                        need_flush = True
                    else:
                        handle = OpHandle(
                            kind=kind, state="PREPARING", turn_id=turn_id, session_id=session_id
                        )
                        slot.owner = handle
                        return handle
                elif not interrupt or slot.owner.state == "EXCLUSIVE":
                    raise HubError("AGENT_BUSY", "该 Agent 正在执行操作，请稍候或先取消当前回合")
                elif initial_target is not None and slot.owner is not initial_target:
                    raise HubError("AGENT_BUSY", "该 Agent 已被另一请求接管，请稍候或重试")
                else:
                    initial_target = slot.owner
                    wait_for_owner = slot.owner
                    self._trigger_cancel_locked(slot, wait_for_owner, persist_cancel=persist_cancel)

            if need_flush:
                if not await self.flush_dirty_finish(key, force=True):
                    raise HubError("STORAGE_UNAVAILABLE", str(STORAGE_CONFLICT["message"]))
                continue

            assert wait_for_owner is not None
            remaining = deadline - self._clock()
            if remaining <= 0:
                raise HubError("CANCEL_TIMEOUT", "等待旧回合收敛超时，未启动新回合")
            done_waiter = asyncio.create_task(wait_for_owner.done_event.wait())
            shutdown_waiter = asyncio.create_task(self._shutdown_event.wait())
            try:
                done, _ = await asyncio.wait(
                    {done_waiter, shutdown_waiter},
                    timeout=remaining,
                    return_when=asyncio.FIRST_COMPLETED,
                )
            finally:
                for t in (done_waiter, shutdown_waiter):
                    if not t.done():
                        t.cancel()
                await asyncio.gather(done_waiter, shutdown_waiter, return_exceptions=True)
            if self._draining or self._shutting_down:
                raise HubError("SERVICE_DRAINING", "服务正在发布排空或即将重启，暂停接收新操作")
            if done_waiter not in done:
                raise HubError("CANCEL_TIMEOUT", "等待旧回合收敛超时，未启动新回合")

    async def acquire_exclusive(
        self,
        key: SlotKey,
        kind: ExclusiveOpKind,
        *,
        allow_during_drain: bool = False,
    ) -> OpHandle:
        """Reserve an IDLE slot in EXCLUSIVE (short lock only), flushing dirty_finish first."""
        slot = self.slot(key)
        while True:
            need_flush = False
            async with slot.lock:
                if not allow_during_drain and (self._draining or self._shutting_down):
                    raise HubError("SERVICE_DRAINING", "服务正在发布排空或即将重启，暂停接收新操作")
                if slot.owner is not None:
                    raise HubError("AGENT_BUSY", "该 Agent 正在执行操作，请稍候或先取消当前回合")
                if slot.dirty_finish is not None and kind not in ("evict", "idle_reap"):
                    need_flush = True
                else:
                    handle = OpHandle(kind=kind, state="EXCLUSIVE")
                    slot.owner = handle
                    return handle
            if need_flush:
                if not await self.flush_dirty_finish(key, force=True):
                    raise HubError("STORAGE_UNAVAILABLE", str(STORAGE_CONFLICT["message"]))

    async def transition_to_finalizing(self, key: SlotKey, handle: OpHandle) -> None:
        slot = self.slot(key)
        async with slot.lock:
            if slot.owner is not handle:
                raise RuntimeError("OpHandle no longer owns slot during transition_to_finalizing")
            if handle.state != "FINALIZING":
                handle.state = "FINALIZING"
                handle.finalizing_or_done.set()

    async def _enter_finalizing(self, key: SlotKey, handle: OpHandle) -> str:
        """Single transition into FINALIZING; captures real finished_at once before abnormal close."""
        if handle.state != "FINALIZING":
            await self.transition_to_finalizing(key, handle)
        if handle.finished_at is None:
            handle.finished_at = self._now_fn()
        return handle.finished_at

    async def release_op(self, key: SlotKey, handle: OpHandle) -> None:
        slot = self.slot(key)
        async with slot.lock:
            if slot.owner is not handle:
                return
            handle.finalizing_or_done.set()
            handle.done_event.set()
            pooled = slot.pooled
            if pooled is not None and (
                pooled.dirty or pooled.close_task is not None or not pooled.rpc.is_alive
            ):
                # Hand off ownership atomically until process exit is confirmed.
                evict_handle = OpHandle(kind="evict", state="EXCLUSIVE")
                slot.owner = evict_handle
                self._start_close_pooled(slot, pooled, release_handle=evict_handle)
            else:
                slot.owner = None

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
        """Evict an idle slot's pooled CLI via EXCLUSIVE; close ownership survives caller cancellation."""
        slot = self._slots.get(key)
        if slot is None:
            return False
        async with slot.lock:
            if not allow_during_drain and (self._draining or self._shutting_down):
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
            owner_task = self._start_close_pooled(slot, target, release_handle=handle)

        await asyncio.shield(owner_task)
        return True

    async def evict_all_idle(self) -> int:
        """Evict all currently IDLE pooled processes concurrently via EXCLUSIVE."""
        keys = list(self._slots)
        if not keys:
            return 0
        results = await asyncio.gather(
            *(self.evict_slot(key, kind="evict", allow_during_drain=True) for key in keys)
        )
        return sum(1 for ok in results if ok)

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
            if owner is None or not owner.is_turn:
                return None
            return self._trigger_cancel_locked(slot, owner, persist_cancel=persist_cancel)

    def _trigger_cancel_locked(
        self,
        slot: Slot,
        owner: OpHandle,
        *,
        persist_cancel: Callable[[str | None], None] | None = None,
        grace_sec: float | None = None,
    ) -> str | None:
        # Must be called while holding slot.lock (zero await inside).
        if owner.state == "FINALIZING":
            # Boundary #2: FINALIZING only waits; never rewrites cancel_requested, cancels, or kills.
            return owner.turn_id
        # Always drive in-memory cancel + watchdog FIRST; storage failures must never block cancel.
        owner.cancel_event.set()
        if owner.state == "RUNNING" and owner.cancel_task is None:
            # Boundary #3: coalesce repeated cancels into one bounded send + converge watchdog.
            owner.cancel_task = asyncio.create_task(
                self._run_cancel(slot, owner, grace_sec=grace_sec)
            )
        if not owner.cancel_persisted and persist_cancel is not None:
            try:
                persist_cancel(owner.turn_id)
                owner.cancel_persisted = True
            except (HubError, sqlite3.Error, OSError) as exc:
                logger.warning(
                    "Failed to persist cancel_requested for turn=%s (%s): %s; proceeding with cancel",
                    owner.turn_id,
                    type(exc).__name__,
                    exc,
                )
        return owner.turn_id

    async def _wait_for_codex_turn_id(self, owner: OpHandle, target: PooledCli) -> None:
        """Wait for Codex native_turn_id, turn convergence, or CLI exit within the cancel budget."""
        if owner.native_turn_id or owner.finalizing_or_done.is_set() or not target.rpc.is_alive:
            return
        tasks: set[asyncio.Task[Any]] = {
            asyncio.create_task(owner.native_turn_ready.wait()),
            asyncio.create_task(owner.finalizing_or_done.wait()),
        }
        if hasattr(target.rpc, "wait_exit"):
            tasks.add(asyncio.create_task(target.rpc.wait_exit()))
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for t in tasks:
                if not t.done():
                    t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _run_cancel(
        self, slot: Slot, owner: OpHandle, *, grace_sec: float | None = None
    ) -> None:
        target = owner.cli
        if target is None:
            return
        budget = self._cancel_grace_sec if grace_sec is None else grace_sec
        started = self._clock()
        try:
            # Single grace window covers: waiting for Codex native_turn_id (if pending), sending
            # the native cancel (including stdin drain), and waiting for FINALIZING/done.
            async with asyncio.timeout(budget):
                if target.backend == "codex" and not owner.native_turn_id:
                    await self._wait_for_codex_turn_id(owner, target)
                async with slot.lock:
                    if (
                        slot.owner is not owner
                        or owner.state != "RUNNING"
                        or owner.cli is not target
                        or owner.native_cancel_sent
                    ):
                        return
                    native_turn_id = owner.native_turn_id
                    if target.backend == "codex" and not native_turn_id:
                        return
                    owner.native_cancel_sent = True
                elapsed = max(0.0, self._clock() - started)
                remaining = max(0.001, budget - elapsed)
                await self._send_native_cancel(target, native_turn_id, timeout=remaining)
                await owner.finalizing_or_done.wait()
        except (TimeoutError, HubError):
            await self._force_kill_if_still_running(slot, owner, target)

    async def _send_native_cancel(
        self, target: PooledCli, native_turn_id: str | None, *, timeout: float
    ) -> None:
        if target.backend == "agy":
            await target.rpc.notify(
                "session/cancel",
                {"sessionId": target.native_session_id},
                timeout=min(3.0, timeout),
            )
            return
        if native_turn_id:
            await target.rpc.request(
                "turn/interrupt",
                {
                    "threadId": target.native_session_id,
                    "turnId": native_turn_id,
                },
                timeout=min(3.0, timeout),
            )

    async def _force_kill_if_still_running(
        self, slot: Slot, owner: OpHandle, target: PooledCli
    ) -> None:
        # By-instance CAS: mark dirty without detaching slot.pooled until process exit is confirmed.
        async with slot.lock:
            if slot.owner is not owner or owner.state != "RUNNING" or owner.cli is not target:
                return
            target.dirty = True
        await self._force_killer(target.rpc)

    # ------------------------------------------------------------------
    # Unified process-close ownership & pool lifecycle
    # ------------------------------------------------------------------

    def _track_close_task(self, task: asyncio.Task[None]) -> asyncio.Task[None]:
        self._bg_close_tasks.add(task)
        task.add_done_callback(self._bg_close_tasks.discard)
        return task

    def _revoke_pooled_capabilities_sync(self, key: SlotKey, target: PooledCli) -> None:
        """Synchronously revoke AGY command ownership and Codex watcher status before any close await."""
        was_installed = target.installed
        was_agy_active = (
            target.backend == "agy" and was_installed and not target.commands_invalidated
        )
        was_codex_watcher = target.backend == "codex" and was_installed and not target.dirty
        target.installed = False
        target.dirty = True
        target.commands = None
        target.commands_invalidated = True

        if was_agy_active and self.events is not None:
            self.events.publish(
                "agent.commands",
                {
                    "project_key": key[0],
                    "agent_id": key[1],
                    "backend": "agy",
                    "commands": None,
                    "skills_loaded": True,
                },
            )
        if was_codex_watcher and self._codex_watcher_count(key[0]) == 0:
            # Last healthy resident Codex watcher gone -> invalidate skill cache immediately.
            cache = self._skill_cache(key[0])
            if cache.debounce_task is not None and not cache.debounce_task.done():
                cache.debounce_task.cancel()
                cache.debounce_task = None
            self.invalidate_codex_skills(key[0])
            self._broadcast_codex_commands(
                key[0], self._project_stores.get(key[0]), skills_loaded=False
            )

    def _start_close_pooled(
        self,
        slot: Slot,
        target: PooledCli,
        *,
        release_handle: OpHandle | None = None,
    ) -> asyncio.Task[None]:
        """Single process-close owner: confirms exit before clearing slot.pooled or releasing handle."""
        self._revoke_pooled_capabilities_sync(slot.key, target)
        base = target.close_task
        if base is None:

            async def _do_close() -> None:
                try:
                    with suppress(Exception):
                        await target.rpc.close()
                finally:
                    async with slot.lock:
                        if slot.pooled is target:
                            slot.pooled = None

            base = self._track_close_task(asyncio.create_task(_do_close()))
            target.close_task = base

        if release_handle is None:
            return base

        async def _wait_and_release() -> None:
            try:
                await asyncio.shield(base)
            finally:
                async with slot.lock:
                    if slot.pooled is target:
                        slot.pooled = None
                    if slot.owner is release_handle:
                        slot.owner = None
                        release_handle.finalizing_or_done.set()
                        release_handle.done_event.set()

        return self._track_close_task(asyncio.create_task(_wait_and_release()))

    async def _close_unpooled_rpc(self, cli: Any) -> None:
        async def _do_close() -> None:
            with suppress(Exception):
                await cli.close()

        task = self._track_close_task(asyncio.create_task(_do_close()))
        await asyncio.shield(task)

    async def _close_pooled_while_owned(
        self, slot: Slot, handle: OpHandle, target: PooledCli | None = None
    ) -> None:
        async with slot.lock:
            if slot.owner is not handle:
                raise RuntimeError("OpHandle no longer owns slot")
            chosen = target if target is not None else slot.pooled
            if chosen is None:
                return
            close_task = self._start_close_pooled(slot, chosen)
        await asyncio.shield(close_task)

    def _on_cli_exit(self, key: SlotKey, box: list[PooledCli | None], _err: HubError) -> None:
        target = box[0]
        if target is None:
            return
        self._revoke_pooled_capabilities_sync(key, target)
        slot = self._slots.get(key)
        if slot is None or slot.pooled is not target:
            return
        if slot.owner is None:
            assert not slot.lock.locked()
            handle = OpHandle(kind="evict", state="EXCLUSIVE")
            slot.owner = handle
            self._start_close_pooled(slot, target, release_handle=handle)

    def _publish_commands(self, key: SlotKey, target: PooledCli, commands: list[Object]) -> None:
        if not self._is_healthy_commands_owner(key, target):
            return
        if self.events is not None:
            normalized = (
                normalize_agy_commands(commands)
                if target.backend == "agy"
                else [dict(c) for c in commands]
            )
            self.events.publish(
                "agent.commands",
                {
                    "project_key": key[0],
                    "agent_id": key[1],
                    "backend": target.backend,
                    "commands": normalized,
                    "skills_loaded": True,
                },
            )

    def _on_cli_commands(
        self,
        key: SlotKey,
        box: list[PooledCli | None],
        session_id: str,
        commands: list[Object],
    ) -> None:
        target = box[0]
        if (
            target is None
            or target.native_session_id != session_id
            or target.dirty
            or target.commands_invalidated
            or target.close_task is not None
            or not target.rpc.is_alive
        ):
            return
        if not target.installed:
            target.commands = [dict(c) for c in commands]
            target.commands_ready.set()
            return
        if not self._is_healthy_commands_owner(key, target):
            return
        target.commands = [dict(c) for c in commands]
        target.commands_ready.set()
        self._publish_commands(key, target, commands)

    async def ensure_process(
        self,
        slot: Slot,
        handle: OpHandle,
        store: Sessions,
        agent: Object,
        plan: Plan,
        session_id: str | None,
        *,
        bind_session: Callable[[str], Awaitable[None] | None] | None = None,
        reject_if_draining: bool = False,
    ) -> tuple[Any, PooledCli]:
        """Return a warm reusable PooledCli or close the old one before starting a fresh process."""
        is_exclusive = handle.state == "EXCLUSIVE"
        abort_events = (
            (handle.cancel_event, self._shutdown_event) if is_exclusive else (handle.cancel_event,)
        )

        def _check_abort() -> None:
            if is_exclusive and (self._shutting_down or (reject_if_draining and self._draining)):
                raise HubError("SERVICE_DRAINING", "服务正在排空或停机，已中止进程准备")
            if handle.cancel_event.is_set() or (not is_exclusive and self._shutting_down):
                raise asyncio.CancelledError()

        # Checkpoint 1 (§6.2 #1): coroutine entry check before touching pool or spawning CLI.
        _check_abort()
        self._project_stores[slot.key[0]] = store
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

        # Checkpoint 2 (D3-4): after closing old process, before spawning new CLI.
        _check_abort()

        box: list[PooledCli | None] = [None]
        if backend_name == "agy":
            cli = backend.connect_resident(
                plan,
                on_commands=lambda sid, cmds: self._on_cli_commands(slot.key, box, sid, cmds),
                on_exit=lambda err: self._on_cli_exit(slot.key, box, err),
            )
        else:
            if _accepts_kwarg(backend.connect_resident, "on_skills_changed"):
                cli = backend.connect_resident(
                    on_exit=lambda err: self._on_cli_exit(slot.key, box, err),
                    on_skills_changed=lambda pkey=slot.key[0], s=store: (
                        self._on_codex_skills_changed(pkey, s)
                    ),
                )
            else:
                cli = backend.connect_resident(
                    on_exit=lambda err: self._on_cli_exit(slot.key, box, err),
                )

        runtime_model: str | None = None
        runtime_effort: str | None = None
        entered = False
        try:
            await _await_cancellable(cli.__aenter__(), *abort_events)
            entered = True
            # Checkpoint 3 (D3-4): after initialize, before open_session / open_thread.
            _check_abort()
            if backend_name == "agy":
                native_sid = await _await_cancellable(
                    backend.open_session(cli, plan, session_id), *abort_events
                )
            else:
                opened = await _await_cancellable(
                    backend.open_thread(cli, plan, session_id), *abort_events
                )
                if isinstance(opened, ThreadInfo):
                    native_sid = opened.thread_id
                    runtime_model = opened.model
                    runtime_effort = opened.reasoning_effort
                else:
                    native_sid = opened
            _check_abort()
            if not session_id and bind_session is not None:
                bound_res = bind_session(native_sid)
                if inspect.isawaitable(bound_res):
                    await _await_cancellable(bound_res, *abort_events)
        except asyncio.CancelledError:
            if entered or getattr(cli, "is_alive", False):
                await self._close_unpooled_rpc(cli)
            if is_exclusive and (self._shutting_down or (reject_if_draining and self._draining)):
                raise HubError("SERVICE_DRAINING", "服务正在排空或停机，已中止进程准备") from None
            raise
        except BaseException:
            if entered or getattr(cli, "is_alive", False):
                await self._close_unpooled_rpc(cli)
            raise

        if backend_name == "codex" and hasattr(cli, "spawn_auth_version"):
            actual_config = backend.launch_config(
                plan, native_sid, auth_version=cli.spawn_auth_version
            )
        else:
            actual_config = backend.launch_config(plan, native_sid)
        pooled = PooledCli(
            project_key=slot.key[0],
            agent_id=slot.key[1],
            backend=backend_name,
            rpc=cli,
            launch_config=actual_config,
            native_session_id=native_sid,
            last_used=self._clock(),
            runtime_model=runtime_model,
            runtime_effort=runtime_effort,
        )
        box[0] = pooled

        initial_commands: list[Object] | None = None
        codex_first_watcher = False
        aborted_draining = False
        async with slot.lock:
            aborted_draining = is_exclusive and (
                self._shutting_down or (reject_if_draining and self._draining)
            )
            # Checkpoint 4 (D3-4): right before installing pooled into slot.
            if (
                slot.owner is not handle
                or handle.cancel_event.is_set()
                or aborted_draining
                or (not is_exclusive and self._shutting_down)
                or not cli.is_alive
            ):
                must_close = True
            else:
                had_codex_watcher = (
                    self._codex_watcher_count(slot.key[0]) > 0 if backend_name == "codex" else False
                )
                slot.pooled = pooled
                pooled.installed = True
                if backend_name == "codex" and not had_codex_watcher:
                    # D4-2: 0 -> 1 healthy resident Codex watcher advances cache.gen synchronously
                    # to prevent any in-flight cold probe from polluting the newly installed cache.
                    self.invalidate_codex_skills(slot.key[0])
                    codex_first_watcher = True
                if backend_name == "agy" and hasattr(cli, "commands_for"):
                    if (cached := cli.commands_for(native_sid)) is not None:
                        pooled.commands = [dict(c) for c in cached]
                        pooled.commands_ready.set()
                        initial_commands = [dict(c) for c in cached]
                must_close = False
        if must_close:
            pooled.dirty = True
            pooled.commands_invalidated = True
            await self._close_unpooled_rpc(cli)
            if aborted_draining:
                raise HubError("SERVICE_DRAINING", "服务正在排空或停机，已中止进程准备")
            if handle.cancel_event.is_set() or (not is_exclusive and self._shutting_down):
                raise asyncio.CancelledError()
            raise HubError("CLI_EXITED", "后端已结束，请检查 CLI 安装和登录状态。")
        if initial_commands is not None:
            self._publish_commands(slot.key, pooled, initial_commands)
        if codex_first_watcher and hasattr(backend, "skills_list"):
            self._schedule_codex_skills_refresh(slot.key[0], store)
        return backend, pooled

    # ------------------------------------------------------------------
    # L3-1b: Three-stage EXCLUSIVE with_session & SQLite lock retry
    # ------------------------------------------------------------------

    async def commit_sqlite_with_lock_retry[U](self, fn: Callable[[], U]) -> U:
        """Complete a local SQLite commit with bounded lock retries inside an owned EXCLUSIVE slot."""
        last_exc: BaseException | None = None
        for attempt in range(len(self._lock_retry_delays) + 1):
            try:
                return fn()
            except sqlite3.OperationalError as exc:
                if not _is_lock_error(exc):
                    raise HubError("STORAGE_UNAVAILABLE", f"本地数据库写入失败：{exc}") from exc
                last_exc = exc
                if attempt >= len(self._lock_retry_delays) or self._shutting_down:
                    break
                try:
                    await _await_cancellable(
                        asyncio.sleep(self._lock_retry_delays[attempt]), self._shutdown_event
                    )
                except asyncio.CancelledError:
                    break
        raise HubError(
            "STORAGE_UNAVAILABLE",
            f"原生命令已执行，但本地 SQLite 提交失败：{last_exc}",
        ) from last_exc

    async def with_session[T, U](
        self,
        key: SlotKey,
        store: Sessions,
        agent_id: str,
        kind: ExclusiveOpKind,
        start_action: Callable[[Any, PooledCli, Plan], Awaitable[Object]],
        parse_reply: Callable[[Any, PooledCli, Plan, Object], T],
        *,
        commit_local: Callable[[T], U] | None = None,
        require_native_session: bool = True,
        verify_file_tools: bool = False,
        evict_after: bool = False,
        allow_during_drain: bool = False,
    ) -> T | U:
        """Three-stage EXCLUSIVE native control op: zero-await start -> non-replayed reply -> in-slot SQLite commit."""
        reject_draining = not allow_during_drain
        # §6.2 #1: coroutine entry drain/shutdown check before slot acquisition.
        if self._shutting_down or (reject_draining and self._draining):
            raise HubError("SERVICE_DRAINING", "服务正在排空或停机，未发出控制命令")

        handle = await self.acquire_exclusive(key, kind, allow_during_drain=allow_during_drain)
        slot = self.slot(key)
        try:
            current_digest: str | None = None
            pending_reply: Awaitable[Object] | None = None
            committed: tuple[Any, PooledCli, Plan] | None = None

            # Stage 1: prepare, drain/shutdown guard, zero-await final recheck, synchronous start_action.
            for attempt in range(2):
                if self._shutting_down or (reject_draining and self._draining):
                    raise HubError("SERVICE_DRAINING", "服务正在排空或停机，未发出控制命令")
                agent = store.agent(agent_id, idle=True)
                session = store.session(agent_id, agent["active_session_id"])
                native_sid = session["thread_id"]
                if require_native_session and not native_sid:
                    raise HubError("EMPTY_SESSION", "当前会话为空，无法执行该命令")
                try:
                    plan = self._plan_compiler(store, agent)
                except BaseException:
                    await self._close_pooled_while_owned(slot, handle)
                    raise

                if verify_file_tools and plan.mcp_only:
                    digest = spec_digest(plan.servers["myai_tools"])
                    if digest != current_digest:
                        try:
                            await _await_cancellable(
                                self._files_verifier(plan, store),
                                handle.cancel_event,
                                self._shutdown_event,
                            )
                        except asyncio.CancelledError:
                            if self._shutting_down or (reject_draining and self._draining):
                                raise HubError(
                                    "SERVICE_DRAINING", "服务正在停机，已中止工具探测"
                                ) from None
                            raise
                        current_digest = digest
                else:
                    current_digest = None

                try:
                    backend, pooled = await self.ensure_process(
                        slot,
                        handle,
                        store,
                        agent,
                        plan,
                        native_sid,
                        reject_if_draining=reject_draining,
                    )
                except asyncio.CancelledError:
                    if self._shutting_down or (reject_draining and self._draining):
                        raise HubError(
                            "SERVICE_DRAINING", "服务正在排空或停机，已中止进程准备"
                        ) from None
                    raise

                # Zero-await critical section: drain/shutdown + final config check + sync stdin write.
                if self._shutting_down or (reject_draining and self._draining):
                    raise HubError("SERVICE_DRAINING", "服务正在排空或停机，未发出控制命令")
                if slot.owner is not handle:
                    raise RuntimeError("OpHandle no longer owns slot")
                verdict: Literal["ok", "dead", "config_changed"] = "ok"
                if pooled.dirty or not pooled.rpc.is_alive:
                    verdict = "dead"
                else:
                    fresh_agent = store.agent(agent_id, idle=True)
                    fresh_session = store.session(agent_id, fresh_agent["active_session_id"])
                    try:
                        final_plan = self._plan_compiler(store, fresh_agent)
                    except BaseException:
                        await self._close_pooled_while_owned(slot, handle)
                        raise
                    final_digest = (
                        spec_digest(final_plan.servers["myai_tools"])
                        if (verify_file_tools and final_plan.mcp_only)
                        else None
                    )
                    final_config = backend.launch_config(final_plan, pooled.native_session_id)
                    if (
                        fresh_session["thread_id"] != pooled.native_session_id
                        or final_config != pooled.launch_config
                        or final_digest != current_digest
                    ):
                        verdict = "config_changed"
                    else:
                        pending_reply = start_action(backend, pooled, final_plan)
                        committed = (backend, pooled, final_plan)

                if verdict == "ok":
                    break
                await self._close_pooled_while_owned(slot, handle)
                if attempt == 1:
                    if verdict == "dead":
                        raise HubError("CLI_EXITED", "后端已结束，请检查 CLI 安装和登录状态。")
                    raise HubError(
                        "CONFIG_CHANGED", "控制命令准备期间权限配置连续变更，未发出原生请求，请重试"
                    )

            assert pending_reply is not None and committed is not None
            backend, pooled, final_plan = committed

            # Stage 2: await native RPC reply (already sent — NEVER replay RPC on any failure).
            try:
                raw_reply = await _await_cancellable(
                    pending_reply, handle.cancel_event, self._shutdown_event
                )
                parsed = parse_reply(backend, pooled, final_plan, raw_reply)
            except HubError as exc:
                if (
                    exc.code != "CLI_RPC_ERROR"
                    or evict_after
                    or pooled.dirty
                    or not pooled.rpc.is_alive
                ):
                    pooled.dirty = True
                    await self._close_pooled_while_owned(slot, handle, target=pooled)
                raise
            except asyncio.CancelledError:
                pooled.dirty = True
                await self._close_pooled_while_owned(slot, handle, target=pooled)
                if self._shutting_down:
                    raise HubError("SERVICE_DRAINING", "服务正在停机，控制命令结果未确认") from None
                raise
            except BaseException:
                pooled.dirty = True
                await self._close_pooled_while_owned(slot, handle, target=pooled)
                raise

            # Stage 3: process lifecycle + local SQLite commit with lock retry BEFORE releasing slot.
            if evict_after or pooled.dirty or not pooled.rpc.is_alive:
                await self._close_pooled_while_owned(slot, handle, target=pooled)
            else:
                pooled.last_used = self._clock()

            if commit_local is not None:
                return await self.commit_sqlite_with_lock_retry(lambda: commit_local(parsed))
            return parsed
        finally:
            await self.release_op(key, handle)

    async def try_with_warm_session[T](
        self,
        key: SlotKey,
        store: Sessions,
        agent_id: str,
        kind: ExclusiveOpKind,
        action: Callable[[Any, PooledCli, Plan, Callable[[], Plan | None]], Awaitable[T | None]],
        *,
        allow_during_drain: bool = True,
    ) -> T | None:
        """Inspect an already-warm IDLE reusable session without spawning any new CLI or failing on AGENT_BUSY."""
        if self._shutting_down or (not allow_during_drain and self._draining):
            raise HubError("SERVICE_DRAINING", "服务正在停机，已中止查询")
        try:
            handle = await self.acquire_exclusive(key, kind, allow_during_drain=allow_during_drain)
        except HubError as exc:
            if exc.code == "AGENT_BUSY":
                return None
            raise
        slot = self.slot(key)
        try:
            agent = store.agent(agent_id, idle=True)
            session = store.session(agent_id, agent["active_session_id"])
            native_sid = session["thread_id"]
            pooled = slot.pooled
            if pooled is None or not native_sid:
                return None
            backend = self._backend_factory(store, agent["backend"], agent_id)
            try:
                plan = self._plan_compiler(store, agent)
            except HubError:
                await self._close_pooled_while_owned(slot, handle, target=pooled)
                return None
            desired_config = backend.launch_config(plan, native_sid)
            if not pooled.is_reusable(desired_config, native_sid):
                return None

            drifted = False

            def recheck() -> Plan | None:
                nonlocal drifted
                if self._shutting_down or pooled.dirty or not pooled.rpc.is_alive:
                    drifted = True
                    return None
                fresh_agent = store.agent(agent_id, idle=True)
                fresh_session = store.session(agent_id, fresh_agent["active_session_id"])
                try:
                    fresh_plan = self._plan_compiler(store, fresh_agent)
                except HubError:
                    drifted = True
                    return None
                fresh_config = backend.launch_config(fresh_plan, fresh_session["thread_id"])
                if not pooled.is_reusable(fresh_config, fresh_session["thread_id"]):
                    drifted = True
                    return None
                return fresh_plan

            result = await action(backend, pooled, plan, recheck)
            if drifted or pooled.dirty or not pooled.rpc.is_alive:
                await self._close_pooled_while_owned(slot, handle, target=pooled)
            else:
                pooled.last_used = self._clock()
            return result
        finally:
            await self.release_op(key, handle)

    def _final_verify_and_commit_sync(
        self,
        slot: Slot,
        handle: OpHandle,
        store: Sessions,
        agent_id: str,
        backend: Any,
        pooled: PooledCli,
        verified_myai_digest: str | None,
        *,
        payload: TurnDispatchPayload | None = None,
        verified_skill_gen: int | None = None,
    ) -> tuple[Literal["ok", "config_changed", "dead", "skill_invalidated"], Plan | None]:
        """R2-1 + D4-3 ZERO-AWAIT final synchronous gate before transitioning PREPARING -> RUNNING."""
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
        if payload is not None and payload.skill_name is not None:
            skill_verdict = self._check_skill_sync(slot.key[0], store, payload, verified_skill_gen)
            if skill_verdict == "changed":
                raise HubError(
                    "SKILL_CHANGED",
                    f"技能 /{payload.skill_name} 已变更或禁用，未发出原生请求，请重试",
                )
            if skill_verdict == "need_reload":
                return "skill_invalidated", None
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
        bind_session: Callable[[str], Awaitable[None] | None] | None = None,
        payload: TurnDispatchPayload | None = None,
    ) -> T:
        """Run R2-1 prepare-and-ensure (max 2 tries), D4-3 skill recheck, zero-await final gate, B1 no-replay, and B4 eviction.

        No turn-level timeout is applied (#29). Caller owns acquiring/releasing `handle` and
        transitioning to FINALIZING in S3b.
        """
        slot = self.slot(key)
        current_sid = session_id
        current_digest = verified_myai_digest
        current_skill_gen = payload.skill_gen if payload is not None else None

        async def on_bind(new_sid: str) -> None:
            nonlocal current_sid
            if bind_session is not None:
                res = bind_session(new_sid)
                if inspect.isawaitable(res):
                    await res
            current_sid = new_sid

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

            # D4-3: Bounded skill re-confirmation BEFORE the zero-await final gate (zero re-parsing).
            if payload is not None and payload.skill_name is not None:
                skill_verdict = self._check_skill_sync(key[0], store, payload, current_skill_gen)
                if skill_verdict == "changed":
                    raise HubError(
                        "SKILL_CHANGED",
                        f"技能 /{payload.skill_name} 已变更或禁用，未发出原生请求，请重试",
                    )
                if skill_verdict == "need_reload":
                    resolved, reloaded_gen = await _await_cancellable(
                        self.load_codex_skills(key[0], store), handle.cancel_event
                    )
                    meta = resolved.dispatchable.get(payload.skill_name)
                    if meta is None or meta.path != payload.skill_path:
                        raise HubError(
                            "SKILL_CHANGED",
                            f"技能 /{payload.skill_name} 已变更或禁用，未发出原生请求，请重试",
                        )
                    current_skill_gen = reloaded_gen

            # R2-1 + D4-3: ZERO-AWAIT synchronous final verification + commit to RUNNING.
            try:
                verdict, final_plan = self._final_verify_and_commit_sync(
                    slot,
                    handle,
                    store,
                    agent_id,
                    backend,
                    pooled,
                    current_digest,
                    payload=payload,
                    verified_skill_gen=current_skill_gen,
                )
            except BaseException as exc:
                # Evict stale pooled process if config became invalid (keep healthy pool on cancel or SKILL_CHANGED).
                if (
                    slot.owner is handle
                    and not handle.cancel_event.is_set()
                    and not (isinstance(exc, HubError) and exc.code == "SKILL_CHANGED")
                ):
                    await self._close_pooled_while_owned(slot, handle)
                raise

            if verdict == "ok":
                assert final_plan is not None
                committed = (backend, pooled, final_plan)
                break

            if verdict == "skill_invalidated":
                if attempt == 1:
                    assert payload is not None and payload.skill_name is not None
                    raise HubError(
                        "SKILL_CHANGED",
                        f"技能 /{payload.skill_name} 持续失效，无法确认可用状态，未发出原生请求",
                    )
                continue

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
            await self._enter_finalizing(key, handle)
            must_evict = (
                not boundary_state.get("confirmed", False)
                or failed
                or pooled.dirty
                or not pooled.rpc.is_alive
            )
            if must_evict:
                await self._close_pooled_while_owned(slot, handle, target=pooled)
            else:
                pooled.last_used = self._clock()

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
                await self.flush_all_dirty_once(force=False)

    # ------------------------------------------------------------------
    # S3b: Turn execution, authoritative memory overlays, R2-4/R3-5 dirty_finish
    # ------------------------------------------------------------------

    def _emit_turn_finished(self, pending: PendingFinish) -> None:
        if self.events is None:
            return
        self.events.publish(
            "turn.finished",
            {
                "project_key": pending.project_key,
                "agent_id": pending.agent_id,
                "session_id": pending.session_id,
                "turn_id": pending.turn_id,
                "status": pending.status,
                "answer": pending.answer,
                "usage": pending.usage,
                "error": pending.error,
                "workspace_changed": bool(pending.workspace_changed),
                "workspace_note": pending.workspace_note,
                "finished_at": pending.finished_at,
                "last_finished_at": pending.finished_at,
            },
        )
        self._emit_agent_summary(
            pending.store,
            pending.project_key,
            pending.agent_id,
            status="idle",
            active_turn_id=None,
            active_started_at=None,
            last_finished_at=pending.finished_at,
        )

    def resolve_agent_conflict(self, key: SlotKey, store: Sessions, agent: Object) -> Object | None:
        """Compute authoritative summary conflict matching agent/list + overlay_agent_sync."""
        slot = self._slots.get(key)
        if slot is not None and slot.dirty_finish is not None:
            return dict(STORAGE_CONFLICT)
        return summary_conflict(store, agent)

    def _emit_agent_summary(
        self,
        store: Sessions,
        project_key: str,
        agent_id: str,
        *,
        status: str | None = None,
        active_turn_id: str | None = None,
        active_started_at: str | None = None,
        last_finished_at: str | None = None,
    ) -> None:
        if self.events is None:
            return
        try:
            agent = store.agent(agent_id)
        except (HubError, sqlite3.Error, OSError):
            return
        conflict = self.resolve_agent_conflict((project_key, agent_id), store, agent)
        self.events.publish(
            "agent.updated",
            _agent_summary_payload(
                project_key,
                agent,
                status=status,
                active_turn_id=active_turn_id,
                active_started_at=active_started_at,
                last_finished_at=last_finished_at,
                conflict=conflict,
            ),
        )

    def _publish_final_projection_diff(
        self,
        live: LiveTurn,
        final_answer: str,
        final_trace: list[Object],
    ) -> None:
        """R2-4: Publish any remaining projection delta/splice ops BEFORE finish() and turn.finished."""
        ops: list[ProjectionOp] = []
        ans_changed = final_answer != live.answer
        splice = diff_trace_splice(live.trace, final_trace)
        if splice is not None:
            index, delete_count, entries = splice
            ops.append(
                TraceSpliceOp(
                    index=index,
                    delete_count=delete_count,
                    entries=entries,
                    answer=final_answer if ans_changed else None,
                )
            )
        elif ans_changed:
            if final_answer.startswith(live.answer):
                ops.append(DeltaOp(final_answer[len(live.answer) :]))
            else:
                ops.append(AnswerOp(final_answer))
        if ops:
            live.apply_ops(ops)
            if self.events is not None:
                self.events.publish_ops(
                    live.project_key, live.agent_id, live.session_id, live.turn_id, ops
                )

    def _reconcile_zero_rowcount(
        self, store: Sessions, pending: PendingFinish, *, emit_clear_summary: bool
    ) -> None:
        """R3-5: Inspect DB when finish() returns rowcount == 0; never forge turn.finished."""
        try:
            row = store.turn(pending.agent_id, pending.turn_id)
        except HubError as exc:
            if exc.code != "TURN_NOT_FOUND":
                raise
            row = None
        if row is not None and pending.matches_db_turn(row):
            if emit_clear_summary:
                self._emit_agent_summary(
                    store,
                    pending.project_key,
                    pending.agent_id,
                    status="idle",
                    last_finished_at=pending.finished_at,
                )
            return
        logger.warning(
            "finish() affected 0 rows for %s/%s turn=%s (db_row_present=%s); reconciling via resync",
            pending.project_key,
            pending.agent_id,
            pending.turn_id,
            row is not None,
        )
        if self.events is not None:
            self.events.resync(
                "storage_error", project_key=pending.project_key, agent_id=pending.agent_id
            )
        if emit_clear_summary:
            self._emit_agent_summary(store, pending.project_key, pending.agent_id, status="idle")

    def _commit_finish_once(
        self,
        pending: PendingFinish,
        *,
        on_committed: Callable[[], None] | None = None,
        emit_clear_summary_on_zero: bool,
    ) -> None:
        """Single terminal DB commit + event publication entry shared by finalize & compensation."""
        with _fast_lock(pending.store):
            updated = pending.store.finish(
                pending.turn_id,
                pending.status,
                answer=pending.answer,
                usage=pending.usage,
                trace=pending.trace,
                error=pending.error,
                workspace_changed=pending.workspace_changed,
                workspace_note=pending.workspace_note,
                native_turn=pending.native_turn,
                finished_at=pending.finished_at,
            )
        if on_committed is not None:
            on_committed()
        if updated == 1:
            self._emit_turn_finished(pending)
        else:
            self._reconcile_zero_rowcount(
                pending.store, pending, emit_clear_summary=emit_clear_summary_on_zero
            )

    async def _persist_finish_with_retry(
        self,
        slot: Slot,
        handle: OpHandle,
        store: Sessions,
        pending: PendingFinish,
    ) -> bool:
        """Persist terminal turn state: retry transient SQLite locks (5x), fail fast on non-lock errors."""
        last_exc: BaseException | None = None
        was_lock = False
        max_attempts = 1 + len(self._lock_retry_delays)
        for attempt in range(max_attempts):
            try:
                self._commit_finish_once(
                    pending,
                    on_committed=lambda: setattr(handle, "live_turn", None),
                    emit_clear_summary_on_zero=False,
                )
                return True
            except (sqlite3.Error, OSError) as exc:
                last_exc = exc
                if _is_lock_error(exc):
                    was_lock = True
                    if attempt < len(self._lock_retry_delays):
                        await asyncio.sleep(self._lock_retry_delays[attempt])
                        continue
                else:
                    # R3-5: Non-lock storage failure (disk full, readonly, corrupt, OSError):
                    # do NOT wait for 5 lock retries; move immediately to dirty_finish.
                    was_lock = False
                break

        assert last_exc is not None
        pending.is_lock_error = was_lock
        pending.last_error = str(last_exc)
        pending.retry_delay = NON_LOCK_INITIAL_RETRY_SEC
        pending.next_retry_at = self._clock() + (0.0 if was_lock else NON_LOCK_INITIAL_RETRY_SEC)
        logger.error(
            "Failed to persist finish for %s/%s turn=%s db=%s (%s): %s",
            pending.project_key,
            pending.agent_id,
            pending.turn_id,
            getattr(store.paths, "directory", "<unknown>"),
            type(last_exc).__name__,
            last_exc,
        )
        async with slot.lock:
            slot.dirty_finish = pending
            handle.live_turn = None
        self._emit_agent_summary(
            store,
            pending.project_key,
            pending.agent_id,
            status="idle",
            active_turn_id=None,
            active_started_at=None,
            last_finished_at=pending.finished_at,
        )
        if self.events is not None:
            self.events.resync(
                "storage_error", project_key=pending.project_key, agent_id=pending.agent_id
            )
        return False

    async def flush_dirty_finish(self, key: SlotKey, *, force: bool = False) -> bool:
        """Single-flight serial compensation for slot.dirty_finish via shielded slot.flush_task (R3-5)."""
        slot = self._slots.get(key)
        if slot is None:
            return True
        async with slot.lock:
            pending = slot.dirty_finish
            if pending is None:
                return True
            if not force and not pending.is_lock_error and self._clock() < pending.next_retry_at:
                return False
            if slot.flush_task is not None and not slot.flush_task.done():
                task = slot.flush_task
            else:
                task = asyncio.create_task(
                    self._run_flush_dirty(slot, pending, advance_backoff=not force)
                )
                slot.flush_task = task
        return await asyncio.shield(task)

    async def _run_flush_dirty(
        self, slot: Slot, pending: PendingFinish, *, advance_backoff: bool
    ) -> bool:
        def _clear_dirty() -> None:
            assert not slot.lock.locked()
            if slot.dirty_finish is pending:
                slot.dirty_finish = None

        try:
            try:
                self._commit_finish_once(
                    pending,
                    on_committed=_clear_dirty,
                    emit_clear_summary_on_zero=True,
                )
            except (sqlite3.Error, OSError) as exc:
                pending.last_error = str(exc)
                if not _is_lock_error(exc):
                    pending.is_lock_error = False
                    if advance_backoff:
                        pending.retry_delay = min(pending.retry_delay * 2.0, NON_LOCK_MAX_RETRY_SEC)
                        pending.next_retry_at = self._clock() + pending.retry_delay
                logger.error(
                    "Dirty finish compensation failed for %s/%s turn=%s (%s): %s",
                    pending.project_key,
                    pending.agent_id,
                    pending.turn_id,
                    type(exc).__name__,
                    exc,
                )
                return False
            return True
        finally:
            current = asyncio.current_task()
            async with slot.lock:
                if slot.flush_task is current:
                    slot.flush_task = None

    async def flush_all_dirty_once(self, *, force: bool = False) -> int:
        """Attempt single-flight compensation for all slots holding dirty_finish."""
        flushed = 0
        for key in list(self._slots):
            slot = self._slots.get(key)
            if slot is not None and slot.dirty_finish is not None:
                if await self.flush_dirty_finish(key, force=force):
                    flushed += 1
        return flushed

    async def dispatch_turn(
        self,
        key: SlotKey,
        store: Sessions,
        agent_id: str,
        prompt: str,
        action: TurnOpKind,
        *,
        source: str | None = None,
        interrupt: bool = False,
        verified_myai_digest: str | None = None,
        payload: TurnDispatchPayload | None = None,
    ) -> Object:
        """Reserve slot & DB turn, emit turn.started + agent.updated, and launch background execution."""
        if action == "compact":
            self.check_compact_fast_reject(key)

        def persist_cancel(tid: str | None) -> None:
            if tid:
                with suppress(HubError), _fast_lock(store):
                    store.cancel(agent_id, tid)

        handle = await self.acquire_turn(
            key, action, interrupt=interrupt, persist_cancel=persist_cancel
        )
        try:
            with _fast_lock(store, ms=10), store.write():
                turn_id = store.reserve(agent_id, prompt, action, source=source)
            job = store.turn(agent_id, turn_id)
            agent = store.agent(agent_id)
        except BaseException:
            await self.release_op(key, handle)
            raise

        live = LiveTurn(
            project_key=key[0],
            agent_id=agent_id,
            session_id=job["session_id"],
            turn_id=turn_id,
            action=action,
            prompt=prompt,
            source=source,
            created_at=job["created_at"],
        )
        handle.turn_id = turn_id
        handle.session_id = job["session_id"]
        handle.live_turn = live

        if self.events is not None:
            self.events.publish(
                "turn.started",
                {
                    "project_key": key[0],
                    "agent_id": agent_id,
                    "session_id": job["session_id"],
                    "turn_id": turn_id,
                    "action": action,
                    "prompt": prompt,
                    "source": source,
                    "status": "running",
                    "created_at": job["created_at"],
                    "active_started_at": job["created_at"],
                },
            )
            self.events.publish(
                "agent.updated",
                _agent_summary_payload(
                    key[0],
                    agent,
                    status="running",
                    active_turn_id=turn_id,
                    active_started_at=job["created_at"],
                    conflict=self.resolve_agent_conflict(key, store, agent),
                ),
            )

        task = asyncio.create_task(
            self._execute_turn(
                key,
                handle,
                store,
                agent_id,
                turn_id,
                verified_myai_digest=verified_myai_digest,
                payload=payload,
            )
        )
        handle.task = task
        self._turn_tasks.add(task)
        task.add_done_callback(self._turn_tasks.discard)
        return {
            "agent_id": agent_id,
            "turn_id": turn_id,
            "session_id": job["session_id"],
            "action": action,
            "status": "running",
            "source": source,
        }

    async def _execute_turn(
        self,
        key: SlotKey,
        handle: OpHandle,
        store: Sessions,
        agent_id: str,
        turn_id: str,
        *,
        verified_myai_digest: str | None = None,
        payload: TurnDispatchPayload | None = None,
    ) -> None:
        slot = self.slot(key)
        live = handle.live_turn
        assert live is not None
        reporter = _ProgressReporter(
            store, turn_id, interval=self._progress_interval_sec, clock=self._clock
        )
        deny_write = False
        before: Probe | None = None

        status = "error"
        final_answer = live.answer
        final_trace = [dict(e) for e in live.trace]
        final_usage: Object | None = None
        final_error: Object | None = None

        try:
            agent = store.agent(agent_id)
            job = store.turn(agent_id, turn_id)
            session = store.session(agent_id, job["session_id"])
            deny_write = bool(agent.get("deny_write"))
            if deny_write:
                snap_coro = (
                    _safe_snapshot(store.paths.project, stop_event=self._workspace_stop)
                    if self._snapshot_fn is _safe_snapshot
                    else self._snapshot_fn(store.paths.project)
                )
                before = await _await_cancellable(snap_coro, handle.cancel_event)

            async def on_bind_session(tid: str) -> None:
                last_exc: BaseException | None = None
                max_attempts = 1 + len(self._lock_retry_delays)
                for attempt in range(max_attempts):
                    try:
                        with _fast_lock(store):
                            bound, titled = store.bind_session(turn_id, tid)
                        if not bound:
                            raise HubError(
                                "STORAGE_UNAVAILABLE", "无法绑定原生会话 ID，未发出原生请求"
                            )
                        if titled and self.events is not None:
                            self.events.publish_session_changed(
                                key[0], agent_id, job["session_id"], "titled"
                            )
                        return
                    except (sqlite3.Error, OSError) as exc:
                        last_exc = exc
                        if _is_lock_error(exc) and attempt < len(self._lock_retry_delays):
                            await _await_cancellable(
                                asyncio.sleep(self._lock_retry_delays[attempt]),
                                handle.cancel_event,
                            )
                            continue
                        break
                raise HubError(
                    "STORAGE_UNAVAILABLE",
                    f"写入原生会话 ID 失败，未发出原生请求：{last_exc}",
                )

            def on_bind_turn(native_turn: str) -> None:
                handle.bind_native_turn(native_turn)
                try:
                    with _fast_lock(store):
                        bound = store.bind_turn(turn_id, native_turn)
                    if not bound:
                        logger.warning(
                            "bind_turn affected 0 rows for turn=%s; will persist at finish",
                            turn_id,
                        )
                except (sqlite3.Error, OSError) as exc:
                    logger.warning(
                        "Failed to persist bind_turn for turn=%s (%s): %s; will persist at finish",
                        turn_id,
                        type(exc).__name__,
                        exc,
                    )

            def on_ops(ops: list[ProjectionOp]) -> None:
                live.apply_ops(ops)
                if self.events is not None:
                    self.events.publish_ops(key[0], agent_id, job["session_id"], turn_id, ops)

            async def send_turn(
                backend: Any,
                pooled: PooledCli,
                final_plan: Plan,
                boundary_state: dict[str, bool],
            ) -> Result:
                if pooled.backend == "agy":
                    return await backend.run_turn(
                        pooled.rpc,
                        pooled.native_session_id,
                        job["prompt"],
                        compact=(job["action"] == "compact"),
                        commands_verified=True,
                        progress=reporter,
                        on_ops=on_ops,
                        cancel_event=handle.cancel_event,
                        commands_timeout=self._commands_wait_sec,
                        cancel_timeout=min(3.0, self._cancel_grace_sec),
                        boundary_state=boundary_state,
                    )
                run_kwargs: dict[str, Any] = {
                    "compact": (job["action"] == "compact"),
                    "seen_turn_ids": pooled.seen_turn_ids,
                    "bind_turn": on_bind_turn,
                    "progress": reporter,
                    "on_ops": on_ops,
                }
                if payload is not None:
                    if payload.input_items is not None and _accepts_kwarg(
                        backend.run_turn, "input_items"
                    ):
                        run_kwargs["input_items"] = list(payload.input_items)
                    if payload.review_target is not None and _accepts_kwarg(
                        backend.run_turn, "review_target"
                    ):
                        run_kwargs["review_target"] = dict(payload.review_target)
                res = await backend.run_turn(
                    pooled.rpc,
                    pooled.native_session_id,
                    final_plan,
                    job["prompt"],
                    **run_kwargs,
                )
                boundary_state["confirmed"] = True
                return res

            result = await self.prepare_and_run_turn(
                key,
                handle,
                store,
                agent_id,
                session["thread_id"],
                send_turn,
                compact=(job["action"] == "compact"),
                verified_myai_digest=verified_myai_digest,
                bind_session=on_bind_session,
                payload=payload,
            )
            if self._shutting_down and result.status == "cancelled":
                status = "error"
                final_error = dict(DAEMON_RESTARTED_ERROR)
            else:
                status = result.status
            final_answer = result.answer
            final_trace = [dict(e) for e in result.trace]
            final_usage = result.usage
        except asyncio.CancelledError:
            if self._shutting_down:
                status = "error"
                final_error = dict(DAEMON_RESTARTED_ERROR)
            else:
                status = "cancelled"
            final_answer = live.answer
            final_trace = [dict(e) for e in live.trace]
        except HubError as exc:
            if self._shutting_down and exc.code == "CLI_EXITED":
                status = "error"
                final_error = dict(DAEMON_RESTARTED_ERROR)
            elif handle.cancel_event.is_set() and exc.code == "CLI_EXITED":
                status = "cancelled"
            else:
                status = "error"
                final_error = exc.payload()
            final_answer = live.answer
            final_trace = [dict(e) for e in live.trace]
        except Exception as exc:
            status = "error"
            final_error = {
                "code": "WORKER_ERROR",
                "message": f"后端响应异常 ({type(exc).__name__})",
            }
            final_answer = live.answer
            final_trace = [dict(e) for e in live.trace]

        # FINALIZING: stop progress timer, keep consistent running overlays until DB commit/dirty_finish.
        try:
            real_finished_at = await self._enter_finalizing(key, handle)
            reporter.close(flush=False)
            self._publish_final_projection_diff(live, final_answer, final_trace)

            changed, note = (
                await self._compare_for_finish(store.paths.project, before)
                if deny_write and before is not None
                else (None, None)
            )
            live.answer = final_answer
            live.trace = [dict(e) for e in final_trace]
            live.usage = final_usage
            live.workspace_changed = changed
            live.workspace_note = note

            pending = PendingFinish(
                store=store,
                project_key=key[0],
                agent_id=agent_id,
                session_id=live.session_id,
                turn_id=turn_id,
                status=status,
                answer=final_answer,
                trace=[dict(e) for e in final_trace],
                usage=final_usage,
                error=final_error,
                workspace_changed=changed,
                workspace_note=note,
                finished_at=real_finished_at,
                is_lock_error=False,
                last_error="",
                next_retry_at=0.0,
                native_turn=handle.native_turn_id,
            )
            await self._persist_finish_with_retry(slot, handle, store, pending)
        finally:
            if handle.cancel_task is not None:
                if not handle.cancel_task.done():
                    handle.cancel_task.cancel()
                with suppress(BaseException):
                    await handle.cancel_task
            await self.release_op(key, handle)

    async def wait_turn(
        self,
        key: SlotKey,
        store: Sessions,
        agent_id: str,
        turn_id: str,
        timeout: float,
    ) -> Object:
        """Event-driven wait for turn completion (independent of execution; wakes on shutdown)."""
        slot = self._slots.get(key)
        if slot is not None and slot.dirty_finish is not None:
            if not await self.flush_dirty_finish(key, force=True):
                raise HubError("STORAGE_UNAVAILABLE", str(STORAGE_CONFLICT["message"]))

        owner: OpHandle | None = None
        if slot is not None and slot.owner is not None and slot.owner.turn_id == turn_id:
            owner = slot.owner

        if owner is not None and not owner.done_event.is_set():
            done_waiter = asyncio.create_task(owner.done_event.wait())
            shutdown_waiter = asyncio.create_task(self._shutdown_event.wait())
            try:
                done, _ = await asyncio.wait(
                    {done_waiter, shutdown_waiter},
                    timeout=timeout,
                    return_when=asyncio.FIRST_COMPLETED,
                )
            finally:
                for t in (done_waiter, shutdown_waiter):
                    if not t.done():
                        t.cancel()
                await asyncio.gather(done_waiter, shutdown_waiter, return_exceptions=True)

            if not owner.done_event.is_set():
                source = owner.live_turn.source if owner.live_turn is not None else None
                return {
                    "agent_id": agent_id,
                    "turn_id": turn_id,
                    "status": "running",
                    "source": source,
                }

        if slot is not None and slot.dirty_finish is not None:
            if not await self.flush_dirty_finish(key, force=True):
                raise HubError("STORAGE_UNAVAILABLE", str(STORAGE_CONFLICT["message"]))

        result = store.turn(agent_id, turn_id)
        if result["status"] == "running":
            return {
                "agent_id": agent_id,
                "turn_id": turn_id,
                "status": "running",
                "source": result["source"],
            }
        result.pop("prompt", None)
        return result

    def overlay_messages_sync(
        self,
        key: SlotKey,
        result: Object,
        *,
        include_trace: TraceMode = True,
    ) -> tuple[Object, Object]:
        """Zero-await overlay of authoritative in-memory turn state plus (boot_id, sync_seq)."""
        meta = self.events.sync_meta() if self.events is not None else {}
        slot = self._slots.get(key)
        if slot is None:
            return result, meta
        live = slot.owner.live_turn if slot.owner is not None else None
        dirty = slot.dirty_finish
        if live is None and dirty is None:
            return result, meta

        items = []
        for item in result.get("items", []):
            if live is not None and item.get("turn_id") == live.turn_id:
                items.append(live.overlay_on(item, include_trace=include_trace))
            elif dirty is not None and item.get("turn_id") == dirty.turn_id:
                items.append(dirty.overlay_on(item, include_trace=include_trace))
            else:
                items.append(item)
        return {**result, "items": items}, meta

    async def overlay_messages(
        self,
        key: SlotKey,
        fetch_messages: Callable[[], Object],
        *,
        include_trace: TraceMode = True,
    ) -> tuple[Object, Object]:
        """Flush dirty_finish first, then atomically read DB + overlay live/dirty + sync_meta."""
        slot = self._slots.get(key)
        if slot is not None and slot.dirty_finish is not None:
            await self.flush_dirty_finish(key, force=True)
        return self.overlay_messages_sync(key, fetch_messages(), include_trace=include_trace)

    def overlay_agent_sync(self, key: SlotKey, agent: Object) -> Object:
        """Zero-await overlay of in-memory status, active turn, and dirty_finish conflict."""
        slot = self._slots.get(key)
        if slot is None:
            return agent
        merged = dict(agent)
        if slot.dirty_finish is not None:
            dirty = slot.dirty_finish
            merged["status"] = "idle"
            merged["active_turn_id"] = None
            merged["active_started_at"] = None
            existing_fin = merged.get("last_finished_at")
            if not existing_fin or dirty.finished_at > existing_fin:
                merged["last_finished_at"] = dirty.finished_at
            merged["conflict"] = dict(STORAGE_CONFLICT)
        elif slot.owner is not None and slot.owner.kind == "rollback":
            merged["status"] = "rewinding"
        elif slot.owner is not None and slot.owner.live_turn is not None:
            live = slot.owner.live_turn
            merged["status"] = "running"
            merged["active_turn_id"] = live.turn_id
            merged["active_started_at"] = live.created_at
        return merged

    async def overlay_agent(self, key: SlotKey, fetch_agent: Callable[[], Object]) -> Object:
        """Flush dirty_finish first, then atomically read DB agent + overlay memory state."""
        slot = self._slots.get(key)
        if slot is not None and slot.dirty_finish is not None:
            await self.flush_dirty_finish(key, force=True)
        return self.overlay_agent_sync(key, fetch_agent())

    # ------------------------------------------------------------------
    # S3b: Fault-tolerant startup recovery & signal-safe graceful shutdown
    # ------------------------------------------------------------------

    def recover_project(self, project_key: str, store: Sessions) -> int:
        """Recover stranded running turns for one project and record it in recovered_projects."""
        count = store.recover_daemon_restart()
        self.recovered_projects.add(project_key)
        return count

    def recover_on_startup(
        self, projects: Iterable[tuple[str, Callable[[], Sessions]]]
    ) -> dict[str, int]:
        """Recover all registered projects; isolate per-project failures for deferred recovery."""
        recovered: dict[str, int] = {}
        for project_key, load_store in projects:
            try:
                store = load_store()
                recovered[project_key] = self.recover_project(project_key, store)
            except Exception as exc:
                logger.warning(
                    "Startup recovery skipped project %s (%s): %s; will retry on first load",
                    project_key,
                    type(exc).__name__,
                    exc,
                )
        return recovered

    def register_shutdown_hooks(
        self,
        *,
        on_begin: Callable[[], None] | None = None,
        on_wait: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        """Register transport-level probe cancel/wait hooks into Runner's single shutdown entry."""
        if on_begin is not None:
            self._shutdown_begin_hooks.append(on_begin)
        if on_wait is not None:
            self._shutdown_wait_hooks.append(on_wait)

    async def _kick_shutdown_convergence(self, grace_sec: float) -> None:
        """Concurrently initiate native cancels on active turns, EXCLUSIVE ops, and idle slots."""
        for slot in list(self._slots.values()):
            async with slot.lock:
                owner = slot.owner
                if owner is not None and owner.is_turn:
                    self._trigger_cancel_locked(slot, owner, grace_sec=grace_sec)
                elif owner is not None and owner.state == "EXCLUSIVE":
                    owner.cancel_event.set()
                elif owner is None and slot.pooled is not None:
                    handle = OpHandle(kind="evict", state="EXCLUSIVE")
                    slot.owner = handle
                    self._start_close_pooled(slot, slot.pooled, release_handle=handle)

    async def _compare_for_finish(
        self, project: Path, before: Probe
    ) -> tuple[list[str] | None, str | None]:
        """Run final deny_write workspace check bounded by shutdown watchdog without cancelling FINALIZING."""
        loop = asyncio.get_running_loop()
        if self._shutdown_hard_killed.is_set() or (
            self._shutdown_deadline is not None and loop.time() >= self._shutdown_deadline
        ):
            return None, SHUTDOWN_REASON
        if self._compare_fn is _safe_compare:
            budget = WORKSPACE_TIMEOUT_SEC
            if self._shutdown_deadline is not None:
                rem = self._shutdown_deadline - loop.time()
                if rem <= 0:
                    return None, SHUTDOWN_REASON
                budget = min(budget, rem)
            coro = _safe_compare(project, before, budget=budget, stop_event=self._workspace_stop)
        else:
            coro = self._compare_fn(project, before)
        compare_task = asyncio.create_task(coro)
        kill_waiter = asyncio.create_task(self._shutdown_hard_killed.wait())
        try:
            done, _ = await asyncio.wait(
                {compare_task, kill_waiter}, return_when=asyncio.FIRST_COMPLETED
            )
            if compare_task in done:
                return compare_task.result()
            # Watchdog fired (all owned git PGIDs already SIGKILLed & _workspace_stop set):
            # record incomplete workspace check with SHUTDOWN_REASON while preserving FINALIZING commit.
            self._workspace_stop.set()
            compare_task.cancel()
            with suppress(BaseException):
                await asyncio.wait_for(compare_task, timeout=0.2)
            return None, SHUTDOWN_REASON
        finally:
            if not kill_waiter.done():
                kill_waiter.cancel()
            with suppress(asyncio.CancelledError):
                await kill_waiter

    async def _shutdown_watchdog(self, deadline: float) -> None:
        """Process-layer hard guarantee launched at begin_shutdown(); independent of HTTP & lifespan."""
        loop = asyncio.get_running_loop()
        while True:
            sd = get_loop_shutdown_deadline(loop)
            target = min(deadline, sd) if sd is not None else deadline
            remaining = target - loop.time()
            if remaining <= 0:
                break
            await asyncio.sleep(min(0.05, remaining))
        # Deadline reached: first SIGTERM all service-owned PGIDs and wait ~0.2s so in-group
        # filter_mcp proxies can SIGKILL their independent upstream PGIDs before we SIGKILL survivors.
        self._workspace_stop.set()
        live = [pgid for pgid in owned_pgids_snapshot() if signal_owned_pgid(pgid, signal.SIGTERM)]
        if live:
            term_until = loop.time() + _FORCE_KILL_TERM_GRACE_SEC
            while live and loop.time() < term_until:
                await asyncio.sleep(min(0.02, max(0.0, term_until - loop.time())))
                live = [pgid for pgid in live if signal_owned_pgid(pgid, 0)]
        self._shutdown_hard_killed.set()
        for pgid in owned_pgids_snapshot():
            signal_owned_pgid(pgid, signal.SIGKILL)

    def begin_shutdown(self, *, grace_sec: float | None = None) -> None:
        """Single synchronous, idempotent shutdown entry called from signal / Server.handle_exit.

        Computes the shared shutdown deadline once, starts the independent process-layer watchdog,
        stops intake/reaps, closes SSE streams, wakes wait_turn()/acquire_turn()/HTTP probes, and
        immediately schedules concurrent native cancel on active turns plus concurrent close on idle slots.
        """
        first = not self._shutting_down
        self._draining = True
        self._shutting_down = True
        self._reaper_stop.set()
        self._shutdown_event.set()
        if self.events is not None:
            self.events.close_all()
        self.cancel_pending_probes()
        for hook in list(self._shutdown_begin_hooks):
            hook()
        if not first:
            return
        budget = min(3.0, self._cancel_grace_sec) if grace_sec is None else float(grace_sec)
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        now = loop.time()
        self._shutdown_deadline = now + budget
        self._turn_shutdown_deadline = now + budget
        set_loop_shutdown_deadline(self._shutdown_deadline, loop)
        if self._shutdown_watchdog_task is None:
            self._shutdown_watchdog_task = asyncio.create_task(
                self._shutdown_watchdog(self._shutdown_deadline)
            )
        if self._shutdown_kick_task is None:
            self._shutdown_kick_task = asyncio.create_task(self._kick_shutdown_convergence(budget))

    async def shutdown(self, *, grace_sec: float = 3.0) -> None:
        """Single converged async teardown sharing one deadline and one post-SIGKILL reap window."""
        loop = asyncio.get_running_loop()
        self.begin_shutdown(grace_sec=grace_sec)
        now = loop.time()
        if self._shutdown_deadline is None:
            self._shutdown_deadline = now + grace_sec
            set_loop_shutdown_deadline(self._shutdown_deadline, loop)
        if self._shutdown_watchdog_task is None:
            self._shutdown_watchdog_task = asyncio.create_task(
                self._shutdown_watchdog(self._shutdown_deadline)
            )
        if self._turn_shutdown_deadline is None:
            self._turn_shutdown_deadline = now + grace_sec
        else:
            self._turn_shutdown_deadline = min(self._turn_shutdown_deadline, now + grace_sec)
        turn_deadline = self._turn_shutdown_deadline

        reaper_task = self._reaper_task
        self._reaper_task = None
        try:
            if self._shutdown_kick_task is not None:
                await self._shutdown_kick_task
            else:
                await self._kick_shutdown_convergence(grace_sec)

            async def _converge_turns() -> None:
                active_tasks = list(self._turn_tasks)
                if not active_tasks:
                    return
                rem = max(0.0, turn_deadline - loop.time())
                _, pending = await asyncio.wait(active_tasks, timeout=rem + 0.05)
                if pending:
                    kill_coros = []
                    for slot in list(self._slots.values()):
                        async with slot.lock:
                            owner = slot.owner
                            target = owner.cli if owner is not None else None
                        if owner is not None and owner.state == "RUNNING" and target is not None:
                            kill_coros.append(
                                self._force_kill_if_still_running(slot, owner, target)
                            )
                    if kill_coros:
                        await asyncio.gather(*kill_coros, return_exceptions=True)
                    await asyncio.gather(*pending, return_exceptions=True)

            async def _converge_probes() -> None:
                await self._wait_pending_probes()
                if self._shutdown_wait_hooks:
                    await asyncio.gather(
                        *(hook() for hook in list(self._shutdown_wait_hooks)),
                        return_exceptions=True,
                    )

            async def _converge_idle_and_closes() -> None:
                await self.evict_all_idle()
                while True:
                    pending = [t for t in list(self._bg_close_tasks) if not t.done()]
                    if not pending:
                        break
                    await asyncio.gather(*pending, return_exceptions=True)

            waiters: list[Awaitable[Any]] = [
                _converge_turns(),
                _converge_probes(),
                _converge_idle_and_closes(),
                drain_cleanups(),
            ]
            if reaper_task is not None:
                waiters.append(reaper_task)
            await asyncio.gather(*waiters, return_exceptions=True)

            # Final concurrent sweep for any slots released after turns finished, sharing one reap window.
            await _converge_idle_and_closes()
            await drain_cleanups()
            await kill_remaining_owned_pgids(reap_deadline=get_loop_reap_deadline(loop))

            # Final single-flight compensation pass for any remaining dirty_finish entries.
            await self.flush_all_dirty_once(force=True)
        finally:
            if self._shutdown_watchdog_task is not None:
                if not self._shutdown_watchdog_task.done():
                    self._shutdown_watchdog_task.cancel()
                with suppress(BaseException):
                    await self._shutdown_watchdog_task
                self._shutdown_watchdog_task = None
            clear_loop_shutdown_deadline(loop)
            self._project_stores.clear()
