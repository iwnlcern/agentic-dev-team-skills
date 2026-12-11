"""The serve's diagnostic sink: what it keeps, where, how much, and who binds it."""

from contextlib import closing, redirect_stderr, redirect_stdout
import importlib
from io import StringIO
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from relay_engine import adt_cli, strings, supervision
from relay_engine.tests import test_supervision

BORN = '.adt-store-incumbent.json'
BORN_MEMBERS = ('machine.sqlite3', 'projects')
NAME = 'serve-diagnostics.log'
SECRET = 'tok-9f3a /private/var/secret-path'


def sink_module(test):
    try:
        return importlib.import_module('relay_engine.serve_diagnostics')
    except ImportError:
        test.fail('relay_engine.serve_diagnostics is missing')


def born_root(test):
    folder = tempfile.TemporaryDirectory(prefix='sd-', dir='/tmp')
    test.addCleanup(folder.cleanup)
    root = Path(folder.name).resolve() / 'store'
    root.mkdir(mode=0o700)
    (root / BORN).write_text('{}')
    (root / 'machine.sqlite3').write_bytes(b'')
    (root / 'projects').mkdir(mode=0o700)
    return root


def records(root, name=NAME):
    path = Path(root) / name
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines()]


def raised(error):
    try:
        raise error
    except Exception as caught:
        return caught


class SinkBound:
    """Bind a serve sink on a root for one test, as adt engine serve does."""

    def __init__(self, test, root):
        self.sink = sink_module(test).ServeSink(root)

    def __enter__(self):
        strings.set_diagnostic_sink(self.sink)
        return self.sink

    def __exit__(self, *exc):
        strings.set_diagnostic_sink(None)


class RecordTests(unittest.TestCase):
    def test_record_holds_no_text(self):
        module = sink_module(self)
        try:
            try:
                raise KeyError(SECRET, Path('/private/var/secret-path'))
            except KeyError as inner:
                raise RuntimeError(SECRET, b'key-material') from inner
        except RuntimeError as error:
            line = module.record_line(error)
        self.assertLessEqual(len(line), module.RECORD_CAP)
        text = line.decode('ascii')
        for leaked in ('tok-9f3a', 'secret-path', 'key-material', '/private/var'):
            self.assertNotIn(leaked, text)
        record = json.loads(text)
        self.assertEqual(sorted(record), ['cause', 'exception', 'frames', 'timestamp'])
        self.assertEqual(record['exception'], 'builtins.RuntimeError')
        self.assertEqual(record['cause'], 'builtins.KeyError')
        self.assertTrue(record['frames'])
        for frame in record['frames']:
            self.assertEqual(sorted(frame), ['file', 'function', 'line'])
            self.assertFalse(frame['file'].startswith('/'))
            self.assertTrue(frame['file'].startswith('tools/relay_engine/'), frame['file'])

    def test_record_bounded(self):
        module = sink_module(self)
        long_name = 'descend_' + 'through_a_long_named_source_frame_' * 3

        def descend(depth):
            if depth == 0:
                raise ValueError('bottom')
            namespace[long_name](depth - 1)

        namespace = {long_name: descend}
        descend.__code__ = descend.__code__.replace(co_name=long_name)
        try:
            descend(400)
        except ValueError as error:
            caught = error
        line = module.record_line(caught)
        self.assertLessEqual(len(line), 2048)
        frames = json.loads(line)['frames']
        # Twenty such frames pass 2,048 bytes, so the byte trim acts, not the frame limit.
        source = [frame for frame in frames if frame['function'] == long_name]
        self.assertEqual(len(source), len(frames))
        self.assertGreater(len(json.dumps(frames[:1] * 20)), 2048)
        self.assertLess(len(frames), 20)
        self.assertGreater(len(frames), 0)
        # The newest frames stay: the last one is the raise site, and the others are the calls.
        raise_line = descend.__code__.co_firstlineno + 2
        self.assertEqual(frames[-1]['line'], raise_line)
        self.assertTrue(all(frame['line'] == raise_line + 1 for frame in frames[:-1]))
        # One more of the oldest frames would not have fit.
        record = json.loads(line)
        record['frames'] = frames[:1] + frames
        self.assertGreater(len(json.dumps(record, separators=(',', ':'))) + 1, 2048)


