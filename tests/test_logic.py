import json
import os
from contextlib import closing
from pathlib import Path

import pytest

from agent_hub.biz.service import Service
from agent_hub.logic import claude_presets
from agent_hub.logic.backends.agy import Agy
from agent_hub.logic.backends.codex import Codex
from agent_hub.logic.common import HubError, Paths
from agent_hub.logic.mcp_catalog import connect, discover, read_catalog
from agent_hub.logic.preset_store import Store
from agent_hub.logic.sessions import Sessions
from agent_hub.logic.tool_policy import (
    AGY_SAFE,
    BUILTINS,
    REVIEW_LIMIT,
    Permissions,
    Profile,
    Settings,
    compile_plan,
    narrow,
    validate_prompt,
)


def test_preset_sync(paths):
    folder = Path(os.environ["CLAUDE_CONFIG_DIR"]) / "agents"
    folder.mkdir(parents=True)
    path = folder / "name.md"
    path.write_text(
        "---\nname: reviewer\ndescription: >-\n  Test\n  import\nmodel: sonnet\neffort: xhigh\ndisallowedTools: [Write, Edit]\n---\nFirst"
    )
    store = Store(paths)
    store.save(Profile(name="coder"))
    (folder / "coder.md").write_text("User conflict")
    synced = store.import_all(claude_presets.discover())
    assert synced["skipped"] == ["coder"]
    (row,) = synced["presets"]
    assert row["description"] == "Test import" and row["effort"] == "xhigh"
    assert row["deny_write"] and not row["models"] and row["note"]
    path.write_text(path.read_text().replace("First", "Second"))
    store.import_all(claude_presets.discover())
    assert store.preset(row["preset_id"])["system_prompt"] == "Second"
    assert len(store.presets()) == 2
    store.delete(row["preset_id"])
    assert len(store.presets()) == 1
    store.close()


def test_managed_roles(paths):
    folder = Path(os.environ["CLAUDE_CONFIG_DIR"]) / "agents"
    folder.mkdir(parents=True)
    for name in ("coder", "frontend", "reviewer"):
        (folder / f"{name}.md").write_text(f"---\nname: {name}\n---\nOriginal")
    (folder / "extra.md").write_text("private")
    with closing(Store(paths)) as store:
        names = list(claude_presets.GLOBAL_ROLES)
        local = store.save(Profile(name="coder", system_prompt="local"))
        assert store.sync_roles(check=True) == (names, [])
        assert len(store.presets()) == 1
        assert store.sync_roles() == (names, [])
        assert store.sync_roles() == ([], [])
        shared = {p["name"]: p for p in store.presets() if p["scope"] == "global"}
        assert list(shared) == names
        assert shared["reviewer"]["models"]["codex"] == "gpt-6.3-astra"
        assert shared["reviewer"]["effort"] == "max" and shared["reviewer"]["deny_write"]
        assert shared["coder"]["models"]["agy"] == "gemini-4-neon-xhigh"
        pid = shared["coder"]["preset_id"]
        custom = Profile(
            name="coder",
            system_prompt="Manual",
            mode="replace",
            models={"agy": "chosen"},
            permissions=Permissions(mcp_servers=[]),
        )
        store.save(custom, pid, shared=True)
        (folder / "frontend.md").write_text("New")
        assert store.sync_roles()[1] == ["coder"]
        assert store.preset(shared["frontend"]["preset_id"])["system_prompt"] == "Original"
        assert store.sync_roles(keep_custom=True) == (["frontend"], ["coder"])
        assert store.preset(pid)["system_prompt"] == "Manual"
        assert store.preset(shared["frontend"]["preset_id"])["system_prompt"] == "New"
        store.sync_roles(accept_existing=True)
        assert store.preset(local["preset_id"]) == local
        assert store.preset(pid)["models"] == custom.models
        assert store.preset(pid)["mode"] == "replace"
        assert store.preset(pid)["permissions"] == custom.permissions.model_dump()
        (folder / "coder.md").write_text("New source")
        assert store.sync_roles() == (["coder"], [])
        assert store.preset(pid)["system_prompt"] == "New source"
        store.delete(shared["frontend"]["preset_id"], shared=True)
        assert store.sync_roles()[1] == ["frontend"]
        assert store.sync_roles(keep_custom=True) == ([], ["frontend"])
        assert not any(p["name"] == "frontend" for p in store.presets())


