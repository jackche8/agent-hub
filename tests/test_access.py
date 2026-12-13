"""Desktop consent at the real HTTP and MCP adapters. Never open a real dialog."""

import os
from contextlib import closing
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest

from agent_hub.biz.service import Service
from agent_hub.biz.transport import http_app, mcp_server
from agent_hub.logic.common import HubError
from agent_hub.logic.desktop import confirm_desktop
from agent_hub.logic.sessions import Sessions
from agent_hub.logic.tool_policy import Permissions, Profile, Settings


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
