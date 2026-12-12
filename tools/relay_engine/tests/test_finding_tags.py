"""Structural findings retain identity independently of their display text."""
from relay_engine.tests.test_judgment_store import base_module
import ast
from collections import Counter
import inspect
import io
import json
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import patch

from relay_engine import rules
from relay_engine.tests.deleted_rule_messages import PATTERNS, deleted_site, surviving
from relay_engine.tests.test_draft_shape import draft
from relay_engine.tests.test_draft_shape_lint import expected_shape_sweep

REPO = Path(__file__).resolve().parents[3]
BASELINE = REPO / 'tools/relay-engine-fixtures/judging/base-order-cbc8f07.json'
BASE = 'cbc8f071cd593af4c48994ec30b0775b3c919ad6'
# The linter's fixture tree, copied for these tests (DD-v3-tests § 3.4, plan Task 13):
# its files at HEAD 2b4f83e less README.md and lockpath/LP2-new-form, which name it.
POPULATION = 'tools/relay-engine-fixtures/lint-population'


def extract_fixture_archive(stream, destination):
    if hasattr(tarfile, "data_filter"):
        stream.extractall(destination, filter="data")
        return
    # This is a pinned Git archive of fixtures, with only directories and regular files.
    root = Path(destination).resolve()
    members = stream.getmembers()
    for member in members:
        path = Path(member.name)
        if (not (member.isdir() or member.isfile()) or path.is_absolute()
                or ".." in path.parts or not (root / path).resolve().is_relative_to(root)):
            raise ValueError(f"unexpected fixture archive member: {member.name!r}")
    for member in members:
        member.mode &= ~0o7022
    stream.extractall(root, members=members)


def snapshot(destination):
    """The order population: base fixtures from Git plus the working-tree copy,
    including any untracked inputs there."""
    archive = subprocess.check_output(['git', 'archive', BASE, 'tools/relay-engine-fixtures'], cwd=REPO)
    with tarfile.open(fileobj=io.BytesIO(archive)) as stream:
        extract_fixture_archive(stream, destination)
    shutil.copytree(REPO / POPULATION, Path(destination) / POPULATION)


def root_list(root):
    paths = [POPULATION]
    for parent in ('tools/relay-engine-fixtures/corpora', 'tools/relay-engine-fixtures/record-root'):
        paths.extend(str(p.relative_to(root)) for p in sorted((root / parent).iterdir()) if p.is_dir())
    return paths


def collect(module, root, paths):
    results = {}
    for name in paths:
        result = module.lint_relay_root(root / name)
        results[name] = {key: [msg.replace(str(root), '<fixture-root>') for msg in getattr(result, key)]
                         for key in ('errors', 'warnings')}
    return results


def collect_path_ordered_baseline(module, root, paths):
    """Feed the historical linter the stable order required of current rules."""
    rglob = Path.rglob

    def path_ordered(directory, pattern):
        return iter(sorted(rglob(directory, pattern), key=lambda path: path.as_posix()))

    with patch.object(Path, 'rglob', path_ordered):
        return collect(module, root, paths)


FAMILIES = frozenset(('file.lint', 'lineage.row-truth', 'lineage.lock-path'))
# No finding helper survives A-4b, so the scan checks lint_relay_root alone.
HELPERS = set()


def structural_start(source):
    """The line of lint_relay_root's cross-file section: its `phases` list."""
    function = next(node for node in ast.parse(source).body
                    if isinstance(node, ast.FunctionDef) and node.name == 'lint_relay_root')
    return next(node.lineno for node in function.body
                if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name)
                and node.target.id == 'phases')


def base_sweep(root, paths):
    return expected_shape_sweep(collect_path_ordered_baseline(base_module('rules'), root, paths))


def surviving_sweep(sweep):
    return {name: {key: surviving(messages) for key, messages in result.items()}
            for name, result in sweep.items()}


def untagged_sites(source):
    tree = ast.parse(source)
    problems = []
    start = structural_start(source)
    for function in tree.body:
        if not isinstance(function, ast.FunctionDef):
            continue
        if function.name not in HELPERS | {'lint_relay_root'}:
            continue
        for node in ast.walk(function):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                continue
            if function.name == 'lint_relay_root' and node.lineno < start:
                continue
            target = ast.unparse(node.func)
            if target in ('result.error', 'result.warn'):
                keys = {kw.arg for kw in node.keywords}
                if not {'check_id', 'subject'} <= keys:
                    problems.append(node.lineno)
            if target in ('errors.append', 'errors.extend') and node.args:
                if isinstance(node.args[0], (ast.JoinedStr, ast.Constant)):
                    problems.append(node.lineno)
    return problems


