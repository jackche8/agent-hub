"""Tests for global-only prompt mode, AGY append/default-agent guard, 18 builtins, and default model."""

from __future__ import annotations

import json
import re
import sqlite3
import subprocess
from contextlib import closing

import pytest
import yaml
from pydantic import ValidationError

from agent_hub.biz.runtime import plan_for
from agent_hub.biz.service import Service
from agent_hub.logic.backends.agy import USER_SETTINGS, Agy
from agent_hub.logic.common import HubError
from agent_hub.logic.preset_store import Store
from agent_hub.logic.sessions import Sessions
from agent_hub.logic.tool_policy import (
    AGY_SAFE,
    BUILTINS,
    DELEGATION,
    REVIEW_LIMIT,
    Permissions,
    Profile,
    Settings,
    compile_plan,
)

EXPECTED_AGY_18 = {
    "ask_question",
    "define_subagent",
    "edit_file",
    "invoke_subagent",
    "manage_subagents",
    "manage_task",
    "read_file",
    "run_command",
    "run_workflow",
    "schedule",
    "search_web",
    "send_message",
    "swarm_manage",
    "swarm_post_message",
    "swarm_read_board",
    "swarm_wait",
    "update_steps",
    "write_file",
}


# --- Task 1: Global-only prompt mode & one-shot DB migration ---


def test_profile_rejects_mode_and_plan_uses_global_mode():
    assert "mode" not in Profile.model_fields
    with pytest.raises(ValidationError):
        Profile.model_validate({"name": "coder", "mode": "replace"})

    profile = Profile(name="coder", system_prompt="Be concise")
    for mode in ("append", "replace"):
        plan = compile_plan("agy", Settings(mode=mode), profile, {})
        assert plan.mode == mode
        assert plan.public()["mode"] == mode


async def test_service_and_operator_apis_reject_mode_parameter(paths):
    async def allow(_msg):
        return True

    with closing(Sessions(paths)) as store:
        svc = Service(store, confirm=allow)
        for domain, op, params in (
            ("agent", "create", {"name": "a", "mode": "replace"}),
            ("agent", "run", {"prompt": "hi", "mode": "replace"}),
            ("hub", "preset_create", {"profile": {"name": "p", "mode": "replace"}}),
        ):
            with pytest.raises(HubError) as exc:
                await svc.call(domain, op, "agy", params)
            assert exc.value.code == "INVALID_PARAMS"

        created = await svc.hub_preset_create("agy", Profile(name="p1"))
        with pytest.raises(HubError) as exc:
            await svc.call(
                "hub",
                "preset_update",
                "agy",
                {"preset_id": created["preset_id"], "profile": {"name": "p1", "mode": "append"}},
            )
        assert exc.value.code == "INVALID_PARAMS"

        with pytest.raises(HubError) as exc:
            await svc.operator_preset(
                "preset_update",
                {
                    "preset_id": created["preset_id"],
                    "profile": {"name": "coder", "mode": "replace"},
                },
            )
        assert exc.value.code == "INVALID_PARAMS"

        # Global settings STILL accept mode.
        res = await svc.operator({"mode": "replace"})
        assert res["settings"]["mode"] == "replace"
        res2 = await svc.operator({"mode": "append"})
        assert res2["settings"]["mode"] == "append"


