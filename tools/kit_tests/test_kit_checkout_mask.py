"""Check that mode-drift hints distinguish mask loss from other differences."""

from __future__ import annotations

import contextlib
import importlib.util
import io
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch


TOOLS = Path(__file__).resolve().parents[1]
HINT = (
    " (group and other permission bits are missing. "
    "A checkout or copy under a restrictive mask such as 077 is a likely cause. "
    "Check out again under mask 022.)"
)


def load_tool(name):
    spec = importlib.util.spec_from_file_location(name, TOOLS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    with patch.object(sys, "path", [str(TOOLS), *sys.path]):
        spec.loader.exec_module(module)
    return module


CHECKER = load_tool("check-generate-plugins")
GENERATOR = load_tool("generate-plugins")


class TestCheckoutMask(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def write_file(self, path, mode, content=b"same"):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        path.chmod(mode)
        return path

    def refusal(self, expected, actual):
        path = self.write_file(self.root / "example", actual)
        with self.assertRaises(AssertionError) as caught:
            CHECKER.require_regular_mode(path, expected, "fixture")
        prefix = f"fixture mode differs: {path}: expected {expected:o}, got {actual:o}"
        return str(caught.exception), prefix

    def drift(self, actual_mode, content=b"same"):
        expected = self.root / "expected"
        actual = self.root / "actual"
        self.write_file(expected / "example", 0o644)
        self.write_file(actual / "example", actual_mode, content)
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            self.assertEqual(GENERATOR.check_tree(expected, actual), 1)
        return stderr.getvalue()

    def test_mode_refusal_names_restrictive_mask(self):
        for expected, actual in ((0o644, 0o600), (0o755, 0o700)):
            with self.subTest(expected=oct(expected), actual=oct(actual)):
                result, prefix = self.refusal(expected, actual)
                self.assertEqual(result, prefix + HINT)

    def test_mode_refusal_outside_pattern_is_unchanged(self):
        for expected, actual in ((0o644, 0o755), (0o755, 0o644), (0o644, 0o400)):
            with self.subTest(expected=oct(expected), actual=oct(actual)):
                result, prefix = self.refusal(expected, actual)
                self.assertEqual(result, prefix)

        directory = self.root / "directory"
        directory.mkdir()
        with self.assertRaises(AssertionError) as caught:
            CHECKER.require_regular_mode(directory, 0o644, "fixture")
        self.assertEqual(str(caught.exception), f"fixture is non-regular: {directory}")

    def test_mode_refusal_accepts_expected_mode(self):
        path = self.write_file(self.root / "example", 0o644)
        CHECKER.require_regular_mode(path, 0o644, "fixture")

    def test_drift_line_names_restrictive_mask(self):
        self.assertEqual(self.drift(0o600), f"plugin generation drift:\ndifferent: example{HINT}\n")

    def test_drift_line_outside_pattern_is_unchanged(self):
        for mode, content in ((0o755, b"same"), (0o600, b"different")):
            with self.subTest(mode=oct(mode), content=content):
                self.assertEqual(self.drift(mode, content), "plugin generation drift:\ndifferent: example\n")
