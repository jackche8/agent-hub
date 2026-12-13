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
                assert plan.codex_params()["sandbox"] == "workspace-write"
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
    catalog = {"myai_tools": {"command": "unused"}}
    for only, sandbox in ((True, "read-only"), (False, "workspace-write")):
        plan = compile_plan("codex", Settings(mcp_only=only), Profile(name="t"), catalog)
        assert plan.codex_params()["sandbox"] == sandbox
    for tools, sandbox, shell_enabled in (
        (["web_search"], "read-only", False),
        (["shell"], "workspace-write", True),
        (["apply_patch"], "workspace-write", False),
        (["shell", "apply_patch"], "workspace-write", True),
    ):
        plan = compile_plan(
            "codex",
            Settings(),
            Profile(name="t", permissions=Permissions(builtins={"codex": tools})),
            catalog,
        )
        params = plan.codex_params()
        assert params["sandbox"] == sandbox
        assert params["config"]["features"]["shell_tool"] is shell_enabled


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
                assert plan.codex_params()["sandbox"] == "workspace-write"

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


async def test_deny_write_workspace_detection(paths, tmp_path, monkeypatch):
    import asyncio
    import sqlite3
    import subprocess

    from agent_hub.biz import worker
    from agent_hub.logic.backends.base import Result

    project = paths.project

    def git(*args):
        subprocess.run(
            ["git", "-C", str(project), *args],
            check=True,
            capture_output=True,
            text=True,
        )

    git("init")
    git("config", "user.email", "test@example.invalid")
    git("config", "user.name", "Test")
    (project / ".gitignore").write_text(".pp/\n.pytest_cache/\n")
    (project / "tracked.txt").write_text("v1\n")
    git("add", ".gitignore", "tracked.txt")
    git("commit", "-m", "init")

    action = {"fn": lambda: Result("completed", "ok", [], None), "n": 0}

    class FakeDriver:
        async def run(self, plan, previous, prompt, bind, compact=False):
            action["n"] += 1
            bind(f"thread-{action['n']}", f"native-{action['n']}")
            res = action["fn"]()
            return await res if asyncio.iscoroutine(res) else res

    monkeypatch.setattr(worker, "driver", lambda store, backend, aid: FakeDriver())

    with closing(Sessions(paths)) as store:
        service = Service(store)
        rev_preset = store.save(Profile(name="reviewer"))
        reviewer = await service.agent_create(
            "codex", name="Rev", preset_id=rev_preset["preset_id"]
        )
        coder = await service.agent_create("codex", name="Coder")
        rev_id, coder_id = reviewer["agent_id"], coder["agent_id"]

        async def run_turn(aid, fn):
            action["fn"] = fn
            with store.write():
                tid = store.reserve(aid, "check", "send")
            await worker.execute(store, aid, tid)
            return tid

        # 1. Modifying tracked + creating untracked file is reported on run/wait/get/messages.
        from agent_hub.biz import jobs

        def edit_files():
            (project / "tracked.txt").write_text("v2\n")
            (project / "new.txt").write_text("added\n")
            return Result("completed", "done", [], None)

        action["fn"] = edit_files

        def inline_start(s, aid, prompt, act, *, source=None):
            with s.write():
                key = s.reserve(aid, prompt, act, source=source)
            asyncio.get_running_loop().create_task(worker.execute(s, aid, key))
            return key

        monkeypatch.setattr(jobs, "start", inline_start)
        ran = await service.agent_run(
            "codex", prompt="review", preset_id=rev_preset["preset_id"], wait=True, timeout_sec=5
        )
        assert ran["status"] == "completed"
        assert ran["workspace_changed"] == ["new.txt", "tracked.txt"]
        assert "回合期间工作区有变化" in ran["workspace_note"]
        waited = await service.agent_wait("codex", ran["agent_id"], ran["turn_id"], timeout_sec=1)
        assert waited["workspace_changed"] == ["new.txt", "tracked.txt"]
        assert "回合期间工作区有变化" in waited["workspace_note"]
        got = service.agent_get("codex", ran["agent_id"])
        assert got["last_turn"]["workspace_changed"] == ["new.txt", "tracked.txt"]
        assert "回合期间工作区有变化" in got["last_turn"]["workspace_note"]
        msgs = service.agent_messages("codex", ran["agent_id"])["items"]
        assert msgs[-1]["workspace_changed"] == ["new.txt", "tracked.txt"]

        # 2. Pre-existing dirty files untouched + writing only to ignored directories -> clean.
        def touch_ignored():
            (project / ".pp/tmp").mkdir(parents=True, exist_ok=True)
            (project / ".pp/tmp/note.txt").write_text("ignored")
            (project / ".pytest_cache").mkdir(exist_ok=True)
            (project / ".pytest_cache/data").write_text("ignored")
            return Result("completed", "clean", [], None)

        tid = await run_turn(rev_id, touch_ignored)
        waited = await service.agent_wait("codex", rev_id, tid, timeout_sec=1)
        assert waited["status"] == "completed"
        assert waited["workspace_changed"] == []
        assert waited["workspace_note"] is None

        # 3. Clean no-op turn -> empty list.
        tid = await run_turn(rev_id, lambda: Result("completed", "noop", [], None))
        waited = await service.agent_wait("codex", rev_id, tid, timeout_sec=1)
        assert waited["status"] == "completed"
        assert waited["workspace_changed"] == []
        assert waited["workspace_note"] is None

        # 4. Failing turn that modified an already-dirty file still reports the change.
        def edit_then_fail():
            (project / "tracked.txt").write_text("v3\n")
            raise HubError("TURN_FAILED", "boom")

        tid = await run_turn(rev_id, edit_then_fail)
        waited = await service.agent_wait("codex", rev_id, tid, timeout_sec=1)
        assert waited["status"] == "error"
        assert waited["error"]["code"] == "TURN_FAILED"
        assert waited["workspace_changed"] == ["tracked.txt"]
        assert "回合期间工作区有变化" in waited["workspace_note"]

        # 5. Cancelled turn that modified a file still reports the change.
        with store.write():
            cancel_tid = store.reserve(rev_id, "cancel-me", "send")

        async def edit_then_cancel():
            (project / "cancelled.txt").write_text("partial\n")
            store.cancel(rev_id, cancel_tid)
            await asyncio.sleep(5)

        action["fn"] = edit_then_cancel
        await worker.execute(store, rev_id, cancel_tid)
        waited = await service.agent_wait("codex", rev_id, cancel_tid, timeout_sec=1)
        assert waited["status"] == "cancelled"
        assert waited["workspace_changed"] == ["cancelled.txt"]
        assert "回合期间工作区有变化" in waited["workspace_note"]

        # 6. Non-deny_write agent is not checked even when it modifies files.
        def coder_edit():
            (project / "coder.txt").write_text("ok\n")
            return Result("completed", "edited", [], None)

        tid = await run_turn(coder_id, coder_edit)
        waited = await service.agent_wait("codex", coder_id, tid, timeout_sec=1)
        assert waited["status"] == "completed"
        assert waited["workspace_changed"] is None
        assert waited["workspace_note"] is None

    # 7. Non-git directory skips check and notes it in workspace_note.
    plain_dir = tmp_path / "plain_project"
    plain_dir.mkdir()
    plain_paths = Paths(plain_dir, tmp_path / "plain_state")
    with closing(Sessions(plain_paths)) as store:
        service = Service(store)
        rev_preset = store.save(Profile(name="reviewer"))
        rev = await service.agent_create("codex", name="Rev", preset_id=rev_preset["preset_id"])
        action["fn"] = lambda: Result("completed", "ok", [], None)
        with store.write():
            tid = store.reserve(rev["agent_id"], "check", "send")
        await worker.execute(store, rev["agent_id"], tid)
        waited = await service.agent_wait("codex", rev["agent_id"], tid, timeout_sec=1)
        assert waited["status"] == "completed"
        assert waited["workspace_changed"] is None
        assert waited["workspace_note"] and "未检测" in waited["workspace_note"]

    # 8. Legacy DB without workspace_changed / workspace_note migrates cleanly.
    legacy_dir = tmp_path / "legacy_project"
    legacy_dir.mkdir()
    legacy_paths = Paths(legacy_dir, tmp_path / "legacy_state")
    with closing(sqlite3.connect(legacy_paths.directory / "hub.db")) as raw:
        raw.executescript(
            """
            CREATE TABLE agents(
                agent_id TEXT PRIMARY KEY, name TEXT NOT NULL, config TEXT NOT NULL,
                active_session_id TEXT NOT NULL, rewind_pid INTEGER, closed INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL
            );
            CREATE TABLE sessions(
                session_id TEXT PRIMARY KEY, agent_id TEXT NOT NULL REFERENCES agents ON DELETE CASCADE,
                title TEXT NOT NULL, thread_id TEXT UNIQUE, created_at TEXT NOT NULL
            );
            CREATE TABLE turns(
                turn_id TEXT PRIMARY KEY, agent_id TEXT NOT NULL REFERENCES agents ON DELETE CASCADE,
                session_id TEXT NOT NULL REFERENCES sessions ON DELETE CASCADE, action TEXT NOT NULL,
                prompt TEXT NOT NULL, status TEXT NOT NULL, pid INTEGER, cancel_requested INTEGER DEFAULT 0,
                previous TEXT, native_turn TEXT, answer TEXT NOT NULL DEFAULT '', usage TEXT, trace TEXT, error TEXT,
                created_at TEXT NOT NULL, finished_at TEXT
            );
            INSERT INTO agents VALUES('agt-1','Old','{"backend":"codex","profile":{"name":"Old"},"preset_id":null,"deny_write":false}','ses-1',NULL,0,'2026-01-01T00:00:00+00:00');
            INSERT INTO sessions VALUES('ses-1','agt-1','New session',NULL,'2026-01-01T00:00:00+00:00');
            INSERT INTO turns VALUES('turn-1','agt-1','ses-1','send','hi','completed',NULL,0,NULL,NULL,'ok',NULL,'[]',NULL,'2026-01-01T00:00:00+00:00','2026-01-01T00:00:01+00:00');
            """
        )
    with closing(Sessions(legacy_paths)) as store:
        old_turn = store.turn("agt-1", "turn-1")
        assert old_turn["workspace_changed"] is None
        assert old_turn["workspace_note"] is None


