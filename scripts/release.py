"""Install a committed revision into the production venv (.venv).

Production (.venv, systemd agent-hub.service, and MCP thin-shell bridges) runs a
fixed, non-editable copy of one commit. Development and tests use the editable
.venv-dev, so edits in src/ never reach running agents until released.

    .venv-dev/bin/python scripts/release.py --dry-run              # preview plan only
    .venv-dev/bin/python scripts/release.py --restart              # L2 drain -> install -> restart
    .venv-dev/bin/python scripts/release.py <commit> --restart     # install / roll back a commit
    .venv-dev/bin/python scripts/release.py --migrate-l1 --restart # one-time L1 -> L2 maintenance window
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, TextIO

ROOT = Path(__file__).resolve().parents[1]
PROD = ROOT / ".venv"
DEFAULT_DATA_DIR = Path.home() / ".local/state/agent-hub"
DEFAULT_PORT = 4320
DEFAULT_SERVICE = "agent-hub.service"
DEFAULT_WAIT_TIMEOUT = 600.0
SIGTERM_GRACE_SEC = 5.0
RECHECK_TIMEOUT_SEC = 3.0
HEALTH_WAIT_SEC = 15.0
POLL_INTERVAL_SEC = 0.5


class ReleaseError(RuntimeError):
    """Expected release precondition or safety gate failure."""


@dataclass(frozen=True)
class ProcInfo:
    pid: int
    ppid: int
    pgid: int
    starttime: int
    state: str
    cmdline: tuple[str, ...]


@dataclass
class ReleaseEnv:
    root: Path = ROOT
    prod_venv: Path = PROD
    data_dir: Path = DEFAULT_DATA_DIR
    port: int = DEFAULT_PORT
    service: str = DEFAULT_SERVICE
    proc_root: Path = Path("/proc")
    http_request: (
        Callable[[str, str, dict[str, str] | None, float], tuple[int, dict[str, Any] | None]] | None
    ) = None
    run_cmd: Callable[[list[str]], subprocess.CompletedProcess[str]] | None = None
    install_fn: Callable[[str, Path, Path], str] | None = None
    kill_pid: Callable[[int, int], None] = os.kill
    kill_pgid: Callable[[int, int], None] = os.killpg
    clock: Callable[[], float] = time.monotonic
    sleep: Callable[[float], None] = time.sleep
    out: TextIO = sys.stdout
    err: TextIO = sys.stderr
    sigterm_grace_sec: float = SIGTERM_GRACE_SEC
    recheck_timeout_sec: float = RECHECK_TIMEOUT_SEC
    health_wait_sec: float = HEALTH_WAIT_SEC
    poll_interval_sec: float = POLL_INTERVAL_SEC

    def cmd(self, argv: list[str]) -> subprocess.CompletedProcess[str]:
        if self.run_cmd is not None:
            return self.run_cmd(argv)
        return subprocess.run(argv, capture_output=True, text=True)

    def request(
        self,
        method: str,
        path: str,
        *,
        headers: dict[str, str] | None = None,
        timeout: float = 2.0,
    ) -> tuple[int, dict[str, Any] | None]:
        url = f"http://127.0.0.1:{self.port}{path}"
        if self.http_request is not None:
            return self.http_request(method, url, headers, timeout)
        return _default_http_request(method, url, headers, timeout)

    def git(self, *args: str) -> str:
        res = self.cmd(["git", "-C", str(self.root), *args])
        if res.returncode != 0:
            detail = (res.stderr or res.stdout or "").strip()
            raise ReleaseError(f"git {' '.join(args)} 失败：{detail}")
        return res.stdout.strip()


def _default_http_request(
    method: str,
    url: str,
    headers: dict[str, str] | None,
    timeout: float,
) -> tuple[int, dict[str, Any] | None]:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(url, method=method, headers=headers or {})
    if method == "POST":
        req.data = b"{}"
        req.add_header("Content-Type", "application/json")
    try:
        with opener.open(req, timeout=timeout) as resp:
            status = int(resp.status)
            raw = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        status = int(exc.code)
        raw = exc.read().decode("utf-8", errors="replace")
    try:
        parsed = json.loads(raw) if raw.strip() else None
    except ValueError:
        parsed = None
    return status, parsed if isinstance(parsed, dict) else None


def _is_conn_refused(exc: BaseException) -> bool:
    if isinstance(exc, ConnectionRefusedError):
        return True
    if isinstance(exc, urllib.error.URLError):
        return isinstance(exc.reason, ConnectionRefusedError) or (
            isinstance(exc.reason, OSError) and exc.reason.errno == 111
        )
    return isinstance(exc, OSError) and getattr(exc, "errno", None) == 111


def _resolve_path_safe(raw: str) -> Path | None:
    if not raw:
        return None
    try:
        return Path(raw).resolve()
    except (OSError, ValueError):
        return None


def _path_in_venv(arg: str, venv_resolved: Path) -> bool:
    if not arg:
        return False
    p = Path(arg)
    if not p.is_absolute():
        return False
    # Resolve parent dirs (handles `..` and symlinked parents) without dereferencing
    # `.venv/bin/python`'s symlink to the system/uv base interpreter.
    try:
        candidate = p.parent.resolve() / p.name
    except (OSError, ValueError):
        return False
    return candidate.is_relative_to(venv_resolved)


def read_proc(proc_root: Path, pid: int) -> ProcInfo | None:
    """Read (ppid, pgid, starttime, state, cmdline) from /proc/<pid> safely."""
    pdir = proc_root / str(pid)
    try:
        stat_raw = (pdir / "stat").read_text(encoding="utf-8", errors="replace")
        cmd_raw = (pdir / "cmdline").read_bytes()
    except OSError:
        return None
    rparen = stat_raw.rfind(")")
    if rparen < 0:
        return None
    fields = stat_raw[rparen + 1 :].split()
    if len(fields) < 20:
        return None
    try:
        state = fields[0]
        ppid = int(fields[1])
        pgid = int(fields[2])
        starttime = int(fields[19])
    except ValueError:
        return None
    parts = cmd_raw.split(b"\x00")
    if parts and parts[-1] == b"":
        parts = parts[:-1]
    cmdline = tuple(p.decode("utf-8", errors="replace") for p in parts)
    return ProcInfo(
        pid=pid,
        ppid=ppid,
        pgid=pgid,
        starttime=starttime,
        state=state,
        cmdline=cmdline,
    )


def scan_all_procs(proc_root: Path) -> dict[int, ProcInfo]:
    """Snapshot all live (non-zombie) numeric /proc/<pid> entries."""
    procs: dict[int, ProcInfo] = {}
    try:
        entries = list(proc_root.iterdir())
    except OSError:
        return procs
    for entry in entries:
        if not entry.name.isdigit():
            continue
        info = read_proc(proc_root, int(entry.name))
        if info is not None and info.state != "Z":
            procs[info.pid] = info
    return procs


def is_legacy_worker(cmdline: tuple[str, ...], data_dir: Path) -> bool:
    """Match `-m agent_hub.biz.worker <project> <data_dir> ...` scoped strictly to data_dir."""
    target = _resolve_path_safe(str(data_dir))
    if target is None:
        return False
    for idx, token in enumerate(cmdline):
        if token == "-m" and idx + 1 < len(cmdline) and cmdline[idx + 1] == "agent_hub.biz.worker":
            if idx + 3 < len(cmdline):
                found = _resolve_path_safe(cmdline[idx + 3])
                if found is not None and found == target:
                    return True
    return False


def fingerprint_matches(expected: ProcInfo, current: ProcInfo | None) -> bool:
    """Strict (pid, starttime, cmdline) identity check preventing PID-reuse collateral kills."""
    if current is None or current.state == "Z":
        return False
    return (
        current.pid == expected.pid
        and current.starttime == expected.starttime
        and current.cmdline == expected.cmdline
    )


def discover_worker_tree(
    proc_root: Path, data_dir: Path
) -> tuple[list[int], dict[int, ProcInfo], set[int]]:
    """Find legacy workers for data_dir, recursively collect ALL descendants and owned PGIDs.

    Because both L1 worker (jobs.py) and Rpc (rpc.py) spawn children with start_new_session=True,
    CLI descendants lead their own process groups outside the worker's group (R5-1).
    We therefore traverse /proc/*/stat ppid->children recursively AND gather owned PGIDs
    whose leader is itself confirmed in `tracked`.
    """
    all_procs = scan_all_procs(proc_root)
    roots = sorted(
        pid for pid, info in all_procs.items() if is_legacy_worker(info.cmdline, data_dir)
    )
    if not roots:
        return [], {}, set()

    children_by_ppid: dict[int, list[int]] = {}
    members_by_pgid: dict[int, list[int]] = {}
    for pid, info in all_procs.items():
        children_by_ppid.setdefault(info.ppid, []).append(pid)
        members_by_pgid.setdefault(info.pgid, []).append(pid)

    tracked: dict[int, ProcInfo] = {}
    queue: deque[int] = deque(roots)
    while queue:
        pid = queue.popleft()
        if pid in tracked:
            continue
        info = all_procs.get(pid)
        if info is None:
            continue
        tracked[pid] = info
        for child_pid in children_by_ppid.get(pid, ()):
            if child_pid not in tracked:
                queue.append(child_pid)
        # If this tracked process leads its own process group, also include any group member
        # (catches reparented descendants still residing in this owned PGID).
        if info.pgid == pid:
            for member_pid in members_by_pgid.get(pid, ()):
                if member_pid not in tracked:
                    queue.append(member_pid)

    owned_pgids = {info.pgid for info in tracked.values() if info.pgid in tracked}
    return roots, tracked, owned_pgids


def _expand_tracked_tree(
    proc_root: Path,
    data_dir: Path,
    tracked: dict[int, ProcInfo],
    owned_pgids: set[int],
) -> list[int]:
    """Absorb any newly forked descendants of still-matched tracked PIDs or new legacy workers."""
    all_procs = scan_all_procs(proc_root)
    children_by_ppid: dict[int, list[int]] = {}
    members_by_pgid: dict[int, list[int]] = {}
    for pid, info in all_procs.items():
        children_by_ppid.setdefault(info.ppid, []).append(pid)
        members_by_pgid.setdefault(info.pgid, []).append(pid)

    seeds: list[int] = []
    for pid, exp in list(tracked.items()):
        cur = all_procs.get(pid)
        if fingerprint_matches(exp, cur):
            seeds.append(pid)
    for pid, info in all_procs.items():
        if pid not in tracked and is_legacy_worker(info.cmdline, data_dir):
            seeds.append(pid)

    newly_added: list[int] = []
    queue: deque[int] = deque(seeds)
    visited: set[int] = set()
    while queue:
        pid = queue.popleft()
        if pid in visited:
            continue
        visited.add(pid)
        info = all_procs.get(pid)
        if info is None:
            continue
        if pid not in tracked:
            tracked[pid] = info
            newly_added.append(pid)
        for child_pid in children_by_ppid.get(pid, ()):
            if child_pid not in visited:
                queue.append(child_pid)
        if info.pgid == pid and pid in tracked:
            owned_pgids.add(pid)
            for member_pid in members_by_pgid.get(pid, ()):
                if member_pid not in visited:
                    queue.append(member_pid)
    return newly_added


def _signal_verified_targets(
    env: ReleaseEnv,
    tracked: dict[int, ProcInfo],
    owned_pgids: set[int],
    sig: int,
    *,
    only_pids: set[int] | None = None,
) -> None:
    """Re-verify (pid, starttime, cmdline) immediately before every killpg/kill call."""
    target_pgids = (
        sorted(p for p in owned_pgids if p in only_pids)
        if only_pids is not None
        else sorted(owned_pgids)
    )
    for pgid in target_pgids:
        expected = tracked.get(pgid)
        if expected is None:
            continue
        current = read_proc(env.proc_root, pgid)
        if not fingerprint_matches(expected, current):
            continue
        try:
            env.kill_pgid(pgid, sig)
        except ProcessLookupError:
            pass

    target_pids = sorted(only_pids) if only_pids is not None else sorted(tracked)
    for pid in target_pids:
        expected = tracked.get(pid)
        if expected is None:
            continue
        current = read_proc(env.proc_root, pid)
        if not fingerprint_matches(expected, current):
            continue
        try:
            env.kill_pid(pid, sig)
        except ProcessLookupError:
            pass


def _alive_tracked_pids(proc_root: Path, tracked: dict[int, ProcInfo]) -> list[int]:
    return sorted(
        pid
        for pid, expected in tracked.items()
        if fingerprint_matches(expected, read_proc(proc_root, pid))
    )


def verify_port_ownership(env: ReleaseEnv) -> tuple[int, tuple[str, ...]]:
    """R3-6: Verify port listener belongs exclusively to systemd service MainPID in prod_venv."""
    active_res = env.cmd(["systemctl", "--user", "is-active", env.service])
    if active_res.returncode != 0 or active_res.stdout.strip() != "active":
        detail = (active_res.stdout or active_res.stderr or "").strip()
        raise ReleaseError(
            f"{env.service} 未处于 active 状态（{detail or 'inactive'}），拒绝迁移。"
        )

    pid_res = env.cmd(["systemctl", "--user", "show", "-p", "MainPID", "--value", env.service])
    if pid_res.returncode != 0:
        raise ReleaseError(f"无法读取 {env.service} 的 MainPID：{pid_res.stderr.strip()}")
    try:
        main_pid = int(pid_res.stdout.strip())
    except ValueError as exc:
        raise ReleaseError(f"非法的 MainPID 输出：{pid_res.stdout.strip()!r}") from exc
    if main_pid <= 0:
        raise ReleaseError(f"{env.service} 的 MainPID={main_pid} 无效，拒绝迁移。")

    proc_info = read_proc(env.proc_root, main_pid)
    if proc_info is None or proc_info.state == "Z":
        raise ReleaseError(f"无法读取 MainPID={main_pid} 的 /proc 信息，拒绝迁移。")

    venv_resolved = env.prod_venv.resolve()
    in_prod_venv = any(_path_in_venv(arg, venv_resolved) for arg in proc_info.cmdline[:2])
    has_hub = any("agent-hub" in arg or "agent_hub" in arg for arg in proc_info.cmdline)
    has_serve = "serve" in proc_info.cmdline
    if not (in_prod_venv and has_hub and has_serve):
        raise ReleaseError(
            f"MainPID={main_pid} 的命令行不属于生产 venv ({venv_resolved}) 的 agent-hub serve："
            f"{list(proc_info.cmdline)}"
        )

    ss_res = env.cmd(["ss", "-ltnp", f"sport = :{env.port}"])
    if ss_res.returncode != 0:
        raise ReleaseError(f"ss 检查端口 {env.port} 失败：{ss_res.stderr.strip()}")

    listening_pids: set[int] = set()
    for line in ss_res.stdout.splitlines():
        if not line.lstrip().startswith("LISTEN"):
            continue
        for match in re.finditer(r"\bpid=(\d+)\b", line):
            listening_pids.add(int(match.group(1)))

    if not listening_pids:
        raise ReleaseError(f"端口 {env.port} 当前无 LISTEN 进程（或缺少 pid 信息），拒绝迁移。")
    if listening_pids != {main_pid}:
        raise ReleaseError(
            f"端口 {env.port} 监听 PID={sorted(listening_pids)} 与 {env.service} "
            f"MainPID={main_pid} 不一致，拒绝迁移。"
        )
    return main_pid, proc_info.cmdline


def _default_install_package(commit: str, root: Path, prod_venv: Path) -> str:
    uv = shutil.which("uv")
    py = prod_venv / "bin/python"
    if not py.exists():
        raise ReleaseError(f"生产环境 Python 不存在：{py}")
    with tempfile.TemporaryDirectory(prefix="agent-hub-release.") as tmp:
        archive = subprocess.run(
            ["git", "-C", str(root), "archive", "--format=tar", commit],
            check=True,
            capture_output=True,
        ).stdout
        subprocess.run(["tar", "-x", "-C", tmp], input=archive, check=True)
        cmd = (
            [
                uv,
                "pip",
                "install",
                "-q",
                "--python",
                str(py),
                "--reinstall-package",
                "agent-hub",
                tmp,
            ]
            if uv
            else [
                str(py),
                "-m",
                "pip",
                "install",
                "-q",
                "--force-reinstall",
                "--no-deps",
                tmp,
            ]
        )
        subprocess.run(cmd, check=True)
    where = subprocess.run(
        [str(py), "-I", "-c", "import agent_hub; print(agent_hub.__file__)"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    if str(root / "src") in where:
        raise ReleaseError(f"发布失败：生产环境仍指向源码目录 {where}")
    stamp = prod_venv / "agent-hub-release"
    stamp.write_text(
        f"{commit}\n{datetime.now().isoformat(timespec='seconds')}\n", encoding="utf-8"
    )
    return where


def _install_commit(env: ReleaseEnv, commit: str) -> str:
    if env.install_fn is not None:
        return env.install_fn(commit, env.root, env.prod_venv)
    return _default_install_package(commit, env.root, env.prod_venv)


def _read_service_token(data_dir: Path) -> str | None:
    token_path = data_dir / "service.token"
    try:
        token = token_path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return token or None


def _is_l2_health(payload: dict[str, Any] | None) -> bool:
    return (
        isinstance(payload, dict)
        and payload.get("status") == "ok"
        and "active_ops" in payload
        and "pending_finishes" in payload
    )


def _restart_and_verify_health(env: ReleaseEnv) -> dict[str, Any]:
    res = env.cmd(["systemctl", "--user", "restart", env.service])
    if res.returncode != 0:
        detail = (res.stderr or res.stdout or "").strip()
        raise ReleaseError(f"重启 {env.service} 失败：{detail}")

    deadline = env.clock() + env.health_wait_sec
    last_detail = "无响应"
    while True:
        try:
            status, payload = env.request("GET", "/api/health", timeout=2.0)
            if status == 200 and _is_l2_health(payload):
                assert payload is not None
                if payload.get("draining"):
                    token = _read_service_token(env.data_dir)
                    if token:
                        env.request(
                            "POST", "/internal/admin/resume", headers={"X-Agent-Token": token}
                        )
                        status, payload = env.request("GET", "/api/health", timeout=2.0)
                if status == 200 and _is_l2_health(payload) and not payload.get("draining"):
                    return payload
                last_detail = f"HTTP {status} payload={payload}"
            else:
                last_detail = f"HTTP {status} payload={payload}"
        except Exception as exc:
            last_detail = f"{type(exc).__name__}: {exc}"
        if env.clock() >= deadline:
            raise ReleaseError(f"重启后等待 /api/health 就绪超时：{last_detail}")
        env.sleep(min(env.poll_interval_sec, max(0.0, deadline - env.clock())))


def _format_tree_lines(
    roots: list[int], tracked: dict[int, ProcInfo], owned_pgids: set[int]
) -> list[str]:
    lines = [
        f"  归属旧 worker 根进程 ({len(roots)}): {roots}",
        f"  独立归属进程组 owned_pgids ({len(owned_pgids)}): {sorted(owned_pgids)}",
        f"  全树跟踪进程 ({len(tracked)}):",
    ]
    for pid in sorted(tracked):
        p = tracked[pid]
        cmd_preview = " ".join(p.cmdline)
        lines.append(
            f"    pid={p.pid} ppid={p.ppid} pgid={p.pgid} starttime={p.starttime} cmd={cmd_preview}"
        )
    return lines


def _converge_legacy_workers(
    env: ReleaseEnv,
    *,
    force: bool,
    wait_timeout: float,
) -> None:
    roots, tracked, owned_pgids = discover_worker_tree(env.proc_root, env.data_dir)
    if not roots and not tracked:
        print("未发现存量旧 worker 进程。", file=env.out)
        return

    if not force:
        # Step 3A: default wait for all legacy workers & descendants to exit cleanly.
        deadline = env.clock() + wait_timeout
        last_report = -10.0
        while True:
            _expand_tracked_tree(env.proc_root, env.data_dir, tracked, owned_pgids)
            alive = _alive_tracked_pids(env.proc_root, tracked)
            if not alive:
                print("存量旧 worker 及后代已全部退出。", file=env.out)
                return
            now_t = env.clock()
            if now_t >= deadline:
                raise ReleaseError(
                    f"等待旧 worker 退出超时（仍有 {len(alive)} 个存活：{alive}）；"
                    "请等回合结束后重试，或加 --force 执行步骤 3B 强制收敛。"
                )
            if now_t - last_report >= 5.0:
                print(
                    f"等待旧 worker 退出（剩余 {len(alive)} 个进程）：{alive}",
                    file=env.out,
                )
                last_report = now_t
            env.sleep(min(env.poll_interval_sec, max(0.0, deadline - now_t)))

    # Step 3B: force convergence across ALL independent owned process groups + recursive tree.
    print(
        f"开始步骤 3B 强制收敛：roots={roots}, tracked={sorted(tracked)}, owned_pgids={sorted(owned_pgids)}",
        file=env.out,
    )
    _signal_verified_targets(env, tracked, owned_pgids, signal.SIGTERM)

    grace_deadline = env.clock() + env.sigterm_grace_sec
    while True:
        newly_added = _expand_tracked_tree(env.proc_root, env.data_dir, tracked, owned_pgids)
        if newly_added:
            _signal_verified_targets(
                env, tracked, owned_pgids, signal.SIGTERM, only_pids=set(newly_added)
            )
        alive = _alive_tracked_pids(env.proc_root, tracked)
        if not alive:
            break
        now_t = env.clock()
        if now_t >= grace_deadline:
            break
        env.sleep(min(0.1, max(0.0, grace_deadline - now_t)))

    _expand_tracked_tree(env.proc_root, env.data_dir, tracked, owned_pgids)
    still_alive = _alive_tracked_pids(env.proc_root, tracked)
    if still_alive:
        print(
            f"SIGTERM 宽限到期仍有存活进程 {still_alive}，执行 SIGKILL 强杀。",
            file=env.err,
        )
        _signal_verified_targets(env, tracked, owned_pgids, signal.SIGKILL)

    # Hard-gate full recheck: refuse to start new service if ANY tracked process or legacy worker remains.
    recheck_deadline = env.clock() + env.recheck_timeout_sec
    while True:
        left_tracked = _alive_tracked_pids(env.proc_root, tracked)
        fresh_roots, _, _ = discover_worker_tree(env.proc_root, env.data_dir)
        if not left_tracked and not fresh_roots:
            print("全量复查通过：所有旧 worker 及其独立进程组后代均已退出。", file=env.out)
            return
        now_t = env.clock()
        if now_t >= recheck_deadline:
            raise ReleaseError(
                f"强制收敛后仍有残留进程（tracked={left_tracked}, workers={fresh_roots}），拒绝启动新服务。"
            )
        env.sleep(min(0.1, max(0.0, recheck_deadline - now_t)))


def _run_migrate_l1(
    env: ReleaseEnv,
    commit: str,
    *,
    restart: bool,
    force: bool,
    dry_run: bool,
    wait_timeout: float,
) -> int:
    main_pid, main_cmd = verify_port_ownership(env)
    roots, tracked, owned_pgids = discover_worker_tree(env.proc_root, env.data_dir)

    if dry_run:
        print(f"[DRY-RUN] 模式：首次 L1 -> L2 维护窗口升级（提交 {commit[:9]}）", file=env.out)
        print(
            f"  1. 端口归属已核实：port={env.port} service={env.service} MainPID={main_pid} "
            f"cmd={' '.join(main_cmd)}",
            file=env.out,
        )
        print(
            f"  2. 计划安装：{commit[:9]} -> {env.prod_venv}（安装后 worker.py 迁移桩即刻生效）",
            file=env.out,
        )
        mode_desc = (
            f"3B (--force: SIGTERM -> {env.sigterm_grace_sec:.0f}s -> SIGKILL -> 全量复查)"
            if force
            else f"3A (默认等待归零，上限 {wait_timeout:.0f}s)"
        )
        print(f"  3. 计划收敛：{mode_desc}", file=env.out)
        for line in _format_tree_lines(roots, tracked, owned_pgids):
            print(line, file=env.out)
        print(
            f"  4. 计划重启：{'重启 ' + env.service + ' 并校验 /api/health' if restart else '未传 --restart（仅安装并收敛，稍后手工重启服务）'}",
            file=env.out,
        )
        print("  5. 升级后须刷新控制台并重连所有旧 MCP 会话。", file=env.out)
        print("[DRY-RUN] 未安装、未发信号、未重启。", file=env.out)
        return 0

    where = _install_commit(env, commit)
    print(f"已发布 {commit[:9]} → {where}（worker.py 迁移桩已生效）", file=env.out)

    _converge_legacy_workers(env, force=force, wait_timeout=wait_timeout)

    if restart:
        health = _restart_and_verify_health(env)
        print(
            f"服务已重启，/api/health 正常（version={health.get('version')} "
            f"active_ops={health.get('active_ops')} pending_finishes={health.get('pending_finishes')}）。",
            file=env.out,
        )
    else:
        print(
            f"旧 worker 已收敛，但未指定 --restart；请执行 systemctl --user restart {env.service}。",
            file=env.out,
        )

    print(
        "后续必做：1) 刷新浏览器控制台切入 SSE 实时流；2) 重启/重连所有旧 MCP 会话以切换至新薄壳。",
        file=env.out,
    )
    return 0


def _run_regular_l2(
    env: ReleaseEnv,
    commit: str,
    *,
    restart: bool,
    force: bool,
    dry_run: bool,
    wait_timeout: float,
) -> int:
    health: dict[str, Any] | None = None
    service_running = False
    probe_error: str | None = None

    try:
        status, payload = env.request("GET", "/api/health", timeout=2.0)
        if status == 404:
            raise ReleaseError(
                f"端口 {env.port} 的 /api/health 返回 404（疑似旧版 L1 服务）；"
                "首次升级请使用 --migrate-l1 --restart（可先加 --dry-run 预览）。"
            )
        if status == 200 and _is_l2_health(payload):
            health = payload
            service_running = True
        else:
            probe_error = f"/api/health 返回异常状态 HTTP {status}（payload={payload}）"
    except ReleaseError:
        raise
    except Exception as exc:
        if _is_conn_refused(exc):
            service_running = False
        else:
            probe_error = f"探测 /api/health 失败（{type(exc).__name__}: {exc}）"

    roots, tracked, owned_pgids = discover_worker_tree(env.proc_root, env.data_dir)

    if dry_run:
        print(f"[DRY-RUN] 模式：常规 L2 发布（提交 {commit[:9]}）", file=env.out)
        if probe_error:
            print(f"  健康探测异常：{probe_error}", file=env.out)
        elif service_running and health is not None:
            print(
                f"  当前服务健康：port={env.port} version={health.get('version')} "
                f"draining={health.get('draining')} active_ops={health.get('active_ops')} "
                f"running_turns={health.get('running_turns')} "
                f"pending_finishes={health.get('pending_finishes')} "
                f"pooled_processes={health.get('pooled_processes')}",
                file=env.out,
            )
            print(
                "  计划步骤：POST /internal/admin/drain -> 等待 active_ops==0 && pending_finishes==0 && old_workers==0 "
                f"(timeout={wait_timeout:.0f}s, force={force}) -> 安装 {commit[:9]} 到 {env.prod_venv} -> "
                f"{'重启 ' + env.service + ' 并验 /api/health' if restart else 'POST /internal/admin/resume'}",
                file=env.out,
            )
        else:
            print(f"  当前端口 {env.port} 无运行中的 L2 服务。", file=env.out)
            print(
                f"  计划步骤：安装 {commit[:9]} 到 {env.prod_venv}"
                + (f" -> 重启 {env.service} 并验 /api/health" if restart else ""),
                file=env.out,
            )
        if roots or tracked:
            for line in _format_tree_lines(roots, tracked, owned_pgids):
                print(line, file=env.out)
        print("[DRY-RUN] 未排空、未安装、未发信号、未重启。", file=env.out)
        if probe_error and not force:
            return 1
        return 0

    if probe_error is not None:
        if not force:
            raise ReleaseError(
                f"{probe_error}；拒绝将未知状态视为空闲，请确认服务状态或加 --force。"
            )
        print(f"警告(--force)：{probe_error}，强制继续安装。", file=env.err)

    if not service_running:
        if roots and not force:
            raise ReleaseError(
                f"服务未运行，但仍有 {len(roots)} 个旧 worker 进程 {roots}，未安装。"
                "等结束后重试，或加 --force。"
            )
        if roots and force:
            print(
                f"警告(--force)：仍有 {len(roots)} 个旧 worker 进程 {roots}，强制继续。",
                file=env.err,
            )
        where = _install_commit(env, commit)
        print(f"已发布 {commit[:9]} → {where}", file=env.out)
        if restart:
            new_health = _restart_and_verify_health(env)
            print(
                f"服务已启动，/api/health 正常（version={new_health.get('version')}）。",
                file=env.out,
            )
        return 0

    token = _read_service_token(env.data_dir)
    if not token:
        if not force:
            raise ReleaseError(f"无法读取 {env.data_dir / 'service.token'}，无法安全排空。")
        print(
            f"警告(--force)：缺少 {env.data_dir / 'service.token'}，跳过排空直接继续。",
            file=env.err,
        )

    drained = False

    def _safe_resume() -> None:
        nonlocal drained
        if not drained or not token:
            return
        try:
            env.request("POST", "/internal/admin/resume", headers={"X-Agent-Token": token})
        except Exception as exc:
            print(f"警告：自动 resume 失败（{type(exc).__name__}: {exc}）", file=env.err)
        finally:
            drained = False

    try:
        if token:
            d_status, d_payload = env.request(
                "POST", "/internal/admin/drain", headers={"X-Agent-Token": token}
            )
            if d_status != 200:
                if not force:
                    raise ReleaseError(
                        f"POST /internal/admin/drain 失败：HTTP {d_status} {d_payload}"
                    )
                print(
                    f"警告(--force)：drain 失败（HTTP {d_status}），强制继续。",
                    file=env.err,
                )
            else:
                drained = True
                if _is_l2_health(d_payload):
                    health = d_payload

        deadline = env.clock() + wait_timeout
        last_report = -10.0
        while True:
            assert health is not None
            active_ops = int(health.get("active_ops", 0))
            pending_finishes = int(health.get("pending_finishes", 0))
            cur_roots, _, _ = discover_worker_tree(env.proc_root, env.data_dir)

            if active_ops == 0 and pending_finishes == 0 and not cur_roots:
                break

            if force:
                if pending_finishes > 0:
                    print(
                        f"警告(--force)：当前有 {pending_finishes} 条未落盘终态（pending_finishes > 0），"
                        "强制发布/重启将放弃未落盘内存终态！",
                        file=env.err,
                    )
                if active_ops > 0:
                    print(
                        f"警告(--force)：当前有 {active_ops} 个活跃操作（active_ops > 0），"
                        "重启将打断正在运行的回合！",
                        file=env.err,
                    )
                if cur_roots:
                    print(
                        f"警告(--force)：当前仍有 {len(cur_roots)} 个旧 worker 进程 {cur_roots}。",
                        file=env.err,
                    )
                break

            now_t = env.clock()
            if now_t >= deadline:
                reasons: list[str] = []
                if pending_finishes > 0:
                    reasons.append(
                        f"pending_finishes={pending_finishes}（存在未落盘终态，拒绝重启）"
                    )
                if active_ops > 0:
                    reasons.append(f"active_ops={active_ops}")
                if cur_roots:
                    reasons.append(f"old_workers={cur_roots}")
                raise ReleaseError(
                    f"等待排空超时（{', '.join(reasons)}），已自动恢复接单；请处理后重试或加 --force。"
                )

            if now_t - last_report >= 5.0:
                print(
                    f"排空等待中：active_ops={active_ops} pending_finishes={pending_finishes} old_workers={len(cur_roots)}",
                    file=env.out,
                )
                last_report = now_t

            env.sleep(min(env.poll_interval_sec, max(0.0, deadline - now_t)))
            h_status, h_payload = env.request("GET", "/api/health", timeout=2.0)
            if h_status != 200 or not _is_l2_health(h_payload):
                raise ReleaseError(f"排空期间 /api/health 异常：HTTP {h_status} {h_payload}")
            health = h_payload

        where = _install_commit(env, commit)
        print(f"已发布 {commit[:9]} → {where}", file=env.out)

        if restart:
            new_health = _restart_and_verify_health(env)
            drained = False
            print(
                f"控制台已重启，/api/health 正常（version={new_health.get('version')} "
                f"draining={new_health.get('draining')} pending_finishes={new_health.get('pending_finishes')}）。",
                file=env.out,
            )
        else:
            _safe_resume()
            print(
                "已安装并自动恢复接单（resume）；运行中的常驻服务将在执行 --restart 后加载新版本。",
                file=env.out,
            )
        return 0
    except BaseException:
        _safe_resume()
        raise


def execute_release(
    env: ReleaseEnv,
    *,
    rev: str = "HEAD",
    restart: bool = False,
    force: bool = False,
    migrate_l1: bool = False,
    dry_run: bool = False,
    wait_timeout: float = DEFAULT_WAIT_TIMEOUT,
) -> int:
    commit = env.git("rev-parse", "--verify", f"{rev}^{{commit}}")
    if rev == "HEAD" and env.git("status", "--porcelain", "--untracked-files=no"):
        print("注意：工作区有未提交改动，发布的是已提交的 HEAD。", file=env.err)

    if migrate_l1:
        return _run_migrate_l1(
            env,
            commit,
            restart=restart,
            force=force,
            dry_run=dry_run,
            wait_timeout=wait_timeout,
        )
    return _run_regular_l2(
        env,
        commit,
        restart=restart,
        force=force,
        dry_run=dry_run,
        wait_timeout=wait_timeout,
    )


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("rev", nargs="?", default="HEAD")
    ap.add_argument(
        "--restart",
        action="store_true",
        help="restart agent-hub.service after install and verify /api/health",
    )
    ap.add_argument(
        "--force",
        action="store_true",
        help="regular L2: warn and proceed even if active_ops/pending_finishes > 0; --migrate-l1: force-kill legacy worker tree (Step 3B)",
    )
    ap.add_argument(
        "--migrate-l1",
        action="store_true",
        help="one-time maintenance window upgrade from legacy L1 worker architecture (e.g. bb094ae)",
    )
    ap.add_argument(
        "--dry-run",
        action="store_true",
        help="print release plan and detected processes only; do not drain, install, signal, or restart",
    )
    ap.add_argument(
        "--wait-timeout",
        type=float,
        default=DEFAULT_WAIT_TIMEOUT,
        help="seconds to wait for drain or legacy workers to exit (default 600)",
    )
    ap.add_argument("--port", type=int, default=DEFAULT_PORT, help="service port (default 4320)")
    ap.add_argument(
        "--data-dir",
        type=Path,
        default=DEFAULT_DATA_DIR,
        help="service data dir (default ~/.local/state/agent-hub)",
    )
    ap.add_argument(
        "--prod-venv",
        type=Path,
        default=PROD,
        help="production venv path (default <repo>/.venv)",
    )
    ap.add_argument(
        "--service",
        default=DEFAULT_SERVICE,
        help="systemd user unit name (default agent-hub.service)",
    )
    return ap


def main(argv: list[str] | None = None, *, env: ReleaseEnv | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.wait_timeout < 0:
        sys.exit("--wait-timeout 不能小于 0")
    active_env = env or ReleaseEnv(
        root=ROOT,
        prod_venv=args.prod_venv,
        data_dir=args.data_dir,
        port=args.port,
        service=args.service,
    )
    try:
        return execute_release(
            active_env,
            rev=args.rev,
            restart=args.restart,
            force=args.force,
            migrate_l1=args.migrate_l1,
            dry_run=args.dry_run,
            wait_timeout=args.wait_timeout,
        )
    except ReleaseError as exc:
        print(str(exc), file=active_env.err)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
