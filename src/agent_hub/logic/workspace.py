"""Read-only git workspace fingerprinting for deny_write turn checks."""

from __future__ import annotations

import hashlib
import os
import signal
import stat
import subprocess
import threading
import time
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

from .subproc import release_owned_pgid, signal_owned_pgid, spawn_sync

BUDGET_SEC = 10.0
MAX_HASH_BYTES = 1024 * 1024
_LS_BATCH = 200
TIMEOUT_REASON = "工作区指纹采集超时（超过 10 秒预算），未检测工作区变化"
SHUTDOWN_REASON = "服务停机中止工作区检查，未检测工作区变化"


class _BudgetExceeded(Exception):
    pass


class _ShutdownInterrupted(Exception):
    pass


class _GitUnavailable(Exception):
    pass


class _RepoCorrupt(Exception):
    pass


@dataclass(frozen=True)
class Snapshot:
    head: str
    status_digest: str
    files: dict[bytes, str]


@dataclass(frozen=True)
class Probe:
    snapshot: Snapshot | None = None
    reason: str | None = None


def _safe_name(raw: bytes) -> str:
    return raw.decode("utf-8", errors="backslashreplace")


def _remaining(deadline: float, stop_event: threading.Event | None = None) -> float:
    if stop_event is not None and stop_event.is_set():
        raise _ShutdownInterrupted()
    left = deadline - time.monotonic()
    if left <= 0:
        raise _BudgetExceeded()
    return left


def _git(
    project: Path,
    deadline: float,
    *args: str,
    stop_event: threading.Event | None = None,
) -> subprocess.CompletedProcess[bytes]:
    env = {**os.environ, "GIT_OPTIONAL_LOCKS": "0", "LC_ALL": "C"}
    timeout = _remaining(deadline, stop_event)
    try:
        proc = spawn_sync(
            ["git", "-C", str(project), *args],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )
    except OSError as exc:
        raise _GitUnavailable() from exc
    pgid = proc.pid
    try:
        if stop_event is not None and stop_event.is_set():
            signal_owned_pgid(pgid, signal.SIGKILL)
            with suppress(OSError):
                proc.kill()
            with suppress(OSError):
                proc.wait(timeout=1.0)
            raise _ShutdownInterrupted()
        stdout, stderr = proc.communicate(timeout=timeout)
        if stop_event is not None and stop_event.is_set() and proc.returncode != 0:
            raise _ShutdownInterrupted()
        return subprocess.CompletedProcess(proc.args, proc.returncode, stdout, stderr)
    except subprocess.TimeoutExpired as exc:
        signal_owned_pgid(pgid, signal.SIGKILL)
        with suppress(OSError):
            proc.kill()
        with suppress(OSError):
            proc.wait(timeout=1.0)
        if stop_event is not None and stop_event.is_set():
            raise _ShutdownInterrupted() from exc
        raise _BudgetExceeded() from exc
    finally:
        if proc.poll() is None:
            signal_owned_pgid(pgid, signal.SIGKILL)
            with suppress(OSError):
                proc.kill()
            with suppress(OSError):
                proc.wait(timeout=1.0)
        for pipe in (proc.stdout, proc.stderr):
            if pipe is not None:
                with suppress(OSError):
                    pipe.close()
        signal_owned_pgid(pgid, 0)
        release_owned_pgid(pgid)


def _parse_status(raw: bytes) -> dict[bytes, bytes]:
    entries: dict[bytes, bytes] = {}
    parts = raw.split(b"\0")
    i = 0
    while i < len(parts):
        item = parts[i]
        i += 1
        if len(item) < 4:
            continue
        xy = item[:2]
        path = item[3:]
        entries[path] = xy
        if xy[0:1] in (b"R", b"C") or xy[1:2] in (b"R", b"C"):
            if i < len(parts) and parts[i]:
                entries.setdefault(parts[i], xy)
            i += 1
    return entries


def _index_fingerprints(
    root: Path,
    paths: list[bytes],
    deadline: float,
    stop_event: threading.Event | None = None,
) -> dict[bytes, list[bytes]]:
    result: dict[bytes, list[bytes]] = {}
    for start in range(0, len(paths), _LS_BATCH):
        batch = [os.fsdecode(p) for p in paths[start : start + _LS_BATCH]]
        res = _git(
            root,
            deadline,
            "--literal-pathspecs",
            "ls-files",
            "-s",
            "-z",
            "--",
            *batch,
            stop_event=stop_event,
        )
        if res.returncode != 0:
            raise _RepoCorrupt()
        for rec in res.stdout.split(b"\0"):
            if not rec or b"\t" not in rec:
                continue
            meta, path = rec.split(b"\t", 1)
            result.setdefault(path, []).append(meta)
    return result


