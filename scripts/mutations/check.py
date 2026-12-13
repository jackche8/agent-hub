"""Mutate only temporary source copies. A collection error or crash is not a killed mutant."""

import os
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CASES = {
    "test_global_role_console": (
        "web/drawers.js",
        "if (shared) await ask(t, post('operator/preset_update', data, t.key))",
        "if (shared) await Promise.resolve()",
    ),
    "test_global_role_service": (
        "biz/service.py",
        "import_all(entries, operator=True)",
        "import_all(entries, operator=False)",
    ),
    "test_global_role_store": (
        "logic/tool_policy.py",
        '"agy": [*AGY_SAFE, "read_file", "run_command"]',
        '"agy": [*AGY_SAFE, "read_file", "run_command", "edit_file"]',
    ),
    "test_create_from_project_plus": (
        "web/drawers.js",
        "project !== state.key && !(await go(project))",
        "project !== state.key && false",
    ),
    "test_native_directory_drop": ("biz/projects.py", "if (p.parent / name).is_dir()", "if False"),
    "test_project_navigation": (
        "biz/projects.py",
        "key = key or self.start.key",
        "key = self.start.key",
    ),
    "test_usage_refresh": ("web/app.js", "30 * 60 * 1000", "35 * 60 * 1000"),
    "test_rollback_in_console": ("web/app.js", "setDraft(result.draft)", "setDraft('')"),
    "test_project_tree": (
        "web/app.js",
        "const background = limiter(4)",
        "const background = limiter(64)",
    ),
    "test_lost_agent": (
        "web/app.js",
        "lost: mode === 'pick' && !!id",
        "lost: false",
    ),
    "test_agent_conflict": (
        "web/drawers.js",
        "const conflict = info.conflict || effective.conflict",
        "const conflict = null",
    ),
    "test_add_button_visibility": (
        "web/app.css",
        ".project-node .create-child {\n  opacity: 0;",
        "#rail .project-node .create-child {\n  opacity: 0;",
    ),
    "test_usage_weekly_flag": (
        "web/app.js",
        "five != null && week < five",
        "five != null && week <= five",
    ),
    "test_pick_vanished_agent": (
        "web/app.js",
        "if (!agent && mode === 'enter')",
        "if (!agent && mode !== 'list')",
    ),
    "test_slow_switch": (
        "web/app.js",
        "if (!state.key || navigating || polling) return",
        "if (!state.key || polling) return",
    ),
    "test_switch_locks_view": ("web/app.js", "if (el) el.inert = on", "if (el) el.inert = false"),
    "test_history_race": (
        "web/app.js",
        "  if (key) go(key, false)",
        "  if (key && key !== state.key) go(key, false)",
    ),
    "test_stale_create": (
        "web/drawers.js",
        "if (!current(t)) stale(t)\n        const a = await ask(",
        "if (false) stale(t)\n        const a = await ask(",
    ),
    "test_stale_presets": (
        "web/app.js",
        "if (entering) closeDrawers()",
        "if (false) closeDrawers()",
    ),
    "test_late_drawer_reply": (
        "web/drawers.js",
        "    !!t &&\n    t === shown &&\n",
        "    !!t &&\n",
    ),
    "test_late_view_reply": (
        "web/drawers.js",
        "(shown = { key: state.key,",
        "(shown = (dialog.open && shown) || { key: state.key,",
    ),
    "test_stale_details": (
        "web/drawers.js",
        "    if (!current(t)) throw dropped\n    return reply",
        "    if (false) throw dropped\n    return reply",
    ),
    "test_drawers_and_mobile": (
        "biz/service.py",
        "acl = narrow(settings.permissions, preview.role)",
        "acl = preview.role",
    ),
    "test_codex_visible_tools": (
        "logic/tool_policy.py",
        '"shell_tool": "shell" in self.native',
        '"shell_tool": True',
    ),
    "test_shared_preset_crud": (
        "biz/service.py",
        "profile.models[backend] = model",
        "profile.models[backend] = 'wrong'",
    ),
    "test_boundaries_and_global_ceiling": (
        "biz/service.py",
        'self.store.agent(aid)["backend"] != backend',
        "False",
    ),
    "test_background_cancel_and_rollback": (
        "biz/service.py",
        '"draft": row["prompt"]',
        '"draft": ""',
    ),
    "test_global_confirmation": (
        "biz/access.py",
        "if changes := widened(previous, settings):",
        "if changes := []:",
    ),
    "test_project_confirmation": (
        "biz/access.py",
        'await self.require(f"允许 Agent Hub 添加项目？\\n{str(paths.project)!r}")',
        "pass",
    ),
    "test_preset_confirmation": ("biz/access.py", "if not changes:", "if True:"),
    "test_import_confirmation": (
        "logic/tool_policy.py",
        "and was_denied and not denied",
        "and False",
    ),
    "test_stale_confirmation": (
        "biz/access.py",
        "if self.store.settings() != settings or snapshot() != previous:",
        "if snapshot() != previous:",
    ),
    "test_desktop_errors": ("logic/desktop.py", "return code == 0", "return True"),
    "test_agy_workspace_filter": (
        "logic/mcp_catalog.py",
        "if excluded := workspace.difference(servers):",
        "if excluded := set():",
    ),
    "test_agy_append_guard": (
        "logic/backends/agy.py",
        "exclude = plan.mcp_only or",
        "exclude =",
    ),
    "test_no_delegation": (
        "logic/tool_policy.py",
        "if name not in DELEGATION",
        "if True",
    ),
    "test_codex_sandbox": (
        "logic/tool_policy.py",
        '"sandbox": "workspace-write" if writable else "read-only"',
        '"sandbox": "workspace-write"',
    ),
    "test_codex_approval": (
        "logic/tool_policy.py",
        '"approvalPolicy": "never"',
        '"approvalPolicy": "on-request"',
    ),
    "test_history_checkpoint": ("logic/sessions.py", "rowid>=?", "rowid>?"),
    "test_preset_sync": ("logic/claude_presets.py", 'metadata.get("effort")', "None"),
    "test_limits_and_policy": (
        "logic/tool_policy.py",
        "set.intersection(*concrete)",
        "set.union(*concrete)",
    ),
    "test_catalog_scope": (
        "logic/mcp_catalog.py",
        "if recursive(name, command, args):",
        "if False:",
    ),
    "test_acyclic_native_sessions": (
        "logic/backends/agy.py",
        "self.atomic(rules, plan.prompt)",
        'self.atomic(rules, "lost")',
    ),
    "test_myai_real_cli_and_proxy": (
        "logic/tool_policy.py",
        "disabled.update(WRITE_TOOLS)",
        "disabled.clear()",
    ),
}


def run(test):
    file, old, new = CASES[test]
    with tempfile.TemporaryDirectory() as directory:
        tmp = Path(directory)
        package = tmp / "agent_hub"
        shutil.copytree(
            ROOT / "src/agent_hub", package, ignore=shutil.ignore_patterns("__pycache__")
        )
        target = package / file
        src = target.read_text()
        if src.count(old) != 1 or old == new:
            raise RuntimeError(f"Review mutation for {test}")
        target.write_text(src.replace(old, new))
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "-q",
                "--tb=short",
                "-k",
                test,
                "-m",
                "not live",
            ],
            cwd=ROOT,
            env={**os.environ, "PYTHONPATH": str(tmp), "AGENT_HUB_MUTATION": str(tmp)},
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=130,
        )
        killed = (
            result.returncode == 1 and "FAILED " in result.stdout and f"::{test}" in result.stdout
        )
        print(test, "RED" if killed else "INVALID OR SURVIVED", flush=True)
        return killed


if __name__ == "__main__":
    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(run, sys.argv[1:] or CASES))
    sys.exit(0 if all(results) else 1)
