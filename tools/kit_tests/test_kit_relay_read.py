"""Unit 3 seat documentation checks for relay reads and submissions."""

import re

from test_kit_stage_a import KitTreeCase, ROOT


ROLES = (
    "pair-planner", "pair-implementer",
    "orchestrator-planner", "orchestrator-reviewer",
    "domain-planner", "domain-reviewer",
    "master-planner", "master-reviewer",
)
LEGACY_RING = re.compile(r"at most 20 on connect|ring(?:s)? at connect", re.I)
ARRIVAL = "relay: <relay_id> from <sender>: <subject> — read it with adt read <relay_id>"


def _unlabelled_lines(text, directive, allowed=()):
    legacy_section = False
    fenced = False
    label = re.compile(r"2[.]9[.]7(?: relay engine)? only")
    for number, line in enumerate(text.splitlines(), 1):
        if line.startswith("```"):
            fenced = not fenced
        if not fenced and re.match(r"^#{1,6} ", line):
            legacy_section = bool(label.search(line))
        if (directive.search(line) and line not in allowed
                and not label.search(line) and not legacy_section):
            yield f"{number}: {line}"

class TestRelayRead(KitTreeCase):
    def test_relay_read_lines(self):
        for role in ROLES:
            path = f"skills/{role}/SKILL.md"
            copies = self.installed_texts(path)
            self.assertTrue(copies, path)
            documents = {"canonical": self.canonical_text(path), **copies}
            if role in ("pair-planner", "pair-implementer"):
                variant = f"skills/variants/{role}/SKILL.md"
                documents[variant] = self.canonical_text(variant)
            for where, text in documents.items():
                with self.subTest(role=role, where=where):
                    self.assertTrue(ARRIVAL in text, "arrival literal missing")
                    lines = [line for line in text.splitlines() if "`adt read" in line]
                    self.assertTrue(lines)
                    self.assertFalse("INDEX.md" in text, "file-based index reference in skill")
                    self.assertFalse("filed bytes" in text, "old read instruction in skill")
                    self.assertIn("`adt inbox SEAT_ADDRESS`", text)

        path = "shared/protocol.md"
        copies = self.installed_shared_copies("protocol.md")
        self.assertTrue(copies)
        for where, text in {path: self.canonical_text(path), **copies}.items():
            with self.subTest(protocol=where):
                self.assertIn("every ring prints at most 20 TO relays", text)
                arrivals = [line for line in text.splitlines() if line.startswith("An arrival is E0")]
                self.assertEqual(len(arrivals), 1)
                self.assertIn("`adt read`", arrivals[0])
                self.assertFalse("INDEX.md" in text, "file-based index reference in rulebook")
                self.assertFalse("filed bytes" in text, "old read instruction in rulebook")
        self.assertLess((ROOT / path).stat().st_size, 15000)

    def test_no_connect_only_ring_cap(self):
        texts = self.shipped_text_files()
        for path in ("README.md", "CHANGELOG.md"):
            texts[path] = self.canonical_text(path)
        legacy = [path for path, text in texts.items() if LEGACY_RING.search(text)]
        self.assertEqual(legacy, [])

    def test_readme_v3_commands_and_changelog_migration(self):
        readme = self.canonical_text("README.md")
        block = readme.split("A typical run:", 1)[1].split("Running more than one pair", 1)[0]
        self.assertFalse("tools/relay submit" in block, "legacy submit command found")
        for command in (
            "adt lint DRAFT", "adt submit DRAFT", "adt connect --list",
            "--without-monitor-tool", "adt sign-in",
        ):
            with self.subTest(command=command):
                self.assertIn(command, block)
        for sentence in (
            "Every ring prints at most 20 `TO` relays (DD-v3-adapter § 4.1–4.2).",
            "Use the relay id in the receipt with `adt read RELAY_ID`.",
            "A bare `adt read` works in a connected window and returns `no_session` elsewhere.",
            "Submission deduplication is permanent.",
        ):
            with self.subTest(sentence=sentence):
                self.assertTrue(sentence in block, f"missing README line: {sentence}")

        draft = self.canonical_text("CHANGELOG.md").split("\n## ", 2)[1]
        self.assertIn("In 3.0, tools that read relay files from a project folder find none.", draft)
        self.assertIn("`adt inbox SEAT_ADDRESS --json` replaces scripts that swept those files.", draft)

    def test_no_project_relay_files(self):
        from unittest.mock import patch
        import sys

        with patch.object(sys, "path", [str(ROOT / "tools"), *sys.path]):
            from relay_engine import header

        def copies(path):
            return {"canonical": self.canonical_text(path), **self.installed_texts(path)}

        legacy_vocabulary = r"hand-authored|relay files|RELAY_ROOT"
        readme_directive = re.compile(r"file-first handoff|" + legacy_vocabulary, re.I)
        readme = copies("README.md")
        for where, text in readme.items():
            with self.subTest(document="README", where=where):
                self.assertNotIn(".relays/", text, "README scaffolds a relay substrate")
                self.assertEqual(list(_unlabelled_lines(text, readme_directive)), [],
                                 "unlabelled legacy README directive")

        path = "shared/protocol.md"
        for where, text in {"canonical": self.canonical_text(path),
                            **self.installed_shared_copies("protocol.md")}.items():
            for forbidden in ("relay file", "access the file", ".relays/", "INDEX.md"):
                with self.subTest(document="rulebook", where=where, forbidden=forbidden):
                    self.assertNotIn(forbidden, text, f"rulebook still says {forbidden!r}")

        path = "skills/orchestrator-planner/handoff-templates.md"
        templates = copies(path)
        self.assertEqual(set(templates), {"canonical", "adt-master", "adt-orchestrator"})
        boot_id = "0192f3a4-5b6c-7d8e-9f01-23456789abcd"
        for where, text in templates.items():
            boot = text.partition("## Template G ")[2].partition("\n## Template H ")[0]
            for field in ("Relay root:", "INDEX:"):
                with self.subTest(document="boot", where=where, field=field):
                    self.assertFalse(any(line.startswith(field) for line in boot.splitlines()),
                                     f"boot template still has {field}")
            with self.subTest(document="templates", where=where):
                directive = re.compile(r"\.relays/|\bINDEX\b|--admits-against|" + legacy_vocabulary, re.I)
                self.assertEqual(list(_unlabelled_lines(text, directive)), [],
                                 "unlabelled legacy template directive")
            for section, needs_parent in (("Native v3 boot draft", False),
                                          ("Native v3 boot acknowledgment", True)):
                with self.subTest(document=section, where=where):
                    fence = boot.partition(f"### {section}\n\n```text\n")
                    self.assertTrue(fence[1], f"missing {section}")
                    draft, end, _ = fence[2].partition("\n```")
                    self.assertTrue(end, f"missing end of {section}")
                    if needs_parent:
                        self.assertIn("PARENT: <boot_relay_id>", draft.splitlines())
                        draft = draft.replace("<boot_relay_id>", boot_id, 1)
                    try:
                        parsed = header.parse((draft + "\n").encode("utf-8"))
                    except header.errors.EngineError as error:
                        self.fail(f"{section} native parser refused: {error.code} {error.params}")
                    self.assertEqual((parsed.kind, parsed.needs), ("SITREP", "none"))
                    self.assertEqual(parsed.parent, boot_id if needs_parent else None)
                    if not needs_parent:
                        self.assertTrue(parsed.bundle, "native boot draft opens a bundle")
                        self.assertIn(
                            b"File an acknowledgment to the sender with `adt submit`.",
                            parsed.body,
                        )
                        self.assertIn(b"Set `PARENT` to this boot relay's ID.", parsed.body)

        no_files = "A v3 run writes no relay file or `INDEX.md` into a project folder."
        instructions = re.compile(
            r"\.relays/|INDEX\.md|relay root|relay substrate|hand-authored|"
            r"root's mode|receipt's path|--admits-against", re.I)
        path = "skills/sprint-doc-setup/SKILL.md"
        setup = copies(path)
        self.assertEqual(set(setup), {"canonical", "adt-master", "adt-orchestrator", "adt-pair"})
        for where, text in setup.items():
            with self.subTest(document="setup legacy labels", where=where):
                self.assertEqual(list(_unlabelled_lines(text, instructions, (no_files,))), [],
                                 "unlabelled sprint-doc-setup directive")
            with self.subTest(document="setup v3 valid case", where=where):
                self.assertEqual(text.splitlines().count(no_files), 1,
                                 "missing or duplicate v3 no-files sentence")
                paragraph = text.split(no_files, 1)[0].rsplit("\n\n", 1)[-1]
                for command in ("`adt submit`", "`adt read`"):
                    self.assertIn(command, paragraph)

    def test_orchestrator_planner_legacy_root_is_labelled(self):
        path = "skills/orchestrator-planner/SKILL.md"
        directive = re.compile(r"hand-authored|file-first", re.I)
        copies = self.installed_texts(path)
        self.assertEqual(set(copies), {"adt-master", "adt-orchestrator"})
        for where, text in {"canonical": self.canonical_text(path), **copies}.items():
            with self.subTest(where=where):
                self.assertEqual(list(_unlabelled_lines(text, directive)), [],
                                 "unlabelled Orchestrator Planner root mode")

    def test_legacy_reviewer_checkpoint_pointers(self):
        path = "skills/orchestrator-planner/handoff-templates.md"
        removed_pointer = re.compile(r"protocol[.]md`?\s*§\s*Reviewer checkpoints")
        texts = self.shipped_text_files()
        texts["README.md"] = self.canonical_text("README.md")
        obsolete = [
            (where, number) for where, text in texts.items()
            for number, line in enumerate(text.splitlines(), 1) if removed_pointer.search(line)
        ]
        self.assertEqual(obsolete, [], "obsolete Reviewer checkpoints pointer")
        reviewer = "skills/orchestrator-reviewer/SKILL.md"
        deleted = re.compile(r"\bgate_checkpoint_findings\b|\borchestrator_review_gate_errors\b")
        for rel in (path, reviewer):
            copies = self.installed_texts(rel)
            self.assertEqual(set(copies), {"adt-master", "adt-orchestrator"})
            for where, text in {"canonical": self.canonical_text(rel), **copies}.items():
                with self.subTest(rel=rel, where=where):
                    named = [number for number, line in enumerate(text.splitlines(), 1)
                             if deleted.search(line)]
                    self.assertEqual(named, [], "names a deleted 2.9.7 engine rule")
        engine_lines = (
            "  For the 2.9.7 relay engine only, use Template L for the checkpoint that the 2.9.7 engine checks.",
            "For the 2.9.7 relay engine only, use the legacy checkpoint that the 2.9.7 engine enforces.",
            "For the 2.9.7 relay engine only, an adopting run applies the checkpoint and disposition rules"
            " that the 2.9.7 engine checks before this grant.",
            "For the 2.9.7 relay engine only, the optional `GATE_REVIEW: on` line declares adoption"
            " of the 2.9.7 engine's gate checkpoint.",
        )
        copies = self.installed_texts(path)
        for where, text in {"canonical": self.canonical_text(path), **copies}.items():
            with self.subTest(where=where):
                lines = text.splitlines()
                for line in engine_lines:
                    self.assertEqual(lines.count(line), 1, line)
                # The section holds the 2.9.7 checkpoint and the native v3 drafts.
                self.assertIn("## Template L — addressed gate review (2.9.7 checkpoint and native v3 drafts)\n", text)
                self.assertNotIn("## Template L — addressed gate review (2.9.7 relay engine only)", text)
                section = text.split("## Template L — ", 1)[1].split("\n## Template ", 1)[0]
                self.assertIn("\n### Native v3 gate drafts\n", section)

    def test_no_unshipped_lint_directives(self):
        forbidden = re.compile(r"\bRELAY_LINT\b|Stop on a hand-authored governing relay lint error")
        texts = self.shipped_text_files()
        texts["README.md"] = self.canonical_text("README.md")
        findings = [(where, number, line) for where, text in texts.items()
                    for number, line in enumerate(text.splitlines(), 1) if forbidden.search(line)]
        self.assertEqual(findings, [], "unshipped hand-authored lint directive")
