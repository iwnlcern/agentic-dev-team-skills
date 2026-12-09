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
