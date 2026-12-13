import asyncio
import base64
import json
import os
import re
import time
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from conftest import ask, bridge
from playwright.async_api import expect

from agent_hub.logic.sessions import Sessions


async def shot(page, name):
    if folder := os.getenv("HUB_SCREEN_TEST"):
        await page.screenshot(path=Path(folder) / (name + ".png"))


def node(page, name):
    label = page.locator(".project-row .name").filter(has_text=re.compile(f"^{re.escape(name)}$"))
    return page.locator("#tree .project-node").filter(has=label)


OPACITY = "el => getComputedStyle(el).opacity"


async def test_drawers_and_mobile(page, managed, console):
    folder = Path(os.environ["CLAUDE_CONFIG_DIR"]) / "agents"
    folder.mkdir(parents=True)
    (folder / "coder.md").write_text("---\nname: coder\ndescription: Test\n---\nSay hello")
    await page.goto(console)
    await expect(page.locator("#empty")).to_be_visible()
    await shot(page, "start")
    await page.locator('.rail-head [data-action="settings"]').click()
    await page.locator("#only").check()
    await page.locator("#native summary").first.click()
    await expect(page.locator('[data-key="run_command"]')).to_be_disabled(timeout=23000)
    await shot(page, "permission")
    await page.locator("#servers button").first.click()
    await page.locator('.tools-area [data-key="fs_delete"]').uncheck()
    await page.locator("#actions .primary").click()
    await expect(page.locator("#drawer")).not_to_be_visible()
    await page.locator('.rail-head [data-action="presets"]').click()
    await page.locator('[data-action="import"]').click()
    await expect(page.locator(".preset h3")).to_contain_text("coder")
    await page.locator('#panel [data-action="edit"]').first.click()
    await page.fill("#name", "Researcher")
    await page.fill("#prompt", "Custom instructions")
    await page.locator("#actions .primary").click()
    row = page.locator(".preset").filter(has_text="Researcher")
    await row.locator('[data-action="edit"]').click()
    await page.fill("#description", "Updated")
    await page.locator("#actions .primary").click()
    await expect(row).to_contain_text("Updated")
    page.once("dialog", lambda d: d.accept())
    await row.locator('[data-action="remove"]').click()
    await expect(row).to_have_count(0)
    for i, backend in enumerate(("agy", "codex")):
        if i:
            await page.locator('.rail-head [data-action="presets"]').click()
        await page.locator('.preset [data-action="create"]').click()
        await page.locator(f'#backend [value="{backend}"]').check()
        await expect(page.locator("#prompt")).to_have_value("Say hello")
        await page.locator("#servers button").first.click()
        await expect(page.locator('[data-key="fs_delete"]')).to_be_disabled(timeout=23000)
        await page.fill("#name", backend + " coder")
        await page.locator("#actions .primary").click()
        await expect(page.locator("#chatbar")).to_contain_text(backend + " coder")
    await expect(page.locator(".agent")).to_have_count(2)
    await expect(page.locator(".agent .src.console")).to_have_text(["控制台"] * 2)
    await shot(page, "conversation")
    await page.set_viewport_size({"width": 375, "height": 740})
    menu = page.locator("#menu")
    await expect(menu).to_have_attribute("aria-expanded", "false")
    await menu.click()
    await expect(menu).to_have_attribute("aria-expanded", "true")
    assert await page.evaluate("!!document.activeElement.closest('#rail')")
    assert await page.locator("main").evaluate("el => el.inert")
    # Esc closes the quota panel first and keeps the rail open.
    await page.locator("#usage").click()
    await expect(page.locator("#quotaPop")).to_be_visible()
    await page.keyboard.press("Escape")
    await expect(page.locator("#quotaPop")).to_be_hidden()
    await expect(page.locator("#rail")).to_be_visible()
    await page.keyboard.press("Escape")
    await expect(page.locator("#rail")).to_be_hidden()
    await expect(menu).to_have_attribute("aria-expanded", "false")
    assert await page.evaluate("document.activeElement.id") == "menu"
    assert not await page.locator("main").evaluate("el => el.inert")
    await menu.click()
    await expect(page.locator(".agent").first).to_be_visible()
    await page.locator(".agent").first.click()
    await expect(page.locator("#draft")).to_be_visible()
    assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    await shot(page, "phone")


async def test_create_from_project_plus(page, managed, console):
    folder = Path(os.environ["CLAUDE_CONFIG_DIR"]) / "agents"
    folder.mkdir(parents=True)
    (folder / "coder.md").write_text("---\nname: coder\n---\nUse the recycle bin.")
    await page.goto(console)
    await expect(page.locator("#folderName")).to_have_text("A")
    other = managed.project.parent / "B"
    await page.locator("#rail").drop({"data": {"text/uri-list": other.as_uri()}})
    await expect(page.locator("#folderName")).to_have_text("B")
    await expect(page.locator("#tree .project-node")).to_have_count(2)
    await expect(page.locator("#tree .create-child")).to_have_count(2)
    await expect(page.locator("#tree")).not_to_contain_text("新建子代理")
    await page.get_by_role("button", name="在 A 新建子代理").click()
    await expect(page.locator("#heading")).to_have_text("新建子代理 · A")
    await expect(page.locator("#backend input")).to_have_count(2)
    await page.get_by_role("button", name="导入 Claude Code").click()
    await page.select_option("#preset", label="编码员 · coder（全局）")
    await expect(page.locator("#prompt")).to_have_value("Use the recycle bin.")
    await expect(page.locator("#name")).to_have_value("编码员")
    await page.locator('#backend [value="codex"]').check()
    await expect(page.locator("#prompt")).to_have_value("Use the recycle bin.")
    server = page.locator('[data-server="myai_tools"]')
    await expect(server).to_contain_text("MYAI 编辑工具")
    await server.get_by_role("button", name="选择工具").click()
    await expect(server).to_contain_text("精确编辑", timeout=23000)
    await expect(server).to_contain_text("移入回收站")
    await expect(server.locator('[data-key="file_edit"]')).to_be_checked()
    await server.locator('[data-key="fs_write"]').uncheck()
    await shot(page, "create")
    await page.set_viewport_size({"width": 375, "height": 740})
    assert await page.locator("#panel").evaluate("el => el.scrollWidth <= el.clientWidth")
    await shot(page, "create-mobile")
    await page.locator("#actions .primary").click()
    await expect(page.locator("#chatbar")).to_contain_text("编码员")
    await page.locator("#menu").click()
    await expect(page.locator("#agents .agent")).to_have_count(1)
    await expect(page.locator("#agents .agent")).to_contain_text("编码员")
    await expect(page.locator("#agents [data-action=create]")).to_have_count(0)
    async with bridge(managed) as client:
        (a,) = (await ask(client, "agent", "list", "codex"))["agents"]
        info = await ask(client, "agent", "get", "codex", agent_id=a["agent_id"])
        assert info["profile"]["system_prompt"] == "Use the recycle bin."
        tools = info["effective"]["mcp_tools"]["myai_tools"]
        assert "file_edit" in tools and "fs_write" not in tools
    await page.reload()
    await expect(page.locator("#chatbar")).to_contain_text("编码员")
    await expect(page.locator("#drawer")).not_to_be_visible()


async def test_global_role_console(page, managed, console):
    folder = Path(os.environ["CLAUDE_CONFIG_DIR"]) / "agents"
    folder.mkdir(parents=True)
    for name in ("coder", "frontend", "reviewer"):
        (folder / f"{name}.md").write_text(f"---\nname: {name}\n---\nOriginal {name}")
    await page.goto(console)
    await page.locator('.rail-head [data-action="presets"]').click()
    await page.locator('[data-action="import"]').click()
    await expect(page.locator(".preset .tag")).to_have_text(["全局"] * 3)
    frontend = page.locator(".preset").filter(has_text="前端")
    await frontend.locator('[data-action="edit"]').click()
    await expect(page.locator("#name")).not_to_be_editable()
    await expect(page.locator("#panel")).to_contain_text("已建 Agent 保持不变")
    await page.fill("#prompt", "先给可预览模板，等用户选中再实施。")
    await page.get_by_role("button", name="保存全局预设").click()
    await expect(frontend).to_be_visible()
    assert (folder / "frontend.md").read_text().endswith("Original frontend")
    page.once("dialog", lambda d: d.dismiss())
    await page.locator('[data-action="import"]').click()
    await (
        page.locator(".preset").filter(has_text="审查员").locator('[data-action="create"]').click()
    )
    await expect(page.locator('[data-key="run_command"]')).to_be_checked()
    await expect(page.locator('[data-key="edit_file"]')).to_be_disabled()
    await page.locator('#backend [value="codex"]').check()
    await expect(page.locator('[data-key="shell"]')).to_be_checked()
    await expect(page.locator('[data-key="apply_patch"]')).to_be_disabled()
    server = page.locator('[data-server="myai_tools"]')
    await server.get_by_role("button", name="选择工具").click()
    await expect(server.locator('[data-key="terminal_exec"]')).to_be_checked(timeout=23000)
    for key in ["file_edit", "fs_write", "fs_mkdir", "fs_delete"]:
        await expect(server.locator(f'[data-key="{key}"]')).to_be_disabled()
    await page.keyboard.press("Escape")
    other = managed.project.parent / "B"
    await page.locator("#rail").drop({"data": {"text/uri-list": other.as_uri()}})
    await page.get_by_role("button", name="在 B 新建子代理").click()
    await page.select_option("#preset", label="前端 · frontend（全局）")
    await expect(page.locator("#prompt")).to_have_value("先给可预览模板，等用户选中再实施。")
    await expect(page.locator("#servers [data-server=myai_tools]")).to_have_count(0)
    await page.select_option("#preset", label="审查员 · reviewer（全局）")
    await expect(page.locator("#note")).to_contain_text("终端可用于测试")


async def test_rollback_in_console(page, paths, console):
    original = "  review the current folder  "
    async with bridge(paths) as client:
        for backend in ("agy", "codex"):
            job = await ask(client, "agent", "run", backend, prompt=original, wait=False)
            args = {"agent_id": job["agent_id"], "turn_id": job["turn_id"]}
            await ask(client, "agent", "cancel", backend, **args)
            await ask(client, "agent", "wait", backend, **args)
    await page.goto(console)
    await expect(page.locator(".agent .src.mcp")).to_have_count(2)
    for i in range(2):
        await page.locator(".agent").nth(i).click()
        await expect(page.locator(".user")).to_have_count(1)
        await expect(page.locator(".sender.mcp")).to_have_text("MCP 调用")
        await expect(page.locator(".q.user.mcp")).to_have_count(1)
        if not i:
            await page.locator('.rail-head [data-action="settings"]').click()
            await page.locator("#only").check()
            await page.locator("#actions .primary").click()
            await page.locator('[data-action="rollback"]').click()
            await expect(page.locator("#toast")).to_contain_text("无法回退")
            await expect(page.locator(".user")).to_have_count(1)
            await page.locator('.rail-head [data-action="settings"]').click()
            await page.locator("#only").uncheck()
            await page.locator("#actions .primary").click()
        await page.locator('[data-action="rollback"]').click()
        await expect(page.locator("#draft")).to_have_value(original)
        await expect(page.locator(".user")).to_have_count(0)
    await page.locator('.rail-head [data-action="settings"]').click()
    await page.locator("#only").check()
    await expect(page.locator("#warning")).to_be_visible()
    await page.locator("#actions .primary").click()
    await page.locator("#send").click()
    await expect(page.locator("#toast")).to_contain_text("myai_tools")
    await expect(page.locator("#draft")).to_have_value(original)
    # A message typed here is labelled as console input, and the running agent breathes.
    await page.locator('.rail-head [data-action="settings"]').click()
    await page.locator("#only").uncheck()
    await page.locator("#actions .primary").click()
    await page.locator(".agent").filter(has=page.locator(".logo.codex")).click()
    await page.fill("#draft", "console question")
    await page.locator("#send").click()
    await expect(page.locator(".sender.console")).to_have_text("你（控制台）")
    await expect(page.locator(".q.user.console")).to_have_text("console question")
    running = page.locator("#agents .dot.running")
    await expect(running).to_have_count(1)
    assert await running.evaluate("el => getComputedStyle(el).animationName") == "breathe"
    await page.locator('#send[data-action="stop"]').click()
    await expect(running).to_have_count(0, timeout=30000)


@pytest.mark.real_usage
async def test_usage_refresh(page, console):
    await page.clock.install()
    urls = []
    page.on(
        "request", lambda req: urls.append(req.url) if req.url.endswith("/api/hub/usage") else None
    )
    await page.goto(console)
    codex = page.locator("#usage .qs-item").filter(has_text="Codex")
    await expect(codex).to_contain_text("失败", timeout=42000)
    assert len(urls) == 2
    # The clean Codex home is signed out. No previous numbers may remain on failure.
    await expect(codex).not_to_contain_text("%")
    await page.locator("#usage").click()
    await expect(page.locator("#usage")).to_have_attribute("aria-expanded", "true")
    details = page.locator("#quotaBody")
    await expect(details.locator('[data-backend="codex"]')).to_contain_text("更新失败")
    await expect(details.locator('[data-backend="codex"]')).not_to_contain_text("%")
    await expect(details).not_to_contain_text("更新中", timeout=42000)
    await page.locator('#quotaPop .qp-head [data-action="refresh"]').click()
    await expect(details).not_to_contain_text("更新中", timeout=42000)
    assert len(urls) == 4
    await page.keyboard.press("Escape")
    await expect(page.locator("#quotaPop")).to_be_hidden()
    await expect(page.locator("#usage")).to_have_attribute("aria-expanded", "false")
    async with page.expect_request("**/api/hub/usage"):
        await page.clock.fast_forward(30 * 60 * 1000)
    await page.wait_for_timeout(150)
    assert len(urls) == 6


async def test_project_navigation(page, managed, console):
    import httpx

    async with bridge(managed) as client:
        agent = await ask(client, "agent", "create", "agy", name="A only")
        await ask(client, "agent", "create", "codex", name="A Codex")
    await page.goto(console)
    await expect(page.locator("#folderName")).to_have_text("A")
    await expect(page.locator("#agents .agent")).to_have_count(2)
    await expect(page.locator("#agents .src.mcp")).to_have_count(2)
    # The newest agent opens first.
    await expect(page.locator("#chatbar")).to_contain_text("A Codex")
    await page.fill("#draft", "A private draft")
    await shot(page, "tree")
    await expect(page.locator("#tree .project-row")).to_have_count(1)
    # Switching projects never reloads the page.
    await page.evaluate("window.stay = true")
    path = managed.project.parent / "B"
    await page.locator("#rail").drop({"data": {"text/uri-list": path.as_uri()}})

    await expect(page.locator("#folderName")).to_have_text("B")
    await expect(page.locator("#empty")).to_be_visible()
    await expect(page.locator("#agents .agent")).to_have_count(0)
    key = page.url.split("?project=")[-1]
    async with httpx.AsyncClient(base_url=console, trust_env=False) as http:
        result = await http.post(
            "/api/agent/get",
            headers={"X-Agent-Project": key},
            json={"backend": "agy", "params": {"agent_id": agent["agent_id"]}},
        )
        assert result.json()["error"]["code"] == "AGENT_NOT_FOUND"
        denied = await http.post(
            "/api/agent/list", headers={"X-Agent-Project": "other"}, json={"backend": "agy"}
        )
        assert denied.json()["error"]["code"] == "PROJECT_SCOPE"
        catalog = await http.post(
            "/api/mcp/catalog", headers={"X-Agent-Project": key}, json={"backend": "agy"}
        )
        assert not catalog.json()["servers"]
    await page.fill("#filter", str(path))
    await expect(page.locator("#tree .project-row .name")).to_have_text(["B"])
    await page.get_by_role("button", name="在 B 新建子代理").click()
    await expect(page.locator("#warning")).to_contain_text("当前项目未接入 myai_tools")
    await page.locator('#backend [value="codex"]').check()
    await page.fill("#name", "B only")
    await page.locator("#actions .primary").click()
    await expect(page.locator("#draft")).to_have_value("")
    await expect(page.locator("#filter")).to_have_value("")
    await page.locator("#tree .agent").filter(has_text="A Codex").click()
    await expect(page.locator("#folderName")).to_have_text("A")
    await expect(page.locator("#draft")).to_have_value("A private draft")
    await expect(page.locator("#agents")).not_to_contain_text("B only")
    await page.go_back()
    await expect(page.locator("#folderName")).to_have_text("B")
    await expect(page.locator("#chatbar")).to_contain_text("B only")
    await page.go_forward()
    await expect(page.locator("#folderName")).to_have_text("A")
    await expect(page.locator("#draft")).to_have_value("A private draft")
    assert await page.evaluate("window.stay === true")
    await shot(page, "tree-added")
    await page.locator(".rail-head [data-action=addProject]").click()
    await page.fill("#projectPath", str(path / "README.md"))
    await page.locator("#actions .primary").click()
    await expect(page.locator("#problem")).to_contain_text("目录")
    await page.fill("#projectPath", str(path))
    await page.locator("#actions .primary").click()
    await expect(page.locator("#folderName")).to_have_text("B")
    await expect(page.locator("#agents")).to_contain_text("B only")
    await expect(page.locator("#projectCount")).to_have_text("2")
    assert await page.evaluate("window.stay === true")
    assert (path / "README.md").read_text() == "untouched"