def _path_digest(
    root: Path,
    raw_path: bytes,
    xy: bytes,
    index_meta: list[bytes],
    deadline: float,
    max_hash_bytes: int,
    stop_event: threading.Event | None = None,
) -> str:
    _remaining(deadline, stop_event)
    h = hashlib.sha256()
    h.update(xy)
    h.update(b"\0")
    for entry in sorted(index_meta):
        h.update(entry)
        h.update(b"\0")
    target = root / os.fsdecode(raw_path)
    try:
        st = os.lstat(target)
    except FileNotFoundError:
        h.update(b"M\0")
        return h.hexdigest()
    except OSError:
        h.update(b"E\0")
        return h.hexdigest()

    if stat.S_ISLNK(st.st_mode):
        h.update(b"L\0")
        try:
            h.update(os.fsencode(os.readlink(target)))
        except OSError:
            h.update(b"E\0")
    elif stat.S_ISREG(st.st_mode):
        if st.st_size > max_hash_bytes:
            h.update(f"BIG\0{st.st_size}\0{st.st_mtime_ns}".encode("ascii"))
        else:
            h.update(b"F\0")
            try:
                with target.open("rb") as fh:
                    h.update(hashlib.file_digest(fh, "sha256").digest())
            except OSError:
                h.update(b"E\0")
    elif stat.S_ISDIR(st.st_mode):
        h.update(b"D\0")
    else:
        h.update(b"O\0")
    return h.hexdigest()


def _run_with_budget(
    budget: float,
    func,
    *args,
    fallback,
    stop_event: threading.Event | None = None,
    shutdown_fallback=None,
):
    if stop_event is not None and stop_event.is_set():
        return shutdown_fallback if shutdown_fallback is not None else fallback
    if budget <= 0:
        return fallback
    done = threading.Event()
    box: list = []

    def runner():
        try:
            box.append(func(*args))
        except Exception:
            box.append(None)
        finally:
            done.set()

    threading.Thread(target=runner, daemon=True).start()
    if not done.wait(timeout=budget):
        if stop_event is not None and stop_event.is_set() and shutdown_fallback is not None:
            return shutdown_fallback
        return fallback
    return box[0]


def _snapshot_sync(
    project: Path,
    deadline: float,
    max_hash_bytes: int,
    stop_event: threading.Event | None = None,
) -> Probe:
    try:
        inside = _git(
            project, deadline, "rev-parse", "--is-inside-work-tree", stop_event=stop_event
        )
        if inside.returncode != 0:
            if b"not a git repository" in inside.stderr.lower():
                return Probe(reason="非 Git 仓库，未检测工作区变化")
            return Probe(reason="Git 仓库损坏或状态异常，未检测工作区变化")
        if inside.stdout.strip() != b"true":
            return Probe(reason="非 Git 仓库，未检测工作区变化")

        top = _git(project, deadline, "rev-parse", "--show-toplevel", stop_event=stop_event)
        if top.returncode != 0:
            return Probe(reason="Git 仓库损坏或状态异常，未检测工作区变化")
        root = Path(os.fsdecode(top.stdout.strip()))

        head_res = _git(project, deadline, "rev-parse", "--verify", "HEAD", stop_event=stop_event)
        if head_res.returncode == 0:
            head = head_res.stdout.decode("ascii", errors="replace").strip()
        elif b"needed a single revision" in head_res.stderr.lower():
            head = ""
        else:
            return Probe(reason="Git 仓库损坏或状态异常，未检测工作区变化")

        status_res = _git(
            project,
            deadline,
            "status",
            "--porcelain=v1",
            "-z",
            "--untracked-files=all",
            "--",
            ".",
            stop_event=stop_event,
        )
        if status_res.returncode != 0:
            return Probe(reason="Git 仓库损坏或状态异常，未检测工作区变化")

        status_map = _parse_status(status_res.stdout)
        index_map = (
            _index_fingerprints(root, list(status_map), deadline, stop_event) if status_map else {}
        )
        files = {
            path: _path_digest(
                root, path, xy, index_map.get(path, []), deadline, max_hash_bytes, stop_event
            )
            for path, xy in status_map.items()
        }
        return Probe(
            snapshot=Snapshot(
                head=head,
                status_digest=hashlib.sha256(status_res.stdout).hexdigest(),
                files=files,
            )
        )
    except _ShutdownInterrupted:
        return Probe(reason=SHUTDOWN_REASON)
    except _BudgetExceeded:
        return Probe(reason=TIMEOUT_REASON)
    except _GitUnavailable:
        return Probe(reason="git 不可用，未检测工作区变化")
    except _RepoCorrupt:
        return Probe(reason="Git 仓库损坏或状态异常，未检测工作区变化")
    except Exception:
        return Probe(reason="工作区检测异常，未检测工作区变化")


