"""checkmill parallel, run as a CI job runs it, with stand-in checks: every check runs beside the others and to its
own end, a failing, hung, cancelled or unstartable check fails the run, and each check's output is one block of the log.
"""
import importlib.util
import json
import os
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path

from support import CHECKMILL, PARALLEL, ROOT, alive, assert_gone, wait_for


def py(code):
    return [sys.executable, "-u", "-c", textwrap.dedent(code)]


def load_parallel():
    spec = importlib.util.spec_from_file_location("parallel", str(PARALLEL))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.root = Path(self.dir.name).resolve()
        self.addCleanup(self.dir.cleanup)

    def checks_file(self, parts, **top):
        data = {"schema": "checkmill-parallel-v1",
                "checks": [{"name": name, "command": argv} for name, argv in parts]}
        data.update(top)
        path = self.root / "checks.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def command(self, parts, deadline=60):
        return [str(CHECKMILL), "parallel", "--checks", str(self.checks_file(parts, deadline_s=deadline)),
                "--log-dir", str(self.root / "logs"), "--result-dir", str(self.root / "results")]

    def env(self, **extra):
        return dict(os.environ, CHECKMILL_PYTHON=sys.executable, **extra)

    def run_parts(self, parts, deadline=60):
        return subprocess.run(self.command(parts, deadline), capture_output=True, text=True, timeout=120,
                              env=self.env())

    def cli(self, *args, **kwargs):
        return subprocess.run([str(CHECKMILL), "parallel", *args], capture_output=True, text=True, timeout=120,
                              env=self.env(), **kwargs)

    def record(self, name):
        return json.loads((self.root / "results" / ("step-%s.json" % name)).read_text())

    def summary(self):
        return json.loads((self.root / "results" / "summary.json").read_text())

    def block(self, out, name):
        """The log group of one check: (its header line, its body)."""
        head, _, rest = out.partition("::group::%s: " % name)
        self.assertTrue(rest, "no log group for %s in:\n%s" % (name, out))
        first, _, body = rest.partition("\n")
        return first, body.partition("::endgroup::")[0]


