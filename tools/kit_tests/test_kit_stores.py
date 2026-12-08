"""Pin the operator's store instructions to the alpha boundary."""

import ast
from pathlib import Path
import re
import unittest


ROOT = Path(__file__).resolve().parents[2]
NEVER_BY_HAND = (
    "Never put a store file or a project's approval folder back by hand, whether the engine is running or stopped; "
    "to go back to an earlier copy, stop the engine and restore through the restore steps, "
    "which report what the restore removed."
)
ALPHA_LIMIT = 'In this alpha the restore steps are not available; they come with the full release.'
NO_OFFER = 'No completed restore offers to put back the 2.9.7 folders for job {job}.'
COMPUTED_DETAILS = (
    'If a folder changed, the refusal names its path and the reason it could not be put back.',
    'If a source cannot be set aside safely, the refusal names its path and the reason.',
)
ROOT_REASON = 'The original folder could not be verified.'
SOURCE_REASONS = (
    'It is not an ordinary file.',
    'It is owned by another user.',
    'A destination name is already taken.',
    'It is on a different file system.',
    'Permission to read or verify the file was denied.',
    'It could not be verified.',
)
CANCEL_RETRY = (
    'Run adt store migrate cancel {job} again; if it stops again the same way, '
    'the store restore comes with the full release.'
)
UNMARK_PREFIX = "`adt store unmark JOB` refuses in the alpha with"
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
        with self.subTest(pin='alpha restore limit'):
            self.assertTrue(body.startswith(NEVER_BY_HAND + '\n' + ALPHA_LIMIT),
                            'The alpha restore limit must follow the shipped instruction')
        with self.subTest(pin='unmark no offer'):
            unmark = [line for line in body.splitlines() if line.startswith(UNMARK_PREFIX)]
            self.assertEqual(unmark, [f'{UNMARK_PREFIX} “{NO_OFFER}”'],
                             'The reachable unmark no-offer refusal must be on the unmark line')
            self.assertNotIn('Putting back legacy folders needs operator confirmation.', body)
        with self.subTest(pin='cancel refusals'):
            source = (ROOT / 'tools/relay_engine/strings.py').read_text(encoding='utf-8')
            catalogue = {}
            for node in ast.walk(ast.parse(source)):
                if not isinstance(node, ast.Dict):
                    continue
                for key, value in zip(node.keys, node.values):
                    if isinstance(key, ast.Constant) and isinstance(key.value, str):
                        name = key.value
                        if name.startswith('store-cancel-') or name in {
                            'store-engine-running', 'store-migration-stop-restore-alpha',
                            'store-migration-stop-cancel-retry-alpha',
                        }:
                            catalogue[name] = ast.literal_eval(value)
            self.assertEqual(len(catalogue), 26)
            for key, literal in catalogue.items():
                if key not in {'store-cancel-done', 'store-cancel-root-drift', 'store-cancel-unsafe-source'}:
                    self.assertIn(literal, body, key)
            for description in COMPUTED_DETAILS:
                self.assertIn(description, body)
            retry_section, computed = body.split(COMPUTED_DETAILS[0], 1)
            self.assertEqual(catalogue['store-migration-stop-cancel-retry-alpha'], CANCEL_RETRY)
            self.assertIn(f'\n- {CANCEL_RETRY}\n', retry_section,
                          'The partway cancel retry belongs in the retry list')
            _, source = computed.split(COMPUTED_DETAILS[1], 1)
            self.assertIn(f'\nThe reason can be “{ROOT_REASON}”\n', computed[:computed.index(COMPUTED_DETAILS[1])])
            for reason in SOURCE_REASONS:
                self.assertIn(f'\n- {reason}\n', source)
            for reason in (ROOT_REASON, *SOURCE_REASONS):
                self.assertNotIn(reason, retry_section)
            self.assertIn('Nothing was changed in either case.', source)
        self.assertIn('Restoring a whole store from a backup comes with the full release', body)
        self.assertRegex(body, r'`adt store unmark(?: JOB)?` refuses in the alpha')
        self.assertNotRegex(body, r'(?i)\b(?:engine census|course[- ]B)\b')
        self.assertNotRegex(body, r'(?im)\b(?:see|open|on|check|visit) the (?:operator )?page\b')
        self.assertNotRegex(body, r'(?im)\badt store (?:backup|restore|confirm-report)\b')
        self.assertNotRegex(body[len(NEVER_BY_HAND):], r'(?im)^\s*(?:\d+\.\s+|-\s+)?(?:restore|replace|copy|unpack)\b[^\n]*\b(?:backup|store file|approval folder)\b')
