import asyncio
import json
import os
from pathlib import Path

import httpx
import pytest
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
            if backend == "agy":
                # Decision #26: AGY no longer forks per turn or supports rollback.
                rejected = await client.call_tool(
                    "session", {"op": "rollback", "backend": "agy", "params": ids}
                )
                assert rejected.isError
                assert rejected.structuredContent["error"]["code"] == "ROLLBACK_UNAVAILABLE"
                assert len((await ask(client, "agent", "messages", backend, **args))["items"]) == 1
            else:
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
                "    elif m == 'skills/extraRoots/set':",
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
        try:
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
                    # Poll service HTTP until live in-memory projection updates via resident CLI.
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
                    listed_payload = (
                        await http.post("/api/agent/list", json={"backend": "codex"})
                    ).json()
                    assert "boot_id" in listed_payload and isinstance(
                        listed_payload["sync_seq"], int
                    )
                    listed = listed_payload["agents"][0]
                    got = (
                        await http.post(
                            "/api/agent/get",
                            json={"backend": "codex", "params": {"agent_id": aid}},
                        )
                    ).json()
                    assert "boot_id" in got and isinstance(got["sync_seq"], int)
                    assert listed["status"] == "running" and got["status"] == "running"
                    assert (
                        listed["active_started_at"] == msg["created_at"] == got["active_started_at"]
                    )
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

                listed_done = (
                    await http.post("/api/agent/list", json={"backend": "codex"})
                ).json()["agents"][0]
                got_done = (
                    await http.post(
                        "/api/agent/get", json={"backend": "codex", "params": {"agent_id": aid}}
                    )
                ).json()
                assert (
                    listed_done["active_started_at"] is None
                    and got_done["active_started_at"] is None
                )
                assert (
                    listed_done["last_finished_at"]
                    == final["finished_at"]
                    == got_done["last_finished_at"]
                )
        finally:
            await service.runner.shutdown(grace_sec=0.2)


async def test_http_sse_internal_routes_idle_reap_and_cancel_during_finalizing(
    paths, tmp_path, monkeypatch
):
    import asyncio
    import json
    import socket
    import stat
    import sys
    from contextlib import closing
    from unittest.mock import AsyncMock

    from agent_hub.biz.events import EventBus
    from agent_hub.biz.runner import Runner
    from agent_hub.biz.service import Service
    from agent_hub.biz.transport import http_app
    from agent_hub.logic.sessions import Sessions
    from agent_hub.logic.workspace import Probe

    # Fake AGY CLI supporting multi-turn resident execution + session/cancel.
    fake_bin = tmp_path / "fake-agy-bin"
    fake_bin.mkdir()
    agy_exe = fake_bin / "agy"
    agy_exe.write_text(
        "\n".join(
            [
                f"#!{sys.executable}",
                "import json, sys, threading",
                "cancel_ev = threading.Event()",
                "lock = threading.Lock()",
                "def emit(obj):",
                "    with lock:",
                "        sys.stdout.write(json.dumps(obj) + '\\n')",
                "        sys.stdout.flush()",
                "def handle_prompt(mid, sid, text):",
                "    if text == 'slow-cancel':",
                "        emit({'jsonrpc': '2.0', 'method': 'session/update', 'params': {'sessionId': sid, 'update': {'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': 'halfway'}}}})",
                "        cancel_ev.wait(timeout=10)",
                "        emit({'jsonrpc': '2.0', 'id': mid, 'result': {'stopReason': 'cancelled'}})",
                "        return",
                "    emit({'jsonrpc': '2.0', 'method': 'session/update', 'params': {'sessionId': sid, 'update': {'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': 'hello:' + text}}}})",
                "    emit({'jsonrpc': '2.0', 'id': mid, 'result': {'stopReason': 'end_turn'}})",
                "for raw in sys.stdin:",
                "    msg = json.loads(raw)",
                "    m = msg.get('method')",
                "    mid = msg.get('id')",
                "    params = msg.get('params') or {}",
                "    if m == 'initialize':",
                "        emit({'jsonrpc': '2.0', 'id': mid, 'result': {'agentCapabilities': {}}})",
                "    elif m == 'session/new':",
                "        emit({'jsonrpc': '2.0', 'id': mid, 'result': {'sessionId': 's-e2e'}})",
                "        emit({'jsonrpc': '2.0', 'method': 'session/update', 'params': {'sessionId': 's-e2e', 'update': {'sessionUpdate': 'available_commands_update', 'availableCommands': [{'name': 'compact'}]}}})",
                "    elif m == 'session/resume':",
                "        emit({'jsonrpc': '2.0', 'id': mid, 'result': {'sessionId': params['sessionId']}})",
                "    elif m == 'session/prompt':",
                "        text = params['prompt'][0]['text']",
                "        threading.Thread(target=handle_prompt, args=(mid, params['sessionId'], text), daemon=True).start()",
                "    elif m == 'session/cancel':",
                "        cancel_ev.set()",
            ]
        )
    )
    agy_exe.chmod(agy_exe.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{fake_bin}{os.pathsep}{os.environ['PATH']}")

    # Real loopback uvicorn server on ephemeral port with fake clock for instant idle reap.
    clock_now = [100.0]
    compare_entered = asyncio.Event()
    compare_release = asyncio.Event()

    async def fake_snap(_p):
        return Probe()

    async def controlled_compare(_p, _before):
        compare_entered.set()
        await compare_release.wait()
        return None, None

    with closing(Sessions(paths)) as store:
        store.register(paths)
        events = EventBus()
        runner = Runner(
            events,
            idle_minutes=1,
            clock=lambda: clock_now[0],
            snapshot_fn=fake_snap,
            compare_fn=controlled_compare,
        )
        service = Service(store, AsyncMock(return_value=True), runner=runner, events=events)
        app = http_app(service)

        import uvicorn

        sock = socket.create_server(("127.0.0.1", 0))
        port = sock.getsockname()[1]

        class _TestServer(uvicorn.Server):
            def handle_exit(self, sig, frame):
                runner.begin_shutdown()
                super().handle_exit(sig, frame)

        server = _TestServer(
            uvicorn.Config(app, log_level="warning", timeout_graceful_shutdown=5, access_log=False)
        )
        srv_task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            async with httpx.AsyncClient(
                base_url=f"http://127.0.0.1:{port}", trust_env=False
            ) as http:
                for _ in range(50):
                    try:
                        h = await http.get("/api/health")
                        if h.status_code == 200:
                            break
                    except httpx.ConnectError:
                        await asyncio.sleep(0.02)

                health = (await http.get("/api/health")).json()
                assert health["status"] == "ok" and health["pending_finishes"] == 0
                assert health["draining"] is False and health["pooled_processes"] == 0

                # Token file written atomically with 0o600 permissions.
                token_path = paths.data / "service.token"
                assert token_path.is_file()
                assert (token_path.stat().st_mode & 0o777) == 0o600
                token = token_path.read_text()

                # /internal/* rejects bad token (403) and missing/unregistered X-Agent-Project (403).
                bad_tok = await http.post(
                    "/internal/mcp/agent/list",
                    json={"backend": "agy"},
                    headers={"X-Agent-Token": "wrong", "X-Agent-Project": paths.key},
                )
                assert bad_tok.status_code == 403
                assert bad_tok.json()["error"]["code"] == "INVALID_TOKEN"

                no_proj = await http.post(
                    "/internal/mcp/agent/list",
                    json={"backend": "agy"},
                    headers={"X-Agent-Token": token},
                )
                assert no_proj.status_code == 403
                assert no_proj.json()["error"]["code"] == "PROJECT_NOT_REGISTERED"

                # Operator domain is strictly forbidden on /internal/mcp/*.
                op_bad = await http.post(
                    "/internal/mcp/operator/settings",
                    json={},
                    headers={"X-Agent-Token": token, "X-Agent-Project": paths.key},
                )
                assert op_bad.status_code == 400
                assert op_bad.json()["error"]["code"] == "INVALID_OPERATION"

                # Create agent via /internal/mcp/agent/create and open live SSE stream.
                created = (
                    await http.post(
                        "/internal/mcp/agent/create",
                        json={"backend": "agy", "params": {"name": "E2E"}},
                        headers={"X-Agent-Token": token, "X-Agent-Project": paths.key},
                    )
                ).json()
                aid = created["agent_id"]

                # Send via HTTP, receive live SSE connected -> turn.started -> turn.delta -> turn.finished!
                seen_sse: list[tuple[str, dict]] = []
                sse_connected = asyncio.Event()
                sse_done = asyncio.Event()

                async def listen_sse():
                    async with http.stream(
                        "GET", f"/api/events?project={paths.key}&agent_id={aid}"
                    ) as resp:
                        assert resp.status_code == 200
                        assert resp.headers["cache-control"] == "no-cache"
                        ev_name = None
                        async for line in resp.aiter_lines():
                            if line.startswith("event: "):
                                ev_name = line[7:]
                            elif line.startswith("data: ") and ev_name:
                                data = json.loads(line[6:])
                                seen_sse.append((ev_name, data))
                                if ev_name == "connected":
                                    sse_connected.set()
                                elif ev_name == "turn.finished":
                                    sse_done.set()
                                    return
                                ev_name = None

                sse_task = asyncio.create_task(listen_sse())
                await asyncio.wait_for(sse_connected.wait(), timeout=2.0)

                sent = await http.post(
                    "/api/agent/send",
                    json={
                        "backend": "agy",
                        "params": {"agent_id": aid, "prompt": "world", "wait": True},
                    },
                )
                assert sent.status_code == 200
                assert sent.json()["status"] == "completed"
                assert sent.json()["answer"] == "hello:world"
                await asyncio.wait_for(sse_task, timeout=2.0)

                ev_names = [n for n, _ in seen_sse]
                assert "connected" in ev_names
                assert "turn.started" in ev_names
                assert "turn.delta" in ev_names
                assert "turn.finished" in ev_names
                assert (await http.get("/api/health")).json()["pooled_processes"] == 1

                # Cancel a running turn cleanly over real HTTP.
                slow = (
                    await http.post(
                        "/api/agent/send",
                        json={
                            "backend": "agy",
                            "params": {"agent_id": aid, "prompt": "slow-cancel", "wait": False},
                        },
                    )
                ).json()
                # Wait briefly until live projection receives partial chunk "halfway".
                async with asyncio.timeout(5.0):
                    while True:
                        cur = (
                            await http.post(
                                "/api/agent/messages",
                                json={
                                    "backend": "agy",
                                    "params": {"agent_id": aid, "turn_id": slow["turn_id"]},
                                },
                            )
                        ).json()["items"][0]
                        if cur["answer"] == "halfway":
                            break
                        await asyncio.sleep(0.02)

                cancel_res = await http.post(
                    "/api/agent/cancel",
                    json={
                        "backend": "agy",
                        "params": {"agent_id": aid, "turn_id": slow["turn_id"]},
                    },
                )
                assert cancel_res.status_code == 200
                waited = (
                    await http.post(
                        "/api/agent/wait",
                        json={
                            "backend": "agy",
                            "params": {
                                "agent_id": aid,
                                "turn_id": slow["turn_id"],
                                "timeout_sec": 5,
                            },
                        },
                    )
                ).json()
                assert waited["status"] == "cancelled"
                assert waited["answer"] == "halfway"

                # Cancel arriving AFTER turn got completed result (during FINALIZING compare) MUST NOT
                # rewrite completed -> cancelled or lose the answer!
                with store.write():
                    store.db.execute(
                        "UPDATE agents SET config=json_set(config,'$.deny_write',json('true')) WHERE agent_id=?",
                        (aid,),
                    )
                fin_send = (
                    await http.post(
                        "/api/agent/send",
                        json={
                            "backend": "agy",
                            "params": {"agent_id": aid, "prompt": "keep-answer", "wait": False},
                        },
                    )
                ).json()
                await asyncio.wait_for(compare_entered.wait(), timeout=2.0)
                assert runner.slot((paths.key, aid)).state == "FINALIZING"
                # R2-2: cancel during FINALIZING must NOT abort finalization or rewrite completed -> cancelled.
                late_cancel = await http.post(
                    "/api/agent/cancel",
                    json={
                        "backend": "agy",
                        "params": {"agent_id": aid, "turn_id": fin_send["turn_id"]},
                    },
                )
                assert late_cancel.status_code == 200
                assert runner.slot((paths.key, aid)).state == "FINALIZING"
                compare_release.set()
                fin_waited = (
                    await http.post(
                        "/api/agent/wait",
                        json={
                            "backend": "agy",
                            "params": {
                                "agent_id": aid,
                                "turn_id": fin_send["turn_id"],
                                "timeout_sec": 5,
                            },
                        },
                    )
                ).json()
                assert fin_waited["status"] == "completed"
                assert fin_waited["answer"] == "hello:keep-answer"

                # Real stdio MCP thin shell (`agent-hub mcp --port ... --no-autostart`) drives the
                # SAME resident CLI over /internal/mcp/agent/send while SSE receives the live turn!
                mcp_sse: list[str] = []
                mcp_sse_ready = asyncio.Event()

                async def listen_mcp_sse():
                    async with http.stream(
                        "GET", f"/api/events?project={paths.key}&agent_id={aid}"
                    ) as resp:
                        ev_name = None
                        async for line in resp.aiter_lines():
                            if line.startswith("event: "):
                                ev_name = line[7:]
                            elif line.startswith("data: ") and ev_name:
                                mcp_sse.append(ev_name)
                                if ev_name == "connected":
                                    mcp_sse_ready.set()
                                elif ev_name == "turn.finished":
                                    return
                                ev_name = None

                mcp_sse_task = asyncio.create_task(listen_mcp_sse())
                await asyncio.wait_for(mcp_sse_ready.wait(), timeout=2.0)
                async with bridge(paths, port=port) as mcp_client:
                    mcp_res = await ask(
                        mcp_client, "agent", "send", "agy", agent_id=aid, prompt="from-mcp"
                    )
                assert mcp_res["status"] == "completed"
                assert mcp_res["answer"] == "hello:from-mcp"
                assert mcp_res["source"] == "mcp"
                await asyncio.wait_for(mcp_sse_task, timeout=2.0)
                assert "turn.delta" in mcp_sse and "turn.finished" in mcp_sse

                # Idle reap closes resident CLI once fake clock exceeds idle_minutes (60s).
                clock_now[0] += 61.0
                assert await runner.reap_idle_once() == 1
                assert (await http.get("/api/health")).json()["pooled_processes"] == 0

                # Admin drain / resume returns 503 SERVICE_DRAINING on all new mutations (send/create/settings)
                # while allowing read-only queries, health, and agent/cancel.
                dr = await http.post("/internal/admin/drain", headers={"X-Agent-Token": token})
                assert dr.status_code == 200 and dr.json()["draining"] is True
                blocked = await http.post(
                    "/api/agent/send",
                    json={"backend": "agy", "params": {"agent_id": aid, "prompt": "x"}},
                )
                assert blocked.status_code == 503
                assert blocked.json()["error"]["code"] == "SERVICE_DRAINING"
                blocked_create = await http.post(
                    "/api/agent/create",
                    json={"backend": "agy", "params": {"name": "BlockedDuringDrain"}},
                )
                assert blocked_create.status_code == 503
                assert blocked_create.json()["error"]["code"] == "SERVICE_DRAINING"
                read_ok = await http.post("/api/agent/list", json={"backend": "agy"})
                assert read_ok.status_code == 200
                resumed = await http.post(
                    "/internal/admin/resume", headers={"X-Agent-Token": token}
                )
                assert resumed.status_code == 200 and resumed.json()["draining"] is False
        finally:
            compare_release.set()
            runner.begin_shutdown()
            server.should_exit = True
            await asyncio.wait_for(srv_task, timeout=5.0)
            sock.close()


async def test_serve_lock_prevents_second_instance(paths, console):
    import socket
    import subprocess
    import sys

    from conftest import TEST_ENTRY

    # console fixture already holds <paths.data>/serve.lock and wrote service.token.
    token_path = paths.data / "service.token"
    assert token_path.is_file()
    original_token = token_path.read_text()

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        other_port = sock.getsockname()[1]

    env = {k: v for k, v in os.environ.items() if k != "AGENT_HUB_CHILD"}
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            TEST_ENTRY,
            "serve",
            "--project",
            str(paths.project),
            "--port",
            str(other_port),
            "--data-dir",
            str(paths.data),
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert proc.returncode != 0
    assert "SERVICE_ALREADY_RUNNING" in (proc.stderr + proc.stdout)
    # Failed second instance must NEVER overwrite service.token!
    assert token_path.read_text() == original_token


async def test_sse_browser_teardown_under_half_second(page, console, tmp_path):
    """Real browser with open EventSource('/api/events'): SIGTERM teardown finishes in < 0.5s."""
    import signal
    import socket
    import subprocess
    import sys
    import time

    from conftest import TEST_ENTRY

    sse_project = tmp_path / "sse_proj"
    sse_project.mkdir()
    sse_state = tmp_path / "sse_state"
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]

    env = {k: v for k, v in os.environ.items() if k != "AGENT_HUB_CHILD"}
    proc = subprocess.Popen(
        [
            sys.executable,
            "-c",
            TEST_ENTRY,
            "serve",
            "--project",
            str(sse_project),
            "--port",
            str(port),
            "--data-dir",
            str(sse_state),
        ],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    url = f"http://127.0.0.1:{port}"
    try:
        for _ in range(100):
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                    break
            except OSError:
                time.sleep(0.05)
        else:
            raise AssertionError("Console failed to start")

        await page.goto(url)
        # Open an active long-lived SSE stream in Chromium and wait for the `connected` frame.
        connected = await page.evaluate(
            """() => new Promise((resolve, reject) => {
                const es = new EventSource('/api/events');
                window.__testEs = es;
                es.addEventListener('connected', (ev) => resolve(JSON.parse(ev.data)));
                es.onerror = () => {};
                setTimeout(() => reject(new Error('SSE connected timeout')), 5000);
            })"""
        )
        assert "boot_id" in connected and isinstance(connected["seq"], int)

        # Send SIGTERM while EventSource is still open in Chromium: _HubServer.handle_exit()
        # triggers runner.begin_shutdown() -> events.close_all(), exiting well under 0.5s (no 5s stall!).
        t0 = time.monotonic()
        proc.terminate()
        rc = proc.wait(timeout=6.0)
        teardown_sec = time.monotonic() - t0
        # Uvicorn's capture_signals() re-raises SIGTERM after graceful lifespan shutdown completes.
        assert rc in (0, -signal.SIGTERM)
        assert teardown_sec < 0.5, f"SSE server teardown took {teardown_sec:.3f}s (expected < 0.5s)"
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5.0)

    # Also leave an active EventSource('/api/events') open on the `console` fixture so pytest
    # teardown itself (console SIGTERM before page close) is verified < 0.5s in --durations.
    await page.goto(console)
    live = await page.evaluate(
        """() => new Promise((resolve, reject) => {
            const es = new EventSource('/api/events');
            window.__consoleEs = es;
            es.addEventListener('connected', (ev) => resolve(JSON.parse(ev.data)));
            es.onerror = () => {};
            setTimeout(() => reject(new Error('Console SSE connected timeout')), 5000);
        })"""
    )
    assert "boot_id" in live and isinstance(live["seq"], int)


async def test_worker_migration_stub_reports_upgrade_required(paths):
    """Legacy worker.py stub immediately fails the turn with UPGRADE_REQUIRED and exits cleanly."""
    import subprocess
    import sys
    from contextlib import closing

    from agent_hub.logic.sessions import Sessions

    with closing(Sessions(paths)) as store:
        aid = store.create("Old", {"backend": "codex"})["agent_id"]
        with store.write():
            tid = store.reserve(aid, "hello", "send", source="mcp")

    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "agent_hub.biz.worker",
            str(paths.project),
            str(paths.data),
            aid,
            tid,
        ],
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert proc.returncode == 0
    with closing(Sessions(paths)) as store:
        turn = store.turn(aid, tid)
        assert turn["status"] == "error"
        assert turn["error"]["code"] == "UPGRADE_REQUIRED"
        assert "MCP" in turn["error"]["message"]


async def test_mcp_bridge_b1_b7_auth_retry_autostart_timeouts_and_no_proxy(
    paths, tmp_path, monkeypatch
):
    """B1 (no replay on ReadTimeout/RemoteProtocolError) & B7 (auth/register 1x retry, autostart gates, timeouts, trust_env=False)."""
    from agent_hub.biz.mcp_bridge import DEFAULT_PORT, McpBridge, read_timeout_for

    # 1. Dynamic timeout tiers (§6.3).
    assert read_timeout_for("agent", "send", {"timeout_sec": 120}) == 180.0
    assert read_timeout_for("agent", "send", {"timeout_sec": 10}) == 120.0
    assert read_timeout_for("agent", "send", {"wait": False, "timeout_sec": 300}) == 90.0
    assert read_timeout_for("agent", "run", {"wait": True, "timeout_sec": 200}) == 260.0
    assert read_timeout_for("session", "compact", {"timeout_sec": 90}) == 150.0
    assert read_timeout_for("session", "compact", {"wait": False}) == 90.0
    assert read_timeout_for("agent", "wait", {"timeout_sec": 100}) == 130.0
    assert read_timeout_for("agent", "wait", {"timeout_sec": 10}) == 90.0
    for dom, op in (
        ("hub", "preset_create"),
        ("hub", "preset_update"),
        ("hub", "preset_import"),
        ("hub", "usage"),
        ("hub", "models"),
        ("session", "rollback"),
        ("mcp", "tools"),
    ):
        assert read_timeout_for(dom, op, {}) == 90.0
    assert read_timeout_for("agent", "list", {}) == 30.0

    # 2. Custom --data-dir, non-4320 port, or --no-autostart strictly disable autostart.
    started_calls = 0

    async def fake_start():
        nonlocal started_calls
        started_calls += 1

    default_dir = tmp_path / "default-state"
    default_dir.mkdir()
    custom_dir = tmp_path / "custom-state"
    custom_dir.mkdir()
    for kwargs in (
        {"data_dir": custom_dir, "port": DEFAULT_PORT, "autostart": True},
        {"data_dir": default_dir, "port": 4999, "autostart": True},
        {"data_dir": default_dir, "port": DEFAULT_PORT, "autostart": False},
    ):
        mb = McpBridge(
            paths.project,
            default_data_dir=default_dir,
            start_service=fake_start,
            **kwargs,
        )
        res = await mb.call("agent", "list", "agy", {})
        assert res["status"] == "error" and res["error"]["code"] == "SERVICE_UNREACHABLE"
    assert started_calls == 0

    # 3. Default port + default data-dir + autostart=True starts service on missing token & ConnectError,
    #    rotates token 1x on 403 INVALID_TOKEN, re-registers 1x on 403 PROJECT_NOT_REGISTERED.
    state = {
        "running": False,
        "token": "tok-v1",
        "registered": False,
        "posts": [],
        "fail_mode": None,
    }

    async def start_daemon():
        nonlocal started_calls
        started_calls += 1
        state["running"] = True
        (default_dir / "service.token").write_text(state["token"], encoding="utf-8")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/health":
            if not state["running"]:
                raise httpx.ConnectError("down", request=request)
            return httpx.Response(200, json={"status": "ok"})
        if not state["running"]:
            raise httpx.ConnectError("down", request=request)
        state["posts"].append((request.url.path, request.headers.get("X-Agent-Token")))
        if state["fail_mode"] == "read_timeout":
            raise httpx.ReadTimeout("slow", request=request)
        if state["fail_mode"] == "remote_proto":
            raise httpx.RemoteProtocolError("drop", request=request)
        if state.get("rotate_on_next"):
            state["token"] = state.pop("rotate_on_next")
            (default_dir / "service.token").write_text(state["token"], encoding="utf-8")
        if request.headers.get("X-Agent-Token") != state["token"]:
            return httpx.Response(
                403, json={"status": "error", "error": {"code": "INVALID_TOKEN", "message": "old"}}
            )
        if request.url.path == "/internal/mcp/register":
            state["registered"] = True
            return httpx.Response(200, json={"key": "proj-key", "name": "A"})
        if not state["registered"] or request.headers.get("X-Agent-Project") != "proj-key":
            return httpx.Response(
                403,
                json={
                    "status": "error",
                    "error": {"code": "PROJECT_NOT_REGISTERED", "message": "gone"},
                },
            )
        return httpx.Response(200, json={"agents": []})

    transport = httpx.MockTransport(handler)
    mb = McpBridge(
        paths.project,
        default_dir,
        port=DEFAULT_PORT,
        autostart=True,
        default_data_dir=default_dir,
        transport=transport,
        start_service=start_daemon,
        health_poll_interval=0.01,
    )
    # Missing token -> autostart -> register -> list succeeds.
    first = await mb.call("agent", "list", "agy", {})
    assert first == {"agents": []}
    assert started_calls == 1

    # Simulate daemon restart with rotated token while bridge was idle (ConnectError -> autostart -> new token).
    state["running"] = False
    state["token"] = "tok-v2"
    after_down = await mb.call("agent", "list", "agy", {})
    assert after_down == {"agents": []}
    assert started_calls == 2

    # Simulate in-flight live token rotation -> first POST with tok-v2 gets 403 INVALID_TOKEN,
    # daemon has written tok-v3 to disk, bridge re-reads & retries 1x!
    state["rotate_on_next"] = "tok-v3"
    before_posts = len(state["posts"])
    after_rot = await mb.call("agent", "list", "agy", {})
    assert after_rot == {"agents": []}
    assert len(state["posts"]) == before_posts + 2

    # Simulate project registry lost -> 403 PROJECT_NOT_REGISTERED -> re-register & retry 1x.
    state["registered"] = False
    before_posts = len(state["posts"])
    after_rereg = await mb.call("agent", "list", "agy", {})
    assert after_rereg == {"agents": []}
    assert len(state["posts"]) == before_posts + 3  # 403 -> /register -> retry 200

    # 4. B1: ReadTimeout & RemoteProtocolError NEVER replay (exactly 1 POST each!).
    for mode, expected_code in (
        ("read_timeout", "SERVICE_TIMEOUT"),
        ("remote_proto", "SERVICE_UNREACHABLE"),
    ):
        state["fail_mode"] = mode
        before_posts = len(state["posts"])
        err = await mb.call("agent", "send", "agy", {"agent_id": "a1", "prompt": "hi"})
        assert err["status"] == "error" and err["error"]["code"] == expected_code
        assert len(state["posts"]) == before_posts + 1, f"{mode} must NEVER replay"
    state["fail_mode"] = None

    # 5. trust_env=False ignores HTTP_PROXY/HTTPS_PROXY against real loopback serve.
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
    async with bridge(paths) as client:
        listed = await ask(client, "agent", "list", "agy")
        assert listed["agents"] == []


# ------------------------------------------------------------------
# R2 review regressions: real Service/HTTP -> Runner -> Rpc -> fake CLI/MCP -> SQLite
# ------------------------------------------------------------------

_R2_MCP_SERVER_SCRIPT = r"""
import json, os, sys, time
from pathlib import Path

tools = json.loads(os.environ["FAKE_MCP_TOOLS"])
gate_dir = os.environ.get("FAKE_MCP_GATE_DIR")
gate_name = os.environ.get("FAKE_MCP_GATE_NAME")
seq_dir = os.environ.get("FAKE_MCP_SEQ_DIR")
log_file = os.environ.get("FAKE_MCP_LOG")


def log(msg):
    if log_file:
        with Path(log_file).open("a", encoding="utf-8") as fh:
            fh.write(msg + "\n")


for raw in sys.stdin:
    req = json.loads(raw)
    method = req.get("method")
    mid = req.get("id")
    if method == "initialize":
        proto = (req.get("params") or {}).get("protocolVersion", "2024-11-05")
        resp = {
            "jsonrpc": "2.0",
            "id": mid,
            "result": {
                "protocolVersion": proto,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "fake-mcp", "version": "0.1"},
            },
        }
        print(json.dumps(resp), flush=True)
    elif method == "tools/list":
        log("tools/list:" + ",".join(t["name"] for t in tools))
        if gate_dir and gate_name:
            gd = Path(gate_dir)
            (gd / gate_name).touch()
            end = time.monotonic() + 8.0
            while not (gd / f"{gate_name}-ok").exists() and time.monotonic() < end:
                time.sleep(0.002)
        elif seq_dir:
            sd = Path(seq_dir)
            n = 1
            while True:
                marker = sd / f"probe-{n}"
                try:
                    fd = os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                    os.close(fd)
                    break
                except FileExistsError:
                    n += 1
            end = time.monotonic() + 8.0
            while not (sd / f"probe-{n}-ok").exists() and time.monotonic() < end:
                time.sleep(0.002)
        print(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"tools": tools}}), flush=True)
"""