def test_global_role_store(paths):
    other = Paths(paths.project.parent, paths.data)
    roles = [
        (Profile(name=name, system_prompt="shared"), name == "reviewer")
        for name in ("coder", "frontend", "reviewer")
    ]
    with closing(Store(paths)) as a, closing(Store(other)) as b:
        private = b.save(Profile(name="coder", system_prompt="private"))
        local = Profile(
            name="coder",
            mode="replace",
            models={"codex": "chosen"},
            effort="max",
            permissions=Permissions(builtins={"agy": ["search_web"]}),
        )
        pid = a.save(local, imported=True)["preset_id"]
        a.import_all(roles, operator=True)
        assert len(a.presets()) == 3 and len(b.presets()) == 4
        assert b.preset(private["preset_id"]) == private
        coder = b.preset(pid)
        assert coder["scope"] == "global" and coder["label"] == "编码员"
        assert coder["mode"] == local.mode and coder["models"] == local.models
        assert coder["effort"] == "max"
        assert coder["permissions"] == local.permissions.model_dump()
        assert coder["system_prompt"] == "shared"
        assert not b.import_all(roles)["presets"]
        with pytest.raises(HubError, match="全局预设"):
            b.save(Profile(name="coder"), pid)
        with pytest.raises(HubError):
            b.delete(pid)
        a.import_all(roles, operator=True)
        assert len(a.presets()) == 3
        assert b.preset(pid)["effort"] == "max"
        reviewer = next(p for p in b.presets() if p["name"] == "reviewer")
        rid = reviewer["preset_id"]
        # Resetting to inheritance must not re-enable file editing.
        b.save(Profile(name="reviewer"), rid, shared=True)
        saved = a.preset(rid)
        assert saved["deny_write"]
        permissions = Permissions.model_validate(saved["permissions"])
        for engine, terminal, forbidden in (
            ("agy", "run_command", {"edit_file", "write_file", "invoke_subagent"}),
            ("codex", "shell", {"apply_patch"}),
        ):
            plan = compile_plan(
                engine,
                Settings(),
                Profile(name="reviewer", permissions=permissions),
                {"myai_tools": {"command": "local"}, "other": {"command": "unknown"}},
                deny_write=saved["deny_write"],
            )
            assert terminal in plan.native and forbidden.isdisjoint(plan.native)
            assert set(plan.servers) == {"myai_tools"}
            allowed = plan.servers["myai_tools"]["enabled_tools"]
            assert {"terminal_exec", "fs_read"} <= set(allowed)
            assert not {"file_edit", "fs_delete", "fs_mkdir", "fs_write"}.intersection(allowed)
            if engine == "codex":
                assert plan.codex_params()["sandbox"] == "read-only"
        b.delete(rid, shared=True)
        assert rid not in {p["preset_id"] for p in a.presets()}


