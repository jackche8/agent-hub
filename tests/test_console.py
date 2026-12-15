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


def frame(kind, data):
    return f"event: {kind}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


class Relay:
    """The page's event stream passes through the test. It forwards the console's stream, which
    the test can pause, cut or hold shut, or it stands in for it (`script`) with the events the
    test sends; then the console only answers snapshots. Scripted events count from a million,
    above any snapshot of the console."""

    def __init__(self, page, console):
        self.page, self.console = page, console
        self.script, self.clients, self.tasks = False, [], set()
        self.open = asyncio.Event()
        self.open.set()
        self.seq, self.boot, self.urls, self.boots = 10**6, None, [], []

    async def start(self, script=False):
        self.script = script
        listed = await self.page.request.post(
            self.console + "/api/agent/list", data={"backend": "agy"}
        )
        self.boot = (await listed.json())["boot_id"]
        self.server = await asyncio.start_server(self.serve, "127.0.0.1", 0)
        port = self.server.sockets[0].getsockname()[1]

        async def route(r):
            self.urls.append(r.request.url)
            path = r.request.url[r.request.url.index("/api/events") :]
            await r.continue_(url=f"http://127.0.0.1:{port}{path}")

        await self.page.route("**/api/events*", route)
        return self

    async def close(self):
        for task in list(self.tasks):
            task.cancel()
        self.server.close()

    async def serve(self, reader, writer):
        task = asyncio.current_task()
        self.tasks.add(task)
        client = {"writer": writer, "held": None}
        try:
            head = (await reader.readuntil(b"\r\n\r\n")).decode()
            await self.open.wait()
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n\r\n")
            self.clients.append(client)
            gone = asyncio.ensure_future(reader.read())
            if self.script:
                boot = self.boots.pop(0) if self.boots else self.boot
                await self.send(client, frame("connected", {"boot_id": boot, "seq": self.seq}))
                await gone
            else:
                pump = asyncio.ensure_future(self.pump(client, head.split(" ", 2)[1]))
                await asyncio.wait({gone, pump}, return_when=asyncio.FIRST_COMPLETED)
                pump.cancel()
                gone.cancel()
        except (ConnectionError, asyncio.IncompleteReadError, asyncio.CancelledError):
            pass
        finally:
            if client in self.clients:
                self.clients.remove(client)
            self.tasks.discard(task)
            writer.close()

    async def pump(self, client, path):
        import httpx

        async with httpx.AsyncClient(trust_env=False, timeout=None) as http:
            async with http.stream("GET", self.console + path) as r:
                rest = ""
                async for text in r.aiter_text():
                    rest += text
                    while "\n\n" in rest:
                        one, rest = rest.split("\n\n", 1)
                        await self.send(client, one + "\n\n")

    async def send(self, client, text):
        if client["held"] is not None:
            return client["held"].append(text)
        client["writer"].write(text.encode())
        await client["writer"].drain()

    def pause(self):
        """Frames for the streams open now wait; later streams flow."""
        for client in self.clients:
            client["held"] = client["held"] or []

    async def cut(self, hold=False):
        """Close every stream; with `hold`, new ones wait for reopen()."""
        if hold:
            self.open.clear()
        for client in list(self.clients):
            client["writer"].transport.abort()

    def reopen(self):
        self.open.set()

    async def event(self, kind, **data):
        """Send a scripted event (or, forwarding, a control event such as resync). `seq` and
        `boot_id` may be given, to send a stale or a foreign one."""
        if kind not in ("resync", "connected"):
            if "seq" not in data:
                self.seq += 1
            data = {"boot_id": self.boot, "seq": self.seq, **data}
        for client in list(self.clients):
            await self.send(client, frame(kind, data))


@pytest.fixture
async def relay(page, console):
    hub = Relay(page, console)
    try:
        yield hub
    finally:
        if hasattr(hub, "server"):
            await hub.close()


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
    agents = page.locator(".agent")
    # AGY cannot roll back (decision #26): its turns offer no 回退.
    await agents.filter(has=page.locator(".logo.agy")).click()
    await expect(page.locator("#chatbar .who .logo.agy")).to_have_count(1)
    await expect(page.locator(".q.user.mcp")).to_have_count(1)
    await expect(page.locator(".turn .meta .sender.mcp")).to_have_text("MCP 调用")
    await expect(page.locator('[data-action="rollback"]')).to_have_count(0)
    # With MCP only, AGY lacks myai_tools: the send fails and the draft stays.
    await page.fill("#draft", original)
    await page.locator('.rail-head [data-action="settings"]').click()
    await page.locator("#only").check()
    await expect(page.locator("#warning")).to_be_visible()
    await page.locator("#actions .primary").click()
    await page.locator("#send").click()
    await expect(page.locator("#toast")).to_contain_text("myai_tools")
    await expect(page.locator("#draft")).to_have_value(original)
    await agents.filter(has=page.locator(".logo.codex")).click()
    await expect(page.locator("#chatbar .who .logo.codex")).to_have_count(1)
    await expect(page.locator(".user")).to_have_count(1)
    await expect(page.locator(".sender.mcp")).to_have_text("MCP 调用")
    await expect(page.locator(".q.user.mcp")).to_have_count(1)
    await page.locator('[data-action="rollback"]').click()
    await expect(page.locator("#toast")).to_contain_text("无法回退")
    await expect(page.locator(".user")).to_have_count(1)
    await page.locator('.rail-head [data-action="settings"]').click()
    await page.locator("#only").uncheck()
    await page.locator("#actions .primary").click()
    await page.locator('[data-action="rollback"]').click()
    await expect(page.locator("#draft")).to_have_value(original)
    await expect(page.locator(".user")).to_have_count(0)
    # A message typed here is labelled as console input, and the running agent breathes.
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


async def test_project_tree(page, paths, console, relay):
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
    await relay.start()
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
    # Loading its lists again keeps a current project the user collapsed closed.
    async with page.expect_response(lambda r: r.url.endswith("/api/agent/list")):
        await relay.event("resync", reason="overflow")
    await painted(page)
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
    streams = []
    page.on("request", lambda r: "/api/events" in r.url and streams.append(r.url))
    await page.goto(console)
    await expect(page.locator("#chatbar")).to_contain_text("Short lived")
    await expect(page.locator("main")).to_have_attribute("aria-busy", "false")
    assert gone["agent_id"] in streams[-1]
    # The deletion arrives through the event stream.
    async with page.expect_request("**/api/events") as again:
        await api("agent/delete", agent_id=gone["agent_id"])
    banner = page.locator("#banner")
    await expect(banner).to_contain_text("「Short lived」已关闭或删除")
    await expect(page.locator("#chatbar")).to_contain_text("已不可用")
    await expect(page.locator("#tree .agent")).to_have_count(1)
    await expect(page.locator("#send")).to_be_disabled()
    # The stream lets go of the lost agent's turns; the notice stays and no other agent is picked.
    assert (await again.value).url.endswith("/api/events")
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


async def test_policy_follows_settings(page, paths, console):
    """Settings changed on another page reach the policy button: the server sends the shown
    agent's summary again and the page loads the settings. Of two loads in flight, the older
    reply returning first is dropped; the newer one lands."""
    api = await api_for(page, console)
    await api("agent/create", name="Keeper")

    async def elsewhere(only):
        saved = await page.request.post(
            console + "/api/operator/settings", data={"settings": {"mcp_only": only}}
        )
        assert saved.ok and (await saved.json()).get("status") != "error"

    await page.goto(console)
    await expect(page.locator("#chatbar")).to_contain_text("Keeper")
    await expect(page.locator("main")).to_have_attribute("aria-busy", "false")
    policy = page.locator("#policy")
    only = "工具权限：只用 MCP 工具"
    await expect(policy).to_have_attribute("title", "工具权限")
    await elsewhere(True)
    await expect(policy).to_have_attribute("title", only)
    holds = [Reply(), Reply()]
    waiting = list(holds)

    async def settings(route):
        if waiting:
            return await waiting.pop(0)(route)
        await route.continue_()

    await page.route("**/api/operator/settings", settings)
    await elsewhere(False)
    await holds[0].arrived()
    await elsewhere(True)
    await holds[1].arrived()
    for held in holds:
        async with page.expect_response("**/api/operator/settings") as reply:
            held.release.set()
        await (await reply.value).finished()
        await painted(page)
        await expect(policy).to_have_attribute("title", only)
    await elsewhere(False)
    await expect(policy).to_have_attribute("title", "工具权限")


async def test_settings_drawer_race(page, paths, console):
    """The settings drawer never shows or saves settings older than another page's. A read held
    while they changed elsewhere loads them again; a save over a change made since the drawer
    loaded loads the new settings instead of writing the old ones back."""
    api = await api_for(page, console)
    await api("agent/create", name="Keeper")

    async def elsewhere(only):
        saved = await page.request.post(
            console + "/api/operator/settings", data={"settings": {"mcp_only": only}}
        )
        assert saved.ok and (await saved.json()).get("status") != "error"

    async def stored():
        read = await page.request.post(console + "/api/operator/settings", data={})
        return (await read.json())["settings"]

    await page.goto(console)
    await expect(page.locator("#chatbar")).to_contain_text("Keeper")
    await expect(page.locator("main")).to_have_attribute("aria-busy", "false")
    policy, only = page.locator("#policy"), page.locator("#only")
    held = Reply()
    waiting = [held]

    async def reads(route):
        if waiting and json.loads(route.request.post_data or "{}") == {}:
            return await waiting.pop(0)(route)
        await route.continue_()

    await page.route("**/api/operator/settings", reads)
    await page.locator('.rail-head [data-action="settings"]').click()
    await held.arrived()
    await elsewhere(True)
    await expect(policy).to_have_attribute("title", "工具权限：只用 MCP 工具")
    async with page.expect_response("**/api/operator/settings") as late:
        held.release.set()
    await (await late.value).finished()
    await expect(only).to_be_checked()
    # Turned off elsewhere while the drawer shows it on; here only the prompt mode changes.
    await elsewhere(False)
    await expect(policy).to_have_attribute("title", "工具权限")
    await page.locator("#mode").select_option("replace")
    await page.locator("#actions .primary").click()
    await expect(page.locator("#problem")).to_contain_text("已在别处修改")
    await expect(only).not_to_be_checked()
    await expect(page.locator("#mode")).to_have_value("append")
    kept = await stored()
    assert (kept["mcp_only"], kept["mode"]) == (False, "append"), kept
    await page.locator("#mode").select_option("replace")
    await page.locator("#actions .primary").click()
    await expect(page.locator("#drawer")).not_to_be_visible()
    saved = await stored()
    assert (saved["mcp_only"], saved["mode"]) == (False, "replace"), saved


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
    """Projects A and P, requests that can be held or failed, on a fake clock."""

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


async def test_pick_vanished_agent(page, paths, console, relay):
    await relay.start()
    race = await Race().start(page, paths, console)
    await page.fill("#draft", "A2 draft")
    # An explicitly chosen agent that vanished is reported, never replaced. The tree has not
    # heard of the deletion yet.
    relay.pause()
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


class Worker:
    """Writes turns into the console's database as a worker would, and sends the page, through a
    scripted relay, the events the console would publish for them."""

    def __init__(self, store, relay):
        self.store, self.relay, self.key = store, relay, store.paths.key

    def row(self, tid):
        return self.store.db.execute("SELECT * FROM turns WHERE turn_id=?", (tid,)).fetchone()

    async def turn(self, kind, tid, **data):
        r = self.row(tid)
        ids = {"agent_id": r["agent_id"], "session_id": r["session_id"], "turn_id": tid}
        await self.relay.event(kind, project_key=self.key, **ids, **data)

    async def start(self, aid, prompt, source="mcp", action="send"):
        with self.store.write():
            tid = self.store.reserve(aid, prompt, action, source=source)
        at = self.row(tid)["created_at"]
        head = {"action": action, "prompt": prompt, "source": source, "status": "running"}
        await self.turn("turn.started", tid, **head, created_at=at, active_started_at=at)
        await self.agent(aid)
        return tid

    async def progress(self, tid, answer, trace):
        """The whole trace and reply, as one splice."""
        before = len(json.loads(self.row(tid)["trace"] or "[]"))
        self.store.progress(tid, answer=answer, trace=trace)
        await self.turn(
            "turn.trace", tid, index=0, deleteCount=before, entries=trace, answer=answer
        )

    async def finish(self, tid, status="completed", **parts):
        if "trace" in parts:
            # The last trace arrives before the end, as the console publishes it.
            answer = parts.get("answer") or self.row(tid)["answer"] or ""
            await self.progress(tid, answer, parts["trace"])
        self.store.finish(tid, status, **parts)
        r = self.row(tid)
        end = {"finished_at": r["finished_at"], "last_finished_at": r["finished_at"]}
        usage = json.loads(r["usage"] or "null")
        rest = {"usage": usage, "workspace_changed": None, "workspace_note": None}
        error = json.loads(r["error"] or "null")
        await self.turn(
            "turn.finished", tid, status=status, answer=r["answer"], error=error, **rest, **end
        )
        await self.agent(r["agent_id"])

    async def done(self, aid, prompt, answer, **parts):
        """A whole turn, started and finished."""
        tid = await self.start(aid, prompt, source="console")
        await self.finish(tid, answer=answer, **parts)
        return tid

    async def agent(self, aid):
        """agent.updated with the summary the console lists for the agent."""
        for backend in ("agy", "codex"):
            listed = await self.relay.page.request.post(
                self.relay.console + "/api/agent/list", data={"backend": backend}
            )
            for a in (await listed.json())["agents"]:
                if a["agent_id"] == aid:
                    fields = {"project_key": self.key, "closed": False, "deleted": False}
                    return await self.relay.event("agent.updated", **{**a, **fields})

    async def session(self, aid, reason):
        sid = self.store.agent(aid)["active_session_id"]
        info = {"agent_id": aid, "active_session_id": sid, "reason": reason}
        await self.relay.event("session.changed", project_key=self.key, **info)


