"""Check AGY's actual workspace precedence at ACP startup, without a model turn."""

import asyncio
import json
import re
import subprocess
import sys
from contextlib import closing

import pytest
import yaml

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
    catalog = {"myai_tools": {"command": "unused"}}

    def assert_denies(doc: dict, target: str, *, allowed_examples: tuple[str, ...]):
        denied_target = False
        for group in doc.values():
            for guard in group.get("PreToolUse", []):
                matcher = guard["matcher"]
                for ok_tool in allowed_examples:
                    assert not re.search(matcher, ok_tool)
                if re.search(matcher, target):
                    for hook in guard["hooks"]:
                        res = subprocess.run(
                            hook["command"],
                            shell=True,
                            input=json.dumps({"toolCall": {"name": target}}),
                            capture_output=True,
                            text=True,
                            check=True,
                            timeout=5,
                        )
                        decision = json.loads(res.stdout)
                        assert decision["decision"] == "deny"
                        denied_target = True
        assert denied_target

    # append mode: NEVER uses --agent; prompt goes to GEMINI.md and denied tools go to config/hooks.json.
    append_plan = compile_plan(
        "agy",
        Settings(mcp_only=True, mode="append"),
        Profile(name="t", system_prompt="EXTRA"),
        catalog,
    )
    assert not append_plan.custom
    argv_append, _ = agy.prepare_payload(append_plan)
    assert "--agent" not in argv_append
    profile = agy.prepare(append_plan)
    assert (profile / "GEMINI.md").read_text() == "EXTRA"
    assert not (profile / "config/agents/guard.md").exists()
    assert not (profile / "config/agents/hub-guard.json").exists()
    hooks_doc = json.loads((profile / "config/hooks.json").read_text())
    for blocked in (
        "manage_task",
        "run_command",
        "edit_file",
        "write_file",
        "swarm",
        "swarm_manage",
    ):
        assert_denies(hooks_doc, blocked, allowed_examples=("search_web", "manage_task_extra"))

    # replace mode: keeps --agent with excludeDefaultComponents + tools + hub-guard.json, cleans hooks.json.
    replace_plan = compile_plan(
        "agy",
        Settings(mcp_only=True, mode="replace"),
        Profile(name="t", system_prompt="EXTRA"),
        catalog,
    )
    assert replace_plan.custom
    argv_replace, _ = agy.prepare_payload(replace_plan)
    assert "--agent" in argv_replace
    profile = agy.prepare(replace_plan)
    assert not (profile / "GEMINI.md").exists()
    assert not (profile / "config/hooks.json").exists()
    config = profile / "config/agents"
    raw = (config / "guard.md").read_text()
    _, front, body = raw.split("---\n", 2)
    meta = yaml.safe_load(front)
    assert meta["excludeDefaultComponents"] is True
    assert meta["inheritCustomizations"] is False
    assert "manage_task" not in meta["tools"]
    assert "run_command" not in meta["tools"]
    assert body == "EXTRA\n"
    hook_files = meta.get("hooks") or []
    assert hook_files == ["./hub-guard.json"]
    guard_doc = json.loads((config / "hub-guard.json").read_text())
    assert_denies(guard_doc, "manage_task", allowed_examples=("search_web", "manage_task_extra"))