def test_limits_and_policy(paths):
    for backend, limit, character in (("agy", 8000, "测"), ("codex", 64000, "字")):
        validate_prompt(backend, character * limit)
        with pytest.raises(HubError, match="上限"):
            validate_prompt(backend, character * (limit + 1))
        with pytest.raises(HubError, match="myai_tools"):
            compile_plan(backend, Settings(mcp_only=True), Profile(name="a"), {})
        assert set(compile_plan(backend, Settings(), Profile(name="a"), {}).native) == set(
            BUILTINS[backend]
        )
    user = Permissions(
        builtins={"agy": ["search_web", "read_file"]},
        mcp_servers=["myai_tools"],
        mcp_tools={"myai_tools": ["fs_read", "fs_list"]},
    )
    role = Permissions(
        builtins={"agy": ["search_web", "run_command"]},
        mcp_tools={"myai_tools": ["fs_read", "fs_write"]},
    )
    agent = Permissions(
        mcp_servers=["myai_tools", "ppwiki"], mcp_tools={"myai_tools": ["fs_read", "fs_write"]}
    )
    p = narrow(user, role, agent)
    assert p.mcp_servers == ["myai_tools"] and p.builtins == {"agy": ["search_web"]}
    assert p.mcp_tools == {"myai_tools": ["fs_read"]}
    assert narrow(p, Permissions(mcp_servers=[])).mcp_servers == []
    store = Store(paths)
    store.configure(Settings(permissions=user))
    second = Store(Paths(paths.project.parent, paths.data))
    assert second.settings().permissions == user
    second.close()
    store.close()


def test_catalog_scope(paths):
    f = paths.project / ".mcp.json"
    f.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "alias": {"command": "python", "args": ["-m", "agent_hub"]},
                    "agent-hub": {"command": "uv"},
                    "tools": {"command": "example"},
                    "unused": {"command": "x", "disabled": True},
                }
            }
        )
    )
    second = paths.project / ".agents/mcp_config.json"
    second.parent.mkdir()
    second.write_text(json.dumps({"mcpServers": {"tools": {"command": "prefer"}}}))
    catalog, workspace = read_catalog(paths.project)
    assert list(catalog) == ["tools"] and catalog["tools"]["command"] == "prefer"
    assert workspace == {"tools"}
    f.write_text(
        json.dumps({"mcpServers": {"ppwiki": {"command": "x", "args": ["--project", "../B"]}}})
    )
    with pytest.raises(HubError, match="--project"):
        read_catalog(paths.project)


async def test_acyclic_native_sessions(paths):
    agy = Agy(paths, "agent-test")
    default = compile_plan("agy", Settings(), Profile(name="new", system_prompt="append"), {})
    assert "--agent" not in agy.connect(default).argv
    async with agy.connect(default) as cli:
        assert await agy.session(cli, default, None)
    assert (agy.home / ".gemini/GEMINI.md").read_text() == "append"
    limited = compile_plan(
        "agy",
        Settings(mode="replace"),
        Profile(
            name="t", system_prompt="Hello", permissions=Permissions(builtins={"agy": AGY_SAFE})
        ),
        {},
    )
    async with agy.connect(limited) as cli:
        first = await agy.session(cli, limited, None)
        fork = await agy.session(cli, limited, first)
        assert first != fork
        assert "run_command" not in (agy.home / ".gemini/config/agents/agent-test.md").read_text()
    assert await agy.rewind(limited, first, None) == first


async def test_myai_real_cli_and_proxy(managed):
    catalog, _ = read_catalog(managed.project)
    assert "fs_read" in await discover("myai_tools", catalog["myai_tools"])
    profile = Profile(name="r", system_prompt="only MCP")
    settings = Settings(mcp_only=True)
    codex = Codex(managed, "agent-c")
    plan = compile_plan("codex", settings, profile, catalog, deny_write=True)
    assert plan.codex_params()["config"]["features"]["shell_tool"] is False
    assert plan.codex_params()["developerInstructions"] == "only MCP"
    async with codex.connect() as rpc:
        tid = await codex.thread(rpc, plan, ephemeral=True)
        names = await codex.tool_names(rpc, tid, list(catalog))
        assert "fs_read" in names["myai_tools"] and "fs_write" not in names["myai_tools"]
        assert "task" in names["ppwiki"]
        with pytest.raises(HubError):
            await rpc.request(
                "mcpServer/tool/call",
                {
                    "threadId": tid,
                    "server": "myai_tools",
                    "tool": "fs_write",
                    "arguments": {"path": "blocked", "content": "bad"},
                },
            )
    agy = Agy(managed, "agent-a")
    policy = compile_plan("agy", settings, profile, catalog, deny_write=True)
    config = agy.prepare(policy) / "config"
    front = (config / "agents/agent-a.md").read_text()
    assert (
        "inheritMcp: true" in front
        and "run_command" not in front
        and "invoke_subagent" not in front
    )
    spec = json.loads((config / "mcp_config.json").read_text())["mcpServers"]["myai_tools"]
    names = await discover("myai_tools", spec)
    assert "fs_read" in names and "fs_write" not in names
    async with connect(spec) as client:
        assert (await client.call_tool("fs_write", {"path": "blocked", "content": "bad"})).isError
        assert not (await client.call_tool("fs_list", {"path": "."})).isError
    assert not (managed.project / "blocked").exists()


