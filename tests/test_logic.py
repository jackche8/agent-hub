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
        assert "mode" not in store.preset(pid)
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
        assert "mode" not in coder and coder["models"] == local.models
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
        resumed = await agy.session(cli, limited, first)
        assert first == resumed
        assert "run_command" not in (agy.home / ".gemini/config/agents/agent-test.md").read_text()
    assert not hasattr(agy, "rewind")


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
        info = await codex.thread(rpc, plan, ephemeral=True)
        tid = info.thread_id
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
    assert not policy.custom
    assert "--agent" not in agy.prepare_payload(policy)[0]
    profile_dir = agy.prepare(policy)
    config = profile_dir / "config"
    assert (profile_dir / "GEMINI.md").read_text() == "only MCP"
    assert not (config / "agents/agent-a.md").exists()
    hooks = json.loads((config / "hooks.json").read_text())
    matcher = hooks["hub-tool-guard"]["PreToolUse"][0]["matcher"]
    import re

    assert re.search(matcher, "run_command") and re.search(matcher, "invoke_subagent")
    assert not re.search(matcher, "search_web")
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
        store.bind_session(key, f"s{i}")
        store.bind_turn(key, None)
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
    delegates = {
        "invoke_subagent",
        "define_subagent",
        "manage_subagents",
        "swarm_manage",
        "swarm_post_message",
        "swarm_read_board",
        "swarm_wait",
    }
    for permissions, deny in (
        (Permissions(mcp_servers=[]), False),
        (Permissions(mcp_tools={"local": ["read"]}), False),
        (Permissions(builtins={"agy": ["invoke_subagent", "ask_question"]}), False),
        (Permissions(), True),
    ):
        append_plan = compile_plan(
            "agy",
            Settings(mode="append", permissions=permissions),
            Profile(name="test"),
            {},
            deny_write=deny,
        )
        assert not append_plan.custom and not delegates.intersection(append_plan.native)
        replace_plan = compile_plan(
            "agy",
            Settings(mode="replace", permissions=permissions),
            Profile(name="test"),
            {},
            deny_write=deny,
        )
        assert replace_plan.custom and not delegates.intersection(replace_plan.native)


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
    from agent_hub.logic.tool_policy import AGY_BASE_PROMPT

    catalog = {"myai_tools": {"command": "unused"}}
    # Without agy_prompt() base-prompt prepending, every mode gets the full 24000 UTF-8 byte budget.
    exact_3 = "测" * 8000
    assert len(exact_3.encode()) == 24000
    over_3 = "测" * 8001
    assert len(over_3.encode()) == 24003
    exact_4 = "😀" * 6000
    assert len(exact_4.encode()) == 24000
    over_4 = "😀" * 6001
    assert len(over_4.encode()) == 24004
    over_1 = exact_3 + "a"
    assert len(over_1.encode()) == 24001

    append_only = Settings(mcp_only=True, mode="append")
    replace_only = Settings(mcp_only=True, mode="replace")
    for text in (exact_3, exact_4):
        plan_append = compile_plan(
            "agy", append_only, Profile(name="t", system_prompt=text), catalog
        )
        assert not plan_append.custom and plan_append.prompt == text
        pdir = Agy(paths, "ok").prepare(plan_append)
        assert (pdir / "GEMINI.md").read_text() == text
        assert len((pdir / "GEMINI.md").read_text().encode()) == 24000
        assert not (pdir / "config/agents/ok.md").exists()

        plan_replace = compile_plan(
            "agy", replace_only, Profile(name="t", system_prompt=text), catalog
        )
        assert plan_replace.custom and plan_replace.prompt == text
        md = (Agy(paths, "ok").prepare(plan_replace) / "config/agents/ok.md").read_text()
        body = md.split("---\n", 2)[2].removesuffix("\n")
        assert body == text and len(body.encode()) == 24000

    # Empty prompt in append+mcp_only leaves GEMINI.md empty (official default agent keeps its own
    # system prompt); empty prompt in replace+mcp_only still falls back to AGY_BASE_PROMPT.
    empty_append = compile_plan("agy", append_only, Profile(name="t", system_prompt=""), catalog)
    assert (Agy(paths, "empty").prepare(empty_append) / "GEMINI.md").read_text() == ""
    empty_replace = compile_plan("agy", replace_only, Profile(name="t", system_prompt=""), catalog)
    empty_md = (Agy(paths, "empty").prepare(empty_replace) / "config/agents/empty.md").read_text()
    assert empty_md.split("---\n", 2)[2].removesuffix("\n") == AGY_BASE_PROMPT

    for settings in (append_only, replace_only, Settings(mcp_only=False, mode="append")):
        for text in (over_1, over_3, over_4):
            with pytest.raises(HubError) as exc:
                compile_plan("agy", settings, Profile(name="t", system_prompt=text), catalog)
            assert exc.value.code == "PROMPT_LIMIT"

    # Rejected at agent_create before persisting an agent.
    (paths.project / ".mcp.json").write_text(json.dumps({"mcpServers": catalog}))
    with closing(Sessions(paths)) as store:
        store.configure(append_only)
        service = Service(store)
        with pytest.raises(HubError) as exc:
            await service.agent_create("agy", system_prompt=over_1)
        assert exc.value.code == "PROMPT_LIMIT"
        assert not store.agents(True)


async def test_deny_write_workspace_detection(paths, tmp_path, monkeypatch):
    import asyncio
    import sqlite3
    import subprocess

    from agent_hub.biz.runner import Runner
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

    class _FakeCli:
        def __init__(self):
            self.is_alive = True
            self.interrupted = asyncio.Event()

        async def __aenter__(self):
            return self

        async def request(self, method, params, timeout=30):
            if method == "turn/interrupt":
                self.interrupted.set()
            return {}

        async def close(self):
            self.is_alive = False
            self.interrupted.set()

    cli_ref: dict[str, _FakeCli] = {}

    class FakeCodexBackend:
        def launch_config(self, plan, session_id):
            return ("fake-codex", plan.model, session_id)

        def connect_resident(self, plan=None, *, on_exit=None):
            cli = _FakeCli()
            cli_ref["cli"] = cli
            return cli

        async def open_thread(self, cli, plan, previous, *, bind_session=None):
            tid = previous or f"thread-{action['n'] + 1}"
            if bind_session is not None:
                bind_session(tid)
            return tid

        async def run_turn(
            self,
            cli,
            tid,
            plan,
            prompt,
            *,
            compact=False,
            seen_turn_ids=None,
            bind_turn=None,
            progress=None,
            on_ops=None,
        ):
            action["n"] += 1
            if bind_turn is not None:
                bind_turn(f"native-{action['n']}")
            res = action["fn"]()
            return await res if asyncio.iscoroutine(res) else res

    with closing(Sessions(paths)) as store:
        runner = Runner(backend_factory=lambda s, b, a: FakeCodexBackend())
        service = Service(store, runner=runner)
        rev_preset = store.save(Profile(name="reviewer"))
        reviewer = await service.agent_create(
            "codex", name="Rev", preset_id=rev_preset["preset_id"]
        )
        coder = await service.agent_create("codex", name="Coder")
        rev_id, coder_id = reviewer["agent_id"], coder["agent_id"]

        async def run_turn(aid, fn):
            action["fn"] = fn
            dispatched = await runner.dispatch_turn((paths.key, aid), store, aid, "check", "send")
            await runner.wait_turn((paths.key, aid), store, aid, dispatched["turn_id"], 5.0)
            return dispatched["turn_id"]

        # 1. Modifying tracked + creating untracked file is reported on run/wait/get/messages.
        def edit_files():
            (project / "tracked.txt").write_text("v2\n")
            (project / "new.txt").write_text("added\n")
            return Result("completed", "done", [], None)

        action["fn"] = edit_files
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
        entered_cancel = asyncio.Event()

        async def edit_then_cancel():
            (project / "cancelled.txt").write_text("partial\n")
            entered_cancel.set()
            await cli_ref["cli"].interrupted.wait()
            raise asyncio.CancelledError()

        action["fn"] = edit_then_cancel
        dispatched = await runner.dispatch_turn(
            (paths.key, rev_id), store, rev_id, "cancel-me", "send"
        )
        cancel_tid = dispatched["turn_id"]
        await asyncio.wait_for(entered_cancel.wait(), timeout=2.0)
        await service.agent_cancel("codex", rev_id, cancel_tid)
        waited = await service.agent_wait("codex", rev_id, cancel_tid, timeout_sec=5)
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
        await runner.shutdown()

    # 7. Non-git directory skips check and notes it in workspace_note.
    plain_dir = tmp_path / "plain_project"
    plain_dir.mkdir()
    plain_paths = Paths(plain_dir, tmp_path / "plain_state")
    with closing(Sessions(plain_paths)) as store:
        plain_runner = Runner(backend_factory=lambda s, b, a: FakeCodexBackend())
        service = Service(store, runner=plain_runner)
        rev_preset = store.save(Profile(name="reviewer"))
        rev = await service.agent_create("codex", name="Rev", preset_id=rev_preset["preset_id"])
        action["fn"] = lambda: Result("completed", "ok", [], None)
        dispatched = await plain_runner.dispatch_turn(
            (plain_paths.key, rev["agent_id"]), store, rev["agent_id"], "check", "send"
        )
        waited = await service.agent_wait(
            "codex", rev["agent_id"], dispatched["turn_id"], timeout_sec=5
        )
        assert waited["status"] == "completed"
        assert waited["workspace_changed"] is None
        assert waited["workspace_note"] and "未检测" in waited["workspace_note"]
        await plain_runner.shutdown()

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


def test_turn_usage_contract_and_legacy_migration(paths):
    """Turn usage is {"used", "size"}; stored Codex token breakdowns migrate once on open."""
    from agent_hub.logic.backends.agy import project_events
    from agent_hub.logic.backends.codex import Turn

    last = {
        "totalTokens": 900,
        "inputTokens": 800,
        "cachedInputTokens": 600,
        "outputTokens": 100,
        "reasoningOutputTokens": 40,
    }

    def codex_usage(window):
        turn = Turn("thr-u", "turn-u")
        tokens = {
            "last": last,
            "total": {**last, "totalTokens": 5000},
            "modelContextWindow": window,
        }
        turn.apply_event(
            {
                "method": "thread/tokenUsage/updated",
                "params": {"threadId": "thr-u", "turnId": "turn-u", "tokenUsage": tokens},
            }
        )
        return turn.usage

    assert codex_usage(272000) == {"used": 900, "size": 272000}
    assert codex_usage(None) == {"used": 900}
    update = {"sessionUpdate": "usage_update", "used": 392294, "size": 1048576, "inputTokens": 1}
    assert project_events([update], "end_turn").usage == {"used": 392294, "size": 1048576}

    # Rows written by the previous release keep the raw Codex breakdown.
    with closing(Sessions(paths)) as store:
        config = {"backend": "codex", "profile": {"name": "c"}, "deny_write": False}
        aid = store.create("C", config)["agent_id"]
        tids = []
        for usage in ({**last, "cacheWriteInputTokens": 0}, {"used": 5, "size": 10}, None):
            with store.write():
                tid = store.reserve(aid, "hi", "send")
            store.finish(tid, "completed", answer="ok", usage=usage)
            tids.append(tid)
    with closing(Sessions(paths)) as store:
        got = [store.turn(aid, tid)["usage"] for tid in tids]
        assert got == [{"used": 900}, {"used": 5, "size": 10}, None]


async def test_create_warns_without_file_tools(paths, monkeypatch):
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
        async def fake_dispatch(key, s, aid, prompt, action, *, source=None, **_kw):
            with s.write():
                tid = s.reserve(aid, prompt, action, source=source)
            return {
                "agent_id": aid,
                "turn_id": tid,
                "session_id": s.agent(aid)["active_session_id"],
                "status": "running",
                "source": source,
            }

        monkeypatch.setattr(service.runner, "dispatch_turn", fake_dispatch)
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
    real_popen = subprocess.Popen

    def spy_popen(cmd, *args, **kwargs):
        seen_git_args.append(cmd)
        return real_popen(cmd, *args, **kwargs)

    hashed_files = []
    real_digest = hashlib.file_digest

    def spy_digest(fh, algo):
        hashed_files.append(Path(fh.name).name)
        return real_digest(fh, algo)

    monkeypatch.setattr(subprocess, "Popen", spy_popen)
    monkeypatch.setattr(workspace.hashlib, "file_digest", spy_digest)

    before = workspace.snapshot(project)
    assert before.snapshot is not None
    assert seen_git_args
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

    from agent_hub.biz import runner as runner_mod
    from agent_hub.biz.runner import Runner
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

    class _FakeCli:
        is_alive = True

        async def __aenter__(self):
            return self

        async def close(self):
            self.is_alive = False

    class FakeBackend:
        def launch_config(self, plan, session_id):
            return ("fake-b3", plan.model, session_id)

        def connect_resident(self, plan=None, *, on_exit=None):
            return _FakeCli()

        async def open_thread(self, cli, plan, previous, *, bind_session=None):
            tid = previous or f"thr-b3-{action['n'] + 1}"
            if bind_session is not None:
                bind_session(tid)
            return tid

        async def run_turn(
            self,
            cli,
            tid,
            plan,
            prompt,
            *,
            compact=False,
            seen_turn_ids=None,
            bind_turn=None,
            progress=None,
            on_ops=None,
        ):
            action["n"] += 1
            if bind_turn is not None:
                bind_turn(f"nat-{action['n']}")
            return action["fn"]()

    with closing(Sessions(paths)) as store:
        runner = Runner(backend_factory=lambda s, b, a: FakeBackend())
        service = Service(store, runner=runner)
        rev_preset = store.save(Profile(name="reviewer"))
        rev = await service.agent_create("codex", name="Rev", preset_id=rev_preset["preset_id"])
        aid = rev["agent_id"]

        def write_non_utf8():
            with open(os.fsencode(project) + b"/" + raw_name, "wb") as fh:
                fh.write(b"raw")
            return Result("completed", "kept", [], None)

        action["fn"] = write_non_utf8
        res = await service.agent_send("codex", aid, "check", wait=True, timeout_sec=5)
        assert res["status"] == "completed" and res["answer"] == "kept"
        assert res["workspace_changed"] == [r"bad_\xff\xfe.txt"]
        assert "回合期间工作区有变化" in res["workspace_note"]
        assert r"bad_\xff\xfe.txt" in res["workspace_note"]

        # 2. Exceptions in snapshot or compare are isolated; turn result is preserved.
        action["fn"] = lambda: Result("completed", "kept", [], None)
        with monkeypatch.context() as mp:
            mp.setattr(
                runner_mod, "snapshot", lambda p: (_ for _ in ()).throw(RuntimeError("boom1"))
            )
            res2 = await service.agent_send("codex", aid, "check2", wait=True, timeout_sec=5)
            assert res2["status"] == "completed" and res2["answer"] == "kept"
            assert res2["workspace_changed"] is None and res2["workspace_note"]

        with monkeypatch.context() as mp:
            mp.setattr(
                runner_mod, "compare", lambda p, b: (_ for _ in ()).throw(RuntimeError("boom2"))
            )
            res3 = await service.agent_send("codex", aid, "check3", wait=True, timeout_sec=5)
            assert res3["status"] == "completed" and res3["answer"] == "kept"
            assert res3["workspace_changed"] is None and res3["workspace_note"]
        await runner.shutdown()

    # 3. Distinct failure categories: non-git, git unavailable, timeout, corrupted repo.
    plain = tmp_path / "not_git"
    plain.mkdir()
    p_nongit = workspace.snapshot(plain)
    assert p_nongit.snapshot is None and "非 Git 仓库" in p_nongit.reason

    with monkeypatch.context() as mp:
        mp.setattr(
            workspace.subprocess,
            "Popen",
            lambda *a, **kw: (_ for _ in ()).throw(FileNotFoundError("no git")),
        )
        p_nogit = workspace.snapshot(project)
        assert p_nogit.snapshot is None and "git 不可用" in p_nogit.reason

    with monkeypatch.context() as mp:
        mp.setattr(
            workspace.subprocess.Popen,
            "communicate",
            lambda self, *a, **kw: (_ for _ in ()).throw(subprocess.TimeoutExpired("git", 1)),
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
    from unittest.mock import AsyncMock

    from agent_hub.biz import runtime

    (paths.project / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"myai_tools": {"command": "unused"}}})
    )
    probe = AsyncMock(return_value=["fs_read"])
    monkeypatch.setattr(runtime, "discover", probe)

    with closing(Sessions(paths)) as store:
        store.configure(Settings(mcp_only=True))
        service = Service(store)
        start_spy = AsyncMock(side_effect=AssertionError("should not enqueue turn"))
        monkeypatch.setattr(service.runner, "dispatch_turn", start_spy)
        created = await service.agent_create("agy", name="McpOnly")
        aid = created["agent_id"]

        # myai_tools stops exposing file tools -> agent_send and agent_run reject before enqueue.
        probe.return_value = ["terminal_exec"]
        with pytest.raises(HubError) as send_exc:
            await service.agent_send("agy", aid, "hello")
        assert send_exc.value.code == "MYAI_REQUIRED"
        start_spy.assert_not_awaited()
        assert not store.messages(aid, None, None, 10, False)["items"]

        with pytest.raises(HubError) as run_exc:
            await service.agent_run("agy", prompt="hello")
        assert run_exc.value.code == "MYAI_REQUIRED"
        start_spy.assert_not_awaited()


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
        s2 = (await service.session_create("codex", aid, title="Second"))["session_id"]
        assert service.agent_get("codex", aid)["last_turn"] is None

        with store.write():
            t2 = store.reserve(aid, "p2", "send")
        store.finish(t2, "completed", answer="a2")
        assert service.agent_get("codex", aid)["last_turn"]["turn_id"] == t2

        # Switching back to session 1 shows session 1's last turn again.
        await service.session_switch("codex", aid, s1)
        assert service.agent_get("codex", aid)["last_turn"]["turn_id"] == t1
        await service.session_switch("codex", aid, s2)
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

    from agent_hub.biz import runner as runner_mod
    from agent_hub.biz.runner import Runner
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

        # 2. Runner honors overall deadline during before-snapshot and after-compare,
        # preserving the turn's completed result.
        monkeypatch.setattr(runner_mod, "WORKSPACE_TIMEOUT_SEC", 0.15)
        call_n = 0
        turn_hook = {"fn": None}

        class _FakeCli:
            is_alive = True

            async def __aenter__(self):
                return self

            async def close(self):
                self.is_alive = False

        class SlowBackend:
            def launch_config(self, plan, session_id):
                return ("fake-slow", plan.model, session_id)

            def connect_resident(self, plan=None, *, on_exit=None):
                return _FakeCli()

            async def open_thread(self, cli, plan, previous, *, bind_session=None):
                tid = previous or "thr-slow"
                if bind_session is not None:
                    bind_session(tid)
                return tid

            async def run_turn(
                self,
                cli,
                tid,
                plan,
                prompt,
                *,
                compact=False,
                seen_turn_ids=None,
                bind_turn=None,
                progress=None,
                on_ops=None,
            ):
                nonlocal call_n
                call_n += 1
                if bind_turn is not None:
                    bind_turn(f"nat-{call_n}")
                if turn_hook["fn"] is not None:
                    return turn_hook["fn"]()
                return Result("completed", f"kept-{call_n}", [], None)

        with closing(Sessions(paths)) as store:
            runner = Runner(backend_factory=lambda s, b, a: SlowBackend())
            service = Service(store, runner=runner)
            rev_preset = store.save(Profile(name="reviewer"))
            rev = await service.agent_create("codex", name="Rev", preset_id=rev_preset["preset_id"])
            aid = rev["agent_id"]

            # Block on before-snapshot (slow.txt is already dirty).
            t1 = time.monotonic()
            res1 = await service.agent_send("codex", aid, "p1", wait=True, timeout_sec=5)
            elapsed1 = time.monotonic() - t1
            assert elapsed1 < 1.0, f"runner before-snapshot took {elapsed1:.2f}s"
            assert res1["status"] == "completed" and res1["answer"] == "kept-1"
            assert res1["workspace_changed"] is None
            assert res1["workspace_note"] and "超时" in res1["workspace_note"]

            # Clean before-snapshot, then dirty slow.txt during turn so after-compare blocks.
            git("checkout", "--", "slow.txt")

            def dirty_during_turn():
                (project / "slow.txt").write_text("v3\n")
                return Result("completed", "kept-after", [], None)

            turn_hook["fn"] = dirty_during_turn
            t2 = time.monotonic()
            res2 = await service.agent_send("codex", aid, "p2", wait=True, timeout_sec=5)
            elapsed2 = time.monotonic() - t2
            assert elapsed2 < 1.0, f"runner after-compare took {elapsed2:.2f}s"
            assert res2["status"] == "completed" and res2["answer"] == "kept-after"
            assert res2["workspace_changed"] is None
            assert res2["workspace_note"] and "超时" in res2["workspace_note"]
            await runner.shutdown()
    finally:
        release.set()


async def test_file_tools_states_and_normal_mode_discovery(paths, monkeypatch):
    from unittest.mock import AsyncMock

    from agent_hub.biz import runtime

    (paths.project / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"myai_tools": {"command": "unused"}}})
    )
    probe = AsyncMock(return_value=["terminal_exec"])
    monkeypatch.setattr(runtime, "discover", probe)

    with closing(Sessions(paths)) as store:
        service = Service(store)

        async def fake_dispatch(key, s, aid, prompt, action, *, source=None, **_kw):
            with s.write():
                tid = s.reserve(aid, prompt, action, source=source)
            return {
                "agent_id": aid,
                "turn_id": tid,
                "session_id": s.agent(aid)["active_session_id"],
                "status": "running",
                "source": source,
            }

        monkeypatch.setattr(service.runner, "dispatch_turn", fake_dispatch)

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


def _codex_ev(method: str, tid: str = "thr-1", turn: str = "turn-1", **extra):
    return {"method": method, "params": {"threadId": tid, "turnId": turn, **extra}}


def _codex_msg_events(item_id: str, chunks: list[str], *, phase: str | None = None, complete=True):
    item = {"type": "agentMessage", "id": item_id, "text": ""}
    if phase is not None:
        item["phase"] = phase
    evs = [_codex_ev("item/started", item=dict(item))]
    for chunk in chunks:
        evs.append(_codex_ev("item/agentMessage/delta", itemId=item_id, delta=chunk))
    if complete:
        done = {**item, "text": "".join(chunks)}
        evs.append(_codex_ev("item/completed", item=done))
    return evs


class _FakeQueueCli:
    def __init__(self, items):
        import asyncio

        self.q = asyncio.Queue()
        for ev in items:
            self.q.put_nowait(ev)

    async def event(self):
        return await self.q.get()


def _legacy_codex_answer(events: list[dict]) -> str:
    """Reference implementation of pre-streaming Turn.answer(), including turn/completed.items backfill."""
    final, last_message, deltas = None, "", {}

    def apply_item(item: dict) -> None:
        nonlocal final, last_message
        if item.get("type") != "agentMessage":
            return
        if item.get("id"):
            deltas.pop(item["id"], None)
        if item.get("phase") == "commentary" or not isinstance(item.get("text"), str):
            return
        last_message = item["text"]
        if item.get("phase") == "final_answer":
            final = last_message

    for ev in events:
        method, params = ev["method"], ev["params"]
        if method == "item/agentMessage/delta":
            deltas.setdefault(params["itemId"], []).append(params["delta"])
        elif method == "item/completed":
            apply_item(params["item"])
        elif method == "turn/completed" and final is None:
            for item in (params.get("turn") or {}).get("items", []):
                apply_item(item)
    if final is not None:
        return final
    if last_message:
        return last_message
    return "".join(next(reversed(deltas.values()), []))


@pytest.mark.parametrize(
    ("events", "expected_answers", "expected_final", "expected_trace_kinds_outputs"),
    [
        # 1. Unknown phase -> unknown phase: first message moves into trace on replacement.
        (
            [
                *_codex_msg_events("m1", ["bef", "ore"]),
                *_codex_msg_events("m2", ["af", "ter"]),
            ],
            ["bef", "before", "af", "after"],
            "after",
            [("message", "before")],
        ),
        # 2. Unknown phase -> final_answer: first message moves into trace on replacement.
        (
            [
                *_codex_msg_events("m1", ["before"]),
                *_codex_msg_events("f1", ["af", "ter"], phase="final_answer"),
            ],
            ["before", "af", "after"],
            "after",
            [("message", "before")],
        ),
        # 3. commentary -> partial_answer -> final_answer: commentary ignored; partial archived.
        (
            [
                *_codex_msg_events("c1", ["thinking"], phase="commentary"),
                *_codex_msg_events("p1", ["dra", "ft"], phase="partial_answer"),
                *_codex_msg_events("f1", ["F"], phase="final_answer"),
            ],
            ["dra", "draft", "F"],
            "F",
            [("message", "draft")],
        ),
        # 4. partial_answer -> tool -> final_answer: archived message keeps chronological order before tool.
        (
            [
                *_codex_msg_events("p1", ["step 1"], phase="partial_answer"),
                _codex_ev(
                    "item/started",
                    item={"type": "webSearch", "id": "w1", "query": "py"},
                ),
                _codex_ev(
                    "item/completed",
                    item={"type": "webSearch", "id": "w1", "query": "py", "results": ["ok"]},
                ),
                *_codex_msg_events("f1", ["done"], phase="final_answer"),
            ],
            ["step 1", "step 1", "step 1", "done"],
            "done",
            [("message", "step 1"), ("webSearch", '["ok"]')],
        ),
        # 5. final_answer followed by unknown-phase message: final_answer wins and never disappears.
        (
            [
                *_codex_msg_events("f1", ["fin", "al"], phase="final_answer"),
                *_codex_msg_events("m2", ["ignored"]),
            ],
            ["fin", "final"],
            "final",
            [],
        ),
        # 6. R2: displayed unknown-phase candidate later reclassified as commentary stays in trace.
        (
            [
                *_codex_msg_events("a1", ["A"], complete=False),
                *_codex_msg_events("f1", ["F"], phase="final_answer"),
                _codex_ev(
                    "item/completed",
                    item={"type": "agentMessage", "id": "a1", "text": "A", "phase": "commentary"},
                ),
            ],
            ["A", "F"],
            "F",
            [("message", "A")],
        ),
        # 7. R2: displaced candidate whose item/completed arrives later updates its trace text to latest.
        (
            [
                *_codex_msg_events("a1", ["A"], complete=False),
                *_codex_msg_events("f1", ["F"], phase="final_answer"),
                _codex_ev(
                    "item/completed",
                    item={"type": "agentMessage", "id": "a1", "text": "AB"},
                ),
            ],
            ["A", "F", "F"],
            "F",
            [("message", "AB")],
        ),
        # 8. R1: normal completion item/completed text is authoritative even if shorter than streamed deltas.
        (
            [
                *_codex_msg_events("m1", ["hello", " world"], complete=False),
                _codex_ev(
                    "item/completed",
                    item={"type": "agentMessage", "id": "m1", "text": "hello"},
                ),
            ],
            ["hello", "hello world", "hello"],
            "hello",
            [],
        ),
    ],
)
async def test_codex_unified_projection_and_message_trace(
    events, expected_answers, expected_final, expected_trace_kinds_outputs
):
    from agent_hub.logic.backends.codex import Turn

    full = [
        *events,
        {
            "method": "turn/completed",
            "params": {"threadId": "thr-1", "turn": {"id": "turn-1", "status": "completed"}},
        },
    ]

    snaps = []
    turn = Turn("thr-1", "turn-1")
    status = await turn.consume(_FakeQueueCli(full), lambda ans, tr: snaps.append((ans, tr)))
    assert status == "completed"
    assert [ans for ans, _ in snaps] == expected_answers
    assert turn.answer() == expected_final == _legacy_codex_answer(full)
    assert [(t["kind"], t["output"]) for t in turn.trace] == expected_trace_kinds_outputs
    for entry in turn.trace:
        if entry["kind"] == "message":
            expected = {
                "kind": "message",
                "tool": "message",
                "server": "",
                "status": "completed",
                "arguments": "",
                "output": entry["output"],
            }
            if "id" in entry:
                expected["id"] = entry["id"]
            assert entry == expected