async def test_agy_mcp_conflict_inspect_vs_run(paths):
    workspace = paths.project / ".agents/mcp_config.json"
    workspace.parent.mkdir(parents=True)
    entries = {"myai_tools": {"command": "unused"}}
    workspace.write_text(json.dumps({"mcpServers": entries}))
    acl = Permissions(mcp_servers=["myai_tools"])

    with closing(Sessions(paths)) as store:
        service = Service(store)
        agy_agent = await service.agent_create("agy", name="Agy", permissions=acl)
        codex_agent = await service.agent_create("codex", name="Codex", permissions=acl)
        agy_id, codex_id = agy_agent["agent_id"], codex_agent["agent_id"]

        # Introduce an excluded server into .agents/mcp_config.json after creation.
        entries["excluded"] = {"command": "unused-excluded"}
        workspace.write_text(json.dumps({"mcpServers": entries}))

        # get / list / mcp.status succeed and report conflict with absolute project path.
        listed = service.agent_list("agy")["agents"]
        assert len(listed) == 1
        conflict = listed[0]["conflict"]
        assert conflict["code"] == "AGY_MCP_CONFLICT"
        assert "excluded" in conflict["message"]
        assert str(paths.project) in conflict["message"]

        details = service.agent_get("agy", agy_id)
        assert details["conflict"] == conflict
        assert details["effective"]["conflict"] == conflict

        status = service.mcp_status("agy", agy_id)
        assert status["conflict"] == conflict

        # Codex agents are unaffected.
        assert service.agent_list("codex")["agents"][0]["conflict"] is None
        assert service.agent_get("codex", codex_id)["conflict"] is None
        assert service.mcp_status("codex", codex_id)["conflict"] is None

        # Create, send and worker turn startup all reject with AGY_MCP_CONFLICT + absolute path.
        with pytest.raises(HubError) as create_exc:
            await service.agent_create("agy", permissions=acl)
        assert create_exc.value.code == "AGY_MCP_CONFLICT"
        assert "excluded" in str(create_exc.value)
        assert str(paths.project) in str(create_exc.value)

        with pytest.raises(HubError) as send_exc:
            await service.agent_send("agy", agy_id, "hello")
        assert send_exc.value.code == "AGY_MCP_CONFLICT"
        assert "excluded" in str(send_exc.value)
        assert str(paths.project) in str(send_exc.value)

        dispatched = await service.runner.dispatch_turn(
            (paths.key, agy_id), store, agy_id, "hello", "send"
        )
        turn = await service.runner.wait_turn(
            (paths.key, agy_id), store, agy_id, dispatched["turn_id"], 5.0
        )
        assert turn["status"] == "error"
        assert turn["error"]["code"] == "AGY_MCP_CONFLICT"
        assert "excluded" in turn["error"]["message"]
        assert str(paths.project) in turn["error"]["message"]

        catalog, _ = read_catalog(paths.project)
        plan = compile_plan("agy", Settings(), Profile(name="t", permissions=acl), catalog)
        with pytest.raises(HubError) as prep_exc:
            Agy(paths, agy_id).prepare(plan)
        assert prep_exc.value.code == "AGY_MCP_CONFLICT"
        assert str(paths.project) in str(prep_exc.value)

        # Removing the excluded server clears the conflict on inspect.
        entries.pop("excluded")
        workspace.write_text(json.dumps({"mcpServers": entries}))
        assert service.agent_list("agy")["agents"][0]["conflict"] is None
        assert service.agent_get("agy", agy_id)["conflict"] is None
        assert service.mcp_status("agy", agy_id)["conflict"] is None


async def test_myai_required_inspect_vs_run(paths):
    with closing(Sessions(paths)) as store:
        service = Service(store)
        agy = await service.agent_create("agy", name="Agy")
        codex = await service.agent_create("codex", name="Codex")

        # Turn on mcp_only without myai_tools configured in this project.
        store.configure(Settings(mcp_only=True))

        for backend, aid in (("agy", agy["agent_id"]), ("codex", codex["agent_id"])):
            listed = service.agent_list(backend)["agents"]
            assert len(listed) == 1
            conflict = listed[0]["conflict"]
            assert conflict["code"] == "MYAI_REQUIRED"
            assert "myai_tools" in conflict["message"]

            details = service.agent_get(backend, aid)
            assert details["conflict"] == conflict
            assert details["effective"]["conflict"] == conflict

            status = service.mcp_status(backend, aid)
            assert status["conflict"] == conflict

            restricted = await service.mcp_restrict(
                backend, aid, Permissions(builtins={backend: []})
            )
            assert restricted["conflict"] == conflict

            with pytest.raises(HubError) as create_exc:
                await service.agent_create(backend)
            assert create_exc.value.code == "MYAI_REQUIRED"

            with pytest.raises(HubError) as send_exc:
                await service.agent_send(backend, aid, "hello")
            assert send_exc.value.code == "MYAI_REQUIRED"

            dispatched = await service.runner.dispatch_turn(
                (paths.key, aid), store, aid, "hello", "send"
            )
            turn = await service.runner.wait_turn(
                (paths.key, aid), store, aid, dispatched["turn_id"], 5.0
            )
            assert turn["status"] == "error"
            assert turn["error"]["code"] == "MYAI_REQUIRED"

        # Configuring myai_tools clears the conflict on inspect.
        (paths.project / ".mcp.json").write_text(
            json.dumps({"mcpServers": {"myai_tools": {"command": "unused"}}})
        )
        for backend, aid in (("agy", agy["agent_id"]), ("codex", codex["agent_id"])):
            assert service.agent_list(backend)["agents"][0]["conflict"] is None
            assert service.agent_get(backend, aid)["conflict"] is None
            assert service.mcp_status(backend, aid)["conflict"] is None


