"""All mutable CLI homes, project registries and trash are temporary."""

import json
import os
import socket
import subprocess
import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest

from agent_hub.logic.backends.agy import LOGIN_MARKER
from agent_hub.logic.common import Paths

MYAI = Path(os.environ.get("MYAI_APP_ROOT", "/data/projects/MYAI")).resolve()
ORIGINAL_HOME = Path.home()
CLAUDE = Path(os.getenv("CLAUDE_CONFIG_DIR", ORIGINAL_HOME / ".claude"))
CODEX = Path(os.getenv("CODEX_HOME", ORIGINAL_HOME / ".codex"))


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch, request):
    home = tmp_path / "home"
    home.mkdir()
    # Real AGY runs use the system login: its keyring token is chosen by this marker. Read only.
    (home / LOGIN_MARKER).parent.mkdir()
    (home / LOGIN_MARKER).symlink_to(ORIGINAL_HOME / LOGIN_MARKER)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("MYAI_APP_ROOT", str(tmp_path / "projects/MYAI"))
    monkeypatch.setenv("CODEX_HOME", str(home / ".codex"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home / ".claude"))
    monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "1")
    if request.node.get_closest_marker("live"):
        # The backend makes a private, writable copy. Never symlink login files.
        monkeypatch.setenv("CODEX_HOME", str(CODEX))
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(CLAUDE))
    yield home
    for auth in tmp_path.glob("state/*/codex/auth.json"):
        auth.unlink(missing_ok=True)


@pytest.fixture
def paths(tmp_path):
    project = tmp_path / "projects" / "A"
    project.mkdir(parents=True)
    return Paths(project, tmp_path / "state")


def run_myai(root, code):
    result = subprocess.run(
        [root / ".venv/bin/python", "-B", "-P", "-c", code],
        cwd=root,
        timeout=25,
        capture_output=True,
        env={
            "PATH": os.environ["PATH"],
            "HOME": str(root),
            "MYAI_APP_ROOT": str(root),
            "PYTHONPATH": os.pathsep.join(str(root / p) for p in ("backend", "libs/pp_engine")),
        },
    )
    if result.returncode:
        pytest.fail(f"MYAI instance setup or verification failed ({result.returncode})")


@pytest.fixture
def managed(paths):
    root = paths.project.parent / "MYAI"
    root.mkdir()
    for name in (".venv", "backend", "libs"):
        (root / name).symlink_to(MYAI / name, target_is_directory=True)
    (root.parent / "B").mkdir()
    (root.parent / "B" / "README.md").write_text("untouched")
    run_myai(
        root,
        """
from pathlib import Path
from server.database import Database
from server.project_store import ProjectStore
from server.runtime_instance import RuntimeInstance
inst=RuntimeInstance.load()
db=Database(str(inst.database_path))
store=ProjectStore(str(inst.data_root/"projects"),registry_db=db)
for name in ("A","B"):
    store.create_project(name,project_root=str(Path.cwd().parent/name))
    db.update_project(db.get_project_by_name(name).id,{"external_access_mode":"sandbox"})
""",
    )
    project = str(paths.project)
    servers = {
        "myai_tools": {
            "command": str(root / ".venv/bin/python"),
            "args": [
                "-B",
                "-P",
                "-m",
                "server.tools_stdio",
                "--project",
                project,
                "--as",
                "agent-hub",
            ],
            "env": {
                "MYAI_APP_ROOT": str(root),
                "PYTHONPATH": os.pathsep.join(str(root / p) for p in ("backend", "libs/pp_engine")),
            },
        },
        "ppwiki": {
            "command": str(MYAI / "libs/ppwiki/.venv/bin/python"),
            "args": ["-B", "-m", "mcpd.server", "--project", project],
            "cwd": str(MYAI / "libs/ppwiki"),
            "env": {
                "PPWIKI_HOME": str(MYAI / "libs/ppwiki"),
                "MYAI_APP_ROOT": str(root),
                "PYTHONPATH": str(MYAI / "libs/ppwiki"),
            },
        },
    }
    (paths.project / ".mcp.json").write_text(json.dumps({"mcpServers": servers}))
    return paths


# Only subprocesses started by these fixtures get a positive desktop response.
TEST_ENTRY = """
from agent_hub.__main__ import main
async def approve(message):
    return True
main(confirm=approve)
"""


_SERVE_PORTS: dict[Path, int] = {}