async def test_create_warns_without_file_tools(paths, monkeypatch):
    from agent_hub.biz import jobs

    with closing(Sessions(paths)) as store:
        service = Service(store)

        # AGY without native file tools and without myai_tools -> created with warning.
        agy_search = await service.agent_create(
            "agy", permissions=Permissions(builtins={"agy": ["search_web"]})
        )
        assert agy_search["agent_id"]
        assert len(agy_search["warnings"]) == 1
        assert "按配置推断" in agy_search["warnings"][0]
        assert "该 Agent 没有文件读写工具" in agy_search["warnings"][0]
        assert (
            ".mcp.json" in agy_search["warnings"][0] and "myai_tools" in agy_search["warnings"][0]
        )

        # Codex without shell/apply_patch and without myai_tools -> created with warning.
        codex_search = await service.agent_create(
            "codex", permissions=Permissions(builtins={"codex": ["web_search"]})
        )
        assert len(codex_search["warnings"]) == 1
        assert "按配置推断" in codex_search["warnings"][0]
        assert "该 Agent 没有文件读写工具" in codex_search["warnings"][0]

        # agent_run also propagates warnings.
        def fake_start(s, aid, prompt, action, *, source=None):
            with s.write():
                return s.reserve(aid, prompt, action, source=source)

        monkeypatch.setattr(jobs, "start", fake_start)
        run_res = await service.agent_run(
            "codex",
            prompt="hello",
            permissions=Permissions(builtins={"codex": ["web_search"]}),
            wait=False,
        )
        assert run_res["warnings"] == codex_search["warnings"]

        # Native file/shell tools clear the warning.
        for backend, tool in (
            ("agy", "read_file"),
            ("agy", "run_command"),
            ("codex", "shell"),
            ("codex", "apply_patch"),
        ):
            ok = await service.agent_create(
                backend, permissions=Permissions(builtins={backend: [tool]})
            )
            assert ok["warnings"] == []

        # myai_tools with only terminal_exec (no FILE_TOOLS) still warns; adding fs_read clears it
        # once discovery confirms myai_tools exposes fs_read.
        from unittest.mock import AsyncMock

        from agent_hub.biz import runtime

        (paths.project / ".mcp.json").write_text(
            json.dumps({"mcpServers": {"myai_tools": {"command": "unused"}}})
        )
        probe = AsyncMock(return_value=["fs_read"])
        monkeypatch.setattr(runtime, "discover", probe)
        no_file_mcp = await service.agent_create(
            "agy",
            permissions=Permissions(
                builtins={"agy": ["search_web"]},
                mcp_servers=["myai_tools"],
                mcp_tools={"myai_tools": ["terminal_exec"]},
            ),
        )
        assert len(no_file_mcp["warnings"]) == 1
        assert no_file_mcp["file_tools"] == "none"
        probe.assert_not_awaited()
        with_file_mcp = await service.agent_create(
            "agy",
            permissions=Permissions(
                builtins={"agy": ["search_web"]},
                mcp_servers=["myai_tools"],
                mcp_tools={"myai_tools": ["fs_read"]},
            ),
        )
        assert with_file_mcp["warnings"] == []
        assert with_file_mcp["file_tools"] == "mcp_verified"
        probe.assert_awaited_once()