_R2_CLI_SCRIPT = r"""
import json, os, sys, time
from pathlib import Path

root = Path(os.environ["R2_GATE_DIR"])
mode = os.environ.get("R2_CLI_MODE", "normal")
is_agy = Path(sys.argv[0]).name == "agy"
active_sid = os.environ.get("R2_INIT_SID", f"s-{os.getpid()}")
active_tid = os.environ.get("R2_INIT_TID", f"h-{os.getpid()}")
turn_num = 0


def emit(obj):
    print(json.dumps(obj), flush=True)


def note(line):
    with (root / "cli.log").open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def gate(name):
    (root / name).touch()
    end = time.monotonic() + 8.0
    while not (root / f"{name}-ok").exists() and time.monotonic() < end:
        time.sleep(0.002)


for raw in sys.stdin:
    req = json.loads(raw)
    method = req["method"]
    params = req.get("params") or {}
    note(method)

    def reply(res):
        emit({"id": req["id"], "result": res})

    if method == "initialize":
        reply({"agentCapabilities": {}})
    elif method == "skills/extraRoots/set":
        reply({})
    elif method == "session/set_model":
        reply({})
    elif method == "session/new":
        reply({"sessionId": active_sid})
    elif method == "session/resume":
        if mode == "wrong_resume":
            reply({"sessionId": "s-wrong-other"})
        else:
            active_sid = params.get("sessionId") or active_sid
            reply({"sessionId": active_sid})
    elif method == "session/prompt":
        sid = params["sessionId"]
        emit(
            {
                "method": "session/update",
                "params": {
                    "sessionId": sid,
                    "update": {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"text": f"reply:{sid}"},
                    },
                },
            }
        )
        reply({"stopReason": "end_turn"})
    elif method in ("thread/start", "thread/resume", "thread/fork"):
        sb = "workspaceWrite" if params.get("sandbox") == "workspace-write" else "readOnly"
        if method == "thread/fork":
            if mode == "fork_gate":
                gate("fork")
            reply({"thread": {"id": f"fork-{os.getpid()}", "turns": []}, "sandbox": {"type": sb}})
        elif method == "thread/resume":
            active_tid = params["threadId"]
            reply({"thread": {"id": active_tid}, "sandbox": {"type": sb}})
        else:
            if mode == "bind_session_gate":
                gate("thread_start")
            reply({"thread": {"id": active_tid}, "sandbox": {"type": sb}})
    elif method == "turn/start":
        turn_num += 1
        tid = f"t{turn_num}"
        if mode == "bind_turn_gate" and turn_num == 2:
            gate("turn_start")
        reply({"turn": {"id": tid}})
        emit({"method": "turn/started", "params": {"threadId": active_tid, "turn": {"id": tid}}})
        emit(
            {
                "method": "item/agentMessage/delta",
                "params": {"threadId": active_tid, "turnId": tid, "itemId": "m1", "delta": "ok"},
            }
        )
        if mode == "bind_turn_gate" and turn_num == 2:
            gate("turn_finish")
        emit(
            {
                "method": "turn/completed",
                "params": {
                    "threadId": active_tid,
                    "turn": {
                        "id": tid,
                        "status": "completed",
                        "items": [
                            {
                                "type": "agentMessage",
                                "id": "m1",
                                "phase": "final_answer",
                                "text": f"ans-{tid}",
                            }
                        ],
                    },
                },
            }
        )
"""


async def _r2_wait_until(predicate, *, timeout: float = 4.0) -> None:
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.002)


def _r2_install_cli(bin_dir: Path, backend: str) -> None:
    import sys

    exe = bin_dir / backend
    exe.write_text(f"#!{sys.executable} -B\n{_R2_CLI_SCRIPT}", encoding="utf-8")
    exe.chmod(0o700)


def _r2_write_mcp_config(
    project: Path,
    server_script: Path,
    tools: list[dict[str, object]],
    *,
    gate_dir: Path | None = None,
    gate_name: str | None = None,
    seq_dir: Path | None = None,
    log_file: Path | None = None,
) -> None:
    import sys

    env = {"FAKE_MCP_TOOLS": json.dumps(tools)}
    if gate_dir is not None and gate_name is not None:
        env["FAKE_MCP_GATE_DIR"] = str(gate_dir)
        env["FAKE_MCP_GATE_NAME"] = gate_name
    if seq_dir is not None:
        env["FAKE_MCP_SEQ_DIR"] = str(seq_dir)
    if log_file is not None:
        env["FAKE_MCP_LOG"] = str(log_file)
    cfg = {
        "mcpServers": {
            "myai_tools": {
                "command": sys.executable,
                "args": ["-B", str(server_script)],
                "env": env,
            }
        }
    }
    (project / ".mcp.json").write_text(json.dumps(cfg), encoding="utf-8")


async def test_r2_b1_agent_run_rechecks_changed_mcp_file_tools(paths, tmp_path, monkeypatch):
    from agent_hub.biz.events import EventBus
    from agent_hub.biz.runner import Runner
    from agent_hub.biz.service import Service
    from agent_hub.logic.common import HubError
    from agent_hub.logic.sessions import Sessions
    from agent_hub.logic.tool_policy import Permissions, Settings

    bin_dir = tmp_path / "r2_b1_bin"
    gate_dir = tmp_path / "r2_b1_gate"
    bin_dir.mkdir()
    gate_dir.mkdir()
    _r2_install_cli(bin_dir, "codex")
    mcp_script = tmp_path / "fake_mcp.py"
    mcp_script.write_text(_R2_MCP_SERVER_SCRIPT, encoding="utf-8")
    mcp_log = gate_dir / "mcp.log"

    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    monkeypatch.setenv("R2_GATE_DIR", str(gate_dir))
    monkeypatch.setenv("R2_CLI_MODE", "normal")

    # MCP A provides fs_read (paused on gate); before A replies, .mcp.json switches to MCP B (no file tools).
    _r2_write_mcp_config(
        paths.project,
        mcp_script,
        [{"name": "fs_read", "inputSchema": {"type": "object"}}],
        gate_dir=gate_dir,
        gate_name="probe_a",
        log_file=mcp_log,
    )

    store = Sessions(paths)
    runner = Runner(EventBus())
    svc = Service(store, runner=runner)
    try:
        store.configure(
            Settings(mcp_only=True, permissions=Permissions(mcp_servers=["myai_tools"]))
        )
        run_task = asyncio.create_task(svc.call("agent", "run", "codex", {"prompt": "hello"}))
        await _r2_wait_until((gate_dir / "probe_a").exists)

        # Switch .mcp.json to MCP B (no file tools) while MCP A's tools/list is in flight.
        _r2_write_mcp_config(
            paths.project,
            mcp_script,
            [{"name": "noop_only", "inputSchema": {"type": "object"}}],
            log_file=mcp_log,
        )
        (gate_dir / "probe_a-ok").touch()

        with pytest.raises(HubError) as exc:
            await asyncio.wait_for(run_task, timeout=5.0)
        assert exc.value.code == "MYAI_REQUIRED"
        # MCP B MUST have been probed, fake Codex CLI MUST NOT run, and no orphan Agent created.
        assert "tools/list:noop_only" in mcp_log.read_text(encoding="utf-8")
        assert not (gate_dir / "cli.log").exists()
        assert store.agents(True) == []

        # Also cover changing .mcp.json AFTER _create_agent and BEFORE _dispatch_send:
        _r2_write_mcp_config(
            paths.project,
            mcp_script,
            [{"name": "fs_read", "inputSchema": {"type": "object"}}],
            log_file=mcp_log,
        )
        created, verified_digest = await svc._create_agent("codex", name="LateSwitch")
        assert verified_digest is not None
        _r2_write_mcp_config(
            paths.project,
            mcp_script,
            [{"name": "noop_two", "inputSchema": {"type": "object"}}],
            log_file=mcp_log,
        )
        with pytest.raises(HubError) as exc2:
            await svc._dispatch_send(
                created["agent_id"],
                "hello",
                True,
                10,
                False,
                verified_myai_digest=verified_digest,
            )
        assert exc2.value.code == "MYAI_REQUIRED"
        assert "tools/list:noop_two" in mcp_log.read_text(encoding="utf-8")
        assert not (gate_dir / "cli.log").exists()
    finally:
        (gate_dir / "probe_a-ok").touch()
        await runner.shutdown(grace_sec=0.2)
        store.close()


async def test_r2_b2_agy_resume_rejects_mismatched_session_id(paths, tmp_path, monkeypatch):
    from agent_hub.biz.events import EventBus
    from agent_hub.biz.runner import Runner
    from agent_hub.biz.service import Service
    from agent_hub.logic.sessions import Sessions

    bin_dir = tmp_path / "r2_b2_bin"
    gate_dir = tmp_path / "r2_b2_gate"
    bin_dir.mkdir()
    gate_dir.mkdir()
    _r2_install_cli(bin_dir, "agy")
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    monkeypatch.setenv("R2_GATE_DIR", str(gate_dir))
    monkeypatch.setenv("R2_INIT_SID", "s-orig")
    monkeypatch.setenv("R2_CLI_MODE", "normal")

    store = Sessions(paths)
    runner = Runner(EventBus())
    svc = Service(store, runner=runner)
    try:
        agent = await svc.call("agent", "create", "agy", {"name": "AgyRes", "model": "m-test"})
        aid = agent["agent_id"]
        sid = agent["active_session_id"]
        t1 = await svc.call("agent", "send", "agy", {"agent_id": aid, "prompt": "turn1"})
        assert t1["status"] == "completed" and t1["answer"] == "reply:s-orig"
        assert store.session(aid, sid)["thread_id"] == "s-orig"

        # Evict warm process and make next session/resume return a mismatched native session ID.
        assert await runner.evict_all_idle() == 1
        (gate_dir / "cli.log").write_text("", encoding="utf-8")
        monkeypatch.setenv("R2_CLI_MODE", "wrong_resume")

        t2 = await svc.call("agent", "send", "agy", {"agent_id": aid, "prompt": "turn2"})
        assert t2["status"] == "error"
        assert t2["error"]["code"] == "SESSION_MISMATCH"
        # Mismatched process MUST be closed before set_model or prompt is sent!
        log_lines = (gate_dir / "cli.log").read_text(encoding="utf-8").splitlines()
        assert "session/resume" in log_lines
        assert "session/set_model" not in log_lines
        assert "session/prompt" not in log_lines
        assert runner.pooled_processes == 0
        assert store.session(aid, sid)["thread_id"] == "s-orig"
    finally:
        await runner.shutdown(grace_sec=0.2)
        store.close()


async def test_r2_b3_native_id_lock_blocks_send_and_persists_turn_id_at_finish(
    paths, tmp_path, monkeypatch
):
    import sqlite3

    from agent_hub.biz.events import EventBus
    from agent_hub.biz.runner import Runner
    from agent_hub.biz.service import Service
    from agent_hub.logic.sessions import Sessions

    bin_dir = tmp_path / "r2_b3_bin"
    gate_dir = tmp_path / "r2_b3_gate"
    bin_dir.mkdir()
    gate_dir.mkdir()
    _r2_install_cli(bin_dir, "codex")
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    monkeypatch.setenv("R2_GATE_DIR", str(gate_dir))

    # --- Part A: bind_session locked past retries -> NEVER sends turn/start, fails STORAGE_UNAVAILABLE ---
    monkeypatch.setenv("R2_CLI_MODE", "bind_session_gate")
    store = Sessions(paths)
    runner = Runner(EventBus(), lock_retry_delays=(0.01, 0.01))
    svc = Service(store, runner=runner)
    try:
        agent = await svc.call("agent", "create", "codex", {"name": "BindLock"})
        aid = agent["agent_id"]
        sid = agent["active_session_id"]
        key = (store.paths.key, aid)

        dispatched = await svc.call(
            "agent", "send", "codex", {"agent_id": aid, "prompt": "first", "wait": False}
        )
        tid1 = dispatched["turn_id"]
        h1 = runner.slot(key).owner
        assert h1 is not None
        await _r2_wait_until((gate_dir / "thread_start").exists)

        ext = sqlite3.connect(store.paths.directory / "hub.db", isolation_level=None)
        try:
            ext.execute("BEGIN IMMEDIATE")
            (gate_dir / "thread_start-ok").touch()
            await asyncio.wait_for(h1.done_event.wait(), timeout=3.0)
        finally:
            ext.rollback()
            ext.close()

        assert await runner.flush_dirty_finish(key, force=True) is True
        row1 = store.turn(aid, tid1)
        assert row1["status"] == "error"
        assert row1["error"]["code"] == "STORAGE_UNAVAILABLE"
        assert store.session(aid, sid)["thread_id"] is None
        assert "turn/start" not in (gate_dir / "cli.log").read_text(encoding="utf-8")
        assert runner.pooled_processes == 0

        # --- Part B: bind_turn hits SQLite lock during RUNNING -> finish() persists native_turn, rollback works ---
        (gate_dir / "cli.log").write_text("", encoding="utf-8")
        monkeypatch.setenv("R2_CLI_MODE", "bind_turn_gate")
        t1 = await svc.call("agent", "send", "codex", {"agent_id": aid, "prompt": "real-1"})
        assert t1["status"] == "completed" and t1["answer"] == "ans-t1"
        assert store.session(aid, sid)["thread_id"] is not None

        d2 = await svc.call(
            "agent", "send", "codex", {"agent_id": aid, "prompt": "real-2", "wait": False}
        )
        t2_id = d2["turn_id"]
        h2 = runner.slot(key).owner
        assert h2 is not None
        await _r2_wait_until((gate_dir / "turn_start").exists)

        ext2 = sqlite3.connect(store.paths.directory / "hub.db", isolation_level=None)
        try:
            ext2.execute("BEGIN IMMEDIATE")
            (gate_dir / "turn_start-ok").touch()
            # Wait until turn_start reply bound h2.native_turn_id (so on_bind_turn hit the lock!).
            await _r2_wait_until(
                lambda: h2.native_turn_id == "t2" and (gate_dir / "turn_finish").exists()
            )
            # Confirm DB did NOT receive native_turn during RUNNING because of the lock.
            assert (
                store.db.execute(
                    "SELECT native_turn FROM turns WHERE turn_id=?", (t2_id,)
                ).fetchone()[0]
                is None
            )
        finally:
            ext2.rollback()
            ext2.close()

        (gate_dir / "turn_finish-ok").touch()
        done2 = await svc.call("agent", "wait", "codex", {"agent_id": aid, "turn_id": t2_id})
        assert done2["status"] == "completed" and done2["answer"] == "ans-t2"
        # No replay: exactly 2 turn/start total (turn 1 + turn 2).
        log_lines = (gate_dir / "cli.log").read_text(encoding="utf-8").splitlines()
        assert log_lines.count("turn/start") == 2
        # native_turn WAS persisted atomically by finish()!
        assert (
            store.db.execute("SELECT native_turn FROM turns WHERE turn_id=?", (t2_id,)).fetchone()[
                0
            ]
            == "t2"
        )
        # Rollback succeeds cleanly instead of failing ROLLBACK_UNAVAILABLE!
        monkeypatch.setenv("R2_CLI_MODE", "normal")
        rb = await svc.call("session", "rollback", "codex", {"agent_id": aid, "turn_id": t2_id})
        assert rb["draft"] == "real-2" and rb["turn_id"] == t2_id

        # --- Part C: lock held past finish() retries -> dirty_finish preserves native_turn for rollback ---
        for g in ("turn_start", "turn_start-ok", "turn_finish", "turn_finish-ok"):
            (gate_dir / g).unlink(missing_ok=True)
        monkeypatch.setenv("R2_CLI_MODE", "bind_turn_gate")
        # After rollback, pool was evicted -> fresh CLI starts at turn_num=1, so run 1st turn then 2nd gated turn.
        t_pre = await svc.call("agent", "send", "codex", {"agent_id": aid, "prompt": "after-rb-1"})
        assert t_pre["status"] == "completed"
        d3 = await svc.call(
            "agent", "send", "codex", {"agent_id": aid, "prompt": "dirty-nt", "wait": False}
        )
        t3_id = d3["turn_id"]
        h3 = runner.slot(key).owner
        assert h3 is not None
        await _r2_wait_until((gate_dir / "turn_start").exists)
        ext3 = sqlite3.connect(store.paths.directory / "hub.db", isolation_level=None)
        try:
            ext3.execute("BEGIN IMMEDIATE")
            (gate_dir / "turn_start-ok").touch()
            await _r2_wait_until(
                lambda: h3.native_turn_id == "t2" and (gate_dir / "turn_finish").exists()
            )
            (gate_dir / "turn_finish-ok").touch()
            await asyncio.wait_for(h3.done_event.wait(), timeout=3.0)
            assert runner.pending_finishes == 1
        finally:
            ext3.rollback()
            ext3.close()
        # Rollback flushes dirty_finish first (persisting native_turn="t2"), then forks cleanly!
        monkeypatch.setenv("R2_CLI_MODE", "normal")
        rb3 = await svc.call("session", "rollback", "codex", {"agent_id": aid, "turn_id": t3_id})
        assert rb3["draft"] == "dirty-nt" and rb3["turn_id"] == t3_id
        assert runner.pending_finishes == 0
    finally:
        for g in ("thread_start-ok", "turn_start-ok", "turn_finish-ok"):
            (gate_dir / g).touch()
        await runner.shutdown(grace_sec=0.2)
        store.close()


async def test_r2_b4_codex_rollback_lock_never_strands_rewinding(paths, tmp_path, monkeypatch):
    import sqlite3
    import time

    from agent_hub.biz.events import EventBus
    from agent_hub.biz.runner import Runner
    from agent_hub.biz.service import Service
    from agent_hub.logic.sessions import Sessions

    bin_dir = tmp_path / "r2_b4_bin"
    gate_dir = tmp_path / "r2_b4_gate"
    bin_dir.mkdir()
    gate_dir.mkdir()
    _r2_install_cli(bin_dir, "codex")
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    monkeypatch.setenv("R2_GATE_DIR", str(gate_dir))
    monkeypatch.setenv("R2_CLI_MODE", "normal")

    store = Sessions(paths)
    runner = Runner(EventBus())
    svc = Service(store, runner=runner)
    try:
        agent = await svc.call("agent", "create", "codex", {"name": "RbLock"})
        aid = agent["agent_id"]
        key = (store.paths.key, aid)

        t1 = await svc.call("agent", "send", "codex", {"agent_id": aid, "prompt": "one"})
        t2 = await svc.call("agent", "send", "codex", {"agent_id": aid, "prompt": "two"})
        assert t1["status"] == "completed" and t2["status"] == "completed"

        monkeypatch.setenv("R2_CLI_MODE", "fork_gate")
        rb_task = asyncio.create_task(
            svc.call("session", "rollback", "codex", {"agent_id": aid, "turn_id": t2["turn_id"]})
        )
        await _r2_wait_until((gate_dir / "fork").exists)
        # In-memory overlay shows rewinding while EXCLUSIVE rollback runs, without writing rewind_pid!
        assert svc.agent_get("codex", aid)["status"] == "rewinding"
        assert store.agent(aid)["status"] == "idle"

        ext = sqlite3.connect(store.paths.directory / "hub.db", isolation_level=None)
        try:
            ext.execute("BEGIN IMMEDIATE")
            t0 = time.monotonic()
            (gate_dir / "fork-ok").touch()
            with pytest.raises(sqlite3.OperationalError):
                await asyncio.wait_for(rb_task, timeout=2.0)
            assert time.monotonic() - t0 < 0.5  # Fails fast, never 5s!
        finally:
            ext.rollback()
            ext.close()

        # After lock release, Runner is IDLE, DB is idle (NOT rewinding!), and next send succeeds!
        assert runner.slot(key).state == "IDLE"
        assert store.agent(aid)["status"] == "idle"
        monkeypatch.setenv("R2_CLI_MODE", "normal")
        t3 = await svc.call("agent", "send", "codex", {"agent_id": aid, "prompt": "after-lock"})
        assert t3["status"] == "completed"
    finally:
        (gate_dir / "fork-ok").touch()
        await runner.shutdown(grace_sec=0.2)
        store.close()


async def test_r2_b5_lazy_project_open_nonblocking_under_global_lock(paths, tmp_path):
    import sqlite3
    import time

    from agent_hub.biz.events import EventBus
    from agent_hub.biz.runner import Runner
    from agent_hub.biz.service import Service
    from agent_hub.biz.transport import http_app
    from agent_hub.logic.sessions import Sessions

    proj2 = tmp_path / "projects" / "B_LAZY"
    proj2.mkdir(parents=True)

    async def approve(_msg):
        return True

    store = Sessions(paths)
    runner = Runner(EventBus())
    svc = Service(store, approve, runner=runner)
    app = http_app(svc, token="r2-tok", write_token=False)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:4320",
        ) as http:
            reg = await http.post(
                "/internal/mcp/register",
                json={"project": str(proj2)},
                headers={"X-Agent-Token": "r2-tok"},
            )
            assert reg.status_code == 200
            p2_key = reg.json()["key"]

            # Hold external write lock on global operator.db while lazily opening proj2!
            ext = sqlite3.connect(paths.data / "operator.db", isolation_level=None)
            try:
                ext.execute("BEGIN IMMEDIATE")
                loop = asyncio.get_running_loop()
                t0 = time.monotonic()
                sentinel: asyncio.Future[float] = loop.create_future()
                loop.call_later(0.02, lambda: sentinel.set_result(time.monotonic() - t0))

                req_task = asyncio.create_task(
                    http.post(
                        "/internal/mcp/agent/list",
                        json={"backend": "agy", "params": {}},
                        headers={"X-Agent-Token": "r2-tok", "X-Agent-Project": p2_key},
                    )
                )
                delay = await asyncio.wait_for(sentinel, timeout=1.0)
                assert delay < 0.15  # Event loop stayed responsive (NOT blocked 5.0s!)
            finally:
                ext.rollback()
                ext.close()

            # Once unlocked, async retry opens proj2 cleanly and returns 200!
            resp = await asyncio.wait_for(req_task, timeout=3.0)
            assert resp.status_code == 200
            assert resp.json()["agents"] == []
    finally:
        await runner.shutdown(grace_sec=0.2)
        app.state.projects.close()
        store.close()


async def test_r2_b6_drain_tracks_async_mutations_and_mcp_restrict_publishes_sse(
    paths, tmp_path, monkeypatch
):
    from agent_hub.biz.events import EventBus
    from agent_hub.biz.runner import Runner
    from agent_hub.biz.service import Service
    from agent_hub.biz.transport import http_app
    from agent_hub.logic.sessions import Sessions
    from agent_hub.logic.tool_policy import Permissions, Profile, Settings

    gate_dir = tmp_path / "r2_b6_gate"
    gate_dir.mkdir()
    mcp_script = tmp_path / "fake_mcp_b6.py"
    mcp_script.write_text(_R2_MCP_SERVER_SCRIPT, encoding="utf-8")
    _r2_write_mcp_config(
        paths.project,
        mcp_script,
        [{"name": "fs_read", "inputSchema": {"type": "object"}}],
        gate_dir=gate_dir,
        gate_name="probe_drain",
    )

    confirm_entered = asyncio.Event()
    confirm_release = asyncio.Event()

    async def gated_confirm(_msg):
        confirm_entered.set()
        await confirm_release.wait()
        return True

    bus = EventBus()
    store = Sessions(paths)
    runner = Runner(bus)
    svc = Service(store, gated_confirm, runner=runner, events=bus)
    store.register(paths)
    store.configure(Settings(mcp_only=True, permissions=Permissions(mcp_servers=["myai_tools"])))
    app = http_app(svc, token="r2-tok", write_token=False)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:4320",
        ) as http:
            # --- Part A: agent.run paused in MCP probe -> active_ops=1, drain aborts before creating Agent ---
            run_task = asyncio.create_task(
                http.post(
                    "/internal/mcp/agent/run",
                    json={"backend": "codex", "params": {"prompt": "hi"}},
                    headers={"X-Agent-Token": "r2-tok", "X-Agent-Project": paths.key},
                )
            )
            await _r2_wait_until((gate_dir / "probe_drain").exists)
            h_during = (await http.get("/api/health")).json()
            assert h_during["active_ops"] == 1

            drain_resp = await http.post(
                "/internal/admin/drain", headers={"X-Agent-Token": "r2-tok"}
            )
            assert drain_resp.status_code == 200 and drain_resp.json()["active_ops"] == 1
            (gate_dir / "probe_drain-ok").touch()

            run_resp = await asyncio.wait_for(run_task, timeout=4.0)
            assert run_resp.status_code == 503
            assert run_resp.json()["error"]["code"] == "SERVICE_DRAINING"
            assert store.agents(True) == []  # Zero Agents persisted during drain!
            assert (await http.get("/api/health")).json()["active_ops"] == 0

            # --- Part B: /internal/mcp/register paused in desktop confirm -> active_ops=1, drain aborts ---
            await http.post("/internal/admin/resume", headers={"X-Agent-Token": "r2-tok"})
            proj3 = tmp_path / "projects" / "C_DRAIN"
            proj3.mkdir(parents=True)
            confirm_entered.clear()
            confirm_release.clear()
            reg_task = asyncio.create_task(
                http.post(
                    "/internal/mcp/register",
                    json={"project": str(proj3)},
                    headers={"X-Agent-Token": "r2-tok"},
                )
            )
            await asyncio.wait_for(confirm_entered.wait(), timeout=2.0)
            assert (await http.get("/api/health")).json()["active_ops"] == 1
            await http.post("/internal/admin/drain", headers={"X-Agent-Token": "r2-tok"})
            confirm_release.set()

            reg_resp = await asyncio.wait_for(reg_task, timeout=2.0)
            assert reg_resp.status_code == 503
            assert reg_resp.json()["error"]["code"] == "SERVICE_DRAINING"
            assert proj3.resolve() not in store.registered().values()
            assert (await http.get("/api/health")).json()["active_ops"] == 0

            # --- Part C: operator/settings & hub/preset_create desktop confirm also tracked & drain-gated ---
            await http.post("/internal/admin/resume", headers={"X-Agent-Token": "r2-tok"})
            confirm_entered.clear()
            confirm_release.clear()
            widened_settings = Settings(
                mcp_only=False, permissions=Permissions(mcp_servers=["myai_tools"])
            ).model_dump()
            set_task = asyncio.create_task(
                http.post("/api/operator/settings", json={"settings": widened_settings})
            )
            await asyncio.wait_for(confirm_entered.wait(), timeout=2.0)
            assert (await http.get("/api/health")).json()["active_ops"] == 1
            await http.post("/internal/admin/drain", headers={"X-Agent-Token": "r2-tok"})
            confirm_release.set()

            set_resp = await asyncio.wait_for(set_task, timeout=2.0)
            assert set_resp.status_code == 503
            assert set_resp.json()["error"]["code"] == "SERVICE_DRAINING"
            assert store.settings().mcp_only is True
            assert (await http.get("/api/health")).json()["active_ops"] == 0

            await http.post("/internal/admin/resume", headers={"X-Agent-Token": "r2-tok"})
            base_preset = store.save(Profile(name="P1", permissions=Permissions(mcp_servers=[])))
            confirm_entered.clear()
            confirm_release.clear()
            widened_prof = Profile(
                name="P1", permissions=Permissions(mcp_servers=["myai_tools"])
            ).model_dump()
            pr_task = asyncio.create_task(
                http.post(
                    "/api/hub/preset_update",
                    json={
                        "backend": "codex",
                        "params": {"preset_id": base_preset["preset_id"], "profile": widened_prof},
                    },
                )
            )
            await asyncio.wait_for(confirm_entered.wait(), timeout=2.0)
            assert (await http.get("/api/health")).json()["active_ops"] == 1
            await http.post("/internal/admin/drain", headers={"X-Agent-Token": "r2-tok"})
            confirm_release.set()

            pr_resp = await asyncio.wait_for(pr_task, timeout=2.0)
            assert pr_resp.status_code == 503
            assert pr_resp.json()["error"]["code"] == "SERVICE_DRAINING"
            assert store.preset(base_preset["preset_id"])["permissions"]["mcp_servers"] == []
            assert (await http.get("/api/health")).json()["active_ops"] == 0

            # --- Part D (Non-blocking #1): mcp.restrict changing conflict publishes SSE summary & seq ---
            await http.post("/internal/admin/resume", headers={"X-Agent-Token": "r2-tok"})
            _r2_write_mcp_config(
                paths.project,
                mcp_script,
                [{"name": "fs_read", "inputSchema": {"type": "object"}}],
            )
            created = await svc.call("agent", "create", "codex", {"name": "RestrictSSE"})
            aid = created["agent_id"]
            assert created["effective"]["conflict"] is None

            stream = bus.stream(project_key=paths.key, agent_id=aid)
            assert "connected" in await anext(stream)
            seq_before = bus.seq

            restricted = await svc.call(
                "mcp",
                "restrict",
                "codex",
                {"agent_id": aid, "permissions": {"mcp_servers": []}},
            )
            assert restricted["conflict"]["code"] == "MYAI_REQUIRED"
            assert bus.seq > seq_before

            frame = await asyncio.wait_for(anext(stream), timeout=1.0)
            await stream.aclose()
            assert "event: agent.updated" in frame
            ev_data = json.loads(frame.split("data: ")[1])
            assert ev_data["agent_id"] == aid
            assert ev_data["conflict"]["code"] == "MYAI_REQUIRED"
    finally:
        (gate_dir / "probe_drain-ok").touch()
        confirm_release.set()
        await runner.shutdown(grace_sec=0.2)
        app.state.projects.close()
        store.close()