async def test_codex_empty_non_final_exception_and_late_commentary():
    from agent_hub.logic.backends.codex import Turn

    # Intentional deviation from legacy Turn.answer() per decision #20 addendum:
    # an empty non-final completed message must NOT erase a previously displayed candidate.
    for empty_phase in (None, "partial_answer"):
        item = {"type": "agentMessage", "id": "empty-2", "text": ""}
        if empty_phase is not None:
            item["phase"] = empty_phase
        events = [
            *_codex_msg_events("m1", ["before"]),
            _codex_ev("item/completed", item=item),
            {
                "method": "turn/completed",
                "params": {"threadId": "thr-1", "turn": {"id": "turn-1", "status": "completed"}},
            },
        ]
        assert _legacy_codex_answer(events) == ""  # Legacy projection returned empty string.
        turn = Turn("thr-1", "turn-1")
        assert await turn.consume(_FakeQueueCli(events)) == "completed"
        assert turn.answer() == "before" and turn.trace == []

    # A candidate displayed with unknown phase that is later marked commentary (without a replacement)
    # still moves its displayed text into trace instead of vanishing; never-displayed commentary stays out.
    late_commentary = [
        *_codex_msg_events("c0", ["never shown"], phase="commentary"),
        *_codex_msg_events("m1", ["shown"], complete=False),
        _codex_ev(
            "item/completed",
            item={"type": "agentMessage", "id": "m1", "text": "shown full", "phase": "commentary"},
        ),
        {
            "method": "turn/completed",
            "params": {"threadId": "thr-1", "turn": {"id": "turn-1", "status": "completed"}},
        },
    ]
    turn = Turn("thr-1", "turn-1")
    assert await turn.consume(_FakeQueueCli(late_commentary)) == "completed"
    assert turn.answer() == "" == _legacy_codex_answer(late_commentary)
    assert [(t["kind"], t["output"]) for t in turn.trace] == [("message", "shown full")]


async def test_codex_tools_unbounded_and_rpc_item_started(paths):
    import sys

    from agent_hub.logic.backends.codex import Turn
    from agent_hub.logic.backends.rpc import Rpc

    huge = "x" * 5000
    events = [
        _codex_ev(
            "item/started",
            item={
                "type": "mcpToolCall",
                "id": "t1",
                "server": "myai_tools",
                "tool": "fs_read",
                "status": "inProgress",
                "arguments": {"data": huge},
            },
        ),
        _codex_ev(
            "item/completed",
            item={
                "type": "mcpToolCall",
                "id": "t1",
                "server": "myai_tools",
                "tool": "fs_read",
                "status": "completed",
                "arguments": {"data": huge},
                "result": {"text": huge},
            },
        ),
        _codex_ev(
            "item/completed",
            item={
                "type": "mcpToolCall",
                "id": "t2",
                "server": "myai_tools",
                "tool": "fs_write",
                "arguments": {},
                "result": {"isError": True, "detail": "denied"},
            },
        ),
        {
            "method": "turn/completed",
            "params": {"threadId": "thr-1", "turn": {"id": "turn-1", "status": "completed"}},
        },
    ]

    snaps = []
    turn = Turn("thr-1", "turn-1")
    assert (
        await turn.consume(_FakeQueueCli(events), lambda ans, tr: snaps.append((ans, tr)))
        == "completed"
    )
    assert snaps[0][1][0]["status"] == "running" and snaps[0][1][0]["arguments"] == json.dumps(
        {"data": huge}, ensure_ascii=False
    )
    assert snaps[1][1][0]["status"] == "completed" and snaps[1][1][0]["output"] == json.dumps(
        {"text": huge}, ensure_ascii=False
    )
    assert len(turn.trace) == 2 and turn.trace[1]["status"] == "error"

    # Unbounded trace: tools and displaced messages are all kept chronologically without count cap,
    # so switching candidates or exceeding 128 tools never evicts already-visible entries.
    for existing_tools, complete_before_switch in (
        (126, False),
        (127, False),
        (127, True),
        (135, False),
    ):
        unbounded = Turn("thr-unbounded", "turn-unbounded")
        for i in range(existing_tools):
            unbounded.started(
                {"type": "commandExecution", "id": f"cmd-{i}", "command": f"echo {i}"}
            )
        unbounded.delta("cand-a", "A")
        last_id = f"cmd-{existing_tools}"
        unbounded.started(
            {"type": "commandExecution", "id": last_id, "command": f"echo {existing_tools}"}
        )
        assert unbounded.trace[-1]["arguments"] == f"echo {existing_tools}"
        assert unbounded.trace[-1]["status"] == "running"
        if complete_before_switch:
            unbounded.item(
                {
                    "type": "commandExecution",
                    "id": last_id,
                    "command": f"echo {existing_tools}",
                    "status": "completed",
                    "aggregatedOutput": "final-out",
                }
            )
        unbounded.delta(
            "cand-f", "F"
        )  # Displaces A before last_id chronologically; last_id stays visible.
        assert len(unbounded.trace) == existing_tools + 2
        assert unbounded.trace[-2]["kind"] == "message" and unbounded.trace[-2]["output"] == "A"
        assert unbounded.trace[-1]["arguments"] == f"echo {existing_tools}"
        if not complete_before_switch:
            assert unbounded.trace[-1]["status"] == "running"
            unbounded.item(
                {
                    "type": "commandExecution",
                    "id": last_id,
                    "command": f"echo {existing_tools}",
                    "status": "completed",
                    "aggregatedOutput": "final-out",
                }
            )
        assert (
            unbounded.trace[-1]["status"] == "completed"
            and unbounded.trace[-1]["output"] == "final-out"
        )
        # Additional tools beyond 128 via both started() and direct item() are retained.
        unbounded.started({"type": "commandExecution", "id": "cmd-over", "command": "echo over"})
        unbounded.item(
            {
                "type": "commandExecution",
                "id": "cmd-direct",
                "command": "echo direct",
                "status": "completed",
                "aggregatedOutput": "direct-out",
            }
        )
        assert len(unbounded.trace) == existing_tools + 4
        assert unbounded.trace[-2]["arguments"] == "echo over"
        assert unbounded.trace[-1]["output"] == "direct-out"

    # >128 tools and >32 displaced messages are all kept in chronological order without content truncation.
    full = Turn("thr-full", "turn-full")
    for i in range(129):
        full.started({"type": "commandExecution", "id": f"tool-{i}", "command": f"run {i}"})
    full.item(
        {
            "type": "commandExecution",
            "id": "tool-129",
            "command": "run 129",
            "status": "completed",
            "aggregatedOutput": "direct-129",
        }
    )
    full.delta("msg-0", "a" * 5000)
    expected_tail: list[tuple[str, str]] = [("message", "a" * 5000)]
    for i in range(1, 40):
        full.delta(f"msg-{i}", f"text-{i}")
        if i < 39:
            expected_tail.append(("message", f"text-{i}"))
        if i <= 5:
            tid = 129 + i
            full.started({"type": "commandExecution", "id": f"tool-{tid}", "command": f"run {tid}"})
            expected_tail.append(("commandExecution", f"run {tid}"))
    full.item(
        {
            "type": "commandExecution",
            "id": "tool-0",
            "command": "run 0",
            "status": "completed",
            "aggregatedOutput": "done-0",
        }
    )
    full.item(
        {
            "type": "commandExecution",
            "id": "tool-134",
            "command": "run 134",
            "status": "completed",
            "aggregatedOutput": "done-134",
        }
    )
    tools_in_trace = [e for e in full.trace if e["kind"] != "message"]
    msgs_in_trace = [e for e in full.trace if e["kind"] == "message"]
    assert len(tools_in_trace) == 135
    assert tools_in_trace[0]["output"] == "done-0"
    assert tools_in_trace[129]["output"] == "direct-129"
    assert tools_in_trace[-1]["output"] == "done-134"
    assert len(msgs_in_trace) == 39
    assert msgs_in_trace[0]["output"] == "a" * 5000
    assert [m["output"] for m in msgs_in_trace[1:]] == [f"text-{i}" for i in range(1, 39)]
    assert len(full.trace) == 174 and full.answer() == "text-39"
    # Verify exact chronological interleaving of tools and displaced messages.
    actual_tail = [
        (e["kind"], e["output"] if e["kind"] == "message" else e["arguments"])
        for e in full.trace[130:]
    ]
    assert actual_tail == expected_tail

    # Real Rpc._read forwards item/started notifications rather than dropping them.
    fake_server = paths.project / "fake_codex_rpc.py"
    fake_server.write_text(
        "\n".join(
            [
                "import json, sys",
                "for line in sys.stdin:",
                "    msg = json.loads(line)",
                "    if msg.get('method') == 'initialize':",
                "        print(json.dumps({'id': msg['id'], 'result': {}}), flush=True)",
                "    elif msg.get('method') == 'initialized':",
                "        print(json.dumps({'method': 'item/started', 'params': {'threadId': 't', 'turnId': 'u', 'item': {'type': 'webSearch', 'id': 'w1', 'query': 'ok'}}}), flush=True)",
                "        print(json.dumps({'method': 'turn/completed', 'params': {'threadId': 't', 'turn': {'id': 'u', 'status': 'completed'}}}), flush=True)",
                "        break",
            ]
        )
    )
    async with Rpc([sys.executable, "-u", str(fake_server)], str(paths.project), {}) as cli:
        ev1 = await cli.event()
        ev2 = await cli.event()
    assert ev1["method"] == "item/started" and ev1["params"]["item"]["id"] == "w1"
    assert ev2["method"] == "turn/completed"


async def test_codex_native_interrupt_and_console_cancel(paths, monkeypatch):
    import asyncio

    from agent_hub.logic.backends.codex import Codex

    class FakeCodexRpc:
        def __init__(self, events, *, block_after_events: bool = False):
            self.q: asyncio.Queue = asyncio.Queue()
            for ev in events:
                self.q.put_nowait(ev)
            self.block = block_after_events
            self.requests: list[tuple[str, dict]] = []
            self.drained = asyncio.Event()
            self.is_alive = True

        async def __aenter__(self):
            return self

        async def close(self):
            self.is_alive = False

        async def request(self, method: str, params: dict, timeout: float | None = 30):
            self.requests.append((method, params))
            if method in ("thread/start", "thread/resume"):
                return {
                    "thread": {"id": "thr-1"},
                    "sandbox": {"type": "workspaceWrite"},
                    "cwd": str(paths.project),
                }
            if method == "turn/start":
                return {"turn": {"id": "turn-1"}}
            if method == "turn/interrupt":
                self.q.put_nowait(
                    {
                        "method": "turn/completed",
                        "params": {
                            "threadId": "thr-1",
                            "turn": {"id": "turn-1", "status": "interrupted", "items": []},
                        },
                    }
                )
            return {}

        async def event(self):
            if self.block and self.q.empty():
                self.drained.set()
            return await self.q.get()

    with closing(Sessions(paths)) as store:
        service = Service(store)
        aid = (await service.agent_create("codex", name="Interrupt"))["agent_id"]

        # 1. R1 + B2: Native interrupted after partial_answer("draft") completed + final_answer delta("real")
        # must keep "real" (or longer snapshot) across items=[], shorter text="re", empty text="", and longer text="real+".
        for idx, (turn_items, expected_ans) in enumerate(
            [
                ([], "real"),
                (
                    [{"type": "agentMessage", "id": "f1", "phase": "final_answer", "text": "re"}],
                    "real",
                ),
                (
                    [{"type": "agentMessage", "id": "f1", "phase": "final_answer", "text": ""}],
                    "real",
                ),
                (
                    [
                        {
                            "type": "agentMessage",
                            "id": "f1",
                            "phase": "final_answer",
                            "text": "real+",
                        }
                    ],
                    "real+",
                ),
            ]
        ):
            native_events = [
                *_codex_msg_events("p1", ["draft"], phase="partial_answer"),
                *_codex_msg_events("f1", ["re", "al"], phase="final_answer", complete=False),
                {
                    "method": "turn/completed",
                    "params": {
                        "threadId": "thr-1",
                        "turn": {"id": "turn-1", "status": "interrupted", "items": turn_items},
                    },
                },
            ]
            cli1 = FakeCodexRpc(native_events)
            monkeypatch.setattr(
                Codex, "connect_resident", lambda self, *, on_exit=None, _c=cli1: _c
            )
            await service.runner.evict_all_idle()
            res1 = await service.agent_send("codex", aid, f"p-{idx}", wait=True, timeout_sec=5)
            assert res1["status"] == "cancelled"
            assert res1["answer"] == expected_ans
            assert res1["trace"] == [
                {
                    "id": "p1",
                    "kind": "message",
                    "tool": "message",
                    "server": "",
                    "status": "completed",
                    "arguments": "",
                    "output": "draft",
                }
            ]

        # 2. Console-initiated cancel sends turn/interrupt and preserves streamed partial text.
        cancel_events = [*_codex_msg_events("f2", ["before"], phase="final_answer", complete=False)]
        cli2 = FakeCodexRpc(cancel_events, block_after_events=True)
        monkeypatch.setattr(Codex, "connect_resident", lambda self, *, on_exit=None, _c=cli2: _c)
        await service.runner.evict_all_idle()
        dispatched = await service.agent_send("codex", aid, "p2", wait=False)
        t2 = dispatched["turn_id"]
        await asyncio.wait_for(cli2.drained.wait(), timeout=2)
        await service.agent_cancel("codex", aid, t2)
        res2 = await service.agent_wait("codex", aid, t2, timeout_sec=5)
        assert res2["status"] == "cancelled"
        assert res2["answer"] == "before"
        assert any(method == "turn/interrupt" for method, _ in cli2.requests)
        await service.runner.shutdown()


async def test_agy_streaming_and_protocol_error_boundary(paths, monkeypatch):
    import asyncio
    import sys

    from agent_hub.logic.backends.agy import Agy, project_events
    from agent_hub.logic.backends.rpc import Rpc

    huge = "y" * 5000

    # Real Rpc child script that emits controlled ACP batchings without fixed sleeps.
    script = paths.project / "fake_agy_acp.py"
    script.write_text(
        "\n".join(
            [
                "import json, sys, time",
                "from pathlib import Path",
                "mode = sys.argv[1]",
                "gate = Path(sys.argv[2]) if len(sys.argv) > 2 else None",
                "def emit(obj): sys.stdout.write(json.dumps(obj) + '\\n'); sys.stdout.flush()",
                "def wait_gate():",
                "    deadline = time.monotonic() + 10",
                "    while not gate.exists():",
                "        if time.monotonic() > deadline: sys.exit(2)",
                "        time.sleep(0.005)",
                "for line in sys.stdin:",
                "    msg = json.loads(line)",
                "    method = msg.get('method')",
                "    if method == 'initialize':",
                "        emit({'jsonrpc':'2.0','id':msg['id'],'result':{'agentCapabilities':{}}})",
                "    elif method in ('session/new', 'session/resume'):",
                "        sid = (msg.get('params') or {}).get('sessionId') or f'sid-{mode}'",
                "        emit({'jsonrpc':'2.0','id':msg['id'],'result':{'sessionId':sid}})",
                "    elif method == 'session/prompt':",
                "        sid = msg['params']['sessionId']",
                "        upd = {'jsonrpc':'2.0','method':'session/update','params':{'sessionId':sid,'update':{'sessionUpdate':'agent_message_chunk','content':{'text':'abc'}}}}",
                "        late = {'jsonrpc':'2.0','method':'session/update','params':{'sessionId':sid,'update':{'sessionUpdate':'agent_message_chunk','content':{'text':'LATE'}}}}",
                "        bad_upd = {'jsonrpc':'2.0','method':'session/update','params':{'sessionId':sid,'update':'not-a-dict'}}",
                "        resp = {'jsonrpc':'2.0','id':msg['id'],'result':{'stopReason':'end_turn'}}",
                "        rpc_err = {'jsonrpc':'2.0','id':msg['id'],'error':{'code':-32000,'message':'boom'}}",
                "        if mode == 'after_together':",
                "            sys.stdout.write(json.dumps(upd) + '\\n' + json.dumps(resp) + '\\n{not-json\\n'); sys.stdout.flush()",
                "        elif mode == 'after_split':",
                "            emit(upd)",
                "            wait_gate()",
                "            sys.stdout.write(json.dumps(resp) + '\\n{not-json\\n'); sys.stdout.flush()",
                "        elif mode == 'before_together':",
                "            sys.stdout.write(json.dumps(upd) + '\\n{not-json\\n'); sys.stdout.flush()",
                "        elif mode == 'before_split':",
                "            emit(upd)",
                "            wait_gate()",
                "            sys.stdout.write('{not-json\\n'); sys.stdout.flush()",
                "        elif mode == 'rpc_err_plain':",
                "            sys.stdout.write(json.dumps(upd) + '\\n' + json.dumps(rpc_err) + '\\n'); sys.stdout.flush()",
                "        elif mode == 'rpc_err_then_late':",
                "            sys.stdout.write(json.dumps(upd) + '\\n' + json.dumps(rpc_err) + '\\n' + json.dumps(late) + '\\n'); sys.stdout.flush()",
                "        elif mode == 'rpc_err_then_late_split':",
                "            emit(upd)",
                "            wait_gate()",
                "            sys.stdout.write(json.dumps(rpc_err) + '\\n' + json.dumps(late) + '\\n'); sys.stdout.flush()",
                "        elif mode == 'bad_upd_then_rpc_err':",
                "            sys.stdout.write(json.dumps(upd) + '\\n' + json.dumps(bad_upd) + '\\n' + json.dumps(rpc_err) + '\\n'); sys.stdout.flush()",
                "        elif mode == 'rpc_err_then_bad_upd':",
                "            sys.stdout.write(json.dumps(upd) + '\\n' + json.dumps(rpc_err) + '\\n' + json.dumps(bad_upd) + '\\n'); sys.stdout.flush()",
                "        elif mode == 'consumer_err_then_ok_and_late':",
                "            sys.stdout.write(json.dumps(upd) + '\\n' + json.dumps(bad_upd) + '\\n' + json.dumps(late) + '\\n' + json.dumps(resp) + '\\n' + json.dumps(late) + '\\n'); sys.stdout.flush()",
                "        elif mode == 'consumer_err_then_ok_and_late_split':",
                "            sys.stdout.write(json.dumps(upd) + '\\n' + json.dumps(bad_upd) + '\\n'); sys.stdout.flush()",
                "            wait_gate()",
                "            sys.stdout.write(json.dumps(resp) + '\\n' + json.dumps(late) + '\\n'); sys.stdout.flush()",
                "        break",
            ]
        )
    )

    plan = compile_plan("agy", Settings(), Profile(name="t"), {})
    agy = Agy(paths, "agy-b3")

    # 1. Fault AFTER session/prompt response: both batching timings yield identical completed 'abc'.
    for mode in ("after_together", "after_split"):
        gate = paths.project / f"gate-{mode}"
        seen = asyncio.Event()

        def on_prog(ans, tr, g=gate, ev=seen):
            if ans == "abc":
                g.write_text("go")
                ev.set()

        async with Rpc(
            [sys.executable, "-u", str(script), mode, str(gate)],
            str(paths.project),
            {},
            acp=True,
            resident=True,
        ) as cli:
            sid = await agy.open_session(cli, plan, None)
            res = await agy.run_turn(cli, sid, "hi", progress=on_prog)
        assert res.status == "completed" and res.answer == "abc"
        assert seen.is_set()

    # 2. Fault BEFORE response & R3 RPC error response boundaries (never cross boundary or mutate error code).
    with closing(Sessions(paths)) as store:
        service = Service(store)
        aid = (await service.agent_create("agy", name="B3Err"))["agent_id"]
        for mode, expected_code in (
            ("before_together", "PROTOCOL_ERROR"),
            ("before_split", "PROTOCOL_ERROR"),
            ("rpc_err_plain", "CLI_RPC_ERROR"),
            ("rpc_err_then_late", "CLI_RPC_ERROR"),
            ("rpc_err_then_late_split", "CLI_RPC_ERROR"),
            ("rpc_err_then_bad_upd", "CLI_RPC_ERROR"),
            ("bad_upd_then_rpc_err", "PROTOCOL_ERROR"),
            ("consumer_err_then_ok_and_late", "PROTOCOL_ERROR"),
            ("consumer_err_then_ok_and_late_split", "PROTOCOL_ERROR"),
        ):
            gate = paths.project / f"gate-{mode}"

            def connect_err(self, _plan, *, on_commands=None, on_exit=None, m=mode, g=gate):
                return Rpc(
                    [sys.executable, "-u", str(script), m, str(g)],
                    str(paths.project),
                    {},
                    acp=True,
                    resident=True,
                    on_commands=on_commands,
                    on_exit=on_exit,
                )

            monkeypatch.setattr(Agy, "connect_resident", connect_err)
            orig_progress = store.progress

            def unlock_on_write(turn_id, *, answer, trace, g=gate, orig=orig_progress):
                orig(turn_id, answer=answer, trace=trace)
                if answer == "abc":
                    g.write_text("go")

            try:
                with monkeypatch.context() as mp:
                    mp.setattr(store, "progress", unlock_on_write)
                    turn = await service.agent_send("agy", aid, "hi", wait=True, timeout_sec=5)
            finally:
                gate.write_text("go")
            assert turn["status"] == "error"
            assert turn["error"]["code"] == expected_code
            assert turn["answer"] == "abc"
        await service.runner.shutdown()

    # 3. Concurrent tool streaming, verbatim content, unbounded trace, pre-boundary error propagation, and cancel.
    class FakeAgyRpc:
        drain_updates = Rpc.drain_updates

        def __init__(self, release: asyncio.Event, *, pre_boundary_err: HubError | None = None):
            self.hello = {"agentCapabilities": {}}
            self.q: asyncio.Queue = asyncio.Queue()
            self._events = self.q
            self.release = release
            self.pre_err = pre_boundary_err
            self.prompt_started = asyncio.Event()
            self.notifications: list[tuple[str, dict]] = []

        def push(self, sid: str, update: dict):
            self.q.put_nowait(
                {"method": "session/update", "params": {"sessionId": sid, "update": update}}
            )

        async def event(self):
            ev = await self.q.get()
            if isinstance(ev, HubError):
                raise ev
            return ev

        async def request(
            self, method: str, params: dict, timeout: float | None = 30, *, marker=None
        ):
            if method == "session/new":
                return {"sessionId": "sid-1"}
            if method == "session/prompt":
                self.prompt_timeout = timeout
                self.prompt_started.set()
                await self.release.wait()
                if self.pre_err is not None:
                    self.q.put_nowait(self.pre_err)
                if marker is not None:
                    self.q.put_nowait(marker)
                return {"stopReason": "end_turn"}
            return {}

        async def notify(self, method: str, params: dict, timeout: float | None = None):
            self.notifications.append((method, params))

    rel = asyncio.Event()
    cli = FakeAgyRpc(rel)
    snaps, seen = [], asyncio.Event()

    def record(ans, tr):
        snaps.append((ans, tr))
        if ans == "hello ":
            seen.set()

    updates = [
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "tc-1",
            "title": "fs_read",
            "status": "pending",
            "rawInput": {"b": huge},
        },
        {"sessionUpdate": "tool_call_update", "toolCallId": "tc-1", "status": "in_progress"},
        {
            "sessionUpdate": "tool_call_update",
            "toolCallId": "tc-1",
            "status": "completed",
            "rawOutput": huge,
        },
        {"sessionUpdate": "agent_message_chunk", "content": {"text": "hello "}},
    ]
    tail = {"sessionUpdate": "agent_message_chunk", "content": {"text": "world"}}
    usage = {"sessionUpdate": "usage_update", "used": 15, "size": 1000}
    task = asyncio.create_task(agy.run_turn(cli, "sid-1", "hi", progress=record))
    await cli.prompt_started.wait()
    cli.push("other", {"sessionUpdate": "agent_message_chunk", "content": {"text": "NO"}})
    for u in updates:
        cli.push("sid-1", u)
    await asyncio.wait_for(seen.wait(), timeout=2)
    assert not task.done()
    assert snaps[0][1][0]["status"] == "running" and snaps[0][1][0]["arguments"] == json.dumps(
        {"b": huge}, ensure_ascii=False
    )
    assert snaps[1][1][0]["status"] == "running"
    assert snaps[2][1][0]["status"] == "completed" and snaps[2][1][0]["output"] == huge
    cli.push("sid-1", tail)
    cli.push("sid-1", usage)
    rel.set()
    result = await task
    assert result == project_events([*updates, tail, usage], "end_turn")
    assert result.usage == {"used": 15, "size": 1000}
    assert cli.prompt_timeout is None  # #29: an AGY turn has no time limit

    # Pre-boundary HubError on consumer must NOT be suppressed.
    err_rel = asyncio.Event()
    err_rel.set()
    err_cli = FakeAgyRpc(err_rel, pre_boundary_err=HubError("PROTOCOL_ERROR", "corrupt"))
    with pytest.raises(HubError) as exc_info:
        await agy.run_turn(err_cli, "sid-1", "hi")
    assert exc_info.value.code == "PROTOCOL_ERROR"

    # R3 drain path: when session/prompt raises CLI_RPC_ERROR before consumer reaches boundary,
    # exception cleanup drains up to boundary ONLY and never reads updates or bad records after it.
    class ImmediateErrAgyRpc(FakeAgyRpc):
        async def request(
            self, method: str, params: dict, timeout: float | None = 30, *, marker=None
        ):
            if method == "session/new":
                return {"sessionId": "sid-1"}
            if method == "session/prompt":
                self.push(
                    "sid-1", {"sessionUpdate": "agent_message_chunk", "content": {"text": "abc"}}
                )
                if marker is not None:
                    self.q.put_nowait(marker)
                self.push(
                    "sid-1", {"sessionUpdate": "agent_message_chunk", "content": {"text": "LATE"}}
                )
                self.q.put_nowait(
                    {"method": "session/update", "params": {"sessionId": "sid-1", "update": "bad"}}
                )
                raise HubError("CLI_RPC_ERROR", "boom")
            return {}

    imm_cli = ImmediateErrAgyRpc(asyncio.Event())
    imm_snaps = []
    with pytest.raises(HubError) as imm_exc:
        await agy.run_turn(imm_cli, "sid-1", "hi", progress=lambda a, t: imm_snaps.append(a))
    assert imm_exc.value.code == "CLI_RPC_ERROR"
    assert imm_snaps == ["abc"]

    # Unbounded tools in project_events: >128 tool calls are all retained in order and updatable without content truncation.
    many = [
        {
            "sessionUpdate": "tool_call",
            "toolCallId": f"id-{i}",
            "title": f"t-{i}",
            **({"rawInput": "a" * 5000} if i == 0 else {}),
        }
        for i in range(135)
    ]
    many.extend(
        [
            {
                "sessionUpdate": "tool_call_update",
                "toolCallId": "id-0",
                "status": "completed",
                "rawOutput": "ok-0",
            },
            {
                "sessionUpdate": "tool_call_update",
                "toolCallId": "id-134",
                "status": "completed",
                "rawOutput": "z" * 5000,
            },
        ]
    )
    unbounded = project_events(many, "end_turn")
    assert len(unbounded.trace) == 135
    assert [e["tool"] for e in unbounded.trace] == [f"t-{i}" for i in range(135)]
    assert unbounded.trace[0]["status"] == "completed" and unbounded.trace[0]["output"] == "ok-0"
    assert unbounded.trace[0]["arguments"] == "a" * 5000
    assert unbounded.trace[134]["status"] == "completed"
    assert unbounded.trace[134]["output"] == "z" * 5000
    from agent_hub.logic.backends.agy import _Projection

    live = _Projection()
    for i, u in enumerate(many[:135]):
        assert live.apply(u) is True
        if i in (0, 127, 128, 134):
            tr = live.trace()
            assert len(tr) == i + 1 and tr[0]["tool"] == "t-0" and tr[-1]["tool"] == f"t-{i}"

    # Cancel sends session/cancel and keeps already streamed chunk.
    c_rel = asyncio.Event()
    c_cli = FakeAgyRpc(c_rel)
    c_snaps, got = [], asyncio.Event()

    def on_cancel(ans, tr):
        c_snaps.append((ans, tr))
        if ans == "partial":
            got.set()

    c_task = asyncio.create_task(agy.run_turn(c_cli, "sid-1", "hi", progress=on_cancel))
    await c_cli.prompt_started.wait()
    c_cli.push("sid-1", {"sessionUpdate": "agent_message_chunk", "content": {"text": "partial"}})
    await asyncio.wait_for(got.wait(), timeout=2)
    c_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await c_task
    assert c_cli.notifications == [("session/cancel", {"sessionId": "sid-1"})]
    assert c_snaps[-1][0] == "partial"