def test_preset_baselines_trimmed_and_migrated(paths, tmp_path):
    import sqlite3

    with closing(Store(paths)) as store:
        local = store.save(
            Profile(
                name="secret-local",
                description="LOCAL SECRET DESC",
                system_prompt="LOCAL SECRET PROMPT",
                permissions=Permissions(mcp_servers=["myai_tools"]),
            )
        )
        # Rename and delete both write baselines without storing prompt/description.
        store.save(
            Profile(
                name="renamed-local",
                description="RENAMED SECRET DESC",
                system_prompt="RENAMED SECRET PROMPT",
                permissions=Permissions(mcp_servers=["myai_tools"]),
            ),
            local["preset_id"],
        )
        store.delete(local["preset_id"])

        shared = store.save(
            Profile(
                name="coder",
                description="GLOBAL SECRET DESC",
                system_prompt="GLOBAL SECRET PROMPT",
                permissions=Permissions(mcp_servers=[]),
            ),
            shared=True,
        )
        store.delete(shared["preset_id"], shared=True)

        for db in ("main", "global_settings"):
            rows = store.db.execute(f"SELECT name, profile FROM {db}.preset_baselines").fetchall()
            assert rows
            for row in rows:
                assert "SECRET" not in row["profile"]
                assert set(json.loads(row["profile"])) == {"permissions"}

    # Legacy DB with full Profile JSON in preset_baselines is trimmed during migration.
    legacy_dir = tmp_path / "legacy_baseline_proj"
    legacy_dir.mkdir()
    legacy_paths = Paths(legacy_dir, tmp_path / "legacy_baseline_state")
    full_local = Profile(
        name="old-local",
        description="LEGACY LOCAL DESC",
        system_prompt="LEGACY LOCAL PROMPT",
        permissions=Permissions(mcp_servers=["myai_tools"]),
    ).model_dump_json()
    full_global = Profile(
        name="coder",
        description="LEGACY GLOBAL DESC",
        system_prompt="LEGACY GLOBAL PROMPT",
        permissions=Permissions(mcp_servers=[]),
    ).model_dump_json()
    with closing(sqlite3.connect(legacy_paths.directory / "hub.db")) as raw:
        raw.execute(
            "CREATE TABLE preset_baselines(name TEXT PRIMARY KEY, profile TEXT NOT NULL, deny_write INTEGER NOT NULL)"
        )
        raw.execute("INSERT INTO preset_baselines VALUES(?,?,?)", ("old-local", full_local, 1))
        raw.commit()
    with closing(sqlite3.connect(legacy_paths.data / "operator.db")) as raw:
        raw.execute(
            "CREATE TABLE preset_baselines(name TEXT PRIMARY KEY, profile TEXT NOT NULL, deny_write INTEGER NOT NULL)"
        )
        raw.execute("INSERT INTO preset_baselines VALUES(?,?,?)", ("coder", full_global, 0))
        raw.commit()

    with closing(Store(legacy_paths)) as store:
        for db in ("main", "global_settings"):
            for row in store.db.execute(f"SELECT profile FROM {db}.preset_baselines").fetchall():
                assert "LEGACY" not in row["profile"]
                assert set(json.loads(row["profile"])) == {"permissions"}
        baselines = store.baselines()
        assert baselines[("project", "old-local")]["permissions"]["mcp_servers"] == ["myai_tools"]
        assert baselines[("project", "old-local")]["deny_write"] is True
        assert baselines[("global", "coder")]["permissions"]["mcp_servers"] == []
        assert baselines[("global", "coder")]["deny_write"] is False


