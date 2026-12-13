"""One time-bounded verification entry point. --live is the only paid model cluster."""

import argparse
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PY = sys.executable
LIMIT = 300
_PRINT_LOCK = threading.Lock()


def run(name, args, deadline):
    start = time.monotonic()
    with _PRINT_LOCK:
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
        with _PRINT_LOCK:
            print(f"TIMEOUT {name}", flush=True)
        return False
    # Test assertions may contain tool responses. Log only node names and counts.
    lines = []
    for line in out.splitlines():
        if line.startswith("tests/") and ".py:" in line:
            lines.append(line.split(": in ")[0].split(" ")[0])
        if line.startswith(("FAILED ", "ERROR ")):
            lines.append(line.split(" - ")[0])
        elif line.endswith((" RED", " INVALID OR SURVIVED")) or (
            (" passed" in line or " failed" in line) and " in " in line
        ):
            lines.append(line)
    lines.append(
        f"{'OK' if proc.returncode == 0 else 'FAILED'} {name} {time.monotonic() - start:.1f}s"
    )
    with _PRINT_LOCK:
        for line in lines:
            print(line, flush=True)
    return proc.returncode == 0


def collect_nodes(args, deadline):
    try:
        proc = subprocess.run(
            args,
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=max(1, deadline - time.monotonic()),
        )
    except subprocess.TimeoutExpired:
        return None
    if proc.returncode != 0:
        return None
    return [
        line.strip()
        for line in proc.stdout.splitlines()
        if line.startswith("tests/") and "::" in line
    ]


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
    ]
    ok = all(run(name, cmd, deadline) for name, cmd in checks)
    if ok:
        with tempfile.TemporaryDirectory(prefix="ahg-") as gate_tmp:
            base_pytest = [*pytest, "-p", "no:cacheprovider"]
            browser_nodes = collect_nodes(
                [
                    PY,
                    "-m",
                    "pytest",
                    "--collect-only",
                    "-q",
                    "-p",
                    "no:cacheprovider",
                    "-m",
                    "not live",
                    "tests/test_console.py",
                ],
                deadline,
            )
            if browser_nodes and len(browser_nodes) >= 2:
                browser_suites = [
                    (
                        "browser-1",
                        [*base_pytest, f"--basetemp={gate_tmp}/b1", *browser_nodes[0::2]],
                    ),
                    (
                        "browser-2",
                        [*base_pytest, f"--basetemp={gate_tmp}/b2", *browser_nodes[1::2]],
                    ),
                ]
            else:
                browser_suites = [
                    (
                        "browser",
                        [
                            *base_pytest,
                            f"--basetemp={gate_tmp}/b",
                            "-m",
                            "not live",
                            "tests/test_console.py",
                        ],
                    )
                ]
            suites = [
                *browser_suites,
                (
                    "protocols",
                    [
                        *base_pytest,
                        f"--basetemp={gate_tmp}/p",
                        "-m",
                        "not live",
                        "--ignore=tests/test_console.py",
                    ],
                ),
            ]
            with ThreadPoolExecutor(max_workers=len(suites)) as pool:
                runs = [pool.submit(run, name, cmd, deadline) for name, cmd in suites]
                ok = all([r.result() for r in runs])
    if ok and args.mutations:
        ok = run("mutations", [PY, "scripts/mutations/check.py"], deadline)
    if ok and args.live:
        with tempfile.TemporaryDirectory(prefix="ahg-live-") as live_tmp:
            with ThreadPoolExecutor(max_workers=2) as pool:
                runs = [
                    pool.submit(
                        run,
                        "model " + b,
                        [
                            *pytest,
                            "-p",
                            "no:cacheprovider",
                            f"--basetemp={live_tmp}/{b}",
                            "-m",
                            "live",
                            "-k",
                            b,
                        ],
                        deadline,
                    )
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