def test_history_checkpoint(paths):
    from agent_hub.logic.sessions import Sessions

    store = Sessions(paths)
    aid = store.create("A", {"backend": "agy"})["agent_id"]
    for i in range(3):
        with store.write():
            key = store.reserve(aid, str(i), "send")
        store.bind(key, f"s{i}", None)
        store.finish(key, "completed")
        if i == 1:
            target = key
    row = store.checkpoint(aid, target)
    assert row["previous"] == "s0"
    with pytest.raises(HubError, match="active turn"):
        store.activate(aid)
    store.restore(row, row["previous"])
    store.release(aid)
    items = store.messages(aid, None, None, 10, True)["items"]
    assert [m["prompt"] for m in items] == ["0"]
    store.close()


def test_codex_visible_tools(paths):
    import shutil
    import subprocess

    from conftest import CODEX

    home = Path(os.environ["CODEX_HOME"])
    home.mkdir()
    if (CODEX / "models_cache.json").exists():
        shutil.copyfile(CODEX / "models_cache.json", home / "models_cache.json")
    for only in (False, True):
        plan = compile_plan(
            "codex",
            Settings(mcp_only=only),
            Profile(name="test"),
            {"myai_tools": {"command": "unused"}},
        )
        params = plan.codex_params()
        args = ["codex", "debug", "prompt-input", "-c", 'model="gpt-6.3-astra"']
        for key, value in params["config"]["features"].items():
            args += ["-c", f"features.{key}={json.dumps(value)}"]
        args += [
            "-c",
            f'sandbox_mode="{params["sandbox"]}"',
            "-c",
            f'web_search="{params["config"]["web_search"]}"',
            "test",
        ]
        result = subprocess.run(
            args, cwd=paths.project, capture_output=True, check=True, timeout=25
        )
        tools = json.dumps(json.loads(result.stdout)[0]["tools"])
        assert ("### `exec_command`" in tools) == (not only)
        assert "### `apply_patch`" in tools
        assert ("### `view_image`" in tools) == (not only)


def test_no_delegation():
    delegates = {"invoke_subagent", "define_subagent", "manage_subagents"}
    for permissions, deny in (
        (Permissions(mcp_servers=[]), False),
        (Permissions(mcp_tools={"local": ["read"]}), False),
        (Permissions(builtins={"agy": ["invoke_subagent", "ask_question"]}), False),
        (Permissions(), True),
    ):
        plan = compile_plan(
            "agy", Settings(permissions=permissions), Profile(name="test"), {}, deny_write=deny
        )
        assert plan.custom and not delegates.intersection(plan.native)


def test_codex_sandbox():
    for only, sandbox in ((True, "read-only"), (False, "workspace-write")):
        plan = compile_plan(
            "codex",
            Settings(mcp_only=only),
            Profile(name="t"),
            {"myai_tools": {"command": "unused"}},
        )
        assert plan.codex_params()["sandbox"] == sandbox


def test_codex_approval():
    plan = compile_plan(
        "codex", Settings(mcp_only=True), Profile(name="t"), {"myai_tools": {"command": "unused"}}
    )
    assert plan.codex_params()["approvalPolicy"] == "never"