async def test_worker_throttle_lock_retry_and_partial_preservation(paths, monkeypatch):
    import asyncio
    import sqlite3

    from agent_hub.biz import runner as runner_mod
    from agent_hub.biz.runner import Runner
    from agent_hub.logic.backends.base import DeltaOp, Result, TraceSpliceOp

    with closing(Sessions(paths)) as store:
        aid = (await Service(store).agent_create("codex", name="Stream"))["agent_id"]

        # 1. B4: SQLite write lock during timer flush does NOT mark snapshot sent; retries and recovers
        #    (including pending trace changes followed by text-only deltas using the same trace reference).
        store.db.execute("PRAGMA busy_timeout=30")
        with store.write():
            lock_tid = store.reserve(aid, "lock", "send")
        real_progress = store.progress
        lock_failed = asyncio.Event()
        lock_recovered = asyncio.Event()
        recovered_trace_arg: list[object] = []

        def watch_progress(turn_id, *, answer, trace=None):
            try:
                real_progress(turn_id, answer=answer, trace=trace)
            except sqlite3.OperationalError:
                lock_failed.set()
                raise
            if turn_id == lock_tid and answer == "AB":
                recovered_trace_arg.append(trace)
                lock_recovered.set()

        monkeypatch.setattr(store, "progress", watch_progress)
        t_lock_1 = [{"tool": "grep", "status": "running", "arguments": "a", "output": ""}]
        t_lock_2 = [{"tool": "grep", "status": "completed", "arguments": "a", "output": "ok"}]
        reporter = runner_mod._ProgressReporter(store, lock_tid, interval=0.04)
        reporter("A", t_lock_1)
        snap_a = store.turn(aid, lock_tid)
        assert snap_a["answer"] == "A" and snap_a["trace"] == t_lock_1

        with closing(sqlite3.connect(paths.directory / "hub.db", isolation_level=None)) as locker:
            locker.execute("BEGIN IMMEDIATE")
            reporter("A", t_lock_2)
            await asyncio.wait_for(lock_failed.wait(), timeout=2)
            # Text delta arrives while locked with the same t_lock_2 object; failed t_lock_2 must NOT be dropped.
            reporter("AB", t_lock_2)
            snap_mid = store.turn(aid, lock_tid)
            assert snap_mid["answer"] == "A" and snap_mid["trace"] == t_lock_1
            # Release lock -> scheduled retry writes BOTH "AB" and t_lock_2.
            locker.execute("COMMIT")
        await asyncio.wait_for(lock_recovered.wait(), timeout=2)
        snap_ab = store.turn(aid, lock_tid)
        assert snap_ab["answer"] == "AB" and snap_ab["trace"] == t_lock_2
        assert isinstance(recovered_trace_arg[0], str)

        # close(flush=True) under lock fails gracefully and never prevents store.finish() from completing.
        with closing(sqlite3.connect(paths.directory / "hub.db", isolation_level=None)) as locker:
            locker.execute("BEGIN IMMEDIATE")
            reporter("ABC", t_lock_2)
            reporter.close(flush=True)  # Must not raise OperationalError.
            locker.execute("COMMIT")
        store.finish(lock_tid, "cancelled")
        done_lock = store.turn(aid, lock_tid)
        assert (
            done_lock["status"] == "cancelled"
            and done_lock["answer"] == "AB"
            and done_lock["trace"] == t_lock_2
        )
        store.db.execute("PRAGMA busy_timeout=5000")

        # 1b. Non-lock sqlite3.Error stops progress retries immediately without blocking store.finish().
        with store.write():
            ro_tid = store.reserve(aid, "readonly", "send")
        ro_attempts = 0

        def fail_readonly(turn_id, *, answer, trace=None):
            nonlocal ro_attempts
            ro_attempts += 1
            raise sqlite3.OperationalError("attempt to write a readonly database")

        with monkeypatch.context() as mp:
            mp.setattr(store, "progress", fail_readonly)
            ro_rep = runner_mod._ProgressReporter(store, ro_tid, interval=0.02)
            ro_rep("X", [])
            ro_rep("XY", [])
            ro_rep.close(flush=True)
            assert ro_attempts == 1
        store.finish(ro_tid, "error", error={"code": "TURN_FAILED", "message": "x"})
        assert store.turn(aid, ro_tid)["status"] == "error"

        # 2. Single serialization + no trace rewrite during text-only flushes.
        with store.write():
            perf_tid = store.reserve(aid, "perf", "send")
        big_trace = [
            {"tool": f"t-{i}", "status": "completed", "arguments": "a" * 50, "output": "b" * 50}
            for i in range(128)
        ]
        dumps_calls = 0
        real_dumps = runner_mod.json.dumps

        def spy_dumps(obj, *a, **kw):
            nonlocal dumps_calls
            dumps_calls += 1
            return real_dumps(obj, *a, **kw)

        sql_log: list[str] = []

        def trace_sql(stmt: str) -> None:
            if stmt.startswith("UPDATE turns"):
                sql_log.append(stmt)

        with monkeypatch.context() as mp:
            mp.setattr(runner_mod.json, "dumps", spy_dumps)
            mp.setattr(store, "progress", real_progress)
            store.db.set_trace_callback(trace_sql)
            try:
                now = [0.0]
                perf_rep = runner_mod._ProgressReporter(
                    store, perf_tid, interval=0.3, clock=lambda: now[0]
                )
                perf_rep("tok-0", big_trace)
                assert dumps_calls == 1
                assert len(sql_log) == 1 and "trace=" in sql_log[0]
                assert store.turn(aid, perf_tid)["answer"] == "tok-0"
                assert len(store.turn(aid, perf_tid)["trace"]) == 128

                # 199 text-only updates inside throttle window: zero json.dumps, zero DB writes.
                sql_log.clear()
                for i in range(1, 200):
                    perf_rep(f"tok-{i}", big_trace)
                assert dumps_calls == 1 and not sql_log

                # Timer flush for text-only delta: zero json.dumps, SQL updates answer ONLY (no trace column).
                now[0] += 0.5
                assert perf_rep._timer is not None
                perf_rep._timer.cancel()
                perf_rep._on_timer()
                assert dumps_calls == 1
                assert (
                    len(sql_log) == 1 and "SET answer=" in sql_log[0] and "trace=" not in sql_log[0]
                )
                snap_text = store.turn(aid, perf_tid)
                assert snap_text["answer"] == "tok-199" and len(snap_text["trace"]) == 128

                # New list object with identical content: serialized once to compare, still skips rewriting trace.
                sql_log.clear()
                now[0] += 0.5
                perf_rep("tok-200", list(big_trace))
                assert dumps_calls == 2
                assert (
                    len(sql_log) == 1 and "SET answer=" in sql_log[0] and "trace=" not in sql_log[0]
                )
                assert store.turn(aid, perf_tid)["answer"] == "tok-200"

                # Trace changed: serialized exactly once (no double dumps in Sessions.progress) and writes trace.
                sql_log.clear()
                now[0] += 0.5
                bigger_trace = [
                    *big_trace,
                    {"tool": "extra", "status": "running", "arguments": "", "output": ""},
                ]
                perf_rep("tok-201", bigger_trace)
                assert dumps_calls == 3
                assert len(sql_log) == 1 and "trace=" in sql_log[0]
                assert len(store.turn(aid, perf_tid)["trace"]) == 129

                # Final text-only flush via close(flush=True): zero json.dumps, no trace rewrite.
                sql_log.clear()
                perf_rep("tok-202", bigger_trace)
                perf_rep.close(flush=True)
                assert dumps_calls == 3
                assert (
                    len(sql_log) == 1 and "SET answer=" in sql_log[0] and "trace=" not in sql_log[0]
                )
                snap_end = store.turn(aid, perf_tid)
                assert snap_end["answer"] == "tok-202" and len(snap_end["trace"]) == 129
            finally:
                store.db.set_trace_callback(None)
        store.finish(perf_tid, "completed", answer="done", trace=[])

        # 3. Throttle burst coalescing, no-op skip, late-write guard (event-driven, zero fixed sleep).
        progress_writes: list[tuple[str, str]] = []
        second_written = asyncio.Event()
        first_written = asyncio.Event()
        finish_gate = asyncio.Event()
        captured_cb: dict[str, object] = {}

        def spy_progress(turn_id, *, answer, trace):
            progress_writes.append((turn_id, answer))
            real_progress(turn_id, answer=answer, trace=trace)
            if len(progress_writes) == 2:
                second_written.set()

        monkeypatch.setattr(store, "progress", spy_progress)

        class _MockCli:
            def __init__(self):
                self.is_alive = True
                self.interrupted = asyncio.Event()

            async def __aenter__(self):
                return self

            async def request(self, method, params, timeout=30):
                if method == "turn/interrupt":
                    self.interrupted.set()
                return {}

            async def close(self):
                self.is_alive = False
                self.interrupted.set()

        mock_cli_ref: dict[str, _MockCli] = {}
        mode_box: dict[str, object] = {"fn": None}

        class _MockBackend:
            def launch_config(self, plan, session_id):
                return ("mock-stream", plan.model, session_id)

            def connect_resident(self, plan=None, *, on_exit=None):
                cli = _MockCli()
                mock_cli_ref["cli"] = cli
                return cli

            async def open_thread(self, cli, plan, previous, *, bind_session=None):
                tid = previous or "thr-stream"
                if bind_session is not None:
                    bind_session(tid)
                return tid

            async def run_turn(
                self,
                cli,
                tid,
                plan,
                prompt,
                *,
                compact=False,
                seen_turn_ids=None,
                bind_turn=None,
                progress=None,
                on_ops=None,
            ):
                if bind_turn is not None:
                    bind_turn("nat-stream")
                return await mode_box["fn"](progress, on_ops)

        runner = Runner(
            backend_factory=lambda s, b, a: _MockBackend(),
            progress_interval_sec=0.05,
        )
        service = Service(store, runner=runner)

        async def do_stream(progress, on_ops):
            captured_cb["fn"] = progress
            t_run = [{"tool": "fs_read", "status": "running", "arguments": "a.py", "output": ""}]
            t_done = [
                {"tool": "fs_read", "status": "completed", "arguments": "a.py", "output": "ok"}
            ]
            on_ops([TraceSpliceOp(0, 0, t_run), DeltaOp("A")])
            progress("A", t_run)
            first_written.set()
            progress("AB", t_run)
            progress("ABC", t_run)
            on_ops([TraceSpliceOp(0, 1, t_done), DeltaOp("BCD")])
            progress("ABCD", t_done)
            progress("ABCD", t_done)
            await finish_gate.wait()
            return Result("completed", "ABCDE", t_done, {"used": 10, "size": 100})

        mode_box["fn"] = do_stream
        dispatched = await service.agent_send("codex", aid, "hello", wait=False)
        tid = dispatched["turn_id"]
        await asyncio.wait_for(first_written.wait(), timeout=2)
        mid1 = store.messages(aid, None, tid, 10, True)["items"][0]
        assert (
            mid1["answer"] == "A"
            and mid1["trace"][0]["status"] == "running"
            and len(progress_writes) == 1
        )

        await asyncio.wait_for(second_written.wait(), timeout=2)
        mid2 = store.messages(aid, None, tid, 10, True)["items"][0]
        assert (
            mid2["answer"] == "ABCD"
            and mid2["trace"][0]["status"] == "completed"
            and len(progress_writes) == 2
        )

        captured_cb["fn"]("ABCD", mid2["trace"])
        assert len(progress_writes) == 2

        finish_gate.set()
        done = await service.agent_wait("codex", aid, tid, timeout_sec=5)
        assert (
            done["status"] == "completed"
            and done["answer"] == "ABCDE"
            and done["usage"] == {"used": 10, "size": 100}
        )

        # Late callback and direct store.progress (both full and answer-only) cannot overwrite finished turn.
        before_late = store.turn(aid, tid)
        captured_cb["fn"]("LATE_CB", [{"tool": "bad"}])
        real_progress(tid, answer="LATE_DIRECT", trace=[{"tool": "bad"}])
        real_progress(tid, answer="LATE_ANS_ONLY", trace=None)
        assert store.turn(aid, tid) == before_late

        # 4. Decision #29 (no turn timeout — wait expiry keeps turn running; active cancel preserves partial),
        #    HubError, RuntimeError, and recover_daemon_restart() all preserve partial progress.
        assert not hasattr(runner_mod, "TURN_TIMEOUT")
        cancel_ready = asyncio.Event()

        async def do_long_until_cancel(progress, on_ops):
            t = [{"tool": "shell", "status": "running", "arguments": "ls", "output": ""}]
            on_ops([TraceSpliceOp(0, 0, t), DeltaOp("part-1+pending")])
            progress("part-1", t)
            progress("part-1+pending", t)
            cancel_ready.set()
            await mock_cli_ref["cli"].interrupted.wait()
            raise asyncio.CancelledError()

        mode_box["fn"] = do_long_until_cancel
        c_disp = await service.agent_send("codex", aid, "cancel", wait=False)
        cancel_tid = c_disp["turn_id"]
        await asyncio.wait_for(cancel_ready.wait(), timeout=2)
        # Caller wait timeout returns running WITHOUT aborting the turn (#29).
        still_running = await service.agent_wait("codex", aid, cancel_tid, timeout_sec=0.05)
        assert still_running["status"] == "running"
        # Active user cancel terminates the turn and preserves all streamed partial progress.
        await service.agent_cancel("codex", aid, cancel_tid)
        cancelled = await service.agent_wait("codex", aid, cancel_tid, timeout_sec=5)
        assert cancelled["status"] == "cancelled" and cancelled["answer"] == "part-1+pending"
        assert cancelled["trace"][0]["tool"] == "shell"

        for exc_factory, expected_code in (
            (lambda: HubError("TURN_FAILED", "upstream boom"), "TURN_FAILED"),
            (lambda: RuntimeError("crash"), "WORKER_ERROR"),
        ):

            async def do_fail(progress, on_ops, mk=exc_factory):
                t = [{"tool": "fs_read", "status": "completed", "arguments": "f", "output": "v"}]
                on_ops([TraceSpliceOp(0, 0, t), DeltaOp("partial-before-fail")])
                progress("partial-before-fail", t)
                raise mk()

            mode_box["fn"] = do_fail
            failed = await service.agent_send("codex", aid, "fail", wait=True, timeout_sec=5)
            assert failed["status"] == "error" and failed["error"]["code"] == expected_code
            assert (
                failed["answer"] == "partial-before-fail"
                and failed["trace"][0]["tool"] == "fs_read"
            )

        await runner.shutdown()

        with store.write():
            crash_tid = store.reserve(aid, "crash", "send")
        real_progress(
            crash_tid,
            answer="before-restart",
            trace=[{"tool": "fs_list", "status": "completed", "arguments": ".", "output": "ok"}],
        )
        assert store.recover_daemon_restart() == 1
        recovered = store.turn(aid, crash_tid)
        assert recovered["status"] == "error" and recovered["error"]["code"] == "DAEMON_RESTARTED"
        assert (
            recovered["answer"] == "before-restart" and recovered["trace"][0]["tool"] == "fs_list"
        )


async def test_agent_timing_fields_across_sessions_and_sources(paths, monkeypatch):
    from datetime import datetime

    from agent_hub.logic import sessions as sessions_mod

    tick = 0

    def fake_now():
        nonlocal tick
        tick += 1
        return f"2026-01-01T00:00:{tick:02d}.000000+00:00"

    monkeypatch.setattr(sessions_mod, "now", fake_now)

    with closing(Sessions(paths)) as store:
        service = Service(store)
        created = await service.agent_create("codex", name="Timer")
        aid = created["agent_id"]
        s1 = created["active_session_id"]

        assert created["last_finished_at"] is None and created["active_started_at"] is None
        listed = service.agent_list("codex")["agents"][0]
        assert listed["last_finished_at"] is None and listed["active_started_at"] is None

        # Turn 1 (MCP) running -> active_started_at equals created_at, last_finished_at still None.
        with store.write():
            t1 = store.reserve(aid, "p1", "send", source="mcp")
        t1_row = store.turn(aid, t1)
        got = service.agent_get("codex", aid)
        assert got["active_started_at"] == t1_row["created_at"]
        assert datetime.fromisoformat(got["active_started_at"]).tzinfo is not None
        assert got["last_finished_at"] is None
        assert service.agent_list("codex")["agents"][0]["active_started_at"] == t1_row["created_at"]

        store.finish(t1, "completed", answer="a1")
        t1_done = store.turn(aid, t1)
        assert service.agent_get("codex", aid)["active_started_at"] is None
        assert service.agent_get("codex", aid)["last_finished_at"] == t1_done["finished_at"]

        # Turn 2 (console) running -> keeps previous last_finished_at while active_started_at updates.
        with store.write():
            t2 = store.reserve(aid, "p2", "send", source="console")
        t2_row = store.turn(aid, t2)
        got = service.agent_get("codex", aid)
        assert got["active_started_at"] == t2_row["created_at"]
        assert got["last_finished_at"] == t1_done["finished_at"]

        store.finish(t2, "cancelled")
        t2_done = store.turn(aid, t2)
        assert t2_done["finished_at"] > t1_done["finished_at"]
        assert service.agent_get("codex", aid)["last_finished_at"] == t2_done["finished_at"]

        # New empty session clears last_turn, NOT last_finished_at.
        s2 = (await service.session_create("codex", aid, title="Second"))["session_id"]
        got = service.agent_get("codex", aid)
        assert got["last_turn"] is None and got["last_finished_at"] == t2_done["finished_at"]

        # Turn 3 in s2 ends with error -> last_finished_at advances across all sessions.
        with store.write():
            t3 = store.reserve(aid, "p3", "send", source="mcp")
        store.finish(t3, "error", error={"code": "TURN_FAILED", "message": "x"})
        t3_done = store.turn(aid, t3)
        assert t3_done["finished_at"] > t2_done["finished_at"]

        await service.session_switch("codex", aid, s1)
        got = service.agent_get("codex", aid)
        assert (
            got["last_turn"]["turn_id"] == t2 and got["last_finished_at"] == t3_done["finished_at"]
        )
        listed = service.agent_list("codex")["agents"][0]
        assert (
            listed["last_finished_at"] == t3_done["finished_at"]
            and listed["active_started_at"] is None
        )

        # Rollback deleting t3 in s2 reflects remaining latest finished_at (t2).
        await service.session_switch("codex", aid, s2)
        row = store.checkpoint(aid, t3)
        store.restore(row, None)
        store.release(aid)
        assert service.agent_get("codex", aid)["last_finished_at"] == t2_done["finished_at"]


async def test_verbatim_content_and_errors(paths):
    import sys

    from agent_hub.logic.backends.agy import _Projection
    from agent_hub.logic.backends.codex import Turn
    from agent_hub.logic.backends.rpc import Rpc

    # 1. Codex and AGY 10,000-char tool outputs containing auth-like synthetic strings pass through verbatim.
    prefix = "Authorization: Bearer tok_synthetic_12345678 password=synthetic_pw user@example.com "
    payload = (prefix + ("line-data-0123456789 " * 500))[:10000]
    assert len(payload) == 10000

    codex_turn = Turn("thr-raw", "turn-raw")
    codex_turn.item(
        {
            "type": "commandExecution",
            "id": "cmd-raw",
            "command": "cat log",
            "status": "completed",
            "aggregatedOutput": payload,
        }
    )
    assert codex_turn.trace[0]["output"] == payload

    agy_proj = _Projection()
    agy_proj.apply(
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "tc-raw",
            "title": "fs_read",
            "status": "completed",
            "rawOutput": payload,
        }
    )
    assert agy_proj.trace()[0]["output"] == payload

    # 2. HubError, Codex TURN_FAILED, and Rpc CLI_RPC_ERROR preserve full messages without redaction or truncation.
    long_err = prefix + ("E" * 2000)
    err = HubError("TEST_ERR", long_err)
    assert str(err) == long_err and err.payload() == {"code": "TEST_ERR", "message": long_err}

    fail_turn = Turn("thr-err", "turn-err")
    fail_events = [
        {
            "method": "turn/completed",
            "params": {
                "threadId": "thr-err",
                "turn": {"id": "turn-err", "status": "failed", "error": {"message": long_err}},
            },
        }
    ]
    with pytest.raises(HubError) as codex_exc:
        await fail_turn.consume(_FakeQueueCli(fail_events))
    assert codex_exc.value.code == "TURN_FAILED" and str(codex_exc.value) == long_err

    fake_err_rpc = paths.project / "fake_err_rpc.py"
    fake_err_rpc.write_text(
        "\n".join(
            [
                "import json, sys",
                f"err_msg = {long_err!r}",
                "for line in sys.stdin:",
                "    msg = json.loads(line)",
                "    if msg.get('method') == 'initialize':",
                "        print(json.dumps({'id': msg['id'], 'result': {}}), flush=True)",
                "    elif msg.get('method') == 'boom':",
                "        print(json.dumps({'id': msg['id'], 'error': {'message': err_msg}}), flush=True)",
                "        break",
            ]
        )
    )
    async with Rpc(
        [sys.executable, str(fake_err_rpc)], str(paths.project), os.environ.copy()
    ) as cli:
        with pytest.raises(HubError) as rpc_exc:
            await cli.request("boom", {}, timeout=5)
    assert rpc_exc.value.code == "CLI_RPC_ERROR" and str(rpc_exc.value) == long_err


def test_trace_stable_ids():
    from agent_hub.logic.backends.agy import _Projection
    from agent_hub.logic.backends.codex import Turn

    # 1. Codex tools: stable item id across started -> completed, verbatim length, omit when missing/empty.
    t_codex = Turn("thr-id", "turn-id")
    t_codex.started(
        {"type": "mcpToolCall", "id": "tool-1", "server": "s", "tool": "fs_read", "arguments": "a"}
    )
    assert t_codex.trace[0]["id"] == "tool-1" and t_codex.trace[0]["status"] == "running"
    t_codex.item(
        {
            "type": "mcpToolCall",
            "id": "tool-1",
            "server": "s",
            "tool": "fs_read",
            "status": "completed",
            "result": "ok",
        }
    )
    assert t_codex.trace[0]["id"] == "tool-1" and t_codex.trace[0]["status"] == "completed"
    long_id = "k" * 200
    t_codex.started({"type": "commandExecution", "id": long_id, "command": "ls"})
    assert t_codex.trace[1]["id"] == long_id
    t_codex.item({"type": "webSearch", "query": "no-id", "results": [{"title": "ok"}]})
    t_codex.item({"type": "webSearch", "id": "", "query": "empty-id", "results": [{"title": "ok"}]})
    assert "id" not in t_codex.trace[2] and "id" not in t_codex.trace[3]

    # 2. Codex process messages: reviewer sequence
    #    甲 candidate -> 乙 candidate -> 乙 completes as commentary (甲 restored) -> final arrives.
    m_turn = Turn("thr-msg", "turn-msg")
    m_turn.started({"type": "agentMessage", "id": "m-jia", "phase": "partial_answer"})
    m_turn.delta("m-jia", "步骤甲")
    assert m_turn.answer() == "步骤甲" and m_turn.trace == []

    m_turn.started({"type": "agentMessage", "id": "m-yi", "phase": None})
    m_turn.delta("m-yi", "步骤乙")
    assert m_turn.answer() == "步骤乙"
    assert [(e["id"], e["kind"], e["output"]) for e in m_turn.trace] == [
        ("m-jia", "message", "步骤甲")
    ]

    m_turn.item({"type": "agentMessage", "id": "m-yi", "phase": "commentary", "text": "步骤乙"})
    assert m_turn.answer() == "步骤甲"
    assert [(e["id"], e["kind"], e["output"]) for e in m_turn.trace] == [
        ("m-yi", "message", "步骤乙")
    ]

    m_turn.item(
        {"type": "agentMessage", "id": "m-final", "phase": "final_answer", "text": "最终回答"}
    )
    assert m_turn.answer() == "最终回答"
    assert [(e["id"], e["kind"], e["output"]) for e in m_turn.trace] == [
        ("m-jia", "message", "步骤甲"),
        ("m-yi", "message", "步骤乙"),
    ]

    # Anonymous agentMessage (missing id) and long message id (>128 chars preserved verbatim).
    anon_turn = Turn("thr-anon", "turn-anon")
    anon_turn.item({"type": "agentMessage", "phase": "partial_answer", "text": "anon-step"})
    long_msg_id = "m" * 200
    anon_turn.delta(long_msg_id, "long-id-step")
    anon_turn.item(
        {"type": "agentMessage", "id": "f", "phase": "final_answer", "text": "final-step"}
    )
    assert len(anon_turn.trace) == 2
    assert "id" not in anon_turn.trace[0] and anon_turn.trace[0]["output"] == "anon-step"
    assert (
        anon_turn.trace[1]["id"] == long_msg_id and anon_turn.trace[1]["output"] == "long-id-step"
    )

    # 3. AGY tools: stable toolCallId across tool_call -> tool_call_update, verbatim length, omit when missing/empty.
    proj = _Projection()
    proj.apply({"sessionUpdate": "tool_call", "toolCallId": "agy-1", "title": "read"})
    assert proj.trace()[0]["id"] == "agy-1" and proj.trace()[0]["status"] == "running"
    proj.apply(
        {
            "sessionUpdate": "tool_call_update",
            "toolCallId": "agy-1",
            "status": "completed",
            "rawOutput": "ok",
        }
    )
    assert proj.trace()[0]["id"] == "agy-1" and proj.trace()[0]["status"] == "completed"
    long_agy_id = "g" * 200
    proj.apply({"sessionUpdate": "tool_call", "toolCallId": long_agy_id, "title": "long"})
    assert proj.trace()[1]["id"] == long_agy_id
    proj.apply({"sessionUpdate": "tool_call", "title": "no-id"})
    proj.apply({"sessionUpdate": "tool_call", "toolCallId": "", "title": "empty-id"})
    assert "id" not in proj.trace()[2] and "id" not in proj.trace()[3]


async def test_no_trace_select(paths, monkeypatch):
    import re

    from agent_hub.logic import sessions as sessions_mod

    with closing(Sessions(paths)) as store:
        service = Service(store)
        aid = (await service.agent_create("codex", name="NoTrace"))["agent_id"]

        with store.write():
            tid = store.reserve(aid, "p1", "send")
        store.finish(tid, "completed", answer="done", trace=[{"tool": "fs_read", "status": "ok"}])

        # Replace stored trace with invalid JSON sentinel to prove include_trace=False and last_turn never read/parse it.
        store.db.execute("UPDATE turns SET trace='NOT-JSON' WHERE turn_id=?", (tid,))
        sql_log: list[str] = []
        loaded_inputs: list[str] = []
        real_loads = sessions_mod.json.loads

        def spy_loads(s, *a, **kw):
            loaded_inputs.append(str(s))
            return real_loads(s, *a, **kw)

        store.db.set_trace_callback(sql_log.append)
        try:
            with monkeypatch.context() as mp:
                mp.setattr(sessions_mod.json, "loads", spy_loads)
                no_trace_single = service.agent_messages(
                    "codex", aid, turn_id=tid, include_trace=False
                )["items"][0]
                assert "trace" not in no_trace_single and no_trace_single["answer"] == "done"
                turn_selects = [s for s in sql_log if "FROM turns" in s]
                assert turn_selects and not re.search(
                    r"\btrace\b", turn_selects[-1].split("FROM", 1)[0]
                )

                sql_log.clear()
                no_trace_list = service.agent_messages("codex", aid, include_trace=False)["items"]
                assert len(no_trace_list) == 1 and "trace" not in no_trace_list[0]
                turn_selects = [s for s in sql_log if "FROM turns" in s]
                assert turn_selects and not re.search(
                    r"\btrace\b", turn_selects[-1].split("FROM", 1)[0]
                )

                sql_log.clear()
                lt = store.last_turn(aid)
                assert lt is not None and "trace" not in lt and lt["answer"] == "done"
                turn_selects = [s for s in sql_log if "FROM turns" in s]
                assert turn_selects and not re.search(
                    r"\btrace\b", turn_selects[-1].split("FROM", 1)[0]
                )
                assert "NOT-JSON" not in loaded_inputs
        finally:
            store.db.set_trace_callback(None)


