"""Explicit local project registrations. This catalog never writes to a project folder."""

import asyncio
import shutil
import signal
from contextlib import suppress
from pathlib import Path
from urllib.parse import unquote, urlsplit

from .backends.rpc import register_owned_pgid, release_owned_pgid, signal_owned_pgid
from .common import HubError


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
    proc = await asyncio.create_subprocess_exec(
        binary,
        "--file-selection",
        "--directory",
        "--title=添加项目",
        f"--filename={start.parent}/",
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        start_new_session=True,
    )
    pgid = proc.pid
    register_owned_pgid(pgid)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), 120)
    finally:
        if proc.returncode is None:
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
