#!/usr/bin/env python3
"""Run the checks listed in a file at the same time.

Each check is started in its own process group. Its output is held in <log dir>/<name>.log and printed as one log
group when the check ends, so checks never interleave. <result dir>/step-<name>.json records each check and
<result dir>/summary.json, written last, records the run. Every check runs to its end even when another fails. The exit
status is 0 only when every check exited 0. A check still running at the deadline, or when this process is told to stop
(SIGINT/SIGTERM), is recorded as timed out or cancelled, its log so far is printed, its process group is killed and the
run fails.
"""
from __future__ import annotations

import argparse
import datetime
import json
import math
import os
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import time

PROG = "checkmill parallel"
SCHEMA_CHECKS = "checkmill-parallel-v1"
SCHEMA_SUMMARY = "checkmill-parallel-summary-v1"
DEFAULT_DEADLINE_S = 1320
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


class ChecksError(Exception):
    pass


def utc(epoch):
    return datetime.datetime.fromtimestamp(epoch, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def write_json(path, value):
    with open(path + ".tmp", "w", encoding="utf-8") as out:
        json.dump(value, out, indent=2, sort_keys=True)
        out.write("\n")
    os.replace(path + ".tmp", path)


class Part:
    def __init__(self, name, argv, log_dir, result_dir, env=None, cwd=None, run_id=None):
        self.name, self.argv, self.env, self.cwd, self.run_id = name, argv, env, cwd, run_id
        self.log = os.path.join(log_dir, name + ".log")
        self.record_path = os.path.join(result_dir, "step-" + name + ".json")
        self.process, self.rc, self.state = None, None, "running"
        self.start = self.end = time.time()

    def launch(self):
        self.start = time.time()
        self.write_record()  # a runner that is killed outright leaves "running", never an earlier result
        with open(self.log, "wb") as out:
            try:
                child_env = None if self.env is None else {**os.environ, **self.env}
                self.process = subprocess.Popen(self.argv, stdin=subprocess.DEVNULL, stdout=out,
                                                stderr=subprocess.STDOUT, start_new_session=True,
                                                env=child_env, cwd=self.cwd)
            except (OSError, ValueError) as exc:  # ValueError: a NUL byte, or "=" in a variable's name
                out.write("could not start {}: {}\n".format(self.argv, exc).encode("utf-8"))
                self.finish("failed", 127)

    def finish(self, state, rc):
        self.state, self.rc, self.end = state, rc, time.time()
        self.write_record()

    def record(self):
        return {"step": self.name, "run_id": self.run_id, "state": self.state, "rc": self.rc,
                "start_utc": utc(self.start),
                "end_utc": None if self.state == "running" else utc(self.end),
                "duration_s": None if self.state == "running" else int(self.end - self.start)}

    def write_record(self):
        write_json(self.record_path, self.record())

    def report(self):
        """One log group holding everything the check printed; one that did not pass also raises an annotation."""
        head = "{}: {} (rc {}) after {} s".format(self.name, self.state, self.rc, int(self.end - self.start))
        if self.state != "passed":
            print("::error title=checks part {}::{}".format(self.name, head))
        print("::group::{}".format(head), flush=True)
        try:
            with open(self.log, "rb") as source:
                body = source.read()
        except OSError as exc:
            body = "no log: {}\n".format(exc).encode("utf-8")
        sys.stdout.buffer.write(body if body.endswith(b"\n") else body + b"\n")
        sys.stdout.buffer.flush()
        print("::endgroup::", flush=True)


def kill_group(process):
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(process.pid, sig)
        except ProcessLookupError:
            break
        except PermissionError:
            pass  # macOS says this when only a zombie is left in the group; the wait below reaps it
        try:
            process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            pass
    process.wait()


def run(parts, log_dir, result_dir, deadline_s, poll_s=0.5, env_by_name=None, cwd=None):
    """Run every (name, argv) pair at once. Returns 0 only when all of them exited 0; 128 + N when signal N stopped us."""
    os.makedirs(log_dir, exist_ok=True)
    os.makedirs(result_dir, exist_ok=True)
    started = time.time()
    run_id = "{}-{}".format(datetime.datetime.fromtimestamp(started, datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ"),
                            os.urandom(4).hex())
    summary_path = os.path.join(result_dir, "summary.json")
    if os.path.lexists(summary_path):
        os.unlink(summary_path)  # an earlier run's verdict is never this run's
    stop = []
    previous = {sig: signal.signal(sig, lambda number, _frame: stop.append(number)) for sig in (signal.SIGINT, signal.SIGTERM)}
    everything = [Part(item[0], item[1], log_dir, result_dir, (env_by_name or {}).get(item[0]), cwd, run_id)
                  for item in parts]
    try:
        for part in everything:
            if not stop:
                part.launch()
        print("checks: {} parts running side by side: {}".format(len(everything), ", ".join(p.name for p in everything)),
              flush=True)
        for part in everything:
            if part.state == "failed":
                part.report()
        running = [p for p in everything if p.state == "running" and p.process]
        while running and not stop and time.time() - started < deadline_s:
            time.sleep(poll_s)
            for part in list(running):
                rc = part.process.poll()
                if rc is None:
                    continue
                running.remove(part)
                # a part that a cancel killed before we saw the signal is still not a pass: rc decides, and it is not 0
                part.finish("passed" if rc == 0 else "failed", rc)
                part.report()
        state = "cancelled" if stop else "timed-out"
        for part in everything:
            if part.state == "running":
                part.finish(state, None)
                part.report()
                if part.process:
                    kill_group(part.process)
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
    wall = int(time.time() - started)
    print("checks parts, {} s wall:".format(wall))
    for part in everything:
        print("  {:<18} {:<10} rc={} {} s".format(part.name, part.state, part.rc, int(part.end - part.start)))
    sys.stdout.flush()
    if stop:
        status, state = 128 + stop[0], "cancelled"
    elif all(p.state == "passed" for p in everything):
        status, state = 0, "passed"
    else:
        status, state = 1, "failed"
    write_json(summary_path, {"schema": SCHEMA_SUMMARY, "run_id": run_id, "state": state, "exit_status": status,
                              "wall_s": wall, "checks": [part.record() for part in everything]})
    return status


def _deadline(value, label):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        raise ChecksError("{} must be a number above 0".format(label))
    return value


def load_checks(path):
    """Read a checks file: (parts, env_by_name, cwd or None, deadline_s)."""
    try:
        with open(path, encoding="utf-8") as source:
            data = json.load(source)
    except (OSError, ValueError) as exc:
        raise ChecksError("cannot read checks file {}: {}".format(path, exc)) from exc
    if not isinstance(data, dict) or data.get("schema") != SCHEMA_CHECKS:
        raise ChecksError("checks file schema must be {}".format(SCHEMA_CHECKS))
    rows = data.get("checks")
    if not isinstance(rows, list) or not rows:
        raise ChecksError("checks must be a non-empty list")
    parts, env_by_name, seen = [], {}, set()
    for row in rows:
        if not isinstance(row, dict):
            raise ChecksError("every check must be an object")
        name = row.get("name")
        if not isinstance(name, str) or not NAME_RE.match(name):
            raise ChecksError("check name {!r} must be letters, digits, dot, dash or underscore".format(name))
        # lower(): two names differing in case share one log file on a case-insensitive disk
        if name.lower() in seen:
            raise ChecksError("check name {} is used twice".format(name))
        seen.add(name.lower())
        argv = row.get("command")
        if not isinstance(argv, list) or not argv or any(not isinstance(a, str) for a in argv) or not argv[0]:
            raise ChecksError("check {} command must be a non-empty list of strings".format(name))
        env = row.get("env")
        if env is not None:
            if not isinstance(env, dict) or any(not isinstance(v, str) for v in env.values()):
                raise ChecksError("check {} env must map names to strings".format(name))
            env_by_name[name] = env
        parts.append((name, argv))
    cwd = data.get("cwd")
    if cwd is not None:
        if not isinstance(cwd, str) or not cwd:
            raise ChecksError("cwd must be a path")
        cwd = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(path)), os.path.expanduser(cwd)))
        if not os.path.isdir(cwd):
            raise ChecksError("cwd {} is not a folder".format(cwd))
    return parts, env_by_name, cwd, _deadline(data.get("deadline_s", DEFAULT_DEADLINE_S), "deadline_s")