def finished(store, aid, prompt, answer="", *, ago=None, trace=None, source="console", usage=None):
    with store.write():
        tid = store.reserve(aid, prompt, "send", source=source)
    store.finish(tid, "completed", answer=answer, trace=trace or [], usage=usage)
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
    """The agent list, one turn (its id) or a page of history; None for anything else."""
    if request.url.endswith("/api/agent/list"):
        return "list"
    if request.url.endswith("/api/agent/messages"):
        return json.loads(request.post_data)["params"].get("turn_id") or "full"
    return None


async def painted(page):
    """Wait for the page to paint what it was told so far (live repaints wait for a frame)."""
    await page.evaluate("() => new Promise((done) => requestAnimationFrame(() => done()))")


async def test_streaming_turn(page, paths, console, relay):
    api = await api_for(page, console)
    ids = {}
    for name in ("Never", "Earlier", "Ahead", "Streamer"):
        ids[name] = (await api("agent/create", name=name))["agent_id"]
    aid = ids["Streamer"]
    work = Worker(store := Sessions(paths), await relay.start(script=True))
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
        loaded = len(sent)
        running = {**TOOL, "status": "running", "arguments": "rg -n b", "output": ""}
        first = "## 进展\n第一段\n\n```py\nx = 1\n```"
        await work.progress(live, first, [running])
        await expect(turn.locator(".a.md h2")).to_have_text("进展")
        await expect(turn.locator(".proc.live .proc-live")).to_have_text("运行中")
        await expect(turn.locator(".a.pending")).to_have_count(0)
        await expect(turn.locator(".caret")).to_have_count(1)
        await turn.locator(".tl-row").click()
        # Nothing new: an update that changes nothing shown leaves the turn as it is, so a
        # selection and the focus in it stay.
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
        await work.progress(live, first, [running])
        store.db.execute("UPDATE agents SET name=? WHERE agent_id=?", ("Never 1", ids["Never"]))
        await work.agent(ids["Never"])
        await expect(rows.locator(".name").last).to_have_text("Never 1")
        await painted(page)
        assert await page.evaluate(held, live) == [True, "第一段", True, True]
        # Older data without entry ids: a message inserted before the open tool call leaves the
        # call open. The reply grows below the selected paragraph.
        step = {**STEP, "arguments": "", "output": "换个思路"}
        finished_call = {**running, "status": "completed", "output": "2: b"}
        await work.progress(live, first + "\n\n- 第二段", [step, finished_call])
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
        await work.progress(live, first + "\n\n- 第二段\n- 第三段", [step, finished_call])
        await expect(turn.locator(":scope > .a.md li")).to_have_count(2)
        assert await page.locator("#thread").evaluate("el => el.scrollTop") == 0
        same = 'id => window.earlier === document.querySelector(`.turn[data-turn="${id}"]`)'
        assert await page.evaluate(same, done)
        assert await page.evaluate("getSelection().toString()") == selected
        # At the bottom, the view follows the reply.
        await page.locator("#thread").evaluate("el => (el.scrollTop = el.scrollHeight)")
        await work.progress(live, first + "\n\n- 第二段\n- 第三段\n- 第四段", [])
        await expect(turn.locator(":scope > .a.md li")).to_have_count(3)
        follows = "el => el.scrollHeight - el.scrollTop - el.clientHeight < 120"
        assert await page.locator("#thread").evaluate(follows)
        # While the turn runs the stream brings it: no list or history request since the page
        # loaded.
        assert not {"full", "list", live} & set(sent[loaded:]), sent[loaded:]

        await work.finish(live, answer="## 完成\n全部检查通过。")
        await expect(turn.locator(".a.md h2")).to_have_text("完成")
        await expect(page.locator(".caret")).to_have_count(0)
        await expect(clocks.first).to_have_text("刚刚")
        await expect(rows.first.locator(".dot")).not_to_have_class(re.compile("running"))
        await expect(page.locator("#send")).to_have_attribute("data-action", "send")

        # Sending is stored as the server would store it; no model runs in tests.
        turns = []
        send_open = asyncio.Event()
        send_open.set()

        async def fake_send(route):
            await send_open.wait()
            prompt = json.loads(route.request.post_data)["params"]["prompt"]
            with store.write():
                turns.append(store.reserve(aid, prompt, "send", source="console"))
            store.progress(turns[-1], answer="A", trace=[])
            reply = {"agent_id": aid, "turn_id": turns[-1], "status": "running"}
            await route.fulfill(json={**reply, "source": "console"})

        held = Reply()

        async def history(route):
            if kind_of(route.request) != "full" or held.reached.is_set():
                return await route.continue_()
            await held(route)

        await page.route("**/api/agent/send", fake_send)
        await page.fill("#draft", "核对结果")
        await page.locator("#send").click()
        # Nothing arrived while the send was pending: its reply shows the running state.
        await expect(page.locator("#send")).to_have_attribute("data-action", "stop")
        reply = page.locator(".turn.live .a.md")
        await work.progress(turns[-1], "A", [])
        await expect(reply).to_have_text("A")
        # A snapshot that loaded before the newest event never hides it: the event waits for
        # the snapshot and applies on top.
        await page.route("**/api/agent/messages", history)
        await relay.event("resync", reason="overflow")
        await held.arrived()
        await page.evaluate(
            """() => {
              window.seen = []
              const record = () => window.seen.push(
                document.querySelector('.turn.live .a.md')?.textContent)
              new MutationObserver(record).observe(document.querySelector('main'),
                { subtree: true, childList: true, characterData: true })
            }"""
        )
        await work.progress(turns[-1], "ABC", [])
        async with page.expect_response(lambda r: kind_of(r.request) == "full"):
            held.release.set()
        await expect(reply).to_have_text("ABC")
        seen = [t and t.strip() for t in await page.evaluate("window.seen")]
        assert "ABC" in seen and "A" not in seen[seen.index("ABC") :], seen
        await work.finish(turns[-1])
        await expect(page.locator(".turn.live")).to_have_count(0)
        await expect(page.locator("#send")).to_have_attribute("data-action", "send")

        # A change that arrives while the send is pending does not delay showing the message.
        # The summary it brought is newer than the reply, so the running state comes with the
        # summary the server publishes for the turn.
        send_open.clear()
        await page.fill("#draft", "再看一眼")
        async with page.expect_request("**/api/agent/send"):
            await page.locator("#send").click()
        store.db.execute("UPDATE agents SET name=? WHERE agent_id=?", ("Streamer 2", aid))
        await work.agent(aid)
        await expect(rows.locator(".name").first).to_have_text("Streamer 2")
        send_open.set()
        await expect(page.locator(".turn.live .q.user")).to_have_text("再看一眼")
        await work.agent(aid)
        await expect(page.locator("#send")).to_have_attribute("data-action", "stop")
        await expect(rows.first.locator(".dot")).to_have_class(re.compile("running"))
        await expect(clocks.first).to_have_text(re.compile(r"^0:0\d$"))
        await work.finish(turns[-1])
        await expect(page.locator(".turn.live")).to_have_count(0)
    finally:
        store.close()


async def test_stream_ownership(page, paths, console, relay):
    """A request for a running turn's whole trace belongs to the view that sent it."""
    api = await api_for(page, console)
    second = (await api("agent/create", name="Second"))["agent_id"]
    first = (await api("agent/create", name="First"))["agent_id"]
    work = Worker(store := Sessions(paths), await relay.start(script=True))
    try:
        live = {}
        call = {**TOOL, "id": "c", "status": "running", "arguments": "ls", "output": ""}
        for aid, text in ((first, "A-first"), (second, "B-first")):
            with store.write():
                live[aid] = store.reserve(aid, "看看", "send", source="mcp")
            store.progress(live[aid], answer=text, trace=[call])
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
        await asyncio.wait_for(held.wait(), 10)
        # The other agent streams while the first agent's request is still pending.
        await page.locator("#agents .agent", has_text="Second").click()
        turn = page.locator(f'.turn[data-turn="{live[second]}"]')
        await expect(turn.locator(".a.md")).to_have_text("B-first")
        await expect(turn.locator(".tl-arg")).to_have_text("ls")
        await work.progress(live[second], "B-second", [call])
        await expect(turn.locator(".a.md")).to_have_text("B-second")
        # Its late failure reaches neither the new view nor its drawer.
        await page.get_by_role("button", name="Agent 详情").click()
        await expect(page.locator("#drawer")).to_be_visible()
        stale = lambda r: kind_of(r) == live[first]  # noqa: E731
        async with page.expect_event("requestfinished", stale):
            release.set()
        await painted(page)
        await expect(page.locator("#problem")).to_be_hidden()
        await expect(page.locator("#toast")).not_to_contain_text("旧请求失败")
    finally:
        store.close()


async def test_whole_trace_keeps_newer_events(page, paths, console, relay):
    """A running turn loads its whole trace once; a call the stream updated meanwhile keeps
    the update."""
    api = await api_for(page, console)
    aid = (await api("agent/create", name="Merger"))["agent_id"]
    work = Worker(store := Sessions(paths), await relay.start(script=True))
    try:
        call = {**TOOL, "id": "c", "status": "running", "arguments": "ls", "output": ""}
        other = {**TOOL, "id": "d", "status": "running", "arguments": "pwd", "output": ""}
        with store.write():
            live = store.reserve(aid, "看看", "send", source="mcp")
        store.progress(live, answer="", trace=[call, other])
        held = Reply()
        await page.route(
            "**/api/agent/messages",
            lambda r: held(r) if kind_of(r.request) == live else r.continue_(),
        )
        await page.goto(console)
        await held.arrived()
        done = {**call, "status": "completed", "output": "a.txt"}
        await work.progress(live, "", [done, other])
        async with page.expect_response(lambda r: kind_of(r.request) == live):
            held.release.set()
        await painted(page)
        rows = page.locator(f'.turn[data-turn="{live}"] .tl-row')
        await expect(rows).to_have_count(2)
        await expect(rows.first).to_have_attribute("data-status", "completed")
        await expect(rows.nth(1).locator(".tl-arg")).to_have_text("pwd")
    finally:
        store.close()


async def test_late_whole_trace(page, paths, console, relay):
    """A whole trace loaded while the first call ran returns after the stream finished both
    calls and the turn. It is older than the trace shown and is dropped: both calls stay. The
    card opened later loads the trace again."""
    api = await api_for(page, console)
    aid = (await api("agent/create", name="Tracer"))["agent_id"]
    work = Worker(store := Sessions(paths), await relay.start(script=True))
    try:
        first = {**TOOL, "id": "c1", "status": "running", "arguments": "ls", "output": ""}
        with store.write():
            live = store.reserve(aid, "看看", "send", source="mcp")
        store.progress(live, answer="", trace=[first])
        held = Reply()

        async def messages(route):
            if kind_of(route.request) == live and not held.reached.is_set():
                return await held(route)
            await route.continue_()

        await page.route("**/api/agent/messages", messages)
        await page.goto(console)
        await held.arrived()
        done = {**first, "status": "completed", "output": "a.txt"}
        second = {**TOOL, "id": "c2", "status": "running", "arguments": "pwd", "output": ""}
        await work.progress(live, "", [done, second])
        ended = [done, {**second, "status": "completed", "output": "/"}]
        await work.finish(live, answer="好了", trace=ended)
        turn = page.locator(f'.turn[data-turn="{live}"]')
        head = turn.locator(".proc-head")
        await expect(turn.locator(".a.md")).to_have_text("好了")
        await expect(head).to_contain_text("工具 2")
        async with page.expect_response(lambda r: kind_of(r.request) == live) as late:
            held.release.set()
        await (await late.value).finished()
        await painted(page)
        await expect(head).to_contain_text("工具 2")
        async with page.expect_response(lambda r: kind_of(r.request) == live):
            await head.click()
        rows = turn.locator(".tl-row")
        await expect(rows).to_have_count(2)
        for row in await rows.all():
            await expect(row).to_have_attribute("data-status", "completed")
    finally:
        store.close()


async def test_whole_trace_ahead_of_events(page, paths, console, relay):
    """A whole trace can be newer than the stream: an event it already holds arrives after it
    and changes nothing, while later events apply on top."""
    api = await api_for(page, console)
    aid = (await api("agent/create", name="Ahead"))["agent_id"]
    work = Worker(store := Sessions(paths), await relay.start(script=True))
    try:
        first = {**TOOL, "id": "c1", "status": "completed", "arguments": "ls", "output": "a"}
        second = {**TOOL, "id": "c2", "status": "running", "arguments": "pwd", "output": ""}
        with store.write():
            live = store.reserve(aid, "看看", "send", source="mcp")
        store.progress(live, answer="", trace=[first])
        whole = {}

        async def messages(route):
            if kind_of(route.request) != live or whole:
                return await route.continue_()
            # The second call starts, and the console publishes something else, before the
            # trace loads: the reply's place is past the conversation's.
            store.progress(live, answer="", trace=[first, second])
            await api("agent/create", name="Meanwhile")
            response = await route.fetch()
            whole["seq"] = (await response.json())["sync_seq"]
            await route.fulfill(response=response)

        await page.route("**/api/agent/messages", messages)
        await page.goto(console)
        turn = page.locator(f'.turn[data-turn="{live}"]')
        rows = turn.locator(".tl-row")
        await expect(rows.nth(1).locator(".tl-arg")).to_have_text("pwd")
        # The event that started the second call, at the reply's place, then a later one.
        await work.turn(
            "turn.trace", live, seq=whole["seq"], index=1, deleteCount=0, entries=[second]
        )
        await work.turn("turn.delta", live, delta="继续")
        await expect(turn.locator(".a.md")).to_have_text("继续")
        await painted(page)
        await expect(turn.locator(".proc-head")).to_contain_text("工具 2")
        await expect(rows).to_have_count(2)
    finally:
        store.close()


