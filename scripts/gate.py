"""One time-bounded verification entry point. --live is the only paid model cluster."""

import argparse
import os
import signal
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PY = sys.executable
LIMIT = 300


def run(name, args, deadline):
    start = time.monotonic()
    print(f"START {name}", flush=True)
    proc = subprocess.Popen(
        args,
        cwd=ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        start_new_session=True,
    )
    try:
        out = proc.communicate(timeout=max(0, deadline - time.monotonic()))[0]
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()
        print(f"TIMEOUT {name}", flush=True)
        return False
    # Test assertions may contain tool responses. Log only node names and counts.
    for line in out.splitlines():
        if line.startswith("tests/") and ".py:" in line:
            print(line.split(": in ")[0].split(" ")[0], flush=True)
        if line.startswith(("FAILED ", "ERROR ")):
            print(line.split(" - ")[0], flush=True)
        elif line.endswith((" RED", " INVALID OR SURVIVED")) or (
            " passed" in line and " in " in line
        ):
            print(line, flush=True)
    print(
        f"{'OK' if proc.returncode == 0 else 'FAILED'} {name} {time.monotonic() - start:.1f}s",
        flush=True,
    )
    return proc.returncode == 0


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--live", action="store_true", help="Run one authenticated model scenario per backend"
    )
    parser.add_argument(
        "--mutations", action="store_true", help="Prove each regression detects an isolated fault"
    )
    args = parser.parse_args()
    start = time.monotonic()
    deadline = start + LIMIT - 1
    pytest = [PY, "-m", "pytest", "-q", "--tb=short", "--show-capture=no"]
    checks = [
        ("lint", [PY, "-m", "ruff", "check", "src", "scripts", "tests"]),
        ("format", [PY, "-m", "ruff", "format", "--check", "src", "scripts", "tests"]),
        ("protocols + browser", [*pytest, "-m", "not live"]),
    ]
    if args.mutations:
        checks.append(("mutations", [PY, "scripts/mutations/check.py"]))
    ok = all(run(name, cmd, deadline) for name, cmd in checks)
    if ok and args.live:
        with ThreadPoolExecutor(max_workers=2) as pool:
            runs = [
                pool.submit(run, "model " + b, [*pytest, "-m", "live", "-k", b], deadline)
                for b in ("agy", "codex")
            ]
            ok = all([r.result() for r in runs])
    print(
        f"GATE {'PASS' if ok else 'FAIL'} | live={int(args.live)} mutations={int(args.mutations)} | {time.monotonic() - start:.1f}s / {LIMIT}s",
        flush=True,
    )
    return int(not ok)


if __name__ == "__main__":
    sys.exit(main())
