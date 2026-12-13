"""Explicit local project registrations. This catalog never writes to a project folder."""

import asyncio
import shutil
import signal
from contextlib import suppress
from pathlib import Path
from urllib.parse import unquote, urlsplit

from .common import HubError
from .subproc import (
    await_or_shutdown,
    close_process_pipes,
    is_loop_shutting_down,
    release_owned_pgid,
    signal_owned_pgid,
    spawn_async,
)


def directory(raw: str) -> Path:
    if not isinstance(raw, str) or not raw or "\0" in raw:
        raise HubError("PROJECT_PATH", "需要本机目录的绝对路径")
    if raw.startswith("file:"):
        uri = urlsplit(raw)
        if uri.netloc not in ("", "localhost") or uri.query or uri.fragment:
            raise HubError("PROJECT_PATH", "只支持本机目录")
        raw = unquote(uri.path)
    path = Path(raw).expanduser()
    if not path.is_absolute() or not path.is_dir():
        raise HubError("PROJECT_PATH", "目录不存在或不是绝对路径，请选择本机已有的文件夹")
    return path.resolve()


async def choose_directory(start: Path) -> str:
    """Use the desktop picker when a browser withholds the native path."""
    binary = shutil.which("zenity")
    if not binary:
        raise HubError("PICKER", "本机没有可用的目录选择器，请直接填写绝对路径")
    proc = await spawn_async(
        binary,
        "--file-selection",
        "--directory",
        "--title=添加项目",
        f"--filename={start.parent}/",
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    pgid = proc.pid
    try:
        out, _ = await await_or_shutdown(asyncio.wait_for(proc.communicate(), 120))
    except asyncio.CancelledError:
        if is_loop_shutting_down():
            raise HubError("SERVICE_DRAINING", "服务正在停机，已中止目录选择") from None
        raise
    finally:
        if proc.returncode is None:
            close_process_pipes(proc)
            signal_owned_pgid(pgid, signal.SIGKILL)
            with suppress(ProcessLookupError):
                proc.kill()
            await proc.wait()
        signal_owned_pgid(pgid, 0)
        release_owned_pgid(pgid)
    if proc.returncode == 1:
        return ""
    if proc.returncode:
        raise HubError("PICKER", "无法打开本机目录选择器，请填写绝对路径")
    return str(directory(out.decode().rstrip("\n")))
