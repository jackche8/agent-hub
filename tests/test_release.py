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
) -> None:
    pdir = proc_root / str(pid)
    pdir.mkdir(parents=True, exist_ok=True)
    # Linux /proc/<pid>/stat: pid (comm) state ppid pgrp session ... field22=starttime (fields[19] after ')')
    tail = [state, str(ppid), str(pgid)] + ["0"] * 16 + [str(starttime), "0", "0"]
    (pdir / "stat").write_text(f"{pid} ({comm}) " + " ".join(tail) + "\n", encoding="utf-8")
    (pdir / "cmdline").write_bytes(b"\x00".join(s.encode("utf-8") for s in cmdline) + b"\x00")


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
    data_dir.mkdir()
    (data_dir / "service.token").write_text("tok-secret", encoding="utf-8")
    prod_venv = tmp_path / "prod-venv"

    events: list[str] = []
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
        },
        {
            "status": "ok",
            "draining": True,
            "active_ops": 0,
            "pending_finishes": 1,
            "running_turns": 0,
            "pooled_processes": 1,
            "version": "0.1.0",
        },
        {
            "status": "ok",
            "draining": True,
            "active_ops": 0,
            "pending_finishes": 0,
            "running_turns": 0,
            "pooled_processes": 0,
            "version": "0.1.0",
        },
        {
            "status": "ok",
            "draining": False,
            "active_ops": 0,
            "pending_finishes": 0,
            "running_turns": 0,
            "pooled_processes": 0,
            "version": "0.2.0",
        },
    ]
    state = {"idx": 0, "draining": False, "restarted": False}
    now = [0.0]

    def fake_http(method: str, url: str, headers: dict[str, str] | None, _timeout: float):
        if url.endswith("/api/health"):
            if state["restarted"]:
                return 200, health_seq[-1]
            cur = health_seq[min(state["idx"], len(health_seq) - 2)]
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
                return _cp(stdout="deadbeef1234567890\n")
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
    data_dir.mkdir()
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
                    "version": "0.2.0",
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
            }
        if url.endswith("/internal/admin/drain"):
            events.append("drain")
            return 200, {"status": "ok", "draining": True, "active_ops": 0, "pending_finishes": 2}
        if url.endswith("/internal/admin/resume"):
            events.append("resume")
            return 200, {"status": "ok", "draining": False, "active_ops": 0, "pending_finishes": 2}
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
    data_dir.mkdir()
    (data_dir / "service.token").write_text("tok-busy", encoding="utf-8")
    empty_proc = tmp_path / "empty_proc"
    empty_proc.mkdir()
    events: list[str] = []
    now = [0.0]

    def busy_http(_m: str, url: str, _h: dict[str, str] | None, _t: float):
        if url.endswith("/api/health"):
            return 200, {"status": "ok", "draining": True, "active_ops": 1, "pending_finishes": 0}
        if url.endswith("/internal/admin/drain"):
            events.append("drain")
            return 200, {"status": "ok", "draining": True, "active_ops": 1, "pending_finishes": 0}
        if url.endswith("/internal/admin/resume"):
            events.append("resume")
            return 200, {"status": "ok", "draining": False, "active_ops": 1, "pending_finishes": 0}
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
    _write_fake_proc(
        fake_proc,
        5501,
        ppid=1,
        pgid=5501,
        starttime=12345,
        cmdline=(str(prod_venv / "bin/python"), "-m", "agent_hub", "serve", "--port", "49123"),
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


def test_migrate_l1_two_layer_independent_pgid_force_convergence_and_dry_run(tmp_path):
    """R4-4 + R5-1: real 2-layer start_new_session worker -> CLI -> grandchild; --dry-run sends 0 signals; --force kills all layers and ignores other data_dir."""
    project = tmp_path / "proj"
    project.mkdir()
    data_dir = tmp_path / "state"
    data_dir.mkdir()
    other_data = tmp_path / "other_state"
    other_data.mkdir()

    md_target = tmp_path / "m_target"
    md_other = tmp_path / "m_other"
    prod_venv = tmp_path / "prod_venv"
    (prod_venv / "bin").mkdir(parents=True)
    (prod_venv / "bin/python").symlink_to(Path(sys.executable))

    # Fake L1 serve daemon process (so verify_port_ownership checks a real /proc/<pid>!)
    fake_serve = subprocess.Popen(
        [str(prod_venv / "bin/python"), "-c", "import time; time.sleep(60)", "agent-hub", "serve"],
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
            if url.endswith("/api/health") and restarted[0]:
                return 200, {
                    "status": "ok",
                    "draining": False,
                    "active_ops": 0,
                    "pending_finishes": 0,
                    "version": "0.2.0",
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
    data_dir.mkdir()
    prod_venv = tmp_path / "prod_venv"
    (prod_venv / "bin").mkdir(parents=True)
    (prod_venv / "bin/python").symlink_to(Path(sys.executable))

    fake_serve = subprocess.Popen(
        [str(prod_venv / "bin/python"), "-c", "import time; time.sleep(60)", "agent-hub", "serve"],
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
                200,
                {
                    "status": "ok",
                    "draining": False,
                    "active_ops": 0,
                    "pending_finishes": 0,
                    "version": "0.2.0",
                },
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
            cmdline=(str(prod_venv / "bin/python"), "-c", "x", "agent-hub", "serve"),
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
    data_dir.mkdir()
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
