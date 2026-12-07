"""Root discovery distinguishes missing roots from stopped writers."""
import contextlib
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from relay_engine import cli, client, errors
from relay_engine.tests.test_identity_matrix import RunningDaemon, cid_did, DRAFT
from relay_engine.tests.test_root_lint_corrections import cwd


CHILD_WAIT_S = 30


RELAY = Path(__file__).resolve().parents[2] / 'relay'
COMMANDS = (
    ('daemon', 'stop'), ('submit', 'draft', '--key', 'key'), ('status',),
    ('seat', 'register', 'p.planner', '--role', 'Planner'),
    ('seat', 'replace', 'p.planner', '--role', 'Planner'),
    ('seat', 'declare', 'p.planner', '--role', 'Planner', '--key', 'key'),
    ('seat', 'stand-down', 'p.planner'), ('seat', 'show', 'p.planner'),
    ('roster',), ('commission', 'dispatch', '--child-run', 'child'),
    ('adopt-commission', 'record'), ('export-ruling', 'ruling', '--for-child', 'child'),
    ('adopt-ruling', 'bundle'), ('authority', 'check', 'relay', '--seat', 'p.implementer', '--action', 'implement'),
    ('show', 'missing'), ('render',), ('verify',), ('reconcile',),
    ('migrate', 'check'), ('migrate', 'cutover', 'receipt'), ('migrate', 'rollback', 'archive'),
)