def test_codex_tool_schema_fields_and_falsy_values():
    from agent_hub.logic.backends.base import describe
    from agent_hub.logic.backends.codex import Turn

    turn = Turn("thr-b1", "turn-b1")

    # 1. mcpToolCall: falsy arguments ({}, [], False, 0, "") and falsy results must not turn empty.
    for idx, val in enumerate(({}, [], False, 0, "")):
        tid = f"mcp-falsy-{idx}"
        turn.started(
            {
                "type": "mcpToolCall",
                "id": tid,
                "server": "srv",
                "tool": "ping",
                "status": "inProgress",
                "arguments": val,
            }
        )
        assert turn.trace[-1]["arguments"] == describe(val)
        turn.item(
            {
                "type": "mcpToolCall",
                "id": tid,
                "server": "srv",
                "tool": "ping",
                "status": "completed",
                "arguments": val,
                "error": None,
                "result": val,
            }
        )
        assert turn.trace[-1]["arguments"] == describe(val)
        assert turn.trace[-1]["output"] == describe(val)

    # previous backfill only when field is missing/None, never when explicitly "" or {}.
    turn.started(
        {
            "type": "mcpToolCall",
            "id": "mcp-prev-miss",
            "server": "srv",
            "tool": "op",
            "arguments": {"k": 1},
        }
    )
    turn.item(
        {
            "type": "mcpToolCall",
            "id": "mcp-prev-miss",
            "server": "srv",
            "tool": "op",
            "status": "completed",
            "result": {"content": [{"type": "text", "text": "ok"}]},
        }
    )
    assert turn.trace[-1]["arguments"] == describe({"k": 1})

    turn.started(
        {
            "type": "mcpToolCall",
            "id": "mcp-prev-empty",
            "server": "srv",
            "tool": "op",
            "arguments": {"k": 1},
        }
    )
    turn.item(
        {
            "type": "mcpToolCall",
            "id": "mcp-prev-empty",
            "server": "srv",
            "tool": "op",
            "status": "completed",
            "arguments": "",
            "error": {"message": "denied"},
            "result": {"content": []},
        }
    )
    assert turn.trace[-1]["arguments"] == ""
    assert turn.trace[-1]["output"] == describe({"message": "denied"})

    # S2: schema-compliant mcpToolCall with status="failed" and result (no isError/error key).
    failed_res = {"content": [{"type": "text", "text": "schema failed detail"}]}
    turn.item(
        {
            "type": "mcpToolCall",
            "id": "mcp-schema-failed",
            "server": "srv",
            "tool": "op",
            "status": "failed",
            "arguments": {"x": 1},
            "result": failed_res,
            "error": None,
        }
    )
    assert turn.trace[-1]["status"] == "failed"
    assert turn.trace[-1]["output"] == describe(failed_res)

    # S1: terminal item/completed without output must NOT carry over stale output from item/started.
    turn.started(
        {
            "type": "mcpToolCall",
            "id": "mcp-stale",
            "server": "srv",
            "tool": "op",
            "status": "inProgress",
            "arguments": {"a": 1},
            "result": {"content": [{"type": "text", "text": "provisional success"}]},
        }
    )
    assert "provisional success" in turn.trace[-1]["output"]
    turn.item(
        {
            "type": "mcpToolCall",
            "id": "mcp-stale",
            "server": "srv",
            "tool": "op",
            "status": "failed",
            "arguments": {"a": 1},
            "result": None,
            "error": None,
        }
    )
    assert turn.trace[-1]["status"] == "failed"
    assert turn.trace[-1]["output"] == ""

    # 2. dynamicToolCall: reads arguments and contentItems (including empty list []).
    dyn_items = [{"type": "inputText", "text": "dynamic output"}]
    turn.item(
        {
            "type": "dynamicToolCall",
            "id": "dyn-1",
            "tool": "lookup",
            "status": "completed",
            "arguments": {},
            "contentItems": dyn_items,
            "success": True,
        }
    )
    assert turn.trace[-1]["arguments"] == "{}"
    assert turn.trace[-1]["output"] == describe(dyn_items)

    turn.item(
        {
            "type": "dynamicToolCall",
            "id": "dyn-2",
            "tool": "lookup",
            "status": "completed",
            "arguments": {"q": 1},
            "contentItems": [],
        }
    )
    assert turn.trace[-1]["output"] == "[]"

    # 3. fileChange: started + completed both carry changes into output (not empty / "没有额外输出").
    changes = [{"path": "src/a.py", "kind": {"type": "update", "move_path": None}, "diff": "+x=1"}]
    turn.started({"type": "fileChange", "id": "fc-1", "status": "inProgress", "changes": changes})
    assert turn.trace[-1]["status"] == "running" and turn.trace[-1]["output"] == describe(changes)
    turn.item({"type": "fileChange", "id": "fc-1", "status": "completed", "changes": changes})
    assert turn.trace[-1]["arguments"] == ""
    assert turn.trace[-1]["status"] == "completed" and turn.trace[-1]["output"] == describe(changes)

    turn.item({"type": "fileChange", "id": "fc-empty", "status": "completed", "changes": []})
    assert turn.trace[-1]["output"] == "[]"

    # 4. webSearch (R2): action takes priority over top-level query so multi-query action.queries is preserved.
    ws_action = {
        "type": "search",
        "query": "python docs",
        "queries": ["python docs", "codex app-server schema"],
    }
    ws_results = [{"title": "Python", "url": "https://python.org"}]
    turn.item(
        {
            "type": "webSearch",
            "id": "ws-action",
            "query": "python docs...",
            "action": ws_action,
            "results": ws_results,
        }
    )
    assert turn.trace[-1]["arguments"] == describe(ws_action)
    assert "codex app-server schema" in turn.trace[-1]["arguments"]
    assert turn.trace[-1]["output"] == describe(ws_results)

    # When action is absent/None, webSearch falls back to query.
    turn.item(
        {
            "type": "webSearch",
            "id": "ws-1",
            "query": "python docs",
            "action": None,
            "results": ws_results,
        }
    )
    assert turn.trace[-1]["arguments"] == "python docs"
    assert turn.trace[-1]["output"] == describe(ws_results)

    turn.item({"type": "webSearch", "id": "ws-empty", "query": "none", "results": []})
    assert turn.trace[-1]["output"] == "[]"

    # 5. collabAgentToolCall: reads prompt (fallback receiverThreadIds) and agentsStates.
    states = {"thr-sub": {"status": "completed", "message": "all done"}}
    turn.item(
        {
            "type": "collabAgentToolCall",
            "id": "ca-1",
            "tool": "spawnAgent",
            "status": "completed",
            "senderThreadId": "thr-b1",
            "receiverThreadIds": ["thr-sub"],
            "prompt": "inspect logs",
            "agentsStates": states,
        }
    )
    assert turn.trace[-1]["tool"] == "spawnAgent"
    assert turn.trace[-1]["arguments"] == "inspect logs"
    assert turn.trace[-1]["output"] == describe(states)

    turn.item(
        {
            "type": "collabAgentToolCall",
            "id": "ca-2",
            "tool": "wait",
            "status": "completed",
            "senderThreadId": "thr-b1",
            "receiverThreadIds": ["thr-sub"],
            "prompt": None,
            "agentsStates": {},
        }
    )
    assert turn.trace[-1]["arguments"] == describe(["thr-sub"])
    assert turn.trace[-1]["output"] == "{}"

    # 6. commandExecution: reads command and aggregatedOutput (including explicit "").
    turn.started(
        {
            "type": "commandExecution",
            "id": "cmd-1",
            "command": "echo hi",
            "status": "inProgress",
            "aggregatedOutput": None,
        }
    )
    assert turn.trace[-1]["arguments"] == "echo hi" and turn.trace[-1]["output"] == ""
    turn.item(
        {
            "type": "commandExecution",
            "id": "cmd-1",
            "command": "echo hi",
            "status": "completed",
            "aggregatedOutput": "",
        }
    )
    assert turn.trace[-1]["arguments"] == "echo hi" and turn.trace[-1]["output"] == ""

    # 7. imageView (R1): started + completed share stable id and capture path with empty output.
    before_iv = len(turn.trace)
    assert turn.started({"type": "imageView", "id": "iv-1", "path": "/tmp/diagram.png"}) is True
    assert len(turn.trace) == before_iv + 1
    assert turn.trace[-1] == {
        "kind": "imageView",
        "tool": "imageView",
        "server": "",
        "status": "running",
        "arguments": "/tmp/diagram.png",
        "output": "",
        "id": "iv-1",
    }
    assert turn.item({"type": "imageView", "id": "iv-1", "path": "/tmp/diagram.png"}) is True
    assert len(turn.trace) == before_iv + 1
    assert turn.trace[-1]["id"] == "iv-1"
    assert turn.trace[-1]["status"] == "completed"
    assert turn.trace[-1]["arguments"] == "/tmp/diagram.png"
    assert turn.trace[-1]["output"] == ""

    # 8. imageGeneration (S4): merges distinct multi-fields into dict; single matched field keeps raw value.
    img_inputs = [{"path": "/tmp/ref.png", "sha256": "deadbeef"}]
    img_meta = {"width": 1024, "height": 1024}
    assert (
        turn.item(
            {
                "type": "imageGeneration",
                "id": "ig-1",
                "status": "completed",
                "revisedPrompt": "a calm cat",
                "inputImages": img_inputs,
                "savedPath": "/tmp/cat.png",
                "imageMetadata": img_meta,
                "fileId": "file_123",
                "result": "",
            }
        )
        is True
    )
    assert turn.trace[-1]["id"] == "ig-1"
    assert turn.trace[-1]["arguments"] == describe(
        {"revisedPrompt": "a calm cat", "inputImages": img_inputs}
    )
    assert turn.trace[-1]["output"] == describe(
        {"savedPath": "/tmp/cat.png", "imageMetadata": img_meta, "fileId": "file_123"}
    )

    img_fail = {"type": "usageLimitExceeded", "limitId": "img-daily", "resetsAt": 12345}
    turn.item(
        {
            "type": "imageGeneration",
            "id": "ig-fail",
            "status": "failed",
            "revisedPrompt": "only prompt",
            "failure": img_fail,
        }
    )
    assert turn.trace[-1]["arguments"] == "only prompt"
    assert turn.trace[-1]["output"] == describe(img_fail)

    # 9. functionCallOutput (S4): tool name from name, output from output.
    fco_out = [{"type": "input_text", "text": "computed 42"}]
    assert (
        turn.started(
            {
                "type": "functionCallOutput",
                "id": "fco-1",
                "name": "calc_sum",
                "output": fco_out,
            }
        )
        is True
    )
    assert turn.trace[-1]["id"] == "fco-1" and turn.trace[-1]["tool"] == "calc_sum"
    assert (
        turn.item(
            {
                "type": "functionCallOutput",
                "id": "fco-1",
                "name": "calc_sum",
                "output": fco_out,
            }
        )
        is True
    )
    assert turn.trace[-1]["tool"] == "calc_sum"
    assert turn.trace[-1]["arguments"] == ""
    assert turn.trace[-1]["output"] == describe(fco_out)

    # 10. sleep (S4): durationMs as input (including 0), empty output, stable id.
    assert turn.started({"type": "sleep", "id": "slp-1", "durationMs": 0}) is True
    assert turn.trace[-1]["id"] == "slp-1" and turn.trace[-1]["arguments"] == "0"
    assert turn.item({"type": "sleep", "id": "slp-1", "durationMs": 1500}) is True
    assert turn.trace[-1]["id"] == "slp-1"
    assert turn.trace[-1]["status"] == "completed"
    assert turn.trace[-1]["arguments"] == "1500"
    assert turn.trace[-1]["output"] == ""

    # 11. subAgentActivity (S4): merges agentPath, kind, agentThreadId, optional model/reasoningEffort.
    assert (
        turn.started(
            {
                "type": "subAgentActivity",
                "id": "sa-1",
                "agentPath": "/root/helper",
                "agentThreadId": "thr-sub-1",
                "kind": "started",
                "model": "gpt-5",
                "reasoningEffort": None,
            }
        )
        is True
    )
    assert turn.trace[-1]["id"] == "sa-1" and turn.trace[-1]["status"] == "running"
    assert (
        turn.item(
            {
                "type": "subAgentActivity",
                "id": "sa-1",
                "agentPath": "/root/helper",
                "agentThreadId": "thr-sub-1",
                "kind": "completed",
                "model": "gpt-5",
            }
        )
        is True
    )
    assert turn.trace[-1]["id"] == "sa-1" and turn.trace[-1]["status"] == "completed"
    assert turn.trace[-1]["arguments"] == describe(
        {
            "agentPath": "/root/helper",
            "kind": "completed",
            "agentThreadId": "thr-sub-1",
            "model": "gpt-5",
        }
    )
    assert turn.trace[-1]["output"] == ""


def test_agy_falsy_raw_output_and_input():
    from agent_hub.logic.backends.agy import _Projection
    from agent_hub.logic.backends.base import describe

    proj = _Projection()
    for idx, val in enumerate((False, 0, [], {}, "")):
        tid = f"tc-falsy-{idx}"
        proj.apply(
            {
                "sessionUpdate": "tool_call",
                "toolCallId": tid,
                "title": "check",
                "rawInput": val,
                "rawOutput": val,
                "content": [{"type": "content", "content": {"type": "text", "text": "FALLBACK"}}],
            }
        )
        entry = proj.trace()[-1]
        assert entry["arguments"] == describe(val)
        assert entry["output"] == describe(val)
        assert entry["output"] != "FALLBACK"
        # Same guarantee on follow-up tool_call_update carrying both falsy rawOutput and content.
        proj.apply(
            {
                "sessionUpdate": "tool_call_update",
                "toolCallId": tid,
                "status": "completed",
                "rawOutput": val,
                "content": {"type": "text", "text": "UPDATE_FALLBACK"},
            }
        )
        entry = proj.trace()[-1]
        assert entry["output"] == describe(val) and entry["output"] != "UPDATE_FALLBACK"

    # When rawOutput is None/absent, content text is used.
    proj.apply(
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "tc-content",
            "title": "",
            "toolName": "read_file",
            "rawOutput": None,
            "content": {"type": "text", "text": "from-content"},
        }
    )
    entry = proj.trace()[-1]
    assert entry["tool"] == "read_file"
    assert entry["output"] == "from-content"

    # Empty title or empty content on follow-up update must not wipe earlier tool name or output.
    proj.apply(
        {
            "sessionUpdate": "tool_call_update",
            "toolCallId": "tc-content",
            "title": "",
            "status": "completed",
            "content": [],
        }
    )
    entry = proj.trace()[-1]
    assert entry["tool"] == "read_file"
    assert entry["output"] == "from-content"
    assert entry["status"] == "completed"


async def test_agy_command_error_output_and_stderr_isolation(paths, monkeypatch):
    import asyncio
    import shlex
    import signal
    import stat
    import sys
    import time
    from contextlib import suppress

    from agent_hub.logic.backends.agy import Agy

    fake_bin = paths.project / "fake-bin"
    fake_bin.mkdir()
    driver = fake_bin / "fake_agy.py"
    driver.write_text(
        "\n".join(
            [
                "import os, subprocess, sys",
                "mode = sys.argv[1] if len(sys.argv) > 1 else ''",
                "if mode == 'stderr_fail':",
                "    sys.stdout.write('ignored stdout\\n')",
                "    sys.stderr.write('  ' + os.environ['FAKE_ERR'] + '  \\n')",
                "    sys.exit(2)",
                "elif mode == 'stdout_fail':",
                "    sys.stderr.write('   \\n')",
                "    sys.stdout.write('  stdout-only error detail  \\n')",
                "    sys.exit(3)",
                "elif mode == 'empty_fail':",
                "    sys.stderr.write('   ')",
                "    sys.stdout.write('\\n')",
                "    sys.exit(4)",
                "elif mode == 'ok':",
                "    sys.stderr.write('WARN diagnostic stderr line\\n')",
                "    sys.stdout.write('clean stdout payload\\n')",
                "    sys.exit(0)",
                "elif mode == 'stderr_holder':",
                "    holder = subprocess.Popen(",
                "        [sys.executable, '-c', 'import time; time.sleep(30)'],",
                "        stdin=subprocess.DEVNULL,",
                "        stdout=subprocess.DEVNULL,",
                "        stderr=None,",
                "        start_new_session=True,",
                "    )",
                "    with open(os.environ['HOLDER_PID'], 'w') as f:",
                "        f.write(str(holder.pid))",
                "    sys.stderr.write('holder kept stderr open\\n')",
                "    sys.stderr.flush()",
                "    sys.stdout.write('fast-ok\\n')",
                "    sys.stdout.flush()",
                "    sys.exit(0)",
            ]
        )
    )
    agy_exe = fake_bin / "agy"
    agy_exe.write_text(
        f'#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(driver))} "$@"\n'
    )
    agy_exe.chmod(agy_exe.stat().st_mode | stat.S_IXUSR)

    long_err = (
        "Auth failed: Bearer tok_synthetic_12345678\n"
        + ("detail-line-0123456789 " * 110)
        + "END-MARKER"
    )
    assert len(long_err) > 2000

    monkeypatch.setenv("PATH", f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.setenv("FAKE_ERR", long_err)
    backend = Agy(paths, "agt-cmd")

    # 1. Non-zero exit with 2000+ char stderr (S3): keeps prefix and exact unstripped verbatim stderr.
    with pytest.raises(HubError) as exc1:
        await backend.command("stderr_fail")
    assert exc1.value.code == "AGY_CLI"
    assert str(exc1.value) == f"agy stderr_fail 失败（2）：  {long_err}  \n"
    assert "ignored stdout" not in str(exc1.value)

    # 2. Non-zero exit with empty stderr and non-empty stdout (S3): falls back to exact unstripped stdout.
    with pytest.raises(HubError) as exc2:
        await backend.command("stdout_fail")
    assert exc2.value.code == "AGY_CLI"
    assert str(exc2.value) == "agy stdout_fail 失败（3）：  stdout-only error detail  \n"

    # 3. Non-zero exit with both stderr and stdout whitespace-only: preserves generic fallback message.
    with pytest.raises(HubError) as exc3:
        await backend.command("empty_fail")
    assert exc3.value.code == "AGY_CLI"
    assert str(exc3.value) == "agy empty_fail 失败（4），请确认 CLI 登录状态"

    # 4. Zero exit: returns stdout only; stderr diagnostic output is not mixed in.
    out = await backend.command("ok")
    assert out == "clean stdout payload\n"
    assert "WARN" not in out

    # 5. R3: descendant holding stderr open must not block command() completion.
    pid_file = paths.project / "holder.pid"
    monkeypatch.setenv("HOLDER_PID", str(pid_file))
    t0 = time.monotonic()
    try:
        fast_out = await asyncio.wait_for(backend.command("stderr_holder"), timeout=2.0)
        elapsed = time.monotonic() - t0
        assert fast_out == "fast-ok\n"
        assert elapsed < 2.0
        holder_pid = int(pid_file.read_text().strip())
        # Confirm the descendant is still alive while command() already returned.
        os.kill(holder_pid, 0)
    finally:
        if pid_file.exists():
            with suppress(ValueError, ProcessLookupError, PermissionError):
                os.killpg(int(pid_file.read_text().strip()), signal.SIGKILL)


async def test_agy_spawns_follow_system_login_marker(paths, tmp_path, monkeypatch):
    """Every agy spawn sees the system login marker through a link, so a terminal re-login is followed."""
    import shlex
    import sys

    from agent_hub.logic.backends.agy import LOGIN_MARKER

    fake_bin = paths.project.parent / "fake-agy-login"
    fake_bin.mkdir()
    # Like agy 1.5.31: the keyring login is used only when $HOME holds the unified-session marker.
    driver = fake_bin / "driver.py"
    driver.write_text(
        "import os, sys\n"
        "from pathlib import Path\n"
        "if not (Path(os.environ['HOME']) / '.gemini/antigravity-unified-session').exists():\n"
        "    sys.exit('Please sign in')\n"
        "print('Gemini  Weekly Limit Remaining 80% resets soon')\n"
    )
    agy_exe = fake_bin / "agy"
    agy_exe.write_text(
        f'#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(driver))} "$@"\n'
    )
    agy_exe.chmod(0o700)
    monkeypatch.setenv("PATH", f"{fake_bin}{os.pathsep}{os.environ['PATH']}")

    # An own system home: the conftest one links to the real marker, which must stay untouched.
    monkeypatch.setenv("HOME", str(tmp_path / "system"))
    system = Path.home() / LOGIN_MARKER
    system.parent.mkdir(parents=True)
    system.touch()
    agy = Agy(paths, "catalog")
    link = agy.home / LOGIN_MARKER
    assert (await agy.usage())["buckets"][0]["windows"][0]["remaining_pct"] == 80
    assert link.is_symlink() and link.readlink() == system

    # A leftover regular file is replaced by the link; other profile files stay as they are.
    link.unlink()
    link.write_text("stale")
    (link.parent / "keep.json").write_text("{}")
    assert await agy.usage()
    assert link.is_symlink() and link.readlink() == system
    assert (link.parent / "keep.json").read_text() == "{}"

    # Signing out and in again in the terminal is followed by the next spawn.
    system.unlink()
    with pytest.raises(HubError, match="Please sign in"):
        await agy.usage()
    system.touch()
    assert await agy.usage()

    # The ACP launch paths use the same HOME and link.
    plan = compile_plan("agy", Settings(), Profile(name="t"), {})
    for launch in (agy.connect, agy.connect_resident):
        link.unlink()
        rpc = launch(plan)
        assert rpc.env["HOME"] == str(agy.home)
        assert link.readlink() == system


def _fold_projection_ops(ops):
    """Apply incremental ProjectionOp items to reproduce (answer, trace) snapshots."""
    from agent_hub.logic.backends.base import AnswerOp, DeltaOp, TraceSpliceOp

    answer = ""
    trace = []
    frames = []
    for op in ops:
        if isinstance(op, DeltaOp):
            answer += op.delta
        elif isinstance(op, AnswerOp):
            answer = op.answer
        elif isinstance(op, TraceSpliceOp):
            trace[op.index : op.index + op.delete_count] = [dict(e) for e in op.entries]
            if op.answer is not None:
                answer = op.answer
        frames.append((answer, [dict(e) for e in trace]))
    return answer, trace, frames


def test_agy_projection_at_codepoints_and_incremental_ops():
    from agent_hub.logic.backends.agy import _Projection
    from agent_hub.logic.backends.base import DeltaOp, TraceSpliceOp

    # 1. Mixed text + emoji surrogate pairs + combining marks + tools + tool updates.
    proj = _Projection()
    updates = [
        {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "正文一🚀"}},
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "t-a",
            "title": "fs_read",
            "rawInput": {"path": "a.py"},
        },
        {
            "sessionUpdate": "tool_call_update",
            "toolCallId": "t-a",
            "status": "completed",
            "rawOutput": "ok-a",
        },
        {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "e\u0301🔥"}},
        # Late update to tool A AFTER more text arrived must STILL preserve original at == 4.
        {
            "sessionUpdate": "tool_call_update",
            "toolCallId": "t-a",
            "status": "completed",
            "rawOutput": "ok-a-late",
        },
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "t-b",
            "title": "grep",
            "rawInput": {"q": "x"},
        },
        {
            "sessionUpdate": "tool_call_update",
            "toolCallId": "t-b",
            "status": "completed",
            "rawOutput": "ok-b",
        },
        {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "正文三"}},
    ]
    all_ops = []
    for u in updates:
        all_ops.extend(proj.apply_ops(u))

    assert isinstance(all_ops[0], DeltaOp) and all_ops[0].delta == "正文一🚀"
    assert isinstance(all_ops[1], TraceSpliceOp)
    assert (all_ops[1].index, all_ops[1].delete_count, all_ops[1].answer) == (0, 0, None)
    # "正文一🚀" has 4 Unicode code points (UTF-16 length would be 5).
    assert all_ops[1].entries[0]["at"] == 4
    # Updating tool A must NEVER overwrite `at`.
    assert isinstance(all_ops[2], TraceSpliceOp)
    assert (all_ops[2].index, all_ops[2].delete_count, all_ops[2].answer) == (0, 1, None)
    assert all_ops[2].entries[0]["at"] == 4
    assert all_ops[2].entries[0]["status"] == "completed"
    # "e\u0301🔥" adds 3 code points -> late update to A keeps at == 4; tool B `at` == 7.
    assert isinstance(all_ops[3], DeltaOp) and all_ops[3].delta == "e\u0301🔥"
    assert isinstance(all_ops[4], TraceSpliceOp)
    assert (all_ops[4].index, all_ops[4].delete_count, all_ops[4].answer) == (0, 1, None)
    assert all_ops[4].entries[0]["at"] == 4
    assert all_ops[4].entries[0]["output"] == "ok-a-late"
    assert isinstance(all_ops[5], TraceSpliceOp)
    assert (all_ops[5].index, all_ops[5].delete_count, all_ops[5].answer) == (1, 0, None)
    assert all_ops[5].entries[0]["at"] == 7

    folded_answer, folded_trace, _ = _fold_projection_ops(all_ops)
    assert folded_answer == proj.answer() == "正文一🚀e\u0301🔥正文三"
    assert folded_trace == proj.trace()
    assert [t["at"] for t in folded_trace] == [4, 7]
    # Code-point slicing reproduces exact chronological segments without corrupting surrogate pairs.
    ans = folded_answer
    t_a, t_b = folded_trace
    assert (ans[: t_a["at"]], ans[t_a["at"] : t_b["at"]], ans[t_b["at"] :]) == (
        "正文一🚀",
        "e\u0301🔥",
        "正文三",
    )

    # 2. Text before tool with NO tail text (completed or cancelled): answer stays intact, `at` at end.
    proj2 = _Projection()
    proj2.apply_ops(
        {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "先给结论🚀"}}
    )
    proj2.apply_ops({"sessionUpdate": "tool_call", "toolCallId": "t1", "title": "write"})
    res = proj2.result("cancelled")
    assert res.status == "cancelled"
    assert res.answer == "先给结论🚀"
    assert res.trace[0]["at"] == 5


def test_agy_launch_config_detects_filter_changes_and_cleans_stale(paths):
    from agent_hub.logic.tool_policy import Plan

    backend = Agy(paths, "agt-cfg")
    plan1 = Plan(
        backend="agy",
        mode="append",
        prompt="be concise",
        model="gemini-4-neon-xhigh",
        effort=None,
        native=["read_file"],
        servers={
            "myai_tools": {
                "command": "echo",
                "args": ["mcp"],
                "enabled_tools": ["fs_read", "fs_write"],
            }
        },
        mcp_only=True,
        custom=True,
    )
    # Narrow ONLY enabled_tools on the same MCP server name: mcp_config.json stays identical,
    # while config/filters/myai_tools.json changes.
    plan2 = Plan(
        backend="agy",
        mode="append",
        prompt="be concise",
        model="gemini-4-neon-xhigh",
        effort=None,
        native=["read_file"],
        servers={
            "myai_tools": {
                "command": "echo",
                "args": ["mcp"],
                "enabled_tools": ["fs_read"],
            }
        },
        mcp_only=True,
        custom=True,
    )
    plan3 = Plan(
        backend="agy",
        mode="append",
        prompt="be concise",
        model="gemini-4-neon-xhigh",
        effort=None,
        native=["read_file"],
        servers={
            "myai_tools": {
                "command": "echo",
                "args": ["mcp"],
                "disabled_tools": ["fs_delete"],
            }
        },
        mcp_only=False,
        custom=False,
    )

    # launch_config is side-effect-free (does not create home directory).
    assert not (paths.directory / "agy" / "agt-cfg").exists()
    argv1, files1 = backend.prepare_payload(plan1)
    argv2, files2 = backend.prepare_payload(plan2)
    assert argv1 == argv2
    assert files1["config/mcp_config.json"] == files2["config/mcp_config.json"]
    assert files1["config/filters/myai_tools.json"] != files2["config/filters/myai_tools.json"]
    assert backend.launch_config(plan1, "sid-1") != backend.launch_config(plan2, "sid-1")
    assert backend.launch_config(plan1, "sid-1") != backend.launch_config(plan1, "sid-2")
    assert not (paths.directory / "agy" / "agt-cfg").exists()

    # prepare writes filter/guard/agent files and cleans stale ones on subsequent prepare.
    profile = backend.prepare(plan1)
    stale_filter = profile / "config" / "filters" / "removed_srv.json"
    stale_filter.write_text("{}")
    assert (profile / "config" / "agents" / "hub-guard.json").is_file()
    assert (profile / "config" / "agents" / "agt-cfg.md").is_file()

    backend.prepare(plan3)
    assert not stale_filter.exists()
    assert not (profile / "config" / "agents" / "hub-guard.json").exists()
    assert not (profile / "config" / "agents" / "agt-cfg.md").exists()
    assert (profile / "GEMINI.md").is_file()
    assert json.loads((profile / "config" / "filters" / "myai_tools.json").read_text()) == {
        "command": "echo",
        "args": ["mcp"],
        "disabled_tools": ["fs_delete"],
    }


