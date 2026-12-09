"""Unit 8 pins shipped authority boundaries and the reviewer decision pointer."""

import ast
import re

from test_kit_b_review import REVIEWERS
from test_kit_stage_a import KitTreeCase, PLUGINS, TIERS, _section


BOOK = "shared/protocol.md"
GUIDE = "tools/adapters/README.md"
BOOK_HEADING = "## Authority check before acting"
GUIDE_HEADING = "## Authority hooks and their limits"
CLAIM_POINTER = ("\x60CLAIM_KINDS\x60 and \x60CLAIM_CHECKS\x60 in "
                 "\x60tools/relay_engine/claims.py\x60")
BOOK_CATEGORIES = (
    "reference-transaction", "prepared", "marked", "branch", "HEAD",
    "reachability", "no local seat record", "can still be refused",
    "pre-push", "refs/heads/main", "PreToolUse",
    "gh pr merge", "REST", "GraphQL", "repo sync", "stack merge",
    "MCP", "protected-branch", "skip flags", "refused-key paths",
    "operator endpoints", "engine off", "team open",
    "confused seats", "universal enforcement", "adversarial containment",
    "exactly-once", "Authority hooks and their limits",
)
GAPS = {
    "hidden": ("scripts", "aliases", "query files"),
    "non-Git": ("non-Git client", "does not run Git hooks"),
    "hooksPath": ("core.hooksPath", "hooks_dir_elsewhere"),
    "disabled": ("disabled Git hook",),
    "workflows/browser": ("workflows", "browser merges", "no prevention"),
    "external-auto": ("externally armed", "automatic", "no prevention"),
    "after-fact": ("GitHub event records", "host transcripts", "after-the-fact"),
    "hook-start": ("fails to start", "lets the tool call through"),
    "write_stdin": ("write_stdin", "does not run", "PreToolUse"),
    "push-not-merge": ("installed", "marked caller", "new commits", "protected branch",
                       "Git invokes", "gh", "API pull-request landing"),
    "script-key": ("script", "refused key file", "does not see"),
    "symlink": ("shell", "literal", "without resolving symlinks",
                "supported structured", "hook resolves"),
    "directory": ("lists", "refused folder", "does not trigger", "content-read"),
    "no-record-pass": ("one host identity", "no-record", "commit", "protected-push",
                       "pull-request merge", "passes", "no seat", "does not answer"),
    "classifier": ("classifier match", "does not prove", "hook ran"),
}


def check_gaps(text, case):
    for gap, terms in GAPS.items():
        with case.subTest(gap=gap):
            case.assertTrue(
                any(all(part.casefold() in line.casefold() for part in terms)
                    for line in text.splitlines()),
                f"missing limit: {gap}",
            )


def check_commit_scope(text, case):
    case.assertNotRegex(text, r"(?i)every (?:implementer )?commit[^.\n]*registered checkout")
    for term in BOOK_CATEGORIES:
        with case.subTest(category=term):
            case.assertIn(term, text)


def verify_claim_pointer(text, claims_source, case):
    match = re.search(r"`(\w+)` and `(\w+)` in `([^\n`]+\.py)`", text)
    case.assertIsNotNone(match, "reviewer has no deciding claim pointer")
    kinds, checks, path = match.groups()
    case.assertEqual(path, "tools/relay_engine/claims.py")
    tree = ast.parse(claims_source)
    request = next(node for node in tree.body
                   if isinstance(node, ast.FunctionDef)
                   and node.name == "file_verification_request")
    case.assertTrue(
        any(isinstance(node, ast.Compare) and isinstance(node.left, ast.Name)
            and node.left.id == "kind"
            and any(isinstance(op, ast.NotIn) for op in node.ops)
            and any(isinstance(x, ast.Name) and x.id == kinds for x in node.comparators)
            for node in ast.walk(request)),
        "pointed kinds do not admit the claim kind",
    )
    case.assertTrue(
        any(isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name)
            and node.value.id == checks and isinstance(node.slice, ast.Name)
            and node.slice.id == "kind" for node in ast.walk(request)),
        "pointed checks do not supply the verification request",
    )