def snapshot(
    project: Path,
    *,
    budget: float = BUDGET_SEC,
    max_hash_bytes: int = MAX_HASH_BYTES,
    stop_event: threading.Event | None = None,
) -> Probe:
    deadline = time.monotonic() + budget
    result = _run_with_budget(
        budget,
        _snapshot_sync,
        project,
        deadline,
        max_hash_bytes,
        stop_event,
        fallback=Probe(reason=TIMEOUT_REASON),
        stop_event=stop_event,
        shutdown_fallback=Probe(reason=SHUTDOWN_REASON),
    )
    return result if isinstance(result, Probe) else Probe(reason="工作区检测异常，未检测工作区变化")


def _committed_paths(
    project: Path,
    before_head: str,
    after_head: str,
    deadline: float,
    stop_event: threading.Event | None = None,
) -> list[bytes]:
    if before_head == after_head:
        return []
    if before_head and after_head:
        res = _git(
            project,
            deadline,
            "diff",
            "--name-only",
            "-z",
            before_head,
            after_head,
            "--",
            ".",
            stop_event=stop_event,
        )
    elif after_head:
        res = _git(
            project,
            deadline,
            "diff-tree",
            "--no-commit-id",
            "--name-only",
            "-r",
            "-z",
            "--root",
            after_head,
            "--",
            ".",
            stop_event=stop_event,
        )
    else:
        return []
    if res.returncode != 0:
        raise _RepoCorrupt()
    return [p for p in res.stdout.split(b"\0") if p]


def _compare_sync(
    project: Path,
    before: Probe,
    deadline: float,
    max_hash_bytes: int,
    stop_event: threading.Event | None = None,
) -> tuple[list[str] | None, str | None]:
    try:
        after_probe = _snapshot_sync(project, deadline, max_hash_bytes, stop_event)
        if after_probe.snapshot is None:
            return None, after_probe.reason or "无法读取 Git 状态，未检测工作区变化"
        b, a = before.snapshot, after_probe.snapshot
        assert b is not None
        changed_raw = {
            path for path in set(b.files) | set(a.files) if b.files.get(path) != a.files.get(path)
        }
        if b.head != a.head:
            changed_raw.update(_committed_paths(project, b.head, a.head, deadline, stop_event))
        if not changed_raw and (b.head, b.status_digest) != (a.head, a.status_digest):
            changed_raw.add(b"HEAD" if b.head != a.head else b"(index)")
        if not changed_raw:
            return [], None
        names = sorted({_safe_name(p) for p in changed_raw})
        preview = ", ".join(names[:10])
        suffix = f" 等共 {len(names)} 项" if len(names) > 10 else ""
        return names, f"回合期间工作区有变化：{preview}{suffix}"
    except _ShutdownInterrupted:
        return None, SHUTDOWN_REASON
    except _BudgetExceeded:
        return None, TIMEOUT_REASON
    except _GitUnavailable:
        return None, "git 不可用，未检测工作区变化"
    except _RepoCorrupt:
        return None, "Git 仓库损坏或状态异常，未检测工作区变化"
    except Exception:
        return None, "工作区检测异常，未检测工作区变化"


def compare(
    project: Path,
    before: Probe | None,
    *,
    budget: float = BUDGET_SEC,
    max_hash_bytes: int = MAX_HASH_BYTES,
    stop_event: threading.Event | None = None,
) -> tuple[list[str] | None, str | None]:
    if before is None or before.snapshot is None:
        return None, (before.reason if before and before.reason else "未检测工作区变化")
    deadline = time.monotonic() + budget
    result = _run_with_budget(
        budget,
        _compare_sync,
        project,
        before,
        deadline,
        max_hash_bytes,
        stop_event,
        fallback=(None, TIMEOUT_REASON),
        stop_event=stop_event,
        shutdown_fallback=(None, SHUTDOWN_REASON),
    )
    return result if result is not None else (None, "工作区检测异常，未检测工作区变化")
