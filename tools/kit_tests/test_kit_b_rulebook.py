"""B-1 sentence census and judgment-rulebook checks."""

import ast
from collections import Counter
import csv
from datetime import datetime
import io
import json
from pathlib import Path
import re
import runpy
import shlex
import subprocess
import sys
import tempfile
from unittest.mock import patch

from test_kit_stage_a import KitTreeCase, ROOT

BASE = "76777cfc08bcdf271d1daacc3bb8b4f49523ccbb"
CENSUS = ROOT / "tools/kit_tests/data/protocol-census-76777cf.tsv"
CHILD_START_S = 30


def split_sentences(text: str) -> list[tuple[int, str]]:
    """Split outside code spans; retain each fenced block as one entry."""
    result = []
    fence = None
    block = []
    for number, raw in enumerate(text.splitlines(), 1):
        mark = re.match(r"^\s*(`{3,}|~{3,})", raw)
        if fence is not None:
            block.append(raw)
            if mark and mark[1][0] == fence[0] and len(mark[1]) >= len(fence):
                result.append((opening, "\n".join(block)))
                fence = None
            continue
        if mark:
            fence, opening, block = mark[1], number, [raw]
            continue
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        start = cursor = 0
        span = None
        while cursor < len(line):
            if line[cursor] == '`':
                end = cursor
                while end < len(line) and line[end] == '`':
                    end += 1
                run = line[cursor:end]
                if span is None:
                    span = run
                elif span == run:
                    span = None
                cursor = end
                continue
            if span is None and line[cursor] in '.?!' and line[cursor + 1:cursor + 2] == ' ':
                result.append((number, line[start:cursor + 1]))
                cursor += 1
                while cursor < len(line) and line[cursor] == ' ':
                    cursor += 1
                start = cursor
            else:
                cursor += 1
        if start < len(line):
            result.append((number, line[start:]))
    if fence is not None:
        result.append((opening, "\n".join(block)))
    return result


def base_text():
    return subprocess.check_output(['git', 'show', f'{BASE}:shared/protocol.md'], cwd=ROOT, text=True)


def read_census():
    assert CENSUS.is_file(), f"missing census {CENSUS}"
    with CENSUS.open(newline='', encoding='utf-8') as stream:
        reader = csv.DictReader(stream, delimiter='\t')
        assert reader.fieldnames == ['line', 'sentence', 'disposition', 'target']
        return list(reader)


def coverage_delta(rows):
    expected = Counter(split_sentences(base_text()))
    actual = Counter((int(row['line']), row['sentence']) for row in rows)
    return expected - actual, actual - expected


