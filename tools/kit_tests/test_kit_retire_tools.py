"""Retire-tools (PL-v3-kit-retire-tools r3): the plugins stop shipping the old linter, its fixtures and two self-tests."""

from __future__ import annotations

import importlib.util
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


TOOLS = Path(__file__).resolve().parents[1]
ROOT = TOOLS.parent
PLUGINS = ROOT / "plugins"
TIERS = ("adt-pair", "adt-orchestrator", "adt-master")
RETIRED = ("relay-lint.py", "check-relay-lint-fixtures.py", "check-timestamp-drift.py", "relay-lint-fixtures", "xrootfixgen.py")
OLD_PATH = re.compile(r"relay-lint\.py|relay-lint-fixtures|check-relay-lint-fixtures|check-timestamp-drift")
ADAPTER_SMOKE = "tools/adapters/claude-code/test-adapter.sh"
# C9: statements of the shipped Adapter smoke that write a stub named relay-lint.py, with their expected count.
DECOY_STATEMENTS = {
    '      > "$prefix/relay-lint.py"': 1,
    '    > "$legacy/relay-lint.py"': 1,
    '  chmod +x "$legacy/relay-lint.py"': 1,
    '  > "$confroot_home/.agents/skills/tools/relay-lint.py"': 1,
}
# The coherence check's role and address pairs, pinned here so that the battery's loop cannot shrink silently.
VOCABULARY_ADDRESSES = {
    "t-x.master-planner",
    "t-x.master-reviewer",
    "t-x.domain-planner",
    "t-x.domain-reviewer",
    "t-x.pair-planner",
    "t-x.pair-implementer",
    "t-x.planner",
}


def load_tool(name):
    spec = importlib.util.spec_from_file_location(name, TOOLS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    with patch.object(sys, "path", [str(TOOLS), *sys.path]):
        spec.loader.exec_module(module)
    return module


CHECKER = load_tool("check-generate-plugins")
GENERATOR = load_tool("generate-plugins")


def old_linter_lines(tier_root: Path) -> list[str]:
    """Lines of a tier that name an old-linter path, outside C9's decoy statements and their counts."""
    found = []
    for path in sorted(tier_root.rglob("*")):
        if not path.is_file() or path.suffix == ".png":
            continue
        relative = path.relative_to(tier_root).as_posix()
        text = path.read_text(encoding="utf-8")
        allowed = dict(DECOY_STATEMENTS) if relative == ADAPTER_SMOKE else {}
        for number, line in enumerate(text.splitlines(), 1):
            if not OLD_PATH.search(line):
                continue
            if allowed.get(line, 0) > 0:
                allowed[line] -= 1
                continue
            found.append(f"{relative}:{number}: {line.strip()}")
        found += [f"{relative}: decoy statement missing: {line.strip()}" for line, left in allowed.items() if left]
    return found


class Recorder:
    """Records the argv and exit of every subprocess.run call while the battery runs."""

    def __init__(self):
        self.calls: list[tuple[list[str], int]] = []
        self.real = subprocess.run

    def __call__(self, argv, *args, **kwargs):
        result = self.real(argv, *args, **kwargs)
        self.calls.append(([str(part) for part in argv], result.returncode))
        return result

    def engine_lints(self):
        return [(argv, code) for argv, code in self.calls if len(argv) > 2 and argv[1].endswith("/tools/relay") and argv[2] == "lint"]

    def old_linter_runs(self):
        return [argv for argv, _ in self.calls if any(OLD_PATH.search(part) for part in argv)]


class BatteryCase(unittest.TestCase):
    """One cold install of every tier, shared by the battery tests of this module."""

    @classmethod
    def setUpClass(cls):
        cls.temp = Path(tempfile.mkdtemp(prefix="kit-retire-tools-"))
        cls.cold = Recorder()
        with patch.object(CHECKER.subprocess, "run", cls.cold):
            cls.installations = CHECKER.check_cold_install(cls.temp / "cold")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.temp)

    def coherence(self, label):
        """Run the protocol coherence check on fresh scratch folders; return its recorder."""
        for scratch in self.installations.values():
            shutil.rmtree(scratch / "acceptance-relays", ignore_errors=True)
        base = self.temp / f"coherence-{label}"
        base.mkdir()
        recorder = Recorder()
        with patch.object(CHECKER.subprocess, "run", recorder):
            CHECKER.check_protocol_linter_coherence(self.installations, base)
        return recorder

    @staticmethod
    def from_address(argv):
        relay = Path(argv[-1]).read_text(encoding="utf-8")
        return re.search(r"(?m)^FROM: (\S+)$", relay)[1]


