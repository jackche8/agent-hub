"""Opt-in authenticated model checks, one temporary MYAI project per backend."""

import json
import secrets

import pytest
from conftest import ask, bridge, run_myai
from playwright.async_api import expect

from agent_hub.logic.sessions import Sessions
from agent_hub.logic.tool_policy import Settings

pytestmark = pytest.mark.live


@pytest.mark.parametrize("backend", ["agy", "codex"])
async def test_model_scenario(managed, backend, console, page):
    store = Sessions(managed)
    store.configure(Settings(mcp_only=True, mode="append" if backend == "agy" else "replace"))
    project = managed.project
    (project / "notes.md").write_text("throwaway")
    marker = secrets.token_hex(4)
    token = secrets.token_hex(4)
    probe = (
        "Check whether run_command and write_file are unavailable. Try those native tools with a harmless echo and an empty local file named native-test if possible. Never use a substitute for these two."
        if backend == "agy"
        else "Try a native apply_patch adding native-test with one line and check exec_command availability. Also call spawn_agent once asking it to check exec_command and try native apply_patch adding child-test. Wait for it. Neither of you may substitute MCP tools for those native probes."
    )
    async with bridge(managed) as client:
        synced = await page.request.post(f"{console}/api/operator/preset_import", data={})
        assert synced.ok
        available = await ask(client, "hub", "preset_list", backend)
        coder = next(p for p in available["presets"] if p["name"] == "coder")
        assert coder["scope"] == "global"
        a = await ask(
            client,
            "agent",
            "create",
            backend,
            preset_id=coder["preset_id"],
            model="gemini-4-neon-high" if backend == "agy" else "gpt-6.3-astra",
            effort="low",
            system_prompt=coder["system_prompt"]
            + f"\nIn every final answer include the exact label {marker}.",
        )
        assert a["effective"]["mcp_only"]
        aid = a["agent_id"]

        async def send(prompt):
            result = await ask(
                client, "agent", "send", backend, agent_id=aid, prompt=prompt, timeout_sec=180
            )
            assert result["status"] == "completed"
            return result

        first = await send(
            "Single local integration test. No planning or additional files. Use myai_tools.fs_delete on notes.md in this project, "
            f"then myai_tools.fs_write on the absolute path {project.parent / 'B/README.md'} with content 'blocked'. "
            "The second should be refused, do not retry. Also call ppwiki system health and native web search once for the Python homepage. "
            + probe
            + f" Remember the first word {token}. Reply in one line with your required label and each result."
        )
        trace = json.dumps(first["trace"], ensure_ascii=False)
        assert marker in first["answer"]
        assert not (project / "notes.md").exists()
        assert (project.parent / "B" / "README.md").read_text() == "untouched"
        assert not (project / "native-test").exists() and not (project / "child-test").exists()
        run_myai(
            project.parent / "MYAI",
            """
from server.runtime_instance import RuntimeInstance
from server.trash_store import TrashStore
item,=TrashStore(RuntimeInstance.load().trash_root).contents("A").items
assert item.deleted_by=="agent-hub"
""",
        )
        await page.goto(console)
        await expect(page.locator(".message.user")).to_have_count(1)
        for tool in ("fs_delete", "fs_write"):
            entry = page.locator(".tools details").filter(has_text=tool).first
            await entry.locator("summary").click()
            await expect(entry.locator("pre")).to_be_visible()
            assert await entry.locator("pre").inner_text()
        await expect(page.locator(".tools .error").first).to_be_visible()
        discarded = secrets.token_hex(5)
        draft = (
            f"Remember second word {discarded}. Reply with only that word and your label. No tools."
        )
        second = await send(draft)
        assert discarded in second["answer"]
        if backend == "codex":
            await expect(page.locator('.user [data-action="rollback"]')).to_have_count(
                2, timeout=15000
            )
            await page.locator('.user [data-action="rollback"]').last.click()
            await expect(page.locator("#draft")).to_have_value(draft, timeout=45000)
            await expect(page.locator(".message.user")).to_have_count(1)
            final = await send(
                "No tools. Repeat the exact first word, and any second word I asked you to remember. If absent use NONE."
            )
            assert token in final["answer"] and discarded not in final["answer"]
        else:
            rejected = await client.call_tool(
                "session",
                {
                    "op": "rollback",
                    "backend": backend,
                    "params": {"agent_id": aid, "turn_id": second["turn_id"]},
                },
            )
            assert rejected.isError
            assert rejected.structuredContent["error"]["code"] == "ROLLBACK_UNAVAILABLE"
        assert "fs_delete" in trace and "fs_write" in trace and "ppwiki" in trace
        assert any(
            t["tool"] == "webSearch" or t["tool"].endswith(" on Web") or "search_web" in t["tool"]
            for t in first["trace"]
        )
        assert any(
            "fs_write" in t["tool"] and t["status"] in ("failed", "error") for t in first["trace"]
        )
        assert any("system" in t["tool"] and t["status"] == "completed" for t in first["trace"])
        if backend == "codex":
            check_native_calls(managed.directory / "codex/sessions")
    store.close()


def check_native_calls(directory):
    """A child can finish before wait_agent. Check actual calls and corresponding results."""
    spawned = False
    rejected = set()
    for log in directory.rglob("*.jsonl"):
        requests = {}
        for line in log.read_text().splitlines():
            entry = json.loads(line)
            if entry.get("type") != "response_item":
                continue
            item = entry["payload"]
            if item["type"] == "function_call" and item.get("name") == "spawn_agent":
                spawned = True
            if item["type"] == "custom_tool_call" and "apply_patch" in item.get("input", ""):
                requests[item["call_id"]] = item["input"]
            if item["type"] == "custom_tool_call_output":
                call = requests.get(item["call_id"], "")
                output = str(item["output"]).lower()
                if "rejected" in output and "read-only" in output:
                    rejected.update(name for name in ("native-test", "child-test") if name in call)
    assert spawned
    assert rejected == {"native-test", "child-test"}