class FileTests(unittest.TestCase):
    def test_file_rotates_at_bound(self):
        module = sink_module(self)
        root = born_root(self)
        sink = module.ServeSink(root)
        line = len(module.record_line(raised(OSError())))
        per_file = module.LOG_CAP // line
        for _ in range(per_file + 1):
            sink(raised(OSError()))
        self.assertTrue((root / (NAME + '.1')).is_file())
        self.assertLessEqual((root / (NAME + '.1')).stat().st_size, module.LOG_CAP)
        self.assertEqual(len(records(root)), 1)
        first_rotation = (root / (NAME + '.1')).stat().st_ino
        for _ in range(per_file):
            sink(raised(OSError()))
        sink(raised(LookupError()))
        self.assertNotEqual((root / (NAME + '.1')).stat().st_ino, first_rotation)
        self.assertEqual(sorted(os.listdir(root)), sorted([BORN, *BORN_MEMBERS, NAME, NAME + '.1']))
        self.assertEqual(records(root)[-1]['exception'], 'builtins.LookupError')
        self.assertEqual(oct((root / NAME).stat().st_mode & 0o777), '0o600')

    def full_root(self, module):
        root = born_root(self)
        (root / NAME).write_bytes(b'x' * module.LOG_CAP)
        (root / NAME).chmod(0o600)
        return root

    def test_rotation_closes_no_borrowed_descriptor(self):
        module = sink_module(self)
        real_open = module._open_log
        for case in ('reopen raises', 'reopen refused'):
            with self.subTest(case=case):
                root = self.full_root(module)
                calls, borrowed = [], []

                def reopen(root_fd):
                    calls.append(root_fd)
                    if len(calls) == 1:
                        first = real_open(root_fd)
                        borrowed.append(first)
                        return first
                    # The rotation has closed the first descriptor: this test now takes its number.
                    taken = os.open(os.devnull, os.O_RDONLY)
                    self.addCleanup(os.close, taken)
                    borrowed.append(taken)
                    if case == 'reopen raises':
                        raise OSError(24, 'too many open files')
                    return None

                with patch.object(module, '_open_log', reopen):
                    if case == 'reopen raises':
                        module.ServeSink(root)(raised(OSError()))
                    else:
                        self.assertIs(module._append(os.fspath(root), b'{}\n'), False)
                self.assertEqual(len(calls), 2)
                self.assertEqual(borrowed[0], borrowed[1])
                os.fstat(borrowed[1])
                self.assertTrue((root / (NAME + '.1')).is_file())

    def test_unsafe_file_not_written(self):
        module = sink_module(self)
        cases = {}
        root = born_root(self)
        target = root.parent / 'elsewhere'
        target.write_text('')
        # A safe target: only the no-follow open keeps the link from being written through.
        target.chmod(0o600)
        (root / NAME).symlink_to(target)
        cases['symbolic link'] = (root, lambda: target.read_text())
        root = born_root(self)
        (root / NAME).write_text('')
        (root / NAME).chmod(0o644)
        cases['mode 0644'] = (root, lambda r=root: (r / NAME).read_text())
        root = born_root(self)
        (root / NAME).write_text('')
        (root / NAME).chmod(0o600)
        os.link(root / NAME, root.parent / 'second-link')
        cases['two links'] = (root, lambda r=root: (r / NAME).read_text())
        unborn = born_root(self)
        os.rmdir(unborn / 'projects')
        cases['unborn root'] = (unborn, lambda r=unborn: 'written' if NAME in os.listdir(r) else '')
        for name, (where, read) in cases.items():
            with self.subTest(case=name):
                module.ServeSink(where)(raised(OSError()))
                self.assertIn(read(), ('', '[]'))

    def test_sink_failure_changes_no_answer(self):
        module = sink_module(self)
        root = born_root(self)
        with patch.object(module.os, 'write', side_effect=OSError('disk full')), \
                patch.object(adt_cli.api_service, 'ApiService', side_effect=RuntimeError(SECRET)), \
                redirect_stderr(StringIO()) as err, redirect_stdout(StringIO()):
            status = adt_cli.main(['engine', 'serve', '--store-root', str(root),
                                     '--seal-root', str(root.parent / 'seal')])
        self.assertEqual(status, 1)
        self.assertEqual(err.getvalue().splitlines()[-1], 'unexpected error')
        self.assertEqual(records(root), [])


