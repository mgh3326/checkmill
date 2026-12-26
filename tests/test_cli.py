"""The `checkmill` dispatcher."""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from support import CHECKMILL, ROOT

VERSION = (ROOT / "VERSION").read_text().strip()


def run(argv):
    return subprocess.run([str(a) for a in argv], capture_output=True, text=True, timeout=60,
                          env=dict(os.environ, CHECKMILL_PYTHON=sys.executable))


class Dispatcher(unittest.TestCase):
    def test_version_and_help(self):
        r = run([CHECKMILL, "--version"])
        self.assertEqual((r.returncode, r.stdout), (0, "checkmill %s\n" % VERSION))
        r = run([CHECKMILL, "--help"])
        self.assertEqual(r.returncode, 0)
        for tool in ("parallel", "timeout"):
            self.assertIn(tool, r.stdout)
            one = run([CHECKMILL, tool, "--help"])
            self.assertEqual(one.returncode, 0, one.stderr)
            self.assertIn("checkmill " + tool, one.stdout)
            self.assertIn("--dry-run", one.stdout)

    def test_no_tool_and_an_unknown_tool_exit_2(self):
        for argv in ([CHECKMILL], [CHECKMILL, "nothing"]):
            r = run(argv)
            self.assertEqual(r.returncode, 2)
            self.assertIn("usage: checkmill", r.stderr)

    def test_works_through_a_chain_of_symlinks(self):
        with tempfile.TemporaryDirectory() as folder:
            first = Path(folder, "first")
            first.symlink_to(CHECKMILL)
            Path(folder, "bin").mkdir()
            second = Path(folder, "bin", "checkmill")
            second.symlink_to(Path("..", "first"))  # a relative link
            r = run([second, "--version"])
            self.assertEqual((r.returncode, r.stdout), (0, "checkmill %s\n" % VERSION), r.stderr)

    def test_the_changelog_names_the_version(self):
        self.assertIn("## " + VERSION, (ROOT / "CHANGELOG.md").read_text())


if __name__ == "__main__":
    unittest.main()
