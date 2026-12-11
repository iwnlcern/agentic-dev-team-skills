"""Kit v3 K6: provision one team at a time, from the seat that owns it."""

import re

from test_kit_stage_a import KitTreeCase, _section


ISSUE = "adt seat issue SEAT_ADDRESS --skill PLUGIN:SKILL --boot RELAY_ID"
BOOT = "File one boot relay addressed only to"
OWN = "Issue seats only in your own team."
ROLE_MAP = (
    "Orchestrated teams use `adt-orchestrator:<role skill>`.",
    "Standalone pairs use `adt-pair:<role skill>`.",
    "Master-tier teams use `adt-master:<role skill>`.",
)
FLOWS = (
    ("orchestrator-planner", "## Init directive", "orchestrator-planner", "orchestrator-reviewer"),
    ("master-planner", "## Provision the team", "master-planner", "master-reviewer"),
    ("domain-planner", "## Provision the team", "domain-planner", "domain-reviewer"),
    ("pair-planner", "## Orchestrated delivery", "planner", "implementer"),
    ("pair-planner", "## Standalone pair (no orchestrator)", "planner", "implementer"),
)
BEFORE_GUARD = "Until Authority's guard is built, an agent already working as another seat is not stopped from running `adt seat claim`."
LIMITATIONS = (
    "After a top planner's window dies without signing out, a new session cannot take its seat until you unseat the dead one, on the page or at the terminal, or replace its key with `adt seat replace-top`.",
    "A project whose creation was finished by a restore, with no claim, has no team and no top planner until a session claims one.",
    "A new project's first team at pair, domain or master level has no reviewer by default: each of its design and plan claims waits in your queue as a verification item 15 minutes after its review is requested, which you can waive there, and each of its pull requests waits for your go-ahead, which you can give without review."
    "\n   In an existing project the service can also use the project's sole eligible orchestrator reviewer, even in another team.",
    BEFORE_GUARD,
    "Any program running as your account can read a seat's key file, an agent included.",
)
# R1's raisers make the old "no way to assign one or waive" limit false.
NO_REVIEWER_LINE = (
    "If there is none, the team's design and plan claims wait in the operator's queue as verification items "
    "the operator can waive, and its pull requests wait for the operator's go-ahead; tell the operator."
)
STANDALONE_NO_REVIEWER = (
    "Its design and plan claims wait in the operator's queue as verification items "
    "the operator can waive, and its pull requests wait for the operator's go-ahead; tell the operator."
)
OLD_NO_WAY = re.compile(r"no way to assign (?:one|it a reviewer) or waive")
NO_REVIEWER_ROLES = {"pair-planner": 1, "domain-planner": 1, "master-planner": 1}