async def test_agent_list_corrupted_mcp_config(paths):
    with closing(Sessions(paths)) as store:
        service = Service(store)
        agy = await service.agent_create("agy", name="Agy")
        codex = await service.agent_create("codex", name="Codex")

        workspace = paths.project / ".agents/mcp_config.json"
        workspace.parent.mkdir(parents=True)
        workspace.write_text("{not valid json")

        # AGY list must not fail; conflict & warnings carry the config error.
        agy_list = service.agent_list("agy")
        assert [a["agent_id"] for a in agy_list["agents"]] == [agy["agent_id"]]
        conflict = agy_list["agents"][0]["conflict"]
        assert conflict["code"] == "CATALOG"
        assert ".agents/mcp_config.json" in conflict["message"]
        assert agy_list["warnings"] == [conflict["message"]]

        # Codex list is unaffected when mcp_only=False.
        codex_list = service.agent_list("codex")
        assert [a["agent_id"] for a in codex_list["agents"]] == [codex["agent_id"]]
        assert codex_list["agents"][0]["conflict"] is None
        assert "warnings" not in codex_list

        # Even under mcp_only=True, neither backend crashes agent_list on broken JSON.
        store.configure(Settings(mcp_only=True))
        for backend, aid in (("agy", agy["agent_id"]), ("codex", codex["agent_id"])):
            res = service.agent_list(backend)
            assert [a["agent_id"] for a in res["agents"]] == [aid]
            assert res["agents"][0]["conflict"]["code"] == "CATALOG"
            assert res["warnings"] == [res["agents"][0]["conflict"]["message"]]


async def test_agent_get_and_mcp_status_survive_corrupt_catalog(paths):
    with closing(Sessions(paths)) as store:
        service = Service(store)
        agy = await service.agent_create("agy", name="Agy")
        codex = await service.agent_create("codex", name="Codex")

        for rel in (".agents/mcp_config.json", ".mcp.json"):
            for existing in (".agents/mcp_config.json", ".mcp.json"):
                p = paths.project / existing
                if p.exists():
                    p.unlink()
            bad = paths.project / rel
            bad.parent.mkdir(parents=True, exist_ok=True)
            bad.write_text("{broken json")

            for backend, aid in (("agy", agy["agent_id"]), ("codex", codex["agent_id"])):
                got = service.agent_get(backend, aid)
                assert got["agent_id"] == aid
                assert got["conflict"]["code"] == "CATALOG"
                assert rel in got["conflict"]["message"]
                assert got["effective"]["conflict"] == got["conflict"]

                status = service.mcp_status(backend, aid)
                assert status["conflict"] == got["conflict"]

                for action in (
                    lambda b=backend: service.agent_create(b, name="New"),
                    lambda b=backend, i=aid: service.agent_send(b, i, "hi"),
                    lambda b=backend: service.agent_run(b, prompt="hi"),
                    lambda b=backend, i=aid: service.session_compact(b, i),
                ):
                    with pytest.raises(HubError) as exc:
                        await action()
                    assert exc.value.code == "CATALOG"