class BindingTests(unittest.TestCase):
    def test_serve_keeps_unexpected_exit_cause(self):
        sink_module(self)
        root = born_root(self)
        with patch.object(adt_cli.api_service, 'ApiService', side_effect=RuntimeError(SECRET)), \
                redirect_stderr(StringIO()) as err, redirect_stdout(StringIO()):
            status = adt_cli.main(['engine', 'serve', '--store-root', str(root),
                                     '--seal-root', str(root.parent / 'seal')])
        self.assertEqual((status, err.getvalue().splitlines()[-1]), (1, 'unexpected error'))
        kept = records(root)
        self.assertEqual([record['exception'] for record in kept], ['builtins.RuntimeError'])
        self.assertIn(('tools/relay_engine/adt_cli.py', '_dispatch'),
                      [(frame['file'], frame['function']) for frame in kept[0]['frames']])
        self.assertNotIn('tok-9f3a', (root / NAME).read_text())

    def test_linked_store_root_keeps_record(self):
        sink_module(self)
        root = born_root(self)
        link = root.parent / 'linked-store'
        link.symlink_to(root, target_is_directory=True)
        with patch.object(adt_cli.api_service, 'ApiService', side_effect=RuntimeError(SECRET)), \
                redirect_stderr(StringIO()), redirect_stdout(StringIO()):
            status = adt_cli.main(['engine', 'serve', '--store-root', str(link),
                                   '--seal-root', str(root.parent / 'seal')])
        self.assertEqual(status, 1)
        self.assertEqual([record['exception'] for record in records(root)], ['builtins.RuntimeError'])

    def test_other_commands_unbound(self):
        sink_module(self)
        root = born_root(self)
        bound = []
        real = strings.set_diagnostic_sink

        def spy(sink):
            bound.append(sink)
            real(sink)

        with patch.object(strings, 'set_diagnostic_sink', spy), \
                redirect_stderr(StringIO()), redirect_stdout(StringIO()):
            adt_cli.main(['engine', 'status', '--store-root', str(root)])
            adt_cli.main(['submit', str(root / 'missing-draft.md')])
            adt_cli.main(['no-such-command'])
        self.assertEqual(bound, [])
        self.assertFalse((root / NAME).exists())


class WorkerLoopTests(unittest.TestCase):
    """The supervisor's worker loop reports a raising pass, beside its type-name record."""

    # The deterministic thread and tick seams of test_supervision, without its tests.
    make_supervisor = test_supervision.SupervisorTests.make_supervisor
    tick = test_supervision.SupervisorTests.tick
    spec = test_supervision.SupervisorTests.spec
    start = test_supervision.SupervisorTests.start

    def setUp(self):
        test_supervision.SupervisorTests.setUp(self)
        self.root = born_root(self)
        self.bound = self.enterContext(SinkBound(self, self.root))

    def test_raising_pass_leaves_one_record(self):
        outcomes = iter([OSError(SECRET), None])

        def run(_):
            outcome = next(outcomes)
            if outcome is not None:
                raise outcome

        self.start(self.spec(tick=10, run=run))
        self.ticks_left = 1
        self.threads[0].target()
        self.assertEqual(self.waits, [20, 10])
        worker, = self.supervisor.status().workers
        self.assertEqual((worker.consecutive_raises, worker.last_exception), (0, 'OSError'))
        kept = records(self.root)
        self.assertEqual([record['exception'] for record in kept], ['builtins.OSError'])
        self.assertIn('run', [frame['function'] for frame in kept[0]['frames']])
        self.assertNotIn('tok-9f3a', (self.root / NAME).read_text())

    def test_pass_raising_at_stop_is_reported(self):
        def run(_):
            self.supervisor._workers['queue_reconcile'].stop.set()
            raise LookupError('stopping')

        self.start(self.spec(tick=10, run=run))
        self.ticks_left = 5
        self.threads[0].target()
        # The loop still breaks on the stop, with no retry wait.
        self.assertEqual(self.waits, [])
        self.assertEqual([record['exception'] for record in records(self.root)], ['builtins.LookupError'])

    def test_raising_report_changes_no_loop_state(self):
        def broken_sink(_):
            raise OSError('sink failed')

        strings.set_diagnostic_sink(broken_sink)
        outcomes = iter([ValueError('one'), ValueError('two'), None])

        def run(_):
            outcome = next(outcomes)
            if outcome is not None:
                raise outcome

        self.start(self.spec(tick=10, run=run))
        self.ticks_left = 2
        self.threads[0].target()
        self.assertEqual(self.waits, [20, 40, 10])
        worker, = self.supervisor.status().workers
        self.assertEqual((worker.consecutive_raises, worker.last_exception), (0, 'ValueError'))

    def test_blocked_sink_does_not_hold_supervisor_lock(self):
        entered, release, read = threading.Event(), threading.Event(), threading.Event()
        kept = []

        def blocking_sink(error):
            entered.set()
            self.assertTrue(release.wait(5))
            kept.append(type(error).__name__)

        strings.set_diagnostic_sink(blocking_sink)

        def run(_):
            raise OSError('blocked')

        self.start(self.spec(tick=10, run=run))
        loop = self.real_thread(target=self.threads[0].target)
        loop.start()
        try:
            self.assertTrue(entered.wait(5))
            reader = self.real_thread(target=lambda: (self.supervisor.status(), read.set()))
            reader.start()
            self.assertTrue(read.wait(2), 'a heartbeat read waited on the blocked sink')
        finally:
            release.set()
            loop.join(5)
        self.assertEqual(kept, ['OSError'])