async def test_trace_after_switching_back(page, paths, console):
    """A turn's whole trace is held while the reader switches to another agent and back. The
    card opened again loads the trace itself, not held off by the earlier load, whose late
    reply then changes nothing."""
    api = await api_for(page, console)
    first = (await api("agent/create", name="First"))["agent_id"]
    await api("agent/create", name="Second")
    store = Sessions(paths)
    try:
        call = {**TOOL, "id": "c1", "status": "completed", "arguments": "ls -la", "output": "a.txt"}
        done = finished(store, first, "看看", "好了", trace=[call])
        held = Reply()

        async def messages(route):
            if kind_of(route.request) == done and not held.reached.is_set():
                return await held(route)
            await route.continue_()

        await page.route("**/api/agent/messages", messages)
        await page.goto(console)

        async def pick(name):
            await page.locator("#tree .agent").filter(has_text=name).click()
            await expect(page.locator("#chatbar")).to_contain_text(name)
            await expect(page.locator("main")).to_have_attribute("aria-busy", "false")

        await pick("Second")
        await pick("First")
        turn = page.locator(f'.turn[data-turn="{done}"]')
        head = turn.locator(".proc-head")
        await head.click()
        await held.arrived()
        await pick("Second")
        await pick("First")
        async with page.expect_response(lambda r: kind_of(r.request) == done, timeout=5000):
            await head.click()
        await turn.locator(".tl-row").click()
        detail = turn.locator(".tl-detail")
        await expect(detail).to_contain_text("ls -la")
        await expect(detail).to_contain_text("a.txt")
        async with page.expect_response(lambda r: kind_of(r.request) == done) as late:
            held.release.set()
        await (await late.value).finished()
        await painted(page)
        await expect(detail).to_contain_text("ls -la")
    finally:
        store.close()


async def test_late_send_reply(page, paths, console, relay):
    """A send reply that returns after the stream started and finished its turn is older than
    both the list and the conversation: the agent stays idle, ready for the next message."""
    api = await api_for(page, console)
    aid = (await api("agent/create", name="Sender"))["agent_id"]
    work = Worker(store := Sessions(paths), await relay.start(script=True))
    try:
        await page.goto(console)
        send = page.locator("#send")
        await expect(send).to_have_attribute("data-action", "send")
        release = asyncio.Event()
        turns = []

        async def late_send(route):
            prompt = json.loads(route.request.post_data)["params"]["prompt"]
            turns.append(await work.start(aid, prompt, source="console"))
            await work.finish(turns[-1], answer="已完成")
            await release.wait()
            reply = {"agent_id": aid, "turn_id": turns[-1], "status": "running"}
            await route.fulfill(json={**reply, "source": "console"})

        await page.route("**/api/agent/send", late_send)
        await page.fill("#draft", "跑一轮")
        await send.click()
        turn = page.locator(".turn")
        dot = page.locator("#agents .agent .dot")
        await expect(turn.locator(".a.md")).to_have_text("已完成")
        await expect(dot).not_to_have_class(re.compile("running"))
        release.set()
        # The reply clears the draft, then shows what it knows in the same step.
        await expect(page.locator("#draft")).to_have_value("")
        await painted(page)
        await expect(send).to_have_attribute("data-action", "send")
        await expect(page.locator("#chatbar .st")).to_have_text("待命")
        await expect(dot).not_to_have_class(re.compile("running"))
        await expect(turn).to_have_count(1)
        await expect(page.locator(".turn.live")).to_have_count(0)
    finally:
        store.close()


async def test_send_reply_across_restart(page, paths, console, relay):
    """A send reply asked of one server instance returns after the stream reached another one,
    whose numbers start again. It is dropped whatever its numbers: the agent stays idle, and
    the agents the new instance announces show."""
    api = await api_for(page, console)
    aid = (await api("agent/create", name="Sender"))["agent_id"]
    work = Worker(store := Sessions(paths), await relay.start(script=True))
    # Snapshots come from the instance the stream reaches: the old one counts high, the new
    # one from zero.
    instance = {"boot": relay.boot, "seq": lambda n: n + 100}

    async def snapshots(route):
        response = await route.fetch()
        body = await response.json()
        if "sync_seq" in body:
            body.update(boot_id=instance["boot"], sync_seq=instance["seq"](body["sync_seq"]))
        await route.fulfill(response=response, json=body)

    for path in ("agent/list", "agent/messages", "session/list"):
        await page.route("**/api/" + path, snapshots)
    try:
        await page.goto(console)
        send = page.locator("#send")
        names = page.locator("#agents .agent .name")
        await expect(send).to_have_attribute("data-action", "send")
        release = asyncio.Event()

        async def late_send(route):
            prompt = json.loads(route.request.post_data)["params"]["prompt"]
            tid = await work.start(aid, prompt, source="console")
            await work.finish(tid, answer="已完成")
            await release.wait()
            await route.fulfill(json={"agent_id": aid, "turn_id": tid, "status": "running"})

        await page.route("**/api/agent/send", late_send)
        await page.fill("#draft", "跑一轮")
        await send.click()
        await expect(page.locator(".turn .a.md")).to_have_text("已完成")
        # The server restarts; the page loads everything from the new instance.
        instance.update(boot="新实例", seq=lambda n: 0)
        relay.boot, relay.seq = "新实例", 0
        async with page.expect_response(lambda r: r.url.endswith("/api/agent/messages")):
            await relay.cut()
        store.db.execute("UPDATE agents SET name=? WHERE agent_id=?", ("Sender 2", aid))
        await work.agent(aid)
        await expect(names).to_have_text(["Sender 2"])
        release.set()
        await expect(page.locator("#draft")).to_have_value("")
        await painted(page)
        await expect(send).to_have_attribute("data-action", "send")
        await expect(page.locator("#chatbar .st")).to_have_text("待命")
        later = (await api("agent/create", name="Later"))["agent_id"]
        await work.agent(later)
        await expect(names).to_have_count(2)
    finally:
        store.close()


async def test_live_patching(page, paths, console, relay):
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
    work = Worker(store := Sessions(paths), await relay.start(script=True))
    try:
        with store.write():
            live = store.reserve(aid, "写一段", "send", source="mcp")
        store.progress(live, answer="<p>标题</p>\n", trace=[])
        await page.goto(console)
        turn = page.locator(f'.turn[data-turn="{live}"]')
        body = turn.locator(":scope > .a.md")
        await expect(body).to_have_text("标题")
        # Text that is not inside an element still shows as it grows.
        await work.progress(live, "<p>标题</p>\n正文", [])
        await expect(body).to_have_text(re.compile(r"^标题\s*正文\s*$"))
        await work.progress(live, "<p>标题</p>\n正文新增\n\n结尾", [])
        await expect(body).to_have_text(re.compile(r"^标题\s*正文新增\s*结尾\s*$"))

        # The first tool call does not touch the unchanged reply: selection and focus stay.
        answer = "第一段\n\n```py\nx = 1\n```"
        await work.progress(live, answer, [])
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
        await work.progress(live, answer, [call])
        await expect(turn.locator(".trace .tl-row")).to_have_count(1)
        assert await page.evaluate(held, live) == [True, "第一段", True]

        # Open state follows the entry id: a call placed before the open one leaves it open.
        await turn.locator(".tl-row").click()
        earlier = {**TOOL, "id": "call-0", "status": "completed", "arguments": "pwd", "output": "/"}
        await work.progress(live, answer, [earlier, call])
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
        await work.progress(live, long, [])
        await expect(body).to_contain_text("第249段")
        tail = long + "\n\n尾段一"
        await work.progress(live, tail, [])
        await painted(page)
        await expect(body).not_to_contain_text("尾段一")
        await page.evaluate(f"window.advance({len(tail) / 25})")
        await expect(body).to_contain_text("尾段一")
        # An image fails while newer text is held back: that text shows then, without
        # waiting for the pause to end.
        pictured = tail + "\n\n![图](https://img.test/late.png)"
        await page.evaluate(f"window.advance({len(pictured) / 25})")
        await work.progress(live, pictured, [])
        await expect(body.locator("img")).to_have_count(1)
        await body.locator("img").scroll_into_view_if_needed()
        await asked_image.wait()
        await work.progress(live, pictured + "\n\n尾段四", [])
        await painted(page)
        await expect(body).not_to_contain_text("尾段四")
        fail_image.set()
        await expect(body.locator(".img-gap > span")).to_have_text("https://img.test/late.png")
        await expect(body).to_contain_text("尾段四")
        # Held-back text also shows after leaving and coming back, and when the turn ends.
        await work.progress(live, tail + "\n\n尾段二", [])
        await painted(page)
        await expect(body).not_to_contain_text("尾段二")
        await page.locator("#agents .agent", has_text="Other").click()
        await expect(page.locator("#chatbar .who b")).to_have_text("Other")
        await page.locator("#agents .agent", has_text="Runner").click()
        await expect(body).to_contain_text("尾段二")
        await work.progress(live, tail + "\n\n尾段二\n\n尾段三", [])
        await painted(page)
        await expect(body).not_to_contain_text("尾段三")
        await work.finish(live)
        await expect(page.locator(".turn.live")).to_have_count(0)
        await expect(body).to_contain_text("尾段三")
    finally:
        store.close()


async def expanded(heads, *states):
    """Each card head's open state, in order."""
    await expect(heads).to_have_count(len(states))
    for head, state in zip(await heads.all(), states, strict=True):
        await expect(head).to_have_attribute("aria-expanded", state)