async def test_project_tree(page, paths, console):
    # Keep the quota strip deterministic while the project list scrolls.
    await page.route(
        "**/api/hub/usage",
        lambda route: route.fulfill(json={"status": "error", "error": {"message": "offline"}}),
    )
    names = [f"Project {i:02}" for i in range(18)]
    keys = {}
    for name in names:
        folder = paths.project.parent / name
        folder.mkdir()
        result = await page.request.post(
            console + "/api/operator/project_add", data={"path": str(folder)}
        )
        assert result.ok
        keys[name] = (await result.json())["key"]
    for name, agent in (("Project 16", "First agent"), ("Project 03", "Hidden helper")):
        created = await page.request.post(
            console + "/api/agent/create",
            headers={"X-Agent-Project": keys[name]},
            data={"backend": "agy", "params": {"name": agent}},
        )
        assert created.ok
    broken = {keys["Project 05"]}
    watched, counted, flight = set(), [], {"now": 0, "max": 0}

    async def agents(route):
        key = route.request.headers.get("x-agent-project")
        if key in broken:
            await route.fulfill(json={"status": "error", "error": {"message": "列表暂不可用"}})
            return
        if key not in watched:
            await route.continue_()
            return
        counted.append((key, json.loads(route.request.post_data)["backend"]))
        flight["now"] += 1
        flight["max"] = max(flight["max"], flight["now"])
        try:
            await asyncio.sleep(0.05)
            await route.fulfill(response=await route.fetch())
        finally:
            flight["now"] -= 1

    await page.route("**/api/agent/list", agents)
    await page.goto(console)
    await expect(page.locator("#empty")).to_be_visible()
    names_shown = page.locator("#tree .project-row .name")
    order = [*reversed(names), "A"]
    await expect(names_shown).to_have_text(order)
    await page.evaluate("window.stay = true")

    # Branches load on first expansion. Choosing an agent switches project in place.
    first = node(page, "Project 16")
    row = first.locator(".project-row")
    before = await row.bounding_box()
    await row.click()
    await expect(row).to_have_attribute("aria-expanded", "true")
    await first.get_by_role("button", name="First agent").click()
    await expect(page.locator("#folderName")).to_have_text("Project 16")
    await expect(page.locator("#chatbar")).to_contain_text("First agent")
    assert keys["Project 16"] in page.url
    await expect(names_shown).to_have_text(order)
    after = await row.bounding_box()
    assert (after["x"], after["y"]) == (before["x"], before["y"])
    await row.click()
    await expect(first.locator(".agent")).to_have_count(0)
    # Polling keeps a current project the user collapsed closed.
    async with page.expect_response(lambda r: r.url.endswith("/api/agent/messages")):
        pass
    await page.evaluate("fetch('/app.css').then((r) => r.ok)")
    await expect(row).to_have_attribute("aria-expanded", "false")
    await row.click()
    await expect(first.locator(".agent.active")).to_have_count(1)

    empty = node(page, "Project 15")
    await empty.locator(".project-row").click()
    await expect(empty.locator(".branch-state")).to_contain_text("还没有 Agent")
    await empty.locator(".branch-state").get_by_role("button", name="新建").click()
    await expect(page.locator("#heading")).to_have_text("新建子代理 · Project 15")
    await expect(page.locator("#folderName")).to_have_text("Project 15")
    await page.keyboard.press("Escape")
    await expect(page.locator("#empty")).to_be_visible()
    # A loaded branch of another project refreshes when it is expanded again.
    await row.click()
    created = await page.request.post(
        console + "/api/agent/create",
        headers={"X-Agent-Project": keys["Project 16"]},
        data={"backend": "agy", "params": {"name": "Second agent"}},
    )
    assert created.ok
    await row.click()
    await expect(first.locator(".agent .name")).to_have_text(["Second agent", "First agent"])

    failed = node(page, "Project 05")
    await failed.locator(".project-row").click()
    await expect(failed.locator(".branch-state.error")).to_contain_text("列表暂不可用")
    broken.clear()
    await failed.get_by_role("button", name="重试").click()
    await expect(failed.locator(".branch-state")).to_contain_text("还没有 Agent")

    # Search also covers projects that were never expanded: one request per project and
    # backend, at most four at a time.
    unloaded = [n for n in names if n not in ("Project 16", "Project 15", "Project 05")]
    watched.update(keys[n] for n in unloaded)
    await page.fill("#filter", "helper")
    await expect(page.locator("#tree .project-node")).to_have_count(1)
    await expect(node(page, "Project 03").locator(".agent")).to_contain_text("Hidden helper")
    assert sorted(counted) == sorted((keys[n], b) for n in unloaded for b in ("agy", "codex"))
    assert flight["max"] == 4
    await page.fill("#filter", "missing-project")
    await expect(page.get_by_text("没有符合的项目或 Agent")).to_be_visible()
    await page.fill("#filter", "")
    await page.locator('#sources [data-source="mcp"]').click()
    await expect(page.locator("#noMatches")).to_be_visible()
    await page.locator('#sources [data-source="console"]').click()
    await expect(page.locator("#tree .agent .name")).to_have_text(
        ["Second agent", "First agent", "Hidden helper"]
    )
    await page.locator('#sources [data-source="all"]').click()
    await expect(page.locator("#noMatches")).to_be_hidden()

    # Running agents breathe. With reduced motion the light still breathes, by opacity only,
    # while every other animation stops.
    probe_html = '<i id="probe" class="dot running"></i><i id="spinner" class="spin"></i>'
    await page.evaluate("html => document.body.insertAdjacentHTML('beforeend', html)", probe_html)
    probe = page.locator("#probe")
    assert await probe.evaluate("el => getComputedStyle(el).animationName") == "breathe"
    await page.emulate_media(reduced_motion="reduce")
    assert await probe.evaluate("el => getComputedStyle(el).animationName") == "calm"
    assert await probe.evaluate("el => getComputedStyle(el).boxShadow") != "none"
    spinner = page.locator("#spinner")
    assert await spinner.evaluate("el => getComputedStyle(el).animationName") == "none"
    await page.emulate_media(reduced_motion="no-preference")

    await page.set_viewport_size({"width": 375, "height": 740})
    await expect(page.locator("#rail")).to_be_hidden()
    await page.locator("#menu").click()
    hidden = node(page, "Project 03")
    await hidden.locator(".project-row").click()
    await hidden.get_by_role("button", name="Hidden helper").click()
    await expect(page.locator("#folderName")).to_have_text("Project 03")
    await expect(page.locator("#rail")).to_be_hidden()
    assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    assert await page.evaluate("window.stay === true")


async def api_for(page, console):
    async def api(path, backend="codex", project=None, **params):
        headers = {"X-Agent-Project": project} if project else {}
        result = await page.request.post(
            console + "/api/" + path, headers=headers, data={"backend": backend, "params": params}
        )
        body = await result.json()
        assert result.ok and body.get("status") != "error", body
        return body

    return api


async def test_lost_agent(page, paths, console):
    api = await api_for(page, console)
    await api("agent/create", name="Keeper")
    gone = await api("agent/create", name="Short lived")
    await page.goto(console)
    await expect(page.locator("#chatbar")).to_contain_text("Short lived")
    await expect(page.locator("main")).to_have_attribute("aria-busy", "false")
    await api("agent/delete", agent_id=gone["agent_id"])
    banner = page.locator("#banner")
    await expect(banner).to_contain_text("「Short lived」已关闭或删除", timeout=10000)
    await expect(page.locator("#chatbar")).to_contain_text("已不可用")
    await expect(page.locator("#tree .agent")).to_have_count(1)
    await expect(page.locator("#send")).to_be_disabled()
    # Later polls keep the notice and never pick another agent.
    async with page.expect_request("**/api/agent/list"):
        pass
    await expect(page.locator(".agent.active")).to_have_count(0)
    await expect(banner).to_contain_text("已关闭或删除")
    await shot(page, "lost")
    await page.locator(".agent").filter(has_text="Keeper").click()
    await expect(banner).to_be_empty()
    await expect(page.locator("#send")).to_be_enabled()


async def test_agent_conflict(page, paths, console):
    api = await api_for(page, console)
    # A workspace server the agent excludes makes AGY unsafe to run.
    await api("agent/create", "agy", name="Agy worker", permissions={"mcp_servers": []})
    workspace = paths.project / ".agents/mcp_config.json"
    workspace.parent.mkdir(exist_ok=True)
    workspace.write_text(json.dumps({"mcpServers": {"stray": {"command": "unused"}}}))
    await page.goto(console)
    banner = page.locator("#banner")
    await expect(banner).to_contain_text("配置冲突，暂时无法运行")
    await expect(banner).to_contain_text("stray")
    await expect(page.locator(".agent .conflict")).to_have_count(1)
    await banner.get_by_role("button", name="查看详情").click()
    await expect(page.locator(".conflict-box")).to_contain_text("stray")
    await expect(page.locator("#panel")).to_contain_text("冲突解决前不会启动")
    await expect(page.locator("#panel")).not_to_contain_text("已加载 MCP")


async def test_add_button_visibility(page, paths, console):
    folder = paths.project.parent / "B"
    folder.mkdir()
    result = await page.request.post(
        console + "/api/operator/project_add", data={"path": str(folder)}
    )
    assert result.ok
    await page.goto(console)
    await expect(page.locator("#folderName")).to_have_text("A")
    # The add button shows for the current project, on hover and on keyboard focus.
    await page.mouse.move(900, 400)
    assert await node(page, "A").locator(".create-child").evaluate(OPACITY) == "1"
    other = node(page, "B")
    plus = other.locator(".create-child")
    assert await plus.evaluate(OPACITY) == "0"
    await other.locator(".project-row").hover()
    assert await plus.evaluate(OPACITY) == "1"
    await page.mouse.move(900, 400)
    assert await plus.evaluate(OPACITY) == "0"
    await other.locator(".project-row").focus()
    await page.keyboard.press("Tab")
    assert await plus.evaluate("el => el === document.activeElement")
    assert await plus.evaluate(OPACITY) == "1"
    # Phones have no hover, so every project shows it.
    await page.set_viewport_size({"width": 375, "height": 740})
    await page.locator("#menu").click()
    assert await plus.evaluate(OPACITY) == "1"


async def test_usage_weekly_flag(page, console):
    def bucket(name, five, week):
        windows = [(300, five), (10080, week)]
        return {
            "name": name,
            "windows": [
                {"duration_minutes": m, "remaining_pct": v, "resets_at": None} for m, v in windows
            ],
        }

    data = {
        "agy": [bucket("Gemini", 99, 50), bucket("Claude", 100, 100), bucket("Other", 100, 90)],
        "codex": [bucket("codex", 65, 65)],
    }

    async def usage(route):
        backend = json.loads(route.request.post_data)["backend"]
        payload = {"status": "ok", "updated_at": int(time.time()), "buckets": data[backend]}
        await route.fulfill(json=payload)

    await page.route("**/api/hub/usage", usage)
    await page.set_viewport_size({"width": 1280, "height": 320})
    await page.goto(console)
    agy = page.locator("#usage .qs-item").filter(has_text="AGY")
    codex = page.locator("#usage .qs-item").filter(has_text="Codex")
    await expect(agy).to_contain_text("99%")
    # A weekly remaining below the 5-hour remaining is flagged; an equal one is not.
    await expect(agy.locator(".wk")).to_have_text("周 50%")
    await expect(codex).to_contain_text("65%")
    await expect(codex.locator(".wk")).to_have_count(0)
    label = await page.locator("#usage").get_attribute("aria-label")
    assert "AGY 5 小时剩余 99%，每周剩余 50%，低于 5 小时剩余" in label
    assert "Codex 5 小时剩余 65%。" in label
    # In a short window the panel fits in the space above the strip.
    await page.locator("#usage").click()
    await expect(page.locator("#quotaPop")).to_be_visible()
    panel = await page.locator("#quotaPop").bounding_box()
    strip = await page.locator("#usage").bounding_box()
    assert panel["y"] >= 0
    assert panel["y"] + panel["height"] <= strip["y"]


class Race:
    """Projects A and P, requests that can be held or failed, and polls on a fake clock."""

    async def start(self, page, paths, console):
        self.page = page
        self.api = await api_for(page, console)
        folder = paths.project.parent / "P"
        folder.mkdir()
        added = await page.request.post(
            console + "/api/operator/project_add", data={"path": str(folder)}
        )
        self.other = (await added.json())["key"]
        self.ids = {}
        for name, project in (("A1", None), ("Gone", None), ("A2", None), ("Pa", self.other)):
            self.ids[name] = (await self.api("agent/create", project=project, name=name))[
                "agent_id"
            ]
        self.ids["Pb"] = (await self.api("agent/create", project=self.other, name="Pb"))["agent_id"]
        self.held, self.reached, self.failing, self.lists = {}, {}, set(), []
        await page.route("**/api/session/list", self.gate)
        await page.route("**/api/agent/get", self.gate)
        await page.route("**/api/agent/list", self.listing)
        page.on(
            "request",
            lambda r: self.lists.append(r) if r.url.endswith("/api/agent/list") else None,
        )
        await page.clock.install()
        await page.goto(console)
        self.chatbar, self.banner = page.locator("#chatbar"), page.locator("#banner")
        self.main, self.home, self.away = page.locator("main"), node(page, "A"), node(page, "P")
        await expect(self.chatbar).to_contain_text("A2")
        await expect(self.main).to_have_attribute("aria-busy", "false")
        await self.away.locator(".project-row").click()
        await expect(self.away.locator(".agent")).to_have_count(2)
        return self

    async def gate(self, route):
        params = json.loads(route.request.post_data or "{}").get("params") or {}
        if (agent := params.get("agent_id")) in self.held:
            self.reached[agent].set()
            await self.held[agent].wait()
        await route.continue_()

    async def listing(self, route):
        if route.request.headers.get("x-agent-project") in self.failing:
            await route.fulfill(json={"status": "error", "error": {"message": "列表暂不可用"}})
        else:
            await route.continue_()

    def hold(self, name):
        self.held[self.ids[name]] = asyncio.Event()
        self.reached[self.ids[name]] = asyncio.Event()

    async def arrived(self, name):
        await asyncio.wait_for(self.reached[self.ids[name]].wait(), 10)

    def release(self, name):
        self.held.pop(self.ids[name]).set()

    def pick(self, name):
        branch = self.away if name.startswith("P") else self.home
        return branch.get_by_role("button", name=name).click()


