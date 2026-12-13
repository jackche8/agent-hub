"""Desktop consent at the real HTTP and MCP adapters. Never open a real dialog."""

import json
import os
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from conftest import bridge, start_test_serve

from agent_hub.biz.mcp_bridge import McpBridge, mcp_bridge_server
from agent_hub.biz.service import Service
from agent_hub.biz.transport import http_app
from agent_hub.logic.common import HubError, Paths
from agent_hub.logic.desktop import confirm_desktop
from agent_hub.logic.mcp_catalog import connect
from agent_hub.logic.sessions import Sessions
from agent_hub.logic.tool_policy import BUILTINS, REVIEW_LIMIT, Permissions, Profile, Settings


async def test_global_confirmation(paths):
    confirm = AsyncMock(return_value=False)
    with closing(Sessions(paths)) as store:
        service = Service(store, confirm)
        store.register(paths)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=http_app(service)), base_url="http://localhost"
        ) as http:

            async def save(**settings):
                return await http.post("/api/operator/settings", json={"settings": settings})

            base = {"mcp_servers": ["myai_tools"], "mcp_tools": {"myai_tools": ["fs_read"]}}
            assert (await save(mcp_only=True, permissions=base)).is_success
            assert (await save(mcp_only=True, permissions=base, mode="replace")).is_success
            confirm.assert_not_awaited()
            limited = store.settings()
            for request in [
                {"permissions": base},
                {"mcp_only": True, "permissions": {"mcp_servers": ["myai_tools"]}},
                {"mcp_only": True, "permissions": {**base, "mcp_servers": ["myai_tools", "other"]}},
                {"mcp_only": True, "permissions": {"mcp_tools": base["mcp_tools"]}},
            ]:
                response = await save(**request)
                assert response.json()["error"]["code"] == "CONFIRM_CANCELLED"
                assert store.settings() == limited
            confirm.return_value = True
            assert (await save(permissions={"builtins": {"codex": []}})).is_success
            assert not store.settings().mcp_only
            assert confirm.await_count == 5
            confirm.return_value = False
            assert (await save(permissions={"builtins": {"codex": ["shell"]}})).status_code == 400
            assert store.settings().permissions.builtins == {"codex": []}


async def test_project_confirmation(paths):
    confirm = AsyncMock(return_value=False)
    with closing(Sessions(paths)) as store:
        service = Service(store, confirm)
        assert not store.registered()
        with pytest.raises(HubError, match="取消"):
            await service.access.register(paths)
        assert not store.registered()
        store.register(paths)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=http_app(service)), base_url="http://localhost"
        ) as http:
            path = paths.project.parent
            url = "/api/operator/project_add"
            assert (await http.post(url, json={"path": str(path)})).status_code == 400
            assert list(store.registered().values()) == [paths.project]
            confirm.return_value = True
            key = (await http.post(url, json={"path": str(path)})).json()["key"]
            assert store.registered()[key] == path
            confirm.reset_mock()
            assert (await http.post(url, json={"path": str(path)})).is_success
            confirm.assert_not_awaited()


async def test_preset_confirmation(paths):
    confirm = AsyncMock(return_value=False)
    with closing(Sessions(paths)) as store:
        store.register(paths)
        service = Service(store, confirm)
        app = http_app(service, token="test-tok", write_token=False)
        (paths.data / "service.token").write_text("test-tok", encoding="utf-8")
        client = mcp_bridge_server(
            paths.project,
            paths.data,
            autostart=False,
            bridge=McpBridge(
                paths.project,
                paths.data,
                autostart=False,
                transport=httpx.ASGITransport(app=app),
            ),
        )
        pid = store.save(Profile(name="p"))["preset_id"]
        params = {"preset_id": pid, "profile": {"name": "p"}}
        restricted = {"name": "p", "permissions": {"mcp_tools": {"myai_tools": ["fs_read"]}}}
        await service.call("hub", "preset_update", "agy", {**params, "profile": restricted})
        confirm.assert_not_awaited()
        request = {"op": "preset_update", "backend": "codex", "params": params}
        rejected = await client.call_tool("hub", request)
        assert rejected.structuredContent["error"]["code"] == "CONFIRM_CANCELLED"
        assert (
            store.preset(pid)["permissions"]["mcp_tools"] == restricted["permissions"]["mcp_tools"]
        )
        confirm.return_value = True
        await client.call_tool("hub", request)
        assert not store.preset(pid)["permissions"]["mcp_tools"]
        shared = store.save(
            Profile(name="coder", permissions=Permissions(mcp_servers=[])), shared=True
        )
        confirm.return_value = False
        with pytest.raises(HubError, match="取消"):
            await service.operator_preset(
                "preset_update", {"preset_id": shared["preset_id"], "profile": {"name": "coder"}}
            )
        assert store.preset(shared["preset_id"]) == shared


