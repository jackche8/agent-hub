import os
from pathlib import Path

import httpx
from conftest import ask, bridge

from agent_hub.logic.common import Paths


async def test_global_role_service(managed, console):
    folder = Path(os.environ["CLAUDE_CONFIG_DIR"]) / "agents"
    folder.mkdir(parents=True)
    for name in ("coder", "frontend", "reviewer", "private"):
        (folder / f"{name}.md").write_text(f"---\nname: {name}\n---\nOriginal")
    other = Paths(managed.project.parent / "B", managed.data)
    async with (
        bridge(managed) as one,
        bridge(other) as two,
        httpx.AsyncClient(base_url=console, trust_env=False) as http,
    ):
        imported = (await http.post("/api/operator/preset_import", json={})).json()
        assert len(imported["presets"]) == 4
        presets = (await ask(two, "hub", "preset_list"))["presets"]
        assert [p["label"] for p in presets] == ["编码员", "前端", "审查员"]
        assert all(p["scope"] == "global" for p in presets)
        pid = presets[1]["preset_id"]
        old = await ask(two, "agent", "create", "agy", preset_id=pid)
        assert not old["effective"]["mcp_servers"]
        update = {"preset_id": pid, "profile": {"name": "frontend", "system_prompt": "Chosen"}}
        rejected = await two.call_tool(
            "hub", {"op": "preset_update", "backend": "agy", "params": update}
        )
        assert rejected.structuredContent["error"]["code"] == "PRESET_SCOPE"
        local = await ask(two, "hub", "preset_import")
        assert [p["name"] for p in local["presets"]] == ["private"]
        assert set(local["skipped"]) == {"coder", "frontend", "reviewer"}
        assert (
            await http.post(
                "/api/operator/preset_update",
                json=update,
                headers={"Origin": "https://outside.invalid"},
            )
        ).status_code == 403
        assert (await http.post("/api/operator/preset_update", json=update)).is_success
        saved = await ask(two, "agent", "get", "agy", agent_id=old["agent_id"])
        assert saved["profile"]["system_prompt"] == "Original"
        for engine in ("agy", "codex"):
            new = await ask(two, "agent", "create", engine, preset_id=pid)
            assert new["profile"]["system_prompt"] == "Chosen"
            assert not new["effective"]["mcp_servers"]
            review = await ask(one, "agent", "create", engine, preset_id=presets[2]["preset_id"])
            tools = review["effective"]["mcp_tools"]["myai_tools"]
            assert "terminal_exec" in tools and "fs_write" not in tools and "file_edit" not in tools
        assert (await http.post("/api/operator/preset_delete", json={"preset_id": pid})).is_success
        assert pid not in {
            p["preset_id"] for p in (await ask(two, "hub", "preset_list"))["presets"]
        }
        assert (await ask(two, "agent", "get", "agy", agent_id=old["agent_id"]))[
            "profile"
        ] == saved["profile"]


async def test_shared_preset_crud(paths, console):
    async with (
        bridge(paths) as client,
        httpx.AsyncClient(base_url=console, trust_env=False) as http,
    ):
        assert {t.name for t in (await client.list_tools()).tools} == {
            "agent",
            "session",
            "mcp",
            "hub",
        }
        for engine in ("agy", "codex"):
            preset = await ask(client, "hub", "preset_create", engine, profile={"name": engine})
            pid = preset["preset_id"]
            profile = {"name": "edited", "system_prompt": "Use only selected tools"}
            r = await http.post(
                "/api/hub/preset_update",
                json={"backend": engine, "params": {"preset_id": pid, "profile": profile}},
            )
            assert r.json()["name"] == "edited"
            created = await ask(client, "agent", "create", engine, preset_id=pid, model="selected")
            assert created["profile"]["system_prompt"] == profile["system_prompt"]
            assert created["profile"]["models"][engine] == "selected"
            items = (await http.post("/api/agent/list", json={"backend": engine})).json()["agents"]
            assert [a["agent_id"] for a in items] == [created["agent_id"]]
            await ask(
                client, "hub", "preset_update", engine, preset_id=pid, profile={"name": "other"}
            )
            await ask(client, "hub", "preset_delete", engine, preset_id=pid)
            assert not (await ask(client, "hub", "preset_list", engine))["presets"]
            ops = (await ask(client, "agent", "help", engine))["operations"]
            assert ops["send"]["properties"]["interrupt"]["default"] is False