async def test_pick_vanished_agent(page, paths, console):
    race = await Race().start(page, paths, console)
    await page.fill("#draft", "A2 draft")
    # An explicitly chosen agent that vanished is reported, never replaced.
    await race.api("agent/delete", project=race.other, agent_id=race.ids["Pa"])
    await race.pick("Pa")
    await expect(race.banner).to_contain_text("「Pa」已关闭或删除")
    await expect(page.locator("#folderName")).to_have_text("P")
    await expect(race.chatbar).to_contain_text("已不可用")
    await expect(race.chatbar).not_to_contain_text("Pb")
    await expect(page.locator(".agent.active")).to_have_count(0)
    # The disabled box shows no draft from the previous project.
    await expect(page.locator("#draft")).to_have_value("")
    # The same holds when it vanishes while its history loads.
    race.hold("Gone")
    await race.pick("Gone")
    await race.arrived("Gone")
    await race.api("agent/delete", agent_id=race.ids["Gone"])
    race.release("Gone")
    await expect(race.banner).to_contain_text("「Gone」已关闭或删除")
    await expect(page.locator("#folderName")).to_have_text("A")
    await expect(page.locator(".agent.active")).to_have_count(0)
    # The cached draft of the earlier session is kept.
    await race.pick("A2")
    await expect(page.locator("#draft")).to_have_value("A2 draft")


async def test_slow_switch(page, paths, console):
    race = await Race().start(page, paths, console)
    # A failed switch keeps the current view and offers a retry.
    race.failing.add(race.other)
    await race.pick("Pb")
    await expect(race.banner).to_contain_text("无法打开「Pb」")
    await expect(race.banner).to_contain_text("列表暂不可用")
    await expect(race.chatbar).to_contain_text("A2")
    await expect(race.main).to_have_attribute("aria-busy", "false")
    race.failing.clear()
    await race.banner.get_by_role("button", name="重试").click()
    await expect(race.chatbar).to_contain_text("Pb")
    await expect(page.locator("#folderName")).to_have_text("P")
    await expect(race.banner).to_be_empty()
    # Polling pauses during a slow switch, so it can neither cancel nor overwrite it.
    race.hold("A1")
    await race.pick("A1")
    await race.arrived("A1")
    before = len(race.lists)
    await page.clock.run_for(6000)
    assert len(race.lists) == before
    await expect(race.chatbar).to_contain_text("Pb")
    race.release("A1")
    await expect(race.chatbar).to_contain_text("A1")
    await expect(page.locator("#folderName")).to_have_text("A")
    await expect(race.main).to_have_attribute("aria-busy", "false")


async def test_switch_locks_view(page, paths, console):
    race = await Race().start(page, paths, console)
    # During a switch the old header, thread and composer cannot be used.
    race.hold("A1")
    await race.pick("A1")
    await race.arrived("A1")
    await expect(race.main).to_have_attribute("aria-busy", "true")
    for part in ("#chatbar .tools-r", "#thread", "#bottom"):
        assert await page.locator(part).evaluate("el => el.inert"), part
    await page.locator("#draft").focus()
    assert await page.evaluate("document.activeElement.id") != "draft"
    await expect(race.chatbar).to_contain_text("A2")
    race.release("A1")
    await expect(race.chatbar).to_contain_text("A1")
    assert not await page.locator("#bottom").evaluate("el => el.inert")
    await page.locator("#draft").focus()
    assert await page.evaluate("document.activeElement.id") == "draft"


async def test_stale_details(page, paths, console):
    race = await Race().start(page, paths, console)
    await race.pick("Pb")
    await expect(race.chatbar).to_contain_text("Pb")
    await race.pick("A1")
    await expect(race.chatbar).to_contain_text("A1")
    # Details that arrive after the selection changed never open.
    race.hold("A1")
    await page.locator("#chatbar [data-action=details]").click()
    await race.arrived("A1")
    await race.pick("A2")
    await expect(race.chatbar).to_contain_text("A2")
    await expect(race.main).to_have_attribute("aria-busy", "false")
    async with page.expect_response("**/api/agent/get"):
        race.release("A1")
    await page.evaluate("fetch('/app.css').then((r) => r.ok)")
    await expect(page.locator("#drawer")).to_be_hidden()
    # An open drawer cannot close an agent once the page starts moving on.
    await page.locator("#chatbar [data-action=details]").click()
    await expect(page.locator("#drawer")).to_be_visible()
    race.hold("Pb")
    await page.evaluate("history.back()")
    await race.arrived("Pb")
    await page.locator('#actions [data-action="closeAgent"]').click()
    await expect(page.locator("#toast")).to_contain_text("Agent 已切换")
    await expect(page.locator("#drawer")).to_be_hidden()
    race.release("Pb")
    await expect(page.locator("#folderName")).to_have_text("P")
    names = [a["name"] for a in (await race.api("agent/list"))["agents"]]
    assert "A2" in names


async def test_history_race(page, paths, console):
    race = await Race().start(page, paths, console)
    await race.pick("Pb")
    await expect(race.chatbar).to_contain_text("Pb")
    # Back to A, then forward to P before A has answered.
    race.hold("A2")
    await page.evaluate("history.back()")
    await race.arrived("A2")
    await page.evaluate("history.forward()")
    await expect(race.main).to_have_attribute("aria-busy", "false")
    await expect(race.chatbar).to_contain_text("Pb")
    async with page.expect_response(lambda r: r.url.endswith("/api/session/list")):
        race.release("A2")
    await page.evaluate("fetch('/app.css').then((r) => r.ok)")
    # The late answer for A is dropped: address bar and page agree on P.
    await expect(page.locator("#folderName")).to_have_text("P")
    await expect(race.chatbar).to_contain_text("Pb")
    assert race.other in page.url


async def test_stale_create(page, paths, console):
    race = await Race().start(page, paths, console)
    await race.pick("Pb")
    await expect(race.chatbar).to_contain_text("Pb")
    await race.pick("A1")
    await expect(page.locator("#folderName")).to_have_text("A")
    # A create drawer opened in A creates nothing once history starts moving to P.
    await page.get_by_role("button", name="在 A 新建子代理").click()
    await expect(page.locator("#heading")).to_have_text("新建子代理 · A")
    await page.fill("#name", "Late")
    race.hold("Pb")
    await page.evaluate("history.back()")
    await race.arrived("Pb")
    await page.locator("#actions .primary").click()
    await expect(page.locator("#toast")).to_contain_text("项目已切换")
    await expect(page.locator("#drawer")).to_be_hidden()
    race.release("Pb")
    await expect(page.locator("#folderName")).to_have_text("P")
    await expect(race.main).to_have_attribute("aria-busy", "false")
    for project in (None, race.other):
        for backend in ("agy", "codex"):
            listed = await race.api("agent/list", backend, project=project)
            assert "Late" not in [a["name"] for a in listed["agents"]]


async def test_stale_presets(page, paths, console):
    race = await Race().start(page, paths, console)
    for name, project in (("A role", None), ("P role", race.other)):
        await race.api("hub/preset_create", project=project, profile={"name": name})

    async def presets(project):
        listed = await race.api("hub/preset_list", project=project)
        return [(p["name"], p["description"]) for p in listed["presets"]]

    before = {"A": await presets(None), "P": await presets(race.other)}
    assert before == {"A": [("A role", "")], "P": [("P role", "")]}
    drawer, rows = page.locator("#drawer"), page.locator(".preset h3")

    async def edit_preset(name):
        await page.locator('.rail-head [data-action="presets"]').click()
        await expect(rows).to_have_text([name + "本项目"])
        row = page.locator("#panel .preset").filter(has_text=name)
        await row.locator('[data-action="edit"]').click()
        await page.fill("#description", "unsaved")

    await race.pick("Pb")
    await expect(race.chatbar).to_contain_text("Pb")
    await race.pick("A1")
    await expect(page.locator("#folderName")).to_have_text("A")
    # History moving to P closes the presets drawer opened in A.
    await edit_preset("A role")
    await page.evaluate("history.back()")
    await expect(page.locator("#folderName")).to_have_text("P")
    await expect(drawer).to_be_hidden()
    await expect(page.locator("#toast")).to_contain_text("已关闭未提交的窗口")
    # Saving while history moves back to A changes neither project.
    await edit_preset("P role")
    race.hold("A1")
    await page.evaluate("history.forward()")
    await race.arrived("A1")
    await page.locator("#actions .primary").click()
    await expect(page.locator("#toast")).to_contain_text("项目已切换")
    await expect(drawer).to_be_hidden()
    race.release("A1")
    await expect(page.locator("#folderName")).to_have_text("A")
    await expect(race.main).to_have_attribute("aria-busy", "false")
    assert {"A": await presets(None), "P": await presets(race.other)} == before


class Reply:
    """Holds the reply to one request until released. Unless it fails, the request reaches
    the server first."""

    def __init__(self, fail=None):
        self.fail, self.reached, self.release = fail, asyncio.Event(), asyncio.Event()

    async def __call__(self, route):
        response = None if self.fail else await route.fetch()
        self.reached.set()
        await self.release.wait()
        if self.fail:
            await route.fulfill(json={"status": "error", "error": {"message": self.fail}})
        else:
            await route.fulfill(response=response)

    async def arrived(self):
        await asyncio.wait_for(self.reached.wait(), 10)


async def test_late_drawer_reply(page, paths, console):
    race = await Race().start(page, paths, console)
    await race.api("hub/preset_create", project=race.other, profile={"name": "P role"})
    drawer, heading, rows = (
        page.locator("#drawer"),
        page.locator("#heading"),
        page.locator(".preset h3"),
    )
    await race.pick("Pb")
    await expect(race.chatbar).to_contain_text("Pb")
    await race.pick("A1")
    await expect(page.locator("#folderName")).to_have_text("A")
    # A create sent in A replies only after the page moved to P and opened P's presets.
    created = Reply()
    await page.route("**/api/agent/create", created)
    await page.get_by_role("button", name="在 A 新建子代理").click()
    await expect(heading).to_have_text("新建子代理 · A")
    await page.fill("#name", "Late")
    await page.locator("#actions .primary").click()
    await created.arrived()
    await page.evaluate("history.back()")
    await expect(page.locator("#folderName")).to_have_text("P")
    await expect(drawer).to_be_hidden()
    await page.locator('.rail-head [data-action="presets"]').click()
    await expect(rows).to_have_text(["P role本项目"])
    async with page.expect_response("**/api/agent/create"):
        created.release.set()
    await page.evaluate("fetch('/app.css').then((r) => r.ok)")
    # P's drawer, list, view and selection are untouched. The agent exists in A only.
    await expect(drawer).to_be_visible()
    await expect(heading).to_have_text("角色预设")
    await expect(rows).to_have_text(["P role本项目"])
    await expect(page.locator("#problem")).to_be_hidden()
    await expect(page.locator("#folderName")).to_have_text("P")
    await expect(race.chatbar).to_contain_text("Pb")
    assert race.other in page.url
    for project, expected in ((None, True), (race.other, False)):
        names = [
            a["name"] for a in (await race.api("agent/list", "agy", project=project))["agents"]
        ]
        assert ("Late" in names) is expected
    # A failed save whose drawer was closed and replaced in the same project stays out of the
    # new drawer.
    saved = Reply(fail="保存失败")
    await page.route("**/api/hub/preset_update", saved)
    await page.locator("#panel .preset").locator('[data-action="edit"]').click()
    await page.fill("#description", "never saved")
    await page.locator("#actions .primary").click()
    await saved.arrived()
    await page.keyboard.press("Escape")
    await expect(drawer).to_be_hidden()
    await page.locator('.rail-head [data-action="settings"]').click()
    await expect(heading).to_have_text("全局设置")
    async with page.expect_response("**/api/hub/preset_update"):
        saved.release.set()
    await page.evaluate("fetch('/app.css').then((r) => r.ok)")
    await expect(drawer).to_be_visible()
    await expect(heading).to_have_text("全局设置")
    await expect(page.locator("#problem")).to_be_hidden()
    listed = await race.api("hub/preset_list", project=race.other)
    assert [(p["name"], p["description"]) for p in listed["presets"]] == [("P role", "")]
    # So does a failed add-project request whose drawer was closed and replaced.
    await page.keyboard.press("Escape")
    added = Reply(fail="路径不可用")
    await page.route("**/api/operator/project_add", added)
    await page.locator('.rail-head [data-action="addProject"]').click()
    await page.fill("#projectPath", str(paths.project.parent / "Q"))
    await page.locator("#actions .primary").click()
    await added.arrived()
    await page.keyboard.press("Escape")
    await page.locator('.rail-head [data-action="settings"]').click()
    await expect(heading).to_have_text("全局设置")
    async with page.expect_response("**/api/operator/project_add"):
        added.release.set()
    await page.evaluate("fetch('/app.css').then((r) => r.ok)")
    await expect(heading).to_have_text("全局设置")
    await expect(page.locator("#problem")).to_be_hidden()


async def test_late_view_reply(page, paths, console):
    api = await api_for(page, console)
    for name in ("Role A", "Role B"):
        await api("hub/preset_create", profile={"name": name})
    await page.goto(console)
    await expect(page.locator("#folderName")).to_have_text("A")
    saved = Reply()
    await page.route("**/api/hub/preset_update", saved)
    heading, description = page.locator("#heading"), page.locator("#description")

    def row(name):
        return page.locator("#panel .preset").filter(has_text=name)

    await page.locator('.rail-head [data-action="presets"]').click()
    await row("Role A").locator('[data-action="edit"]').click()
    await description.fill("A saved")
    await page.locator("#actions .primary").click()
    await saved.arrived()
    # Back to the list and on to B while A's reply is still out.
    await page.locator('#actions [data-action="presets"]').click()
    await row("Role B").locator('[data-action="edit"]').click()
    await expect(page.locator("#name")).to_have_value("Role B")
    await description.fill("B typing")
    async with page.expect_response("**/api/hub/preset_update"):
        saved.release.set()
    await page.evaluate("fetch('/app.css').then((r) => r.ok)")
    # A's late reply belongs to a view that is gone: B's form and its input stay.
    await expect(heading).to_have_text("编辑预设")
    await expect(page.locator("#name")).to_have_value("Role B")
    await expect(description).to_have_value("B typing")
    await expect(page.locator("#problem")).to_be_hidden()
    listed = await api("hub/preset_list")
    assert sorted((p["name"], p["description"]) for p in listed["presets"]) == [
        ("Role A", "A saved"),
        ("Role B", ""),
    ]


async def test_native_directory_drop(page, paths, console):
    folder = paths.project.parent / "示例 项目"
    folder.mkdir()
    await page.goto(console)
    await expect(page.locator("#folderName")).to_have_text("A")
    cdp = await page.context.new_cdp_session(page)

    async def drop(path):
        for event in ("dragEnter", "dragOver", "drop"):
            await cdp.send(
                "Input.dispatchDragEvent",
                {
                    "type": event,
                    "x": 90,
                    "y": 196,
                    "data": {"items": [], "files": [str(path)], "dragOperationsMask": 1},
                },
            )

    await drop(folder)
    await expect(page.locator("#folderName")).to_have_text(folder.name)
    await expect(page.locator("#activeProject .create-child")).to_have_count(1)
    await expect(page.locator("#agents .agent")).to_have_count(0)
    assert not list(folder.iterdir())
    other = paths.project.parent.parent / "other" / folder.name
    other.mkdir(parents=True)
    os.utime(other, (1640000000, 1640000000))
    await drop(other)
    await expect(page.locator("#projectPath")).to_be_visible()
    await page.fill("#projectPath", str(other))
    await page.locator("#actions .primary").click()
    await expect(page.locator("#projectCount")).to_have_text("3")


# Replies are written straight into the console's database, as a worker would: no model runs.
CODE = "print('hello')\nprint('a long line ' * 12)"
REPLY = f"""## 结论

正文**加粗**，[文档](https://example.com/docs) 与 [坏链接](javascript:window.pwned=3)。

| 列一 | 列二 |
|---|---|
| a | b |

```py
{CODE}
```

![图](https://img.test/chart.png) ![旧](http://img.test/old.png) ![内嵌](data:image/png;base64,AAAA)

<script>window.pwned = 1</script><img src="x" onerror="window.pwned = 2">
<a href="javascript:window.pwned = 4">只剩文字</a><button data-action="stop">停</button>
<span data-action="stop">停止</span>
<div id="send" style="position:fixed;inset:0">占位</div><iframe src="https://example.com"></iframe>
<label for="outside-probe">点我</label><input type="checkbox" form="outside-form" list="outside-list">
<img src="https://img.test/chart.png" alt="图二" usemap="#outside-map"><map name="outside-map">
<area href="https://example.com" shape="rect" coords="0,0,9,9"></map><output for="outside-probe">输出</output>
<a href="https://example.com/docs" name="outside" popovertarget="outside-probe">弹出</a>
<b align="center" src="https://img.test/chart.png" href="https://example.com">粗</b>
<style>body {{ display: none }}</style>

<details><summary>更多</summary>

按 <kbd>/</kbd> 聚焦搜索

</details>
"""
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII="
)
STEP = {"kind": "message", "tool": "message", "server": "", "status": "completed"}
TOOL = {"kind": "commandExecution", "tool": "commandExecution", "server": ""}