async def test_import_confirmation(paths):
    folder = Path(os.environ["CLAUDE_CONFIG_DIR"]) / "agents"
    folder.mkdir(parents=True)
    source = folder / "review.md"
    source.write_text("---\ndisallowedTools: Write\n---\nOld")
    confirm = AsyncMock(return_value=False)
    with closing(Sessions(paths)) as store:
        service = Service(store, confirm)
        store.configure(Settings(mcp_only=True))
        (old,) = (await service.hub_preset_import("agy"))["presets"]
        assert old["deny_write"]
        source.write_text("New")
        with pytest.raises(HubError, match="取消"):
            await service.hub_preset_import("agy")
        assert store.presets() == [old]
        confirm.return_value = True
        await service.operator_preset("preset_import", {})
        assert not store.preset(old["preset_id"])["deny_write"]


async def test_stale_confirmation(paths):
    with closing(Sessions(paths)) as store, closing(Sessions(paths)) as other:
        pid = store.save(Profile(name="p", permissions=Permissions(mcp_servers=[])))["preset_id"]

        async def concurrent_update(message):
            other.configure(Settings(mcp_only=True))
            return True

        service = Service(store, concurrent_update)
        with pytest.raises(HubError, match="刷新"):
            await service.hub_preset_update("agy", pid, Profile(name="p"))
        assert store.preset(pid)["permissions"]["mcp_servers"] == []


async def test_desktop_errors(monkeypatch):
    start = AsyncMock()
    monkeypatch.setattr("asyncio.create_subprocess_exec", start)
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    with pytest.raises(HubError, match="没有图形桌面"):
        await confirm_desktop("test")
    start.assert_not_called()
    monkeypatch.setenv("DISPLAY", "test")
    proc = start.return_value
    proc.wait.side_effect = [0, 1, 2, TimeoutError(), -9]
    assert await confirm_desktop("test")
    assert "--default-cancel" in start.call_args.args
    assert not await confirm_desktop("test")
    with pytest.raises(HubError, match="无法完成"):
        await confirm_desktop("test")
    proc.returncode = None
    proc.kill = lambda: None
    with pytest.raises(HubError, match="超时"):
        await confirm_desktop("test")
    start.side_effect = FileNotFoundError()
    with pytest.raises(HubError, match="无法启动"):
        await confirm_desktop("test")


