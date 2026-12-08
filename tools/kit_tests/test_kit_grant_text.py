"""The shipped authority guidance names engine decisions, not relay tokens."""

import re

from test_kit_stage_a import KitTreeCase


PAIR_ROLES = ("pair-implementer", "pair-planner")
MASTER_DOMAIN_ROLES = ("master-planner", "master-reviewer", "domain-planner", "domain-reviewer")
SCOPE_ROLES = (
    *PAIR_ROLES, *MASTER_DOMAIN_ROLES,
    "orchestrator-planner", "orchestrator-reviewer", "sprint-doc-setup",
)
OLD_IMPLEMENT = re.compile(
    r"\bDISPATCH IMPL\b|\b(?:the|exact|literal|bare|dispatch) token\b", re.IGNORECASE,
)
PAIR_RULE = (
    "Implementation authority requires a live implement slip.",
    "The engine may issue the slip when it admits an IMPL relay with `NEEDS: act`.",
    "The relay must name exactly one `TO`, an Implementer in the issuer's own project.",
    "Issuance requires usable lineage, an eligible issuer, and a repository binding.",
    "A pair Planner also needs live delegation.",
    "A restore hold prevents issuance unless the issuer is the operator.",
    "Admission alone does not grant a live slip.",
    "No text in a relay grants implementation authority.",
)

NO_IMP_RELAY = "This seat files no IMPL relay."
NO_MASTER_DOMAIN_IMP_RELAY = "No master or domain seat files an IMPL relay."
COMMISSIONED_FILING = "The commissioned pair's Planner files the IMPL relay under the commissioning PLAN's delegation."
DELEGATION_ISSUER = "Delegation comes from a PLAN with `NEEDS: act` filed by the Orchestrator Planner or the commissioning Master Planner."
STANDALONE_ISSUER = "In a standalone run, the operator files the IMPL relay directly."
OLD_OPERATOR_DELEGATION = "an operator PLAN in a standalone run"

DIRECT_ISSUERS = (
    "The operator or the Orchestrator Planner files a direct IMPL relay.",
    "The engine also accepts one from the commissioning Master Planner, "
    "but the master-tier rule forbids that seat to file one.",
    COMMISSIONED_FILING,
)
OLD_MASTER_PERMISSION = re.compile(r"commissioning Master Planner[^.\n]*\bcan file\b")


IC2 = (
    "In this alpha, no engine command requests a merge slip, "
    "so the engine's act check refuses every merge an agent asks it to check.",
    "Merging a pull request is the operator's act.",
    "No text in a relay and no green test grants it.",
)
MERGE_EXIT = "Exit IMPL with branch, PR and report."
PLANNER_MERGE = (
    "- Deviations/hard triggers route to the operator; "
    "merging a pull request is the operator's act in this alpha."
)
REVIEWER_MERGE = (
    "including that merging a pull request is the operator's act in this alpha, "
    "and anti-self-authorization."
)
MERGE_CITATION_NOTE = (
    "In this alpha the check never allows a merge; the line below only shows the citation format."
)
MERGE_CITATION = (
    "A fictional merge citation is `AUTHORITY_CHECK: allowed merge "
    "example-b4/MERGE-GATE-orchestrator-planner-20261013-070000.md 20261013-070001`."
)
PREAMBLE_END = "- Route escalations, blockers, scope deviations, and finishing choices"
OLD_MERGE = re.compile(
    r"\bDISPATCH MERGE\b|\b(?:the|exact|literal|bare|operative|merge) token\b",
    re.IGNORECASE,
)


