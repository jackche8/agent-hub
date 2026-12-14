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
import fcntl
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext, suppress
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


class _PostRestartVerifyError(ReleaseError):
    """Raised after a new non-draining instance is live, yet commit/pending verification failed."""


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


def process_still_alive(expected: ProcInfo, current: ProcInfo | None) -> bool:
    """Liveness check by (pid, starttime) only so exec/cmdline mutation is never misjudged as exited."""
    if current is None or current.state == "Z":
        return False
    return current.pid == expected.pid and current.starttime == expected.starttime


def fingerprint_matches(expected: ProcInfo, current: ProcInfo | None) -> bool:
    """Strict (pid, starttime, cmdline) identity check preventing PID-reuse collateral kills."""
    return (
        process_still_alive(expected, current)
        and current is not None
        and current.cmdline == expected.cmdline
    )


def _partition_alive_tracked(
    proc_root: Path, tracked: dict[int, ProcInfo]
) -> tuple[list[int], list[int]]:
    """Split still-living tracked processes into fingerprint-matched vs cmdline-mutated lists."""
    matched: list[int] = []
    mutated: list[int] = []
    for pid in sorted(tracked):
        expected = tracked[pid]
        current = read_proc(proc_root, pid)
        if not process_still_alive(expected, current):
            continue
        if fingerprint_matches(expected, current):
            matched.append(pid)
        else:
            mutated.append(pid)
    return matched, mutated


def _expand_tracked_tree(
    proc_root: Path,
    data_dir: Path,
    tracked: dict[int, ProcInfo],
    owned_pgids: set[int],
) -> list[int]:
    """Absorb any newly forked descendants of still-living tracked PIDs or new legacy workers."""
    all_procs = scan_all_procs(proc_root)
    children_by_ppid: dict[int, list[int]] = {}
    members_by_pgid: dict[int, list[int]] = {}
    for pid, info in all_procs.items():
        children_by_ppid.setdefault(info.ppid, []).append(pid)
        members_by_pgid.setdefault(info.pgid, []).append(pid)

    seeds: list[int] = [
        pid for pid, exp in list(tracked.items()) if process_still_alive(exp, all_procs.get(pid))
    ]
    for pgid in list(owned_pgids):
        exp = tracked.get(pgid)
        cur = all_procs.get(pgid)
        if exp is not None and (cur is None or process_still_alive(exp, cur)):
            seeds.extend(m for m in members_by_pgid.get(pgid, ()) if m not in tracked)
    seeds.extend(
        pid
        for pid, info in all_procs.items()
        if pid not in tracked and is_legacy_worker(info.cmdline, data_dir)
    )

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
    owned_pgids.update(info.pgid for info in tracked.values() if info.pgid in tracked)
    return newly_added


def discover_worker_tree(
    proc_root: Path, data_dir: Path
) -> tuple[list[int], dict[int, ProcInfo], set[int]]:
    """Find legacy workers for data_dir, recursively collect ALL descendants and owned PGIDs.

    Because both L1 worker (jobs.py) and Rpc (rpc.py) spawn children with start_new_session=True,
    CLI descendants lead their own process groups outside the worker's group (R5-1).
    """
    tracked: dict[int, ProcInfo] = {}
    owned_pgids: set[int] = set()
    _expand_tracked_tree(proc_root, data_dir, tracked, owned_pgids)
    roots = sorted(pid for pid, info in tracked.items() if is_legacy_worker(info.cmdline, data_dir))
    return roots, tracked, owned_pgids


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
    _, mutated = _partition_alive_tracked(env.proc_root, tracked)
    mutated_pgids = {tracked[pid].pgid for pid in mutated}
    for pgid in target_pgids:
        expected = tracked.get(pgid)
        if expected is None or pgid in mutated_pgids:
            continue
        if not fingerprint_matches(expected, read_proc(env.proc_root, pgid)):
            continue
        with suppress(ProcessLookupError):
            env.kill_pgid(pgid, sig)

    target_pids = sorted(only_pids) if only_pids is not None else sorted(tracked)
    for pid in target_pids:
        expected = tracked.get(pid)
        if expected is None or not fingerprint_matches(expected, read_proc(env.proc_root, pid)):
            continue
        with suppress(ProcessLookupError):
            env.kill_pid(pid, sig)


