"""One detached, bounded CLI turn survives stdio caller disconnects."""

import asyncio
import sys
from contextlib import closing
from pathlib import Path

from ..logic.common import HubError, Paths
from ..logic.sessions import Sessions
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


async def execute(store, aid, key):
    with store.write():
        if store.turn(aid, key)["status"] != "running":
            return
    work = asyncio.create_task(perform(store, aid, key))
    cancel = asyncio.create_task(cancellation(store, key))
    try:
        done, _ = await asyncio.wait(
            {work, cancel}, timeout=1800, return_when=asyncio.FIRST_COMPLETED
        )
        if work in done:
            result = await work
            store.finish(
                key, result.status, answer=result.answer, trace=result.trace, usage=result.usage
            )
        else:
            work.cancel()
            await asyncio.gather(work, return_exceptions=True)
            if cancel in done:
                store.finish(key, "cancelled")
            else:
                raise HubError("TURN_TIMEOUT", "回合超过 1800 秒")
    except HubError as exc:
        store.finish(key, "error", error=exc.payload())
    except Exception as exc:
        store.finish(
            key,
            "error",
            error={"code": "WORKER_ERROR", "message": f"后端响应异常 ({type(exc).__name__})"},
        )
    finally:
        cancel.cancel()
        await asyncio.gather(cancel, return_exceptions=True)


if __name__ == "__main__":
    project, data, aid, key = sys.argv[1:]
    with closing(Sessions(Paths(Path(project), Path(data)))) as store:
        asyncio.run(execute(store, aid, key))