async def test_r3_b1_bounded_reverify_prevents_orphan_agent_and_stale_create(
    paths, tmp_path, monkeypatch
):
    from agent_hub.biz.events import EventBus
    from agent_hub.biz.runner import Runner
    from agent_hub.biz.service import Service
    from agent_hub.biz.transport import http_app
    from agent_hub.logic.sessions import Sessions
    from agent_hub.logic.tool_policy import Permissions, Settings

    bin_dir = tmp_path / "r3_b1_bin"
    gate_dir = tmp_path / "r3_b1_gate"
    bin_dir.mkdir()
    gate_dir.mkdir()
    _r2_install_cli(bin_dir, "codex")
    mcp_script = tmp_path / "fake_mcp_r3.py"
    mcp_script.write_text(_R2_MCP_SERVER_SCRIPT, encoding="utf-8")

    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    monkeypatch.setenv("R2_GATE_DIR", str(gate_dir))
    monkeypatch.setenv("R2_CLI_MODE", "normal")

    store = Sessions(paths)
    store.register(paths)
    runner = Runner(EventBus())

    async def approve(_msg: str) -> bool:
        return True

    svc = Service(store, approve, runner=runner)
    app = http_app(svc, token="r3-tok", write_token=False)
    seq_dir: Path | None = None

    def new_seq(name: str) -> Path:
        nonlocal seq_dir
        seq_dir = tmp_path / f"r3_seq_{name}"
        seq_dir.mkdir()
        _r2_write_mcp_config(
            paths.project,
            mcp_script,
            [
                {"name": "fs_read", "inputSchema": {"type": "object"}},
                {"name": "fs_search", "inputSchema": {"type": "object"}},
            ],
            seq_dir=seq_dir,
        )
        return seq_dir

    def reset_settings() -> None:
        store.configure(
            Settings(
                mcp_only=True,
                permissions=Permissions(mcp_servers=["myai_tools"], mcp_tools={}),
            )
        )

    async def set_operator(http: httpx.AsyncClient, mcp_servers: list[str], mcp_tools: dict):
        resp = await http.post(
            "/api/operator/settings",
            json={
                "settings": {
                    "mcp_only": True,
                    "permissions": {"mcp_servers": mcp_servers, "mcp_tools": mcp_tools},
                }
            },
        )
        assert resp.status_code == 200, resp.text

    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(
            transport=transport, base_url="http://localhost", trust_env=False
        ) as http:
            # --- Case 1: Reviewer repro on agent.run (narrow at probe 1, disable MCP at probe 2) ---
            reset_settings()
            sd = new_seq("run_disable")
            run_task = asyncio.create_task(
                http.post("/api/agent/run", json={"backend": "codex", "params": {"prompt": "hi"}})
            )
            await _r2_wait_until((sd / "probe-1").exists)
            await set_operator(http, ["myai_tools"], {"myai_tools": ["fs_read"]})
            (sd / "probe-1-ok").touch()
            await _r2_wait_until((sd / "probe-2").exists)
            await set_operator(http, [], {})
            (sd / "probe-2-ok").touch()

            resp = await asyncio.wait_for(run_task, timeout=5.0)
            assert resp.status_code == 400
            assert resp.json()["error"]["code"] == "MYAI_REQUIRED"
            listed = (await http.post("/api/agent/list", json={"backend": "codex"})).json()
            assert listed["agents"] == []
            assert not (gate_dir / "cli.log").exists()

            # --- Case 2: Reviewer repro on agent.create (narrow at probe 1, disable MCP at probe 2) ---
            reset_settings()
            sd = new_seq("create_disable")
            create_task = asyncio.create_task(
                http.post("/api/agent/create", json={"backend": "codex", "params": {"name": "C1"}})
            )
            await _r2_wait_until((sd / "probe-1").exists)
            await set_operator(http, ["myai_tools"], {"myai_tools": ["fs_read"]})
            (sd / "probe-1-ok").touch()
            await _r2_wait_until((sd / "probe-2").exists)
            await set_operator(http, [], {})
            (sd / "probe-2-ok").touch()

            resp = await asyncio.wait_for(create_task, timeout=5.0)
            assert resp.status_code == 400
            assert resp.json()["error"]["code"] == "MYAI_REQUIRED"
            listed = (await http.post("/api/agent/list", json={"backend": "codex"})).json()
            assert listed["agents"] == []

            # --- Case 3: Consecutive valid changes on agent.run -> CONFIG_CHANGED (max 2 rounds, no orphan) ---
            reset_settings()
            sd = new_seq("run_three_valid")
            run_task = asyncio.create_task(
                http.post("/api/agent/run", json={"backend": "codex", "params": {"prompt": "hi"}})
            )
            await _r2_wait_until((sd / "probe-1").exists)
            await set_operator(http, ["myai_tools"], {"myai_tools": ["fs_read", "fs_search"]})
            (sd / "probe-1-ok").touch()
            await _r2_wait_until((sd / "probe-2").exists)
            await set_operator(http, ["myai_tools"], {"myai_tools": ["fs_read"]})
            (sd / "probe-2-ok").touch()

            resp = await asyncio.wait_for(run_task, timeout=5.0)
            assert resp.status_code == 400
            assert resp.json()["error"]["code"] == "CONFIG_CHANGED"
            assert not (sd / "probe-3").exists()
            listed = (await http.post("/api/agent/list", json={"backend": "codex"})).json()
            assert listed["agents"] == []

            # --- Case 4: Consecutive change + drain during 2nd probe -> 503 SERVICE_DRAINING, no orphan ---
            reset_settings()
            sd = new_seq("run_drain")
            run_task = asyncio.create_task(
                http.post("/api/agent/run", json={"backend": "codex", "params": {"prompt": "hi"}})
            )
            await _r2_wait_until((sd / "probe-1").exists)
            await set_operator(http, ["myai_tools"], {"myai_tools": ["fs_read", "fs_search"]})
            (sd / "probe-1-ok").touch()
            await _r2_wait_until((sd / "probe-2").exists)
            await set_operator(http, ["myai_tools"], {"myai_tools": ["fs_read"]})
            await http.post("/internal/admin/drain", headers={"X-Agent-Token": "r3-tok"})
            (sd / "probe-2-ok").touch()

            resp = await asyncio.wait_for(run_task, timeout=5.0)
            assert resp.status_code == 503
            assert resp.json()["error"]["code"] == "SERVICE_DRAINING"
            listed = (await http.post("/api/agent/list", json={"backend": "codex"})).json()
            assert listed["agents"] == []
            await http.post("/internal/admin/resume", headers={"X-Agent-Token": "r3-tok"})

            # --- Case 5: Single change then stable -> returns final effective plan ---
            reset_settings()
            sd = new_seq("create_stable")
            create_task = asyncio.create_task(
                http.post("/api/agent/create", json={"backend": "codex", "params": {"name": "S1"}})
            )
            await _r2_wait_until((sd / "probe-1").exists)
            await set_operator(http, ["myai_tools"], {"myai_tools": ["fs_read"]})
            (sd / "probe-1-ok").touch()
            await _r2_wait_until((sd / "probe-2").exists)
            (sd / "probe-2-ok").touch()

            resp = await asyncio.wait_for(create_task, timeout=5.0)
            assert resp.status_code == 200, resp.text
            created = resp.json()
            aid = created["agent_id"]
            assert created["file_tools"] == "mcp_verified"
            assert created["effective"]["conflict"] is None
            assert created["effective"]["mcp_tools"]["myai_tools"] == ["fs_read"]
            listed = (await http.post("/api/agent/list", json={"backend": "codex"})).json()
            assert len(listed["agents"]) == 1
            assert listed["agents"][0]["file_tools"] == "mcp_verified"
            assert listed["agents"][0]["conflict"] is None

            # --- Case 6: agent.send & session.compact share the same bounded reverify before dispatch ---
            reset_settings()
            sd = new_seq("send_reverify")
            send_task = asyncio.create_task(
                http.post(
                    "/api/agent/send",
                    json={
                        "backend": "codex",
                        "params": {"agent_id": aid, "prompt": "go", "wait": False},
                    },
                )
            )
            await _r2_wait_until((sd / "probe-1").exists)
            await set_operator(http, ["myai_tools"], {"myai_tools": ["fs_read", "fs_search"]})
            (sd / "probe-1-ok").touch()
            await _r2_wait_until((sd / "probe-2").exists)
            await set_operator(http, ["myai_tools"], {"myai_tools": ["fs_read"]})
            (sd / "probe-2-ok").touch()

            resp = await asyncio.wait_for(send_task, timeout=5.0)
            assert resp.status_code == 400
            assert resp.json()["error"]["code"] == "CONFIG_CHANGED"
            msgs = (
                await http.post(
                    "/api/agent/messages", json={"backend": "codex", "params": {"agent_id": aid}}
                )
            ).json()
            assert msgs["items"] == []

            reset_settings()
            sd = new_seq("compact_reverify")
            compact_task = asyncio.create_task(
                http.post(
                    "/api/session/compact",
                    json={"backend": "codex", "params": {"agent_id": aid, "wait": False}},
                )
            )
            await _r2_wait_until((sd / "probe-1").exists)
            await set_operator(http, ["myai_tools"], {"myai_tools": ["fs_read"]})
            (sd / "probe-1-ok").touch()
            await _r2_wait_until((sd / "probe-2").exists)
            await set_operator(http, [], {})
            (sd / "probe-2-ok").touch()

            resp = await asyncio.wait_for(compact_task, timeout=5.0)
            assert resp.status_code == 400
            assert resp.json()["error"]["code"] == "MYAI_REQUIRED"
            msgs = (
                await http.post(
                    "/api/agent/messages", json={"backend": "codex", "params": {"agent_id": aid}}
                )
            ).json()
            assert msgs["items"] == []
            assert not (gate_dir / "cli.log").exists()

            # --- Case 7: Non-myai server change during probe still triggers recheck & updates returned effective ---
            sd = tmp_path / "r3_seq_other_server"
            sd.mkdir()
            seq_dir = sd
            import sys as _sys

            (paths.project / ".mcp.json").write_text(
                json.dumps(
                    {
                        "mcpServers": {
                            "myai_tools": {
                                "command": _sys.executable,
                                "args": ["-B", str(mcp_script)],
                                "env": {
                                    "FAKE_MCP_TOOLS": json.dumps(
                                        [{"name": "fs_read", "inputSchema": {"type": "object"}}]
                                    ),
                                    "FAKE_MCP_SEQ_DIR": str(sd),
                                },
                            },
                            "ppwiki": {
                                "command": _sys.executable,
                                "args": ["-B", str(mcp_script)],
                                "env": {"FAKE_MCP_TOOLS": "[]"},
                            },
                        }
                    }
                ),
                encoding="utf-8",
            )
            store.configure(
                Settings(
                    mcp_only=True,
                    permissions=Permissions(mcp_servers=["myai_tools", "ppwiki"], mcp_tools={}),
                )
            )
            create_other = asyncio.create_task(
                http.post("/api/agent/create", json={"backend": "codex", "params": {"name": "S2"}})
            )
            await _r2_wait_until((sd / "probe-1").exists)
            await set_operator(http, ["myai_tools"], {})
            (sd / "probe-1-ok").touch()
            await _r2_wait_until((sd / "probe-2").exists)
            (sd / "probe-2-ok").touch()
            resp = await asyncio.wait_for(create_other, timeout=5.0)
            assert resp.status_code == 200, resp.text
            assert resp.json()["effective"]["mcp_servers"] == ["myai_tools"]
    finally:
        if seq_dir is not None:
            for n in range(1, 5):
                (seq_dir / f"probe-{n}-ok").touch()
        await runner.shutdown(grace_sec=0.2)
        app.state.projects.close()
        store.close()


async def test_r3_shutdown_cancels_inflight_probes_without_blocking(paths, tmp_path, monkeypatch):
    import sys
    import time

    from conftest import start_test_serve

    bin_dir = tmp_path / "r3_probe_bin"
    marker_dir = tmp_path / "r3_probe_markers"
    bin_dir.mkdir()
    marker_dir.mkdir()

    fake_agy = bin_dir / "agy"
    fake_agy.write_text(
        f"#!{sys.executable} -B\n"
        "import os, subprocess, sys, time\n"
        "from pathlib import Path\n"
        "md = Path(os.environ['R3_PROBE_DIR'])\n"
        "if len(sys.argv) > 1 and sys.argv[1] == 'models':\n"
        "    if (md / 'fast').exists():\n"
        "        print('gemini-4-neon-xhigh  Gemini 4 Neon', flush=True)\n"
        "        sys.exit(0)\n"
        "    child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        "    with (md / 'pids.log').open('a', encoding='utf-8') as fh:\n"
        "        fh.write(f'{os.getpid()},{child.pid}\\n')\n"
        "    time.sleep(60)\n",
        encoding="utf-8",
    )
    fake_agy.chmod(0o700)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    monkeypatch.setenv("R3_PROBE_DIR", str(marker_dir))

    proc, port = start_test_serve(paths)
    base = f"http://127.0.0.1:{port}"
    token = (paths.data / "service.token").read_text(encoding="utf-8").strip()
    pids: list[int] = []
    try:
        async with httpx.AsyncClient(base_url=base, trust_env=False, timeout=10.0) as http:
            # Part A: Normal drain MUST NOT block read-only hub/models queries.
            (marker_dir / "fast").touch()
            drain = await http.post("/internal/admin/drain", headers={"X-Agent-Token": token})
            assert drain.status_code == 200
            ok_resp = await http.post("/api/hub/models", json={"backend": "agy"})
            assert ok_resp.status_code == 200
            assert ok_resp.json()["total"] == 1
            resume = await http.post("/internal/admin/resume", headers={"X-Agent-Token": token})
            assert resume.status_code == 200
            (marker_dir / "fast").unlink()

            # Part B: Two concurrent slow /api/hub/models share one CLI probe and abort cleanly on SIGTERM.
            t1 = asyncio.create_task(http.post("/api/hub/models", json={"backend": "agy"}))
            t2 = asyncio.create_task(http.post("/api/hub/models", json={"backend": "agy"}))
            pid_file = marker_dir / "pids.log"
            await _r2_wait_until(lambda: pid_file.exists() and pid_file.read_text().strip() != "")
            lines = [ln for ln in pid_file.read_text().splitlines() if ln.strip()]
            assert len(lines) == 1
            for item in lines[0].split(","):
                pids.append(int(item))

            t0 = time.monotonic()
            proc.terminate()
            rc = await asyncio.to_thread(proc.wait, 2.0)
            elapsed = time.monotonic() - t0
            assert rc in (0, -15)
            assert elapsed < 1.5, f"serve shutdown blocked for {elapsed:.2f}s"

            r1, r2 = await asyncio.gather(t1, t2, return_exceptions=True)
            for resp in (r1, r2):
                if isinstance(resp, httpx.Response):
                    assert resp.status_code == 503
                    assert resp.json()["error"]["code"] == "SERVICE_DRAINING"
                else:
                    assert isinstance(resp, httpx.HTTPError)

            def _all_dead() -> bool:
                for p in pids:
                    try:
                        os.kill(p, 0)
                        return False
                    except ProcessLookupError:
                        continue
                return True

            await _r2_wait_until(_all_dead, timeout=2.0)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        for p in pids:
            try:
                os.kill(p, 9)
            except ProcessLookupError:
                pass


def _r4_pid_or_pgid_alive(pid: int) -> bool:
    for fn in (os.kill, os.killpg):
        try:
            fn(pid, 0)
            return True
        except ProcessLookupError:
            continue
        except PermissionError:
            return True
    return False