def test_legacy_db_migration_strips_preset_and_agent_profile_mode(paths):
    # Pre-seed legacy operator.db (global presets) and hub.db (project presets + agents)
    # with both non-null ("replace") and explicit null ("mode": null) legacy keys.
    paths.directory.mkdir(parents=True, exist_ok=True)
    op_db = paths.data / "operator.db"

    with closing(sqlite3.connect(op_db)) as conn:
        conn.execute(
            "CREATE TABLE presets("
            "id TEXT PRIMARY KEY, name TEXT UNIQUE NOT NULL, profile TEXT NOT NULL, "
            "source TEXT NOT NULL, deny_write INTEGER NOT NULL)"
        )
        conn.execute(
            "INSERT INTO presets VALUES(?,?,?,?,?)",
            (
                "p-global-coder",
                "coder",
                json.dumps(
                    {
                        "name": "coder",
                        "description": "backend",
                        "system_prompt": "Write code.",
                        "mode": "replace",
                        "models": {"agy": "gemini-4-neon-xhigh"},
                        "effort": "xhigh",
                        "permissions": {
                            "builtins": {"agy": ["read_file", "edit_file", "run_command"]},
                            "mcp_servers": None,
                            "mcp_tools": {},
                        },
                    }
                ),
                "claude",
                0,
            ),
        )
        conn.execute(
            "INSERT INTO presets VALUES(?,?,?,?,?)",
            (
                "p-global-reviewer",
                "reviewer",
                json.dumps(
                    {
                        "name": "reviewer",
                        "description": "review",
                        "system_prompt": "Review only.",
                        "mode": None,
                        "models": {"codex": "gpt-6.3-astra"},
                        "effort": "max",
                        "permissions": {"builtins": {}, "mcp_servers": None, "mcp_tools": {}},
                    }
                ),
                "claude",
                1,
            ),
        )
        conn.commit()

    # Open once to create sessions schema, then inject legacy mode into project preset & agents.
    with closing(Sessions(paths)) as store:
        local = store.save(Profile(name="local_role", system_prompt="Local"))
        pid = local["preset_id"]
        a1 = store.create(
            "LegacyReplace",
            {
                "backend": "agy",
                "profile": Profile(name="LegacyReplace", system_prompt="Hi").model_dump(),
                "preset_id": None,
                "deny_write": False,
            },
        )["agent_id"]
        a2 = store.create(
            "LegacyNull",
            {
                "backend": "codex",
                "profile": Profile(name="LegacyNull", system_prompt="Hi").model_dump(),
                "preset_id": None,
                "deny_write": False,
            },
        )["agent_id"]
        store.db.execute(
            "UPDATE main.presets SET profile=json_set(profile, '$.mode', 'replace') WHERE id=?",
            (pid,),
        )
        store.db.execute(
            "UPDATE agents SET config=json_set(config, '$.profile.mode', 'replace') WHERE agent_id=?",
            (a1,),
        )
        store.db.execute(
            "UPDATE agents SET config=json_set(config, '$.profile.mode', json('null')) WHERE agent_id=?",
            (a2,),
        )

    # Re-opening Sessions must strip $.mode from main/global presets AND $.profile.mode from agents.
    with closing(Sessions(paths)) as store:
        for db in ("main", "global_settings"):
            rows = store.db.execute(f"SELECT profile FROM {db}.presets").fetchall()
            assert rows
            for row in rows:
                assert "mode" not in json.loads(row["profile"])
        agent_rows = store.db.execute("SELECT config FROM agents").fetchall()
        assert len(agent_rows) == 2
        for row in agent_rows:
            assert "mode" not in json.loads(row["config"])["profile"]

        # Validating and planning migrated presets & agents succeeds and obeys global Settings.mode.
        store.configure(Settings(mode="append"))
        for p in store.presets():
            assert "mode" not in p
            Profile.model_validate({k: p[k] for k in Profile.model_fields})
        for aid in (a1, a2):
            plan = plan_for(store, store.agent(aid))
            assert plan.mode == "append"
        store.configure(Settings(mode="replace"))
        assert plan_for(store, store.agent(a1)).mode == "replace"

        # import_all still preserves models/permissions/effort without touching mode.
        res = store.import_all(
            [(Profile(name="coder", description="new", system_prompt="Updated"), False)],
            operator=True,
        )
        assert res["presets"][0]["models"] == {"agy": "gemini-4-neon-xhigh"}
        assert "mode" not in res["presets"][0]