def test_workspace_large_file_staged_and_budget(paths, monkeypatch):
    import hashlib
    import subprocess

    from agent_hub.logic import workspace

    project = paths.project

    def git(*args):
        subprocess.run(["git", "-C", str(project), *args], check=True, capture_output=True)

    git("init")
    git("config", "user.email", "test@example.invalid")
    git("config", "user.name", "Test")
    (project / "staged.txt").write_text("v1\n")
    (project / "small.txt").write_text("s1\n")
    git("add", "staged.txt", "small.txt")
    git("commit", "-m", "init")

    # Verify snapshot never runs `git diff ... --binary` and uses stat (not content hash) for >1MB files.
    big = project / "big.bin"
    big.write_bytes(b"x" * (1024 * 1024 + 4096))
    (project / "small.txt").write_text("s2\n")

    seen_git_args = []
    real_run = subprocess.run

    def spy_run(cmd, *args, **kwargs):
        seen_git_args.append(cmd)
        return real_run(cmd, *args, **kwargs)

    hashed_files = []
    real_digest = hashlib.file_digest

    def spy_digest(fh, algo):
        hashed_files.append(Path(fh.name).name)
        return real_digest(fh, algo)

    monkeypatch.setattr(workspace.subprocess, "run", spy_run)
    monkeypatch.setattr(workspace.hashlib, "file_digest", spy_digest)

    before = workspace.snapshot(project)
    assert before.snapshot is not None
    assert not any("--binary" in cmd for cmd in seen_git_args)
    assert "small.txt" in hashed_files
    assert "big.bin" not in hashed_files

    # Modifying >1MB file size/mtime is detected without hashing its bytes.
    big.write_bytes(b"x" * (1024 * 1024 + 4097))
    changed, note = workspace.compare(project, before)
    assert changed == ["big.bin"]
    assert note and "回合期间工作区有变化" in note
    assert "big.bin" not in hashed_files

    # Staged-only modification (same XY="MM", same worktree content, different index blob SHA) is detected.
    (project / "staged.txt").write_text("v2\n")
    git("add", "staged.txt")
    (project / "staged.txt").write_text("v3\n")
    before_stage = workspace.snapshot(project)
    assert before_stage.snapshot is not None
    (project / "staged.txt").write_text("v2-alt\n")
    git("add", "staged.txt")
    (project / "staged.txt").write_text("v3\n")
    changed_stage, note_stage = workspace.compare(project, before_stage)
    assert changed_stage == ["staged.txt"]
    assert note_stage and "回合期间工作区有变化" in note_stage

    # Exceeding the time budget returns None + timeout reason cleanly.
    timed = workspace.snapshot(project, budget=0)
    assert timed.snapshot is None
    assert timed.reason and "超时" in timed.reason
    changed_t, note_t = workspace.compare(project, timed)
    assert changed_t is None and note_t and "超时" in note_t


async def test_workspace_errors_non_utf8_and_isolation(paths, tmp_path, monkeypatch):
    import subprocess

    from agent_hub.biz import worker
    from agent_hub.logic import workspace
    from agent_hub.logic.backends.base import Result

    project = paths.project

    def git(*args):
        subprocess.run(["git", "-C", str(project), *args], check=True, capture_output=True)

    git("init")
    git("config", "user.email", "test@example.invalid")
    git("config", "user.name", "Test")
    (project / "a.txt").write_text("a\n")
    git("add", "a.txt")
    git("commit", "-m", "init")

    # 1. Non-UTF-8 filename is encoded safely with backslashreplace without crashing the turn.
    raw_name = b"bad_\xff\xfe.txt"
    action = {"fn": lambda: Result("completed", "kept", [], None), "n": 0}

    class FakeDriver:
        async def run(self, plan, previous, prompt, bind, compact=False):
            action["n"] += 1
            bind(f"thr-b3-{action['n']}", f"nat-{action['n']}")
            return action["fn"]()

    monkeypatch.setattr(worker, "driver", lambda store, backend, aid: FakeDriver())
    with closing(Sessions(paths)) as store:
        service = Service(store)
        rev_preset = store.save(Profile(name="reviewer"))
        rev = await service.agent_create("codex", name="Rev", preset_id=rev_preset["preset_id"])
        aid = rev["agent_id"]

        def write_non_utf8():
            with open(os.fsencode(project) + b"/" + raw_name, "wb") as fh:
                fh.write(b"raw")
            return Result("completed", "kept", [], None)

        action["fn"] = write_non_utf8
        with store.write():
            tid = store.reserve(aid, "check", "send")
        await worker.execute(store, aid, tid)
        res = await service.agent_wait("codex", aid, tid, timeout_sec=1)
        assert res["status"] == "completed" and res["answer"] == "kept"
        assert res["workspace_changed"] == [r"bad_\xff\xfe.txt"]
        assert "回合期间工作区有变化" in res["workspace_note"]
        assert r"bad_\xff\xfe.txt" in res["workspace_note"]

        # 2. Exceptions in snapshot or compare are isolated; turn result is preserved.
        action["fn"] = lambda: Result("completed", "kept", [], None)
        with monkeypatch.context() as mp:
            mp.setattr(worker, "snapshot", lambda p: (_ for _ in ()).throw(RuntimeError("boom1")))
            with store.write():
                tid2 = store.reserve(aid, "check2", "send")
            await worker.execute(store, aid, tid2)
            res2 = await service.agent_wait("codex", aid, tid2, timeout_sec=1)
            assert res2["status"] == "completed" and res2["answer"] == "kept"
            assert res2["workspace_changed"] is None and res2["workspace_note"]

        with monkeypatch.context() as mp:
            mp.setattr(worker, "compare", lambda p, b: (_ for _ in ()).throw(RuntimeError("boom2")))
            with store.write():
                tid3 = store.reserve(aid, "check3", "send")
            await worker.execute(store, aid, tid3)
            res3 = await service.agent_wait("codex", aid, tid3, timeout_sec=1)
            assert res3["status"] == "completed" and res3["answer"] == "kept"
            assert res3["workspace_changed"] is None and res3["workspace_note"]

    # 3. Distinct failure categories: non-git, git unavailable, timeout, corrupted repo.
    plain = tmp_path / "not_git"
    plain.mkdir()
    p_nongit = workspace.snapshot(plain)
    assert p_nongit.snapshot is None and "非 Git 仓库" in p_nongit.reason

    with monkeypatch.context() as mp:
        mp.setattr(
            workspace.subprocess,
            "run",
            lambda *a, **kw: (_ for _ in ()).throw(FileNotFoundError("no git")),
        )
        p_nogit = workspace.snapshot(project)
        assert p_nogit.snapshot is None and "git 不可用" in p_nogit.reason

    with monkeypatch.context() as mp:
        mp.setattr(
            workspace.subprocess,
            "run",
            lambda *a, **kw: (_ for _ in ()).throw(subprocess.TimeoutExpired("git", 1)),
        )
        p_timeout = workspace.snapshot(project)
        assert p_timeout.snapshot is None and "超时" in p_timeout.reason

    corrupt = tmp_path / "corrupt_repo"
    corrupt.mkdir()
    subprocess.run(["git", "-C", str(corrupt), "init"], check=True, capture_output=True)
    (corrupt / ".git/index").write_bytes(b"CORRUPT_INDEX_DATA")
    p_corrupt = workspace.snapshot(corrupt)
    assert p_corrupt.snapshot is None and "损坏" in p_corrupt.reason


