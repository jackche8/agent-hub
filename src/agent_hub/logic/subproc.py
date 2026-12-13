"""Unified subprocess launcher, owned-PGID registry, and shared shutdown/reap lifecycle.

All subprocess spawns inside `src/agent_hub` MUST flow through this module so every child
starts in its own session (`start_new_session=True`), registers its PGID for process-layer
watchdog enforcement, participates in loop shutdown cancellation, and revokes ownership cleanly.
"""

from __future__ import annotations

import asyncio
import os
import signal
import subprocess
import threading
from collections.abc import Awaitable, Callable, Sequence
from contextlib import suppress
from typing import Any
from weakref import WeakKeyDictionary

import anyio
import anyio.abc

_ACTIVE_CLEANUPS: set[asyncio.Task[None]] = set()
_PGID_LOCK = threading.Lock()
_OWNED_PGIDS: set[int] = set()
_OWNED_PGIDS_LOCKFREE: tuple[int, ...] = ()
_SPAWNING_COUNT = 0
_DEFERRED_EXIT_CODE: int | None = None
_ORIG_CREATE_SUBPROCESS_EXEC = asyncio.create_subprocess_exec
_PROC_TRANSPORTS: WeakKeyDictionary[asyncio.subprocess.Process, asyncio.SubprocessTransport] = (
    WeakKeyDictionary()
)
_LOOP_SHUTDOWN_DEADLINES: WeakKeyDictionary[asyncio.AbstractEventLoop, float] = WeakKeyDictionary()
_LOOP_REAP_DEADLINES: WeakKeyDictionary[asyncio.AbstractEventLoop, float] = WeakKeyDictionary()
_LOOP_SHUTDOWN_EVENTS: WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Event] = (
    WeakKeyDictionary()
)


def register_owned_pgid(pgid: int) -> None:
    """Record a process group created by this service via start_new_session=True."""
    global _OWNED_PGIDS_LOCKFREE
    if isinstance(pgid, int) and not isinstance(pgid, bool) and pgid > 0:
        with _PGID_LOCK:
            _OWNED_PGIDS.add(pgid)
            _OWNED_PGIDS_LOCKFREE = tuple(_OWNED_PGIDS)


def release_owned_pgid(pgid: int) -> None:
    """Revoke ownership once the child process/group has been reaped or converged."""
    global _OWNED_PGIDS_LOCKFREE
    if isinstance(pgid, int) and not isinstance(pgid, bool) and pgid > 0:
        with _PGID_LOCK:
            _OWNED_PGIDS.discard(pgid)
            _OWNED_PGIDS_LOCKFREE = tuple(_OWNED_PGIDS)


def owned_pgids_snapshot() -> list[int]:
    with _PGID_LOCK:
        return list(_OWNED_PGIDS)


def owned_pgids_lockfree() -> tuple[int, ...]:
    """Lock-free immutable snapshot safe to read inside synchronous signal handlers."""
    return _OWNED_PGIDS_LOCKFREE


def _kill_owned_and_exit(exit_code: int) -> None:
    for pgid in _OWNED_PGIDS_LOCKFREE:
        try:
            os.killpg(pgid, signal.SIGKILL)
        except OSError:
            pass
    os._exit(exit_code)


def handle_sigterm_exit(exit_code: int = 143) -> None:
    """Synchronous SIGTERM helper: kill all owned PGIDs and _exit, or defer while a spawn is in flight."""
    global _DEFERRED_EXIT_CODE
    if _SPAWNING_COUNT > 0:
        _DEFERRED_EXIT_CODE = exit_code
        return
    _kill_owned_and_exit(exit_code)


def signal_owned_pgid(pgid: int, sig: int) -> bool:
    """Signal a service-owned process group; discard immediately on first ESRCH to prevent PGID-reuse mis-kills."""
    if not isinstance(pgid, int) or isinstance(pgid, bool) or pgid <= 0:
        return False
    with _PGID_LOCK:
        if pgid not in _OWNED_PGIDS:
            return False
    try:
        os.killpg(pgid, sig)
        return True
    except ProcessLookupError:
        release_owned_pgid(pgid)
        return False
    except PermissionError:
        return True
    except OSError:
        release_owned_pgid(pgid)
        return False


def get_loop_shutdown_event(loop: asyncio.AbstractEventLoop | None = None) -> asyncio.Event:
    target = loop if loop is not None else asyncio.get_running_loop()
    ev = _LOOP_SHUTDOWN_EVENTS.get(target)
    if ev is None:
        ev = asyncio.Event()
        _LOOP_SHUTDOWN_EVENTS[target] = ev
    return ev