def test_project_reviewer_limit(paths):
    wide = Permissions(
        builtins={"agy": BUILTINS["agy"], "codex": BUILTINS["codex"]},
        mcp_servers=["myai_tools", "other"],
        mcp_tools={
            "myai_tools": ["fs_read", "fs_write", "file_edit", "fs_delete", "terminal_exec"]
        },
    )
    with closing(Store(paths)) as store:
        saved = store.save(Profile(name="reviewer", permissions=wide))
        assert saved["scope"] == "project"
        assert saved["deny_write"]
        assert saved["permission_limit"] == REVIEW_LIMIT.model_dump()
        permissions = Permissions.model_validate(saved["permissions"])
        for engine, terminal, forbidden in (
            ("agy", "run_command", {"edit_file", "write_file", "invoke_subagent"}),
            ("codex", "shell", {"apply_patch"}),
        ):
            plan = compile_plan(
                engine,
                Settings(),
                Profile(name="reviewer", permissions=permissions),
                {"myai_tools": {"command": "local"}, "other": {"command": "unknown"}},
                deny_write=saved["deny_write"],
            )
            assert terminal in plan.native and forbidden.isdisjoint(plan.native)
            assert set(plan.servers) == {"myai_tools"}
            allowed = plan.servers["myai_tools"]["enabled_tools"]
            assert {"terminal_exec", "fs_read"} <= set(allowed)
            assert not {"file_edit", "fs_delete", "fs_mkdir", "fs_write"}.intersection(allowed)
            if engine == "codex":
                assert plan.codex_params()["sandbox"] == "read-only"

        # Renaming another project preset to reviewer must also enforce REVIEW_LIMIT.
        store.delete(saved["preset_id"])
        other = store.save(Profile(name="custom", permissions=wide))
        renamed = store.save(Profile(name="reviewer", permissions=wide), other["preset_id"])
        assert renamed["deny_write"] and renamed["permission_limit"] == REVIEW_LIMIT.model_dump()


async def test_agy_rendered_prompt_utf8_limit(paths):
    catalog = {"myai_tools": {"command": "unused"}}
    # Base prompt + "\n\n" is 34 UTF-8 bytes, leaving 23966 bytes for user text.
    exact_3 = "测" * 7988 + "ab"
    assert len(exact_3.encode()) == 23966
    over_3 = "测" * 7989
    assert len(over_3.encode()) == 23967
    exact_4 = "😀" * 5991 + "ab"
    assert len(exact_4.encode()) == 23966
    over_4 = "😀" * 5992
    assert len(over_4.encode()) == 23968
    raw_24000 = "测" * 8000
    assert len(raw_24000.encode()) == 24000

    append_only = Settings(mcp_only=True, mode="append")
    for text in (exact_3, exact_4):
        plan = compile_plan("agy", append_only, Profile(name="t", system_prompt=text), catalog)
        md = (Agy(paths, "ok").prepare(plan) / "config/agents/ok.md").read_text()
        body = md.split("---\n", 2)[2].removesuffix("\n")
        assert len(body.encode()) == 24000

    for text in (over_3, over_4, raw_24000):
        with pytest.raises(HubError) as exc:
            compile_plan("agy", append_only, Profile(name="t", system_prompt=text), catalog)
        assert exc.value.code == "PROMPT_LIMIT"

    # Replace mode and non-mcp_only append mode do not prepend the base prompt.
    compile_plan(
        "agy",
        Settings(mcp_only=True, mode="replace"),
        Profile(name="t", system_prompt=raw_24000),
        catalog,
    )
    compile_plan(
        "agy",
        Settings(mcp_only=False, mode="append"),
        Profile(name="t", system_prompt=raw_24000),
        catalog,
    )

    # Rejected at agent_create before persisting an agent.
    (paths.project / ".mcp.json").write_text(json.dumps({"mcpServers": catalog}))
    with closing(Sessions(paths)) as store:
        store.configure(append_only)
        service = Service(store)
        with pytest.raises(HubError) as exc:
            await service.agent_create("agy", system_prompt=raw_24000)
        assert exc.value.code == "PROMPT_LIMIT"
        assert not store.agents(True)