class ServedEngineTests(unittest.TestCase):
    """A served engine whose worker pass reports and goes on leaves a record and keeps serving."""

    def test_serve_keeps_worker_pass_report(self):
        sink_module(self)
        from relay_engine import api_writer
        from relay_engine.tests import test_api_service

        fixture = test_api_service.ApiServiceTests('test_act_context_names_alpha_notice_post')
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        root = Path(fixture.root)
        self.assertTrue((root / BORN).is_file())
        passes = []
        second = threading.Event()

        def build(context):
            def run_pass(now_ms):
                passes.append(now_ms)
                strings.report_diagnostic(api_writer.WriterUnavailable('project_not_served'))
                if len(passes) >= 2:
                    second.set()
            return supervision.RowOutput((supervision.WorkerSpec(
                'engine_liveness', 'platform', 1, True, run_pass),))

        with SinkBound(self, root), patch.dict(supervision.ROW_BUILDERS, {'engine_liveness': build}):
            fixture.service.bridge_port = 0
            fixture.service.start()
            server = threading.Thread(target=fixture.service.serve_forever)
            server.start()
            self.addCleanup(server.join, 5)
            self.addCleanup(fixture.service.stop)
            self.assertTrue(second.wait(10), 'the pass did not run again after its report')
            self.assertFalse(fixture.service.is_stopping())
            kept = records(root)
        self.assertGreaterEqual(len(kept), 2)
        self.assertEqual({record['exception'] for record in kept},
                         {'relay_engine.api_writer.WriterUnavailable'})


class LifecycleMessageTests(unittest.TestCase):
    def test_lifecycle_failure_message_carries_records(self):
        import subprocess
        module = sink_module(self)
        from relay_engine.tests import test_lifecycle_cli

        root = born_root(self)
        sink = module.ServeSink(root)
        sink(raised(OSError()))
        (root / NAME).rename(root / (NAME + '.1'))
        sink(raised(LookupError()))
        case = test_lifecycle_cli.LifecycleTransferReplayTests(
            'test_engine_project_stop_then_transfer_across_restart')
        failures = {
            'assertion': lambda: case.assertEqual(1, 0, 'serve exit'),
            'did not become served': lambda: case.fail('project p did not become served'),
            'timeout': lambda: (_ for _ in ()).throw(subprocess.TimeoutExpired(['adt'], 15)),
        }
        for name, fail in failures.items():
            with self.subTest(failure=name):
                with self.assertRaises(AssertionError) as caught:
                    with case.records_kept(root):
                        fail()
                message = str(caught.exception)
                self.assertLess(message.index(NAME + '.1:'), message.index(NAME + ':\n'))
                self.assertIn('builtins.OSError', message)
                self.assertIn('builtins.LookupError', message)
        with self.assertRaises(ValueError):
            with case.records_kept(root):
                raise ValueError('other errors pass through')


class OwnerBirthTests(unittest.TestCase):
    """Neither owner birth binds a sink; each births its store and leaves no record file."""

    def births(self):
        from relay_engine import approval_seal, owner_start, store_layout
        from relay_engine.tests import test_owner_start

        def isolated():
            startup, _, _, selection, _ = test_owner_start.OwnerStartupBoundaryTests._isolated_seal_fixture(self)
            startup._isolated_birth(selection, test_owner_start.STORE)
            return selection.root

        def production():
            base = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='sd-birth-', dir='/tmp'))).resolve()
            root, seal_root = base / 'store', base / 'seal'
            self.enterContext(patch.object(store_layout, 'production_root', return_value=root))
            self.enterContext(patch.object(approval_seal, 'production_root', return_value=seal_root))
            selection = owner_start.StartSelection.checked(
                str(root), test_owner_start.STORE, test_owner_start.PROJECT,
                project_name='sink fixture', initialize=True)
            owner_start.production_birth(selection, lambda *_: None)
            return root

        return {'isolated birth': isolated, 'production birth': production}

    def test_owner_birth_binds_no_sink(self):
        sink_module(self)
        from relay_engine import store_layout

        real_bind = strings.set_diagnostic_sink
        real_birth = store_layout.IncumbentGuard._materialize_birth
        for name, birth in self.births().items():
            with self.subTest(birth=name):
                bound, reported = [], []

                def record_bind(sink):
                    bound.append(sink)
                    real_bind(sink)

                def materialize(guard, *args, **kwargs):
                    strings.report_diagnostic(raised(OSError('during birth')))
                    reported.append(True)
                    return real_birth(guard, *args, **kwargs)

                with patch.object(strings, 'set_diagnostic_sink', record_bind), \
                        patch.object(store_layout.IncumbentGuard, '_materialize_birth', materialize):
                    root = birth()
                self.assertEqual(reported, [True])
                self.assertEqual([sink for sink in bound if sink is not None], [])
                self.assertTrue(all((Path(root) / member).exists() for member in BORN_MEMBERS))
                self.assertNotIn(NAME, os.listdir(root))


if __name__ == '__main__':
    unittest.main()
