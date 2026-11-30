"""Engine-owned relay reference delivery and remedy cross-references."""

import re
import subprocess
import sys
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
CANONICAL = ROOT / "shared" / "reference.md"
PLUGINS = ROOT / "plugins"

# These uppercase words in remedy prose are not relay grammar or error codes.
PROSE_TERMS = {"GIT_", "INDEX", "JSON", "KEY", "LF", "PR", "SQL", "URL", "UTF-8", "UUID"}


class TestReference(unittest.TestCase):
    def assert_reference_bytes(self, expected, actual, path):
        self.assertTrue(expected == actual, f"{path} differs from relay reference")

    def assert_remedy_references(self, text):
        _, fields, values, codes = re.split(r"^Fields\n|^Values\n|^Codes\n", text, flags=re.M)
        entries = set(re.findall(r"^([A-Z_]+):", fields, re.M))
        entries.update(re.findall(r"^([A-Z][A-Z0-9-]+)(?:, variant | \[)", codes, re.M))
        for row in values.splitlines():
            if row:
                entries.update(row.split(": ", 1)[1].split(", "))

        references = set()
        remedies = re.findall(r"^  remedy: (.+)$", codes, re.M)
        for remedy in remedies:
            references.update(set(re.findall(r"\b[A-Z][A-Z0-9_-]+\b", remedy)) - PROSE_TERMS)
            references.update(re.findall(r"\bwith NEEDS:? ([a-z-]+)\b", remedy))
            references.update(re.findall(r"\b(?:fix-[a-z-]+|withdrawn)\b", remedy))
        self.assertTrue(references, "no named references found in remedies")
        missing = sorted(references - entries)
        self.assertFalse(missing, f"remedy names a missing reference entry: {missing}")

    def test_reference_matches_engine(self):
        fresh = subprocess.check_output([sys.executable, str(ROOT / "tools" / "relay"), "reference"], cwd=ROOT)
        self.assertTrue(CANONICAL.is_file(), f"{CANONICAL} is missing")
        canonical = CANONICAL.read_bytes()
        self.assert_reference_bytes(fresh, canonical, CANONICAL)

        # The existing protocol distribution independently identifies role installations.
        expected = {path.with_name("reference.md") for path in PLUGINS.glob("*/skills/*/protocol.md")}
        self.assertTrue(expected, "no role installations found")
        self.assertEqual(set(PLUGINS.glob("*/skills/*/reference.md")), expected)
        for path in sorted(expected):
            with self.subTest(path=path.relative_to(ROOT)):
                self.assert_reference_bytes(fresh, path.read_bytes(), path)

        changed = bytes([canonical[0] ^ 1]) + canonical[1:]
        with self.assertRaisesRegex(AssertionError, "differs from relay reference"):
            self.assert_reference_bytes(fresh, changed, CANONICAL)

    def test_remedies_name_reference(self):
        self.assertTrue(CANONICAL.is_file(), f"{CANONICAL} is missing")
        reference = CANONICAL.read_text(encoding="utf-8")
        self.assert_remedy_references(reference)
        changed, count = re.subn(r"^CC: [^\n]*\n", "", reference, flags=re.M)
        self.assertEqual(count, 1)
        with self.assertRaisesRegex(AssertionError, "remedy names a missing reference entry:.*'CC'"):
            self.assert_remedy_references(changed)


if __name__ == "__main__":
    unittest.main()