async def test_preset_recreate_and_shadow_confirmation(paths, tmp_path):
    # HTTP path: delete + recreate, shadow global role, rename shadow, global delete + re-import.
    confirm = AsyncMock(return_value=False)
    with closing(Sessions(paths)) as store:
        service = Service(store, confirm)
        store.register(paths)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=http_app(service)), base_url="http://localhost"
        ) as http:
            narrowed = {
                "name": "deploy",
                "permissions": {
                    "mcp_servers": ["myai_tools"],
                    "mcp_tools": {"myai_tools": ["fs_read"]},
                },
            }
            created = await http.post(
                "/api/hub/preset_create", json={"backend": "agy", "params": {"profile": narrowed}}
            )
            assert created.is_success
            confirm.assert_not_awaited()
            pid = created.json()["preset_id"]
            assert (
                await http.post(
                    "/api/hub/preset_delete",
                    json={"backend": "agy", "params": {"preset_id": pid}},
                )
            ).is_success

            for _ in range(2):
                rejected = await http.post(
                    "/api/hub/preset_create",
                    json={"backend": "agy", "params": {"profile": {"name": "deploy"}}},
                )
                assert rejected.status_code == 400
                assert rejected.json()["error"]["code"] == "CONFIRM_CANCELLED"
                assert not any(p["name"] == "deploy" for p in store.presets())
            confirm.return_value = True
            assert (
                await http.post(
                    "/api/hub/preset_create",
                    json={"backend": "agy", "params": {"profile": {"name": "deploy"}}},
                )
            ).is_success

            # Project preset shadowing a restricted global role must confirm when wider.
            shared = store.save(
                Profile(name="coder", permissions=Permissions(mcp_servers=[])), shared=True
            )
            confirm.reset_mock()
            confirm.return_value = False
            shadow = await http.post(
                "/api/hub/preset_create",
                json={"backend": "agy", "params": {"profile": {"name": "coder"}}},
            )
            assert shadow.status_code == 400
            assert shadow.json()["error"]["code"] == "CONFIRM_CANCELLED"
            assert not any(
                p["scope"] == "project" and p["name"] == "coder" for p in store.presets()
            )

            # Equal or narrower project preset with same name does not widen.
            confirm.reset_mock()
            equal = await http.post(
                "/api/hub/preset_create",
                json={
                    "backend": "agy",
                    "params": {"profile": {"name": "coder", "permissions": {"mcp_servers": []}}},
                },
            )
            assert equal.is_success
            confirm.assert_not_awaited()
            assert (
                await http.post(
                    "/api/hub/preset_delete",
                    json={"backend": "agy", "params": {"preset_id": equal.json()["preset_id"]}},
                )
            ).is_success

            # Renaming a wide preset to shadow a restricted global role must confirm.
            temp = await http.post(
                "/api/hub/preset_create",
                json={"backend": "agy", "params": {"profile": {"name": "temp"}}},
            )
            assert temp.is_success
            rename = await http.post(
                "/api/hub/preset_update",
                json={
                    "backend": "agy",
                    "params": {
                        "preset_id": temp.json()["preset_id"],
                        "profile": {"name": "coder"},
                    },
                },
            )
            assert rename.status_code == 400
            assert rename.json()["error"]["code"] == "CONFIRM_CANCELLED"

            # Deleting global role and re-importing wider must confirm.
            folder = Path(os.environ["CLAUDE_CONFIG_DIR"]) / "agents"
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "coder.md").write_text("---\nname: coder\n---\nPrompt")
            assert (
                await http.post(
                    "/api/operator/preset_delete", json={"preset_id": shared["preset_id"]}
                )
            ).is_success
            reimport = await http.post("/api/operator/preset_import", json={})
            assert reimport.status_code == 400
            assert reimport.json()["error"]["code"] == "CONFIRM_CANCELLED"

            # Project reviewer is still capped by REVIEW_LIMIT over HTTP.
            rev = await http.post(
                "/api/hub/preset_create",
                json={
                    "backend": "agy",
                    "params": {
                        "profile": {
                            "name": "reviewer",
                            "permissions": {
                                "builtins": {"agy": BUILTINS["agy"]},
                                "mcp_servers": ["myai_tools", "other"],
                                "mcp_tools": {"myai_tools": ["fs_read", "fs_write"]},
                            },
                        }
                    },
                },
            )
            assert rev.is_success
            body = rev.json()
            assert body["scope"] == "project" and body["deny_write"]
            assert body["permission_limit"] == REVIEW_LIMIT.model_dump()
            assert "edit_file" not in body["permissions"]["builtins"]["agy"]
            assert "other" not in body["permissions"]["mcp_servers"]
            assert "fs_write" not in body["permissions"]["mcp_tools"]["myai_tools"]

    # Real stdio MCP path: delete + recreate, shadow global role, and project reviewer limit.
    stdio_project = tmp_path / "stdio_project"
    stdio_project.mkdir()
    stdio_paths = Paths(stdio_project, tmp_path / "stdio_state")
    with closing(Sessions(stdio_paths)) as store:
        store.register(stdio_paths)
        wid = store.save(Profile(name="worker", permissions=Permissions(mcp_servers=[])))[
            "preset_id"
        ]
        store.save(Profile(name="coder", permissions=Permissions(mcp_servers=[])), shared=True)

    allow_flag = tmp_path / "allow_confirm"
    entry = f"""
from pathlib import Path
from agent_hub.__main__ import main
async def confirm(message):
    return Path({str(allow_flag)!r}).exists()
main(confirm=confirm)
"""
    serve_proc, serve_port = start_test_serve(stdio_paths, entry=entry)
    env = {
        k: os.environ[k]
        for k in ("PATH", "HOME", "PYTHONPATH", "CLAUDE_CONFIG_DIR", "LANG")
        if k in os.environ
    }
    spec = {
        "command": sys.executable,
        "args": [
            "-m",
            "agent_hub",
            "mcp",
            "--project",
            str(stdio_paths.project),
            "--data-dir",
            str(stdio_paths.data),
            "--port",
            str(serve_port),
            "--no-autostart",
        ],
        "env": env,
    }
    try:
        async with connect(spec) as client:
            deleted = await client.call_tool(
                "hub", {"op": "preset_delete", "backend": "agy", "params": {"preset_id": wid}}
            )
            assert not deleted.isError

            recreate = await client.call_tool(
                "hub",
                {
                    "op": "preset_create",
                    "backend": "agy",
                    "params": {"profile": {"name": "worker"}},
                },
            )
            assert recreate.isError
            assert recreate.structuredContent["error"]["code"] == "CONFIRM_CANCELLED"

            shadow = await client.call_tool(
                "hub",
                {
                    "op": "preset_create",
                    "backend": "agy",
                    "params": {"profile": {"name": "coder"}},
                },
            )
            assert shadow.isError
            assert shadow.structuredContent["error"]["code"] == "CONFIRM_CANCELLED"

            rev = await client.call_tool(
                "hub",
                {
                    "op": "preset_create",
                    "backend": "agy",
                    "params": {
                        "profile": {
                            "name": "reviewer",
                            "permissions": {"builtins": {"agy": BUILTINS["agy"]}},
                        }
                    },
                },
            )
            assert not rev.isError
            assert rev.structuredContent["deny_write"]
            assert rev.structuredContent["permission_limit"] == REVIEW_LIMIT.model_dump()
            assert "edit_file" not in rev.structuredContent["permissions"]["builtins"]["agy"]

            allow_flag.write_text("yes")
            approved_recreate = await client.call_tool(
                "hub",
                {
                    "op": "preset_create",
                    "backend": "agy",
                    "params": {"profile": {"name": "worker"}},
                },
            )
            assert not approved_recreate.isError
            approved_shadow = await client.call_tool(
                "hub",
                {
                    "op": "preset_create",
                    "backend": "agy",
                    "params": {"profile": {"name": "coder"}},
                },
            )
            assert not approved_shadow.isError
    finally:
        serve_proc.terminate()
        serve_proc.wait(timeout=10)


