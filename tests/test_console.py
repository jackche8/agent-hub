import os
from pathlib import Path

from conftest import ask, bridge
from playwright.async_api import expect


async def shot(page, name):
    if folder := os.getenv("HUB_SCREEN_TEST"):
        await page.screenshot(path=Path(folder) / (name + ".png"))


async def test_drawers_and_mobile(page, managed, console):
    folder = Path(os.environ["CLAUDE_CONFIG_DIR"]) / "agents"
    folder.mkdir(parents=True)
    (folder / "coder.md").write_text("---\nname: coder\ndescription: Test\n---\nSay hello")
    await page.goto(console)
    await expect(page.locator("#empty")).to_be_visible()
    await shot(page, "start")
    await page.locator('nav [data-action="settings"]').click()
    await page.locator("#only").check()
    await page.locator("#native summary").first.click()
    await expect(page.locator('[data-key="run_command"]')).to_be_disabled(timeout=23000)
    await shot(page, "permission")
    await page.locator("#servers button").first.click()
    await page.locator('.tools-area [data-key="fs_delete"]').uncheck()
    await page.locator("#actions .primary").click()
    await expect(page.locator("#drawer")).not_to_be_visible()
    await page.locator('nav [data-action="presets"]').click()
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
            await page.locator('nav [data-action="presets"]').click()
        await page.locator('.preset [data-action="create"]').click()
        await page.locator(f'#backend [value="{backend}"]').check()
        await expect(page.locator("#prompt")).to_have_value("Say hello")
        await page.locator("#servers button").first.click()
        await expect(page.locator('[data-key="fs_delete"]')).to_be_disabled(timeout=23000)
        await page.fill("#name", backend + " coder")
        await page.locator("#actions .primary").click()
        await expect(page.locator("#chatbar")).to_contain_text(backend + " coder")
    await expect(page.locator(".agent")).to_have_count(2)
    await shot(page, "conversation")
    await page.set_viewport_size({"width": 375, "height": 740})
    await page.locator("#menu").click()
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
    await expect(page.locator("#agents .group")).to_have_text("Codex1")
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
    await page.locator('nav [data-action="presets"]').click()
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
    for i in range(2):
        await page.locator(".agent").nth(i).click()
        await expect(page.locator(".user")).to_have_count(1)
        if not i:
            await page.locator('nav [data-action="settings"]').click()
            await page.locator("#only").check()
            await page.locator("#actions .primary").click()
            await page.locator('[data-action="rollback"]').click()
            await expect(page.locator("#toast")).to_contain_text("无法回退")
            await expect(page.locator(".user")).to_have_count(1)
            await page.locator('nav [data-action="settings"]').click()
            await page.locator("#only").uncheck()
            await page.locator("#actions .primary").click()
        await page.locator('[data-action="rollback"]').click()
        await expect(page.locator("#draft")).to_have_value(original)
        await expect(page.locator(".user")).to_have_count(0)
    await page.locator('nav [data-action="settings"]').click()
    await page.locator("#only").check()
    await expect(page.locator("#warning")).to_be_visible()
    await page.locator("#actions .primary").click()
    await page.locator("#send").click()
    await expect(page.locator("#toast")).to_contain_text("myai_tools")
    await expect(page.locator("#draft")).to_have_value(original)