def start_test_serve(paths: Paths, *, entry: str = TEST_ENTRY) -> tuple[subprocess.Popen, int]:
    """Start an isolated agent-hub serve subprocess on an ephemeral port and wait for /api/health."""
    import tempfile

    env = {k: v for k, v in os.environ.items() if k != "AGENT_HUB_CHILD"}
    token_path = paths.data / "service.token"
    last_err = ""
    for attempt in range(8):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        stderr_file = tempfile.TemporaryFile()
        proc = subprocess.Popen(
            [
                sys.executable,
                "-c",
                entry,
                "serve",
                "--project",
                str(paths.project),
                "--port",
                str(port),
                "--data-dir",
                str(paths.data),
            ],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=stderr_file,
        )
        deadline = time.monotonic() + 30.0
        try:
            retry_port = False
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    stderr_file.seek(0)
                    last_err = stderr_file.read().decode("utf-8", errors="replace").strip()
                    if (
                        "PORT_IN_USE" in last_err or "Address already in use" in last_err
                    ) and attempt < 7:
                        retry_port = True
                        break
                    pytest.fail(f"Console exited early with code {proc.returncode}: {last_err}")
                try:
                    resp = httpx.get(
                        f"http://127.0.0.1:{port}/api/health", timeout=0.3, trust_env=False
                    )
                    if resp.status_code == 200 and token_path.is_file():
                        stderr_file.close()
                        return proc, port
                except httpx.HTTPError:
                    pass
                time.sleep(0.03)
            if retry_port:
                stderr_file.close()
                continue
            stderr_file.seek(0)
            last_err = stderr_file.read().decode("utf-8", errors="replace").strip()
            pytest.fail(f"Console failed to start: {last_err}")
        except BaseException:
            stderr_file.close()
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)
            raise
    pytest.fail(f"Console failed to bind a free port: {last_err}")


@asynccontextmanager
async def bridge(paths, *, port: int | None = None):
    """Connect stdio MCP thin shell (`agent-hub mcp --no-autostart`) to the shared test serve daemon."""
    from agent_hub.logic.mcp_catalog import connect

    data_key = paths.data.resolve()
    owned_proc: subprocess.Popen | None = None
    active_port = port if port is not None else _SERVE_PORTS.get(data_key)
    if active_port is None:
        owned_proc, active_port = start_test_serve(paths)
        _SERVE_PORTS[data_key] = active_port
    env = {
        k: os.environ[k]
        for k in (
            "PATH",
            "HOME",
            "CODEX_HOME",
            "CLAUDE_CONFIG_DIR",
            "DBUS_SESSION_BUS_ADDRESS",
            "XDG_RUNTIME_DIR",
            "LANG",
            "HTTPS_PROXY",
            "HTTP_PROXY",
            "NO_PROXY",
            "PYTHONPATH",
        )
        if k in os.environ
    }
    try:
        async with connect(
            {
                "command": sys.executable,
                "args": [
                    "-c",
                    TEST_ENTRY,
                    "mcp",
                    "--project",
                    str(paths.project),
                    "--data-dir",
                    str(paths.data),
                    "--port",
                    str(active_port),
                    "--no-autostart",
                ],
                "env": env,
            }
        ) as client:
            yield client
    finally:
        if owned_proc is not None:
            _SERVE_PORTS.pop(data_key, None)
            if owned_proc.poll() is None:
                owned_proc.terminate()
                try:
                    owned_proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    owned_proc.kill()
                    owned_proc.wait(timeout=5)


async def ask(client, domain, op, backend="agy", **params):
    result = await client.call_tool(domain, {"op": op, "backend": backend, "params": params})
    if result.isError:
        detail = (
            (result.structuredContent or {}).get("error", {}).get("message", "MCP request failed")
        )
        pytest.fail(f"{domain}.{op}: {detail[:240]}")
    return result.structuredContent


@pytest.fixture
def console(paths):
    """Real loopback HTTP serve daemon shared with bridge(paths) for the same data_dir."""
    proc, port = start_test_serve(paths)
    data_key = paths.data.resolve()
    _SERVE_PORTS[data_key] = port
    try:
        yield f"http://localhost:{port}"
    finally:
        _SERVE_PORTS.pop(data_key, None)
        proc.terminate()
        proc.wait(timeout=10)


@pytest.fixture
async def page(request):
    import shutil

    from playwright.async_api import async_playwright

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(
            executable_path=shutil.which("google-chrome") or shutil.which("chromium")
        )
        page = await browser.new_page(viewport={"width": 1280, "height": 820})
        page.set_default_timeout(12000)
        errors = []
        page.on("pageerror", lambda e: errors.append(e.name))
        if not request.node.get_closest_marker("real_usage"):
            # Quota probes start the real CLIs, take seconds and are still open at teardown,
            # so each test would wait out the console's 2 s graceful shutdown. Tests that
            # need quotas mark real_usage or route the request themselves.
            await page.route(
                "**/api/hub/usage",
                lambda route: route.fulfill(
                    json={"status": "error", "error": {"message": "offline"}}
                ),
            )
        try:
            yield page
        finally:
            await browser.close()
        assert not errors