class Parallel(Base):
    def test_all_passing_checks_pass_and_each_has_a_log_a_result_and_a_block(self):
        r = self.run_parts([["one", py("print('from one')")], ["two", py("print('from two')")]])
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        for name, other in (("one", "two"), ("two", "one")):
            head, body = self.block(r.stdout, name)
            self.assertIn("passed (rc 0)", head)
            self.assertIn("from " + name, body)
            self.assertNotIn("from " + other, body)
            self.assertEqual((self.root / "logs" / (name + ".log")).read_text(), "from %s\n" % name)
            record = self.record(name)
            self.assertEqual((record["step"], record["state"], record["rc"]), (name, "passed", 0))
            self.assertIsInstance(record["duration_s"], int)
        self.assertNotIn("::error", r.stdout)

    def test_checks_run_at_the_same_time(self):
        # each waits for the other's marker: run one after the other, the first would never see the second's
        wait = """
            import pathlib, time
            pathlib.Path({mine!r}).write_text('up')
            while not pathlib.Path({theirs!r}).exists(): time.sleep(0.02)
        """
        a, b = str(self.root / "a"), str(self.root / "b")
        r = self.run_parts([["a", py(wait.format(mine=a, theirs=b))], ["b", py(wait.format(mine=b, theirs=a))]], deadline=30)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_one_failing_check_fails_the_run_after_the_others_finish(self):
        for position in range(3):
            with self.subTest(position=position):
                done = self.root / ("done-%d" % position)
                parts = [["slow-%d" % n, py("import time, pathlib; time.sleep(0.4); pathlib.Path(%r).open('a').write('x')" % str(done))]
                         for n in range(2)]
                parts.insert(position, ["bad", py("import sys; print('FAIL: test_named_thing'); sys.exit(3)")])
                r = self.run_parts(parts)
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertEqual(done.read_text(), "xx")  # a failure does not cut the other checks short
                head, body = self.block(r.stdout, "bad")
                self.assertIn("failed (rc 3)", head)
                self.assertIn("FAIL: test_named_thing", body)
                self.assertIn("::error title=checks part bad::", r.stdout)
                self.assertEqual((self.record("bad")["state"], self.record("bad")["rc"]), ("failed", 3))

    def test_a_check_killed_by_a_signal_is_not_a_pass(self):
        r = self.run_parts([["gone", py("import os, signal; os.kill(os.getpid(), signal.SIGKILL)")]])
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual((self.record("gone")["state"], self.record("gone")["rc"]), ("failed", -signal.SIGKILL))

    def test_a_check_that_cannot_start_fails_the_run(self):
        r = self.run_parts([["absent", [str(self.root / "no-such-program")]], ["fine", py("print('ok')")]])
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual((self.record("absent")["state"], self.record("absent")["rc"]), ("failed", 127))
        self.assertIn("could not start", self.block(r.stdout, "absent")[1])
        self.assertEqual(self.record("fine")["state"], "passed")
        r = self.run_parts([["absent", ["true\x00"]], ["fine", py("print('ok')")]])
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual((self.record("absent")["rc"], self.record("fine")["rc"]), (127, 0))

    def hang(self):
        """A check that starts a child of its own and never ends; returns the command and the file holding both pids."""
        pids = self.root / "pids"
        code = """
            import os, pathlib, subprocess, sys, time
            child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(600)'])
            print('hanging in test_named_hang', flush=True)
            pathlib.Path({0!r}).write_text('%d %d' % (os.getpid(), child.pid))
            time.sleep(600)
        """.format(str(pids))
        return py(code), pids

    def test_a_check_past_the_deadline_is_timed_out_killed_and_logged(self):
        command, pids = self.hang()
        r = self.run_parts([["hung", command], ["fine", py("print('ok')")]], deadline=5)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        head, body = self.block(r.stdout, "hung")
        self.assertIn("timed-out", head)
        self.assertIn("hanging in test_named_hang", body)
        self.assertEqual((self.record("hung")["state"], self.record("hung")["rc"]), ("timed-out", None))
        self.assertEqual(self.record("fine")["state"], "passed")
        self.assertEqual(self.summary()["state"], "failed")
        assert_gone(self, pids)

    def test_a_cancelled_run_fails_and_prints_what_the_check_had_written(self):
        for sig in (signal.SIGINT, signal.SIGTERM):
            with self.subTest(sig=sig.name):
                command, pids = self.hang()
                if pids.exists():
                    pids.unlink()
                process = subprocess.Popen(self.command([["hung", command]]), stdout=subprocess.PIPE,
                                           stderr=subprocess.PIPE, text=True, env=self.env())
                wait_for(pids)
                process.send_signal(sig)
                out, err = process.communicate(timeout=60)
                self.assertEqual(process.returncode, 128 + sig, out + err)
                self.assertIn("hanging in test_named_hang", self.block(out, "hung")[1])
                self.assertEqual(self.record("hung")["state"], "cancelled")
                self.assertEqual((self.summary()["state"], self.summary()["exit_status"]), ("cancelled", 128 + sig))
                assert_gone(self, pids)

    def test_a_check_that_exited_but_was_not_reaped_yet_can_still_be_stopped(self):
        mod = load_parallel()
        process = subprocess.Popen(py("pass"), start_new_session=True)
        until = time.time() + 20
        while alive(process.pid) and time.time() < until:  # ps, not poll(): poll() would reap it
            time.sleep(0.05)
        self.assertFalse(alive(process.pid), "the check did not exit")
        os.kill(process.pid, 0)  # still there, so a zombie: macOS refuses killpg on it (EPERM)
        mod.kill_group(process)
        self.assertEqual(process.returncode, 0)

    def test_the_commands_in_the_file_are_the_commands_that_run(self):
        parts = [["one", py("print('a')")], ["two", py("import sys; print(sys.argv[1:])") + ["x y", "-k"]]]
        loaded = load_parallel().load_checks(str(self.checks_file(parts)))[0]
        self.assertEqual(loaded, [(name, argv) for name, argv in parts])
        r = self.run_parts(parts)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("['x y', '-k']", self.block(r.stdout, "two")[1])


class Summary(Base):
    def test_one_summary_lists_every_check_and_carries_one_run_id(self):
        r = self.run_parts([["ok", py("pass")], ["bad", py("raise SystemExit(2)")]])
        self.assertEqual(r.returncode, 1)
        summary = self.summary()
        self.assertEqual((summary["state"], summary["exit_status"]), ("failed", 1))
        self.assertEqual({c["step"]: (c["state"], c["rc"]) for c in summary["checks"]},
                         {"ok": ("passed", 0), "bad": ("failed", 2)})
        self.assertEqual({c["run_id"] for c in summary["checks"]}, {summary["run_id"]})
        self.assertEqual(self.record("ok")["run_id"], summary["run_id"])
        self.assertIn("checks parts, ", r.stdout)

    def test_a_killed_run_leaves_no_earlier_summary_and_no_earlier_result(self):
        self.assertEqual(self.run_parts([["hung", py("pass")]]).returncode, 0)
        first = self.summary()["run_id"]
        pids = self.root / "pids"
        code = "import os, pathlib, time; pathlib.Path(%r).write_text(str(os.getpid())); time.sleep(600)" % str(pids)
        process = subprocess.Popen(self.command([["hung", py(code)]]), stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, env=self.env())
        wait_for(pids)
        process.kill()
        process.communicate(timeout=60)
        os.killpg(int(pids.read_text()), signal.SIGKILL)  # the check this test started; SIGKILL left it running
        self.assertFalse((self.root / "results" / "summary.json").exists())
        self.assertEqual(self.record("hung")["state"], "running")
        self.assertNotEqual(self.record("hung")["run_id"], first)