def is_loop_shutting_down(loop: asyncio.AbstractEventLoop | None = None) -> bool:
    target = loop if loop is not None else asyncio.get_running_loop()
    ev = _LOOP_SHUTDOWN_EVENTS.get(target)
    return ev is not None and ev.is_set()


def set_loop_shutdown_deadline(
    deadline: float,
    loop: asyncio.AbstractEventLoop | None = None,
    *,
    reap_grace: float = 1.0,
) -> None:
    """Publish or tighten the shared shutdown deadline and shared post-SIGKILL reap deadline."""
    target = loop if loop is not None else asyncio.get_running_loop()
    existing = _LOOP_SHUTDOWN_DEADLINES.get(target)
    if existing is None or deadline < existing:
        _LOOP_SHUTDOWN_DEADLINES[target] = deadline
    reap_deadline = deadline + reap_grace
    existing_reap = _LOOP_REAP_DEADLINES.get(target)
    if existing_reap is None or reap_deadline < existing_reap:
        _LOOP_REAP_DEADLINES[target] = reap_deadline
    get_loop_shutdown_event(target).set()


def get_loop_shutdown_deadline(loop: asyncio.AbstractEventLoop | None = None) -> float | None:
    target = loop if loop is not None else asyncio.get_running_loop()
    return _LOOP_SHUTDOWN_DEADLINES.get(target)


def get_loop_reap_deadline(loop: asyncio.AbstractEventLoop | None = None) -> float | None:
    target = loop if loop is not None else asyncio.get_running_loop()
    return _LOOP_REAP_DEADLINES.get(target)


def clear_loop_shutdown_deadline(loop: asyncio.AbstractEventLoop | None = None) -> None:
    target = loop if loop is not None else asyncio.get_running_loop()
    _LOOP_SHUTDOWN_DEADLINES.pop(target, None)
    _LOOP_REAP_DEADLINES.pop(target, None)
    _LOOP_SHUTDOWN_EVENTS.pop(target, None)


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


async def await_or_shutdown[T](
    coro: Awaitable[T],
    *,
    cancel_event: asyncio.Event | None = None,
) -> T:
    """Await `coro` while aborting immediately with CancelledError if loop shutdown or cancel_event fires."""
    loop_ev = get_loop_shutdown_event()
    if loop_ev.is_set() or (cancel_event is not None and cancel_event.is_set()):
        if asyncio.iscoroutine(coro):
            coro.close()
        raise asyncio.CancelledError()
    main = asyncio.ensure_future(coro)
    watchers: list[asyncio.Task[bool]] = [asyncio.create_task(loop_ev.wait())]
    if cancel_event is not None and cancel_event is not loop_ev:
        watchers.append(asyncio.create_task(cancel_event.wait()))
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
        await asyncio.gather(*watchers, return_exceptions=True)


async def spawn_async(
    *args: Any,
    stdin: Any = None,
    stdout: Any = None,
    stderr: Any = None,
    cwd: Any = None,
    env: Any = None,
    limit: int | None = None,
) -> asyncio.subprocess.Process:
    """Unified async subprocess launcher: starts a new session and registers PGID ownership."""
    if asyncio.create_subprocess_exec is not _ORIG_CREATE_SUBPROCESS_EXEC:
        kwargs: dict[str, Any] = {
            "stdin": stdin,
            "stdout": stdout,
            "stderr": stderr,
            "cwd": cwd,
            "env": env,
            "start_new_session": True,
        }
        if limit is not None:
            kwargs["limit"] = limit
        proc = await asyncio.create_subprocess_exec(*args, **kwargs)
        register_owned_pgid(proc.pid)
        return proc
    loop = asyncio.get_running_loop()
    buf_limit = 64 * 1024 if limit is None else limit
    transport, protocol = await loop.subprocess_exec(
        lambda: asyncio.subprocess.SubprocessStreamProtocol(limit=buf_limit, loop=loop),
        *args,
        stdin=stdin,
        stdout=stdout,
        stderr=stderr,
        cwd=cwd,
        env=env,
        start_new_session=True,
    )
    proc = asyncio.subprocess.Process(transport, protocol, loop)
    _PROC_TRANSPORTS[proc] = transport
    register_owned_pgid(proc.pid)
    return proc