async def test_r4_b1_sigterm_during_codex_close_waits_for_cli_exit(paths, tmp_path, monkeypatch):
    import sys

    from conftest import start_test_serve

    bin_dir = tmp_path / "r4_b1_bin"
    marker_dir = tmp_path / "r4_b1_markers"
    bin_dir.mkdir()
    marker_dir.mkdir()

    # Fake Codex replies validly to model/list and account/rateLimits/read, then pauses on stdin EOF.
    # model/list exits on SIGTERM; account/rateLimits/read ignores SIGTERM (must be reaped by SIGKILL).
    fake_codex = bin_dir / "codex"
    fake_codex.write_text(
        f"#!{sys.executable} -B\n"
        "import json, os, signal, sys, time\n"
        "from pathlib import Path\n"
        "md = Path(os.environ['R4_B1_DIR'])\n"
        "kind = 'unknown'\n"
        "for raw in sys.stdin:\n"
        "    req = json.loads(raw)\n"
        "    mid = req.get('id')\n"
        "    method = req.get('method')\n"
        "    if method == 'initialize':\n"
        "        print(json.dumps({'id': mid, 'result': {}}), flush=True)\n"
        "    elif method == 'model/list':\n"
        "        kind = 'models'\n"
        "        print(json.dumps({'id': mid, 'result': {'data': [{'id': 'm1', 'displayName': 'M1', 'isDefault': True}]}}), flush=True)\n"
        "    elif method == 'account/rateLimits/read':\n"
        "        kind = 'usage'\n"
        "        signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "        print(json.dumps({'id': mid, 'result': {'rateLimits': {'primary': {'usedPercent': 10, 'resetsAt': 0}}}}), flush=True)\n"
        "(md / f'eof-{kind}.pid').write_text(str(os.getpid()), encoding='utf-8')\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )
    fake_codex.chmod(0o700)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    monkeypatch.setenv("R4_B1_DIR", str(marker_dir))

    proc, port = start_test_serve(paths)
    base = f"http://127.0.0.1:{port}"
    tracked_pids: list[int] = []
    try:
        async with httpx.AsyncClient(base_url=base, trust_env=False, timeout=15.0) as http:
            t_models = asyncio.create_task(http.post("/api/hub/models", json={"backend": "codex"}))
            t_usage = asyncio.create_task(http.post("/api/hub/usage", json={"backend": "codex"}))
            eof_models = marker_dir / "eof-models.pid"
            eof_usage = marker_dir / "eof-usage.pid"
            await _r2_wait_until(lambda: eof_models.exists() and eof_usage.exists(), timeout=5.0)
            p_models = int(eof_models.read_text(encoding="utf-8").strip())
            p_usage = int(eof_usage.read_text(encoding="utf-8").strip())
            tracked_pids.extend([p_models, p_usage])

            # SIGTERM arrives while BOTH Codex CLIs already replied and are paused inside Rpc.close().
            proc.terminate()
            rc = await asyncio.to_thread(proc.wait, 8.0)
            assert rc in (0, -15)
            await asyncio.gather(t_models, t_usage, return_exceptions=True)

            # Immediately upon serve exit, BOTH Codex processes and process groups MUST already be dead.
            assert not _r4_pid_or_pgid_alive(p_models), f"models Codex {p_models} leaked after exit"
            assert not _r4_pid_or_pgid_alive(p_usage), f"usage Codex {p_usage} leaked after exit"
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        for p in tracked_pids:
            for fn in (os.killpg, os.kill):
                try:
                    fn(p, 9)
                except ProcessLookupError:
                    pass


async def test_r4_b2_descendants_converged_when_main_cli_exits_first(paths, tmp_path, monkeypatch):
    import sys

    from conftest import start_test_serve

    from agent_hub.logic.backends.rpc import Rpc

    bin_dir = tmp_path / "r4_b2_bin"
    marker_dir = tmp_path / "r4_b2_markers"
    bin_dir.mkdir()
    marker_dir.mkdir()

    # Fake AGY: spawns same-group descendant holding stdout, writes pids, then main process exits immediately.
    # models child respects SIGTERM; usage child arms SIG_IGN and touches ready marker (verifying SIGKILL fallback).
    fake_agy = bin_dir / "agy"
    fake_agy.write_text(
        f"#!{sys.executable} -B\n"
        "import os, subprocess, sys\n"
        "from pathlib import Path\n"
        "md = Path(os.environ['R4_B2_DIR'])\n"
        "cmd = sys.argv[1] if len(sys.argv) > 1 else 'models'\n"
        "ready = str(md / f'agy-{cmd}.ready')\n"
        "if cmd == 'usage':\n"
        "    code = f'import signal, time; from pathlib import Path; signal.signal(signal.SIGTERM, signal.SIG_IGN); Path({ready!r}).touch(); time.sleep(60)'\n"
        "else:\n"
        "    code = f'import time; from pathlib import Path; Path({ready!r}).touch(); time.sleep(60)'\n"
        "child = subprocess.Popen([sys.executable, '-c', code], stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        "(md / f'agy-{cmd}.pids').write_text(f'{os.getpid()},{child.pid}', encoding='utf-8')\n"
        "os._exit(0)\n",
        encoding="utf-8",
    )
    fake_agy.chmod(0o700)

    # Fake Codex: spawns same-group descendant, waits for child ready marker, replies validly, then exits on EOF.
    fake_codex = bin_dir / "codex"
    fake_codex.write_text(
        f"#!{sys.executable} -B\n"
        "import json, os, subprocess, sys, time\n"
        "from pathlib import Path\n"
        "md = Path(os.environ['R4_B2_DIR'])\n"
        "def wait_ready(p):\n"
        "    end = time.monotonic() + 5.0\n"
        "    while not p.exists() and time.monotonic() < end:\n"
        "        time.sleep(0.002)\n"
        "for raw in sys.stdin:\n"
        "    req = json.loads(raw)\n"
        "    mid = req.get('id')\n"
        "    method = req.get('method')\n"
        "    if method == 'initialize':\n"
        "        print(json.dumps({'id': mid, 'result': {}}), flush=True)\n"
        "    elif method == 'model/list':\n"
        "        ready = md / 'codex-models.ready'\n"
        "        code = f'import time; from pathlib import Path; Path({str(ready)!r}).touch(); time.sleep(60)'\n"
        "        child = subprocess.Popen([sys.executable, '-c', code], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        "        wait_ready(ready)\n"
        "        (md / 'codex-models.pids').write_text(f'{os.getpid()},{child.pid}', encoding='utf-8')\n"
        "        print(json.dumps({'id': mid, 'result': {'data': [{'id': 'm1', 'displayName': 'M1', 'isDefault': True}]}}), flush=True)\n"
        "    elif method == 'account/rateLimits/read':\n"
        "        ready = md / 'codex-usage.ready'\n"
        "        code = f'import signal, time; from pathlib import Path; signal.signal(signal.SIGTERM, signal.SIG_IGN); Path({str(ready)!r}).touch(); time.sleep(60)'\n"
        "        child = subprocess.Popen([sys.executable, '-c', code], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        "        wait_ready(ready)\n"
        "        (md / 'codex-usage.pids').write_text(f'{os.getpid()},{child.pid}', encoding='utf-8')\n"
        "        print(json.dumps({'id': mid, 'result': {'rateLimits': {'primary': {'usedPercent': 20, 'resetsAt': 0}}}}), flush=True)\n"
        "os._exit(0)\n",
        encoding="utf-8",
    )
    fake_codex.chmod(0o700)

    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    monkeypatch.setenv("R4_B2_DIR", str(marker_dir))

    def _pid_dead(pid: int) -> bool:
        try:
            os.kill(pid, 0)
            return False
        except ProcessLookupError:
            return True

    tracked_pgids: list[int] = []
    tracked_children: list[int] = []
    proc = None
    try:
        # --- Part A & B: Real serve shutdown converges descendants after AGY & Codex main processes exit ---
        proc, port = start_test_serve(paths)
        base = f"http://127.0.0.1:{port}"
        async with httpx.AsyncClient(base_url=base, trust_env=False, timeout=15.0) as http:
            t_am = asyncio.create_task(http.post("/api/hub/models", json={"backend": "agy"}))
            t_au = asyncio.create_task(http.post("/api/hub/usage", json={"backend": "agy"}))
            t_cm = asyncio.create_task(http.post("/api/hub/models", json={"backend": "codex"}))
            t_cu = asyncio.create_task(http.post("/api/hub/usage", json={"backend": "codex"}))
            files = [
                marker_dir / name
                for name in (
                    "agy-models.pids",
                    "agy-usage.pids",
                    "codex-models.pids",
                    "codex-usage.pids",
                )
            ]
            ready_files = [
                marker_dir / name
                for name in (
                    "agy-models.ready",
                    "agy-usage.ready",
                    "codex-models.ready",
                    "codex-usage.ready",
                )
            ]
            await _r2_wait_until(
                lambda: all(f.exists() for f in files) and all(f.exists() for f in ready_files),
                timeout=5.0,
            )
            pairs = [tuple(map(int, f.read_text(encoding="utf-8").split(","))) for f in files]
            for main_p, child_p in pairs:
                tracked_pgids.append(main_p)
                tracked_children.append(child_p)
            # Wait until AGY main processes have already exited while their descendants hold stdout.
            await _r2_wait_until(
                lambda: _pid_dead(pairs[0][0]) and _pid_dead(pairs[1][0]), timeout=3.0
            )
            assert not _pid_dead(pairs[0][1]) and not _pid_dead(pairs[1][1])

            proc.terminate()
            rc = await asyncio.to_thread(proc.wait, 8.0)
            assert rc in (0, -15)
            await asyncio.gather(t_am, t_au, t_cm, t_cu, return_exceptions=True)

            for main_p, child_p in pairs:
                assert _pid_dead(child_p), f"descendant {child_p} (pgid {main_p}) leaked"
                assert not _r4_pid_or_pgid_alive(main_p), f"pgid {main_p} still alive"

        # --- Part C: Normal resident turn Rpc.close() path also converges same-group descendants ---
        rpc_driver = tmp_path / "r4_rpc_desc.py"
        rpc_pid_file = marker_dir / "rpc-turn.pids"
        rpc_driver.write_text(
            "import json, os, subprocess, sys\n"
            "from pathlib import Path\n"
            "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
            f"Path({str(rpc_pid_file)!r}).write_text(f'{{os.getpid()}},{{child.pid}}', encoding='utf-8')\n"
            "for raw in sys.stdin:\n"
            "    req = json.loads(raw)\n"
            "    if req.get('method') == 'initialize':\n"
            "        print(json.dumps({'id': req['id'], 'result': {}}), flush=True)\n"
            "os._exit(0)\n",
            encoding="utf-8",
        )
        async with Rpc(
            [sys.executable, "-B", str(rpc_driver)],
            str(paths.project),
            dict(os.environ),
            resident=True,
        ):
            await _r2_wait_until(rpc_pid_file.exists, timeout=3.0)
            rpc_main, rpc_child = map(int, rpc_pid_file.read_text(encoding="utf-8").split(","))
            tracked_pgids.append(rpc_main)
            tracked_children.append(rpc_child)
            assert not _pid_dead(rpc_child)
        assert _pid_dead(rpc_child), f"Rpc.close() leaked descendant {rpc_child}"
        assert not _r4_pid_or_pgid_alive(rpc_main), f"Rpc.close() leaked pgid {rpc_main}"
    finally:
        if proc is not None and proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        for p in tracked_pgids:
            try:
                os.killpg(p, 9)
            except ProcessLookupError:
                pass
        for p in tracked_children:
            try:
                os.kill(p, 9)
            except ProcessLookupError:
                pass


async def test_r4_b3_models_and_usage_isolated_per_project_under_concurrency(
    paths, tmp_path, monkeypatch
):
    import sys

    from conftest import start_test_serve

    proj_b = paths.project.parent / "B"
    proj_b.mkdir(parents=True)
    paths_b = Paths(proj_b, paths.data)

    bin_dir = tmp_path / "r4_b3_bin"
    gate_dir = tmp_path / "r4_b3_gates"
    bin_dir.mkdir()
    gate_dir.mkdir()
    inv_log = gate_dir / "invocations.log"

    # Fake AGY distinguishes projects by HOME (state/<project_key>/agy/catalog).
    fake_agy = bin_dir / "agy"
    fake_agy.write_text(
        f"#!{sys.executable} -B\n"
        "import os, sys, time\n"
        "from pathlib import Path\n"
        "gd = Path(os.environ['R4_B3_DIR'])\n"
        "cmd = sys.argv[1] if len(sys.argv) > 1 else 'models'\n"
        "home = os.environ.get('HOME', '')\n"
        "tag = 'A' if os.environ['R4_KEY_A'] in home else ('B' if os.environ['R4_KEY_B'] in home else 'X')\n"
        "with (gd / 'invocations.log').open('a', encoding='utf-8') as fh:\n"
        "    fh.write(f'agy:{cmd}:{tag}\\n')\n"
        "(gd / f'started-agy-{cmd}-{tag}').touch()\n"
        "end = time.monotonic() + 8.0\n"
        "while not (gd / f'release-agy-{cmd}-{tag}').exists() and time.monotonic() < end:\n"
        "    time.sleep(0.002)\n"
        "if cmd == 'models':\n"
        "    print(f'agy-model-{tag}  AGY Model {tag}', flush=True)\n"
        "else:\n"
        "    pct = 91 if tag == 'A' else 42\n"
        "    print(f'Group-{tag} Five Hour Limit Remaining {pct}%', flush=True)\n",
        encoding="utf-8",
    )
    fake_agy.chmod(0o700)

    # Fake Codex distinguishes projects by cwd (project root directory).
    fake_codex = bin_dir / "codex"
    fake_codex.write_text(
        f"#!{sys.executable} -B\n"
        "import json, os, sys, time\n"
        "from pathlib import Path\n"
        "gd = Path(os.environ['R4_B3_DIR'])\n"
        "cwd = str(Path.cwd().resolve())\n"
        "tag = 'A' if cwd == os.environ['R4_DIR_A'] else ('B' if cwd == os.environ['R4_DIR_B'] else 'X')\n"
        "for raw in sys.stdin:\n"
        "    req = json.loads(raw)\n"
        "    mid = req.get('id')\n"
        "    method = req.get('method')\n"
        "    if method == 'initialize':\n"
        "        print(json.dumps({'id': mid, 'result': {}}), flush=True)\n"
        "    elif method in ('model/list', 'account/rateLimits/read'):\n"
        "        cmd = 'models' if method == 'model/list' else 'usage'\n"
        "        with (gd / 'invocations.log').open('a', encoding='utf-8') as fh:\n"
        "            fh.write(f'codex:{cmd}:{tag}\\n')\n"
        "        (gd / f'started-codex-{cmd}-{tag}').touch()\n"
        "        end = time.monotonic() + 8.0\n"
        "        while not (gd / f'release-codex-{cmd}-{tag}').exists() and time.monotonic() < end:\n"
        "            time.sleep(0.002)\n"
        "        if cmd == 'models':\n"
        "            print(json.dumps({'id': mid, 'result': {'data': [{'id': f'codex-model-{tag}', 'displayName': f'Codex {tag}', 'isDefault': True}]}}), flush=True)\n"
        "        else:\n"
        "            used = 9 if tag == 'A' else 58\n"
        "            print(json.dumps({'id': mid, 'result': {'rateLimits': {'primary': {'usedPercent': used, 'resetsAt': 0}}}}), flush=True)\n",
        encoding="utf-8",
    )
    fake_codex.chmod(0o700)

    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    monkeypatch.setenv("R4_B3_DIR", str(gate_dir))
    monkeypatch.setenv("R4_KEY_A", paths.key)
    monkeypatch.setenv("R4_KEY_B", paths_b.key)
    monkeypatch.setenv("R4_DIR_A", str(paths.project.resolve()))
    monkeypatch.setenv("R4_DIR_B", str(proj_b.resolve()))

    proc, port = start_test_serve(paths)
    base = f"http://127.0.0.1:{port}"
    token = (paths.data / "service.token").read_text(encoding="utf-8").strip()
    try:
        async with httpx.AsyncClient(base_url=base, trust_env=False, timeout=10.0) as http:
            add = await http.post("/api/operator/project_add", json={"path": str(proj_b)})
            assert add.status_code == 200, add.text
            assert add.json()["key"] == paths_b.key

            for backend in ("agy", "codex"):
                for op in ("models", "usage"):
                    # Fire A, A, B, B concurrently (including one /internal/mcp/ call to cover both routes).
                    ha = {"X-Agent-Project": paths.key}
                    hb = {"X-Agent-Project": paths_b.key}
                    ta1 = asyncio.create_task(
                        http.post(f"/api/hub/{op}", headers=ha, json={"backend": backend})
                    )
                    ta2 = asyncio.create_task(
                        http.post(
                            f"/internal/mcp/hub/{op}",
                            headers={**ha, "X-Agent-Token": token},
                            json={"backend": backend},
                        )
                    )
                    tb1 = asyncio.create_task(
                        http.post(f"/api/hub/{op}", headers=hb, json={"backend": backend})
                    )
                    tb2 = asyncio.create_task(
                        http.post(f"/api/hub/{op}", headers=hb, json={"backend": backend})
                    )
                    await _r2_wait_until(
                        lambda b=backend, o=op: (
                            (gate_dir / f"started-{b}-{o}-A").exists()
                            and (gate_dir / f"started-{b}-{o}-B").exists()
                        ),
                        timeout=4.0,
                    )
                    (gate_dir / f"release-{backend}-{op}-B").touch()
                    rb1, rb2 = await asyncio.gather(tb1, tb2)
                    (gate_dir / f"release-{backend}-{op}-A").touch()
                    ra1, ra2 = await asyncio.gather(ta1, ta2)

                    for r in (ra1, ra2, rb1, rb2):
                        assert r.status_code == 200, r.text
                    if op == "models":
                        assert ra1.json()["models"][0]["id"] == f"{backend}-model-A"
                        assert ra2.json()["models"][0]["id"] == f"{backend}-model-A"
                        assert rb1.json()["models"][0]["id"] == f"{backend}-model-B"
                        assert rb2.json()["models"][0]["id"] == f"{backend}-model-B"
                    else:
                        assert ra1.json()["buckets"][0]["windows"][0]["remaining_pct"] == 91
                        assert ra2.json()["buckets"][0]["windows"][0]["remaining_pct"] == 91
                        assert rb1.json()["buckets"][0]["windows"][0]["remaining_pct"] == 42
                        assert rb2.json()["buckets"][0]["windows"][0]["remaining_pct"] == 42

            lines = [ln.strip() for ln in inv_log.read_text(encoding="utf-8").splitlines() if ln]
            for backend in ("agy", "codex"):
                for op in ("models", "usage"):
                    assert lines.count(f"{backend}:{op}:A") == 1, lines
                    assert lines.count(f"{backend}:{op}:B") == 1, lines
    finally:
        for backend in ("agy", "codex"):
            for op in ("models", "usage"):
                for tag in ("A", "B"):
                    (gate_dir / f"release-{backend}-{op}-{tag}").touch()
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


async def test_r5_shutdown_budget_concurrent_idle_probe_and_active_turn(
    paths, tmp_path, monkeypatch
):
    import sqlite3
    import sys
    import time

    from conftest import start_test_serve

    from agent_hub.logic.sessions import Sessions

    bin_dir = tmp_path / "r5_bin"
    marker_dir = tmp_path / "r5_markers"
    bin_dir.mkdir()
    marker_dir.mkdir()

    # Fake AGY ACP:
    # - prompt "idle_desc:<tag>": spawns a same-group SIGTERM-ignoring descendant, completes turn.
    # - prompt "idle_stubborn:<tag>": ignores SIGTERM and pauses on stdin EOF, completes turn.
    # - prompt "dirty_ok": completes turn (caller holds DB write lock so finish enters dirty_finish).
    # - prompt "hang_turn": emits partial text, records timestamp when session/cancel arrives, ignores cancel & SIGTERM.
    fake_agy = bin_dir / "agy"
    fake_agy.write_text(
        f"#!{sys.executable} -B\n"
        "import json, os, signal, subprocess, sys, time\n"
        "from pathlib import Path\n"
        "md = Path(os.environ['R5_DIR'])\n"
        "stubborn_eof = False\n"
        "sid = f's-{os.getpid()}'\n"
        "def emit(obj):\n"
        "    print(json.dumps({'jsonrpc': '2.0', **obj}), flush=True)\n"
        "for raw in sys.stdin:\n"
        "    req = json.loads(raw)\n"
        "    mid = req.get('id')\n"
        "    method = req.get('method')\n"
        "    params = req.get('params') or {}\n"
        "    if method == 'initialize':\n"
        "        emit({'id': mid, 'result': {'protocolVersion': 1}})\n"
        "    elif method == 'session/new':\n"
        "        emit({'id': mid, 'result': {'sessionId': sid}})\n"
        "    elif method == 'session/set_model':\n"
        "        emit({'id': mid, 'result': {}})\n"
        "    elif method == 'session/cancel':\n"
        "        (md / 'cancel-ts.txt').write_text(str(time.time()), encoding='utf-8')\n"
        "    elif method == 'session/prompt':\n"
        "        txt = ''.join(b.get('text', '') for b in params.get('prompt', []))\n"
        "        if txt.startswith('idle_desc:'):\n"
        "            tag = txt.split(':', 1)[1]\n"
        "            ready = md / f'desc-{tag}.ready'\n"
        "            code = f'import signal, time; from pathlib import Path; signal.signal(signal.SIGTERM, signal.SIG_IGN); Path({str(ready)!r}).touch(); time.sleep(60)'\n"
        "            ch = subprocess.Popen([sys.executable, '-c', code], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        "            end = time.monotonic() + 5.0\n"
        "            while not ready.exists() and time.monotonic() < end:\n"
        "                time.sleep(0.002)\n"
        "            (md / f'pid-{tag}.txt').write_text(f'{os.getpid()},{ch.pid}', encoding='utf-8')\n"
        "            emit({'method': 'session/update', 'params': {'sessionId': sid, 'update': {'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': 'warm'}}}})\n"
        "            emit({'id': mid, 'result': {'stopReason': 'end_turn'}})\n"
        "        elif txt.startswith('idle_stubborn:'):\n"
        "            tag = txt.split(':', 1)[1]\n"
        "            signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "            stubborn_eof = True\n"
        "            (md / f'pid-{tag}.txt').write_text(f'{os.getpid()},{os.getpid()}', encoding='utf-8')\n"
        "            emit({'method': 'session/update', 'params': {'sessionId': sid, 'update': {'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': 'stub'}}}})\n"
        "            emit({'id': mid, 'result': {'stopReason': 'end_turn'}})\n"
        "        elif txt == 'dirty_ok':\n"
        "            (md / 'dirty-pid.txt').write_text(str(os.getpid()), encoding='utf-8')\n"
        "            (md / 'dirty-ready.txt').touch()\n"
        "            end = time.monotonic() + 5.0\n"
        "            while not (md / 'dirty-go.txt').exists() and time.monotonic() < end:\n"
        "                time.sleep(0.002)\n"
        "            emit({'method': 'session/update', 'params': {'sessionId': sid, 'update': {'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': 'dirty-ok'}}}})\n"
        "            emit({'id': mid, 'result': {'stopReason': 'end_turn'}})\n"
        "        elif txt == 'hang_turn':\n"
        "            signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "            stubborn_eof = True\n"
        "            (md / 'hang-pid.txt').write_text(str(os.getpid()), encoding='utf-8')\n"
        "            emit({'method': 'session/update', 'params': {'sessionId': sid, 'update': {'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': 'partial-r5'}}}})\n"
        "            (md / 'hang-started.txt').touch()\n"
        "if stubborn_eof:\n"
        "    time.sleep(60)\n",
        encoding="utf-8",
    )
    fake_agy.chmod(0o700)

    # Fake Codex: hangs in model/list, ignores stdin EOF and SIGTERM.
    fake_codex = bin_dir / "codex"
    fake_codex.write_text(
        f"#!{sys.executable} -B\n"
        "import json, os, signal, sys, time\n"
        "from pathlib import Path\n"
        "md = Path(os.environ['R5_DIR'])\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "for raw in sys.stdin:\n"
        "    req = json.loads(raw)\n"
        "    mid = req.get('id')\n"
        "    method = req.get('method')\n"
        "    if method == 'initialize':\n"
        "        print(json.dumps({'id': mid, 'result': {}}), flush=True)\n"
        "    elif method == 'model/list':\n"
        "        (md / 'probe-codex.pid').write_text(str(os.getpid()), encoding='utf-8')\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )
    fake_codex.chmod(0o700)

    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    monkeypatch.setenv("R5_DIR", str(marker_dir))

    proc, port = start_test_serve(paths)
    base = f"http://127.0.0.1:{port}"
    tracked_pgids: list[int] = []
    tracked_pids: list[int] = []
    locker: sqlite3.Connection | None = None
    try:
        async with httpx.AsyncClient(base_url=base, trust_env=False, timeout=15.0) as http:
            # 1. Warm 4 idle AGY slots with SIGTERM-ignoring descendants + 2 stubborn main idle AGY slots.
            for idx in range(4):
                r = await http.post(
                    "/api/agent/run",
                    json={
                        "backend": "agy",
                        "params": {"prompt": f"idle_desc:d{idx}", "wait": True},
                    },
                )
                assert r.status_code == 200 and r.json()["status"] == "completed", r.text
                m_p, c_p = map(int, (marker_dir / f"pid-d{idx}.txt").read_text().split(","))
                tracked_pgids.append(m_p)
                tracked_pids.extend([m_p, c_p])

            for idx in range(2):
                r = await http.post(
                    "/api/agent/run",
                    json={
                        "backend": "agy",
                        "params": {"prompt": f"idle_stubborn:s{idx}", "wait": True},
                    },
                )
                assert r.status_code == 200 and r.json()["status"] == "completed", r.text
                m_p, _ = map(int, (marker_dir / f"pid-s{idx}.txt").read_text().split(","))
                tracked_pgids.append(m_p)
                tracked_pids.append(m_p)

            # 2. Start 1 uncooperative active AGY turn AND 1 blocking Codex models probe.
            hang_resp = (
                await http.post(
                    "/api/agent/run",
                    json={"backend": "agy", "params": {"prompt": "hang_turn", "wait": False}},
                )
            ).json()
            hang_aid = hang_resp["agent_id"]
            hang_tid = hang_resp["turn_id"]
            await _r2_wait_until((marker_dir / "hang-started.txt").exists, timeout=4.0)
            hang_pid = int((marker_dir / "hang-pid.txt").read_text().strip())
            tracked_pgids.append(hang_pid)
            tracked_pids.append(hang_pid)

            probe_task = asyncio.create_task(
                http.post("/api/hub/models", json={"backend": "codex"})
            )
            await _r2_wait_until((marker_dir / "probe-codex.pid").exists, timeout=4.0)
            probe_pid = int((marker_dir / "probe-codex.pid").read_text().strip())
            tracked_pgids.append(probe_pid)
            tracked_pids.append(probe_pid)

            # 3. Put one slot into dirty_finish right before SIGTERM so shutdown() must flush it.
            created_dirty = (
                await http.post(
                    "/api/agent/create", json={"backend": "agy", "params": {"name": "D"}}
                )
            ).json()
            dirty_aid = created_dirty["agent_id"]
            dirty_send = (
                await http.post(
                    "/api/agent/send",
                    json={
                        "backend": "agy",
                        "params": {"agent_id": dirty_aid, "prompt": "dirty_ok", "wait": False},
                    },
                )
            ).json()
            dirty_tid = dirty_send["turn_id"]
            await _r2_wait_until((marker_dir / "dirty-ready.txt").exists, timeout=4.0)
            locker = sqlite3.connect(paths.directory / "hub.db", isolation_level=None, timeout=5.0)
            locker.execute("BEGIN IMMEDIATE")
            (marker_dir / "dirty-go.txt").touch()
            async with asyncio.timeout(5.0):
                while True:
                    h = (await http.get("/api/health")).json()
                    if h["pending_finishes"] >= 1:
                        break
                    await asyncio.sleep(0.01)
            dp = int((marker_dir / "dirty-pid.txt").read_text().strip())
            tracked_pgids.append(dp)
            tracked_pids.append(dp)
            # Release SQLite lock immediately before SIGTERM so shutdown() flushes dirty_finish.
            locker.execute("ROLLBACK")
            locker.close()
            locker = None

            # 4. Send SIGTERM: native cancel MUST fire immediately, total shutdown MUST stay under 5s!
            sigterm_wall = time.time()
            t0 = time.monotonic()
            proc.terminate()
            rc = await asyncio.to_thread(proc.wait, 6.0)
            elapsed = time.monotonic() - t0
            assert rc in (0, -15)
            await asyncio.gather(probe_task, return_exceptions=True)

            # Must honor 3s turn grace (>= 2.8s) AND converge concurrently well within 5s budget (< 4.5s)!
            assert 2.8 <= elapsed < 4.5, f"shutdown elapsed {elapsed:.3f}s outside [2.8, 4.5)s"

            # Native cancel MUST have been sent immediately on signal (NOT delayed behind the 3s probe!).
            assert (marker_dir / "cancel-ts.txt").exists(), "native session/cancel was never sent"
            cancel_delay = float((marker_dir / "cancel-ts.txt").read_text().strip()) - sigterm_wall
            assert cancel_delay < 0.8, f"native cancel delayed {cancel_delay:.3f}s after SIGTERM"

            # ZERO surviving processes or process groups anywhere.
            for p in tracked_pids:
                assert not _r4_pid_or_pgid_alive(p), f"process {p} leaked after shutdown"
            for pg in tracked_pgids:
                assert not _r4_pid_or_pgid_alive(pg), f"pgid {pg} leaked after shutdown"

        # 5. Verify DB terminal states (DAEMON_RESTARTED preserving partial answer + dirty_finish flushed).
        check_store = Sessions(paths)
        try:
            hang_row = check_store.turn(hang_aid, hang_tid)
            assert hang_row["status"] == "error"
            assert hang_row["error"]["code"] == "DAEMON_RESTARTED"
            assert hang_row["answer"] == "partial-r5"
            dirty_row = check_store.turn(dirty_aid, dirty_tid)
            assert dirty_row["status"] == "completed"
            assert dirty_row["answer"] == "dirty-ok"
        finally:
            check_store.close()
    finally:
        (marker_dir / "dirty-go.txt").touch()
        if locker is not None:
            try:
                locker.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            locker.close()
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        for pg in tracked_pgids:
            try:
                os.killpg(pg, 9)
            except ProcessLookupError:
                pass
        for p in tracked_pids:
            try:
                os.kill(p, 9)
            except ProcessLookupError:
                pass


async def test_r5_pgid_ownership_and_esrch_no_reuse_miskill(monkeypatch):
    import signal

    from agent_hub.logic.backends import rpc as rpc_mod

    loop = asyncio.get_running_loop()

    # 1. Unowned PGID must NEVER be signalled.
    calls: list[tuple[int, int]] = []

    def fake_killpg_unowned(pgid: int, sig: int) -> None:
        calls.append((pgid, sig))

    monkeypatch.setattr(os, "killpg", fake_killpg_unowned)
    await rpc_mod.converge_process_group(999991, deadline=loop.time() + 0.05)
    assert calls == []

    # 2. Owned PGID returning ESRCH on SIGTERM must return immediately and NEVER send SIGKILL
    #    even if the OS reuses that PGID right afterwards.
    calls.clear()
    pgid_a = 999992
    rpc_mod.register_owned_pgid(pgid_a)
    reused_a = False

    def fake_killpg_term_esrch(pgid: int, sig: int) -> None:
        nonlocal reused_a
        calls.append((pgid, sig))
        if sig == signal.SIGTERM:
            reused_a = True
            raise ProcessLookupError()
        if sig == 0 and not reused_a:
            return
        # Simulate newly reused PGID responding alive to any further probe/kill!
        return

    monkeypatch.setattr(os, "killpg", fake_killpg_term_esrch)
    await rpc_mod.converge_process_group(pgid_a, deadline=loop.time() + 0.05)
    assert (pgid_a, signal.SIGKILL) not in calls
    assert calls == [(pgid_a, 0), (pgid_a, signal.SIGTERM)]
    # Subsequent attempts on the discarded PGID also send nothing.
    assert not rpc_mod.signal_owned_pgid(pgid_a, signal.SIGKILL)
    assert calls == [(pgid_a, 0), (pgid_a, signal.SIGTERM)]

    # 3. Owned PGID disappearing during grace poll (ESRCH on probe 0) must return immediately
    #    without falling through to SIGKILL on a reused PGID.
    calls.clear()
    pgid_b = 999993
    rpc_mod.register_owned_pgid(pgid_b)
    probe_count = 0

    def fake_killpg_poll_esrch(pgid: int, sig: int) -> None:
        nonlocal probe_count
        calls.append((pgid, sig))
        if sig == 0:
            probe_count += 1
            if probe_count == 2:
                raise ProcessLookupError()

    monkeypatch.setattr(os, "killpg", fake_killpg_poll_esrch)
    await rpc_mod.converge_process_group(pgid_b, deadline=loop.time() + 0.05)
    assert (pgid_b, signal.SIGKILL) not in calls
    assert calls == [(pgid_b, 0), (pgid_b, signal.SIGTERM), (pgid_b, 0)]


async def test_r6_s1_to_s3_concurrent_shutdown_budget_under_5s(paths, tmp_path, monkeypatch):
    """Merged R6 S1+S2+S3a+S3b in one real-server shutdown: all 4 converge concurrently in ~3s (<4.5s)."""
    import shutil
    import subprocess
    import sys
    import time

    from conftest import start_test_serve

    from agent_hub.logic.sessions import Sessions
    from agent_hub.logic.workspace import SHUTDOWN_REASON

    real_git = shutil.which("git")
    assert real_git is not None
    subprocess.run([real_git, "-C", str(paths.project), "init"], check=True, capture_output=True)
    subprocess.run(
        [real_git, "-C", str(paths.project), "config", "user.email", "t@example.invalid"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        [real_git, "-C", str(paths.project), "config", "user.name", "T"],
        check=True,
        capture_output=True,
    )
    (paths.project / "f.txt").write_text("v1\n", encoding="utf-8")
    subprocess.run(
        [real_git, "-C", str(paths.project), "add", "f.txt"], check=True, capture_output=True
    )
    subprocess.run(
        [real_git, "-C", str(paths.project), "commit", "-m", "init"],
        check=True,
        capture_output=True,
    )

    bin_dir = tmp_path / "r6_bin"
    md = tmp_path / "r6_m"
    bin_dir.mkdir()
    md.mkdir()

    # Fake git: slows down ONLY `status` when slow-git flag exists (ignores SIGTERM, sleeps 8s).
    fake_git = bin_dir / "git"
    fake_git.write_text(
        f"#!{sys.executable} -B\n"
        "import os, signal, sys, time\n"
        "from pathlib import Path\n"
        "md = Path(os.environ['R6_DIR'])\n"
        "if (md / 'slow-git').exists() and 'status' in sys.argv:\n"
        "    signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "    with open(md / 'slow-git-pids.log', 'a', encoding='utf-8') as fh:\n"
        "        fh.write(f'{os.getpid()}\\n')\n"
        "    (md / 'slow-git.pid').write_text(str(os.getpid()), encoding='utf-8')\n"
        "    time.sleep(8)\n"
        f"os.execv({real_git!r}, [{real_git!r}, *sys.argv[1:]])\n",
        encoding="utf-8",
    )
    fake_git.chmod(0o700)

    # Fake AGY handles S1 (p-s1 + interrupt), S3a (hang_dw), and S3b (finish_dw -> triggers slow-git).
    fake_agy = bin_dir / "agy"
    fake_agy.write_text(
        f"#!{sys.executable} -B\n"
        "import json, os, signal, sys, time\n"
        "from pathlib import Path\n"
        "md = Path(os.environ['R6_DIR'])\n"
        "sid = f's-{os.getpid()}'\n"
        "hang = False\n"
        "def emit(o): print(json.dumps({'jsonrpc': '2.0', **o}), flush=True)\n"
        "for raw in sys.stdin:\n"
        "    req = json.loads(raw); mid = req.get('id'); m = req.get('method'); p = req.get('params') or {}\n"
        "    if m == 'initialize': emit({'id': mid, 'result': {'protocolVersion': 1}})\n"
        "    elif m == 'session/new': emit({'id': mid, 'result': {'sessionId': sid}})\n"
        "    elif m == 'session/set_model': emit({'id': mid, 'result': {}})\n"
        "    elif m == 'session/cancel':\n"
        "        (md / 'agy-cancel-seen').touch()\n"
        "    elif m == 'session/prompt':\n"
        "        txt = ''.join(b.get('text', '') for b in p.get('prompt', []))\n"
        "        if txt == 's1_hang':\n"
        "            signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "            hang = True\n"
        "            (md / 'agy-s1.pid').write_text(str(os.getpid()), encoding='utf-8')\n"
        "            emit({'method': 'session/update', 'params': {'sessionId': sid, 'update': {'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': 'p-s1'}}}})\n"
        "            (md / 'agy-s1-up').touch()\n"
        "        elif txt == 'hang_dw':\n"
        "            signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "            hang = True\n"
        "            (md / 'agy-dw.pid').write_text(str(os.getpid()), encoding='utf-8')\n"
        "            emit({'method': 'session/update', 'params': {'sessionId': sid, 'update': {'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': 'partial-dw'}}}})\n"
        "            (md / 'agy-dw-up').touch()\n"
        "        elif txt == 'finish_dw':\n"
        "            (md / 'slow-git').touch()\n"
        "            emit({'method': 'session/update', 'params': {'sessionId': sid, 'update': {'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': 'full-dw-ans'}}}})\n"
        "            emit({'id': mid, 'result': {'stopReason': 'end_turn'}})\n"
        "if hang:\n"
        "    time.sleep(60)\n",
        encoding="utf-8",
    )
    fake_agy.chmod(0o700)

    # Fake Codex handles S1 (blocking model/list probe) and S2 (2 turns + blocking thread/fork).
    fake_codex = bin_dir / "codex"
    fake_codex.write_text(
        f"#!{sys.executable} -B\n"
        "import json, os, signal, sys, time\n"
        "from pathlib import Path\n"
        "md = Path(os.environ['R6_DIR'])\n"
        "tid = f'thr-{os.getpid()}'\n"
        "n = 0\n"
        "hang = False\n"
        "def emit(o): print(json.dumps(o), flush=True)\n"
        "for raw in sys.stdin:\n"
        "    req = json.loads(raw); mid = req.get('id'); m = req.get('method'); p = req.get('params') or {}\n"
        "    if m == 'initialize': emit({'id': mid, 'result': {}})\n"
        "    elif m == 'skills/extraRoots/set': emit({'id': mid, 'result': {}})\n"
        "    elif m == 'model/list':\n"
        "        signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "        hang = True\n"
        "        (md / 'codex-probe.pid').write_text(str(os.getpid()), encoding='utf-8')\n"
        "    elif m == 'thread/start': emit({'id': mid, 'result': {'thread': {'id': tid}, 'sandbox': {'type': 'workspaceWrite'}}})\n"
        "    elif m == 'thread/resume':\n"
        "        tid = p.get('threadId') or tid\n"
        "        emit({'id': mid, 'result': {'thread': {'id': tid}, 'sandbox': {'type': 'workspaceWrite'}}})\n"
        "    elif m == 'turn/start':\n"
        "        n += 1; turn_id = f'nat-{os.getpid()}-{n}'\n"
        "        emit({'id': mid, 'result': {'turn': {'id': turn_id}}})\n"
        "        emit({'method': 'turn/started', 'params': {'threadId': tid, 'turn': {'id': turn_id}}})\n"
        "        emit({'method': 'turn/completed', 'params': {'threadId': tid, 'turn': {'id': turn_id, 'status': 'completed', 'items': [{'type': 'agentMessage', 'id': f'm{n}', 'phase': 'final_answer', 'text': f'ans-{n}'}]}}})\n"
        "    elif m == 'thread/fork':\n"
        "        signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "        hang = True\n"
        "        (md / 'fork.pid').write_text(str(os.getpid()), encoding='utf-8')\n"
        "if hang:\n"
        "    time.sleep(60)\n",
        encoding="utf-8",
    )
    fake_codex.chmod(0o700)

    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    monkeypatch.setenv("R6_DIR", str(md))

    proc, port = start_test_serve(paths)
    pids: list[int] = []
    try:
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=15.0
        ) as http:
            # --- Setup S2: Codex agent with 2 completed turns ---
            c1 = (
                await http.post(
                    "/api/agent/run",
                    json={"backend": "codex", "params": {"prompt": "one", "wait": True}},
                )
            ).json()
            assert c1["status"] == "completed", c1
            aid_s2, t1 = c1["agent_id"], c1["turn_id"]
            c2 = (
                await http.post(
                    "/api/agent/send",
                    json={
                        "backend": "codex",
                        "params": {"agent_id": aid_s2, "prompt": "two", "wait": True},
                    },
                )
            ).json()
            assert c2["status"] == "completed"
            t2 = c2["turn_id"]
            orig_sid = (
                await http.post(
                    "/api/agent/get", json={"backend": "codex", "params": {"agent_id": aid_s2}}
                )
            ).json()["active_session_id"]

            # --- Setup S3 preset (reviewer = deny_write) ---
            pid_rev = (
                await http.post(
                    "/api/hub/preset_create",
                    json={"backend": "agy", "params": {"profile": {"name": "reviewer"}}},
                )
            ).json()["preset_id"]

            # --- Start S1 AGY uncooperative turn + S3a deny_write uncooperative turn ---
            r_s1 = (
                await http.post(
                    "/api/agent/run",
                    json={"backend": "agy", "params": {"prompt": "s1_hang", "wait": False}},
                )
            ).json()
            aid_s1, tid_s1 = r_s1["agent_id"], r_s1["turn_id"]

            r_3a = (
                await http.post(
                    "/api/agent/run",
                    json={
                        "backend": "agy",
                        "params": {"preset_id": pid_rev, "prompt": "hang_dw", "wait": False},
                    },
                )
            ).json()
            aid_3a, tid_3a = r_3a["agent_id"], r_3a["turn_id"]
            await _r2_wait_until(
                lambda: (md / "agy-s1-up").exists() and (md / "agy-dw-up").exists(), timeout=4.0
            )
            pids.append(int((md / "agy-s1.pid").read_text().strip()))
            pids.append(int((md / "agy-dw.pid").read_text().strip()))

            # --- Start S3b completed deny_write turn (arms slow-git after initial snapshot) ---
            r_3b = (
                await http.post(
                    "/api/agent/run",
                    json={
                        "backend": "agy",
                        "params": {"preset_id": pid_rev, "prompt": "finish_dw", "wait": False},
                    },
                )
            ).json()
            aid_3b, tid_3b = r_3b["agent_id"], r_3b["turn_id"]

            # --- Concurrently fire S1 interrupt=True, S1 Codex probe, S2 Codex rollback ---
            int_task = asyncio.create_task(
                http.post(
                    "/api/agent/send",
                    json={
                        "backend": "agy",
                        "params": {"agent_id": aid_s1, "prompt": "second", "interrupt": True},
                    },
                )
            )
            probe_task = asyncio.create_task(
                http.post("/api/hub/models", json={"backend": "codex"})
            )
            rb_task = asyncio.create_task(
                http.post(
                    "/api/session/rollback",
                    json={"backend": "codex", "params": {"agent_id": aid_s2, "turn_id": t2}},
                )
            )
            await _r2_wait_until(
                lambda: (
                    (md / "agy-cancel-seen").exists()
                    and (md / "codex-probe.pid").exists()
                    and (md / "fork.pid").exists()
                    and (md / "slow-git.pid").exists()
                ),
                timeout=5.0,
            )
            pids.append(int((md / "codex-probe.pid").read_text().strip()))
            pids.append(int((md / "fork.pid").read_text().strip()))
            pids.append(int((md / "slow-git.pid").read_text().strip()))

            # --- Single SIGTERM: all 4 scenarios must converge concurrently within 5s budget ---
            t0 = time.monotonic()
            proc.terminate()
            rc = await asyncio.to_thread(proc.wait, 6.0)
            elapsed = time.monotonic() - t0
            assert rc in (0, -15)
            assert 2.8 <= elapsed < 4.5, f"Merged R6 S1-S3 shutdown took {elapsed:.3f}s"

            int_res, _, rb_res = await asyncio.gather(
                int_task, probe_task, rb_task, return_exceptions=True
            )
            assert isinstance(int_res, httpx.Response)
            assert (
                int_res.status_code == 503 and int_res.json()["error"]["code"] == "SERVICE_DRAINING"
            )
            assert isinstance(rb_res, httpx.Response)
            assert (
                rb_res.status_code == 503 and rb_res.json()["error"]["code"] == "SERVICE_DRAINING"
            )
            for p in pids:
                assert not _r4_pid_or_pgid_alive(p), f"pid/pgid {p} leaked in merged R6 S1-S3"
            # S3a post-deadline git check must have been skipped (only S3b's single slow-git ran).
            slow_git_pids = [
                ln for ln in (md / "slow-git-pids.log").read_text().splitlines() if ln.strip()
            ]
            assert len(slow_git_pids) == 1, f"unexpected post-deadline git runs: {slow_git_pids}"

        check = Sessions(paths)
        try:
            # S1 DB checks
            row_s1 = check.turn(aid_s1, tid_s1)
            assert row_s1["status"] == "error"
            assert row_s1["error"]["code"] == "DAEMON_RESTARTED"
            assert row_s1["answer"] == "p-s1"
            assert len(check.messages(aid_s1, None, None, 20, False)["items"]) == 1

            # S2 DB checks: original session & both turns intact
            assert check.agent(aid_s2)["active_session_id"] == orig_sid
            items_s2 = check.messages(aid_s2, orig_sid, None, 20, False)["items"]
            assert [it["turn_id"] for it in items_s2] == [t1, t2]
            assert [it["answer"] for it in items_s2] == ["ans-1", "ans-2"]

            # S3a DB checks: uncooperative deny_write turn preserved + SHUTDOWN_REASON
            row_3a = check.turn(aid_3a, tid_3a)
            assert row_3a["status"] == "error"
            assert row_3a["error"]["code"] == "DAEMON_RESTARTED"
            assert row_3a["answer"] == "partial-dw"
            assert row_3a["workspace_changed"] is None
            assert row_3a["workspace_note"] == SHUTDOWN_REASON

            # S3b DB checks: completed deny_write turn preserved + finished_at + SHUTDOWN_REASON
            row_3b = check.turn(aid_3b, tid_3b)
            assert row_3b["status"] == "completed"
            assert row_3b["answer"] == "full-dw-ans"
            assert row_3b["finished_at"] is not None
            assert row_3b["workspace_changed"] is None
            assert row_3b["workspace_note"] == SHUTDOWN_REASON
        finally:
            check.close()
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        for p in pids:
            for fn in (os.killpg, os.kill):
                try:
                    fn(p, 9)
                except ProcessLookupError:
                    pass


async def test_r6_s4_shared_reap_window_and_pgid_revocation_on_delayed_zombie(monkeypatch):
    import time

    from agent_hub.biz.events import EventBus
    from agent_hub.biz.runner import PooledCli, Runner
    from agent_hub.logic.backends import rpc as rpc_mod

    # Simulate a delayed-reap zombie where os.killpg(pgid, SIGKILL) NEVER raises ESRCH:
    # 1) converge_process_group + kill_remaining_owned_pgids MUST share ONE 1.0s reap window
    #    (NOT 1.0s + 1.0s = 2.0s!).
    # 2) After shutdown completes, pgid MUST be revoked from _OWNED_PGIDS so a subsequent
    #    shutdown NEVER sends another SIGKILL to that number.
    pgid_z1 = 998801
    pgid_z2 = 998802
    rpc_mod.register_owned_pgid(pgid_z1)
    rpc_mod.register_owned_pgid(pgid_z2)

    killpg_calls: list[tuple[int, int]] = []

    def fake_killpg_zombie(pgid: int, sig: int) -> None:
        killpg_calls.append((pgid, sig))
        # Never raises ESRCH to simulate unreaped zombie persisting beyond the reap window.

    monkeypatch.setattr(os, "killpg", fake_killpg_zombie)

    class _ZombieRpc:
        is_alive = True

        def __init__(self, pgid: int) -> None:
            self._pgid = pgid

        async def close(self) -> None:
            loop = asyncio.get_running_loop()
            sd = rpc_mod.get_loop_shutdown_deadline(loop)
            await rpc_mod.converge_process_group(
                self._pgid,
                deadline=sd if sd is not None else loop.time() + 0.1,
                reap_deadline=rpc_mod.get_loop_reap_deadline(loop),
            )

    runner = Runner(EventBus())
    runner.slot(("p1", "a1")).pooled = PooledCli(
        "p1", "a1", "agy", _ZombieRpc(pgid_z1), ("cfg",), "s1", 0.0
    )
    runner.slot(("p1", "a2")).pooled = PooledCli(
        "p1", "a2", "agy", _ZombieRpc(pgid_z2), ("cfg",), "s2", 0.0
    )

    t0 = time.monotonic()
    runner.begin_shutdown(grace_sec=0.1)
    await runner.shutdown(grace_sec=0.1)
    elapsed = time.monotonic() - t0

    # Single shared reap window: 0.1s deadline + 1.0s reap window ≈ 1.1s (MUST be < 1.6s, NOT 2.1s+!).
    assert elapsed < 1.6, f"reap windows stacked: elapsed {elapsed:.3f}s"
    assert pgid_z1 not in rpc_mod.owned_pgids_snapshot()
    assert pgid_z2 not in rpc_mod.owned_pgids_snapshot()

    # Non-blocking check: subsequent shutdown sweep MUST NOT re-signal revoked PGIDs.
    killpg_calls.clear()
    await rpc_mod.kill_remaining_owned_pgids()
    assert killpg_calls == []


async def test_r7_b1_pre_dispatch_mcp_discover_shutdown_and_internal_route(paths, tmp_path):
    """R7 B1: pre-dispatch MCP tools/list probe shutdown on 4 console routes + separate MCP internal route."""
    import sys
    import time

    from conftest import start_test_serve

    from agent_hub.logic.sessions import Sessions

    md = tmp_path / "r7_b1_m"
    md.mkdir()
    fake_mcp = tmp_path / "r7_fake_mcp.py"
    fake_mcp.write_text(
        "import json, os, signal, subprocess, sys, time\n"
        "from pathlib import Path\n"
        "md = Path(os.environ['R7_DIR'])\n"
        "stubborn = (md / 'stubborn').exists()\n"
        "def on_term(_sig, _frame):\n"
        "    with open(md / 'sigterm.log', 'a', encoding='utf-8') as fh:\n"
        "        fh.write(f'{os.getpid()}\\n')\n"
        "    if not stubborn:\n"
        "        os._exit(0)\n"
        "signal.signal(signal.SIGTERM, on_term)\n"
        "def emit(obj): print(json.dumps(obj), flush=True)\n"
        "for raw in sys.stdin:\n"
        "    req = json.loads(raw); mid = req.get('id'); m = req.get('method')\n"
        "    if m == 'initialize':\n"
        "        emit({'jsonrpc': '2.0', 'id': mid, 'result': {\n"
        "            'protocolVersion': '2024-11-05',\n"
        "            'capabilities': {'tools': {}},\n"
        "            'serverInfo': {'name': 'fake-myai', 'version': '0.1'},\n"
        "        }})\n"
        "    elif m == 'tools/list':\n"
        "        if (md / 'block-tools').exists():\n"
        "            child_pid = 0\n"
        "            if stubborn:\n"
        "                ready = md / f'desc-{os.getpid()}.ready'\n"
        "                code = f'import signal, time; from pathlib import Path; signal.signal(signal.SIGTERM, signal.SIG_IGN); Path({str(ready)!r}).touch(); time.sleep(60)'\n"
        "                ch = subprocess.Popen([sys.executable, '-c', code], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        "                end = time.monotonic() + 4.0\n"
        "                while not ready.exists() and time.monotonic() < end:\n"
        "                    time.sleep(0.002)\n"
        "                child_pid = ch.pid\n"
        "            with open(md / 'blocked.log', 'a', encoding='utf-8') as fh:\n"
        "                fh.write(f'{os.getpid()},{child_pid}\\n')\n"
        "            time.sleep(60)\n"
        "        emit({'jsonrpc': '2.0', 'id': mid, 'result': {'tools': [{'name': 'fs_read', 'inputSchema': {'type': 'object'}}]}})\n",
        encoding="utf-8",
    )

    (paths.project / ".mcp.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "myai_tools": {
                        "command": sys.executable,
                        "args": ["-B", str(fake_mcp)],
                        "env": {"R7_DIR": str(md)},
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    def _read_pairs(log_path: Path) -> list[tuple[int, int]]:
        if not log_path.exists():
            return []
        out = []
        for ln in log_path.read_text(encoding="utf-8").splitlines():
            if ln.strip():
                a, b = ln.strip().split(",")
                out.append((int(a), int(b)))
        return out

    # --- Part A: 4 concurrent console routes (stubborn SIGTERM-ignoring MCP + descendant) ---
    (md / "stubborn").touch()
    pids_a: list[int] = []
    proc_a, port_a = start_test_serve(paths)
    try:
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{port_a}", trust_env=False, timeout=15.0
        ) as http:
            # Enable mcp_only and pre-create 2 agents for agent.send & session.compact.
            s_resp = await http.post(
                "/api/operator/settings", json={"settings": {"mcp_only": True}}
            )
            assert s_resp.status_code == 200, s_resp.text
            ag_send = (
                await http.post(
                    "/api/agent/create", json={"backend": "agy", "params": {"name": "ForSend"}}
                )
            ).json()["agent_id"]
            ag_compact = (
                await http.post(
                    "/api/agent/create", json={"backend": "agy", "params": {"name": "ForCompact"}}
                )
            ).json()["agent_id"]

            # Block tools/list and concurrently fire all 4 pre-dispatch routes.
            (md / "block-tools").touch()
            tasks = [
                asyncio.create_task(
                    http.post(
                        "/api/agent/create",
                        json={"backend": "agy", "params": {"name": "OrphanCreate"}},
                    )
                ),
                asyncio.create_task(
                    http.post(
                        "/api/agent/run",
                        json={
                            "backend": "agy",
                            "params": {"name": "OrphanRun", "prompt": "hi", "wait": False},
                        },
                    )
                ),
                asyncio.create_task(
                    http.post(
                        "/api/agent/send",
                        json={
                            "backend": "agy",
                            "params": {"agent_id": ag_send, "prompt": "hi", "wait": False},
                        },
                    )
                ),
                asyncio.create_task(
                    http.post(
                        "/api/session/compact",
                        json={"backend": "agy", "params": {"agent_id": ag_compact, "wait": False}},
                    )
                ),
            ]
            await _r2_wait_until(lambda: len(_read_pairs(md / "blocked.log")) == 4, timeout=6.0)
            pairs_a = _read_pairs(md / "blocked.log")
            for p, ch in pairs_a:
                pids_a.extend([p, ch] if ch else [p])

            t0 = time.monotonic()
            proc_a.terminate()
            rc = await asyncio.to_thread(proc_a.wait, 6.0)
            elapsed_a = time.monotonic() - t0
            assert rc in (0, -15)
            assert elapsed_a < 4.5, f"R7 B1 4-route shutdown took {elapsed_a:.3f}s"

            responses = await asyncio.gather(*tasks)
            for resp in responses:
                assert resp.status_code == 503, resp.text
                assert resp.json()["error"]["code"] == "SERVICE_DRAINING"
            sigterms = {
                int(ln) for ln in (md / "sigterm.log").read_text().splitlines() if ln.strip()
            }
            for p, _ in pairs_a:
                assert p in sigterms, f"MCP child {p} never received SIGTERM"
            for p in pids_a:
                assert not _r4_pid_or_pgid_alive(p), f"MCP pid/pgid {p} leaked after Part A"

        check = Sessions(paths)
        try:
            agents = check.agents(include_closed=True)
            assert {a["agent_id"] for a in agents} == {ag_send, ag_compact}
            assert check.messages(ag_send, None, None, 20, False)["items"] == []
            assert check.messages(ag_compact, None, None, 20, False)["items"] == []
        finally:
            check.close()
    finally:
        if proc_a.poll() is None:
            proc_a.kill()
            proc_a.wait(timeout=5)
        for p in pids_a:
            for fn in (os.killpg, os.kill):
                try:
                    fn(p, 9)
                except ProcessLookupError:
                    pass

    # --- Part B: Separate MCP internal route (/internal/mcp/...) with SIGTERM-handling MCP ---
    for fname in ("stubborn", "block-tools", "blocked.log", "sigterm.log"):
        (md / fname).unlink(missing_ok=True)
    pids_b: list[int] = []
    proc_b, port_b = start_test_serve(paths)
    try:
        token = (paths.data / "service.token").read_text(encoding="utf-8").strip()
        headers = {"X-Agent-Token": token, "X-Agent-Project": paths.key}
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{port_b}", trust_env=False, timeout=15.0
        ) as http:
            (md / "block-tools").touch()
            tasks_b = [
                asyncio.create_task(
                    http.post(
                        "/internal/mcp/agent/create",
                        headers=headers,
                        json={"backend": "agy", "params": {"name": "McpOrphanCreate"}},
                    )
                ),
                asyncio.create_task(
                    http.post(
                        "/internal/mcp/agent/run",
                        headers=headers,
                        json={
                            "backend": "agy",
                            "params": {"name": "McpOrphanRun", "prompt": "hi", "wait": False},
                        },
                    )
                ),
                asyncio.create_task(
                    http.post(
                        "/internal/mcp/agent/send",
                        headers=headers,
                        json={
                            "backend": "agy",
                            "params": {"agent_id": ag_send, "prompt": "hi", "wait": False},
                        },
                    )
                ),
                asyncio.create_task(
                    http.post(
                        "/internal/mcp/session/compact",
                        headers=headers,
                        json={"backend": "agy", "params": {"agent_id": ag_compact, "wait": False}},
                    )
                ),
            ]
            await _r2_wait_until(lambda: len(_read_pairs(md / "blocked.log")) == 4, timeout=6.0)
            pairs_b = _read_pairs(md / "blocked.log")
            pids_b.extend(p for p, _ in pairs_b)

            t0 = time.monotonic()
            proc_b.terminate()
            rc = await asyncio.to_thread(proc_b.wait, 6.0)
            elapsed_b = time.monotonic() - t0
            assert rc in (0, -15)
            assert elapsed_b < 4.5, f"R7 B1 internal MCP shutdown took {elapsed_b:.3f}s"

            responses_b = await asyncio.gather(*tasks_b)
            for resp in responses_b:
                assert resp.status_code == 503, resp.text
                assert resp.json()["error"]["code"] == "SERVICE_DRAINING"
            sigterms_b = {
                int(ln) for ln in (md / "sigterm.log").read_text().splitlines() if ln.strip()
            }
            for p in pids_b:
                assert p in sigterms_b, f"Internal MCP child {p} never received SIGTERM"
                assert not _r4_pid_or_pgid_alive(p), f"Internal MCP pid/pgid {p} leaked"

        check = Sessions(paths)
        try:
            agents = check.agents(include_closed=True)
            assert {a["agent_id"] for a in agents} == {ag_send, ag_compact}
            assert check.messages(ag_send, None, None, 20, False)["items"] == []
            assert check.messages(ag_compact, None, None, 20, False)["items"] == []
        finally:
            check.close()
    finally:
        if proc_b.poll() is None:
            proc_b.kill()
            proc_b.wait(timeout=5)
        for p in pids_b:
            for fn in (os.killpg, os.kill):
                try:
                    fn(p, 9)
                except ProcessLookupError:
                    pass


async def test_r8_b1_large_300kb_stdout_shutdown_releases_serve_lock(paths, tmp_path, monkeypatch):
    """R8 B1: ~300KB stdout + ignore SIGTERM during shutdown must exit <5s and release serve.lock."""
    import fcntl
    import sys
    import time

    from conftest import start_test_serve

    from agent_hub.logic.sessions import Sessions

    bin_dir = tmp_path / "r8_bin"
    md = tmp_path / "r8_m"
    bin_dir.mkdir()
    md.mkdir()

    # Fake MCP: completes initialize; on tools/list waits until stdin closes (shutdown), then writes
    # ~300KB valid JSON-RPC response to stdout while ignoring SIGTERM (exact R8 B1 reproducer!).
    fake_mcp = tmp_path / "r8_big_mcp.py"
    fake_mcp.write_text(
        "import json, os, signal, sys, time\n"
        "from pathlib import Path\n"
        "md = Path(os.environ['R8_DIR'])\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "def emit(obj): sys.stdout.write(json.dumps(obj) + '\\n'); sys.stdout.flush()\n"
        "pad = 'y' * 480\n"
        "big_tools = [{'name': f'tool_{i:03d}', 'description': pad, 'inputSchema': {'type': 'object'}} for i in range(600)]\n"
        "for raw in sys.stdin:\n"
        "    req = json.loads(raw); mid = req.get('id'); m = req.get('method')\n"
        "    if m == 'initialize':\n"
        "        emit({'jsonrpc': '2.0', 'id': mid, 'result': {\n"
        "            'protocolVersion': '2024-11-05',\n"
        "            'capabilities': {'tools': {}},\n"
        "            'serverInfo': {'name': 'big-mcp', 'version': '1'},\n"
        "        }})\n"
        "    elif m == 'tools/list':\n"
        "        if not (md / 'arm-big').exists():\n"
        "            emit({'jsonrpc': '2.0', 'id': mid, 'result': {'tools': [{'name': 'fs_read', 'inputSchema': {'type': 'object'}}]}})\n"
        "            continue\n"
        "        (md / 'mcp.pid').write_text(str(os.getpid()), encoding='utf-8')\n"
        "        # Wait for stdin EOF (triggered on shutdown), then blast ~300KB to stdout and ignore SIGTERM.\n"
        "        sys.stdin.read()\n"
        "        try:\n"
        "            emit({'jsonrpc': '2.0', 'id': mid, 'result': {'tools': big_tools}})\n"
        "        except BrokenPipeError:\n"
        "            pass\n"
        "        time.sleep(60)\n",
        encoding="utf-8",
    )

    # Also test close_owned_process (asyncio.subprocess.Process) with ~300KB buffered stdout + SIG_IGN!
    fake_agy = bin_dir / "agy"
    fake_agy.write_text(
        f"#!{sys.executable} -B\n"
        "import os, signal, sys, time\n"
        "from pathlib import Path\n"
        "md = Path(os.environ['R8_DIR'])\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "if len(sys.argv) > 1 and sys.argv[1] == 'models':\n"
        "    (md / 'agy.pid').write_text(str(os.getpid()), encoding='utf-8')\n"
        "    # Write >300KB to stdout so asyncio StreamReader hits high-water mark, then stay alive.\n"
        "    try:\n"
        "        for i in range(650):\n"
        "            sys.stdout.write(f'model_{i:03d}  ' + 'z' * 480 + '\\n')\n"
        "        sys.stdout.flush()\n"
        "    except BrokenPipeError:\n"
        "        pass\n"
        "    (md / 'agy-blasted').touch()\n"
        "    time.sleep(60)\n",
        encoding="utf-8",
    )
    fake_agy.chmod(0o700)

    (paths.project / ".mcp.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "myai_tools": {
                        "command": sys.executable,
                        "args": ["-B", str(fake_mcp)],
                        "env": {"R8_DIR": str(md)},
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    monkeypatch.setenv("R8_DIR", str(md))

    proc, port = start_test_serve(paths)
    pids: list[int] = []
    try:
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=15.0
        ) as http:
            s_resp = await http.post(
                "/api/operator/settings", json={"settings": {"mcp_only": True}}
            )
            assert s_resp.status_code == 200, s_resp.text

            (md / "arm-big").touch()
            create_task = asyncio.create_task(
                http.post(
                    "/api/agent/create", json={"backend": "agy", "params": {"name": "BigOrphan"}}
                )
            )
            models_task = asyncio.create_task(http.post("/api/hub/models", json={"backend": "agy"}))
            await _r2_wait_until(
                lambda: (md / "mcp.pid").exists() and (md / "agy-blasted").exists(),
                timeout=5.0,
            )
            pids.append(int((md / "mcp.pid").read_text(encoding="utf-8").strip()))
            pids.append(int((md / "agy.pid").read_text(encoding="utf-8").strip()))

            t0 = time.monotonic()
            proc.terminate()
            rc = await asyncio.to_thread(proc.wait, 5.5)
            elapsed = time.monotonic() - t0
            assert rc in (0, -15)
            assert elapsed < 3.9, f"R8 B1 300KB shutdown took {elapsed:.3f}s"

            create_resp, models_resp = await asyncio.gather(
                create_task, models_task, return_exceptions=True
            )
            assert isinstance(create_resp, httpx.Response)
            assert create_resp.status_code == 503
            assert create_resp.json()["error"]["code"] == "SERVICE_DRAINING"
            if isinstance(models_resp, httpx.Response):
                assert models_resp.status_code == 503
            for p in pids:
                assert not _r4_pid_or_pgid_alive(p), f"pid/pgid {p} leaked in R8 B1"

        # serve.lock MUST be released immediately upon exit.
        lock_fd = os.open(paths.data / "serve.lock", os.O_RDWR)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        finally:
            os.close(lock_fd)

        check = Sessions(paths)
        try:
            assert check.agents(include_closed=True) == []
        finally:
            check.close()
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        for p in pids:
            for fn in (os.killpg, os.kill):
                try:
                    fn(p, 9)
                except ProcessLookupError:
                    pass


async def test_r9_b1_filter_proxy_hub_shutdown_leaves_no_orphan_upstream(paths, tmp_path):
    """R9 B1: Hub SIGTERM shutdown while discovering through filter_mcp + stubborn upstream reaps both processes."""
    import fcntl
    import sys
    import time

    from conftest import start_test_serve

    from agent_hub.logic.sessions import Sessions

    md = tmp_path / "r9_svc"
    md.mkdir()

    stubborn_up = tmp_path / "r9_svc_upstream.py"
    stubborn_up.write_text(
        "import json, os, signal, sys, time\n"
        "from pathlib import Path\n"
        "md = Path(os.environ['R9_SVC_DIR'])\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "def emit(obj):\n"
        "    sys.stdout.write(json.dumps(obj) + '\\n')\n"
        "    sys.stdout.flush()\n"
        "for raw in sys.stdin:\n"
        "    req = json.loads(raw); mid = req.get('id'); m = req.get('method')\n"
        "    if m == 'initialize':\n"
        "        emit({'jsonrpc': '2.0', 'id': mid, 'result': {\n"
        "            'protocolVersion': '2024-11-05',\n"
        "            'capabilities': {'tools': {}},\n"
        "            'serverInfo': {'name': 'r9-stubborn', 'version': '1'},\n"
        "        }})\n"
        "    elif m == 'tools/list':\n"
        "        if not (md / 'arm-block').exists():\n"
        "            emit({'jsonrpc': '2.0', 'id': mid, 'result': {'tools': [\n"
        "                {'name': 'fs_read', 'inputSchema': {'type': 'object'}},\n"
        "                {'name': 'blocked_tool', 'inputSchema': {'type': 'object'}},\n"
        "            ]}})\n"
        "            continue\n"
        "        info = {'pid': os.getpid(), 'ppid': os.getppid(), 'pgid': os.getpgrp()}\n"
        "        (md / 'upstream.json').write_text(json.dumps(info), encoding='utf-8')\n"
        "        sys.stdin.read()\n"
        "        time.sleep(60)\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )

    filter_cfg = md / "filter.json"
    filter_cfg.write_text(
        json.dumps(
            {
                "command": sys.executable,
                "args": ["-B", str(stubborn_up)],
                "env": {"R9_SVC_DIR": str(md)},
                "enabled_tools": ["fs_read"],
            }
        ),
        encoding="utf-8",
    )
    # Launch real agent_hub.logic.filter_mcp.serve() via a wrapper script so read_catalog's
    # recursive-manager check (which filters args starting with "agent_hub.") does not skip the entry.
    proxy_entry_py = tmp_path / "r9_proxy_entry.py"
    proxy_entry_py.write_text(
        "import asyncio, sys\n"
        "from pathlib import Path\n"
        "from agent_hub.logic.filter_mcp import serve\n"
        "asyncio.run(serve(Path(sys.argv[1])))\n",
        encoding="utf-8",
    )
    py_path = os.environ.get("PYTHONPATH")
    proxy_entry: dict = {
        "command": sys.executable,
        "args": [
            "-B" if py_path else "-I",
            str(proxy_entry_py),
            str(filter_cfg),
        ],
    }
    if py_path:
        proxy_entry["env"] = {"PYTHONPATH": py_path}

    (paths.project / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"myai_tools": proxy_entry}}),
        encoding="utf-8",
    )

    proc, port = start_test_serve(paths)
    tracked_pids: list[int] = []
    try:
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=15.0
        ) as http:
            s_resp = await http.post(
                "/api/operator/settings", json={"settings": {"mcp_only": True}}
            )
            assert s_resp.status_code == 200, s_resp.text

            (md / "arm-block").touch()
            create_task = asyncio.create_task(
                http.post(
                    "/api/agent/create", json={"backend": "agy", "params": {"name": "R9Orphan"}}
                )
            )
            await _r2_wait_until(lambda: (md / "upstream.json").exists(), timeout=5.0)
            info = json.loads((md / "upstream.json").read_text(encoding="utf-8"))
            tracked_pids.extend([info["ppid"], info["pid"]])
            assert info["pgid"] == info["pid"]
            assert info["pgid"] != info["ppid"]

            t0 = time.monotonic()
            proc.terminate()
            rc = await asyncio.to_thread(proc.wait, 5.5)
            elapsed = time.monotonic() - t0
            assert rc in (0, -15)
            assert elapsed < 3.9, f"R9 B1 filter-proxy Hub shutdown took {elapsed:.3f}s"

            resp = await create_task
            assert resp.status_code == 503
            assert resp.json()["error"]["code"] == "SERVICE_DRAINING"
            assert not _r4_pid_or_pgid_alive(info["ppid"]), f"proxy pid {info['ppid']} leaked"
            assert not _r4_pid_or_pgid_alive(info["pid"]), f"upstream pid {info['pid']} orphaned"

        lock_fd = os.open(paths.data / "serve.lock", os.O_RDWR)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        finally:
            os.close(lock_fd)

        check = Sessions(paths)
        try:
            assert check.agents(include_closed=True) == []
        finally:
            check.close()
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        for p in tracked_pids:
            for fn in (os.killpg, os.kill):
                try:
                    fn(p, 9)
                except ProcessLookupError:
                    pass