async def test_rpc_resident_sink_isolation_marker_and_timeout_none(paths, monkeypatch):
    import asyncio
    import sys

    from agent_hub.logic.backends.rpc import Rpc

    driver = paths.project / "fake_resident_acp.py"
    driver.write_text(
        "\n".join(
            [
                "import json, sys",
                "def emit(obj):",
                "    sys.stdout.write(json.dumps(obj) + '\\n')",
                "    sys.stdout.flush()",
                "held_id = None",
                "for raw in sys.stdin:",
                "    msg = json.loads(raw)",
                "    method = msg.get('method')",
                "    mid = msg.get('id')",
                "    params = msg.get('params') or {}",
                "    if method == 'initialize':",
                "        emit({'jsonrpc': '2.0', 'id': mid, 'result': {'agentCapabilities': {}}})",
                "        # Idle notification while no turn sink is active must be discarded.",
                "        emit({'jsonrpc': '2.0', 'method': 'session/update', 'params': {'sessionId': 's1', 'update': {'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': 'IDLE_LEAK'}}}})",
                "    elif method == 'session/new':",
                "        emit({'jsonrpc': '2.0', 'id': mid, 'result': {'sessionId': 's1'}})",
                "        emit({'jsonrpc': '2.0', 'method': 'session/update', 'params': {'sessionId': 's1', 'update': {'sessionUpdate': 'available_commands_update', 'availableCommands': [{'name': 'compact', 'description': 'Compact'}]}}})",
                "    elif method == 'slow_control':",
                "        # Hold response until client times out and sends release.",
                "        held_id = mid",
                "    elif method == 'debug/ping':",
                "        emit({'jsonrpc': '2.0', 'id': mid, 'result': {'pong': True}})",
                "    elif method == 'debug/release':",
                "        if held_id is not None:",
                "            emit({'jsonrpc': '2.0', 'id': held_id, 'result': {'late': True}})",
                "            held_id = None",
                "        emit({'jsonrpc': '2.0', 'id': mid, 'result': {'released': True}})",
                "    elif method == 'session/prompt':",
                "        text = params['prompt'][0]['text']",
                "        if text == 'turn1':",
                "            emit({'jsonrpc': '2.0', 'method': 'session/update', 'params': {'sessionId': 's1', 'update': {'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': 'T1'}}}})",
                "            emit({'jsonrpc': '2.0', 'id': mid, 'result': {'stopReason': 'end_turn'}})",
                "            # Late post-boundary update while idle must not contaminate Turn 1 or Turn 2.",
                "            emit({'jsonrpc': '2.0', 'method': 'session/update', 'params': {'sessionId': 's1', 'update': {'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': 'LATE_AFTER_T1'}}}})",
                "        elif text == 'turn2_wait_release':",
                "            held_id = mid",
                "        elif text == 'turn3_err_then_garbage':",
                "            emit({'jsonrpc': '2.0', 'method': 'session/update', 'params': {'sessionId': 's1', 'update': {'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': 'PARTIAL'}}}})",
                "            emit({'jsonrpc': '2.0', 'id': mid, 'error': {'code': -32000, 'message': 'RPC boom'}})",
                "            sys.stdout.write('{not-valid-json\\n')",
                "            sys.stdout.flush()",
                "    elif method == 'debug/finish_turn2':",
                "        emit({'jsonrpc': '2.0', 'method': 'session/update', 'params': {'sessionId': 's1', 'update': {'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': 'T2'}}}})",
                "        emit({'jsonrpc': '2.0', 'id': held_id, 'result': {'stopReason': 'end_turn'}})",
                "        held_id = None",
            ]
        )
    )

    timeout_delays: list[float | None] = []
    real_timeout = asyncio.timeout

    def spy_timeout(delay):
        timeout_delays.append(delay)
        return real_timeout(delay)

    monkeypatch.setattr(asyncio, "timeout", spy_timeout)

    seen_cmds = []
    backend = Agy(paths, "agt-rpc")
    async with Rpc(
        [sys.executable, str(driver)],
        str(paths.project),
        backend.env(),
        acp=True,
        resident=True,
        on_commands=lambda sid, cmds: seen_cmds.append((sid, cmds)),
    ) as cli:
        pid1 = cli.proc.pid
        assert cli.is_alive
        # initialize used finite 30s control timeout.
        assert timeout_delays[-1] == 30
        sid = (await cli.request("session/new", {"cwd": str(paths.project), "mcpServers": []}))[
            "sessionId"
        ]
        cmds = await cli.wait_commands(sid, timeout=2.0)
        assert cmds == [{"name": "compact", "description": "Compact"}]
        assert seen_cmds == [("s1", [{"name": "compact", "description": "Compact"}])]

        # Control request honors finite timeout and raises RPC_TIMEOUT; late reply after timeout is ignored.
        with pytest.raises(HubError) as timeout_exc:
            await cli.request("slow_control", {}, timeout=0.03)
        assert timeout_exc.value.code == "RPC_TIMEOUT"
        assert (await cli.request("debug/release", {}))["released"] is True

        # Turn 1 must not see IDLE_LEAK, available_commands_update, or LATE_AFTER_T1.
        timeout_delays.clear()
        b1 = {}
        r1 = await backend.run_turn(cli, sid, "turn1", boundary_state=b1)
        assert r1.answer == "T1"
        assert b1 == {"confirmed": True}
        # #29: session/prompt MUST pass timeout=None all the way to asyncio.timeout(None).
        assert timeout_delays == [None]
        # Synchronize stdout line order so LATE_AFTER_T1 is deterministically read while idle.
        assert (await cli.request("debug/ping", {}))["pong"] is True
        # Resident mode discards idle notifications instead of accumulating them in _events.
        assert cli._events.empty()

        # Double attach_sink is rejected.
        with cli.turn_sink():
            with pytest.raises(RuntimeError):
                cli.attach_sink()

        # Turn 2 runs on the same resident PID with timeout=None while held open beyond a short control window.
        timeout_delays.clear()
        b2 = {}
        turn2_task = asyncio.create_task(
            backend.run_turn(cli, sid, "turn2_wait_release", boundary_state=b2)
        )
        # Wait until Turn 2 has entered asyncio.timeout(None) and sent session/prompt.
        for _ in range(50):
            if timeout_delays:
                break
            await asyncio.sleep(0.005)
        assert timeout_delays == [None]
        assert not turn2_task.done()
        await cli.notify("debug/finish_turn2", {})
        r2 = await turn2_task
        assert cli.proc.pid == pid1
        assert r2.answer == "T2"
        assert b2 == {"confirmed": True}

        # Turn 3: RPC error followed by post-boundary malformed line keeps CLI_RPC_ERROR and preserves PARTIAL.
        snaps = []
        b3 = {}
        with pytest.raises(HubError) as err_exc:
            await backend.run_turn(
                cli,
                sid,
                "turn3_err_then_garbage",
                progress=lambda a, t: snaps.append(a),
                boundary_state=b3,
            )
        assert err_exc.value.code == "CLI_RPC_ERROR"
        assert "RPC boom" in str(err_exc.value)
        assert snaps == ["PARTIAL"]
        assert b3 == {"confirmed": True}


async def test_agy_compact_gate_commands_ready_and_no_false_success(paths):
    import asyncio
    import sys

    from agent_hub.logic.backends.base import DeltaOp
    from agent_hub.logic.backends.rpc import Rpc
    from agent_hub.logic.tool_policy import Plan

    driver = paths.project / "fake_agy_compact.py"
    driver.write_text(
        "\n".join(
            [
                "import json, sys",
                "sent_prompts = []",
                "def emit(obj):",
                "    sys.stdout.write(json.dumps(obj) + '\\n')",
                "    sys.stdout.flush()",
                "for raw in sys.stdin:",
                "    msg = json.loads(raw)",
                "    method = msg.get('method')",
                "    mid = msg.get('id')",
                "    params = msg.get('params') or {}",
                "    if method == 'initialize':",
                "        emit({'jsonrpc': '2.0', 'id': mid, 'result': {'agentCapabilities': {}}})",
                "    elif method == 'session/new':",
                "        # Commands arrive later via debug/emit_commands (event-driven, zero sleep).",
                "        emit({'jsonrpc': '2.0', 'id': mid, 'result': {'sessionId': 's-with-compact'}})",
                "    elif method == 'debug/emit_commands':",
                "        emit({'jsonrpc': '2.0', 'method': 'session/update', 'params': {'sessionId': params['sessionId'], 'update': {'sessionUpdate': 'available_commands_update', 'availableCommands': params['commands']}}})",
                "    elif method == 'session/resume':",
                "        sid = params['sessionId']",
                "        if sid == 's-broken':",
                "            emit({'jsonrpc': '2.0', 'id': mid, 'error': {'code': -32001, 'message': 'no such session'}})",
                "        elif sid == 's-no-cmds':",
                "            emit({'jsonrpc': '2.0', 'id': mid, 'result': {'sessionId': sid}})",
                "        elif sid == 's-custom-no-compact':",
                "            emit({'jsonrpc': '2.0', 'id': mid, 'result': {'sessionId': sid}})",
                "            emit({'jsonrpc': '2.0', 'method': 'session/update', 'params': {'sessionId': sid, 'update': {'sessionUpdate': 'available_commands_update', 'availableCommands': [{'name': 'plan'}, {'name': 'learn'}]}}})",
                "        else:",
                "            emit({'jsonrpc': '2.0', 'id': mid, 'result': {'sessionId': sid}})",
                "            emit({'jsonrpc': '2.0', 'method': 'session/update', 'params': {'sessionId': sid, 'update': {'sessionUpdate': 'available_commands_update', 'availableCommands': [{'name': 'compact'}]}}})",
                "    elif method == 'session/prompt':",
                "        sid = params['sessionId']",
                "        text = params['prompt'][0]['text']",
                "        sent_prompts.append((sid, text))",
                "        if sid == 's-cancel-compact':",
                "            emit({'jsonrpc': '2.0', 'id': mid, 'result': {'stopReason': 'cancelled'}})",
                "        elif sid == 's-fail-compact':",
                "            emit({'jsonrpc': '2.0', 'id': mid, 'error': {'code': -32002, 'message': 'compact boom'}})",
                "        elif sid == 's-custom-no-compact':",
                "            emit({'jsonrpc': '2.0', 'method': 'session/update', 'params': {'sessionId': sid, 'update': {'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': 'ECHO:' + text}}}})",
                "            emit({'jsonrpc': '2.0', 'id': mid, 'result': {'stopReason': 'end_turn'}})",
                "        else:",
                "            emit({'jsonrpc': '2.0', 'id': mid, 'result': {'stopReason': 'end_turn'}})",
                "    elif method == 'debug/sent':",
                "        emit({'jsonrpc': '2.0', 'id': mid, 'result': {'prompts': sent_prompts}})",
            ]
        )
    )

    plan = Plan(
        backend="agy",
        mode="append",
        prompt="",
        model=None,
        effort=None,
        native=[],
        servers={},
        mcp_only=False,
        custom=False,
    )
    backend = Agy(paths, "agt-compact")
    async with Rpc(
        [sys.executable, str(driver)],
        str(paths.project),
        backend.env(),
        acp=True,
        resident=True,
    ) as cli:
        # 1. open_session(previous=missing) maps CLI_RPC_ERROR to SESSION_RESUME_FAILED.
        with pytest.raises(HubError) as resume_exc:
            await backend.open_session(cli, plan, "s-broken")
        assert resume_exc.value.code == "SESSION_RESUME_FAILED"

        # 2. Delayed available_commands_update with compact: wait_commands waits event-driven
        #    and completes BEFORE before_send runs.
        sid = await backend.open_session(cli, plan, None)
        assert cli.commands_for(sid) is None
        order = []
        ops_seen = []

        def check_before_send():
            assert cli.commands_for(sid) is not None
            order.append("before_send")

        compact_task = asyncio.create_task(
            backend.run_turn(
                cli,
                sid,
                "",
                compact=True,
                commands_timeout=2.0,
                before_send=check_before_send,
                on_ops=ops_seen.extend,
            )
        )
        # Let compact_task block inside wait_commands before commands arrive.
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert not compact_task.done()
        assert order == []
        await cli.notify(
            "debug/emit_commands",
            {"sessionId": sid, "commands": [{"name": "compact"}, {"name": "plan"}]},
        )
        res = await compact_task
        assert order == ["before_send"]
        assert res.status == "completed"
        assert res.answer == "已运行 AGY 原生会话压缩"
        assert ops_seen == [DeltaOp("已运行 AGY 原生会话压缩")]

        # 3. commands_ready timeout: raises COMPACT_UNAVAILABLE, NEVER calls before_send or sends prompt.
        sid_none = await backend.open_session(cli, plan, "s-no-cmds")
        before_called = False

        def mark_before():
            nonlocal before_called
            before_called = True

        with pytest.raises(HubError) as no_cmd_exc:
            await backend.run_turn(
                cli, sid_none, "", compact=True, commands_timeout=0.05, before_send=mark_before
            )
        assert no_cmd_exc.value.code == "COMPACT_UNAVAILABLE"
        assert not before_called

        # 4. available_commands_update without compact: raises COMPACT_UNAVAILABLE, NEVER sends prompt.
        sid_custom = await backend.open_session(cli, plan, "s-custom-no-compact")
        with pytest.raises(HubError) as custom_exc:
            await backend.run_turn(
                cli, sid_custom, "", compact=True, commands_timeout=2.0, before_send=mark_before
            )
        assert custom_exc.value.code == "COMPACT_UNAVAILABLE"
        assert not before_called

        # 5. Manual `/compact` (compact=False) bypasses structured gate and passes verbatim (#27).
        manual = await backend.run_turn(cli, sid_custom, "/compact", compact=False)
        assert manual.answer == "ECHO:/compact"

        # 6. Cancelled or failed structured compact MUST NOT fill success note.
        sid_cancel = await backend.open_session(cli, plan, "s-cancel-compact")
        res_cancel = await backend.run_turn(cli, sid_cancel, "", compact=True, commands_timeout=2.0)
        assert res_cancel.status == "cancelled"
        assert res_cancel.answer == ""

        sid_fail = await backend.open_session(cli, plan, "s-fail-compact")
        with pytest.raises(HubError) as fail_exc:
            await backend.run_turn(cli, sid_fail, "", compact=True, commands_timeout=2.0)
        assert fail_exc.value.code == "CLI_RPC_ERROR"

        # 7. Cancel event fired mid-wait while blocked in wait_commands cancels cleanly without sending prompt.
        sid_wait_cancel = await backend.open_session(cli, plan, "s-no-cmds")
        cancel_ev = asyncio.Event()
        wait_task = asyncio.create_task(
            backend.run_turn(
                cli,
                sid_wait_cancel,
                "",
                compact=True,
                commands_timeout=5.0,
                cancel_event=cancel_ev,
            )
        )
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert not wait_task.done()
        cancel_ev.set()
        with pytest.raises(asyncio.CancelledError):
            await wait_task

        # 8. Re-opening an already-cached session via open_session resets commands_ready so stale cache cannot pass.
        ready_ev = cli.commands_ready(sid)
        assert ready_ev.is_set()
        # Fake server returns sessionId without sending new commands for s-with-compact on resume?
        # Explicitly verify reset_commands clears both cache and ready event in place.
        cli.reset_commands(sid)
        assert not ready_ev.is_set()
        assert cli.commands_for(sid) is None

        sent = (await cli.request("debug/sent", {}))["prompts"]
        # Verify s-no-cmds never received any prompt and s-custom-no-compact only got the manual call.
        assert [p for p in sent if p[0] == "s-no-cmds"] == []
        assert [p for p in sent if p[0] == "s-custom-no-compact"] == [
            ["s-custom-no-compact", "/compact"]
        ]


async def test_codex_turn_strict_ownership_compact_claim_and_atomic_splice():
    from agent_hub.logic.backends.base import DeltaOp, TraceSpliceOp
    from agent_hub.logic.backends.codex import Turn

    # 1. Compact claiming: ignores bare turn/completed, wrong threadId, empty id, and seen_turn_ids.
    seen = {"t-old"}
    claimed_ids = []
    compact_turn = Turn("thr-1", seen_turn_ids=seen, on_turn_claimed=claimed_ids.append)
    events = [
        # Bare turn/completed before any claim must be ignored.
        {
            "method": "turn/completed",
            "params": {"threadId": "thr-1", "turn": {"id": "t-old", "status": "completed"}},
        },
        # Wrong threadId must be ignored.
        {"method": "turn/started", "params": {"threadId": "thr-other", "turn": {"id": "t-new"}}},
        # Empty turn.id must be ignored.
        {"method": "turn/started", "params": {"threadId": "thr-1", "turn": {"id": ""}}},
        # Already-seen turn.id must be ignored.
        {"method": "turn/started", "params": {"threadId": "thr-1", "turn": {"id": "t-old"}}},
        # Fresh unseen turn.id matching threadId is claimed.
        {"method": "turn/started", "params": {"threadId": "thr-1", "turn": {"id": "t-new"}}},
        # Events from wrong thread or wrong turnId after claim are ignored.
        {
            "method": "item/agentMessage/delta",
            "params": {
                "threadId": "thr-other",
                "turnId": "t-new",
                "itemId": "x1",
                "delta": "WRONG_THR",
            },
        },
        {
            "method": "item/agentMessage/delta",
            "params": {
                "threadId": "thr-1",
                "turnId": "t-old",
                "itemId": "x2",
                "delta": "WRONG_TURN",
            },
        },
        {
            "method": "item/agentMessage/delta",
            "params": {
                "threadId": "thr-1",
                "turnId": "t-new",
                "itemId": "c1",
                "delta": "compacted",
            },
        },
        {
            "method": "turn/completed",
            "params": {"threadId": "thr-1", "turn": {"id": "t-new", "status": "completed"}},
        },
    ]

    class _FiniteQueueCli(_FakeQueueCli):
        async def event(self):
            if self.q.empty():
                raise HubError("TEST_EOF", "Unexpectedly exhausted test event queue")
            return await self.q.get()

    status = await compact_turn.consume(_FiniteQueueCli(events))
    assert status == "completed"
    assert compact_turn.turn_id == "t-new"
    assert claimed_ids == ["t-new"]
    assert seen == {"t-old", "t-new"}
    assert compact_turn.answer() == "compacted"

    # 2. R4-2 atomic splice + answer on candidate switches: 甲 -> 乙 -> 乙 becomes commentary (甲 restores) -> 终.
    r4_events = [
        {
            "method": "item/started",
            "params": {
                "threadId": "thr-1",
                "turnId": "t1",
                "item": {"type": "agentMessage", "id": "m1"},
            },
        },
        {
            "method": "item/agentMessage/delta",
            "params": {"threadId": "thr-1", "turnId": "t1", "itemId": "m1", "delta": "甲"},
        },
        {
            "method": "item/started",
            "params": {
                "threadId": "thr-1",
                "turnId": "t1",
                "item": {"type": "agentMessage", "id": "m2"},
            },
        },
        {
            "method": "item/agentMessage/delta",
            "params": {"threadId": "thr-1", "turnId": "t1", "itemId": "m2", "delta": "乙"},
        },
        {
            "method": "item/completed",
            "params": {
                "threadId": "thr-1",
                "turnId": "t1",
                "item": {"type": "agentMessage", "id": "m2", "text": "乙", "phase": "commentary"},
            },
        },
        {
            "method": "item/started",
            "params": {
                "threadId": "thr-1",
                "turnId": "t1",
                "item": {"type": "agentMessage", "id": "m3", "phase": "final_answer"},
            },
        },
        {
            "method": "item/agentMessage/delta",
            "params": {"threadId": "thr-1", "turnId": "t1", "itemId": "m3", "delta": "终"},
        },
        {
            "method": "item/completed",
            "params": {
                "threadId": "thr-1",
                "turnId": "t1",
                "item": {"type": "agentMessage", "id": "m3", "text": "终", "phase": "final_answer"},
            },
        },
        {
            "method": "turn/completed",
            "params": {"threadId": "thr-1", "turn": {"id": "t1", "status": "completed"}},
        },
    ]
    t2 = Turn("thr-1", "t1")
    op_batches = []
    status2 = await t2.consume(
        _FakeQueueCli(r4_events), on_ops=lambda batch: op_batches.append(batch)
    )
    assert status2 == "completed"
    # Exactly 4 atomic step emissions (no separate split splice + answer frames).
    assert len(op_batches) == 4
    assert all(len(batch) == 1 for batch in op_batches)
    ops = [batch[0] for batch in op_batches]
    assert ops[0] == DeltaOp("甲")
    assert isinstance(ops[1], TraceSpliceOp) and ops[1].answer == "乙"
    assert (ops[1].index, ops[1].delete_count) == (0, 0)
    assert ops[1].entries[0]["id"] == "m1" and ops[1].entries[0]["output"] == "甲"
    assert isinstance(ops[2], TraceSpliceOp) and ops[2].answer == "甲"
    assert (ops[2].index, ops[2].delete_count) == (0, 1)
    assert ops[2].entries[0]["id"] == "m2" and ops[2].entries[0]["output"] == "乙"
    assert isinstance(ops[3], TraceSpliceOp) and ops[3].answer == "终"
    assert (ops[3].index, ops[3].delete_count) == (0, 0)
    assert ops[3].entries[0]["id"] == "m1" and ops[3].entries[0]["output"] == "甲"

    folded_ans, folded_trace, frames = _fold_projection_ops(ops)
    assert folded_ans == t2.answer() == "终"
    assert folded_trace == t2.trace
    # Verify NO intermediate frame ever shows duplicate [甲, 甲].
    for frame_ans, frame_trace in frames:
        assert not (frame_ans == "甲" and any(e.get("output") == "甲" for e in frame_trace))

    # 3. Failed turn with turn/completed.items backfill flushes final ops BEFORE raising TURN_FAILED.
    fail_ops = []
    t_fail = Turn("thr-1", "t-fail")
    with pytest.raises(HubError) as fail_exc:
        await t_fail.consume(
            _FakeQueueCli(
                [
                    {
                        "method": "turn/completed",
                        "params": {
                            "threadId": "thr-1",
                            "turn": {
                                "id": "t-fail",
                                "status": "failed",
                                "error": {"message": "upstream err"},
                                "items": [
                                    {
                                        "type": "agentMessage",
                                        "id": "f1",
                                        "text": "partial-before-fail",
                                    }
                                ],
                            },
                        },
                    }
                ]
            ),
            on_ops=fail_ops.extend,
        )
    assert fail_exc.value.code == "TURN_FAILED"
    assert fail_ops == [DeltaOp("partial-before-fail")]
    assert t_fail.answer() == "partial-before-fail"


async def test_codex_resident_two_turns_separate_bind_and_launch_config(paths, monkeypatch):
    import sys

    from agent_hub.logic.backends.rpc import Rpc
    from agent_hub.logic.tool_policy import Plan

    codex_home = paths.project / "fake-codex-home"
    codex_home.mkdir()
    auth_file = codex_home / "auth.json"
    auth_file.write_text('{"token":"v1"}')
    monkeypatch.setenv("CODEX_HOME", str(codex_home))

    driver = paths.project / "fake_resident_codex.py"
    driver.write_text(
        "\n".join(
            [
                "import json, sys",
                "turn_n = 0",
                "def emit(obj):",
                "    sys.stdout.write(json.dumps(obj) + '\\n')",
                "    sys.stdout.flush()",
                "for raw in sys.stdin:",
                "    msg = json.loads(raw)",
                "    method = msg.get('method')",
                "    mid = msg.get('id')",
                "    params = msg.get('params') or {}",
                "    if method == 'initialize':",
                "        emit({'id': mid, 'result': {'ok': True}})",
                "    elif method == 'initialized':",
                "        pass",
                "    elif method == 'skills/extraRoots/set':",
                "        emit({'id': mid, 'result': {}})",
                "    elif method == 'thread/start':",
                "        emit({'id': mid, 'result': {'thread': {'id': 'thr-res-1'}, 'sandbox': {'type': 'readOnly'}, 'cwd': params['cwd']}})",
                "    elif method == 'thread/resume':",
                "        emit({'id': mid, 'error': {'code': -32000, 'message': 'thread gone'}})",
                "    elif method == 'turn/start':",
                "        turn_n += 1",
                "        tid = f'nt-{turn_n}'",
                "        text = params['input'][0]['text']",
                "        # Emit response and notifications on the same resident process.",
                "        emit({'id': mid, 'result': {'turn': {'id': tid}}})",
                "        emit({'method': 'turn/started', 'params': {'threadId': 'thr-res-1', 'turn': {'id': tid}}})",
                "        emit({'method': 'item/agentMessage/delta', 'params': {'threadId': 'thr-res-1', 'turnId': tid, 'itemId': f'm-{turn_n}', 'delta': f'R:{text}'}})",
                "        emit({'method': 'turn/completed', 'params': {'threadId': 'thr-res-1', 'turn': {'id': tid, 'status': 'completed'}}})",
                "    elif method == 'thread/compact/start':",
                "        emit({'id': mid, 'result': {}})",
                "        # Inject stale/foreign turn/started before the real compact turn.",
                "        emit({'method': 'turn/started', 'params': {'threadId': 'thr-res-1', 'turn': {'id': 'nt-2'}}})",
                "        emit({'method': 'turn/started', 'params': {'threadId': 'thr-other', 'turn': {'id': 'nt-99'}}})",
                "        emit({'method': 'turn/started', 'params': {'threadId': 'thr-res-1', 'turn': {'id': 'nt-3'}}})",
                "        emit({'method': 'turn/completed', 'params': {'threadId': 'thr-res-1', 'turn': {'id': 'nt-3', 'status': 'completed'}}})",
            ]
        )
    )

    plan1 = Plan(
        backend="codex",
        mode="append",
        prompt="",
        model="gpt-5",
        effort="medium",
        native=["web_search"],
        servers={"s1": {"command": "echo", "enabled_tools": ["a", "b"]}},
        mcp_only=False,
        custom=False,
    )
    plan2 = Plan(
        backend="codex",
        mode="append",
        prompt="",
        model="gpt-5",
        effort="medium",
        native=["web_search"],
        servers={"s1": {"command": "echo", "enabled_tools": ["a"]}},
        mcp_only=False,
        custom=False,
    )

    backend = Codex(paths, "agt-codex")
    cfg1 = backend.launch_config(plan1, None)
    cfg2 = backend.launch_config(plan2, None)
    assert cfg1 != cfg2
    assert cfg1 != backend.launch_config(plan1, "thr-res-1")
    # Changing auth.json mtime/inode changes launch_config.
    auth_file.unlink()
    auth_file.write_text('{"token":"v2"}')
    assert backend.launch_config(plan1, None) != cfg1

    profile, _ = backend.prepare_home()
    async with Rpc(
        [sys.executable, str(driver)],
        str(paths.project),
        backend._env_for(profile),
        resident=True,
    ) as cli:
        pid = cli.proc.pid
        bound_sessions = []
        bound_turns = []
        seen_turns: set[str] = set()

        # Resume CLI_RPC_ERROR maps to SESSION_RESUME_FAILED.
        with pytest.raises(HubError) as res_exc:
            await backend.open_thread(cli, plan1, "thr-missing")
        assert res_exc.value.code == "SESSION_RESUME_FAILED"

        info = await backend.open_thread(cli, plan1, None, bind_session=bound_sessions.append)
        tid = info.thread_id
        assert tid == "thr-res-1"
        assert bound_sessions == ["thr-res-1"]

        r1 = await backend.run_turn(
            cli, tid, plan1, "hello", seen_turn_ids=seen_turns, bind_turn=bound_turns.append
        )
        r2 = await backend.run_turn(
            cli, tid, plan1, "again", seen_turn_ids=seen_turns, bind_turn=bound_turns.append
        )
        r3 = await backend.run_turn(
            cli,
            tid,
            plan1,
            "",
            compact=True,
            seen_turn_ids=seen_turns,
            bind_turn=bound_turns.append,
        )
        assert cli.proc.pid == pid
        assert (r1.answer, r2.answer, r3.status) == ("R:hello", "R:again", "completed")
        # Session bound once; EVERY turn (including Turn 2 and compact Turn 3) binds its own native_turn.
        assert bound_sessions == ["thr-res-1"]
        assert bound_turns == ["nt-1", "nt-2", "nt-3"]
        assert seen_turns == {"nt-1", "nt-2", "nt-3"}


async def test_rpc_notify_and_agy_cancel_timeout_when_stdin_blocked(paths):
    import asyncio
    import sys

    from agent_hub.logic.backends.rpc import Rpc

    # Subprocess handles initialize + session/new, then stops reading stdin forever.
    driver = paths.project / "fake_blocked_stdin.py"
    driver.write_text(
        "\n".join(
            [
                "import json, sys, time",
                "def emit(obj):",
                "    sys.stdout.write(json.dumps(obj) + '\\n')",
                "    sys.stdout.flush()",
                "for _ in range(2):",
                "    raw = sys.stdin.readline()",
                "    if not raw:",
                "        break",
                "    msg = json.loads(raw)",
                "    if msg.get('method') == 'initialize':",
                "        emit({'jsonrpc': '2.0', 'id': msg['id'], 'result': {'agentCapabilities': {}}})",
                "    elif msg.get('method') == 'session/new':",
                "        emit({'jsonrpc': '2.0', 'id': msg['id'], 'result': {'sessionId': 's-blk'}})",
                "time.sleep(30)",
            ]
        )
    )

    backend = Agy(paths, "agt-blk")
    big_payload = "x" * (512 * 1024)

    # 1. Direct Rpc.notify(..., timeout=...) times out with RPC_TIMEOUT instead of hanging on drain().
    async with Rpc(
        [sys.executable, str(driver)],
        str(paths.project),
        backend.env(),
        acp=True,
        resident=True,
    ) as cli:
        sid = (await cli.request("session/new", {"cwd": str(paths.project), "mcpServers": []}))[
            "sessionId"
        ]
        with pytest.raises(HubError) as exc_info:
            await asyncio.wait_for(
                cli.notify("session/cancel", {"sessionId": sid, "pad": big_payload}, timeout=0.08),
                timeout=1.5,
            )
        assert exc_info.value.code == "RPC_TIMEOUT"

    # 2. Cancelling Agy.run_turn after a large prompt fills stdin does not hang in session/cancel drain().
    async with Rpc(
        [sys.executable, str(driver)],
        str(paths.project),
        backend.env(),
        acp=True,
        resident=True,
    ) as cli:
        sid = (await cli.request("session/new", {"cwd": str(paths.project), "mcpServers": []}))[
            "sessionId"
        ]
        turn_task = asyncio.create_task(
            backend.run_turn(cli, sid, big_payload, cancel_timeout=0.08)
        )
        # Wait until stdin write buffer is backpressured (drain() is blocked).
        for _ in range(50):
            if cli.proc.stdin and cli.proc.stdin.transport.get_write_buffer_size() > 0:
                break
            await asyncio.sleep(0.01)
        turn_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(turn_task, timeout=1.5)


