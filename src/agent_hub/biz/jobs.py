"""Turn dispatch and waiting, shared by the MCP tools and CLI."""

from __future__ import annotations

import asyncio
import subprocess
import sys
import threading

from ..logic.common import HubError
from ..logic.common import Object as Record
from ..logic.sessions import Sessions


def start(
    store: Sessions, agent_id: str, prompt: str, action: str, *, source: str | None = None
) -> str:
    # Only IDs and server options travel via argv. Prompts stay in the private database.
    with store.write():
        key = store.reserve(agent_id, prompt, action, source=source)
        try:
            child = subprocess.Popen(
                [
                    sys.executable,
                    "-I",
                    "-m",
                    "agent_hub.biz.worker",
                    str(store.paths.project),
                    str(store.paths.data),
                    agent_id,
                    key,
                ],
                cwd=store.paths.directory,
                start_new_session=True,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError as exc:
            raise HubError("WORKER_START_FAILED", "Could not launch the worker.") from exc
        store.db.execute("UPDATE turns SET pid=? WHERE turn_id=?", (child.pid, key))
    threading.Thread(target=child.wait, daemon=True).start()
    return key


def pending(store: Sessions, agent_id: str, turn_id: str, source: str | None = None):
    return {"agent_id": agent_id, "turn_id": turn_id, "status": "running", "source": source}


async def wait_for(store: Sessions, agent_id: str, turn_id: str, timeout: float) -> Record:
    # Wait timeout is deliberately independent of execution timeout.
    deadline = asyncio.get_running_loop().time() + timeout
    delay = 0.05
    while True:
        store.recover()
        result = store.turn(agent_id, turn_id)
        if result["status"] != "running":
            result.pop("prompt")  # Avoid echoing a potentially large or sensitive input.
            return result
        left = deadline - asyncio.get_running_loop().time()
        if left <= 0:
            return pending(store, agent_id, turn_id, result["source"])
        await asyncio.sleep(min(delay, left))
        delay = min(delay * 1.5, 0.5)