def _read_proc_environ(proc_root: Path, pid: int) -> dict[str, str] | None:
    try:
        raw = (proc_root / str(pid) / "environ").read_bytes()
    except OSError:
        return None
    env_map: dict[str, str] = {}
    for entry in raw.split(b"\x00"):
        if not entry or b"=" not in entry:
            continue
        k, v = entry.split(b"=", 1)
        env_map[k.decode("utf-8", errors="replace")] = v.decode("utf-8", errors="replace")
    return env_map


def _read_unit_property(env: ReleaseEnv, prop: str) -> str | None:
    res = env.cmd(["systemctl", "--user", "show", "-p", prop, "--value", env.service])
    if res.returncode != 0:
        return None
    val = res.stdout.strip()
    return val or None


def _read_systemd_main_pid(env: ReleaseEnv, *, strict: bool = False) -> int | None:
    res = env.cmd(["systemctl", "--user", "show", "-p", "MainPID", "--value", env.service])
    if res.returncode != 0:
        if strict:
            raise ReleaseError(f"无法读取 {env.service} 的 MainPID：{res.stderr.strip()}")
        return None
    raw = res.stdout.strip()
    try:
        pid = int(raw)
    except ValueError as exc:
        if strict:
            raise ReleaseError(f"非法的 MainPID 输出：{raw!r}") from exc
        return None
    if pid <= 0:
        if strict:
            raise ReleaseError(f"{env.service} 的 MainPID={pid} 无效，拒绝迁移。")
        return None
    return pid


def _extract_service_home(env: ReleaseEnv, main_pid: int) -> str | None:
    proc_env = _read_proc_environ(env.proc_root, main_pid)
    if proc_env is not None and proc_env.get("HOME"):
        return proc_env["HOME"]
    unit_env = _read_unit_property(env, "Environment")
    if unit_env:
        try:
            tokens = shlex.split(unit_env)
        except ValueError:
            tokens = unit_env.split()
        for tok in tokens:
            if tok.startswith("HOME="):
                val = tok.split("=", 1)[1]
                if val:
                    return val
    return None


def _extract_data_dir_arg(cmdline: tuple[str, ...]) -> tuple[bool, str | None]:
    found = False
    raw_val: str | None = None
    idx = 1
    while idx < len(cmdline):
        tok = cmdline[idx]
        if tok == "--":
            break
        if tok == "--data-dir":
            if idx + 1 >= len(cmdline) or not cmdline[idx + 1]:
                raise ReleaseError(f"MainPID 命令行中 --data-dir 缺少参数：{list(cmdline)}")
            found = True
            raw_val = cmdline[idx + 1]
            idx += 2
            continue
        if tok.startswith("--data-dir="):
            val = tok.split("=", 1)[1]
            if not val:
                raise ReleaseError(f"MainPID 命令行中 --data-dir= 为空：{list(cmdline)}")
            found = True
            raw_val = val
            idx += 1
            continue
        idx += 1
    return found, raw_val