def finished(store, aid, prompt, answer="", *, ago=None, trace=None, source="console"):
    with store.write():
        tid = store.reserve(aid, prompt, "send", source=source)
    store.finish(tid, "completed", answer=answer, trace=trace or [])
    if ago is not None:
        stamp = (datetime.now(UTC) - timedelta(seconds=ago)).isoformat()
        store.db.execute("UPDATE turns SET finished_at=? WHERE turn_id=?", (stamp, tid))
    return tid


async def test_reply_rendering(page, paths, console):
    api = await api_for(page, console)
    aid = (await api("agent/create", name="Writer"))["agent_id"]
    with closing(Sessions(paths)) as store:
        step = {**STEP, "arguments": "", "output": "先看看 **样式**"}
        tool = {**TOOL, "status": "completed", "arguments": "rg -n a", "output": "1: a"}
        tid = finished(store, aid, "**粗体** <b>原样</b>", REPLY, trace=[step, tool])
        with store.write():
            failed = store.reserve(aid, "会失败", "send", source="console")
        error = {"code": "TEST", "message": "测试异常"}
        store.finish(failed, "error", answer="已写出的**部分**", error=error)
    await page.route("https://img.test/**", lambda r: r.fulfill(body=PNG, content_type="image/png"))
    await page.context.grant_permissions(["clipboard-read", "clipboard-write"], origin=console)
    fetched = []
    page.on("request", lambda r: fetched.append(r.url))
    await page.goto(console)
    turn = page.locator(f'.turn[data-turn="{tid}"]')
    body = turn.locator(":scope > .a.md")
    await expect(body.locator("h2")).to_have_text("结论")
    await expect(body.locator(".md-table table td")).to_have_text(["a", "b"])
    await expect(body.locator("kbd")).to_have_text("/")
    # The prompt is plain text.
    await expect(turn.locator(".q.user")).to_have_text("**粗体** <b>原样</b>")
    assert await turn.locator(".q.user b, .q.user strong").count() == 0
    # Scripts, handlers, unsafe links, ids, styles, frames and page actions are removed.
    assert await page.evaluate("window.pwned === undefined")
    for bad in (
        "script",
        "style",
        "iframe",
        "button:not(.code-copy)",
        "[onerror]",
        "[id]",
        "[style]",
        "[data-action]:not(.code-copy)",
        "a[href^='javascript']",
    ):
        assert await body.locator(bad).count() == 0, bad
    await expect(body.locator("a:not([href])")).to_have_text(["坏链接", "只剩文字"])
    # Reply HTML cannot bind to controls outside the reply.
    outside = '<form id="outside-form"></form><input id="outside-probe" type="checkbox">'
    await page.evaluate("html => document.body.insertAdjacentHTML('beforeend', html)", outside)
    binding = """() => [document.getElementById('outside-probe').labels.length,
                       document.getElementById('outside-form').elements.length]"""
    assert await page.evaluate(binding) == [0, 0]
    await body.get_by_text("点我").click()
    await expect(page.locator("#outside-probe")).not_to_be_checked()
    for bad in (
        "label",
        "map",
        "area",
        "output",
        "[for]",
        "[form]",
        "[list]",
        "[usemap]",
        "[name]",
    ):
        assert await body.locator(bad).count() == 0, bad
    assert await body.locator("[popovertarget]").count() == 0
    # Each tag keeps only its own attributes.
    await expect(body.locator("b", has_text="粗")).to_have_count(1)
    assert await body.locator("b[align], b[src], b[href]").count() == 0
    link = body.locator("a[href='https://example.com/docs']").first
    await expect(link).to_have_attribute("target", "_blank")
    await expect(link).to_have_attribute("rel", "noopener noreferrer")
    # Only https images load; other addresses show where the image would come from.
    await expect(body.locator("img")).to_have_count(2)
    for img in await body.locator("img").all():
        await expect(img).to_have_attribute("src", "https://img.test/chart.png")
        for name, value in (
            ("loading", "lazy"),
            ("decoding", "async"),
            ("referrerpolicy", "no-referrer"),
        ):
            await expect(img).to_have_attribute(name, value)
    img = body.locator("img").first
    await img.scroll_into_view_if_needed()
    await expect(img).to_have_js_property("naturalWidth", 1)
    gaps = body.locator(".img-gap > span")
    await expect(gaps).to_have_text(["http://img.test/old.png", "data:image/png;base64,AAAA", "x"])
    assert not [u for u in fetched if u.startswith("http://img.test") or u.endswith("/x")]
    # A replaced candidate message is text in the trace, not a tool call; the finished
    # call sits in a closed process card before the answer.
    note = turn.locator(".trace > .tl-note")
    await expect(note.locator("strong")).to_have_text("样式")
    await expect(note).not_to_contain_text("message")
    await expect(turn.locator(".proc-head")).to_have_text(re.compile(r"^\s*执行过程\s*工具 1\s*$"))
    await expect(turn.locator(".proc-head")).to_have_attribute("aria-expanded", "false")
    # Copy keeps the original Markdown; the code button copies only the code.
    await turn.hover()
    await turn.get_by_role("button", name="复制", exact=True).click()
    assert await page.evaluate("navigator.clipboard.readText()") == REPLY
    # Keyboard users reach the code button by Tab, and it shows while focused.
    code = turn.get_by_role("button", name="复制代码")
    await body.locator(".md-table").focus()
    await page.keyboard.press("Tab")
    await expect(code).to_be_focused()
    await expect(code).to_have_css("opacity", "1")
    await page.keyboard.press("Enter")
    await expect(code).to_have_attribute("title", "已复制")
    assert await page.evaluate("navigator.clipboard.readText()") == CODE
    # A failed turn keeps the answer it already wrote and shows the error below it.
    broken = page.locator(f'.turn[data-turn="{failed}"]')
    await expect(broken.locator(".a.md strong")).to_have_text("部分")
    await expect(broken.locator(".a.error")).to_have_text("测试异常")
    await expect(broken.get_by_role("button", name="复制", exact=True)).to_have_count(1)
    await page.set_viewport_size({"width": 390, "height": 844})
    assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    assert await page.locator("#thread").evaluate("el => el.scrollWidth <= el.clientWidth")


def kind_of(request):
    """The agent list, one running turn (its id) or a full history; None for anything else."""
    if request.url.endswith("/api/agent/list"):
        return "list"
    if request.url.endswith("/api/agent/messages"):
        return json.loads(request.post_data)["params"].get("turn_id") or "full"
    return None


async def requests(page, kind, count):
    """Wait until `count` more requests of one kind were sent."""
    for _ in range(count):
        async with page.expect_request(lambda r: kind_of(r) == kind):
            pass


async def test_streaming_turn(page, paths, console):
    api = await api_for(page, console)
    ids = {}
    for name in ("Never", "Earlier", "Ahead", "Streamer"):
        ids[name] = (await api("agent/create", name=name))["agent_id"]
    aid = ids["Streamer"]
    store = Sessions(paths)
    try:
        finished(store, ids["Earlier"], "q", "a", ago=200)
        # A local clock behind the server never shows a negative age.
        finished(store, ids["Ahead"], "q", "a", ago=-90)
        done = finished(store, aid, "上一轮", "## 上一轮\n" + "完成的内容。\n\n" * 30)
        with store.write():
            live = store.reserve(aid, "检查窄屏", "send", source="mcp")
        sent = []
        page.on("request", lambda r: sent.append(kind_of(r)))
        await page.set_viewport_size({"width": 1280, "height": 600})
        await page.goto(console)
        clocks = page.locator("#agents .agent .since [aria-hidden]")
        rows = page.locator("#agents .agent")
        await expect(rows.locator(".name")).to_have_text(["Streamer", "Ahead", "Earlier", "Never"])
        order = await rows.first.evaluate("r => [...r.children].map((c) => c.classList[0])")
        assert order == ["dot", "logo", "name", "src", "since"]
        await expect(clocks).to_have_text([re.compile(r"^0:0\d$"), "刚刚", "3分", "—"])
        tick = await clocks.first.text_content()
        await expect(clocks.first).not_to_have_text(tick)
        assert "本轮已运行" in await rows.first.locator(".since .vh").text_content()

        turn = page.locator(f'.turn[data-turn="{live}"]')
        await expect(turn.locator(".a.pending")).to_have_text("正在处理…")
        await expect(turn.locator(".caret")).to_have_count(1)
        running = {**TOOL, "status": "running", "arguments": "rg -n b", "output": ""}
        first = "## 进展\n第一段\n\n```py\nx = 1\n```"
        store.progress(live, answer=first, trace=[running])
        await expect(turn.locator(".a.md h2")).to_have_text("进展")
        await expect(turn.locator(".proc.live .proc-live")).to_have_text("运行中")
        await expect(turn.locator(".a.pending")).to_have_count(0)
        await expect(turn.locator(".caret")).to_have_count(1)
        await turn.locator(".tl-row").click()
        # Nothing new: the running turn is not repainted, so a selection and the focus in it stay.
        held = """id => {
          const p = document.querySelector(`.turn[data-turn="${id}"] > .a.md p`)
          const focus = document.activeElement
          return [window.kept === p, getSelection().toString(),
                  focus.matches('.code-copy') && !!focus.closest(`.turn[data-turn="${id}"]`),
                  window.caret === document.querySelector('.caret')]
        }"""
        await page.evaluate(
            """id => {
              const p = document.querySelector(`.turn[data-turn="${id}"] > .a.md p`)
              window.kept = p
              window.caret = document.querySelector('.caret')
              getSelection().selectAllChildren(p)
              p.closest('.a.md').querySelector('.code-copy').focus()
            }""",
            live,
        )
        assert await page.evaluate(held, live) == [True, "第一段", True, True]
        await requests(page, live, 2)
        assert await page.evaluate(held, live) == [True, "第一段", True, True]
        # Older data without entry ids: a message inserted before the open tool call leaves the
        # call open. The reply grows below the selected paragraph.
        step = {**STEP, "arguments": "", "output": "换个思路"}
        finished_call = {**running, "status": "completed", "output": "2: b"}
        store.progress(live, answer=first + "\n\n- 第二段", trace=[step, finished_call])
        await expect(turn.locator(":scope > .a.md li")).to_have_text("第二段")
        await expect(turn.locator(".tl-row")).to_have_attribute("data-status", "completed")
        await expect(turn.locator(".trace > .tl-note")).to_have_text("换个思路")
        await expect(turn.locator(".tl-row")).to_have_attribute("aria-expanded", "true")
        await expect(turn.locator(".tl-detail .td-out")).to_have_text("2: b")
        assert (await page.evaluate(held, live))[:3] == [True, "第一段", True]
        await expect(turn.locator(".caret")).to_have_count(1)
        # Reduced motion: the running light still breathes, the cursor stops blinking.
        await page.emulate_media(reduced_motion="reduce")
        for light in (rows.first.locator(".dot"), page.locator("#chatbar .dot")):
            assert await light.evaluate("el => getComputedStyle(el).animationName") == "calm"
        caret = turn.locator(".caret")
        assert await caret.evaluate("el => getComputedStyle(el).animationName") == "none"
        await page.emulate_media(reduced_motion="no-preference")
        # Reading an earlier turn: new output keeps its selection and the scroll position.
        await page.evaluate(
            """id => {
              const el = document.querySelector(`.turn[data-turn="${id}"]`)
              window.earlier = el
              getSelection().selectAllChildren(el.querySelector('.a.md p'))
            }""",
            done,
        )
        selected = await page.evaluate("getSelection().toString()")
        assert selected
        await page.locator("#thread").evaluate("el => (el.scrollTop = 0)")
        store.progress(live, answer=first + "\n\n- 第二段\n- 第三段", trace=[step, finished_call])
        await expect(turn.locator(":scope > .a.md li")).to_have_count(2)
        assert await page.locator("#thread").evaluate("el => el.scrollTop") == 0
        same = 'id => window.earlier === document.querySelector(`.turn[data-turn="${id}"]`)'
        assert await page.evaluate(same, done)
        assert await page.evaluate("getSelection().toString()") == selected
        # At the bottom, the view follows the reply.
        await page.locator("#thread").evaluate("el => (el.scrollTop = el.scrollHeight)")
        store.progress(live, answer=first + "\n\n- 第二段\n- 第三段\n- 第四段", trace=[])
        await expect(turn.locator(":scope > .a.md li")).to_have_count(3)
        follows = "el => el.scrollHeight - el.scrollTop - el.clientHeight < 120"
        assert await page.locator("#thread").evaluate(follows)
        # While the turn runs, polls read the agent list only; the stream alone reads the turn.
        async with page.expect_response(lambda r: kind_of(r.request) == "list"):
            pass
        await requests(page, live, 2)
        assert sent.count("full") == 1

        store.finish(live, "completed", answer="## 完成\n全部检查通过。")
        await expect(turn.locator(".a.md h2")).to_have_text("完成")
        await expect(page.locator(".caret")).to_have_count(0)
        await expect(clocks.first).to_have_text("刚刚")
        await expect(rows.first.locator(".dot")).not_to_have_class(re.compile("running"))
        await expect(page.locator("#send")).to_have_attribute("data-action", "send")

        # Sending is stored as the server would store it; no model runs in tests.
        turns = []
        send_open, lists_open = asyncio.Event(), asyncio.Event()
        send_open.set()
        lists_open.set()

        async def fake_send(route):
            await send_open.wait()
            prompt = json.loads(route.request.post_data)["params"]["prompt"]
            with store.write():
                turns.append(store.reserve(aid, prompt, "send", source="console"))
            store.progress(turns[-1], answer="A", trace=[])
            reply = {"agent_id": aid, "turn_id": turns[-1], "status": "running"}
            await route.fulfill(json={**reply, "source": "console"})

        hold_full, held_full, read_now, read, deliver = (asyncio.Event() for _ in range(5))

        async def history(route):
            if kind_of(route.request) != "full" or not hold_full.is_set():
                return await route.continue_()
            hold_full.clear()
            held_full.set()
            await read_now.wait()
            response = await route.fetch()
            read.set()
            await deliver.wait()
            await route.fulfill(response=response)

        async def agent_list(route):
            await lists_open.wait()
            await route.continue_()

        await page.route("**/api/agent/send", fake_send)
        await page.route("**/api/agent/messages", history)
        await page.route("**/api/agent/list", agent_list)
        # A stale full history that arrives after the stream showed newer text changes nothing.
        hold_full.set()
        await held_full.wait()
        await page.fill("#draft", "核对结果")
        await page.locator("#send").click()
        reply = page.locator(".turn.live .a.md")
        await expect(reply).to_have_text("A")
        read_now.set()
        await read.wait()
        store.progress(turns[-1], answer="ABC", trace=[])
        await expect(reply).to_have_text("ABC")
        await page.evaluate(
            """() => {
              window.seen = []
              const record = () => window.seen.push(
                document.querySelector('.turn.live .a.md')?.textContent,
                document.querySelector('#send').dataset.action)
              new MutationObserver(record).observe(document.querySelector('main'),
                { subtree: true, childList: true, characterData: true, attributes: true })
            }"""
        )
        # Later list replies wait, so nothing but the stale history can change the page.
        lists_open.clear()
        async with page.expect_request(lambda r: kind_of(r) == "list"):
            deliver.set()
        seen = await page.evaluate("window.seen")
        assert "A" not in seen and "send" not in seen
        lists_open.set()
        await expect(reply).to_have_text("ABC")
        store.finish(turns[-1], "completed")
        await expect(page.locator(".turn.live")).to_have_count(0)
        await expect(page.locator("#send")).to_have_attribute("data-action", "send")

        # A poll that finishes while the send is pending does not delay showing the message.
        send_open.clear()
        await page.fill("#draft", "再看一眼")
        async with page.expect_request("**/api/agent/send"):
            await page.locator("#send").click()
        store.db.execute("UPDATE agents SET name=? WHERE agent_id=?", ("Streamer 2", aid))
        await expect(rows.locator(".name").first).to_have_text("Streamer 2")
        lists_open.clear()
        send_open.set()
        await expect(page.locator(".turn.live .q.user")).to_have_text("再看一眼")
        await expect(page.locator("#send")).to_have_attribute("data-action", "stop")
        await expect(rows.first.locator(".dot")).to_have_class(re.compile("running"))
        await expect(clocks.first).to_have_text(re.compile(r"^0:0\d$"))
        lists_open.set()
        store.finish(turns[-1], "completed")
        await expect(page.locator(".turn.live")).to_have_count(0)
    finally:
        store.close()