async def test_boundaries_and_global_ceiling(paths, console):
    b = Paths(paths.project.parent, paths.data)
    async with (
        bridge(paths) as one,
        bridge(b) as two,
        httpx.AsyncClient(base_url=console, trust_env=False) as http,
    ):
        config = {
            "settings": {"permissions": {"builtins": {"agy": ["search_web"]}, "mcp_servers": []}}
        }
        assert (
            await http.post(
                "/api/operator/settings",
                json=config,
                headers={"Origin": "https://elsewhere.invalid"},
            )
        ).status_code == 403
        assert (await http.post("/api/operator/settings", json=config)).is_success
        a = await ask(
            one, "agent", "create", permissions={"builtins": {"agy": ["search_web", "run_command"]}}
        )
        aid = a["agent_id"]
        assert a["effective"]["builtins"] == ["search_web"]
        assert (await ask(two, "hub", "settings"))["settings"]["permissions"] == config["settings"][
            "permissions"
        ] | {"mcp_tools": {}}
        for client, engine in ((two, "agy"), (one, "codex")):
            result = await client.call_tool(
                "agent", {"backend": engine, "op": "get", "params": {"agent_id": aid}}
            )
            assert result.isError
        assert (
            await one.call_tool("hub", {"op": "configure", "backend": "agy", "params": {}})
        ).isError
        await ask(one, "mcp", "restrict", agent_id=aid, permissions={"builtins": {"agy": []}})
        assert (await ask(one, "mcp", "status", agent_id=aid))["builtins"] == []
        assert (
            await http.post("/api/operator/settings", json={"settings": {"mcp_only": True}})
        ).is_success
        for engine in ("agy", "codex"):
            error = await one.call_tool("agent", {"op": "create", "backend": engine})
            assert error.structuredContent["error"]["code"] == "MYAI_REQUIRED"


async def test_background_cancel_and_rollback(paths):
    async with bridge(paths) as client:
        for backend in ("agy", "codex"):
            prompt = "  preserve this draft exactly  "
            job = await ask(client, "agent", "run", backend, prompt=prompt, wait=False)
            assert job["status"] == "running"
            ids = {k: job[k] for k in ("agent_id", "turn_id")}
            await ask(client, "agent", "cancel", backend, **ids)
            result = await ask(client, "agent", "wait", backend, **ids, timeout_sec=10)
            assert result["status"] == "cancelled"
            args = {"agent_id": ids["agent_id"]}
            items = (await ask(client, "agent", "messages", backend, **args))["items"]
            assert len(items) == 1 and items[0]["prompt"] == prompt
            assert (await ask(client, "session", "rollback", backend, **ids))["draft"] == prompt
            assert not (await ask(client, "agent", "messages", backend, **args))["items"]
            await ask(client, "session", "create", backend, **args)
            assert len((await ask(client, "session", "list", backend, **args))["items"]) == 2


async def test_operator_settings_survives_corrupt_catalog(paths):
    from contextlib import closing
    from unittest.mock import AsyncMock

    from agent_hub.biz.service import Service
    from agent_hub.biz.transport import http_app
    from agent_hub.logic.sessions import Sessions

    (paths.project / ".agents").mkdir(exist_ok=True)
    (paths.project / ".agents/mcp_config.json").write_text("{broken json")

    with closing(Sessions(paths)) as store:
        store.register(paths)
        service = Service(store, AsyncMock(return_value=True))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=http_app(service)), base_url="http://localhost"
        ) as http:
            res = await http.post("/api/operator/settings", json={})
            assert res.status_code == 200
            data = res.json()
            assert data["project"] == paths.project.name
            assert data["servers"] == []
            assert "settings" in data and "builtins" in data and "safe" in data
            assert data["catalog_error"]["code"] == "CATALOG"
            assert data["warnings"] and data["catalog_error"]["message"] in data["warnings"][0]

            # Updating global settings also succeeds despite broken project MCP config.
            upd = await http.post("/api/operator/settings", json={"settings": {"mode": "replace"}})
            assert upd.status_code == 200
            upd_data = upd.json()
            assert upd_data["settings"]["mode"] == "replace"
            assert upd_data["servers"] == []
            assert upd_data["catalog_error"]["code"] == "CATALOG"

            # Corrupt .mcp.json behaves the same way.
            (paths.project / ".agents/mcp_config.json").unlink()
            (paths.project / ".mcp.json").write_text("{bad")
            res2 = await http.post("/api/operator/settings", json={})
            assert res2.status_code == 200
            assert res2.json()["catalog_error"]["code"] == "CATALOG"
            assert res2.json()["servers"] == []