def test_legacy_db_migration_strips_read_url_content_across_all_tables_idempotently(
    paths, monkeypatch
):
    paths.directory.mkdir(parents=True, exist_ok=True)
    op_db = paths.data / "operator.db"

    # Pre-seed operator.db with read_url_content in settings, global presets, and global preset_baselines
    # (including legacy mode on preset_baselines so Store.__init__ must strip before _baseline_json).
    with closing(sqlite3.connect(op_db)) as conn:
        conn.execute(
            "CREATE TABLE presets("
            "id TEXT PRIMARY KEY, name TEXT UNIQUE NOT NULL, profile TEXT NOT NULL, "
            "source TEXT NOT NULL, deny_write INTEGER NOT NULL)"
        )
        conn.execute(
            "CREATE TABLE preset_baselines("
            "name TEXT PRIMARY KEY, profile TEXT NOT NULL, deny_write INTEGER NOT NULL)"
        )
        conn.execute("CREATE TABLE settings(id INTEGER PRIMARY KEY, body TEXT NOT NULL)")
        conn.execute(
            "INSERT INTO settings VALUES(1, ?)",
            (
                json.dumps(
                    {
                        "mcp_only": False,
                        "mode": "append",
                        "permissions": {
                            "builtins": {
                                "agy": ["search_web", "read_url_content", "read_file"],
                                "codex": ["shell"],
                            },
                            "mcp_servers": None,
                            "mcp_tools": {},
                        },
                    }
                ),
            ),
        )
        conn.execute(
            "INSERT INTO presets VALUES(?,?,?,?,?)",
            (
                "p-global-coder",
                "coder",
                json.dumps(
                    {
                        "name": "coder",
                        "description": "",
                        "system_prompt": "",
                        "mode": "replace",
                        "models": {},
                        "effort": None,
                        "permissions": {
                            "builtins": {"agy": ["read_url_content", "read_file"]},
                            "mcp_servers": None,
                            "mcp_tools": {},
                        },
                    }
                ),
                "claude",
                0,
            ),
        )
        conn.execute(
            "INSERT INTO preset_baselines VALUES(?,?,?)",
            (
                "frontend",
                json.dumps(
                    {
                        "mode": "replace",
                        "permissions": {
                            "builtins": {"agy": ["read_url_content", "search_web"]},
                            "mcp_servers": None,
                            "mcp_tools": {},
                        },
                    }
                ),
                0,
            ),
        )
        conn.commit()

    # Open once to initialize hub.db schema, then inject read_url_content into main.presets,
    # main.preset_baselines, and main.agents (testing single-item ["read_url_content"] -> []).
    with closing(Sessions(paths)) as store:
        local = store.save(
            Profile(name="local_only", permissions=Permissions(builtins={"agy": ["read_file"]}))
        )
        a_multi = store.create(
            "Multi",
            {
                "backend": "agy",
                "profile": Profile(
                    name="Multi", permissions=Permissions(builtins={"agy": ["read_file"]})
                ).model_dump(),
                "preset_id": None,
                "deny_write": False,
            },
        )["agent_id"]
        a_only = store.create(
            "Only",
            {
                "backend": "agy",
                "profile": Profile(
                    name="Only", permissions=Permissions(builtins={"agy": ["read_file"]})
                ).model_dump(),
                "preset_id": None,
                "deny_write": False,
            },
        )["agent_id"]
        a_minimal = store.create("Minimal", {"backend": "agy"})["agent_id"]

        store.db.execute(
            "UPDATE main.presets SET profile=json_set(profile, '$.permissions.builtins.agy', json(?)) WHERE id=?",
            (json.dumps(["read_url_content"]), local["preset_id"]),
        )
        store.db.execute(
            "INSERT INTO main.preset_baselines VALUES(?,?,?)",
            (
                "deleted_local",
                json.dumps(
                    {
                        "permissions": {
                            "builtins": {"agy": ["read_url_content"]},
                            "mcp_servers": None,
                            "mcp_tools": {},
                        }
                    }
                ),
                0,
            ),
        )
        store.db.execute(
            "UPDATE agents SET config=json_set(config, '$.profile.permissions.builtins.agy', json(?)) WHERE agent_id=?",
            (json.dumps(["read_file", "read_url_content", "read_url_content"]), a_multi),
        )
        store.db.execute(
            "UPDATE agents SET config=json_set(config, '$.profile.permissions.builtins.agy', json(?)) WHERE agent_id=?",
            (json.dumps(["read_url_content"]), a_only),
        )

    # First reopen migrates all 4 places without raising Permissions validation errors.
    with closing(Sessions(paths)) as store:
        settings = store.settings()
        assert settings.permissions.builtins["agy"] == ["search_web", "read_file"]
        assert settings.permissions.builtins["codex"] == ["shell"]

        by_name = {p["name"]: p for p in store.presets()}
        assert by_name["coder"]["permissions"]["builtins"]["agy"] == ["read_file"]
        assert by_name["local_only"]["permissions"]["builtins"]["agy"] == []

        baselines = store.baselines()
        assert baselines[("global", "frontend")]["permissions"]["builtins"]["agy"] == ["search_web"]
        assert baselines[("project", "deleted_local")]["permissions"]["builtins"]["agy"] == []

        assert store.agent(a_multi)["profile"]["permissions"]["builtins"]["agy"] == ["read_file"]
        assert store.agent(a_only)["profile"]["permissions"]["builtins"]["agy"] == []
        assert store.agent(a_minimal)["backend"] == "agy"

        assert plan_for(store, store.agent(a_multi)).native == ["read_file"]
        # Explicit empty list after stripping must stay empty (never revert to 'inherit all').
        assert plan_for(store, store.agent(a_only)).native == []

    # Second reopen is strictly idempotent: zero write transactions executed.
    writes = 0
    orig_write = Store.write

    def count_write(self):
        nonlocal writes
        writes += 1
        return orig_write(self)

    monkeypatch.setattr(Store, "write", count_write)
    with closing(Sessions(paths)) as store:
        assert writes == 0
        assert store.settings().permissions.builtins["agy"] == ["search_web", "read_file"]
        assert (
            store.baselines()[("project", "deleted_local")]["permissions"]["builtins"]["agy"] == []
        )
        assert store.agent(a_only)["profile"]["permissions"]["builtins"]["agy"] == []


