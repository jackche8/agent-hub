"""Fail closed when the local operator cannot explicitly approve a change."""

import asyncio
import os
import signal
from contextlib import suppress

from .common import HubError
from .subproc import (
    await_or_shutdown,
    is_loop_shutting_down,
    release_owned_pgid,
    signal_owned_pgid,
    spawn_async,
)


async def confirm_desktop(message: str) -> bool:
    if not (os.getenv("DISPLAY") or os.getenv("WAYLAND_DISPLAY")):
        raise HubError("CONFIRM_UNAVAILABLE", "没有图形桌面，无法确认，已拒绝变更")
    try:
        proc = await spawn_async(
            "zenity",
            "--question",
            "--title=Agent Hub · 权限确认",
            "--default-cancel",
            "--no-markup",
            "--ok-label=确认",
            "--cancel-label=取消",
            "--text=" + message,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        pgid = proc.pid
        try:
            code = await await_or_shutdown(asyncio.wait_for(proc.wait(), 60))
        finally:
            if proc.returncode is None:
                signal_owned_pgid(pgid, signal.SIGKILL)
                with suppress(ProcessLookupError):
                    proc.kill()
                await proc.wait()
            signal_owned_pgid(pgid, 0)
            release_owned_pgid(pgid)
    except asyncio.CancelledError:
        if is_loop_shutting_down():
            raise HubError("SERVICE_DRAINING", "服务正在停机，已中止桌面确认") from None
        raise
    except TimeoutError as exc:
        raise HubError("CONFIRM_TIMEOUT", "桌面确认超时，已拒绝变更") from exc
    except OSError as exc:
        raise HubError("CONFIRM_UNAVAILABLE", "无法启动 zenity，已拒绝变更") from exc
    if code not in (0, 1):
        raise HubError("CONFIRM_UNAVAILABLE", "zenity 无法完成桌面确认，已拒绝变更")
    return code == 0