async def test_stream_ownership(page, paths, console):
    """A running-turn request belongs to the view that sent it."""
    api = await api_for(page, console)
    second = (await api("agent/create", name="Second"))["agent_id"]
    first = (await api("agent/create", name="First"))["agent_id"]
    store = Sessions(paths)
    try:
        live = {}
        for aid, text in ((first, "A-first"), (second, "B-first")):
            with store.write():
                live[aid] = store.reserve(aid, "看看", "send", source="mcp")
            store.progress(live[aid], answer=text, trace=[])
        held, release = asyncio.Event(), asyncio.Event()

        async def slow_first(route):
            if kind_of(route.request) != live[first] or held.is_set():
                return await route.continue_()
            held.set()
            await release.wait()
            failure = {"code": "INTERNAL", "message": "旧请求失败"}
            await route.fulfill(json={"status": "error", "error": failure})

        await page.route("**/api/agent/messages", slow_first)
        await page.goto(console)
        await expect(page.locator(".turn.live .a.md")).to_have_text("A-first")
        await held.wait()
        # The other agent streams while the first agent's request is still pending.
        await page.locator("#agents .agent", has_text="Second").click()
        reply = page.locator(f'.turn[data-turn="{live[second]}"] .a.md')
        await expect(reply).to_have_text("B-first")
        store.progress(live[second], answer="B-second", trace=[])
        await expect(reply).to_have_text("B-second")
        # Its late failure reaches neither the new view nor its drawer.
        await page.get_by_role("button", name="Agent 详情").click()
        await expect(page.locator("#drawer")).to_be_visible()
        stale = lambda r: kind_of(r) == live[first]  # noqa: E731
        async with page.expect_event("requestfinished", stale):
            release.set()
        await requests(page, live[second], 1)
        await expect(page.locator("#problem")).to_be_hidden()
        await expect(page.locator("#toast")).not_to_contain_text("旧请求失败")
    finally:
        store.close()


async def test_live_patching(page, paths, console):
    """Live updates of a running turn: loose reply text, parts matched by name, entry ids,
    and long replies held back by the parse throttle."""
    # Only the reply parser reads performance.now; the test moves that clock by hand.
    await page.add_init_script(
        "(() => { let now = 0; performance.now = () => now; window.advance = (ms) => (now += ms) })()"
    )
    # The one https image in this test fails, when the test lets it.
    asked_image, fail_image = asyncio.Event(), asyncio.Event()

    async def broken(route):
        asked_image.set()
        await fail_image.wait()
        await route.abort()

    await page.route("https://img.test/**", broken)
    api = await api_for(page, console)
    await api("agent/create", name="Other")
    aid = (await api("agent/create", name="Runner"))["agent_id"]
    store = Sessions(paths)
    try:
        with store.write():
            live = store.reserve(aid, "写一段", "send", source="mcp")
        store.progress(live, answer="<p>标题</p>\n", trace=[])
        await page.goto(console)
        turn = page.locator(f'.turn[data-turn="{live}"]')
        body = turn.locator(":scope > .a.md")
        await expect(body).to_have_text("标题")
        # Text that is not inside an element still shows as it grows.
        store.progress(live, answer="<p>标题</p>\n正文", trace=[])
        await expect(body).to_have_text(re.compile(r"^标题\s*正文\s*$"))
        store.progress(live, answer="<p>标题</p>\n正文新增\n\n结尾", trace=[])
        await expect(body).to_have_text(re.compile(r"^标题\s*正文新增\s*结尾\s*$"))

        # The first tool call does not touch the unchanged reply: selection and focus stay.
        answer = "第一段\n\n```py\nx = 1\n```"
        store.progress(live, answer=answer, trace=[])
        await expect(body.locator("p")).to_have_text(["第一段"])
        await page.evaluate(
            """id => {
              const p = document.querySelector(`.turn[data-turn="${id}"] > .a.md p`)
              window.kept = p
              getSelection().selectAllChildren(p)
              p.closest('.a.md').querySelector('.code-copy').focus()
            }""",
            live,
        )
        held = """id => [
          window.kept === document.querySelector(`.turn[data-turn="${id}"] > .a.md p`),
          getSelection().toString(), document.activeElement.matches('.code-copy')]"""
        call = {**TOOL, "id": "call-1", "status": "completed", "arguments": "ls", "output": "a"}
        store.progress(live, answer=answer, trace=[call])
        await expect(turn.locator(".trace .tl-row")).to_have_count(1)
        assert await page.evaluate(held, live) == [True, "第一段", True]

        # Open state follows the entry id: a call placed before the open one leaves it open.
        await turn.locator(".tl-row").click()
        earlier = {**TOOL, "id": "call-0", "status": "completed", "arguments": "pwd", "output": "/"}
        store.progress(live, answer=answer, trace=[earlier, call])
        rows = turn.locator(".tl-row")
        await expect(rows).to_have_count(2)
        await expect(rows.filter(has_text="ls")).to_have_attribute("aria-expanded", "true")
        await expect(rows.filter(has_text="pwd")).to_have_attribute("aria-expanded", "false")
        await expect(turn.locator(".tl-detail .td-out")).to_have_text("a")

        # A long reply: text that arrives within the parse pause shows once the pause is over,
        # even when nothing else changes.
        long = "\n\n".join(f"第{i}段" + "长" * 95 for i in range(250))
        assert len(long) > 25000
        await page.evaluate("window.advance(5000)")
        store.progress(live, answer=long, trace=[])
        await expect(body).to_contain_text("第249段")
        tail = long + "\n\n尾段一"
        store.progress(live, answer=tail, trace=[])
        await requests(page, live, 2)
        await expect(body).not_to_contain_text("尾段一")
        await page.evaluate(f"window.advance({len(tail) / 25})")
        await expect(body).to_contain_text("尾段一")
        # An image fails while newer text is held back: that text shows at the next poll,
        # without waiting for the pause to end.
        pictured = tail + "\n\n![图](https://img.test/late.png)"
        await page.evaluate(f"window.advance({len(pictured) / 25})")
        store.progress(live, answer=pictured, trace=[])
        await expect(body.locator("img")).to_have_count(1)
        await body.locator("img").scroll_into_view_if_needed()
        await asked_image.wait()
        store.progress(live, answer=pictured + "\n\n尾段四", trace=[])
        await requests(page, live, 2)
        await expect(body).not_to_contain_text("尾段四")
        fail_image.set()
        await expect(body.locator(".img-gap > span")).to_have_text("https://img.test/late.png")
        await expect(body).to_contain_text("尾段四")
        # Held-back text also shows after leaving and coming back, and when the turn ends.
        store.progress(live, answer=tail + "\n\n尾段二", trace=[])
        await requests(page, live, 2)
        await expect(body).not_to_contain_text("尾段二")
        await page.locator("#agents .agent", has_text="Other").click()
        await expect(page.locator("#chatbar .who b")).to_have_text("Other")
        await page.locator("#agents .agent", has_text="Runner").click()
        await expect(body).to_contain_text("尾段二")
        store.progress(live, answer=tail + "\n\n尾段二\n\n尾段三", trace=[])
        await requests(page, live, 2)
        await expect(body).not_to_contain_text("尾段三")
        store.finish(live, "completed")
        await expect(page.locator(".turn.live")).to_have_count(0)
        await expect(body).to_contain_text("尾段三")
    finally:
        store.close()


async def expanded(heads, *states):
    """Each card head's open state, in order."""
    await expect(heads).to_have_count(len(states))
    for head, state in zip(await heads.all(), states, strict=True):
        await expect(head).to_have_attribute("aria-expanded", state)


async def test_process_cards(page, paths, console):
    """The trace as process cards (decision #24): grouping and counts, results only after a row
    opens, one open row per turn, long output cut, live cards open, and the reader's choices
    kept through live updates and full repaints."""
    api = await api_for(page, console)
    aid = (await api("agent/create", name="Tracer"))["agent_id"]
    text = json.dumps({"content": [{"type": "text", "text": "第一行\n第二行"}]})
    read = {"kind": "mcpToolCall", "id": "r1", "server": "fs", "tool": "read_text_file"}
    read |= {"status": "completed", "arguments": '{"path": "src/app.js"}', "output": text}
    broken = {"kind": "mcpToolCall", "id": "r2", "server": "pw", "tool": "browser_navigate"}
    broken |= {"status": "failed", "arguments": '{"url": "http://localhost:9/x"}'}
    broken["output"] = '{"message": "连接被拒绝"}'
    asked = json.dumps({"type": "search", "query": "甲", "queries": ["甲", "乙"]})
    search = {"kind": "webSearch", "id": "w1", "tool": "webSearch", "status": "completed"}
    search |= {"arguments": asked, "output": ""}
    note = {**STEP, "id": "n1", "arguments": "", "output": "中途**说明**"}
    diff = [
        {"path": "web/app.js", "kind": {"type": "update"}, "diff": "@@ -1 +1,2 @@\n-旧\n+新\n+加"}
    ]
    change = {"kind": "fileChange", "id": "f1", "tool": "fileChange", "status": "completed"}
    change |= {"arguments": "", "output": json.dumps(diff)}
    lines = "\n".join(f"PASSED case[{i:04d}]" for i in range(4213))
    script = "/bin/bash -lc 'set -o pipefail\npytest -q'"
    long = {**TOOL, "id": "c1", "status": "completed", "arguments": script, "output": lines}
    store = Sessions(paths)
    try:
        done = finished(
            store, aid, "看看", "## 结论\n完成", trace=[read, broken, search, note, change, long]
        )
        with store.write():
            live = store.reserve(aid, "继续", "send", source="console")
        await page.context.grant_permissions(["clipboard-read", "clipboard-write"], origin=console)
        await page.goto(console)
        turn = page.locator(f'.turn[data-turn="{done}"]')
        # Calls in a row share a card; the message ends it; the answer comes last.
        heads = turn.locator(".proc-head")
        await expect(heads).to_have_text(
            [
                re.compile(r"^\s*执行过程\s*工具 3\s*1 失败\s*$"),
                re.compile(r"^\s*执行过程\s*工具 2\s*$"),
            ]
        )
        await expect(turn.locator(".trace > *")).to_have_class(
            [re.compile("proc"), re.compile("tl-note"), re.compile("proc")]
        )
        await expect(turn.locator(".trace > .tl-note strong")).to_have_text("说明")
        assert await turn.evaluate(
            "t => t.querySelector('.trace').nextElementSibling.matches('.a.md')"
        )
        # A finished turn's cards are closed, and no result is in the page.
        for head in await heads.all():
            await expect(head).to_have_attribute("aria-expanded", "false")
        await expect(turn.locator(".tl-detail")).to_have_count(0)
        for hidden in ("第二行", "连接被拒绝", "PASSED"):
            assert hidden not in await turn.evaluate("t => t.innerHTML"), hidden
        # Rows: status, name and a one-line summary.
        first = turn.locator(".proc").first
        await heads.first.click()
        rows = first.locator(".tl-row")
        await expect(rows.locator(".tl-name")).to_have_text(
            ["read_text_file", "browser_navigate", "搜索"]
        )
        await expect(rows.locator(".tl-arg")).to_have_text(
            ["src/app.js", "http://localhost:9/x", "甲 · 乙"]
        )
        await expect(rows.nth(1)).to_have_attribute("data-status", "failed")
        await expect(turn.locator(".proc").nth(1).locator(".tl-row").first).to_be_hidden()
        # A row opens its input and result; one row per turn is open.
        await rows.nth(1).click()
        detail = turn.locator(".tl-detail")
        await expect(detail.locator(".td-head")).to_contain_text("pw · browser_navigate失败")
        await expect(detail.locator(".td-k")).to_have_text(
            ["输入", re.compile(r"^错误\s*3 行 · \d+ B$")]
        )
        await expect(detail.locator(".td-out")).to_contain_text("连接被拒绝")
        await rows.first.click()
        await expect(detail).to_have_count(1)
        await expect(rows.nth(1)).to_have_attribute("aria-expanded", "false")
        await expect(detail.locator(".td-out")).to_have_text("第一行\n第二行")
        # Keyboard: Enter opens a row, Space closes it, the focus stays on it.
        await rows.nth(2).focus()
        await page.keyboard.press("Enter")
        await expect(detail.locator(".td-chips li")).to_have_text(["甲", "乙"])
        await page.keyboard.press("Space")
        await expect(detail).to_have_count(0)
        await expect(rows.nth(2)).to_be_focused()
        # A file change shows its diff and counts.
        second = turn.locator(".proc").nth(1)
        await heads.nth(1).click()
        await expect(second.locator(".tl-arg").first).to_have_text("app.js+2 −1")
        await second.locator(".tl-row").first.click()
        await expect(detail.locator(".df-line.add")).to_have_text(["+新", "+加"])
        await expect(detail.locator(".df-line.del")).to_have_text(["-旧"])
        # Long output: the first 150 and last 50 lines, at its end, until 显示全部.
        cmd = second.locator(".tl-row").nth(1)
        await expect(cmd.locator(".tl-arg")).to_have_text("pytest -q")
        await cmd.click()
        out = detail.locator(".td-out")
        await expect(out.locator(".td-gap")).to_have_text("中间 4,013 行未显示")
        await expect(detail.locator(".td-k").last).to_contain_text("4,213 行")
        shown = await out.evaluate(
            "o => [o.textContent.split('\\n').length, o.scrollTop > 0 && o.scrollHeight - o.scrollTop - o.clientHeight < 24, o.clientHeight]"
        )
        assert shown[0] < 210 and shown[1] and shown[2] <= 320, shown
        assert (
            "case[0149]" in await out.text_content()
            and "case[2000]" not in await out.text_content()
        )
        await detail.get_by_role("button", name="显示全部").click()
        await expect(out).to_contain_text("PASSED case[2000]")
        await expect(out).to_be_focused()
        # The reader was at the end of the cut output, and stays at the end of the full one.
        assert await out.evaluate("o => o.scrollHeight - o.scrollTop - o.clientHeight < 24")
        await expect(detail.get_by_role("button", name="显示全部")).to_have_count(0)
        await detail.get_by_role("button", name="复制全部结果").click()
        await expect(page.locator("#toast")).to_have_text(re.compile(r"^已复制 \d+\.\d KB$"))
        assert await page.evaluate("navigator.clipboard.readText()") == lines
        await heads.first.click()
        await expect(heads.first).to_have_attribute("aria-expanded", "false")

        # Live turn: 正在处理… until the first row; the card at the live end is open.
        now = page.locator(f'.turn[data-turn="{live}"]')
        await expect(now.locator(".a.pending")).to_have_text("正在处理…")
        a = {**TOOL, "id": "a", "status": "completed", "arguments": "ls", "output": "x"}
        store.progress(live, answer="", trace=[a])
        await expect(now.locator(".proc-head")).to_have_attribute("aria-expanded", "true")
        await expect(now.locator(".a.pending")).to_have_count(0)
        b = {**TOOL, "id": "b", "status": "running", "arguments": "make", "output": "第一段"}
        store.progress(live, answer="", trace=[a, {**STEP, "id": "m", "output": "接着编译"}, b])
        cards = now.locator(".proc")
        await expanded(cards.locator(".proc-head"), "false", "true")
        await expect(cards.nth(1).locator(".proc-live")).to_have_text("运行中")
        # An open detail and a focused row stay through live updates; a card the reader opened
        # stays open.
        await cards.nth(1).locator(".tl-row").click()
        await cards.first.locator(".proc-head").click()
        await now.locator(".tl-row[data-status=running]").evaluate(
            "r => { window.keptRow = r; r.focus() }"
        )
        store.progress(
            live,
            answer="",
            trace=[a, {**STEP, "id": "m", "output": "接着编译"}, {**b, "output": "第一段\n第二段"}],
        )
        await expect(now.locator(".tl-detail .td-out")).to_have_text("第一段\n第二段")
        await expect(now.locator(".tl-detail .td-k").last).to_contain_text("输出（进行中）")
        assert await page.evaluate(
            "window.keptRow === document.activeElement && window.keptRow.isConnected"
        )
        await expanded(cards.locator(".proc-head"), "true", "true")
        # When the turn ends the reader's choices stay, here and in the finished turn above,
        # through the full repaint: the live card with the row the reader opened stays open.
        store.finish(
            live,
            "completed",
            answer="好",
            trace=[a, {**STEP, "id": "m", "output": "接着编译"}, {**b, "status": "completed"}],
        )
        await expect(page.locator(".turn.live")).to_have_count(0)
        await expanded(cards.locator(".proc-head"), "true", "true")
        await expanded(heads, "false", "true")
        await expect(turn.locator(".tl-detail .td-out")).to_contain_text("PASSED case[2000]")
        await page.set_viewport_size({"width": 390, "height": 844})
        assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        assert await page.locator("#thread").evaluate("el => el.scrollWidth <= el.clientWidth")
    finally:
        store.close()