def test_concurrent_legacy_db_migration(tmp_path):
    import sqlite3
    import subprocess
    import sys
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from agent_hub.logic.preset_store import Store

    legacy_sql = """
        CREATE TABLE agents(
            agent_id TEXT PRIMARY KEY, name TEXT NOT NULL, config TEXT NOT NULL,
            active_session_id TEXT NOT NULL, rewind_pid INTEGER, closed INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL
        );
        CREATE TABLE sessions(
            session_id TEXT PRIMARY KEY, agent_id TEXT NOT NULL REFERENCES agents ON DELETE CASCADE,
            title TEXT NOT NULL, thread_id TEXT UNIQUE, created_at TEXT NOT NULL
        );
        CREATE TABLE turns(
            turn_id TEXT PRIMARY KEY, agent_id TEXT NOT NULL REFERENCES agents ON DELETE CASCADE,
            session_id TEXT NOT NULL REFERENCES sessions ON DELETE CASCADE, action TEXT NOT NULL,
            prompt TEXT NOT NULL, status TEXT NOT NULL, pid INTEGER, cancel_requested INTEGER DEFAULT 0,
            previous TEXT, native_turn TEXT, answer TEXT NOT NULL DEFAULT '', usage TEXT, trace TEXT, error TEXT,
            created_at TEXT NOT NULL, finished_at TEXT
        );
    """

    def make_legacy(name: str) -> Paths:
        proj = tmp_path / f"{name}_proj"
        proj.mkdir()
        lp = Paths(proj, tmp_path / f"{name}_state")
        with closing(Store(lp)):
            pass
        with closing(sqlite3.connect(lp.directory / "hub.db")) as raw:
            raw.executescript(legacy_sql)
        return lp

    # 1. Multi-thread concurrent open of a legacy DB.
    thread_paths = make_legacy("threads")
    barrier = threading.Barrier(4)

    def opener(_):
        barrier.wait(timeout=5)
        with closing(Sessions(thread_paths)) as s:
            return s.agents(True)

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(opener, range(4)))
    assert results == [[], [], [], []]

    # 2. Multi-process concurrent open of a legacy DB.
    proc_paths = make_legacy("procs")
    code = "\n".join(
        [
            "import sys",
            "from contextlib import closing",
            "from pathlib import Path",
            "from agent_hub.logic.common import Paths",
            "from agent_hub.logic.sessions import Sessions",
            "p = Paths(Path(sys.argv[1]), Path(sys.argv[2]))",
            "with closing(Sessions(p)) as s:",
            "    assert s.agents(True) == []",
        ]
    )
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", code, str(proc_paths.project), str(proc_paths.data)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for _ in range(2)
    ]
    for proc in procs:
        out, err = proc.communicate(timeout=15)
        assert proc.returncode == 0, f"stdout={out} stderr={err}"

    for lp in (thread_paths, proc_paths):
        with closing(Sessions(lp)) as store:
            agent_cols = {r["name"] for r in store.db.execute("PRAGMA table_info(agents)")}
            turn_cols = {r["name"] for r in store.db.execute("PRAGMA table_info(turns)")}
            assert "source" not in agent_cols
            assert len(agent_cols) == 7
            assert {"workspace_changed", "workspace_note", "source"} <= turn_cols


async def test_send_requires_files_before_enqueue(paths, monkeypatch):
    from unittest.mock import AsyncMock, MagicMock

    from agent_hub.biz import jobs, runtime

    (paths.project / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"myai_tools": {"command": "unused"}}})
    )
    probe = AsyncMock(return_value=["fs_read"])
    monkeypatch.setattr(runtime, "discover", probe)
    start_spy = MagicMock(side_effect=AssertionError("should not enqueue turn"))
    monkeypatch.setattr(jobs, "start", start_spy)

    with closing(Sessions(paths)) as store:
        store.configure(Settings(mcp_only=True))
        service = Service(store)
        created = await service.agent_create("agy", name="McpOnly")
        aid = created["agent_id"]

        # myai_tools stops exposing file tools -> agent_send and agent_run reject before enqueue.
        probe.return_value = ["terminal_exec"]
        with pytest.raises(HubError) as send_exc:
            await service.agent_send("agy", aid, "hello")
        assert send_exc.value.code == "MYAI_REQUIRED"
        start_spy.assert_not_called()
        assert not store.messages(aid, None, None, 10, False)["items"]

        with pytest.raises(HubError) as run_exc:
            await service.agent_run("agy", prompt="hello")
        assert run_exc.value.code == "MYAI_REQUIRED"
        start_spy.assert_not_called()


async def test_last_turn_follows_active_session(paths):
    with closing(Sessions(paths)) as store:
        service = Service(store)
        created = await service.agent_create("codex", name="Multi")
        aid = created["agent_id"]
        s1 = created["active_session_id"]
        assert service.agent_get("codex", aid)["last_turn"] is None

        with store.write():
            t1 = store.reserve(aid, "p1", "send")
        store.finish(t1, "completed", answer="a1")
        assert service.agent_get("codex", aid)["last_turn"]["turn_id"] == t1

        # Creating a new empty session switches active_session_id -> last_turn becomes None.
        s2 = service.session_create("codex", aid, title="Second")["session_id"]
        assert service.agent_get("codex", aid)["last_turn"] is None

        with store.write():
            t2 = store.reserve(aid, "p2", "send")
        store.finish(t2, "completed", answer="a2")
        assert service.agent_get("codex", aid)["last_turn"]["turn_id"] == t2

        # Switching back to session 1 shows session 1's last turn again.
        service.session_switch("codex", aid, s1)
        assert service.agent_get("codex", aid)["last_turn"]["turn_id"] == t1
        service.session_switch("codex", aid, s2)
        assert service.agent_get("codex", aid)["last_turn"]["turn_id"] == t2