class TestRetiredToolsNotShipped(unittest.TestCase):
    def test_retired_tools_not_shipped(self):
        self.assertEqual(set(GENERATOR.TOOLS_SET), set(CHECKER.LOCKED_TOOLS_SET))
        self.assertEqual(set(GENERATOR.TOOLS_SET), {"adapters"})
        for tier in TIERS:
            with self.subTest(tier=tier):
                for member in RETIRED:
                    self.assertFalse((PLUGINS / tier / "tools" / member).exists(), member)
                for sentinels in CHECKER.EXACT_INVENTORY_SENTINELS.values():
                    self.assertFalse({f"tools/{member}" for member in RETIRED} & sentinels)
                self.assertEqual(old_linter_lines(PLUGINS / tier), [])

    def test_retired_tools_scan_control(self):
        with tempfile.TemporaryDirectory() as temporary:
            tier = Path(temporary) / "tier"
            smoke = tier / ADAPTER_SMOKE
            smoke.parent.mkdir(parents=True)
            shipped = (PLUGINS / "adt-pair" / ADAPTER_SMOKE).read_text(encoding="utf-8")
            smoke.write_text(shipped, encoding="utf-8")
            self.assertEqual(old_linter_lines(tier), [])
            smoke.write_text(shipped + 'cat "$ROOT/tools/relay-lint-fixtures/claude/A1-valid-audit.md"\n', encoding="utf-8")
            self.assertEqual(len(old_linter_lines(tier)), 1)


class TestAgentsMd(unittest.TestCase):
    def test_agents_md_names_relay_lint(self):
        text = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
        self.assertIn("`tools/relay lint <file>`", text)
        self.assertIn("`tools/TESTING.md`", text)
        self_tests = [line for line in text.splitlines() if line.startswith("- Self-tests")]
        self.assertEqual(len(self_tests), 1)
        self.assertIn("`tools/TESTING.md`", self_tests[0])
        for retired in ("relay-lint.py", "check-relay-lint-fixtures", "check-timestamp-drift", "check-fixture-readme-census"):
            self.assertNotIn(retired, text)