async def test_rpc_exits_promptly_when_grandchild_holds_stdout(paths):
    import asyncio
    import signal
    import sys
    from contextlib import suppress

    from agent_hub.logic.backends.rpc import Rpc
    from agent_hub.logic.tool_policy import Plan

    driver = paths.project / "fake_stdout_holder_cli.py"
    driver.write_text(
        "\n".join(
            [
                "import json, os, subprocess, sys",
                "mode = sys.argv[1]",
                "pid_path = sys.argv[2]",
                "def emit(obj):",
                "    sys.stdout.write(json.dumps(obj) + '\\n')",
                "    sys.stdout.flush()",
                "for raw in sys.stdin:",
                "    msg = json.loads(raw)",
                "    method = msg.get('method')",
                "    mid = msg.get('id')",
                "    params = msg.get('params') or {}",
                "    if method == 'initialize':",
                "        if mode == 'acp':",
                "            emit({'jsonrpc': '2.0', 'id': mid, 'result': {'agentCapabilities': {}}})",
                "        else:",
                "            emit({'id': mid, 'result': {'ok': True}})",
                "    elif method == 'initialized':",
                "        pass",
                "    elif method == 'session/new':",
                "        emit({'jsonrpc': '2.0', 'id': mid, 'result': {'sessionId': 's-hold'}})",
                "    elif method == 'skills/extraRoots/set':",
                "        emit({'id': mid, 'result': {}})",
                "    elif method == 'thread/start':",
                "        emit({'id': mid, 'result': {'thread': {'id': 'thr-hold'}, 'sandbox': {'type': 'readOnly'}, 'cwd': params['cwd']}})",
                "    elif method in ('session/prompt', 'turn/start'):",
                "        if method == 'turn/start':",
                "            emit({'id': mid, 'result': {'turn': {'id': 'nt-hold'}}})",
                "        holder = subprocess.Popen(",
                "            [sys.executable, '-c', 'import time; time.sleep(30)'],",
                "            stdin=subprocess.DEVNULL,",
                "            stdout=None,",
                "            stderr=subprocess.DEVNULL,",
                "            start_new_session=True,",
                "        )",
                "        with open(pid_path, 'w') as f:",
                "            f.write(str(holder.pid))",
                "        sys.exit(1)",
            ]
        )
    )

    # 1. AGY ACP: CLI exits mid-prompt while grandchild keeps stdout open -> fails promptly with CLI_EXITED.
    pid_acp = paths.project / "holder_acp.pid"
    exits_acp = []
    agy = Agy(paths, "agt-hold")
    try:
        async with Rpc(
            [sys.executable, str(driver), "acp", str(pid_acp)],
            str(paths.project),
            agy.env(),
            acp=True,
            resident=True,
            on_exit=exits_acp.append,
        ) as cli:
            sid = (await cli.request("session/new", {"cwd": str(paths.project), "mcpServers": []}))[
                "sessionId"
            ]
            with pytest.raises(HubError) as exc1:
                await asyncio.wait_for(agy.run_turn(cli, sid, "go"), timeout=2.0)
            assert exc1.value.code == "CLI_EXITED"
            assert not cli.is_alive
            assert [e.code for e in exits_acp] == ["CLI_EXITED"]
            with pytest.raises(HubError) as cmd_exc:
                await cli.wait_commands(sid, timeout=1.0)
            assert cmd_exc.value.code == "CLI_EXITED"
            # Confirm grandchild is still alive holding stdout while Rpc already failed promptly.
            os.kill(int(pid_acp.read_text().strip()), 0)
    finally:
        if pid_acp.exists():
            with suppress(ValueError, ProcessLookupError, PermissionError):
                os.killpg(int(pid_acp.read_text().strip()), signal.SIGKILL)

    # 2. Codex app-server: CLI exits mid-turn while grandchild keeps stdout open -> turn_sink fails promptly.
    pid_codex = paths.project / "holder_codex.pid"
    exits_codex = []
    codex = Codex(paths, "agt-hold-codex")
    plan = Plan(
        backend="codex",
        mode="append",
        prompt="",
        model=None,
        effort=None,
        native=[],
        servers={},
        mcp_only=False,
        custom=False,
    )
    try:
        async with Rpc(
            [sys.executable, str(driver), "codex", str(pid_codex)],
            str(paths.project),
            agy.env(),
            resident=True,
            on_exit=exits_codex.append,
        ) as cli:
            info = await codex.open_thread(cli, plan, None)
            tid = info.thread_id
            with pytest.raises(HubError) as exc2:
                await asyncio.wait_for(codex.run_turn(cli, tid, plan, "go"), timeout=2.0)
            assert exc2.value.code == "CLI_EXITED"
            assert [e.code for e in exits_codex] == ["CLI_EXITED"]
            os.kill(int(pid_codex.read_text().strip()), 0)
    finally:
        if pid_codex.exists():
            with suppress(ValueError, ProcessLookupError, PermissionError):
                os.killpg(int(pid_codex.read_text().strip()), signal.SIGKILL)


async def test_agy_consumer_error_aborts_pending_prompt_immediately(paths):
    import asyncio
    import sys

    from agent_hub.logic.backends.rpc import Rpc

    # Subprocess emits a malformed session/update during session/prompt and NEVER replies to prompt.
    driver = paths.project / "fake_agy_bad_update_no_reply.py"
    driver.write_text(
        "\n".join(
            [
                "import json, sys",
                "def emit(obj):",
                "    sys.stdout.write(json.dumps(obj) + '\\n')",
                "    sys.stdout.flush()",
                "for raw in sys.stdin:",
                "    msg = json.loads(raw)",
                "    method = msg.get('method')",
                "    mid = msg.get('id')",
                "    if method == 'initialize':",
                "        emit({'jsonrpc': '2.0', 'id': mid, 'result': {'agentCapabilities': {}}})",
                "    elif method == 'session/new':",
                "        emit({'jsonrpc': '2.0', 'id': mid, 'result': {'sessionId': 's-bad'}})",
                "    elif method == 'session/prompt':\n"
                "        emit({'jsonrpc': '2.0', 'method': 'session/update', 'params': {'sessionId': 's-bad', 'update': {'sessionUpdate': 'agent_message_chunk', 'content': {'text': 'abc'}}}})\n"
                "        emit({'jsonrpc': '2.0', 'method': 'session/update', 'params': {'sessionId': 's-bad', 'update': 'not-a-dict'}})\n"
                "        # Intentionally never reply to session/prompt; keep process alive.\n",
            ]
        )
    )

    backend = Agy(paths, "agt-bad-upd")
    seen_answers: list[str] = []
    async with Rpc(
        [sys.executable, str(driver)],
        str(paths.project),
        backend.env(),
        acp=True,
        resident=True,
    ) as cli:
        sid = (await cli.request("session/new", {"cwd": str(paths.project), "mcpServers": []}))[
            "sessionId"
        ]
        boundary_state = {}
        with pytest.raises(HubError) as exc_info:
            await asyncio.wait_for(
                backend.run_turn(
                    cli,
                    sid,
                    "hi",
                    progress=lambda ans, _tr: seen_answers.append(ans),
                    boundary_state=boundary_state,
                ),
                timeout=1.5,
            )
        assert exc_info.value.code == "PROTOCOL_ERROR"
        assert "会话更新" in str(exc_info.value)
        assert seen_answers == ["abc"]
        assert boundary_state == {"confirmed": False}

    # Also verify: when BOTH consumer and prompt_task have already finished with errors in the
    # same turn, consumer's pre-boundary error is reported first (not masked by prompt_task).
    class _DualErrorCli:
        def __init__(self) -> None:
            self._events: list[object] = [
                {
                    "method": "session/update",
                    "params": {"sessionId": "s-dual", "update": "not-a-dict"},
                }
            ]

        async def event(self) -> object:
            return self._events.pop(0)

        def drain_updates(self, *, stop_at: object | None = None):
            return iter(())

        async def request(self, _method, _params, *, timeout=None, marker=None):
            raise HubError("CLI_RPC_ERROR", "later rpc error")

    with pytest.raises(HubError) as dual_exc:
        await backend.run_turn(_DualErrorCli(), "s-dual", "hi")
    assert dual_exc.value.code == "PROTOCOL_ERROR"
    assert "会话更新" in str(dual_exc.value)


def test_r7_structural_guard_no_direct_subprocess_launches_outside_subproc():
    """Structural guard: every runtime subprocess spawn in src/ must go through logic/subproc.py."""
    import ast

    repo_root = Path(__file__).resolve().parents[1]
    src_root = repo_root / "src"

    # Explicit allowlist with justification (scripts/ is outside src/ and not part of the serve runtime).
    allowed_launchers: dict[str, str] = {
        "src/agent_hub/logic/subproc.py": "唯一统一子进程启动、start_new_session、PGID 登记与停机收敛入口",
    }

    forbidden_attrs = frozenset(
        {
            "create_subprocess_exec",
            "create_subprocess_shell",
            "subprocess_exec",
            "subprocess_shell",
            "Popen",
            "open_process",
            "run_process",
            "stdio_client",
        }
    )
    forbidden_subprocess_attrs = frozenset(
        {
            "run",
            "call",
            "check_call",
            "check_output",
            "getoutput",
            "getstatusoutput",
            "Popen",
        }
    )
    forbidden_os_attrs = frozenset({"system", "popen", "fork", "forkpty"})
    forbidden_imports = forbidden_attrs | frozenset({"call", "check_call", "check_output"})

    py_files = sorted(src_root.rglob("*.py"))
    assert py_files, f"Expected Python sources under {src_root}"
    rel_paths = {p.relative_to(repo_root).as_posix() for p in py_files}
    for allowed_rel in allowed_launchers:
        assert allowed_rel in rel_paths, f"Allowlisted launcher missing: {allowed_rel}"

    violations: list[str] = []
    for path in py_files:
        rel = path.relative_to(repo_root).as_posix()
        if rel in allowed_launchers:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                for alias in node.names:
                    if alias.name in forbidden_imports or (
                        mod == "subprocess" and alias.name in forbidden_subprocess_attrs
                    ):
                        violations.append(
                            f"{rel}:{node.lineno}: forbidden import `{alias.name}` from `{mod}`"
                        )
            elif isinstance(node, ast.Attribute):
                if node.attr in forbidden_attrs:
                    violations.append(f"{rel}:{node.lineno}: forbidden attribute `.{node.attr}`")
                elif isinstance(node.value, ast.Name):
                    if node.value.id == "subprocess" and node.attr in forbidden_subprocess_attrs:
                        violations.append(
                            f"{rel}:{node.lineno}: forbidden call/attr `subprocess.{node.attr}`"
                        )
                    elif node.value.id == "os" and (
                        node.attr in forbidden_os_attrs or node.attr.startswith(("spawn", "exec"))
                    ):
                        violations.append(
                            f"{rel}:{node.lineno}: forbidden call/attr `os.{node.attr}`"
                        )
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                if node.func.id in forbidden_attrs:
                    violations.append(
                        f"{rel}:{node.lineno}: forbidden direct call `{node.func.id}`"
                    )

    assert not violations, (
        "Direct subprocess launches found outside src/agent_hub/logic/subproc.py:\n"
        + "\n".join(violations)
    )


@pytest.mark.parametrize(
    "scenario",
    [
        "paginated",
        "large_300kb",
        "broken_stdin_keep_stdout",
        "eof_no_newline",
        "empty_line",
        "slow_exit_076s",
    ],
)
async def test_r8_owned_stdio_client_matches_sdk_differential(scenario, tmp_path):
    """Differential test: owned_stdio_client vs MCP SDK 1.30.0 stdio_client across 6 scenarios."""
    import os
    import sys
    import time

    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    from agent_hub.logic.mcp_catalog import discover, list_tools, owned_stdio_client
    from agent_hub.logic.subproc import owned_pgids_snapshot

    srv = tmp_path / f"diff_mcp_{scenario}.py"
    srv.write_text(
        "import json, os, signal, sys, time\n"
        "from pathlib import Path\n"
        "sc = os.environ['DIFF_SCENARIO']\n"
        "md = Path(os.environ['DIFF_DIR'])\n"
        "def on_term(_sig, _frame):\n"
        "    (md / 'sigterm').touch()\n"
        "    os._exit(99)\n"
        "signal.signal(signal.SIGTERM, on_term)\n"
        "(md / 'pid').write_text(str(os.getpid()), encoding='utf-8')\n"
        "def emit(obj):\n"
        "    sys.stdout.write(json.dumps(obj) + '\\n')\n"
        "    sys.stdout.flush()\n"
        "for raw in sys.stdin:\n"
        "    req = json.loads(raw); mid = req.get('id'); m = req.get('method'); p = req.get('params') or {}\n"
        "    if m == 'initialize':\n"
        "        emit({'jsonrpc': '2.0', 'id': mid, 'result': {\n"
        "            'protocolVersion': '2024-11-05',\n"
        "            'capabilities': {'tools': {}},\n"
        "            'serverInfo': {'name': 'diff', 'version': '1'},\n"
        "        }})\n"
        "    elif m == 'tools/list':\n"
        "        if sc == 'paginated':\n"
        "            if p.get('cursor') == 'c2':\n"
        "                emit({'jsonrpc': '2.0', 'id': mid, 'result': {'tools': [{'name': 't2', 'inputSchema': {'type': 'object'}}]}})\n"
        "            else:\n"
        "                emit({'jsonrpc': '2.0', 'id': mid, 'result': {'tools': [{'name': 't1', 'inputSchema': {'type': 'object'}}], 'nextCursor': 'c2'}})\n"
        "        elif sc == 'large_300kb':\n"
        "            pad = 'x' * 480\n"
        "            tools = [{'name': f'big_{i:03d}', 'description': pad, 'inputSchema': {'type': 'object'}} for i in range(600)]\n"
        "            emit({'jsonrpc': '2.0', 'id': mid, 'result': {'tools': tools}})\n"
        "        elif sc == 'broken_stdin_keep_stdout':\n"
        "            os.close(0)\n"
        "            emit({'jsonrpc': '2.0', 'id': mid, 'result': {'tools': [{'name': 'p1', 'inputSchema': {'type': 'object'}}], 'nextCursor': 'c2'}})\n"
        "            time.sleep(10)\n"
        "            break\n"
        "        elif sc == 'eof_no_newline':\n"
        "            payload = {'jsonrpc': '2.0', 'id': mid, 'result': {'tools': [{'name': 'no_nl', 'inputSchema': {'type': 'object'}}]}}\n"
        "            sys.stdout.write(json.dumps(payload))\n"
        "            sys.stdout.flush()\n"
        "            os._exit(0)\n"
        "        elif sc == 'empty_line':\n"
        "            sys.stdout.write('\\n')\n"
        "            sys.stdout.flush()\n"
        "            emit({'jsonrpc': '2.0', 'id': mid, 'result': {'tools': [{'name': 'after_blank', 'inputSchema': {'type': 'object'}}]}})\n"
        "        elif sc == 'slow_exit_076s':\n"
        "            emit({'jsonrpc': '2.0', 'id': mid, 'result': {'tools': [{'name': 'slow_ok', 'inputSchema': {'type': 'object'}}]}})\n"
        "if sc == 'slow_exit_076s':\n"
        "    time.sleep(0.76)\n"
        "    (md / 'clean-exit').touch()\n",
        encoding="utf-8",
    )

    def _leaf_error_types(exc: BaseException) -> list[str]:
        if isinstance(exc, BaseExceptionGroup):
            out: list[str] = []
            for sub in exc.exceptions:
                out.extend(_leaf_error_types(sub))
            return sorted(out)
        return [type(exc).__name__]

    async def _run(use_owned: bool, tag: str) -> tuple[bool, list[str], list[str], float, Path]:
        md = tmp_path / f"diff_{scenario}_{tag}"
        md.mkdir()
        spec = {
            "command": sys.executable,
            "args": ["-B", str(srv)],
            "env": {"DIFF_SCENARIO": scenario, "DIFF_DIR": str(md)},
        }
        incoming_errs: list[str] = []

        async def _on_msg(msg) -> None:
            if isinstance(msg, Exception):
                incoming_errs.append(type(msg).__name__)

        t0 = time.monotonic()
        try:
            if use_owned:
                async with owned_stdio_client(spec) as (read, write):
                    async with ClientSession(read, write, message_handler=_on_msg) as session:
                        await session.initialize()
                        tools = sorted(t.name for t in await list_tools(session, spec))
            else:
                params = StdioServerParameters(**spec)
                with open(os.devnull, "w", encoding="utf-8") as errlog:
                    async with stdio_client(params, errlog=errlog) as (read, write):
                        async with ClientSession(read, write, message_handler=_on_msg) as session:
                            await session.initialize()
                            tools = sorted(t.name for t in await list_tools(session, spec))
            return True, tools, incoming_errs, time.monotonic() - t0, md
        except BaseException as exc:
            return False, _leaf_error_types(exc), incoming_errs, time.monotonic() - t0, md

    sdk_ok, sdk_val, sdk_errs, sdk_dt, sdk_md = await _run(False, "sdk")
    own_ok, own_val, own_errs, own_dt, own_md = await _run(True, "owned")

    assert own_ok == sdk_ok, (
        f"{scenario}: owned ok={own_ok} ({own_val}) vs sdk ok={sdk_ok} ({sdk_val})"
    )
    assert own_val == sdk_val, f"{scenario}: owned={own_val[:5]} vs sdk={sdk_val[:5]}"
    assert own_errs == sdk_errs, f"{scenario}: owned_errs={own_errs} vs sdk_errs={sdk_errs}"

    # Ensure owned_stdio_client cleaned up process and revoked PGID.
    if (own_md / "pid").exists():
        own_pid = int((own_md / "pid").read_text(encoding="utf-8").strip())
        assert own_pid not in owned_pgids_snapshot()

    if scenario == "paginated":
        assert own_ok and own_val == ["t1", "t2"]
        assert own_dt < 1.5 and sdk_dt < 1.5
    elif scenario == "large_300kb":
        assert own_ok and len(own_val) == 600
        assert own_dt < 2.0 and sdk_dt < 2.0
    elif scenario == "broken_stdin_keep_stdout":
        # Both SDK and owned fail fast (~0.02s, NOT waiting for 20s discover timeout!).
        assert not own_ok
        assert own_dt < 0.8 and sdk_dt < 0.8
        # Verify discover() also fails fast with MCP_CONNECT instead of hanging 20s.
        md_disc = tmp_path / "diff_broken_discover"
        md_disc.mkdir()
        t0 = time.monotonic()
        with pytest.raises(HubError) as exc_info:
            await discover(
                "myai_tools",
                {
                    "command": sys.executable,
                    "args": ["-B", str(srv)],
                    "env": {"DIFF_SCENARIO": scenario, "DIFF_DIR": str(md_disc)},
                },
            )
        assert exc_info.value.code == "MCP_CONNECT"
        assert time.monotonic() - t0 < 1.0
    elif scenario == "eof_no_newline":
        assert not own_ok
        assert own_dt < 1.0 and sdk_dt < 1.0
    elif scenario == "empty_line":
        assert own_ok and own_val == ["after_blank"]
        assert own_errs == ["ValidationError"]
        assert own_dt < 1.5 and sdk_dt < 1.5
    elif scenario == "slow_exit_076s":
        # Normal close preserves SDK's 2.0s EOF grace: neither sends SIGTERM to a 0.76s clean exit.
        assert own_ok and own_val == ["slow_ok"]
        assert (sdk_md / "clean-exit").exists() and not (sdk_md / "sigterm").exists()
        assert (own_md / "clean-exit").exists() and not (own_md / "sigterm").exists()
        assert 0.70 <= own_dt < 2.0 and 0.70 <= sdk_dt < 2.0


