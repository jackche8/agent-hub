"""Read-only git workspace fingerprinting for deny_write turn checks."""

from __future__ import annotations

import hashlib
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

_GIT_TIMEOUT = 15


@dataclass(frozen=True)
class Snapshot:
    head: str
    status_digest: str
    diff_digest: str
    files: dict[str, str]


def _git(project: Path, *args: str) -> subprocess.CompletedProcess[bytes] | None:
    env = {**os.environ, "GIT_OPTIONAL_LOCKS": "0"}
    try:
        return subprocess.run(
            ["git", "-C", str(project), *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=_GIT_TIMEOUT,
            env=env,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None


def _path_digest(root: Path, path: str, xy: str) -> str:
    h = hashlib.sha256()
    h.update(xy.encode("ascii", errors="replace"))
    h.update(b"\0")
    target = root / path
    try:
        if target.is_symlink():
            h.update(b"L\0")
            h.update(os.fsencode(os.readlink(target)))
        elif target.is_file():
            h.update(b"F\0")
            with target.open("rb") as fh:
                h.update(hashlib.file_digest(fh, "sha256").digest())
        elif target.is_dir():
            h.update(b"D\0")
        else:
            h.update(b"M\0")
    except OSError:
        h.update(b"E\0")
    return h.hexdigest()


def _parse_status(raw: bytes) -> dict[str, str]:
    entries: dict[str, str] = {}
    parts = raw.split(b"\0")
    i = 0
    while i < len(parts):
        item = parts[i]
        i += 1
        if len(item) < 4:
            continue
        xy = item[:2].decode("ascii", errors="replace")
        path = item[3:].decode("utf-8", errors="surrogateescape")
        entries[path] = xy
        if xy[0] in ("R", "C") or xy[1] in ("R", "C"):
            if i < len(parts) and parts[i]:
                orig = parts[i].decode("utf-8", errors="surrogateescape")
                entries.setdefault(orig, xy)
            i += 1
    return entries


def snapshot(project: Path) -> Snapshot | None:
    inside = _git(project, "rev-parse", "--is-inside-work-tree")
    if not inside or inside.returncode != 0 or inside.stdout.strip() != b"true":
        return None
    top = _git(project, "rev-parse", "--show-toplevel")
    if not top or top.returncode != 0:
        return None
    root = Path(os.fsdecode(top.stdout.strip()))

    head_res = _git(project, "rev-parse", "--verify", "HEAD")
    head = head_res.stdout.decode().strip() if head_res and head_res.returncode == 0 else ""

    status_res = _git(project, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--", ".")
    if not status_res or status_res.returncode != 0:
        return None

    diff_hash = hashlib.sha256()
    if head:
        diff_res = _git(project, "diff", "HEAD", "--binary", "--", ".")
        if not diff_res or diff_res.returncode != 0:
            return None
        diff_hash.update(diff_res.stdout)
    else:
        for extra in (("--cached",), ()):
            diff_res = _git(project, "diff", *extra, "--binary", "--", ".")
            if not diff_res or diff_res.returncode != 0:
                return None
            diff_hash.update(diff_res.stdout)
            diff_hash.update(b"\0")

    status_map = _parse_status(status_res.stdout)
    files = {path: _path_digest(root, path, xy) for path, xy in status_map.items()}
    return Snapshot(
        head=head,
        status_digest=hashlib.sha256(status_res.stdout).hexdigest(),
        diff_digest=diff_hash.hexdigest(),
        files=files,
    )


def _committed_paths(project: Path, before_head: str, after_head: str) -> list[str]:
    if before_head == after_head:
        return []
    if before_head and after_head:
        res = _git(project, "diff", "--name-only", "-z", before_head, after_head, "--", ".")
    elif after_head:
        res = _git(
            project,
            "diff-tree",
            "--no-commit-id",
            "--name-only",
            "-r",
            "-z",
            "--root",
            after_head,
            "--",
            ".",
        )
    else:
        return []
    if not res or res.returncode != 0:
        return []
    return [p.decode("utf-8", errors="surrogateescape") for p in res.stdout.split(b"\0") if p]


def compare(project: Path, before: Snapshot | None) -> tuple[list[str] | None, str | None]:
    if before is None:
        return None, "非 Git 仓库，未检测工作区变化"
    after = snapshot(project)
    if after is None:
        return None, "无法读取 Git 状态，未检测工作区变化"
    changed = {
        path
        for path in set(before.files) | set(after.files)
        if before.files.get(path) != after.files.get(path)
    }
    if before.head != after.head:
        changed.update(_committed_paths(project, before.head, after.head))
    if not changed and (before.head, before.status_digest, before.diff_digest) != (
        after.head,
        after.status_digest,
        after.diff_digest,
    ):
        changed.add("HEAD" if before.head != after.head else "(index)")
    if not changed:
        return [], None
    names = sorted(changed)
    preview = ", ".join(names[:10])
    suffix = f" 等共 {len(names)} 项" if len(names) > 10 else ""
    return names, f"回合期间工作区有变化：{preview}{suffix}"
