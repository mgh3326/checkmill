"""checkmill timeout, run as a caller runs it, under the bash on PATH and, where it differs, /bin/bash."""
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from support import CHECKMILL, ROOT, assert_gone, wait_for

SCRIPT = ROOT / "libexec" / "timeout.sh"


def without_shell_noise(err):
    # bash with job control can warn "child setpgid ...: Operation not permitted" on a loaded macOS host
    empty = err[:0]
    mark = "child setpgid" if isinstance(err, str) else b"child setpgid"
    return empty.join(line for line in err.splitlines(True) if mark not in line)


def default_sigint():
    # A shell cannot trap a signal that was ignored when it started, as SIGINT is for a background job.
    signal.signal(signal.SIGINT, signal.SIG_DFL)


class Timeout(unittest.TestCase):
    shell = None  # None: through bin/checkmill

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.root = Path(self.dir.name)
        self.addCleanup(self.dir.cleanup)
        self.tmp = self.root / "tmp"
        self.tmp.mkdir()
        self.pids = self.root / "pids"

    def argv(self, *args):
        head = [str(CHECKMILL), "timeout"] if self.shell is None else [self.shell, str(SCRIPT)]
        return head + [str(a) for a in args]

    def env(self):
        return dict(os.environ, TMPDIR=str(self.tmp))

    def run_limited(self, *args):
        return subprocess.run(self.argv(*args), capture_output=True, text=True, timeout=60, env=self.env(),
                              preexec_fn=default_sigint)

    def tree(self, extra=""):
        """A command with a child of its own that never ends; both pids go to self.pids."""
        script = extra + 'sleep 600 & printf "%s %s" "$$" "$!" > "$0"; wait'
        return ["bash", "-c", script, str(self.pids)]

    def test_the_commands_own_status_comes_back(self):
        for status in (0, 1, 7):
            r = self.run_limited(30, 1, "--", "bash", "-c", "echo out; echo err >&2; exit %d" % status)
            self.assertEqual((r.returncode, r.stdout, without_shell_noise(r.stderr)), (status, "out\n", "err\n"))

    def test_a_finished_command_leaves_no_watchdog_holding_the_output(self):
        start = time.time()
        r = self.run_limited(600, 600, "--", "true")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertLess(time.time() - start, 20)  # the pipes close only when the watchdog's sleep is gone too
        self.assertEqual(list(self.tmp.iterdir()), [])

    def test_commands_that_end_at_once_never_leave_the_watchdog_behind(self):
        # The watchdog is stopped while it is still starting; its sleep must not survive holding the output.
        # (A single group kill left it behind now and then on Linux and in most runs on a loaded macOS host.)
        # A short limit, so that in a failing run what survived ends by itself.
        for attempt in range(40):
            process = subprocess.Popen(self.argv(30, 30, "--", "true"), stdout=subprocess.PIPE,
                                       stderr=subprocess.PIPE, env=self.env())
            try:
                out, err = process.communicate(timeout=20)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate(timeout=60)
                self.fail("run %d: the output stayed open after the command ended" % attempt)
            self.assertEqual((process.returncode, out, without_shell_noise(err)), (0, b"", b""))

    def test_past_the_limit_the_whole_group_ends_with_124(self):
        r = self.run_limited(2, 5, "--", *self.tree())
        self.assertEqual(r.returncode, 124, r.stderr)
        assert_gone(self, self.pids)
        self.assertEqual(list(self.tmp.iterdir()), [])

    def test_a_command_that_ignores_term_is_killed_after_the_grace(self):
        start = time.time()
        r = self.run_limited(2, 2, "--", *self.tree("trap '' TERM; "))
        self.assertEqual(r.returncode, 124, r.stderr)
        self.assertGreaterEqual(time.time() - start, 3)
        assert_gone(self, self.pids)

    def test_zero_seconds_means_no_limit(self):
        r = self.run_limited(0, 1, "--", "bash", "-c", "sleep 1; exit 5")
        self.assertEqual(r.returncode, 5, r.stderr)

    def signalled(self, sig, command, kill_after):
        process = subprocess.Popen(self.argv(600, kill_after, "--", *command), stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, env=self.env(), preexec_fn=default_sigint)
        wait_for(self.pids)
        process.send_signal(sig)
        process.communicate(timeout=60)
        return process.returncode

    def test_int_and_term_reach_the_command_and_its_child(self):
        for sig in (signal.SIGINT, signal.SIGTERM):
            with self.subTest(sig=sig.name):
                if self.pids.exists():
                    self.pids.unlink()
                # the child of a background job ignores SIGINT, so this command ends its own child
                script = ('trap "kill $child; exit 0" INT TERM; sleep 600 & child=$!; '
                          'trap "kill $!; exit 0" INT TERM; printf "%s %s" "$$" "$!" > "$0"; wait')
                self.assertEqual(self.signalled(sig, ["bash", "-c", script, str(self.pids)], 5), 128 + sig)
                assert_gone(self, self.pids)

    def test_a_command_that_ignores_the_forwarded_signal_is_killed_after_the_grace(self):
        self.assertEqual(self.signalled(signal.SIGTERM, self.tree("trap '' TERM; "), 2), 143)
        assert_gone(self, self.pids)

    def test_usage_errors_exit_64_and_start_nothing(self):
        marker = self.root / "ran"
        for args in ((), (1, 1, "--"), ("x", 1, "--", "true"), (1, -1, "--", "true"),
                     (1, 1, "touch", marker), (1, 1, "++", "touch", marker)):
            with self.subTest(args=args):
                r = self.run_limited(*args)
                self.assertEqual(r.returncode, 64, r.stdout + r.stderr)
        self.assertFalse(marker.exists())

    def test_dry_run_and_help_start_nothing(self):
        marker = self.root / "ran"
        r = self.run_limited("--dry-run", 30, 5, "--", "touch", marker)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("DRY-RUN SIGTERM after 30s, SIGKILL 5s later: touch ", r.stdout)
        r = self.run_limited("--dry-run", 0, 5, "--", "touch", marker)
        self.assertIn("DRY-RUN no time limit: touch ", r.stdout)
        self.assertFalse(marker.exists())
        r = self.run_limited("--help")
        self.assertEqual(r.returncode, 0)
        self.assertIn("usage: checkmill timeout", r.stdout)

    def test_options_after_the_separator_belong_to_the_command(self):
        r = self.run_limited(30, 1, "--", "bash", "-c", 'printf "%s " "$@"', "x", "--dry-run", "--help", "a b")
        self.assertEqual((r.returncode, r.stdout), (0, "--dry-run --help a b "))


@unittest.skipUnless(os.path.exists("/bin/bash") and os.path.realpath("/bin/bash") != os.path.realpath(shutil.which("bash")),
                     "/bin/bash is the bash on PATH")
class TimeoutSystemBash(Timeout):
    shell = "/bin/bash"  # bash 3.2 on macOS


if __name__ == "__main__":
    unittest.main()
