"""Check the shared quarantine list used to classify batch failures."""

from datetime import date
from pathlib import Path
import re
import unittest

TESTING = Path(__file__).resolve().parents[1] / "TESTING.md"
HEADER = "| Unittest ID | Failure signature | Date added | Owner item |"
SEPARATOR = "| --- | --- | --- | --- |"


class TestQuarantine(unittest.TestCase):
    def test_quarantine_entries_are_bounded_and_complete(self):
        text = TESTING.read_text(encoding="utf-8")
        headings = list(re.finditer(r"^## Quarantine[ \t]*$", text, re.MULTILINE))
        self.assertEqual(len(headings), 1, "expected exactly one Quarantine section")
        section = re.split(r"^## ", text[headings[0].end():], maxsplit=1, flags=re.MULTILINE)[0]
        rows = [line.strip() for line in section.splitlines() if line.lstrip().startswith("|")]
        self.assertEqual(rows[:2], [HEADER, SEPARATOR], "expected the quarantine table")
        entries = rows[2:]
        self.assertLessEqual(len(entries), 5, f"quarantine has {len(entries)} entries, maximum is 5")
        for row in entries:
            with self.subTest(row=row):
                self.assertTrue(row.endswith("|"), "quarantine row must end with a pipe")
                cells = [cell.strip().strip("`").strip() for cell in row[1:-1].split("|")]
                self.assertEqual(len(cells), 4, "quarantine row must have four fields")
                unittest_id, signature, added, owner = cells
                self.assertRegex(unittest_id, r"^(?:[A-Za-z_]\w*\.)+[A-Za-z_]\w*$", "missing or invalid unittest ID")
                self.assertTrue(signature, "missing failure signature")
                self.assertRegex(added, r"^\d{4}-\d{2}-\d{2}$", "missing or invalid date added")
                try:
                    date.fromisoformat(added)
                except ValueError:
                    self.fail(f"invalid date added: {added}")
                self.assertTrue(owner, "missing owner item")