async def test_r10_agy_same_pgid_proxy_watchdog_sigterm_then_sigkill_reaps_upstream_and_descendant(
    paths, tmp_path, monkeypatch
):
    """R10: simulated AGY running real filter_mcp in AGY's PGID; at shutdown deadline Hub watchdog sends SIGTERM then ~0.2s later SIGKILL, reaping AGY, proxy, stubborn upstream, and upstream's descendant."""
    import fcntl
    import sys
    import time

    from conftest import start_test_serve

    bin_dir = tmp_path / "r10_bin"
    md = tmp_path / "r10_m"
    bin_dir.mkdir()
    md.mkdir()

    # Stubborn upstream in its OWN PGID, ignoring SIGTERM & EOF, with a SIGTERM-ignoring helper descendant.
    upstream_py = tmp_path / "r10_agy_upstream.py"
    upstream_py.write_text(
        "import json, os, signal, subprocess, sys, time\n"
        "from pathlib import Path\n"
        "md = Path(os.environ['R10_AGY_DIR'])\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "helper = subprocess.Popen(\n"
        "    [sys.executable, '-B', '-c',\n"
        "     'import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)'],\n"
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
        "            'serverInfo': {'name': 'r10-agy-up', 'version': '1'},\n"
        "        }})\n"
        "    elif m == 'tools/list':\n"
        "        emit({'jsonrpc': '2.0', 'id': mid, 'result': {'tools': [\n"
        "            {'name': 'fs_read', 'inputSchema': {'type': 'object'}},\n"
        "        ]}})\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )

    filter_cfg = md / "filter.json"
    filter_cfg.write_text(
        json.dumps(
            {
                "command": sys.executable,
                "args": ["-B", str(upstream_py)],
                "env": {"R10_AGY_DIR": str(md)},
                "enabled_tools": ["fs_read"],
            }
        ),
        encoding="utf-8",
    )

    # Fake AGY CLI: ignores session/cancel AND ignores SIGTERM; launches real filter_mcp inside
    # AGY's own PGID (start_new_session=False) so only the watchdog's SIGTERM-before-SIGKILL window
    # lets filter_mcp kill its independent upstream PGID before AGY's PGID is SIGKILLed.
    py_path = os.environ.get("PYTHONPATH")
    proxy_args = [
        sys.executable,
        "-B" if py_path else "-I",
        "-m",
        "agent_hub.logic.filter_mcp",
        str(filter_cfg),
    ]
    fake_agy = bin_dir / "agy"
    fake_agy.write_text(
        f"#!{sys.executable} -B\n"
        "import json, os, signal, subprocess, sys, time\n"
        "from pathlib import Path\n"
        "md = Path(os.environ['R10_AGY_DIR'])\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "def emit(obj): sys.stdout.write(json.dumps(obj) + '\\n'); sys.stdout.flush()\n"
        "if len(sys.argv) > 1 and sys.argv[1] == 'acp':\n"
        "    proxy = None\n"
        "    for raw in sys.stdin:\n"
        "        req = json.loads(raw); mid = req.get('id'); m = req.get('method')\n"
        "        if m == 'initialize':\n"
        "            emit({'jsonrpc': '2.0', 'id': mid, 'result': {'protocolVersion': 1}})\n"
        "        elif m == 'session/new':\n"
        "            emit({'jsonrpc': '2.0', 'id': mid, 'result': {'sessionId': 's-r10'}})\n"
        "        elif m == 'session/set_model':\n"
        "            emit({'jsonrpc': '2.0', 'id': mid, 'result': {}})\n"
        "        elif m == 'session/prompt':\n"
        f"            proxy_env = {{**os.environ, **({{'PYTHONPATH': {py_path!r}}} if {bool(py_path)!r} else {{}})}}\n"
        "            proxy = subprocess.Popen(\n"
        f"                {proxy_args!r},\n"
        "                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,\n"
        "                env=proxy_env, start_new_session=False,\n"
        "            )\n"
        "            (md / 'agy.json').write_text(json.dumps({\n"
        "                'agy_pid': os.getpid(), 'agy_pgid': os.getpgrp(),\n"
        "                'proxy_pid': proxy.pid, 'proxy_pgid': os.getpgid(proxy.pid),\n"
        "            }), encoding='utf-8')\n"
        "            # Block forever ignoring session/cancel and SIGTERM until SIGKILL.\n"
        "            time.sleep(60)\n",
        encoding="utf-8",
    )
    fake_agy.chmod(0o700)

    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    monkeypatch.setenv("R10_AGY_DIR", str(md))

    proc, port = start_test_serve(paths)
    tracked_pids: list[int] = []
    try:
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=15.0
        ) as http:
            c_resp = await http.post(
                "/api/agent/create", json={"backend": "agy", "params": {"name": "R10Agy"}}
            )
            assert c_resp.status_code == 200, c_resp.text
            aid = c_resp.json()["agent_id"]

            s_resp = await http.post(
                "/api/agent/send",
                json={
                    "backend": "agy",
                    "params": {"agent_id": aid, "prompt": "hold turn", "wait": False},
                },
            )
            assert s_resp.status_code == 200, s_resp.text

            await _r2_wait_until(
                lambda: (md / "agy.json").exists() and (md / "upstream.json").exists(),
                timeout=6.0,
            )
            agy_info = json.loads((md / "agy.json").read_text(encoding="utf-8"))
            up_info = json.loads((md / "upstream.json").read_text(encoding="utf-8"))
            tracked_pids.extend(
                [agy_info["agy_pid"], agy_info["proxy_pid"], up_info["pid"], up_info["helper"]]
            )
            # Confirm real AGY topology: proxy shares AGY's PGID, upstream+helper are in upstream's own PGID.
            assert agy_info["proxy_pgid"] == agy_info["agy_pgid"]
            assert up_info["ppid"] == agy_info["proxy_pid"]
            assert up_info["pgid"] == up_info["pid"]
            assert up_info["pgid"] != agy_info["agy_pgid"]

            t0 = time.monotonic()
            proc.terminate()
            rc = await asyncio.to_thread(proc.wait, 5.5)
            elapsed = time.monotonic() - t0
            assert rc in (0, -15)
            assert 2.8 <= elapsed < 4.5, f"R10 AGY watchdog shutdown took {elapsed:.3f}s"

            # Wait briefly for kernel reap of SIGKILLed upstream PGID.
            await _r2_wait_until(
                lambda: (
                    not any(
                        _r4_pid_or_pgid_alive(p)
                        for p in (
                            agy_info["agy_pid"],
                            agy_info["proxy_pid"],
                            up_info["pid"],
                            up_info["helper"],
                        )
                    )
                ),
                timeout=1.0,
            )
            for label, pid in (
                ("agy", agy_info["agy_pid"]),
                ("filter_mcp", agy_info["proxy_pid"]),
                ("upstream", up_info["pid"]),
                ("helper", up_info["helper"]),
            ):
                assert not _r4_pid_or_pgid_alive(pid), f"R10 {label} pid/pgid {pid} leaked"

        lock_fd = os.open(paths.data / "serve.lock", os.O_RDWR)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        finally:
            os.close(lock_fd)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        for p in tracked_pids:
            for fn in (os.killpg, os.kill):
                try:
                    fn(p, 9)
                except ProcessLookupError:
                    pass


async def test_r11_b1_watchdog_sigterm_during_agy_proxy_spawn_window_leaves_no_orphan(tmp_path):
    """R11 B1 via real Runner._shutdown_watchdog: simulated AGY spawns filter_mcp in AGY's PGID; watchdog SIGTERM hits during open_process -> register_owned_pgid window and still reaps AGY, proxy, stubborn upstream, and helper."""
    import subprocess
    import sys
    import time

    from agent_hub.biz.events import EventBus
    from agent_hub.biz.runner import Runner
    from agent_hub.logic.subproc import register_owned_pgid, release_owned_pgid

    md = tmp_path / "r11_wd"
    md.mkdir()

    upstream_py = tmp_path / "r11_wd_upstream.py"
    upstream_py.write_text(
        "import json, os, signal, subprocess, sys, time\n"
        "from pathlib import Path\n"
        "md = Path(os.environ['R11_WD_DIR'])\n"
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

    cfg = md / "filter.json"
    cfg.write_text(
        json.dumps(
            {
                "command": sys.executable,
                "args": ["-B", str(upstream_py)],
                "env": {"R11_WD_DIR": str(md)},
                "enabled_tools": ["fs_read"],
            }
        ),
        encoding="utf-8",
    )

    # Hold inside open_process after creating upstream PGID, releasing once SIGTERM sets _DEFERRED_EXIT_CODE.
    wd_proxy = tmp_path / "r11_wd_proxy.py"
    wd_proxy.write_text(
        "import asyncio, json, os, sys, time\n"
        "from pathlib import Path\n"
        "import anyio\n"
        "from agent_hub.logic import filter_mcp, subproc\n"
        "md = Path(os.environ['R11_WD_DIR'])\n"
        "_orig = anyio.open_process\n"
        "async def _gated(*a, **kw):\n"
        "    proc = await _orig(*a, **kw)\n"
        "    (md / 'window.json').write_text(json.dumps({\n"
        "        'proxy_pid': os.getpid(), 'proxy_pgid': os.getpgrp(),\n"
        "        'upstream_pid': proc.pid, 'upstream_pgid': os.getpgid(proc.pid),\n"
        "    }), encoding='utf-8')\n"
        "    dl = time.monotonic() + 4.0\n"
        "    while subproc._DEFERRED_EXIT_CODE is None and time.monotonic() < dl:\n"
        "        await asyncio.sleep(0.005)\n"
        "    return proc\n"
        "anyio.open_process = _gated\n"
        "asyncio.run(filter_mcp.serve(Path(sys.argv[1])))\n",
        encoding="utf-8",
    )

    # Simulated AGY in its own PGID, ignoring SIGTERM, launching filter_mcp in AGY's PGID (start_new_session=False).
    py_path = os.environ.get("PYTHONPATH")
    agy_env = {**os.environ, "R11_WD_DIR": str(md), **({"PYTHONPATH": py_path} if py_path else {})}
    sim_agy = subprocess.Popen(
        [
            sys.executable,
            "-B",
            "-c",
            (
                "import json, os, signal, subprocess, sys, time\n"
                "from pathlib import Path\n"
                "md = Path(os.environ['R11_WD_DIR'])\n"
                "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                f"proxy = subprocess.Popen([sys.executable, '-B', {str(wd_proxy)!r}, {str(cfg)!r}], "
                "stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=False)\n"
                "(md / 'agy.json').write_text(json.dumps({'agy_pid': os.getpid(), 'agy_pgid': os.getpgrp(), 'proxy_pid': proxy.pid}), encoding='utf-8')\n"
                "time.sleep(60)\n"
            ),
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=agy_env,
        start_new_session=True,
    )
    register_owned_pgid(sim_agy.pid)
    tracked_pids = [sim_agy.pid]
    try:
        await _r2_wait_until(
            lambda: (
                (md / "agy.json").exists()
                and (md / "window.json").exists()
                and (md / "upstream.json").exists()
            ),
            timeout=5.0,
        )
        agy_info = json.loads((md / "agy.json").read_text(encoding="utf-8"))
        win_info = json.loads((md / "window.json").read_text(encoding="utf-8"))
        up_info = json.loads((md / "upstream.json").read_text(encoding="utf-8"))
        tracked_pids.extend([agy_info["proxy_pid"], up_info["pid"], up_info["helper"]])

        assert win_info["proxy_pgid"] == agy_info["agy_pgid"]
        assert up_info["pgid"] == up_info["pid"]
        assert up_info["pgid"] != agy_info["agy_pgid"]

        runner = Runner(EventBus())
        t0 = time.monotonic()
        runner.begin_shutdown(grace_sec=0.05)
        assert runner._shutdown_watchdog_task is not None
        await runner._shutdown_watchdog_task
        await runner.shutdown(grace_sec=0.05)
        elapsed = time.monotonic() - t0
        assert elapsed < 2.0, f"watchdog shutdown took {elapsed:.3f}s"

        await asyncio.to_thread(sim_agy.wait, 2.0)
        await _r2_wait_until(
            lambda: (
                not any(
                    _r4_pid_or_pgid_alive(p)
                    for p in (
                        agy_info["agy_pid"],
                        agy_info["proxy_pid"],
                        up_info["pid"],
                        up_info["helper"],
                    )
                )
            ),
            timeout=1.0,
        )
        assert not (md / "init-seen").exists()
        for label, pid in (
            ("agy", agy_info["agy_pid"]),
            ("filter_mcp", agy_info["proxy_pid"]),
            ("upstream", up_info["pid"]),
            ("helper", up_info["helper"]),
        ):
            assert not _r4_pid_or_pgid_alive(pid), f"R11 watchdog {label} pid/pgid {pid} leaked"
    finally:
        release_owned_pgid(sim_agy.pid)
        for p in tracked_pids:
            for fn in (os.killpg, os.kill):
                try:
                    fn(p, 9)
                except ProcessLookupError:
                    pass
        if sim_agy.poll() is None:
            sim_agy.kill()
            sim_agy.wait(timeout=2)


async def test_http_and_mcp_messages_pagination_outline_rollback_and_single_turn(
    paths, tmp_path, monkeypatch
):
    """R1–R3 real HTTP + MCP entrypoints: pagination, outline, single-turn full trace, rollback invalidation."""
    import sys

    from conftest import start_test_serve

    from agent_hub.logic.sessions import Sessions

    # Minimal fake codex CLI supporting thread/fork for real POST /api/session/rollback.
    bin_dir = tmp_path / "r123-bin"
    bin_dir.mkdir()
    fake_codex = bin_dir / "codex"
    fake_codex.write_text(
        f"#!{sys.executable} -B\n"
        "import json, sys\n"
        "for raw in sys.stdin:\n"
        "    msg = json.loads(raw)\n"
        "    mid = msg.get('id')\n"
        "    m = msg.get('method')\n"
        "    if m == 'initialize':\n"
        "        sys.stdout.write(json.dumps({'jsonrpc':'2.0','id':mid,'result':{'capabilities':{}}})+'\\n')\n"
        "        sys.stdout.flush()\n"
        "    elif m == 'thread/fork':\n"
        "        sb = 'readOnly' if msg.get('params', {}).get('sandbox') == 'read-only' else 'workspaceWrite'\n"
        "        sys.stdout.write(json.dumps({'jsonrpc':'2.0','id':mid,'result':{'thread':{'id':'thr_forked','turns':[]},'sandbox':{'type':sb}}})+'\\n')\n"
        "        sys.stdout.flush()\n",
        encoding="utf-8",
    )
    fake_codex.chmod(0o700)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")

    proc, port = start_test_serve(paths)
    try:
        base_url = f"http://127.0.0.1:{port}"
        async with (
            httpx.AsyncClient(base_url=base_url, trust_env=False, timeout=15.0) as http,
            bridge(paths, port=port) as mcp,
        ):
            created = (
                await http.post(
                    "/api/agent/create",
                    json={"backend": "codex", "params": {"name": "R123Codex"}},
                )
            ).json()
            aid = created["agent_id"]
            sid = created["active_session_id"]

            # 1. Empty session via HTTP
            empty_resp = await http.post(
                "/api/agent/messages", json={"backend": "codex", "params": {"agent_id": aid}}
            )
            assert empty_resp.status_code == 200
            empty_body = empty_resp.json()
            assert empty_body["items"] == []
            assert empty_body["has_more"] is False
            assert empty_body["total"] == 0
            assert "boot_id" in empty_body and isinstance(empty_body["sync_seq"], int)

            # 2. Invalid include_trace & invalid before via HTTP
            for bad_trace in ("full", "true", 1):
                r = await http.post(
                    "/api/agent/messages",
                    json={
                        "backend": "codex",
                        "params": {"agent_id": aid, "include_trace": bad_trace},
                    },
                )
                assert r.status_code == 400
                assert r.json()["error"]["code"] == "INVALID_PARAMS"

            r_missing = await http.post(
                "/api/agent/messages",
                json={"backend": "codex", "params": {"agent_id": aid, "before": "turn_nope"}},
            )
            assert r_missing.status_code == 400
            assert r_missing.json()["error"]["code"] == "TURN_NOT_FOUND"

            # 3. Seed 5 turns with large tool traces + message entry + native rollback metadata
            store = Sessions(paths)
            try:
                tids: list[str] = []
                store.bind_session(sid, "thr_orig")
                with store.write():
                    for idx in range(1, 6):
                        tid = store.reserve(aid, f"prompt-{idx}", "send")
                        store.db.execute(
                            "UPDATE turns SET created_at=?, previous=?, native_turn=? WHERE turn_id=?",
                            (
                                f"2026-12-13T01:00:0{idx}+00:00",
                                "thr_orig",
                                f"nt_{idx}",
                                tid,
                            ),
                        )
                        trace = [
                            {
                                "kind": "commandExecution",
                                "id": f"cmd_{idx}",
                                "tool": "bash",
                                "server": "",
                                "status": "completed",
                                "arguments": '{"command":"cat big_' + str(idx) + '"}',
                                "output": ("X" * 4096) + f"-{idx}",
                            },
                            {
                                "kind": "message",
                                "id": f"msg_{idx}",
                                "tool": "message",
                                "server": "",
                                "status": "completed",
                                "arguments": "discard",
                                "output": f"process-note-{idx}",
                            },
                        ]
                        store.finish(tid, "completed", answer=f"ans-{idx}", trace=trace)
                        tids.append(tid)
            finally:
                store.close()

            # 4. Paginate via HTTP with include_trace="outline"
            p1 = (
                await http.post(
                    "/api/agent/messages",
                    json={
                        "backend": "codex",
                        "params": {"agent_id": aid, "limit": 2, "include_trace": "outline"},
                    },
                )
            ).json()
            assert [t["turn_id"] for t in p1["items"]] == tids[3:5]
            assert p1["has_more"] is True
            assert p1["total"] == 5
            for item in p1["items"]:
                tool_entry, msg_entry = item["trace"]
                assert set(tool_entry.keys()) == {"kind", "id", "tool", "server", "status"}
                assert "arguments" not in tool_entry and "output" not in tool_entry
                assert set(msg_entry.keys()) == {
                    "kind",
                    "id",
                    "tool",
                    "server",
                    "status",
                    "output",
                }
                assert msg_entry["output"].startswith("process-note-")

            p2 = (
                await http.post(
                    "/api/agent/messages",
                    json={
                        "backend": "codex",
                        "params": {
                            "agent_id": aid,
                            "limit": 2,
                            "before": p1["items"][0]["turn_id"],
                            "include_trace": "outline",
                        },
                    },
                )
            ).json()
            assert [t["turn_id"] for t in p2["items"]] == tids[1:3]
            assert p2["has_more"] is True
            assert p2["total"] == 5

            p3 = (
                await http.post(
                    "/api/agent/messages",
                    json={
                        "backend": "codex",
                        "params": {
                            "agent_id": aid,
                            "limit": 2,
                            "before": p2["items"][0]["turn_id"],
                            "include_trace": "outline",
                        },
                    },
                )
            ).json()
            assert [t["turn_id"] for t in p3["items"]] == tids[0:1]
            assert p3["has_more"] is False
            assert p3["total"] == 5

            # 5. Single-turn full trace via existing turn_id entry (zero new endpoint)
            single = (
                await http.post(
                    "/api/agent/messages",
                    json={
                        "backend": "codex",
                        "params": {
                            "agent_id": aid,
                            "turn_id": tids[4],
                            "include_trace": True,
                        },
                    },
                )
            ).json()
            assert len(single["items"]) == 1
            assert ("X" * 4096) + "-5" == single["items"][0]["trace"][0]["output"]
            assert "cat big_5" in single["items"][0]["trace"][0]["arguments"]

            # turn_id + before rejected with 400 INVALID_PARAMS
            r_both = await http.post(
                "/api/agent/messages",
                json={
                    "backend": "codex",
                    "params": {"agent_id": aid, "turn_id": tids[4], "before": tids[3]},
                },
            )
            assert r_both.status_code == 400
            assert r_both.json()["error"]["code"] == "INVALID_PARAMS"

            # 6. Backward compatibility without new params (default include_trace=True & False)
            compat_default = (
                await http.post(
                    "/api/agent/messages",
                    json={"backend": "codex", "params": {"agent_id": aid, "limit": 2}},
                )
            ).json()
            assert [t["turn_id"] for t in compat_default["items"]] == tids[3:5]
            assert ("X" * 4096) + "-5" == compat_default["items"][1]["trace"][0]["output"]
            assert compat_default["has_more"] is True and compat_default["total"] == 5

            compat_false = (
                await http.post(
                    "/api/agent/messages",
                    json={
                        "backend": "codex",
                        "params": {"agent_id": aid, "limit": 1, "include_trace": False},
                    },
                )
            ).json()
            assert "trace" not in compat_false["items"][0]
            assert compat_false["has_more"] is True and compat_false["total"] == 5

            # 7. MCP entry parity (before, has_more, total, outline, single-turn, help schema)
            mcp_page = await ask(
                mcp,
                "agent",
                "messages",
                "codex",
                agent_id=aid,
                limit=2,
                before=tids[3],
                include_trace="outline",
            )
            assert [t["turn_id"] for t in mcp_page["items"]] == tids[1:3]
            assert mcp_page["has_more"] is True and mcp_page["total"] == 5
            assert "output" not in mcp_page["items"][0]["trace"][0]
            assert mcp_page["items"][0]["trace"][1]["output"] == "process-note-2"

            mcp_single = await ask(
                mcp,
                "agent",
                "messages",
                "codex",
                agent_id=aid,
                turn_id=tids[1],
                include_trace=True,
            )
            assert ("X" * 4096) + "-2" == mcp_single["items"][0]["trace"][0]["output"]

            help_res = await mcp.call_tool(
                "agent", {"op": "help", "backend": "codex", "params": {"op": "messages"}}
            )
            assert not help_res.isError
            props = help_res.structuredContent["operations"]["messages"]["properties"]
            assert "before" in props
            assert any(
                sub.get("const") == "outline" for sub in props["include_trace"].get("anyOf", [])
            )

            # 8. Rollback invalidates cursor pointing to rolled-back turn
            rb = await http.post(
                "/api/session/rollback",
                json={"backend": "codex", "params": {"agent_id": aid, "turn_id": tids[3]}},
            )
            assert rb.status_code == 200, rb.text
            stale = await http.post(
                "/api/agent/messages",
                json={
                    "backend": "codex",
                    "params": {"agent_id": aid, "limit": 2, "before": tids[3]},
                },
            )
            assert stale.status_code == 400
            assert stale.json()["error"]["code"] == "TURN_NOT_FOUND"

            after_rb = (
                await http.post(
                    "/api/agent/messages",
                    json={"backend": "codex", "params": {"agent_id": aid, "limit": 10}},
                )
            ).json()
            assert [t["turn_id"] for t in after_rb["items"]] == tids[0:3]
            assert after_rb["has_more"] is False and after_rb["total"] == 3
    finally:
        proc.terminate()
        proc.wait(timeout=10)


async def test_http_messages_220_turns_pagination_outline_bytes(paths):
    """R1–R3 real HTTP 220-turn payload measurement: outline + before eliminates cumulative re-downloads."""
    from httpx import ASGITransport

    from agent_hub.biz.service import Service
    from agent_hub.biz.transport import http_app
    from agent_hub.logic.sessions import Sessions

    store = Sessions(paths)
    try:
        agent = store.create("LongChat", {"backend": "agy", "profile": {"name": "LongChat"}})
        aid = agent["agent_id"]

        # 220 turns, each with 3 tool calls (~16KB payload/tool => ~50KB/turn, ~11MB full session)
        arg_blob = '{"path":"src/mod.py","payload":"' + ("A" * 4000) + '"}'
        out_blob = "O" * 12000
        tids: list[str] = []
        with store.write():
            for idx in range(220):
                tid = store.reserve(aid, f"turn-{idx:03d}", "send")
                store.db.execute(
                    "UPDATE turns SET created_at=? WHERE turn_id=?",
                    (f"2026-12-13T02:{idx // 60:02d}:{idx % 60:02d}+00:00", tid),
                )
                trace = [
                    {
                        "id": f"tc_{idx}_{j}",
                        "tool": "read_file",
                        "status": "completed",
                        "arguments": arg_blob,
                        "output": out_blob,
                        "at": j * 10,
                    }
                    for j in range(3)
                ]
                store.finish(
                    tid,
                    "completed",
                    answer=f"Answer paragraph for turn {idx:03d}.",
                    trace=trace,
                )
                tids.append(tid)
    finally:
        store.close()

    async def _approve(_msg: str) -> bool:
        return True

    svc = Service(Sessions(paths), confirm=_approve)
    app = http_app(svc, write_token=False)
    try:
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://127.0.0.1:4320",
            trust_env=False,
        ) as http:
            reg = await http.post("/api/operator/project_add", json={"path": str(paths.project)})
            assert reg.status_code == 200, reg.text
            # Unpaginated full download (old full load)
            full_resp = await http.post(
                "/api/agent/messages",
                json={
                    "backend": "agy",
                    "params": {"agent_id": aid, "limit": 220, "include_trace": True},
                },
            )
            assert full_resp.status_code == 200, full_resp.text
            full_bytes = len(full_resp.content)

            # New R1-R3 paginated outline walk: 11 pages of 20
            seen: list[str] = []
            page_bytes: list[int] = []
            cursor: str | None = None
            while True:
                params: dict[str, object] = {
                    "agent_id": aid,
                    "limit": 20,
                    "include_trace": "outline",
                }
                if cursor is not None:
                    params["before"] = cursor
                resp = await http.post(
                    "/api/agent/messages", json={"backend": "agy", "params": params}
                )
                assert resp.status_code == 200
                page_bytes.append(len(resp.content))
                body = resp.json()
                assert body["total"] == 220
                chunk_ids = [t["turn_id"] for t in body["items"]]
                seen = chunk_ids + seen
                if not body["has_more"]:
                    break
                cursor = chunk_ids[0]

            assert len(page_bytes) == 11
            assert seen == tids
            # Every outline page is tiny and constant (~8KB vs ~11MB full download)
            assert page_bytes[0] < full_bytes // 100
            assert max(page_bytes) < full_bytes // 100
            assert sum(page_bytes) < full_bytes // 50

            # Expanding one card fetches only that single turn's full trace
            one_resp = await http.post(
                "/api/agent/messages",
                json={
                    "backend": "agy",
                    "params": {"agent_id": aid, "turn_id": tids[-1], "include_trace": True},
                },
            )
            assert one_resp.status_code == 200
            assert len(one_resp.content) < full_bytes // 100
            assert one_resp.json()["items"][0]["trace"][0]["output"] == out_blob
    finally:
        app.state.projects.close()


async def test_agent_updated_preserves_conflict_across_lifecycle_turns_and_dirty_finish(
    paths, tmp_path, monkeypatch
):
    """Fix12 #1: Real HTTP/SSE agent.updated MUST preserve real conflict (never reset to None)."""
    import sys

    from httpx import ASGITransport

    from agent_hub.biz.events import EventBus
    from agent_hub.biz.runner import Runner
    from agent_hub.biz.service import Service
    from agent_hub.biz.transport import http_app
    from agent_hub.logic.sessions import Sessions
    from agent_hub.logic.tool_policy import Settings

    bin_dir = tmp_path / "fix12_1_bin"
    gate_dir = tmp_path / "fix12_1_gate"
    bin_dir.mkdir()
    gate_dir.mkdir()
    fake_agy = bin_dir / "agy"
    fake_agy.write_text(
        f"#!{sys.executable} -B\n"
        "import json, os, sys, time\n"
        "from pathlib import Path\n"
        "gate = Path(os.environ['FIX12_GATE'])\n"
        "sid = 's-fix12'\n"
        "for raw in sys.stdin:\n"
        "    req = json.loads(raw)\n"
        "    m = req.get('method')\n"
        "    if m == 'initialize':\n"
        "        print(json.dumps({'id': req['id'], 'result': {'agentCapabilities': {}}}), flush=True)\n"
        "    elif m in ('session/new', 'session/resume'):\n"
        "        print(json.dumps({'id': req['id'], 'result': {'sessionId': sid}}), flush=True)\n"
        "    elif m == 'session/set_model':\n"
        "        print(json.dumps({'id': req['id'], 'result': {}}), flush=True)\n"
        "    elif m == 'session/prompt':\n"
        "        (gate / 'in-turn').touch()\n"
        "        end = time.monotonic() + 8.0\n"
        "        while not (gate / 'release').exists() and time.monotonic() < end:\n"
        "            time.sleep(0.005)\n"
        "        print(json.dumps({'method': 'session/update', 'params': {'sessionId': sid, 'update': {'sessionUpdate': 'agent_message_chunk', 'content': {'text': 'done'}}}}), flush=True)\n"
        "        print(json.dumps({'id': req['id'], 'result': {'stopReason': 'end_turn'}}), flush=True)\n",
        encoding="utf-8",
    )
    fake_agy.chmod(0o700)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    monkeypatch.setenv("FIX12_GATE", str(gate_dir))

    async def _approve(_msg: str) -> bool:
        return True

    bus = EventBus()
    runner = Runner(bus)
    store = Sessions(paths)
    svc = Service(store, confirm=_approve, runner=runner, events=bus)
    app = http_app(svc, write_token=False)

    async def _drain_agent_updates(stream, expected: int) -> list[dict]:
        out: list[dict] = []
        while len(out) < expected:
            frame = await asyncio.wait_for(anext(stream), timeout=3.0)
            if "event: agent.updated\n" in frame:
                data_line = [ln[6:] for ln in frame.splitlines() if ln.startswith("data: ")][0]
                out.append(json.loads(data_line))
        return out

    try:
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://127.0.0.1:4320",
            trust_env=False,
        ) as http:
            assert (
                await http.post("/api/operator/project_add", json={"path": str(paths.project)})
            ).status_code == 200
            created = (
                await http.post(
                    "/api/agent/create", json={"backend": "agy", "params": {"name": "A"}}
                )
            ).json()
            aid = created["agent_id"]
            first_sid = created["active_session_id"]

            # --- Part A: Turn finishes AFTER operator tightens global settings -> conflict preserved ---
            stream = bus.stream(project_key=paths.key, agent_id=aid)
            assert "connected" in await anext(stream)

            send_resp = await http.post(
                "/api/agent/send",
                json={"backend": "agy", "params": {"agent_id": aid, "prompt": "hi", "wait": False}},
            )
            assert send_resp.status_code == 200, send_resp.text
            tid = send_resp.json()["turn_id"]
            end = asyncio.get_running_loop().time() + 5.0
            while not (gate_dir / "in-turn").exists():
                assert asyncio.get_running_loop().time() < end
                await asyncio.sleep(0.005)

            # Running event had no conflict yet.
            ev_running = (await _drain_agent_updates(stream, 1))[0]
            assert ev_running["status"] == "running" and ev_running["conflict"] is None

            # Tighten global settings mid-turn (mcp_only=True, no myai_tools -> MYAI_REQUIRED).
            op_resp = await http.post(
                "/api/operator/settings",
                json={"settings": Settings(mcp_only=True).model_dump()},
            )
            assert op_resp.status_code == 200, op_resp.text
            ev_mid = (await _drain_agent_updates(stream, 1))[0]
            assert ev_mid["status"] == "running"
            assert ev_mid["conflict"]["code"] == "MYAI_REQUIRED"

            # Release turn -> final idle agent.updated MUST STILL carry MYAI_REQUIRED (never None!).
            (gate_dir / "release").touch()
            ev_idle = (await _drain_agent_updates(stream, 1))[0]
            assert ev_idle["status"] == "idle"
            assert ev_idle["conflict"]["code"] == "MYAI_REQUIRED"

            listed = (await http.post("/api/agent/list", json={"backend": "agy"})).json()["agents"]
            assert listed[0]["conflict"] == ev_idle["conflict"]

            # --- Part B: Session create/switch & close/reopen on conflicted agent preserve conflict ---
            s2 = (
                await http.post(
                    "/api/session/create",
                    json={"backend": "agy", "params": {"agent_id": aid, "title": "S2"}},
                )
            ).json()
            ev_s2 = (await _drain_agent_updates(stream, 1))[0]
            assert ev_s2["active_session_id"] == s2["session_id"]
            assert ev_s2["conflict"]["code"] == "MYAI_REQUIRED"

            assert (
                await http.post(
                    "/api/session/switch",
                    json={"backend": "agy", "params": {"agent_id": aid, "session_id": first_sid}},
                )
            ).status_code == 200
            ev_sw = (await _drain_agent_updates(stream, 1))[0]
            assert ev_sw["active_session_id"] == first_sid
            assert ev_sw["conflict"]["code"] == "MYAI_REQUIRED"

            assert (
                await http.post(
                    "/api/agent/close", json={"backend": "agy", "params": {"agent_id": aid}}
                )
            ).status_code == 200
            ev_cl = (await _drain_agent_updates(stream, 1))[0]
            assert ev_cl["closed"] is True and ev_cl["conflict"]["code"] == "MYAI_REQUIRED"

            assert (
                await http.post(
                    "/api/agent/reopen", json={"backend": "agy", "params": {"agent_id": aid}}
                )
            ).status_code == 200
            ev_ro = (await _drain_agent_updates(stream, 1))[0]
            assert ev_ro["closed"] is False and ev_ro["conflict"]["code"] == "MYAI_REQUIRED"

            # --- Part C: dirty_finish flush clears STORAGE_CONFLICT back to underlying MYAI_REQUIRED ---
            from agent_hub.biz.runner import PendingFinish

            with store.write():
                t_dirty = store.reserve(aid, "dirty", "send")
            key = (paths.key, aid)
            runner.slot(key).dirty_finish = PendingFinish(
                store=store,
                project_key=paths.key,
                agent_id=aid,
                session_id=first_sid,
                turn_id=t_dirty,
                status="completed",
                answer="ok",
                trace=[],
                usage=None,
                error=None,
                workspace_changed=None,
                workspace_note=None,
                finished_at="2026-12-13T09:00:00+00:00",
                is_lock_error=True,
                last_error="locked",
                next_retry_at=0.0,
            )
            assert await runner.flush_dirty_finish(key, force=True) is True
            ev_flushed = (await _drain_agent_updates(stream, 1))[0]
            assert ev_flushed["status"] == "idle"
            assert ev_flushed["conflict"]["code"] == "MYAI_REQUIRED"
            assert store.turn(aid, tid)["status"] == "completed"

            # --- Part D: dispatch_turn running summary also carries live conflict (never None) ---
            d_conf = await runner.dispatch_turn(key, store, aid, "after-conflict", "send")
            ev_disp = (await _drain_agent_updates(stream, 1))[0]
            assert ev_disp["status"] == "running"
            assert ev_disp["conflict"]["code"] == "MYAI_REQUIRED"
            ev_disp_end = (await _drain_agent_updates(stream, 1))[0]
            assert ev_disp_end["status"] == "idle"
            assert ev_disp_end["conflict"]["code"] == "MYAI_REQUIRED"
            assert store.turn(aid, d_conf["turn_id"])["error"]["code"] == "MYAI_REQUIRED"
            await stream.aclose()
    finally:
        (gate_dir / "release").touch()
        await runner.shutdown(grace_sec=0.2)
        app.state.projects.close()
        store.close()


async def test_operator_settings_broadcasts_agent_updated_across_projects(paths, tmp_path):
    """Fix12 #2: POST /api/operator/settings broadcasts agent.updated with monotonic seq across projects."""
    from httpx import ASGITransport

    from agent_hub.biz.events import EventBus
    from agent_hub.biz.runner import Runner
    from agent_hub.biz.service import Service
    from agent_hub.biz.transport import http_app
    from agent_hub.logic.common import Paths
    from agent_hub.logic.sessions import Sessions
    from agent_hub.logic.tool_policy import Permissions, Settings

    proj_b = tmp_path / "proj_b"
    proj_b.mkdir()
    paths_b = Paths(proj_b, paths.data)
    # Put an AGY workspace MCP server in Project B so excluding it via global settings creates AGY_MCP_CONFLICT.
    ws_b = proj_b / ".agents" / "mcp_config.json"
    ws_b.parent.mkdir(parents=True)
    ws_b.write_text(
        json.dumps({"mcpServers": {"extra_srv": {"command": "echo", "args": ["ok"]}}}),
        encoding="utf-8",
    )

    async def _approve(_msg: str) -> bool:
        return True

    bus = EventBus()
    runner = Runner(bus)
    store = Sessions(paths)
    svc = Service(store, confirm=_approve, runner=runner, events=bus)
    app = http_app(svc, write_token=False)

    try:
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://127.0.0.1:4320",
            trust_env=False,
        ) as http:
            assert (
                await http.post("/api/operator/project_add", json={"path": str(paths.project)})
            ).status_code == 200
            assert (
                await http.post("/api/operator/project_add", json={"path": str(proj_b)})
            ).status_code == 200

            a1 = (
                await http.post(
                    "/api/agent/create",
                    json={"backend": "codex", "params": {"name": "ProjA-Codex"}},
                    headers={"X-Agent-Project": paths.key},
                )
            ).json()["agent_id"]
            b1 = (
                await http.post(
                    "/api/agent/create",
                    json={"backend": "agy", "params": {"name": "ProjB-Agy"}},
                    headers={"X-Agent-Project": paths_b.key},
                )
            ).json()["agent_id"]

            # Open both projects' list scopes (matching console startup).
            assert (
                await http.post(
                    "/api/agent/list",
                    json={"backend": "codex"},
                    headers={"X-Agent-Project": paths.key},
                )
            ).json()["agents"][0]["conflict"] is None
            assert (
                await http.post(
                    "/api/agent/list",
                    json={"backend": "agy"},
                    headers={"X-Agent-Project": paths_b.key},
                )
            ).json()["agents"][0]["conflict"] is None

            stream = bus.stream()
            assert "connected" in await anext(stream)

            # Read-only operator/settings query MUST NOT emit spurious events.
            seq_read = bus.seq
            assert (
                await http.post(
                    "/api/operator/settings",
                    json={},
                    headers={"X-Agent-Project": paths.key},
                )
            ).status_code == 200
            assert bus.seq == seq_read

            # Save global settings: mcp_only=True + mcp_servers=[] -> MYAI_REQUIRED in A & B.
            seq_before = bus.seq
            res = await http.post(
                "/api/operator/settings",
                json={
                    "settings": Settings(
                        mcp_only=True, permissions=Permissions(mcp_servers=[])
                    ).model_dump()
                },
                headers={"X-Agent-Project": paths.key},
            )
            assert res.status_code == 200, res.text
            assert bus.seq >= seq_before + 2

            ev1 = json.loads(
                [
                    ln[6:]
                    for ln in (await asyncio.wait_for(anext(stream), 1.0)).splitlines()
                    if ln.startswith("data: ")
                ][0]
            )
            ev2 = json.loads(
                [
                    ln[6:]
                    for ln in (await asyncio.wait_for(anext(stream), 1.0)).splitlines()
                    if ln.startswith("data: ")
                ][0]
            )
            assert ev1["seq"] > seq_before and ev2["seq"] > ev1["seq"]
            by_key = {(ev["project_key"], ev["agent_id"]): ev for ev in (ev1, ev2)}
            assert by_key[(paths.key, a1)]["conflict"]["code"] == "MYAI_REQUIRED"
            assert by_key[(paths_b.key, b1)]["conflict"]["code"] == "MYAI_REQUIRED"

            # Save global settings: mcp_only=False with mcp_servers=[] -> A clears, B gets AGY_MCP_CONFLICT.
            seq_before2 = bus.seq
            res2 = await http.post(
                "/api/operator/settings",
                json={
                    "settings": Settings(
                        mcp_only=False, permissions=Permissions(mcp_servers=[])
                    ).model_dump()
                },
                headers={"X-Agent-Project": paths.key},
            )
            assert res2.status_code == 200, res2.text
            assert bus.seq >= seq_before2 + 2

            ev3 = json.loads(
                [
                    ln[6:]
                    for ln in (await asyncio.wait_for(anext(stream), 1.0)).splitlines()
                    if ln.startswith("data: ")
                ][0]
            )
            ev4 = json.loads(
                [
                    ln[6:]
                    for ln in (await asyncio.wait_for(anext(stream), 1.0)).splitlines()
                    if ln.startswith("data: ")
                ][0]
            )
            by_key2 = {(ev["project_key"], ev["agent_id"]): ev for ev in (ev3, ev4)}
            assert by_key2[(paths.key, a1)]["conflict"] is None
            assert by_key2[(paths_b.key, b1)]["conflict"]["code"] == "AGY_MCP_CONFLICT"

            # External file edit outside service emits no proactive SSE; next HTTP read reflects it.
            seq_ext = bus.seq
            ws_b.unlink()
            assert bus.seq == seq_ext
            list_b = (
                await http.post(
                    "/api/agent/list",
                    json={"backend": "agy"},
                    headers={"X-Agent-Project": paths_b.key},
                )
            ).json()
            assert list_b["agents"][0]["conflict"] is None
            await stream.aclose()
    finally:
        await runner.shutdown(grace_sec=0.2)
        app.state.projects.close()
        store.close()


async def test_l3_1a_effort_relaxed_validation_in_agent_create_and_run(paths, monkeypatch):
    from httpx import ASGITransport

    from agent_hub.biz.events import EventBus
    from agent_hub.biz.runner import Runner
    from agent_hub.biz.runtime import plan_for
    from agent_hub.biz.service import Service
    from agent_hub.biz.transport import http_app
    from agent_hub.logic.sessions import Sessions

    async def _approve(_msg: str) -> bool:
        return True

    bus = EventBus()
    runner = Runner(bus)
    dispatched: list[tuple[str, str]] = []

    async def _fake_dispatch(key, store, agent_id, prompt, action, **kwargs):
        dispatched.append((agent_id, prompt))
        return {"turn_id": f"trn-{len(dispatched)}"}

    monkeypatch.setattr(runner, "dispatch_turn", _fake_dispatch)

    store = Sessions(paths)
    svc = Service(store, confirm=_approve, runner=runner, events=bus)
    app = http_app(svc, token="tok-l3-1a", write_token=False)
    mcp_headers = {"X-Agent-Project": paths.key, "X-Agent-Token": "tok-l3-1a"}

    try:
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://127.0.0.1:4320",
            trust_env=False,
        ) as http:
            assert (
                await http.post("/api/operator/project_add", json={"path": str(paths.project)})
            ).status_code == 200
            # 1. agent.create accepts relaxed non-empty efforts (e.g. ultra, trimmed persistent).
            r_create_ultra = await http.post(
                "/api/agent/create",
                json={"backend": "codex", "params": {"name": "c-ultra", "effort": "ultra"}},
                headers={"X-Agent-Project": paths.key},
            )
            assert r_create_ultra.status_code == 200, r_create_ultra.text
            c_ultra = r_create_ultra.json()
            assert c_ultra["profile"]["effort"] == "ultra"
            plan_ultra = plan_for(store, store.agent(c_ultra["agent_id"]))
            assert plan_ultra.codex_params()["config"]["model_reasoning_effort"] == "ultra"

            r_create_trim = await http.post(
                "/api/agent/create",
                json={"backend": "codex", "params": {"name": "c-trim", "effort": "  persistent  "}},
                headers={"X-Agent-Project": paths.key},
            )
            assert r_create_trim.status_code == 200, r_create_trim.text
            assert r_create_trim.json()["profile"]["effort"] == "persistent"

            # 2. agent.run via internal MCP route accepts relaxed efforts too.
            r_run = await http.post(
                "/internal/mcp/agent/run",
                json={
                    "backend": "codex",
                    "params": {
                        "name": "r-ultra",
                        "prompt": "hello",
                        "effort": "  ultra  ",
                        "wait": False,
                    },
                },
                headers=mcp_headers,
            )
            assert r_run.status_code == 200, r_run.text
            run_data = r_run.json()
            assert run_data["status"] == "running"
            run_agent = store.agent(run_data["agent_id"])
            assert run_agent["profile"]["effort"] == "ultra"
            assert dispatched == [(run_data["agent_id"], "hello")]

            # 3. Both agent.create and agent.run reject empty / whitespace / non-str / >160-char effort with zero orphans.
            count_before = len(store.agents(True))
            for bad_effort in ("", "   ", 123, "x" * 161):
                rc = await http.post(
                    "/api/agent/create",
                    json={"backend": "codex", "params": {"name": "bad-c", "effort": bad_effort}},
                    headers={"X-Agent-Project": paths.key},
                )
                assert rc.status_code == 400 and rc.json()["error"]["code"] == "INVALID_PARAMS"

                rr = await http.post(
                    "/internal/mcp/agent/run",
                    json={
                        "backend": "codex",
                        "params": {
                            "name": "bad-r",
                            "prompt": "hi",
                            "effort": bad_effort,
                            "wait": False,
                        },
                    },
                    headers=mcp_headers,
                )
                assert rr.status_code == 400 and rr.json()["error"]["code"] == "INVALID_PARAMS"
            assert len(store.agents(True)) == count_before
    finally:
        await runner.shutdown(grace_sec=0.2)
        app.state.projects.close()
        store.close()


