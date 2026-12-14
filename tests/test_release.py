"""Tests for scripts/release.py (L2 drain release, L1->L2 maintenance window, R5-1 two-layer PGID, fingerprint guard, --dry-run).

All tests are strictly isolated: ephemeral ports, tmp_path data dirs and fake prod_venv,
injected fake systemctl/ss/installer — NEVER touching production .venv, port 4320, or real systemd.
"""

from __future__ import annotations

import importlib.util
import io
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest
from conftest import start_test_serve

ROOT = Path(__file__).resolve().parents[1]
_SPEC = importlib.util.spec_from_file_location(
    "agent_hub_release_script", ROOT / "scripts/release.py"
)
assert _SPEC is not None and _SPEC.loader is not None
release = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = release
_SPEC.loader.exec_module(release)

ReleaseEnv = release.ReleaseEnv
ReleaseError = release.ReleaseError
ProcInfo = release.ProcInfo


def _cp(
    stdout: str = "", stderr: str = "", returncode: int = 0
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)


def _write_fake_proc(
    proc_root: Path,
    pid: int,
    *,
    ppid: int,
    pgid: int,
    starttime: int,
    cmdline: tuple[str, ...],
    comm: str = "python",
    state: str = "S",
    environ: dict[str, str] | None = None,
    cwd: Path | None = None,
) -> None:
    pdir = proc_root / str(pid)
    pdir.mkdir(parents=True, exist_ok=True)
    # Linux /proc/<pid>/stat: pid (comm) state ppid pgrp session ... field22=starttime (fields[19] after ')')
    tail = [state, str(ppid), str(pgid)] + ["0"] * 16 + [str(starttime), "0", "0"]
    (pdir / "stat").write_text(f"{pid} ({comm}) " + " ".join(tail) + "\n", encoding="utf-8")
    (pdir / "cmdline").write_bytes(b"\x00".join(s.encode("utf-8") for s in cmdline) + b"\x00")
    env_file = pdir / "environ"
    if environ is not None:
        raw_env = b"\x00".join(f"{k}={v}".encode() for k, v in environ.items())
        env_file.write_bytes(raw_env + (b"\x00" if raw_env else b""))
    elif env_file.exists():
        env_file.unlink()
    cwd_link = pdir / "cwd"
    if cwd is not None:
        if cwd_link.exists() or cwd_link.is_symlink():
            cwd_link.unlink()
        cwd_link.symlink_to(cwd)
    elif cwd_link.is_symlink():
        cwd_link.unlink()


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    info = release.read_proc(Path("/proc"), pid)
    return info is not None and info.state != "Z"