class TestAuthorityDocs(KitTreeCase):
    def book_sections(self):
        yield BOOK, _section(self.canonical_text(BOOK), BOOK_HEADING)
        for path, text in self.installed_shared_copies("protocol.md").items():
            yield path, _section(text, BOOK_HEADING)

    def guide_sections(self):
        yield GUIDE, _section(self.canonical_text(GUIDE), GUIDE_HEADING)
        copies = sorted(PLUGINS.glob(f"*/{GUIDE}"))
        self.assertEqual({path.relative_to(PLUGINS).parts[0] for path in copies}, set(TIERS))
        for path in copies:
            yield path, _section(path.read_text(encoding="utf-8"), GUIDE_HEADING)

    def test_guardrail_coverage_categories(self):
        for path, authority in self.book_sections():
            with self.subTest(path=path):
                check_commit_scope(authority, self)
        for path, limits in self.guide_sections():
            with self.subTest(path=path):
                check_gaps(limits, self)
                with self.subTest(claim="blanket symlink claim"):
                    self.assertNotRegex(
                        limits,
                        r"(?im)^[^.\n]*(?:miss(?:es)? (?:all )?symlinks?|symlinks? (?:are |is )?(?:missed|not (?:seen|detected)))",
                        "blanket symlink claim",
                    )

    def test_authority_guidance_uses_hook_binding_points(self):
        for path, authority in self.book_sections():
            with self.subTest(path=path):
                self.assertNotIn("Run `tools/relay authority check", authority)
                for term in ("reference-transaction", "pre-push", "PreToolUse",
                             "refusal", "hold", "unanswerable", "fails to start",
                             "grant", "resume", "scope", "self-authorize", "partial"):
                    self.assertIn(term, authority)
        hosts = {"shared/harness-codex.md": self.canonical_text("shared/harness-codex.md")}
        hosts.update(self.installed_shared_copies("harness-codex.md"))
        for path, host in hosts.items():
            with self.subTest(path=path):
                self.assertNotIn("does not depend on hooks", host)
                self.assertRegex(host, r"(?i)fails to start[^.\n]*(lets the tool call through|does not block)")
        rel = "skills/orchestrator-planner/handoff-templates.md"
        templates = {rel: self.canonical_text(rel), **self.installed_texts(rel)}
        self.assertTrue(self.installed_texts(rel))
        for path, body in templates.items():
            with self.subTest(path=path):
                self.assertEqual(body.count("Authors: see `protocol.md` § Authority check before acting."), 3)
                self.assertNotIn("What the check reads", body)
        for role in ("pair-implementer", "pair-planner"):
            rel = f"skills/{role}/SKILL.md"
            copies = {rel: self.canonical_text(rel), **self.installed_texts(rel)}
            for path, skill in copies.items():
                with self.subTest(role=role, path=path):
                    if role == "pair-implementer":
                        command = "tools/relay authority check <relay> --seat <own address>"
                        for action in ("implement", "merge"):
                            self.assertIn(f"`{command} --action {action} --root <root>`", skill)
                        self.assertIn("exit 0 and `allowed` true for that relay, seat and action", skill)
                        self.assertIn("On a managed root, require a filed relay for a dispatch or merge go-ahead", skill)
                    else:
                        self.assertIn("§ IMPL for the managed-root direct-message rule.", skill)
                        self.assertIn("For continuations, see `skills/pair-implementer/SKILL.md` § Resume checks.", skill)

    def test_claim_kind_pointers_decide_claims(self):
        source = self.canonical_text("tools/relay_engine/claims.py")
        for role, tiers in REVIEWERS.items():
            rel = f"skills/{role}/SKILL.md"
            copies = {rel: self.canonical_text(rel), **self.installed_texts(rel)}
            self.assertEqual(set(copies) - {rel}, set(tiers))
            for path, text in copies.items():
                with self.subTest(path=path):
                    body = _section(text, "## Verification requests")
                    verify_claim_pointer(body, source, self)
                    self.assertIn(CLAIM_POINTER, body)
                    self.assertNotIn("until its table is published", body)