def _write_l3_fake_codex(script_path: Path, state_dir: Path) -> Path:
    """Fake Codex app-server covering all 8 slash commands, skills/list, review/start, and turn/start."""
    script_path.write_text(
        "\n".join(
            [
                "import json, os, sys, time",
                "from pathlib import Path",
                f"state = Path({str(state_dir)!r})",
                "cwd = os.getcwd()",
                "turn_seq = 0",
                "fork_seq = 0",
                "def emit(o): sys.stdout.write(json.dumps(o) + '\\n'); sys.stdout.flush()",
                "def log(name, payload):",
                "    with (state / f'{name}.log').open('a', encoding='utf-8') as f:",
                "        f.write(json.dumps(payload, ensure_ascii=False) + '\\n')",
                "def gate(name):",
                "    if (state / f'arm_{name}').exists():",
                "        (state / f'hit_{name}').write_text('1')",
                "        dl = time.monotonic() + 5.0",
                "        while not (state / f'go_{name}').exists() and time.monotonic() < dl:",
                "            time.sleep(0.01)",
                "for raw in sys.stdin:",
                "    msg = json.loads(raw)",
                "    mid, m, p = msg.get('id'), msg.get('method'), msg.get('params') or {}",
                "    if m == 'initialize':",
                "        emit({'id': mid, 'result': {'ok': True}})",
                "    elif m == 'skills/extraRoots/set':",
                "        emit({'id': mid, 'result': {}})",
                "    elif m == 'skills/list':",
                "        log('skills', {'pid': os.getpid(), 'force': p.get('forceReload')})",
                "        if (state / 'fail_skills').exists():",
                "            emit({'id': mid, 'error': {'code': -32000, 'message': 'skills unavailable'}})",
                "        else:",
                "            sf = state / 'skills.json'",
                "            items = json.loads(sf.read_text(encoding='utf-8')) if sf.exists() else []",
                "            emit({'id': mid, 'result': {'data': [{'cwd': cwd, 'errors': [], 'skills': items}]}})",
                "    elif m == 'model/list':",
                "        gate('models')",
                "        emit({'id': mid, 'result': {'data': [",
                "            {'id': 'gpt-5.5', 'model': 'gpt-5.5', 'displayName': 'GPT-5.5', 'isDefault': True, 'defaultReasoningEffort': 'medium', 'supportedReasoningEfforts': [{'reasoningEffort': 'low'}, {'reasoningEffort': 'medium'}, {'reasoningEffort': 'high'}, {'reasoningEffort': 'ultra'}]},",
                "            {'id': 'gpt-lite', 'model': 'gpt-lite', 'displayName': 'GPT-Lite', 'isDefault': False, 'defaultReasoningEffort': 'low', 'supportedReasoningEfforts': [{'reasoningEffort': 'low'}, {'reasoningEffort': 'medium'}]},",
                "        ]}})",
                "    elif m in ('thread/start', 'thread/resume'):",
                "        tid = p.get('threadId') or f'thr-{os.getpid()}'",
                "        sb = 'workspaceWrite' if p.get('sandbox') == 'workspace-write' else 'readOnly'",
                "        eff = (p.get('config') or {}).get('model_reasoning_effort')",
                "        emit({'id': mid, 'result': {'thread': {'id': tid, 'turns': []}, 'model': p.get('model') or 'gpt-5.5', 'reasoningEffort': eff, 'sandbox': {'type': sb}, 'cwd': cwd}})",
                "    elif m == 'thread/fork':",
                "        fork_seq += 1",
                "        log('fork', p)",
                "        sb = 'workspaceWrite' if p.get('sandbox') == 'workspace-write' else 'readOnly'",
                "        emit({'id': mid, 'result': {'thread': {'id': f'thr-fork-{os.getpid()}-{fork_seq}', 'turns': []}, 'model': p.get('model') or 'gpt-5.5', 'reasoningEffort': (p.get('config') or {}).get('model_reasoning_effort'), 'sandbox': {'type': sb}, 'cwd': cwd}})",
                "    elif m == 'thread/name/set':",
                "        log('rename', p)",
                "        emit({'id': mid, 'result': {}})",
                "    elif m == 'mcpServerStatus/list':",
                "        log('mcp', p)",
                "        if not p.get('cursor'):",
                "            emit({'id': mid, 'result': {'data': [{'name': 'srv_a', 'tools': {'t_allow': {}, 't_deny': {}}, 'runtimeStatus': 'connected', 'authStatus': 'unsupported', 'toolsError': None}], 'nextCursor': 'p2'}})",
                "        else:",
                "            emit({'id': mid, 'result': {'data': [{'name': 'srv_b', 'tools': {'b1': {}}, 'runtimeStatus': 'connected', 'authStatus': 'oAuth', 'toolsError': None}]}})",
                "    elif m == 'review/start':",
                "        turn_seq += 1",
                "        log('review', p)",
                "        tid = p['threadId']",
                "        turn_id = f'nt-rev-{os.getpid()}-{turn_seq}'",
                "        emit({'id': mid, 'result': {'reviewThreadId': tid, 'turn': {'id': turn_id}}})",
                "        emit({'method': 'turn/started', 'params': {'threadId': tid, 'turn': {'id': turn_id}}})",
                "        emit({'method': 'item/completed', 'params': {'threadId': tid, 'turnId': turn_id, 'item': {'type': 'exitedReviewMode', 'id': f'rev-{turn_seq}', 'review': f'review:{p[\"target\"][\"type\"]}'}}})",
                "        emit({'method': 'turn/completed', 'params': {'threadId': tid, 'turn': {'id': turn_id, 'status': 'completed'}}})",
                "    elif m == 'turn/start':",
                "        turn_seq += 1",
                "        log('turn', {'pid': os.getpid(), 'params': p})",
                "        tid = p['threadId']",
                "        turn_id = f'nt-{os.getpid()}-{turn_seq}'",
                "        first = p['input'][0]",
                "        txt = first.get('text', f'skill:{first.get(\"name\")}')",
                "        emit({'id': mid, 'result': {'turn': {'id': turn_id}}})",
                "        emit({'method': 'turn/started', 'params': {'threadId': tid, 'turn': {'id': turn_id}}})",
                "        emit({'method': 'item/completed', 'params': {'threadId': tid, 'turnId': turn_id, 'item': {'type': 'agentMessage', 'id': f'm-{turn_seq}', 'phase': 'final_answer', 'text': f'echo:{txt}'}}})",
                "        emit({'method': 'turn/completed', 'params': {'threadId': tid, 'turn': {'id': turn_id, 'status': 'completed'}}})",
                "    elif m == 'thread/compact/start':",
                "        turn_seq += 1",
                "        tid = p['threadId']",
                "        turn_id = f'nt-cmp-{turn_seq}'",
                "        emit({'id': mid, 'result': {}})",
                "        emit({'method': 'turn/started', 'params': {'threadId': tid, 'turn': {'id': turn_id}}})",
                "        emit({'method': 'turn/completed', 'params': {'threadId': tid, 'turn': {'id': turn_id, 'status': 'completed'}}})",
            ]
        ),
        encoding="utf-8",
    )
    return script_path


