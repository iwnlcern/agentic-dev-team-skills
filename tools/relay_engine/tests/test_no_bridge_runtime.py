"""A serve with no bridge port uses the store's one runtime folder, as a bridge serve does."""
from contextlib import redirect_stderr
import fcntl
import io
import itertools
import json
import os
from pathlib import Path
import select
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from relay_engine import api_client, api_service, lifecycle_paths
from relay_engine.tests import test_api_service as fixture

P = fixture.P
TOOLS = Path(__file__).resolve().parents[2]
ADT = TOOLS / 'adt'

# The serve child accepts this test's terminal signature; nothing else in the serve changes.
SERVE_BOOT = """
import runpy, sys
from relay_engine import operator_terminal
def verify(message, signature, **kwargs):
    if signature != b'test-signature':
        raise operator_terminal.OperatorCheckRefused('bad_signature')
operator_terminal._verify_signature = verify
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name='__main__')
"""
# The command child signs with that signature in place of the operator's password.
COMMAND_BOOT = """
import runpy, sys
from relay_engine import lifecycle_cli
lifecycle_cli._tty_prove = lambda prove: (lambda message, line: b'test-signature')
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name='__main__')
"""
UNSAFE = ("adt engine serve: the engine's runtime folder {runtime} for the store at {path} cannot be used. "
          'It may be left from an engine that did not stop cleanly, it may not be a folder private to you, '
          'or its path may be too long. If no engine is running for this store, remove that folder, '
          'then run this again.\n')
OLD_UNSAFE = ('adt engine serve: the private folder it made in {tmp} for the store at {path} '
              'is not private to you; set TMPDIR to a folder of your own and run it again\n')