async def spawn_transport(
    protocol_factory: Callable[[], asyncio.SubprocessProtocol],
    *args: Any,
    stdin: Any = None,
    stdout: Any = None,
    stderr: Any = None,
    cwd: Any = None,
    env: Any = None,
) -> tuple[asyncio.SubprocessTransport, Any, asyncio.subprocess.Process]:
    """Unified transport-level async subprocess launcher with new session & PGID registration."""
    loop = asyncio.get_running_loop()
    transport, protocol = await loop.subprocess_exec(
        protocol_factory,
        *args,
        stdin=stdin,
        stdout=stdout,
        stderr=stderr,
        cwd=cwd,
        env=env,
        start_new_session=True,
    )
    proc = asyncio.subprocess.Process(transport, protocol, loop)
    _PROC_TRANSPORTS[proc] = transport
    register_owned_pgid(proc.pid)
    return transport, protocol, proc


def spawn_sync(
    args: Any,
    *,
    stdin: Any = None,
    stdout: Any = None,
    stderr: Any = None,
    cwd: Any = None,
    env: Any = None,
) -> subprocess.Popen[bytes]:
    """Unified synchronous subprocess launcher: starts a new session and registers PGID ownership."""
    proc = subprocess.Popen(
        args,
        stdin=stdin,
        stdout=stdout,
        stderr=stderr,
        cwd=cwd,
        env=env,
        start_new_session=True,
    )
    register_owned_pgid(proc.pid)
    return proc


async def spawn_anyio_process(
    command: Sequence[str],
    *,
    stdin: Any = subprocess.PIPE,
    stdout: Any = subprocess.PIPE,
    stderr: Any = subprocess.DEVNULL,
    cwd: Any = None,
    env: Any = None,
) -> anyio.abc.Process:
    """Unified anyio.open_process launcher: starts a new session and registers PGID ownership.

    Tracks in-flight spawns with `_SPAWNING_COUNT` so a SIGTERM arriving between process creation
    and PGID registration defers exit until registration (or failure) completes, then immediately
    SIGKILLs all owned PGIDs and exits.
    anyio's Process.wait() watches protocol.exited directly (independent of stdout/stderr pipe EOF).
    """
    global _SPAWNING_COUNT
    _SPAWNING_COUNT += 1
    try:
        proc = await anyio.open_process(
            list(command),
            stdin=stdin,
            stdout=stdout,
            stderr=stderr,
            cwd=cwd,
            env=env,
            start_new_session=True,
        )
        register_owned_pgid(proc.pid)
        return proc
    finally:
        _SPAWNING_COUNT -= 1
        if _DEFERRED_EXIT_CODE is not None and _SPAWNING_COUNT == 0:
            _kill_owned_and_exit(_DEFERRED_EXIT_CODE)


def close_process_pipes(
    proc: asyncio.subprocess.Process, *, fds: tuple[int, ...] = (0, 1, 2)
) -> None:
    """Close registered asyncio pipe transports so BaseSubprocessTransport._wait() never hangs on paused pipes."""
    transport = _PROC_TRANSPORTS.get(proc)
    if transport is None:
        return
    for fd in fds:
        pipe = transport.get_pipe_transport(fd)
        if pipe is None:
            continue
        with suppress(OSError):
            if fd == 0 and hasattr(pipe, "abort"):
                if not pipe.is_closing() or pipe.get_write_buffer_size() > 0:
                    pipe.abort()
            elif not pipe.is_closing():
                pipe.close()


async def converge_process_group(
    pgid: int,
    *,
    deadline: float,
    reap_deadline: float | None = None,
    term_sent: bool = False,
    kill_sent: bool = False,
    kill_grace: float = 1.0,
) -> None:
    """Converge a single service-owned process group up to `deadline`, then SIGKILL within one shared reap window."""
    if not signal_owned_pgid(pgid, 0):
        return
    loop = asyncio.get_running_loop()
    if not kill_sent:
        if not term_sent:
            if not signal_owned_pgid(pgid, signal.SIGTERM):
                return
        while True:
            if not signal_owned_pgid(pgid, 0):
                return
            sd = get_loop_shutdown_deadline(loop)
            eff_deadline = min(deadline, sd) if sd is not None else deadline
            remaining = eff_deadline - loop.time()
            if remaining <= 0:
                break
            await asyncio.sleep(min(0.02, remaining))
    if not signal_owned_pgid(pgid, signal.SIGKILL):
        return
    loop_rd = get_loop_reap_deadline(loop)
    kill_until = loop.time() + kill_grace
    if reap_deadline is not None:
        kill_until = min(kill_until, reap_deadline)
    if loop_rd is not None:
        kill_until = min(kill_until, loop_rd)
    while loop.time() < kill_until:
        if not signal_owned_pgid(pgid, signal.SIGKILL):
            return
        await asyncio.sleep(min(0.02, max(0.0, kill_until - loop.time())))
    # Shared reap window expired after SIGKILL: probe once more, then revoke stale registration.
    signal_owned_pgid(pgid, 0)
    release_owned_pgid(pgid)


