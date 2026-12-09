"""Check that the Git and PreToolUse stand-ins model the shipped act command."""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import time
import unittest
from unittest.mock import patch

from adapters import authority_hooks, pre_tool_use
from adapters.tests import test_authority_hooks, test_pre_tool_use
from relay_engine import act_cli, api_client, guardrail
from relay_engine.adt_cli import main


class ActContractTests(unittest.TestCase):
    # GitHookTests.test_lookup_forms labels this reply as a fault.
    MALFORMED_PAIRS = frozenset({(0, "seat")})

    def fixture_reply_pairs(self):
        pairs = {(0, test_authority_hooks.ALLOW["outcome"])}  # Git fixture default.
        git_fixture = test_authority_hooks.GitHookTests
        pre_fixture = test_pre_tool_use.Fixture
        git_original, pre_original = git_fixture.reply, pre_fixture.reply

        def record(status, row):
            if type(status) is int and isinstance(row, dict) and "outcome" in row:
                pairs.add((status, row["outcome"]))

        def git_reply(fixture, status, row, **hosts):
            record(status, row)
            for reply in hosts.values():
                record(*reply)
            return git_original(fixture, status, row, **hosts)

        def pre_reply(fixture, status, row):
            record(status, row)
            return pre_original(fixture, status, row)

        # Collect inputs from the unchanged suites, including loops and host overrides.
        loader = unittest.TestLoader()
        suite = unittest.TestSuite(loader.loadTestsFromModule(module) for module in
                                  (test_authority_hooks, test_pre_tool_use))
        log = io.StringIO()
        with patch.object(git_fixture, "reply", git_reply), patch.object(pre_fixture, "reply", pre_reply):
            result = unittest.TextTestRunner(stream=log).run(suite)
        self.assertTrue(result.wasSuccessful(), log.getvalue())
        self.assertEqual(result.skipped, [], log.getvalue())
        self.assertGreater(result.testsRun, 0)
        return pairs

    def check_exit_pairs(self, pairs, exits, malformed):
        protocol = {(status, outcome) for outcome, status in exits.items()}
        self.assertFalse(pairs - protocol - malformed, "unclassified stand-in reply")
        self.assertFalse(malformed & protocol, "malformed reply present in act._EXITS")
        self.assertFalse(malformed - pairs, "malformed reply not covered by a stand-in")

    def test_exit_pairs(self):
        self.check_exit_pairs(self.fixture_reply_pairs(), act_cli._EXITS, self.MALFORMED_PAIRS)

    def hook_argument_lists(self):
        """Capture each command at the hook's launch boundary, without running it."""
        host, session = "codex", "contract-session"
        who = authority_hooks.Who("none", host, session)
        seated = authority_hooks.Who("seat", host, session, "contract-seat", "fixture.implementer")
        home, checkout = Path.cwd(), str(Path.cwd())
        ref, head = "refs/heads/topic", "a" * 40
        push = guardrail.Match("protected-push", ref=ref)
        unparsed = guardrail.Match("protected-push")
        merge = guardrail.Match("pr-merge", repository="fixture/project", pr=41, head=head)
        deadline = authority_hooks.Deadline(time.monotonic(), 60)

        def git_ask(effect, **kwargs):
            authority_hooks._ask(home, deadline, effect, ref, host, session, **kwargs)

        def pre_ask(person, row, action, cwd=checkout):
            pre_tool_use._ask(person, row, action, cwd, home, {}, deadline)

        # Only the separate target measurement is synthetic here.
        cases = {
            "git commit with record": lambda: git_ask("commit", seat=seated.seat_id, head=head),
            "git commit without record": lambda: git_ask("commit", head=head),
            "git lookup": lambda: git_ask("lookup"),
            "pre lookup": lambda: pre_ask(who, push, "lookup"),
            "pre lookup empty ref": lambda: pre_ask(who, unparsed, "lookup"),
            "pre lookup empty checkout": lambda: pre_ask(who, push, "lookup", ""),
            "pre lookup both empty": lambda: pre_ask(who, unparsed, "lookup", ""),
            "pre merge without record": lambda: pre_ask(who, merge, "probe-merge"),
            "pre merge with record": lambda: pre_ask(seated, merge, "ask-seat"),
        }
        lists = {}
        with patch.object(pre_tool_use, "read_target", return_value="main"):
            for name, ask in cases.items():
                with patch.object(authority_hooks, "run_act") as launch:
                    ask()
                launch.assert_called_once()
                (argv,), kwargs = launch.call_args
                lists[name] = [*argv, "--deadline-ms", str(kwargs["deadline_ms"])]
        return lists

    def check_arguments(self, argv, parser_module=act_cli):
        # Run the real parser and argument validation. Stop at the API boundary.
        out, err = io.StringIO(), io.StringIO()
        refusal = api_client.LocalRefusal("ready_file_invalid")
        with redirect_stdout(out), redirect_stderr(err), patch.object(
            parser_module, "_connect", side_effect=refusal
        ) as connect:
            code = main(["act", *argv], groups=(parser_module.act_group(self.fail),))
        self.assertEqual(err.getvalue(), "")
        self.assertEqual((code, json.loads(out.getvalue())["outcome"]), (4, "unavailable"), argv)
        connect.assert_called_once()

    def test_hook_arguments(self):
        for name, argv in self.hook_argument_lists().items():
            with self.subTest(name=name):
                self.check_arguments(argv)
