"""Admission evaluates only the candidate against ledger predecessors."""
from pathlib import Path
import tempfile
import time
import unittest

from relay_engine import judging, rules
from relay_engine.envelope import Envelope


JUDGE_DEADLINE_S = 30


def body(phase='PLAN', sender='p.planner', target='p.implementer', ident='candidate', extra='', content=''):
    role = 'Pair Implementer' if sender.endswith('.implementer') else 'Pair Planner'
    authority = {'PLAN': 'plan-only', 'DESIGN': 'design-only', 'IMPL': 'implementation', 'SITREP': 'report-only',
                 'MERGE-GATE': 'merge-gated', 'DESIGN-REVIEW': 'review-only', 'PLAN-REVIEW': 'review-only'}[phase]
    return (f'ROLE: {role}\nPHASE: {phase}\nAUTHORITY: {authority}\nDISPATCH_ID: {ident}\nRUN_ID: r\n'
            f'CEREMONY_TIER: medium\nEVIDENCE_TARGET: E2\nHUMAN_GATE_REQUIRED: no\nFROM: {sender}\n'
            f'TO: {target}\nCC: r.orchestrator-reviewer\nSUBJECT: test candidate\nFINAL_GIT_STATUS_SHORT: clean\n{extra}\n{content}\n').encode()


def envelope(raw):
    f = rules.header_fields(raw.decode())
    return Envelope(f.get('PHASE', ''), f.get('ROLE', ''), f.get('AUTHORITY', ''), f.get('DISPATCH_ID', ''),
                    f.get('PARENT_DISPATCH_ID'), f.get('RUN_ID', 'r'), f.get('FROM', ''),
                    tuple(rules.split_addresses(f.get('TO'))), tuple(rules.split_addresses(f.get('CC'))),
                    f.get('STATUS'), f.get('SUBJECT', 'test'), f)


class TestJudging(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / '.relays/r'
        self.root.mkdir(parents=True)
        self.subject = 'PLAN-pair-planner-20261013-120000.md'

    def judge(self, raw, previous=(), deadline=None):
        corpus = judging.Corpus(tuple((i + 1, path, data) for i, (path, data) in enumerate(previous)))
        return judging.judge_candidate(corpus, self.subject, envelope(raw), raw, artifact_root=self.root,
                                       deadline=time.monotonic() + JUDGE_DEADLINE_S if deadline is None else deadline)

    def family(self, raw, family, previous=()):
        return [f for f in self.judge(raw, previous) if f.id == family]

    def test_per_file_rules_apply_with_freshness_off(self):
        self.assertEqual(self.family(body('SITREP'), 'file.lint'), [])
        found = self.family(body('SITREP').replace(b'EVIDENCE_TARGET: E2', b'EVIDENCE_TARGET: invalid'), 'file.lint')
        self.assertEqual(len(found), 1)
        self.assertIn('EVIDENCE_TARGET', found[0].message)

    def test_row_truth_flip(self):
        old = body(ident='row', extra='ROW_TRUTH_CHECK: yes\nSCOPE_DIFF:\n- tools/x.py -> out')
        changed = body(ident='row', extra='ROW_TRUTH_CHECK: yes\nSCOPE_DIFF:\n- tools/x.py -> in')
        found = self.family(changed, 'lineage.row-truth', [('old.md', old)])
        self.assertEqual(found[0].operands, ('old.md',))
        self.assertEqual(self.family(old, 'lineage.row-truth', [('old.md', old)]), [])

    def test_lock_path_missing(self):
        raw = body(extra='PLAN_LOCK_ID: plans/absent.md')
        self.assertIn('references missing file', self.family(raw, 'lineage.lock-path')[0].message)
        (self.root / 'plans').mkdir()
        (self.root / 'plans/absent.md').write_text('present')
        self.assertEqual(self.family(raw, 'lineage.lock-path'), [])

    def test_later_relay_never_changes_candidate_findings(self):
        import sqlite3
        connection = sqlite3.connect(':memory:')
        self.addCleanup(connection.close)
        connection.execute('CREATE TABLE relays(seq INTEGER, rendered_path TEXT, body BLOB)')
        raw = body(ident='row', extra='ROW_TRUTH_CHECK: yes\nSCOPE_DIFF:\n- tools/x.py -> in')
        later = body(ident='row', extra='ROW_TRUTH_CHECK: yes\nSCOPE_DIFF:\n- tools/x.py -> out')
        def judge(before_seq):
            return judging.judge_candidate(judging.corpus_before(connection, before_seq), self.subject, envelope(raw), raw,
                                           artifact_root=self.root, deadline=time.monotonic() + JUDGE_DEADLINE_S)
        before = judge(1)
        connection.execute('INSERT INTO relays VALUES(?,?,?)', (2, 'later.md', later))
        after = judge(1)
        self.assertEqual(before, after)
        self.assertNotIn('lineage.row-truth', [f.id for f in after])
        # Control: the same relay as a predecessor is a row-truth defect.
        self.assertIn('lineage.row-truth', [f.id for f in judge(3)])