# --- Task 2: AGY append never uses --agent; hooks enforce narrowed tools; replace keeps --agent ---


def test_agy_append_never_uses_custom_agent_and_enforces_hooks(paths):
    agy = Agy(paths, "agt-mode")

    # 1. Narrowed reviewer profile in append mode -> NO --agent, GEMINI.md, config/hooks.json blocks edits/delegation/swarm/manage_task.
    reviewer_profile = Profile(
        name="reviewer", system_prompt="Review only", permissions=REVIEW_LIMIT
    )
    plan_append = compile_plan(
        "agy", Settings(mode="append"), reviewer_profile, {}, deny_write=True
    )
    assert not plan_append.custom
    argv_a, files_a = agy.prepare_payload(plan_append)
    assert "--agent" not in argv_a
    assert files_a["GEMINI.md"] == "Review only"
    assert "config/hooks.json" in files_a
    assert f"config/agents/{agy.agent_id}.md" not in files_a
    assert "config/agents/hub-guard.json" not in files_a

    hooks = json.loads(files_a["config/hooks.json"])
    guard = hooks["hub-tool-guard"]["PreToolUse"][0]
    matcher = guard["matcher"]
    for blocked in (
        "edit_file",
        "write_file",
        "manage_task",
        "invoke_subagent",
        "define_subagent",
        "manage_subagents",
        "swarm_manage",
        "swarm",
        "swarm_post_message",
        "post_message",
        "swarm_read_board",
        "read_board",
        "swarm_wait",
        "send_message",
        "schedule",
        "run_workflow",
    ):
        assert re.search(matcher, blocked), f"expected {blocked} to be denied by {matcher}"
    for allowed in ("read_file", "run_command", "search_web", "ask_question", "update_steps"):
        assert not re.search(matcher, allowed), f"expected {allowed} to remain allowed"
    for near_miss in ("edit_file_extra", "my_write_file", "mcp__myai_tools__fs_read"):
        assert not re.search(matcher, near_miss)

    # Execute the actual hook shell command to verify protojson output.
    res = subprocess.run(
        guard["hooks"][0]["command"],
        shell=True,
        input=json.dumps({"toolCall": {"name": "edit_file"}}),
        capture_output=True,
        text=True,
        check=True,
        timeout=5,
    )
    assert json.loads(res.stdout) == {"decision": "deny", "reason": "HUB_TOOL_DENIED"}

    # 2. Switch to replace mode -> uses --agent, keeps tools: [...] + hub-guard.json, cleans GEMINI.md and hooks.json.
    profile_dir = agy.prepare(plan_append)
    assert (profile_dir / "GEMINI.md").is_file()
    assert (profile_dir / "config/hooks.json").is_file()

    plan_replace = compile_plan(
        "agy", Settings(mode="replace"), reviewer_profile, {}, deny_write=True
    )
    assert plan_replace.custom
    argv_r, _ = agy.prepare_payload(plan_replace)
    assert "--agent" in argv_r and agy.agent_id in argv_r
    assert agy.launch_config(plan_append, "sid") != agy.launch_config(plan_replace, "sid")

    agy.prepare(plan_replace)
    assert not (profile_dir / "GEMINI.md").exists()
    assert not (profile_dir / "config/hooks.json").exists()
    md = (profile_dir / f"config/agents/{agy.agent_id}.md").read_text()
    _, front, body = md.split("---\n", 2)
    meta = yaml.safe_load(front)
    assert meta["excludeDefaultComponents"] is True
    assert meta["hooks"] == ["./hub-guard.json"]
    assert set(meta["tools"]) == set(plan_replace.native)
    assert body == "Review only\n"
    assert (profile_dir / "config/agents/hub-guard.json").is_file()

    # 3. Switch back to append with full 18 tools -> cleans both hub-guard.json, agent .md, and hooks.json.
    plan_full = compile_plan("agy", Settings(mode="append"), Profile(name="full"), {})
    assert not plan_full.custom
    assert set(plan_full.native) == EXPECTED_AGY_18
    agy.prepare(plan_full)
    assert not (profile_dir / f"config/agents/{agy.agent_id}.md").exists()
    assert not (profile_dir / "config/agents/hub-guard.json").exists()
    assert not (profile_dir / "config/hooks.json").exists()
    assert (profile_dir / "GEMINI.md").is_file()

    # 4. In append mode, narrowing tools changes launch_config so resident pool restarts.
    plan_narrow = compile_plan(
        "agy",
        Settings(mode="append"),
        Profile(name="narrow", permissions=Permissions(builtins={"agy": ["read_file"]})),
        {},
    )
    assert agy.launch_config(plan_full, "sid") != agy.launch_config(plan_narrow, "sid")


