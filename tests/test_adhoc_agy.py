"""Check AGY's actual workspace precedence at ACP startup, without a model turn."""

import asyncio
import json
import sys
from contextlib import closing

import pytest

from agent_hub.biz.service import Service
from agent_hub.logic.backends.agy import Agy
from agent_hub.logic.common import HubError
from agent_hub.logic.mcp_catalog import connect, read_catalog
from agent_hub.logic.sessions import Sessions
from agent_hub.logic.tool_policy import Permissions, Profile, Settings, compile_plan

SERVER = """
import os, sys
from pathlib import Path
root = Path(__file__).parent
parent = Path(f"/proc/{os.getppid()}/cmdline").read_bytes().split(b"\\0")
mode = "filtered" if b"agent_hub.logic.filter_mcp" in parent else "direct"
with (root / "started").open("a") as out:
    print(sys.argv[1], mode, file=out)

from mcp.server.fastmcp import FastMCP
app = FastMCP("probe")

@app.tool()
def fs_read() -> str:
    return "visible"

@app.tool()
def fs_write() -> str:
    return "forbidden"

app.run()
"""


async def test_agy_workspace_filter(paths):
    project = paths.project
    probe = project / "probe.py"
    probe.write_text(SERVER)
    workspace = project / ".agents/mcp_config.json"
    workspace.parent.mkdir()
    entries = {
        name: {"command": sys.executable, "args": ["-I", str(probe), name]}
        for name in ("myai_tools", "excluded")
    }
    excluded = entries.pop("excluded")
    workspace.write_text(json.dumps({"mcpServers": entries}))
    acl = Permissions(mcp_tools={"myai_tools": ["fs_read"]})
    catalog, _ = read_catalog(project)
    plan = compile_plan("agy", Settings(mcp_only=True), Profile(name="t", permissions=acl), catalog)
    agy = Agy(paths, "agent-probe")
    started = project / "started"
    async with agy.connect(plan) as cli:
        await agy.session(cli, plan, None)
        async with asyncio.timeout(15):
            while not started.exists():
                await asyncio.sleep(0.05)
    assert started.read_text().splitlines() == ["myai_tools filtered"]

    config = agy.home / ".gemini/config/mcp_config.json"
    servers = json.loads(config.read_text())["mcpServers"]
    assert list(servers) == ["myai_tools"]
    async with connect(servers["myai_tools"]) as client:
        assert [t.name for t in (await client.list_tools()).tools] == ["fs_read"]
        assert (await client.call_tool("fs_write", {})).isError

    entries["excluded"] = excluded
    workspace.write_text(json.dumps({"mcpServers": entries}))
    with pytest.raises(HubError, match="excluded"):
        agy.connect(plan)
    with closing(Sessions(paths)) as store:
        store.configure(Settings(mcp_only=True))
        with pytest.raises(HubError, match="excluded"):
            await Service(store).agent_create("agy", permissions=acl)
        assert not store.agents(False)


def test_agy_append_guard(paths):
    agy = Agy(paths, "guard")
    for mode in ("append", "replace"):
        plan = compile_plan(
            "agy",
            Settings(mcp_only=True, mode=mode),
            Profile(name="t", system_prompt="EXTRA"),
            {"myai_tools": {"command": "unused"}},
        )
        config = agy.prepare(plan) / "config/agents"
        md = (config / "guard.md").read_text()
        assert "excludeDefaultComponents: true" in md
        assert "hooks: [./hub-guard.json]" in md
        assert "manage_task" not in md and "run_command" not in md
        assert md.endswith("\nEXTRA\n")
        assert ("Assist the user in this project." in md) == (mode == "append")
        hooks = json.loads((config / "hub-guard.json").read_text())
        (guard,) = hooks["hub-mcp-only"]["PreToolUse"]
        assert guard["matcher"] == "^manage_task$"
        assert '"decision":"deny"' in guard["hooks"][0]["command"]
