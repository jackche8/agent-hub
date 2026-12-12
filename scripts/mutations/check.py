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
        "if (shared) await post('operator/preset_update', data)",
        "if (shared) await Promise.resolve()",
    ),
    "test_global_role_service": (
        "biz/service.py",
        "claude_presets.discover(), operator=True",
        "claude_presets.discover(), operator=False",
    ),
    "test_global_role_store": (
        "logic/tool_policy.py",
        '"agy": [*AGY_SAFE, "read_file", "run_command"]',
        '"agy": [*AGY_SAFE, "read_file", "run_command", "edit_file"]',
    ),
    "test_create_from_project_plus": (
        "web/drawers.js",
        "if (project && project !== state.key)",
        "if (false)",
    ),
    "test_native_directory_drop": ("biz/projects.py", "if (p.parent / name).is_dir()", "if False"),
    "test_project_navigation": (
        "biz/projects.py",
        "key = key or self.start.key",
        "key = self.start.key",
    ),
    "test_usage_refresh": ("web/app.js", "30 * 60 * 1000", "35 * 60 * 1000"),
    "test_rollback_in_console": ("web/app.js", "setDraft(result.draft)", "setDraft('')"),
    "test_drawers_and_mobile": (
        "web/permissions.js",
        "intersect(list, global.mcp_tools[name], role.mcp_tools[name])",
        "intersect(list, role.mcp_tools[name])",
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
    "test_model_scenario": (
        "logic/tool_policy.py",
        '"mcp_only": self.mcp_only',
        '"mcp_only": False',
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
                "live" if test == "test_model_scenario" else "not live",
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
