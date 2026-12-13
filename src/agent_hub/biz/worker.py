"""One detached, bounded CLI turn survives stdio caller disconnects."""

import asyncio
import sys
from contextlib import closing
from pathlib import Path

from ..logic.common import HubError, Paths
from ..logic.sessions import Sessions
from ..logic.workspace import Probe, compare, snapshot
from .runtime import driver, plan_for, require_files


async def perform(store, aid, key):
    agent = store.agent(aid)
    job = store.turn(aid, key)
    session = store.session(aid, job["session_id"])
    plan = plan_for(store, agent)
    await require_files(plan)
    backend = driver(store, agent["backend"], aid)

    def bind(tid, turn):
        store.bind(key, tid, turn)

    return await backend.run(
        plan, session["thread_id"], job["prompt"], bind, job["action"] == "compact"
    )


async def cancellation(store, key):
    while not store.cancelled(key):
        await asyncio.sleep(0.2)


async def _safe_snapshot(project: Path) -> Probe:
    try:
        return await asyncio.to_thread(snapshot, project)
    except Exception:
        return Probe(reason="工作区检测异常，未检测工作区变化")


async def _safe_compare(project: Path, before: Probe) -> tuple[list[str] | None, str | None]:
    try:
        return await asyncio.to_thread(compare, project, before)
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
