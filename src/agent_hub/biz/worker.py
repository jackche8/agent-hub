"""One detached, bounded CLI turn survives stdio caller disconnects."""

import asyncio
import json
import sqlite3
import sys
import threading
from collections.abc import Callable
from contextlib import closing
from pathlib import Path

from ..logic.common import HubError, Object, Paths
from ..logic.sessions import Sessions
from ..logic.workspace import BUDGET_SEC, TIMEOUT_REASON, Probe, compare, snapshot
from .runtime import driver, plan_for, require_files

WORKSPACE_TIMEOUT = BUDGET_SEC
PROGRESS_INTERVAL = 0.3


def _is_lock_error(exc: sqlite3.Error) -> bool:
    if isinstance(exc, sqlite3.OperationalError):
        msg = str(exc).lower()
        return "locked" in msg or "busy" in msg
    return False


class _ProgressReporter:
    """Throttle live progress writes, deferring serialization until flush and retrying on DB errors."""

    def __init__(
        self,
        store: Sessions,
        key: str,
        interval: float = PROGRESS_INTERVAL,
        *,
        clock: Callable[[], float] | None = None,
    ):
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
            self._store.progress(self._key, answer=answer, trace=trace_payload)
        except sqlite3.Error as exc:
            if _is_lock_error(exc):
                if schedule_retry and not self._closed and self._timer is None:
                    self._timer = self._loop.call_later(self._interval, self._on_timer)
            else:
                # Non-transient DB error: stop retrying progress writes without blocking store.finish().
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


async def perform(store, aid, key, progress=None):
    agent = store.agent(aid)
    job = store.turn(aid, key)
    session = store.session(aid, job["session_id"])
    plan = plan_for(store, agent)
    await require_files(plan, store)
    backend = driver(store, agent["backend"], aid)

    def bind(tid, turn):
        store.bind(key, tid, turn)

    return await backend.run(
        plan,
        session["thread_id"],
        job["prompt"],
        bind,
        job["action"] == "compact",
        progress=progress,
    )


async def cancellation(store, key):
    while not store.cancelled(key):
        await asyncio.sleep(0.2)


async def _run_bounded(func, *args, timeout: float):
    loop = asyncio.get_running_loop()
    future = loop.create_future()

    def finish(setter, value):
        if not future.done():
            setter(value)

    def runner():
        try:
            value = func(*args)
        except BaseException as exc:
            try:
                loop.call_soon_threadsafe(finish, future.set_exception, exc)
            except RuntimeError:
                pass
        else:
            try:
                loop.call_soon_threadsafe(finish, future.set_result, value)
            except RuntimeError:
                pass

    threading.Thread(target=runner, daemon=True).start()
    return await asyncio.wait_for(future, timeout=timeout)


async def _safe_snapshot(project: Path) -> Probe:
    try:
        return await _run_bounded(snapshot, project, timeout=WORKSPACE_TIMEOUT)
    except TimeoutError:
        return Probe(reason=TIMEOUT_REASON)
    except Exception:
        return Probe(reason="工作区检测异常，未检测工作区变化")


async def _safe_compare(project: Path, before: Probe) -> tuple[list[str] | None, str | None]:
    try:
        return await _run_bounded(compare, project, before, timeout=WORKSPACE_TIMEOUT)
    except TimeoutError:
        return None, TIMEOUT_REASON
    except Exception:
        return None, "工作区检测异常，未检测工作区变化"


async def execute(store, aid, key):
    with store.write():
        if store.turn(aid, key)["status"] != "running":
            return
        deny_write = bool(store.agent(aid)["deny_write"])
    before = await _safe_snapshot(store.paths.project) if deny_write else None
    reporter = _ProgressReporter(store, key, interval=PROGRESS_INTERVAL)
    work = asyncio.create_task(perform(store, aid, key, progress=reporter))
    cancel = asyncio.create_task(cancellation(store, key))
    status, kwargs = "error", {}
    completed = False
    try:
        # A turn has no time limit (#29); it ends when the CLI finishes or the user cancels.
        done, _ = await asyncio.wait({work, cancel}, return_when=asyncio.FIRST_COMPLETED)
        if work in done:
            result = await work
        else:
            work.cancel()
            # A driver that already has its result finishes cleanup and still returns it.
            (outcome,) = await asyncio.gather(work, return_exceptions=True)
            result = None if isinstance(outcome, BaseException) else outcome
        if result is None:
            status = "cancelled"
        else:
            status = result.status
            kwargs = {"answer": result.answer, "trace": result.trace, "usage": result.usage}
            completed = True
    except HubError as exc:
        status, kwargs = "error", {"error": exc.payload()}
    except Exception as exc:
        status = "error"
        kwargs = {
            "error": {"code": "WORKER_ERROR", "message": f"后端响应异常 ({type(exc).__name__})"}
        }
    finally:
        cancel.cancel()
        await asyncio.gather(cancel, return_exceptions=True)
        reporter.close(flush=not completed)
    changed, note = await _safe_compare(store.paths.project, before) if deny_write else (None, None)
    store.finish(key, status, workspace_changed=changed, workspace_note=note, **kwargs)


if __name__ == "__main__":
    project, data, aid, key = sys.argv[1:]
    with closing(Sessions(Paths(Path(project), Path(data)))) as store:
        asyncio.run(execute(store, aid, key))
