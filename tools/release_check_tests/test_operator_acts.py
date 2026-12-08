"""The macOS operator runner never uses live authentication in these tests."""

import subprocess
from pathlib import Path
from unittest import TestCase, mock

import test_stage_r


class OperatorActsTests(TestCase):
    setUp = test_stage_r.StageR.setUp
    call = test_stage_r.StageR.call
    report = test_stage_r.StageR.report

    def session(self, run, *, terminal=True):
        from release_stage_r import operator_acts
        return operator_acts.Session(Path('/candidate'), terminal=lambda: terminal, run=run)

    def test_refused_check_never_runs_the_act(self):
        calls = []

        def checked_cli(argv, **kwargs):
            calls.append(argv)
            if argv[1:5] == ('/candidate/tools/adt', 'store', 'migrate', 'start'):
                return subprocess.CompletedProcess(argv, 1, stdout='', stderr='Check refused')
            self.fail('Attempted a route outside the checked CLI')

        session = self.session(checked_cli)
        step = session.act('store', 'migrate', 'start', '--root', '/fixture')
        self.assertNotEqual(step.exit, 0)
        self.assertIn('store migrate start', step.observed)
        self.assertEqual(len(calls), 1)

    def test_wrong_password_is_a_failed_act_without_retry(self):
        run = mock.Mock(return_value=subprocess.CompletedProcess((), 1, stdout='', stderr='Incorrect password'))
        step = self.session(run).act('store', 'migrate', 'undo', 'job')
        self.assertNotEqual(step.exit, 0)
        self.assertIn('store migrate undo', step.observed)
        run.assert_called_once()

    def test_without_a_terminal_no_checked_command_starts(self):
        run = mock.Mock()
        step = self.session(run, terminal=False).act('store', 'migrate', 'continue', 'job')
        self.assertNotEqual(step.exit, 0)
        self.assertIn('terminal', step.observed)
        run.assert_not_called()

    def test_missing_prompt_fails_with_the_command_and_a_finite_wait(self):
        def silent(argv, *, timeout, **kwargs):
            self.assertGreater(timeout, 0)
            self.assertLessEqual(timeout, 180)
            raise subprocess.TimeoutExpired(argv, timeout)

        step = self.session(silent).act('store', 'migrate', 'continue', 'job')
        self.assertNotEqual(step.exit, 0)
        self.assertIn('store migrate continue', step.observed)
        self.assertIn('timed out', step.observed)

    def test_operator_acts_is_separate_and_writes_one_result(self):
        from release_stage_r import operator_acts
        with mock.patch.object(operator_acts, 'has_terminal', return_value=True), \
             mock.patch.object(self.runner.sys, 'platform', 'darwin'), \
             mock.patch.object(self.runner, '_run_host') as full:
            code, out, _ = self.call('operator-acts')
        self.assertEqual(code, 3)
        full.assert_not_called()
        report = self.report(out)
        self.assertEqual(report['command'], 'operator-acts')
        self.assertEqual(report['exit'], 3)
        self.assertEqual(len(list(out.iterdir())), 1)
        steps = self.runner.step_table(self.runner.REPO)
        self.assertEqual(self.runner.uncovered(self.runner.REPO, steps, self.runner.EXCLUSIONS), [])
        operator_tests = [step for step in steps if
                          "tools/release_check_tests/test_operator_acts.py" in step.covers]
        self.assertEqual(len(operator_tests), 1)
