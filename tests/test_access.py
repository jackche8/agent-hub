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

from agent_hub.biz.service import Service
from agent_hub.biz.transport import http_app, mcp_server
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
        service = Service(store, confirm)
        client = mcp_server(service)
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
    env = {
        k: os.environ[k]
        for k in ("PATH", "HOME", "PYTHONPATH", "CLAUDE_CONFIG_DIR", "LANG")
        if k in os.environ
    }
    spec = {
        "command": sys.executable,
        "args": [
            "-c",
            entry,
            "mcp",
            "--project",
            str(stdio_paths.project),
            "--data-dir",
            str(stdio_paths.data),
        ],
        "env": env,
    }
    async with connect(spec) as client:
        deleted = await client.call_tool(
            "hub", {"op": "preset_delete", "backend": "agy", "params": {"preset_id": wid}}
        )
        assert not deleted.isError

        recreate = await client.call_tool(
            "hub",
            {"op": "preset_create", "backend": "agy", "params": {"profile": {"name": "worker"}}},
        )
        assert recreate.isError
        assert recreate.structuredContent["error"]["code"] == "CONFIRM_CANCELLED"

        shadow = await client.call_tool(
            "hub",
            {"op": "preset_create", "backend": "agy", "params": {"profile": {"name": "coder"}}},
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
            {"op": "preset_create", "backend": "agy", "params": {"profile": {"name": "worker"}}},
        )
        assert not approved_recreate.isError
        approved_shadow = await client.call_tool(
            "hub",
            {"op": "preset_create", "backend": "agy", "params": {"profile": {"name": "coder"}}},
        )
        assert not approved_shadow.isError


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


def test_stdio_register_preserves_error_codes(paths):
    base_env = {k: os.environ[k] for k in ("PATH", "HOME", "PYTHONPATH", "LANG") if k in os.environ}
    common_args = ["mcp", "--project", str(paths.project), "--data-dir", str(paths.data)]

    unavailable = subprocess.run(
        [sys.executable, "-m", "agent_hub", *common_args],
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
        [sys.executable, "-c", timeout_entry, *common_args],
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
        [sys.executable, "-c", cancel_entry, *common_args],
        env=base_env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert cancelled.returncode != 0
    assert cancelled.stdout == ""
    assert "CONFIRM_CANCELLED" in cancelled.stderr
