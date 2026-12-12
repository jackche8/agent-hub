"""Mutate only temporary source copies. A collection error or crash is not a killed mutant."""

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CASES = {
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
            timeout=100,
        )
        killed = (
            result.returncode == 1 and "FAILED " in result.stdout and f"::{test}" in result.stdout
        )
        print(test, "RED" if killed else "INVALID OR SURVIVED", flush=True)
        return killed


if __name__ == "__main__":
    sys.exit(0 if all([run(t) for t in sys.argv[1:] or CASES]) else 1)