async def test_legacy_5333db6_shared_db_compat(paths, tmp_path):
    import sqlite3

    # 1. Fresh DB opened by new Sessions must accept exact 5333db6 SQL statements (7-col agents).
    with closing(Sessions(paths)) as store:
        service = Service(store)
        agent_cols = [r["name"] for r in store.db.execute("PRAGMA table_info(agents)")]
        assert agent_cols == [
            "agent_id",
            "name",
            "config",
            "active_session_id",
            "rewind_pid",
            "closed",
            "created_at",
        ]
        new_agent = store.create(
            "New",
            {
                "backend": "codex",
                "profile": Profile(name="New").model_dump(),
                "preset_id": None,
                "deny_write": False,
            },
            source="mcp",
        )
        assert new_agent["source"] == "mcp"

        # Simulate a running 5333db6 process using its exact SQL against the same hub.db.
        old_cfg = json.dumps(
            {
                "backend": "codex",
                "profile": Profile(name="OldProc").model_dump(),
                "preset_id": None,
                "deny_write": False,
            }
        )
        with closing(sqlite3.connect(paths.directory / "hub.db", isolation_level=None)) as old_db:
            old_db.execute("PRAGMA foreign_keys=ON")
            old_db.execute("BEGIN IMMEDIATE")
            old_db.execute(
                "INSERT INTO agents VALUES(?,?,?,?,NULL,0,?)",
                ("agt-5333", "OldProc", old_cfg, "ses-5333", "2026-01-01T00:00:00+00:00"),
            )
            old_db.execute(
                "INSERT INTO sessions VALUES(?,?,?,NULL,?)",
                ("ses-5333", "agt-5333", "New session", "2026-01-01T00:00:00+00:00"),
            )
            old_db.commit()
            old_db.execute(
                """INSERT INTO turns(turn_id,agent_id,session_id,action,prompt,status,created_at,previous)
                   VALUES (?,?,?,?,?,'running',?,?)""",
                (
                    "turn-5333",
                    "agt-5333",
                    "ses-5333",
                    "send",
                    "hi from 5333db6",
                    "2026-01-01T00:00:01+00:00",
                    None,
                ),
            )
            old_db.execute("UPDATE turns SET pid=? WHERE turn_id=?", (999999, "turn-5333"))
            old_db.execute("UPDATE turns SET native_turn=? WHERE turn_id=?", ("nat-1", "turn-5333"))
            old_db.execute(
                """UPDATE turns SET status=?, answer=?, usage=?, trace=?, error=?, finished_at=?
                   WHERE turn_id=? AND status='running'""",
                (
                    "completed",
                    "old-ok",
                    json.dumps(None),
                    json.dumps([]),
                    json.dumps(None),
                    "2026-01-01T00:00:02+00:00",
                    "turn-5333",
                ),
            )

        got = service.agent_get("codex", "agt-5333")
        assert got["source"] is None
        assert got["last_turn"]["status"] == "completed"
        assert got["last_turn"]["answer"] == "old-ok"
        assert got["last_turn"]["source"] is None
        assert got["last_turn"]["workspace_changed"] is None
        assert got["last_turn"]["workspace_note"] is None

        # Deleting an agent cascades to agent_sources.
        store.lifecycle(new_agent["agent_id"], "delete")
        assert (
            store.db.execute(
                "SELECT 1 FROM agent_sources WHERE agent_id=?", (new_agent["agent_id"],)
            ).fetchone()
            is None
        )

    # 2. Dev DB already migrated to 8-column agents.source migrates rows to agent_sources and drops the column.
    dev_proj = tmp_path / "dev_8col_proj"
    dev_proj.mkdir()
    dev_paths = Paths(dev_proj, tmp_path / "dev_8col_state")
    with closing(sqlite3.connect(dev_paths.directory / "hub.db")) as raw:
        raw.executescript(
            """
            CREATE TABLE agents(
                agent_id TEXT PRIMARY KEY, name TEXT NOT NULL, config TEXT NOT NULL,
                active_session_id TEXT NOT NULL, rewind_pid INTEGER, closed INTEGER NOT NULL DEFAULT 0,
                source TEXT, created_at TEXT NOT NULL
            );
            CREATE TABLE sessions(
                session_id TEXT PRIMARY KEY, agent_id TEXT NOT NULL REFERENCES agents ON DELETE CASCADE,
                title TEXT NOT NULL, thread_id TEXT UNIQUE, created_at TEXT NOT NULL
            );
            CREATE TABLE turns(
                turn_id TEXT PRIMARY KEY, agent_id TEXT NOT NULL REFERENCES agents ON DELETE CASCADE,
                session_id TEXT NOT NULL REFERENCES sessions ON DELETE CASCADE, action TEXT NOT NULL,
                prompt TEXT NOT NULL, status TEXT NOT NULL, pid INTEGER, cancel_requested INTEGER DEFAULT 0,
                previous TEXT, native_turn TEXT, answer TEXT NOT NULL DEFAULT '', usage TEXT, trace TEXT, error TEXT,
                workspace_changed TEXT, workspace_note TEXT, source TEXT,
                created_at TEXT NOT NULL, finished_at TEXT
            );
            INSERT INTO agents VALUES('agt-mcp','M','{"backend":"codex","profile":{"name":"M","models":{},"permissions":{}},"preset_id":null,"deny_write":false}','ses-m',NULL,0,'mcp','2026-01-01T00:00:00+00:00');
            INSERT INTO agents VALUES('agt-con','C','{"backend":"codex","profile":{"name":"C","models":{},"permissions":{}},"preset_id":null,"deny_write":false}','ses-c',NULL,0,'console','2026-01-01T00:00:01+00:00');
            INSERT INTO agents VALUES('agt-nil','N','{"backend":"codex","profile":{"name":"N","models":{},"permissions":{}},"preset_id":null,"deny_write":false}','ses-n',NULL,0,NULL,'2026-01-01T00:00:02+00:00');
            INSERT INTO sessions VALUES('ses-m','agt-mcp','New session',NULL,'2026-01-01T00:00:00+00:00');
            INSERT INTO sessions VALUES('ses-c','agt-con','New session',NULL,'2026-01-01T00:00:01+00:00');
            INSERT INTO sessions VALUES('ses-n','agt-nil','New session',NULL,'2026-01-01T00:00:02+00:00');
            """
        )
    with closing(Sessions(dev_paths)) as store:
        cols = [r["name"] for r in store.db.execute("PRAGMA table_info(agents)")]
        assert cols == [
            "agent_id",
            "name",
            "config",
            "active_session_id",
            "rewind_pid",
            "closed",
            "created_at",
        ]
        assert store.agent("agt-mcp")["source"] == "mcp"
        assert store.agent("agt-con")["source"] == "console"
        assert store.agent("agt-nil")["source"] is None
        # Old 7-value columnless INSERT now works on the migrated dev DB too.
        with closing(sqlite3.connect(dev_paths.directory / "hub.db", isolation_level=None)) as old:
            old.execute(
                "INSERT INTO agents VALUES(?,?,?,?,NULL,0,?)",
                ("agt-after", "Old", old_cfg, "ses-after", "2026-01-02T00:00:00+00:00"),
            )
            old.execute(
                "INSERT INTO sessions VALUES(?,?,?,NULL,?)",
                ("ses-after", "agt-after", "New session", "2026-01-02T00:00:00+00:00"),
            )
        assert store.agent("agt-after")["source"] is None


