"""The macOS operator runner never uses live authentication in these tests."""

import json
import os
import pty
import select
import signal
import subprocess
import textwrap
import time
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

    def test_unmark_requires_the_exact_refusal_for_this_job(self):
        job = '019a7850-0000-7000-8000-000000000001'
        expected = f'No completed restore offers to put back the 2.9.7 folders for job {job}.'.encode()
        for stdout in (b'Store busy.', expected.replace(b'0001.', b'0002.'), expected):
            with self.subTest(stdout=stdout):
                run = mock.Mock(return_value=subprocess.CompletedProcess((), 1, stdout=stdout))
                step = self.session(run).act('store', 'unmark', job, '--store-root', '/fixture')
                self.assertEqual(run.call_args.kwargs['observe_line'], expected)
                if stdout == expected:
                    self.assertEqual(step.observed, {'diagnostic': 'store-unmark-no-offer', 'job': job})
                else:
                    self.assertIsInstance(step.observed, str)

    def test_unmark_observer_displays_the_line_before_stub_exits(self):
        from release_stage_r import operator_acts

        job = '019a7850-0000-7000-8000-000000000001'
        line = f'No completed restore offers to put back the 2.9.7 folders for job {job}.'
        tools = self.home / 'tools'
        tools.mkdir()
        released, result = self.home / 'release-stub', self.home / 'result'
        (tools / 'adt').write_text(textwrap.dedent(f"""
            import os, sys, time
            from pathlib import Path
            assert os.tcgetpgrp(0) == os.getpgrp()
            print({line!r}, flush=True)
            while not Path({str(released)!r}).exists():
                time.sleep(0.02)
            sys.exit(1)
        """))
        pid, tty = pty.fork()
        if pid == 0:
            try:
                with mock.patch.object(operator_acts, 'ACT_TIMEOUT', 4):
                    step = operator_acts.Session(self.home).act('store', 'unmark', job)
                result.write_text(json.dumps({'exit': step.exit, 'observed': step.observed}))
            finally:
                os._exit(0)
        try:
            observed = bytearray()
            deadline = time.monotonic() + 2
            while line.encode() not in observed:
                left = max(0, deadline - time.monotonic())
                self.assertTrue(select.select([tty], [], [], left)[0], 'stub stdout was hidden')
                self.assertTrue(chunk := os.read(tty, 4096))
                observed.extend(chunk)
            self.assertFalse(result.exists(), 'the stub had already exited')
        finally:
            released.touch()
            deadline = time.monotonic() + 5
            while os.waitpid(pid, os.WNOHANG)[0] != pid:
                if time.monotonic() >= deadline:
                    os.kill(pid, signal.SIGTERM)
                    os.waitpid(pid, 0)
                    break
                time.sleep(0.02)
            os.close(tty)
        self.assertEqual(json.loads(result.read_text()), {'exit': 1, 'observed': {
            'diagnostic': 'store-unmark-no-offer', 'job': job,
        }})

    def test_operator_acts_is_separate_and_writes_one_result(self):
        from release_stage_r import operator_acts, rows
        from release_stage_r.migration import REAL_ROOT_INPUT
        held = [rows.RowResult('R10', 'held', (), (REAL_ROOT_INPUT,))]
        with mock.patch.object(operator_acts, 'has_terminal', return_value=True), \
             mock.patch.object(operator_acts, 'run_rows', return_value=held), \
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

    def test_command_refuses_no_terminal_before_any_act_or_file(self):
        from release_stage_r import operator_acts
        with mock.patch.object(self.runner.sys, 'platform', 'darwin'), \
             mock.patch.object(operator_acts, 'has_terminal', return_value=False), \
             mock.patch.object(operator_acts, 'Session') as session:
            code, out, errors = self.call('operator-acts')
        self.assertEqual(code, 2)
        self.assertIn('operator terminal required', errors)
        self.assertFalse(out.exists())
        session.assert_not_called()

    def test_all_and_full_do_not_dispatch_operator_acts(self):
        from release_stage_r import operator_acts
        with mock.patch.object(self.runner, '_run_host', return_value=2) as host, \
             mock.patch.object(self.runner, '_run_operator_acts') as operator, \
             mock.patch.object(operator_acts, 'Session') as session:
            self.assertEqual(self.call('all', name='all')[0], 1)
            self.assertEqual(self.call('full', name='full')[0], 2)
        self.assertEqual(host.call_count, 2)
        operator.assert_not_called()
        session.assert_not_called()

    def test_timeout_reaps_child_if_group_kill_is_denied(self):
        from release_stage_r import operator_acts
        child = mock.Mock(pid=2001)
        child.wait.side_effect = [subprocess.TimeoutExpired(('stub',), 1), -signal.SIGTERM]
        original_open = os.open

        def fake_terminal(path, flags, *args, **kwargs):
            return original_open(os.devnull if path == '/dev/tty' else path, flags, *args, **kwargs)

        with mock.patch.object(operator_acts.os, 'open', side_effect=fake_terminal), \
             mock.patch.object(operator_acts.os, 'tcgetpgrp', return_value=os.getpgrp()), \
             mock.patch.object(operator_acts, '_foreground') as foreground, \
             mock.patch.object(operator_acts.subprocess, 'Popen', return_value=child), \
             mock.patch.object(operator_acts.os, 'killpg', side_effect=[None, PermissionError()]) as kill:
            step = operator_acts.Session(self.home, terminal=lambda: True).act(
                'store', 'migrate', 'continue', 'fixture')
        self.assertEqual(step.exit, 124)
        self.assertIn('timed out', step.observed)
        self.assertEqual(kill.call_args_list, [mock.call(child.pid, signal.SIGTERM),
                                              mock.call(child.pid, signal.SIGKILL)])
        self.assertEqual(child.wait.call_count, 2)
        self.assertEqual(foreground.call_args.args[-1], os.getpgrp())

    def test_timeout_reaps_the_foreground_act_and_its_grandchild(self):
        from release_stage_r import operator_acts
        tools = self.home / 'tools'
        tools.mkdir()
        pids = self.home / 'owned-pids'
        result = self.home / 'operator-result'
        checked = self.home / 'parent-checked'
        (tools / 'adt').write_text(textwrap.dedent(f"""
            import os, signal, time
            from pathlib import Path
            foreground = os.tcgetpgrp(0) == os.getpgrp()
            ready, notify = os.pipe()
            child = os.fork()
            if child == 0:
                os.close(ready)
                signal.signal(signal.SIGTERM, signal.SIG_IGN)
                os.write(notify, b'1')
                while True:
                    signal.pause()
            os.close(notify)
            os.read(ready, 1)
            Path({str(pids)!r}).write_text(f'{{os.getpid()}} {{child}} {{int(foreground)}}')
            while True:
                signal.pause()
        """))
        pid, tty = pty.fork()
        if pid == 0:
            try:
                with mock.patch.object(operator_acts, 'ACT_TIMEOUT', 1):
                    step = operator_acts.Session(self.home).act('store', 'migrate', 'continue', 'fixture')
                restored = os.tcgetpgrp(0) == os.getpgrp()
                pending = result.with_suffix('.pending')
                pending.write_text(f'{step.exit} {int(restored)}')
                pending.replace(result)
                while not checked.exists():
                    time.sleep(0.02)
            finally:
                os._exit(0)

        deadline = time.monotonic() + 8
        owned = ()
        reaped = False
        try:
            while time.monotonic() < deadline and not result.exists():
                if os.waitpid(pid, os.WNOHANG)[0] == pid:
                    reaped = True
                    break
                time.sleep(0.02)
            if pids.exists():
                child, grandchild, foreground = (int(field) for field in pids.read_text().split())
                owned = (child, grandchild)
            self.assertTrue(result.exists(), 'the act runner did not return')
            self.assertTrue(owned, 'the stub did not start both processes')
            self.assertEqual(foreground, 1, 'the stub did not own the original terminal')
            self.assertEqual(result.read_text(), '124 1', 'timeout did not restore foreground ownership')
            deadline = time.monotonic() + 2
            while any(_running(process) for process in owned) and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertFalse([process for process in owned if _running(process)], 'act process survived timeout')
        finally:
            for process in owned:
                if _running(process):
                    try:
                        os.kill(process, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
            if not reaped:
                checked.touch()
                deadline = time.monotonic() + 1
                while time.monotonic() < deadline:
                    if os.waitpid(pid, os.WNOHANG)[0] == pid:
                        break
                    time.sleep(0.02)
                else:
                    os.kill(pid, signal.SIGKILL)
                    os.waitpid(pid, 0)
            os.close(tty)


def _running(pid):
    state = subprocess.run(['ps', '-o', 'stat=', '-p', str(pid)], check=False, capture_output=True, text=True)
    return bool(state.stdout.strip()) and not state.stdout.strip().startswith('Z')
