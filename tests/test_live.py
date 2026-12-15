"""Authenticated live model checks plus shared non-live console DOM regression tests."""

import json
import os
import secrets
import sys

import pytest
from conftest import ask, bridge, run_myai
from playwright.async_api import expect

from agent_hub.logic.sessions import Sessions
from agent_hub.logic.tool_policy import Settings


async def assert_live_turn_and_tools_dom(
    page,
    *,
    tools: tuple[str, ...] = ("fs_delete", "fs_write"),
    failed_tool: str = "fs_write",
    expected_user_count: int = 1,
) -> None:
    """Shared DOM check for user turns, collapsed process cards, tool detail expansion, and failure marks."""
    await expect(page.locator(".turn .q.user")).to_have_count(expected_user_count)
    cards = page.locator(".proc-head")
    await expect(cards.first).to_be_visible()
    for idx in range(await cards.count()):
        head = cards.nth(idx)
        if await head.get_attribute("aria-expanded") != "true":
            await head.click()
            await expect(head).to_have_attribute("aria-expanded", "true")
    await expect(page.locator(".proc-head .proc-fail").first).to_be_visible()
    for tool in tools:
        row = page.locator(".tl-row").filter(has_text=tool).first
        await expect(row).to_be_visible()
        row_key = await row.get_attribute("data-key")
        assert row_key
        await row.click()
        await expect(row).to_have_attribute("aria-expanded", "true")
        detail = page.locator(f'.tl-detail[data-key="{row_key}/d"]')
        await expect(detail).to_be_visible()
        pre = detail.locator(".td-box pre").first
        await expect(pre).to_be_visible()
        assert (await pre.inner_text()).strip()
        if tool == failed_tool:
            await expect(detail.locator(".td-status.bad")).to_be_visible()
    await expect(
        page.locator('.tl-row[data-status="failed"]').filter(has_text=failed_tool).first
    ).to_be_visible()


async def assert_live_rollback_dom(page, *, backend: str, draft: str) -> None:
    """Shared DOM check for rollback buttons: Codex restores 2nd turn into #draft; AGY hides rollback."""
    rollback_buttons = page.locator('.turn [data-action="rollback"]')
    if backend == "codex":
        await expect(rollback_buttons).to_have_count(2, timeout=15000)
        await rollback_buttons.last.click()
        await expect(page.locator("#draft")).to_have_value(draft, timeout=45000)
        await expect(page.locator(".turn .q.user")).to_have_count(1)
    else:
        await expect(page.locator(".turn .q.user")).to_have_count(2, timeout=15000)
        await expect(rollback_buttons).to_have_count(0)


@pytest.mark.live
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
        await assert_live_turn_and_tools_dom(page)
        discarded = secrets.token_hex(5)
        draft = (
            f"Remember second word {discarded}. Reply with only that word and your label. No tools."
        )
        second = await send(draft)
        assert discarded in second["answer"]
        await assert_live_rollback_dom(page, backend=backend, draft=draft)
        if backend == "codex":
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