class TestRulebook(KitTreeCase):
    def test_census_covers_every_sentence(self):
        self.assertEqual(coverage_delta(read_census()), (Counter(), Counter()))

    def test_census_drop_control_fails(self):
        rows = read_census()
        self.assertGreater(len(rows), 400)
        removed = rows.pop(len(rows) // 2)
        self.assertEqual(coverage_delta(rows), (Counter({(int(removed['line']), removed['sentence']): 1}), Counter()))

    def test_census_fence_rows(self):
        # Literal control: punctuation inside code, two sentences on one line,
        # and a whole fence (including a blank line) cannot silently disappear.
        fixture = '# Heading\nFirst `a. b` stays. Next? Done!\n```text\nx. y\n\n```\n'
        self.assertEqual(split_sentences(fixture), [(2, 'First `a. b` stays.'), (2, 'Next?'), (2, 'Done!'), (3, '```text\nx. y\n\n```')])
        fences = [(n, text) for n, text in split_sentences(base_text()) if re.match(r'^\s*(`{3,}|~{3,})', text)]
        rows = Counter((int(row['line']), row['sentence']) for row in read_census())
        self.assertGreater(len(fences), 10)
        for entry in fences:
            self.assertEqual(rows[entry], 1, entry)

    def test_census_deleted_names_function(self):
        # Structural coverage only: symbol existence does not prove the duty is enforced.
        # The census is frozen at 76777cf. DD-v3-authority section 1.10 retired the
        # functions in `retired` in v3; their "deleted" rows stay as the record of where
        # the duty went in 2.9.x, and those functions must now be absent.
        retired = {'gate_checkpoint_findings', 'orchestrator_review_gate_errors', 'lock_digest_shape_errors',
                   'a5_resolve_and_compare', 'merge_authorized', 'merge_authorization_positive'}
        rows = read_census()
        self.assertTrue(any(row['disposition'] == 'deleted' for row in rows))
        targeted = set()
        parsed = {}
        for row in rows:
            self.assertIn(row['disposition'], {'deleted', 'pointer', 'moved', 'rewritten', 'kept'})
            if row['disposition'] != 'deleted':
                continue
            with self.subTest(line=row['line'], sentence=row['sentence'][:70]):
                if re.fullmatch(r'DD-v3-[a-z-]+ § \d+(?:\.\d+)*', row['target']):
                    continue
                match = re.fullmatch(r'`([A-Za-z_]\w*)` in `(tools/[^`]+\.py)`', row['target'])
                self.assertIsNotNone(match, row['target'])
                path = ROOT / match[2]
                if path not in parsed:
                    parsed[path] = {n.name for n in ast.walk(ast.parse(path.read_text())) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))}
                definitions = parsed[path]
                if match[1] in retired:
                    targeted.add(match[1])
                    self.assertNotIn(match[1], definitions, row['target'])
                else:
                    self.assertIn(match[1], definitions, row['target'])
        self.assertEqual(targeted, retired)

    def test_census_moved_present(self):
        for row in read_census():
            number = int(row['line'])
            if row['disposition'] not in ('moved', 'rewritten', 'kept'):
                continue
            with self.subTest(line=number, disposition=row['disposition']):
                match = re.fullmatch(r'([^:]+):(\d+)(?: (.*))?', row['target'])
                self.assertIsNotNone(match, row['target'])
                text = (ROOT / match[1]).read_text()
                expected = match[3] if row['disposition'] == 'rewritten' else row['sentence']
                if row['disposition'] == 'kept':
                    self.assertIn(expected, text)
                else:
                    lines = text.splitlines()
                    target_line = int(match[2])
                    self.assertTrue(1 <= target_line <= len(lines), row['target'])
                    start = target_line - 1
                    self.assertIn(expected, '\n'.join(lines[start:start + len(expected.splitlines())]),
                                  row['target'])

    def test_rulebook_size(self):
        self.assertLess(len((ROOT / 'shared/protocol.md').read_bytes()), 15000)

    def test_rulebook_mechanics_headings_absent(self):
        headings = {line.lstrip('#').strip() for line in self.canonical_text('shared/protocol.md').splitlines() if line.startswith('#')}
        forbidden = {'Literal dispatch token', 'Literal merge token', 'Relay transport', 'Delivery mode', 'Relay lint', 'Canonical relay-header schema', 'Artifact identity, location, and integrity', 'Action-claim git-ref rule', 'Hand-off pointer', 'Handoff completeness validator', 'ROLE/FROM discipline', 'SITREP — boot acknowledgment', 'Design-review lineage gate', 'Orchestrator-review visibility gate'}
        self.assertEqual(headings & forbidden, set())

    def test_engine_sentences_point_at_functions(self):
        text = self.canonical_text('shared/protocol.md')
        command = re.compile(r'`(?:tools/)?(?:relay|adt) [a-z]')
        citation = re.compile(r'`([A-Za-z_]\w*)` in `(tools/[^`]+\.py)`')
        found = 0
        for line in text.splitlines():
            if not command.search(line):
                continue
            found += 1
            matches = citation.findall(line)
            self.assertTrue(matches or re.search(r'DD-v3-[a-z-]+ § \d+', line), line)
            for name, rel in matches:
                definitions = {n.name for n in ast.walk(ast.parse((ROOT / rel).read_text())) if isinstance(n, (ast.FunctionDef, ast.ClassDef))}
                self.assertIn(name, definitions, line)
        self.assertGreaterEqual(found, 3)

    def test_one_working_copy_rule(self):
        text = self.canonical_text('shared/protocol.md')
        self.assertIn('Revise the one working copy of a design or plan in place; do not create a new `-rN` file for each revision.', text.splitlines())
        self.assertIn('Review snapshots and the lock mark belong to DD-v3-engine § 17.', text.splitlines())

    def test_stage_a_pins_follow_census(self):
        rows = [row for row in read_census() if int(row['line']) == 744]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['disposition'], 'deleted')
        self.assertEqual(rows[0]['target'], '`_role_slug` in `tools/relay_engine/ledger.py`')
        self.assertNotIn('`_role_slug`', self.canonical_text('shared/protocol.md'))

    def test_agent_judgments_survive_mechanics_removal(self):
        text = self.canonical_text('shared/protocol.md')
        required = (
            'A digest acknowledgment is legitimate only in its matching approval or direct-override lineage; a register entry alone is not approval.',
            'Recheck the operator-decision line at each transition. Name the fresh decision, or give the reason for no.',
            'After filing, print your FROM and 3–6 summary lines, then terminal RELAY/TO/CC blocks in filing order, with nothing after them.',
            'Route user-visible behavior and broad scope expansion to the operator.',
            'Use the real authoring clock; never invent a timestamp.',
        )
        for sentence in required:
            self.assertIn(sentence, text.splitlines())
        rows = read_census()
        for line in (68, 70, 150, 152, 749, 908):
            self.assertTrue(all(row['disposition'] != 'deleted' for row in rows if int(row['line']) == line), line)

    def test_delivery_names_connect(self):
        files = [*(ROOT / 'skills').rglob('*.md'), *(ROOT / 'shared').rglob('*.md')]
        for path in files:
            text = path.read_text()
            for old in ('relay-monitor.py bind', 'relay-monitor.py status'):
                self.assertNotIn(old, text, str(path.relative_to(ROOT)))
        for rel in ('shared/protocol.md', 'shared/harness-codex.md', 'skills/pair-planner/SKILL.md', 'skills/pair-implementer/SKILL.md'):
            self.assertIn('adt connect', self.canonical_text(rel), rel)
        for path in [*files, ROOT / 'README.md']:
            rel = str(path.relative_to(ROOT))
            text = path.read_text()
            self.assertNotIn('relay connect', text, rel)
            for line in text.splitlines():
                if 'adt connect' in line:
                    self.assertNotIn('--root', line, rel)

    def test_no_linter_script_named(self):
        paths = [ROOT / 'README.md', *(ROOT / 'skills').rglob('*'), *(ROOT / 'shared').rglob('*')]
        for path in paths:
            if not path.is_file():
                continue
            with self.subTest(path=path.relative_to(ROOT)):
                text = path.read_text(errors='replace')
                for old in ('relay-lint.py', 'relay-lint-fixtures', 'check-relay-lint-fixtures.py', '--index'):
                    self.assertNotIn(old, text)
        unreleased = self.canonical_text('CHANGELOG.md').split('## [Unreleased]\n', 1)[1].split('\n## [', 1)[0]
        for old in ('relay-lint.py', 'relay-lint-fixtures', 'check-relay-lint-fixtures.py', '--index'):
            self.assertNotIn(old, unreleased)

    def test_testing_pointer(self):
        text = self.canonical_text('skills/pair-implementer/SKILL.md')
        practice = ROOT / 'tools/TESTING.md'
        self.assertTrue(practice.is_file())
        self.assertIn('tools/TESTING.md', text)
        everyday = practice.read_text().split('\n## Everyday\n', 1)[1].split('\n## ', 1)[0]
        copied = set(text.splitlines()) & {line for line in everyday.splitlines() if line.strip()}
        self.assertEqual(copied, set())

    def test_delegated_scope_judgment_is_preserved(self):
        planner = self.canonical_text('skills/pair-planner/SKILL.md')
        for row in read_census():
            number = int(row['line'])
            if number == 360 or (number == 368 and 'do not issue the token' in row['sentence']):
                self.assertEqual(row['disposition'], 'rewritten')
                target = re.fullmatch(r'skills/pair-planner/SKILL\.md:\d+ (.+)', row['target'])
                self.assertIsNotNone(target, row['target'])
                self.assertIn(target[1], planner)
            elif number in (362, 368):
                self.assertIn(row['disposition'], ('moved', 'rewritten'))
                self.assertIn(row['sentence'], planner)
        self.assertNotIn('mechanical `SCOPE_DIFF` from `protocol.md`', planner)

    def test_authoring_conventions_exceed_the_checker(self):
        text = self.canonical_text('shared/protocol.md')
        self.assertIn('Keep every grant fence-free, including field-form grants; never repeat any header field with a different body value, including noncritical fields.', text.splitlines())
        for row in read_census():
            if int(row['line']) in (527, 528, 529):
                self.assertEqual(row['disposition'], 'rewritten')

    def test_semantic_census_destinations(self):
        for row in read_census():
            with self.subTest(line=row['line']):
                if int(row['line']) in (690, 719, 720, 985):
                    self.assertIn(row['disposition'], ('moved', 'rewritten'))
                if int(row['line']) == 781 and row['sentence'].startswith('Index rows'):
                    self.assertEqual(row['target'], '`lint_relay_index` in `tools/relay_engine/rules.py`')
        implementer = self.canonical_text('skills/pair-implementer/SKILL.md')
        for row in read_census():
            if int(row['line']) in (719, 720):
                self.assertEqual(row['disposition'], 'rewritten')
                self.assertIn(row['target'].split(' ', 1)[1], implementer)
        text = self.canonical_text('shared/protocol.md')
        self.assertIn('A handoff names scope/exclusions, owner/surface, evidence or audit instructions, criteria/reject gates, applicable locks, boundary contract or not applicable, branch/base/target for implementation or merge, deliverable, evidence level and operator decisions or none.', text.splitlines())
        self.assertIn('Reconcile free-prose merge claims; a clean structural check does not establish their truth.', text.splitlines())

    def test_resume_prerequisites_are_concrete(self):
        implementer = self.canonical_text('skills/pair-implementer/SKILL.md')
        self.assertIn('## Resume checks', implementer.splitlines())
        for row in read_census():
            number = int(row['line'])
            if number == 177:
                self.assertEqual(row['disposition'], 'rewritten')
                target = re.fullmatch(r'skills/pair-implementer/SKILL\.md:\d+ (.+)', row['target'])
                self.assertIsNotNone(target, row['target'])
                self.assertIn(target[1], implementer)
            elif number in (449, 450, 451):
                expected = ('- The implement slip for this seat, bundle and repository is still live.'
                            if number == 451 else row['sentence'])
                self.assertIn(expected, implementer)
                if number == 451:
                    self.assertTrue(row['target'].endswith(expected))
                self.assertIn(row['disposition'], ('moved', 'rewritten'))
        self.assertIn('skills/pair-implementer/SKILL.md', self.canonical_text('shared/protocol.md'))

    def test_cc_is_visibility_only(self):
        protocol = self.canonical_text('shared/protocol.md')
        reviewer = self.canonical_text('skills/orchestrator-reviewer/SKILL.md')
        self.assertIn('Ordinary CC is context and visibility: it grants no action authority, requires no reply or acknowledgment, and does not by itself interrupt addressed work.', protocol.splitlines())
        self.assertIn('A seat whose role gives it a standing duty toward copied relays still acts on that duty and files under it, not as a reply the copy asked for.', protocol.splitlines())
        self.assertIn('Evidence itself can establish a stop condition of the current dispatch; confirm it before applying that stop.', protocol.splitlines())
        self.assertIn('Independently examine copied orchestrator rulings and authority-bearing relays on your own cadence for decomposition, routing, sequencing, stale state, scope or boundary, and verification risks; file supported findings under your standing reviewer role without waiting for a Planner-selected addressed request.', reviewer.splitlines())
        self.assertNotIn('Use those copies as context for an addressed verification request; visibility alone does not assign review work.', reviewer)
        self.assertIn('This is not a standing approval gate; do not require the Orchestrator Planner to wait for your approval before routing a relay unless the operator explicitly creates such a gate or, for the 2.9.7 relay engine only, the run has adopted reviewer checkpoints, in which case the merge grant waits for your addressed reply.', reviewer.splitlines())
        self.assertIn("Your addressed duties are verification requests at a pair's completion claim, gate reviews and reconcile requests; each is addressed `TO` your reviewer seat.", reviewer.splitlines())
        self.assertIn('Your standing review role supplies independent oversight authority; a copy supplies visibility, never implementation or downstream direction authority.', reviewer.splitlines())
        rows = {int(row['line']): row for row in read_census() if int(row['line']) in (56, 861, 862)}
        for number in (56, 861, 862):
            self.assertNotEqual(rows[number]['disposition'], 'deleted', number)

    def test_documented_native_lint_commands_execute(self):
        sources = ('README.md', 'skills/sprint-doc-setup/SKILL.md')
        harness = self.canonical_text('shared/harness-codex.md')
        self.assertNotRegex(harness, r'\b(?:adt|relay) lint\b')
        fixture = """## Inert offline lint control

ROLE: Pair Planner
PHASE: SITREP
AUTHORITY: report-only
DISPATCH_ID: kit-offline-lint-probe
RUN_ID: fixture
CEREMONY_TIER: small
EVIDENCE_TARGET: E1
HUMAN_GATE_REQUIRED: no — inert syntax fixture, never filed
FROM: fixture.planner
TO: fixture.planner
SUBJECT: Inert syntax fixture only
ACTIONS_GIT_REF: none — syntax fixture with no repository action
FINAL_GIT_STATUS_SHORT: empty in isolated syntax fixture

Inert legacy offline syntax fixture; never submitted or used as a grant.
"""
        native_fixture = """KIND: SITREP
TO: fixture.planner
NEEDS: none
SUBJECT: Inert offline lint control
BUNDLE: fixture

Inert native offline syntax fixture; never submitted or used as a grant.
"""
        with tempfile.TemporaryDirectory(prefix='kit-lint-docs-') as temporary:
            draft = Path(temporary) / f"SITREP-pair-planner-{datetime.now():%Y%m%d-%H%M%S}.md"
            substitutions = {'<draft>': str(draft), '<absolute-draft-path>': str(draft),
                             'DRAFT': str(draft), 'path/to/draft.md': str(draft), '/absolute/path/to/draft.md': str(draft),
                             '<run-root>': temporary, '.relays/<run>': temporary}
            for source in sources:
                with self.subTest(source=source):
                    draft.write_text(native_fixture if source == 'README.md' else fixture)
                    if source == 'README.md':
                        # Unit 3 moves only the README example to the shipped adt CLI.
                        commands = re.findall(r'^[ \t]*adt lint [^`\n]+', self.canonical_text(source), re.M)
                        executable = 'tools/adt'
                        allowed = ('adt',)
                    else:
                        commands = re.findall(r'(?:<skills-root>/)?(?:tools/)?relay lint [^`\n]+', self.canonical_text(source))
                        executable = 'tools/relay'
                        allowed = ('relay', 'tools/relay', '<skills-root>/tools/relay')
                    self.assertEqual(len(commands), 1, (source, commands))
                    tokens = shlex.split(commands[0])
                    self.assertIn(tokens[0], allowed)
                    argv = [sys.executable, str(ROOT / executable), *[substitutions.get(token, token) for token in tokens[1:]]]
                    result = subprocess.run(argv, cwd=temporary, capture_output=True, text=True, timeout=CHILD_START_S)
                    self.assertEqual(result.returncode, 0, (commands[0], result.stdout, result.stderr))
                    if source == 'README.md':
                        self.assertEqual((result.stdout, result.stderr), ('', ''))
                    else:
                        self.assertEqual(json.loads(result.stdout), {str(draft): {'errors': [], 'warnings': []}})
                    control = subprocess.run([*argv, '--root', temporary], cwd=temporary, capture_output=True, text=True, timeout=CHILD_START_S)
                    self.assertEqual(control.returncode, 2, control.stdout + control.stderr)
                    self.assertIn('unrecognized arguments: --root', control.stderr)

    def test_allocation_census_names_surviving_duty(self):
        row, = [row for row in read_census() if int(row['line']) == 722]
        self.assertEqual(row['disposition'], 'rewritten')
        duty = 'PLAN, PLAN-REVIEW, and IMPL each use their own unique handoff id at the parent edge; a reissued PLAN or PLAN-REVIEW increments its numeric suffix (`-2`, `-3`, …) without asking the orchestrator; the merge grant/claim pair shares its merge-handoff id; non-authority-chain status relays carry the cycle id, never a handoff id.'
        self.assertRegex(row['target'], r'^skills/sprint-doc-setup/SKILL\.md:\d+ ' + re.escape(duty) + r'$')
        naming = self.canonical_text('skills/sprint-doc-setup/SKILL.md').split('## Naming conventions\n', 1)[1].split('\n## ', 1)[0]
        self.assertIn(duty, naming)

    def test_shipped_draft_headers_use_v3_fields(self):
        tool = ROOT / 'tools/check-generate-plugins.py'
        with patch.object(sys, 'path', [str(ROOT / 'tools'), *sys.path]):
            checker = runpy.run_path(str(tool))
        blocks = checker['relay_draft_blocks']
        fill = checker['fill_relay_example']
        parse = checker['draft_header_results']
        tiers = sorted(checker['PLUGINS'])
        with tempfile.TemporaryDirectory(prefix='kit-draft-header-') as temp:
            for plugin in tiers:
                tier = ROOT / 'plugins' / plugin
                examples = []
                for path in sorted((tier / 'skills').rglob('*.md')):
                    for line, draft in blocks(path.read_text(encoding='utf-8')):
                        examples.append((path.relative_to(tier), line, fill(draft)))
                self.assertTrue(examples, plugin)
                verdicts = parse(tier, Path(temp), [draft for _, _, draft in examples])
                for (path, line, _), verdict in zip(examples, verdicts, strict=True):
                    with self.subTest(plugin=plugin, path=path, line=line):
                        self.assertNotIn('error', verdict)
                # Discovery needs one engine relay key in the header part, whatever the first key.
                planted = 'FROM: example.planner\nROLE: Pair Planner\n\nOld example body.'
                _, detected = next(blocks('```text\n' + planted + '\n```\n'))
                self.assertEqual(parse(tier, Path(temp), [detected]),
                                 [{'error': 'E-HEADER-UNKNOWN-KEY'}])
                bare = 'FROM: example.planner\n\nOld example body.'
                self.assertIsNone(next(blocks('```text\n' + bare + '\n```\n'), None))

    def test_warning_container_control_is_decisive(self):
        path = ROOT / 'tools/check-generate-plugins.py'
        with patch.object(sys, 'path', [str(ROOT / 'tools'), *sys.path]):
            module = runpy.run_path(str(path))
        controls = module['check_validator_controls']
        controls()  # Unchanged real external validator controls must pass first.
        node, = [node for node in ast.parse(path.read_text()).body
                 if isinstance(node, ast.FunctionDef) and node.name == 'check_validator_diagnostics']
        replaced = []

        class OmitWarningContainer(ast.NodeTransformer):
            def visit_If(self, node):
                node = self.generic_visit(node)
                if ast.unparse(node.test) == "key == 'warnings'":
                    node.body = [ast.Pass()]
                    replaced.append(True)
                return node

        node = OmitWarningContainer().visit(node)
        self.assertEqual(len(replaced), 1)
        namespace = dict(controls.__globals__)
        tree = ast.fix_missing_locations(ast.Module(body=[node], type_ignores=[]))
        exec(compile(tree, str(path), 'exec'), namespace)
        with patch.dict(controls.__globals__, {'check_validator_diagnostics': namespace['check_validator_diagnostics']}):
            with self.assertRaisesRegex(AssertionError, 'warnings container without severity'):
                controls()