def _spawn_fake_l1_worker(
    tmp_path: Path,
    *,
    project: Path,
    data_dir: Path,
    marker_dir: Path,
    ignore_sigterm: bool = True,
    spawn_two_layer_cli: bool = True,
    auto_exit_sec: float | None = None,
) -> subprocess.Popen[str]:
    """Spawn a real OS process whose /proc/<pid>/cmdline matches L1 `-m agent_hub.biz.worker`."""
    pkg_root = tmp_path / f"fake_l1_pkg_{marker_dir.name}"
    mod_dir = pkg_root / "agent_hub/biz"
    mod_dir.mkdir(parents=True, exist_ok=True)
    (pkg_root / "agent_hub/__init__.py").write_text("", encoding="utf-8")
    (mod_dir / "__init__.py").write_text("", encoding="utf-8")

    grandchild_script = tmp_path / f"grandchild_{marker_dir.name}.py"
    grandchild_script.write_text(
        "import os, signal, sys, time\n"
        "from pathlib import Path\n"
        f"if {ignore_sigterm!r}:\n"
        "    signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "md = Path(sys.argv[1])\n"
        "(md / 'grandchild.pid').write_text(f'{os.getpid()},{os.getpgrp()}', encoding='utf-8')\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )

    cli_script = tmp_path / f"cli_{marker_dir.name}.py"
    cli_script.write_text(
        "import os, signal, subprocess, sys, time\n"
        "from pathlib import Path\n"
        f"if {ignore_sigterm!r}:\n"
        "    signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "md = Path(sys.argv[1])\n"
        f"gc = subprocess.Popen([sys.executable, '-B', {str(grandchild_script)!r}, str(md)], "
        "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        "(md / 'cli.pid').write_text(f'{os.getpid()},{os.getpgrp()}', encoding='utf-8')\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )

    worker_code = [
        "import os, signal, subprocess, sys, time",
        "from pathlib import Path",
        f"md = Path({str(marker_dir)!r})",
        "md.mkdir(parents=True, exist_ok=True)",
        f"if {ignore_sigterm!r}:",
        "    signal.signal(signal.SIGTERM, signal.SIG_IGN)",
    ]
    if spawn_two_layer_cli:
        worker_code.extend(
            [
                # Layer 2 CLI ALSO uses start_new_session=True (independent PGID, matching rpc.py).
                f"cli = subprocess.Popen([sys.executable, '-B', {str(cli_script)!r}, str(md)], "
                "start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)",
            ]
        )
    worker_code.append(
        "(md / 'worker.pid').write_text(f'{os.getpid()},{os.getpgrp()}', encoding='utf-8')"
    )
    if auto_exit_sec is not None:
        worker_code.append(f"time.sleep({auto_exit_sec!r})")
    else:
        worker_code.append("time.sleep(60)")
    (mod_dir / "worker.py").write_text("\n".join(worker_code) + "\n", encoding="utf-8")

    env = {**os.environ, "PYTHONPATH": str(pkg_root)}
    return subprocess.Popen(
        [
            sys.executable,
            "-B",
            "-m",
            "agent_hub.biz.worker",
            str(project),
            str(data_dir),
            "agt_legacy",
            "turn_legacy",
        ],
        env=env,
        start_new_session=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        text=True,
    )


def _wait_file(path: Path, timeout: float = 5.0) -> str:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists():
            text = path.read_text(encoding="utf-8").strip()
            if text:
                return text
        time.sleep(0.02)
    raise AssertionError(f"Timed out waiting for {path}")


def _cleanup_pids(pids: list[int]) -> None:
    for pid in pids:
        for fn in (os.killpg, os.kill):
            try:
                fn(pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass


def test_l2_regular_drain_wait_resume_and_restart(tmp_path):
    """Regular L2 release: drain -> wait active_ops & pending_finishes -> install -> restart or resume."""
    data_dir = tmp_path / "state"
    data_dir.mkdir(exist_ok=True)
    (data_dir / "service.token").write_text("tok-secret", encoding="utf-8")
    prod_venv = tmp_path / "prod-venv"

    events: list[str] = []
    target_commit = "deadbeef1234567890"
    # 1st poll: active_ops=1; 2nd poll: active_ops=0, pending_finishes=1; 3rd poll: both 0!
    health_seq = [
        {
            "status": "ok",
            "draining": False,
            "active_ops": 1,
            "pending_finishes": 0,
            "running_turns": 1,
            "pooled_processes": 1,
            "version": "0.1.0",
            "commit": "00000000oldcommit",
            "boot_id": "boot0001",
            "pid": 1001,
        },
        {
            "status": "ok",
            "draining": True,
            "active_ops": 0,
            "pending_finishes": 1,
            "running_turns": 0,
            "pooled_processes": 1,
            "version": "0.1.0",
            "commit": "00000000oldcommit",
            "boot_id": "boot0001",
            "pid": 1001,
        },
        {
            "status": "ok",
            "draining": True,
            "active_ops": 0,
            "pending_finishes": 0,
            "running_turns": 0,
            "pooled_processes": 0,
            "version": "0.1.0",
            "commit": "00000000oldcommit",
            "boot_id": "boot0001",
            "pid": 1001,
        },
        {
            "status": "ok",
            "draining": False,
            "active_ops": 0,
            "pending_finishes": 0,
            "running_turns": 0,
            "pooled_processes": 0,
            "version": "0.1.0",
            "commit": target_commit,
            "boot_id": "boot0002",
            "pid": 1002,
        },
    ]
    state = {"idx": 0, "draining": False, "restarted": False}
    now = [0.0]

    def fake_http(method: str, url: str, headers: dict[str, str] | None, _timeout: float):
        if url.endswith("/api/health"):
            if state["restarted"]:
                return 200, health_seq[-1]
            cur = dict(health_seq[min(state["idx"], len(health_seq) - 2)])
            cur["draining"] = state["draining"]
            state["idx"] += 1
            return 200, cur
        if url.endswith("/internal/admin/drain"):
            assert headers and headers.get("X-Agent-Token") == "tok-secret"
            events.append("drain")
            state["draining"] = True
            return 200, {**health_seq[0], "draining": True}
        if url.endswith("/internal/admin/resume"):
            assert headers and headers.get("X-Agent-Token") == "tok-secret"
            events.append("resume")
            state["draining"] = False
            return 200, {**health_seq[2], "draining": False}
        raise AssertionError(f"Unexpected HTTP {method} {url}")

    def fake_cmd(argv: list[str]):
        if argv[:3] == ["git", "-C", str(tmp_path)]:
            if "rev-parse" in argv:
                return _cp(stdout=f"{target_commit}\n")
            return _cp(stdout="")
        if argv == ["systemctl", "--user", "restart", "agent-hub.service"]:
            events.append("restart")
            state["restarted"] = True
            return _cp()
        raise AssertionError(f"Unexpected cmd {argv}")

    def fake_install(commit: str, _root: Path, venv: Path) -> str:
        assert venv == prod_venv
        events.append(f"install:{commit[:8]}")
        return str(venv / "lib/agent_hub/__init__.py")

    out, err = io.StringIO(), io.StringIO()
    empty_proc = tmp_path / "empty_proc"
    empty_proc.mkdir()
    env = ReleaseEnv(
        root=tmp_path,
        prod_venv=prod_venv,
        data_dir=data_dir,
        port=49999,
        proc_root=empty_proc,
        http_request=fake_http,
        run_cmd=fake_cmd,
        install_fn=fake_install,
        clock=lambda: now[0],
        sleep=lambda dt: now.__setitem__(0, now[0] + dt),
        out=out,
        err=err,
    )

    rc = release.execute_release(env, restart=True, wait_timeout=30.0)
    assert rc == 0
    assert events == ["drain", "install:deadbeef", "restart"]
    assert "控制台已重启" in out.getvalue()

    # Without --restart: drain -> install -> auto-resume (no restart)
    events.clear()
    state.update(idx=2, draining=False, restarted=False)
    rc2 = release.execute_release(env, restart=False, wait_timeout=30.0)
    assert rc2 == 0
    assert events == ["drain", "install:deadbeef", "resume"]


def test_l2_release_refuses_pending_finishes_timeout_and_allows_force(tmp_path):
    """R3-5: pending_finishes > 0 (even when active_ops == 0) blocks default release & auto-resumes; --force warns & proceeds."""
    data_dir = tmp_path / "state"
    data_dir.mkdir(exist_ok=True)
    (data_dir / "service.token").write_text("tok-r35", encoding="utf-8")
    empty_proc = tmp_path / "empty_proc"
    empty_proc.mkdir()

    events: list[str] = []
    now = [0.0]
    restarted = [False]

    def fake_http(method: str, url: str, headers: dict[str, str] | None, _timeout: float):
        if url.endswith("/api/health"):
            if restarted[0]:
                return 200, {
                    "status": "ok",
                    "draining": False,
                    "active_ops": 0,
                    "pending_finishes": 0,
                    "running_turns": 0,
                    "pooled_processes": 0,
                    "version": "0.1.0",
                    "commit": "cafebabe1234",
                    "boot_id": "boot-r35-new",
                    "pid": 2002,
                }
            # active_ops == 0, yet pending_finishes == 2 MUST block default release!
            return 200, {
                "status": "ok",
                "draining": "drain" in events and "resume" not in events,
                "active_ops": 0,
                "pending_finishes": 2,
                "running_turns": 0,
                "pooled_processes": 0,
                "version": "0.1.0",
                "commit": "oldcommit0000",
                "boot_id": "boot-r35-old",
                "pid": 2001,
            }
        if url.endswith("/internal/admin/drain"):
            events.append("drain")
            return 200, {
                "status": "ok",
                "draining": True,
                "active_ops": 0,
                "pending_finishes": 2,
                "boot_id": "boot-r35-old",
                "pid": 2001,
            }
        if url.endswith("/internal/admin/resume"):
            events.append("resume")
            return 200, {
                "status": "ok",
                "draining": False,
                "active_ops": 0,
                "pending_finishes": 2,
                "boot_id": "boot-r35-old",
                "pid": 2001,
            }
        raise AssertionError(url)

    def fake_cmd(argv: list[str]):
        if argv[0] == "git":
            return _cp(stdout="cafebabe1234\n" if "rev-parse" in argv else "")
        if argv == ["systemctl", "--user", "restart", "agent-hub.service"]:
            events.append("restart")
            restarted[0] = True
            return _cp()
        raise AssertionError(argv)

    def fake_install(_commit: str, _root: Path, venv: Path) -> str:
        events.append("install")
        return str(venv / "pkg")

    out, err = io.StringIO(), io.StringIO()
    env = ReleaseEnv(
        root=tmp_path,
        prod_venv=tmp_path / "venv",
        data_dir=data_dir,
        port=49998,
        proc_root=empty_proc,
        http_request=fake_http,
        run_cmd=fake_cmd,
        install_fn=fake_install,
        clock=lambda: now[0],
        sleep=lambda dt: now.__setitem__(0, now[0] + max(dt, 0.5)),
        out=out,
        err=err,
    )

    # Default release MUST reject pending_finishes > 0, refuse install/restart, and auto-resume!
    with pytest.raises(ReleaseError) as exc:
        release.execute_release(env, restart=True, force=False, wait_timeout=1.5)
    assert "pending_finishes=2" in str(exc.value)
    assert events == ["drain", "resume"]
    assert "install" not in events and "restart" not in events

    # --force warns explicitly about discarding pending_finishes and proceeds
    events.clear()
    err.truncate(0)
    err.seek(0)
    rc = release.execute_release(env, restart=True, force=True, wait_timeout=1.5)
    assert rc == 0
    assert events == ["drain", "install", "restart"]
    assert "pending_finishes > 0" in err.getvalue()


def test_l2_release_timeout_while_active_ops_and_404_reject(tmp_path):
    """Active turn timeout auto-resumes; 404 /api/health redirects user to --migrate-l1."""
    data_dir = tmp_path / "state"
    data_dir.mkdir(exist_ok=True)
    (data_dir / "service.token").write_text("tok-busy", encoding="utf-8")
    empty_proc = tmp_path / "empty_proc"
    empty_proc.mkdir()
    events: list[str] = []
    now = [0.0]

    draining = [False]

    def busy_http(_m: str, url: str, _h: dict[str, str] | None, _t: float):
        if url.endswith("/api/health"):
            return 200, {
                "status": "ok",
                "draining": draining[0],
                "active_ops": 1,
                "pending_finishes": 0,
                "boot_id": "boot-busy",
                "pid": 3001,
            }
        if url.endswith("/internal/admin/drain"):
            events.append("drain")
            draining[0] = True
            return 200, {
                "status": "ok",
                "draining": True,
                "active_ops": 1,
                "pending_finishes": 0,
                "boot_id": "boot-busy",
                "pid": 3001,
            }
        if url.endswith("/internal/admin/resume"):
            events.append("resume")
            draining[0] = False
            return 200, {
                "status": "ok",
                "draining": False,
                "active_ops": 1,
                "pending_finishes": 0,
                "boot_id": "boot-busy",
                "pid": 3001,
            }
        raise AssertionError(url)

    def git_only(argv: list[str]):
        if argv[0] == "git":
            return _cp(stdout="112233445566\n" if "rev-parse" in argv else "")
        raise AssertionError(argv)

    env = ReleaseEnv(
        root=tmp_path,
        prod_venv=tmp_path / "venv",
        data_dir=data_dir,
        port=49997,
        proc_root=empty_proc,
        http_request=busy_http,
        run_cmd=git_only,
        install_fn=lambda *_: (_ for _ in ()).throw(AssertionError("must not install")),
        clock=lambda: now[0],
        sleep=lambda dt: now.__setitem__(0, now[0] + max(dt, 0.5)),
        out=io.StringIO(),
        err=io.StringIO(),
    )
    with pytest.raises(ReleaseError) as exc:
        release.execute_release(env, restart=True, wait_timeout=1.0)
    assert "active_ops=1" in str(exc.value)
    assert events == ["drain", "resume"]

    # 404 /api/health (legacy L1) must refuse regular release and tell user about --migrate-l1
    env_l1 = ReleaseEnv(
        root=tmp_path,
        prod_venv=tmp_path / "venv",
        data_dir=data_dir,
        port=49997,
        proc_root=empty_proc,
        http_request=lambda _m, _u, _h, _t: (404, None),
        run_cmd=git_only,
        install_fn=lambda *_: (_ for _ in ()).throw(AssertionError("must not install")),
        out=io.StringIO(),
        err=io.StringIO(),
    )
    with pytest.raises(ReleaseError) as exc404:
        release.execute_release(env_l1, restart=True)
    assert "--migrate-l1" in str(exc404.value)


def test_l2_regular_dry_run_against_real_isolated_serve(paths, tmp_path):
    """Real isolated serve daemon: --dry-run prints plan/health and never drains, installs, signals, or restarts."""
    proc, port = start_test_serve(paths)
    try:
        out, err = io.StringIO(), io.StringIO()
        signals_sent: list[tuple[str, int, int]] = []
        cmds_run: list[list[str]] = []

        def fake_cmd(argv: list[str]):
            cmds_run.append(argv)
            if argv[0] == "git":
                return _cp(stdout="b2edee500000\n" if "rev-parse" in argv else "")
            raise AssertionError(f"dry-run must not invoke {argv}")

        env = ReleaseEnv(
            root=ROOT,
            prod_venv=tmp_path / "fake-prod-venv",
            data_dir=paths.data,
            port=port,
            run_cmd=fake_cmd,
            install_fn=lambda *_: (_ for _ in ()).throw(AssertionError("dry-run must not install")),
            kill_pid=lambda p, s: signals_sent.append(("kill", p, s)),
            kill_pgid=lambda g, s: signals_sent.append(("killpg", g, s)),
            out=out,
            err=err,
        )
        rc = release.execute_release(env, restart=True, dry_run=True)
        assert rc == 0
        text = out.getvalue()
        assert "[DRY-RUN] 模式：常规 L2 发布" in text
        assert f"port={port}" in text
        assert "active_ops=0" in text and "pending_finishes=0" in text
        assert signals_sent == []
        # Verify real daemon was NOT drained!
        status, health = env.request("GET", "/api/health")
        assert status == 200 and health is not None and health["draining"] is False
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def test_migrate_l1_port_ownership_validation(tmp_path):
    """R3-6: verify_port_ownership checks systemd active + MainPID + prod_venv cmdline + ss LISTEN PID."""
    fake_proc = tmp_path / "fake_proc"
    fake_proc.mkdir()
    prod_venv = tmp_path / "prod_venv"
    (prod_venv / "bin").mkdir(parents=True)
    # Symlink bin/python to real interpreter (testing Linux venv symlink behavior!)
    (prod_venv / "bin/python").symlink_to(Path(sys.executable))
    target_state = tmp_path / "state"
    _write_fake_proc(
        fake_proc,
        5501,
        ppid=1,
        pgid=5501,
        starttime=12345,
        cmdline=(
            str(prod_venv / "bin/python"),
            "-m",
            "agent_hub",
            "serve",
            "--port",
            "49123",
            "--data-dir",
            str(target_state),
        ),
    )
    _write_fake_proc(
        fake_proc,
        5502,
        ppid=1,
        pgid=5502,
        starttime=12346,
        cmdline=("/usr/bin/python3", "-m", "http.server", "49123"),
    )

    def make_env(active: str, main_pid: str, ss_out: str) -> ReleaseEnv:
        def fake_cmd(argv: list[str]):
            if argv == ["systemctl", "--user", "is-active", "agent-hub.service"]:
                return _cp(stdout=active + "\n", returncode=0 if active == "active" else 3)
            if argv == [
                "systemctl",
                "--user",
                "show",
                "-p",
                "MainPID",
                "--value",
                "agent-hub.service",
            ]:
                return _cp(stdout=main_pid + "\n")
            if argv == ["ss", "-ltnp", "sport = :49123"]:
                return _cp(stdout=ss_out)
            raise AssertionError(argv)

        return ReleaseEnv(
            root=tmp_path,
            prod_venv=prod_venv,
            data_dir=tmp_path / "state",
            port=49123,
            proc_root=fake_proc,
            run_cmd=fake_cmd,
            out=io.StringIO(),
            err=io.StringIO(),
        )

    good_ss = 'State Recv-Q Send-Q Local Address:Port Peer Address:Port Process\nLISTEN 0 128 127.0.0.1:49123 0.0.0.0:* users:(("python",pid=5501,fd=4))\n'
    pid, cmd = release.verify_port_ownership(make_env("active", "5501", good_ss))
    assert pid == 5501 and "serve" in cmd

    # Inactive service rejected
    with pytest.raises(ReleaseError, match="active"):
        release.verify_port_ownership(make_env("inactive", "5501", good_ss))

    # Foreign listener PID in ss rejected
    foreign_ss = 'LISTEN 0 128 127.0.0.1:49123 0.0.0.0:* users:(("nginx",pid=9999,fd=4))\n'
    with pytest.raises(ReleaseError, match="不一致"):
        release.verify_port_ownership(make_env("active", "5501", foreign_ss))

    # MainPID not belonging to prod_venv agent-hub serve rejected
    ss_5502 = 'LISTEN 0 128 127.0.0.1:49123 0.0.0.0:* users:(("python3",pid=5502,fd=4))\n'
    with pytest.raises(ReleaseError, match="不属于生产 venv"):
        release.verify_port_ownership(make_env("active", "5502", ss_5502))

    # Invalid / zero MainPID rejected by strict _read_systemd_main_pid
    with pytest.raises(ReleaseError, match="无效"):
        release.verify_port_ownership(make_env("active", "0", good_ss))
    with pytest.raises(ReleaseError, match="非法的 MainPID"):
        release.verify_port_ownership(make_env("active", "not-a-pid", good_ss))


def test_migrate_l1_two_layer_independent_pgid_force_convergence_and_dry_run(tmp_path):
    """R4-4 + R5-1: real 2-layer start_new_session worker -> CLI -> grandchild; --dry-run sends 0 signals; --force kills all layers and ignores other data_dir."""
    project = tmp_path / "proj"
    project.mkdir()
    data_dir = tmp_path / "state"
    data_dir.mkdir(exist_ok=True)
    other_data = tmp_path / "other_state"
    other_data.mkdir()

    md_target = tmp_path / "m_target"
    md_other = tmp_path / "m_other"
    prod_venv = tmp_path / "prod_venv"
    (prod_venv / "bin").mkdir(parents=True)
    (prod_venv / "bin/python").symlink_to(Path(sys.executable))

    # Fake L1 serve daemon process (so verify_port_ownership checks a real /proc/<pid>!)
    fake_serve = subprocess.Popen(
        [
            str(prod_venv / "bin/python"),
            "-c",
            "import time; time.sleep(60)",
            "agent-hub",
            "serve",
            "--data-dir",
            str(data_dir),
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    target_worker = _spawn_fake_l1_worker(
        tmp_path,
        project=project,
        data_dir=data_dir,
        marker_dir=md_target,
        ignore_sigterm=True,
        spawn_two_layer_cli=True,
    )
    other_worker = _spawn_fake_l1_worker(
        tmp_path,
        project=project,
        data_dir=other_data,
        marker_dir=md_other,
        ignore_sigterm=True,
        spawn_two_layer_cli=False,
    )

    all_pids: list[int] = [fake_serve.pid, target_worker.pid, other_worker.pid]
    try:
        w_pid, w_pgid = map(int, _wait_file(md_target / "worker.pid").split(","))
        c_pid, c_pgid = map(int, _wait_file(md_target / "cli.pid").split(","))
        g_pid, g_pgid = map(int, _wait_file(md_target / "grandchild.pid").split(","))
        ow_pid, _ = map(int, _wait_file(md_other / "worker.pid").split(","))
        all_pids.extend([c_pid, g_pid])

        # Verify REAL two-layer independent process groups!
        assert w_pid == w_pgid
        assert c_pid == c_pgid
        assert c_pgid != w_pgid, "CLI must be in its own independent process group (R5-1)"
        assert g_pgid == c_pgid

        order: list[str] = []
        dry_signals: list[tuple[str, int, int]] = []
        restarted = [False]

        def fake_cmd(argv: list[str]):
            if argv[0] == "git":
                return _cp(stdout="b2edee5abcde\n" if "rev-parse" in argv else "")
            if argv == ["systemctl", "--user", "is-active", "agent-hub.service"]:
                return _cp(stdout="active\n")
            if argv == [
                "systemctl",
                "--user",
                "show",
                "-p",
                "MainPID",
                "--value",
                "agent-hub.service",
            ]:
                return _cp(stdout=f"{fake_serve.pid}\n")
            if argv == ["ss", "-ltnp", "sport = :49222"]:
                return _cp(
                    stdout=f'LISTEN 0 128 127.0.0.1:49222 0.0.0.0:* users:(("python",pid={fake_serve.pid},fd=3))\n'
                )
            if argv == ["systemctl", "--user", "restart", "agent-hub.service"]:
                order.append("restart")
                restarted[0] = True
                return _cp()
            raise AssertionError(f"Unexpected cmd {argv}")

        def fake_http(_m: str, url: str, _h: dict[str, str] | None, _t: float):
            if url.endswith("/api/health"):
                if not restarted[0]:
                    return 404, None
                return 200, {
                    "status": "ok",
                    "draining": False,
                    "active_ops": 0,
                    "pending_finishes": 0,
                    "version": "0.1.0",
                    "commit": "b2edee5abcde",
                    "boot_id": "boot-l2-new",
                    "pid": fake_serve.pid + 10000,
                }
            raise AssertionError(url)

        # 1. --migrate-l1 --dry-run MUST report all layers & owned_pgids and send ZERO signals!
        dry_out = io.StringIO()
        dry_env = ReleaseEnv(
            root=tmp_path,
            prod_venv=prod_venv,
            data_dir=data_dir,
            port=49222,
            run_cmd=fake_cmd,
            http_request=fake_http,
            install_fn=lambda *_: (_ for _ in ()).throw(AssertionError("dry-run must not install")),
            kill_pid=lambda p, s: dry_signals.append(("kill", p, s)),
            kill_pgid=lambda g, s: dry_signals.append(("killpg", g, s)),
            out=dry_out,
            err=io.StringIO(),
        )
        assert (
            release.execute_release(
                dry_env, migrate_l1=True, force=True, restart=True, dry_run=True
            )
            == 0
        )
        dry_text = dry_out.getvalue()
        assert "[DRY-RUN] 模式：首次 L1 -> L2 维护窗口升级" in dry_text
        assert str(w_pid) in dry_text and str(c_pid) in dry_text and str(g_pid) in dry_text
        assert str(ow_pid) not in dry_text
        assert dry_signals == []
        assert _pid_alive(w_pid) and _pid_alive(c_pid) and _pid_alive(g_pid)

        # 2. Real --migrate-l1 --force --restart converges BOTH independent PGIDs + grandchild!
        def real_kill_pgid(pgid: int, sig: int) -> None:
            order.append(f"killpg:{pgid}:{sig}")
            os.killpg(pgid, sig)

        def real_kill_pid(pid: int, sig: int) -> None:
            order.append(f"kill:{pid}:{sig}")
            os.kill(pid, sig)

        def fake_install(_c: str, _r: Path, venv: Path) -> str:
            order.append("install")
            return str(venv / "pkg")

        run_out, run_err = io.StringIO(), io.StringIO()
        real_env = ReleaseEnv(
            root=tmp_path,
            prod_venv=prod_venv,
            data_dir=data_dir,
            port=49222,
            run_cmd=fake_cmd,
            http_request=fake_http,
            install_fn=fake_install,
            kill_pid=real_kill_pid,
            kill_pgid=real_kill_pgid,
            sigterm_grace_sec=0.35,
            recheck_timeout_sec=3.0,
            out=run_out,
            err=run_err,
        )
        rc = release.execute_release(real_env, migrate_l1=True, force=True, restart=True)
        assert rc == 0

        # Reap direct children so zombies clear before checking
        target_worker.wait(timeout=3)
        assert not _pid_alive(w_pid)
        assert not _pid_alive(c_pid), "Layer-2 independent-PGID CLI MUST be terminated"
        assert not _pid_alive(g_pid), "Layer-3 grandchild MUST be terminated"
        # Unrelated worker belonging to other_data MUST remain untouched!
        assert _pid_alive(ow_pid)
        # Strict phase ordering: install BEFORE any signal, restart AFTER signals!
        assert order[0] == "install"
        assert order[-1] == "restart"
        # Both independent PGIDs (worker AND Layer-2 CLI) MUST receive SIGTERM on Round 1 AND SIGKILL on Round 2!
        assert f"killpg:{w_pgid}:{int(signal.SIGTERM)}" in order
        assert f"killpg:{c_pgid}:{int(signal.SIGTERM)}" in order
        assert f"killpg:{w_pgid}:{int(signal.SIGKILL)}" in order
        assert f"killpg:{c_pgid}:{int(signal.SIGKILL)}" in order
        assert "重连所有旧 MCP" in run_out.getvalue()
    finally:
        _cleanup_pids(all_pids)
        for p in (fake_serve, target_worker, other_worker):
            try:
                p.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass


def test_migrate_l1_step3a_wait_and_hard_recheck_refuses_restart_on_survivor(tmp_path):
    """Step 3A waits for clean exit without signaling; Step 3B hard recheck refuses restart if any process survives."""
    project = tmp_path / "proj"
    project.mkdir()
    data_dir = tmp_path / "state"
    data_dir.mkdir(exist_ok=True)
    prod_venv = tmp_path / "prod_venv"
    (prod_venv / "bin").mkdir(parents=True)
    (prod_venv / "bin/python").symlink_to(Path(sys.executable))

    fake_serve = subprocess.Popen(
        [
            str(prod_venv / "bin/python"),
            "-c",
            "import time; time.sleep(60)",
            "agent-hub",
            "serve",
            "--data-dir",
            str(data_dir),
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    md_fast = tmp_path / "m_fast"
    fast_worker = _spawn_fake_l1_worker(
        tmp_path,
        project=project,
        data_dir=data_dir,
        marker_dir=md_fast,
        ignore_sigterm=False,
        spawn_two_layer_cli=False,
        auto_exit_sec=0.25,
    )
    pids = [fake_serve.pid, fast_worker.pid]
    try:
        _wait_file(md_fast / "worker.pid")
        restarted = [False]
        signals: list[tuple[str, int, int]] = []

        def fake_cmd(argv: list[str]):
            if argv[0] == "git":
                return _cp(stdout="aabbccdd1122\n" if "rev-parse" in argv else "")
            if argv == ["systemctl", "--user", "is-active", "agent-hub.service"]:
                return _cp(stdout="active\n")
            if argv == [
                "systemctl",
                "--user",
                "show",
                "-p",
                "MainPID",
                "--value",
                "agent-hub.service",
            ]:
                return _cp(stdout=f"{fake_serve.pid}\n")
            if argv == ["ss", "-ltnp", "sport = :49223"]:
                return _cp(
                    stdout=f'LISTEN 0 128 127.0.0.1:49223 0.0.0.0:* users:(("python",pid={fake_serve.pid},fd=3))\n'
                )
            if argv == ["systemctl", "--user", "restart", "agent-hub.service"]:
                restarted[0] = True
                return _cp()
            raise AssertionError(argv)

        env = ReleaseEnv(
            root=tmp_path,
            prod_venv=prod_venv,
            data_dir=data_dir,
            port=49223,
            run_cmd=fake_cmd,
            http_request=lambda _m, _u, _h, _t: (
                (
                    200,
                    {
                        "status": "ok",
                        "draining": False,
                        "active_ops": 0,
                        "pending_finishes": 0,
                        "version": "0.1.0",
                        "commit": "aabbccdd1122",
                        "boot_id": "boot-step3a-new",
                        "pid": fake_serve.pid + 10000,
                    },
                )
                if restarted[0]
                else (404, None)
            ),
            install_fn=lambda _c, _r, v: str(v / "pkg"),
            kill_pid=lambda p, s: signals.append(("kill", p, s)),
            kill_pgid=lambda g, s: signals.append(("killpg", g, s)),
            poll_interval_sec=0.05,
            out=io.StringIO(),
            err=io.StringIO(),
        )
        # Reap fast_worker asynchronously in background so it exits cleanly (no zombie)
        rc = release.execute_release(
            env, migrate_l1=True, force=False, restart=True, wait_timeout=5.0
        )
        fast_worker.wait(timeout=3)
        assert rc == 0
        assert signals == []
        assert restarted[0] is True

        # Now test Step 3B hard recheck refusal when a process refuses to die (simulated via no-op kill)
        fake_proc = tmp_path / "survivor_proc"
        fake_proc.mkdir()
        _write_fake_proc(
            fake_proc,
            fake_serve.pid,
            ppid=1,
            pgid=fake_serve.pid,
            starttime=777,
            cmdline=(
                str(prod_venv / "bin/python"),
                "-c",
                "x",
                "agent-hub",
                "serve",
                "--data-dir",
                str(data_dir),
            ),
        )
        _write_fake_proc(
            fake_proc,
            88001,
            ppid=1,
            pgid=88001,
            starttime=888,
            cmdline=(
                str(prod_venv / "bin/python"),
                "-I",
                "-m",
                "agent_hub.biz.worker",
                str(project),
                str(data_dir),
                "agt_s",
                "turn_s",
            ),
        )
        restarted[0] = False
        now = [0.0]
        env_surv = ReleaseEnv(
            root=tmp_path,
            prod_venv=prod_venv,
            data_dir=data_dir,
            port=49223,
            proc_root=fake_proc,
            run_cmd=fake_cmd,
            http_request=lambda _m, _u, _h, _t: (404, None),
            install_fn=lambda _c, _r, v: str(v / "pkg"),
            kill_pid=lambda _p, _s: None,
            kill_pgid=lambda _g, _s: None,
            clock=lambda: now[0],
            sleep=lambda dt: now.__setitem__(0, now[0] + max(dt, 0.2)),
            sigterm_grace_sec=0.5,
            recheck_timeout_sec=0.6,
            out=io.StringIO(),
            err=io.StringIO(),
        )
        with pytest.raises(ReleaseError, match="仍有残留进程"):
            release.execute_release(env_surv, migrate_l1=True, force=True, restart=True)
        assert restarted[0] is False, "MUST refuse to restart service while any survivor remains"
    finally:
        _cleanup_pids(pids)
        for p in (fake_serve, fast_worker):
            try:
                p.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass


def test_fingerprint_mismatch_prevents_pid_reuse_collateral_kill(tmp_path):
    """Strict (pid, starttime, cmdline) guard: PID reused with new starttime or cmdline is NEVER signaled."""
    project = tmp_path / "proj"
    project.mkdir()
    data_dir = tmp_path / "state"
    data_dir.mkdir(exist_ok=True)
    fake_proc = tmp_path / "fp_proc"
    fake_proc.mkdir()

    # Worker 61001 (pgid 61001) -> Layer 2 CLI 61002 (pgid 61002) -> Layer 3 child 61003 (pgid 61002)
    _write_fake_proc(
        fake_proc,
        61001,
        ppid=1,
        pgid=61001,
        starttime=1001,
        cmdline=(
            "/venv/bin/python",
            "-I",
            "-m",
            "agent_hub.biz.worker",
            str(project),
            str(data_dir),
            "a1",
            "t1",
        ),
    )
    _write_fake_proc(
        fake_proc,
        61002,
        ppid=61001,
        pgid=61002,
        starttime=2002,
        cmdline=("/usr/bin/agy", "acp", "--stdio"),
    )
    _write_fake_proc(
        fake_proc,
        61003,
        ppid=61002,
        pgid=61002,
        starttime=3003,
        cmdline=("/usr/bin/node", "helper.js"),
    )

    roots, tracked, owned_pgids = release.discover_worker_tree(fake_proc, data_dir)
    assert roots == [61001]
    assert set(tracked) == {61001, 61002, 61003}
    assert owned_pgids == {61001, 61002}

    # Case 1: PID 61002 is reused with a DIFFERENT starttime before signaling!
    _write_fake_proc(
        fake_proc,
        61002,
        ppid=1,
        pgid=61002,
        starttime=99999,
        cmdline=("/usr/bin/agy", "acp", "--stdio"),
    )
    # Case 2: PID 61003 keeps starttime=3003 but has a DIFFERENT cmdline!
    _write_fake_proc(
        fake_proc,
        61003,
        ppid=1,
        pgid=61003,
        starttime=3003,
        cmdline=("/usr/bin/innocent-daemon", "--serve"),
    )

    sent: list[tuple[str, int, int]] = []
    env = ReleaseEnv(
        root=tmp_path,
        prod_venv=tmp_path / "venv",
        data_dir=data_dir,
        proc_root=fake_proc,
        kill_pid=lambda p, s: sent.append(("kill", p, s)),
        kill_pgid=lambda g, s: sent.append(("killpg", g, s)),
        out=io.StringIO(),
        err=io.StringIO(),
    )
    release._signal_verified_targets(env, tracked, owned_pgids, signal.SIGTERM)

    # ONLY unchanged 61001 may be signaled; mismatched 61002 & 61003 MUST receive ZERO signals!
    assert ("killpg", 61001, signal.SIGTERM) in sent
    assert ("kill", 61001, signal.SIGTERM) in sent
    assert not any(target == 61002 for _, target, _ in sent)
    assert not any(target == 61003 for _, target, _ in sent)

    # Case 3: PID 61002 exits on SIGTERM and is reused BEFORE SIGKILL in full Step 3B convergence!
    fake_proc2 = tmp_path / "fp_proc2"
    fake_proc2.mkdir()
    _write_fake_proc(
        fake_proc2,
        71001,
        ppid=1,
        pgid=71001,
        starttime=1111,
        cmdline=(
            "/venv/bin/python",
            "-I",
            "-m",
            "agent_hub.biz.worker",
            str(project),
            str(data_dir),
            "a1",
            "t1",
        ),
    )
    _write_fake_proc(
        fake_proc2,
        71002,
        ppid=71001,
        pgid=71002,
        starttime=2222,
        cmdline=("/usr/bin/codex", "app-server"),
    )

    sent2: list[tuple[str, int, int]] = []
    now = [0.0]

    def sim_kill_pgid(pgid: int, sig: int) -> None:
        sent2.append(("killpg", pgid, sig))
        if pgid == 71002 and sig == signal.SIGTERM:
            # 71002 exits on SIGTERM and PID 71002 is immediately reused by an unrelated process!
            _write_fake_proc(
                fake_proc2,
                71002,
                ppid=1,
                pgid=71002,
                starttime=88888,
                cmdline=("/usr/bin/unrelated-app",),
            )
        if pgid == 71001 and sig == signal.SIGKILL:
            for f in (fake_proc2 / "71001").iterdir():
                f.unlink()
            (fake_proc2 / "71001").rmdir()

    def sim_kill_pid(pid: int, sig: int) -> None:
        sent2.append(("kill", pid, sig))

    env2 = ReleaseEnv(
        root=tmp_path,
        prod_venv=tmp_path / "venv",
        data_dir=data_dir,
        proc_root=fake_proc2,
        kill_pid=sim_kill_pid,
        kill_pgid=sim_kill_pgid,
        clock=lambda: now[0],
        sleep=lambda dt: now.__setitem__(0, now[0] + max(dt, 0.2)),
        sigterm_grace_sec=0.4,
        recheck_timeout_sec=1.0,
        out=io.StringIO(),
        err=io.StringIO(),
    )
    release._converge_legacy_workers(env2, force=True, wait_timeout=5.0)
    assert ("killpg", 71002, signal.SIGTERM) in sent2
    assert not any(t == 71002 and s == signal.SIGKILL for _, t, s in sent2)
    assert ("killpg", 71001, signal.SIGKILL) in sent2

    # Case 4: /proc/<pid>/stat comm containing spaces & parentheses parses cleanly
    _write_fake_proc(
        fake_proc,
        61099,
        ppid=61001,
        pgid=61099,
        starttime=445566,
        comm="Web (Content) Worker",
        cmdline=("/usr/bin/chrome", "--headless"),
    )
    parsed = release.read_proc(fake_proc, 61099)
    assert parsed is not None
    assert (parsed.pid, parsed.ppid, parsed.pgid, parsed.starttime) == (61099, 61001, 61099, 445566)


def test_f1_4_drain_timeout_recovers_and_resume_503_fails_on_real_serve(paths, tmp_path):
    """F1-4: real isolated serve daemon — uncertain drain timeout resumes & verifies draining=false;
    resume 503 or unverified draining=true fails loudly with manual recovery steps."""
    proc, port = start_test_serve(paths)
    empty_proc = tmp_path / "empty_proc"
    empty_proc.mkdir()
    try:
        commit = "f14aabbccdd00112233445566778899aabbccdd0"

        def git_cmd(argv: list[str]):
            if argv[0] == "git":
                return _cp(stdout=f"{commit}\n" if "rev-parse" in argv else "")
            raise AssertionError(f"Unexpected cmd {argv}")

        # 4a: drain ACTUALLY applies on the real server, then response times out!
        seen_paths: list[str] = []

        def timeout_after_real_drain(
            method: str, url: str, headers: dict[str, str] | None, timeout: float
        ):
            seen_paths.append(f"{method} {url}")
            res = release._default_http_request(method, url, headers, timeout)
            if url.endswith("/internal/admin/drain"):
                assert res[0] == 200 and res[1] is not None and res[1]["draining"] is True
                raise TimeoutError("simulated read timeout after drain took effect")
            return res

        err_4a = io.StringIO()
        env_4a = ReleaseEnv(
            root=ROOT,
            prod_venv=tmp_path / "venv",
            data_dir=paths.data,
            port=port,
            proc_root=empty_proc,
            http_request=timeout_after_real_drain,
            run_cmd=git_cmd,
            install_fn=lambda *_: (_ for _ in ()).throw(AssertionError("must not install")),
            out=io.StringIO(),
            err=err_4a,
        )
        with pytest.raises(ReleaseError, match="排空状态未知"):
            release.execute_release(env_4a, restart=True, wait_timeout=5.0)
        assert any(p.endswith("/internal/admin/resume") for p in seen_paths)
        assert "draining=false 已核实" in err_4a.getvalue()
        st, h = release._default_http_request(
            "GET", f"http://127.0.0.1:{port}/api/health", None, 2.0
        )
        assert st == 200 and h is not None and h["draining"] is False

        # 4b: non-restart path where POST /internal/admin/resume returns 503 leaving real serve draining=true!
        def resume_returns_503(
            method: str, url: str, headers: dict[str, str] | None, timeout: float
        ):
            if url.endswith("/internal/admin/resume"):
                return 503, {"error": {"code": "UNAVAILABLE", "message": "injected 503"}}
            return release._default_http_request(method, url, headers, timeout)

        err_4b = io.StringIO()
        env_4b = ReleaseEnv(
            root=ROOT,
            prod_venv=tmp_path / "venv",
            data_dir=paths.data,
            port=port,
            proc_root=empty_proc,
            http_request=resume_returns_503,
            run_cmd=git_cmd,
            install_fn=lambda _c, _r, v: str(v / "pkg"),
            out=io.StringIO(),
            err=err_4b,
        )
        with pytest.raises(ReleaseError) as exc_4b:
            release.execute_release(env_4b, restart=False, wait_timeout=5.0)
        assert "503" in str(exc_4b.value)
        assert "/internal/admin/resume" in str(exc_4b.value)
        assert "/api/health" in str(exc_4b.value)
        assert "人工恢复步骤" in err_4b.getvalue()
        # Confirm server really was left draining (503 did not un-drain), then restore cleanly.
        st_d, h_d = release._default_http_request(
            "GET", f"http://127.0.0.1:{port}/api/health", None, 2.0
        )
        assert st_d == 200 and h_d is not None and h_d["draining"] is True
        tok = (paths.data / "service.token").read_text(encoding="utf-8").strip()
        st_r, _ = release._default_http_request(
            "POST",
            f"http://127.0.0.1:{port}/internal/admin/resume",
            {"X-Agent-Token": tok},
            2.0,
        )
        assert st_r == 200

        # 4c: resume returns 200 (lied!), yet GET /api/health still shows draining=True!
        def resume_lies_200(method: str, url: str, headers: dict[str, str] | None, timeout: float):
            if url.endswith("/internal/admin/resume"):
                return 200, {"status": "ok", "draining": False}
            return release._default_http_request(method, url, headers, timeout)

        err_4c = io.StringIO()
        env_4c = ReleaseEnv(
            root=ROOT,
            prod_venv=tmp_path / "venv",
            data_dir=paths.data,
            port=port,
            proc_root=empty_proc,
            http_request=resume_lies_200,
            run_cmd=git_cmd,
            install_fn=lambda _c, _r, v: str(v / "pkg"),
            out=io.StringIO(),
            err=err_4c,
        )
        with pytest.raises(ReleaseError, match="未确认 draining=false"):
            release.execute_release(env_4c, restart=False, wait_timeout=5.0)
        assert "人工恢复步骤" in err_4c.getvalue()
        st_r2, _ = release._default_http_request(
            "POST",
            f"http://127.0.0.1:{port}/internal/admin/resume",
            {"X-Agent-Token": tok},
            2.0,
        )
        assert st_r2 == 200

        # 4d: wait timeout when resume ALSO returns 503 must NOT falsely say "已自动恢复接单"!
        now = [0.0]

        def busy_and_resume_503(_m: str, url: str, _h: dict[str, str] | None, _t: float):
            if url.endswith("/api/health"):
                return 200, {
                    "status": "ok",
                    "draining": True,
                    "active_ops": 1,
                    "pending_finishes": 0,
                    "boot_id": "b1",
                    "pid": 100,
                }
            if url.endswith("/internal/admin/drain"):
                return 200, {
                    "status": "ok",
                    "draining": True,
                    "active_ops": 1,
                    "pending_finishes": 0,
                    "boot_id": "b1",
                    "pid": 100,
                }
            if url.endswith("/internal/admin/resume"):
                return 503, {"error": {"code": "UNAVAILABLE"}}
            raise AssertionError(url)

        env_4d = ReleaseEnv(
            root=ROOT,
            prod_venv=tmp_path / "venv",
            data_dir=paths.data,
            port=port,
            proc_root=empty_proc,
            http_request=busy_and_resume_503,
            run_cmd=git_cmd,
            install_fn=lambda *_: (_ for _ in ()).throw(AssertionError("must not install")),
            clock=lambda: now[0],
            sleep=lambda dt: now.__setitem__(0, now[0] + max(dt, 0.5)),
            out=io.StringIO(),
            err=io.StringIO(),
        )
        with pytest.raises(ReleaseError) as exc_4d:
            release.execute_release(env_4d, restart=True, wait_timeout=1.0)
        msg_4d = str(exc_4d.value)
        assert "已自动恢复接单" not in msg_4d
        assert "自动恢复接单失败" in msg_4d
        assert "人工恢复步骤" in msg_4d
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def test_f1_5_migrate_l1_refuses_already_l2_and_mismatched_data_dir(paths, tmp_path):
    """F1-5: --migrate-l1 rejects already-running L2 (even with pending_finishes=1) and enforces effective data_dir."""
    prod_venv = tmp_path / "prod_venv"
    (prod_venv / "bin").mkdir(parents=True)
    (prod_venv / "bin/python").symlink_to(Path(sys.executable))
    data_dir = tmp_path / "state"
    data_dir.mkdir(exist_ok=True)
    other_data = tmp_path / "other_state"
    other_data.mkdir()

    fake_proc = tmp_path / "fake_proc"
    fake_proc.mkdir()
    _write_fake_proc(
        fake_proc,
        5510,
        ppid=1,
        pgid=5510,
        starttime=12345,
        cmdline=(
            str(prod_venv / "bin/python"),
            "-m",
            "agent_hub",
            "serve",
            "--port",
            "49130",
            "--data-dir",
            str(data_dir),
        ),
    )

    def make_cmd(main_pid: int, *, unit_env: str = "", unit_wd: str = ""):
        def fake_cmd(argv: list[str]):
            if argv[0] == "git":
                return _cp(stdout="abcdef0123456789\n" if "rev-parse" in argv else "")
            if argv == ["systemctl", "--user", "is-active", "agent-hub.service"]:
                return _cp(stdout="active\n")
            if argv == [
                "systemctl",
                "--user",
                "show",
                "-p",
                "MainPID",
                "--value",
                "agent-hub.service",
            ]:
                return _cp(stdout=f"{main_pid}\n")
            if argv == [
                "systemctl",
                "--user",
                "show",
                "-p",
                "Environment",
                "--value",
                "agent-hub.service",
            ]:
                return _cp(stdout=unit_env + ("\n" if unit_env else ""))
            if argv == [
                "systemctl",
                "--user",
                "show",
                "-p",
                "WorkingDirectory",
                "--value",
                "agent-hub.service",
            ]:
                return _cp(stdout=unit_wd + ("\n" if unit_wd else ""))
            if argv == ["ss", "-ltnp", "sport = :49130"]:
                return _cp(
                    stdout=f'LISTEN 0 128 127.0.0.1:49130 0.0.0.0:* users:(("python",pid={main_pid},fd=3))\n'
                )
            if argv == ["systemctl", "--user", "restart", "agent-hub.service"]:
                raise AssertionError("MUST NOT restart when precondition fails")
            raise AssertionError(argv)

        return fake_cmd

    # 5a-1: Simulated L2 with pending_finishes=1 -> --migrate-l1 --restart MUST be refused!
    env_l2 = ReleaseEnv(
        root=tmp_path,
        prod_venv=prod_venv,
        data_dir=data_dir,
        port=49130,
        proc_root=fake_proc,
        run_cmd=make_cmd(5510),
        http_request=lambda _m, _u, _h, _t: (
            200,
            {
                "status": "ok",
                "draining": False,
                "active_ops": 0,
                "pending_finishes": 1,
                "version": "0.1.0",
                "commit": "oldcommit",
                "boot_id": "b-old",
                "pid": 5510,
            },
        ),
        install_fn=lambda *_: (_ for _ in ()).throw(AssertionError("must not install")),
        out=io.StringIO(),
        err=io.StringIO(),
    )
    with pytest.raises(ReleaseError, match="已运行 L2 服务"):
        release.execute_release(env_l2, migrate_l1=True, restart=True)

    # 5a-2: Real isolated L2 serve daemon -> --migrate-l1 --restart MUST be refused!
    proc, port = start_test_serve(paths)
    try:
        env_real_l2 = ReleaseEnv(
            root=ROOT,
            prod_venv=prod_venv,
            data_dir=paths.data,
            port=port,
            run_cmd=make_cmd(proc.pid),
            install_fn=lambda *_: (_ for _ in ()).throw(AssertionError("must not install")),
            out=io.StringIO(),
            err=io.StringIO(),
        )
        with pytest.raises(ReleaseError, match="改用常规发布"):
            release.execute_release(env_real_l2, migrate_l1=True, restart=True)
    finally:
        proc.terminate()
        proc.wait(timeout=10)

    # 5b-1: Explicit --data-dir mismatch in cmdline -> refused before install/restart!
    env_bad_dir = ReleaseEnv(
        root=tmp_path,
        prod_venv=prod_venv,
        data_dir=other_data,
        port=49130,
        proc_root=fake_proc,
        run_cmd=make_cmd(5510),
        http_request=lambda _m, _u, _h, _t: (404, None),
        install_fn=lambda *_: (_ for _ in ()).throw(AssertionError("must not install")),
        out=io.StringIO(),
        err=io.StringIO(),
    )
    with pytest.raises(ReleaseError, match="实际生效的数据目录"):
        release.execute_release(env_bad_dir, migrate_l1=True, restart=True)

    # 5b-2: Omitted --data-dir resolved via /proc/<pid>/environ HOME (mismatch rejected, match accepted)
    home_a = tmp_path / "home_a"
    home_b = tmp_path / "home_b"
    state_a = home_a / ".local/state/agent-hub"
    state_b = home_b / ".local/state/agent-hub"
    state_a.mkdir(parents=True)
    state_b.mkdir(parents=True)
    _write_fake_proc(
        fake_proc,
        5511,
        ppid=1,
        pgid=5511,
        starttime=12346,
        cmdline=(str(prod_venv / "bin/python"), "-m", "agent_hub", "serve", "--port", "49130"),
        environ={"HOME": str(home_a), "PATH": "/usr/bin"},
    )
    env_home_mismatch = ReleaseEnv(
        root=tmp_path,
        prod_venv=prod_venv,
        data_dir=state_b,
        port=49130,
        proc_root=fake_proc,
        run_cmd=make_cmd(5511),
        out=io.StringIO(),
        err=io.StringIO(),
    )
    with pytest.raises(ReleaseError, match="实际生效的数据目录"):
        release.verify_port_ownership(env_home_mismatch)

    env_home_match = ReleaseEnv(
        root=tmp_path,
        prod_venv=prod_venv,
        data_dir=state_a,
        port=49130,
        proc_root=fake_proc,
        run_cmd=make_cmd(5511),
        out=io.StringIO(),
        err=io.StringIO(),
    )
    pid_ok, _ = release.verify_port_ownership(env_home_match)
    assert pid_ok == 5511

    # 5b-3: Relative --data-dir resolved via /proc/<pid>/cwd symlink
    rel_base = tmp_path / "rel_cwd"
    rel_state = rel_base / "my_state"
    rel_state.mkdir(parents=True)
    _write_fake_proc(
        fake_proc,
        5512,
        ppid=1,
        pgid=5512,
        starttime=12347,
        cmdline=(
            str(prod_venv / "bin/python"),
            "-m",
            "agent_hub",
            "serve",
            "--data-dir=my_state",
        ),
        cwd=rel_base,
    )
    env_rel_ok = ReleaseEnv(
        root=tmp_path,
        prod_venv=prod_venv,
        data_dir=rel_state,
        port=49130,
        proc_root=fake_proc,
        run_cmd=make_cmd(5512),
        out=io.StringIO(),
        err=io.StringIO(),
    )
    assert release.verify_port_ownership(env_rel_ok)[0] == 5512

    # 5b-4: Omitted --data-dir with unreadable /proc/environ falls back to unit Environment; missing HOME rejected!
    _write_fake_proc(
        fake_proc,
        5513,
        ppid=1,
        pgid=5513,
        starttime=12348,
        cmdline=(str(prod_venv / "bin/python"), "-m", "agent_hub", "serve"),
    )
    env_unit_ok = ReleaseEnv(
        root=tmp_path,
        prod_venv=prod_venv,
        data_dir=state_a,
        port=49130,
        proc_root=fake_proc,
        run_cmd=make_cmd(5513, unit_env=f"HOME={home_a}"),
        out=io.StringIO(),
        err=io.StringIO(),
    )
    assert release.verify_port_ownership(env_unit_ok)[0] == 5513

    env_unknown_home = ReleaseEnv(
        root=tmp_path,
        prod_venv=prod_venv,
        data_dir=state_a,
        port=49130,
        proc_root=fake_proc,
        run_cmd=make_cmd(5513, unit_env=""),
        out=io.StringIO(),
        err=io.StringIO(),
    )
    with pytest.raises(ReleaseError, match="无法核实实际生效的数据目录"):
        release.verify_port_ownership(env_unknown_home)


def test_f1_5_post_restart_verification_failures_and_real_isolated_restart(paths, tmp_path):
    """F1-5: post-restart fails on non-zero pending_finishes, commit mismatch, or unchanged instance;
    succeeds end-to-end against two real isolated PEP-405 serve instances."""
    data_dir = tmp_path / "mock_state"
    data_dir.mkdir()
    (data_dir / "service.token").write_text("tok-v", encoding="utf-8")
    empty_proc = tmp_path / "empty_proc"
    empty_proc.mkdir()
    target_commit = "1234567890abcdef1234567890abcdef12345678"

    def run_case(post_health: dict[str, object]) -> tuple[ReleaseError, list[str]]:
        restarted = [False]
        draining = [False]
        events: list[str] = []
        now = [0.0]

        def fake_http(_m: str, url: str, _h: dict[str, str] | None, _t: float):
            if url.endswith("/api/health"):
                if restarted[0]:
                    return 200, dict(post_health)
                return 200, {
                    "status": "ok",
                    "draining": draining[0],
                    "active_ops": 0,
                    "pending_finishes": 0,
                    "version": "0.1.0",
                    "commit": "0000000000000000000000000000000000000000",
                    "boot_id": "boot-old",
                    "pid": 4001,
                }
            if url.endswith("/internal/admin/drain"):
                events.append("drain")
                draining[0] = True
                return 200, {
                    "status": "ok",
                    "draining": True,
                    "active_ops": 0,
                    "pending_finishes": 0,
                    "boot_id": "boot-old",
                    "pid": 4001,
                }
            if url.endswith("/internal/admin/resume"):
                events.append("resume")
                draining[0] = False
                return 200, {
                    "status": "ok",
                    "draining": False,
                    "active_ops": 0,
                    "pending_finishes": 0,
                }
            raise AssertionError(url)

        def fake_cmd(argv: list[str]):
            if argv[0] == "git":
                return _cp(stdout=f"{target_commit}\n" if "rev-parse" in argv else "")
            if argv == ["systemctl", "--user", "restart", "agent-hub.service"]:
                events.append("restart")
                restarted[0] = True
                return _cp()
            raise AssertionError(argv)

        env = ReleaseEnv(
            root=tmp_path,
            prod_venv=tmp_path / "venv",
            data_dir=data_dir,
            port=49131,
            proc_root=empty_proc,
            http_request=fake_http,
            run_cmd=fake_cmd,
            install_fn=lambda _c, _r, v: str(v / "pkg"),
            clock=lambda: now[0],
            sleep=lambda dt: now.__setitem__(0, now[0] + max(dt, 0.5)),
            health_wait_sec=1.5,
            out=io.StringIO(),
            err=io.StringIO(),
        )
        with pytest.raises(ReleaseError) as exc:
            release.execute_release(env, restart=True, wait_timeout=5.0)
        return exc.value, events

    # Case 1: pending_finishes > 0 after restart -> MUST fail!
    err_pending, _ = run_case(
        {
            "status": "ok",
            "draining": False,
            "active_ops": 0,
            "pending_finishes": 1,
            "version": "0.1.0",
            "commit": target_commit,
            "boot_id": "boot-new",
            "pid": 4002,
        }
    )
    assert "pending_finishes" in str(err_pending)

    # Case 2: commit mismatch after restart -> MUST fail!
    err_commit, _ = run_case(
        {
            "status": "ok",
            "draining": False,
            "active_ops": 0,
            "pending_finishes": 0,
            "version": "0.1.0",
            "commit": "wrongcommit99999999999999999999999999999",
            "boot_id": "boot-new",
            "pid": 4002,
        }
    )
    assert "提交不匹配" in str(err_commit)

    # Case 3: unchanged boot_id after restart (no-op restart!) -> MUST fail AND resume old instance!
    err_same, ev_same = run_case(
        {
            "status": "ok",
            "draining": False,
            "active_ops": 0,
            "pending_finishes": 0,
            "version": "0.1.0",
            "commit": target_commit,
            "boot_id": "boot-old",
            "pid": 4001,
        }
    )
    assert "boot_id 未变化" in str(err_same)
    assert "resume" in ev_same

    # Case 3b: L1 -> L2 migration with unchanged MainPID after restart MUST fail!
    l1_proc = tmp_path / "l1_same_pid_proc"
    l1_proc.mkdir()
    l1_venv = tmp_path / "l1_venv"
    (l1_venv / "bin").mkdir(parents=True)
    (l1_venv / "bin/python").symlink_to(Path(sys.executable))
    _write_fake_proc(
        l1_proc,
        5599,
        ppid=1,
        pgid=5599,
        starttime=5599,
        cmdline=(
            str(l1_venv / "bin/python"),
            "-m",
            "agent_hub",
            "serve",
            "--data-dir",
            str(data_dir),
        ),
    )
    l1_restarted = [False]
    l1_now = [0.0]

    def l1_cmd(argv: list[str]):
        if argv[0] == "git":
            return _cp(stdout=f"{target_commit}\n" if "rev-parse" in argv else "")
        if argv == ["systemctl", "--user", "is-active", "agent-hub.service"]:
            return _cp(stdout="active\n")
        if argv == [
            "systemctl",
            "--user",
            "show",
            "-p",
            "MainPID",
            "--value",
            "agent-hub.service",
        ]:
            return _cp(stdout="5599\n")
        if argv == ["ss", "-ltnp", "sport = :49132"]:
            return _cp(
                stdout='LISTEN 0 128 127.0.0.1:49132 0.0.0.0:* users:(("python",pid=5599,fd=3))\n'
            )
        if argv == ["systemctl", "--user", "restart", "agent-hub.service"]:
            l1_restarted[0] = True
            return _cp()
        raise AssertionError(argv)

    env_l1_same_pid = ReleaseEnv(
        root=tmp_path,
        prod_venv=l1_venv,
        data_dir=data_dir,
        port=49132,
        proc_root=l1_proc,
        run_cmd=l1_cmd,
        http_request=lambda _m, _u, _h, _t: (
            (
                200,
                {
                    "status": "ok",
                    "draining": False,
                    "active_ops": 0,
                    "pending_finishes": 0,
                    "version": "0.1.0",
                    "commit": target_commit,
                    "boot_id": "boot-x",
                    "pid": 5599,
                },
            )
            if l1_restarted[0]
            else (404, None)
        ),
        install_fn=lambda _c, _r, v: str(v / "pkg"),
        clock=lambda: l1_now[0],
        sleep=lambda dt: l1_now.__setitem__(0, l1_now[0] + max(dt, 0.5)),
        health_wait_sec=1.5,
        out=io.StringIO(),
        err=io.StringIO(),
    )
    with pytest.raises(ReleaseError, match="PID 未变化"):
        release.execute_release(env_l1_same_pid, migrate_l1=True, restart=True)

    # Case 4: Real isolated PEP-405 venv + two real agent-hub serve processes verifying boot_id, pid, commit!
    import socket

    iso_venv = tmp_path / "isolated_prod_venv"
    (iso_venv / "bin").mkdir(parents=True)
    sp = iso_venv / f"lib/python{sys.version_info.major}.{sys.version_info.minor}/site-packages"
    sp.mkdir(parents=True)
    base_py = Path(sys.executable).resolve()
    (iso_venv / "pyvenv.cfg").write_text(
        f"home = {base_py.parent}\ninclude-system-site-packages = false\n", encoding="utf-8"
    )
    iso_py = iso_venv / "bin/python"
    iso_py.symlink_to(base_py)
    dev_sp = (
        Path(sys.prefix)
        / f"lib/python{sys.version_info.major}.{sys.version_info.minor}/site-packages"
    )
    (sp / "wt.pth").write_text(f"{dev_sp}\n{ROOT / 'src'}\n", encoding="utf-8")

    old_commit = "0000000000000000000000000000000000000001"
    (iso_venv / "agent-hub-release").write_text(
        f"{old_commit}\n2026-12-13T00:00:00\n", encoding="utf-8"
    )

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]

    from conftest import TEST_ENTRY

    def launch_iso_serve() -> subprocess.Popen:
        child_env = {k: v for k, v in os.environ.items() if k != "AGENT_HUB_CHILD"}
        proc = subprocess.Popen(
            [
                str(iso_py),
                "-c",
                TEST_ENTRY,
                "serve",
                "--project",
                str(paths.project),
                "--port",
                str(port),
                "--data-dir",
                str(paths.data),
            ],
            env=child_env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise AssertionError(f"isolated serve exited early rc={proc.returncode}")
            try:
                st, payload = release._default_http_request(
                    "GET", f"http://127.0.0.1:{port}/api/health", None, 0.5
                )
                if st == 200 and payload and (paths.data / "service.token").is_file():
                    return proc
            except Exception:
                pass
            time.sleep(0.05)
        proc.terminate()
        raise AssertionError("isolated serve failed to become healthy")

    procs: list[subprocess.Popen] = [launch_iso_serve()]
    try:
        st1, h1 = release._default_http_request(
            "GET", f"http://127.0.0.1:{port}/api/health", None, 2.0
        )
        assert st1 == 200 and h1 is not None
        assert h1["commit"] == old_commit
        old_boot, old_pid = h1["boot_id"], h1["pid"]

        def fake_iso_install(commit: str, _root: Path, venv: Path) -> str:
            (venv / "agent-hub-release").write_text(
                f"{commit}\n2026-12-13T00:01:00\n", encoding="utf-8"
            )
            return str(venv / "lib/agent_hub/__init__.py")

        def fake_systemctl(argv: list[str]):
            if argv[0] == "git":
                return _cp(stdout=f"{target_commit}\n" if "rev-parse" in argv else "")
            if argv == ["systemctl", "--user", "restart", "agent-hub.service"]:
                procs[0].terminate()
                procs[0].wait(timeout=10)
                procs.append(launch_iso_serve())
                return _cp()
            raise AssertionError(argv)

        out = io.StringIO()
        env_iso = ReleaseEnv(
            root=ROOT,
            prod_venv=iso_venv,
            data_dir=paths.data,
            port=port,
            proc_root=empty_proc,
            run_cmd=fake_systemctl,
            install_fn=fake_iso_install,
            out=out,
            err=io.StringIO(),
        )
        assert release.execute_release(env_iso, restart=True, wait_timeout=10.0) == 0
        st2, h2 = release._default_http_request(
            "GET", f"http://127.0.0.1:{port}/api/health", None, 2.0
        )
        assert st2 == 200 and h2 is not None
        assert h2["commit"] == target_commit
        assert h2["boot_id"] != old_boot
        assert h2["pid"] != old_pid
        assert h2["draining"] is False and h2["pending_finishes"] == 0
    finally:
        for p in procs:
            if p.poll() is None:
                p.terminate()
                try:
                    p.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    p.kill()
                    p.wait(timeout=5)


def test_f1_6_cmdline_mutated_survivor_not_killed_and_refuses_restart(tmp_path):
    """F1-6: process keeping (pid, starttime) after exec/cmdline change is NEVER SIGKILLed AND NEVER treated as exited."""
    project = tmp_path / "proj"
    project.mkdir()
    data_dir = tmp_path / "state"
    data_dir.mkdir(exist_ok=True)
    prod_venv = tmp_path / "prod_venv"
    (prod_venv / "bin").mkdir(parents=True)
    (prod_venv / "bin/python").symlink_to(Path(sys.executable))

    fake_proc = tmp_path / "mut_proc"
    fake_proc.mkdir()
    _write_fake_proc(
        fake_proc,
        62000,
        ppid=1,
        pgid=62000,
        starttime=1000,
        cmdline=(
            str(prod_venv / "bin/python"),
            "-m",
            "agent_hub",
            "serve",
            "--port",
            "49135",
            "--data-dir",
            str(data_dir),
        ),
    )
    _write_fake_proc(
        fake_proc,
        62001,
        ppid=1,
        pgid=62001,
        starttime=1001,
        cmdline=(
            str(prod_venv / "bin/python"),
            "-I",
            "-m",
            "agent_hub.biz.worker",
            str(project),
            str(data_dir),
            "a1",
            "t1",
        ),
    )
    _write_fake_proc(
        fake_proc,
        62002,
        ppid=62001,
        pgid=62002,
        starttime=2002,
        cmdline=("/usr/bin/agy", "acp", "--stdio"),
    )

    sent: list[tuple[str, int, int]] = []
    restarted = [False]
    now = [0.0]

    def sim_kill_pgid(pgid: int, sig: int) -> None:
        sent.append(("killpg", pgid, sig))
        if pgid == 62001 and sig == signal.SIGTERM:
            # Worker 62001 exits cleanly on SIGTERM.
            for f in (fake_proc / "62001").iterdir():
                f.unlink()
            (fake_proc / "62001").rmdir()
        if pgid == 62002 and sig == signal.SIGTERM:
            # Independent-PGID CLI 62002 responds to SIGTERM by exec()ing another binary:
            # SAME pid=62002, SAME starttime=2002, DIFFERENT cmdline!
            _write_fake_proc(
                fake_proc,
                62002,
                ppid=1,
                pgid=62002,
                starttime=2002,
                cmdline=("/usr/bin/mutated-helper", "--still-alive"),
            )

    def sim_kill_pid(pid: int, sig: int) -> None:
        sent.append(("kill", pid, sig))

    def fake_cmd(argv: list[str]):
        if argv[0] == "git":
            return _cp(stdout="ff0011223344\n" if "rev-parse" in argv else "")
        if argv == ["systemctl", "--user", "is-active", "agent-hub.service"]:
            return _cp(stdout="active\n")
        if argv == [
            "systemctl",
            "--user",
            "show",
            "-p",
            "MainPID",
            "--value",
            "agent-hub.service",
        ]:
            return _cp(stdout="62000\n")
        if argv == ["ss", "-ltnp", "sport = :49135"]:
            return _cp(
                stdout='LISTEN 0 128 127.0.0.1:49135 0.0.0.0:* users:(("python",pid=62000,fd=3))\n'
            )
        if argv == ["systemctl", "--user", "restart", "agent-hub.service"]:
            restarted[0] = True
            return _cp()
        raise AssertionError(argv)

    env = ReleaseEnv(
        root=tmp_path,
        prod_venv=prod_venv,
        data_dir=data_dir,
        port=49135,
        proc_root=fake_proc,
        run_cmd=fake_cmd,
        http_request=lambda _m, _u, _h, _t: (404, None),
        install_fn=lambda _c, _r, v: str(v / "pkg"),
        kill_pid=sim_kill_pid,
        kill_pgid=sim_kill_pgid,
        clock=lambda: now[0],
        sleep=lambda dt: now.__setitem__(0, now[0] + max(dt, 0.2)),
        sigterm_grace_sec=0.4,
        recheck_timeout_sec=0.6,
        out=io.StringIO(),
        err=io.StringIO(),
    )
    with pytest.raises(ReleaseError) as exc:
        release.execute_release(env, migrate_l1=True, force=True, restart=True)
    assert "identity_changed=[62002]" in str(exc.value)
    assert restarted[0] is False, "MUST refuse restart when mutated survivor is still alive"
    assert ("killpg", 62002, signal.SIGTERM) in sent
    # After cmdline mutated, 62002 MUST NOT receive SIGKILL via killpg or kill!
    assert not any(target == 62002 and sig == signal.SIGKILL for _, target, sig in sent)

    # Also verify Step 3A (no --force) refuses to treat a cmdline-mutated tracked process as exited!
    step3a_proc = tmp_path / "mut_proc_3a"
    step3a_proc.mkdir()
    _write_fake_proc(
        step3a_proc,
        63001,
        ppid=1,
        pgid=63001,
        starttime=3001,
        cmdline=(
            str(prod_venv / "bin/python"),
            "-I",
            "-m",
            "agent_hub.biz.worker",
            str(project),
            str(data_dir),
            "a1",
            "t1",
        ),
    )
    _write_fake_proc(
        step3a_proc,
        63002,
        ppid=63001,
        pgid=63001,
        starttime=3002,
        cmdline=("/usr/bin/helper", "--v1"),
    )
    _, tracked_3a, pgids_3a = release.discover_worker_tree(step3a_proc, data_dir)
    # Member 63002 mutates cmdline while sharing pgid=63001 with leader 63001!
    _write_fake_proc(
        step3a_proc,
        63002,
        ppid=63001,
        pgid=63001,
        starttime=3002,
        cmdline=("/usr/bin/helper", "--v2-exec"),
    )
    sent_grp: list[tuple[str, int, int]] = []
    env_grp = ReleaseEnv(
        root=tmp_path,
        prod_venv=prod_venv,
        data_dir=data_dir,
        proc_root=step3a_proc,
        kill_pid=lambda p, s: sent_grp.append(("kill", p, s)),
        kill_pgid=lambda g, s: sent_grp.append(("killpg", g, s)),
        out=io.StringIO(),
        err=io.StringIO(),
    )
    release._signal_verified_targets(env_grp, tracked_3a, pgids_3a, signal.SIGKILL)
    # Shared PGID must NOT receive killpg (which would hit mutated 63002); only matched 63001 gets kill_pid!
    assert ("killpg", 63001, signal.SIGKILL) not in sent_grp
    assert ("kill", 63001, signal.SIGKILL) in sent_grp
    assert not any(t == 63002 for _, t, _ in sent_grp)
    assert release._partition_alive_tracked(step3a_proc, tracked_3a) == ([63001], [63002])


def test_f2_4_migrate_l1_kills_orphaned_cli_after_worker_exits_during_install(tmp_path):
    """F2-4: real 2-layer independent-PGID process tree; worker exits DURING install leaving orphaned CLI+grandchild.
    Migration MUST keep pre-install fingerprints, expand, converge orphaned CLI before restart (3B), and refuse restart on 3A timeout."""
    project = tmp_path / "proj"
    project.mkdir()
    data_dir = tmp_path / "state"
    data_dir.mkdir()
    prod_venv = tmp_path / "prod_venv"
    (prod_venv / "bin").mkdir(parents=True)
    (prod_venv / "bin/python").symlink_to(Path(sys.executable))

    fake_serve = subprocess.Popen(
        [
            str(prod_venv / "bin/python"),
            "-c",
            "import time; time.sleep(60)",
            "agent-hub",
            "serve",
            "--data-dir",
            str(data_dir),
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    md = tmp_path / "m_orphan"
    worker = _spawn_fake_l1_worker(
        tmp_path,
        project=project,
        data_dir=data_dir,
        marker_dir=md,
        ignore_sigterm=True,
        spawn_two_layer_cli=True,
    )
    all_pids: list[int] = [fake_serve.pid, worker.pid]
    try:
        w_pid, w_pgid = map(int, _wait_file(md / "worker.pid").split(","))
        c_pid, c_pgid = map(int, _wait_file(md / "cli.pid").split(","))
        g_pid, g_pgid = map(int, _wait_file(md / "grandchild.pid").split(","))
        all_pids.extend([c_pid, g_pid])
        assert w_pid == w_pgid and c_pid == c_pgid and c_pgid != w_pgid and g_pgid == c_pgid

        order: list[str] = []
        restarted = [False]
        target_commit = "f240011223344556677889900aabbccddeeff001"

        def fake_cmd(argv: list[str]):
            if argv[0] == "git":
                return _cp(stdout=f"{target_commit}\n" if "rev-parse" in argv else "")
            if argv == ["systemctl", "--user", "is-active", "agent-hub.service"]:
                return _cp(stdout="active\n")
            if argv == [
                "systemctl",
                "--user",
                "show",
                "-p",
                "MainPID",
                "--value",
                "agent-hub.service",
            ]:
                return _cp(stdout=f"{fake_serve.pid}\n")
            if argv == ["ss", "-ltnp", "sport = :49240"]:
                return _cp(
                    stdout=f'LISTEN 0 128 127.0.0.1:49240 0.0.0.0:* users:(("python",pid={fake_serve.pid},fd=3))\n'
                )
            if argv == ["systemctl", "--user", "restart", "agent-hub.service"]:
                # At restart time, orphaned CLI and grandchild MUST already be dead!
                assert not _pid_alive(c_pid), "Orphaned CLI was still alive when restart ran!"
                assert not _pid_alive(g_pid), (
                    "Orphaned grandchild was still alive when restart ran!"
                )
                order.append("restart")
                restarted[0] = True
                return _cp()
            raise AssertionError(argv)

        def fake_http(_m: str, url: str, _h: dict[str, str] | None, _t: float):
            if url.endswith("/api/health"):
                if not restarted[0]:
                    return 404, None
                return 200, {
                    "status": "ok",
                    "draining": False,
                    "active_ops": 0,
                    "pending_finishes": 0,
                    "version": "0.1.0",
                    "commit": target_commit,
                    "boot_id": "boot-f24-new",
                    "pid": fake_serve.pid + 10000,
                }
            raise AssertionError(url)

        def install_while_worker_exits(_c: str, _r: Path, venv: Path) -> str:
            order.append("install")
            # Worker dies during install, leaving independent-PGID CLI + grandchild reparented to PID 1!
            os.kill(w_pid, signal.SIGKILL)
            worker.wait(timeout=3)
            assert not _pid_alive(w_pid)
            assert _pid_alive(c_pid) and _pid_alive(g_pid)
            # Confirm a fresh root scan sees 0 workers (proving pre-install fingerprints are essential).
            fresh_roots, _, _ = release.discover_worker_tree(Path("/proc"), data_dir)
            assert fresh_roots == []
            return str(venv / "pkg")

        def real_kill_pgid(pgid: int, sig: int) -> None:
            order.append(f"killpg:{pgid}:{sig}")
            os.killpg(pgid, sig)

        def real_kill_pid(pid: int, sig: int) -> None:
            order.append(f"kill:{pid}:{sig}")
            os.kill(pid, sig)

        env = ReleaseEnv(
            root=tmp_path,
            prod_venv=prod_venv,
            data_dir=data_dir,
            port=49240,
            run_cmd=fake_cmd,
            http_request=fake_http,
            install_fn=install_while_worker_exits,
            kill_pid=real_kill_pid,
            kill_pgid=real_kill_pgid,
            sigterm_grace_sec=0.35,
            recheck_timeout_sec=3.0,
            out=io.StringIO(),
            err=io.StringIO(),
        )
        rc = release.execute_release(env, migrate_l1=True, force=True, restart=True)
        assert rc == 0
        assert not _pid_alive(c_pid)
        assert not _pid_alive(g_pid)
        assert order[0] == "install" and order[-1] == "restart"
        assert f"killpg:{c_pgid}:{int(signal.SIGTERM)}" in order
        assert f"killpg:{c_pgid}:{int(signal.SIGKILL)}" in order

        # Also verify Step 3A (force=False) refuses to proceed if worker exits during install leaving orphaned CLI!
        md2 = tmp_path / "m_orphan_3a"
        worker2 = _spawn_fake_l1_worker(
            tmp_path,
            project=project,
            data_dir=data_dir,
            marker_dir=md2,
            ignore_sigterm=True,
            spawn_two_layer_cli=True,
        )
        all_pids.append(worker2.pid)
        w2_pid, _ = map(int, _wait_file(md2 / "worker.pid").split(","))
        c2_pid, _ = map(int, _wait_file(md2 / "cli.pid").split(","))
        g2_pid, _ = map(int, _wait_file(md2 / "grandchild.pid").split(","))
        all_pids.extend([c2_pid, g2_pid])

        restarted[0] = False

        def install_kills_worker2(_c: str, _r: Path, venv: Path) -> str:
            os.kill(w2_pid, signal.SIGKILL)
            worker2.wait(timeout=3)
            return str(venv / "pkg")

        env_3a = ReleaseEnv(
            root=tmp_path,
            prod_venv=prod_venv,
            data_dir=data_dir,
            port=49240,
            run_cmd=fake_cmd,
            http_request=fake_http,
            install_fn=install_kills_worker2,
            poll_interval_sec=0.05,
            out=io.StringIO(),
            err=io.StringIO(),
        )
        with pytest.raises(ReleaseError) as exc_3a:
            release.execute_release(
                env_3a, migrate_l1=True, force=False, restart=True, wait_timeout=0.2
            )
        assert str(c2_pid) in str(exc_3a.value)
        assert restarted[0] is False
    finally:
        _cleanup_pids(all_pids)
        for p in (fake_serve, worker):
            try:
                p.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass


def test_f2_5_concurrent_release_blocked_by_flock_protects_drain_on_real_serve(paths, tmp_path):
    """F2-5: concurrent publisher targeting same instance fails immediately via flock without un-draining outer release;
    lock releases automatically after normal exit or SIGKILL crash."""
    proc, port = start_test_serve(paths)
    empty_proc = tmp_path / "empty_proc"
    empty_proc.mkdir()
    try:
        commit = "f250011223344556677889900aabbccddeeff002"
        symlink_data = tmp_path / "state_symlink"
        symlink_data.symlink_to(paths.data)
        inner_checked = [False]

        def outer_cmd(argv: list[str]):
            if argv[0] == "git":
                return _cp(stdout=f"{commit}\n" if "rev-parse" in argv else "")
            raise AssertionError(argv)

        def outer_install(_c: str, _r: Path, venv: Path) -> str:
            # Outer release has drained the real serve daemon and holds release.lock!
            st0, h0 = release._default_http_request(
                "GET", f"http://127.0.0.1:{port}/api/health", None, 2.0
            )
            assert st0 == 200 and h0 is not None and h0["draining"] is True

            # 1. Real separate OS process invoking scripts/release.py MUST fail immediately without resuming!
            sub = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "scripts/release.py"),
                    "--port",
                    str(port),
                    "--data-dir",
                    str(paths.data),
                    "--prod-venv",
                    str(tmp_path / "fake-venv"),
                    "--wait-timeout",
                    "5",
                ],
                cwd=ROOT,
                capture_output=True,
                text=True,
                timeout=10,
            )
            assert sub.returncode == 1
            assert "持有锁" in sub.stderr and "并发发布" in sub.stderr

            # Verify real server was NOT un-drained and STILL rejects new mutations with 503!
            import httpx

            st1, h1 = release._default_http_request(
                "GET", f"http://127.0.0.1:{port}/api/health", None, 2.0
            )
            assert st1 == 200 and h1 is not None and h1["draining"] is True
            mut_resp = httpx.post(
                f"http://127.0.0.1:{port}/api/agent/create",
                json={"backend": "codex", "params": {"name": "blocked-by-drain"}},
                timeout=2.0,
                trust_env=False,
            )
            assert mut_resp.status_code == 503
            assert mut_resp.json()["error"]["code"] == "SERVICE_DRAINING"

            # 2. Nested in-process release via symlinked data_dir MUST also fail immediately without HTTP calls!
            env_nested = ReleaseEnv(
                root=ROOT,
                prod_venv=tmp_path / "fake-venv",
                data_dir=symlink_data,
                port=port,
                proc_root=empty_proc,
                run_cmd=outer_cmd,
                http_request=lambda *_: (_ for _ in ()).throw(
                    AssertionError("blocked concurrent release must not issue HTTP calls")
                ),
                install_fn=lambda *_: (_ for _ in ()).throw(AssertionError("must not install")),
                out=io.StringIO(),
                err=io.StringIO(),
            )
            with pytest.raises(ReleaseError, match="持有锁"):
                release.execute_release(env_nested, restart=False, wait_timeout=5.0)

            # 3. Read-only --dry-run while outer holds lock MUST still succeed and see draining=True!
            dry_out = io.StringIO()
            env_dry = ReleaseEnv(
                root=ROOT,
                prod_venv=tmp_path / "fake-venv",
                data_dir=paths.data,
                port=port,
                proc_root=empty_proc,
                run_cmd=outer_cmd,
                install_fn=lambda *_: (_ for _ in ()).throw(
                    AssertionError("dry-run must not install")
                ),
                out=dry_out,
                err=io.StringIO(),
            )
            assert release.execute_release(env_dry, dry_run=True) == 0
            assert "draining=True" in dry_out.getvalue()

            st2, h2 = release._default_http_request(
                "GET", f"http://127.0.0.1:{port}/api/health", None, 2.0
            )
            assert st2 == 200 and h2 is not None and h2["draining"] is True
            inner_checked[0] = True
            return str(venv / "pkg")

        env_outer = ReleaseEnv(
            root=ROOT,
            prod_venv=tmp_path / "fake-venv",
            data_dir=paths.data,
            port=port,
            proc_root=empty_proc,
            run_cmd=outer_cmd,
            install_fn=outer_install,
            out=io.StringIO(),
            err=io.StringIO(),
        )
        assert release.execute_release(env_outer, restart=False, wait_timeout=5.0) == 0
        assert inner_checked[0] is True

        # After outer exits normally, server is resumed AND lock is released so next release succeeds!
        st3, h3 = release._default_http_request(
            "GET", f"http://127.0.0.1:{port}/api/health", None, 2.0
        )
        assert st3 == 200 and h3 is not None and h3["draining"] is False
        env_next = ReleaseEnv(
            root=ROOT,
            prod_venv=tmp_path / "fake-venv",
            data_dir=paths.data,
            port=port,
            proc_root=empty_proc,
            run_cmd=outer_cmd,
            install_fn=lambda _c, _r, v: str(v / "pkg"),
            out=io.StringIO(),
            err=io.StringIO(),
        )
        assert release.execute_release(env_next, restart=False, wait_timeout=5.0) == 0

        # 4. Unclean crash (SIGKILL) of a lock holder leaves NO stale lock blocking the next release!
        holder_ready = tmp_path / "lock_holder_ready"
        holder = subprocess.Popen(
            [
                sys.executable,
                "-c",
                "import fcntl, os, sys, time\n"
                "fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT, 0o600)\n"
                "fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
                "open(sys.argv[2], 'w').write('ready')\n"
                "time.sleep(60)\n",
                str(paths.data / "release.lock"),
                str(holder_ready),
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            _wait_file(holder_ready)
            with pytest.raises(ReleaseError, match="持有锁"):
                release.execute_release(env_next, restart=False, wait_timeout=5.0)
            os.kill(holder.pid, signal.SIGKILL)
            holder.wait(timeout=3)
        finally:
            if holder.poll() is None:
                os.kill(holder.pid, signal.SIGKILL)
                holder.wait(timeout=3)

        # Kernel automatically released flock on SIGKILL -> next release immediately succeeds!
        assert release.execute_release(env_next, restart=False, wait_timeout=5.0) == 0
    finally:
        proc.terminate()
        proc.wait(timeout=10)