class CommandLine(Base):
    def test_out_holds_logs_and_results_and_without_it_a_new_folder_is_named(self):
        checks = self.checks_file([["one", py("print('hi')")]])
        r = self.cli("--checks", str(checks), "--out", str(self.root / "out"))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue((self.root / "out" / "logs" / "one.log").is_file())
        self.assertTrue((self.root / "out" / "results" / "summary.json").is_file())
        temp = self.root / "tmp"
        temp.mkdir()
        r = subprocess.run([str(CHECKMILL), "parallel", "--checks", str(checks)], capture_output=True, text=True,
                           env=self.env(TMPDIR=str(temp)))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        made = list(temp.iterdir())
        self.assertEqual(len(made), 1)
        self.assertIn(str(made[0]), r.stdout)
        self.assertTrue((made[0] / "results" / "step-one.json").is_file())

    def test_env_and_cwd_come_from_the_file_and_cwd_is_relative_to_it(self):
        (self.root / "work").mkdir()
        (self.root / "ci").mkdir()
        data = {"schema": "checkmill-parallel-v1", "cwd": "../work", "checks": [{
            "name": "where", "env": {"EXAMPLE_MODE": "fast"},
            "command": py("import os; print(os.getcwd(), os.environ['EXAMPLE_MODE'])")}]}
        path = self.root / "ci" / "checks.json"
        path.write_text(json.dumps(data))
        r = self.cli("--checks", str(path), "--out", str(self.root / "out"))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("%s fast" % (self.root / "work"), self.block(r.stdout, "where")[1])

    def test_the_deadline_option_wins_over_the_file(self):
        command = py("import time; time.sleep(600)")
        path = self.checks_file([["hung", command]], deadline_s=600)
        r = self.cli("--checks", str(path), "--out", str(self.root / "out"), "--deadline", "1")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("timed-out", self.block(r.stdout, "hung")[0])

    def test_one_check_can_have_its_own_shorter_limit(self):
        limited = [str(CHECKMILL), "timeout", "1", "1", "--", sys.executable, "-c", "import time; time.sleep(600)"]
        r = self.run_parts([["limited", limited], ["fine", py("print('ok')")]])
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual((self.record("limited")["state"], self.record("limited")["rc"]), ("failed", 124))
        self.assertEqual(self.record("fine")["state"], "passed")

    def test_dry_run_starts_nothing_and_writes_nothing(self):
        marker = self.root / "ran"
        checks = self.checks_file([["touch", py("open(%r, 'w')" % str(marker))]], deadline_s=30)
        r = self.cli("--checks", str(checks), "--out", str(self.root / "out"), "--dry-run")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("DRY-RUN 1 checks side by side, deadline 30 s", r.stdout)
        self.assertIn("touch", r.stdout)
        self.assertFalse(marker.exists())
        self.assertFalse((self.root / "out").exists())

    def test_a_bad_checks_file_starts_nothing_and_exits_2(self):
        ok = {"name": "a", "command": ["true"]}
        bad = {
            "schema": {"schema": "other", "checks": [ok]},
            "no checks": {"schema": "checkmill-parallel-v1", "checks": []},
            "name with a slash": [{"name": "../a", "command": ["true"]}],
            "name twice": [ok, {"name": "A", "command": ["true"]}],
            "command as a string": [{"name": "a", "command": "true"}],
            "env not strings": [{"name": "a", "command": ["true"], "env": {"N": 1}}],
            "deadline": {"schema": "checkmill-parallel-v1", "checks": [ok], "deadline_s": 0},
            "cwd": {"schema": "checkmill-parallel-v1", "checks": [ok], "cwd": "no-such-folder"},
        }
        for label, value in bad.items():
            with self.subTest(label):
                data = value if isinstance(value, dict) else {"schema": "checkmill-parallel-v1", "checks": value}
                path = self.root / "bad.json"
                path.write_text(json.dumps(data))
                r = self.cli("--checks", str(path), "--out", str(self.root / "out"))
                self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
                self.assertIn("checkmill parallel:", r.stderr)
                self.assertFalse((self.root / "out").exists())
        self.assertEqual(self.cli("--checks", str(self.root / "absent.json")).returncode, 2)

    def test_the_example_file_runs_green(self):
        r = self.cli("--checks", str(ROOT / "examples" / "checks.json"), "--out", str(self.root / "out"), cwd=str(self.root))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)


if __name__ == "__main__":
    unittest.main()
