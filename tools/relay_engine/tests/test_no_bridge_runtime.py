"""A serve with no bridge port uses the store's one runtime folder, as a bridge serve does."""
from contextlib import redirect_stderr, redirect_stdout
import io
import itertools
import json
import os
from pathlib import Path
import runpy
import socket
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from relay_engine import adt_cli, api_client, api_service, lifecycle_cli, lifecycle_paths, operator_terminal
from relay_engine.tests import test_api_service as fixture

P = fixture.P
TOOLS = Path(__file__).resolve().parents[2]


class NoBridgeRuntimeTests(unittest.TestCase):
    def setUp(self):
        scratch = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='nb-', dir='/tmp'))).resolve()
        scratch.chmod(0o700)
        self.home, temp, self.xdg = scratch / 'home', scratch / 'tmp', scratch / 'xdg'
        for folder in (self.home, temp, self.xdg):
            folder.mkdir(mode=0o700)
        self.enterContext(patch.dict(os.environ, {
            'HOME': str(self.home), 'TMPDIR': str(temp), 'XDG_RUNTIME_DIR': str(self.xdg)}))
        self.enterContext(patch.object(tempfile, 'tempdir', str(temp)))
        self.root = scratch / 'store'
        self.tick = itertools.count(1)
        self.keys = {}
        self.admission = fixture.admitted_store_fixture(
            self.root, P, project_name='alpha',
            seed=lambda root: fixture.seed_service_store(root, self.keys, self.tick))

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

    def make_base_shared(self):
        base = self.canonical().parent
        base.mkdir(parents=True, mode=0o700)
        base.chmod(0o755)

    def status(self):
        with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
            code = adt_cli.main(['engine', 'status', '--json', '--store-root', str(self.root)])
        return code, out.getvalue(), err.getvalue()

    def stop_engine(self):
        confirm = runpy.run_path(str(TOOLS / 'adt'))['confirm_with_service']

        def prove(_message, _line):
            return b'synthetic-signature'

        with (patch.object(lifecycle_cli, '_tty_prove', return_value=prove),
              patch.object(operator_terminal, '_verify_signature'),
              redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err):
            code = adt_cli.main(['engine', 'stop', '--store-root', str(self.root)],
                                lifecycle_hooks={'prove': prove, 'confirm_live': confirm})
        return code, out.getvalue(), err.getvalue()

    def test_no_bridge_serve_uses_canonical_runtime(self):
        with patch.object(tempfile, 'mkdtemp', wraps=tempfile.mkdtemp) as made:
            ready, _ = self.serve(self.service())
        self.assertEqual([call for call in made.call_args_list
                          if str(call.kwargs.get('prefix', '')).startswith('adt-')], [])
        self.assertEqual(ready.parent, self.canonical())
        self.assertEqual(api_client.read_ready_file(str(ready)).store_id,
                         lifecycle_paths.store_target(str(self.root)).store_id)

    def test_no_bridge_serve_refuses_unsafe_runtime(self):
        self.make_base_shared()
        with self.assertRaises(api_service.ServiceStartRefused) as refused:
            self.service().start()
        self.assertEqual(refused.exception.reason, 'runtime_dir_unsafe')

    def test_bridge_serve_refuses_unsafe_runtime_control(self):
        self.make_base_shared()
        with self.assertRaises(api_service.ServiceStartRefused) as refused:
            self.service(bridge_port=0).start()
        self.assertEqual(refused.exception.reason, 'runtime_dir_unsafe')

    def left_folder(self, *members):
        # A serve lost before its stop leaves its runtime folder behind, private to the user.
        runtime = self.canonical()
        runtime.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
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

    def test_takeover_left_runtime_folder(self):
        runtime = self.left_folder('api.sock', 'ready.json', 'ready.pending', 'open.html')
        with redirect_stderr(io.StringIO()) as err:
            ready, _ = self.serve(self.service())
        self.assertEqual(ready.parent, runtime)
        self.assertIn(f'adt engine serve: took over the runtime folder {runtime} for the store at {self.root}, '
                      'left by an engine that did not stop cleanly.\n', err.getvalue())
        self.assertEqual(err.getvalue().count('took over the runtime folder'), 1)

    def test_takeover_refused_for_unreadable_ready(self):
        admission = None
        for text in ('not json\n', json.dumps({'format': 'adt-ready-v1', 'store_id': '0' * 32}),
                     json.dumps({'format': 'other', 'store_id': None})):
            with self.subTest(text=text):
                runtime = self.left_folder('api.sock')
                (runtime / 'ready.json').write_text(text)
                service = self.service(admission=admission)
                with self.assertRaises(api_service.ServiceStartRefused) as refused:
                    service.start()
                admission = service._retired_admission
                self.assertEqual(refused.exception.reason, 'runtime_dir_unsafe')
                self.assertEqual(sorted(path.name for path in runtime.iterdir()), ['api.sock', 'ready.json'])
                self.assertEqual((runtime / 'ready.json').read_text(), text)
                for path in runtime.iterdir():
                    path.unlink()
                runtime.rmdir()

    def test_takeover_left_runtime_folder_control(self):
        # Control: a start that makes the folder with no take-over refuses the same left folder.
        self.left_folder('api.sock', 'ready.json')
        with (patch.object(api_service.ApiService, '_take_over_runtime', side_effect=FileExistsError),
              self.assertRaises(api_service.ServiceStartRefused) as refused):
            self.service().start()
        self.assertEqual(refused.exception.reason, 'runtime_dir_unsafe')

    def test_takeover_refused_when_engine_answers(self):
        runtime = self.left_folder()
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as live:
            live.bind(str(runtime / 'api.sock'))
            live.listen()
            with self.assertRaises(api_service.ServiceStartRefused) as refused:
                self.service().start()
            self.assertEqual(refused.exception.reason, 'runtime_dir_unsafe')
            self.assertTrue((runtime / 'api.sock').exists())

    def test_takeover_refused_for_foreign_member(self):
        runtime = self.left_folder('api.sock', 'notes.txt')
        with self.assertRaises(api_service.ServiceStartRefused) as refused:
            self.service().start()
        self.assertEqual(refused.exception.reason, 'runtime_dir_unsafe')
        self.assertEqual(sorted(path.name for path in runtime.iterdir()), ['api.sock', 'notes.txt'])

    def test_left_runtime_folder_refusal_names_it(self):
        runtime = self.left_folder('notes.txt')
        with self.assertRaises(api_service.ServiceStartRefused) as refused:
            self.service().start()
        self.assertEqual((refused.exception.reason, refused.exception.runtime),
                         ('runtime_dir_unsafe', str(runtime)))
        with redirect_stderr(io.StringIO()) as err:
            adt_cli._serve_refusal(refused.exception, str(self.root))
        self.assertEqual(err.getvalue(), (
            f"adt engine serve: the engine's runtime folder {runtime} for the store at {self.root} cannot be used. "
            'It may be left from an engine that did not stop cleanly, it may not be a folder private to you, '
            'or its path may be too long. If no engine is running for this store, remove that folder, '
            'then run this again.\n'))

    def test_status_sees_no_bridge_serve(self):
        self.serve(self.service())
        code, out, err = self.status()
        self.assertEqual(code, 0, (out, err))
        self.assertEqual(json.loads(out)['state'], 'running')

    def test_status_sees_bridge_serve_control(self):
        self.serve(self.service(bridge_port=0))
        code, out, err = self.status()
        self.assertEqual(code, 0, (out, err))
        self.assertEqual(json.loads(out)['state'], 'running')

    def test_stop_stops_no_bridge_serve(self):
        _, thread = self.serve(self.service())
        code, out, err = self.stop_engine()
        self.assertEqual(code, 0, (out, err))
        thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertFalse(self.canonical().exists())

    def test_stop_stops_bridge_serve_control(self):
        _, thread = self.serve(self.service(bridge_port=0))
        code, out, err = self.stop_engine()
        self.assertEqual(code, 0, (out, err))
        thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertFalse(self.canonical().exists())


if __name__ == '__main__':
    unittest.main()
