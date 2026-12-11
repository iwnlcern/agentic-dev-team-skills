from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from relay_engine import rules


MERGE_ERROR = "relay claims a merge/merge commit without an earlier MERGE-GATE authorization"

# The commit the MERGE-GATE texts below were copied from, byte for byte, before
# the old linter's fixture tree that held them was deleted (stage 4 step B).
MERGE_GATE_SOURCE_COMMIT = "88f1bd8a35ac7260dd41df664fe87ab823310546"
# (source path at MERGE_GATE_SOURCE_COMMIT, MERGE-GATE text, merge_authorized verdict)
MERGE_GATE_CASES = (
    ("tools/relay-lint-fixtures/merge-token/MT10-field-grant-to-planner/MERGE-GATE-20260611-110000.md",
     "ROLE: Orchestrator Planner\n"
     "PHASE: MERGE-GATE\n"
     "AUTHORITY: merge-gated\n"
     "DISPATCH_ID: mt10\n"
     "CEREMONY_TIER: small\n"
     "EVIDENCE_TARGET: E2\n"
     "HUMAN_GATE_REQUIRED: yes\n"
     "FROM: r.orchestrator-planner\n"
     "TO: pair-1.planner\n"
     "CC: pair-1.planner, r.orchestrator-reviewer\n"
     "MERGE_AUTHORIZATION: approved\n"
     "\n"
     "\n",
     False),
    ("tools/relay-lint-fixtures/merge-token/MT11-token-beside-denial/MERGE-GATE-20260611-110000.md",
     "ROLE: Orchestrator Planner\n"
     "PHASE: MERGE-GATE\n"
     "AUTHORITY: merge-gated\n"
     "DISPATCH_ID: mt11\n"
     "CEREMONY_TIER: small\n"
     "EVIDENCE_TARGET: E2\n"
     "HUMAN_GATE_REQUIRED: yes\n"
     "FROM: r.orchestrator-planner\n"
     "TO: pair-1.implementer\n"
     "CC: pair-1.planner, r.orchestrator-reviewer\n"
     "MERGE_AUTHORIZATION: denied\n"
     "\n"
     "DISPATCH MERGE\n",
     False),
    ("tools/relay-lint-fixtures/merge-token/MT1-valid-token-grant/MERGE-GATE-20260610-130000.md",
     "ROLE: Orchestrator Planner\n"
     "PHASE: MERGE-GATE\n"
     "AUTHORITY: merge-gated\n"
     "DISPATCH_ID: mt1\n"
     "CEREMONY_TIER: small\n"
     "EVIDENCE_TARGET: E2\n"
     "HUMAN_GATE_REQUIRED: yes\n"
     "FROM: operator\n"
     "TO: pair-1.implementer\n"
     "CC: pair-1.planner\n"
     "\n"
     "DISPATCH MERGE\n",
     True),
    ("tools/relay-lint-fixtures/merge/M2-merge-claim-with-auth/MERGE-GATE-20260610-105000.md",
     "ROLE: Planner\n"
     "PHASE: MERGE-GATE\n"
     "AUTHORITY: merge-gated\n"
     "DISPATCH_ID: m2-merge-with-auth\n"
     "CEREMONY_TIER: medium\n"
     "EVIDENCE_TARGET: E2\n"
     "HUMAN_GATE_REQUIRED: yes \u2014 operator approved merge\n"
     "FROM: operator\n"
     "TO: pair-1.implementer\n"
     "CC: pair-1.planner\n"
     "MERGE_AUTHORIZATION: approved\n"
     "\n"
     "Operator approved merge after review.\n",
     True),
)


class TestMergeClaim(unittest.TestCase):
    def assert_claim(self, body, expected):
        with self.subTest(body=body):
            self.assertIs(rules.merge_claimed(body, rules.header_fields(body)), expected)

    def test_no_action_ref_is_not_a_claim(self):
        self.assert_claim(
            "ACTIONS_GIT_REF: none — read-only reads of the merged adapter on main\n", False
        )
        self.assert_claim(
            "ACTIONS_GIT_REF: read-only reads of the merged adapter on main\n", True
        )

        self.assert_claim("ACTIONS_GIT_REF: none merge commit abc123\n", True)
        self.assert_claim("ACTIONS_GIT_REF: none: merge commit abc123\n", True)
        self.assert_claim("ACTIONS_GIT_REF: none—merge commit abc123\n", True)
        self.assert_claim(
            "ACTIONS_GIT_REF: nonexistent branch, merge commit abc123\n", True
        )
        self.assert_claim(
            "ACTIONS_GIT_REF: merge commit abc123 on main\n"
            "  superseding an earlier ACTIONS_GIT_REF: none — draft value\n", True
        )
        self.assert_claim(
            "ACTIONS_GIT_REF: NONE — read-only reads of merge commit abc123\n", False
        )

    def test_no_action_ref_with_machine_form_still_claims(self):
        self.assert_claim(
            "ACTIONS_GIT_REF: none — read-only reads of the merged adapter on main\n"
            "MERGE_RECORD: merge=abc123\n", True
        )

    def test_genuine_claims_still_claim(self):
        self.assert_claim("ACTIONS_GIT_REF: merge=abc123\n", True)
        self.assert_claim("ACTIONS_GIT_REF: commit abc123 — merged to main\n", True)

    def test_ancestry_command_is_not_a_landing_claim(self):
        self.assert_claim(
            "ACTIONS_GIT_REF: git merge-base --is-ancestor abc123 def456\n",
            False,
        )

    def test_plain_landing_command_still_claims(self):
        for action in ("git merge", "git merge --no-ff topic", "git merge -"):
            self.assert_claim(f"ACTIONS_GIT_REF: {action}\n", True)

    def test_negated_phrases_unchanged(self):
        self.assert_claim(
            "ACTIONS_GIT_REF: NOT merged to main; awaiting MERGE-GATE authorization\n",
            False,
        )

    def test_root_check_consumes_the_rule(self):
        header = (
            "# SITREP\n\n"
            "ROLE: Pair Planner\nPHASE: SITREP\n"
            "DISPATCH_ID: task5-sitrep\nFROM: task5.planner\n"
            "TO: task5.implementer\nSUBJECT: status\n"
        )
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            relay = root / "SITREP-pair-planner-20260924-120000.md"
            for action, expected in (
                ("none — read-only reads of the merged adapter on main", False),
                ("merge=abc123", True),
            ):
                relay.write_text(header + "ACTIONS_GIT_REF: " + action + "\n")
                with self.subTest(action=action):
                    merge_errors = [error for error in rules.lint_relay_root(root).errors
                                    if MERGE_ERROR in error]
                    self.assertIs(bool(merge_errors), expected)


class TestMergeAuthorityCorrection(unittest.TestCase):
    def test_merge_predicate(self):
        for source, text, expected in MERGE_GATE_CASES:
            with self.subTest(fixture=source):
                self.assertEqual(rules.merge_authorized(text,rules.header_fields(text)),expected)
        text = 'PHASE: MERGE-GATE\nFROM: operator\nTO: p.implementer\nMERGE_AUTHORIZATION: approved\n'
        self.assertTrue(rules.merge_authorized(text,rules.header_fields(text)))