def test_baseline_trim_transactional_race(tmp_path, monkeypatch):
    import sqlite3

    proj = tmp_path / "race_baseline_proj"
    proj.mkdir()
    race_paths = Paths(proj, tmp_path / "race_baseline_state")
    stale_full = Profile(
        name="coder",
        description="OLD",
        system_prompt="OLD PROMPT",
        permissions=Permissions(mcp_servers=["old_srv"]),
    ).model_dump_json()
    newer_trimmed = json.dumps({"permissions": Permissions(mcp_servers=[]).model_dump()})
    with closing(sqlite3.connect(race_paths.data / "operator.db")) as raw:
        raw.execute(
            "CREATE TABLE preset_baselines(name TEXT PRIMARY KEY, profile TEXT NOT NULL, deny_write INTEGER NOT NULL)"
        )
        raw.execute("INSERT INTO preset_baselines VALUES(?,?,?)", ("coder", stale_full, 0))
        raw.commit()

    real_write = Store.write
    injected = {"done": False}

    def racing_write(self):
        if not injected["done"]:
            injected["done"] = True
            with closing(sqlite3.connect(race_paths.data / "operator.db")) as other:
                other.execute(
                    "UPDATE preset_baselines SET profile=? WHERE name='coder'",
                    (newer_trimmed,),
                )
                other.commit()
        return real_write(self)

    monkeypatch.setattr(Store, "write", racing_write)
    with closing(Store(race_paths)) as store:
        assert injected["done"]
        row = store.db.execute(
            "SELECT profile FROM global_settings.preset_baselines WHERE name='coder'"
        ).fetchone()
        assert json.loads(row["profile"])["permissions"]["mcp_servers"] == []


async def test_workspace_blocking_file_read_honors_deadline(paths, monkeypatch):
    import subprocess
    import threading
    import time

    from agent_hub.biz import worker
    from agent_hub.logic import workspace
    from agent_hub.logic.backends.base import Result

    project = paths.project

    def git(*args):
        subprocess.run(["git", "-C", str(project), *args], check=True, capture_output=True)

    git("init")
    git("config", "user.email", "test@example.invalid")
    git("config", "user.name", "Test")
    (project / "slow.txt").write_text("v1\n")
    git("add", "slow.txt")
    git("commit", "-m", "init")
    (project / "slow.txt").write_text("v2\n")

    release = threading.Event()
    real_digest = workspace.hashlib.file_digest

    def blocking_digest(fh, algo):
        if Path(fh.name).name == "slow.txt":
            release.wait(timeout=5.0)
        return real_digest(fh, algo)

    monkeypatch.setattr(workspace.hashlib, "file_digest", blocking_digest)
    try:
        # 1. Direct snapshot call honors overall deadline even when a single file read blocks.
        t0 = time.monotonic()
        probe = workspace.snapshot(project, budget=0.15)
        elapsed = time.monotonic() - t0
        assert elapsed < 1.0, f"snapshot took {elapsed:.2f}s despite 0.15s budget"
        assert probe.snapshot is None
        assert probe.reason and "超时" in probe.reason

        # 2. worker.execute honors overall deadline during before-snapshot and after-compare,
        # preserving the turn's completed result.
        monkeypatch.setattr(worker, "WORKSPACE_TIMEOUT", 0.15)
        call_n = 0

        class FakeDriver:
            async def run(self, plan, previous, prompt, bind, compact=False):
                nonlocal call_n
                call_n += 1
                bind(f"thr-slow-{call_n}", f"nat-{call_n}")
                return Result("completed", f"kept-{call_n}", [], None)

        monkeypatch.setattr(worker, "driver", lambda store, backend, aid: FakeDriver())
        with closing(Sessions(paths)) as store:
            service = Service(store)
            rev_preset = store.save(Profile(name="reviewer"))
            rev = await service.agent_create("codex", name="Rev", preset_id=rev_preset["preset_id"])
            aid = rev["agent_id"]

            # Block on before-snapshot (slow.txt is already dirty).
            t1 = time.monotonic()
            with store.write():
                tid1 = store.reserve(aid, "p1", "send")
            await worker.execute(store, aid, tid1)
            elapsed1 = time.monotonic() - t1
            assert elapsed1 < 1.0, f"worker before-snapshot took {elapsed1:.2f}s"
            res1 = await service.agent_wait("codex", aid, tid1, timeout_sec=1)
            assert res1["status"] == "completed" and res1["answer"] == "kept-1"
            assert res1["workspace_changed"] is None
            assert res1["workspace_note"] and "超时" in res1["workspace_note"]

            # Clean before-snapshot, then dirty slow.txt during turn so after-compare blocks.
            git("checkout", "--", "slow.txt")

            class DirtyDriver:
                async def run(self, plan, previous, prompt, bind, compact=False):
                    bind("thr-slow-after", "nat-after")
                    (project / "slow.txt").write_text("v3\n")
                    return Result("completed", "kept-after", [], None)

            monkeypatch.setattr(worker, "driver", lambda store, backend, aid: DirtyDriver())
            t2 = time.monotonic()
            with store.write():
                tid2 = store.reserve(aid, "p2", "send")
            await worker.execute(store, aid, tid2)
            elapsed2 = time.monotonic() - t2
            assert elapsed2 < 1.0, f"worker after-compare took {elapsed2:.2f}s"
            res2 = await service.agent_wait("codex", aid, tid2, timeout_sec=1)
            assert res2["status"] == "completed" and res2["answer"] == "kept-after"
            assert res2["workspace_changed"] is None
            assert res2["workspace_note"] and "超时" in res2["workspace_note"]
    finally:
        release.set()


