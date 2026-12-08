"""Pin the operator's store instructions to the alpha boundary."""

from pathlib import Path
import re
import unittest


ROOT = Path(__file__).resolve().parents[2]
NEVER_BY_HAND = (
    "Never put a store file or a project's approval folder back by hand, whether the engine is running or stopped; "
    "to go back to an earlier copy, stop the engine and restore through the restore steps, "
    "which report what the restore removed."
)
COMMANDS = (
    'adt store migrate start PROJECT ROOT',
    'adt store migrate continue JOB',
    'adt store migrate undo JOB',
    'adt store migrate cancel JOB',
)


class TestStoresAndRestores(unittest.TestCase):
    def test_stores_and_restores_section(self):
        readme = (ROOT / 'README.md').read_text(encoding='utf-8')
        section = re.search(r'^## Stores and restores\n(.*?)(?=^## |\Z)', readme, re.M | re.S)
        self.assertIsNotNone(section, 'operator stores section is absent')
        body = section.group(1).strip()
        self.assertTrue(body.startswith(NEVER_BY_HAND + '\n'))
        last = len(NEVER_BY_HAND)
        for command in COMMANDS:
            with self.subTest(command=command):
                position = body.find(f'`{command}', last)
                self.assertGreaterEqual(position, last)
                last = position + len(command)
        self.assertNotRegex(body, r'(?is)\brebuild\b.{0,100}\bmirrors?\b|\bmirror[- ]recovery\b')
        for refusal in (
            'The project name {project} is already reserved.',
            'Migration {job} already holds this project.',
            'The reservation for project {project} changed before migration could start.',
            'Migration {job} has already started moving the project and cannot be rebuilt.',
            'The saved legacy folder for migration {job} could not be verified.',
            'The Store changed for migration {job}.',
            'Undo requires a completed cutover, not {phase}.',
        ):
            with self.subTest(refusal=refusal):
                self.assertIn(refusal, body)
        self.assertIn('Putting back legacy folders needs operator confirmation.', body)
        self.assertIn('Restoring a whole store from a backup comes with the full release', body)
        self.assertRegex(body, r'`adt store unmark(?: JOB)?` refuses in the alpha')
        self.assertNotRegex(body, r'(?i)\b(?:engine census|course[- ]B)\b')
        self.assertNotRegex(body, r'(?im)\b(?:see|open|on|check|visit) the (?:operator )?page\b')
        self.assertNotRegex(body, r'(?im)\badt store (?:backup|restore|confirm-report)\b')
        self.assertNotRegex(body[len(NEVER_BY_HAND):], r'(?im)^\s*(?:\d+\.\s+|-\s+)?(?:restore|replace|copy|unpack)\b[^\n]*\b(?:backup|store file|approval folder)\b')