async def test_usage_refresh(page, console):
    await page.clock.install()
    urls = []
    page.on(
        "request", lambda req: urls.append(req.url) if req.url.endswith("/api/hub/usage") else None
    )
    await page.goto(console)
    await expect(page.locator("#usage")).to_contain_text("更新失败", timeout=42000)
    assert len(urls) == 2
    # The clean Codex home is signed out. No previous numbers may remain on failure.
    await expect(page.locator("#usage .window").filter(has_text="Codex")).not_to_contain_text("%")
    await expect(page.locator("#usage")).not_to_contain_text("更新中", timeout=42000)
    await page.locator('[data-action="refresh"]').click()
    await expect(page.locator("#usage")).not_to_contain_text("更新中", timeout=42000)
    assert len(urls) == 4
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
    await page.fill("#draft", "A private draft")
    await shot(page, "tree")
    await expect(page.locator("a.project-row")).to_have_count(0)
    path = managed.project.parent / "B"
    await page.locator("#rail").drop({"data": {"text/uri-list": path.as_uri()}})

    await expect(page.locator("#folderName")).to_have_text("B")
    await expect(page.locator("#empty")).to_be_visible()
    assert not await page.locator(".agent").count()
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
    await expect(page.locator("a.project-row")).to_be_hidden()
    await page.get_by_role("button", name="在 B 新建子代理").click()
    await expect(page.locator("#warning")).to_contain_text("当前项目未接入 myai_tools")
    await page.locator('#backend [value="codex"]').check()
    await page.fill("#name", "B only")
    await page.locator("#actions .primary").click()
    await expect(page.locator("#draft")).to_have_value("")
    await page.locator("a.project-row").filter(has_text="A").click()
    await expect(page.locator("#draft")).to_have_value("A private draft")
    await expect(page.locator("#agents")).not_to_contain_text("B only")
    await shot(page, "tree-added")
    await page.locator(".sidebar-title [data-action=addProject]").click()
    await page.fill("#projectPath", str(path / "README.md"))
    await page.locator("#actions .primary").click()
    await expect(page.locator("#problem")).to_contain_text("目录")
    await page.fill("#projectPath", str(path))
    await page.locator("#actions .primary").click()
    await expect(page.locator("#agents")).to_contain_text("B only")
    await expect(page.locator("#projectCount")).to_have_text("2")
    assert (path / "README.md").read_text() == "untouched"


async def test_project_positions(page, paths, console):
    # Keep the quota panel height deterministic while the project list scrolls.
    await page.route(
        "**/api/hub/usage",
        lambda route: route.fulfill(json={"status": "error", "error": {"message": "offline"}}),
    )
    names = [f"Project {i:02}" for i in range(18)]
    for name in names:
        folder = paths.project.parent / name
        folder.mkdir()
        result = await page.request.post(
            console + "/api/operator/project_add", data={"path": str(folder)}
        )
        assert result.ok
        if name == "Project 16":
            key = (await result.json())["key"]
            agent = await page.request.post(
                console + "/api/agent/create",
                headers={"X-Agent-Project": key},
                data={"backend": "agy", "params": {"name": "First agent"}},
            )
            assert agent.ok
    await page.goto(console)
    await expect(page.locator("#empty")).to_be_visible()
    rows = page.locator("#tree .project-row")
    order = [*reversed(names), "A"]
    await expect(rows).to_have_text(order)

    async def select(name):
        row = rows.filter(has_text=name)
        await row.scroll_into_view_if_needed()
        before = await row.locator(".ellipsis").bounding_box()
        await row.click()
        await expect(page.locator("#folderName")).to_have_text(name)
        await expect(page.locator("#loading")).to_be_hidden()
        if await page.locator("#menu").is_visible():
            await page.locator("#menu").click()
        await expect(rows).to_have_text(order)
        after = await row.locator(".ellipsis").bounding_box()
        assert after["x"] == before["x"]
        assert after["y"] == before["y"]

    await select("Project 16")
    await expect(page.locator("#chatbar")).to_contain_text("First agent")
    await select("Project 15")
    await expect(page.locator("#empty")).to_be_visible()
    branch = page.locator(".project-node").filter(has_text="Project 16")
    toggle = branch.locator("summary > svg")
    await toggle.click()
    await expect(branch.locator(".agent")).to_be_hidden()
    await toggle.click()
    await branch.get_by_role("button", name="First agent").click()
    await expect(page.locator("#folderName")).to_have_text("Project 16")
    await expect(page.locator("#chatbar")).to_contain_text("First agent")
    await select("Project 03")
    await page.fill("#filter", "Project 0")
    await select("Project 07")
    await expect(page.locator("#filter")).to_have_value("Project 0")
    await page.fill("#filter", "missing-project")
    await expect(page.get_by_text("没有符合的项目或 Agent")).to_be_visible()
    await page.fill("#filter", "")
    await page.set_viewport_size({"width": 375, "height": 740})
    await page.locator("#menu").click()
    await select("Project 01")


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
    await expect(page.locator("#agents")).to_be_empty()
    assert not list(folder.iterdir())
    other = paths.project.parent.parent / "other" / folder.name
    other.mkdir(parents=True)
    os.utime(other, (1640000000, 1640000000))
    await drop(other)
    await expect(page.locator("#projectPath")).to_be_visible()
    await page.fill("#projectPath", str(other))
    await page.locator("#actions .primary").click()
    await expect(page.locator("#projectCount")).to_have_text("3")