class NoBridgeRuntimeTests(unittest.TestCase):
    def setUp(self):
        scratch = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='nb-', dir='/tmp'))).resolve()
        scratch.chmod(0o700)
        self.scratch = scratch
        self.home, self.temp, self.xdg = scratch / 'home', scratch / 'tmp', scratch / 'xdg'
        for folder in (self.home, self.temp, self.xdg):
            folder.mkdir(mode=0o700)
        self.enterContext(patch.dict(os.environ, {
            'HOME': str(self.home), 'TMPDIR': str(self.temp), 'XDG_RUNTIME_DIR': str(self.xdg)}))
        self.enterContext(patch.object(tempfile, 'tempdir', str(self.temp)))
        self.root = scratch / 'store'
        self.tick = itertools.count(1)
        self.keys = {}
        self.admission = fixture.admitted_store_fixture(
            self.root, P, project_name='alpha',
            seed=lambda root: fixture.seed_service_store(root, self.keys, self.tick))

    # In-process services, for the folder rules.

    def service(self, *, admission=None, **options):
        service = api_service.ApiService(str(self.root), clock=lambda: next(self.tick), notifier_mode='off',
                                         admission=self.admission.receipt if admission is None else admission,
                                         **options)
        self.addCleanup(service.stop)
        return service

    def serve(self, service):
        ready = Path(service.start())
        fixture.wait_for_served(service, P)
        thread = threading.Thread(target=service.serve_forever)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(service.stop)
        return ready, thread

    def canonical(self):
        store_id = lifecycle_paths.store_target(str(self.root)).store_id
        return Path(lifecycle_paths.runtime_dir(store_id, platform=sys.platform, environ=os.environ,
                                                home=os.path.expanduser('~')))

    def private_folders(self, path):
        # Make each missing folder down to path with mode 0700, as create_runtime_dir does.
        for folder in (*reversed(path.parents), path):
            if folder.is_relative_to(self.scratch) and not folder.exists():
                folder.mkdir(mode=0o700)

    def make_base_shared(self):
        base = self.canonical().parent
        self.private_folders(base)
        base.chmod(0o755)
        return base

    def left_folder(self, *members):
        # A serve lost before its stop leaves its runtime folder behind, private to the user.
        runtime = self.canonical()
        self.private_folders(runtime.parent)
        runtime.mkdir(mode=0o700)
        for name in members:
            if name == 'api.sock':
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as stale:
                    stale.bind(str(runtime / name))
            elif name == 'ready.json':
                store_id = lifecycle_paths.store_target(str(self.root)).store_id
                (runtime / name).write_text(json.dumps({'format': 'adt-ready-v1', 'store_id': store_id,
                                                        'socket': str(runtime / 'api.sock')}))
            else:
                (runtime / name).write_text('left\n')
        return runtime

    def assert_refused(self, service=None):
        with self.assertRaises(api_service.ServiceStartRefused) as refused:
            (service or self.service()).start()
        self.assertEqual(refused.exception.reason, 'runtime_dir_unsafe')
        return refused.exception

    # Real commands, as children under the fixture home.

    def environment(self):
        environment = {name: value for name, value in os.environ.items()
                       if not name.startswith(('ADT_', 'PYTHON'))}
        environment.update(PYTHONPATH=str(TOOLS), PYTHONDONTWRITEBYTECODE='1')
        return environment

    def serve_child(self, *, bridge=False):
        """Start adt engine serve as a child; answer it once its ready line is printed."""
        environment = self.environment()
        reader, writer = os.pipe()
        self.addCleanup(os.close, reader)
        argv = [sys.executable, '-B', '-c', SERVE_BOOT, str(ADT), 'engine', 'serve', '--store-root', str(self.root),
                '--seal-root', str(self.root.with_name(self.root.name + '-seal'))]
        if bridge:
            argv += ['--bridge-port', '0']
        try:
            with fixture.private_idle(self.admission, environment) as (idle, child):
                process = subprocess.Popen(
                    argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    env=dict(child, ADT_PRIVATE_RETIREMENT_FD=str(writer)), pass_fds=(idle, writer))
        finally:
            os.close(writer)

        def reap():
            if process.poll() is None:
                process.terminate()
            try:
                process.communicate(timeout=20)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate(timeout=5)

        self.addCleanup(reap)
        return process

    def ready_line(self, process):
        self.assertTrue(select.select([process.stdout], [], [], 30)[0], 'the serve printed no ready line')
        ready = os.fsdecode(process.stdout.readline()).strip()
        self.assertTrue(ready, f'the serve ended before its ready line: {process.poll()}')
        return Path(ready)

    def command(self, *args, boot=False):
        argv = [sys.executable, '-B', *(('-c', COMMAND_BOOT) if boot else ()), str(ADT), *args]
        return subprocess.run(argv, env=self.environment(), stdin=subprocess.DEVNULL, capture_output=True,
                              text=True, timeout=90)

    def serve_status_stop(self, *, bridge):
        process = self.serve_child(bridge=bridge)
        ready = self.ready_line(process)
        self.assertEqual(ready.parent, self.canonical())
        status = self.command('engine', 'status', '--json', '--store-root', str(self.root))
        self.assertEqual(status.returncode, 0, status.stderr)
        self.assertEqual(json.loads(status.stdout)['state'], 'running')
        stop = self.command('engine', 'stop', '--store-root', str(self.root), boot=True)
        self.assertEqual(stop.returncode, 0, (stop.stdout, stop.stderr))
        _, error = process.communicate(timeout=30)
        self.assertEqual(process.returncode, 0, error.decode(errors='replace'))
        self.assertFalse(self.canonical().exists())

    # The note's four, through the real commands where the note says so.

    def test_no_bridge_serve_uses_canonical_runtime(self):
        with patch.object(tempfile, 'mkdtemp', wraps=tempfile.mkdtemp) as made:
            ready, _ = self.serve(self.service())
        self.assertEqual([call for call in made.call_args_list
                          if str(call.kwargs.get('prefix', '')).startswith('adt-')], [])
        self.assertEqual(ready.parent, self.canonical())
        self.assertEqual(api_client.read_ready_file(str(ready)).store_id,
                         lifecycle_paths.store_target(str(self.root)).store_id)

    def test_no_bridge_serve_refuses_unsafe_runtime(self):
        base = self.make_base_shared()
        self.assertEqual(self.assert_refused().base, str(base))

    def test_bridge_serve_refuses_unsafe_runtime_control(self):
        base = self.make_base_shared()
        self.assertEqual(self.assert_refused(self.service(bridge_port=0)).base, str(base))

    def test_status_and_stop_reach_no_bridge_serve(self):
        self.serve_status_stop(bridge=False)

    def test_status_and_stop_reach_bridge_serve_control(self):
        self.serve_status_stop(bridge=True)

    # The words of a refusal.

    def test_left_runtime_folder_refusal_names_it(self):
        runtime = self.left_folder('notes.txt')
        process = self.serve_child()
        output, error = process.communicate(timeout=60)
        self.assertEqual((process.returncode, output), (1, b''))
        expected = UNSAFE.format(runtime=runtime, path=self.root)
        self.assertEqual(error.decode(), expected)
        # Control: the words before this build named a folder under TMPDIR, and fail the same comparison.
        self.assertNotEqual(error.decode(), OLD_UNSAFE.format(tmp=self.temp, path=self.root))
        self.assertEqual(sorted(path.name for path in runtime.iterdir()), ['notes.txt'])

    def test_unsafe_base_refusal_names_the_base(self):
        base = self.make_base_shared()
        process = self.serve_child()
        output, error = process.communicate(timeout=60)
        self.assertEqual((process.returncode, output), (1, b''))
        self.assertEqual(error.decode(), (
            f'adt engine serve: the runtime folder {base} is not private to you, so the engine for the store '
            f'at {self.root} cannot use it. Make it private with: chmod 700 {base}, then run this again.\n'))
        self.assertNotIn('remove that folder', error.decode())

    # The take-over of a folder a lost engine left.

    def test_takeover_left_runtime_folder(self):
        runtime = self.left_folder('api.sock', 'ready.json', 'ready.pending', 'open.html')
        with redirect_stderr(io.StringIO()) as err:
            ready, _ = self.serve(self.service())
        self.assertEqual(ready.parent, runtime)
        self.assertEqual(err.getvalue().count('took over the runtime folder'), 1)
        self.assertIn(f'adt engine serve: took over the runtime folder {runtime} for the store at {self.root}, '
                      'left by an engine that did not stop cleanly.\n', err.getvalue())

    def test_takeover_left_runtime_folder_control(self):
        # Control: a start that makes the folder with no take-over refuses the same left folder.
        self.left_folder('api.sock', 'ready.json')
        with patch.object(api_service.ApiService, '_take_over_runtime', side_effect=FileExistsError):
            self.assert_refused()

    def test_takeover_line_write_failure_does_not_refuse(self):
        self.left_folder('api.sock')
        with (patch.object(api_service.strings, 'emit', side_effect=OSError('stderr closed')),
              patch.object(api_service.strings, 'report_diagnostic') as reported):
            ready, _ = self.serve(self.service())
        self.assertEqual(ready.parent, self.canonical())
        self.assertEqual([str(call.args[0]) for call in reported.call_args_list], ['stderr closed'])

    def test_takeover_refused_when_engine_answers(self):
        runtime = self.left_folder()
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as live:
            live.bind(str(runtime / 'api.sock'))
            live.listen()
            listener = os.stat(runtime / 'api.sock').st_ino
            service = self.service()
            self.assert_refused(service)
            self.assertEqual(os.stat(runtime / 'api.sock').st_ino, listener)
            # Control: a take-over without the probe removes the live engine's socket.
            with (patch.object(api_service.ApiService, '_engine_answers', return_value=False),
                  redirect_stderr(io.StringIO())):
                self.serve(self.service(admission=service._retired_admission))
            self.assertNotEqual(os.stat(runtime / 'api.sock').st_ino, listener)

    def test_takeover_refused_when_probe_errs(self):
        runtime = self.left_folder('api.sock')
        (runtime / 'api.sock').chmod(0)
        self.assert_refused()
        self.assertEqual(sorted(path.name for path in runtime.iterdir()), ['api.sock'])

    def test_takeover_refused_while_runtime_locked(self):
        runtime = self.left_folder()
        held = os.open(runtime, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, held)
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        before = os.stat(runtime).st_ino
        service = self.service()
        self.assert_refused(service)
        self.assertEqual(os.stat(runtime).st_ino, before)
        # Control: a take-over without the lock check removes the held folder.
        with (patch.object(api_service.ApiService, '_lock_runtime'), redirect_stderr(io.StringIO())):
            self.serve(self.service(admission=service._retired_admission))
        self.assertNotEqual(os.stat(runtime).st_ino, before)

    def test_runtime_lock_released_on_stop(self):
        service = self.service()
        ready, thread = self.serve(service)
        probe = os.open(ready.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            with self.assertRaises(BlockingIOError):
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(probe)
        service.stop()
        thread.join(5)
        self.assertIsNone(service._runtime_lock)
        self.assertFalse(ready.parent.exists())

    def test_takeover_refused_for_foreign_member(self):
        runtime = self.left_folder('api.sock', 'notes.txt')
        self.assert_refused()
        self.assertEqual(sorted(path.name for path in runtime.iterdir()), ['api.sock', 'notes.txt'])

    def test_takeover_refused_for_wrong_member_type(self):
        admission = None
        for name, make in (('api.sock', lambda path: path.write_text('not a socket\n')),
                           ('ready.pending', lambda path: path.symlink_to(self.scratch / 'elsewhere')),
                           ('open.html', lambda path: path.mkdir(mode=0o700))):
            with self.subTest(member=name):
                runtime = self.left_folder()
                make(runtime / name)
                service = self.service(admission=admission)
                self.assert_refused(service)
                admission = service._retired_admission
                self.assertEqual([path.name for path in runtime.iterdir()], [name])
                target = runtime / name
                target.rmdir() if target.is_dir() and not target.is_symlink() else target.unlink()
                runtime.rmdir()

    def test_takeover_refused_for_linked_folder(self):
        elsewhere = self.scratch / 'elsewhere'
        elsewhere.mkdir(mode=0o700)
        (elsewhere / 'ready.pending').write_text('kept\n')
        runtime = self.canonical()
        store_id = lifecycle_paths.store_target(str(self.root)).store_id
        self.private_folders(runtime.parent)
        runtime.symlink_to(elsewhere)
        service = self.service()
        self.assert_refused(service)
        self.assertTrue(runtime.is_symlink())
        self.assertEqual((elsewhere / 'ready.pending').read_text(), 'kept\n')
        # lifecycle_paths refuses the link before the take-over; a link swapped in after that check
        # reaches the take-over itself, which must not follow it.
        with self.assertRaises(OSError):
            service._take_over_runtime(runtime, store_id)
        self.assertTrue(runtime.is_symlink())
        self.assertEqual((elsewhere / 'ready.pending').read_text(), 'kept\n')

    def test_takeover_refused_for_unreadable_ready(self):
        admission = None
        for text in ('not json\n', json.dumps({'format': 'adt-ready-v1', 'store_id': '0' * 32}),
                     json.dumps({'format': 'other', 'store_id': None})):
            with self.subTest(text=text):
                runtime = self.left_folder('api.sock')
                (runtime / 'ready.json').write_text(text)
                service = self.service(admission=admission)
                self.assert_refused(service)
                admission = service._retired_admission
                self.assertEqual(sorted(path.name for path in runtime.iterdir()), ['api.sock', 'ready.json'])
                self.assertEqual((runtime / 'ready.json').read_text(), text)
                for path in runtime.iterdir():
                    path.unlink()
                runtime.rmdir()


if __name__ == '__main__':
    unittest.main()