async def test_operator_preview_skips_discover_outside_scope(paths, monkeypatch):
    (paths.project / ".mcp.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "myai_tools": {"command": "unused-myai"},
                    "excluded": {"command": "unused-excluded"},
                }
            }
        )
    )
    probe = AsyncMock(return_value=["fs_read", "fs_write"])
    monkeypatch.setattr("agent_hub.biz.service.discover", probe)
    with closing(Sessions(paths)) as store:
        store.register(paths)
        store.configure(Settings(mcp_only=True))
        service = Service(store, AsyncMock(return_value=True))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=http_app(service)), base_url="http://localhost"
        ) as http:
            outside = await http.post(
                "/api/operator/tools", json={"server": "excluded", "operator_mode": False}
            )
            assert outside.is_success
            assert outside.json() == {"tools": [], "allowed": []}
            probe.assert_not_awaited()

            role_blocked = await http.post(
                "/api/operator/tools",
                json={
                    "server": "myai_tools",
                    "operator_mode": False,
                    "role": {"mcp_servers": []},
                },
            )
            assert role_blocked.is_success
            assert role_blocked.json() == {"tools": [], "allowed": []}
            probe.assert_not_awaited()

            allowed_res = await http.post(
                "/api/operator/tools", json={"server": "myai_tools", "operator_mode": False}
            )
            assert allowed_res.is_success
            assert allowed_res.json() == {
                "tools": ["fs_read", "fs_write"],
                "allowed": ["fs_read", "fs_write"],
            }
            assert probe.await_count == 1

            operator_res = await http.post(
                "/api/operator/tools", json={"server": "excluded", "operator_mode": True}
            )
            assert operator_res.is_success
            assert operator_res.json() == {
                "tools": ["fs_read", "fs_write"],
                "allowed": ["fs_read", "fs_write"],
            }
            assert probe.await_count == 2