class TestGrantText(KitTreeCase):
    def copies(self, role):
        rel = f"skills/{role}/SKILL.md"
        yield rel, self.canonical_text(rel)
        tiers = {"adt-master"}
        if role not in MASTER_DOMAIN_ROLES:
            tiers.add("adt-orchestrator")
        if role in (*PAIR_ROLES, "sprint-doc-setup"):
            tiers.add("adt-pair")
        installed = self.installed_texts(rel)
        self.assertEqual(set(installed), tiers)
        yield from ((f"plugins/{tier}/{rel}", text) for tier, text in installed.items())
        if role in PAIR_ROLES:
            variant = f"skills/variants/{role}/SKILL.md"
            yield variant, self.canonical_text(variant)

    def boundary_copies(self):
        name = "master-tier-boundary.md"
        yield f"shared/{name}", self.canonical_text(f"shared/{name}")
        copies = self.installed_shared_copies(name)
        self.assertEqual(set(copies), {f"adt-master/skills/{role}/{name}" for role in MASTER_DOMAIN_ROLES})
        yield from copies.items()

    def check_no_implementation_token(self, text):
        for line in text.splitlines():
            if "DISPATCH MERGE" in line and not re.search(
                r"\b(?:implementation|implement|IMPL)\b", line, re.IGNORECASE,
            ):
                continue
            self.assertNotRegex(line, OLD_IMPLEMENT)

    def check_pair_rule(self, text):
        for sentence in PAIR_RULE:
            self.assertIn(sentence, text)

    def check_delegation_rule(self, text):
        self.assertIn(DELEGATION_ISSUER, text)
        self.assertIn(STANDALONE_ISSUER, text)
        self.assertNotIn(OLD_OPERATOR_DELEGATION, text)

    def check_master_domain_rule(self, text, *, boundary=False, planner=False):
        if boundary:
            self.assertIn("No master or domain seat ever holds an implement slip.", text)
            self.assertIn(NO_MASTER_DOMAIN_IMP_RELAY, text)
        else:
            self.assertIn("This seat never holds an implement slip.", text)
            self.assertIn(NO_IMP_RELAY, text)
        self.assertIn("The engine issues implement slips only to Implementers.", text)
        if boundary or planner:
            self.assertIn(COMMISSIONED_FILING, text)

    def test_no_text_token_grants_implementation(self):
        preamble = "skills/variants/subordination-preamble.md"
        copies = [(preamble, self.canonical_text(preamble)), *self.boundary_copies()]
        for role in SCOPE_ROLES:
            copies.extend(self.copies(role))
        for where, text in copies:
            with self.subTest(where=where):
                self.check_no_implementation_token(text)

    def test_implement_slip_rule(self):
        for role in PAIR_ROLES:
            for where, text in self.copies(role):
                with self.subTest(where=where):
                    self.check_pair_rule(text)
                    if role == "pair-planner":
                        self.check_delegation_rule(text)
                if role == "pair-planner":
                    lines = [line.strip() for line in text.splitlines()]
                    for sentence in DIRECT_ISSUERS:
                        with self.subTest(where=where, pin=sentence):
                            self.assertEqual(lines.count(sentence), 1)
                    with self.subTest(where=where, pin="forbidden Master Planner permission"):
                        self.assertNotRegex(text, OLD_MASTER_PERMISSION)
                    with self.subTest(where=where, pin="adjacent direct-issuer sentences"):
                        self.assertIn("\n".join(DIRECT_ISSUERS), "\n".join(lines))

    def test_master_domain_hold_no_implement_slip(self):
        for where, text in self.boundary_copies():
            with self.subTest(where=where):
                self.check_master_domain_rule(text, boundary=True)
        for role in MASTER_DOMAIN_ROLES:
            for where, text in self.copies(role):
                with self.subTest(where=where):
                    self.check_master_domain_rule(text, planner=role.endswith("-planner"))

    def test_implementation_token_controls(self):
        merge_only = (
            "- Fenced examples of `DISPATCH MERGE` are inert. "
            "An operative merge token must be bare, unfenced, un-backticked, "
            "and alone on its own line in a valid relay addressed to the actor."
        )
        self.check_no_implementation_token(merge_only)
        for bad in (
            "No master/domain seat ever carries `DISPATCH IMPL` or `DISPATCH MERGE`.",
            "This skill fixes only the interface: enter with the token plus the locked plan relay.",
            "If `SCOPE_DIFF_RESULT` is `deviation-present`, do not issue the token.",
            "Wait for the exact token before acting.",
            "Wait for a literal token before acting.",
            "Wait for a bare token before acting.",
        ):
            with self.subTest(bad=bad), self.assertRaises(AssertionError):
                self.check_no_implementation_token(merge_only + "\n" + bad)

    def test_implement_slip_rule_controls(self):
        text = "\n".join(PAIR_RULE)
        self.check_pair_rule(text)
        for clause in (" with `NEEDS: act`", " in the issuer's own project"):
            with self.subTest(clause=clause), self.assertRaises(AssertionError):
                self.check_pair_rule(text.replace(clause, ""))

    def test_delegation_issuer_control(self):
        text = self.canonical_text("skills/pair-planner/SKILL.md")
        self.check_delegation_rule(text)
        with self.assertRaises(AssertionError):
            self.check_delegation_rule(text.replace(DELEGATION_ISSUER, OLD_OPERATOR_DELEGATION))

    def test_master_domain_rule_control(self):
        text = self.canonical_text("skills/master-planner/SKILL.md")
        self.check_master_domain_rule(text, planner=True)
        for sentence, replacement in (
            (NO_IMP_RELAY, ""),
            ("This seat never holds an implement slip.", "This seat ever holds an implement slip."),
        ):
            with self.subTest(sentence=sentence), self.assertRaises(AssertionError):
                self.check_master_domain_rule(text.replace(sentence, replacement), planner=True)

    def check_no_merge_token(self, text):
        for line in text.splitlines():
            self.assertNotRegex(line, OLD_MERGE)

    def test_no_text_token_grants_merge(self):
        preamble = "skills/variants/subordination-preamble.md"
        copies = [(preamble, self.canonical_text(preamble)), *self.boundary_copies()]
        for role in SCOPE_ROLES:
            copies.extend(self.copies(role))
        for where, text in copies:
            with self.subTest(where=where):
                self.check_no_merge_token(text)

    def check_ic2(self, text):
        lines = [line.strip() for line in text.splitlines()]
        for sentence in IC2:
            self.assertEqual(lines.count(sentence), 1, sentence)
        self.assertIn("\n".join(IC2), "\n".join(lines))

    def test_merge_slip_rule(self):
        preamble = "skills/variants/subordination-preamble.md"
        with self.subTest(where=preamble):
            self.check_ic2(self.canonical_text(preamble))
        for where, text in self.boundary_copies():
            with self.subTest(where=where):
                self.assertIn("No master or domain seat ever holds a merge slip.", text)
        for role in MASTER_DOMAIN_ROLES:
            for where, text in self.copies(role):
                with self.subTest(where=where):
                    self.assertIn("This seat never holds a merge slip.", text)
        for where, text in self.copies("sprint-doc-setup"):
            with self.subTest(where=where):
                self.check_ic2(text)
                self.assertIn("- Text tokens grant nothing.\n", text)
        for where, text in self.copies("orchestrator-reviewer"):
            with self.subTest(where=where):
                self.assertEqual(sum(line.endswith(REVIEWER_MERGE) for line in text.splitlines()), 1)
                for sentence in IC2:
                    self.assertNotIn(sentence, text)
        for role in PAIR_ROLES:
            for where, text in self.copies(role):
                # A subordinate copy contains the preamble and the standalone body.
                if "**Subordinate operation (derived variant).**" in text:
                    preamble_text, separator, _ = text.partition(PREAMBLE_END)
                    with self.subTest(where=where, section="preamble"):
                        self.assertTrue(separator)
                        self.check_ic2(preamble_text)
                    text = text.partition("- The body below is the adt-pair base skill")[2]
                with self.subTest(where=where, section="body"):
                    self.assertEqual(text.splitlines().count(PLANNER_MERGE), int(role == "pair-planner"))
                    if role == "pair-implementer":
                        self.assertNotIn("merge-authorization relay", text)
                        self.assertNotIn("unless a separate", text)
                        self.check_ic2(text)
                        self.assertIn("\n".join((*IC2, MERGE_EXIT,
                            "Report evidence honestly: tests are E2; runtime checks are E3; deployed tenant proof is E4.",
                            "Do not label work complete before the required evidence level is reached.",
                        )), text)
                        self.assertIn("\n".join((MERGE_CITATION_NOTE, MERGE_CITATION,
                            "Copy the actual command output for your act, not these example values.",
                        )), text)
                    else:
                        for sentence in IC2:
                            self.assertNotIn(sentence, text)

    def test_merge_token_controls(self):
        for bad in (
            "The merge grant is `DISPATCH MERGE`.",
            "Only the exact token permits a merge.",
            "Only the literal token permits a merge.",
            "Require a bare token before merging.",
            "The token grants the merge.",
        ):
            with self.subTest(bad=bad), self.assertRaises(AssertionError):
                self.check_no_merge_token(bad)
