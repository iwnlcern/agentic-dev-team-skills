"""Hand-root population and path spelling obey the same root boundary."""
import contextlib
import datetime
import hashlib
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from relay_engine import rules
from relay_engine.tests.test_draft_shape import draft
from relay_engine.tests.test_rules_index import INDEX_TEXT


@contextlib.contextmanager
def cwd(path):
    before = Path.cwd()
    os.chdir(path)
    try:
        yield
    finally:
        os.chdir(before)


def verdict(result):
    return result.errors, result.warnings


class TestRootLintCorrections(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.sprint = Path(self.temp.name) / 'sprint-é'
        self.root = self.sprint / '.relays/r'
        self.root.mkdir(parents=True)
        (self.root / 'lane').mkdir()
        (self.sprint / 'plans').mkdir()
        (self.sprint / 'designs').mkdir()
        self.path = self.root / 'SITREP-pair-planner-20261026-010000.md'
        self.path.write_text(draft())
        self.hidden = self.root / '.engine/drafts/p.planner/SITREP-pair-planner-20261026-010001.md'

    def consumer(self):
        text = draft('IMPL', extra='PARENT_DISPATCH_ID: shape\nACTIONS_GIT_REF: implemented abcdef1\n')
        text = text.replace('\nDISPATCH_ID: shape\n', '\nDISPATCH_ID: report\n')
        text = text.replace('ROLE: Pair Planner', 'ROLE: Pair Implementer')
        text = text.replace('AUTHORITY: report-only', 'AUTHORITY: implementation')
        text = text.replace('FROM: p.planner', 'FROM: p.implementer').replace('TO: p.implementer', 'TO: p.planner')
        (self.root / 'IMPL-pair-implementer-20261026-020000.md').write_text(text)

    def hidden_copy(self):
        self.hidden.parent.mkdir(parents=True)
        self.hidden.write_bytes(self.path.read_bytes())

    def test_hand_root_walk_skips_engine_drafts(self):
        # A-4b deleted the parent-holder count ("held by 2 relays"); a hidden draft
        # that would make a row-truth flip shows the walk skips .engine/drafts/.
        rows = 'ROW_TRUTH_CHECK: yes\nSCOPE_DIFF:\n- tools/x.py -> {}\n'
        self.path.write_text(draft(extra=rows.format('out')))
        self.hidden.parent.mkdir(parents=True)
        self.hidden.write_text(draft(extra=rows.format('in')))
        for module in (rules,):
            result = module.lint_relay_root(self.root)
            self.assertFalse(any('SCOPE_DIFF flips' in e for e in result.errors))
            self.assertFalse(any('.engine/drafts/' in e for e in result.errors + result.warnings))

    def test_a_second_filed_holder_still_conflicts(self):
        # A-4b deleted the parent-holder count ("held by 2 relays"); the second filed
        # holder of one DISPATCH_ID is now shown by the surviving row-truth check.
        rows = 'ROW_TRUTH_CHECK: yes\nSCOPE_DIFF:\n- tools/x.py -> {}\n'
        self.path.write_text(draft(extra=rows.format('out')))
        second = self.root / 'SITREP-pair-planner-20261026-010001.md'
        second.write_text(draft(extra=rows.format('in')))
        for module in (rules,):
            self.assertTrue(any(e.startswith(second.name + ': SCOPE_DIFF flips') and self.path.name in e
                                for e in module.lint_relay_root(self.root).errors))

    def test_engine_root_mode_is_unchanged(self):
        self.consumer()
        # Planner reading v297-b2-task5-reading-1: only the engine exposes this mode.
        before = verdict(rules.lint_relay_root(self.root, engine_root=True))
        self.hidden_copy()
        self.assertEqual(verdict(rules.lint_relay_root(self.root, engine_root=True)), before)

    def test_projection_digest_keys_follow_the_canonical_root(self):
        index = self.root / 'INDEX.md'
        index.write_text(INDEX_TEXT)
        digest = hashlib.sha256(index.read_bytes()).hexdigest()
        alias = Path(self.temp.name) / 'alias'
        alias.symlink_to(self.root, target_is_directory=True)
        other = Path(self.temp.name) / 'other'
        other.mkdir()
        canonical = self.root.resolve()
        frozen = datetime.datetime(2026, 8, 16, 12, 0, 0)
        with patch.object(rules, 'clock_now', return_value=frozen):
            expected = verdict(rules.lint_relay_root(
                canonical, projection_digests={canonical / 'INDEX.md': digest}))
            actual = verdict(rules.lint_relay_root(
                alias, projection_digests={alias / 'INDEX.md': digest}))
            self.assertFalse(any('ahead of the' in e for e in expected[0]))
            self.assertEqual(actual, expected)
            for label, key, value in (
                    ('foreign directory', other / 'INDEX.md', digest),
                    ('foreign symlink', other / 'INDEX.md', digest),
                    ('wrong digest', alias / 'INDEX.md', '0' * 64)):
                with self.subTest(control=label):
                    if label == 'foreign symlink':
                        key.symlink_to(index)
                    result = rules.lint_relay_root(alias, projection_digests={key: value})
                    self.assertTrue(any('ahead of the' in e for e in result.errors))

    def spellings(self):
        link = Path(self.temp.name) / 'linked-root'
        link.symlink_to(self.root, target_is_directory=True)
        return ((self.sprint, self.root), (self.sprint, str(self.root) + '/'),
                (self.root, Path('.')), (self.root, './'),
                (self.root.parent, Path('r')), (self.root / 'lane', Path('..')),
                (self.sprint, link))

    def check_spellings(self, missing):
        # A-4b deleted the governing-digest check (a5_resolve_and_compare); the missing
        # artifact is now shown by the surviving lock-path check (Engine 151638, 172312).
        plan = self.sprint / 'plans/PL-check.md'
        raw = b'plan content\n'
        if not missing:
            plan.write_bytes(raw)
        self.path.write_text(draft(extra='PLAN_LOCK_ID: plans/PL-check.md\n'))
        cases = self.spellings()
        for module in (rules,):
            expected = verdict(module.lint_relay_root(self.root))
            self.assertEqual(any('references missing file plans/PL-check.md' in e for e in expected[0]), missing)
            for working_dir, spelling in cases:
                with self.subTest(module=module.__name__, spelling=str(spelling)):
                    with cwd(working_dir):
                        actual = verdict(module.lint_relay_root(spelling))
                    self.assertEqual(actual, expected)

    def test_root_spellings_agree(self):
        self.check_spellings(missing=False)

    def test_missing_artifact_fails_in_every_spelling(self):
        self.check_spellings(missing=True)

    def test_relative_lock_target_may_exist_only_in_cwd(self):
        working = Path(self.temp.name) / 'analysis-cwd'
        target = working / 'notes/neutral.md'
        target.parent.mkdir(parents=True)
        relative = 'notes/neutral.md'
        self.assertFalse((self.root / relative).exists())
        self.assertFalse((self.root.parent.parent / relative).exists())
        for key in ('PLAN_LOCK_ID', 'DESIGN_LOCK_ID'):
            with self.subTest(key=key):
                self.path.write_text(draft(extra=key + ': ' + relative + '\n'))
                target.write_text('Independent lock target.\n')
                with cwd(working):
                    present = rules.lint_relay_root(self.root)
                    self.assertEqual([e for e in present.errors if 'references missing file' in e], [])
                    target.unlink()
                    absent = rules.lint_relay_root(self.root)
                self.assertEqual([e for e in absent.errors if 'references missing file' in e],
                                 [self.path.name + ': ' + key + ' references missing file ' + relative])