async def kill_remaining_owned_pgids(
    *, reap_deadline: float | None = None, kill_grace: float = 1.0
) -> None:
    """Final shutdown sweep: SIGKILL remaining owned process groups within the single shared reap window."""
    remaining = [pgid for pgid in owned_pgids_snapshot() if signal_owned_pgid(pgid, signal.SIGKILL)]
    if not remaining:
        return
    loop = asyncio.get_running_loop()
    loop_rd = get_loop_reap_deadline(loop)
    until = loop.time() + kill_grace
    if reap_deadline is not None:
        until = min(until, reap_deadline)
    if loop_rd is not None:
        until = min(until, loop_rd)
    while remaining and loop.time() < until:
        remaining = [pgid for pgid in remaining if signal_owned_pgid(pgid, signal.SIGKILL)]
        if remaining:
            await asyncio.sleep(min(0.02, max(0.0, until - loop.time())))
    for pgid in remaining:
        release_owned_pgid(pgid)


async def _wait_proc_exit_until(
    proc: asyncio.subprocess.Process,
    phase_cap: float,
    *,
    share_of_shutdown: float,
) -> bool:
    """Wait for proc exit up to phase_cap, tightening automatically on shared shutdown deadline."""
    loop = asyncio.get_running_loop()
    while proc.returncode is None:
        now = loop.time()
        until = phase_cap
        sd = get_loop_shutdown_deadline(loop)
        if sd is not None:
            rem = sd - now
            if rem <= 0:
                return proc.returncode is not None
            until = min(until, now + rem * share_of_shutdown)
        wait_sec = until - now
        if wait_sec <= 0:
            return proc.returncode is not None
        wait_task = asyncio.create_task(proc.wait())
        waiters: set[asyncio.Task[Any]] = {wait_task}
        sd_ev = get_loop_shutdown_event(loop)
        sd_wait: asyncio.Task[bool] | None = None
        if sd is None:
            sd_wait = asyncio.create_task(sd_ev.wait())
            waiters.add(sd_wait)
        try:
            await asyncio.wait(waiters, timeout=wait_sec, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for t in waiters:
                if not t.done():
                    t.cancel()
            await asyncio.gather(*waiters, return_exceptions=True)
        if proc.returncode is not None:
            return True
        if sd_wait is not None and sd_ev.is_set():
            continue
        return False
    return True


async def close_owned_process(
    proc: asyncio.subprocess.Process,
    *,
    eof_grace: float = 0.0,
    term_grace: float = 1.5,
    immediate_kill: bool = False,
) -> None:
    """Converge an owned async subprocess and its entire process group within shared deadlines."""
    loop = asyncio.get_running_loop()
    pgid = proc.pid
    try:
        if proc.stdin is not None and not proc.stdin.is_closing():
            with suppress(OSError):
                proc.stdin.close()
        # Close unread stdout/stderr pipe transports so CPython's BaseSubprocessTransport._try_finish()
        # never stalls proc.wait() on a paused StreamReader buffer.
        close_process_pipes(proc, fds=(1, 2))
        term_sent = False
        kill_sent = False
        if proc.returncode is None:
            if immediate_kill:
                kill_sent = True
                signal_owned_pgid(pgid, signal.SIGKILL)
                with suppress(ProcessLookupError):
                    proc.kill()
                close_process_pipes(proc, fds=(0, 1, 2))
                await proc.wait()
                await converge_process_group(
                    pgid,
                    deadline=loop.time(),
                    reap_deadline=get_loop_reap_deadline(loop),
                    kill_sent=True,
                )
                return
            if eof_grace > 0:
                await _wait_proc_exit_until(proc, loop.time() + eof_grace, share_of_shutdown=0.5)
            if proc.returncode is None:
                sd = get_loop_shutdown_deadline(loop)
                if sd is None or loop.time() < sd:
                    term_sent = True
                    if signal_owned_pgid(pgid, signal.SIGTERM):
                        await _wait_proc_exit_until(
                            proc, loop.time() + term_grace, share_of_shutdown=1.0
                        )
            if proc.returncode is None:
                kill_sent = True
                signal_owned_pgid(pgid, signal.SIGKILL)
                with suppress(ProcessLookupError):
                    proc.kill()
                close_process_pipes(proc, fds=(0, 1, 2))
                await proc.wait()
        sd = get_loop_shutdown_deadline(loop)
        group_deadline = (
            min(loop.time() + term_grace, sd) if sd is not None else loop.time() + term_grace
        )
        await converge_process_group(
            pgid,
            deadline=group_deadline,
            reap_deadline=get_loop_reap_deadline(loop),
            term_sent=term_sent,
            kill_sent=kill_sent,
        )
    finally:
        close_process_pipes(proc, fds=(0, 1, 2))
        release_owned_pgid(pgid)


async def _wait_anyio_exit_until(
    proc: anyio.abc.Process,
    phase_cap: float,
    *,
    share_of_shutdown: float,
) -> bool:
    """Wait for anyio Process exit (independent of pipe EOF), tightening automatically on shutdown."""
    loop = asyncio.get_running_loop()
    while proc.returncode is None:
        now = loop.time()
        until = phase_cap
        sd = get_loop_shutdown_deadline(loop)
        if sd is not None:
            rem = sd - now
            if rem <= 0:
                return proc.returncode is not None
            until = min(until, now + rem * share_of_shutdown)
        wait_sec = until - now
        if wait_sec <= 0:
            return proc.returncode is not None
        wait_task = asyncio.create_task(proc.wait())
        waiters: set[asyncio.Task[Any]] = {wait_task}
        sd_ev = get_loop_shutdown_event(loop)
        sd_wait: asyncio.Task[bool] | None = None
        if sd is None:
            sd_wait = asyncio.create_task(sd_ev.wait())
            waiters.add(sd_wait)
        try:
            await asyncio.wait(waiters, timeout=wait_sec, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for t in waiters:
                if not t.done():
                    t.cancel()
            await asyncio.gather(*waiters, return_exceptions=True)
        if proc.returncode is not None:
            return True
        if sd_wait is not None and sd_ev.is_set():
            continue
        return False
    return True


async def close_owned_anyio_process(
    proc: anyio.abc.Process,
    *,
    eof_grace: float = 2.0,
    term_grace: float = 2.0,
    immediate_kill: bool = False,
) -> None:
    """Converge an owned anyio Process and its process group using SDK grace normally and shutdown deadline on stop."""
    loop = asyncio.get_running_loop()
    pgid = proc.pid
    try:
        if proc.stdin is not None:
            with suppress(Exception):
                await proc.stdin.aclose()
        term_sent = False
        kill_sent = False
        if proc.returncode is None:
            if immediate_kill:
                kill_sent = True
                signal_owned_pgid(pgid, signal.SIGKILL)
                with suppress(ProcessLookupError, OSError):
                    proc.kill()
                await proc.wait()
                await converge_process_group(
                    pgid,
                    deadline=loop.time(),
                    reap_deadline=get_loop_reap_deadline(loop),
                    kill_sent=True,
                )
                return
            if eof_grace > 0:
                await _wait_anyio_exit_until(proc, loop.time() + eof_grace, share_of_shutdown=0.5)
            if proc.returncode is None:
                sd = get_loop_shutdown_deadline(loop)
                if sd is None or loop.time() < sd:
                    term_sent = True
                    if signal_owned_pgid(pgid, signal.SIGTERM):
                        await _wait_anyio_exit_until(
                            proc, loop.time() + term_grace, share_of_shutdown=1.0
                        )
            if proc.returncode is None:
                kill_sent = True
                signal_owned_pgid(pgid, signal.SIGKILL)
                with suppress(ProcessLookupError, OSError):
                    proc.kill()
                await proc.wait()
        sd = get_loop_shutdown_deadline(loop)
        group_deadline = (
            min(loop.time() + term_grace, sd) if sd is not None else loop.time() + term_grace
        )
        await converge_process_group(
            pgid,
            deadline=group_deadline,
            reap_deadline=get_loop_reap_deadline(loop),
            term_sent=term_sent,
            kill_sent=kill_sent,
        )
    finally:
        release_owned_pgid(pgid)
