"""Read the artifacts used by v3 acts from the held artifact directories."""

from pathlib import Path
import tempfile
import unittest

from relay_engine import authority


class TestArtifactRead(unittest.TestCase):
    def test_read_root_and_sprint_copy_require_equal_bytes(self):
        with tempfile.TemporaryDirectory() as directory:
            sprint = Path(directory)
            root = sprint / ".relays" / "run"
            locator = "plans/PL-example.md"
            local = root / locator
            shared = sprint / locator
            for path in (local, shared):
                path.parent.mkdir(parents=True)
                path.write_bytes(b"approved artifact\n")
            self.assertEqual(authority.read_artifact(root, locator), b"approved artifact\n")
            local.write_bytes(b"edited local artifact\n")
            with self.assertRaisesRegex(OSError, "artifact locations disagree"):
                authority.read_artifact(root, locator)
            local.unlink()
            self.assertEqual(authority.read_artifact(root, locator), b"approved artifact\n")

    def test_read_edited_single_copy_returns_new_bytes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / ".relays" / "run"
            locator = "plans/PL-example.md"
            local = root / locator
            local.parent.mkdir(parents=True)
            local.write_bytes(b"approved artifact\n")
            self.assertEqual(authority.read_artifact(root, locator), b"approved artifact\n")
            local.write_bytes(b"edited artifact\n")
            self.assertEqual(authority.read_artifact(root, locator), b"edited artifact\n")

    def test_read_no_copy_raises_file_not_found(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / ".relays" / "run"
            root.mkdir(parents=True)
            with self.assertRaises(FileNotFoundError):
                authority.read_artifact(root, "plans/PL-example.md")