def test_agy_prepare_skips_unchanged_files(paths, monkeypatch):
    agy = Agy(paths, "agt-skip")
    plan_a = compile_plan(
        "agy",
        Settings(mode="append"),
        Profile(name="r", system_prompt="Prompt A", permissions=REVIEW_LIMIT),
        {},
        deny_write=True,
    )
    profile_dir = agy.prepare(plan_a)
    tracked = (
        profile_dir / "GEMINI.md",
        profile_dir / "config/mcp_config.json",
        profile_dir / "config/hooks.json",
        profile_dir / "config/.migrated",
    )
    inodes_before = {p: p.stat().st_ino for p in tracked}

    written: list[str] = []
    orig_atomic = Agy.atomic

    def spy_atomic(path, content):
        written.append(path.relative_to(profile_dir).as_posix())
        return orig_atomic(path, content)

    monkeypatch.setattr(Agy, "atomic", staticmethod(spy_atomic))

    # Second prepare with identical plan writes nothing and keeps all inodes.
    agy.prepare(plan_a)
    assert written == []
    assert {p: p.stat().st_ino for p in tracked} == inodes_before

    # Changing only the prompt rewrites only GEMINI.md.
    plan_b = compile_plan(
        "agy",
        Settings(mode="append"),
        Profile(name="r", system_prompt="Prompt B", permissions=REVIEW_LIMIT),
        {},
        deny_write=True,
    )
    agy.prepare(plan_b)
    assert written == ["GEMINI.md"]
    assert (profile_dir / "GEMINI.md").read_text(encoding="utf-8") == "Prompt B"
    for p in tracked[1:]:
        assert p.stat().st_ino == inodes_before[p]


