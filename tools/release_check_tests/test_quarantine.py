"""Check the shared quarantine list used to classify batch failures."""

from datetime import date
from pathlib import Path
import re
import unittest

TESTING = Path(__file__).resolve().parents[1] / "TESTING.md"
HEADER = "| Unittest ID | Failure signature | Date added | Owner item |"
SEPARATOR = "| --- | --- | --- | --- |"

OWNER_PATH = re.compile(
    r"(?:plans/(?:[\w-]+/)*[\w-][\w.-]*"
    r"|(?:[a-z0-9][a-z0-9_.-]*/)+[A-Z][A-Z-]*-[a-z][a-z0-9-]*-\d{8}-\d{6})\.md",
    re.ASCII,
)


def validate_quarantine(text):
    """Raise AssertionError when the quarantine section violates its contract."""
    headings = list(re.finditer(r"^## Quarantine[ \t]*$", text, re.MULTILINE))
    if len(headings) != 1:
        raise AssertionError("expected exactly one Quarantine section")
    section = re.split(r"^## ", text[headings[0].end():], maxsplit=1, flags=re.MULTILINE)[0]
    rows = [line.strip() for line in section.splitlines() if line.lstrip().startswith("|")]
    if rows[:2] != [HEADER, SEPARATOR]:
        raise AssertionError("expected the quarantine table")
    entries = rows[2:]
    if len(entries) > 5:
        raise AssertionError(f"quarantine has {len(entries)} entries, maximum is 5")
    for row in entries:
        if not row.endswith("|"):
            raise AssertionError(f"quarantine row must end with a pipe: {row}")
        cells = [cell.strip().strip("`").strip() for cell in row[1:-1].split("|")]
        if len(cells) != 4:
            raise AssertionError(f"quarantine row must have four fields: {row}")
        unittest_id, signature, added, owner = cells
        if not re.fullmatch(r"(?:[A-Za-z_]\w*\.)+[A-Za-z_]\w*", unittest_id):
            raise AssertionError(f"missing or invalid unittest ID: {unittest_id!r}")
        if not signature:
            raise AssertionError(f"{unittest_id}: missing failure signature")
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", added):
            raise AssertionError(f"{unittest_id}: missing or invalid date added")
        try:
            date.fromisoformat(added)
        except ValueError as exc:
            raise AssertionError(f"{unittest_id}: invalid date added: {added}") from exc
        if not owner:
            raise AssertionError(f"{unittest_id}: missing owner item")
        if not any(OWNER_PATH.fullmatch(token) for token in re.split(r"[\s`]+", owner)):
            raise AssertionError(f"{unittest_id}: expected a relay or plan path in owner item")


class TestQuarantine(unittest.TestCase):
    def quarantine(self, *owners):
        rows = [
            f"| relay_engine.tests.test_x.Example.test_case_{i} | AssertionError: mismatch | 2026-12-07 | {owner} |"
            for i, owner in enumerate(owners)
        ]
        return "\n".join(["## Quarantine", HEADER, SEPARATOR, *rows])

    def test_quarantine_entries_are_bounded_and_complete(self):
        validate_quarantine(TESTING.read_text(encoding="utf-8"))

    def test_quarantine_rejects_six_entries(self):
        owner = "v3-platform/SITREP-pair-planner-20261207-045512.md"
        with self.assertRaisesRegex(AssertionError, "maximum is 5"):
            validate_quarantine(self.quarantine(*([owner] * 6)))

    def test_quarantine_rejects_missing_owner(self):
        with self.assertRaisesRegex(AssertionError, "missing owner item"):
            validate_quarantine(self.quarantine(""))

    def test_quarantine_rejects_owner_without_relay_or_plan_path(self):
        for owner in ("Platform step 5", "notes/owner.md", "plans/../owner.md"):
            with self.subTest(owner=owner):
                with self.assertRaisesRegex(AssertionError, "expected a relay or plan path"):
                    validate_quarantine(self.quarantine(owner))

    def test_quarantine_accepts_relay_and_plan_paths(self):
        validate_quarantine(self.quarantine(
            "Platform step 5, named in `v3-platform/SITREP-pair-planner-20261207-045512.md`",
            "plans/PL-v3-tests-cadence-quarantine-20261207-task-note.md",
        ))