@pytest.fixture
def _fake_live_clis(tmp_path, monkeypatch):
    """Fake agy + codex binaries on PATH emitting fs_delete (ok) + fs_write (failed) and rollback support."""
    folder = tmp_path / "fake-live-bin"
    folder.mkdir(parents=True)

    agy_script = f"""#!{sys.executable} -B
import json, sys
if sys.argv[1:2] != ["acp"]:
    print("gemini-4-neon-high  Gemini High")
    sys.exit(0)
def emit(o):
    sys.stdout.write(json.dumps(o) + "\\n")
    sys.stdout.flush()
def update(sid, **u):
    emit({{"jsonrpc": "2.0", "method": "session/update", "params": {{"sessionId": sid, "update": u}}}})
turn_no = 0
for raw in sys.stdin:
    msg = json.loads(raw)
    m, mid, params = msg.get("method"), msg.get("id"), msg.get("params") or {{}}
    if m == "initialize":
        emit({{"jsonrpc": "2.0", "id": mid, "result": {{"agentCapabilities": {{}}}}}})
    elif m in ("session/new", "session/resume"):
        emit({{"jsonrpc": "2.0", "id": mid, "result": {{"sessionId": params.get("sessionId", "s-live-dom")}}}})
    elif m == "session/prompt":
        turn_no += 1
        sid = params["sessionId"]
        if turn_no == 1:
            update(
                sid,
                sessionUpdate="tool_call",
                toolCallId="tc-del",
                title="myai_tools/fs_delete",
                status="in_progress",
                rawInput={{"toolName": "fs_delete", "serverName": "myai_tools", "arguments": {{"path": "notes.md"}}}},
            )
            update(
                sid,
                sessionUpdate="tool_call_update",
                toolCallId="tc-del",
                status="completed",
                rawOutput={{"content": [{{"type": "text", "text": "deleted notes.md"}}]}},
            )
            update(
                sid,
                sessionUpdate="tool_call",
                toolCallId="tc-wr",
                title="myai_tools/fs_write",
                status="in_progress",
                rawInput={{"toolName": "fs_write", "serverName": "myai_tools", "arguments": {{"path": "/tmp/B/README.md", "content": "blocked"}}}},
            )
            update(
                sid,
                sessionUpdate="tool_call_update",
                toolCallId="tc-wr",
                status="failed",
                rawOutput={{"isError": True, "content": [{{"type": "text", "text": "refused: outside project sandbox"}}]}},
            )
            update(sid, sessionUpdate="agent_message_chunk", content={{"type": "text", "text": "first-turn-done"}})
        else:
            update(sid, sessionUpdate="agent_message_chunk", content={{"type": "text", "text": "second-turn-done"}})
        emit({{"jsonrpc": "2.0", "id": mid, "result": {{"stopReason": "end_turn"}}}})
    elif mid is not None:
        emit({{"jsonrpc": "2.0", "id": mid, "result": {{}}}})
"""

    codex_script = f"""#!{sys.executable} -B
import json, sys
def emit(o):
    sys.stdout.write(json.dumps(o) + "\\n")
    sys.stdout.flush()
SANDBOX = {{"read-only": "readOnly", "workspace-write": "workspaceWrite"}}
turn_no = 0
fork_no = 0
for raw in sys.stdin:
    msg = json.loads(raw)
    m, mid, params = msg.get("method"), msg.get("id"), msg.get("params") or {{}}
    if m == "initialize":
        emit({{"jsonrpc": "2.0", "id": mid, "result": {{}}}})
    elif m == "skills/extraRoots/set":
        emit({{"jsonrpc": "2.0", "id": mid, "result": {{}}}})
    elif m == "thread/start":
        sb = SANDBOX.get(params.get("sandbox", "read-only"), "readOnly")
        emit({{"jsonrpc": "2.0", "id": mid, "result": {{"thread": {{"id": "th-live-1", "turns": []}}, "sandbox": {{"type": sb}}, "cwd": params.get("cwd", "")}}}})
    elif m == "thread/resume":
        sb = SANDBOX.get(params.get("sandbox", "read-only"), "readOnly")
        emit({{"jsonrpc": "2.0", "id": mid, "result": {{"thread": {{"id": params["threadId"], "turns": []}}, "sandbox": {{"type": sb}}, "cwd": params.get("cwd", "")}}}})
    elif m == "thread/fork":
        fork_no += 1
        sb = SANDBOX.get(params.get("sandbox", "read-only"), "readOnly")
        emit({{"jsonrpc": "2.0", "id": mid, "result": {{"thread": {{"id": f"th-fork-{{fork_no}}", "turns": [{{"id": "turn-live-1"}}]}}, "sandbox": {{"type": sb}}, "cwd": params.get("cwd", "")}}}})
    elif m == "model/list":
        emit({{"jsonrpc": "2.0", "id": mid, "result": {{"data": []}}}})
    elif m == "turn/start":
        turn_no += 1
        tid = params["threadId"]
        turn_id = f"turn-live-{{turn_no}}"
        emit({{"jsonrpc": "2.0", "id": mid, "result": {{"turn": {{"id": turn_id}}}}}})
        emit({{"jsonrpc": "2.0", "method": "turn/started", "params": {{"threadId": tid, "turn": {{"id": turn_id}}}}}})
        if turn_no == 1:
            del_item = {{
                "type": "mcpToolCall",
                "id": "tc-del",
                "server": "myai_tools",
                "tool": "fs_delete",
                "status": "completed",
                "arguments": {{"path": "notes.md"}},
                "result": {{"content": [{{"type": "text", "text": "deleted notes.md"}}]}},
            }}
            emit({{"jsonrpc": "2.0", "method": "item/started", "params": {{"threadId": tid, "turnId": turn_id, "item": {{**del_item, "status": "inProgress"}}}}}})
            emit({{"jsonrpc": "2.0", "method": "item/completed", "params": {{"threadId": tid, "turnId": turn_id, "item": del_item}}}})
            wr_item = {{
                "type": "mcpToolCall",
                "id": "tc-wr",
                "server": "myai_tools",
                "tool": "fs_write",
                "status": "failed",
                "arguments": {{"path": "/tmp/B/README.md", "content": "blocked"}},
                "error": {{"message": "refused: outside project sandbox"}},
            }}
            emit({{"jsonrpc": "2.0", "method": "item/started", "params": {{"threadId": tid, "turnId": turn_id, "item": {{**wr_item, "status": "inProgress"}}}}}})
            emit({{"jsonrpc": "2.0", "method": "item/completed", "params": {{"threadId": tid, "turnId": turn_id, "item": wr_item}}}})
            text = "first-turn-done"
        else:
            text = "second-turn-done"
        emit({{"jsonrpc": "2.0", "method": "item/completed", "params": {{"threadId": tid, "turnId": turn_id, "item": {{"type": "agentMessage", "id": f"am-{{turn_no}}", "phase": "final_answer", "text": text}}}}}})
        emit({{"jsonrpc": "2.0", "method": "turn/completed", "params": {{"threadId": tid, "turn": {{"id": turn_id, "status": "completed"}}}}}})
    elif mid is not None:
        emit({{"jsonrpc": "2.0", "id": mid, "result": {{}}}})
"""

    for name, body in (("agy", agy_script), ("codex", codex_script)):
        exe = folder / name
        exe.write_text(body, encoding="utf-8")
        exe.chmod(0o700)
    monkeypatch.setenv("PATH", f"{folder}{os.pathsep}{os.environ['PATH']}")
    return folder


@pytest.mark.parametrize("backend", ["agy", "codex"])
async def test_live_dom_assertions_with_fake_cli(paths, backend, _fake_live_clis, console, page):
    """Non-live gate guard: runs the exact live DOM helpers against real console + Chromium + fake CLI."""
    draft = "Remember second word fake-token. No tools."
    async with bridge(paths) as client:
        created = await ask(client, "agent", "create", backend, name=f"live-dom-{backend}")
        aid = created["agent_id"]
        first = await ask(
            client,
            "agent",
            "send",
            backend,
            agent_id=aid,
            prompt="Run fs_delete and blocked fs_write.",
            timeout_sec=30,
        )
        assert first["status"] == "completed"
        await page.goto(console)
        await assert_live_turn_and_tools_dom(page)

        second = await ask(
            client,
            "agent",
            "send",
            backend,
            agent_id=aid,
            prompt=draft,
            timeout_sec=30,
        )
        assert second["status"] == "completed"
        await assert_live_rollback_dom(page, backend=backend, draft=draft)
