"""Command boundary witnesses for the two-request Authority lookup."""
import argparse
from contextlib import closing, redirect_stderr, redirect_stdout
import io
import itertools
import json
import os
from pathlib import Path
import re
import runpy
import socket
import subprocess
import tempfile
import threading
import time
import unittest
import uuid
from types import SimpleNamespace
from unittest.mock import patch

from relay_engine import act_cli, act_lookup, api_act, api_client, lifecycle_paths, slips, store_layout
from relay_engine.adt_cli import main
from relay_engine.tests import records_seal, test_api_act, test_api_writer


TOOLS = Path(__file__).resolve().parents[2]
LAUNCHER = TOOLS / 'adt'
BASE_GROUPS = ('console', 'operator', 'engine-run', 'sign-in', 'connect',
               'lint', 'hooks', 'hook', 'seat', 'store', 'authority')
ARGS = '--effect commit --checkout /checkout --ref refs/heads/v3 --host codex --host-session session --no-record'.split()
SEAT = dict(kind='seat', seat_id='seat-id', seat_address='platform.implementer',
            project_id='project-id', project_name='Project')
ALLOW = dict(outcome='allow', code=None, reason=None, unblocker=None, remedy=None,
             slip_id='slip-id', revision='9')
REFUSAL = api_client.ApiErrorValue('E_API_UNAVAILABLE', 'unavailable',
                                  {'kind': 'runtime_not_ready'}, 'try again')


class Stub:
    def __init__(self, probe=SEAT, act=ALLOW):
        self.probe, self.act = probe, act
        self.calls = []
        self.closed = False

    def call(self, operation, args, *, deadline):
        self.calls.append((operation, args, deadline))
        result = {'seat.find': self.probe, 'authority.act': self.act}[operation]
        if isinstance(result, Exception):
            raise result
        return result

    def close(self):
        self.closed = True


class ComponentClient:
    def __init__(self, port):
        self.port = port
        self.handlers = api_act.act_component().handlers
        self.replies = []

    def call(self, operation, args, *, deadline):
        reply = self.handlers[operation](args, None, self.port)
        self.replies.append((operation, reply))
        return reply

    def close(self):
        pass


def line(outcome, code=None, reason=None, unblocker=None, remedy=None, **extra):
    return dict(outcome=outcome, code=code, reason=reason, unblocker=unblocker, remedy=remedy, **extra)


def unavailable(code):
    reason, remedy = slips.unavailable_words(code)
    return line('unavailable', code, reason, None, remedy)


def run_args(*, effect='commit', record=None, session='session', deadline_ms=10000, **other):
    values = dict(effect=effect, seat=record, no_record=record is None,
                  checkout='/checkout', ref='refs/heads/v3', host='codex', host_session=session,
                  deadline_ms=deadline_ms, head=None, pr=None, target=None)
    return argparse.Namespace(**(values | other))


def blocked(exit_code, answer, *, record, lookup=False):
    # The design's hook decision table, independent of the implementation.
    if record:
        return (exit_code, answer.get('outcome')) != (0, 'allow')
    if lookup:
        return not (exit_code == 3 and answer.get('outcome') == 'no-seat'
                    or answer.get('outcome') == 'unavailable'
                    and answer.get('code') in ('no-service', 'connect-refused', 'deadline', 'fault'))
    return (answer.get('outcome') in ('deny', 'held') or answer.get('outcome') == 'unavailable'
            and answer.get('code') in ('seat-found-unavailable', 'unanswerable'))


