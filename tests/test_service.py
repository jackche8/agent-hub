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