async def test_stdio_register_preserves_error_codes(paths):
    import socket

    base_env = {k: os.environ[k] for k in ("PATH", "HOME", "PYTHONPATH", "LANG") if k in os.environ}

    def free_port() -> str:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            return str(sock.getsockname()[1])

    # 1. `serve` startup registration preserves CONFIRM_UNAVAILABLE / CONFIRM_TIMEOUT / CONFIRM_CANCELLED.
    unavailable = subprocess.run(
        [
            sys.executable,
            "-m",
            "agent_hub",
            "serve",
            "--project",
            str(paths.project),
            "--data-dir",
            str(paths.data),
            "--port",
            free_port(),
        ],
        env=base_env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert unavailable.returncode != 0
    assert unavailable.stdout == ""
    assert "CONFIRM_UNAVAILABLE" in unavailable.stderr

    timeout_entry = """
from agent_hub.__main__ import main
from agent_hub.logic.common import HubError
async def confirm(message):
    raise HubError("CONFIRM_TIMEOUT", "桌面确认超时，已拒绝变更")
main(confirm=confirm)
"""
    timed_out = subprocess.run(
        [
            sys.executable,
            "-c",
            timeout_entry,
            "serve",
            "--project",
            str(paths.project),
            "--data-dir",
            str(paths.data),
            "--port",
            free_port(),
        ],
        env=base_env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert timed_out.returncode != 0
    assert timed_out.stdout == ""
    assert "CONFIRM_TIMEOUT" in timed_out.stderr

    cancel_entry = """
from agent_hub.__main__ import main
async def confirm(message):
    return False
main(confirm=confirm)
"""
    cancelled = subprocess.run(
        [
            sys.executable,
            "-c",
            cancel_entry,
            "serve",
            "--project",
            str(paths.project),
            "--data-dir",
            str(paths.data),
            "--port",
            free_port(),
        ],
        env=base_env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert cancelled.returncode != 0
    assert cancelled.stdout == ""
    assert "CONFIRM_CANCELLED" in cancelled.stderr

    # 2. Lazy MCP registration over /internal/mcp/register preserves CONFIRM_TIMEOUT and CONFIRM_CANCELLED.
    extra = paths.project.parent / "unregistered_mcp_proj"
    extra.mkdir()
    with closing(Sessions(paths)) as store:
        store.register(paths)
        confirm = AsyncMock(side_effect=HubError("CONFIRM_TIMEOUT", "桌面确认超时，已拒绝变更"))
        service = Service(store, confirm)
        app = http_app(service, token="tok-reg", write_token=False)
        (paths.data / "service.token").write_text("tok-reg", encoding="utf-8")
        mb = McpBridge(
            extra,
            paths.data,
            autostart=False,
            transport=httpx.ASGITransport(app=app),
        )
        res_timeout = await mb.call("agent", "list", "agy", {})
        assert res_timeout["status"] == "error"
        assert res_timeout["error"]["code"] == "CONFIRM_TIMEOUT"

        confirm.side_effect = None
        confirm.return_value = False
        res_cancel = await mb.call("agent", "list", "agy", {})
        assert res_cancel["status"] == "error"
        assert res_cancel["error"]["code"] == "CONFIRM_CANCELLED"


async def test_sync_roles_confirmation(paths, tmp_path):
    folder = Path(os.environ["CLAUDE_CONFIG_DIR"]) / "agents"
    folder.mkdir(parents=True, exist_ok=True)
    for name in ("coder", "frontend", "reviewer"):
        (folder / f"{name}.md").write_text(f"---\nname: {name}\n---\nOriginal {name}")

    confirm = AsyncMock(return_value=False)
    with closing(Sessions(paths)) as store:
        service = Service(store, confirm)
        # First sync with no baselines succeeds silently.
        changed, conflicts = await service.sync_roles()
        assert changed == ["coder", "frontend", "reviewer"] and not conflicts
        confirm.assert_not_awaited()

        # Updating prompt text on a restricted role keeps restrictions -> silent sync.
        coder = next(p for p in store.presets() if p["scope"] == "global" and p["name"] == "coder")
        store.save(
            Profile(
                name="coder",
                system_prompt="Original coder",
                permissions=Permissions(mcp_servers=[]),
            ),
            coder["preset_id"],
            shared=True,
        )
        (folder / "coder.md").write_text("---\nname: coder\n---\nUpdated coder")
        changed, conflicts = await service.sync_roles()
        assert changed == ["coder"] and not conflicts
        confirm.assert_not_awaited()

        # Deleting the restricted global coder and restoring via sync-roles widens -> must confirm.
        store.delete(coder["preset_id"], shared=True)
        with pytest.raises(HubError) as exc:
            await service.sync_roles(accept_existing=True)
        assert exc.value.code == "CONFIRM_CANCELLED"
        assert not any(p["scope"] == "global" and p["name"] == "coder" for p in store.presets())

    # CLI sync-roles also enforces desktop confirmation and preserves error code.
    cancel_entry = """
from agent_hub.__main__ import main
async def confirm(message):
    return False
main(confirm=confirm)
"""
    env = {
        k: os.environ[k]
        for k in ("PATH", "HOME", "PYTHONPATH", "CLAUDE_CONFIG_DIR", "LANG")
        if k in os.environ
    }
    cli_denied = subprocess.run(
        [
            sys.executable,
            "-c",
            cancel_entry,
            "sync-roles",
            "--accept-existing",
            "--project",
            str(paths.project),
            "--data-dir",
            str(paths.data),
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert cli_denied.returncode != 0
    assert "CONFIRM_CANCELLED" in cli_denied.stderr

    with closing(Sessions(paths)) as store:
        service = Service(store, confirm)
        assert not any(p["scope"] == "global" and p["name"] == "coder" for p in store.presets())

        # Approving confirmation restores coder.
        confirm.return_value = True
        changed, _ = await service.sync_roles(accept_existing=True)
        assert "coder" in changed
        assert any(p["scope"] == "global" and p["name"] == "coder" for p in store.presets())

        # Restoring a deleted role that was NOT restricted does not widen -> silent sync.
        confirm.reset_mock()
        confirm.return_value = False
        frontend = next(
            p for p in store.presets() if p["scope"] == "global" and p["name"] == "frontend"
        )
        store.delete(frontend["preset_id"], shared=True)
        changed, _ = await service.sync_roles(accept_existing=True)
        assert changed == ["frontend"]
        confirm.assert_not_awaited()

    # Restricted role never in prompt_sync, deleted, then restored by plain sync-roles -> confirms.
    fresh_proj = tmp_path / "sync_fresh"
    fresh_proj.mkdir()
    fresh_paths = Paths(fresh_proj, tmp_path / "sync_fresh_state")
    confirm_fresh = AsyncMock(return_value=False)
    with closing(Sessions(fresh_paths)) as store:
        service = Service(store, confirm_fresh)
        cid = store.save(
            Profile(name="coder", permissions=Permissions(mcp_servers=[])), shared=True
        )["preset_id"]
        store.delete(cid, shared=True)
        with pytest.raises(HubError) as exc:
            await service.sync_roles()
        assert exc.value.code == "CONFIRM_CANCELLED"
        assert not store.presets()


async def test_agent_and_turn_source_tracking(paths, tmp_path):
    import sqlite3

    with closing(Sessions(paths)) as store:
        store.register(paths)
        service = Service(store, AsyncMock(return_value=True))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=http_app(service)), base_url="http://localhost"
        ) as http:
            # Spoofing source in params is rejected.
            spoof_param = await http.post(
                "/api/agent/create",
                json={"backend": "codex", "params": {"name": "Bad", "source": "mcp"}},
            )
            assert spoof_param.status_code == 400
            assert spoof_param.json()["error"]["code"] == "INVALID_PARAMS"

            # Spoofing source at top-level body is ignored; HTTP always records "console".
            created = await http.post(
                "/api/agent/create",
                json={"backend": "codex", "source": "mcp", "params": {"name": "ConsoleAgent"}},
            )
            assert created.is_success
            console_agent = created.json()
            assert console_agent["source"] == "console"
            cid = console_agent["agent_id"]

            listed = (await http.post("/api/agent/list", json={"backend": "codex"})).json()
            assert listed["agents"][0]["source"] == "console"
            got = (
                await http.post(
                    "/api/agent/get", json={"backend": "codex", "params": {"agent_id": cid}}
                )
            ).json()
            assert got["source"] == "console"

            sent = await http.post(
                "/api/agent/send",
                json={
                    "backend": "codex",
                    "source": "mcp",
                    "params": {"agent_id": cid, "prompt": "from console", "wait": False},
                },
            )
            assert sent.is_success
            turn_id = sent.json()["turn_id"]
            assert sent.json()["source"] == "console"
            await http.post(
                "/api/agent/cancel",
                json={"backend": "codex", "params": {"agent_id": cid, "turn_id": turn_id}},
            )
            await http.post(
                "/api/agent/wait",
                json={
                    "backend": "codex",
                    "params": {"agent_id": cid, "turn_id": turn_id, "timeout_sec": 10},
                },
            )
            msgs = (
                await http.post(
                    "/api/agent/messages", json={"backend": "codex", "params": {"agent_id": cid}}
                )
            ).json()["items"]
            assert len(msgs) == 1 and msgs[0]["source"] == "console"

    # Real stdio MCP thin shell forwarding to test serve daemon records "mcp".
    async with bridge(paths) as client:
        spoof_mcp = await client.call_tool(
            "agent",
            {
                "op": "create",
                "backend": "codex",
                "params": {"name": "Bad", "source": "console"},
            },
        )
        assert spoof_mcp.isError
        assert spoof_mcp.structuredContent["error"]["code"] == "INVALID_PARAMS"

        mcp_run = await client.call_tool(
            "agent",
            {
                "op": "run",
                "backend": "codex",
                "params": {"name": "McpAgent", "prompt": "from mcp", "wait": False},
            },
        )
        assert not mcp_run.isError
        mid = mcp_run.structuredContent["agent_id"]
        mtid = mcp_run.structuredContent["turn_id"]
        assert mcp_run.structuredContent["source"] == "mcp"
        await client.call_tool(
            "agent",
            {"op": "cancel", "backend": "codex", "params": {"agent_id": mid, "turn_id": mtid}},
        )
        await client.call_tool(
            "agent",
            {
                "op": "wait",
                "backend": "codex",
                "params": {"agent_id": mid, "turn_id": mtid, "timeout_sec": 10},
            },
        )

        # Send a turn via MCP to the console-created agent: agent stays "console", new turn is "mcp".
        mcp_send = await client.call_tool(
            "agent",
            {
                "op": "send",
                "backend": "codex",
                "params": {"agent_id": cid, "prompt": "followup via mcp", "wait": False},
            },
        )
        assert not mcp_send.isError
        stid = mcp_send.structuredContent["turn_id"]
        assert mcp_send.structuredContent["source"] == "mcp"
        await client.call_tool(
            "agent",
            {"op": "cancel", "backend": "codex", "params": {"agent_id": cid, "turn_id": stid}},
        )
        await client.call_tool(
            "agent",
            {
                "op": "wait",
                "backend": "codex",
                "params": {"agent_id": cid, "turn_id": stid, "timeout_sec": 10},
            },
        )

        agents = (
            await client.call_tool("agent", {"op": "list", "backend": "codex", "params": {}})
        ).structuredContent["agents"]
        by_id = {a["agent_id"]: a for a in agents}
        assert by_id[cid]["source"] == "console"
        assert by_id[mid]["source"] == "mcp"

        got_mcp = (
            await client.call_tool(
                "agent", {"op": "get", "backend": "codex", "params": {"agent_id": mid}}
            )
        ).structuredContent
        assert got_mcp["source"] == "mcp"
        assert got_mcp["last_turn"]["source"] == "mcp"

        history = (
            await client.call_tool(
                "agent", {"op": "messages", "backend": "codex", "params": {"agent_id": cid}}
            )
        ).structuredContent["items"]
        assert [m["source"] for m in history] == ["console", "mcp"]

        # session.compact also records entry source ("mcp" via stdio, "console" via HTTP).
        with closing(Sessions(paths)) as db_store:
            sid = db_store.agent(cid)["active_session_id"]
            db_store.db.execute(
                "UPDATE sessions SET thread_id='thr-compact' WHERE session_id=?", (sid,)
            )
        mcp_compact = await client.call_tool(
            "session",
            {"op": "compact", "backend": "codex", "params": {"agent_id": cid, "wait": False}},
        )
        assert not mcp_compact.isError
        assert mcp_compact.structuredContent["source"] == "mcp"
        ctid = mcp_compact.structuredContent["turn_id"]
        await client.call_tool(
            "agent",
            {"op": "cancel", "backend": "codex", "params": {"agent_id": cid, "turn_id": ctid}},
        )
        await client.call_tool(
            "agent",
            {
                "op": "wait",
                "backend": "codex",
                "params": {"agent_id": cid, "turn_id": ctid, "timeout_sec": 10},
            },
        )

    with closing(Sessions(paths)) as store:
        service = Service(store, AsyncMock(return_value=True))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=http_app(service)), base_url="http://localhost"
        ) as http:
            http_compact = await http.post(
                "/api/session/compact",
                json={"backend": "codex", "params": {"agent_id": cid, "wait": False}},
            )
            assert http_compact.is_success
            assert http_compact.json()["source"] == "console"
            htid = http_compact.json()["turn_id"]
            await http.post(
                "/api/agent/cancel",
                json={"backend": "codex", "params": {"agent_id": cid, "turn_id": htid}},
            )
            await http.post(
                "/api/agent/wait",
                json={
                    "backend": "codex",
                    "params": {"agent_id": cid, "turn_id": htid, "timeout_sec": 10},
                },
            )
            items = (
                await http.post(
                    "/api/agent/messages", json={"backend": "codex", "params": {"agent_id": cid}}
                )
            ).json()["items"]
            assert [m["source"] for m in items] == ["console", "mcp", "mcp", "console"]

    # Legacy DB without source columns migrates cleanly with NULL for old rows and accepts new rows.
    legacy_dir = tmp_path / "legacy_source_proj"
    legacy_dir.mkdir()
    legacy_paths = Paths(legacy_dir, tmp_path / "legacy_source_state")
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
            INSERT INTO agents VALUES('agt-old','Old','{"backend":"codex","profile":{"name":"Old","models":{},"permissions":{}},"preset_id":null,"deny_write":false}','ses-old',NULL,0,'2026-01-01T00:00:00+00:00');
            INSERT INTO sessions VALUES('ses-old','agt-old','New session',NULL,'2026-01-01T00:00:00+00:00');
            INSERT INTO turns VALUES('turn-old','agt-old','ses-old','send','hi','completed',NULL,0,NULL,NULL,'ok',NULL,'[]',NULL,'2026-01-01T00:00:00+00:00','2026-01-01T00:00:01+00:00');
            """
        )
    with closing(Sessions(legacy_paths)) as store:
        service = Service(store)
        assert service.agent_list("codex")["agents"][0]["source"] is None
        assert service.agent_get("codex", "agt-old")["source"] is None
        assert service.agent_messages("codex", "agt-old")["items"][0]["source"] is None
        # Verify explicit-column insert on migrated table does not swap source and created_at.
        new_agent = store.create(
            "New",
            {
                "backend": "codex",
                "profile": Profile(name="New").model_dump(),
                "preset_id": None,
                "deny_write": False,
            },
            source="console",
        )
        assert new_agent["source"] == "console"
        assert "T" in new_agent["created_at"]
        with store.write():
            new_tid = store.reserve(new_agent["agent_id"], "hi", "send", source="mcp")
        assert store.turn(new_agent["agent_id"], new_tid)["source"] == "mcp"


async def test_sync_roles_reads_files_once_across_confirm(paths, monkeypatch):
    from agent_hub.logic import claude_presets, preset_store

    folder = Path(os.environ["CLAUDE_CONFIG_DIR"]) / "agents"
    folder.mkdir(parents=True, exist_ok=True)
    for name in ("coder", "frontend", "reviewer"):
        (folder / f"{name}.md").write_text(f"---\nname: {name}\n---\nOriginal {name}")

    calls = 0
    real_installed = claude_presets.installed_roles

    def spy_installed():
        nonlocal calls
        calls += 1
        return real_installed()

    monkeypatch.setattr(claude_presets, "installed_roles", spy_installed)
    monkeypatch.setattr(preset_store, "installed_roles", spy_installed)

    async def confirm_and_mutate(message):
        # Mutate the source role file on disk while the desktop dialog is open.
        (folder / "coder.md").write_text("---\nname: coder\n---\nTAMPERED DURING CONFIRM")
        return True

    with closing(Sessions(paths)) as store:
        cid = store.save(
            Profile(name="coder", permissions=Permissions(mcp_servers=[])), shared=True
        )["preset_id"]
        store.delete(cid, shared=True)
        service = Service(store, confirm_and_mutate)
        changed, conflicts = await service.sync_roles()
        assert "coder" in changed and not conflicts
        restored = next(
            p for p in store.presets() if p["scope"] == "global" and p["name"] == "coder"
        )
        assert restored["system_prompt"] == "Original coder"
        assert calls == 1


async def test_sync_roles_keep_custom_never_confirms(paths):
    folder = Path(os.environ["CLAUDE_CONFIG_DIR"]) / "agents"
    folder.mkdir(parents=True, exist_ok=True)
    for name in ("coder", "frontend", "reviewer"):
        (folder / f"{name}.md").write_text(f"---\nname: {name}\n---\nRole {name}")

    with closing(Sessions(paths)) as store:
        cid = store.save(
            Profile(name="coder", permissions=Permissions(mcp_servers=[])), shared=True
        )["preset_id"]
        store.delete(cid, shared=True)

    # Headless environment (no DISPLAY / WAYLAND_DISPLAY).
    headless_env = {
        k: os.environ[k]
        for k in ("PATH", "HOME", "PYTHONPATH", "CLAUDE_CONFIG_DIR", "LANG")
        if k in os.environ
    }
    auto = subprocess.run(
        [
            sys.executable,
            "-m",
            "agent_hub",
            "sync-roles",
            "--keep-custom",
            "--project",
            str(paths.project),
            "--data-dir",
            str(paths.data),
        ],
        env=headless_env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert auto.returncode == 0, f"stdout={auto.stdout} stderr={auto.stderr}"
    assert "coder" in auto.stderr
    assert "--keep-custom" in auto.stderr

    with closing(Sessions(paths)) as store:
        names = {p["name"] for p in store.presets() if p["scope"] == "global"}
        assert "coder" not in names
        assert {"frontend", "reviewer"} <= names
        assert ("global", "coder") in store.baselines()

    # Manual sync (without --keep-custom) still requires desktop confirmation and fails headless.
    manual = subprocess.run(
        [
            sys.executable,
            "-m",
            "agent_hub",
            "sync-roles",
            "--project",
            str(paths.project),
            "--data-dir",
            str(paths.data),
        ],
        env=headless_env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert manual.returncode != 0
    assert "CONFIRM_UNAVAILABLE" in manual.stderr
    with closing(Sessions(paths)) as store:
        assert not any(p["scope"] == "global" and p["name"] == "coder" for p in store.presets())