class TestFindingTags(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.temp.name)
        snapshot(cls.root)
        cls.baseline = json.loads(BASELINE.read_text())

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def test_family_ids_are_exactly_the_declared_set(self):
        self.assertEqual(getattr(rules, 'FAMILY_IDS', None), FAMILIES)

    def test_every_structural_message_has_a_finding(self):
        self.assertTrue(hasattr(rules.LintResult(), 'findings'))
        original_error, original_warn = rules.LintResult.error, rules.LintResult.warn
        emitted = []
        start = structural_start(inspect.getsource(rules))
        def observer(original, severity):
            def call(result, message, **kwargs):
                frame = inspect.currentframe().f_back
                if frame.f_code.co_name == 'lint_relay_root' and frame.f_lineno >= start:
                    emitted.append((severity, message))
                return original(result, message, **kwargs)
            return call
        original_add_finding = rules.LintResult.add_finding
        def add_finding(result, finding):
            emitted.append((finding.lint_severity, finding.message))
            return original_add_finding(result, finding)
        with patch.object(rules.LintResult, 'error', observer(original_error, 'error')), \
             patch.object(rules.LintResult, 'warn', observer(original_warn, 'warn')), \
             patch.object(rules.LintResult, 'add_finding', add_finding):
            for root in self.baseline['roots']:
                emitted.clear()
                result = rules.lint_relay_root(self.root / root)
                self.assertEqual(Counter(emitted), Counter((f.lint_severity, f.message) for f in result.findings), root)
                for finding in result.findings:
                    self.assertTrue(finding.subject, root)
                    self.assertIn(finding.id, FAMILIES)

    def test_no_structural_site_emits_untagged(self):
        source = inspect.getsource(rules)
        self.assertEqual(untagged_sites(source), [])
        anchor = '    # Lock references that look like paths should exist.\n'
        self.assertEqual(source.count(anchor), 1)
        altered = source.replace(anchor, '    result.error("planted untagged site")\n' + anchor)
        planted = source[:source.index(anchor)].count('\n') + 1
        # Control: a planted untagged site inside lint_relay_root is reported.
        self.assertEqual(untagged_sites(altered), [planted])

    def test_messages_and_order_unchanged(self):
        # Engine 151638 and 152308: the base side less the messages of A-4b's deleted
        # sites; every other base message is at the head, byte-equal and in order.
        actual = collect(rules, self.root, self.baseline['roots'])
        self.assertEqual(actual, surviving_sweep(base_sweep(self.root, self.baseline['roots'])))
        values = next(v['errors'] for v in actual.values() if len(v['errors']) > 1 and v['errors'][0] != v['errors'][1])
        swapped = values.copy()
        swapped[0], swapped[1] = swapped[1], swapped[0]
        self.assertNotEqual(values, swapped)
        self.assertEqual(sorted(values), sorted(swapped))


class TestDeletedRuleMessages(unittest.TestCase):
    """Engine 152308's controls for the shared filter of A-4b's deleted sites."""

    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        root = Path(cls.temp.name)
        snapshot(root)
        paths = json.loads(BASELINE.read_text())['roots']
        cls.base = base_sweep(root, paths)
        cls.head = collect(rules, root, paths)

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def messages(self, sweep):
        return [message for result in sweep.values() for messages in result.values() for message in messages]

    def test_each_pattern_matches_a_base_message(self):
        base = self.messages(self.base)
        for function, line, regex in PATTERNS:
            with self.subTest(site=(function, line)):
                self.assertTrue(any(regex.fullmatch(message) for message in base))

    def test_head_emits_no_deleted_site_message(self):
        self.assertEqual([m for m in self.messages(self.head) if deleted_site(m)], [])

    def test_removed_count_equals_count_absent_at_head(self):
        for name, result in self.base.items():
            for key, messages in result.items():
                with self.subTest(root=name, key=key):
                    removed = len(messages) - len(surviving(messages))
                    absent = sum((Counter(messages) - Counter(self.head[name][key])).values())
                    self.assertEqual(removed, absent)

    def test_dispatch_id_conflict_form_is_kept(self):
        tail = (' carries 2 distinct values across 2 occurrences; an authority-critical field is fail-closed'
                ' unless exactly one distinct value is present (DD-v29-master-authority-20260809 rule 5)')
        self.assertIsNone(deleted_site('a.md: DISPATCH_ID' + tail))
        # The surviving check still emits that form (Authority Planner 175404).
        with tempfile.TemporaryDirectory() as directory:
            relay = Path(directory) / 'SITREP-pair-planner-20261026-010000.md'
            relay.write_text(draft(extra='DISPATCH_ID: other\n'))
            errors = rules.lint_file(relay, freshness=False).errors
        conflict = [e for e in errors if e.startswith('DISPATCH_ID carries 2 distinct values')]
        self.assertEqual(len(conflict), 1)
        self.assertIsNone(deleted_site('a.md: ' + conflict[0]))
        self.assertEqual(surviving(['a.md: DISPATCH_ID' + tail]), ['a.md: DISPATCH_ID' + tail])
        # The other fields' form is the deleted master-seat check's, at its line 977.
        self.assertEqual(deleted_site('a.md: PLAN_SHA256' + tail)[1], 977)
