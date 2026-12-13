"""One detached, bounded CLI turn survives stdio caller disconnects."""

import asyncio
import sys
import threading
from contextlib import closing
from pathlib import Path

from ..logic.common import HubError, Paths
from ..logic.sessions import Sessions
from ..logic.workspace import BUDGET_SEC, TIMEOUT_REASON, Probe, compare, snapshot
from .runtime import driver, plan_for, require_files

WORKSPACE_TIMEOUT = BUDGET_SEC


async def perform(store, aid, key):
    agent = store.agent(aid)
    job = store.turn(aid, key)
    session = store.session(aid, job["session_id"])
    plan = plan_for(store, agent)
    await require_files(plan, store)
    backend = driver(store, agent["backend"], aid)

    def bind(tid, turn):
        store.bind(key, tid, turn)

    return await backend.run(
        plan, session["thread_id"], job["prompt"], bind, job["action"] == "compact"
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
    work = asyncio.create_task(perform(store, aid, key))
    cancel = asyncio.create_task(cancellation(store, key))
    status, kwargs = "error", {}
    try:
        done, _ = await asyncio.wait(
            {work, cancel}, timeout=1800, return_when=asyncio.FIRST_COMPLETED
        )
        if work in done:
            result = await work
            status = result.status
            kwargs = {"answer": result.answer, "trace": result.trace, "usage": result.usage}
        else:
            work.cancel()
            await asyncio.gather(work, return_exceptions=True)
            if cancel in done:
                status = "cancelled"
            else:
                raise HubError("TURN_TIMEOUT", "回合超过 1800 秒")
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
    changed, note = await _safe_compare(store.paths.project, before) if deny_write else (None, None)
    store.finish(key, status, workspace_changed=changed, workspace_note=note, **kwargs)


if __name__ == "__main__":
    project, data, aid, key = sys.argv[1:]
    with closing(Sessions(Paths(Path(project), Path(data)))) as store:
        asyncio.run(execute(store, aid, key))