def _write_l3_fake_agy(script_path: Path, state_dir: Path) -> Path:
    """Fake AGY ACP server logging verbatim prompts and emitting available_commands_update."""
    script_path.write_text(
        "\n".join(
            [
                "import json, sys",
                "from pathlib import Path",
                f"state = Path({str(state_dir)!r})",
                "def emit(o): sys.stdout.write(json.dumps(o) + '\\n'); sys.stdout.flush()",
                "for raw in sys.stdin:",
                "    msg = json.loads(raw)",
                "    mid, m, p = msg.get('id'), msg.get('method'), msg.get('params') or {}",
                "    if m == 'initialize':",
                "        emit({'jsonrpc': '2.0', 'id': mid, 'result': {'agentCapabilities': {}}})",
                "    elif m in ('session/new', 'session/resume'):",
                "        sid = p.get('sessionId') or 'agy-sid-1'",
                "        emit({'jsonrpc': '2.0', 'id': mid, 'result': {'sessionId': sid}})",
                "        cf = state / 'agy_commands.json'",
                "        cmds = json.loads(cf.read_text(encoding='utf-8')) if cf.exists() else [{'name': 'plan', 'description': 'Plan'}, {'name': 'learn', 'description': 'Learn'}]",
                "        emit({'jsonrpc': '2.0', 'method': 'session/update', 'params': {'sessionId': sid, 'update': {'sessionUpdate': 'available_commands_update', 'availableCommands': cmds}}})",
                "    elif m == 'session/prompt':",
                "        sid = p['sessionId']",
                "        txt = p['prompt'][0]['text']",
                "        with (state / 'agy_prompt.log').open('a', encoding='utf-8') as f:",
                "            f.write(json.dumps(txt, ensure_ascii=False) + '\\n')",
                "        emit({'jsonrpc': '2.0', 'method': 'session/update', 'params': {'sessionId': sid, 'update': {'sessionUpdate': 'agent_message_chunk', 'content': {'text': f'agy:{txt}'}}}})",
                "        emit({'jsonrpc': '2.0', 'id': mid, 'result': {'stopReason': 'end_turn'}})",
            ]
        ),
        encoding="utf-8",
    )
    return script_path


def _bind_l3_fakes(codex_script: Path, agy_script: Path | None = None):
    import sys

    from agent_hub.logic.backends.agy import Agy
    from agent_hub.logic.backends.codex import Codex
    from agent_hub.logic.backends.rpc import Rpc

    def _factory(store, backend, agent_id):
        if backend == "codex":
            codex = Codex(store.paths, agent_id)
            profile, _ = codex.prepare_home()
            env = codex._env_for(profile)
            codex.connect = lambda e=env: Rpc(
                [sys.executable, str(codex_script)], str(store.paths.project), e
            )  # type: ignore[method-assign]
            codex.connect_resident = lambda *, on_exit=None, e=env: Rpc(  # type: ignore[method-assign]
                [sys.executable, str(codex_script)],
                str(store.paths.project),
                e,
                resident=True,
                on_exit=on_exit,
            )
            return codex
        if agy_script is not None:
            agy = Agy(store.paths, agent_id)
            agy.connect_resident = (  # type: ignore[method-assign]
                lambda _plan, *, on_commands=None, on_exit=None: Rpc(
                    [sys.executable, str(agy_script)],
                    str(store.paths.project),
                    {},
                    acp=True,
                    resident=True,
                    on_commands=on_commands,
                    on_exit=on_exit,
                )
            )
            return agy
        from agent_hub.biz.runtime import driver

        return driver(store, backend, agent_id)

    return _factory


async def test_l3_codex_all_eight_commands_undo_consistency_and_agent_run_zero_orphans(paths):
    from httpx import ASGITransport

    from agent_hub.biz.events import EventBus
    from agent_hub.biz.runner import Runner
    from agent_hub.biz.service import Service
    from agent_hub.biz.slash import UNSUPPORTED_CODEX_COMMANDS_LIST
    from agent_hub.biz.transport import http_app
    from agent_hub.logic.sessions import Sessions

    ws_mcp = paths.project / ".agents" / "mcp_config.json"
    ws_mcp.parent.mkdir(parents=True, exist_ok=True)
    ws_mcp.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "srv_a": {"command": "echo", "args": ["a"]},
                    "srv_b": {"command": "echo", "args": ["b"]},
                }
            }
        ),
        encoding="utf-8",
    )

    state_dir = paths.directory / "fake_l3_all"
    state_dir.mkdir(parents=True, exist_ok=True)
    script = _write_l3_fake_codex(paths.project / "fake_codex_all.py", state_dir)

    bus = EventBus()
    runner = Runner(bus, backend_factory=_bind_l3_fakes(script))
    store = Sessions(paths)
    svc = Service(
        store, confirm=lambda _m: asyncio.sleep(0, result=True), runner=runner, events=bus
    )
    app = http_app(svc, token="tok-l3", write_token=False)
    h_console = {"X-Agent-Project": paths.key}
    h_mcp = {"X-Agent-Project": paths.key, "X-Agent-Token": "tok-l3"}

    try:
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://127.0.0.1:4320",
            trust_env=False,
        ) as http:
            assert (
                await http.post("/api/operator/project_add", json={"path": str(paths.project)})
            ).status_code == 200

            # 1. agent.run rejects all 64 unsupported & non-review builtins BEFORE creation (zero orphans!).
            for unsup in ("status", "diff", "clean", "remote", UNSUPPORTED_CODEX_COMMANDS_LIST[-1]):
                r = await http.post(
                    "/internal/mcp/agent/run",
                    json={"backend": "codex", "params": {"prompt": f"/{unsup}", "wait": False}},
                    headers=h_mcp,
                )
                assert r.status_code == 400 and r.json()["error"]["code"] == "UNSUPPORTED_COMMAND"
            for bad_builtin in (
                "/compact",
                "/new t",
                "/fork t",
                "/undo",
                "/model",
                "/mcp",
                "/rename t",
                "/review --base",
            ):
                r = await http.post(
                    "/internal/mcp/agent/run",
                    json={"backend": "codex", "params": {"prompt": bad_builtin, "wait": False}},
                    headers=h_mcp,
                )
                assert r.status_code == 400 and r.json()["error"]["code"] == "INVALID_PARAMS"
            assert store.agents(True) == []

            # 2. agent.run plain prompt (wait=False) returns action="send"; agent.run /review returns action="review".
            r_run = await http.post(
                "/internal/mcp/agent/run",
                json={
                    "backend": "codex",
                    "params": {
                        "name": "C1",
                        "prompt": "turn-one",
                        "effort": "ultra",
                        "permissions": {"mcp_tools": {"srv_a": ["t_allow"]}},
                        "wait": False,
                    },
                },
                headers=h_mcp,
            )
            assert r_run.status_code == 200 and r_run.json()["action"] == "send"
            aid = r_run.json()["agent_id"]
            w1 = await http.post(
                "/internal/mcp/agent/wait",
                json={
                    "backend": "codex",
                    "params": {"agent_id": aid, "turn_id": r_run.json()["turn_id"]},
                },
                headers=h_mcp,
            )
            assert w1.status_code == 200 and w1.json()["status"] == "completed"

            # 3. Cmd 1 (/compact) + C1 #4: after send + /compact, /undo stays available in agent/commands & agent/get!
            r_cmp = await http.post(
                "/api/agent/send",
                json={
                    "backend": "codex",
                    "params": {"agent_id": aid, "prompt": "/compact", "wait": False},
                },
                headers=h_console,
            )
            assert r_cmp.status_code == 200 and r_cmp.json()["action"] == "compact"
            await http.post(
                "/api/agent/wait",
                json={
                    "backend": "codex",
                    "params": {"agent_id": aid, "turn_id": r_cmp.json()["turn_id"]},
                },
                headers=h_console,
            )
            cmds_after_cmp = (
                await http.post(
                    "/api/agent/commands",
                    json={"backend": "codex", "params": {"agent_id": aid}},
                    headers=h_console,
                )
            ).json()
            undo_item = next(c for c in cmds_after_cmp["commands"] if c["name"] == "undo")
            assert undo_item["available"] is True
            assert len(cmds_after_cmp["unsupported_commands"]) == 64

            # 4. Cmd 2 (/review): executes review/start with delivery="inline" & exitedReviewMode report.
            r_rev = await http.post(
                "/api/agent/send",
                json={
                    "backend": "codex",
                    "params": {"agent_id": aid, "prompt": "/review --base main"},
                },
                headers=h_console,
            )
            assert r_rev.status_code == 200, r_rev.text
            rev = r_rev.json()
            assert rev["action"] == "review" and rev["status"] == "completed"
            assert rev["answer"] == "review:baseBranch" and rev["rollbackable"] is True
            rev_calls = [
                json.loads(ln)
                for ln in (state_dir / "review.log").read_text(encoding="utf-8").splitlines()
            ]
            assert rev_calls[-1]["target"] == {"type": "baseBranch", "branch": "main"}
            assert rev_calls[-1]["delivery"] == "inline"

            # 5. Cmd 3 (/undo vs /undo 2) + C1 #4: missing native_turn disables default /undo in commands & execution, while /undo 2 works!
            with store.write():
                store.db.execute(
                    "UPDATE turns SET native_turn=NULL WHERE turn_id=?", (rev["turn_id"],)
                )
            get_bad = (
                await http.post(
                    "/api/agent/get",
                    json={"backend": "codex", "params": {"agent_id": aid}},
                    headers=h_console,
                )
            ).json()
            assert next(c for c in get_bad["commands"] if c["name"] == "undo")["available"] is False
            r_u1 = await http.post(
                "/api/agent/send",
                json={"backend": "codex", "params": {"agent_id": aid, "prompt": "/undo"}},
                headers=h_console,
            )
            assert (
                r_u1.status_code == 400 and r_u1.json()["error"]["code"] == "ROLLBACK_UNAVAILABLE"
            )
            r_u2 = await http.post(
                "/api/agent/send",
                json={"backend": "codex", "params": {"agent_id": aid, "prompt": "/undo 2"}},
                headers=h_console,
            )
            assert r_u2.status_code == 200 and r_u2.json()["data"]["draft"] == "turn-one"
            assert r_u2.json()["data"]["undone_count"] == 3

            # 6. Cmd 4 (/fork): excludeTurns=True, copied turns read-only inherited=1, /undo blocked until new turn.
            for p_txt in ("alpha", "beta"):
                assert (
                    await http.post(
                        "/api/agent/send",
                        json={"backend": "codex", "params": {"agent_id": aid, "prompt": p_txt}},
                        headers=h_console,
                    )
                ).status_code == 200
            r_fork = await http.post(
                "/api/agent/send",
                json={"backend": "codex", "params": {"agent_id": aid, "prompt": "/fork 分支一"}},
                headers=h_console,
            )
            assert r_fork.status_code == 200 and r_fork.json()["data"]["copied_turns"] == 2
            fork_calls = [
                json.loads(ln)
                for ln in (state_dir / "fork.log").read_text(encoding="utf-8").splitlines()
            ]
            assert (
                fork_calls[-1].get("excludeTurns") is True and "beforeTurnId" not in fork_calls[-1]
            )
            msgs_fk = (
                await http.post(
                    "/api/agent/messages",
                    json={"backend": "codex", "params": {"agent_id": aid}},
                    headers=h_console,
                )
            ).json()["items"]
            assert all(m["inherited"] is True and m["rollbackable"] is False for m in msgs_fk)
            assert (
                await http.post(
                    "/api/session/rollback",
                    json={
                        "backend": "codex",
                        "params": {"agent_id": aid, "turn_id": msgs_fk[0]["turn_id"]},
                    },
                    headers=h_console,
                )
            ).json()["error"]["code"] == "ROLLBACK_UNAVAILABLE"
            assert (
                await http.post(
                    "/api/agent/send",
                    json={"backend": "codex", "params": {"agent_id": aid, "prompt": "/undo"}},
                    headers=h_console,
                )
            ).json()["error"]["code"] == "ROLLBACK_UNAVAILABLE"
            assert (
                await http.post(
                    "/api/agent/send",
                    json={"backend": "codex", "params": {"agent_id": aid, "prompt": "gamma"}},
                    headers=h_console,
                )
            ).status_code == 200
            assert (
                await http.post(
                    "/api/agent/send",
                    json={"backend": "codex", "params": {"agent_id": aid, "prompt": "/undo 2"}},
                    headers=h_console,
                )
            ).json()["error"]["code"] == "ROLLBACK_UNAVAILABLE"
            assert (
                await http.post(
                    "/api/agent/send",
                    json={"backend": "codex", "params": {"agent_id": aid, "prompt": "/undo"}},
                    headers=h_console,
                )
            ).json()["data"]["draft"] == "gamma"

            # 7. Cmd 5 (/mcp): ensure_process -> 2-page mcpServerStatus/list -> allowed() filters tools.
            r_mcp = (
                await http.post(
                    "/api/agent/send",
                    json={"backend": "codex", "params": {"agent_id": aid, "prompt": "/mcp"}},
                    headers=h_console,
                )
            ).json()
            assert r_mcp["kind"] == "command" and r_mcp["data"]["live"] is True
            by_srv = {s["name"]: s for s in r_mcp["data"]["servers"]}
            assert by_srv["srv_a"]["live_tools"] == ["t_allow"]
            assert by_srv["srv_b"]["live_tools"] == ["b1"]
            assert (
                await http.post(
                    "/api/agent/send",
                    json={"backend": "codex", "params": {"agent_id": aid, "prompt": "/mcp nope"}},
                    headers=h_console,
                )
            ).json()["error"]["code"] == "MCP_NOT_ALLOWED"

            # 8. Cmd 6 (/rename): warm session calls thread/name/set + updates DB.
            r_ren = await http.post(
                "/api/agent/send",
                json={"backend": "codex", "params": {"agent_id": aid, "prompt": "/rename 正式名"}},
                headers=h_console,
            )
            assert r_ren.status_code == 200 and r_ren.json()["data"]["title"] == "正式名"
            assert (
                json.loads((state_dir / "rename.log").read_text(encoding="utf-8").splitlines()[-1])[
                    "name"
                ]
                == "正式名"
            )

            # 9. Cmd 7 (/model): get, validation, concurrent mcp.restrict preserved via single UPDATE, next turn passes model/effort!
            r_mget = (
                await http.post(
                    "/api/agent/send",
                    json={"backend": "codex", "params": {"agent_id": aid, "prompt": "/model"}},
                    headers=h_console,
                )
            ).json()["data"]
            assert r_mget["mode"] == "get" and r_mget["configured_effort"] == "ultra"
            assert r_mget["runtime_model"] == "gpt-5.5"
            assert (
                await http.post(
                    "/api/agent/send",
                    json={"backend": "codex", "params": {"agent_id": aid, "prompt": "/model nope"}},
                    headers=h_console,
                )
            ).json()["error"]["code"] == "MODEL_NOT_FOUND"
            assert (
                await http.post(
                    "/api/agent/send",
                    json={
                        "backend": "codex",
                        "params": {"agent_id": aid, "prompt": "/model gpt-lite ultra"},
                    },
                    headers=h_console,
                )
            ).json()["error"]["code"] == "EFFORT_UNSUPPORTED"

            (state_dir / "arm_models").write_text("1")
            m_task = asyncio.create_task(
                http.post(
                    "/api/agent/send",
                    json={
                        "backend": "codex",
                        "params": {"agent_id": aid, "prompt": "/model gpt-lite"},
                    },
                    headers=h_console,
                )
            )
            for _ in range(200):
                if (state_dir / "hit_models").exists():
                    break
                await asyncio.sleep(0.01)
            assert (state_dir / "hit_models").exists()
            assert (
                await http.post(
                    "/api/mcp/restrict",
                    json={
                        "backend": "codex",
                        "params": {
                            "agent_id": aid,
                            "permissions": {"builtins": {"codex": ["web_search"]}},
                        },
                    },
                    headers=h_console,
                )
            ).status_code == 200
            (state_dir / "go_models").write_text("1")
            r_mset = (await asyncio.wait_for(m_task, timeout=3.0)).json()["data"]
            assert (
                r_mset["changed"] is True
                and r_mset["effort_reset"] is True
                and r_mset["configured_model"] == "gpt-lite"
                and r_mset["configured_effort"] is None
            )
            saved_p = store.agent(aid)["profile"]
            assert saved_p["permissions"]["builtins"]["codex"] == ["web_search"]

            # Switch to gpt-lite medium and confirm next turn passes BOTH model & effort in turn/start!
            assert (
                await http.post(
                    "/api/agent/send",
                    json={
                        "backend": "codex",
                        "params": {"agent_id": aid, "prompt": "/model gpt-lite medium"},
                    },
                    headers=h_console,
                )
            ).status_code == 200
            assert (
                await http.post(
                    "/api/agent/send",
                    json={"backend": "codex", "params": {"agent_id": aid, "prompt": "after-model"}},
                    headers=h_console,
                )
            ).status_code == 200
            last_turn = json.loads(
                (state_dir / "turn.log").read_text(encoding="utf-8").splitlines()[-1]
            )["params"]
            assert last_turn["model"] == "gpt-lite" and last_turn["effort"] == "medium"

            # 10. Cmd 8 (/new) + empty session /rename (no CLI RPC).
            r_new = (
                await http.post(
                    "/api/agent/send",
                    json={"backend": "codex", "params": {"agent_id": aid, "prompt": "/new 空白页"}},
                    headers=h_console,
                )
            ).json()
            assert r_new["kind"] == "command" and r_new["data"]["title"] == "空白页"
            rename_before = len((state_dir / "rename.log").read_text(encoding="utf-8").splitlines())
            assert (
                await http.post(
                    "/api/agent/send",
                    json={
                        "backend": "codex",
                        "params": {"agent_id": aid, "prompt": "/rename 空白改名"},
                    },
                    headers=h_console,
                )
            ).json()["data"]["title"] == "空白改名"
            assert (
                len((state_dir / "rename.log").read_text(encoding="utf-8").splitlines())
                == rename_before
            )
    finally:
        (state_dir / "go_models").write_text("1")
        await runner.shutdown(grace_sec=0.2)
        app.state.projects.close()
        store.close()