async def test_live_stream_cross_process_and_security_headers(paths, tmp_path, monkeypatch):
    import asyncio
    import stat
    import sys
    from contextlib import closing
    from unittest.mock import AsyncMock

    from agent_hub.biz.service import Service
    from agent_hub.biz.transport import http_app
    from agent_hub.logic.sessions import Sessions

    # Real cross-process worker launched by jobs.start() talks to a fake codex executable on PATH.
    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    release_file = tmp_path / "release-codex"
    codex_exe = fake_bin / "codex"
    codex_exe.write_text(
        "\n".join(
            [
                f"#!{sys.executable}",
                "import json, sys, time",
                "from pathlib import Path",
                f"release = Path({str(release_file)!r})",
                f"cwd = {str(paths.project)!r}",
                "def emit(obj): sys.stdout.write(json.dumps(obj) + '\\n'); sys.stdout.flush()",
                "for line in sys.stdin:",
                "    msg = json.loads(line)",
                "    m = msg.get('method')",
                "    if m == 'initialize':",
                "        emit({'id': msg['id'], 'result': {}})",
                "    elif m == 'thread/start':",
                "        emit({'id': msg['id'], 'result': {'thread': {'id': 'thr-xp'}, 'sandbox': {'type': 'workspaceWrite'}, 'cwd': cwd}})",
                "    elif m == 'turn/start':",
                "        emit({'id': msg['id'], 'result': {'turn': {'id': 'turn-xp'}}})",
                "        emit({'method': 'item/started', 'params': {'threadId': 'thr-xp', 'turnId': 'turn-xp', 'item': {'type': 'mcpToolCall', 'id': 't1', 'server': 'myai_tools', 'tool': 'fs_read', 'status': 'inProgress', 'arguments': {'path': 'README.md'}}}})",
                "        emit({'method': 'item/started', 'params': {'threadId': 'thr-xp', 'turnId': 'turn-xp', 'item': {'type': 'agentMessage', 'id': 'p1', 'text': '', 'phase': 'partial_answer'}}})",
                "        emit({'method': 'item/agentMessage/delta', 'params': {'threadId': 'thr-xp', 'turnId': 'turn-xp', 'itemId': 'p1', 'delta': '跨进程流式'}})",
                "        deadline = time.monotonic() + 10",
                "        while not release.exists():",
                "            if time.monotonic() > deadline: sys.exit(2)",
                "            time.sleep(0.02)",
                "        emit({'method': 'item/completed', 'params': {'threadId': 'thr-xp', 'turnId': 'turn-xp', 'item': {'type': 'agentMessage', 'id': 'p1', 'text': '跨进程流式', 'phase': 'partial_answer'}}})",
                "        emit({'method': 'item/completed', 'params': {'threadId': 'thr-xp', 'turnId': 'turn-xp', 'item': {'type': 'mcpToolCall', 'id': 't1', 'server': 'myai_tools', 'tool': 'fs_read', 'status': 'completed', 'arguments': {'path': 'README.md'}, 'result': {'ok': True}}}})",
                "        emit({'method': 'item/started', 'params': {'threadId': 'thr-xp', 'turnId': 'turn-xp', 'item': {'type': 'agentMessage', 'id': 'f1', 'text': '', 'phase': 'final_answer'}}})",
                "        emit({'method': 'item/agentMessage/delta', 'params': {'threadId': 'thr-xp', 'turnId': 'turn-xp', 'itemId': 'f1', 'delta': '最终结论'}})",
                "        emit({'method': 'item/completed', 'params': {'threadId': 'thr-xp', 'turnId': 'turn-xp', 'item': {'type': 'agentMessage', 'id': 'f1', 'text': '最终结论', 'phase': 'final_answer'}}})",
                "        emit({'method': 'turn/completed', 'params': {'threadId': 'thr-xp', 'turn': {'id': 'turn-xp', 'status': 'completed'}}})",
                "        break",
            ]
        )
    )
    codex_exe.chmod(codex_exe.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{fake_bin}{os.pathsep}{os.environ['PATH']}")

    with closing(Sessions(paths)) as store:
        store.register(paths)
        service = Service(store, AsyncMock(return_value=True))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=http_app(service)), base_url="http://localhost"
        ) as http:
            create_resp = await http.post(
                "/api/agent/create", json={"backend": "codex", "params": {"name": "CrossProc"}}
            )
            assert create_resp.status_code == 200
            # Decision #19: CSP allows self + https images only (no http:/data:), and sets Referrer-Policy.
            csp = create_resp.headers["content-security-policy"]
            assert "default-src 'self'" in csp
            assert "img-src 'self' https:" in csp
            assert "http:" not in csp and "data:" not in csp
            assert create_resp.headers["referrer-policy"] == "no-referrer"

            created = create_resp.json()
            aid = created["agent_id"]
            assert created["last_finished_at"] is None and created["active_started_at"] is None

            sent = (
                await http.post(
                    "/api/agent/send",
                    json={
                        "backend": "codex",
                        "params": {"agent_id": aid, "prompt": "go", "wait": False},
                    },
                )
            ).json()
            tid = sent["turn_id"]
            assert sent["status"] == "running"

            try:
                # Poll service HTTP until the separate OS worker writes live progress into SQLite.
                msg = None
                async with asyncio.timeout(10):
                    while True:
                        cur = (
                            await http.post(
                                "/api/agent/messages",
                                json={
                                    "backend": "codex",
                                    "params": {"agent_id": aid, "turn_id": tid},
                                },
                            )
                        ).json()["items"][0]
                        if cur["answer"] == "跨进程流式" and cur["trace"]:
                            msg = cur
                            break
                        await asyncio.sleep(0.02)

                assert msg["status"] == "running"
                assert (
                    msg["trace"][0]["id"] == "t1"
                    and msg["trace"][0]["tool"] == "fs_read"
                    and msg["trace"][0]["status"] == "running"
                )
                listed = (await http.post("/api/agent/list", json={"backend": "codex"})).json()[
                    "agents"
                ][0]
                got = (
                    await http.post(
                        "/api/agent/get", json={"backend": "codex", "params": {"agent_id": aid}}
                    )
                ).json()
                assert listed["status"] == "running" and got["status"] == "running"
                assert listed["active_started_at"] == msg["created_at"] == got["active_started_at"]
                assert listed["last_finished_at"] is None and got["last_finished_at"] is None

                # MCP agent.wait contract unchanged: still returns running status before completion.
                waiting = await service.agent_wait("codex", aid, tid, timeout_sec=0.05)
                assert waiting == {
                    "agent_id": aid,
                    "turn_id": tid,
                    "status": "running",
                    "source": "console",
                }
            finally:
                release_file.write_text("go")

            final = await service.agent_wait("codex", aid, tid, timeout_sec=10)
            assert final["status"] == "completed" and final["answer"] == "最终结论"
            assert [(t["id"], t["kind"], t["status"]) for t in final["trace"]] == [
                ("t1", "mcpToolCall", "completed"),
                ("p1", "message", "completed"),
            ]
            assert final["trace"][1]["output"] == "跨进程流式"

            listed_done = (await http.post("/api/agent/list", json={"backend": "codex"})).json()[
                "agents"
            ][0]
            got_done = (
                await http.post(
                    "/api/agent/get", json={"backend": "codex", "params": {"agent_id": aid}}
                )
            ).json()
            assert (
                listed_done["active_started_at"] is None and got_done["active_started_at"] is None
            )
            assert (
                listed_done["last_finished_at"]
                == final["finished_at"]
                == got_done["last_finished_at"]
            )
