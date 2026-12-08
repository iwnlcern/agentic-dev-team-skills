"""Keep the Kit requirements in step with the CLI and the test entry point."""

from __future__ import annotations

import ast
from pathlib import Path, PurePosixPath
import re
import unittest


ROOT = Path(__file__).resolve().parents[2]


def requirement_items(readme: str) -> list[str]:
    section = re.split(r"^## ", readme, flags=re.MULTILINE)
    requirements = next((part for part in section if part.startswith("Requirements\n")), "")
    return re.findall(r"^- .*?(?=^- |\Z)", requirements, re.MULTILINE | re.DOTALL)


class TestKitRequirements(unittest.TestCase):
    def check_git_floor(self, readme: str, agents: str) -> None:
        git_items = [
            item.splitlines()[0] for item in requirement_items(readme)
            if item.startswith("- **Git ")
        ]
        self.assertEqual(len(git_items), 1, "README Requirements must have one Git item")
        git_floor = re.search(r"\*\*Git (\d+\.\d+) or newer\*\*", git_items[0])
        self.assertIsNotNone(git_floor, "README must state a minimum Git version")
        engine_entries = re.findall(r"^- Engine test suite,.*$", agents, re.MULTILINE)
        self.assertEqual(len(engine_entries), 1, "AGENTS.md must have one engine suite entry")
        engine_floor = re.search(r"\bGit (\d+\.\d+) or newer\b", engine_entries[0])
        self.assertIsNotNone(engine_floor, "AGENTS.md must state a minimum Git version")
        self.assertEqual(engine_floor[1], git_floor[1], "Git floors differ")
        self.assertEqual(git_floor[1], "2.47")

    def notification_lines(self, source: str) -> list[str]:
        module = ast.parse(source)
        maps = [
            node.value for node in module.body
            if isinstance(node, ast.Assign)
            and any(isinstance(target, ast.Name) and target.id == "_HOST_NOTIFIERS"
                    for target in node.targets)
        ]
        self.assertEqual(len(maps), 1, "Missing or duplicate host notifier mapping")
        self.assertIsInstance(maps[0], ast.Dict, "Host notifier mapping must be a literal")
        mapping = ast.literal_eval(maps[0])
        self.assertEqual(len(mapping), 2, "Host notifier mapping must have two paths")
        self.assertTrue(
            all(isinstance(path, str) and PurePosixPath(path).is_absolute()
                and PurePosixPath(path).name == name for name, path in mapping.items()),
            "Host notifier mapping must name each tool at its absolute path",
        )

        choices = [
            node for node in module.body
            if isinstance(node, ast.FunctionDef) and node.name == "_builtin_notifier"
        ]
        self.assertEqual(len(choices), 1, "Missing or duplicate built-in notifier choice")
        [choice] = choices
        self.assertEqual(len(choice.body), 1)
        [return_node] = choice.body
        self.assertIsInstance(return_node, ast.Return)
        selection = return_node.value
        self.assertIsInstance(selection, ast.IfExp)
        self.assertEqual(ast.unparse(selection.test), "sys.platform == 'darwin'")
        mac, linux = (ast.literal_eval(node) for node in (selection.body, selection.orelse))
        self.assertEqual(set(mapping), {mac, linux})
        return [
            "- **Desktop notifications are optional.** "
            "`adt engine serve` attempts them only when started with `--bridge-port`, "
            "and serves without them otherwise.",
            f"  - macOS: the built-in `{mac}` at `{mapping[mac]}`, or a "
            "`terminal-notifier` named with `--terminal-notifier PATH`.",
            f"  - Linux: `{linux}` at `{mapping[linux]}`, with a desktop "
            "notification service running to show it.",
            "  - Other operating systems: `adt engine serve` serves without notifications.",
        ]

    def check_notifications(self, readme: str, source: str) -> None:
        expected = self.notification_lines(source)
        items = [item for item in requirement_items(readme) if "notification" in item.lower()]
        self.assertEqual(len(items), 1, "README Requirements must have one notification item")
        self.assertEqual(items[0].rstrip("\n").splitlines(), expected)

    def test_git_floor_lines(self):
        self.check_git_floor(
            (ROOT / "README.md").read_text(encoding="utf-8"),
            (ROOT / "AGENTS.md").read_text(encoding="utf-8"),
        )

    def test_git_floor_controls(self):
        python_only = "## Requirements\n\n- **Python 3.11 or newer**\n"
        readme = python_only + "- **Git 2.47 or newer**\n"
        agents = "- Engine test suite, contributor entry point (Git 2.47 or newer): command\n"
        self.check_git_floor(readme, agents)
        with self.assertRaisesRegex(AssertionError, "one Git item"):
            self.check_git_floor(python_only, agents)
        with self.assertRaisesRegex(AssertionError, "Git floors differ"):
            self.check_git_floor(readme, agents.replace("2.47", "2.46"))

    def test_notification_requirement_line(self):
        self.check_notifications(
            (ROOT / "README.md").read_text(encoding="utf-8"),
            (ROOT / "tools/adt").read_text(encoding="utf-8"),
        )

    def test_notification_controls(self):
        source = (ROOT / "tools/adt").read_text(encoding="utf-8")
        lines = self.notification_lines(source)
        heading = "## Requirements\n\n- **Python 3.11 or newer**\n"

        def readme(item: list[str]) -> str:
            return heading + "\n".join(item) + "\n"

        self.check_notifications(readme(lines), source)
        mac_path, linux_path = [re.search(r"`(/[^\x60]+)`", line)[1] for line in lines[1:3]]
        with self.assertRaisesRegex(AssertionError, "one notification item"):
            self.check_notifications(readme([]), source)
        mutations = {
            "reverse bridge condition": [
                lines[0].replace("only when started with", "even without"), *lines[1:],
            ],
            "swap paths": [
                lines[0], lines[1].replace(mac_path, linux_path),
                lines[2].replace(linux_path, mac_path), lines[3],
            ],
            "deny Linux service requirement": [
                *lines[:2], lines[2].replace("with a desktop", "even without a desktop"), lines[3],
            ],
            "show notifications on other operating systems": [
                *lines[:3], lines[3].replace("serves without notifications", "shows notifications"),
            ],
            **{
                f"add architecture to line {i + 1}": [
                    *lines[:i], line.removesuffix(".") + " on Apple silicon.", *lines[i + 1:],
                ]
                for i, line in enumerate(lines)
            },
        }
        for control, mutated in mutations.items():
            with self.subTest(control=control), self.assertRaises(AssertionError):
                self.check_notifications(readme(mutated), source)
        no_mapping = re.sub(r"^_HOST_NOTIFIERS = .*\n", "", source, flags=re.MULTILINE)
        with self.assertRaisesRegex(AssertionError, "Missing or duplicate host notifier mapping"):
            self.check_notifications(readme(lines), no_mapping)