def test_agy_replace_empty_prompt_full_tools_avoids_custom_agent():
    plan = compile_plan("agy", Settings(mode="replace"), Profile(name="plain"), {})
    assert not plan.custom
    assert set(plan.native) == EXPECTED_AGY_18


def test_agy_prompt_limit_no_longer_deducts_base_prompt_in_append_mcp_only():
    raw_24000 = "测" * 8000
    assert len(raw_24000.encode()) == 24000
    catalog = {"myai_tools": {"command": "unused"}}
    plan = compile_plan(
        "agy",
        Settings(mcp_only=True, mode="append"),
        Profile(name="t", system_prompt=raw_24000),
        catalog,
    )
    assert not plan.custom
    with pytest.raises(HubError) as exc:
        compile_plan(
            "agy",
            Settings(mcp_only=True, mode="append"),
            Profile(name="t", system_prompt=raw_24000 + "a"),
            catalog,
        )
    assert exc.value.code == "PROMPT_LIMIT"


# --- Task 3: AGY 18 official builtin tools ---


def test_agy_builtins_match_official_18_and_strip_swarm_on_narrowing():
    assert len(BUILTINS["agy"]) == 18
    assert set(BUILTINS["agy"]) == EXPECTED_AGY_18
    assert "read_url_content" not in BUILTINS["agy"]
    assert "read_url_content" not in AGY_SAFE
    assert {"swarm_manage", "swarm_post_message", "swarm_read_board", "swarm_wait"} <= DELEGATION

    with pytest.raises(ValidationError):
        Permissions(builtins={"agy": ["read_url_content"]})

    # Full 18 tools stay intact (including delegation + swarm) when nothing is restricted.
    full = compile_plan("agy", Settings(), Profile(name="full"), {})
    assert set(full.native) == EXPECTED_AGY_18

    # Any restriction removes all 7 delegation tools (subagent + swarm).
    for perms, deny in (
        (Permissions(mcp_servers=[]), False),
        (Permissions(mcp_tools={"local": ["read"]}), False),
        (Permissions(builtins={"agy": ["read_file", "swarm_manage", "invoke_subagent"]}), False),
        (Permissions(), True),
    ):
        plan = compile_plan(
            "agy", Settings(permissions=perms), Profile(name="r"), {}, deny_write=deny
        )
        assert DELEGATION.isdisjoint(plan.native)


# --- Task 5: AGY default model follows user settings.json without hardcoding ---


