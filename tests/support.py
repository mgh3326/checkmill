"""Shared by the tests: paths, and a process check that does not count zombies."""
import os
import subprocess
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CHECKMILL = ROOT / "bin" / "checkmill"
PARALLEL = ROOT / "libexec" / "parallel.py"


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    return bool(state) and not state.startswith("Z")


def assert_gone(case, pid_file, seconds=20):
    deadline = time.time() + seconds
    left = [int(p) for p in pid_file.read_text().split()]
    while any(map(alive, left)) and time.time() < deadline:
        time.sleep(0.05)
    case.assertEqual([p for p in left if alive(p)], [], "processes outlived the run")


def wait_for(pid_file, seconds=30):
    until = time.time() + seconds
    while not (pid_file.exists() and pid_file.read_text()) and time.time() < until:
        time.sleep(0.05)