async def test_detail_fields(page, paths, console):
    """An open row shows all its call carried: a view may lay a value out for reading, and
    every field it does not lay out follows it, null ones too. Numbers keep their digits, an
    empty change list says so, a long path keeps its file name, and heads and rows name what
    they open."""
    api = await api_for(page, console)
    aid = (await api("agent/create", name="Fields"))["agent_id"]
    mcp = {"kind": "mcpToolCall", "server": "db", "tool": "query", "status": "completed"}
    asked = {**mcp, "id": "q1", "output": "好"}
    asked["arguments"] = json.dumps({"output": "摘要", "filter": {"lang": "py", "depth": 2}})
    big = 12345678901234567890
    result = {"content": [{"type": "text", "text": "共 2 条"}], "_meta": None}
    result["structuredContent"] = {"ids": [big]}
    answered = {**mcp, "id": "q2", "arguments": "{}", "output": json.dumps(result)}
    # AGY entries carry no kind; the title names the call.
    line = {"CommandLine": "pytest -q", "Cwd": "/work/app", "WaitMsBeforeAsync": 500}
    run = {"tool": "Run pytest", "id": "c1", "server": "", "status": "completed"}
    run |= {"arguments": json.dumps(line), "output": json.dumps({"output": "ok", "exit_code": 0})}
    error = {"code": "E_RUN", "detail": {"signal": "TERM"}}
    broke = {"output": "FAILED x\r\n", "exit_code": 1, "error": error}
    bad = {"tool": "Run make", "id": "c2", "server": "", "status": "failed"}
    bad |= {"arguments": json.dumps({"CommandLine": "make"}), "output": json.dumps(broke)}
    none = {"kind": "fileChange", "id": "f1", "tool": "fileChange", "status": "completed"}
    none |= {"arguments": "", "output": "[]"}
    deep = "src/" + "/".join(f"level{i:02d}" for i in range(30)) + "/target_file.py"
    read = {"tool": f"File {deep}", "id": "r1", "server": "", "status": "completed"}
    read |= {"arguments": json.dumps({"Path": deep}), "output": "x"}
    store = Sessions(paths)
    try:
        trace = [asked, answered, run, bad, none, read]
        done = finished(store, aid, "查", "好", trace=trace)
        await page.goto(console)
        turn = page.locator(f'.turn[data-turn="{done}"]')
        head = turn.locator(".proc-head")
        body = turn.locator(".proc-body")
        assert await head.get_attribute("aria-controls") == await body.get_attribute("id")
        await head.click()
        rows = turn.locator(".tl-row")
        detail = turn.locator(".tl-detail")
        shown = "e => e.innerText"

        async def opened(i):
            await rows.nth(i).click()
            await expect(rows.nth(i)).to_have_attribute("aria-expanded", "true")
            owned = await rows.nth(i).get_attribute("aria-controls")
            assert owned == await detail.get_attribute("id"), owned

        await opened(0)
        indented = json.dumps(json.loads(asked["arguments"]), ensure_ascii=False, indent=2)
        assert await detail.locator(".td-in").evaluate(shown) == indented
        await opened(1)
        rest = '_meta: null\nstructuredContent: {\n  "ids": [\n    ' + str(big) + "\n  ]\n}"
        assert await detail.locator(".td-out").evaluate(shown) == "共 2 条\n\n" + rest
        # A null field shows as it came (decision #23).
        await expect(detail.locator(".td-out")).to_contain_text("_meta: null")
        await opened(2)
        await expect(detail.locator(".td-head")).to_contain_text("命令")
        command = "pytest -q\n\nCwd: /work/app\nWaitMsBeforeAsync: 500"
        assert await detail.locator(".td-in").evaluate(shown) == command
        assert await detail.locator(".td-out").evaluate(shown) == "ok\n\nexit_code: 0"
        await opened(3)
        await expect(detail.locator(".td-k").last).to_contain_text("错误")
        nested = json.dumps(error, indent=2)
        failure = f"FAILED x\n\nexit_code: 1\nerror: {nested}"
        assert await detail.locator(".td-out").evaluate(shown) == failure
        await opened(4)
        await expect(detail.locator(".td-empty")).to_have_text("没有改动")
        await expect(detail.locator(".td-k")).to_have_count(0)
        # The JS keeps a path's end; CSS fits it from the left.
        path = rows.nth(5).locator(".tl-arg")
        assert (await path.text_content()).endswith("/target_file.py")
        assert (await rows.nth(5).get_attribute("title")).endswith("/target_file.py")
        assert await path.evaluate("e => e.scrollWidth > e.clientWidth")
    finally:
        store.close()


async def test_reply_details_stay_open(page, paths, console):
    """Markdown details the reader opened stay open by their key: in a finished reply and in
    the running one, through live updates that change them and through the full repaint when
    the turn ends."""
    api = await api_for(page, console)
    aid = (await api("agent/create", name="Folds"))["agent_id"]
    fold = "<details><summary>{}</summary>\n\n{}\n\n</details>"
    store = Sessions(paths)
    try:
        finished(store, aid, "旧", fold.format("旧的", "旧内容"))
        with store.write():
            live = store.reserve(aid, "新", "send", source="console")
        store.progress(live, answer=fold.format("新的", "第一行"), trace=[])
        await page.goto(console)
        folds = page.locator(".turn .a.md details")
        await expect(folds).to_have_count(2)
        for summary in await folds.locator("summary").all():
            await summary.click()
        state = "() => [...document.querySelectorAll('.turn .a.md details')].map((d) => d.open)"
        assert await page.evaluate(state) == [True, True]
        store.progress(live, answer=fold.format("新的", "第一行\n\n第二行"), trace=[])
        await expect(folds.last).to_contain_text("第二行")
        assert await page.evaluate(state) == [True, True]
        store.finish(live, "completed", answer=fold.format("新的", "第一行\n\n第二行\n\n完"))
        await expect(page.locator(".turn.live")).to_have_count(0)
        await expect(folds.last).to_contain_text("完")
        assert await page.evaluate(state) == [True, True]
    finally:
        store.close()


async def test_output_keeps_reading_place(page, paths, console):
    """A growing command output is patched in place: its box keeps the focus, follows its end
    only while the reader is there, and keeps the reading place otherwise. Past the cut, a box
    at its end shows its first and last lines; one the reader is inside stays whole."""
    api = await api_for(page, console)
    aid = (await api("agent/create", name="Reader"))["agent_id"]
    store = Sessions(paths)
    sizes = {"c": 300, "d": 390}

    def command(key, n, status="running"):
        output = "\n".join(f"{key} {i:03d}" for i in range(n))
        return {**TOOL, "id": key, "status": status, "arguments": key, "output": output}

    def grow(**more):
        sizes.update(more)
        store.progress(live, answer="", trace=[command(k, n) for k, n in sizes.items()])

    try:
        with store.write():
            live = store.reserve(aid, "跑", "send", source="console")
        grow()
        await page.goto(console)
        turn = page.locator(f'.turn[data-turn="{live}"]')
        rows = turn.locator(".tl-row")
        await rows.first.click()
        out = turn.locator(".tl-detail .td-out")
        await expect(out).to_contain_text("c 299")
        place = """o => [o === window.box, o === document.activeElement, o.scrollTop,
          o.scrollHeight - o.scrollTop - o.clientHeight < 24]"""
        await out.evaluate("o => { window.box = o; o.focus() }")
        # At its end: it stays there.
        assert (await out.evaluate(place))[3]
        grow(c=301)
        await expect(out).to_contain_text("c 300")
        kept = await out.evaluate(place)
        assert kept[:2] == [True, True] and kept[3], kept
        # Scrolled up by hand: the place stays.
        await out.evaluate("o => { o.scrollTop = 1500 }")
        grow(c=302)
        await expect(out).to_contain_text("c 301")
        assert await out.evaluate(place) == [True, True, 1500, False]
        # Reading line 275 while the output grows past the cut (400 lines): nothing is cut
        # away, the place stays.
        await out.evaluate("o => { o.scrollTop = 275 * 19.2 }")
        top = await out.evaluate("o => o.scrollTop")
        grow(c=401)
        await expect(out).to_contain_text("c 400")
        await expect(out.locator(".td-gap")).to_have_count(0)
        assert await out.evaluate(place) == [True, True, top, False]
        # At its end when it grows past the cut: the first and last lines, still at the end.
        await rows.nth(1).click()
        await expect(out).to_contain_text("d 389")
        await out.evaluate("o => { window.box = o; o.focus() }")
        grow(d=450)
        await expect(out.locator(".td-gap")).to_have_text("中间 250 行未显示")
        kept = await out.evaluate(place)
        assert kept[:2] == [True, True] and kept[3], kept
        # The buttons above it keep the focus too, while the counts and the status beside
        # them change.
        detail = turn.locator(".tl-detail")
        focused = "b => { window.button = b; b.focus() }"
        same = "() => window.button === document.activeElement && window.button.isConnected"
        await detail.get_by_role("button", name="显示全部").evaluate(focused)
        grow(d=470)
        await expect(detail.locator(".td-size")).to_contain_text("470 行")
        assert await page.evaluate(same)
        await detail.get_by_role("button", name="复制全部结果").evaluate(focused)
        trace = [command("c", 402), command("d", 470, "completed")]
        store.progress(live, answer="", trace=trace)
        await expect(detail.locator(".td-status")).to_have_text("完成")
        assert await page.evaluate(same)
    finally:
        store.close()


async def test_opened_row_stays_in_view(page, paths, console):
    """Opening a row in a live card keeps that row and its input in view: only live updates
    move a card to its end, a reader's click never does."""
    api = await api_for(page, console)
    aid = (await api("agent/create", name="Keys"))["agent_id"]
    store = Sessions(paths)
    fifty = "\n".join(f"out {i}" for i in range(50))
    calls = [
        {**TOOL, "id": f"c{i}", "status": "completed", "arguments": f"step {i}"} for i in range(10)
    ]
    calls = [{**c, "output": fifty if i == 0 else "ok"} for i, c in enumerate(calls)]
    try:
        with store.write():
            live = store.reserve(aid, "跑", "send", source="console")
        store.progress(live, answer="", trace=calls)
        await page.set_viewport_size({"width": 1280, "height": 600})
        await page.goto(console)
        turn = page.locator(f'.turn[data-turn="{live}"]')
        body = turn.locator(".proc.live .proc-body")
        first = turn.locator(".tl-row").first
        await expect(turn.locator(".tl-row")).to_have_count(10)
        seen = """b => {
          const box = b.getBoundingClientRect()
          const row = b.querySelector('.tl-row').getBoundingClientRect()
          const input = b.querySelector('.tl-detail .td-in').getBoundingClientRect()
          return [b.scrollTop, row.top >= box.top && row.bottom <= box.bottom,
                  input.top >= box.top && input.bottom <= box.bottom]
        }"""
        await first.focus()
        before = await body.evaluate("b => b.scrollTop")
        await page.keyboard.press("Enter")
        await expect(turn.locator(".tl-detail .td-out")).to_contain_text("out 49")
        assert await body.evaluate(seen) == [before, True, True]
        await expect(first).to_be_focused()
        # A live update that adds a call leaves the reader's place alone.
        more = {**TOOL, "id": "c10", "status": "running", "arguments": "step 10", "output": ""}
        store.progress(live, answer="", trace=[*calls, more])
        await expect(turn.locator(".tl-row")).to_have_count(11)
        assert await body.evaluate(seen) == [before, True, True]
    finally:
        store.close()


async def test_long_diff_cut(page, paths, console):
    """Diffs follow the same cut as long text, each part with its own 显示全部: a file change
    and an AGY edit's input."""
    api = await api_for(page, console)
    aid = (await api("agent/create", name="Differ"))["agent_id"]
    diff = "\n".join(["@@ -0,0 +1,29999 @@", *(f"+row {i}" for i in range(29999))])
    files = [{"path": "big.txt", "kind": {"type": "add"}, "diff": diff}]
    change = {"kind": "fileChange", "id": "f1", "tool": "fileChange", "status": "completed"}
    change |= {"arguments": "", "output": json.dumps(files)}
    edit = {"Path": "src/a.py", "Target": "old", "Replacement": "\n".join(map(str, range(500)))}
    agy = {"tool": "File src/a.py", "id": "e1", "server": "", "status": "completed"}
    agy |= {"arguments": json.dumps(edit), "output": "Edited"}
    store = Sessions(paths)
    try:
        done = finished(store, aid, "改", "好", trace=[change, agy])
        await page.goto(console)
        turn = page.locator(f'.turn[data-turn="{done}"]')
        await turn.locator(".proc-head").click()
        rows = turn.locator(".tl-row")
        detail = turn.locator(".tl-detail")
        await rows.first.click()
        await expect(detail.locator(".df-kind")).to_have_text("新建")
        lines = detail.locator(".df-line")
        await expect(lines).to_have_count(200)
        await expect(detail.locator(".df-body .td-gap")).to_have_text("中间 29,800 行未显示")
        await detail.get_by_role("button", name="显示全部").click()
        await expect(lines).to_have_count(30000)
        await expect(detail.locator(".df-body")).to_be_focused()
        await expect(lines.last).to_have_text("+row 29998")
        await rows.nth(1).click()
        await expect(detail.locator(".td-k").first).to_contain_text("输入")
        await expect(lines).to_have_count(200)
        await expect(detail.locator(".td-gap")).to_have_text("中间 301 行未显示")
        await detail.locator(".td-k").first.get_by_role("button", name="显示全部").click()
        await expect(lines).to_have_count(501)
        await expect(detail.locator(".df-body")).to_be_focused()
        await expect(detail.locator(".td-out")).to_have_text("Edited")
    finally:
        store.close()