async def test_agy_models_and_session_follow_user_settings_without_hardcoding(
    paths, tmp_path, monkeypatch
):
    fake_home = tmp_path / "user-home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))

    agy = Agy(paths, "agt-model")
    raw_models = (
        "gemini-4-neon-high             Gemini 4 Neon (High)\n"
        "gemini-4-neon-xhigh            Gemini 4 Neon (XHigh)\n"
        "claude-opus-5-5-high           Claude Opus 5.5 (High)\n"
    )

    async def fake_command(*args):
        assert args == ("models",)
        return raw_models

    monkeypatch.setattr(agy, "command", fake_command)

    # 1. Missing settings.json -> falls back to first model (NOT hardcoded xhigh).
    res_none = await agy.models()
    assert [m["id"] for m in res_none["models"] if m["is_default"]] == ["gemini-4-neon-high"]

    # 2. User settings.json specifies model by display label (exact real AGY format).
    settings_path = fake_home / USER_SETTINGS
    settings_path.parent.mkdir(parents=True)
    settings_path.write_text(json.dumps({"model": "Gemini 4 Neon (XHigh)"}))
    res_label = await agy.models()
    assert [m["id"] for m in res_label["models"] if m["is_default"]] == ["gemini-4-neon-xhigh"]

    # 3. User switches settings.json to another model by ID -> follows dynamically.
    settings_path.write_text(json.dumps({"model": "claude-opus-5-5-high"}))
    res_id = await agy.models()
    assert [m["id"] for m in res_id["models"] if m["is_default"]] == ["claude-opus-5-5-high"]

    # 4. Corrupt / unknown settings.json -> graceful fallback to first model.
    settings_path.write_text("{broken json")
    res_bad = await agy.models()
    assert [m["id"] for m in res_bad["models"] if m["is_default"]] == ["gemini-4-neon-high"]
    settings_path.write_text(json.dumps({"model": "nonexistent-model"}))
    res_unknown = await agy.models()
    assert [m["id"] for m in res_unknown["models"] if m["is_default"]] == ["gemini-4-neon-high"]

    # 5. session() applies matched user default via session/set_model when plan.model is None
    #    on both session/new and session/resume, and never symlinks settings.json into isolated home.
    class FakeCli:
        def __init__(self, current_model: str):
            self.current_model = current_model
            self.calls: list[tuple[str, dict]] = []

        async def request(self, method: str, params: dict):
            self.calls.append((method, params))
            if method in ("session/new", "session/resume"):
                return {
                    "sessionId": params.get("sessionId") or "sid-1",
                    "models": {
                        "currentModelId": self.current_model,
                        "availableModels": [
                            {"modelId": "gemini-4-neon-high", "name": "Gemini 4 Neon (High)"},
                            {"modelId": "gemini-4-neon-xhigh", "name": "Gemini 4 Neon (XHigh)"},
                            {"modelId": "claude-opus-5-5-high", "name": "Claude Opus 5.5 (High)"},
                        ],
                    },
                }
            return {}

    settings_path.write_text(json.dumps({"model": "Gemini 4 Neon (XHigh)"}))
    default_plan = compile_plan("agy", Settings(), Profile(name="default"), {})
    assert default_plan.model is None

    cli_new = FakeCli("gemini-4-neon-high")
    assert await agy.session(cli_new, default_plan, None) == "sid-1"
    assert cli_new.calls[-1] == (
        "session/set_model",
        {"sessionId": "sid-1", "modelId": "gemini-4-neon-xhigh"},
    )

    cli_resume = FakeCli("gemini-4-neon-high")
    assert await agy.session(cli_resume, default_plan, "sid-1") == "sid-1"
    assert cli_resume.calls[-1] == (
        "session/set_model",
        {"sessionId": "sid-1", "modelId": "gemini-4-neon-xhigh"},
    )

    # Already on user default -> no redundant session/set_model.
    cli_same = FakeCli("gemini-4-neon-xhigh")
    await agy.session(cli_same, default_plan, None)
    assert [m for m, _ in cli_same.calls] == ["session/new"]

    # Explicit plan.model overrides user default.
    explicit_plan = compile_plan(
        "agy", Settings(), Profile(name="exp", models={"agy": "claude-opus-5-5-high"}), {}
    )
    cli_exp = FakeCli("gemini-4-neon-high")
    await agy.session(cli_exp, explicit_plan, None)
    assert cli_exp.calls[-1] == (
        "session/set_model",
        {"sessionId": "sid-1", "modelId": "claude-opus-5-5-high"},
    )

    # launch_config tracks user default change for plan.model=None, ignores it for explicit plan.model.
    lc_xhigh = agy.launch_config(default_plan, "sid-1")
    lc_exp_1 = agy.launch_config(explicit_plan, "sid-1")
    settings_path.write_text(json.dumps({"model": "Claude Opus 5.5 (High)"}))
    assert agy.launch_config(default_plan, "sid-1") != lc_xhigh
    assert agy.launch_config(explicit_plan, "sid-1") == lc_exp_1

    # Isolated home never links or copies settings.json.
    agy.prepare(default_plan)
    assert not (agy.home / USER_SETTINGS).exists()
    assert not (agy.home / USER_SETTINGS).is_symlink()
