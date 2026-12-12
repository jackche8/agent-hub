import httpx
from conftest import ask, bridge

from agent_hub.logic.common import Paths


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