def parse_args(argv):
    parser = argparse.ArgumentParser(prog=PROG, description="Run the checks listed in a file side by side.")
    parser.add_argument("--checks", required=True, metavar="FILE", help="checks file (JSON)")
    parser.add_argument("--out", metavar="DIR",
                        help="folder for logs/ and results/ (default: a new temporary folder, printed at the start)")
    parser.add_argument("--log-dir", metavar="DIR", help="folder for the logs (default: <out>/logs)")
    parser.add_argument("--result-dir", metavar="DIR", help="folder for the results (default: <out>/results)")
    parser.add_argument("--deadline", type=float, metavar="SECONDS",
                        help="stop what still runs after this long (default: deadline_s in the file, else {})".format(
                            DEFAULT_DEADLINE_S))
    parser.add_argument("--dry-run", action="store_true", help="list what would run; start and write nothing")
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(sys.argv[1:] if argv is None else argv)
    try:
        parts, env_by_name, cwd, deadline_s = load_checks(args.checks)
        if args.deadline is not None:
            deadline_s = _deadline(args.deadline, "--deadline")
    except ChecksError as exc:
        print("{}: {}".format(PROG, exc), file=sys.stderr)
        return 2
    if args.dry_run:
        print("DRY-RUN {} checks side by side, deadline {:g} s, in {}".format(len(parts), deadline_s, cwd or os.getcwd()))
        for name, command in parts:
            env = " ".join("{}={}".format(k, shlex.quote(v)) for k, v in sorted(env_by_name.get(name, {}).items()))
            print("  {:<18} {}{}".format(name, env + " " if env else "", " ".join(shlex.quote(a) for a in command)))
        return 0
    out = args.out
    if not out and not (args.log_dir and args.result_dir):
        out = tempfile.mkdtemp(prefix="checkmill-")
    log_dir = args.log_dir or os.path.join(out, "logs")
    result_dir = args.result_dir or os.path.join(out, "results")
    print("checks: logs in {}, results in {}".format(os.path.abspath(log_dir), os.path.abspath(result_dir)), flush=True)
    return run(parts, log_dir, result_dir, deadline_s, env_by_name=env_by_name, cwd=cwd)


if __name__ == "__main__":
    sys.exit(main())
