"""All mutable CLI homes, project registries and trash are temporary."""

import json
import os
import subprocess
from pathlib import Path

import pytest

from agent_hub.logic.common import Paths

MYAI = Path(os.environ.get("MYAI_APP_ROOT", "/data/projects/MYAI")).resolve()
ORIGINAL_HOME = Path.home()
CLAUDE = Path(os.getenv("CLAUDE_CONFIG_DIR", ORIGINAL_HOME / ".claude"))
CODEX = Path(os.getenv("CODEX_HOME", ORIGINAL_HOME / ".codex"))


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch, request):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CODEX_HOME", str(home / ".codex"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home / ".claude"))
    monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "1")
    if request.node.get_closest_marker("live"):
        # The backend makes a private, writable copy. Never symlink login files.
        monkeypatch.setenv("CODEX_HOME", str(CODEX))
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(CLAUDE))
    return home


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