async def test_process_cards(page, paths, console, relay):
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
    work = Worker(store := Sessions(paths), await relay.start(script=True))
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
        await work.progress(live, answer="", trace=[a])
        await expect(now.locator(".proc-head")).to_have_attribute("aria-expanded", "true")
        await expect(now.locator(".a.pending")).to_have_count(0)
        b = {**TOOL, "id": "b", "status": "running", "arguments": "make", "output": "第一段"}
        await work.progress(
            live, answer="", trace=[a, {**STEP, "id": "m", "output": "接着编译"}, b]
        )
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
        await work.progress(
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
        await work.finish(
            live,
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


async def test_reply_details_stay_open(page, paths, console, relay):
    """Markdown details the reader opened stay open by their key: in a finished reply and in
    the running one, through live updates that change them and through the full repaint when
    the turn ends."""
    api = await api_for(page, console)
    aid = (await api("agent/create", name="Folds"))["agent_id"]
    fold = "<details><summary>{}</summary>\n\n{}\n\n</details>"
    work = Worker(store := Sessions(paths), await relay.start(script=True))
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
        await work.progress(live, answer=fold.format("新的", "第一行\n\n第二行"), trace=[])
        await expect(folds.last).to_contain_text("第二行")
        assert await page.evaluate(state) == [True, True]
        await work.finish(live, answer=fold.format("新的", "第一行\n\n第二行\n\n完"))
        await expect(page.locator(".turn.live")).to_have_count(0)
        await expect(folds.last).to_contain_text("完")
        assert await page.evaluate(state) == [True, True]
    finally:
        store.close()


async def test_output_keeps_reading_place(page, paths, console, relay):
    """A growing command output is patched in place: its box keeps the focus, follows its end
    only while the reader is there, and keeps the reading place otherwise. Past the cut, a box
    at its end shows its first and last lines; one the reader is inside stays whole."""
    api = await api_for(page, console)
    aid = (await api("agent/create", name="Reader"))["agent_id"]
    work = Worker(store := Sessions(paths), await relay.start(script=True))
    sizes = {"c": 300, "d": 390}

    def command(key, n, status="running"):
        output = "\n".join(f"{key} {i:03d}" for i in range(n))
        return {**TOOL, "id": key, "status": status, "arguments": key, "output": output}

    async def grow(**more):
        sizes.update(more)
        await work.progress(live, "", [command(k, n) for k, n in sizes.items()])

    try:
        with store.write():
            live = store.reserve(aid, "跑", "send", source="console")
        await grow()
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
        await grow(c=301)
        await expect(out).to_contain_text("c 300")
        kept = await out.evaluate(place)
        assert kept[:2] == [True, True] and kept[3], kept
        # Scrolled up by hand: the place stays.
        await out.evaluate("o => { o.scrollTop = 1500 }")
        await grow(c=302)
        await expect(out).to_contain_text("c 301")
        assert await out.evaluate(place) == [True, True, 1500, False]
        # Reading line 275 while the output grows past the cut (400 lines): nothing is cut
        # away, the place stays.
        await out.evaluate("o => { o.scrollTop = 275 * 19.2 }")
        top = await out.evaluate("o => o.scrollTop")
        await grow(c=401)
        await expect(out).to_contain_text("c 400")
        await expect(out.locator(".td-gap")).to_have_count(0)
        assert await out.evaluate(place) == [True, True, top, False]
        # At its end when it grows past the cut: the first and last lines, still at the end.
        await rows.nth(1).click()
        await expect(out).to_contain_text("d 389")
        await out.evaluate("o => { window.box = o; o.focus() }")
        await grow(d=450)
        await expect(out.locator(".td-gap")).to_have_text("中间 250 行未显示")
        kept = await out.evaluate(place)
        assert kept[:2] == [True, True] and kept[3], kept
        # The buttons above it keep the focus too, while the counts and the status beside
        # them change.
        detail = turn.locator(".tl-detail")
        focused = "b => { window.button = b; b.focus() }"
        same = "() => window.button === document.activeElement && window.button.isConnected"
        await detail.get_by_role("button", name="显示全部").evaluate(focused)
        await grow(d=470)
        await expect(detail.locator(".td-size")).to_contain_text("470 行")
        assert await page.evaluate(same)
        await detail.get_by_role("button", name="复制全部结果").evaluate(focused)
        trace = [command("c", 402), command("d", 470, "completed")]
        await work.progress(live, answer="", trace=trace)
        await expect(detail.locator(".td-status")).to_have_text("完成")
        assert await page.evaluate(same)
    finally:
        store.close()


async def test_opened_row_stays_in_view(page, paths, console, relay):
    """Opening a row in a live card keeps that row and its input in view: only live updates
    move a card to its end, a reader's click never does."""
    api = await api_for(page, console)
    aid = (await api("agent/create", name="Keys"))["agent_id"]
    work = Worker(store := Sessions(paths), await relay.start(script=True))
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
        await work.progress(live, answer="", trace=[*calls, more])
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


async def test_opened_row_keeps_card(page, paths, console, relay):
    """When a turn ends, its live card closes, unless the reader opened a row in it: then the
    card stays open with its detail, and the focus stays where it was."""
    api = await api_for(page, console)
    aid = (await api("agent/create", name="Keeper"))["agent_id"]
    work = Worker(store := Sessions(paths), await relay.start(script=True))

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
        await work.finish(first, answer="好", trace=[call("completed")])
        await expect(page.locator(".turn.live")).to_have_count(0)
        await expect(turn.locator(".proc-head")).to_have_attribute("aria-expanded", "false")

        second = await work.start(aid, "二", source="console")
        await work.progress(second, answer="", trace=[call("running")])
        turn = page.locator(f'.turn[data-turn="{second}"]')
        await turn.locator(".tl-row").click()
        out = turn.locator(".tl-detail .td-out")
        await out.evaluate("o => { window.box = o; o.focus() }")
        await work.finish(second, answer="好", trace=[call("completed")])
        await expect(page.locator(".turn.live")).to_have_count(0)
        await expect(turn.locator(".proc-head")).to_have_attribute("aria-expanded", "true")
        await expect(turn.locator(".tl-detail .td-status")).to_have_text("完成")
        assert await page.evaluate(
            "window.box === document.activeElement && window.box.isConnected"
        )
    finally:
        store.close()


async def test_full_output_stays_at_end(page, paths, console, relay):
    """A result box at its end stays there with long wrapped lines, on a phone and a desktop:
    when a long output first opens, after 显示全部, and after one more line."""
    api = await api_for(page, console)
    aid = (await api("agent/create", name="Ender"))["agent_id"]
    work = Worker(store := Sessions(paths), await relay.start(script=True))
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
            await work.progress(live, answer="", trace=[command("big", n), command("mid", 300)])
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


async def test_whole_output_at_turn_end(page, paths, console, relay):
    """The full repaint when a turn ends also keeps a result the reader is inside whole."""
    api = await api_for(page, console)
    aid = (await api("agent/create", name="Ending"))["agent_id"]
    work = Worker(store := Sessions(paths), await relay.start(script=True))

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
        await work.finish(live, answer="好", trace=[command(450, "completed")])
        await expect(page.locator(".turn.live")).to_have_count(0)
        await expect(out).to_contain_text("c 449")
        await expect(out.locator(".td-gap")).to_have_count(0)
        assert await out.evaluate("o => o.scrollTop") == top
    finally:
        store.close()


async def test_wrapped_output_keeps_place(page, paths, console, relay):
    """Wrapped output growing past a block edge (399, 400, 401 lines) keeps the lines the
    reader is looking at where they are, on a phone and a desktop: the block that turns far
    keeps its laid-out height, so neither the lines in view nor the scroll position move."""
    api = await api_for(page, console)
    aid = (await api("agent/create", name="Wrapper"))["agent_id"]
    work = Worker(store := Sessions(paths), await relay.start(script=True))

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
                await work.progress(live, answer="", trace=[command(n)])
                await expect(out).to_contain_text(f"L{n - 1:03d} ")
                await out.scroll_into_view_if_needed()
                assert await out.evaluate(shown) == before, (size, n)
            await work.finish(live, answer="好")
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


async def test_idle_is_quiet(page, paths, console, relay):
    """The newest 20 turns open as an outline, calls without arguments or results. While nothing
    changes the page sends no request; a new turn arrives through the stream. Opening a card
    loads the whole trace of its turn, once."""
    api = await api_for(page, console)
    aid = (await api("agent/create", name="Quiet"))["agent_id"]
    work = Worker(store := Sessions(paths), await relay.start(script=True))
    try:
        big = {
            **TOOL,
            "id": "t",
            "status": "completed",
            "arguments": "cat",
            "output": "x" * 200_000,
        }
        ids = history(store, aid, 3, trace=[big])
        asked = messages_asked(page)
        sent = []
        page.on("request", lambda r: "/api/" in r.url and sent.append(r.url))
        await page.clock.install()
        async with page.expect_response(lambda r: r.url.endswith("/api/agent/messages")) as got:
            await page.goto(console)
        await expect(page.locator(".turn")).to_have_count(3)
        # A first look names no session; a short session offers no earlier turns.
        assert asked == [{"agent_id": aid, "limit": 20, "include_trace": "outline"}]
        assert len(await (await got.value).body()) < 4000
        await expect(page.locator(".earlier")).to_have_count(0)
        quiet = len(sent)
        await page.clock.run_for(10_000)
        await work.done(aid, "新的一轮", "新回复")
        await expect(page.locator(".turn")).to_have_count(4)
        await expect(page.locator(".turn").last).to_contain_text("新回复")
        assert len(sent) == quiet
        # A closed card holds no rows; opening it asks for its turn's trace and shows the call.
        card = page.locator(f'.turn[data-turn="{ids[0]}"] .proc-head')
        async with page.expect_request("**/api/agent/messages") as full:
            await card.click()
        params = json.loads((await full.value).post_data)["params"]
        assert params == {
            "agent_id": aid,
            "session_id": params["session_id"],
            "turn_id": ids[0],
            "include_trace": True,
        }
        await expect(page.locator(f'.turn[data-turn="{ids[0]}"] .tl-arg')).to_have_text("cat")
        await card.click()
        await card.click()
        await expect(page.locator(f'.turn[data-turn="{ids[0]}"] .tl-row')).to_have_count(1)
        assert len(asked) == 2
    finally:
        store.close()


async def test_context_use(page, paths, console, relay):
    """The session bar shows how full the context is, from the newest turn that reports
    {used, size}: the share, used / size, and the exact counts on hover. A turn that ends
    replaces it, switching agents follows the agent, and a usage without a size shows nothing.
    On a phone the share stays and the bar does not overflow."""
    api = await api_for(page, console)
    other = (await api("agent/create", name="Fresh"))["agent_id"]
    aid = (await api("agent/create", name="Ctx"))["agent_id"]
    work = Worker(store := Sessions(paths), await relay.start(script=True))

    def agent(name):
        name = page.locator(".name", has_text=re.compile(f"^{name}$"))
        return page.locator("#agents .agent").filter(has=name)

    ctx, share, of = page.locator("#ctx"), page.locator("#ctx b"), page.locator("#ctx .of")
    wide = {"width": 1280, "height": 640}

    async def both(name):
        """Desktop, a narrow window, then phone: nothing in the bar overflows, and on the
        phone the share stays without used / size."""
        await shot(page, name + "-desktop")
        for size, tag in ((760, "narrow"), (390, "phone")):
            await page.set_viewport_size({"width": size, "height": 720})
            if size == 390 and await ctx.is_visible():
                await expect(of).to_be_hidden()
            bar = page.locator("#chatbar")
            assert await bar.evaluate("b => b.scrollWidth <= b.clientWidth")
            await shot(page, f"{name}-{tag}")
        await page.set_viewport_size(wide)

    try:
        finished(store, other, "旧的一轮", "回复", ago=3600)
        finished(store, aid, "第一轮", "回复", usage={"used": 392294, "size": 1048576})
        # A turn without usage leaves the newest usage before it in place.
        finished(store, aid, "第二轮", "回复")
        await page.set_viewport_size(wide)
        await page.goto(console)
        await expect(page.locator("#chatbar .who b")).to_have_text("Ctx")
        await expect(share).to_have_text("37%")
        await expect(of).to_have_text("· 392k / 1M")
        await expect(ctx).to_have_attribute("title", "上下文已用 392,294 / 1,048,576 tokens（37%）")
        await expect(ctx).to_have_attribute("aria-valuenow", "37")
        await expect(ctx).to_have_class(re.compile(r"^ctx\s*$"))
        await both("ctx-normal")

        # The turn's end brings its usage, ahead of the agent's own update.
        tid = await work.start(aid, "第三轮", source="console")
        await expect(share).to_have_text("37%")
        usage = {"used": 204000, "size": 272000}
        store.finish(tid, "completed", answer="回复", usage=usage)
        end = {"error": None, "workspace_changed": None, "workspace_note": None}
        at = work.row(tid)["finished_at"]
        await work.turn(
            "turn.finished",
            tid,
            status="completed",
            answer="回复",
            usage=usage,
            finished_at=at,
            **end,
        )
        await expect(share).to_have_text("75%")
        await work.agent(aid)
        await expect(of).to_have_text("· 204k / 272k")
        await expect(ctx).to_have_class("ctx warn")
        await both("ctx-warn")

        await work.done(aid, "第四轮", "回复", usage={"used": 964690, "size": 1048576})
        await expect(share).to_have_text("92%")
        await expect(of).to_have_text("· 965k / 1M")
        await expect(ctx).to_have_class("ctx danger")
        await both("ctx-danger")

        # Another agent shows its own sessions: none of its turns reports usage.
        await agent("Fresh").click()
        await expect(page.locator("#chatbar .who b")).to_have_text("Fresh")
        await expect(ctx).to_be_hidden()
        await both("ctx-none")
        await agent("Ctx").click()
        await expect(share).to_have_text("92%")

        await work.done(aid, "第五轮", "回复", usage={"used": 5000})
        await expect(ctx).to_be_hidden()
    finally:
        store.close()


async def test_earlier_turns(page, paths, console, relay):
    """A session opens with its newest 20 turns. 显示更早的 20 轮 asks for the 20 before the oldest
    shown and adds them above, the turn in view stays where it is, and new turns keep every turn
    shown."""
    api = await api_for(page, console)
    aid = (await api("agent/create", name="Long"))["agent_id"]
    work = Worker(store := Sessions(paths), await relay.start(script=True))
    try:
        ids = history(store, aid, 45, answer="回复 {i}\n\n" + "说明。" * 40)
        await page.goto(console)
        turns = page.locator("#thread .turn")
        await expect(turns).to_have_count(20)
        await expect(turns.first).to_have_attribute("data-turn", ids[25])
        more = page.get_by_role("button", name="显示更早的 20 轮")

        # A failed load says why and offers a retry; the shown turns stay.
        async def fail(route):
            if json.loads(route.request.post_data)["params"].get("before"):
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
        asked = messages_asked(page)
        await page.get_by_role("button", name="重试").click()
        await expect(turns).to_have_count(40)
        assert asked[0]["before"] == ids[25] and asked[0]["limit"] == 20
        assert asked[0]["include_trace"] == "outline"
        assert abs((await first.bounding_box())["y"] - top) <= 1
        await expect(more).to_be_focused()
        await page.keyboard.press("Enter")
        await expect(turns).to_have_count(45)
        await expect(turns.first).to_have_attribute("data-turn", ids[0])
        await expect(page.locator(".earlier")).to_have_count(0)
        # New turns: every earlier turn shown stays.
        for i in range(3):
            await work.done(aid, f"新的一轮 {i}", "新回复")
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


async def test_fold_choice_holds(page, paths, console, relay):
    """The reader opens and closes a long message by keyboard. The bar keeps the focus, the
    message or the bar keeps its place, and the choice holds through repaints."""
    api = await api_for(page, console)
    aid = (await api("agent/create", name="Chooser"))["agent_id"]
    work = Worker(store := Sessions(paths), await relay.start(script=True))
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
        # A new turn repaints the thread; the reply stays open and the bar keeps the focus.
        await work.done(aid, "再一轮", "好")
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


async def test_watched_reply_stays_open(page, paths, console, relay):
    """A turn the reader saw running stays open after it ends, its long prompt too, also once a
    newer turn exists."""
    api = await api_for(page, console)
    aid = (await api("agent/create", name="Watcher"))["agent_id"]
    work = Worker(store := Sessions(paths), await relay.start(script=True))
    try:
        with store.write():
            live = store.reserve(aid, LONG_ASK, "send", source="console")
        store.progress(live, answer=LONG_REPLY, trace=[])
        await page.goto(console)
        # A running reply never folds, however long.
        await expect(page.locator(".turn.live .a.md")).to_contain_text("第 59 段")
        await expect(page.locator(".turn.live .fold-bar")).to_have_count(0)
        await work.finish(live, answer=LONG_REPLY)
        await expect(page.locator(".turn.live")).to_have_count(0)
        await work.done(aid, "下一轮", "好")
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
    """Holds the 显示更早 request (with `before`) until released; requests for `fail_agent` fail."""
    held = Reply()

    async def route(r):
        params = json.loads(r.request.post_data)["params"]
        if params.get("agent_id") == fail_agent:
            return await r.fulfill(json={"status": "error", "error": {"message": "暂时打不开"}})
        if params.get("before"):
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


async def test_earlier_after_rollback_elsewhere(page, paths, console, relay):
    """A rollback elsewhere loads the conversation again from its newest page. A load of earlier
    turns asked before it merges nothing; the row comes back and loads before the new window."""
    api = await api_for(page, console)
    aid = (await api("agent/create", name="Long"))["agent_id"]
    work = Worker(store := Sessions(paths), await relay.start(script=True))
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
        await work.session(aid, "rolled_back")
        await expect(turns.first).to_have_attribute("data-turn", ids[3])
        held.release.set()
        await expect(page.locator(".earlier[role=status]")).to_have_count(0)
        await expect(page.locator("#toast.bad")).to_be_hidden()
        await more.click()
        await expect(turns).to_have_count(23)
        await expect(turns.first).to_have_attribute("data-turn", ids[0])
    finally:
        store.close()


async def test_earlier_turn_gone(page, paths, console):
    """Earlier turns asked before a turn the server no longer has (a rollback whose event has
    not arrived) load the conversation again from its newest page."""
    api = await api_for(page, console)
    aid = (await api("agent/create", name="Long"))["agent_id"]
    store = Sessions(paths)
    try:
        ids = history(store, aid, 45)
        await page.goto(console)
        turns = page.locator("#thread .turn")
        await expect(turns.first).to_have_attribute("data-turn", ids[25])
        row = store.checkpoint(aid, ids[20])
        store.restore(row, None)
        store.release(aid)
        asked = messages_asked(page)
        await page.get_by_role("button", name="显示更早的 20 轮").click()
        await expect(turns.first).to_have_attribute("data-turn", ids[0])
        await expect(turns).to_have_count(20)
        await expect(page.locator(".earlier")).to_have_count(0)
        await expect(page.locator("#toast.bad")).to_be_hidden()
        assert asked[0]["before"] == ids[25] and "before" not in asked[1]
    finally:
        store.close()


async def test_reconnect_catches_up(page, paths, console, relay):
    """A dropped event stream opens again, and the page loads what it missed: the lists and the
    shown conversation. A resync from the server does the same."""
    api = await api_for(page, console)
    aid = (await api("agent/create", name="Steady"))["agent_id"]
    folder = paths.project.parent / "B"
    folder.mkdir()
    added = await page.request.post(
        console + "/api/operator/project_add", data={"path": str(folder)}
    )
    other = (await added.json())["key"]
    await api("agent/create", project=other, name="B1")
    await relay.start()
    store = Sessions(paths)
    try:
        listed = []
        page.on("request", lambda r: r.url.endswith("/api/agent/list") and listed.append(r))
        await page.goto(console)
        await expect(page.locator("#chatbar")).to_contain_text("Steady")
        await expect(page.locator("main")).to_have_attribute("aria-busy", "false")
        # A first visit picks the newest agent and opens its stream; the lists loaded for the
        # first stream still hold, since nothing happened in between.
        assert len(listed) == 2 and len(relay.urls) == 2
        branch = node(page, "B")
        await branch.locator(".project-row").click()
        await expect(branch.locator(".agent .name")).to_have_text(["B1"])
        streams = len(relay.urls)
        await relay.cut(hold=True)
        # Missed while the stream is down: new agents here and in the open branch, and a
        # finished turn.
        await api("agent/create", name="Meanwhile")
        await api("agent/create", project=other, name="B2")
        finished(store, aid, "断线时的一轮", "补上了")
        relay.reopen()
        await expect(page.locator("#tree .agent").filter(has_text="Meanwhile")).to_have_count(1)
        await expect(branch.locator(".agent").filter(has_text="B2")).to_have_count(1)
        await expect(page.locator(".turn .a.md")).to_have_text("补上了")
        assert len(relay.urls) == streams + 1
        # The server dropped events for this page.
        finished(store, aid, "又一轮", "也补上了")
        await relay.event("resync", reason="overflow")
        await expect(page.locator(".turn .a.md").last).to_have_text("也补上了")
        await expect(page.locator(".agent.active .name")).to_have_text("Steady")
        assert len(relay.urls) == streams + 1
    finally:
        store.close()


async def test_late_branch_list(page, paths, console):
    """A branch of another project loads while the page switches agents here. The new stream
    loads the open branch's lists again, with the agent added meanwhile; the first load's
    reply, or its failure, returns after that and leaves the newer branch as it is."""
    api = await api_for(page, console)
    await api("agent/create", name="A1")
    await api("agent/create", name="A2")
    folder = paths.project.parent / "B"
    folder.mkdir()
    added = await page.request.post(
        console + "/api/operator/project_add", data={"path": str(folder)}
    )
    other = (await added.json())["key"]
    await api("agent/create", project=other, name="B1")
    armed = {}

    async def lists(route):
        r = route.request
        theirs = r.headers.get("x-agent-project") == other
        if theirs and json.loads(r.post_data)["backend"] == "codex" and "late" in armed:
            return await armed.pop("late")(route)
        await route.continue_()

    await page.route("**/api/agent/list", lists)
    await page.goto(console)
    await expect(page.locator("#chatbar")).to_contain_text("A2")
    await expect(page.locator("main")).to_have_attribute("aria-busy", "false")
    branch = node(page, "B")
    agents = branch.locator(".agent")
    rounds = [(Reply(), "B2", "A1"), (Reply(fail="列表暂时不可用"), "B3", "A2")]
    for count, (late, name, pick) in enumerate(rounds, 2):
        armed["late"] = late
        await branch.locator(".project-row").click()
        await late.arrived()
        await api("agent/create", project=other, name=name)
        await page.locator("#tree .agent").filter(has_text=pick).click()
        await expect(page.locator("#chatbar")).to_contain_text(pick)
        await expect(agents).to_have_count(count)
        async with page.expect_response(lambda r: r.url.endswith("/api/agent/list")) as reply:
            late.release.set()
        await (await reply.value).finished()
        await painted(page)
        await expect(agents).to_have_count(count)
        await expect(agents.filter(has_text=name)).to_have_count(1)
        await expect(branch.locator(".branch-state")).to_have_count(0)
        # Closed, the branch loads again when it opens.
        await branch.locator(".project-row").click()
        await expect(agents).to_have_count(0)


async def test_restart_backs_off(page, paths, console, relay):
    """Snapshots from another server instance than the stream: the page opens a new stream,
    waiting longer each time while they differ (1 s, then 2 s). Once they match it loads as
    usual, and the next mismatch waits 1 s again."""
    api = await api_for(page, console)
    aid = (await api("agent/create", name="Steady"))["agent_id"]
    await relay.start(script=True)
    store = Sessions(paths)
    try:
        await page.goto(console)
        await expect(page.locator("#chatbar")).to_contain_text("Steady")
        await expect(page.locator("main")).to_have_attribute("aria-busy", "false")
        opened = []

        async def stream(cause=None):
            async with page.expect_request("**/api/events*", timeout=15000):
                if cause:
                    await cause()
            opened.append(time.monotonic())

        relay.boots = ["旧实例"] * 20
        streams = []
        page.on("request", lambda r: "/api/events" in r.url and streams.append(r))
        await stream(relay.cut)
        await stream()
        # The third stream's snapshots differ too: a restart is due in 4 s.
        async with page.expect_request("**/api/agent/messages") as asked:
            await stream()
        await (await (await asked.value).response()).finished()
        await painted(page)
        gaps = [opened[1] - opened[0], opened[2] - opened[1]]
        assert gaps[0] >= 0.9 and gaps[1] >= 1.9 and len(streams) == 3, (gaps, len(streams))
        # The stream connects again, to the snapshots' instance: it replaces the restart.
        relay.boots.clear()
        finished(store, aid, "一致之后", "照常同步")
        await relay.event("connected", boot_id=relay.boot, seq=relay.seq)
        await expect(page.locator(".turn .a.md").last).to_have_text("照常同步")
        relay.boots = ["旧实例"] * 5
        opened.clear()
        await stream(relay.cut)
        await stream()
        assert 0.9 <= opened[1] - opened[0] < 1.9, opened
    finally:
        store.close()


async def test_first_visit_backs_off(page, paths, console, relay):
    """A first visit whose stream comes from another server instance than the lists waits as a
    restart does, 1 s and then 2 s, before each new stream; then it loads as usual."""
    api = await api_for(page, console)
    await api("agent/create", name="Steady")
    await relay.start(script=True)
    relay.boots = ["旧实例"] * 2
    opened = []
    page.on("request", lambda r: "/api/events" in r.url and opened.append(time.monotonic()))
    await page.goto(console)
    await expect(page.locator("#chatbar")).to_contain_text("Steady", timeout=15000)
    await expect(page.locator("main")).to_have_attribute("aria-busy", "false")
    await expect(page.locator("#banner")).to_be_empty()
    # Two streams of the other instance, then the summary stream and the agent's.
    gaps = [b - a for a, b in zip(opened, opened[1:], strict=False)]
    assert len(opened) == 4 and gaps[0] >= 0.9 and gaps[1] >= 1.9, gaps


async def test_first_visit_lists(page, paths, console, relay):
    """A first visit loads the lists for the summary stream, then opens the newest agent's
    stream. An agent added in between, which that stream never hears of, still shows: the
    lists load again for the new stream."""
    api = await api_for(page, console)
    await api("agent/create", name="Steady")
    await relay.start(script=True)
    once = {"hold": True}

    async def lists(route):
        # The summary stream is open; the next one waits.
        if once.pop("hold", False):
            relay.open.clear()
        await route.continue_()

    await page.route("**/api/agent/list", lists)
    async with page.expect_request(lambda r: "/api/events?" in r.url and "agent_id=" in r.url):
        await page.goto(console)
    await api("agent/create", name="Later")
    relay.reopen()
    await expect(page.locator("#chatbar")).to_contain_text("Steady")
    await expect(page.locator("#tree .agent").filter(has_text="Later")).to_have_count(1)


async def test_unsynced_conversation_retries(page, paths, console, relay):
    """A conversation snapshot that fails keeps the turns shown, says why, applies no event and
    loads again after a pause. Events past the buffer of a loading snapshot make it load again."""
    api = await api_for(page, console)
    aid = (await api("agent/create", name="Patient"))["agent_id"]
    work = Worker(store := Sessions(paths), await relay.start(script=True))
    try:
        with store.write():
            live = store.reserve(aid, "跑", "send", source="console")
        store.progress(live, answer="库里的", trace=[])
        await page.goto(console)
        reply = page.locator(f'.turn[data-turn="{live}"] .a.md')
        await expect(reply).to_have_text("库里的")
        sid = store.agent(aid)["active_session_id"]
        failing = {"on": True}

        async def fail(route):
            if failing["on"] and kind_of(route.request) == "full":
                error = {"code": "INTERNAL", "message": "历史暂不可用"}
                return await route.fulfill(json={"status": "error", "error": error})
            await route.continue_()

        await page.route("**/api/agent/messages", fail)
        await relay.event("resync", reason="overflow")
        await expect(page.locator("#toast")).to_contain_text("历史暂不可用")
        # Unsynced: an event waits for the next snapshot, which already has what it says.
        ghost = {"agent_id": aid, "session_id": sid, "turn_id": live, "delta": "幽灵"}
        await work.relay.event("turn.delta", project_key=work.key, **ghost)
        failing["on"] = False
        async with page.expect_response(lambda r: kind_of(r.request) == "full"):
            pass
        await painted(page)
        await expect(reply).to_have_text("库里的")
        await work.progress(live, "库里的，接着", [])
        await expect(reply).to_have_text("库里的，接着")
        # More events than a loading snapshot holds: it loads again.
        held = Reply()

        async def hold(route):
            if kind_of(route.request) == "full" and not held.reached.is_set():
                return await held(route)
            await route.continue_()

        await page.unroute("**/api/agent/messages", fail)
        await page.route("**/api/agent/messages", hold)
        await relay.event("resync", reason="overflow")
        await held.arrived()
        for _ in range(300):
            await work.relay.event("turn.delta", project_key=work.key, **ghost)
        async with page.expect_request(lambda r: kind_of(r) == "full"):
            held.release.set()
        await painted(page)
        await expect(reply).to_have_text("库里的，接着")
        # An event from before the snapshot, or from another server instance, changes nothing.
        await work.relay.event("turn.delta", project_key=work.key, **ghost, seq=1)
        await work.relay.event("turn.delta", project_key=work.key, **ghost, boot_id="旧实例")
        await work.relay.event("turn.delta", project_key=work.key, **{**ghost, "delta": "！"})
        await expect(reply).to_have_text("库里的，接着！")
        # A stream of another server instance than the snapshots: a new stream, new snapshots.
        streams = len(relay.urls)
        relay.boots = ["旧实例"]
        store.progress(live, answer="库里的，断线后", trace=[])
        await relay.cut()
        await expect(reply).to_have_text("库里的，断线后")
        await work.progress(live, "库里的，断线后，又来", [])
        await expect(reply).to_have_text("库里的，断线后，又来")
        assert len(relay.urls) == streams + 2
    finally:
        store.close()


async def test_conversation_events(page, paths, console, relay):
    """A new title refreshes the session list only. A splice that does not fit, a turn the page
    does not know and compacting load the conversation again from its newest page, without the
    earlier pages; another active session loads that session."""
    api = await api_for(page, console)
    aid = (await api("agent/create", name="Eventful"))["agent_id"]
    work = Worker(store := Sessions(paths), await relay.start(script=True))
    try:
        ids = history(store, aid, 25)
        await page.goto(console)
        turns = page.locator("#thread .turn")
        await expect(turns).to_have_count(20)
        asked = messages_asked(page)
        sid = store.agent(aid)["active_session_id"]
        store.db.execute("UPDATE sessions SET title=? WHERE session_id=?", ("新的标题", sid))
        async with page.expect_response("**/api/session/list"):
            await work.session(aid, "titled")
        await expect(page.locator("#session option:checked")).to_have_text("新的标题")
        assert asked == []
        # A splice past the end of the trace: the newest page loads again.
        last = finished(store, aid, "库里新增", "新的回复")
        ids.append(last)
        tail = {"agent_id": aid, "session_id": sid, "turn_id": ids[-2]}
        await relay.event(
            "turn.trace", project_key=work.key, **tail, index=3, deleteCount=1, entries=[]
        )
        await expect(turns.last).to_have_attribute("data-turn", last)
        assert len(asked) == 1 and "before" not in asked[0]
        # A turn the page never saw.
        quiet = finished(store, aid, "又一轮", "好")
        ids.append(quiet)
        lost = {**tail, "turn_id": "turn_unknown"}
        await relay.event("turn.delta", project_key=work.key, **lost, delta="x")
        await expect(turns.last).to_have_attribute("data-turn", quiet)
        # Compacting drops the earlier pages.
        await page.get_by_role("button", name="显示更早的 20 轮").click()
        await expect(turns).to_have_count(27)
        store.db.execute("UPDATE sessions SET thread_id=? WHERE session_id=?", ("thread-1", sid))
        compact = await work.start(aid, "", source="console", action="compact")
        await expect(turns.last).to_have_attribute("data-turn", compact)
        await expect(turns).to_have_count(21)
        await expect(turns.first).to_have_attribute("data-turn", ids[7])
        await work.finish(compact)
        # Another active session, named only by the agent's summary.
        await api("session/create", agent_id=aid)
        await work.agent(aid)
        await expect(turns).to_have_count(0)
        await expect(page.locator("#session option:checked")).to_have_text("新会话")
    finally:
        store.close()


@pytest.fixture
def fake_agy(tmp_path, monkeypatch):
    """An `agy` on PATH that speaks ACP: a reply, a call, more reply (emoji count as one code
    point each), a second call, and then it waits for `go` before it ends the turn."""
    import sys

    folder = tmp_path / "fake-agy"
    gate = folder / "gate"
    gate.mkdir(parents=True)
    script = f"""#!{sys.executable} -B
import json, sys, threading, time
from pathlib import Path
if sys.argv[1:2] != ["acp"]:
    print("gemini-test  Gemini Test")
    sys.exit(0)
gate = Path({str(gate)!r})
def emit(o):
    sys.stdout.write(json.dumps(o) + "\\n")
    sys.stdout.flush()
def update(sid, **u):
    emit({{"jsonrpc": "2.0", "method": "session/update", "params": {{"sessionId": sid, "update": u}}}})
def text(sid, t):
    update(sid, sessionUpdate="agent_message_chunk", content={{"type": "text", "text": t}})
def run(mid, sid):
    text(sid, "先看😀看")
    update(sid, sessionUpdate="tool_call", toolCallId="t1", title="ls", status="in_progress", rawInput={{"command": "ls"}})
    update(sid, sessionUpdate="tool_call_update", toolCallId="t1", status="completed", rawOutput="a.txt")
    text(sid, "看完了🎉，再查")
    update(sid, sessionUpdate="tool_call", toolCallId="t2", title="rg", status="in_progress", rawInput={{"command": "rg x"}})
    while not (gate / "go").exists():
        time.sleep(0.02)
    update(sid, sessionUpdate="tool_call_update", toolCallId="t2", status="completed", rawOutput="x:1")
    text(sid, "结束")
    emit({{"jsonrpc": "2.0", "id": mid, "result": {{"stopReason": "end_turn"}}}})
for raw in sys.stdin:
    msg = json.loads(raw)
    m, mid, params = msg.get("method"), msg.get("id"), msg.get("params") or {{}}
    if m == "initialize":
        emit({{"jsonrpc": "2.0", "id": mid, "result": {{"agentCapabilities": {{}}}}}})
    elif m in ("session/new", "session/resume"):
        emit({{"jsonrpc": "2.0", "id": mid, "result": {{"sessionId": params.get("sessionId", "s-fake")}}}})
    elif m == "session/prompt":
        threading.Thread(target=run, args=(mid, params["sessionId"]), daemon=True).start()
    elif mid is not None:
        emit({{"jsonrpc": "2.0", "id": mid, "result": {{}}}})
"""
    exe = folder / "agy"
    exe.write_text(script, encoding="utf-8")
    exe.chmod(0o700)
    monkeypatch.setenv("PATH", f"{folder}{os.pathsep}{os.environ['PATH']}")
    return gate


async def test_agy_interleaves(fake_agy, page, paths, console):
    """An AGY reply runs between its calls where it was written, live and after a reload: each
    call starts at its code-point offset into the reply, emoji counted once."""
    api = await api_for(page, console)
    await api("agent/create", "agy", name="Mixer")
    layout = """t => [...t.querySelectorAll(':scope > .trace > *, :scope > .a.md')].map((e) =>
      e.matches('.tl-note') ? e.textContent.trim() : e.matches('.proc') ? 'calls' :
      'reply:' + e.textContent.trim())"""
    await page.goto(console)
    await expect(page.locator("#chatbar")).to_contain_text("Mixer")
    await page.fill("#draft", "混排")
    await page.locator("#send").click()
    turn = page.locator(".turn.live")
    await expect(turn.locator(".proc")).to_have_count(2)
    await expect(turn.locator(".tl-note")).to_have_count(2)
    assert (await turn.evaluate(layout))[:4] == ["先看😀看", "calls", "看完了🎉，再查", "calls"]
    (fake_agy / "go").touch()
    await expect(page.locator(".turn.live")).to_have_count(0)
    done = page.locator(".turn").last
    whole = ["先看😀看", "calls", "看完了🎉，再查", "calls", "reply:结束"]
    await expect(done.locator(":scope > .a.md")).to_have_text("结束")
    assert await done.evaluate(layout) == whole
    await page.reload()
    await expect(page.locator(".turn").last.locator(":scope > .a.md")).to_have_text("结束")
    assert await page.locator(".turn").last.evaluate(layout) == whole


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


# A `codex` app-server for the console (L3): a turn answers 「收到：」 and what it was given
# (text, or 技能 and the skill's name), and waits for a file `go` next to it while its text
# holds 等待; /review answers with a review; /compact compacts. thread/fork, skills/list,
# model/list and mcpServerStatus/list answer from fixed data; a file `skills-fail` makes
# skills/list fail.
FAKE_CODEX = r"""
import itertools, json, os, sys, threading, time
from pathlib import Path

home = Path(sys.argv[0]).parent
count = itertools.count(1)
lock = threading.Lock()
SANDBOX = {"read-only": "readOnly", "workspace-write": "workspaceWrite"}
SKILLS = [
    {"name": "release-notes", "description": "根据提交记录整理发版说明", "scope": "repo",
     "path": "/skills/release-notes/SKILL.md", "enabled": True},
    {"name": "ui-audit", "description": "按设计规范检查页面的间距与对齐", "scope": "user",
     "path": "/skills/ui-audit/SKILL.md", "enabled": True},
    {"name": "db-migrate", "description": "生成并核对数据库迁移脚本", "scope": "repo",
     "path": "/skills/db-migrate/SKILL.md", "enabled": False},
]
EFFORTS = lambda *names: [{"reasoningEffort": n} for n in names]
MODELS = [
    {"id": "gpt-5.5", "model": "gpt-5.5", "displayName": "GPT-5.5", "isDefault": True,
     "defaultReasoningEffort": "medium", "supportedReasoningEfforts": EFFORTS("low", "medium", "high")},
    {"id": "gpt-5.5-mini", "model": "gpt-5.5-mini", "displayName": "GPT-5.5 mini", "isDefault": False,
     "defaultReasoningEffort": "medium", "supportedReasoningEfforts": EFFORTS("low", "medium")},
]

def new(kind):
    return f"{kind}-{os.getpid()}-{next(count)}"

def emit(o):
    with lock:
        sys.stdout.write(json.dumps(o, ensure_ascii=False) + "\n")
        sys.stdout.flush()

def thread(p, tid):
    effort = (p.get("config") or {}).get("model_reasoning_effort")
    return {"thread": {"id": tid, "turns": []}, "model": p.get("model") or "gpt-5.5",
            "reasoningEffort": effort, "sandbox": {"type": SANDBOX[p["sandbox"]]}, "cwd": p.get("cwd")}

def finish(tid, turn, text=None):
    if text is not None:
        item = {"type": "agentMessage", "id": new("msg"), "text": text, "phase": "final_answer"}
        emit({"method": "item/completed", "params": {"threadId": tid, "turnId": turn, "item": item}})
    done = {"id": turn, "status": "completed", "items": []}
    emit({"method": "turn/completed", "params": {"threadId": tid, "turn": done}})

def later(tid, turn, text):
    while not (home / "go").exists():
        time.sleep(0.02)
    finish(tid, turn, text)

for raw in sys.stdin:
    msg = json.loads(raw)
    mid, method, p = msg.get("id"), msg.get("method"), msg.get("params") or {}
    if mid is None:
        continue
    result = {}
    if method == "thread/start" or method == "thread/fork":
        result = thread(p, new("thr"))
    elif method == "thread/resume":
        result = thread(p, p["threadId"])
    elif method == "skills/list":
        if (home / "skills-fail").exists():
            emit({"id": mid, "error": {"code": -32000, "message": "技能目录读取失败"}})
            continue
        result = {"data": [{"cwd": p["cwds"][0], "skills": SKILLS, "errors": []}]}
    elif method == "model/list":
        result = {"data": MODELS}
    elif method == "mcpServerStatus/list":
        docs = {"name": "docs", "tools": {"search": {}, "read": {}}, "runtimeStatus": "running",
                "authStatus": "unsupported", "toolsError": None}
        result = {"data": [docs]}
    elif method == "turn/start":
        tid, turn = p["threadId"], new("turn")
        emit({"id": mid, "result": {"turn": {"id": turn}}})
        said = " ".join(i.get("text") or "技能 " + i.get("name", "") for i in p["input"])
        threading.Thread(target=later if "等待" in said else finish, args=(tid, turn, "收到：" + said), daemon=True).start()
        continue
    elif method == "review/start":
        tid, turn = p["threadId"], new("turn")
        emit({"id": mid, "result": {"reviewThreadId": tid, "turn": {"id": turn}}})
        finish(tid, turn, "审查完成：没有发现问题")
        continue
    elif method == "thread/compact/start":
        emit({"id": mid, "result": {}})
        tid, turn = p["threadId"], new("turn")
        emit({"method": "turn/started", "params": {"threadId": tid, "turn": {"id": turn}}})
        finish(tid, turn)
        continue
    emit({"id": mid, "result": result})
"""

# An `agy` that reports two commands for its session (available_commands_update) and answers
# every prompt with 收到.
FAKE_AGY_COMMANDS = r"""
import json, sys
if sys.argv[1:2] != ["acp"]:
    print("gemini-test  Gemini Test")
    sys.exit(0)
LONG = "Plan the task step by step before making changes, then list the files to touch"
COMMANDS = [{"name": "plan", "description": LONG, "input": {"hint": "<task>"}},
            {"name": "learn", "description": "Save what was learned"}, __LABEL__]
def emit(o):
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", **o}) + "\n")
    sys.stdout.flush()
def update(sid, **u):
    emit({"method": "session/update", "params": {"sessionId": sid, "update": u}})
for raw in sys.stdin:
    msg = json.loads(raw)
    m, mid, params = msg.get("method"), msg.get("id"), msg.get("params") or {}
    if m == "initialize":
        emit({"id": mid, "result": {"agentCapabilities": {}}})
    elif m in ("session/new", "session/resume"):
        sid = params.get("sessionId", "s-fake")
        emit({"id": mid, "result": {"sessionId": sid}})
        update(sid, sessionUpdate="available_commands_update", availableCommands=COMMANDS)
    elif m == "session/prompt":
        sid = params["sessionId"]
        update(sid, sessionUpdate="agent_message_chunk", content={"type": "text", "text": "收到"})
        emit({"id": mid, "result": {"stopReason": "end_turn"}})
    elif mid is not None:
        emit({"id": mid, "result": {}})
"""
# A command as a CLI may write it: runs of spaces, a line break and a word too long for any
# line in its description, spaces that matter in its hint.
LABEL = {
    "name": "label",
    "description": "Tag the run.  Checksum:\n" + "9f86d081884c7d65" * 8,
    "input": {"hint": '--label "a  b"'},
}
FAKE_AGY_COMMANDS = FAKE_AGY_COMMANDS.replace("__LABEL__", json.dumps(LABEL))


def install_cli(tmp_path, monkeypatch, name, script):
    import sys

    folder = tmp_path / f"fake-{name}"
    folder.mkdir()
    exe = folder / name
    exe.write_text(f"#!{sys.executable} -B\n{script}", encoding="utf-8")
    exe.chmod(0o700)
    monkeypatch.setenv("PATH", f"{folder}{os.pathsep}{os.environ['PATH']}")
    return folder


@pytest.fixture
def fake_codex(tmp_path, monkeypatch):
    return install_cli(tmp_path, monkeypatch, "codex", FAKE_CODEX)


@pytest.fixture
def agy_commands(tmp_path, monkeypatch):
    return install_cli(tmp_path, monkeypatch, "agy", FAKE_AGY_COMMANDS)


FIRST_TURN = "请先发送至少一轮对话"
# On a phone the list stays on screen, each row puts its description under its name, and the
# footer hint keeps to one line; nothing else runs off the screen.
SLASH_FITS = """() => {
    const pop = document.getElementById('slash').getBoundingClientRect()
    const rows = [...document.querySelectorAll('#slash [role=option]')]
    const tap = document.createRange()
    tap.selectNodeContents(document.querySelector('#slash .sl-tap') || document.createElement('i'))
    return document.documentElement.scrollWidth <= innerWidth && pop.left >= 0 &&
        pop.right <= innerWidth && tap.getClientRects().length <= 1 &&
        rows.every((r) => r.scrollWidth <= r.clientWidth &&
            r.querySelector('.a-desc').getBoundingClientRect().top >=
            r.querySelector('.sl-name').getBoundingClientRect().bottom - 1)
}"""
# Long text from a CLI wraps inside the list: the picked row and the usage show all of it, and
# nothing is wider than the list or the screen.
SLASH_WRAPS = """() => {
    const pop = document.getElementById('slash')
    const full = [...pop.querySelectorAll('.a-opt.on .a-desc, .a-sig-head code, .a-sig-note')]
    return document.documentElement.scrollWidth <= innerWidth && full.length > 0 &&
        full.every((x) => x.scrollWidth <= x.clientWidth + 1 &&
            x.getBoundingClientRect().right <= pop.getBoundingClientRect().right)
}"""
# The session list, the bar above the conversation and the session menu hold a long title:
# nothing leaves the screen, the menu ends before the new-session button, and the button shows.
TITLE_FITS = """() => {
    const bar = document.getElementById('chatbar'), menu = document.getElementById('session')
    const add = bar.querySelector('.new').getBoundingClientRect(), box = menu.getBoundingClientRect()
    return document.documentElement.scrollWidth <= innerWidth && bar.scrollWidth <= bar.clientWidth &&
        box.right <= add.left && add.right <= innerWidth && getComputedStyle(menu).textOverflow === 'ellipsis'
}"""


async def open_agent(page, console, name):
    await page.goto(console)
    await expect(page.locator("#chatbar")).to_contain_text(name)
    await expect(page.locator("main")).to_have_attribute("aria-busy", "false")


async def say(page, text):
    """Send `text` with the send button: wait until the draft lets go of it and the agent is idle."""
    draft = page.locator("#draft")
    await draft.fill(text)
    await page.locator("#send").click()
    await expect(draft).not_to_have_value(text)
    await expect(page.locator("#chatbar .st")).to_have_text("待命")


async def test_slash_keyboard(fake_codex, page, paths, console):
    """Typing / opens the agent's commands above the draft, those that run now first. ↑↓ pick,
    Enter or Tab fill one in and show its usage, Esc closes until the draft leaves the command.
    A built-in that cannot run now stays out of the draft; `\\/` is sent as text."""
    api = await api_for(page, console)
    await api("agent/create", name="Coder")
    await open_agent(page, console, "Coder")
    draft, pop = page.locator("#draft"), page.locator("#slash")
    names, rows = pop.locator(".sl-name"), pop.get_by_role("option")
    await draft.fill("/")
    await expect(names).to_have_text(
        [
            *("/review", "/new", "/model", "/mcp", "/rename", "/release-notes", "/ui-audit"),
            *("/compact", "/fork", "/undo", "/db-migrate"),
        ]
    )
    # Built-ins carry no tag; skills name where they come from. Unavailable rows say why.
    await expect(rows.filter(has_text="/review").locator(".sl-tag")).to_have_count(0)
    await expect(rows.filter(has_text="/release-notes").locator(".sl-tag")).to_have_text(
        "技能 · 项目"
    )
    await expect(rows.filter(has_text="/ui-audit").locator(".sl-tag")).to_have_text("技能 · 个人")
    compact = rows.filter(has_text="/compact")
    await expect(compact).to_have_attribute("aria-disabled", "true")
    await expect(compact.locator(".sl-why")).to_have_text(FIRST_TURN)
    review = "[--base <分支> | --commit <sha> [标题] | <说明>]"
    await expect(rows.filter(has_text="/review")).to_contain_text(review)
    await expect(pop.locator(".a-foot")).to_contain_text("Codex 内置命令与技能")
    await shot(page, "slash-desktop-list")
    # ↑↓ move the pick and wrap around; the draft points at the picked row.
    selected = pop.locator('[aria-selected="true"]')
    await expect(selected).to_contain_text("/review")
    await page.keyboard.press("ArrowDown")
    await expect(selected).to_contain_text("/new")
    await expect(draft).to_have_attribute("aria-activedescendant", "slash-1")
    await page.keyboard.press("ArrowUp")
    await page.keyboard.press("ArrowUp")
    await expect(selected).to_contain_text("/db-migrate")
    # A built-in that cannot run now: Enter leaves the draft as it is.
    await page.keyboard.press("ArrowUp")
    await expect(selected).to_contain_text("/undo")
    await page.keyboard.press("Enter")
    await expect(rows.filter(has_text="/undo")).to_have_class(re.compile("sl-nope"))
    await expect(draft).to_have_value("/")
    # Typing filters: names starting with the text, in list order.
    await page.keyboard.type("re")
    await expect(names).to_have_text(["/review", "/rename", "/release-notes"])
    # Tab fills the pick in; the list turns into its usage.
    await page.keyboard.press("Tab")
    await expect(draft).to_have_value("/review ")
    await expect(draft).to_be_focused()
    usage = pop.locator(".a-sig")
    await expect(usage.locator("code")).to_have_text("/review " + review)
    await expect(usage.locator(".sl-tag")).to_have_text("内置")
    await expect(usage).to_contain_text("审查代码改动")
    await expect(rows).to_have_count(0)
    await shot(page, "slash-desktop-args")
    # Esc closes until the draft leaves the command; a fresh / opens it again.
    await page.keyboard.press("Escape")
    await expect(pop).to_be_hidden()
    await page.keyboard.type("main")
    await expect(pop).to_be_hidden()
    await draft.fill("")
    await page.keyboard.type("/")
    await expect(rows).to_have_count(11)
    # A disabled skill fills in like text and says so; a click fills a row in too.
    await page.keyboard.type("db")
    await page.keyboard.press("Enter")
    await expect(draft).to_have_value("/db-migrate ")
    await expect(usage.locator(".a-sig-note.off")).to_have_text(
        "该 skill 已在 Codex 配置中禁用，发送后按普通文字交给 Codex。"
    )
    await draft.fill("/mo")
    await rows.filter(has_text="/model").click()
    await expect(draft).to_have_value("/model ")
    await expect(draft).to_be_focused()
    await expect(usage.locator("code")).to_have_text("/model [<模型> [强度]]")
    # \/ is text: no list, and Enter sends it; the server hands /status to Codex as text.
    await draft.fill("\\/status")
    await expect(pop.locator(".a-note")).to_contain_text("按普通文字发送")
    await expect(rows).to_have_count(0)
    await page.keyboard.press("Enter")
    turn = page.locator("#thread .turn")
    await expect(turn.locator(".q.user")).to_have_text("\\/status")
    await expect(turn.locator(".a.md")).to_have_text("收到：/status")
    await expect(turn).to_have_count(1)


async def test_slash_refused_and_retry(fake_codex, page, paths, console):
    """A list that failed to load says why and loads again on request; until it loads nothing
    is called unsupported. A Codex command the console refuses is named so before sending, and
    sent anyway the server refuses it and the draft stays."""
    api = await api_for(page, console)
    await api("agent/create", name="Coder")
    (fake_codex / "skills-fail").touch()
    await open_agent(page, console, "Coder")
    draft, pop = page.locator("#draft"), page.locator("#slash")
    rows, note = pop.get_by_role("option"), pop.locator(".a-note")
    await draft.fill("/")
    await expect(note).to_contain_text("命令列表读取失败")
    await expect(note).to_contain_text("技能目录读取失败")
    await draft.fill("/status")
    await expect(note).to_contain_text("命令列表读取失败")
    await expect(note).not_to_contain_text("不支持")
    (fake_codex / "skills-fail").unlink()
    await draft.fill("/")
    await note.get_by_role("button", name="重新读取命令").click()
    await expect(rows).to_have_count(11)
    await draft.fill("/status")
    await expect(note).to_contain_text("/status 是 Codex 原生命令，控制台暂不支持")
    await expect(note.locator("code")).to_have_text("\\/status")
    await shot(page, "slash-desktop-refused")
    # A refresh that fails keeps the list it could not replace and says why under it.
    (fake_codex / "skills-fail").touch()
    await draft.fill("")
    await draft.fill("/")
    await expect(pop.locator(".a-load.bad")).to_contain_text("读取失败：")
    await expect(rows).to_have_count(11)
    (fake_codex / "skills-fail").unlink()
    await draft.fill("/Status 现在")
    await expect(note).to_contain_text("/Status 是 Codex 原生命令")
    await page.keyboard.press("Enter")
    await expect(page.locator("#toast")).to_contain_text("Hub 暂不支持")
    await expect(draft).to_have_value("/Status 现在")
    await expect(page.locator("#thread .turn")).to_have_count(0)
    # The same list on a phone.
    await page.set_viewport_size({"width": 390, "height": 760})
    await draft.fill("/")
    await expect(rows).to_have_count(11)
    await expect(pop.locator(".sl-tap")).to_be_visible()
    assert await page.evaluate(SLASH_FITS)
    await shot(page, "slash-phone-codex")


async def test_slash_agy_phone(agy_commands, page, paths, console):
    """AGY lists the commands its running CLI reported; before it runs the list says when they
    come. On a phone each row takes two lines and nothing runs off the screen. A list asked for
    the agent shown before arrives late and is dropped."""
    await page.set_viewport_size({"width": 390, "height": 760})
    api = await api_for(page, console)
    await api("agent/create", "agy", name="Cold")
    hot = (await api("agent/create", "agy", name="Hot"))["agent_id"]
    await open_agent(page, console, "Hot")
    draft, pop = page.locator("#draft"), page.locator("#slash")
    rows, note = pop.get_by_role("option"), pop.locator(".a-note")
    await draft.fill("/")
    await expect(note).to_contain_text("命令列表在 AGY 启动后提供")
    await say(page, "你好")
    await expect(page.locator("#thread .turn .a.md")).to_have_text("收到")
    await draft.fill("/")
    await expect(pop.locator(".sl-name")).to_have_text(["/plan", "/learn", "/label"])
    await expect(rows.locator(".sl-tag")).to_have_text(["AGY", "AGY", "AGY"])
    await expect(pop.locator(".sl-tap")).to_be_visible()
    await expect(pop.locator(".sl-keys")).to_be_hidden()
    await expect(pop.locator(".a-src")).to_have_text(
        "列表由 AGY CLI 提供，未列出的 /命令也会原样发送"
    )
    assert await page.evaluate(SLASH_FITS)
    await shot(page, "slash-phone-list")
    await rows.filter(has_text="/plan").click()
    await expect(draft).to_have_value("/plan ")
    await expect(pop.locator(".a-sig code")).to_have_text("/plan <task>")
    assert await page.evaluate(SLASH_FITS)
    await shot(page, "slash-phone-args")
    # Hot's list is held on its way back while the cold agent shows: it is dropped.
    late = Reply()

    async def hold(route):
        if json.loads(route.request.post_data)["params"]["agent_id"] == hot:
            late.reached.set()
            await late.release.wait()
        await route.continue_()

    await page.route("**/api/agent/commands", hold)
    await draft.fill("")
    await draft.fill("/")
    await late.arrived()
    await page.locator("#menu").click()
    await page.locator("#agents .agent").filter(has_text="Cold").click()
    await expect(page.locator("#chatbar")).to_contain_text("Cold")
    await draft.fill("/")
    await expect(note).to_contain_text("命令列表在 AGY 启动后提供")
    async with page.expect_response("**/api/agent/commands") as reply:
        late.release.set()
    await (await reply.value).finished()
    await painted(page)
    await expect(note).to_contain_text("命令列表在 AGY 启动后提供")
    await expect(rows).to_have_count(0)
    assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    await shot(page, "slash-phone-cold")


async def test_slash_turn_commands(fake_codex, relay, page, paths, console):
    """/compact shows a divider and /review a turn of its own. 回退 shows on turns the server
    says can be undone, while the agent is idle. /undo removes the newest turn and puts its
    prompt back, /fork opens a copy whose inherited turns cannot be undone, /new opens an empty
    session."""
    api = await api_for(page, console)
    await api("agent/create", name="Other")
    await api("agent/create", name="Coder")
    await relay.start()
    await open_agent(page, console, "Coder")
    draft, turns = page.locator("#draft"), page.locator("#thread .turn")
    rewind = page.locator('#thread [data-action="rollback"]')
    await say(page, "第一轮")
    await expect(turns.locator(".a.md")).to_have_text("收到：第一轮")
    first = turns.first.locator('[data-action="rollback"]')
    await expect(first).to_have_count(1)
    # While a turn runs, nothing offers 回退.
    await draft.fill("等待一下")
    await page.locator("#send").click()
    await expect(page.locator("#chatbar .st")).to_have_text("运行中")
    await expect(turns).to_have_count(2)
    await expect(rewind).to_have_count(0)
    (fake_codex / "go").touch()
    await expect(page.locator("#chatbar .st")).to_have_text("待命")
    await expect(first).to_have_count(1)
    await say(page, "/compact")
    divider = page.locator("#thread .turn.compact .sl-compact")
    await expect(divider).to_contain_text("上下文已压缩")
    await expect(divider).to_contain_text("你（控制台）")
    # Before any event, the reply to the send names the turn a review.
    relay.pause()
    await draft.fill("/review --base main")
    await page.locator("#send").click()
    review = turns.last
    await expect(review).to_contain_text("代码审查 · 运行中")
    await expect(review.locator(".q.user .sl-tok")).to_have_text("/review")
    await relay.cut()
    await expect(page.locator("#chatbar .st")).to_have_text("待命")
    await expect(review.locator(".q.user .sl-tok")).to_have_text("/review")
    await expect(review.locator(".q.user")).to_have_text("/review --base main")
    await expect(review).to_contain_text("代码审查 · 完成")
    await expect(review.locator(".a.md")).to_have_text("审查完成：没有发现问题")
    await expect(review.locator('[data-action="rollback"]')).to_have_count(1)
    await shot(page, "slash-desktop-turns")
    # /undo takes the review back and puts its prompt in the draft.
    await say(page, "/undo")
    await expect(draft).to_have_value("/review --base main")
    await expect(page.locator("#toast")).to_contain_text("已撤销 1 轮对话")
    await expect(turns.locator(".sl-tok")).to_have_count(0)
    await expect(turns.last).to_have_class(re.compile("compact"))
    # A reply that arrives after the page moved to another agent still keeps the prompt for
    # its session.
    await say(page, "第二轮")
    held = Reply()
    await page.route("**/api/agent/send", held)
    await draft.fill("/undo")
    await page.locator("#send").click()
    await held.arrived()
    await page.locator("#agents .agent").filter(has_text="Other").click()
    await expect(page.locator("#chatbar")).to_contain_text("Other")
    async with page.expect_response("**/api/agent/send") as reply:
        held.release.set()
    await (await reply.value).finished()
    await page.unroute("**/api/agent/send", held)
    await page.locator("#agents .agent").filter(has_text="Coder").click()
    await expect(page.locator("#chatbar")).to_contain_text("Coder")
    await expect(draft).to_have_value("第二轮")
    await expect(turns.filter(has_text="第二轮")).to_have_count(0)
    await draft.fill("")
    # /fork copies the turns, which cannot be undone in the copy. Its events move the view
    # before its reply arrives; the reply still counts.
    held = Reply()
    await page.route("**/api/agent/send", held)
    await draft.fill("/fork 分支")
    await page.locator("#send").click()
    await held.arrived()
    await expect(page.locator("#session option:checked")).to_have_text("分支")
    held.release.set()
    await expect(page.locator("#toast")).to_contain_text("已分叉新会话「分支」")
    await page.unroute("**/api/agent/send", held)
    await expect(turns.locator(".a.md").first).to_have_text("收到：第一轮")
    await expect(rewind).to_have_count(0)
    await say(page, "/new 空白")
    await expect(page.locator("#session option:checked")).to_have_text("空白")
    await expect(turns).to_have_count(0)
    await expect(page.locator("#thread .center")).to_contain_text("输入第一条消息")


async def test_slash_result_cards(fake_codex, page, paths, console):
    """/model and /mcp answer with a card shown once, after the turn that was last; /model
    shows the configured model and a listed one fills /model in; /mcp lists the agent's servers
    as Codex reports them. /rename renames the session. A card closes, and turns sent later
    follow it."""
    servers = {"docs": {"command": "unused"}, "tracker": {"command": "unused"}}
    (paths.project / ".mcp.json").write_text(json.dumps({"mcpServers": servers}))
    api = await api_for(page, console)
    await api("agent/create", name="Coder", permissions={"mcp_servers": ["docs", "tracker"]})
    await open_agent(page, console, "Coder")
    draft, cards = page.locator("#draft"), page.locator("#thread .sl-fb")
    await say(page, "/model")
    card = cards.last
    await expect(card.locator(".meta code")).to_have_text("/model")
    await expect(card).to_be_in_viewport()
    await expect(page.locator("#thread .center")).to_have_count(0)
    await expect(card.locator(".sl-kv")).to_have_text("配置跟随目录默认 · 模型默认")
    # A turn starts the thread on the catalog default; the card still shows what is configured,
    # and it follows that turn.
    await say(page, "第一轮")
    await say(page, "/model")
    card = cards.last
    await expect(card.locator(".sl-kv")).to_have_text("配置跟随目录默认 · 模型默认")
    await expect(page.locator("#thread > *").nth(1)).to_have_class(re.compile("turn"))
    await expect(page.locator("#thread > *").nth(2)).to_have_class(re.compile("sl-fb"))
    models = card.locator(".sl-models button")
    await expect(models).to_have_count(2)
    await expect(models.first).to_contain_text("GPT-5.5 · 默认")
    await expect(models.first).to_contain_text("low / medium / high")
    await shot(page, "slash-desktop-model")
    await models.filter(has_text="gpt-5.5-mini").click()
    await expect(draft).to_have_value("/model gpt-5.5-mini ")
    await expect(draft).to_be_focused()
    await page.locator("#send").click()
    await expect(cards).to_have_count(3)
    await expect(cards.last.locator(".sl-sum")).to_contain_text("已切换模型为 gpt-5.5-mini")
    await expect(cards.last.locator(".sl-kv")).to_have_text("之前跟随目录默认 · 模型默认")
    await expect(page.locator("#chatbar .md")).to_contain_text("gpt-5.5-mini")
    await say(page, "/model")
    await expect(cards.last.locator(".sl-models button.on")).to_contain_text("gpt-5.5-mini")
    await say(page, "/mcp")
    await expect(cards.last.locator(".meta code")).to_have_text("/mcp")
    await expect(cards.last.locator(".sl-sum")).to_contain_text("当前挂载 2 个 MCP 服务")
    await expect(cards.last.locator(".sl-mcp tr")).to_have_text(
        [
            re.compile(r"^docs\s*running\s*2 个工具\s*unsupported$"),
            re.compile(r"^tracker\s*—\s*—\s*$"),
        ]
    )
    # A card closes; a turn sent after the cards follows them.
    await cards.first.get_by_role("button", name="关闭这条结果").click()
    await expect(cards).to_have_count(4)
    await say(page, "之后的消息")
    await expect(page.locator("#thread > *").last).to_have_class(re.compile("turn"))
    await say(page, "/rename 结算页复查")
    await expect(page.locator("#session option:checked")).to_have_text("结算页复查")
    await expect(page.locator("#toast")).to_contain_text("已将会话重命名为「结算页复查」")
    await page.set_viewport_size({"width": 390, "height": 760})
    await say(page, "/model")
    await expect(cards).to_have_count(5)
    await expect(cards.last).to_be_in_viewport()
    # On a phone a model row keeps to its name and efforts, one line each.
    for row in await cards.last.locator(".sl-models button").all():
        assert await row.evaluate("b => b.getBoundingClientRect().height <= 44")
    assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    await shot(page, "slash-phone-model")


async def test_long_text_fits(agy_commands, fake_codex, page, paths, console):
    """What a CLI or a person writes is shown as written and laid out by the page: a long
    session title ends in an ellipsis in the bar, and a command's long description and spaced
    hint wrap inside the list, on a desktop and on a phone."""
    api = await api_for(page, console)
    await api("agent/create", "agy", name="Agy")
    await api("agent/create", name="Coder")
    draft, pop = page.locator("#draft"), page.locator("#slash")
    title = "checkout-amount-format-review-" * 4 + "结算页金额格式复查与负数显示核对" * 3
    for width, height in ((1280, 820), (390, 760)):
        await page.set_viewport_size({"width": width, "height": height})
        await open_agent(page, console, "Coder")
        await say(page, f"/rename {title}")
        await expect(page.locator("#session option:checked")).to_have_text(title)
        assert await page.evaluate(TITLE_FITS)
    await shot(page, "long-title-phone")
    await page.locator("#menu").click()
    await page.locator("#agents .agent").filter(has_text="Agy").click()
    await say(page, "你好")
    for width, height in ((390, 760), (1280, 820)):
        await page.set_viewport_size({"width": width, "height": height})
        await draft.fill("/la")
        await expect(pop.locator(".a-opt.on")).to_contain_text("/label")
        assert width > 640 or await page.evaluate(SLASH_FITS)
        assert await page.evaluate(SLASH_WRAPS)
        await page.keyboard.press("Tab")
        await expect(pop.locator(".a-sig-head code")).to_have_text('/label --label "a  b"')
        hint = await pop.locator(".a-sig-head code").evaluate("x => x.innerText")
        assert hint == '/label --label "a  b"'
        assert await page.evaluate(SLASH_WRAPS)
        await shot(page, f"long-command-{'phone' if width < 640 else 'desktop'}")


# A notice shows under the conversation's top bar and leaves the draft and the send button free.
NOTICE_CLEAR = """() => {
    const box = (id) => document.getElementById(id).getBoundingClientRect()
    const t = box('toast'), bar = box('chatbar')
    const apart = (o) => t.right <= o.left || o.right <= t.left || t.bottom <= o.top || o.bottom <= t.top
    return t.height > 0 && t.top >= bar.bottom && t.left >= 0 && t.right <= innerWidth &&
        apart(box('composer')) && apart(box('draft')) && apart(box('send'))
}"""


async def test_notice_leaves_the_draft_free(fake_codex, page, paths, console):
    """An error, and a success after it, show under the top bar: on a phone and on a desktop the
    draft and the send button stay free to use while the notice shows."""
    api = await api_for(page, console)
    await api("agent/create", name="Coder")
    draft, toast = page.locator("#draft"), page.locator("#toast")
    for width, height in ((390, 760), (1280, 820)):
        await page.set_viewport_size({"width": width, "height": height})
        await open_agent(page, console, "Coder")
        await draft.fill("/status")
        await page.keyboard.press("Escape")
        await page.locator("#send").click()
        await expect(toast).to_have_class("bad")
        await expect(toast).to_contain_text("Hub 暂不支持")
        assert await page.evaluate(NOTICE_CLEAR)
        await shot(page, f"notice-{'phone' if width < 640 else 'desktop'}")
        # The draft is still there to fix, and sends while the notice shows.
        await draft.fill("/rename 结算页复查")
        await page.locator("#send").click(timeout=2000)
        await expect(toast).to_have_text("已将会话重命名为「结算页复查」")
        assert await page.evaluate(NOTICE_CLEAR)


async def test_drawer_closes(page, console):
    """The drawer closes from its close button, its cancel button and a click on the backdrop.
    A press that starts inside the drawer and ends on the backdrop (selecting text) keeps it."""
    api = await api_for(page, console)
    await api("agent/create", name="Closer")
    await page.set_viewport_size({"width": 1280, "height": 720})
    await page.goto(console)
    await expect(page.locator("#chatbar .who b")).to_have_text("Closer")
    drawer = page.locator("#drawer")
    details = page.locator("#chatbar [data-action=details]")

    await details.click()
    await expect(drawer).to_be_visible()
    await drawer.locator(".drawer-header [data-action=dismiss]").click()
    await expect(drawer).to_be_hidden()

    await details.click()
    await expect(drawer).to_be_visible()
    await page.mouse.click(100, 300)
    await expect(drawer).to_be_hidden()

    await details.click()
    await expect(drawer).to_be_visible()
    box = await drawer.bounding_box()
    await page.mouse.move(box["x"] + 40, 300)
    await page.mouse.down()
    await page.mouse.move(100, 300)
    await page.mouse.up()
    await expect(drawer).to_be_visible()
    await page.keyboard.press("Escape")
    await expect(drawer).to_be_hidden()

    await page.locator('.rail-head [data-action="settings"]').click()
    await expect(page.locator("#heading")).to_have_text("全局设置")
    await page.locator('#actions [data-action="dismiss"]').click()
    await expect(drawer).to_be_hidden()


async def test_console_preset_and_create_drawers_omit_mode_while_settings_keeps_mode(
    page, paths, console
):
    folder = Path(os.environ["CLAUDE_CONFIG_DIR"]) / "agents"
    folder.mkdir(parents=True)
    (folder / "coder.md").write_text("---\nname: coder\n---\nBackend prompt")

    await page.goto(console)

    # Global settings drawer STILL has #mode (without "继承全局") and saves mode changes.
    await page.locator('.rail-head [data-action="settings"]').click()
    await expect(page.locator("#mode")).to_be_visible()
    opts = await page.locator("#mode option").all_text_contents()
    assert opts == ["追加提示", "替换提示"]
    await page.locator("#mode").select_option("replace")
    await page.locator("#actions .primary").click()
    await expect(page.locator("#drawer")).not_to_be_visible()

    # Presets drawer: edit global preset has NO #mode control.
    await page.locator('.rail-head [data-action="presets"]').click()
    await page.locator('[data-action="import"]').click()
    await expect(page.locator(".preset")).to_have_count(1)
    await page.locator('.preset [data-action="edit"]').click()
    await expect(page.locator("#name")).to_be_visible()
    await expect(page.locator("#mode")).to_have_count(0)
    await page.fill("#description", "Edited without mode")
    await page.locator("#actions .primary").click()
    await expect(page.locator(".preset")).to_contain_text("Edited without mode")

    # Create agent drawer has NO #mode control and creates an agent cleanly.
    await page.locator('.preset [data-action="create"]').click()
    await expect(page.locator("#preset")).to_be_visible()
    await expect(page.locator("#mode")).to_have_count(0)
    await page.locator("#actions .primary").click()
    await expect(page.locator("#chatbar")).to_contain_text("编码员")