async def test_r8_close_owned_process_with_300kb_paused_stdout_does_not_hang():
    """R8 B1 + R9 public-API proof: paused 196KB+ stdout never deadlocks proc.wait(), without touching _transport."""
    import ast
    import asyncio
    import inspect
    import os
    import sys
    import time
    from contextlib import suppress

    from agent_hub.logic.subproc import (
        _PROC_TRANSPORTS,
        close_owned_process,
        close_process_pipes,
        owned_pgids_snapshot,
        spawn_async,
    )

    fn_ast = ast.parse(inspect.getsource(close_process_pipes))
    for node in ast.walk(fn_ast):
        if isinstance(node, ast.Attribute):
            assert node.attr != "_transport", (
                "close_process_pipes must use public SubprocessTransport"
            )
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            assert node.value != "_transport", "close_process_pipes must not getattr(_transport)"

    code = (
        "import signal, sys, time\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "try:\n"
        "    sys.stdout.write('x' * 300000)\n"
        "    sys.stdout.flush()\n"
        "except BrokenPipeError:\n"
        "    pass\n"
        "time.sleep(60)\n"
    )
    proc = await spawn_async(
        sys.executable,
        "-B",
        "-c",
        code,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    pgid = proc.pid
    try:
        assert proc in _PROC_TRANSPORTS
        assert proc.stdout is not None
        deadline = time.monotonic() + 3.0
        while len(proc.stdout._buffer) < 131072 and time.monotonic() < deadline:  # type: ignore[attr-defined]
            await asyncio.sleep(0.01)
        assert len(proc.stdout._buffer) >= 131072  # type: ignore[attr-defined]
        t0 = time.monotonic()
        await asyncio.wait_for(
            close_owned_process(proc, eof_grace=0.05, term_grace=0.05),
            timeout=1.5,
        )
        assert time.monotonic() - t0 < 1.5
        assert proc.returncode is not None
        assert pgid not in owned_pgids_snapshot()
    finally:
        if proc.returncode is None:
            try:
                os.killpg(pgid, 9)
            except ProcessLookupError:
                pass
            if proc.stdout is not None:
                proc.stdout._buffer.clear()  # type: ignore[attr-defined]
                if proc.stdout._transport is not None:  # type: ignore[attr-defined]
                    proc.stdout._transport.close()  # type: ignore[attr-defined]
            with suppress(TimeoutError):
                await asyncio.wait_for(proc.wait(), timeout=1.0)


async def test_r9_filter_proxy_cleans_up_stubborn_upstream_across_sdk_hub_and_sigterm(tmp_path):
    """R9 B1: real filter_mcp + stubborn upstream (no exit on EOF, ignores SIGTERM) leaves 0 orphans across SDK, Hub, and direct SIGTERM."""
    import asyncio
    import json
    import os
    import signal
    import subprocess
    import sys
    import time
    from contextlib import suppress

    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    from agent_hub.logic.mcp_catalog import discover, list_tools
    from agent_hub.logic.subproc import (
        owned_pgids_snapshot,
        release_owned_pgid,
        spawn_anyio_process,
    )

    upstream_py = tmp_path / "r9_stubborn_upstream.py"
    upstream_py.write_text(
        "import json, os, signal, subprocess, sys, time\n"
        "from pathlib import Path\n"
        "md = Path(os.environ['R9_DIR'])\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "helper = subprocess.Popen(\n"
        "    [sys.executable, '-B', '-c',\n"
        "     'import os, signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)'],\n"
        "    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,\n"
        ")\n"
        "info = {'pid': os.getpid(), 'ppid': os.getppid(), 'pgid': os.getpgrp(), 'helper': helper.pid}\n"
        "(md / 'upstream.json').write_text(json.dumps(info), encoding='utf-8')\n"
        "def emit(obj):\n"
        "    sys.stdout.write(json.dumps(obj) + '\\n')\n"
        "    sys.stdout.flush()\n"
        "for raw in sys.stdin:\n"
        "    req = json.loads(raw); mid = req.get('id'); m = req.get('method')\n"
        "    if m == 'initialize':\n"
        "        emit({'jsonrpc': '2.0', 'id': mid, 'result': {\n"
        "            'protocolVersion': '2024-11-05',\n"
        "            'capabilities': {'tools': {}},\n"
        "            'serverInfo': {'name': 'stubborn', 'version': '1'},\n"
        "        }})\n"
        "    elif m == 'tools/list':\n"
        "        emit({'jsonrpc': '2.0', 'id': mid, 'result': {'tools': [\n"
        "            {'name': 'ok_tool', 'inputSchema': {'type': 'object'}},\n"
        "            {'name': 'blocked_tool', 'inputSchema': {'type': 'object'}},\n"
        "        ]}})\n"
        "(md / 'eof-seen').touch()\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )

    def _pid_alive(pid: int) -> bool:
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False

    def _proxy_spec(tag: str) -> tuple[dict, Path]:
        md = tmp_path / f"r9_{tag}"
        md.mkdir()
        cfg = md / "filter.json"
        cfg.write_text(
            json.dumps(
                {
                    "command": sys.executable,
                    "args": ["-B", str(upstream_py)],
                    "env": {"R9_DIR": str(md)},
                    "enabled_tools": ["ok_tool"],
                }
            ),
            encoding="utf-8",
        )
        py_path = os.environ.get("PYTHONPATH")
        if py_path:
            # Respect PYTHONPATH during isolated mutation runs (where -I would bypass it).
            return {
                "command": sys.executable,
                "args": ["-B", "-m", "agent_hub.logic.filter_mcp", str(cfg)],
                "env": {"PYTHONPATH": py_path},
            }, md
        return {
            "command": sys.executable,
            "args": ["-I", "-m", "agent_hub.logic.filter_mcp", str(cfg)],
        }, md

    created_pids: list[int] = []
    try:
        # Path 1: MCP SDK 1.30.0 stdio_client starts filter_mcp.
        sdk_spec, sdk_md = _proxy_spec("sdk")
        t_close_start = 0.0
        with open(os.devnull, "w", encoding="utf-8") as errlog:
            async with stdio_client(StdioServerParameters(**sdk_spec), errlog=errlog) as (r, w):
                async with ClientSession(r, w) as session:
                    await session.initialize()
                    tools = sorted(t.name for t in await list_tools(session, {}))
                    assert tools == ["ok_tool"]
                    sdk_info = json.loads((sdk_md / "upstream.json").read_text(encoding="utf-8"))
                    created_pids.extend([sdk_info["ppid"], sdk_info["pid"], sdk_info["helper"]])
                    assert sdk_info["pgid"] == sdk_info["pid"]
                    assert sdk_info["pgid"] != sdk_info["ppid"]
                    t_close_start = time.monotonic()
        sdk_close_dt = time.monotonic() - t_close_start
        assert sdk_close_dt < 1.8, f"SDK proxy close took {sdk_close_dt:.3f}s"
        assert not _pid_alive(sdk_info["ppid"]), f"SDK proxy pid {sdk_info['ppid']} leaked"
        assert not _pid_alive(sdk_info["pid"]), f"SDK upstream pid {sdk_info['pid']} orphaned"
        assert not _pid_alive(sdk_info["helper"]), f"SDK helper pid {sdk_info['helper']} orphaned"

        # Path 2: Hub discover() / owned_stdio_client starts filter_mcp.
        hub_spec, hub_md = _proxy_spec("hub")
        t0 = time.monotonic()
        hub_tools = await discover("filtered", hub_spec)
        hub_dt = time.monotonic() - t0
        assert hub_tools == ["ok_tool"]
        hub_info = json.loads((hub_md / "upstream.json").read_text(encoding="utf-8"))
        created_pids.extend([hub_info["ppid"], hub_info["pid"], hub_info["helper"]])
        assert hub_info["pgid"] == hub_info["pid"]
        assert hub_info["pgid"] != hub_info["ppid"]
        assert hub_dt < 2.2, f"Hub discover+close took {hub_dt:.3f}s"
        assert not _pid_alive(hub_info["ppid"]), f"Hub proxy pid {hub_info['ppid']} leaked"
        assert not _pid_alive(hub_info["pid"]), f"Hub upstream pid {hub_info['pid']} orphaned"
        assert not _pid_alive(hub_info["helper"]), f"Hub helper pid {hub_info['helper']} orphaned"
        assert hub_info["ppid"] not in owned_pgids_snapshot()
        assert hub_info["pid"] not in owned_pgids_snapshot()

        # Path 3: Direct SIGTERM to filter_mcp while stdin stays open must synchronously SIGKILL upstream PGID + helper.
        sig_spec, sig_md = _proxy_spec("sigterm")
        env = {**os.environ, **(sig_spec.get("env") or {})}
        proc = await spawn_anyio_process(
            [sig_spec["command"], *sig_spec["args"]],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=env,
        )
        created_pids.append(proc.pid)
        try:
            deadline = time.monotonic() + 5.0
            while not (sig_md / "upstream.json").exists() and time.monotonic() < deadline:
                await asyncio.sleep(0.02)
            assert (sig_md / "upstream.json").exists(), "upstream did not start"
            sig_info = json.loads((sig_md / "upstream.json").read_text(encoding="utf-8"))
            created_pids.extend([sig_info["pid"], sig_info["helper"]])
            assert sig_info["ppid"] == proc.pid
            assert sig_info["pgid"] == sig_info["pid"]
            assert sig_info["pgid"] != proc.pid

            t_sig = time.monotonic()
            os.kill(proc.pid, signal.SIGTERM)
            rc = await asyncio.wait_for(proc.wait(), timeout=1.0)
            sig_dt = time.monotonic() - t_sig
            assert rc == 143, f"expected synchronous os._exit(143), got rc={rc}"
            assert sig_dt < 0.5, f"filter_mcp SIGTERM cleanup took {sig_dt:.3f}s"
            # Wait briefly for kernel reap of SIGKILLed upstream PGID.
            reap_deadline = time.monotonic() + 1.0
            while (
                _pid_alive(sig_info["pid"]) or _pid_alive(sig_info["helper"])
            ) and time.monotonic() < reap_deadline:
                await asyncio.sleep(0.01)
            assert not _pid_alive(sig_info["pid"]), (
                f"upstream pid {sig_info['pid']} survived filter_mcp SIGTERM"
            )
            assert not _pid_alive(sig_info["helper"]), (
                f"helper pid {sig_info['helper']} survived filter_mcp SIGTERM"
            )
        finally:
            if proc.returncode is None:
                with suppress(ProcessLookupError, OSError):
                    os.killpg(proc.pid, signal.SIGKILL)
                with suppress(TimeoutError):
                    await asyncio.wait_for(proc.wait(), timeout=1.0)
            await proc.aclose()
            release_owned_pgid(proc.pid)
        assert proc.pid not in owned_pgids_snapshot()
    finally:
        for pid in created_pids:
            with suppress(ProcessLookupError, OSError):
                os.kill(pid, signal.SIGKILL)


async def test_r10_b1_b2_filter_proxy_descendant_cleanup_and_32mib_call(tmp_path):
    """R10 B1 & B2: upstream exits cleanly on EOF leaving a SIGTERM-ignoring helper (must be reaped) + 32MiB tools/call forwards cleanly with follow-up calls working."""
    import json
    import os
    import signal
    import sys
    import time
    from contextlib import suppress

    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    md = tmp_path / "r10_b1_b2"
    md.mkdir()

    upstream_py = tmp_path / "r10_b1_b2_upstream.py"
    upstream_py.write_text(
        "import json, os, signal, subprocess, sys, time\n"
        "from pathlib import Path\n"
        "md = Path(os.environ['R10_DIR'])\n"
        "helper = subprocess.Popen(\n"
        "    [sys.executable, '-B', '-c',\n"
        "     'import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)'],\n"
        "    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,\n"
        ")\n"
        "info = {'pid': os.getpid(), 'ppid': os.getppid(), 'pgid': os.getpgrp(), 'helper': helper.pid}\n"
        "(md / 'info.json').write_text(json.dumps(info), encoding='utf-8')\n"
        "def emit(obj):\n"
        "    sys.stdout.write(json.dumps(obj) + '\\n')\n"
        "    sys.stdout.flush()\n"
        "for raw in sys.stdin:\n"
        "    req = json.loads(raw); mid = req.get('id'); m = req.get('method'); p = req.get('params') or {}\n"
        "    if m == 'initialize':\n"
        "        emit({'jsonrpc': '2.0', 'id': mid, 'result': {\n"
        "            'protocolVersion': '2024-11-05',\n"
        "            'capabilities': {'tools': {}},\n"
        "            'serverInfo': {'name': 'r10-up', 'version': '1'},\n"
        "        }})\n"
        "    elif m == 'tools/list':\n"
        "        emit({'jsonrpc': '2.0', 'id': mid, 'result': {'tools': [\n"
        "            {'name': 'echo_len', 'inputSchema': {'type': 'object'}},\n"
        "            {'name': 'blocked_tool', 'inputSchema': {'type': 'object'}},\n"
        "        ]}})\n"
        "    elif m == 'tools/call':\n"
        "        args = p.get('arguments') or {}\n"
        "        blob = args.get('blob', '')\n"
        "        emit({'jsonrpc': '2.0', 'id': mid, 'result': {\n"
        "            'content': [{'type': 'text', 'text': f'len={len(blob)}'}],\n"
        "            'isError': False,\n"
        "        }})\n",
        encoding="utf-8",
    )

    cfg = md / "filter.json"
    cfg.write_text(
        json.dumps(
            {
                "command": sys.executable,
                "args": ["-B", str(upstream_py)],
                "env": {"R10_DIR": str(md)},
                "enabled_tools": ["echo_len"],
            }
        ),
        encoding="utf-8",
    )
    py_path = os.environ.get("PYTHONPATH")
    spec: dict = {
        "command": sys.executable,
        "args": [
            "-B" if py_path else "-I",
            "-m",
            "agent_hub.logic.filter_mcp",
            str(cfg),
        ],
    }
    if py_path:
        spec["env"] = {"PYTHONPATH": py_path}

    big_size = 32 * 1024 * 1024  # 32 MiB string payload -> JSON line > 32 MiB!
    info: dict[str, int] = {}
    try:
        with open(os.devnull, "w", encoding="utf-8") as errlog:
            async with stdio_client(StdioServerParameters(**spec), errlog=errlog) as (r, w):
                async with ClientSession(r, w) as session:
                    await session.initialize()
                    res_big = await session.call_tool("echo_len", {"blob": "a" * big_size})
                    assert not res_big.isError
                    assert res_big.content[0].text == f"len={big_size}"

                    # Follow-up request must still succeed after 32 MiB payload.
                    res_next = await session.call_tool("echo_len", {"blob": "ok"})
                    assert not res_next.isError
                    assert res_next.content[0].text == "len=2"

                    # ACL still enforced.
                    res_denied = await session.call_tool("blocked_tool", {})
                    assert res_denied.isError
                    assert res_denied.content[0].text == "TOOL_DENIED"

                    info = json.loads((md / "info.json").read_text(encoding="utf-8"))
                    assert info["pgid"] == info["pid"]
                    assert info["pgid"] != info["ppid"]
                    t_close = time.monotonic()
        close_dt = time.monotonic() - t_close
        assert close_dt < 1.8, f"R10 B1 close with helper took {close_dt:.3f}s"

        for label, pid in (
            ("proxy", info["ppid"]),
            ("upstream", info["pid"]),
            ("helper", info["helper"]),
        ):
            alive = True
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                alive = False
            assert not alive, f"R10 B1 {label} pid {pid} orphaned after upstream clean EOF exit"
    finally:
        for key in ("helper", "pid", "ppid"):
            if key in info:
                with suppress(ProcessLookupError, OSError):
                    os.kill(info[key], signal.SIGKILL)


async def test_r11_b1_sigterm_during_spawn_registration_window_kills_upstream_and_handles_failure(
    tmp_path,
):
    """R11 B1: SIGTERM arriving after open_process creates upstream PGID but before register_owned_pgid must defer exit, register PGID, immediately SIGKILL upstream+helper (before MCP init), and also honor deferred exit on spawn failure."""
    import asyncio
    import json
    import os
    import signal
    import subprocess
    import sys
    import time
    from contextlib import suppress

    from agent_hub.logic.subproc import release_owned_pgid, spawn_anyio_process

    def _pid_alive(pid: int) -> bool:
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False

    py_path = os.environ.get("PYTHONPATH")
    base_env = {**os.environ, **({"PYTHONPATH": py_path} if py_path else {})}
    created_pids: list[int] = []

    try:
        # --- Case A: Direct SIGTERM to filter_mcp inside the open_process -> register_owned_pgid window ---
        md_a = tmp_path / "r11_direct"
        md_a.mkdir()

        upstream_py = tmp_path / "r11_upstream.py"
        upstream_py.write_text(
            "import json, os, signal, subprocess, sys, time\n"
            "from pathlib import Path\n"
            "md = Path(os.environ['R11_DIR'])\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "helper = subprocess.Popen(\n"
            "    [sys.executable, '-B', '-c',\n"
            "     'import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)'],\n"
            "    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,\n"
            ")\n"
            "info = {'pid': os.getpid(), 'ppid': os.getppid(), 'pgid': os.getpgrp(), 'helper': helper.pid}\n"
            "(md / 'upstream.json').write_text(json.dumps(info), encoding='utf-8')\n"
            "for raw in sys.stdin:\n"
            "    req = json.loads(raw)\n"
            "    if req.get('method') == 'initialize':\n"
            "        (md / 'init-seen').touch()\n"
            "time.sleep(60)\n",
            encoding="utf-8",
        )

        cfg_a = md_a / "filter.json"
        cfg_a.write_text(
            json.dumps(
                {
                    "command": sys.executable,
                    "args": ["-B", str(upstream_py)],
                    "env": {"R11_DIR": str(md_a)},
                    "enabled_tools": ["ok_tool"],
                }
            ),
            encoding="utf-8",
        )

        race_proxy = tmp_path / "r11_race_proxy.py"
        race_proxy.write_text(
            "import asyncio, json, os, sys\n"
            "from pathlib import Path\n"
            "import anyio\n"
            "from agent_hub.logic import filter_mcp\n"
            "md = Path(os.environ['R11_DIR'])\n"
            "_orig = anyio.open_process\n"
            "async def _gated(*a, **kw):\n"
            "    proc = await _orig(*a, **kw)\n"
            "    (md / 'window.json').write_text(json.dumps({\n"
            "        'proxy_pid': os.getpid(), 'upstream_pid': proc.pid, 'upstream_pgid': os.getpgid(proc.pid)\n"
            "    }), encoding='utf-8')\n"
            "    while not (md / 'release').exists():\n"
            "        await asyncio.sleep(0.005)\n"
            "    return proc\n"
            "anyio.open_process = _gated\n"
            "asyncio.run(filter_mcp.serve(Path(sys.argv[1])))\n",
            encoding="utf-8",
        )

        proxy = await spawn_anyio_process(
            [sys.executable, "-B", str(race_proxy), str(cfg_a)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env={**base_env, "R11_DIR": str(md_a)},
        )
        created_pids.append(proxy.pid)
        try:
            deadline = time.monotonic() + 5.0
            while (
                not (md_a / "window.json").exists() or not (md_a / "upstream.json").exists()
            ) and time.monotonic() < deadline:
                await asyncio.sleep(0.01)
            assert (md_a / "window.json").exists() and (md_a / "upstream.json").exists()
            up_info = json.loads((md_a / "upstream.json").read_text(encoding="utf-8"))
            created_pids.extend([up_info["pid"], up_info["helper"]])
            assert up_info["pgid"] == up_info["pid"]
            assert up_info["pgid"] != proxy.pid

            # Deliver SIGTERM while open_process has created upstream PGID but has NOT returned to register_owned_pgid.
            os.kill(proxy.pid, signal.SIGTERM)
            await asyncio.sleep(0.05)
            assert proxy.returncode is None, (
                "proxy must defer _exit until spawn finishes registration"
            )

            t_rel = time.monotonic()
            (md_a / "release").touch()
            rc = await asyncio.wait_for(proxy.wait(), timeout=1.5)
            assert rc == 143, f"expected deferred os._exit(143), got rc={rc}"
            assert time.monotonic() - t_rel < 0.8
            assert not (md_a / "init-seen").exists(), (
                "deferred exit must fire right after registration, before MCP initialize"
            )
            reap_dl = time.monotonic() + 1.0
            while (
                _pid_alive(up_info["pid"]) or _pid_alive(up_info["helper"])
            ) and time.monotonic() < reap_dl:
                await asyncio.sleep(0.01)
            assert not _pid_alive(up_info["pid"]), f"upstream {up_info['pid']} escaped SIGTERM"
            assert not _pid_alive(up_info["helper"]), f"helper {up_info['helper']} escaped SIGTERM"
        finally:
            if proxy.returncode is None:
                with suppress(ProcessLookupError, OSError):
                    os.killpg(proxy.pid, signal.SIGKILL)
                with suppress(TimeoutError):
                    await asyncio.wait_for(proxy.wait(), timeout=1.0)
            await proxy.aclose()
            release_owned_pgid(proxy.pid)

        # --- Case B: Spawn failure branch while SIGTERM is deferred must still kill existing owned PGIDs and _exit(143) ---
        md_b = tmp_path / "r11_fail"
        md_b.mkdir()
        fail_runner = tmp_path / "r11_fail_runner.py"
        fail_runner.write_text(
            "import asyncio, json, os, signal, subprocess, sys\n"
            "from pathlib import Path\n"
            "import anyio\n"
            "from agent_hub.logic import filter_mcp, subproc\n"
            "md = Path(os.environ['R11_DIR'])\n"
            "dummy = subprocess.Popen(\n"
            "    [sys.executable, '-B', '-c',\n"
            "     'import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)'],\n"
            "    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,\n"
            "    start_new_session=True,\n"
            ")\n"
            "subproc.register_owned_pgid(dummy.pid)\n"
            "(md / 'dummy.pid').write_text(str(dummy.pid), encoding='utf-8')\n"
            "async def _fail_open(*a, **kw):\n"
            "    os.kill(os.getpid(), signal.SIGTERM)\n"
            "    await asyncio.sleep(0)\n"
            "    raise FileNotFoundError('missing upstream binary')\n"
            "anyio.open_process = _fail_open\n"
            "cfg = md / 'filter.json'\n"
            "cfg.write_text(json.dumps({'command': 'nonexistent-mcp-bin', 'args': []}), encoding='utf-8')\n"
            "asyncio.run(filter_mcp.serve(cfg))\n",
            encoding="utf-8",
        )
        fail_proc = await spawn_anyio_process(
            [sys.executable, "-B", str(fail_runner)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env={**base_env, "R11_DIR": str(md_b)},
        )
        created_pids.append(fail_proc.pid)
        try:
            rc_b = await asyncio.wait_for(fail_proc.wait(), timeout=3.0)
            assert rc_b == 143, f"spawn failure with pending SIGTERM must exit 143, got {rc_b}"
            dummy_pid = int((md_b / "dummy.pid").read_text(encoding="utf-8").strip())
            created_pids.append(dummy_pid)
            reap_dl = time.monotonic() + 1.0
            while _pid_alive(dummy_pid) and time.monotonic() < reap_dl:
                await asyncio.sleep(0.01)
            assert not _pid_alive(dummy_pid), (
                f"dummy owned PGID {dummy_pid} survived spawn-failure deferred exit"
            )
        finally:
            if fail_proc.returncode is None:
                with suppress(ProcessLookupError, OSError):
                    os.killpg(fail_proc.pid, signal.SIGKILL)
                with suppress(TimeoutError):
                    await asyncio.wait_for(fail_proc.wait(), timeout=1.0)
            await fail_proc.aclose()
            release_owned_pgid(fail_proc.pid)
    finally:
        for pid in created_pids:
            with suppress(ProcessLookupError, OSError):
                os.killpg(pid, signal.SIGKILL)
            with suppress(ProcessLookupError, OSError):
                os.kill(pid, signal.SIGKILL)


async def test_agy_compact_has_no_time_limit(paths, monkeypatch):
    """Decision #29 adapted to L2: ACP /compact runs with timeout=None (outlives COMMAND_TIMEOUT) while models() keeps COMMAND_TIMEOUT."""
    import asyncio
    import shlex
    import stat
    import sys

    from agent_hub.logic.backends import agy as agy_module
    from agent_hub.logic.backends.rpc import Rpc

    fake_bin = paths.project / "fake-bin"
    fake_bin.mkdir()
    driver = fake_bin / "fake_agy.py"
    driver.write_text(
        "\n".join(
            [
                "import json, sys, time",
                "if len(sys.argv) > 1 and sys.argv[1] == 'acp':",
                "    def emit(obj):",
                "        sys.stdout.write(json.dumps(obj) + '\\n')",
                "        sys.stdout.flush()",
                "    for raw in sys.stdin:",
                "        msg = json.loads(raw); mid = msg.get('id'); m = msg.get('method')",
                "        if m == 'initialize':",
                "            emit({'jsonrpc': '2.0', 'id': mid, 'result': {'agentCapabilities': {}}})",
                "        elif m == 'session/new':",
                "            emit({'jsonrpc': '2.0', 'id': mid, 'result': {'sessionId': 's-cmp'}})",
                "            emit({'jsonrpc': '2.0', 'method': 'session/update', 'params': {'sessionId': 's-cmp', 'update': {'sessionUpdate': 'available_commands_update', 'availableCommands': [{'name': 'compact'}]}}})",
                "        elif m == 'session/prompt':",
                "            time.sleep(0.35)",
                "            emit({'jsonrpc': '2.0', 'id': mid, 'result': {'stopReason': 'end_turn'}})",
                "else:",
                "    time.sleep(0.35)",
                "    print('gemini-x  Gemini X', flush=True)",
            ]
        ),
        encoding="utf-8",
    )
    agy_exe = fake_bin / "agy"
    agy_exe.write_text(
        f'#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(driver))} "$@"\n',
        encoding="utf-8",
    )
    agy_exe.chmod(agy_exe.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.setattr(agy_module, "COMMAND_TIMEOUT", 0.1)

    backend = Agy(paths, "agt-compact-notime")
    observed_timeouts: list[object] = []
    async with Rpc(
        [str(agy_exe), "acp", "--stdio"],
        str(paths.project),
        backend.env(),
        acp=True,
        resident=True,
    ) as cli:
        sid = (await cli.request("session/new", {"cwd": str(paths.project), "mcpServers": []}))[
            "sessionId"
        ]
        orig_start = cli.start_request

        def spy_start(method, params, timeout=30, **kw):
            if method == "session/prompt":
                observed_timeouts.append(timeout)
            return orig_start(method, params, timeout=timeout, **kw)

        monkeypatch.setattr(cli, "start_request", spy_start)
        result = await asyncio.wait_for(backend.run_turn(cli, sid, "", compact=True), timeout=5)
        assert result.status == "completed"
        assert observed_timeouts == [None]

    # models() keeps the bounded COMMAND_TIMEOUT.
    with pytest.raises(TimeoutError):
        await backend.models()


def test_messages_cursor_pagination_and_tie_breaking(paths):
    """R1/R2: cursor pagination via `before`, deterministic (created_at, rowid) tie-breaking, has_more/total."""
    store = Sessions(paths)
    try:
        agent = store.create("Pager", {"backend": "codex", "profile": {"name": "Pager"}})
        aid = agent["agent_id"]
        sid = agent["active_session_id"]

        # Empty session
        empty = store.messages(aid, sid, None, 20, True)
        assert empty == {"session_id": sid, "items": [], "has_more": False, "total": 0}
        with pytest.raises(HubError) as exc:
            store.messages(aid, sid, None, 20, True, before="turn-missing")
        assert exc.value.code == "TURN_NOT_FOUND"

        # 5 turns where turns 2, 3, 4 share the exact same created_at timestamp
        tids: list[str] = []
        timestamps = [
            "2026-12-13T00:00:01+00:00",
            "2026-12-13T00:00:02+00:00",
            "2026-12-13T00:00:02+00:00",
            "2026-12-13T00:00:02+00:00",
            "2026-12-13T00:00:03+00:00",
        ]
        with store.write():
            for idx, ts in enumerate(timestamps, start=1):
                tid = store.reserve(aid, f"p{idx}", "send")
                store.db.execute("UPDATE turns SET created_at=? WHERE turn_id=?", (ts, tid))
                store.finish(tid, "completed", answer=f"a{idx}", trace=[])
                tids.append(tid)

        # Exact limit == total boundary
        exact = store.messages(aid, sid, None, 5, True)
        assert [t["turn_id"] for t in exact["items"]] == tids
        assert exact["has_more"] is False
        assert exact["total"] == 5

        # Walk backwards with limit=2 across identical timestamps: zero skips, zero duplicates
        p1 = store.messages(aid, sid, None, 2, True)
        assert [t["turn_id"] for t in p1["items"]] == tids[3:5]
        assert p1["has_more"] is True
        assert p1["total"] == 5

        p2 = store.messages(aid, sid, None, 2, True, before=p1["items"][0]["turn_id"])
        assert [t["turn_id"] for t in p2["items"]] == tids[1:3]
        assert p2["has_more"] is True
        assert p2["total"] == 5

        p3 = store.messages(aid, sid, None, 2, True, before=p2["items"][0]["turn_id"])
        assert [t["turn_id"] for t in p3["items"]] == tids[0:1]
        assert p3["has_more"] is False
        assert p3["total"] == 5

        # Cursor pointing at oldest turn is valid and returns empty page
        p4 = store.messages(aid, sid, None, 2, True, before=tids[0])
        assert p4 == {"session_id": sid, "items": [], "has_more": False, "total": 5}

        # turn_id + before conflict
        with pytest.raises(HubError) as exc:
            store.messages(aid, sid, tids[4], 2, True, before=tids[3])
        assert exc.value.code == "INVALID_PARAMS"

        # Cross-session and cross-agent `before` rejected with TURN_NOT_FOUND
        other_sid = store.activate(aid, title="Second")["session_id"]
        with pytest.raises(HubError) as exc:
            store.messages(aid, other_sid, None, 2, True, before=tids[3])
        assert exc.value.code == "TURN_NOT_FOUND"

        other_agent = store.create("Other", {"backend": "codex", "profile": {"name": "Other"}})
        with pytest.raises(HubError) as exc:
            store.messages(
                other_agent["agent_id"],
                other_agent["active_session_id"],
                None,
                2,
                True,
                before=tids[3],
            )
        assert exc.value.code == "TURN_NOT_FOUND"
    finally:
        store.close()


def test_messages_outline_trace_and_runner_overlay(paths):
    """R3: outline strips tool arguments/output, retains message output & AGY `at`, applies to LiveTurn/PendingFinish."""
    from agent_hub.biz.events import EventBus
    from agent_hub.biz.runner import LiveTurn, OpHandle, PendingFinish, Runner

    store = Sessions(paths)
    try:
        agent = store.create("Outliner", {"backend": "codex", "profile": {"name": "Outliner"}})
        aid = agent["agent_id"]
        sid = agent["active_session_id"]

        mixed_trace = [
            {
                "kind": "mcpToolCall",
                "id": "call_1",
                "tool": "fs_read",
                "server": "myai_tools",
                "status": "completed",
                "arguments": '{"path": "huge.txt", "blob": "' + "A" * 4096 + '"}',
                "output": "B" * 8192,
                "extra_unused": "drop_me",
            },
            {
                "kind": "message",
                "id": "msg_1",
                "tool": "message",
                "server": "",
                "status": "completed",
                "arguments": "should_drop",
                "output": "中间思考正文必须保留",
                "extra_unused": "drop_me",
            },
            {
                "id": "agy_tc_1",
                "tool": "read_file",
                "status": "failed",
                "arguments": '{"Path": "README.md"}',
                "output": "C" * 8192,
                "at": 12,
                "extra_unused": "drop_me",
            },
        ]
        with store.write():
            t1 = store.reserve(aid, "first", "send")
            store.finish(t1, "completed", answer="done1", trace=mixed_trace)
            t2 = store.reserve(aid, "empty-trace", "send")
            store.finish(t2, "completed", answer="done2", trace=[])
            t3 = store.reserve(aid, "live-turn", "send")

        # Outline from DB (also covers NULL trace on running t3 before overlay)
        out = store.messages(aid, sid, None, 10, "outline")
        by_id = {t["turn_id"]: t for t in out["items"]}
        assert by_id[t1]["trace"] == [
            {
                "kind": "mcpToolCall",
                "id": "call_1",
                "tool": "fs_read",
                "server": "myai_tools",
                "status": "completed",
            },
            {
                "kind": "message",
                "id": "msg_1",
                "tool": "message",
                "server": "",
                "status": "completed",
                "output": "中间思考正文必须保留",
            },
            {
                "id": "agy_tc_1",
                "tool": "read_file",
                "status": "failed",
                "at": 12,
            },
        ]
        assert by_id[t2]["trace"] == []
        assert by_id[t3]["trace"] is None

        # Single-turn full trace returns complete arguments & output
        full = store.messages(aid, sid, t1, 10, True)["items"][0]
        assert "B" * 100 in full["trace"][0]["output"]
        assert "A" * 100 in full["trace"][0]["arguments"]

        # include_trace=False still avoids selecting the trace column in SQL
        queries: list[str] = []
        store.db.set_trace_callback(queries.append)
        try:
            no_tr = store.messages(aid, sid, None, 10, False)
            assert all("trace" not in t for t in no_tr["items"])
        finally:
            store.db.set_trace_callback(None)
        assert not any("trace" in q.lower() for q in queries if "from turns" in q.lower())

        # Runner overlay for LiveTurn and PendingFinish respects outline / True / False
        runner = Runner(EventBus())
        key = (paths.key, aid)
        slot = runner.slot(key)
        live = LiveTurn(
            project_key=paths.key,
            agent_id=aid,
            session_id=sid,
            turn_id=t3,
            action="send",
            prompt="live-turn",
            source="console",
            created_at="2026-12-13T00:00:05+00:00",
            answer="streaming",
            trace=[dict(e) for e in mixed_trace],
        )
        slot.owner = OpHandle(state="running", kind="send", turn_id=t3, live_turn=live)

        overlaid_outline, _ = runner.overlay_messages_sync(
            key, store.messages(aid, sid, None, 10, "outline"), include_trace="outline"
        )
        live_item = [t for t in overlaid_outline["items"] if t["turn_id"] == t3][0]
        assert live_item["trace"] == by_id[t1]["trace"]

        overlaid_false, _ = runner.overlay_messages_sync(
            key, store.messages(aid, sid, None, 10, False), include_trace=False
        )
        live_item_false = [t for t in overlaid_false["items"] if t["turn_id"] == t3][0]
        assert "trace" not in live_item_false

        slot.owner = None
        slot.dirty_finish = PendingFinish(
            store=store,
            project_key=paths.key,
            agent_id=aid,
            session_id=sid,
            turn_id=t3,
            status="completed",
            answer="dirty-ans",
            trace=[dict(e) for e in mixed_trace],
            usage=None,
            error=None,
            workspace_changed=None,
            workspace_note=None,
            finished_at="2026-12-13T00:00:06+00:00",
            is_lock_error=True,
            last_error="locked",
            next_retry_at=0.0,
        )
        dirty_outline, _ = runner.overlay_messages_sync(
            key, store.messages(aid, sid, None, 10, "outline"), include_trace="outline"
        )
        dirty_item = [t for t in dirty_outline["items"] if t["turn_id"] == t3][0]
        assert dirty_item["trace"] == by_id[t1]["trace"]
        dirty_full, _ = runner.overlay_messages_sync(
            key, store.messages(aid, sid, t3, 1, True), include_trace=True
        )
        assert "C" * 100 in dirty_full["items"][0]["trace"][2]["output"]
    finally:
        store.close()


def test_l3_1a_effort_codex_params_and_launch_config(paths):
    from pydantic import ValidationError

    from agent_hub.logic.backends.codex import Codex
    from agent_hub.logic.tool_policy import Plan, Profile

    assert Profile(name="p", effort="ultra").effort == "ultra"
    assert Profile(name="p", effort="  persistent  ").effort == "persistent"
    for bad in ("", "   ", "x" * 161, 123):
        with pytest.raises(ValidationError):
            Profile(name="p", effort=bad)  # type: ignore[arg-type]

    base = dict(
        backend="codex",
        mode="append",
        prompt="",
        model="gpt-5.5",
        native=["web_search"],
        servers={},
        mcp_only=False,
        custom=False,
    )
    p_none = Plan(effort=None, **base)
    p_med = Plan(effort="medium", **base)
    p_ultra = Plan(effort="ultra", **base)

    assert "model_reasoning_effort" not in p_none.codex_params()["config"]
    assert p_med.codex_params()["config"]["model_reasoning_effort"] == "medium"
    assert p_ultra.codex_params()["config"]["model_reasoning_effort"] == "ultra"

    codex = Codex(paths, "agt-effort")
    assert codex.launch_config(p_none, None) != codex.launch_config(p_med, None)
    assert codex.launch_config(p_med, None) != codex.launch_config(p_ultra, None)


async def test_l3_1a_thread_info_unpacking_and_rewind(paths, monkeypatch):
    import sys

    from agent_hub.biz.runner import Runner
    from agent_hub.logic.backends.codex import Codex, ThreadInfo
    from agent_hub.logic.backends.rpc import Rpc
    from agent_hub.logic.sessions import Sessions
    from agent_hub.logic.tool_policy import Plan

    driver = paths.project / "fake_codex_l3_1a.py"
    driver.write_text(
        "\n".join(
            [
                "import json, os, sys",
                "cwd = os.getcwd()",
                "def emit(obj):",
                "    sys.stdout.write(json.dumps(obj) + '\\n')",
                "    sys.stdout.flush()",
                "for line in sys.stdin:",
                "    msg = json.loads(line)",
                "    mid, method, params = msg.get('id'), msg.get('method'), msg.get('params', {})",
                "    if method == 'initialize':",
                "        emit({'id': mid, 'result': {'ok': True}})",
                "    elif method == 'skills/extraRoots/set':",
                "        emit({'id': mid, 'result': {}})",
                "    elif method == 'thread/start':",
                "        eff = (params.get('config') or {}).get('model_reasoning_effort')",
                "        emit({'id': mid, 'result': {",
                "            'thread': {'id': 'thr-start-1', 'turns': []},",
                "            'model': params.get('model') or 'gpt-5.5',",
                "            'reasoningEffort': eff,",
                "            'sandbox': {'type': 'readOnly'},",
                "            'cwd': cwd,",
                "        }})",
                "    elif method == 'thread/resume':",
                "        emit({'id': mid, 'result': {",
                "            'thread': {'id': params['threadId'], 'turns': []},",
                "            'model': 'gpt-5.5',",
                "            'reasoningEffort': None,",
                "            'sandbox': {'type': 'readOnly'},",
                "            'cwd': cwd,",
                "        }})",
                "    elif method == 'thread/fork':",
                "        emit({'id': mid, 'result': {",
                "            'thread': {'id': 'thr-forked-1', 'turns': []},",
                "            'model': 'gpt-5.5',",
                "            'reasoningEffort': 'ultra',",
                "            'sandbox': {'type': 'readOnly'},",
                "            'cwd': cwd,",
                "        }})",
            ]
        ),
        encoding="utf-8",
    )

    codex = Codex(paths, "agt-ti")
    profile, _ = codex.prepare_home()
    env = codex._env_for(profile)
    plan_ultra = Plan(
        backend="codex",
        mode="append",
        prompt="",
        model="gpt-5.5",
        effort="ultra",
        native=[],
        servers={},
        mcp_only=False,
        custom=False,
    )
    plan_none = Plan(
        backend="codex",
        mode="append",
        prompt="",
        model="gpt-5.5",
        effort=None,
        native=[],
        servers={},
        mcp_only=False,
        custom=False,
    )

    # 1. Codex.thread & Codex.open_thread return ThreadInfo and bind plain str thread_id.
    async with Rpc([sys.executable, str(driver)], str(paths.project), env, resident=True) as cli:
        info = await codex.thread(cli, plan_ultra)
        assert info == ThreadInfo(
            thread_id="thr-start-1", model="gpt-5.5", reasoning_effort="ultra"
        )

        bound: list[str] = []
        opened = await codex.open_thread(cli, plan_ultra, None, bind_session=bound.append)
        assert opened == ThreadInfo(
            thread_id="thr-start-1", model="gpt-5.5", reasoning_effort="ultra"
        )
        assert bound == ["thr-start-1"] and isinstance(bound[0], str)

        resumed = await codex.open_thread(cli, plan_none, "thr-start-1")
        assert resumed == ThreadInfo(
            thread_id="thr-start-1", model="gpt-5.5", reasoning_effort=None
        )

    # 2. Codex.rewind unpacks ThreadInfo and returns plain str (never ThreadInfo).
    monkeypatch.setattr(
        codex,
        "connect",
        lambda: Rpc([sys.executable, str(driver)], str(paths.project), env),
    )
    forked_tid = await codex.rewind(plan_ultra, "thr-start-1", "turn-1")
    assert forked_tid == "thr-forked-1" and isinstance(forked_tid, str)

    # 3. Runner.ensure_process unpacks ThreadInfo into SQLite bind_session (str) + PooledCli fields.
    monkeypatch.setattr(
        codex,
        "connect_resident",
        lambda *, on_exit=None: Rpc(
            [sys.executable, str(driver)],
            str(paths.project),
            env,
            resident=True,
            on_exit=on_exit,
        ),
    )
    store = Sessions(paths)
    runner = Runner(backend_factory=lambda _s, _b, _a: codex)
    try:
        agent = store.create("ti-agent", {"backend": "codex", "profile": {"name": "ti-agent"}})
        aid = agent["agent_id"]
        sid = agent["active_session_id"]
        turn_id = store.reserve(aid, "hello", "send")
        key = (paths.key, aid)
        handle = await runner.acquire_turn(key, "send")
        try:
            _cli, pooled = await runner.ensure_process(
                runner.slot(key),
                handle,
                store,
                agent,
                plan_ultra,
                None,
                bind_session=lambda tid: store.bind_session(turn_id, tid),
            )
            assert pooled.native_session_id == "thr-start-1"
            assert isinstance(pooled.native_session_id, str)
            assert pooled.runtime_model == "gpt-5.5"
            assert pooled.runtime_effort == "ultra"
            row = store.db.execute(
                "SELECT thread_id FROM sessions WHERE session_id=?", (sid,)
            ).fetchone()
            assert row["thread_id"] == "thr-start-1"
        finally:
            await runner.release_op(key, handle)
    finally:
        await runner.shutdown(grace_sec=0.2)
        store.close()


async def test_l3_1a_codex_models_default_effort_skills_and_notifications(paths, monkeypatch):
    import sys

    from agent_hub.logic.backends.codex import Codex
    from agent_hub.logic.backends.rpc import Rpc

    fake_home = paths.directory / "fake-home"
    fake_codex_home = paths.directory / "fake-codex-home"
    fake_home.mkdir(parents=True, exist_ok=True)
    fake_codex_home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("CODEX_HOME", str(fake_codex_home))
    monkeypatch.setenv("HOME", str(fake_home))

    codex = Codex(paths, "agt-proto")
    roots = codex.extra_skill_roots()
    assert roots == (
        str((fake_codex_home / "skills").resolve(strict=False)),
        str((fake_home / ".agents" / "skills").resolve(strict=False)),
    )

    driver = paths.project / "fake_codex_proto.py"
    driver.write_text(
        "\n".join(
            [
                "import json, sys",
                "seen_roots = []",
                "def emit(obj):",
                "    sys.stdout.write(json.dumps(obj) + '\\n')",
                "    sys.stdout.flush()",
                "for line in sys.stdin:",
                "    msg = json.loads(line)",
                "    mid, method, params = msg.get('id'), msg.get('method'), msg.get('params', {})",
                "    if method == 'initialize':",
                "        emit({'id': mid, 'result': {'ok': True}})",
                "    elif method == 'model/list':",
                "        if not params.get('cursor'):",
                "            emit({'id': mid, 'result': {",
                "                'data': [{",
                "                    'id': 'gpt-5.5', 'model': 'gpt-5.5', 'displayName': 'GPT-5.5',",
                "                    'isDefault': True, 'defaultReasoningEffort': 'ultra',",
                "                    'supportedReasoningEfforts': [{'reasoningEffort': 'low'}, {'reasoningEffort': 'ultra'}],",
                "                }],",
                "                'nextCursor': 'p2',",
                "            }})",
                "        else:",
                "            emit({'id': mid, 'result': {",
                "                'data': [{",
                "                    'id': 'gpt-legacy', 'displayName': 'Legacy',",
                "                    'isDefault': False, 'supportedReasoningEfforts': [],",
                "                }],",
                "            }})",
                "    elif method == 'skills/extraRoots/set':",
                "        seen_roots = list(params.get('extraRoots', []))",
                "        emit({'id': mid, 'result': {}})",
                "    elif method == 'skills/list':",
                "        emit({'method': 'skills/changed', 'params': {}})",
                "        emit({'id': mid, 'result': {",
                "            'data': [{",
                "                'cwd': (params.get('cwds') or [''])[0],",
                "                'errors': [],",
                "                'skills': [{",
                "                    'name': 'demo',",
                "                    'description': json.dumps({'roots': seen_roots, 'force': params.get('forceReload')}),",
                "                    'path': '/proj/demo/SKILL.md',",
                "                    'scope': 'repo',",
                "                    'enabled': True,",
                "                }],",
                "            }],",
                "        }})",
            ]
        ),
        encoding="utf-8",
    )

    profile, _ = codex.prepare_home()
    env = codex._env_for(profile)
    monkeypatch.setattr(
        codex,
        "connect",
        lambda: Rpc([sys.executable, str(driver)], str(paths.project), env),
    )

    # 1. Codex.models() extracts default_effort across pages (str or None).
    models = await codex.models()
    assert models["total"] == 2
    assert models["models"][0]["id"] == "gpt-5.5"
    assert models["models"][0]["default_effort"] == "ultra"
    assert models["models"][0]["efforts"] == ["low", "ultra"]
    assert models["models"][1]["id"] == "gpt-legacy"
    assert models["models"][1]["default_effort"] is None

    # 2. Cold skills_list configures extraRoots then lists skills.
    cold_skills = await codex.skills_list(force_reload=True)
    assert len(cold_skills) == 1 and cold_skills[0]["name"] == "demo"
    meta = json.loads(cold_skills[0]["description"])
    assert meta == {"roots": list(roots), "force": True}

    # 3. Resident Rpc reuses existing connection cleanly for skills_list.
    async with Rpc(
        [sys.executable, str(driver)],
        str(paths.project),
        env,
        resident=True,
    ) as cli:
        with cli.turn_sink() as sink:
            warm_skills = await codex.skills_list(cli, force_reload=False)
            assert len(warm_skills) == 1
            meta2 = json.loads(warm_skills[0]["description"])
            assert meta2 == {"roots": [], "force": False}
            assert sink.empty()


async def test_l3_1a_op_kind_is_turn_and_dispatch_payload():
    from dataclasses import FrozenInstanceError

    from agent_hub.biz.runner import TURN_OP_KINDS, OpHandle, Runner, TurnDispatchPayload

    assert TURN_OP_KINDS == frozenset({"send", "compact", "review"})
    for tk in ("send", "compact", "review"):
        assert OpHandle(kind=tk, state="RUNNING").is_turn is True
    for ek in (
        "rollback",
        "switch",
        "lifecycle",
        "restrict",
        "evict",
        "idle_reap",
        "fork",
        "rename",
        "model",
        "inspect",
    ):
        assert OpHandle(kind=ek, state="EXCLUSIVE").is_turn is False

    from agent_hub.biz.slash import SkillCandidate

    cand = SkillCandidate("slash", "s", "arg", "/s arg")
    payload = TurnDispatchPayload(
        input_items=[{"type": "skill", "name": "s", "path": "/p/SKILL.md"}],
        review_target={"type": "uncommittedChanges"},
        skill_candidate=cand,
    )
    assert payload.skill_candidate == cand
    with pytest.raises(FrozenInstanceError):
        payload.skill_candidate = None  # type: ignore[misc]

    runner = Runner()
    try:
        review_h = await runner.acquire_turn(("p", "a1"), "review")
        review_h.turn_id = "trn-review-1"
        fork_h = await runner.acquire_exclusive(("p", "a2"), "fork")
        assert runner.running_turns == 1
        assert await runner.request_cancel(("p", "a2")) is None
        cancelled = await runner.request_cancel(("p", "a1"))
        assert cancelled == "trn-review-1" and review_h.cancel_event.is_set()
        await runner.release_op(("p", "a1"), review_h)
        await runner.release_op(("p", "a2"), fork_h)
    finally:
        await runner.shutdown(grace_sec=0.2)


def test_l3_2_legacy_db_typed_migration_fork_and_undo_boundaries(paths):
    import sqlite3

    from agent_hub.logic.sessions import Sessions

    # 1. Build a legacy DB missing workspace_changed, workspace_note, source, AND inherited.
    paths.directory.mkdir(parents=True, exist_ok=True)
    db_path = paths.directory / "hub.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE agents(
            agent_id TEXT PRIMARY KEY, name TEXT NOT NULL, config TEXT NOT NULL,
            active_session_id TEXT NOT NULL, rewind_pid INTEGER, closed INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        );
        CREATE TABLE agent_sources(
            agent_id TEXT PRIMARY KEY REFERENCES agents ON DELETE CASCADE, source TEXT
        );
        CREATE TABLE sessions(
            session_id TEXT PRIMARY KEY, agent_id TEXT NOT NULL REFERENCES agents ON DELETE CASCADE,
            title TEXT NOT NULL, thread_id TEXT UNIQUE, created_at TEXT NOT NULL
        );
        CREATE INDEX session_owner ON sessions(agent_id,created_at);
        CREATE TABLE turns(
            turn_id TEXT PRIMARY KEY, agent_id TEXT NOT NULL REFERENCES agents ON DELETE CASCADE,
            session_id TEXT NOT NULL REFERENCES sessions ON DELETE CASCADE, action TEXT NOT NULL,
            prompt TEXT NOT NULL, status TEXT NOT NULL, pid INTEGER, cancel_requested INTEGER DEFAULT 0,
            previous TEXT, native_turn TEXT, answer TEXT NOT NULL DEFAULT '', usage TEXT, trace TEXT, error TEXT,
            created_at TEXT NOT NULL, finished_at TEXT
        );
        CREATE UNIQUE INDEX one_turn ON turns(agent_id) WHERE status='running';
        CREATE INDEX history ON turns(session_id,created_at);
        CREATE TABLE tool_probes(
            server TEXT NOT NULL, spec_digest TEXT NOT NULL, has_file_tools INTEGER NOT NULL,
            checked_at TEXT NOT NULL, PRIMARY KEY (server, spec_digest)
        );
        INSERT INTO agents VALUES(
            'agt-legacy', 'Legacy', '{"backend":"codex","profile":{"name":"Legacy"}}',
            'ses-legacy', NULL, 0, '2026-01-01T00:00:00+00:00'
        );
        INSERT INTO sessions VALUES(
            'ses-legacy', 'agt-legacy', 'Old Title', 'thr-legacy', '2026-01-01T00:00:00+00:00'
        );
        INSERT INTO turns(
            turn_id, agent_id, session_id, action, prompt, status, previous, native_turn, answer, trace, created_at, finished_at
        ) VALUES(
            'trn-legacy-1', 'agt-legacy', 'ses-legacy', 'send', 'first prompt', 'completed',
            NULL, 'nt-1', 'first answer', '[]', '2026-01-01T00:00:01+00:00', '2026-01-01T00:00:02+00:00'
        );
        """
    )
    conn.commit()
    conn.close()

    # Open via Sessions(paths) -> typed migration adds inherited INTEGER NOT NULL DEFAULT 0.
    store = Sessions(paths)
    try:
        cols = {
            row["name"]: (row["type"], row["notnull"], row["dflt_value"])
            for row in store.db.execute("PRAGMA table_info(turns)")
        }
        assert cols["inherited"] == ("INTEGER", 1, "0")
        assert cols["workspace_changed"][0] == "TEXT"
        assert cols["source"][0] == "TEXT"

        msgs = store.messages("agt-legacy", "ses-legacy", None, 10, False)["items"]
        assert len(msgs) == 1
        assert msgs[0]["inherited"] is False
        assert msgs[0]["rollbackable"] is True
        assert "previous" not in msgs[0] and "native_turn" not in msgs[0]

        # 2. Add Turn 2 with previous!=NULL and native_turn=NULL (D2-3 boundary!).
        t2 = store.reserve("agt-legacy", "second prompt", "send")
        store.finish(t2, "completed", answer="second answer", trace=[])

        msgs2 = store.messages("agt-legacy", "ses-legacy", None, 10, False)["items"]
        assert [m["rollbackable"] for m in msgs2] == [True, False]
        assert store.last_turn("agt-legacy", "ses-legacy")["rollbackable"] is False  # type: ignore[index]

        # Default /undo (N=1) is unavailable; /undo picks Turn 2 -> ROLLBACK_UNAVAILABLE; /undo 2 picks Turn 1 -> OK!
        undo_ok, undo_reason = store.default_undo_state("agt-legacy", "ses-legacy")
        assert undo_ok is False and undo_reason and "/undo N" in undo_reason
        assert store.nth_last_rollback_turn("agt-legacy", "ses-legacy", 1) == t2
        with pytest.raises(HubError) as exc_u1:
            store.rollback_target("agt-legacy", t2)
        assert exc_u1.value.code == "ROLLBACK_UNAVAILABLE"
        assert store.nth_last_rollback_turn("agt-legacy", "ses-legacy", 2) == "trn-legacy-1"
        assert store.rollback_target("agt-legacy", "trn-legacy-1")["turn_id"] == "trn-legacy-1"

        # 3. Fork copies completed turns as inherited=1, previous=NULL, native_turn=NULL (read-only).
        forked = store.fork_session("agt-legacy", "ses-legacy", "thr-forked-1", title="分支测试")
        assert forked["copied_turns"] == 2 and forked["parent_session_id"] == "ses-legacy"
        fsid = forked["session_id"]
        assert store.agent("agt-legacy")["active_session_id"] == fsid

        fmsgs = store.messages("agt-legacy", fsid, None, 10, False)["items"]
        assert len(fmsgs) == 2
        assert all(m["inherited"] is True and m["rollbackable"] is False for m in fmsgs)
        f_ok, f_reason = store.default_undo_state("agt-legacy", fsid)
        assert f_ok is False and f_reason and "只读" in f_reason
        with pytest.raises(HubError) as exc_inh:
            store.rollback_target("agt-legacy", fmsgs[0]["turn_id"])
        assert exc_inh.value.code == "ROLLBACK_UNAVAILABLE"
        with pytest.raises(HubError) as exc_nth0:
            store.nth_last_rollback_turn("agt-legacy", fsid, 1)
        assert exc_nth0.value.code == "ROLLBACK_UNAVAILABLE"

        # Add 1 new turn on forked branch -> N=1 allowed, N=2 blocked from crossing into inherited!
        t_new = store.reserve("agt-legacy", "on fork", "review")
        store.bind_turn(t_new, "nt-fork-1")
        store.finish(t_new, "completed", answer="reviewed", trace=[])
        assert store.default_undo_state("agt-legacy", fsid) == (True, None)
        assert store.nth_last_rollback_turn("agt-legacy", fsid, 1) == t_new
        assert store.rollback_target("agt-legacy", t_new)["turn_id"] == t_new
        with pytest.raises(HubError) as exc_cross:
            store.nth_last_rollback_turn("agt-legacy", fsid, 2)
        assert exc_cross.value.code == "ROLLBACK_UNAVAILABLE"

        # AGY turns are never rollbackable.
        agy = store.create("Agy", {"backend": "agy"})
        t_agy = store.reserve(agy["agent_id"], "hi", "send")
        store.finish(t_agy, "completed", answer="ok", trace=[])
        assert store.turn(agy["agent_id"], t_agy)["rollbackable"] is False

        # Targeted set_model updates only models.<backend> & effort without touching permissions.
        store.set_profile(
            "agt-legacy",
            {
                "name": "Legacy",
                "models": {"codex": "gpt-5.5"},
                "effort": "ultra",
                "permissions": {"builtins": {"codex": ["web_search"]}},
            },
        )
        prev_m, prev_e, new_e, reset = store.set_model(
            "agt-legacy", "codex", "gpt-lite", None, supported_efforts=["low", "medium"]
        )
        assert (prev_m, prev_e, new_e, reset) == ("gpt-5.5", "ultra", None, True)
        prof = store.agent("agt-legacy")["profile"]
        assert prof["models"]["codex"] == "gpt-lite" and prof["effort"] is None
        assert prof["permissions"] == {"builtins": {"codex": ["web_search"]}}
    finally:
        store.close()


async def test_l3_2_codex_fork_rename_and_mcp_status_protocol(paths):
    import sys

    from agent_hub.logic.backends.codex import Codex, ThreadInfo
    from agent_hub.logic.backends.rpc import Rpc
    from agent_hub.logic.tool_policy import Plan

    driver = paths.project / "fake_codex_l3_2_proto.py"
    driver.write_text(
        "\n".join(
            [
                "import json, os, sys",
                "cwd = os.getcwd()",
                "def emit(o): sys.stdout.write(json.dumps(o) + '\\n'); sys.stdout.flush()",
                "for line in sys.stdin:",
                "    msg = json.loads(line)",
                "    mid, m, p = msg.get('id'), msg.get('method'), msg.get('params') or {}",
                "    if m == 'initialize':",
                "        emit({'id': mid, 'result': {}})",
                "    elif m == 'thread/fork':",
                "        assert p.get('excludeTurns') is True and 'beforeTurnId' not in p",
                "        new_id = 'thr-same' if p.get('threadId') == 'thr-same' else 'thr-fork-99'",
                "        emit({'id': mid, 'result': {",
                "            'thread': {'id': new_id, 'turns': []},",
                "            'model': 'gpt-5.5', 'reasoningEffort': 'high',",
                "            'sandbox': {'type': 'readOnly'}, 'cwd': cwd,",
                "        }})",
                "    elif m == 'thread/name/set':",
                "        emit({'id': mid, 'result': {'echo': p}})",
                "    elif m == 'mcpServerStatus/list':",
                "        if not p.get('cursor'):",
                "            emit({'id': mid, 'result': {",
                "                'data': [{'name': 's1', 'tools': {'a': {}}, 'runtimeStatus': 'connected', 'authStatus': 'unsupported', 'toolsError': None}],",
                "                'nextCursor': 'c2',",
                "            }})",
                "        else:",
                "            emit({'id': mid, 'result': {",
                "                'data': [{'name': 's2', 'tools': {'b': {}}, 'runtimeStatus': 'failed', 'authStatus': 'notLoggedIn', 'toolsError': 'boom'}],",
                "            }})",
            ]
        ),
        encoding="utf-8",
    )

    codex = Codex(paths, "agt-p2")
    profile, _ = codex.prepare_home()
    env = codex._env_for(profile)
    plan = Plan(
        backend="codex",
        mode="append",
        prompt="",
        model="gpt-5.5",
        effort="high",
        native=[],
        servers={},
        mcp_only=False,
        custom=False,
    )
    async with Rpc([sys.executable, str(driver)], str(paths.project), env, resident=True) as cli:
        info = await codex.fork_thread(cli, plan, "thr-1")
        assert info == ThreadInfo(thread_id="thr-fork-99", model="gpt-5.5", reasoning_effort="high")

        with pytest.raises(HubError) as exc_same:
            await codex.fork_thread(cli, plan, "thr-same")
        assert exc_same.value.code == "THREAD_MISMATCH"

        await codex.rename_thread(cli, "thr-1", "Renamed Session")

        statuses = await codex.mcp_status(cli, "thr-1")
        assert [s["name"] for s in statuses] == ["s1", "s2"]
        assert statuses[0]["runtimeStatus"] == "connected"
        assert statuses[1]["toolsError"] == "boom"


def test_codex_prepare_home_disables_plugins_and_keeps_untrusted(paths, monkeypatch):
    import tomllib

    from agent_hub.logic.backends.codex import Codex

    fake_source = paths.directory / "fake-source-codex"
    fake_source.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("CODEX_HOME", str(fake_source))

    # Create a nested git root inside paths.project to verify every ancestor git root is untrusted.
    (paths.project / ".git").mkdir(exist_ok=True)
    sub = paths.project / "nested" / "app"
    sub.mkdir(parents=True, exist_ok=True)
    from agent_hub.logic.common import Paths

    sub_paths = Paths(project=sub, data=paths.data)
    codex = Codex(sub_paths, "agt-cfg")

    # Seed legacy config.toml without [features] plugins = false to verify migration.
    profile_dir = sub_paths.directory / "codex"
    profile_dir.mkdir(parents=True, exist_ok=True)
    cfg_path = profile_dir / "config.toml"
    cfg_path.write_text(f'[projects.{json.dumps(str(sub))}]\ntrust_level = "untrusted"\n')

    profile, _ = codex.prepare_home()
    assert profile == profile_dir
    parsed = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
    assert parsed["features"] == {"plugins": False}
    assert parsed["projects"][str(sub)] == {"trust_level": "untrusted"}
    assert parsed["projects"][str(paths.project)] == {"trust_level": "untrusted"}

    # Second prepare_home with identical content does not needlessly replace config.toml inode.
    stat_before = cfg_path.stat()
    codex.prepare_home()
    stat_after = cfg_path.stat()
    assert (stat_after.st_ino, stat_after.st_mtime_ns) == (
        stat_before.st_ino,
        stat_before.st_mtime_ns,
    )


async def test_codex_extra_roots_configured_once_before_thread_and_warm_skills_list_readonly(
    paths, monkeypatch
):
    import sys

    from agent_hub.logic.backends.codex import Codex
    from agent_hub.logic.backends.rpc import Rpc
    from agent_hub.logic.tool_policy import Plan

    fake_home = paths.directory / "fake-home-er"
    fake_codex_home = paths.directory / "fake-codex-er"
    fake_home.mkdir(parents=True, exist_ok=True)
    fake_codex_home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("CODEX_HOME", str(fake_codex_home))

    log_file = paths.directory / "rpc_seq.jsonl"
    driver = paths.project / "fake_codex_extra_roots_order.py"
    driver.write_text(
        "\n".join(
            [
                "import json, os, sys",
                "from pathlib import Path",
                f"log_path = Path({str(log_file)!r})",
                "mode = os.environ.get('FAKE_ER_MODE', 'ok')",
                "seen_roots = []",
                "def emit(o): sys.stdout.write(json.dumps(o) + '\\n'); sys.stdout.flush()",
                "def record(m, p):",
                "    with log_path.open('a', encoding='utf-8') as f:",
                "        f.write(json.dumps({'pid': os.getpid(), 'method': m, 'params': p}) + '\\n')",
                "for raw in sys.stdin:",
                "    msg = json.loads(raw)",
                "    mid, m, p = msg.get('id'), msg.get('method'), msg.get('params') or {}",
                "    if m != 'initialized': record(m, p)",
                "    if m == 'initialize':",
                "        emit({'id': mid, 'result': {'ok': True}})",
                "    elif m == 'skills/extraRoots/set':",
                "        if mode == 'fail_er':",
                "            emit({'id': mid, 'error': {'code': -32000, 'message': 'er failed'}})",
                "        else:",
                "            seen_roots = list(p.get('extraRoots', []))",
                "            emit({'id': mid, 'result': {}})",
                "    elif m in ('thread/start', 'thread/resume'):",
                "        tid = p.get('threadId') or 'thr-er-1'",
                "        emit({'id': mid, 'result': {",
                "            'thread': {'id': tid, 'turns': []},",
                "            'sandbox': {'type': 'readOnly'},",
                "            'cwd': p['cwd'],",
                "        }})",
                "    elif m == 'skills/list':",
                "        emit({'id': mid, 'result': {'data': [{'cwd': p['cwds'][0], 'errors': [], 'skills': [",
                "            {'name': 'my-skill', 'description': json.dumps(seen_roots), 'path': '/s/SKILL.md', 'scope': 'user', 'enabled': True}",
                "        ]}]}})",
            ]
        ),
        encoding="utf-8",
    )

    codex = Codex(paths, "agt-er")
    expected_roots = list(codex.extra_skill_roots())
    profile, _ = codex.prepare_home()
    env = codex._env_for(profile)
    plan = Plan(
        backend="codex",
        mode="append",
        prompt="",
        model="gpt-5.5",
        effort=None,
        native=[],
        servers={},
        mcp_only=False,
        custom=False,
    )

    # 1. Resident open_thread(new): extraRoots/set MUST precede thread/start; warm skills_list MUST NOT re-call extraRoots/set.
    async with Rpc([sys.executable, str(driver)], str(paths.project), env, resident=True) as cli:
        info = await codex.open_thread(cli, plan, None)
        assert info.thread_id == "thr-er-1"
        warm1 = await codex.skills_list(cli, force_reload=True)
        warm2 = await codex.skills_list(cli, force_reload=False)
        assert json.loads(warm1[0]["description"]) == expected_roots
        assert json.loads(warm2[0]["description"]) == expected_roots

    events1 = [json.loads(ln) for ln in log_file.read_text(encoding="utf-8").splitlines()]
    methods1 = [e["method"] for e in events1]
    assert methods1 == [
        "initialize",
        "skills/extraRoots/set",
        "thread/start",
        "skills/list",
        "skills/list",
    ]
    assert events1[1]["params"] == {"extraRoots": expected_roots}

    # 2. Resident open_thread(resume): extraRoots/set MUST precede thread/resume.
    log_file.unlink()
    async with Rpc([sys.executable, str(driver)], str(paths.project), env, resident=True) as cli:
        info2 = await codex.open_thread(cli, plan, "thr-er-1")
        assert info2.thread_id == "thr-er-1"

    events2 = [json.loads(ln) for ln in log_file.read_text(encoding="utf-8").splitlines()]
    assert [e["method"] for e in events2] == [
        "initialize",
        "skills/extraRoots/set",
        "thread/resume",
    ]

    # 3. Cold skills_list(None): configures extraRoots once then calls skills/list.
    log_file.unlink()
    monkeypatch.setattr(
        codex,
        "connect",
        lambda: Rpc([sys.executable, str(driver)], str(paths.project), env),
    )
    cold = await codex.skills_list(force_reload=True)
    assert json.loads(cold[0]["description"]) == expected_roots
    events3 = [json.loads(ln) for ln in log_file.read_text(encoding="utf-8").splitlines()]
    assert [e["method"] for e in events3] == [
        "initialize",
        "skills/extraRoots/set",
        "skills/list",
    ]

    # 4. Failure in skills/extraRoots/set during resume MUST raise CLI_RPC_ERROR, NOT SESSION_RESUME_FAILED or swallow.
    fail_env = {**env, "FAKE_ER_MODE": "fail_er"}
    async with Rpc(
        [sys.executable, str(driver)], str(paths.project), fail_env, resident=True
    ) as cli:
        with pytest.raises(HubError) as exc_er:
            await codex.open_thread(cli, plan, "thr-er-1")
        assert exc_er.value.code == "CLI_RPC_ERROR"
