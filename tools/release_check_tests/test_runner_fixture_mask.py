"""Run the tracked-mode fixtures under a restrictive inherited umask."""

from pathlib import Path
import subprocess
import sys
import unittest


REPO = Path(__file__).resolve().parents[2]


class RunnerFixtureMask(unittest.TestCase):
    def test_release_check_tests_pass_under_umask_077(self):
        # Only test_ordinary_batch has fixtures that exercise the Git mode guard.
        # Selecting that file also excludes this test from the child discovery.
        child = subprocess.run(
            [sys.executable, "-B", "-m", "unittest", "discover",
             "-s", "tools/release_check_tests", "-p", "test_ordinary_batch.py", "-v"],
            cwd=REPO, umask=0o077, capture_output=True, text=True, timeout=300,
        )
        report = child.stdout + child.stderr
        self.assertNotIn(self.id().rsplit(".", 1)[-1], report, report)
        self.assertIn("test_fold2_tracked_tools_namespace_is_importable", report, report)
        self.assertEqual(child.returncode, 0, report)
        self.assertRegex(report, r"(?m)^OK$")