async def test_opened_row_keeps_card(page, paths, console):
    """When a turn ends, its live card closes, unless the reader opened a row in it: then the
    card stays open with its detail, and the focus stays where it was."""
    api = await api_for(page, console)
    aid = (await api("agent/create", name="Keeper"))["agent_id"]
    store = Sessions(paths)

    def call(status):
        return {**TOOL, "id": "c", "status": status, "arguments": "make", "output": "编译中"}

    try:
        with store.write():
            first = store.reserve(aid, "一", "send", source="console")
        store.progress(first, answer="", trace=[call("running")])
        await page.goto(console)
        turn = page.locator(f'.turn[data-turn="{first}"]')
        await expect(turn.locator(".proc-head")).to_have_attribute("aria-expanded", "true")
        # Nothing opened: the card closes when the turn ends.
        store.finish(first, "completed", answer="好", trace=[call("completed")])
        await expect(page.locator(".turn.live")).to_have_count(0)
        await expect(turn.locator(".proc-head")).to_have_attribute("aria-expanded", "false")

        with store.write():
            second = store.reserve(aid, "二", "send", source="console")
        store.progress(second, answer="", trace=[call("running")])
        turn = page.locator(f'.turn[data-turn="{second}"]')
        await turn.locator(".tl-row").click()
        out = turn.locator(".tl-detail .td-out")
        await out.evaluate("o => { window.box = o; o.focus() }")
        store.finish(second, "completed", answer="好", trace=[call("completed")])
        await expect(page.locator(".turn.live")).to_have_count(0)
        await expect(turn.locator(".proc-head")).to_have_attribute("aria-expanded", "true")
        await expect(turn.locator(".tl-detail .td-status")).to_have_text("完成")
        assert await page.evaluate(
            "window.box === document.activeElement && window.box.isConnected"
        )
    finally:
        store.close()


async def test_full_output_stays_at_end(page, paths, console):
    """A result box at its end stays there with long wrapped lines, on a phone and a desktop:
    when a long output first opens, after 显示全部, and after one more line."""
    api = await api_for(page, console)
    aid = (await api("agent/create", name="Ender"))["agent_id"]
    store = Sessions(paths)
    wide = "x" * 90

    def command(key, n):
        output = "\n".join(f"line {i} {wide} END" for i in range(n))
        return {**TOOL, "id": key, "status": "running", "arguments": key, "output": output}

    # Distance from the end once layout has settled (two frames).
    end = """o => new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(
      () => r(o.scrollHeight - o.scrollTop - o.clientHeight))))"""
    try:
        with store.write():
            live = store.reserve(aid, "跑", "send", source="console")
        n = 4220
        store.progress(live, answer="", trace=[command("big", n), command("mid", 300)])
        for size in ({"width": 390, "height": 844}, {"width": 1280, "height": 820}):
            await page.set_viewport_size(size)
            await page.goto(console)
            turn = page.locator(f'.turn[data-turn="{live}"]')
            out = turn.locator(".tl-detail .td-out")
            await turn.locator(".tl-row").nth(1).click()
            await expect(out).to_contain_text("line 299 ")
            assert await out.evaluate(end) < 24, size
            await turn.locator(".tl-row").first.click()
            await expect(out.locator(".td-gap")).to_be_visible()
            assert await out.evaluate(end) < 24, size
            await turn.locator(".tl-detail").get_by_role("button", name="显示全部").click()
            await expect(out).to_contain_text("line 2000 ")
            assert await out.evaluate(end) < 24, size
            n += 1
            store.progress(live, answer="", trace=[command("big", n), command("mid", 300)])
            await expect(out).to_contain_text(f"line {n - 1} ")
            assert await out.evaluate(end) < 24, size
    finally:
        store.close()


async def test_move_path_fits(page, paths, console):
    """On a phone a file change's head wraps: its path, the kind of change with the path it
    moved to, and its counts all show in full."""
    api = await api_for(page, console)
    aid = (await api("agent/create", name="Mover"))["agent_id"]
    moved = "src/agent_hub/web/components/process/renamed_process_card.js"
    kind = {"type": "update", "move_path": moved}
    files = [{"path": "src/agent_hub/web/old.js", "kind": kind, "diff": "@@ -1 +1 @@\n-a\n+abc"}]
    change = {"kind": "fileChange", "id": "f1", "tool": "fileChange", "status": "completed"}
    change |= {"arguments": "", "output": json.dumps(files)}
    store = Sessions(paths)
    try:
        done = finished(store, aid, "改", "好", trace=[change])
        await page.set_viewport_size({"width": 390, "height": 844})
        await page.goto(console)
        turn = page.locator(f'.turn[data-turn="{done}"]')
        await turn.locator(".proc-head").click()
        await turn.locator(".tl-row").click()
        head = turn.locator(".df-head")
        await expect(head.locator(".df-kind")).to_have_text(f"修改 → {moved}")
        await expect(head.locator(".df-path")).to_have_text("src/agent_hub/web/old.js")
        await expect(head.locator(".tl-stat")).to_have_text("+1 −1")
        fits = """h => {
          const box = h.getBoundingClientRect()
          return [...h.children].map((c) => {
            const r = c.getBoundingClientRect()
            return r.width > 0 && r.left >= box.left - 1 && r.right <= box.right + 1 &&
              c.scrollWidth <= c.clientWidth + 1
          })
        }"""
        assert await head.evaluate(fits) == [True, True, True]
    finally:
        store.close()


async def test_blocks_keep_code_points(page, paths, console):
    """Long lines split into blocks, and the first and last part of a cut line, never split a
    character: a CJK character and an emoji at the edges stay whole."""
    api = await api_for(page, console)
    aid = (await api("agent/create", name="Splitter"))["agent_id"]
    # Blocks hold 20 000 UTF-16 units: 𠀀 sits across the first edge, 😀 across the second.
    whole = "a" * 19999 + "𠀀" + "b" * 19997 + "😀" + "c" * 10
    # A cut line keeps its first 40 000 and last 16 000 units; an emoji sits across each edge.
    cut = "x" * 39999 + "😀" + "y" * 300000 + "😀" + "z" * 15999
    calls = [
        {**TOOL, "id": "w", "status": "completed", "arguments": "w", "output": whole},
        {**TOOL, "id": "c", "status": "completed", "arguments": "c", "output": cut},
    ]
    store = Sessions(paths)
    try:
        done = finished(store, aid, "长", "好", trace=calls)
        await page.goto(console)
        turn = page.locator(f'.turn[data-turn="{done}"]')
        await turn.locator(".proc-head").click()
        out = turn.locator(".tl-detail .td-out")
        lone = "/[\\uD800-\\uDBFF](?![\\uDC00-\\uDFFF])|(?<![\\uD800-\\uDBFF])[\\uDC00-\\uDFFF]/"
        check = f"""(o, text) => {{
          const parts = [...o.querySelectorAll('pre')].map((p) => p.textContent)
          return [parts.length, parts.some((p) => {lone}.test(p)), parts.join('') === text]
        }}"""
        await turn.locator(".tl-row").first.click()
        await expect(out).to_contain_text("ccc")
        assert await out.evaluate(check, whole) == [3, False, True]
        await turn.locator(".tl-row").nth(1).click()
        await expect(out.locator(".td-gap")).to_be_visible()
        shown = "x" * 39999 + "😀" + "z" * 15999
        assert await out.evaluate(check, shown) == [2, False, True]
    finally:
        store.close()


async def test_whole_output_at_turn_end(page, paths, console):
    """The full repaint when a turn ends also keeps a result the reader is inside whole."""
    api = await api_for(page, console)
    aid = (await api("agent/create", name="Ending"))["agent_id"]
    store = Sessions(paths)

    def command(n, status="running"):
        output = "\n".join(f"c {i:03d}" for i in range(n))
        return {**TOOL, "id": "c", "status": status, "arguments": "c", "output": output}

    # Only the full refresh sees the end: live requests for the turn fail.
    async def full_only(route):
        if json.loads(route.request.post_data)["params"].get("turn_id"):
            await route.abort()
        else:
            await route.continue_()

    try:
        with store.write():
            live = store.reserve(aid, "跑", "send", source="console")
        store.progress(live, answer="", trace=[command(300)])
        await page.goto(console)
        turn = page.locator(f'.turn[data-turn="{live}"]')
        await turn.locator(".tl-row").click()
        out = turn.locator(".tl-detail .td-out")
        await expect(out).to_contain_text("c 299")
        await out.evaluate("o => { o.scrollTop = 275 * 19.2 }")
        top = await out.evaluate("o => o.scrollTop")
        await page.route("**/api/agent/messages", full_only)
        store.finish(live, "completed", answer="好", trace=[command(450, "completed")])
        await expect(page.locator(".turn.live")).to_have_count(0)
        await expect(out).to_contain_text("c 449")
        await expect(out.locator(".td-gap")).to_have_count(0)
        assert await out.evaluate("o => o.scrollTop") == top
    finally:
        store.close()


async def test_wrapped_output_keeps_place(page, paths, console):
    """Wrapped output growing past a block edge (399, 400, 401 lines) keeps the lines the
    reader is looking at where they are, on a phone and a desktop: the block that turns far
    keeps its laid-out height, so neither the lines in view nor the scroll position move."""
    api = await api_for(page, console)
    aid = (await api("agent/create", name="Wrapper"))["agent_id"]
    store = Sessions(paths)

    def command(n):
        output = "\n".join(f"L{i:03d} " + "x" * 92 for i in range(n))
        return {**TOOL, "id": "c", "status": "running", "arguments": "c", "output": output}

    # The numbers of the first and last lines shown in the box, once layout has settled.
    shown = """o => new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(() => {
      const box = o.getBoundingClientRect()
      const at = (y) => {
        const r = document.caretRangeFromPoint(box.left + 14, y)
        const text = r.startContainer.data || ''
        const start = text.lastIndexOf('\\n', r.startOffset - 1) + 1
        return Number(/^L(\\d+)/.exec(text.slice(start))?.[1] ?? -1)
      }
      done([at(box.top + 8), at(box.bottom - 12), Math.round(o.scrollTop)])
    })))"""
    to275 = """o => {
      for (const pre of o.querySelectorAll('pre')) {
        const i = pre.firstChild.data.indexOf('L275 ')
        if (i < 0) continue
        const r = document.createRange()
        r.setStart(pre.firstChild, i)
        r.setEnd(pre.firstChild, i + 1)
        o.scrollTop += r.getBoundingClientRect().top - o.getBoundingClientRect().top - 6
      }
    }"""
    try:
        for size in ({"width": 390, "height": 844}, {"width": 1280, "height": 820}):
            with store.write():
                live = store.reserve(aid, "跑", "send", source="console")
            store.progress(live, answer="", trace=[command(399)])
            await page.set_viewport_size(size)
            await page.goto(console)
            turn = page.locator(f'.turn[data-turn="{live}"]')
            await turn.locator(".tl-row").click()
            out = turn.locator(".tl-detail .td-out")
            await expect(out).to_contain_text("L398 ")
            await out.scroll_into_view_if_needed()
            await out.evaluate(to275)
            before = await out.evaluate(shown)
            assert before[0] in (274, 275), (size, before)
            for n in (400, 401):
                store.progress(live, answer="", trace=[command(n)])
                await expect(out).to_contain_text(f"L{n - 1:03d} ")
                await out.scroll_into_view_if_needed()
                assert await out.evaluate(shown) == before, (size, n)
            store.finish(live, "completed", answer="好")
            await expect(page.locator(".turn.live")).to_have_count(0)
    finally:
        store.close()


def history(store, aid, n, **parts):
    """`n` finished turns, a minute apart and older than any turn a test adds later."""
    base = datetime.now(UTC) - timedelta(days=1)
    ids = []
    for i in range(n):
        prompt = parts.get("prompt", "第 {i} 轮").format(i=i)
        tid = finished(
            store,
            aid,
            prompt,
            parts.get("answer", "回复 {i}").format(i=i),
            trace=parts.get("trace"),
        )
        stamp = (base + timedelta(minutes=i)).isoformat()
        store.db.execute("UPDATE turns SET created_at=? WHERE turn_id=?", (stamp, tid))
        ids.append(tid)
    return ids


def messages_asked(page):
    """The params of every agent/messages request from now on."""
    asked = []
    page.on(
        "request",
        lambda r: (
            r.url.endswith("/api/agent/messages")
            and asked.append(json.loads(r.post_data)["params"])
        ),
    )
    return asked


async def test_idle_refresh_is_light(page, paths, console):
    """While nothing changes, a refresh asks for the last turn only, without its trace. A change
    brings back the turns shown, and any new one."""
    api = await api_for(page, console)
    aid = (await api("agent/create", name="Quiet"))["agent_id"]
    store = Sessions(paths)
    try:
        big = {
            **TOOL,
            "id": "t",
            "status": "completed",
            "arguments": "cat",
            "output": "x" * 200_000,
        }
        history(store, aid, 3, trace=[big])
        asked = messages_asked(page)
        await page.goto(console)
        await expect(page.locator(".turn")).to_have_count(3)
        # One turn more than the window is asked for, so a short session offers no earlier turns.
        assert asked[0] == {"agent_id": aid, "session_id": asked[0]["session_id"], "limit": 21}
        await expect(page.locator(".earlier")).to_have_count(0)
        async with page.expect_response(lambda r: r.url.endswith("/api/agent/messages")) as got:
            pass
        assert asked[-1]["limit"] == 1 and asked[-1]["include_trace"] is False
        assert len(await (await got.value).body()) < 2000
        finished(store, aid, "新的一轮", "新回复")
        await expect(page.locator(".turn")).to_have_count(4)
        assert asked[-1]["limit"] == 5 and "include_trace" not in asked[-1]
    finally:
        store.close()


async def test_earlier_turns(page, paths, console):
    """A session opens with its newest 20 turns. 显示更早的 20 轮 adds earlier ones above, the turn
    in view stays where it is, and a refresh keeps every turn shown."""
    api = await api_for(page, console)
    aid = (await api("agent/create", name="Long"))["agent_id"]
    store = Sessions(paths)
    try:
        ids = history(store, aid, 45, answer="回复 {i}\n\n" + "说明。" * 40)
        await page.goto(console)
        turns = page.locator("#thread .turn")
        await expect(turns).to_have_count(20)
        await expect(turns.first).to_have_attribute("data-turn", ids[25])
        more = page.get_by_role("button", name="显示更早的 20 轮")

        # A failed load says why and offers a retry; the shown turns stay.
        async def fail(route):
            if json.loads(route.request.post_data)["params"].get("limit") == 41:
                await route.fulfill(json={"status": "error", "error": {"message": "暂时不可用"}})
            else:
                await route.continue_()

        await page.route("**/api/agent/messages", fail)
        await more.click()
        await expect(page.locator(".earlier.error")).to_contain_text(
            "更早的对话加载失败：暂时不可用"
        )
        await expect(turns).to_have_count(20)
        await page.unroute("**/api/agent/messages", fail)
        await page.locator("#thread").evaluate("t => { t.scrollTop = 0 }")
        first = page.locator(f'.turn[data-turn="{ids[25]}"]')
        top = (await first.bounding_box())["y"]
        await page.get_by_role("button", name="重试").click()
        await expect(turns).to_have_count(40)
        assert abs((await first.bounding_box())["y"] - top) <= 1
        await expect(more).to_be_focused()
        await page.keyboard.press("Enter")
        await expect(turns).to_have_count(45)
        await expect(turns.first).to_have_attribute("data-turn", ids[0])
        await expect(page.locator(".earlier")).to_have_count(0)
        # New turns, more than the refresh leaves room for: every earlier turn shown stays.
        for i in range(3):
            finished(store, aid, f"新的一轮 {i}", "新回复")
        await expect(turns).to_have_count(48)
        await expect(turns.first).to_have_attribute("data-turn", ids[0])
    finally:
        store.close()


LONG_REPLY = (
    "\n\n".join(f"第 {i} 段：处理结果与说明。" for i in range(60))
    + "\n\n[详情](https://example.com/end)"
)
LONG_ASK = "\n".join(f"第 {i} 行要求" for i in range(20))
LONG_NOTE = "\n\n".join(f"中途说明 {i}" for i in range(30))