async def test_l3_verbatim_prompts_skills_dispatch_and_agy_passthrough(paths):
    from httpx import ASGITransport

    from agent_hub.biz.events import EventBus
    from agent_hub.biz.runner import Runner
    from agent_hub.biz.service import Service
    from agent_hub.biz.transport import http_app
    from agent_hub.logic.sessions import Sessions

    state_dir = paths.directory / "fake_l3_skills"
    state_dir.mkdir(parents=True, exist_ok=True)
    codex_script = _write_l3_fake_codex(paths.project / "fake_codex_sk.py", state_dir)
    agy_script = _write_l3_fake_agy(paths.project / "fake_agy_sk.py", state_dir)
    (state_dir / "skills.json").write_text(
        json.dumps(
            [
                {
                    "name": "deploy",
                    "path": "/proj/deploy/SKILL.md",
                    "scope": "repo",
                    "enabled": True,
                    "description": "Deploy service",
                },
                {
                    "name": "disabled_sk",
                    "path": "/proj/dis/SKILL.md",
                    "scope": "repo",
                    "enabled": False,
                    "description": "Disabled",
                },
            ]
        ),
        encoding="utf-8",
    )

    bus = EventBus()
    runner = Runner(bus, backend_factory=_bind_l3_fakes(codex_script, agy_script))
    store = Sessions(paths)
    svc = Service(
        store, confirm=lambda _m: asyncio.sleep(0, result=True), runner=runner, events=bus
    )
    app = http_app(svc, token="tok-sk", write_token=False)
    headers = {"X-Agent-Project": paths.key}

    try:
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://127.0.0.1:4320",
            trust_env=False,
        ) as http:
            assert (
                await http.post("/api/operator/project_add", json={"path": str(paths.project)})
            ).status_code == 200
            aid = (
                await http.post(
                    "/api/agent/create",
                    json={"backend": "codex", "params": {"name": "SkillAgent"}},
                    headers=headers,
                )
            ).json()["agent_id"]

            # 1. Cold agent/commands fetches skills via shared probe and shows enabled + disabled items.
            cold_cmds = (
                await http.post(
                    "/api/agent/commands",
                    json={"backend": "codex", "params": {"agent_id": aid}},
                    headers=headers,
                )
            ).json()
            assert cold_cmds["skills_loaded"] is True
            by_name = {c["name"]: c for c in cold_cmds["commands"]}
            assert by_name["deploy"]["available"] is True
            assert by_name["disabled_sk"]["available"] is False

            # 2. Plain text with leading indentation and trailing newlines is sent verbatim byte-for-byte!
            indented = "    def foo():\n        return 42\n\n"
            r_ind = await http.post(
                "/api/agent/send",
                json={"backend": "codex", "params": {"agent_id": aid, "prompt": indented}},
                headers=headers,
            )
            assert r_ind.status_code == 200
            turns = [
                json.loads(ln)
                for ln in (state_dir / "turn.log").read_text(encoding="utf-8").splitlines()
            ]
            assert turns[-1]["params"]["input"] == [{"type": "text", "text": indented}]

            # 3. Escaped \/status unescapes to /status while DB retains \/status.
            assert (
                await http.post(
                    "/api/agent/send",
                    json={"backend": "codex", "params": {"agent_id": aid, "prompt": r"\/status"}},
                    headers=headers,
                )
            ).status_code == 200
            turns = [
                json.loads(ln)
                for ln in (state_dir / "turn.log").read_text(encoding="utf-8").splitlines()
            ]
            assert turns[-1]["params"]["input"] == [{"type": "text", "text": "/status"}]

            # 4. /deploy hits enabled skill on this Agent's own process & preserves arg indentation/newlines!
            skill_prompt = "/deploy\n    staging:\n      replicas: 2\n\n"
            assert (
                await http.post(
                    "/api/agent/send",
                    json={"backend": "codex", "params": {"agent_id": aid, "prompt": skill_prompt}},
                    headers=headers,
                )
            ).status_code == 200
            turns = [
                json.loads(ln)
                for ln in (state_dir / "turn.log").read_text(encoding="utf-8").splitlines()
            ]
            skills_log = [
                json.loads(ln)
                for ln in (state_dir / "skills.log").read_text(encoding="utf-8").splitlines()
            ]
            assert skills_log[-1]["pid"] == turns[-1]["pid"]  # Checked on the EXACT same process!
            assert turns[-1]["params"]["input"] == [
                {"type": "skill", "name": "deploy", "path": "/proj/deploy/SKILL.md"},
                {"type": "text", "text": "    staging:\n      replicas: 2\n\n"},
            ]

            # 5. Escaped \/deploy unescapes because deploy is an enabled skill.
            assert (
                await http.post(
                    "/api/agent/send",
                    json={
                        "backend": "codex",
                        "params": {"agent_id": aid, "prompt": r"\/deploy prod"},
                    },
                    headers=headers,
                )
            ).status_code == 200
            turns = [
                json.loads(ln)
                for ln in (state_dir / "turn.log").read_text(encoding="utf-8").splitlines()
            ]
            assert turns[-1]["params"]["input"] == [{"type": "text", "text": "/deploy prod"}]

            # 6. Disabled skill, unknown /tmp, and skills/list RPC failure ALL fall back to verbatim plain text!
            for raw_txt in ("/disabled_sk go", "/tmp   keep indent\n"):
                assert (
                    await http.post(
                        "/api/agent/send",
                        json={"backend": "codex", "params": {"agent_id": aid, "prompt": raw_txt}},
                        headers=headers,
                    )
                ).status_code == 200
                turns = [
                    json.loads(ln)
                    for ln in (state_dir / "turn.log").read_text(encoding="utf-8").splitlines()
                ]
                assert turns[-1]["params"]["input"] == [{"type": "text", "text": raw_txt}]

            (state_dir / "fail_skills").write_text("1")
            assert (
                await http.post(
                    "/api/agent/send",
                    json={"backend": "codex", "params": {"agent_id": aid, "prompt": "/deploy now"}},
                    headers=headers,
                )
            ).status_code == 200
            turns = [
                json.loads(ln)
                for ln in (state_dir / "turn.log").read_text(encoding="utf-8").splitlines()
            ]
            assert turns[-1]["params"]["input"] == [{"type": "text", "text": "/deploy now"}]

            # 7. AGY passes ALL prompts verbatim (including /status, /new, \/compact, indented text) & exposes latest commands.
            agy_aid = (
                await http.post(
                    "/api/agent/create",
                    json={"backend": "agy", "params": {"name": "AgyPass"}},
                    headers=headers,
                )
            ).json()["agent_id"]
            agy_samples = ["/status", "/new title", r"\/compact", "  indented\n"]
            for sample in agy_samples:
                r_agy = await http.post(
                    "/api/agent/send",
                    json={"backend": "agy", "params": {"agent_id": agy_aid, "prompt": sample}},
                    headers=headers,
                )
                assert r_agy.status_code == 200 and r_agy.json()["answer"] == f"agy:{sample}"
            agy_logged = [
                json.loads(ln)
                for ln in (state_dir / "agy_prompt.log").read_text(encoding="utf-8").splitlines()
            ]
            assert agy_logged == agy_samples
            agy_cmds = (
                await http.post(
                    "/api/agent/commands",
                    json={"backend": "agy", "params": {"agent_id": agy_aid}},
                    headers=headers,
                )
            ).json()
            assert [c["name"] for c in agy_cmds["commands"]] == ["plan", "learn"]
            assert agy_cmds["unsupported_commands"] == []
    finally:
        await runner.shutdown(grace_sec=0.2)
        app.state.projects.close()
        store.close()


async def test_l3_c2_undo_first_turn_preserves_session_title_http_and_mcp(paths):
    from httpx import ASGITransport

    from agent_hub.biz.events import EventBus
    from agent_hub.biz.runner import Runner
    from agent_hub.biz.service import Service
    from agent_hub.biz.transport import http_app
    from agent_hub.logic.sessions import Sessions

    state_dir = paths.directory / "fake_l3_c2_title"
    state_dir.mkdir(parents=True, exist_ok=True)
    script = _write_l3_fake_codex(paths.project / "fake_codex_c2.py", state_dir)

    bus = EventBus()
    runner = Runner(bus, backend_factory=_bind_l3_fakes(script))
    store = Sessions(paths)
    svc = Service(
        store, confirm=lambda _m: asyncio.sleep(0, result=True), runner=runner, events=bus
    )
    app = http_app(svc, token="tok-c2", write_token=False)
    h_http = {"X-Agent-Project": paths.key}
    h_mcp = {"X-Agent-Project": paths.key, "X-Agent-Token": "tok-c2"}

    try:
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://127.0.0.1:4320",
            trust_env=False,
        ) as http:
            assert (
                await http.post("/api/operator/project_add", json={"path": str(paths.project)})
            ).status_code == 200
            aid = (
                await http.post(
                    "/api/agent/create",
                    json={"backend": "codex", "params": {"name": "TitleAgent"}},
                    headers=h_http,
                )
            ).json()["agent_id"]

            async def _cur_title(prefix: str, hdrs: dict[str, str]) -> str:
                lst = (
                    await http.post(
                        f"{prefix}/session/list",
                        json={"backend": "codex", "params": {"agent_id": aid}},
                        headers=hdrs,
                    )
                ).json()
                sid = lst["active_session_id"]
                return next(s["title"] for s in lst["items"] if s["session_id"] == sid)

            for label, prefix, hdrs in (
                ("HTTP", "/api", h_http),
                ("MCP", "/internal/mcp", h_mcp),
            ):
                # 1. /new <title> -> first turn -> /undo -> title preserved -> next turn still keeps title.
                named = f"{label}明确命名"
                assert (
                    await http.post(
                        f"{prefix}/agent/send",
                        json={
                            "backend": "codex",
                            "params": {"agent_id": aid, "prompt": f"/new {named}"},
                        },
                        headers=hdrs,
                    )
                ).status_code == 200
                t1 = (
                    await http.post(
                        f"{prefix}/agent/send",
                        json={
                            "backend": "codex",
                            "params": {"agent_id": aid, "prompt": "first-msg"},
                        },
                        headers=hdrs,
                    )
                ).json()
                assert t1["status"] == "completed" and await _cur_title(prefix, hdrs) == named
                u1 = (
                    await http.post(
                        f"{prefix}/agent/send",
                        json={"backend": "codex", "params": {"agent_id": aid, "prompt": "/undo"}},
                        headers=hdrs,
                    )
                ).json()
                assert u1["kind"] == "command" and u1["data"]["draft"] == "first-msg"
                assert await _cur_title(prefix, hdrs) == named
                t2 = (
                    await http.post(
                        f"{prefix}/agent/send",
                        json={
                            "backend": "codex",
                            "params": {"agent_id": aid, "prompt": "second-msg"},
                        },
                        headers=hdrs,
                    )
                ).json()
                assert t2["status"] == "completed" and await _cur_title(prefix, hdrs) == named

                # 2. /rename <title> -> /undo on first turn -> title preserved.
                renamed = f"{label}显式改名"
                assert (
                    await http.post(
                        f"{prefix}/agent/send",
                        json={
                            "backend": "codex",
                            "params": {"agent_id": aid, "prompt": f"/rename {renamed}"},
                        },
                        headers=hdrs,
                    )
                ).status_code == 200
                assert (
                    await http.post(
                        f"{prefix}/agent/send",
                        json={"backend": "codex", "params": {"agent_id": aid, "prompt": "/undo"}},
                        headers=hdrs,
                    )
                ).status_code == 200
                assert await _cur_title(prefix, hdrs) == renamed

                # 3. L2 rollback button path (session/rollback on first turn) preserves title and returns draft.
                t3 = (
                    await http.post(
                        f"{prefix}/agent/send",
                        json={"backend": "codex", "params": {"agent_id": aid, "prompt": "l2-msg"}},
                        headers=hdrs,
                    )
                ).json()
                rb = await http.post(
                    f"{prefix}/session/rollback",
                    json={
                        "backend": "codex",
                        "params": {"agent_id": aid, "turn_id": t3["turn_id"]},
                    },
                    headers=hdrs,
                )
                assert rb.status_code == 200 and rb.json()["draft"] == "l2-msg"
                assert await _cur_title(prefix, hdrs) == renamed
                msgs = (
                    await http.post(
                        f"{prefix}/agent/messages",
                        json={"backend": "codex", "params": {"agent_id": aid}},
                        headers=hdrs,
                    )
                ).json()["items"]
                assert msgs == []
    finally:
        await runner.shutdown(grace_sec=0.2)
        app.state.projects.close()
        store.close()


async def test_l3_f1_verbatim_review_metadata_and_manual_titles_http_and_mcp(paths, tmp_path):
    """F1 byte-for-byte passthrough regression across HTTP and MCP for /review, metadata, and manual titles."""
    from httpx import ASGITransport

    from agent_hub.biz.events import EventBus
    from agent_hub.biz.runner import Runner
    from agent_hub.biz.service import Service
    from agent_hub.biz.transport import http_app
    from agent_hub.logic.sessions import Sessions

    state_dir = tmp_path / "l3_f1_state"
    state_dir.mkdir()
    codex_script = _write_l3_fake_codex(tmp_path / "fake_codex_f1.py", state_dir)
    agy_script = _write_l3_fake_agy(tmp_path / "fake_agy_f1.py", state_dir)

    raw_skill_iface_desc = '  Deploy  --label "a  b"\n  line2  '
    raw_skill_plain_desc = '  Audit  --flag "x  y"  '
    (state_dir / "skills.json").write_text(
        json.dumps(
            [
                {
                    "name": "deploy",
                    "interface": {"shortDescription": raw_skill_iface_desc},
                    "path": "/repo/deploy/SKILL.md",
                    "scope": "repo",
                    "enabled": True,
                },
                {
                    "name": "audit",
                    "description": raw_skill_plain_desc,
                    "path": "/repo/audit/SKILL.md",
                    "scope": "repo",
                    "enabled": True,
                },
            ]
        ),
        encoding="utf-8",
    )

    raw_agy_desc = '  Plan  step 1\n  --label "a  b"  '
    raw_agy_hint = '--label "a  b"  <goal>'
    (state_dir / "agy_commands.json").write_text(
        json.dumps(
            [
                {
                    "name": "plan",
                    "description": raw_agy_desc,
                    "input": {"hint": raw_agy_hint},
                }
            ]
        ),
        encoding="utf-8",
    )

    store = Sessions(paths)
    bus = EventBus()
    runner = Runner(bus, backend_factory=_bind_l3_fakes(codex_script, agy_script))
    svc = Service(
        store, confirm=lambda _m: asyncio.sleep(0, result=True), runner=runner, events=bus
    )
    app = http_app(svc, token="tok-f1", write_token=False)
    h_http = {"X-Agent-Project": paths.key}
    h_mcp = {"X-Agent-Project": paths.key, "X-Agent-Token": "tok-f1"}
    try:
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://127.0.0.1:4320",
            trust_env=False,
        ) as http:
            assert (
                await http.post("/api/operator/project_add", json={"path": str(paths.project)})
            ).status_code == 200
            codex_id = (
                await http.post(
                    "/api/agent/create",
                    json={"backend": "codex", "params": {"name": "F1Codex"}},
                    headers=h_http,
                )
            ).json()["agent_id"]
            agy_id = (
                await http.post(
                    "/api/agent/create",
                    json={"backend": "agy", "params": {"name": "F1Agy"}},
                    headers=h_http,
                )
            ).json()["agent_id"]

            # Warm AGY session once so available_commands_update is received.
            warm_agy = await http.post(
                "/api/agent/send",
                json={"backend": "agy", "params": {"agent_id": agy_id, "prompt": "hi"}},
                headers=h_http,
            )
            assert warm_agy.status_code == 200 and warm_agy.json()["status"] == "completed"

            def _read_codex_log(kind: str) -> list[dict]:
                f = state_dir / f"{kind}.log"
                if not f.exists():
                    return []
                return [json.loads(ln) for ln in f.read_text(encoding="utf-8").splitlines() if ln]

            async def _active_title(prefix: str, hdrs: dict[str, str]) -> str:
                lst = (
                    await http.post(
                        f"{prefix}/session/list",
                        json={"backend": "codex", "params": {"agent_id": codex_id}},
                        headers=hdrs,
                    )
                ).json()
                sid = lst["active_session_id"]
                return next(s["title"] for s in lst["items"] if s["session_id"] == sid)

            shared_prefix = "workspace-session-title-" + ("a" * 52)  # 76 chars (>72)

            for label, prefix, hdrs in (
                ("HTTP", "/api", h_http),
                ("MCP", "/internal/mcp", h_mcp),
            ):
                # 1. /review custom instructions (36 bytes with leading indent + internal spaces + trailing newline)
                # and --commit title arrive at Codex CLI byte-for-byte untouched.
                raw_instr = "  check  auth\n  and  edge cases  \n\n"
                assert len(raw_instr.encode("utf-8")) == 35
                before_rev = len(_read_codex_log("review"))
                rev_res = await http.post(
                    f"{prefix}/agent/send",
                    json={
                        "backend": "codex",
                        "params": {"agent_id": codex_id, "prompt": f"/review {raw_instr}"},
                    },
                    headers=hdrs,
                )
                assert rev_res.status_code == 200 and rev_res.json()["status"] == "completed"
                rev_logs = _read_codex_log("review")
                assert len(rev_logs) == before_rev + 1
                assert rev_logs[-1]["target"] == {"type": "custom", "instructions": raw_instr}

                raw_commit_title = "  fix  commit  title  \n"
                rev_commit = await http.post(
                    f"{prefix}/agent/send",
                    json={
                        "backend": "codex",
                        "params": {
                            "agent_id": codex_id,
                            "prompt": f"/review --commit deadbeef {raw_commit_title}",
                        },
                    },
                    headers=hdrs,
                )
                assert rev_commit.status_code == 200 and rev_commit.json()["status"] == "completed"
                assert _read_codex_log("review")[-1]["target"] == {
                    "type": "commit",
                    "sha": "deadbeef",
                    "title": raw_commit_title,
                }

                # 2. AGY command description/hint and Codex skill descriptions are passed through verbatim.
                agy_cmds_res = (
                    await http.post(
                        f"{prefix}/agent/commands",
                        json={"backend": "agy", "params": {"agent_id": agy_id}},
                        headers=hdrs,
                    )
                ).json()
                assert agy_cmds_res["commands"][0]["description"] == raw_agy_desc
                assert agy_cmds_res["commands"][0]["argument_hint"] == raw_agy_hint

                agy_get_res = (
                    await http.post(
                        f"{prefix}/agent/get",
                        json={"backend": "agy", "params": {"agent_id": agy_id}},
                        headers=hdrs,
                    )
                ).json()
                assert agy_get_res["commands"][0]["description"] == raw_agy_desc
                assert agy_get_res["commands"][0]["argument_hint"] == raw_agy_hint

                codex_cmds_res = (
                    await http.post(
                        f"{prefix}/agent/commands",
                        json={"backend": "codex", "params": {"agent_id": codex_id}},
                        headers=hdrs,
                    )
                ).json()
                skills_by_name = {
                    c["name"]: c for c in codex_cmds_res["commands"] if c["kind"] == "skill"
                }
                assert skills_by_name["deploy"]["description"] == raw_skill_iface_desc
                assert skills_by_name["audit"]["description"] == raw_skill_plain_desc

                # 3. Manual titles (/new, /rename, /fork) >72 chars + raw whitespace are preserved verbatim.
                new_title = f"  {shared_prefix}  {label}-new-env-01  "
                rename_title = f"  {shared_prefix}  {label}-rename-env-02  "
                fork_title = f"  {shared_prefix}  {label}-fork-env-03  "
                assert len(new_title) > 90 and len(rename_title) > 90 and len(fork_title) > 90

                new_res = (
                    await http.post(
                        f"{prefix}/agent/send",
                        json={
                            "backend": "codex",
                            "params": {"agent_id": codex_id, "prompt": f"/new {new_title}"},
                        },
                        headers=hdrs,
                    )
                ).json()
                assert new_res["data"]["title"] == new_title
                assert new_res["args"] == new_title
                assert await _active_title(prefix, hdrs) == new_title

                # Establish thread_id before /rename and /fork.
                seed = await http.post(
                    f"{prefix}/agent/send",
                    json={"backend": "codex", "params": {"agent_id": codex_id, "prompt": "seed"}},
                    headers=hdrs,
                )
                assert seed.status_code == 200 and seed.json()["status"] == "completed"

                before_ren = len(_read_codex_log("rename"))
                ren_res = (
                    await http.post(
                        f"{prefix}/agent/send",
                        json={
                            "backend": "codex",
                            "params": {"agent_id": codex_id, "prompt": f"/rename {rename_title}"},
                        },
                        headers=hdrs,
                    )
                ).json()
                assert ren_res["data"]["title"] == rename_title
                assert ren_res["args"] == rename_title
                assert await _active_title(prefix, hdrs) == rename_title
                ren_logs = _read_codex_log("rename")
                assert len(ren_logs) == before_ren + 1
                assert ren_logs[-1]["name"] == rename_title

                # /fork with explicit >72-char title preserves full title.
                fork_res = (
                    await http.post(
                        f"{prefix}/agent/send",
                        json={
                            "backend": "codex",
                            "params": {"agent_id": codex_id, "prompt": f"/fork {fork_title}"},
                        },
                        headers=hdrs,
                    )
                ).json()
                assert fork_res["data"]["title"] == fork_title
                assert await _active_title(prefix, hdrs) == fork_title

                # /fork without title preserves full parent title (no silent 72-char truncation).
                fork_default = (
                    await http.post(
                        f"{prefix}/agent/send",
                        json={
                            "backend": "codex",
                            "params": {"agent_id": codex_id, "prompt": "/fork"},
                        },
                        headers=hdrs,
                    )
                ).json()
                assert fork_default["data"]["title"] == f"Fork: {fork_title}"
                assert await _active_title(prefix, hdrs) == f"Fork: {fork_title}"

            # Also cover MCP agent.run with verbatim /review custom instructions.
            run_instr = "  mcp-run  review\n  keep  tail  \n"
            run_rev = await http.post(
                "/internal/mcp/agent/run",
                json={"backend": "codex", "params": {"prompt": f"/review {run_instr}"}},
                headers=h_mcp,
            )
            assert run_rev.status_code == 200 and run_rev.json()["status"] == "completed"
            assert _read_codex_log("review")[-1]["target"] == {
                "type": "custom",
                "instructions": run_instr,
            }

            # Auto-title from first prompt on unnamed session still keeps its existing 72-char cap.
            auto_prompt = "auto-" + ("z" * 95)
            assert (
                await http.post(
                    "/api/agent/send",
                    json={"backend": "codex", "params": {"agent_id": codex_id, "prompt": "/new"}},
                    headers=h_http,
                )
            ).status_code == 200
            auto_turn = await http.post(
                "/api/agent/send",
                json={"backend": "codex", "params": {"agent_id": codex_id, "prompt": auto_prompt}},
                headers=h_http,
            )
            assert auto_turn.status_code == 200 and auto_turn.json()["status"] == "completed"
            assert await _active_title("/api", h_http) == auto_prompt[:72]
    finally:
        await runner.shutdown(grace_sec=0.2)
        app.state.projects.close()
        store.close()