class TestFirstProject(KitTreeCase):
    def check_flow(self, text, role, seat):
        steps = (
            f"`adt seat claim {role} --project NAME --team TEAM [--parent TEAM]`",
            "`adt connect --key PATH`",
            f"{BOOT} your team's `{seat}`.",
            f"`{ISSUE}`",
            "Give the operator the printed boot-file path.",
        )
        for step in steps:
            self.assertIn(step, text)
        positions = [text.index(step) for step in steps]
        self.assertEqual(positions, sorted(positions), "Provisioning steps are out of order")
        self.assertIn(OWN, text)
        self.assertEqual(text.count(BOOT), 1)
        self.assertEqual(text.count("`" + ISSUE + "`"), 1)

    def check_readme(self, text):
        headings = re.findall(r"^## (.+)$", text, re.MULTILINE)
        self.assertIn("Start your first project", headings)
        self.assertEqual(headings[headings.index("Usage") + 1], "Start your first project")
        section = _section(text, "## Start your first project")
        _, _, limits = section.partition("\n### Limits\n")
        numbered = re.findall(r"^\d+\. (.+(?:\n {3}\S[^\n]*)*)$", limits, re.MULTILINE)
        self.assertEqual(numbered, list(LIMITATIONS), "First-project limits differ")
        requirements = _section(text, "## Requirements")
        python_item = next(line for line in requirements.splitlines() if "Python 3.11" in line)
        self.assertIn("`tools/adt`", python_item)
        self.assertIn("`tools/relay`", python_item)

    def test_first_project_texts(self):
        for role, heading, claim, issue in FLOWS:
            path = f"skills/{role}/SKILL.md"
            copies = {path: self.canonical_text(path), **self.installed_texts(path)}
            for where, text in copies.items():
                with self.subTest(where=where, section=heading):
                    self.assertIn(heading + "\n", text)
                    self.check_flow(_section(text, heading), claim, issue)
                    for mapping in ROLE_MAP:
                        self.assertIn(mapping, text)

        with self.subTest(section="Template G"):
            templates = self.canonical_text("skills/orchestrator-planner/handoff-templates.md")
            start = "\n## Template G — BOOT relay for `init`\n"
            end = "\n## Template H "
            self.assertEqual(templates.count(start), 1)
            self.assertEqual(templates.count(end), 1)
            # Template G contains a sample heading inside its code fence.
            template = templates.split(start, 1)[1].split(end, 1)[0]
            self.assertNotIn("boot/", template)
            self.assertIn("TO: <run>.orchestrator-reviewer", template.splitlines())
            self.assertNotIn("<pair>.", template)
            self.assertIn(f"`{ISSUE}`", template)
            self.assertIn("before running", template)
        with self.subTest(section="Managed-root setup"):
            setup = self.canonical_text("skills/sprint-doc-setup/SKILL.md")
            managed = _section(setup, "## Managed-root setup")
            for legacy in ("boot/", "seat declare", "seat register", "relay daemon"):
                self.assertNotIn(legacy, managed)
            self.assertNotIn("boot/", setup)
            claim, connect, issue = ("adt seat claim", "adt connect", "adt seat issue")
            for command in (claim, connect, issue):
                self.assertIn(command, managed)
            self.assertLess(managed.index(claim), managed.index(connect))
            self.assertLess(managed.index(connect), managed.index(issue))
        with self.subTest(section="README guard branch"):
            self.check_readme(self.canonical_text("README.md"))

    def check_no_reviewer_lines(self, role, text):
        lines = text.splitlines()
        self.assertEqual(lines.count(NO_REVIEWER_LINE), NO_REVIEWER_ROLES[role])
        self.assertEqual(lines.count(STANDALONE_NO_REVIEWER), int(role == "pair-planner"))
        self.assertNotRegex(text, OLD_NO_WAY)

    def test_no_reviewer_role_lines(self):
        for role in NO_REVIEWER_ROLES:
            path = f"skills/{role}/SKILL.md"
            copies = {path: self.canonical_text(path), **self.installed_texts(path)}
            if role == "pair-planner":
                variant = "skills/variants/pair-planner/SKILL.md"
                copies[variant] = self.canonical_text(variant)
            for where, text in copies.items():
                with self.subTest(where=where):
                    self.check_no_reviewer_lines(role, text)
        self.assertNotRegex(self.canonical_text("README.md"), OLD_NO_WAY)

    def test_control_rejects_old_no_reviewer_line(self):
        text = self.canonical_text("skills/domain-planner/SKILL.md")
        old = "If there is none, this alpha has no way to assign one or waive the team's claims; tell the operator."
        self.assertEqual(text.count(NO_REVIEWER_LINE), 1)
        with self.assertRaises(AssertionError):
            self.check_no_reviewer_lines("domain-planner", text.replace(NO_REVIEWER_LINE, old))

    def test_control_rejects_connect_before_claim(self):
        path = "skills/orchestrator-planner/SKILL.md"
        section = _section(self.canonical_text(path), "## Init directive")
        lines = section.splitlines()
        claim = next(i for i, line in enumerate(lines) if "adt seat claim " in line)
        connect = next(i for i, line in enumerate(lines) if "adt connect --key PATH" in line)
        self.assertLess(claim, connect)
        lines[claim], lines[connect] = lines[connect], lines[claim]
        with self.assertRaisesRegex(AssertionError, "Provisioning steps are out of order"):
            self.check_flow("\n".join(lines), "orchestrator-planner", "orchestrator-reviewer")

    def test_control_rejects_missing_guard_limit(self):
        readme = self.canonical_text("README.md")
        guard = f"4. {BEFORE_GUARD}\n"
        self.assertEqual(readme.count(guard), 1)
        with self.assertRaisesRegex(AssertionError, "First-project limits differ"):
            self.check_readme(readme.replace(guard, ""))