class TestColdInstall(BatteryCase):
    def test_cold_install_without_linter(self):
        self.assertEqual(set(self.installations), set(TIERS))
        for tier, scratch in self.installations.items():
            with self.subTest(tier=tier):
                for member in RETIRED:
                    self.assertFalse((scratch / "tools" / member).exists(), member)
                lints = [(argv, code) for argv, code in self.cold.engine_lints() if argv[1] == str(scratch / "tools" / "relay")]
                self.assertEqual(sorted(code for _, code in lints), [0, 1], lints)
                self.assertTrue(any(argv[:3] == [CHECKER.PYTHON, str(scratch / "tools" / "relay"), "version"] for argv, _ in self.cold.calls))

    def cold_lint_codes(self, recorder, scratch):
        return sorted(code for argv, code in recorder.engine_lints() if argv[1] == str(scratch / "tools" / "relay"))

    def test_cold_install_control_witness_removed(self):
        recorder = Recorder()
        with patch.object(CHECKER, "check_engine_lint_witness", lambda *args: None), \
                patch.object(CHECKER.subprocess, "run", recorder):
            installations = CHECKER.check_cold_install(self.temp / "cold-no-witness")
        for scratch in installations.values():
            self.assertNotEqual(self.cold_lint_codes(recorder, scratch), [0, 1])

    def test_cold_install_control_wrong_triad_fails(self):
        with patch.object(CHECKER, "KIT_VERSION", "0.0.0-not-this-kit"), self.assertRaises(AssertionError) as caught:
            CHECKER.check_cold_install(self.temp / "cold-wrong-triad")
        self.assertIn("cold-install relay version triad differs", str(caught.exception))

    def test_cold_install_control_header_kept_is_seen(self):
        scratch = self.installations["adt-pair"]
        real = CHECKER.run_engine_lint

        def lint_full_copy(scratch, relay, empty_cwd):
            full = relay.with_name(relay.name.replace("witness-missing-", "witness-"))
            return real(scratch, full, empty_cwd)

        empty = self.temp / "empty-header-kept"
        empty.mkdir()
        with patch.object(CHECKER, "run_engine_lint", lint_full_copy), self.assertRaises(AssertionError) as caught:
            CHECKER.check_engine_lint_witness("adt-pair", scratch, empty, self.temp / "witness-header-kept")
        self.assertIn("accepted a relay without EVIDENCE_TARGET", str(caught.exception))

    def test_battery_runs_no_old_linter(self):
        self.assertEqual(self.cold.old_linter_runs(), [])
        self.assertEqual(self.coherence("no-old").old_linter_runs(), [])

    def test_battery_control_old_loop_restored_is_seen(self):
        recorder = Recorder()

        def old_loop(scratch, relay, empty_cwd):
            # A stub of the old loop: it records the argv the old loop ran and starts no process.
            argv = [CHECKER.PYTHON, str(scratch / "tools" / "relay-lint.py"), str(relay)]
            recorder.calls.append((argv, 1))
            return subprocess.CompletedProcess(argv, 1, "", "old-linter stub")

        for scratch in self.installations.values():
            shutil.rmtree(scratch / "acceptance-relays", ignore_errors=True)
        base = self.temp / "coherence-old-loop-record"
        base.mkdir()
        with patch.object(CHECKER, "run_engine_lint", old_loop), patch.object(CHECKER.subprocess, "run", recorder):
            with self.assertRaises(AssertionError):
                CHECKER.check_protocol_linter_coherence(self.installations, base)
        self.assertNotEqual(recorder.old_linter_runs(), [])


class TestCoherence(BatteryCase):
    def test_coherence_lints_every_role_address(self):
        lints = self.coherence("pairs").engine_lints()
        for tier, scratch in self.installations.items():
            with self.subTest(tier=tier):
                mine = [(argv, code) for argv, code in lints if argv[1] == str(scratch / "tools" / "relay")]
                self.assertEqual({self.from_address(argv) for argv, _ in mine}, VOCABULARY_ADDRESSES)
                self.assertEqual(len(mine), len(VOCABULARY_ADDRESSES))
                self.assertEqual({code for _, code in mine}, {0})

    def test_coherence_control_refused_address_fails(self):
        real = CHECKER.relay_text

        def refused(role, address):
            return real(role, "t-x.not-a-role" if address == "t-x.planner" else address)

        with patch.object(CHECKER, "relay_text", refused), self.assertRaises(AssertionError):
            self.coherence("refused")

    def test_coherence_control_dropped_pair_is_seen(self):
        with patch.object(CHECKER, "VOCABULARY", CHECKER.VOCABULARY[:-1]):
            lints = self.coherence("dropped").engine_lints()
        linted = {self.from_address(argv) for argv, _ in lints}
        self.assertEqual(VOCABULARY_ADDRESSES - linted, {"t-x.planner"})


if __name__ == "__main__":
    unittest.main()