def resolve_service_data_dir(env: ReleaseEnv, main_pid: int, cmdline: tuple[str, ...]) -> Path:
    """Resolve the running service's actual effective data_dir from /proc and systemd unit."""
    found, raw_val = _extract_data_dir_arg(cmdline)
    if found:
        assert raw_val is not None
        if raw_val == "~" or raw_val.startswith("~/"):
            proc_home = _extract_service_home(env, main_pid)
            if not proc_home:
                raise ReleaseError(
                    f"MainPID={main_pid} 使用了 {raw_val!r}，但无法从 /proc/environ 或 unit 确认 HOME，拒绝迁移。"
                )
            candidate = (
                Path(proc_home) / raw_val[2:] if raw_val.startswith("~/") else Path(proc_home)
            )
        else:
            p = Path(raw_val)
            if p.is_absolute():
                candidate = p
            else:
                cwd_str: str | None = None
                try:
                    cwd_str = os.readlink(env.proc_root / str(main_pid) / "cwd")
                except OSError:
                    cwd_str = _read_unit_property(env, "WorkingDirectory")
                if not cwd_str or not Path(cwd_str).is_absolute():
                    raise ReleaseError(
                        f"MainPID={main_pid} 使用相对 --data-dir={raw_val!r}，但无法读取工作目录，拒绝迁移。"
                    )
                candidate = Path(cwd_str) / p
    else:
        proc_home = _extract_service_home(env, main_pid)
        if not proc_home:
            raise ReleaseError(
                f"MainPID={main_pid} 未显式传入 --data-dir，且无法从 /proc/{main_pid}/environ 或 systemd unit "
                "确认 HOME，无法核实实际生效的数据目录，拒绝迁移。"
            )
        candidate = Path(proc_home) / ".local/state/agent-hub"

    resolved = _resolve_path_safe(str(candidate))
    if resolved is None:
        raise ReleaseError(f"无法解析 MainPID={main_pid} 的有效数据目录：{candidate}")
    return resolved