async def test_long_messages_fold(page, paths, console):
    """Over their limit, replies show 320px, process messages 160px, prompts 5 lines; the
    newest reply stays open. Focus moving into the hidden part opens it."""
    api = await api_for(page, console)
    aid = (await api("agent/create", name="Folder"))["agent_id"]
    store = Sessions(paths)
    try:
        note = {**STEP, "id": "n1", "arguments": "", "output": LONG_NOTE}
        tool = {**TOOL, "id": "c1", "status": "completed", "arguments": "ls", "output": "a"}
        old = history(store, aid, 1, prompt=LONG_ASK, answer=LONG_REPLY, trace=[note, tool])[0]
        middle = "\n\n".join(
            "这是一段中等长度的说明文字，用来检查宽度变化后的折叠判断。" for _ in range(12)
        )
        short = finished(store, aid, "短", middle)
        newest = finished(store, aid, "最后", LONG_REPLY)
        await page.goto(console)
        turn = page.locator(f'.turn[data-turn="{old}"]')
        answer, ask = turn.locator(".a.md[data-part=answer]"), turn.locator(".q")
        await expect(answer).to_have_class(re.compile(r"\bfolded\b"))
        bar = turn.locator('[data-part="answer/fold"]')
        await expect(bar).to_have_text(f"展开全文共 {len(LONG_REPLY):,} 字")
        await expect(bar).to_have_attribute("aria-expanded", "false")
        assert (await answer.bounding_box())["height"] == 320
        heights = await ask.evaluate(
            "q => [q.clientHeight - 12, parseFloat(getComputedStyle(q).lineHeight)]"
        )
        assert abs(heights[0] - 5 * heights[1]) < 2, heights
        await expect(turn.locator('[data-part="ask/fold"]')).to_have_text(
            f"展开全文共 {len(LONG_ASK)} 字"
        )
        assert (await turn.locator(".tl-note").bounding_box())["height"] == 160
        await expect(page.locator(f'.turn[data-turn="{short}"] .fold-bar')).to_have_count(0)
        last = page.locator(f'.turn[data-turn="{newest}"]')
        await expect(last.locator(".a.md")).not_to_have_class(re.compile(r"\bfolded\b"))
        await expect(last.locator('[data-part="answer/fold"]')).to_have_text("收起")
        # The link at the end of the closed reply is hidden; focusing it opens the reply.
        await answer.get_by_role("link", name="详情").focus()
        await expect(bar).to_have_attribute("aria-expanded", "true")
        await expect(answer.get_by_role("link", name="详情")).to_be_focused()
        # A narrower thread measures again: the middle reply is now over its limit.
        await page.set_viewport_size({"width": 390, "height": 844})
        await expect(page.locator(f'.turn[data-turn="{short}"] .a.md.folded')).to_have_count(1)
        assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    finally:
        store.close()


async def test_fold_choice_holds(page, paths, console):
    """The reader opens and closes a long message by keyboard. The bar keeps the focus, the
    message or the bar keeps its place, and the choice holds through refreshes."""
    api = await api_for(page, console)
    aid = (await api("agent/create", name="Chooser"))["agent_id"]
    store = Sessions(paths)
    try:
        old = history(store, aid, 1, answer=LONG_REPLY)[0]
        newest = finished(store, aid, "下一轮", LONG_REPLY)
        await page.goto(console)
        turn = page.locator(f'.turn[data-turn="{old}"]')
        answer = turn.locator(".a.md[data-part=answer]")
        bar = turn.locator('[data-part="answer/fold"]')
        await bar.focus()
        top = (await answer.bounding_box())["y"]
        await page.keyboard.press("Enter")
        await expect(bar).to_have_attribute("aria-expanded", "true")
        await expect(answer).not_to_have_class(re.compile(r"\bfolded\b"))
        await expect(bar).to_be_focused()
        assert abs((await answer.bounding_box())["y"] - top) <= 1
        # A refresh repaints the thread; the reply stays open and the bar keeps the focus.
        finished(store, aid, "再一轮", "好")
        await expect(page.locator("#thread .turn")).to_have_count(3)
        await expect(bar).to_have_attribute("aria-expanded", "true")
        await expect(bar).to_be_focused()
        # The reply that was newest stays open, as the reader saw it.
        await expect(
            page.locator(f'.turn[data-turn="{newest}"] [data-part="answer/fold"]')
        ).to_have_text("收起")
        await bar.scroll_into_view_if_needed()
        below = (await bar.bounding_box())["y"]
        await page.keyboard.press("Space")
        await expect(answer).to_have_class(re.compile(r"\bfolded\b"))
        await expect(bar).to_be_focused()
        assert abs((await bar.bounding_box())["y"] - below) <= 1
    finally:
        store.close()


async def test_watched_reply_stays_open(page, paths, console):
    """A turn the reader saw running stays open after it ends, its long prompt too, also once a
    newer turn exists."""
    api = await api_for(page, console)
    aid = (await api("agent/create", name="Watcher"))["agent_id"]
    store = Sessions(paths)
    try:
        with store.write():
            live = store.reserve(aid, LONG_ASK, "send", source="console")
        store.progress(live, answer=LONG_REPLY, trace=[])
        await page.goto(console)
        # A running reply never folds, however long.
        await expect(page.locator(".turn.live .a.md")).to_contain_text("第 59 段")
        await expect(page.locator(".turn.live .fold-bar")).to_have_count(0)
        store.finish(live, "completed", answer=LONG_REPLY)
        await expect(page.locator(".turn.live")).to_have_count(0)
        finished(store, aid, "下一轮", "好")
        await expect(page.locator("#thread .turn")).to_have_count(2)
        turn = page.locator(f'.turn[data-turn="{live}"]')
        await expect(turn.locator('[data-part="answer/fold"]')).to_have_text("收起")
        await expect(turn.locator(".a.md")).not_to_have_class(re.compile(r"\bfolded\b"))
        await expect(turn.locator('[data-part="ask/fold"]')).to_have_text("收起")
    finally:
        store.close()


async def test_closed_cards_hold_no_rows(page, paths, console):
    """A closed process card counts its calls and failures but holds no rows."""
    api = await api_for(page, console)
    aid = (await api("agent/create", name="Cards"))["agent_id"]
    store = Sessions(paths)
    try:
        calls = [
            {
                **TOOL,
                "id": f"c{i}",
                "status": "failed" if i == 1 else "completed",
                "arguments": f"run {i}",
                "output": "ok",
            }
            for i in range(3)
        ]
        done = finished(store, aid, "跑三次", "好", trace=calls)
        await page.goto(console)
        turn = page.locator(f'.turn[data-turn="{done}"]')
        head = turn.locator(".proc-head")
        await expect(head).to_have_text(re.compile(r"^\s*执行过程\s*工具 3\s*1 失败\s*$"))
        await expect(turn.locator(".tl-row")).to_have_count(0)
        await head.click()
        await expect(turn.locator(".tl-row")).to_have_count(3)
        await head.click()
        await expect(turn.locator(".tl-row")).to_have_count(0)
        await expect(head).to_be_focused()
    finally:
        store.close()


MEDIUM = "\n\n".join(
    f"第 {i} 段："
    + "这是一段中等长度的说明文字，用来检查窗口宽度变化后的折叠判断是否仍然正确。" * 2
    for i in range(9)
)


async def test_fold_follows_width(page, paths, console):
    """Untouched replies are measured again at a new width: narrower they fold, wider they open."""
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    api = await api_for(page, console)
    aid = (await api("agent/create", name="Widths"))["agent_id"]
    store = Sessions(paths)
    try:
        history(store, aid, 12, answer=MEDIUM)
        await page.goto(console)
        answers = page.locator("#thread .a.md[data-part=answer]")
        await expect(answers).to_have_count(12)
        assert (await answers.first.bounding_box())["height"] < 560
        await expect(page.locator("#thread .fold-bar")).to_have_count(0)
        await page.set_viewport_size({"width": 390, "height": 844})
        await expect(page.locator("#thread .a.md.folded")).to_have_count(11)
        await expect(page.locator("#thread .turn").last.locator(".fold-bar")).to_have_text("收起")
        await page.set_viewport_size({"width": 1280, "height": 820})
        await expect(page.locator("#thread .fold-bar")).to_have_count(0)
        await expect(page.locator("#thread .a.md.folded")).to_have_count(0)
        assert not errors
    finally:
        store.close()


SVG = b'<svg xmlns="http://www.w3.org/2000/svg" width="600" height="300"><rect width="600" height="300" fill="#dfe7e4"/></svg>'


async def test_fold_after_images_load(page, paths, console):
    """A reply measured short folds once its images load and make it pass its limit."""
    api = await api_for(page, console)
    aid = (await api("agent/create", name="Pictures"))["agent_id"]
    store = Sessions(paths)
    try:
        shots = "\n\n".join(f"![截图 {i}](https://img.test/shot-{i}.svg)" for i in range(3))
        pictured = finished(store, aid, "截图", "三张截图：\n\n" + shots)
        finished(store, aid, "下一轮", "好")
        requested, release = asyncio.Event(), asyncio.Event()
        urls = set()

        async def image(route):
            urls.add(route.request.url)
            if len(urls) == 3:
                requested.set()
            await release.wait()
            await route.fulfill(body=SVG, content_type="image/svg+xml")

        await page.route("https://img.test/**", image)
        await page.goto(console)
        turn = page.locator(f'.turn[data-turn="{pictured}"]')
        answer = turn.locator(".a.md")
        await asyncio.wait_for(requested.wait(), 10)
        assert (await answer.bounding_box())["height"] < 560
        await expect(turn.locator(".fold-bar")).to_have_count(0)
        release.set()
        await expect(turn.locator('[data-part="answer/fold"]')).to_contain_text("展开全文")
        await expect(answer).to_have_class(re.compile(r"\bfolded\b"))
        assert (await answer.bounding_box())["height"] == 320
    finally:
        store.close()


async def hold_earlier(page, fail_agent=None):
    """Holds the 显示更早 request (limit 41) until released; requests for `fail_agent` fail."""
    held = Reply()

    async def route(r):
        params = json.loads(r.request.post_data)["params"]
        if params.get("agent_id") == fail_agent:
            return await r.fulfill(json={"status": "error", "error": {"message": "暂时打不开"}})
        if params.get("limit") == 41:
            return await held(r)
        await r.continue_()

    await page.route("**/api/agent/messages", route)
    return held


async def test_earlier_after_failed_switch(page, paths, console):
    """A load of earlier turns that outlives a failed switch gives the row back."""
    api = await api_for(page, console)
    other = (await api("agent/create", name="打不开"))["agent_id"]
    aid = (await api("agent/create", name="Long"))["agent_id"]
    store = Sessions(paths)
    try:
        history(store, aid, 45)
        await page.goto(console)
        await page.locator(".agent").filter(has_text="Long").click()
        turns = page.locator("#thread .turn")
        await expect(turns).to_have_count(20)
        held = await hold_earlier(page, fail_agent=other)
        more = page.get_by_role("button", name="显示更早的 20 轮")
        await more.click()
        await held.arrived()
        await page.locator(".agent").filter(has_text="打不开").click()
        await expect(page.locator(".banner.error")).to_contain_text("无法打开「打不开」")
        held.release.set()
        await expect(page.locator(".earlier[role=status]")).to_have_count(0)
        await expect(more).to_be_visible()
        await expect(turns).to_have_count(20)
    finally:
        store.close()


async def test_earlier_after_rollback_elsewhere(page, paths, console):
    """A load of earlier turns whose anchor a rollback elsewhere removed merges nothing; the
    row comes back and loads from the new window."""
    api = await api_for(page, console)
    aid = (await api("agent/create", name="Long"))["agent_id"]
    store = Sessions(paths)
    try:
        ids = history(store, aid, 45)
        await page.goto(console)
        turns = page.locator("#thread .turn")
        await expect(turns.first).to_have_attribute("data-turn", ids[25])
        held = await hold_earlier(page)
        more = page.get_by_role("button", name="显示更早的 20 轮")
        await more.click()
        await held.arrived()
        # The steps of session/rollback, without a CLI to rewind: turns from ids[23] on go.
        row = store.checkpoint(aid, ids[23])
        store.restore(row, None)
        store.release(aid)
        await expect(turns.first).to_have_attribute("data-turn", ids[3])
        held.release.set()
        await expect(page.locator(".earlier[role=status]")).to_have_count(0)
        await expect(page.locator("#toast.bad")).to_be_hidden()
        await more.click()
        await expect(turns).to_have_count(23)
        await expect(turns.first).to_have_attribute("data-turn", ids[0])
    finally:
        store.close()


async def test_earlier_keeps_typing_focus(page, paths, console):
    """A reader who moved on to the draft keeps typing there when earlier turns arrive."""
    api = await api_for(page, console)
    aid = (await api("agent/create", name="Typist"))["agent_id"]
    store = Sessions(paths)
    try:
        history(store, aid, 45)
        await page.goto(console)
        turns = page.locator("#thread .turn")
        await expect(turns).to_have_count(20)
        held = await hold_earlier(page)
        await page.get_by_role("button", name="显示更早的 20 轮").click()
        await held.arrived()
        draft = page.locator("#draft")
        await draft.click()
        await page.keyboard.type("ab")
        held.release.set()
        await expect(turns).to_have_count(40)
        await page.keyboard.type("cd")
        await expect(draft).to_have_value("abcd")
        await expect(draft).to_be_focused()
    finally:
        store.close()


async def test_focused_reply_stays_open(page, paths, console):
    """A reply that passes its limit while the reader is on a link in it stays open: nothing
    the reader is on goes out of sight."""
    api = await api_for(page, console)
    aid = (await api("agent/create", name="Reader"))["agent_id"]
    store = Sessions(paths)
    try:
        shots = "\n\n".join(f"![截图 {i}](https://img.test/tall-{i}.svg)" for i in range(2))
        text = "两张截图：\n\n" + shots + "\n\n[原始日志](https://example.com/log)"
        pictured = finished(store, aid, "截图", text)
        finished(store, aid, "下一轮", "好")
        requested, release = asyncio.Event(), asyncio.Event()
        urls = set()
        tall = SVG.replace(b'height="300"', b'height="275"')

        async def image(route):
            urls.add(route.request.url)
            if len(urls) == 2:
                requested.set()
            await release.wait()
            await route.fulfill(body=tall, content_type="image/svg+xml")

        await page.route("https://img.test/**", image)
        await page.goto(console)
        turn = page.locator(f'.turn[data-turn="{pictured}"]')
        answer, link = turn.locator(".a.md"), turn.get_by_role("link", name="原始日志")
        await asyncio.wait_for(requested.wait(), 10)
        await link.focus()
        release.set()
        await expect(turn.locator('[data-part="answer/fold"]')).to_have_text("收起")
        assert (await answer.bounding_box())["height"] > 560
        await expect(answer).not_to_have_class(re.compile(r"\bfolded\b"))
        await expect(link).to_be_focused()
        box, end = await link.bounding_box(), await answer.bounding_box()
        assert box["y"] + box["height"] <= end["y"] + end["height"]
    finally:
        store.close()


async def test_resize_keeps_fold_bar_focus(page, paths, console):
    """A fold bar keeps the focus when the window changes size: as it is while the column keeps
    its width, and moved to its new self when the message is measured again."""
    await page.clock.install()
    api = await api_for(page, console)
    aid = (await api("agent/create", name="Resizer"))["agent_id"]
    store = Sessions(paths)
    try:
        old = history(store, aid, 1, answer=LONG_REPLY)[0]
        finished(store, aid, "下一轮", "好")
        await page.goto(console)
        bar = page.locator(f'.turn[data-turn="{old}"] [data-part="answer/fold"]')
        await expect(bar).to_have_attribute("aria-expanded", "false")
        await bar.focus()
        await bar.evaluate("b => { b.probe = true }")
        await page.evaluate(
            "() => addEventListener('resize', () => { document.body.dataset.seen = innerWidth })"
        )

        async def resize(width):
            await page.set_viewport_size({"width": width, "height": 820})
            await expect(page.locator("body")).to_have_attribute("data-seen", str(width))
            await page.clock.run_for(500)

        # The column stays 760px wide: nothing is measured again, the same bar keeps the focus.
        await resize(1170)
        await expect(bar).to_be_focused()
        assert await bar.evaluate("b => b.probe === true")
        # A narrower column: the reply is measured again and its new bar takes the focus.
        await resize(700)
        await expect(bar).to_be_focused()
        assert await bar.evaluate("b => b.probe === undefined")
        await page.keyboard.press("Enter")
        await expect(bar).to_have_attribute("aria-expanded", "true")
        await expect(bar).to_be_focused()
    finally:
        store.close()