async def test_file_tools_states_and_normal_mode_discovery(paths, monkeypatch):
    from unittest.mock import AsyncMock

    from agent_hub.biz import jobs, runtime

    (paths.project / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"myai_tools": {"command": "unused"}}})
    )
    probe = AsyncMock(return_value=["terminal_exec"])
    monkeypatch.setattr(runtime, "discover", probe)

    def fake_start(s, aid, prompt, action, *, source=None):
        with s.write():
            return s.reserve(aid, prompt, action, source=source)

    monkeypatch.setattr(jobs, "start", fake_start)

    with closing(Sessions(paths)) as store:
        service = Service(store)

        # 1. Normal mode: catalog has myai_tools, no native file tools, but service ONLY exposes
        # terminal_exec -> discovery runs on create/run, warns, and reports file_tools="none".
        no_files = await service.agent_create(
            "agy",
            name="TermOnly",
            permissions=Permissions(builtins={"agy": ["search_web"]}, mcp_servers=["myai_tools"]),
        )
        assert no_files["file_tools"] == "none"
        assert no_files["warnings"] and "myai_tools" in no_files["warnings"][0]
        assert probe.await_count == 1

        run_term = await service.agent_run(
            "codex",
            prompt="hello",
            name="RunTermOnly",
            permissions=Permissions(builtins={"codex": ["web_search"]}, mcp_servers=["myai_tools"]),
            wait=False,
        )
        assert run_term["file_tools"] == "none"
        assert run_term["warnings"] and "myai_tools" in run_term["warnings"][0]
        assert probe.await_count == 2

        # list/get must NOT start any MCP service and report file_tools="none".
        assert service.agent_get("agy", no_files["agent_id"])["file_tools"] == "none"
        assert service.agent_list("agy")["agents"][0]["file_tools"] == "none"
        assert probe.await_count == 2

        # 2. Normal mode: service actually exposes fs_read -> mcp_verified, no warnings.
        probe.return_value = ["fs_read", "terminal_exec"]
        verified = await service.agent_create(
            "agy",
            name="VerifiedMcp",
            permissions=Permissions(builtins={"agy": ["search_web"]}, mcp_servers=["myai_tools"]),
        )
        assert verified["file_tools"] == "mcp_verified"
        assert verified["warnings"] == []
        assert probe.await_count == 3

        assert service.agent_get("agy", verified["agent_id"])["file_tools"] == "mcp_verified"
        listed_agy = {a["agent_id"]: a for a in service.agent_list("agy")["agents"]}
        assert listed_agy[verified["agent_id"]]["file_tools"] == "mcp_verified"
        assert probe.await_count == 3

        # 3. Native file tools -> file_tools="native", never calls discover.
        native_agent = await service.agent_create(
            "agy",
            name="Native",
            permissions=Permissions(builtins={"agy": ["read_file"]}, mcp_servers=["myai_tools"]),
        )
        assert native_agent["file_tools"] == "native"
        assert native_agent["warnings"] == []
        assert probe.await_count == 3
        assert service.agent_get("agy", native_agent["agent_id"])["file_tools"] == "native"

        # 4. mcp_unverified on query when config changed and was never probed (no discover on list/get).
        (paths.project / ".mcp.json").write_text(
            json.dumps({"mcpServers": {"myai_tools": {"command": "unused-v2"}}})
        )
        assert service.agent_get("agy", verified["agent_id"])["file_tools"] == "mcp_unverified"
        listed_after = {a["agent_id"]: a for a in service.agent_list("agy")["agents"]}
        assert listed_after[verified["agent_id"]]["file_tools"] == "mcp_unverified"
        assert listed_after[native_agent["agent_id"]]["file_tools"] == "native"
        assert probe.await_count == 3

        # 5. Normal mode: discover fails with MCP_CONNECT -> does NOT reject creation;
        # warns and reports file_tools="mcp_unverified".
        probe.side_effect = HubError("MCP_CONNECT", "myai_tools 无法获取工具")
        unreach = await service.agent_create(
            "agy",
            name="Unreach",
            permissions=Permissions(builtins={"agy": ["search_web"]}, mcp_servers=["myai_tools"]),
        )
        assert unreach["file_tools"] == "mcp_unverified"
        assert unreach["warnings"] and "myai_tools" in unreach["warnings"][0]
        assert service.agent_get("agy", unreach["agent_id"])["file_tools"] == "mcp_unverified"