class TestShowDiagnostics(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.repo = self.base / 'repo'
        self.root = self.repo / 'nested/root'
        self.root.mkdir(parents=True)
        (self.repo / '.engine').mkdir()
        self.empty = self.base / 'empty'
        self.empty.mkdir()
        self.cid, did = cid_did()
        self.running = RunningDaemon(str(self.root), did, socket_name=str(self.base / 's')).start()
        self.addCleanup(self.running.stop)
        registration = client.request(str(self.root), 'seat.register', {
            'address': 'identity-matrix.pair.planner', 'role_word': 'Planner'}, cid=self.cid)
        self.rel = registration['boot_relay']
        self.key = registration['key_path']
        self.body = (self.root / self.rel).read_bytes()

    def run_cli(self, directory, *args):
        result = subprocess.run([sys.executable, str(RELAY), *args], cwd=directory,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        return result.returncode, result.stdout, result.stderr.decode()

    def hint(self, target):
        return (f'hint: {target} is inside the relay root {self.root}; pass {self.rel}, '
                f'with --root {self.root} or from a directory inside the root')

    def test_show_cases_a_to_g(self):
        repository_target = str((self.root / self.rel).relative_to(self.repo))
        for label, directory, target, explicit, code, hint in (
                ('A', self.repo, repository_target, False, 'E-NO-ROOT', True),
                ('B', self.repo, repository_target, True, 'E-PATH-ESCAPE', True),
                ('C', self.repo, self.rel, True, None, False),
                ('D', self.repo, str(self.root / self.rel), True, 'E-PATH-ESCAPE', True),
                ('E', self.repo, 'missing.md', True, 'E-PATH-ESCAPE', False),
                ('F', self.root, self.rel, False, None, False),
                ('G', self.empty, 'missing.md', False, 'E-NO-ROOT', False)):
            with self.subTest(case=label):
                args = ['show', target, '--body'] + (['--root', str(self.root)] if explicit else [])
                rc, out, err = self.run_cli(directory, *args)
                if code is None:
                    self.assertEqual((rc, out, err), (0, self.body, ''))
                else:
                    self.assertEqual(rc, 1)
                    self.assertEqual(out, b'')
                    self.assertTrue(err.startswith(code + '\n'), err)
                    if label == 'A':
                        self.assertIn(f'{self.repo} holds .engine/ but no relay record', err)
                    if code == 'E-PATH-ESCAPE':
                        self.assertIn(f'no filed relay is {target} under the root {self.root}', err)
                    self.assertEqual('hint:' in err, hint)
                    if hint:
                        self.assertIn(self.hint(self.root / self.rel), err)

    def test_hint_uses_the_client_working_directory(self):
        # CLI is a distinct process; the daemon remains in the suite's cwd.
        client_directory = self.base / 'client'
        client_directory.mkdir()
        alias = client_directory / 'visible-root'
        alias.symlink_to(self.root, target_is_directory=True)
        rc, _, err = self.run_cli(client_directory, 'show', 'visible-root/' + self.rel,
                                  '--root', str(self.root))
        self.assertEqual(rc, 1)
        self.assertIn(self.hint(self.root / self.rel), err)

    def test_every_discovering_command_without_root(self):
        self.assertEqual(len(COMMANDS), 21)
        for directory in (self.empty, self.repo):
            for command in COMMANDS:
                with self.subTest(directory=directory, command=command):
                    rc, _, err = self.run_cli(directory, *command)
                    self.assertEqual(rc, 1)
                    self.assertTrue(err.startswith('E-NO-ROOT\n'), err)
                    self.assertNotIn('E-DAEMON-DOWN', err)
                    self.assertNotIn('unexpected error', err)
                    expected = (f'no relay root at or above {directory}' if directory == self.empty
                                else f'{directory} holds .engine/ but no relay record')
                    self.assertIn(expected, err)

    def test_root_given_answers_equal_base(self):
        self.running.stop()
        draft = self.root / '.engine/drafts/stopped.md'
        draft.parent.mkdir(parents=True, exist_ok=True)
        draft.write_text(DRAFT)
        for command in (('status',), ('submit', '.engine/drafts/stopped.md', '--key', self.key),
                        ('roster',), ('seat', 'show', 'identity-matrix.pair.planner')):
            with self.subTest(command=command):
                rc, _, err = self.run_cli(self.empty, *command, '--root', str(self.root))
                self.assertEqual(rc, 1)
                self.assertTrue(err.startswith('E-DAEMON-DOWN\n'), err)
        for root, expected in ((self.empty, 'E-ROOT-NOT-FOUND'), (self.repo, 'E-DAEMON-DOWN')):
            rc, _, err = self.run_cli(self.empty, 'status', '--root', str(root))
            self.assertEqual(rc, 1)
            self.assertTrue(err.startswith(expected + '\n'), err)

    def test_unsafe_values_render_as_rejected_and_omit_the_hint(self):
        for char in ('\u2028', '\x01'):
            with self.subTest(char=repr(char), field='directory'):
                directory = self.base / ('unsafe' + char)
                directory.mkdir()
                rc, _, err = self.run_cli(directory, 'show', 'missing')
                self.assertEqual(rc, 1)
                self.assertTrue(err.startswith('E-NO-ROOT\n'), err)
                self.assertIn('unrecognized-input (sha256:', err)
                self.assertNotIn('hint:', err)
                self.assertNotIn(char, err)
            for field in ('target', 'root'):
                with self.subTest(char=repr(char), field=field):
                    root = self.root if field == 'target' else self.base / ('root' + char)
                    (root / '.engine').mkdir(parents=True, exist_ok=True)
                    target = root / ('target' + (char if field == 'target' else ''))
                    target.write_text('existing file')
                    refusal = errors.error_for('E-PATH-ESCAPE', variant='relay-not-found',
                                               target=str(target), root=str(root))
                    self.assertIn('unrecognized-input (sha256:', refusal.cause)
                    err = io.StringIO()
                    with cwd(self.empty), patch.object(client, 'request', side_effect=client.RemoteError(refusal.as_dict())), contextlib.redirect_stderr(err):
                        rc = cli.main(['show', str(target), '--root', str(root)])
                    self.assertEqual(rc, 1)
                    self.assertNotIn('hint:', err.getvalue())
                    self.assertNotIn(char, err.getvalue())

    def test_hint_never_raises(self):
        target = self.root / 'loop'
        target.symlink_to('loop')
        rc, out, err = self.run_cli(self.empty, 'show', str(target), '--root', str(self.root))
        self.assertEqual((rc, out), (1, b''))
        self.assertTrue(err.startswith('E-PATH-ESCAPE\n'), err)
        self.assertNotIn('hint:', err)
        self.assertNotIn('unexpected error', err)
        resolve = Path.resolve
        def loop_error(path, *args, **kwargs):
            if path == target:
                raise RuntimeError('Symlink loop')
            return resolve(path, *args, **kwargs)
        err = io.StringIO()
        with cwd(self.empty), patch.object(Path, 'resolve', loop_error), contextlib.redirect_stderr(err):
            rc = cli.main(['show', str(target), '--root', str(self.root)])
        self.assertEqual(rc, 1)
        self.assertTrue(err.getvalue().startswith('E-PATH-ESCAPE\n'), err.getvalue())
        self.assertNotIn('hint:', err.getvalue())
        self.assertNotIn('unexpected error', err.getvalue())

    def test_hint_shows_non_ascii_paths_verbatim(self):
        root = self.base / '文档' / '根'
        root.mkdir(parents=True)
        _, did = cid_did()
        running = RunningDaemon(str(root), did, socket_name=str(self.base / 'unicode-s')).start()
        self.addCleanup(running.stop)
        target = root / '消息.md'
        target.write_text('not a filed relay')
        rc, out, err = self.run_cli(self.empty, 'show', str(target), '--root', str(root))
        self.assertEqual((rc, out), (1, b''))
        self.assertTrue(err.startswith('E-PATH-ESCAPE\n'), err)
        self.assertIn(f'hint: {target} is inside the relay root {root}; pass 消息.md, '
                      f'with --root {root} or from a directory inside the root', err)

    def test_no_hint_when_the_target_is_root_relative(self):
        (self.root / 'unfiled.md').write_text('not a filed relay')
        rc, out, err = self.run_cli(self.root, 'show', 'unfiled.md')
        self.assertEqual((rc, out), (1, b''))
        self.assertTrue(err.startswith('E-PATH-ESCAPE\n'), err)
        self.assertIn('no filed relay is unfiled.md', err)
        self.assertNotIn('hint:', err)

    def test_hint_guard_covers_path_resolution_only(self):
        # A rendering failure must reach main's unexpected-error handler.
        from relay_engine import strings
        emit = strings.emit
        def fail_hint(stream, key, *args, **kwargs):
            if key == 'show-root-hint':
                raise RuntimeError('hint rendering failed')
            return emit(stream, key, *args, **kwargs)
        err = io.StringIO()
        with cwd(self.repo), patch.object(strings, 'emit', side_effect=fail_hint), contextlib.redirect_stderr(err):
            rc = cli.main(['show', str(self.root / self.rel), '--root', str(self.root)])
        self.assertEqual(rc, 1)
        self.assertIn('E-PATH-ESCAPE', err.getvalue())
        self.assertIn('unexpected error', err.getvalue())
        self.assertLess(err.getvalue().index('E-PATH-ESCAPE'),
                        err.getvalue().index('unexpected error'))

    def test_root_resolve_runtime_error_omits_the_hint(self):
        target = self.root / 'unfiled.md'
        target.write_text('not a filed relay')
        resolve = Path.resolve
        root = Path(str(self.root))

        def loop_error(path, *args, **kwargs):
            if path == root:
                raise RuntimeError('Symlink loop')
            return resolve(path, *args, **kwargs)

        err = io.StringIO()
        with cwd(self.empty), patch.object(Path, 'resolve', loop_error):
            with contextlib.redirect_stderr(err):
                rc = cli.main(['show', str(target), '--root', str(self.root)])
        self.assertEqual(rc, 1)
        self.assertTrue(err.getvalue().startswith('E-PATH-ESCAPE\n'))
        self.assertNotIn('hint:', err.getvalue())
        self.assertNotIn('unexpected error', err.getvalue())


class TestItem11Diagnostics(unittest.TestCase):
    """Item 11 (DD-v3-engine § 10): typed diagnostics through the real CLI."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.root = self.base / 'root'
        self.root.mkdir()
        self.outside = self.base / 'outside'
        self.outside.mkdir()
        self.cid, did = cid_did()
        self.running = RunningDaemon(str(self.root), did, socket_name=str(self.base / 's')).start()
        self.addCleanup(self.running.stop)

    def run_cli(self, *args, env=None):
        result = subprocess.run([sys.executable, str(RELAY), *args], cwd=self.base,
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, env=env, timeout=60)
        return result.returncode, result.stdout.decode(), result.stderr.decode()

    def code(self, stderr):
        return stderr.splitlines()[0] if stderr else ''

    def assert_ready(self):
        returncode, stdout, stderr = self.run_cli('status', '--root', str(self.root))
        self.assertEqual((returncode, stderr), (0, ''))
        self.assertEqual(json.loads(stdout)['daemon']['state'], 'ready')

    def declare_from(self, path):
        return self.run_cli('seat', 'declare', '--from-file', str(path), '--key', 'k',
                            '--root', str(self.root))

    def test_from_file_missing(self):
        missing = self.base / 'missing.txt'
        returncode, _, stderr = self.declare_from(missing)
        self.assertEqual((returncode, self.code(stderr)), (1, 'E-FILE-MISSING'))
        self.assertIn(str(missing), stderr)
        self.assertIn('no such file', stderr)
        # positive control: a readable file gets past the read to a later rule
        present = self.base / 'present.txt'
        present.write_text('p.planner Planner\n')
        returncode, _, stderr = self.declare_from(present)
        self.assertNotEqual(self.code(stderr), 'E-FILE-MISSING')

    def test_from_file_directory(self):
        returncode, _, stderr = self.declare_from(self.outside)
        self.assertEqual((returncode, self.code(stderr)), (1, 'E-FILE-MISSING'))
        self.assertIn(str(self.outside), stderr)
        self.assertIn('directory', stderr)

    def test_root_outside(self):
        returncode, _, stderr = self.run_cli('status', '--root', str(self.outside))
        self.assertEqual((returncode, self.code(stderr)), (1, 'E-ROOT-NOT-FOUND'))
        self.assertIn(str(self.outside), stderr)
        self.assertNotIn('unexpected error', stderr)
        self.assert_ready()  # positive control: the served root answers

    def test_corrupt_carrier(self):
        carrier = self.base / 'corrupt.bundle'
        carrier.write_bytes(b'not a record')
        returncode, _, stderr = self.run_cli('adopt-ruling', str(carrier), '--root', str(self.root))
        self.assertEqual((returncode, self.code(stderr)), (1, 'E-CARRIER-INVALID'))
        self.assertNotIn('E-DAEMON-DOWN', stderr)
        self.assert_ready()

    def test_wrong_field_carrier(self):
        from relay_engine.jcs import frame_record
        carrier = self.base / 'wrong.bundle'
        carrier.write_bytes(frame_record({'v': 1, 'x': 1}))
        returncode, _, stderr = self.run_cli('adopt-ruling', str(carrier), '--root', str(self.root))
        self.assertEqual((returncode, self.code(stderr)), (1, 'E-CARRIER-FIELD'))
        self.assert_ready()


class TestItem11Fold(TestItem11Diagnostics):
    """PR-4 fold D3-D7: every unusable --root or file argument gets its typed code."""

    def assert_typed(self, result, code, *phrases):
        returncode, _, stderr = result
        self.assertEqual((returncode, self.code(stderr)), (1, code), stderr)
        self.assertNotIn('unexpected error', stderr)
        for phrase in phrases:
            self.assertIn(phrase, stderr)

    def locked(self, path):
        path.mkdir()
        os.chmod(path, 0)
        self.addCleanup(os.chmod, path, 0o700)
        return path

    def test_root_failures(self):  # D3
        regular = self.base / 'file.txt'
        regular.write_text('x\n')
        daemon_json = self.root / '.engine' / 'daemon.json'
        self.assertTrue(daemon_json.is_file())
        os.symlink('loop', self.base / 'loop')
        cases = [(regular, 'not a directory'), (daemon_json, 'not a directory'),
                 (self.base / 'loop', 'too many levels of symbolic links'),
                 (self.base / ('x' * 300), 'file name too long')]
        if os.geteuid() != 0:
            cases.append((self.locked(self.base / 'locked') / 'inner', 'permission denied'))
        for path, reason in cases:
            with self.subTest(reason=reason):
                self.assert_typed(self.run_cli('status', '--root', str(path)),
                                  'E-ROOT-NOT-FOUND', reason)
        self.assert_typed(self.run_cli('status', '--root', str(self.outside)),
                          'E-ROOT-NOT-FOUND', str(self.outside),
                          'no directory at or above it holds .engine/')
        self.assert_ready()

    def carriers(self):
        os.mkfifo(self.base / 'fifo')
        target = self.base / 'real.bundle'
        target.write_bytes(b'x')
        os.symlink(target, self.base / 'link.bundle')
        return ((self.base / 'missing.bundle', 'no such file'),
                (self.outside, 'a directory'),
                (self.base / 'fifo', 'a FIFO'),
                (self.base / 'link.bundle', 'a symlink'))

    def test_carrier_file_arguments(self):  # D4, D5
        cases = self.carriers()
        for path, reason in cases:
            for command in ('adopt-ruling', 'adopt-commission'):
                with self.subTest(command=command, reason=reason):
                    self.assert_typed(self.run_cli(command, str(path), '--root', str(self.root)),
                                      'E-FILE-MISSING', str(path), reason)
        fresh = self.base / 'fresh'
        fresh.mkdir()
        for path, reason in cases:
            with self.subTest(command='daemon start', reason=reason):
                self.assert_typed(self.run_cli('daemon', 'start', '--root', str(fresh),
                                               '--commissioned-by', str(path)),
                                  'E-FILE-MISSING', str(path), reason)
        self.assertFalse((fresh / '.engine').exists())  # refused before any launch
        self.assert_ready()

    def test_from_file_reasons(self):  # D5, D7
        os.mkfifo(self.base / 'fifo')
        latin = self.base / 'latin.txt'
        latin.write_bytes(b'p.planner Planner caf\xe9\n')
        cases = [(self.base / 'fifo', 'a FIFO'), (latin, 'not UTF-8 text')]
        if os.geteuid() != 0:
            denied = self.base / 'denied.txt'
            denied.write_text('p.planner Planner\n')
            os.chmod(denied, 0)
            self.addCleanup(os.chmod, denied, 0o600)
            cases.append((denied, 'permission denied'))
        for path, reason in cases:
            with self.subTest(reason=reason):
                self.assert_typed(self.declare_from(path), 'E-FILE-MISSING', str(path), reason)
        # a relative argument is shown as the absolute path it names (M6)
        self.assert_typed(self.run_cli('seat', 'declare', '--from-file', 'gone.txt', '--key', 'k',
                                       '--root', str(self.root)),
                          'E-FILE-MISSING', str(self.base / 'gone.txt'), 'no such file')

    def test_from_file_utf8_under_any_locale(self):  # D6, gate G-E1
        """--from-file is UTF-8 whatever the locale.  Two files, because which one catches a
        reader that decodes with the locale's encoding depends on that encoding: under
        ISO-8859-1 (the mac leg) such a reader accepts the Latin-1 file; under ASCII (the linux
        leg, which lacks en_US.ISO8859-1) it refuses the UTF-8 file."""
        latin = self.base / 'latin.txt'
        latin.write_bytes(b'p.planner Planner caf\xe9\n')
        utf8 = self.base / 'utf8.txt'
        utf8.write_bytes(b'p.planner Planner caf\xc3\xa9\n')
        env = dict(os.environ, LC_ALL='en_US.ISO8859-1', LANG='en_US.ISO8859-1',
                   PYTHONUTF8='0')
        env.pop('PYTHONIOENCODING', None)
        probe = subprocess.run([sys.executable, '-c',
                                'import locale; print(locale.getpreferredencoding(False))'],
                               env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True)
        encoding = probe.stdout.strip()
        self.assertNotEqual(encoding.upper().replace('-', ''), 'UTF8',
                            'the control needs a locale whose preferred encoding is not UTF-8;'
                            ' got %r' % encoding)
        self.assert_typed(self.run_cli('seat', 'declare', '--from-file', str(latin), '--key', 'k',
                                       '--root', str(self.root), env=env),
                          'E-FILE-MISSING', 'not UTF-8 text')
        # the UTF-8 file gets past the read to a later rule
        returncode, _, stderr = self.run_cli('seat', 'declare', '--from-file', str(utf8),
                                             '--key', 'k', '--root', str(self.root), env=env)
        self.assertNotEqual(self.code(stderr), 'E-FILE-MISSING', stderr)
        self.assertNotIn('unexpected error', stderr)


class _StatusHarness:
    def _status(self, connection, root="/unused-test-root"):
        record = {"version": 1, "state": "ready", "socket": "/unused-test-socket"}
        out, err = io.StringIO(), io.StringIO()
        with patch.object(client, "discover_root", return_value=str(root)), \
                patch.object(client, "_daemon_record", return_value=record), \
                patch.object(client.socket, "socket", return_value=connection), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            result = cli.main(["status", "--root", str(root), "--timeout", "1"])
        self.assertEqual(out.getvalue(), "")
        return result, err.getvalue()


class TestTimeoutDiagnostics(_StatusHarness, unittest.TestCase):
    def test_timeout_exit_codes_and_explanations(self):
        for stage, label, exit_code in (
            ("connect", "E-REQUEST-NOT-SENT", 3),
            ("sendall", "E-REQUEST-NOT-SENT", 3),
            ("recv", "E-REQUEST-UNANSWERED", 4),
        ):
            with self.subTest(stage=stage):
                connection = Mock()
                getattr(connection, stage).side_effect = TimeoutError("scripted deadline")
                rc, err = self._status(connection)
                self.assertEqual(rc, exit_code, err)
                self.assertEqual(err.splitlines()[0], label)
                self.assertIn("cause:", err)
                self.assertIn("remedy:", err)
                self.assertNotIn("unexpected error", err)
                if stage == "recv":
                    self.assertIn("unknown", err)
                    self.assertIn(
                        "remedy: before retrying, check whether it took effect; "
                        "sending the same draft again replays it rather than filing it twice", err)
                    self.assertNotIn("INDEX.md", err)
                    self.assertNotIn("submission key", err)
                    connection.sendall.assert_called_once()

    def test_closed_after_send_is_unanswered(self):
        connection = Mock()
        received = []

        def read_then_close(_maximum):
            message, = client.FrameDecoder().feed(connection.sendall.call_args.args[0])
            received.append(json.loads(message)["op"])
            return b""

        connection.recv.side_effect = read_then_close
        rc, err = self._status(connection)
        self.assertEqual(received, ["status"])
        connection.connect.assert_called_once()
        connection.sendall.assert_called_once()
        connection.recv.assert_called_once()
        self.assertEqual(rc, 4, err)
        self.assertEqual(err.splitlines()[0], "E-REQUEST-UNANSWERED")

    def test_reset_after_send_is_unanswered(self):
        connection = Mock()
        connection.recv.side_effect = ConnectionResetError("scripted reset")
        rc, err = self._status(connection)
        connection.connect.assert_called_once()
        connection.sendall.assert_called_once()
        connection.recv.assert_called_once()
        self.assertEqual(rc, 4, err)
        self.assertEqual(err.splitlines()[0], "E-REQUEST-UNANSWERED")

    def test_refused_before_send_stays_down(self):
        for stage, failure in (
            ("connect", ConnectionRefusedError("scripted refusal")),
            ("sendall", BrokenPipeError("scripted broken pipe")),
        ):
            with self.subTest(stage=stage):
                connection = Mock()
                getattr(connection, stage).side_effect = failure
                rc, err = self._status(connection)
                connection.connect.assert_called_once()
                self.assertEqual(connection.sendall.call_count, int(stage == "sendall"))
                connection.recv.assert_not_called()
                self.assertEqual(err.splitlines()[0], "E-DAEMON-DOWN")
                self.assertNotEqual(rc, 4, err)

    def test_plain_oserror_after_send_is_unanswered(self):
        connection = Mock()
        connection.recv.side_effect = OSError("scripted read failure")
        rc, err = self._status(connection)
        self.assertEqual((rc, err.splitlines()[0]),
                         (4, "E-REQUEST-UNANSWERED"))
        connection.sendall.assert_called_once()


class TestUnreadableReply(_StatusHarness, unittest.TestCase):
    def _case(self, label):
        conn = Mock()
        fault = None

        def receive(_size):
            sent, = client.FrameDecoder().feed(conn.sendall.call_args.args[0])
            reply = {"v": 1, "id": json.loads(sent)["id"], "ok": True,
                     "result": {}}
            if label == "not-object":
                reply = []
            elif label == "id":
                reply["id"] = "wrong"
            elif label == "version":
                reply["v"] = 2
            elif label == "ok":
                reply["ok"] = 1
            elif label == "keys":
                reply["extra"] = True
            elif label == "no-code":
                reply.pop("result")
                reply.update(ok=False, error={})
            return client.encode_frame(reply)

        conn.recv.side_effect = receive
        seam = contextlib.nullcontext()
        if label == "framing":
            fault = cli.daemon.WireFault(errors.error_for("E-ENVELOPE"))
            seam = patch.object(client, "FrameDecoder",
                                return_value=Mock(feed=Mock(side_effect=fault)))
            conn.recv.side_effect = None
            conn.recv.return_value = b"fixture"
        elif label in {"utf8", "json", "large-integer", "deep-array"}:
            decoded = {"utf8": b"\xff", "json": b"{",
                       "large-integer": b"1" * 5000,
                       "deep-array": b"[" * 200000 + b"0" + b"]" * 200000}[label]
            seam = patch.object(client, "FrameDecoder",
                                return_value=Mock(feed=Mock(return_value=[decoded])))
            conn.recv.side_effect = None
            conn.recv.return_value = b"fixture"
        return conn, seam, fault

    cases = ("framing", "utf8", "json", "large-integer", "deep-array",
             "not-object", "id", "version",
             "ok", "keys", "no-code")

    def test_unreadable_reply_after_send_is_unanswered(self):
        record = {"version": 1, "state": "ready", "socket": "/unused-test-socket"}
        for label in self.cases:
            with self.subTest(label=label):
                conn, seam, original = self._case(label)
                with (seam, patch.object(client, "_daemon_record", return_value=record),
                      patch.object(client.socket, "socket", return_value=conn)):
                    with self.assertRaises(client.RemoteError) as caught:
                        client.request("/unused-test-root", "status", {}, cid={})
                self.assertEqual(caught.exception.code, "E-REQUEST-UNANSWERED")
                if original is not None:
                    self.assertIs(caught.exception.__cause__, original)
                expected = {"framing": cli.daemon.WireFault,
                            "utf8": UnicodeDecodeError, "json": json.JSONDecodeError,
                            "deep-array": RecursionError}
                self.assertIs(type(caught.exception.__cause__),
                              expected.get(label, ValueError))
                conn.sendall.assert_called_once()

    def test_excluded_failures_unchanged(self):
        record = {"version": 1, "state": "ready", "socket": "/unused-test-socket"}
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            (root / ".engine").mkdir()
            for stage, failure, code in (
                ("connect", TimeoutError(), "E-REQUEST-NOT-SENT"),
                ("connect", ConnectionRefusedError(), "E-DAEMON-DOWN"),
                ("recv", TimeoutError(), "E-REQUEST-UNANSWERED"),
                ("recv", ConnectionResetError(), "E-REQUEST-UNANSWERED"),
                ("recv", OSError(), "E-REQUEST-UNANSWERED"),
            ):
                with self.subTest(stage=stage, failure=type(failure)):
                    conn = Mock()
                    getattr(conn, stage).side_effect = failure
                    with (patch.object(client, "_daemon_record", return_value=record),
                          patch.object(client.socket, "socket", return_value=conn)):
                        with self.assertRaises(client.RemoteError) as caught:
                            client.request(root, "status", {}, cid={})
                    self.assertEqual(caught.exception.code, code)
                    self.assertFalse(caught.exception.unreadable_reply)

            with (patch.object(client, "_daemon_record", return_value=record),
                  patch.object(client.socket, "socket") as dial,
                  patch.object(client, "encode_frame", side_effect=TypeError("encode"))):
                with self.assertRaisesRegex(TypeError, "^encode$"):
                    client.request(root, "status", {}, cid={})
                dial.return_value.sendall.assert_not_called()

            with patch.object(client, "_daemon_record", return_value=record):
                with self.assertRaises(client.RemoteError) as caught:
                    client.request(root, "submit", {}, cid={})
            self.assertEqual(caught.exception.code, "E-VERSION-MISMATCH")
            self.assertFalse(caught.exception.unreadable_reply)

            conn = Mock()
            def registered_reply(_size):
                sent, = client.FrameDecoder().feed(conn.sendall.call_args.args[0])
                return client.encode_frame({
                    "v": 1, "id": json.loads(sent)["id"], "ok": False,
                    "error": errors.error_for("E-DAEMON-DOWN").as_dict(),
                })
            conn.recv.side_effect = registered_reply
            rc, err = self._status(conn, root)
            self.assertEqual((rc, err.splitlines()[0]), (1, "E-DAEMON-DOWN"))
            self.assertFalse((root / ".engine/client-diagnostics.log").exists())

    def test_unreadable_reply_writes_one_record(self):
        envelope_frames = {}
        for label in self.cases:
            with self.subTest(label=label), tempfile.TemporaryDirectory() as temp:
                root = Path(temp).resolve()
                (root / ".engine").mkdir()
                conn, seam, _ = self._case(label)
                with seam:
                    rc, err = self._status(conn, root)
                self.assertEqual((rc, err.splitlines()[0]),
                                 (4, "E-REQUEST-UNANSWERED"))
                path = root / ".engine/client-diagnostics.log"
                record, = map(json.loads, path.read_text().splitlines())
                expected = {"framing": "WireFault", "utf8": "UnicodeDecodeError",
                            "json": "JSONDecodeError",
                            "deep-array": "RecursionError"}.get(label, "ValueError")
                self.assertEqual(record["exception"].rsplit(".", 1)[-1], expected)
                self.assertIn(expected, err.splitlines()[-1])
                self.assertIn(str(path), err.splitlines()[-1])
                if label in {"id", "version"}:
                    envelope_frames[label] = record["frames"][-1]
        self.assertEqual(envelope_frames["id"]["function"], "request")
        self.assertEqual(envelope_frames["version"]["function"], "request")
        self.assertNotEqual(envelope_frames["id"]["line"], envelope_frames["version"]["line"])

    def test_timeout_writes_no_record(self):
        for failure in (TimeoutError(), OSError()):
            with self.subTest(failure=type(failure)), tempfile.TemporaryDirectory() as temp:
                root = Path(temp).resolve()
                (root / ".engine").mkdir()
                conn = Mock()
                conn.recv.side_effect = failure
                rc, err = self._status(conn, root)
                self.assertEqual(rc, 4)
                self.assertIn(errors.error_for("E-REQUEST-UNANSWERED").remedy, err)
                self.assertFalse((root / ".engine/client-diagnostics.log").exists())


class TestClientDiagnosticRecords(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.scratch = Path(scratch.name).resolve()
        self.root = self.scratch / "store"
        self.engine = self.root / ".engine"
        self.engine.mkdir(parents=True)
        self.log = self.engine / "client-diagnostics.log"

    def _catch_all(self, *, establish_root=True, fault=None):
        def handler(args):
            if establish_root:
                cli._command_root(args)
            if fault is not None:
                fault()
            raise RuntimeError("sentinel-keeps-no-message or fixture-secret-arg")

        err = io.StringIO()
        with (patch.object(cli, "_cmd_submit", handler),
              patch.object(client, "discover_root", return_value=str(self.root)),
              contextlib.redirect_stderr(err)):
            rc = cli.main(["submit", "fixture-secret-arg", "--key", "fixture-key",
                           "--root", str(self.root)])
        self.assertEqual(rc, 1)
        self.assertEqual(err.getvalue().splitlines()[0], "unexpected error")
        self.assertNotIn("fixture-secret-arg", err.getvalue())
        return err.getvalue()

    def _seed(self, data=b"", mode=0o600):
        self.log.write_bytes(data)
        self.log.chmod(mode)

    def test_rejected_value_branch_unchanged(self):
        def handler(args):
            cli._command_root(args)
            raise client.RemoteError({"code": "E-FUTURE-DAEMON", "cause": "future cause",
                                      "remedy": "future remedy", "cls": "wire"})

        err = io.StringIO()
        with patch.object(cli, "_cmd_status", handler), contextlib.redirect_stderr(err):
            rc = cli.main(["status", "--root", str(self.root)])
        self.assertEqual(rc, 1)
        self.assertEqual(err.getvalue(), "unexpected error\n"
                         "unrecognized-input (sha256:ae11568440b6, length 87)\n")
        self.assertFalse(self.log.exists())

    def test_engine_error_writes_no_record(self):
        def handler(args):
            cli._command_root(args)
            raise errors.error_for("E-DAEMON-DOWN")

        err = io.StringIO()
        with patch.object(cli, "_cmd_status", handler), contextlib.redirect_stderr(err):
            rc = cli.main(["status", "--root", str(self.root)])
        self.assertEqual((rc, err.getvalue().splitlines()[0]), (1, "E-DAEMON-DOWN"))
        self.assertFalse(self.log.exists())

    def test_catch_all_writes_class_and_frames_only(self):
        self.assertIn(str(self.log), self._catch_all())
        self.assertEqual(stat.S_IMODE(self.log.stat().st_mode), 0o600)
        raw = self.log.read_bytes()
        self.assertTrue(raw.endswith(b"\n"))
        record, = map(json.loads, raw.splitlines())
        self.assertEqual(set(record), {"timestamp", "command", "exception", "frames"})
        self.assertEqual(record["command"], "submit")
        self.assertTrue(record["timestamp"].endswith("Z"))
        self.assertEqual(record["exception"], "builtins.RuntimeError")
        self.assertTrue(record["frames"])
        self.assertLessEqual(len(record["frames"]), 20)
        for frame in record["frames"]:
            self.assertEqual(set(frame), {"file", "line", "function"})
            self.assertFalse(Path(frame["file"]).is_absolute())
            self.assertNotIn("..", Path(frame["file"]).parts)
        for forbidden in (b"sentinel-keeps-no-message", b"fixture-secret-arg",
                          b"fixture-key"):
            self.assertNotIn(forbidden, raw)

    def test_diagnostic_unshowable_path_uses_rejected_form(self):
        self.root = self.root.rename(self.scratch / "store\ncontinues")
        self.engine = self.root / ".engine"
        self.log = self.engine / "client-diagnostics.log"
        raw = os.fsencode(self.log)
        rejected = f"unrecognized-input (sha256:{hashlib.sha256(raw).hexdigest()[:12]}, length {len(raw)})"
        self.assertEqual(self._catch_all().splitlines(), [
            "unexpected error",
            f"client diagnostic kept for builtins.RuntimeError in {rejected}",
        ])
        self.assertTrue(self.log.is_file())
        self._seed(b"x" * 65535)
        self.assertEqual(self._catch_all().splitlines(), [
            "unexpected error",
            f"client diagnostic log full: {rejected}",
        ])
        self.assertEqual(self.log.read_bytes(), b"x" * 65535)

    def test_diagnostic_no_root_no_write(self):
        self.assertEqual(self._catch_all(establish_root=False), "unexpected error\n")
        self.assertEqual(list(self.engine.iterdir()), [])

    def test_diagnostic_refuses_unsafe_targets(self):
        outside = self.scratch / "outside"
        outside.write_bytes(b"unchanged")
        outside.chmod(0o600)
        for case in ("symlink-folder", "symlink-log", "hard-link", "mode",
                     "foreign-owner", "fifo", "not-regular"):
            with self.subTest(case=case):
                target = self.log
                seam = contextlib.nullcontext()
                if case == "symlink-folder":
                    target = self.engine
                    target.rmdir()
                    target.symlink_to(self.scratch, target_is_directory=True)
                elif case == "symlink-log":
                    target.symlink_to(outside)
                elif case == "hard-link":
                    outside.chmod(0o600)
                    os.link(outside, target)
                elif case == "mode":
                    self._seed(b"unchanged", 0o644)
                elif case in {"foreign-owner", "not-regular"}:
                    self._seed(b"unchanged")
                    real_fstat = os.fstat
                    target_inode = target.stat().st_ino
                    def invalid_stat(fd):
                        info = real_fstat(fd)
                        if info.st_ino != target_inode:
                            return info
                        values = list(info)
                        if case == "foreign-owner":
                            values[4] = os.getuid() + 1
                        else:
                            values[0] = stat.S_IFIFO | 0o600
                        return os.stat_result(values)
                    seam = patch.object(cli.os, "fstat", side_effect=invalid_stat)
                elif case == "fifo":
                    os.mkfifo(target, 0o600)
                try:
                    with seam:
                        if case == "fifo":
                            result = subprocess.run(
                                [sys.executable, "-c", self._failure_script, str(self.root)],
                                capture_output=True, timeout=CHILD_WAIT_S)
                            self.assertEqual(result.returncode, 1)
                            self.assertIn(b"client diagnostic not kept",
                                          result.stderr.splitlines())
                        else:
                            self.assertIn("client diagnostic not kept", self._catch_all().splitlines())
                    self.assertEqual(outside.read_bytes(), b"unchanged")
                    if case in {"mode", "foreign-owner", "not-regular"}:
                        self.assertEqual(target.read_bytes(), b"unchanged")
                    self.assertFalse((self.scratch / self.log.name).exists())
                finally:
                    target.unlink()
                    if case == "symlink-folder":
                        self.engine.mkdir()

    def test_diagnostic_bounds(self):
        def recurse(depth):
            if depth:
                recurse(depth - 1)
            else:
                raise type("X" * 1000, (RuntimeError,), {})()
        self.assertIn(str(self.log), self._catch_all(fault=lambda: recurse(100)))
        raw = self.log.read_bytes()
        self.assertLessEqual(len(raw), 2048)
        record = json.loads(raw)
        self.assertEqual(len(record["exception"]), 128)
        self.assertLessEqual(len(record["frames"]), 20)
        self.assertEqual(record["frames"][-1]["function"], "recurse")
        content = b"x" * 65535
        self._seed(content)
        err = self._catch_all()
        self.assertIn(f"client diagnostic log full: {self.log}", err.splitlines())
        self.assertEqual(self.log.read_bytes(), content)

    def test_diagnostic_exact_cap(self):
        cap = 65536
        record = b'{}\n'
        for size, expected in ((cap - len(record), "kept"), (cap - len(record) + 1, "full")):
            with self.subTest(size=size):
                content = b"x" * size
                self._seed(content)
                self.assertEqual(cli._append_diagnostic(self.root, record), expected)
                self.assertEqual(self.log.read_bytes(),
                                 content + (record if expected == "kept" else b""))

    _failure_script = """import sys
from relay_engine import cli
def fail(args):
    cli._command_root(args)
    raise RuntimeError()
cli._cmd_status = fail
sys.exit(cli.main(["status", "--root", sys.argv[1]]))
"""

    def test_diagnostic_overlapping_clients(self):
        self._seed(b'{}\n' * 21700)
        procs = [subprocess.Popen(
            [sys.executable, "-c", self._failure_script, str(self.root)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE) for _ in range(8)]
        try:
            reports = [proc.communicate(timeout=CHILD_WAIT_S)[1] for proc in procs]
        finally:
            for proc in procs:
                if proc.poll() is None:
                    proc.kill()
                    proc.communicate()
        self.assertTrue(all(proc.returncode == 1 for proc in procs))
        raw = self.log.read_bytes()
        self.assertLessEqual(len(raw), 65536)
        records = list(map(json.loads, raw.splitlines()))[21700:]
        kept_suffix = b" in " + os.fsencode(self.log)
        kept = sum(any(line.startswith(b"client diagnostic kept for builtins.RuntimeError")
                       and line.endswith(kept_suffix) for line in report.splitlines())
                   for report in reports)
        self.assertGreater(kept, 0)
        self.assertEqual(kept, len(records))

    def test_diagnostic_short_write_not_kept(self):
        original = os.write
        with patch.object(cli.os, "write",
                          side_effect=lambda fd, raw: original(fd, raw[:4])):
            self.assertIn("client diagnostic not kept", self._catch_all().splitlines())
        self.assertEqual(len(self.log.read_bytes()), 4)

    def test_diagnostic_unwritable_keeps_exit(self):
        self.engine.chmod(0o500)
        try:
            self.assertIn("client diagnostic not kept", self._catch_all().splitlines())
            self.assertFalse(self.log.exists())
        finally:
            self.engine.chmod(0o700)

    def test_diagnostic_lock_busy_keeps_exit(self):
        self._seed(b"unchanged")
        with self.log.open("rb") as locked:
            fcntl.flock(locked, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertIn("client diagnostic not kept", self._catch_all().splitlines())
        self.assertEqual(self.log.read_bytes(), b"unchanged")
