"""Install a committed revision into the production venv (.venv).

Production (.venv, systemd console, every `agent-hub mcp` and per-turn worker)
runs a fixed, non-editable copy of one commit. Development and tests use the
editable .venv-dev, so edits in src/ never reach running agents until released.

    .venv-dev/bin/python scripts/release.py            # install HEAD
    .venv-dev/bin/python scripts/release.py <commit>   # install / roll back to a commit
    .venv-dev/bin/python scripts/release.py --restart  # also restart the console when idle
"""

import argparse
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROD = ROOT / ".venv"
STAMP = PROD / "agent-hub-release"


def git(*args):
    return subprocess.run(
        ["git", "-C", str(ROOT), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def running_turns():
    out = subprocess.run(
        ["pgrep", "-f", "agent_hub.biz.worker"], capture_output=True, text=True
    ).stdout
    return len(out.split())


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("rev", nargs="?", default="HEAD")
    ap.add_argument(
        "--restart", action="store_true", help="restart agent-hub.service if no turn is running"
    )
    ap.add_argument("--force", action="store_true", help="install even while turns are running")
    args = ap.parse_args()

    busy = running_turns()
    if busy and not args.force:
        sys.exit(f"有 {busy} 个回合正在运行，未安装。等回合结束后重试，或加 --force。")

    commit = git("rev-parse", "--verify", args.rev + "^{commit}")
    if args.rev == "HEAD" and git("status", "--porcelain", "--untracked-files=no"):
        print("注意：工作区有未提交改动，发布的是已提交的 HEAD。", file=sys.stderr)
    uv = shutil.which("uv")
    with tempfile.TemporaryDirectory(prefix="agent-hub-release.") as tmp:
        archive = subprocess.run(
            ["git", "-C", str(ROOT), "archive", "--format=tar", commit],
            check=True,
            capture_output=True,
        ).stdout
        subprocess.run(["tar", "-x", "-C", tmp], input=archive, check=True)
        cmd = (
            [
                uv,
                "pip",
                "install",
                "-q",
                "--python",
                str(PROD / "bin/python"),
                "--reinstall-package",
                "agent-hub",
                tmp,
            ]
            if uv
            else [
                str(PROD / "bin/python"),
                "-m",
                "pip",
                "install",
                "-q",
                "--force-reinstall",
                "--no-deps",
                tmp,
            ]
        )
        subprocess.run(cmd, check=True)
    where = subprocess.run(
        [str(PROD / "bin/python"), "-I", "-c", "import agent_hub; print(agent_hub.__file__)"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    if str(ROOT / "src") in where:
        sys.exit(f"发布失败：生产环境仍指向源码目录 {where}")
    STAMP.write_text(f"{commit}\n{datetime.now().isoformat(timespec='seconds')}\n")
    print(f"已发布 {commit[:9]} → {where}")

    busy = running_turns()
    if not args.restart:
        print("新回合立即使用新版本；控制台与已启动的 MCP 进程在重启后生效（--restart）。")
    elif busy:
        print(f"有 {busy} 个回合正在运行，未重启控制台，稍后再执行 --restart。")
    else:
        subprocess.run(["systemctl", "--user", "restart", "agent-hub.service"], check=True)
        print("控制台已重启。")


if __name__ == "__main__":
    main()