def verify_port_ownership(env: ReleaseEnv) -> tuple[int, tuple[str, ...]]:
    """R3-6 + F1-5: Verify port listener belongs to service MainPID in prod_venv and matches data_dir."""
    active_res = env.cmd(["systemctl", "--user", "is-active", env.service])
    if active_res.returncode != 0 or active_res.stdout.strip() != "active":
        detail = (active_res.stdout or active_res.stderr or "").strip()
        raise ReleaseError(
            f"{env.service} 未处于 active 状态（{detail or 'inactive'}），拒绝迁移。"
        )

    main_pid = _read_systemd_main_pid(env, strict=True)
    assert main_pid is not None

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

    effective_data_dir = resolve_service_data_dir(env, main_pid, proc_info.cmdline)
    target_data_dir = _resolve_path_safe(str(env.data_dir))
    if target_data_dir is None or effective_data_dir != target_data_dir:
        raise ReleaseError(
            f"MainPID={main_pid} 实际生效的数据目录 ({effective_data_dir}) "
            f"与目标 --data-dir ({target_data_dir or env.data_dir}) 不一致，拒绝迁移以免遗漏旧 worker。"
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


def _verify_l1_identity(env: ReleaseEnv) -> None:
    """Confirm the service on env.port is legacy L1 (404 on /api/health); reject L2 or uncertain state."""
    try:
        status, payload = env.request("GET", "/api/health", timeout=2.0)
    except Exception as exc:
        raise ReleaseError(
            f"探测端口 {env.port} /api/health 失败，无法核实是否为旧版 L1 服务"
            f"（{type(exc).__name__}: {exc}），拒绝执行 --migrate-l1。"
        ) from exc
    if status == 200 and _is_l2_health(payload):
        assert payload is not None
        raise ReleaseError(
            f"端口 {env.port} 当前已运行 L2 服务（version={payload.get('version')} "
            f"commit={payload.get('commit')} active_ops={payload.get('active_ops')} "
            f"pending_finishes={payload.get('pending_finishes')}），"
            "拒绝执行 --migrate-l1 以免绕过排空；请改用常规发布（去掉 --migrate-l1）。"
        )
    if status != 404:
        raise ReleaseError(
            f"端口 {env.port} 的 /api/health 返回 HTTP {status}（payload={payload}），"
            "无法确认其为旧版 L1 服务，拒绝执行 --migrate-l1。"
        )


def _health_boot_and_pid(payload: dict[str, Any] | None) -> tuple[str | None, int | None]:
    if not isinstance(payload, dict):
        return None, None
    raw_boot = payload.get("boot_id")
    boot_id = raw_boot.strip() if isinstance(raw_boot, str) and raw_boot.strip() else None
    raw_pid = payload.get("pid")
    pid = (
        raw_pid
        if isinstance(raw_pid, int) and not isinstance(raw_pid, bool) and raw_pid > 0
        else None
    )
    return boot_id, pid


def _verify_new_instance(
    payload: dict[str, Any],
    *,
    was_running: bool,
    prev_boot_id: str | None,
    prev_pid: int | None,
) -> str | None:
    new_boot, new_pid = _health_boot_and_pid(payload)
    if not new_boot and new_pid is None:
        return "健康响应缺少实例标识（boot_id / pid）"
    if not was_running:
        return None
    if prev_boot_id is None and prev_pid is None:
        return "无法获取重启前实例标识（boot_id / MainPID），无法确认已切换为新实例"
    if prev_boot_id is not None:
        if new_boot == prev_boot_id:
            return f"boot_id 未变化（仍为 {new_boot}），疑似未切换为新实例"
        if not new_boot:
            if prev_pid is not None and new_pid is not None and new_pid != prev_pid:
                return None
            return "健康响应缺少 boot_id，无法确认已切换为新实例"
        return None
    assert prev_pid is not None
    if new_pid is None:
        return "健康响应缺少 pid，无法与重启前 MainPID 比对"
    if new_pid == prev_pid:
        return f"PID 未变化（仍为 {new_pid}），疑似未切换为新实例"
    return None


def _verify_target_commit(payload: dict[str, Any], expected_commit: str) -> str | None:
    observed = payload.get("commit")
    if not isinstance(observed, str) or not observed.strip():
        return f"健康响应缺少运行提交标识（commit={observed!r}，期望 {expected_commit}）"
    if observed.strip() != expected_commit:
        return f"重启后运行提交不匹配（实际 {observed.strip()}，期望 {expected_commit}）"
    return None


def _restart_and_verify_health(
    env: ReleaseEnv,
    *,
    expected_commit: str,
    was_running: bool,
    prev_boot_id: str | None = None,
    prev_pid: int | None = None,
) -> dict[str, Any]:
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
                    last_detail = f"服务仍处于 draining=true（payload={payload}）"
                else:
                    inst_err = _verify_new_instance(
                        payload,
                        was_running=was_running,
                        prev_boot_id=prev_boot_id,
                        prev_pid=prev_pid,
                    )
                    if inst_err is not None:
                        last_detail = inst_err
                    else:
                        commit_err = _verify_target_commit(payload, expected_commit)
                        if commit_err is not None:
                            raise _PostRestartVerifyError(f"重启后版本核实失败：{commit_err}")
                        pending = int(payload.get("pending_finishes", 0))
                        if pending != 0:
                            raise _PostRestartVerifyError(
                                f"重启后 pending_finishes 异常（实际 {pending}，期望 0），请检查服务状态与本地数据库。"
                            )
                        return payload
            else:
                last_detail = f"HTTP {status} payload={payload}"
        except _PostRestartVerifyError:
            raise
        except Exception as exc:
            last_detail = f"{type(exc).__name__}: {exc}"
        if env.clock() >= deadline:
            raise ReleaseError(f"重启后核实新实例 /api/health 失败：{last_detail}")
        env.sleep(min(env.poll_interval_sec, max(0.0, deadline - env.clock())))


def _manual_resume_hint(env: ReleaseEnv) -> str:
    token_file = env.data_dir / "service.token"
    return (
        "人工恢复步骤："
        f"1) 执行 curl -sS -X POST http://127.0.0.1:{env.port}/internal/admin/resume "
        f'-H "X-Agent-Token: $(cat {token_file})"；'
        f"2) 执行 curl -sS http://127.0.0.1:{env.port}/api/health 确认 draining=false；"
        f"3) 若服务异常，可执行 systemctl --user restart {env.service}。"
    )


def _resume_and_verify(env: ReleaseEnv, fallback_token: str | None) -> str | None:
    """Attempt POST /internal/admin/resume and independently confirm GET /api/health has draining=false."""
    cur_token = _read_service_token(env.data_dir) or fallback_token
    if not cur_token:
        return f"无法读取 {env.data_dir / 'service.token'}，无法发送 resume"
    try:
        r_status, r_payload = env.request(
            "POST",
            "/internal/admin/resume",
            headers={"X-Agent-Token": cur_token},
            timeout=2.0,
        )
    except Exception as exc:
        return f"POST /internal/admin/resume 失败（{type(exc).__name__}: {exc}）"
    if r_status != 200:
        return f"POST /internal/admin/resume 返回 HTTP {r_status}（payload={r_payload}）"
    try:
        h_status, h_payload = env.request("GET", "/api/health", timeout=2.0)
    except Exception as exc:
        return f"resume 后读取 /api/health 失败（{type(exc).__name__}: {exc}）"
    if h_status != 200 or not _is_l2_health(h_payload) or h_payload.get("draining") is not False:
        return f"resume 后核实 /api/health 未确认 draining=false（HTTP {h_status} payload={h_payload}）"
    return None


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
    initial: tuple[list[int], dict[int, ProcInfo], set[int]] | None = None,
) -> None:
    if initial is None:
        roots, tracked, owned_pgids = discover_worker_tree(env.proc_root, env.data_dir)
    else:
        pre_roots, pre_tracked, pre_pgids = initial
        tracked = dict(pre_tracked)
        owned_pgids = set(pre_pgids)
        _expand_tracked_tree(env.proc_root, env.data_dir, tracked, owned_pgids)
        roots = sorted(
            set(pre_roots)
            | {pid for pid, info in tracked.items() if is_legacy_worker(info.cmdline, env.data_dir)}
        )

    matched_alive, mutated_alive = _partition_alive_tracked(env.proc_root, tracked)
    if not matched_alive and not mutated_alive:
        msg = (
            "未发现存量旧 worker 进程。"
            if not tracked
            else "存量旧 worker 及后代在安装期间已全部退出。"
        )
        print(msg, file=env.out)
        return

    if not force:
        # Step 3A: default wait for all legacy workers & descendants to exit cleanly.
        deadline = env.clock() + wait_timeout
        last_report = -10.0
        while True:
            _expand_tracked_tree(env.proc_root, env.data_dir, tracked, owned_pgids)
            matched_alive, mutated_alive = _partition_alive_tracked(env.proc_root, tracked)
            alive = sorted(set(matched_alive) | set(mutated_alive))
            if not alive:
                print("存量旧 worker 及后代已全部退出。", file=env.out)
                return
            now_t = env.clock()
            if now_t >= deadline:
                extra = f"（其中身份已变化：{mutated_alive}）" if mutated_alive else ""
                raise ReleaseError(
                    f"等待旧 worker 退出超时（仍有 {len(alive)} 个存活：{alive}{extra}）；"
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
        matched_alive, mutated_alive = _partition_alive_tracked(env.proc_root, tracked)
        if not matched_alive and not mutated_alive:
            break
        now_t = env.clock()
        if now_t >= grace_deadline:
            break
        env.sleep(min(0.1, max(0.0, grace_deadline - now_t)))

    _expand_tracked_tree(env.proc_root, env.data_dir, tracked, owned_pgids)
    matched_alive, mutated_alive = _partition_alive_tracked(env.proc_root, tracked)
    if matched_alive:
        print(
            f"SIGTERM 宽限到期仍有存活进程 {matched_alive}，执行 SIGKILL 强杀。",
            file=env.err,
        )
        _signal_verified_targets(env, tracked, owned_pgids, signal.SIGKILL)
    if mutated_alive:
        print(
            f"警告：以下已跟踪进程 pid/starttime 未变但命令行已变化，拒绝误杀并将阻断重启：{mutated_alive}",
            file=env.err,
        )

    # Hard-gate full recheck: refuse to start new service if ANY tracked process (matched or mutated) or legacy worker remains.
    recheck_deadline = env.clock() + env.recheck_timeout_sec
    while True:
        _expand_tracked_tree(env.proc_root, env.data_dir, tracked, owned_pgids)
        matched_left, mutated_left = _partition_alive_tracked(env.proc_root, tracked)
        fresh_roots, _, _ = discover_worker_tree(env.proc_root, env.data_dir)
        if not matched_left and not mutated_left and not fresh_roots:
            print("全量复查通过：所有旧 worker 及其独立进程组后代均已退出。", file=env.out)
            return
        now_t = env.clock()
        if now_t >= recheck_deadline:
            parts: list[str] = []
            if matched_left:
                parts.append(f"tracked={matched_left}")
            if mutated_left:
                parts.append(
                    f"identity_changed={mutated_left}（pid/starttime 未变但 cmdline 已变化，未误杀）"
                )
            if fresh_roots:
                parts.append(f"workers={fresh_roots}")
            raise ReleaseError(f"强制收敛后仍有残留进程（{', '.join(parts)}），拒绝启动新服务。")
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
    _verify_l1_identity(env)
    main_pid, main_cmd = verify_port_ownership(env)
    roots, tracked, owned_pgids = discover_worker_tree(env.proc_root, env.data_dir)

    if dry_run:
        print(f"[DRY-RUN] 模式：首次 L1 -> L2 维护窗口升级（提交 {commit[:9]}）", file=env.out)
        print(
            f"  1. 端口归属与 L1 身份已核实：port={env.port} service={env.service} MainPID={main_pid} "
            f"data_dir={env.data_dir.resolve()} cmd={' '.join(main_cmd)}",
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
            f"  4. 计划重启：{'重启 ' + env.service + ' 并校验新实例 /api/health' if restart else '未传 --restart（仅安装并收敛，稍后手工重启服务）'}",
            file=env.out,
        )
        print("  5. 升级后须刷新控制台并重连所有旧 MCP 会话。", file=env.out)
        print("[DRY-RUN] 未安装、未发信号、未重启。", file=env.out)
        return 0

    where = _install_commit(env, commit)
    print(f"已发布 {commit[:9]} → {where}（worker.py 迁移桩已生效）", file=env.out)

    _converge_legacy_workers(
        env,
        force=force,
        wait_timeout=wait_timeout,
        initial=(roots, tracked, owned_pgids),
    )

    if restart:
        health = _restart_and_verify_health(
            env,
            expected_commit=commit,
            was_running=True,
            prev_boot_id=None,
            prev_pid=main_pid,
        )
        print(
            f"服务已重启，/api/health 正常（version={health.get('version')} "
            f"commit={health.get('commit')} boot_id={health.get('boot_id')} pid={health.get('pid')} "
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
            new_health = _restart_and_verify_health(
                env,
                expected_commit=commit,
                was_running=False,
            )
            print(
                f"服务已启动，/api/health 正常（version={new_health.get('version')} "
                f"commit={new_health.get('commit')} boot_id={new_health.get('boot_id')} pid={new_health.get('pid')}）。",
                file=env.out,
            )
        return 0

    prev_boot_id, prev_pid = _health_boot_and_pid(health)
    if prev_boot_id is None and prev_pid is None:
        prev_pid = _read_systemd_main_pid(env)
    initial_draining = bool(health.get("draining")) if health is not None else False

    token = _read_service_token(env.data_dir)
    if not token:
        if not force:
            raise ReleaseError(f"无法读取 {env.data_dir / 'service.token'}，无法安全排空。")
        print(
            f"警告(--force)：缺少 {env.data_dir / 'service.token'}，跳过排空直接继续。",
            file=env.err,
        )

    drain_attempted = False
    restarted = False
    pending_exc: BaseException | None = None

    try:
        if token:
            drain_attempted = True
            try:
                d_status, d_payload = env.request(
                    "POST", "/internal/admin/drain", headers={"X-Agent-Token": token}
                )
            except Exception as exc:
                raise ReleaseError(
                    f"POST /internal/admin/drain 请求失败，排空状态未知（{type(exc).__name__}: {exc}）"
                ) from exc
            if d_status != 200:
                if d_status in (401, 403) and not initial_draining:
                    drain_attempted = False
                if not force:
                    raise ReleaseError(
                        f"POST /internal/admin/drain 失败：HTTP {d_status} {d_payload}"
                    )
                print(
                    f"警告(--force)：drain 失败（HTTP {d_status}），强制继续。",
                    file=env.err,
                )
            elif _is_l2_health(d_payload):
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
                    f"等待排空超时（{', '.join(reasons)}）；请处理后重试或加 --force。"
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
            try:
                new_health = _restart_and_verify_health(
                    env,
                    expected_commit=commit,
                    was_running=True,
                    prev_boot_id=prev_boot_id,
                    prev_pid=prev_pid,
                )
            except _PostRestartVerifyError:
                restarted = True
                raise
            restarted = True
            print(
                f"控制台已重启，/api/health 正常（version={new_health.get('version')} "
                f"commit={new_health.get('commit')} boot_id={new_health.get('boot_id')} pid={new_health.get('pid')} "
                f"draining={new_health.get('draining')} pending_finishes={new_health.get('pending_finishes')}）。",
                file=env.out,
            )
        return 0
    except BaseException as exc:
        pending_exc = exc
        raise
    finally:
        if drain_attempted and not restarted:
            resume_err = _resume_and_verify(env, token)
            if resume_err is not None:
                hint = _manual_resume_hint(env)
                print(f"错误：自动恢复接单未通过核实（{resume_err}）。\n{hint}", file=env.err)
                if pending_exc is None:
                    raise ReleaseError(f"自动恢复接单失败：{resume_err}。{hint}")
                raise ReleaseError(
                    f"{pending_exc}；且自动恢复接单失败：{resume_err}。{hint}"
                ) from pending_exc
            if pending_exc is None:
                print(
                    "已安装并自动恢复接单（draining=false 已核实）；运行中的常驻服务将在执行 --restart 后加载新版本。",
                    file=env.out,
                )
            else:
                print("已自动恢复接单（draining=false 已核实）。", file=env.err)


@contextmanager
def _release_lock(env: ReleaseEnv) -> Iterator[None]:
    """Serialize non-dry-run releases targeting the same data_dir via non-blocking flock."""
    target_dir = _resolve_path_safe(str(env.data_dir)) or env.data_dir
    target_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock_path = target_dir / "release.lock"
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            holder = ""
            with suppress(OSError):
                holder = lock_path.read_text(encoding="utf-8", errors="replace").strip()
            detail = f"（持有者：{holder}）" if holder else ""
            raise ReleaseError(
                f"已有另一发布进程持有锁 {lock_path}{detail}，拒绝并发发布以免互相干扰排空状态；请等待当前发布结束后重试。"
            ) from exc
        with suppress(OSError):
            os.ftruncate(fd, 0)
            os.lseek(fd, 0, os.SEEK_SET)
            os.write(fd, f"pid={os.getpid()} port={env.port}\n".encode())
        yield
    finally:
        with suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
        with suppress(OSError):
            os.close(fd)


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

    runner = _run_migrate_l1 if migrate_l1 else _run_regular_l2
    with nullcontext() if dry_run else _release_lock(env):
        return runner(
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
        prod_venv=args.prod_venv.expanduser(),
        data_dir=args.data_dir.expanduser(),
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