class ActCommandTests(unittest.TestCase):
    def assert_reply(self, status, stdout, stderr, exit_code, body):
        self.assertEqual((status, stderr), (exit_code, ''))
        self.assertEqual(len(stdout.splitlines()), 1)
        self.assertTrue(stdout.endswith('\n'))
        self.assertEqual(json.loads(stdout), body)

    def invoke(self, stub, args=None, *, connect=None, resolve=lambda path: '/real/.git',
               clock=None, stream=None):
        out = io.StringIO() if stream is None else stream
        err = io.StringIO()
        if clock is None:
            clock = itertools.count(1700000000000, 5).__next__
        with redirect_stderr(err):
            status = act_cli.run_act(args or run_args(), resolve_common_dir=resolve,
                                     connect=connect or (lambda **_: stub), clock_ms=clock, out=out)
        return status, out.getvalue(), err.getvalue()

    def cli(self, argv, stub=None, *, connect=None):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err), patch.object(
                act_cli, '_connect', connect or (lambda **_: stub)):
            code = main(['act', *argv], groups=(act_cli.act_group(lambda path: '/real/.git'),))
        return code, out.getvalue(), err.getvalue()

    def replace_act_function(self, name, original, replacement):
        source = Path(act_cli.__file__).read_text(encoding='utf-8')
        self.assertEqual(source.count(original), 1, original)
        namespace = vars(act_cli).copy()
        exec(compile(source.replace(original, replacement), '<act-cli control>', 'exec'), namespace)
        return patch.object(act_cli, name, namespace[name])

    def test_command_exits(self):
        for outcome, codes in [
            ('deny', ['checkout-unregistered', 'cross-project-commit', 'slip-missing',
                      'slip-invalid', 'lineage-incomplete', 'not-issuer', 'plan-changed',
                      'design-changed', 'verification-objected', 'check-unavailable']),
            ('held', ['project-stopped', 'session-not-current', 'verification-pending']),
        ]:
            for code in codes:
                with self.subTest(code=code):
                    answer = line(outcome, f'authority.{code}', 'test reason', 'operator', 'test remedy')
                    self.assert_reply(*self.invoke(Stub(act=ALLOW | answer)),
                                      1 if outcome == 'deny' else 2, answer)
        self.assert_reply(*self.invoke(Stub()), 0, line('allow'))
        self.assertTrue(blocked(0, {}, record=True))
        self.assert_reply(*self.invoke(Stub(RuntimeError('control'))), 4, unavailable('fault'))
        self.assert_reply(*self.invoke(Stub(REFUSAL)), 4, unavailable('fault'))
        self.assert_reply(*self.invoke(Stub(act=REFUSAL)), 4, unavailable('seat-found-unavailable'))
        self.assert_reply(*self.cli(['--unknown']), 5, line('usage'))
        self.assert_reply(*self.cli([*ARGS, '--unknown']), 5, line('usage'))
        with self.assertRaises(AssertionError):
            self.assert_reply(0, json.dumps(line('allow')) + '\n', 'plain line\n', 0, line('allow'))

    def test_lookup_effect_forms(self):
        held_reason, held_remedy = slips.session_not_current_words('ended', None)
        cases = [
            (dict(kind='no-seat'), 3, line('no-seat')),
            (SEAT, 6, line('seat', seat='platform.implementer', project='Project')),
            (dict(kind='not-current', cause='ended', project_id=None), 2,
             line('held', 'authority.session-not-current', held_reason, 'operator', held_remedy)),
            (dict(kind='unanswerable'), 4, unavailable('unanswerable')),
            (RuntimeError('control'), 4, unavailable('fault')),
        ]
        for probe, code, answer in cases:
            with self.subTest(probe=probe):
                stub = Stub(probe)
                self.assert_reply(*self.invoke(stub, run_args(effect='lookup')), code, answer)
                self.assertEqual([op for op, _, _ in stub.calls], ['seat.find'])
                self.assertTrue(stub.closed)
        for failure, tag in [
            (api_client.LocalRefusal('ready_file_invalid'), 'no-service'),
            (api_client.EndpointUnavailable('not_performed'), 'connect-refused'),
            (TimeoutError(), 'deadline'),
        ]:
            def fail(**_):
                raise failure
            self.assert_reply(*self.invoke(None, run_args(effect='lookup'), connect=fail), 4,
                              unavailable(tag))
        self.assert_reply(*self.invoke(Stub(), run_args(effect='lookup', record='seat-id')),
                          5, line('usage'))
        incomplete = SEAT.copy()
        del incomplete['seat_address']
        self.assert_reply(*self.invoke(Stub(incomplete), run_args(effect='lookup')), 4,
                          unavailable('seat-found-unavailable'))
        class FailsOnce(io.StringIO):
            failed = False
            def write(self, text):
                if not self.failed:
                    self.failed = True
                    raise RuntimeError('control')
                return super().write(text)
        self.assert_reply(*self.invoke(Stub(), run_args(effect='lookup'), stream=FailsOnce()),
                          4, unavailable('seat-found-unavailable'))
        self.assertTrue(blocked(4, unavailable('seat-found-unavailable'), record=False, lookup=True))
        self.assertTrue(blocked(6, cases[1][2], record=False, lookup=True))

        def check_hook(rule, status, answer):
            for operation in ('protected push', 'API write'):
                self.assertTrue(rule(status, answer), operation)

        def lookup_blocks(status, answer):
            return blocked(status, answer, record=False, lookup=True)

        late_fault = unavailable('seat-found-unavailable')
        status, stdout, _ = self.invoke(Stub(), run_args(effect='lookup'), stream=FailsOnce())
        check_hook(lookup_blocks, status, json.loads(stdout))
        with self.assertRaisesRegex(AssertionError, 'protected push'):
            check_hook(lambda status, answer: answer['outcome'] != 'unavailable', status,
                       late_fault)

        with self.replace_act_function('_write_result', "exit_code = _EXITS[answer['outcome']]",
                                       "exit_code = 0 if answer['outcome'] == 'seat' else _EXITS[answer['outcome']]"):
            status, stdout, stderr = self.invoke(Stub(), run_args(effect='lookup'))
        self.assert_reply(status, stdout, stderr, 0, cases[1][2])
        with self.assertRaisesRegex(AssertionError, 'protected push'):
            check_hook(lambda status, answer: status != 0, status, json.loads(stdout))

        class BindingStub(Stub):
            def __init__(self):
                super().__init__()
                self.branch_bindings = []

            def call(self, operation, args, *, deadline):
                if operation == 'authority.act':
                    self.branch_bindings.append(args['effect']['ref'])
                return super().call(operation, args, deadline=deadline)

        def check_no_binding(stub):
            self.assertEqual(stub.branch_bindings, [])
            self.assertEqual([op for op, _, _ in stub.calls], ['seat.find'])

        stub = BindingStub()
        self.invoke(stub, run_args(effect='lookup'))
        check_no_binding(stub)
        with self.replace_act_function('_query', "if args.effect == 'lookup':",
                                       'if False:'):
            mutant = BindingStub()
            self.invoke(mutant, run_args(effect='lookup'))
        self.assertEqual(mutant.branch_bindings, ['refs/heads/v3'])
        with self.assertRaisesRegex(AssertionError, 'Lists differ'):
            check_no_binding(mutant)

    def test_lookup_accepts_empty_checkout_and_ref(self):
        for empty in (('--ref',), ('--checkout',), ('--ref', '--checkout')):
            with self.subTest(empty=empty):
                argv = ARGS.copy()
                argv[1] = 'lookup'
                for flag in empty:
                    argv[argv.index(flag) + 1] = ''
                stub = Stub(dict(kind='no-seat'))
                self.assert_reply(*self.cli(argv, stub), 3, line('no-seat'))
                self.assertEqual([op for op, _, _ in stub.calls], ['seat.find'])

    def test_non_lookup_empty_arguments_and_zero_lookup_deadline_remain_usage(self):
        for effect, flag in itertools.product(('commit', 'pr-merge'), ('--checkout', '--ref')):
            with self.subTest(effect=effect, flag=flag):
                argv = ARGS.copy()
                argv[1] = effect
                argv[argv.index(flag) + 1] = ''
                stub = Stub()
                self.assert_reply(*self.cli(argv, stub), 5, line('usage'))
                self.assertEqual(stub.calls, [])
        argv = ARGS.copy()
        argv[1] = 'lookup'
        stub = Stub()
        self.assert_reply(*self.cli([*argv, '--deadline-ms', '0'], stub), 5, line('usage'))
        self.assertEqual(stub.calls, [])

    def test_no_seat_needs_no_checkout(self):
        def no_resolution(path):
            self.fail('the checkout resolver ran for a no-seat reply')
        for effect in ('commit', 'pr-merge'):
            with self.subTest(effect=effect):
                stub = Stub(dict(kind='no-seat'))
                self.assert_reply(*self.invoke(stub, run_args(effect=effect, checkout='/missing'),
                                  resolve=no_resolution), 3, line('no-seat'))
                self.assertEqual([op for op, _, _ in stub.calls], ['seat.find'])

    def test_no_record_merge_one_command(self):
        args = run_args(effect='pr-merge')
        deny = line('deny', 'authority.slip-missing', 'test reason', 'operator', 'test remedy')
        stub = Stub(act=ALLOW | deny)
        self.assert_reply(*self.invoke(stub, args), 1, deny)
        self.assertEqual([op for op, _, _ in stub.calls], ['seat.find', 'authority.act'])
        self.assertIsNone(stub.calls[0][1]['record_seat_id'])
        self.assertTrue(blocked(1, deny, record=False))
        stub = Stub(act=api_client.EndpointUnavailable('unknown'))
        self.assert_reply(*self.invoke(stub, args), 4, unavailable('seat-found-unavailable'))
        self.assertTrue(blocked(4, unavailable('seat-found-unavailable'), record=False))

    def test_act_target_argument(self):
        def check_target(effect, target, record, expected):
            argv = ARGS.copy()
            argv[1] = effect
            if record:
                argv[-1:] = ['--seat', 'seat-id']
            if target is not None:
                argv += ['--target', target]
            stub = Stub()
            code, stdout, stderr = self.cli(argv, stub)
            self.assertEqual((code, stderr), (6 if effect == 'lookup' else 0, ''))
            self.assertNotIn('target', stub.calls[0][1])
            if effect == 'lookup':
                self.assertEqual(len(stub.calls), 1)
                self.assertEqual(self.cli(argv[:-2], Stub()), (code, stdout, stderr))
            else:
                self.assertEqual(stub.calls[1][1]['effect']['target'], expected)

        for case in [
            ('pr-merge', 'v3', True, 'v3'), ('pr-merge', ' v3 ', False, ' v3 '),
            ('pr-merge', None, False, None), ('pr-merge', '', False, None),
            ('commit', 'v3', False, None), ('lookup', 'v3', False, None),
        ]:
            with self.subTest(case=case):
                check_target(*case)
        with self.replace_act_function('_arguments', '    _host_session(args.host_session)',
                                       "    if args.effect in ('commit', 'lookup') and args.target:\n"
                                       "        raise ValueError('target refused')\n"
                                       '    _host_session(args.host_session)'):
            for effect in ('commit', 'lookup'):
                with self.subTest(refused=effect), self.assertRaisesRegex(AssertionError, r"\(5, ''\)"):
                    check_target(effect, 'v3', False, None)
        with self.replace_act_function('_query', "(args.target or None) if args.effect == 'pr-merge' else None",
                                       'args.target or None'):
            with self.assertRaisesRegex(AssertionError, "'v3' != None"):
                check_target('commit', 'v3', False, None)

    def recording_component(self):
        effects = []
        found = act_lookup.SeatFind('seat', SEAT['seat_id'], SEAT['seat_address'],
                                    SEAT['project_id'], SEAT['project_name'], None)

        def record(_found, _directory, effect, **_):
            effects.append(effect)
            return slips.Answer('allow', None, None, None, None, None)

        return ComponentClient(api_act.ActPort(lambda *_args, **_kwargs: found, record)), effects

    def test_act_target_reaches_effect(self):
        for record in (False, True):
            with self.subTest(record=record):
                client, effects = self.recording_component()
                argv = ['--effect', 'pr-merge', *ARGS[2:-1], '--target', 'v3']
                argv += ['--seat', SEAT['seat_id']] if record else ['--no-record']
                self.assert_reply(*self.cli(argv, client), 0, line('allow'))
                self.assertEqual([op for op, _ in client.replies], ['seat.find', 'authority.act'])
                self.assertEqual([effect.target for effect in effects], ['v3'])

    def test_act_target_absent_or_empty_is_none(self):
        for target_args in ([], ['--target', '']):
            with self.subTest(target_args=target_args):
                client, effects = self.recording_component()
                argv = ['--effect', 'pr-merge', *ARGS[2:], *target_args]
                self.assert_reply(*self.cli(argv, client), 0, line('allow'))
                self.assertEqual([effect.target for effect in effects], [None])

    def test_act_target_ignored_for_commit_and_lookup(self):
        client, effects = self.recording_component()
        self.assert_reply(*self.cli([*ARGS, '--target', 'v3'], client), 0, line('allow'))
        self.assertEqual([effect.target for effect in effects], [None])

        client, effects = self.recording_component()
        argv = ['--effect', 'lookup', *ARGS[2:]]
        expected = self.cli(argv, client)
        self.assertEqual(self.cli([*argv, '--target', 'v3'], client), expected)
        self.assert_reply(*expected, 6, line('seat', seat=SEAT['seat_address'],
                                             project=SEAT['project_name']))
        self.assertEqual([op for op, _ in client.replies], ['seat.find', 'seat.find'])
        self.assertEqual(effects, [])

    def test_act_requests_wire_spelling(self):
        argv = [*ARGS[:-1], '--seat', 'seat-id', '--deadline-ms', '10000', '--pr', '84']
        stub = Stub()
        with patch.object(act_cli, '_clock_ms', side_effect=[1700000000000, 1700000000005,
                                                            1700000000005, 1700000000005]):
            self.assert_reply(*self.cli(argv, stub), 0, line('allow'))
        self.assertEqual(stub.calls, [
            ('seat.find', {'host': 'codex', 'host_session_id': 'session',
                           'record_seat_id': 'seat-id', 'deadline_at_ms': '1700000010000'},
             1700000010.0),
            ('authority.act', {'host': 'codex', 'host_session_id': 'session', 'seat_id': 'seat-id',
                               'project_id': 'project-id', 'git_common_dir': '/real/.git',
                               'deadline_at_ms': '1700000010000',
                               'effect': {'kind': 'commit', 'ref': 'refs/heads/v3',
                                          'head': None, 'pr': '84', 'target': None}}, 1700000010.0),
        ])
        bare = Stub()
        self.assertEqual(self.cli(ARGS, bare)[0], 0)
        self.assertIsNone(bare.calls[1][1]['effect']['pr'])

    def test_json_line_keeps_five_keys(self):
        self.assert_reply(*self.invoke(Stub()), 0, line('allow'))
        with self.replace_act_function('_query', '{key: answer[key] for key in _ANSWER_KEYS}', 'answer'):
            status, stdout, stderr = self.invoke(Stub())
        self.assert_reply(status, stdout, stderr, 0, ALLOW)
        with self.assertRaises(AssertionError):
            self.assert_reply(status, stdout, stderr, 0, line('allow'))

    def test_host_session_id_bounds(self):
        for invalid in ('has space', 'has\nnewline', '\x00', '', 'a' * 1000, 'é' * 257):
            with self.subTest(invalid=invalid):
                args = ARGS.copy()
                args[9] = invalid
                stub = Stub()
                self.assert_reply(*self.cli(args, stub), 5, line('usage'))
                self.assertFalse(stub.calls)
        for valid in ('a' * 256, 'é' * 256):
            args = ARGS.copy()
            args[9] = valid
            stub = Stub()
            self.assert_reply(*self.cli(args, stub), 0, line('allow'))
            self.assertEqual(stub.calls[0][1]['host_session_id'], valid)

    def test_unreadable_project_exits(self):
        for record in (None, 'seat-id'):
            with self.subTest(record=record):
                args = run_args(record=record)
                self.assert_reply(*self.invoke(Stub(REFUSAL), args), 4, unavailable('fault'))
                self.assertEqual(blocked(4, unavailable('fault'), record=record is not None),
                                 record is not None)
                stub = Stub(dict(kind='not-current', cause='project-unreadable', project_id='B'))
                answer = line('held', 'authority.session-not-current',
                              "this session's current sign-in may be in project B, which could not be read",
                              'operator',
                              'commit again once project B can be read; if it is faulted, ask the operator to rejoin it')
                self.assert_reply(*self.invoke(stub, args), 2, answer)
                self.assertTrue(blocked(2, answer, record=record is not None))
                self.assertEqual(len(stub.calls), 1)

        with self.replace_act_function('_query',
                                       "if isinstance(reply, api_client.ApiErrorValue):\n"
                                       "            return finish(_unavailable('fault'))",
                                       "if isinstance(reply, api_client.ApiErrorValue):\n"
                                       "            return finish(_line('no-seat'))"):
            status, stdout, stderr = self.invoke(Stub(REFUSAL), run_args(record='seat-id'))
        self.assert_reply(status, stdout, stderr, 3, line('no-seat'))
        with self.assertRaises(AssertionError):
            self.assert_reply(status, stdout, stderr, 4, unavailable('fault'))

    def test_closed_stdout_keeps_exit(self):
        class Closed(io.StringIO):
            def flush(self):
                raise BrokenPipeError()
        self.assert_reply(*self.invoke(Stub(), stream=Closed()), 0, line('allow'))
        read_fd, write_fd = os.pipe()
        os.close(read_fd)
        try:
            result = subprocess.run([os.sys.executable, LAUNCHER, 'act', '--unknown'],
                                    stdout=write_fd, stderr=subprocess.PIPE, timeout=10)
        finally:
            os.close(write_fd)
        self.assertEqual((result.returncode, result.stderr), (5, b''))

    def test_help_is_usage_never_allow(self):
        stub = Stub()
        self.assert_reply(*self.cli(['-h'], stub), 5, line('usage'))
        self.assertFalse(stub.calls)

    def test_deadline_sum_must_fit_uint64(self):
        stub = Stub()
        upper = (1 << 64) - 1
        with patch.object(act_cli, '_clock_ms', return_value=100):
            self.assert_reply(*self.cli([*ARGS, '--deadline-ms', str(upper - 99)], stub),
                              5, line('usage'))
            self.assertFalse(stub.calls)
            self.assert_reply(*self.cli([*ARGS, '--deadline-ms', str(upper - 100)], stub),
                              0, line('allow'))
        self.assertEqual(stub.calls[0][1]['deadline_at_ms'], str(upper))

    def test_shipped_bounds(self):
        stub = Stub()
        with patch.object(act_cli, '_clock_ms', return_value=1700000000000):
            self.assertEqual(self.cli(ARGS, stub)[0], 0)
        self.assertEqual(stub.calls[0][1]['deadline_at_ms'], '1700000010000')

    def test_deadline_against_silent_service(self):
        _, digest = api_client._registry_and_digest()
        for bound in (200, 1000):
            with self.subTest(bound=bound), tempfile.TemporaryDirectory() as scratch:
                endpoint = str(Path(scratch).resolve() / 'api.sock')
                with socket.socket(socket.AF_UNIX) as listener:
                    listener.bind(endpoint)
                    listener.listen()
                    listener.settimeout(2)
                    release = threading.Event()
                    accepted = threading.Event()
                    def stay_silent():
                        with listener.accept()[0]:
                            accepted.set()
                            release.wait(3)
                    peer = threading.Thread(target=stay_silent)
                    peer.start()
                    ready = api_client.ReadyFile('', endpoint, 'store-id', '0' * 64, digest, os.getpid())
                    try:
                        self.assert_reply(*self.invoke(None, run_args(deadline_ms=bound),
                                          connect=lambda **kw: api_client.ApiClient.open(ready, **kw),
                                          clock=lambda: time.monotonic_ns() // 1000000),
                                          4, unavailable('deadline'))
                        self.assertTrue(accepted.is_set())
                    finally:
                        release.set()
                        peer.join(3)
                    self.assertFalse(peer.is_alive())

    def test_stale_ready_file_answers_at_once(self):
        _, digest = api_client._registry_and_digest()
        with tempfile.TemporaryDirectory() as scratch:
            parent = Path(scratch).resolve()
            root = parent / 'store'
            runtime = parent / 'runtime'
            root.mkdir(mode=0o700)
            runtime.mkdir(mode=0o700)
            store, project, epoch = (str(uuid.uuid4()) for _ in range(3))
            build = '0' * 64
            def put(path, data):
                path.write_bytes(store_layout._canonical_frame(data))
                path.chmod(0o600)
            def inode(path):
                stat = path.stat()
                return [stat.st_dev, stat.st_ino]
            ready = runtime / 'ready.json'
            put(ready, dict(format='adt-ready-v1', socket=str(runtime / 'api.sock'),
                            store_id=store, build_id=build, schema_digest=digest, pid=os.getpid()))
            lock = root / store_layout._INCUMBENT_LOCK
            lock.touch(mode=0o600)
            arm = dict(version=1, root=inode(root), lock_name=lock.name, lock=inode(lock),
                       store=store, project=project, phase='armed', disposition=None,
                       owner=dict(epoch=epoch, pid=os.getpid(), birth='birth', boot='boot',
                                  runtime=str(runtime), notifier='off', purpose='engine', view=None))
            incumbent = root / store_layout._INCUMBENT
            put(incumbent, arm)
            put(root / lifecycle_paths._LIVE_LOCATOR,
                dict(arm=arm, runtime=inode(runtime), ready=inode(ready), socket=[1, 1],
                     build=build, schema=digest, instance=uuid.UUID(epoch).hex))
            with patch.object(store_layout, 'production_root', return_value=root):
                self.assert_reply(*self.invoke(None, connect=act_cli._connect,
                                  clock=lambda: time.monotonic_ns() // 1000000),
                                  4, unavailable('connect-refused'))
                ready.unlink()
                self.assert_reply(*self.invoke(None, connect=act_cli._connect,
                                  clock=lambda: time.monotonic_ns() // 1000000),
                                  4, unavailable('no-service'))


class MergeActCommandTests(test_api_writer.GuardedWriterFixture):
    def test_merge_orchestrator_missing_slip(self):
        project, _, common, _ = test_api_act.StoppedProbeTests.seed_bound_checkout(self)
        with closing(store_layout.open_ledger(self.root, project)) as conn:
            conn.execute("UPDATE seats SET role='orchestrator-planner' WHERE id='seat'").close()
            conn.commit()
            records_seal.bind_existing_ledger(self, conn)
        port = api_act.act_component().port_factory(SimpleNamespace(port=self.writer, clock=lambda: 1))

        def run(target):
            client = ComponentClient(port)
            out = io.StringIO()
            args = run_args(effect='pr-merge', session='host-session', pr='84',
                            head='a' * 40, target=target)
            with patch.object(api_act, 'monotonic_ms', return_value=1):
                status = act_cli.run_act(args, resolve_common_dir=lambda _: str(common),
                                         connect=lambda **_: client, clock_ms=lambda: 1, out=out)
            self.assertEqual([op for op, _ in client.replies], ['seat.find', 'authority.act'])
            found = client.replies[0][1]
            self.assertEqual((found['seat_address'], found['project_id']),
                             ('team.orchestrator-planner', project))
            answer = json.loads(out.getvalue())
            self.assertEqual((status, answer['outcome']), (1, 'deny'))
            return answer['code']

        self.assertEqual(run(None), 'authority.merge-target-unmeasured')
        self.assertEqual(run('v3'), 'authority.slip-missing')


class LauncherTests(unittest.TestCase):
    def test_launcher_census(self):
        probe = """
import json
import runpy
import sys
from unittest.mock import patch

def capture(argv, *, groups, **keywords):
    print(json.dumps([sys.dont_write_bytecode, [group.name for group in groups],
                      sorted(keywords), keywords['installed_serve_process'],
                      {key: callback.__name__ for key, callback in keywords['lifecycle_hooks'].items()}]))
    return 0

with patch('relay_engine.adt_cli.main', capture):
    runpy.run_path(sys.argv[1], run_name='__main__')
"""
        def census(path):
            result = subprocess.run([os.sys.executable, '-B', '-c', probe, str(path)],
                                    env=os.environ | {'PYTHONPATH': str(TOOLS)},
                                    capture_output=True, text=True, check=True, timeout=10)
            self.assertEqual(result.stderr, '')
            no_bytecode, groups, keywords, installed, lifecycle = json.loads(result.stdout)
            self.assertIs(no_bytecode, True)
            self.assertEqual(keywords, ['installed_serve_process', 'lifecycle_hooks', 'queue_notifier',
                                        'resolver', 'stop_report'])
            self.assertIs(installed, True)
            self.assertEqual(lifecycle, {'prove': '_default_terminal_prove',
                                         'confirm_live': 'confirm_with_service',
                                         'manager_start': '_start_manager'})
            self.assertEqual(groups, [*BASE_GROUPS, 'act', 'pr'])

        census(LAUNCHER)
        source = LAUNCHER.read_text(encoding='utf-8')
        only_act, n = re.subn(r'groups=\(console_group\(\).*?act_group\(resolve_common_dir\)\)',
                             'groups=(act_group(resolve_common_dir),)', source, flags=re.S)
        self.assertEqual(n, 1)
        self.assertEqual(source.count('_engine_owner_group(),'), 1)
        no_owner = source.replace('_engine_owner_group(),', '')
        with tempfile.TemporaryDirectory() as scratch:
            for name, mutant in [('only-act', only_act), ('no-engine-owner', no_owner)]:
                with self.subTest(mutant=name):
                    path = Path(scratch) / name
                    path.write_text(mutant, encoding='utf-8')
                    with self.assertRaisesRegex(AssertionError, 'Lists differ'):
                        census(path)

    @staticmethod
    def git(*args):
        env = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
        env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull)
        subprocess.run(['git', '-c', 'commit.gpgsign=false', *args],
                       env=env, check=True, capture_output=True)

    def test_no_git_environment(self):
        resolve = runpy.run_path(str(LAUNCHER))['resolve_common_dir']
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch).resolve()
            self.git('init', '-q', str(root))
            with patch.dict(os.environ, {'GIT_DIR': '/wrong', 'GIT_INDEX_FILE': '/wrong',
                                         'GIT_WORK_TREE': '/wrong', 'GIT_TEST_SENTINEL': 'wrong'}):
                self.assertEqual(resolve(str(root)), str(root / '.git'))

    def test_symlinked_checkout_resolves(self):
        resolve = runpy.run_path(str(LAUNCHER))['resolve_common_dir']
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch).resolve()
            clone, linked = root / 'clone', root / 'linked'
            self.git('init', '-q', str(clone))
            self.git('-C', str(clone), '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid',
                '-c', 'core.hooksPath=/dev/null', 'commit', '-qm', 'base', '--allow-empty')
            self.git('-C', str(clone), 'worktree', 'add', '-qb', 'linked', str(linked))
            for checkout in (clone, linked):
                alias = checkout.with_suffix('.alias')
                alias.symlink_to(checkout, target_is_directory=True)
                self.assertEqual(resolve(str(alias)), str(clone / '.git'))


if __name__ == '__main__':
    unittest.main()
