"""Foreground serving, frame budgets and lifecycle on per-test scratch stores."""
import base64
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from contextlib import ExitStack, closing, contextmanager, redirect_stderr
from dataclasses import dataclass, replace
import fcntl
import hashlib
from io import StringIO
import itertools
import json
import os
import select
from pathlib import Path
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from relay_engine import api_compose, api_keys, api_platform, api_service
from relay_engine import daemon
from relay_engine import api_protocol as p, api_writer, jcs, lifecycle_paths, store_layout, store_steps, version
from relay_engine.tests.test_api_sessions import replace_occupant_for_test
from relay_engine.tests.test_submit import draft

P = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'
CHILD_START_S = 30
WATCHDOG_CHILD_TIMEOUT_S = 60


@dataclass(frozen=True)
class AdmissionFixture:
    idle: store_layout.IncumbentRecord
    proof: store_layout._RetainedIncumbentDisposition

    @property
    def receipt(self):
        return self.idle, self.proof


def admitted_store_fixture(root, project_id, *, project_name, seed=None):
    from relay_engine import approval_seal

    store_id = str(uuid4())
    guard, birth = store_layout.IncumbentGuard._create_new(root, store_id, project_id)
    with guard:
        idle, _ = guard.enroll_new(birth)
        birth_id, boot = lifecycle_paths._native_identity(os.getpid())
        owner = store_layout._IncumbentOwner(str(uuid4()), os.getpid(), birth_id, boot, 'fixture', 'off')
        armed = guard.arm(idle, owner)
        with tempfile.TemporaryDirectory(prefix='birth-seal-', dir=Path(root).parent) as scratch:
            with approval_seal.install_for_root(Path(scratch).resolve(), clock_ms=lambda: 1,
                                                report=lambda _: None):
                guard._materialize_birth(armed, project_name=project_name, now_ms=1)
        if seed is not None:
            seed(root)
        proof = guard._retirement_proof(armed, b'disposable fixture Store handles closed')
        idle = guard.retire(armed, proof)
    return AdmissionFixture(idle, proof)


def runtime_home(testcase):
    """Give a test its own short, private HOME and XDG_RUNTIME_DIR, so its serves use a fixture runtime folder."""
    scratch = Path(tempfile.mkdtemp(prefix='rh-', dir='/tmp')).resolve()
    testcase.addCleanup(shutil.rmtree, scratch, ignore_errors=True)
    home, xdg = scratch / 'home', scratch / 'xdg'
    home.mkdir(mode=0o700)
    xdg.mkdir(mode=0o700)
    environment = patch.dict(os.environ, {'HOME': str(home), 'XDG_RUNTIME_DIR': str(xdg)})
    environment.start()
    testcase.addCleanup(environment.stop)
    return home, xdg


def wait_for_served(service, project):
    ticket = service._join_tickets.get(project)
    if ticket is None:
        raise AssertionError('fixture startup did not issue a project join ticket')
    outcome = ticket.wait(time.monotonic() + 5)
    if outcome.state != 'served':
        raise AssertionError(f'fixture join for {project}: {outcome.state} ({outcome.cause})')


@contextmanager
def low_open_file_limit():
    import resource

    limit = resource.RLIMIT_NOFILE
    original = resource.getrlimit(limit)
    constrained = (256, original[1])
    resource.setrlimit(limit, constrained)
    try:
        yield constrained
    finally:
        resource.setrlimit(limit, original)


@contextmanager
def private_idle(admission, environment=None):
    reader, writer = os.pipe()
    try:
        data = store_layout._encode_idle_receipt(*admission.receipt)
        try:
            assert os.write(writer, data) == len(data)
        finally:
            os.close(writer)
        env = dict(os.environ if environment is None else environment, ADT_PRIVATE_IDLE_FD=str(reader))
        yield reader, env
    finally:
        os.close(reader)


def seed_service_store(root, keys, tick):
    conn = store_layout.open_ledger(root, P)
    try:
        conn.execute(
            "INSERT INTO team_instances(id,project_id,name,level,opened_at,opened_by)"
            " VALUES ('team',?,'platform','pair',1,'operator')", (P,)).close()
        for role in ('planner', 'implementer'):
            conn.execute(
                "INSERT INTO seats(id,team_instance_id,role,state) VALUES (?,'team',?,'vacant')",
                (role, role)).close()
            key_id, secret = api_keys.issue_occupant_key(conn, role, next(tick))
            keys[role] = {'key_id': key_id, 'key_secret': secret}
        conn.commit()
    finally:
        conn.close()
    with closing(store_layout.open_catalogue(root)) as catalogue, catalogue:
        for key in keys.values():
            store_layout.add_key_route(catalogue, key['key_id'], P, next(tick))


def frame(op, args, number, size=None):
    raw = jcs.jcs_encode({'request_id': str(number), 'op': op, 'args': args})
    if size is not None:
        assert len(raw) <= size
        raw += b' ' * (size - len(raw))
    return len(raw).to_bytes(4, 'big') + raw


def exact(sock, size):
    parts = bytearray()
    while len(parts) < size:
        part = sock.recv(size - len(parts))
        if not part:
            raise EOFError('socket closed')
        parts.extend(part)
    return bytes(parts)


def response(sock):
    return json.loads(exact(sock, int.from_bytes(exact(sock, 4), 'big')))


class Connection:
    def __init__(self, path):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(5)
        self.sock.connect(path)
        self.number = itertools.count(1)
        self.connected = self.call('protocol.connect', {'supported': {'min': '3.0', 'max': '3.0'}})

    def call(self, op, args, size=None):
        self.sock.sendall(frame(op, args, next(self.number), size))
        return response(self.sock)

    def close(self):
        self.sock.close()


class PrefixOnlySocket:
    def __init__(self, size):
        self.prefix = size.to_bytes(4, 'big')
        self.reads = []
        self.written = bytearray()
        self.closed = False

    def recv(self, size):
        self.reads.append(size)
        if len(self.reads) != 1:
            raise AssertionError('body read before refusal')
        assert size == 4
        return self.prefix

    def sendall(self, data):
        self.written.extend(data)

    def close(self):
        self.closed = True


class QuietStderrTestCase(unittest.TestCase):
    def _callSetUp(self):
        # unittest reaches this hook when it runs a test, not on borrowed setUp calls.
        uncaptured = self.enterContext(redirect_stderr(StringIO()))
        # Registered before fixture cleanups and checked before stderr is restored.
        self.addCleanup(self._assert_no_runner_stderr, uncaptured)
        super()._callSetUp()

    def _assert_no_runner_stderr(self, uncaptured):
        self.assertEqual(uncaptured.getvalue(), '', f'{self.id()} wrote to runner stderr')


class StderrFixtureOwnershipTests(QuietStderrTestCase):
    def test_only_the_running_test_owns_stderr_capture(self):
        marker = 'stderr ownership witness'
        setup_streams = []
        body_streams = []
        make_directory = tempfile.TemporaryDirectory

        def observe_setup(*args, **kwargs):
            setup_streams.append(sys.stderr)
            return make_directory(*args, **kwargs)

        class RunningApiTest(ApiServiceTests):
            def runTest(self):
                body_streams.append(sys.stderr)
                self.addCleanup(lambda: sys.stderr.write(marker))

        with patch.object(tempfile, 'TemporaryDirectory', side_effect=observe_setup):
            with self.subTest(owner='runner'), redirect_stderr(StringIO()) as outside:
                case = RunningApiTest()
                result = case.run(unittest.TestResult())
                self.assertEqual(len(body_streams), 1, result.errors)
                self.assertIsNot(body_streams[0], outside)
                self.assertIs(setup_streams[0], body_streams[0])
                self.assertIs(sys.stderr, outside)
                self.assertEqual(outside.getvalue(), '')
                self.assertEqual(result.errors, [])
                self.assertEqual(len(result.failures), 1)
                failed, diagnostic = result.failures[0]
                self.assertIs(failed, case)
                self.assertIn(f'{case.id()} wrote to runner stderr', diagnostic)
                self.assertIn(marker, diagnostic)

            for owner, borrower in (('unbound', unittest.TestCase()),
                                    ('instance', ApiServiceTests())):
                with self.subTest(owner=owner), redirect_stderr(StringIO()) as outside:
                    first = len(setup_streams)
                    try:
                        ApiServiceTests.setUp(borrower)
                        self.assertIs(setup_streams[first], outside)
                        self.assertIs(sys.stderr, outside)
                        sys.stderr.write(marker)
                    finally:
                        cleaned = borrower.doCleanups()
                    self.assertTrue(cleaned)
                    self.assertIs(sys.stderr, outside)
                    self.assertEqual(outside.getvalue(), marker)


class NotifierHostEligibilityTests(QuietStderrTestCase):
    _adt = Path(__file__).resolve().parents[2] / 'adt'

    def test_notifier_eligible_on_any_architecture(self):
        import runpy

        eligible = runpy.run_path(str(self._adt))['_notifier_eligible']
        for platform, machine, expected in (
            ('linux', 'x86_64', True),
            ('linux', 'aarch64', True),
            ('darwin', 'x86_64', True),
            ('darwin', 'arm64', True),
            ('freebsd', 'amd64', False),
            ('win32', 'AMD64', False),
        ):
            with self.subTest(platform=platform, machine=machine):
                self.assertIs(eligible(platform, machine), expected)

    def test_queue_notifier_reaches_setup_on_x86_64(self):
        from io import StringIO
        import runpy
        from types import SimpleNamespace

        class PipeReached(Exception):
            pass

        setup = runpy.run_path(str(self._adt))['_queue_notifier']
        warning = 'adt engine serve: notifier issue capability unavailable\n'

        def attempt(platform, machine):
            stderr = StringIO()
            pipe = Mock(side_effect=PipeReached)
            system = SimpleNamespace(platform=platform, stderr=stderr)
            os_api = SimpleNamespace(uname=lambda: SimpleNamespace(machine=machine), pipe=pipe)
            with patch.dict(setup.__globals__, sys=system, os=os_api):
                try:
                    setup(None, None)
                except PipeReached:
                    return stderr.getvalue(), pipe.call_count, True
            return stderr.getvalue(), pipe.call_count, False

        self.assertEqual(attempt('linux', 'x86_64'), ('', 1, True))
        self.assertEqual(attempt('freebsd', 'amd64'), (warning, 0, False))

    def test_gate_rule_has_one_copy(self):
        architectures = zip(('darwin', 'linux'), ('arm64', 'aarch64'))
        pairs = tuple(map(repr, architectures))
        tools_root = self._adt.parent
        hits = []
        for path in sorted([self._adt, *tools_root.rglob('*.py')]):
            for number, line in enumerate(path.read_text(encoding='utf-8').splitlines(), 1):
                if any(pair in line for pair in pairs):
                    hits.append(f'{path.relative_to(tools_root.parent)}:{number}')
        self.assertEqual(hits, [], 'architecture gate copies remain: ' + ', '.join(hits))


class ApiServiceTests(QuietStderrTestCase):
    def test_act_context_names_alpha_notice_post(self):
        context = api_service.TerminalRegistrationContext(Mock(), lambda: 1, 'test-store', Mock())
        self.assertIs(context.post(Mock()), False)


    @staticmethod
    def _stop_line(service, *, abandoned=0):
        run = service._instance_id
        path = Path(service.store_root) / 'writer' / f'stop-{run}.json' if abandoned else 'none'
        return f'adt engine: run {run} stopped, exit 0, {abandoned} abandoned, stop record {path}\n'

    def _assert_expected_stderr(self, diagnostics, expected):
        self.assertEqual(diagnostics.getvalue(), ''.join(expected))

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='as-', dir='/tmp')
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()
        self.home, self.temp, self.xdg = self.base / 'home', self.base / 'tmp', self.base / 'xdg'
        self.home.mkdir(mode=0o700)
        self.temp.mkdir(mode=0o700)
        self.xdg.mkdir(mode=0o700)
        self.env = patch.dict(os.environ, {'HOME': str(self.home), 'TMPDIR': str(self.temp),
                                           'XDG_RUNTIME_DIR': str(self.xdg)})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.temp_patch = patch.object(tempfile, 'tempdir', str(self.temp))
        self.temp_patch.start()
        self.addCleanup(self.temp_patch.stop)
        # Import is deliberately per-test: RED names each missing service witness.
        from relay_engine import api_service
        self.m = api_service
        self.root = self.base / 'store'
        self.keys = {}
        self.tick = itertools.count(10000)
        self.admitted = admitted_store_fixture(
            self.root, P, project_name='service',
            seed=lambda root: seed_service_store(root, self.keys, self.tick))
        self.service = self.m.ApiService(str(self.root), clock=lambda: next(self.tick),
                                         admission=self.admitted.receipt)
        self.addCleanup(self.service.stop)

    def _second_routed_project(self):
        project = 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb'
        with closing(store_layout.open_ledger(self.root, project, create=True)) as conn, conn:
            conn.execute('INSERT INTO projects(id,name,created_at) VALUES (?,?,1)',
                         (project, 'z-second')).close()
            conn.execute(
                "INSERT INTO team_instances(id,project_id,name,level,opened_at,opened_by)"
                " VALUES ('team',?,'second','pair',1,'operator')", (project,)).close()
            conn.execute("INSERT INTO seats(id,team_instance_id,role,state)"
                         " VALUES ('second-seat','team','planner','vacant')").close()
            key_id, key_secret = api_keys.issue_occupant_key(conn, 'second-seat', next(self.tick))
        store_layout.ledger_path(self.root, project).chmod(0o600)
        with closing(store_layout.open_catalogue(self.root)) as conn, conn:
            store_layout.reserve_project(conn, project, 'z-second', next(self.tick))
            store_layout.activate_project(conn, project)
            store_layout.add_key_route(conn, key_id, project, next(self.tick))
        return project, {'key_id': key_id, 'key_secret': key_secret}

    def _page_engine_stop_fixture(self):
        from http.client import HTTPConnection
        from urllib.parse import urlsplit

        service = self.m.ApiService(str(self.root), clock=lambda: next(self.tick),
                                    bridge_port=0, notifier_mode='off',
                                    admission=self.admitted.receipt)
        _, ready = self.start(service)
        self.assertIsNotNone(service._listener)
        bridge = service._bridge
        server = bridge._server
        origin = ready['bridge_origin']
        session, token = server.create_session(server.launch_page._page_secret.value)
        headers = {'Origin': origin, 'Content-Type': 'application/json',
                   'Cookie': f'{server.cookie_name}={session}', 'X-ADT-CSRF': token}
        client = HTTPConnection(urlsplit(origin).netloc, timeout=3)
        self.addCleanup(client.close)
        return service, client, headers

    def test_page_engine_stop_answers_before_listener_stops(self):
        from relay_engine import api_operator_bridge as bridge

        service, client, headers = self._page_engine_stop_fixture()
        listener = service._listener
        before_headers, after_body, stop_threads, stopped = [], [], [], threading.Event()
        end_headers, reply, stop = bridge._RequestHandler.end_headers, bridge._RequestHandler._reply, service.stop

        def observe_headers(handler):
            with closing(store_layout.open_catalogue_readonly(self.root)) as db:
                before_headers.extend((row.scope, row.stopped_by) for row in store_layout.open_stops(db))
            return end_headers(handler)

        def observe_body(handler, *args, **kwargs):
            reply(handler, *args, **kwargs)
            after_body.append((listener.fileno() >= 0, threading.current_thread()))

        def observe_stop(**kwargs):
            stop_threads.append(threading.current_thread())
            try:
                return stop(**kwargs)
            finally:
                stopped.set()

        with (patch.object(bridge._RequestHandler, 'end_headers', observe_headers),
              patch.object(bridge._RequestHandler, '_reply', observe_body),
              patch.object(service, 'stop', side_effect=observe_stop) as drain):
            client.request('POST', '/api/op/engine.stop', '{}', headers)
            response = client.getresponse()
            self.assertEqual((response.status, json.loads(response.read())),
                             (200, {'request_id': '1', 'result': {'result': 'stopping'}}))
            self.assertTrue(stopped.wait(3))
        self.assertEqual(before_headers, [('store', 'engine_stop|page')])
        self.assertEqual(len(after_body), 1)
        self.assertTrue(after_body[0][0], 'the listener was closed before the reply was written')
        drain.assert_called_once_with(exit_status=0)
        self.assertIsNot(after_body[0][1], stop_threads[0])
        self.assertIsNone(service._listener)

    @staticmethod
    def _post_page_engine_stop(client, headers):
        client.request('POST', '/api/op/engine.stop', '{}', headers)
        response = client.getresponse()
        return response.status, json.loads(response.read())

    def _assert_page_engine_stop_recovers(self, service, client, headers, by):
        from relay_engine import api_operator_bridge as bridge

        reply, stop, stopped = bridge._RequestHandler._reply, service.stop, threading.Event()
        before_reply = []

        def observe_reply(handler, *args, **kwargs):
            with closing(store_layout.open_catalogue_readonly(self.root)) as db:
                before_reply.append([(row.scope, row.project_id, row.stopped_by)
                                     for row in store_layout.open_stops(db)])
                self.assertEqual(len(store_layout.stop_events_after(db, 0)), 1)
            return reply(handler, *args, **kwargs)

        def observe_stop(**kwargs):
            try:
                return stop(**kwargs)
            finally:
                stopped.set()

        with (patch.object(bridge._RequestHandler, '_reply', observe_reply),
              patch.object(service, 'stop', side_effect=observe_stop) as drain):
            self.assertEqual(self._post_page_engine_stop(client, headers),
                             (200, {'request_id': '1', 'result': {'result': 'stopping'}}))
            self.assertTrue(stopped.wait(3))
        self.assertEqual(before_reply, [[('store', None, by)]])
        drain.assert_called_once_with(exit_status=0)
        self.assertIsNone(service._listener)

    def test_page_engine_stop_recovers_an_already_open_store_stop(self):
        service, client, headers = self._page_engine_stop_fixture()
        with closing(store_layout.open_catalogue(self.root)) as db, db:
            store_layout.record_stop(db, 'store', None, 'engine_stop|terminal')
        self._assert_page_engine_stop_recovers(service, client, headers, 'engine_stop|terminal')

    def test_page_engine_stop_recovers_an_indeterminate_commit_with_a_row(self):
        service, client, headers = self._page_engine_stop_fixture()
        record = store_layout.record_stop

        def commit_early(db, *args):
            event = record(db, *args)
            db.execute('COMMIT').close()
            return event

        with patch.object(store_layout, 'record_stop', side_effect=commit_early) as write:
            self._assert_page_engine_stop_recovers(service, client, headers, 'engine_stop|page')
        write.assert_called_once()

    def test_page_engine_stop_refuses_indeterminate_without_an_open_store_stop(self):
        service, client, headers = self._page_engine_stop_fixture()
        with closing(store_layout.open_catalogue(self.root)) as db, db:
            store_layout.record_stop(db, 'project', P, 'project_stop|terminal')
        record = store_layout.record_stop

        def rollback_early(db, *args):
            event = record(db, *args)
            db.execute('ROLLBACK').close()
            return event

        with patch.object(store_layout, 'record_stop', side_effect=rollback_early) as write:
            status, answer = self._post_page_engine_stop(client, headers)
            self.assertEqual((status, answer['error']['code'], answer['error']['cause']['kind']),
                             (503, 'E_API_UNAVAILABLE', 'runtime_not_ready'))
        write.assert_called_once()
        self.assertFalse(service.is_stopping())
        with closing(store_layout.open_catalogue_readonly(self.root)) as db:
            self.assertEqual([(row.scope, row.project_id) for row in store_layout.open_stops(db)],
                             [('project', P)])

    def test_concurrent_page_engine_stops_both_answer_with_one_row_and_drain(self):
        from http.client import HTTPConnection
        from relay_engine import api_operator_bridge as bridge

        service, first, headers = self._page_engine_stop_fixture()
        # Hold the first reply until both handlers have reached the HTTP reply boundary.
        before_replies = threading.Barrier(2, timeout=3)
        after_replies = threading.Event()
        stopped = threading.Event()
        reply, stop = bridge._RequestHandler._reply, service.stop
        finish = service._bridge._after_page_reply
        observed, finished = [], []

        def observe_reply(handler, *args, **kwargs):
            with closing(store_layout.open_catalogue_readonly(self.root)) as db:
                observed.append([(row.scope, row.project_id, row.stopped_by)
                                 for row in store_layout.open_stops(db)])
            before_replies.wait()
            return reply(handler, *args, **kwargs)

        def observe_finish():
            finish()
            finished.append(None)
            if len(finished) == 2:
                after_replies.set()

        def observe_stop(**kwargs):
            try:
                return stop(**kwargs)
            finally:
                stopped.set()

        with (closing(HTTPConnection(first.host, first.port, timeout=3)) as second,
              ThreadPoolExecutor(2) as clients,
              patch.object(bridge._RequestHandler, '_reply', observe_reply),
              patch.object(service._bridge, '_after_page_reply', observe_finish),
              patch.object(service, 'stop', side_effect=observe_stop) as drain):
            replies = [clients.submit(self._post_page_engine_stop, client, headers)
                       for client in (first, second)]
            self.assertEqual([future.result(5) for future in replies],
                             [(200, {'request_id': '1', 'result': {'result': 'stopping'}})] * 2)
            self.assertTrue(after_replies.wait(3))
            self.assertTrue(stopped.wait(3))
            drain.assert_called_once_with(exit_status=0)
        self.assertEqual(observed, [[('store', None, 'engine_stop|page')]] * 2)
        self.assertIsNone(service._listener)

    def test_page_engine_stop_survives_lost_answer(self):
        from http.client import RemoteDisconnected
        from relay_engine import api_operator_bridge as bridge

        service, client, headers = self._page_engine_stop_fixture()
        stopped = threading.Event()
        stop = service.stop
        committed = []

        def lose_answer(*args, **kwargs):
            with closing(store_layout.open_catalogue_readonly(self.root)) as db:
                committed.extend((row.scope, row.stopped_by) for row in store_layout.open_stops(db))
            raise BrokenPipeError('fixture lost the connection after the commit')

        def observe_stop(**kwargs):
            try:
                return stop(**kwargs)
            finally:
                stopped.set()

        with (patch.object(bridge._RequestHandler, '_reply', lose_answer),
              patch.object(service, 'stop', side_effect=observe_stop)):
            client.request('POST', '/api/op/engine.stop', '{}', headers)
            with self.assertRaises(RemoteDisconnected):
                client.getresponse()
            self.assertTrue(stopped.wait(3))
        self.assertEqual(committed, [('store', 'engine_stop|page')])
        self.assertIsNone(service._listener)

    def test_terminal_engine_stop_answers_before_listener_stops(self):
        from relay_engine.api_principals import OperatorPrincipal

        _, ready = self.start()
        conn = self.connect(ready)
        terminal = self.service.operation_ports['operator.terminal-act']
        challenge = conn.call('operator.terminal-challenge', {})['result']
        stop, stopped = self.service.stop, threading.Event()

        def observe_stop(**kwargs):
            try:
                return stop(**kwargs)
            finally:
                stopped.set()

        with (patch.object(terminal, '_verify', return_value=OperatorPrincipal('terminal')) as verified,
              patch.object(self.service, 'stop', side_effect=observe_stop) as drain):
            reply = conn.call('operator.terminal-act', {
                'challenge_id': challenge['challenge_id'], 'purpose': 'engine_stop',
                'args_base64': 'e30=', 'signature_base64': 'AA==',
            })
            self.assertEqual(reply['result']['purpose'], 'engine_stop')
            self.assertEqual(json.loads(base64.b64decode(reply['result']['result_base64'])),
                             {'result': 'stopping'})
            verified.assert_called_once()
            self.assertTrue(stopped.wait(3))
        drain.assert_called_once_with(exit_status=0)

    def test_page_engine_stop_write_failure_does_not_stop(self):
        service, client, headers = self._page_engine_stop_fixture()
        with patch.object(store_layout, 'record_stop', side_effect=OSError('fixture write failed')) as record:
            client.request('POST', '/api/op/engine.stop', '{}', headers)
            response = client.getresponse()
            self.assertNotEqual(response.status, 200)
            self.assertIn('error', json.loads(response.read()))
            record.assert_called_once()
        self.assertFalse(service.is_stopping())
        with closing(store_layout.open_catalogue_readonly(self.root)) as db:
            self.assertEqual(store_layout.open_stops(db), [])

    def test_connection_ids_and_is_open(self):
        ids = []
        dispatch = self.service._dispatch

        def observed(state, request, **kwargs):
            if getattr(request, 'op', None) == 'protocol.connect':
                ids.append(getattr(state, 'connection_id', None))
            return dispatch(state, request, **kwargs)

        with patch.object(self.service, '_dispatch', observed):
            _, ready = self.start()
            first, second = self.connect(ready), self.connect(ready)
            self.assertEqual(len(ids), 2)
            self.assertTrue(all(isinstance(value, str) and value for value in ids), ids)
            a, b = ids
            self.assertNotEqual(a, b)
            self.assertTrue(self.service.is_open(a))
            self.assertTrue(self.service.is_open(b))
            first.close()
            with self.service._condition:
                self.assertTrue(self.service._condition.wait_for(
                    lambda: not self.service.is_open(a), timeout=5))
            self.assertTrue(self.service.is_open(b))
            second.close()
            with self.service._condition:
                self.assertTrue(self.service._condition.wait_for(
                    lambda: not self.service.is_open(b), timeout=5))

    def test_service_installs_delivery_state(self):
        from relay_engine import delivery_state

        _, ready = self.start()
        store = ready['store_id']
        installed = delivery_state.state_for(store)
        self.assertIsInstance(installed, delivery_state.DeliveryState)
        with self.assertRaises(RuntimeError):
            delivery_state.install_state(store, installed)
        self.assertIs(delivery_state.state_for(store), installed)
        self.service.stop()
        self.assertIsNone(delivery_state.state_for(store))

    def test_sign_in_routes_by_key_locator(self):
        other, other_key = self._second_routed_project()
        _, ready = self.start()

        def raw_reply(op, args):
            conn = self.connect(ready)
            conn.sock.sendall(frame(op, args, 2))
            header = exact(conn.sock, 4)
            return header + exact(conn.sock, int.from_bytes(header, 'big'))

        for project, key in ((P, self.keys['planner']), (other, other_key)):
            with self.subTest(project=project):
                conn = self.connect(ready)
                identified = conn.call('seat.identify', key)
                self.assertIn('result', identified, identified)
                self.assertEqual(identified['result']['project_id'], project)
                signed = conn.call('session.sign-in', dict(
                    key, host='codex', host_session_id='routed', operation_key='routed'))
                self.assertIn('result', signed, signed)
                self.assertEqual(signed['result']['project_id'], project)
                session = dict(key, session_id=signed['result']['session_id'])
                if project == P:
                    cross = conn.call('seat.identify', other_key)
                    self.assertIn('result', cross, cross)
                    self.assertEqual(cross['result']['project_id'], other)
                    with patch.object(store_layout, 'route_key', wraps=store_layout.route_key) as route:
                        submitted = conn.call('relay.submit', self.submit_args())
                    self.assertIn('result', submitted, submitted)
                    route.assert_not_called()
                resumed = self.connect(ready)
                answer = resumed.call('session.resume', session)
                self.assertIn('result', answer, answer)
                self.assertEqual(answer['result']['project_id'], project)
                answer = resumed.call('session.end', dict(session, operation_key='end-routed'))
                self.assertIn('result', answer, answer)
                self.assertEqual(answer['result']['session_id'], session['session_id'])

        wrong = dict(self.keys['planner'], key_secret='A' * 43)
        missing = dict(wrong, key_id=str(uuid4()))
        attempts = {
            'seat.identify': {},
            'session.sign-in': {'host': 'codex', 'host_session_id': 'bad', 'operation_key': 'bad'},
            'session.resume': {'session_id': str(uuid4())},
            'session.end': {'session_id': str(uuid4()), 'operation_key': 'bad'},
        }
        for op, extra in attempts.items():
            with self.subTest(op=op):
                absent = raw_reply(op, dict(missing, **extra))
                rejected = raw_reply(op, dict(wrong, **extra))
                self.assertEqual(absent, rejected)
                self.assertEqual(json.loads(absent[4:])['error'],
                                 p.api_error(self.service.registry, 'key_rejected'))

    def test_every_eligible_project_joins_and_serves(self):
        other, other_key = self._second_routed_project()
        stopped = 'cccccccc-cccc-4ccc-8ccc-cccccccccccc'
        with closing(store_layout.open_catalogue(self.root)) as conn, conn:
            store_layout.reserve_project(conn, stopped, 'stopped', next(self.tick))
            store_layout.activate_project(conn, stopped)
            store_layout.record_stop(conn, 'project', stopped, 'operator')

        class Hooks:
            def __init__(self):
                self.opened = []

            def catalogue_opened(self):
                pass

            def ledger_opened(self, project):
                self.opened.append(project)

            def ledger_serving(self, project):
                pass

            def ledger_closing(self, project, *, deadline=None):
                return True

            def catalogue_closing(self, *, deadline=None):
                return True

        receipt = self.admitted.receipt
        for failed in (False, True):
            with self.subTest(first_project_held=failed):
                hooks = Hooks()
                ingested = threading.Event()
                expected = {other} if failed else {P, other}

                def join(_port, project):
                    if failed and project == P:
                        raise api_writer.ProjectHeld(P, 'other', 'fixture_hold')

                def ingest(_port, projects, _now):
                    if set(projects) == expected:
                        ingested.set()

                service = self.m.ApiService(str(self.root), clock=lambda: next(self.tick),
                    admission=receipt, project_join=join, writer_hooks=hooks, bridge_port=0)
                thread = None
                try:
                    with patch.object(self.m.ingest, 'question_ingest_pass', side_effect=ingest):
                        ready = json.loads(Path(service.start()).read_bytes())
                        thread = threading.Thread(target=service.serve_forever)
                        thread.start()
                        self.assertTrue(ingested.wait(3), service.writer.served_projects())
                        for project, key in ((P, self.keys['planner']), (other, other_key)):
                            if project in expected:
                                conn = self.connect(ready)
                                answer = conn.call('seat.identify', key)
                                self.assertEqual(answer.get('result', {}).get('project_id'), project, answer)
                        with self.assertRaises(api_writer.WriterUnavailable) as denied:
                            service.writer.read(stopped, lambda _conn: self.fail('opened stopped project'))
                        self.assertEqual(denied.exception.reason, 'project_not_served')
                        self.assertNotIn(stopped, hooks.opened)
                finally:
                    service.stop()
                    if thread is not None:
                        thread.join(5)
                    receipt = service._retired_admission

    def test_startup_wait_is_per_project(self):
        other, other_key = self._second_routed_project()
        for end in ('served', 'held', 'stop'):
            with self.subTest(other_outcome=end):
                self._check_per_project_wait(other, other_key, end)

    def _check_per_project_wait(self, other, other_key, end):
        release_first, release_other = threading.Event(), threading.Event()
        arrived = {project: threading.Event() for project in (P, other)}
        reached_other = threading.Event()
        armed_at_arrival = {}
        boundary = {}
        stopped = {project: threading.Event() for project in arrived}
        wait_entered = {project: threading.Event() for project in arrived}
        wait_outcome = {}

        def join(_port, project):
            if project == other:
                reached_other.set()
            gate = release_first if project == P else release_other
            if not gate.wait(5):
                raise RuntimeError('fixture failed to release join')
            if project == other and end == 'held':
                raise api_writer.ProjectHeld(other, 'other', 'fixture_hold')

        admission = getattr(self, '_task7_last_idle', self.admitted.receipt)
        service = self.m.ApiService(str(self.root), clock=lambda: next(self.tick),
                                    admission=admission, project_join=join)
        acceptor = threading.Thread(target=service.serve_forever)
        real_replace = os.replace
        real_wait = api_writer.StoreWriter._await_startup_join

        def observe_wait(writer, project):
            if project in arrived:
                armed_at_arrival.setdefault(project, project in writer._startup_join_waits)
                arrived[project].set()
            try:
                wake = writer._startup_join_waits.get(project)
                if end != 'stop' or project not in wait_entered or wake is None:
                    return real_wait(writer, project)
                event_wait = wake.wait

                def observed_event_wait(timeout=None):
                    wait_entered[project].set()
                    signalled = event_wait(timeout)
                    wait_outcome[project] = 'signalled' if signalled else 'timeout'
                    return signalled

                with patch.object(wake, 'wait', observed_event_wait):
                    return real_wait(writer, project)
            except api_writer.WriterUnavailable as error:
                if project in stopped and error.reason == 'stopped':
                    stopped[project].set()
                raise

        def request(key):
            with closing(Connection(service.socket_path)) as client:
                return client.call('seat.identify', key)

        with ThreadPoolExecutor(max_workers=3) as clients:
            pending = {}

            def publish(source, target, **kw):
                result = real_replace(source, target, **kw)
                if target == service.ready_path:
                    acceptor.start()
                    for project, key in ((P, self.keys['planner']), (other, other_key)):
                        pending[project] = clients.submit(request, key)
                    boundary['arrived'] = all(event.wait(2) for event in arrived.values())
                    boundary['armed'] = dict(armed_at_arrival)
                    boundary['completed'] = tuple(project for project, future in pending.items() if future.done())
                return result

            try:
                with (patch.object(os, 'replace', side_effect=publish),
                      patch.object(api_writer.StoreWriter, '_await_startup_join', observe_wait),
                      patch.object(api_writer, 'STARTUP_PROJECT_JOIN_WAIT_SECONDS',
                                   60 if end == 'stop' else 4)):
                    self.assertIsNotNone(service.start())
                    # Let publication finish so a failed witness does not strand its ready file.
                    self.assertTrue(boundary['arrived'], 'request did not reach publication boundary')
                    self.assertEqual(boundary['armed'], {P: True, other: True},
                                     'request found no armed wait at publication')
                    self.assertEqual(boundary['completed'], (), 'request completed before its join')
                    if end == 'stop':
                        for project, entered in wait_entered.items():
                            self.assertTrue(entered.wait(2), f'{project}: startup wait was not entered')
                        self.assertEqual(wait_outcome, {}, 'startup wait returned before stop')
                        stopping = clients.submit(service.stop)
                        try:
                            for project, future in pending.items():
                                try:
                                    answer = future.result(2)
                                except EOFError:
                                    pass
                                else:
                                    expected = p.api_error(service.registry, 'runtime_not_ready')
                                    self.assertTrue(
                                        isinstance(answer, dict) and 'result' not in answer
                                        and answer.get('error') == expected,
                                        f'{project}: unexpected seat.identify reply {answer!r}')
                                observed_stop = stopped[project].wait(2)
                                outcome = wait_outcome.get(project, 'did not return')
                                self.assertTrue(observed_stop, f'{project}: startup wait {outcome}')
                        finally:
                            release_first.set()
                            release_other.set()
                        stopping.result(5)
                        return
                    release_first.set()
                    self.assertEqual(pending[P].result(2).get('result', {}).get('project_id'), P)
                    self.assertTrue(reached_other.wait(2))
                    self.assertFalse(pending[other].done())
                    release_other.set()
                    answer = pending[other].result(2)
                    if end == 'served':
                        self.assertEqual(answer.get('result', {}).get('project_id'), other, answer)
                    else:
                        self.assertEqual(answer.get('error'),
                                         p.api_error(service.registry, 'runtime_not_ready'), answer)
            finally:
                release_first.set()
                release_other.set()
                service.stop()
                if acceptor.ident is not None:
                    acceptor.join(5)
                self._task7_last_idle = service._retired_admission

    def test_sign_in_obeys_other_project_startup_cap(self):
        other, _ = self._second_routed_project()
        reached_other, release_other = threading.Event(), threading.Event()

        def join(_port, project):
            if project == other:
                reached_other.set()
                if not release_other.wait(5):
                    raise RuntimeError('fixture failed to release other join')

        service = self.m.ApiService(str(self.root), clock=lambda: next(self.tick),
                                    admission=self.admitted.receipt, project_join=join)
        self.addCleanup(service.stop)
        try:
            _, ready = self.start(service)
            wait_for_served(service, P)
            self.assertTrue(reached_other.wait(5), 'other join did not park')
            with closing(self.connect(ready)) as client, ThreadPoolExecutor(max_workers=1) as clients:
                args = dict(self.keys['planner'], host='codex', host_session_id='startup-cap',
                            operation_key='startup-cap')
                pending = clients.submit(client.call, 'session.sign-in', args)
                try:
                    # Allow for transport and scheduling, but keep the other join parked.
                    answer = pending.result(api_writer.STARTUP_PROJECT_JOIN_WAIT_SECONDS + 1)
                except FutureTimeout:
                    self.fail('sign-in waited beyond the other project startup cap')
                finally:
                    release_other.set()
            self.assertNotIn('result', answer)
            self.assertEqual(answer.get('error'),
                             p.api_error(service.registry, 'project_unreadable', project_id=other),
                             answer)
        finally:
            release_other.set()

    def test_start_project_read_fault_refuses(self):
        self._assert_project_read_start_failure(
            self.service, self.root, api_writer.WriterUnavailable('catalogue-fault'),
            self.m.ServiceStartRefused)

        root = self.base / 'broken-project-read'
        admitted = admitted_store_fixture(root, P, project_name='broken project read')
        service = self.m.ApiService(str(root), clock=lambda: next(self.tick),
                                    admission=admitted.receipt)
        self.addCleanup(service.stop)
        self._assert_project_read_start_failure(
            service, root, AttributeError('project read programming fault'), AttributeError)

    def _assert_project_read_start_failure(self, service, root, fault, expected):
        ready_paths = []

        def failing_project_read(_conn):
            ready_paths.append(Path(service.ready_path))
            raise fault

        with (patch.object(store_layout, 'project_routes', side_effect=failing_project_read) as read,
              patch.object(api_writer.StoreWriter, 'start_published_join') as post_join):
            with self.assertRaises(expected) as raised:
                service.start()
        if expected is self.m.ServiceStartRefused:
            self.assertEqual(raised.exception.reason, 'catalogue_unopenable')
            self.assertIs(raised.exception.__cause__, fault)
        else:
            self.assertIs(raised.exception, fault)
        read.assert_called_once()
        post_join.assert_not_called()
        self.assertEqual(len(ready_paths), 1)
        self.assertFalse(ready_paths[0].exists())
        self.assertIsNone(service.writer)
        self.assertIsNone(service._listener)
        self.assertFalse((root / lifecycle_paths._LIVE_LOCATOR).exists())

    def test_routed_operations_unavailable_frame(self):
        self._second_routed_project()
        _, ready = self.start()
        bound = self.connect(ready)
        self.sign_in(bound)
        operations = {
            'seat.identify': {},
            'session.sign-in': {'host': 'codex', 'host_session_id': 'unavailable', 'operation_key': 'bad'},
            'session.resume': {'session_id': str(uuid4())},
            'session.end': {'session_id': str(uuid4()), 'operation_key': 'bad'},
        }
        for cause in ('store_held', 'catalogue_faulted'):
            with self.subTest(cause=cause):
                with patch.object(self.service.writer, 'read_catalogue', side_effect=api_writer.WriterUnavailable(cause)):
                    for op, extra in operations.items():
                        with self.subTest(op=op):
                            conn = self.connect(ready)
                            answer = conn.call(op, dict(self.keys['implementer'], **extra))
                            self.assertEqual(answer.get('error'),
                                p.api_error(self.service.registry, 'runtime_not_ready'), answer)
                    if cause == 'catalogue_faulted':
                        self.assertIn('result', bound.call('relay.submit', dict(
                            self.submit_args(), submission_key='bound-during-fault')))

    def test_held_start_has_no_startup_waits_and_refuses_routed_operations(self):
        service, _ready, data = self._held_start()
        self.assertEqual(data['store_state'], 'held')
        self.assertEqual(service._join_tickets, {})
        self.assertEqual(service.writer._startup_join_waits, {})
        artifact = service.runtime.schemas['3.0']
        state = p.ConnectionState('connected', 1, artifact.protocol, artifact.digest)
        operations = {
            'seat.identify': {},
            'session.sign-in': {'host': 'codex', 'host_session_id': 'held', 'operation_key': 'held'},
            'session.resume': {'session_id': str(uuid4())},
            'session.end': {'session_id': str(uuid4()), 'operation_key': 'held'},
        }
        for op, extra in operations.items():
            with self.subTest(op=op):
                args = dict(self.keys['planner'], **extra)
                request = self.m.api_wire.ApiRequest('2', op, args)
                outcome = service._dispatch(state, request)
                self.assertEqual(outcome.response['error'],
                                 p.api_error(service.registry, 'runtime_not_ready'))
                self.assertTrue(outcome.close)

    def test_context_has_no_project(self):
        import ast
        import dataclasses
        from relay_engine.api_submit import ServiceContext

        self.assertEqual([field.name for field in dataclasses.fields(ServiceContext)],
                         ['port', 'clock', 'store_root', 'delivery_store_id'])
        module_dir = Path(self.m.__file__).parent
        offenders = []
        for path in sorted(module_dir.glob('api_*.py')):
            for node in ast.walk(ast.parse(path.read_bytes())):
                if (isinstance(node, ast.Attribute) and node.attr == 'project_id'
                        and (isinstance(node.value, ast.Name) and node.value.id in {'context', 'ctx'}
                             or isinstance(node.value, ast.Attribute) and node.value.attr == 'context')):
                    offenders.append((path.name, node.lineno))
        self.assertEqual(offenders, [])

    def test_serve_has_no_project_argument(self):
        from relay_engine import adt_cli
        from contextlib import redirect_stderr, redirect_stdout
        from io import StringIO

        diagnostic = self.enterContext(redirect_stderr(StringIO()))
        expected_diagnostics = []
        self.addCleanup(self._assert_expected_stderr, diagnostic, expected_diagnostics)

        argv = ['engine', 'serve', '--store-root', str(self.root),
                '--seal-root', str(self.root.with_name('seal'))]
        with redirect_stderr(StringIO()) as error:
            with self.assertRaises(SystemExit) as outcome:
                adt_cli._parser(()).parse_args(argv + ['--project-id', P])
        self.assertEqual(outcome.exception.code, 2)
        self.assertIn('unrecognized arguments: --project-id', error.getvalue())
        args = adt_cli._parser(()).parse_args(argv)
        self.assertFalse(hasattr(args, 'project_id'))
        other, _key = self._second_routed_project()
        serving = []

        def observed(service):
            expected_diagnostics.append(self._stop_line(service))
            for project in (P, other):
                wait_for_served(service, project)
            serving.append(service.writer.served_projects())

        with (private_idle(self.admitted) as (reader, _env),
              patch.object(adt_cli, '_private_store_channels', return_value=(os.dup(reader), None)),
              patch.object(self.m.ApiService, 'serve_forever', observed),
              redirect_stdout(StringIO()) as output):
            self.assertEqual(adt_cli.main(argv), 0)
        self.assertIn('ready', output.getvalue())
        self.assertEqual(serving, [{P, other}])

    def test_acknowledgement_runs_on_the_notify_thread_after_acknowledge_ready(self):
        import runpy
        from types import SimpleNamespace

        diagnostic = self.enterContext(redirect_stderr(StringIO()))
        expected_diagnostics = []
        self.addCleanup(self._assert_expected_stderr, diagnostic, expected_diagnostics)

        events = []
        offered = threading.Event()
        setup = runpy.run_path(str(Path(__file__).resolve().parents[2] / 'adt'))['_queue_notifier']
        started = time.monotonic()

        class Custodian:
            def __init__(self, command, program, gate, receiver, stopping, epoch):
                events.append('spawn')
                self.program, self.spawned_at = program, started

            def acknowledge(self, *args):
                events.append(('acknowledge', threading.current_thread().name))
                return True

            def offer(self, note, argv):
                events.append('offer')
                offered.set()

            def settled(self):
                pass

            def begin_stop(self, attempt):
                pass

            def retire(self, deadline):
                return True

        service = self.m.ApiService(str(self.root), clock=lambda: next(self.tick), bridge_port=0,
                                    admission=self.admitted.receipt,
                                    notifier_setup=lambda owner: setup(None, owner))
        service.arm_foreground()
        acknowledge_ready = service._foreground.acknowledge_ready

        def ready():
            events.append('ready')
            return acknowledge_ready()

        def notify_pass(port, deliver, now, *, offer, **kwargs):
            if not offered.is_set():
                offer(None, [])

        channel, peer = socket.socketpair()
        startup = SimpleNamespace(recheck_before_arm=lambda: None)
        with (channel, peer, patch.dict(setup.__globals__, _NotifierCustodian=Custodian),
              patch.object(service, '_check_startup', return_value=('isolated', (startup, channel, started + 5))),
              patch.object(self.m.owner_start, 'witness_child_epoch', side_effect=lambda *a, **k: events.append(
                  'witness')),
              patch.object(service._foreground, 'acknowledge_ready', side_effect=ready),
              patch.object(self.m.notifier, 'notify_pass', side_effect=notify_pass)):
            try:
                self.assertIsNotNone(service.start())
                self.assertTrue(offered.wait(2), events)
                self.assertEqual(events, ['spawn', 'witness', 'ready', ('acknowledge', 'adt-queue-notify'), 'offer'])
            finally:
                self.assertEqual(service.stop(), 0)
                expected_diagnostics.append(self._stop_line(service))

    @contextmanager
    def _custodian_socket(self):
        import runpy
        from types import SimpleNamespace

        module = runpy.run_path(str(Path(__file__).resolve().parents[2] / 'adt'))
        cls = module['_NotifierCustodian']
        parent, peer = socket.socketpair()
        with parent, peer:
            custody = cls.__new__(cls)
            custody._disabled = True
            custody._ticket = None
            custody._epoch = 'ack-fixture'
            custody._read_identity = [123, 456]
            custody._channel = module['_Control'](parent)
            custody._gate = SimpleNamespace(wait_released=lambda deadline: True)
            custody._process = SimpleNamespace(wait=lambda timeout: 0)
            custody.program = 'fixture'
            custody.spawned_at = time.monotonic()
            try:
                yield custody, peer, b'{"epoch":"ack-fixture","kind":"ready","gate":[123,456]}\n'
            finally:
                custody._channel.close()

    def _join_ack(self, thread):
        thread.join(CHILD_START_S)
        self.assertFalse(thread.is_alive(), 'ack waiter escaped cleanup')

    def test_stop_ends_acknowledgement_with_a_silent_peer(self):
        from contextlib import redirect_stderr
        import io
        from types import SimpleNamespace

        with self._custodian_socket() as (custody, peer, frame_ready):
            service = self.service
            service._foreground = SimpleNamespace(join_fencer=lambda attempt: True, notifier_gate=None,
                                                  admission_closed=False)
            service._notifier_custodian = custody
            started = threading.Event()
            result = []
            retired = []
            retire = custody.retire

            def ack():
                started.set()
                result.append(custody.acknowledge(time.monotonic() + 10, service.is_stopping))

            def record_retirement(deadline):
                retired.append(not worker.is_alive())
                return retire(deadline)

            custody.retire = record_retirement
            worker = threading.Thread(target=ack, daemon=True)
            service._notify_thread = worker
            diagnostics = io.StringIO()
            with redirect_stderr(diagnostics):
                worker.start()
                try:
                    self.assertTrue(started.wait(1))
                    then = time.monotonic()
                    service._stop_owned(SimpleNamespace(work=then + 0.95))
                    self.assertLess(time.monotonic() - then, 1)
                    self.assertEqual(result, [False])
                    self.assertEqual(retired, [True])
                    peer.settimeout(1)
                    self.assertIn(b'"kind":"stop"', peer.recv(4096))
                    self.assertEqual(peer.recv(1), b'')
                    self.assertTrue(custody._disabled)
                    self.assertEqual(diagnostics.getvalue(), '')
                finally:
                    if worker.is_alive():
                        peer.sendall(frame_ready)
                    self._join_ack(worker)
                    service._foreground = None
                    service._notifier_custodian = None
                    service._notify_thread = None

    def test_partial_frame_makes_progress_and_honours_stop(self):
        with self._custodian_socket() as (custody, peer, ready):
            calls = []
            observed = threading.Event()
            stopping = threading.Event()
            result = []

            poll_ready = custody.acknowledge.__globals__['_poll_ready']

            def wait(*args):
                calls.append(time.monotonic())
                observed.set()
                return poll_ready(*args)

            acknowledge_deadline = 0.0

            def acknowledge():
                nonlocal acknowledge_deadline
                acknowledge_deadline = time.monotonic() + 4
                result.append(custody.acknowledge(acknowledge_deadline, stopping.is_set))

            peer.sendall(ready[:len(ready) // 2])
            with patch.dict(custody.acknowledge.__globals__, _poll_ready=wait):
                worker = threading.Thread(target=acknowledge, daemon=True)
                worker.start()
                try:
                    self.assertTrue(observed.wait(CHILD_START_S))
                    time.sleep(1)
                    then = time.monotonic()
                    stopping.set()
                    self.assertLess(then + 1, acknowledge_deadline,
                                    'acknowledge deadline must outlast the stop response window')
                    worker.join(1)
                    self.assertFalse(worker.is_alive())
                    self.assertLessEqual(len(calls), 40, 'partial frame stayed readable')
                    self.assertLess(time.monotonic() - then, 1)
                    self.assertEqual(result, [False])
                    self.assertTrue(custody._disabled)
                    self.assertTrue(custody.retire(time.monotonic() + 1))
                finally:
                    stopping.set()
                    self._join_ack(worker)

    def test_fragmented_ready_and_frame_limit(self):
        from contextlib import redirect_stderr
        import io

        cases = ('fragments', 'at limit', 'one past', 'partial EOF', 'unterminated', 'trailing data')
        for case in cases:
            with self.subTest(case=case), self._custodian_socket() as (custody, peer, ready):
                def send():
                    if case == 'fragments':
                        peer.sendall(ready[:8])
                        time.sleep(0.1)
                        peer.sendall(ready[8:19])
                        time.sleep(0.1)
                        peer.sendall(ready[19:])
                    elif case in ('at limit', 'one past'):
                        length = 65536 + (case == 'one past')
                        peer.sendall(ready[:1] + b' ' * (length - len(ready)) + ready[1:])
                    elif case == 'partial EOF':
                        peer.sendall(ready[:-3])
                        peer.shutdown(socket.SHUT_WR)
                    elif case == 'unterminated':
                        peer.sendall(b' ' * 65537)
                    else:
                        peer.sendall(ready + b'x')

                writer = threading.Thread(target=send, daemon=True)
                writer.start()
                diagnostics = io.StringIO()
                with redirect_stderr(diagnostics):
                    enabled = custody.acknowledge(time.monotonic() + 2, lambda: False)
                self._join_ack(writer)
                expected = case in ('fragments', 'at limit')
                self.assertIs(enabled, expected)
                self.assertIs(custody._disabled, not expected)
                self.assertEqual(diagnostics.getvalue().count('notifier issue capability unavailable'),
                                 0 if expected else 1)
                if case == 'fragments':
                    peer.sendall(b'{"next":true}\n')
                    self.assertEqual(custody._channel.receive(), {'next': True})

    def _check_ready_after_boundary(self, boundary):
        from contextlib import redirect_stderr
        import io
        from types import SimpleNamespace

        from relay_engine.operator_queue.notifier import NotifierIssueUnavailable

        with self._custodian_socket() as (custody, peer, ready):
            entered = threading.Event()
            release = threading.Event()
            stopping = threading.Event()
            elapsed = [0]
            result = []
            custody._stopping = stopping.is_set

            poll_ready = custody.acknowledge.__globals__['_poll_ready']

            def wait(*args):
                entered.set()
                if not release.wait(2):
                    raise TimeoutError('test did not release poll')
                return poll_ready(*args)

            diagnostics = io.StringIO()
            with (patch.dict(custody.acknowledge.__globals__, _poll_ready=wait,
                             time=SimpleNamespace(monotonic=lambda: elapsed[0])),
                  redirect_stderr(diagnostics)):
                worker = threading.Thread(target=lambda: result.append(custody.acknowledge(2, stopping.is_set)),
                                          daemon=True)
                worker.start()
                try:
                    self.assertTrue(entered.wait(1))
                    if boundary == 'stop':
                        stopping.set()
                    else:
                        elapsed[0] = 3
                    peer.sendall(ready)
                finally:
                    release.set()
                    self._join_ack(worker)
                self.assertEqual(result, [False])
                self.assertTrue(custody._disabled)
                self.assertEqual(diagnostics.getvalue().count('notifier issue capability unavailable'),
                                 int(boundary == 'deadline'))
                with self.assertRaises(NotifierIssueUnavailable):
                    custody.offer(None, [])
                self.assertEqual(select.select([peer], [], [], 0)[0], [])

    def test_stop_during_a_slice_disables_a_late_valid_ready(self):
        self._check_ready_after_boundary('stop')

    def test_valid_ready_after_the_deadline_stays_disabled(self):
        self._check_ready_after_boundary('deadline')

    @contextmanager
    def _real_ack_custodian(self, command):
        import runpy

        cls = runpy.run_path(str(Path(__file__).resolve().parents[2] / 'adt'))['_NotifierCustodian']
        reader, writer = os.pipe()
        gate = self.m._NotifierGate(writer)
        custody = None
        try:
            os.set_blocking(reader, False)
            custody = cls(command, 'fixture', gate, reader, self.service.is_stopping, 'real-ack')
            yield custody
        finally:
            os.close(reader)
            gate.retire()
            if custody is not None and not custody.retire(time.monotonic() + CHILD_START_S):
                custody._process.kill()
                custody._process.wait(timeout=2)
                self.fail('acknowledgement test custodian did not retire')

    def _run_notify_with_custody(self, custody, notify_pass, diagnostics):
        from types import SimpleNamespace

        service = self.service
        worker = threading.Thread(target=service._notify_queue, name='adt-queue-notify', daemon=True)
        with (patch.object(service, '_notifier_custodian', custody),
              patch.object(service, '_queue', SimpleNamespace(port=object())),
              patch.object(self.m.notifier, 'notify_pass', notify_pass),
              redirect_stderr(diagnostics)):
            try:
                worker.start()
                self._join_ack(worker)
            finally:
                service._stopping.set()
                worker.join(CHILD_START_S)
                service._stopping.clear()

    def test_slow_custodian_start_within_window_enables_notices(self):
        launcher = Path(__file__).resolve().parents[2] / 'adt'
        delay_start = 'import os, sys, time; time.sleep(3); os.execv(sys.executable, [sys.executable, *sys.argv[1:]])'
        command = [sys.executable, '-c', delay_start, str(launcher), '--private-notifier-custodian', '']
        with self._real_ack_custodian(command) as custody:
            diagnostics = StringIO()
            notify = Mock(side_effect=lambda *a, **kw: self.service._stopping.set())
            self._run_notify_with_custody(custody, notify, diagnostics)
            self.assertIsNone(self.service._notify_error)
            self.assertEqual((custody._disabled, diagnostics.getvalue()),
                             (False, ''), 'delayed valid acknowledgement left notices unavailable')
            notify.assert_called_once()

    def test_closed_channel_fails_acknowledgement_at_once(self):
        from types import SimpleNamespace

        with self._real_ack_custodian([sys.executable, '-c', 'pass']) as custody:
            self.assertEqual(custody._process.wait(timeout=CHILD_START_S), 0)
            diagnostics = StringIO()
            now = custody.spawned_at
            ready = custody.acknowledge.__globals__['_poll_ready']
            polls = 0

            def advance(sock, events, timeout):
                nonlocal now, polls
                now += 0.05 if polls == 0 else 1.0
                polls += 1
                return ready(sock, events, 0)

            # Exercise real EOF. Use the controlled clock for the elapsed assertion.
            with (patch.dict(custody.acknowledge.__globals__, _poll_ready=advance,
                             time=SimpleNamespace(monotonic=lambda: now)),
                  redirect_stderr(diagnostics)):
                self.assertFalse(custody.acknowledge(custody.spawned_at + 30, self.service.is_stopping))
            self.assertLess(now - custody.spawned_at, 1, 'EOF did not return inside one second')
            self.assertEqual(diagnostics.getvalue().count('notifier issue capability unavailable'), 1)
            self.assertTrue(custody._disabled)

    def test_silent_custodian_disables_at_spawn_plus_thirty_seconds(self):
        from types import SimpleNamespace
        from relay_engine.operator_queue.notifier import NotifierIssueUnavailable

        with self._custodian_socket() as (custody, peer, _):
            custody._stopping = self.service.is_stopping
            expected_cutoff = custody.spawned_at + 30
            now = custody.spawned_at
            diagnostics = StringIO()
            notify = Mock(side_effect=lambda *a, **kw: self.service._stopping.set())
            pending = []
            calls = 0

            def advance(sock, events, timeout):
                nonlocal now, calls
                calls += 1
                if calls == 1:
                    now = expected_cutoff - 0.01
                elif calls == 2:
                    pending.append((now, diagnostics.getvalue(), notify.call_count, custody._disabled))
                    with self.assertRaises(NotifierIssueUnavailable):
                        custody.offer(None, [])
                    now = expected_cutoff
                else:
                    raise AssertionError('silent acknowledgement polled past spawn plus 30 seconds')
                return False

            with patch.dict(custody.acknowledge.__globals__, _poll_ready=advance,
                            time=SimpleNamespace(monotonic=lambda: now)):
                self._run_notify_with_custody(custody, notify, diagnostics)
            self.assertEqual(pending, [(expected_cutoff - 0.01, '', 0, True)],
                             'silent custodian was no longer pending before spawn plus 30 seconds')
            self.assertEqual(diagnostics.getvalue().count('notifier issue capability unavailable'), 1,
                             'silent acknowledgement did not fail at spawn plus 30 seconds')
            self.assertIsNone(self.service._notify_error)
            notify.assert_not_called()
            self.assertTrue(custody._disabled)
            with self.assertRaises(NotifierIssueUnavailable):
                custody.offer(None, [])
            self.assertEqual(select.select([peer], [], [], 0)[0], [])

    def test_custodian_ready_buffered_before_deadline_is_read_after_deadline(self):
        from contextlib import redirect_stderr
        import io
        import runpy
        from types import SimpleNamespace

        adt = Path(__file__).resolve().parents[2] / 'adt'
        cls = runpy.run_path(str(adt))['_NotifierCustodian']
        reader, writer = os.pipe()
        gate = self.m._NotifierGate(writer)
        custody = None
        child_stderr = tempfile.TemporaryFile()

        def launch(*args, **kwargs):
            return subprocess.Popen(*args, **{**kwargs, 'stderr': child_stderr})

        def late_observation(sock, expected):
            limit = time.monotonic() + 0.25
            state = 'nothing'
            try:
                while (left := limit - time.monotonic()) > 0:
                    if not select.select([sock], [], [], left)[0]:
                        break
                    try:
                        data = sock.recv(65537, socket.MSG_PEEK | socket.MSG_DONTWAIT)
                    except BlockingIOError:
                        continue
                    if not data:
                        return 'eof'
                    frame, separator, _ = data.partition(b'\n')
                    if separator:
                        try:
                            return 'ready' if json.loads(frame) == expected else 'different-frame'
                        except (ValueError, RecursionError):
                            return 'invalid-frame'
                    state = f'partial ({len(data)} bytes)'
                    time.sleep(max(0, min(0.005, limit - time.monotonic())))
            except OSError as exc:
                return f'unavailable ({exc})'
            return state

        try:
            os.set_blocking(reader, False)
            command = [sys.executable, str(adt), '--private-notifier-custodian', '']
            with patch.dict(cls.__init__.__globals__, subprocess=SimpleNamespace(
                    Popen=launch, DEVNULL=subprocess.DEVNULL)):
                custody = cls(command, 'fixture', gate, reader, lambda: False, 'real-custodian')
            deadline = custody.spawned_at + self.m.NOTIFIER_ACK_WINDOW_S
            sock = custody._channel.socket
            expected = {'epoch': 'real-custodian', 'kind': 'ready', 'gate': custody._read_identity}
            if select.select([sock], [], [], max(0, deadline - time.monotonic()))[0] != [sock]:
                elapsed = time.monotonic() - custody.spawned_at
                status = custody._process.poll()
                late = late_observation(sock, expected)
                try:
                    fd = child_stderr.fileno()
                    size = os.fstat(fd).st_size
                    stderr = os.pread(fd, 4096, max(0, size - 4096))
                except OSError as exc:
                    stderr = f'unavailable ({exc})'
                self.fail('custodian did not send the ready frame by the deadline: '
                          f'elapsed={elapsed:.3f}s exit={status if status is not None else "running"} '
                          f'late={late} stderr_tail={stderr!r}')
            ready = sock.recv(65537, socket.MSG_PEEK | socket.MSG_DONTWAIT)
            self.assertTrue(ready.endswith(b'\n'), ready)
            self.assertEqual(json.loads(ready), expected)
            self.assertLess(time.monotonic(), deadline)

            diagnostics = io.StringIO()
            with (patch.dict(custody.acknowledge.__globals__,
                             time=SimpleNamespace(monotonic=lambda: deadline + 1)),
                  redirect_stderr(diagnostics)):
                acknowledged = custody.acknowledge(deadline, lambda: False)
            self.assertTrue(acknowledged, diagnostics.getvalue())
            self.assertFalse(custody._disabled)
            self.assertEqual(diagnostics.getvalue(), '')
        finally:
            original = sys.exc_info()[1]
            try:
                os.close(reader)
                gate.retire()
                if custody is not None and not custody.retire(time.monotonic() + 2):
                    custody._process.kill()
                    custody._process.wait(timeout=2)
                    self.fail('custodian did not retire cleanly')
            except Exception as exc:
                if original is None:
                    raise
                original.add_note(f'custodian cleanup: {exc!r}')
            finally:
                try:
                    child_stderr.close()
                except OSError as exc:
                    if original is None:
                        raise
                    original.add_note(f'custodian stderr cleanup: {exc!r}')

    def test_failed_acknowledgement_stays_disabled(self):
        from contextlib import redirect_stderr
        import io
        from types import SimpleNamespace

        diagnostic = self.enterContext(redirect_stderr(StringIO()))
        expected_diagnostics = []
        self.addCleanup(self._assert_expected_stderr, diagnostic, expected_diagnostics)

        for failure in ('mismatch', 'eof', 'unexpected'):
            with self.subTest(failure=failure), self._custodian_socket() as (custody, peer, ready):
                root = self.base / failure
                admitted = admitted_store_fixture(root, P, project_name='failed acknowledgement')
                service = self.m.ApiService(str(root), clock=lambda: 1, bridge_port=0,
                                            admission=admitted.receipt)
                service.arm_foreground()
                service._notifier_custodian = custody
                diagnostics = io.StringIO()
                data = ready.replace(b'ack-fixture', b'wrong') if failure == 'mismatch' else ready
                if failure == 'eof':
                    peer.shutdown(socket.SHUT_WR)
                else:
                    peer.sendall(data)
                breaker = RuntimeError('unexpected validator failure')

                def decode(raw):
                    if failure == 'unexpected':
                        raise breaker
                    return json.loads(raw)

                serving = None
                try:
                    with (redirect_stderr(diagnostics),
                          patch.dict(custody.acknowledge.__globals__, json=SimpleNamespace(loads=decode)),
                          patch.object(self.m.notifier, 'notify_pass') as notify):
                        custody.spawned_at = time.monotonic() - (self.m.NOTIFIER_ACK_WINDOW_S + 1)
                        path = service.start()
                        self.assertIsNotNone(path)
                        self._join_ack(service._notify_thread)
                        notify.assert_not_called()
                    self.assertTrue(custody._disabled)
                    self.assertEqual(select.select([peer], [], [], 0)[0], [])
                    self.assertEqual(diagnostics.getvalue().count('notifier issue capability unavailable'),
                                     int(failure != 'unexpected'))
                    self.assertIs(service._notify_error, breaker if failure == 'unexpected' else None)
                    if failure != 'unexpected':
                        metadata = json.loads(Path(path).read_bytes())
                        serving = threading.Thread(target=service.serve_forever, daemon=True)
                        serving.start()
                        connection = Connection(metadata['socket'])
                        try:
                            self.assertIn('result', connection.connected)
                        finally:
                            connection.close()
                finally:
                    self.assertEqual(service.stop(), 0)
                    expected_diagnostics.append(self._stop_line(service))
                    if serving is not None:
                        self._join_ack(serving)

    def test_stop_and_notify_thread_admission_are_linearized(self):
        for case in ('park', 'timeout', 'start raises'):
            with self.subTest(case=case):
                self._exercise_notify_admission(case, self.base / ('admit-' + case.replace(' ', '-')))

    def _exercise_notify_admission(self, case, root):
        from types import SimpleNamespace

        admitted = admitted_store_fixture(root, P, project_name='admission')
        service = self.m.ApiService(str(root), clock=lambda: 1, bridge_port=0, admission=admitted.receipt)
        parked, release, stop_started, stop_done, retired = (threading.Event() for _ in range(5))
        events, start_errors, stop_errors = [], [], []
        fail_start = RuntimeError('fixture start failed')

        def retire(deadline):
            events.append(('retire', time.monotonic()))
            retired.set()
            return True

        service._notifier_custodian = SimpleNamespace(
            program='fixture', spawned_at=time.monotonic(), acknowledge=lambda *args: False,
            begin_stop=lambda attempt: None, retire=retire)
        real_lock = service._notify_lock

        class RecordedLock:
            def __enter__(self):
                real_lock.acquire()
                return self

            def __exit__(self, *args):
                events.append(('admission exit', time.monotonic()))
                real_lock.release()

            def acquire(self, *args, **kwargs):
                return real_lock.acquire(*args, **kwargs)

            def release(self):
                real_lock.release()

        service._notify_lock = RecordedLock()
        native_start, native_join = threading.Thread.start, threading.Thread.join

        def start(thread):
            if thread.name == 'adt-queue-notify':
                if case == 'start raises':
                    raise fail_start
                parked.set()
                if not release.wait(3):
                    raise TimeoutError('test did not release admission')
            return native_start(thread)

        def join(thread, *args, **kwargs):
            value = native_join(thread, *args, **kwargs)
            if thread.name == 'adt-queue-notify' and not thread.is_alive():
                events.append(('join', time.monotonic()))
            return value

        def launch():
            try:
                service.start()
            except BaseException as error:
                start_errors.append(error)

        def stop():
            now = time.monotonic()
            attempt = SimpleNamespace(active=now, work=now + (0.35 if case == 'timeout' else 2))
            writer = service.writer
            prior_epoch = writer._epoch
            epoch = SimpleNamespace(attempt=attempt, admission_closed=True, notifier_gate=None,
                                    join_fencer=writer.fence_for_stop)
            service._foreground = writer._epoch = epoch
            stop_started.set()
            try:
                service._stop_owned(attempt)
            except BaseException as error:
                stop_errors.append(error)
            finally:
                service._foreground = None
                writer._epoch = prior_epoch
                stop_done.set()

        starter = threading.Thread(target=launch, daemon=True)
        stopper = threading.Thread(target=stop, daemon=True)
        with (patch.object(threading.Thread, 'start', start), patch.object(threading.Thread, 'join', join)):
            try:
                starter.start()
                if case == 'start raises':
                    self._join_ack(starter)
                    self.assertEqual(start_errors, [fail_start])
                    self.assertIsNone(service._notify_thread)
                    service.stop()
                    self.assertNotIn('join', [name for name, _ in events])
                    return
                self.assertTrue(parked.wait(2), start_errors)
                stopper.start()
                self.assertTrue(stop_started.wait(1))
                self.assertTrue(service._stopping.wait(1))
                if case == 'timeout':
                    self.assertTrue(stop_done.wait(0.85), 'stop exceeded bounded lock wait')
                    self.assertEqual([str(error) for error in stop_errors], ['notifier retirement incomplete'])
                    self.assertFalse(retired.is_set())
                else:
                    retired.wait(0.2)
                    release.set()
                    self.assertTrue(stop_done.wait(2))
                    names = [name for name, _ in events]
                    self.assertLess(names.index('admission exit'), names.index('retire'), events)
                    self.assertLess(names.index('join'), names.index('retire'), events)
                    selected = [events[names.index(name)] for name in ('admission exit', 'join', 'retire')]
                    samples = [tick for _, tick in selected]
                    self.assertEqual(samples, sorted(samples), selected)
                    sample_path = os.environ.get('ADT_TEST8_SAMPLES')
                    if sample_path:
                        with Path(sample_path).open('a') as out:
                            print(json.dumps(dict(selected)), file=out)
                    self.assertEqual(stop_errors, [])
            finally:
                release.set()
                if starter.ident is not None:
                    self._join_ack(starter)
                if stopper.ident is not None:
                    self._join_ack(stopper)
                service.stop()

    def test_start_without_verified_idle_opens_no_store(self):
        service = self.m.ApiService(str(self.root), clock=lambda: 1)
        with patch.object(store_layout.sqlite3, 'connect') as opens:
            with self.assertRaises(store_layout.LayoutFault):
                service.start()
            opens.assert_not_called()
            self.assertIsNone(service.ready_path)

    @contextmanager
    def _sqlite_trace(self, phase):
        original = store_layout.sqlite3.connect
        observed = []

        def connect(database, *args, **kwargs):
            observed.append((phase(), database, kwargs.get('uri', False)))
            return original(database, *args, **kwargs)

        with patch.object(store_layout.sqlite3, 'connect', connect):
            yield observed

    def _assert_protected_trace(self, observed, expected):
        actual = [entry for entry in observed if entry[1] != ':memory:']
        self.assertEqual(actual, [(phase, path.resolve().as_uri() + '?mode=ro&immutable=1', True)
                                  for phase, path in expected])

    def _assert_no_publication(self, service, root):
        self.assertIsNone(service.ready_path)
        self.assertIsNone(service._retired_admission)
        self.assertFalse((root / lifecycle_paths._LIVE_LOCATOR).exists())

    def _assert_armed(self, service, root, admission):
        self._assert_no_publication(service, root)
        with store_layout.IncumbentGuard.acquire(root, expected_lock=admission.idle.lock) as guard:
            armed = guard.read()
            self.assertEqual(armed, service._owned_arm)
            self.assertEqual((armed.phase, armed.root, armed.lock),
                             ('armed', admission.idle.root, admission.idle.lock))

    @staticmethod
    def _replace_member(path):
        replacement = path.with_name('replacement')
        replacement.write_bytes(path.read_bytes())
        replacement.chmod(0o600)
        replacement.replace(path)

    def test_startup_path_and_proof_refusals_precede_sqlite(self):
        root = self.root.resolve()
        record = root / store_layout._INCUMBENT
        idle = record.read_bytes()
        cases = (
            (root, None, 'startup-unverified'),
            (root, str(self.base / 'missing-startup-socket'), 'startup_peer'),
            (root.with_name(root.name.upper()), None, 'startup-unverified'),
            (root.with_name('canonical-leaf'), None, 'startup-unverified'),
        )
        for canonical, startup_socket, reason in cases:
            with self.subTest(canonical=canonical, startup_socket=startup_socket):
                visible = Path.lstat

                def stat_canonical(path):
                    return visible(root if path == canonical else path)

                service = self.m.ApiService(str(root), clock=lambda: 1,
                                            admission=self.admitted.receipt, startup_socket=startup_socket)
                self.addCleanup(service.stop)
                with (patch.object(Path, 'lstat', stat_canonical),
                      patch.object(store_layout, 'production_root', return_value=canonical),
                      patch.object(store_layout.sqlite3, 'connect') as opens):
                    with self.assertRaisesRegex(store_layout.LayoutFault, reason):
                        service.start()
                    opens.assert_not_called()
                self.assertEqual(record.read_bytes(), idle)
                self._assert_no_publication(service, root)

    def test_production_symlink_refuses_before_startup_and_sqlite(self):
        root = self.root.resolve()
        alias = root.with_name('production-link')
        alias.symlink_to(root, target_is_directory=True)
        record = root / store_layout._INCUMBENT
        idle = record.read_bytes()
        from relay_engine import owner_start

        service = self.m.ApiService(str(alias), clock=lambda: 1, admission=self.admitted.receipt,
                                    startup_socket=str(self.base / 'synthetic-startup-socket'))
        self.addCleanup(service.stop)
        with (patch.object(store_layout, 'production_root', return_value=root),
              patch.object(owner_start, 'verify_service_start') as startup,
              patch.object(store_layout.sqlite3, 'connect') as opens):
            with self.assertRaisesRegex(store_layout.LayoutFault, 'startup-unverified'):
                service.start()
            startup.assert_not_called()
            opens.assert_not_called()
        self.assertEqual(record.read_bytes(), idle)
        self._assert_no_publication(service, root)

    def test_moved_production_kind_refuses_at_immutable_preflight(self):
        record = self.root / store_layout._INCUMBENT
        idle = record.read_bytes()
        path = store_layout.catalogue_path(self.root)
        with closing(store_layout.sqlite3.connect(path)) as db, db:
            db.execute("UPDATE catalogue_identity SET kind='production' WHERE id=1").close()
        with self._sqlite_trace(lambda: 'armed' if self.service._owned_arm else 'preflight') as trace:
            with self.assertRaisesRegex(store_layout.LayoutFault, 'wrong-kind'):
                self.service.start()
        self._assert_protected_trace(trace, [('preflight', path)])
        self.assertEqual(record.read_bytes(), idle)
        self._assert_no_publication(self.service, self.root)

    def _g12_assert_unarmed(self, service, original_record):
        self.assertIsNone(service._owned_arm)
        self.assertEqual((self.root / store_layout._INCUMBENT).read_bytes(), original_record)
        self._assert_no_publication(service, self.root)

    def test_g12_isolated_wrong_kind_refused(self):
        record = (self.root / store_layout._INCUMBENT).read_bytes()
        with closing(store_layout.open_catalogue(self.root)) as db, db:
            db.execute("UPDATE catalogue_identity SET kind='production' WHERE id=1").close()
        with patch.object(store_layout.IncumbentGuard, 'arm',
                          side_effect=AssertionError('unexpected arm')) as arm:
            with self.assertRaises(store_layout.LayoutFault) as refused:
                self.service.start()
            arm.assert_not_called()
        self.assertEqual(refused.exception.cause, 'wrong-kind')
        self._g12_assert_unarmed(self.service, record)

    def test_g12_production_alias_refused(self):
        record = (self.root / store_layout._INCUMBENT).read_bytes()
        alias = self.root.with_name('production-alias')
        alias.symlink_to(self.root.resolve(), target_is_directory=True)
        service = self.m.ApiService(str(alias), clock=lambda: 1, admission=self.admitted.receipt,
                                    startup_socket=str(self.base / 'not-opened'))
        self.addCleanup(service.stop)
        from relay_engine import owner_start
        with (patch.object(store_layout, 'production_root', return_value=self.root.resolve()),
              patch.object(owner_start, 'verify_service_start',
                           side_effect=AssertionError('unexpected startup exchange')) as exchange):
            with self.assertRaises(store_layout.LayoutFault) as refused:
                service.start()
            exchange.assert_not_called()
        self.assertEqual(refused.exception.cause, 'startup-unverified')
        self._g12_assert_unarmed(service, record)

    def test_g12_hard_linked_lock_refused(self):
        record = (self.root / store_layout._INCUMBENT).read_bytes()
        os.link(self.root / store_layout._INCUMBENT_LOCK, self.base / 'lock-alias')
        with patch.object(fcntl, 'flock', side_effect=AssertionError('unexpected flock')) as flock:
            with self.assertRaises(store_layout.LayoutFault) as refused:
                self.service.start()
            flock.assert_not_called()
        self.assertEqual(refused.exception.cause, 'incumbent-invalid')
        self._g12_assert_unarmed(self.service, record)

    def test_g12_root_substitution_refused(self):
        record = (self.root / store_layout._INCUMBENT).read_bytes()
        parked = self.root.with_name('parked-store')
        flock = fcntl.flock

        def swap_after_lock(fd, operation):
            flock(fd, operation)
            self.root.rename(parked)
            self.root.mkdir(mode=0o700)

        def restore_root():
            if parked.exists():
                self.root.rmdir()
                parked.rename(self.root)

        self.addCleanup(restore_root)
        with (patch.object(fcntl, 'flock', side_effect=swap_after_lock) as guarded_flock,
              patch.object(store_layout.IncumbentGuard, 'verify_idle',
                           side_effect=AssertionError('unexpected idle verification')) as verify):
            with self.assertRaises(store_layout.LayoutFault) as refused:
                self.service.start()
            guarded_flock.assert_called_once()
            verify.assert_not_called()
        self.assertTrue(parked.is_dir())
        restore_root()
        self.assertEqual(refused.exception.cause, 'incumbent-invalid')
        self._g12_assert_unarmed(self.service, record)

    def test_g12_missing_catalogue_refused(self):
        record = (self.root / store_layout._INCUMBENT).read_bytes()
        store_layout.catalogue_path(self.root).unlink()
        with (patch.object(store_layout.IncumbentGuard, 'arm') as arm,
              patch.object(store_layout.sqlite3, 'connect',
                           side_effect=AssertionError('unexpected catalogue open')) as opens):
            with self.assertRaises(store_layout.LayoutFault) as refused:
                self.service.start()
            arm.assert_not_called()
            opens.assert_not_called()
        self.assertEqual(refused.exception.cause, 'member-unproved')
        self._g12_assert_unarmed(self.service, record)

    def test_g12_held_original_lock_refused(self):
        record = (self.root / store_layout._INCUMBENT).read_bytes()
        with store_layout.IncumbentGuard.acquire(self.root, expected_lock=self.admitted.idle.lock):
            with patch.object(self.service, '_check_startup',
                           side_effect=AssertionError('unexpected startup check')) as startup:
                with self.assertRaises(self.m.ServiceStartRefused) as refused:
                    self.service.start()
                startup.assert_not_called()
            self.assertEqual(refused.exception.reason, 'store_locked')
            self._g12_assert_unarmed(self.service, record)

    def test_wrong_store_or_selected_member_fences_before_writable_setup(self):
        for case in ('store', 'route', 'ledger'):
            with self.subTest(substitution=case):
                root = self.base / f'identity-{case}'
                admission = admitted_store_fixture(root, P, project_name='admitted')
                other_root = self.base / f'other-{case}'
                other_project = str(uuid4()) if case == 'ledger' else P
                admitted_store_fixture(other_root, other_project, project_name='other')
                catalogue_path = store_layout.catalogue_path(root)
                ledger_path = store_layout.ledger_path(root, P)
                if case == 'store':
                    os.replace(store_layout.catalogue_path(other_root), catalogue_path)
                elif case == 'route':
                    with closing(store_layout.open_catalogue(root)) as catalog, catalog:
                        catalog.execute('DELETE FROM project_routes WHERE project_id=?', (P,)).close()
                else:
                    os.replace(store_layout.ledger_path(other_root, other_project), ledger_path)
                service = self.m.ApiService(str(root), clock=lambda: 1, admission=admission.receipt)
                self.addCleanup(service.stop)
                with self._sqlite_trace(lambda: 'armed' if service._owned_arm else 'preflight') as trace:
                    with self.assertRaises(store_layout.LayoutFault):
                        service.start()
                self._assert_protected_trace(trace, [
                    ('preflight', catalogue_path), ('armed', catalogue_path), ('armed', ledger_path)])
                self._assert_armed(service, root, admission)

    def test_member_inode_substitution_after_protected_read_fences_writer(self):
        ledger = store_layout.ledger_path(self.root, P)
        obtain = store_layout.IncumbentGuard.admit_start

        def substitute(guard, arm):
            members = obtain(guard, arm)
            self._replace_member(ledger)
            return members

        with (patch.object(store_layout.IncumbentGuard, 'admit_start', substitute),
              self._sqlite_trace(lambda: 'armed' if self.service._owned_arm else 'preflight') as trace):
            with self.assertRaisesRegex(store_layout.LayoutFault, 'member-changed'):
                self.service.start()
        path = store_layout.catalogue_path(self.root)
        self._assert_protected_trace(trace, [('preflight', path), ('armed', path), ('armed', ledger)])
        self._assert_armed(self.service, self.root, self.admitted)

    def test_member_substitution_between_preflight_and_arm_preserves_idle(self):
        catalogue_path = store_layout.catalogue_path(self.root)
        record = self.root / store_layout._INCUMBENT
        idle = record.read_bytes()
        create_runtime = self.service._create_runtime

        def substitute(store):
            create_runtime(store)
            self._replace_member(catalogue_path)

        with (patch.object(self.service, '_create_runtime', substitute),
              self._sqlite_trace(lambda: 'armed' if self.service._owned_arm else 'preflight') as trace):
            with self.assertRaisesRegex(store_layout.LayoutFault, 'member-changed'):
                self.service.start()
        self._assert_protected_trace(trace, [('preflight', catalogue_path)])
        self.assertEqual(record.read_bytes(), idle)
        self._assert_no_publication(self.service, self.root)

    def test_member_substitution_after_arm_preserves_fence(self):
        catalogue_path = store_layout.catalogue_path(self.root)
        ledger = store_layout.ledger_path(self.root, P)
        arm = store_layout.IncumbentGuard.arm

        def substitute(guard, idle, owner):
            armed = arm(guard, idle, owner)
            self._replace_member(catalogue_path)
            return armed

        with (patch.object(store_layout.IncumbentGuard, 'arm', substitute),
              self._sqlite_trace(lambda: 'armed' if self.service._owned_arm else 'preflight') as trace):
            with self.assertRaisesRegex(store_layout.LayoutFault, 'member-changed'):
                self.service.start()
        self._assert_protected_trace(trace, [
            ('preflight', catalogue_path), ('armed', catalogue_path), ('armed', ledger)])
        self._assert_armed(self.service, self.root, self.admitted)

    def test_stop_before_first_open_keeps_sqlite_unopened(self):
        for port in (None, 0):
            with self.subTest(bridge=port):
                root = self.base / f'early-{port}'
                admission = admitted_store_fixture(root, P, project_name='service')
                service = self.m.ApiService(str(root), clock=lambda: 1, bridge_port=port,
                                             admission=admission.receipt, notifier_mode='off')
                service.arm_foreground()
                self.addCleanup(service.stop)
                arm = store_layout.IncumbentGuard.arm

                def arm_then_stop(guard, idle, owner):
                    record = arm(guard, idle, owner)
                    self.assertEqual(guard.read(), record)
                    service._foreground.enter_stop()
                    return record

                with (patch.object(store_layout.IncumbentGuard, 'arm', arm_then_stop),
                      self._sqlite_trace(lambda: 'after-stop' if service.is_stopping() else 'preflight') as trace):
                    try:
                        self.assertIsNone(service.start())
                        self.assertFalse(any(phase == 'after-stop' for phase, *_ in trace))
                        path = store_layout.catalogue_path(root)
                        self._assert_protected_trace(trace, [('preflight', path)])
                        self._assert_no_publication(service, root)
                    finally:
                        with self._sqlite_trace(lambda: 'retirement') as retirement:
                            self.assertEqual(service.stop(), 0)
                self._assert_protected_trace(retirement, [
                    ('retirement', path), ('retirement', store_layout.ledger_path(root, P))])
                with store_layout.IncumbentGuard.acquire(root, expected_lock=admission.idle.lock) as guard:
                    guard.verify_idle(*service._retired_admission)

    def test_stop_before_kind_preflight_opens_no_sqlite(self):
        guard_verify = store_layout.IncumbentGuard.verify_idle

        def stop_after_receipt(guard, idle, proof):
            result = guard_verify(guard, idle, proof)
            self.service._foreground.enter_stop()
            return result

        self._check_preflight_stop(store_layout.IncumbentGuard, 'verify_idle', stop_after_receipt, ())

    def test_stop_during_kind_preflight_refuses_arm(self):
        open_protected = store_layout._immutable_incumbent_read

        def stop_during_connection(path):
            result = open_protected(path)
            self.service._foreground.enter_stop()
            return result

        path = store_layout.catalogue_path(self.root)
        self._check_preflight_stop(store_layout, '_immutable_incumbent_read', stop_during_connection,
                                   [('preflight', path)])

    def _check_preflight_stop(self, target, name, replacement, expected):
        record = self.root / store_layout._INCUMBENT
        idle = record.read_bytes()
        self.service.arm_foreground()
        with (patch.object(target, name, replacement),
              self._sqlite_trace(lambda: 'after-stop' if self.service.is_stopping() else 'preflight') as trace):
            try:
                self.assertIsNone(self.service.start())
                self.assertFalse(any(phase == 'after-stop' for phase, *_ in trace))
                self._assert_protected_trace(trace, expected)
                self._assert_no_publication(self.service, self.root)
            finally:
                self.assertEqual(self.service.stop(), 0)
        self.assertEqual(record.read_bytes(), idle)

    def test_parked_kind_preflight_honors_hard_stop(self):
        self._check_incomplete_startup_stop('preflight', None)

    def test_early_stop_member_substitution_preserves_fence(self):
        for port in (None, 0):
            with self.subTest(bridge=port):
                self._check_incomplete_startup_stop('early-substitution', port)

    def test_unresolved_armed_admission_stop_preserves_fence(self):
        for port in (None, 0):
            with self.subTest(bridge=port):
                self._check_incomplete_startup_stop('unresolved', port)

    def _check_incomplete_startup_stop(self, phase, port):
        root = self.base / f'{phase}-{port}'
        admission = admitted_store_fixture(root, P, project_name='service')
        tools = Path(__file__).resolve().parents[2]
        reader, writer = os.pipe()
        script = f"""
import os, threading
from pathlib import Path
from relay_engine import api_service, store_layout

root = Path({str(root)!r})
phase = {phase!r}
record = root / store_layout._INCUMBENT
arm = store_layout.IncumbentGuard.arm
connect = store_layout.sqlite3.connect
open_protected = store_layout._immutable_incumbent_read

def trace(database, *args, **kwargs):
    if database != ':memory:' and not database.endswith('?mode=ro&immutable=1'):
        print('unexpected ordinary SQLite', flush=True)
    return connect(database, *args, **kwargs)

def arm_cut(guard, idle, owner):
    armed = arm(guard, idle, owner)
    if phase == 'early-substitution':
        catalogue = store_layout.catalogue_path(root)
        replacement = catalogue.with_name('replacement')
        replacement.write_bytes(catalogue.read_bytes())
        replacement.chmod(0o600)
        replacement.replace(catalogue)
        print(record.read_bytes().hex(), flush=True)
        service._foreground.enter_stop()
    return armed

def park(guard, armed):
    assert service._admission_unresolved
    print(record.read_bytes().hex(), flush=True)
    threading.Event().wait()

def park_preflight(path):
    with open_protected(path):
        print(record.read_bytes().hex(), flush=True)
        threading.Event().wait()

store_layout.sqlite3.connect = trace
store_layout.IncumbentGuard.arm = arm_cut
if phase == 'unresolved':
    store_layout.IncumbentGuard.admit_start = park
if phase == 'preflight':
    store_layout._immutable_incumbent_read = park_preflight
service = api_service.ApiService(str(root), clock=lambda: 1, bridge_port={port!r},
                                 idle_fd=int(os.environ.pop('ADT_PRIVATE_IDLE_FD')),
                                 retirement_fd={writer}, notifier_mode='off')
service.arm_foreground()
assert service.start() is None
raise SystemExit(service.stop())
"""
        try:
            with private_idle(admission) as (fd, env), subprocess.Popen(
                [sys.executable, '-c', script], pass_fds=(fd, writer),
                env=dict(env, PYTHONPATH=str(tools)), stdout=subprocess.PIPE, stderr=subprocess.PIPE
            ) as proc:
                os.close(writer)
                writer = None
                try:
                    self._wait_for_child_start(proc)
                    held_record = bytes.fromhex(proc.stdout.readline().decode('ascii'))
                    self.assertTrue(held_record)
                    started = time.monotonic()
                    if phase != 'early-substitution':
                        proc.terminate()
                    output, error = proc.communicate(timeout=5)
                    self.assertEqual((proc.returncode, output), (75, b''), error)
                    self.assertLess(time.monotonic() - started, 5)
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.communicate(timeout=5)
            self.assertEqual(os.read(reader, 1), b'')
        finally:
            os.close(reader)
            if writer is not None:
                os.close(writer)
        self.assertEqual((root / store_layout._INCUMBENT).read_bytes(), held_record)
        self.assertFalse((root / lifecycle_paths._LIVE_LOCATOR).exists())
        with store_layout.IncumbentGuard.acquire(root, expected_lock=admission.idle.lock) as guard:
            self.assertEqual(guard.read().phase, 'idle' if phase == 'preflight' else 'armed')

    def test_receipt_transport_refuses_short_oversized_and_expired_before_open(self):
        for case in ('short', 'oversized', 'expired'):
            with self.subTest(receipt=case):
                reader, writer = os.pipe()
                expired_done = threading.Event() if case == 'expired' else None
                def supply():
                    with os.fdopen(writer, 'wb') as pipe:
                        if expired_done is not None:
                            if not expired_done.wait(10):
                                raise AssertionError('expired receipt writer did not receive start completion')
                        else:
                            size = 1 if case == 'short' else store_layout._IDLE_RECEIPT_LIMIT + 1
                            pipe.write(b'{' * size)
                with ThreadPoolExecutor(max_workers=1) as pool:
                    producer = pool.submit(supply)
                    service = self.m.ApiService(str(self.root), clock=lambda: 1, idle_fd=reader)
                    with patch.object(store_layout.sqlite3, 'connect') as opens:
                        reason = 'idle-receipt-expired' if case == 'expired' else 'idle-receipt-invalid'
                        try:
                            with self.assertRaisesRegex(store_layout.LayoutFault, reason):
                                service.start()
                        finally:
                            if expired_done is not None:
                                expired_done.set()
                        opens.assert_not_called()
                    producer.result(timeout=3)
                self.assertIsNone(service.ready_path)
                self.assertFalse((self.root / lifecycle_paths._LIVE_LOCATOR).exists())
                print(json.dumps({'receipt_transport': case, 'refusal': reason, 'ordinary_opens': 0}))

    def test_stop_while_receipt_intake_parked(self):
        tools = Path(__file__).resolve().parents[2]
        reader, writer = os.pipe()
        script = f"""
import sys, threading
from relay_engine import api_service, store_layout
def park(fd, **kwargs):
    print('intake', flush=True)
    threading.Event().wait()
def opening(*args, **kwargs):
    print('unexpected SQLite', flush=True)
api_service._read_idle_receipt = park
store_layout.sqlite3.connect = opening
service = api_service.ApiService({str(self.root)!r}, clock=lambda: 1, idle_fd={reader})
service.arm_foreground()
service.start()
"""
        try:
            with subprocess.Popen([sys.executable, '-c', script], pass_fds=(reader,),
                                  env=dict(os.environ, PYTHONPATH=str(tools)),
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
                self._wait_for_child_start(proc)
                self.assertEqual(proc.stdout.readline().strip(), b'intake')
                started = time.monotonic()
                proc.terminate()
                output, diagnostic = proc.communicate(timeout=5)
                self.assertEqual((proc.returncode, output), (75, b''), diagnostic)
                self.assertLess(time.monotonic() - started, 5)
                self.assertFalse((self.root / lifecycle_paths._LIVE_LOCATOR).exists())
        finally:
            os.close(reader)
            os.close(writer)

    def test_stop_after_admitted_catalogue_before_ready_withdraws_publication(self):
        diagnostic = self.enterContext(redirect_stderr(StringIO()))
        expected_diagnostics = []
        self.addCleanup(self._assert_expected_stderr, diagnostic, expected_diagnostics)

        for port in (None, 0):
            with self.subTest(bridge=port):
                root = self.base / f'late-{port}'
                admission = admitted_store_fixture(root, P, project_name='service')
                service = self.m.ApiService(str(root), clock=lambda: 1, bridge_port=port,
                                             admission=admission.receipt, notifier_mode='off')
                service.arm_foreground()
                self.addCleanup(service.stop)
                stopping = service.is_stopping
                triggered = False

                def stop_after_last_sample():
                    nonlocal triggered
                    observed = stopping()
                    if not triggered and 'ready.pending' in service._runtime_files:
                        triggered = True
                        self.assertTrue((service.runtime_dir / 'ready.pending').exists())
                        self.assertFalse(Path(service.ready_path).exists())
                        service._foreground.enter_stop()
                    return observed

                publish = os.replace if port is None else os.link
                with (patch.object(service, 'is_stopping', side_effect=stop_after_last_sample),
                      patch.object(os, publish.__name__, wraps=publish) as published,
                      patch.object(service, '_publish_locator', wraps=service._publish_locator) as locator,
                      patch.object(store_layout, 'open_ledger_runtime', wraps=store_layout.open_ledger_runtime) as opens,
                      patch.object(api_writer.StoreWriter, 'join_project', autospec=True) as joins):
                    self.assertIsNone(service.start())
                    self.assertTrue(service._start_identity_proved)
                    opens.assert_not_called()
                    joins.assert_not_called()
                    self.assertTrue(triggered)
                    self.assertFalse(any(Path(call.args[1]).name == 'ready.json'
                                         for call in published.call_args_list))
                    locator.assert_not_called()
                self.assertFalse((root / lifecycle_paths._LIVE_LOCATOR).exists())
                self.assertEqual(service.stop(), 0)
                expected_diagnostics.append(self._stop_line(service))
                self.assertFalse(Path(service.ready_path).exists())
                self.assertEqual(service._retired_admission[0].phase, 'idle')

    def test_direct_stop_fences_a_substituted_runtime(self):
        ready = Path(self.service.start())
        runtime = ready.parent
        moved = runtime.with_name('moved')
        runtime.rename(moved)
        runtime.mkdir(mode=0o700)
        replacement = runtime / 'ready.json'
        replacement.write_bytes(b'replacement')
        try:
            with self.assertRaises(OSError):
                self.service.stop()
            self.assertEqual(replacement.read_bytes(), b'replacement')
            self.assertTrue((moved / 'ready.json').exists())
            self.assertEqual(self.service._guard.read().phase, 'armed')
            self.assertIsNone(self.service._retired_admission)
        finally:
            replacement.unlink()
            runtime.rmdir()
            moved.rename(runtime)

    def test_console_rejects_wrong_live_protocol_instance_without_sqlite(self):
        from dataclasses import replace

        self.start()
        with patch.object(store_layout.sqlite3, 'connect') as opens:
            self.assertIsInstance(lifecycle_paths.console_target(str(self.root)), lifecycle_paths.ConsoleTarget)
            with patch.object(self.service, 'runtime', replace(self.service.runtime, runtime_instance_id=uuid4().hex)):
                self.assertIsInstance(lifecycle_paths.console_target(str(self.root)),
                                      lifecycle_paths.ConsoleTargetUnavailable)
            opens.assert_not_called()

    def test_console_ordinary_locator_rejects_wrong_epoch_without_sqlite(self):
        from relay_engine import lifecycle_paths
        self.start()
        target = lifecycle_paths.console_target(str(self.root))
        self.assertIsInstance(target, lifecycle_paths.ConsoleTarget)
        locator = self.root / lifecycle_paths._LIVE_LOCATOR
        original = locator.read_bytes()
        stale = json.loads(original)
        stale['instance'] = uuid4().hex
        locator.write_bytes(store_layout._canonical_frame(stale))
        self.addCleanup(locator.write_bytes, original)
        with patch.object(store_layout.sqlite3, 'connect') as opens:
            observed = lifecycle_paths.console_target(str(self.root))
        opens.assert_not_called()
        self.assertIsInstance(observed, lifecycle_paths.ConsoleTargetUnavailable)

    def test_in_process_start_leaves_limit_and_stderr(self):
        from contextlib import redirect_stderr
        from io import StringIO
        import resource

        with low_open_file_limit() as constrained:
            with redirect_stderr(StringIO()) as stderr, patch.object(resource, 'setrlimit') as adjust:
                self.start()
            adjust.assert_not_called()
            self.assertEqual(resource.getrlimit(resource.RLIMIT_NOFILE), constrained)
            self.assertEqual(stderr.getvalue(), '')

    def test_connection_wait_past_fd_setsize(self):
        code = """
import fcntl, os, resource, select, sys, time
from types import SimpleNamespace
from unittest.mock import patch
from relay_engine import api_service, store_layout

limit = resource.RLIMIT_NOFILE
soft, hard = resource.getrlimit(limit)
if soft < 2048:
    resource.setrlimit(limit, (2048, hard))
r, w = os.pipe()
new = fcntl.fcntl(w if sys.argv[1] == 'private-write' else r, fcntl.F_DUPFD, 1025)
try:
    select.select([new], [], [], 0)
except ValueError:
    pass
else:
    raise AssertionError('select control accepted descriptor above FD_SETSIZE')

if sys.argv[1] == 'idle-read':
    os.write(w, b'idle')
    os.close(w)
    with patch.object(store_layout, '_decode_idle_receipt', return_value='receipt') as decode:
        assert api_service._read_idle_receipt(new, deadline=time.monotonic() + 1) == 'receipt'
        decode.assert_called_once_with(b'idle')
elif sys.argv[1] == 'private-write':
    api_service._write_private_frame(new, b'private', time.monotonic() + 1)
    assert os.read(r, 7) == b'private'
else:
    os.write(w, b'wake')
    epoch = SimpleNamespace(_finished=False, attempt=None, read_fd=new)
    real_read = os.read

    def finish(fd, size):
        assert fd == new
        assert real_read(fd, size) == b'wake'
        epoch._finished = True

    with patch.object(os, 'read', side_effect=finish) as read:
        api_service._ForegroundEpoch._observe(epoch)
        read.assert_called_once_with(new, 4096)
"""
        for wait in ('idle-read', 'private-write', 'stop-wake'):
            with self.subTest(wait=wait):
                result = subprocess.run([sys.executable, '-B', '-c', code, wait],
                                        capture_output=True, text=True, timeout=10)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def start(self, service=None):
        service = service or self.service
        ready = Path(service.start())
        data = json.loads(ready.read_bytes())
        if P in service._join_tickets:
            self.assertNotEqual(service._join_tickets[P].wait(time.monotonic() + 5).state, 'pending')
        thread = threading.Thread(target=service.serve_forever)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(service.stop)
        return ready, data

    def connect(self, ready=None):
        if ready is None:
            ready = json.loads(Path(self.service.ready_path).read_bytes())
        conn = Connection(ready['socket'])
        self.addCleanup(conn.close)
        self.assertIn('result', conn.connected)
        return conn

    def sign_in(self, conn, role='planner', *, keys=None):
        result = conn.call('session.sign-in', dict((self.keys if keys is None else keys)[role], host='codex',
            host_session_id=role, operation_key=role))
        self.assertIn('result', result, result)
        return result['result']

    def submit_args(self):
        return {'draft_base64': base64.b64encode(draft(to='platform.implementer')).decode(),
                'submission_key': 'submission'}

    def rows(self, sql, args=()):
        conn = store_layout.open_ledger(self.root, P)
        try:
            return conn.execute(sql, args).fetchall()
        finally:
            conn.close()

    def test_foreground_stop_wins_parked_first_ready(self):
        diagnostic = self.enterContext(redirect_stderr(StringIO()))
        expected_diagnostics = []
        self.addCleanup(self._assert_expected_stderr, diagnostic, expected_diagnostics)

        self.service.bridge_port = 0
        self.service.arm_foreground()
        link = os.link

        def stop_before_ack(source, target, **kwargs):
            if Path(target).name == 'ready.json':
                os.kill(os.getpid(), signal.SIGTERM)
            link(source, target, **kwargs)

        with patch.object(os, 'link', side_effect=stop_before_ack):
            self.assertIsNone(self.service.start())
        ready = Path(self.service.ready_path)
        self.assertTrue(self.service.is_stopping())
        writer = self.service.writer
        if hasattr(writer, 'stop_report'):
            self.assertEqual(self.service.stop(), 0)
        else:
            from types import SimpleNamespace
            with patch.object(writer, 'stop_report', create=True, return_value=SimpleNamespace(
                    abandoned=(), record=None, record_path=None, record_error=None)):
                self.assertEqual(self.service.stop(), 0)
        self.assertFalse(ready.parent.exists())
        expected_diagnostics.append(self._stop_line(self.service))

    def test_foreground_watchdog_exits_with_original_work_parked(self):
        for phase in ('cleanup', 'report', 'accept', 'record-sync'):
            with self.subTest(phase=phase):
                self.check_hard_stop_with_parked_owner(phase)

    def test_foreground_watchdog_observes_signal_sent_to_another_thread(self):
        for name in ('adt-stop-observer', 'adt-store-fence', 'main'):
            with self.subTest(thread=name):
                try:
                    self.check_hard_stop_with_parked_owner('accept', deliver='thread:' + name)
                except subprocess.TimeoutExpired:
                    self.fail(f'child alive 5 s after SIGTERM to {name}')
                finally:
                    (self.base / 'accept').unlink(missing_ok=True)

    def _stop_report_child(self, scenario, *, root=None):
        # Real foreground epoch and timeout, with real or substituted S21 reports.
        script = """
import errno
import inspect
import os
import signal
import sys
import threading
import time
from collections import namedtuple
from pathlib import Path

from relay_engine import api_service, api_writer, store_layout, store_steps
from relay_engine.tests.test_api_service import admitted_store_fixture, P

root, scenario = sys.argv[1:]
admission = admitted_store_fixture(Path(root), P, project_name='service')
service = api_service.ApiService(root, clock=lambda: 1, admission=admission.receipt, notifier_mode='off',
                                 stop_report=lambda *_: print('diagnostic', flush=True))
service.arm_foreground(process_owner=scenario != 's21-record-error-embedded')
startup_isolation = scenario in ('start-isolated', 'start-armed-control')
read_deadlines = []
if startup_isolation:
    # Inject only the former read watchdog's time and exit. The service stop
    # below uses real time, the foreground observer and the writer's settle.
    original_read_declared = api_writer.StoreWriter.read_declared
    read_clock = 100.0
    old_read_deadline = read_clock + 55.0 + 5.0

    def observed_start_read(writer, declared, fn):
        def check_empty_then_read(conns):
            assert store_layout.open_stops(conns['catalogue']) == []
            return fn(conns)

        result = original_read_declared(writer, declared, check_empty_then_read)
        assert result is False
        print('open-stops-empty', flush=True)
        if scenario == 'start-armed-control':
            read_deadlines.append((old_read_deadline, lambda: os._exit(91)))
        return result

    api_writer.StoreWriter.read_declared = observed_start_read
ready = service.start()
assert ready is not None
print(ready, flush=True)
if startup_isolation:
    api_writer.StoreWriter.read_declared = original_read_declared
    read_clock = old_read_deadline + 1
    for deadline, observe_exit in read_deadlines:
        if read_clock >= deadline:
            observe_exit()
    print('past-read-deadline', flush=True)
writer = service.writer
report_type = namedtuple('StopReport', 'abandoned record record_path record_error')
record_type = namedtuple('StopRecord', 'runtime_instance_id written_at abandoned')
abandoned_type = namedtuple('AbandonedWork', 'kind form outcome job_id project_ids files')
abandoned = () if startup_isolation or scenario in ('clean-signal', 'blocked-write', 'drop-signal-status') else (
    abandoned_type('job', 'worker', 'not_committed', 'job-1', (P,), ()),)
record = record_type(service._instance_id, '2026-12-03T00:00:00Z', abandoned) if abandoned else None
record_path = str(Path(root) / 'writer' / ('stop-' + service._instance_id + '.json')) if abandoned else None
late_report = scenario in ('late-report-settled', 'late-report-unsettled')
record_error = 'timeout' if scenario == 'record-error' or late_report else None
if record_error:
    record_path = None

def report(attempt):
    assert attempt is service._foreground.attempt
    if not getattr(report, 'called', False):
        if late_report:
            assert attempt.diagnostic <= time.monotonic() < attempt.hard
        else:
            assert time.monotonic() < attempt.diagnostic
        print('report', flush=True)
        report.called = True
    return report_type(abandoned, record, record_path, record_error)

if scenario.startswith('s21-record-'):
    with writer._lock:
        writer._abandoned_job = api_writer.AbandonedWork(
            'job', 'worker', 'job-1', (P,), (), 'not_committed')
    if scenario.startswith('s21-record-error'):
        def fail_record_write(*_):
            raise OSError('fixture write failure')
        api_writer._write_stop_record = fail_record_write
    elif scenario == 's21-record-cutoff':
        api_writer._write_stop_record = lambda *_: threading.Event().wait()
        real_settle = writer.settle_service_stop

        def settle_with_unresolved_work(attempt):
            assert real_settle(attempt) is True
            assert writer.stop_report(attempt).record_error == 'timeout'
            return False
        writer.settle_service_stop = settle_with_unresolved_work
elif scenario != 'held-before-settle':
    writer.stop_report = report
if scenario == 'held-before-settle':
    epoch = service._foreground
    held, release = threading.Event(), threading.Event()

    def hold_job(_connections):
        held.set()
        release.wait()

    job = api_writer.DeclaredJob(store_steps.Declared('written', {}), hold_job)
    threading.Thread(target=writer.submit_declared, args=(job,), daemon=True).start()
    assert held.wait(2)
    active = writer._active_request
    assert active is not None and not active.done.is_set()

    # Keep the fencer from publishing while the actual writer job is parked.
    epoch._fence_writer = lambda _attempt: release.wait()

    def incomplete_after_active(attempt):
        release.wait(max(0, attempt.active - time.monotonic()))
        assert attempt.active <= time.monotonic() < attempt.diagnostic
        assert writer._active_request is active and not active.done.is_set()
        assert writer._abandoned_job is None
        print('writer-held-past-active', flush=True)
        return False

    epoch.join_fencer = incomplete_after_active
    real_report = writer.stop_report

    def observe_report(attempt):
        print('report', flush=True)
        return real_report(attempt)

    writer.stop_report = observe_report
    writer.settle_service_stop = lambda _attempt: print('unexpected settle', flush=True)
elif scenario in ('fence-incomplete', 'fence-raises'):
    def incomplete_fence(attempt):
        if scenario == 'fence-raises':
            raise OSError('fixture fence failure')
        return False
    service._foreground.join_fencer = incomplete_fence
    def must_not_settle(attempt):
        print('unexpected settle', flush=True)
        raise AssertionError('settle ran with an incomplete fence')
    writer.settle_service_stop = must_not_settle
elif scenario == 'settle-raises':
    def raising_settle(attempt):
        assert attempt is service._foreground.attempt
        assert time.monotonic() < attempt.diagnostic
        print('settle-raised', flush=True)
        raise OSError('fixture settle failure')
    writer.settle_service_stop = raising_settle
elif late_report:
    real_settle = writer.settle_service_stop

    def settle_after_report_write_times_out(attempt):
        # S21 also calls stop_report inside its real settle. This fixture
        # substitutes the cached result only for the service's later read.
        writer.stop_report = lambda *_: None
        try:
            assert real_settle(attempt) is True
        finally:
            writer.stop_report = report
        threading.Event().wait(max(0, attempt.diagnostic - time.monotonic()) + 0.02)
        return scenario == 'late-report-settled'

    writer.settle_service_stop = settle_after_report_write_times_out
elif scenario == 'settle-false':
    writer.settle_service_stop = lambda attempt: False
elif scenario.startswith('settle-blocked'):
    writer.settle_service_stop = lambda attempt: threading.Event().wait()
elif scenario == 'blocked-write':
    original_stderr = sys.stderr
    class BlockedExitLine:
        def write(self, text):
            if text.startswith('adt engine: run '):
                print('exit-line-blocked', flush=True)
                threading.Event().wait()
            return original_stderr.write(text)
        def flush(self):
            original_stderr.flush()
    sys.stderr = BlockedExitLine()
elif scenario == 'drop-signal-status':
    original_stop = service.stop
    service.stop = lambda: original_stop(exit_status=0)
print('run ' + service._instance_id, flush=True)
print(time.monotonic(), flush=True)
if scenario in ('clean-signal', 'settle-blocked-signal', 'drop-signal-status'):
    os.kill(os.getpid(), signal.SIGTERM)
    service.stop()
elif scenario in ('s21-record-error-owner', 's21-record-error-embedded'):
    lock_fd = service._lock_fd
    os.fstat(lock_fd)
    status = service.stop(exit_status=23)
    try:
        os.fstat(lock_fd)
    except OSError as error:
        assert error.errno == errno.EBADF
    else:
        raise AssertionError('stop retained the store lock descriptor')
    print(f'returned {status}', flush=True)
elif 'exit_status' in inspect.signature(service.stop).parameters:
    service.stop(exit_status=0)
else:
    service.stop()
"""
        tools = Path(__file__).resolve().parents[2]
        if root is None:
            root = self.base / f'stop-report-{scenario}'
        result = subprocess.run([sys.executable, '-c', script, str(root), scenario],
                                env=dict(os.environ, PYTHONPATH=str(tools), PYTHONDONTWRITEBYTECODE='1'),
                                capture_output=True, text=True, timeout=CHILD_START_S + 8)
        returned_at = time.monotonic()
        lines = result.stdout.splitlines()
        for index, line in enumerate(lines):
            if line.startswith('run '):
                self.assertLess(returned_at - float(lines[index + 1]), 8,
                                'stop report child took 8 s or more after its origin')
                break
        return result, root

    def test_stop_exit_line_from_report(self):
        result, root = self._stop_report_child('abandoning')
        self.assertEqual(result.returncode, 0, result.stderr)
        _ready, run, _origin, *events = result.stdout.splitlines()
        instance = run.removeprefix('run ')
        record = root / 'writer' / f'stop-{instance}.json'
        self.assertEqual(events, ['report'])
        self.assertEqual(result.stderr.splitlines(), [
            f'adt engine: run {instance} stopped, exit 0, 1 abandoned, stop record {record}',
        ])

    def test_abandoning_stop_exits_at_once(self):
        result, _ = self._stop_report_child('abandoning')
        self.assertEqual(result.returncode, 0, result.stderr)
        ready, _run, origin, *events = result.stdout.splitlines()
        self.assertLess(time.monotonic() - float(origin), 3.5)
        self.assertEqual(events, ['report'])
        self.assertTrue(Path(ready).exists(), 'abandoning stop cleaned up ready before exiting')
        ready_path = Path(ready)
        self.assertTrue(Path(json.loads(ready_path.read_bytes())['socket']).exists())

    def test_stop_report_on_fence_incomplete(self):
        for scenario in ('fence-incomplete', 'fence-raises'):
            with self.subTest(scenario=scenario):
                result, _ = self._stop_report_child(scenario)
                self.assertEqual(result.returncode, 75, result.stderr)
                ready, _run, _origin, *events = result.stdout.splitlines()
                self.assertEqual(events, ['diagnostic'])
                self.assertTrue(Path(ready).exists(), 'incomplete retirement cleaned up ready')

    def test_no_stop_report_before_settle(self):
        result, root = self._stop_report_child('held-before-settle')
        self.assertEqual(result.returncode, 75, result.stderr)
        _ready, _run, origin, *events = result.stdout.splitlines()
        self.assertGreaterEqual(time.monotonic() - float(origin), 3.9)
        self.assertEqual((events, result.stderr, api_writer.read_stop_records(root)),
                         (['writer-held-past-active', 'diagnostic'], '', ()))

    def test_raising_settle_never_reads_or_writes_a_stop_report(self):
        result, root = self._stop_report_child('settle-raises')
        self.assertEqual(result.returncode, 75, result.stderr)
        ready, _run, origin, *events = result.stdout.splitlines()
        self.assertGreaterEqual(time.monotonic() - float(origin), 3.9)
        self.assertEqual((events, result.stderr, api_writer.read_stop_records(root)),
                         (['settle-raised', 'diagnostic'], '', ()))
        self.assertTrue(Path(ready).exists(), 'incomplete retirement cleaned up ready')

    def test_record_error_lines_on_stderr(self):
        result, _ = self._stop_report_child('record-error')
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = result.stderr.splitlines()
        instance = result.stdout.splitlines()[1].removeprefix('run ')
        self.assertEqual(lines[1:], [
            f'Writer stop {instance} at 2026-12-03T00:00:00Z',
            f'job worker job-1 projects={P} files=-: not committed',
        ])
        self.assertIn('exit 0, 1 abandoned, stop record', lines[0])

    def test_reads_cached_record_error_after_diagnostic_cutoff(self):
        for scenario, status in (('late-report-settled', 0), ('late-report-unsettled', 75)):
            with self.subTest(scenario=scenario):
                result, _ = self._stop_report_child(scenario)
                self.assertEqual(result.returncode, status, result.stderr)
                ready, _run, _origin, *events = result.stdout.splitlines()
                self.assertEqual(events, ['report'])
                instance = _run.removeprefix('run ')
                self.assertEqual(result.stderr.splitlines()[1:], [
                    f'Writer stop {instance} at 2026-12-03T00:00:00Z',
                    f'job worker job-1 projects={P} files=-: not committed',
                ])
                self.assertIn(f'exit {status}, 1 abandoned', result.stderr)
                self.assertTrue(Path(ready).exists())

    def test_real_s21_stop_record_written(self):
        result, root = self._stop_report_child('s21-record-written')
        self.assertEqual(result.returncode, 0, result.stderr)
        instance = result.stdout.splitlines()[1].removeprefix('run ')
        record = root.resolve(strict=True) / 'writer' / f'stop-{instance}.json'
        self.assertEqual(result.stderr, (
            f'adt engine: run {instance} stopped, exit 0, 1 abandoned, stop record {record}\n'
        ))
        stored, = api_writer.read_stop_records(root)
        self.assertEqual(stored.runtime_instance_id, instance)
        self.assertEqual(stored.abandoned, (
            api_writer.AbandonedWork('job', 'worker', 'job-1', (P,), (), 'not_committed'),
        ))

    def test_real_s21_stop_record_path_stays_on_one_line(self):
        result, root = self._stop_report_child('s21-record-written', root=self.base / 'stop\nrecord')
        self.assertEqual(result.returncode, 0, result.stderr)
        run, = (line.removeprefix('run ') for line in result.stdout.splitlines()
                if line.startswith('run '))
        record = root.resolve(strict=True) / 'writer' / f'stop-{run}.json'
        self.assertTrue(record.is_file())
        raw = os.fsencode(record)
        digest = hashlib.sha256(raw).hexdigest()[:12]
        self.assertEqual(result.stderr, (
            f'adt engine: run {run} stopped, exit 0, 1 abandoned, '
            f'stop record unrecognized-input (sha256:{digest}, length {len(raw)})\n'
        ))

    def test_real_s21_stop_record_error_and_cutoff(self):
        for scenario, status in (('s21-record-error', 0), ('s21-record-cutoff', 75)):
            with self.subTest(scenario=scenario):
                result, root = self._stop_report_child(scenario)
                self.assertEqual(result.returncode, status, result.stderr)
                instance = result.stdout.splitlines()[1].removeprefix('run ')
                summary, header, item = result.stderr.splitlines()
                self.assertEqual(summary, (
                    f'adt engine: run {instance} stopped, exit {status}, 1 abandoned, stop record none'
                ))
                self.assertRegex(header, rf'^Writer stop {instance} at .+\+00:00$')
                self.assertEqual(item, f'job worker job-1 projects={P} files=-: not committed')
                self.assertEqual(api_writer.read_stop_records(root), ())

    def test_abandoned_stop_only_exits_a_process_owner(self):
        for mode, child_status in (('owner', 23), ('embedded', 0)):
            with self.subTest(mode=mode):
                result, root = self._stop_report_child(f's21-record-error-{mode}')
                ready, run, _origin, *events = result.stdout.splitlines()
                instance = run.removeprefix('run ')
                summary, header, item = result.stderr.splitlines()
                self.assertEqual(summary, (
                    f'adt engine: run {instance} stopped, exit 23, 1 abandoned, stop record none'
                ))
                self.assertRegex(header, rf'^Writer stop {instance} at .+\+00:00$')
                self.assertEqual(item, f'job worker job-1 projects={P} files=-: not committed')
                self.assertEqual(events, [] if mode == 'owner' else ['returned 23'])
                self.assertEqual(result.returncode, child_status, result.stderr)
                self.assertEqual(Path(ready).exists(), mode == 'owner')
                self.assertEqual(Path(ready).with_name('api.sock').exists(), mode == 'owner')
                self.assertEqual((root / lifecycle_paths._LIVE_LOCATOR).exists(), mode == 'owner')

    def test_stop_order_listener_then_writer(self):
        diagnostic = self.enterContext(redirect_stderr(StringIO()))
        expected_diagnostics = []
        self.addCleanup(self._assert_expected_stderr, diagnostic, expected_diagnostics)

        service = self.service
        service.arm_foreground()
        self.assertIsNotNone(service.start())
        listener = service._listener
        writer = service.writer
        settle = writer.settle_service_stop
        report = writer.stop_report
        events = []
        reports = []

        def checked_settle(attempt):
            self.assertEqual(listener.fileno(), -1, 'writer settled before listener close')
            events.append('settle')
            return settle(attempt)

        def checked_report(attempt):
            self.assertIs(attempt, service._foreground.attempt)
            events.append('report')
            result = report(attempt)
            reports.append(result)
            return result

        with self.assertRaisesRegex(AssertionError, 'writer settled before listener close'):
            checked_settle(None)
        with patch.object(writer, 'settle_service_stop', side_effect=checked_settle), \
                patch.object(writer, 'stop_report', side_effect=checked_report):
            self.assertEqual(service.stop(), 0)
            expected_diagnostics.append(self._stop_line(service))
        self.assertEqual(events, ['settle', 'report', 'report'])
        self.assertIs(reports[0], reports[1])

    def _assert_cutoff(self, result, status):
        self.assertEqual(result.returncode, status, result.stderr)
        ready, _run, origin, *events = result.stdout.splitlines()
        self.assertGreaterEqual(time.monotonic() - float(origin), 3.85)
        self.assertTrue(Path(ready).exists(), 'cutoff path cleaned up ready')
        return events

    def test_settle_miss_with_abandoned_report_exits_75(self):
        result, _ = self._stop_report_child('settle-false')
        self.assertEqual(self._assert_cutoff(result, 75), ['report', 'diagnostic'])

    def test_settle_never_returns_exits_75(self):
        for scenario in ('settle-blocked', 'settle-blocked-signal'):
            with self.subTest(scenario=scenario):
                result, _ = self._stop_report_child(scenario)
                self.assertEqual(self._assert_cutoff(result, 75), [])

    def test_retired_then_blocked_write_ends_with_stop_status(self):
        result, _ = self._stop_report_child('blocked-write')
        self.assertEqual(self._assert_cutoff(result, 0), ['report', 'exit-line-blocked'])

    def test_clean_sigterm_exits_promptly(self):
        result, _ = self._stop_report_child('clean-signal')
        self.assertEqual(result.returncode, 75, result.stderr)
        ready, _run, origin, *events = result.stdout.splitlines()
        self.assertLess(time.monotonic() - float(origin), 3.5)
        self.assertEqual(events, ['report'])
        self.assertFalse(Path(ready).exists(), 'clean SIGTERM left ready published')

    def test_stop_status_distinguishes_owner_started_and_managed_service(self):
        script = """
import os
from pathlib import Path
import signal
import sys
from relay_engine import api_service, store_layout
from relay_engine.tests.test_api_service import admitted_store_fixture, P

root, mode, trigger, descriptor = sys.argv[1:]
admission = admitted_store_fixture(Path(root), P, project_name='service')

def stop_before_writer(service):
    assert service.writer is None
    os.kill(os.getpid(), signal.SIGTERM)
    assert service._foreground._stopped.wait(1)

pre_writer = mode == 'pre-writer'
service = api_service.ApiService(
    root, clock=lambda: 1, admission=admission.receipt,
    notifier_mode='configured' if pre_writer else 'off',
    notifier_setup=stop_before_writer if pre_writer else None,
    retirement_fd=int(descriptor) if descriptor else None,
)
service.arm_foreground(process_owner=True)
ready = service.start()
if pre_writer:
    assert ready is None and service.writer is None
    status = service.stop()
    assert service.runtime_dir is None and service._lock_fd is None
    with store_layout.IncumbentGuard.acquire(Path(root), expected_lock=admission.idle.lock) as guard:
        guard.verify_idle(*admission.receipt)
    print('pre-writer cleanup', flush=True)
    raise SystemExit(status)
assert ready is not None
print(ready, flush=True)
if trigger == 'signal':
    os.kill(os.getpid(), signal.SIGTERM)
    assert service._foreground._stopped.wait(1)
raise SystemExit(service.stop())
"""
        tools = Path(__file__).resolve().parents[2]
        env = dict(os.environ, PYTHONPATH=str(tools), PYTHONDONTWRITEBYTECODE='1')
        # Erratum 11 E1: the parent requires status zero for a clean retirement receipt.
        cases = (('owner', 'signal', 0), ('managed', 'signal', 75),
                 ('owner', 'store', 0), ('managed', 'store', 0),
                 ('pre-writer', 'signal', 0))
        for mode, trigger, status in cases:
            with self.subTest(mode=mode, trigger=trigger):
                root = self.base / f'stop-mode-{mode}-{trigger}'
                read_fd, write_fd = os.pipe()
                with os.fdopen(read_fd, 'rb') as reader:
                    try:
                        pass_fds = (write_fd,) if mode == 'owner' else ()
                        result = subprocess.run([
                            sys.executable, '-c', script, str(root), mode, trigger,
                            str(write_fd) if pass_fds else '',
                        ], pass_fds=pass_fds, env=env, capture_output=True, text=True, timeout=8)
                    finally:
                        os.close(write_fd)
                    frame = reader.read()
                self.assertEqual(result.returncode, status, result.stderr)
                if mode == 'pre-writer':
                    self.assertEqual((result.stdout, result.stderr, frame),
                                     ('pre-writer cleanup\n', '', b''))
                    continue
                self.assertIn(f'stopped, exit {status}, 0 abandoned, stop record none', result.stderr)
                ready, = result.stdout.splitlines()
                self.assertFalse(Path(ready).exists())
                if mode == 'owner':
                    idle, proof = store_layout._decode_idle_receipt(frame)
                    self.assertEqual((idle.project, proof.kind), (P, 'retirement'))
                    with store_layout.IncumbentGuard.acquire(root, expected_lock=idle.lock) as guard:
                        guard.verify_idle(idle, proof)
                else:
                    self.assertEqual(frame, b'')

    def test_stop_passes_exit_status(self):
        def check(result):
            self.assertEqual(result.returncode, 75, result.stderr)
            self.assertIn('stopped, exit 75, 0 abandoned', result.stderr)

        result, _ = self._stop_report_child('clean-signal')
        check(result)
        control, _ = self._stop_report_child('drop-signal-status')
        self.assertEqual(control.returncode, 0, control.stderr)
        with self.assertRaises(AssertionError):
            check(control)

    def test_start_continues_past_read_watchdog(self):
        def check(result):
            self.assertEqual(result.returncode, 0, result.stderr)
            empty, ready, past, _run, stop_origin, *events = result.stdout.splitlines()
            self.assertEqual((empty, past), ('open-stops-empty', 'past-read-deadline'))
            self.assertEqual(events, ['report'])
            self.assertLess(time.monotonic() - float(stop_origin), 4.0)
            self.assertIn('stopped, exit 0, 0 abandoned', result.stderr)
            self.assertFalse(Path(ready).exists(), 'the later real stop left ready published')

        result, _ = self._stop_report_child('start-isolated')
        check(result)
        control, _ = self._stop_report_child('start-armed-control')
        self.assertEqual(control.returncode, 91, control.stderr)
        self.assertIn('open-stops-empty', control.stdout)
        with self.assertRaises(AssertionError):
            check(control)

    def test_stop_before_writer_keeps_landed_cleanup(self):
        service = self.service
        service.arm_foreground()
        arm = store_layout.IncumbentGuard.arm

        def stop_after_arm(guard, idle, owner):
            record = arm(guard, idle, owner)
            self.assertIsNone(service.writer)
            service._foreground.enter_stop()
            return record

        with patch.object(store_layout.IncumbentGuard, 'arm', stop_after_arm):
            self.assertIsNone(service.start())
        self.assertIsNone(service.writer)
        self.assertIsNotNone(service._owned_arm)
        self._assert_no_publication(service, self.root)
        self.assertEqual(service.stop(exit_status=75), 75)
        self.assertIsNone(service._owned_arm)
        self.assertIsNone(service.runtime_dir)
        with store_layout.IncumbentGuard.acquire(self.root, expected_lock=self.admitted.idle.lock) as guard:
            guard.verify_idle(*service._retired_admission)

    def test_losing_enter_stop_never_sees_claim_without_attempt(self):
        script = """
import threading
from relay_engine import api_service as m
entered = threading.Event()
release = threading.Event()
original = m._StopAttempt.__init__
results = []
def parked(self, now):
    if threading.current_thread().name == 'parked-constructor':
        entered.set()
        assert release.wait(2)
    original(self, now)
m._StopAttempt.__init__ = parked
epoch = m._ForegroundEpoch(lambda attempt: True)
first = threading.Thread(target=lambda: results.append(epoch.enter_stop()), name='parked-constructor')
first.start()
try:
    assert entered.wait(2)
    claim_without_attempt = epoch.admission_closed and epoch.attempt is None
    loser = epoch.enter_stop()
    assert loser is not None, 'loser returned None while admission was closed'
    assert not claim_without_attempt, 'admission closed before the attempt was published'
finally:
    release.set()
    first.join(2)
    epoch.finish()
assert results == [loser] and epoch.attempt is loser
"""
        tools = Path(__file__).resolve().parents[2]
        result = subprocess.run([sys.executable, '-c', script],
                                env=dict(os.environ, PYTHONPATH=str(tools), PYTHONDONTWRITEBYTECODE='1'),
                                capture_output=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr.decode())

    def check_watchdog_child(self, script, *, case=None, expected=0, hard_stop=False,
                             timeout=WATCHDOG_CHILD_TIMEOUT_S, expected_stdout=None):
        tools = Path(__file__).resolve().parents[2]
        env = dict(os.environ, PYTHONPATH=str(tools), PYTHONDONTWRITEBYTECODE='1')
        prelude = """
import os, signal, threading, time
from relay_engine import api_service as m
def service():
    return m.ApiService('/unused', clock=lambda: 1)
def wakeup_fd():
    current = signal.set_wakeup_fd(-1)
    signal.set_wakeup_fd(current, warn_on_full_buffer=False)
    return current
def fd_open(fd):
    try:
        os.fstat(fd)
    except OSError:
        return False
    return True
"""
        args = [] if case is None else [case]
        result = subprocess.run([sys.executable, '-c', prelude + script, *args],
                                capture_output=True, env=env, timeout=timeout)
        self.assertEqual(result.returncode, expected, result.stderr.decode())
        if expected_stdout is not None:
            self.assertEqual(result.stdout.decode(), expected_stdout)
        if hard_stop:
            sent = float(result.stdout.decode().strip())
            self.assertGreaterEqual(time.monotonic() - sent, 3.8)
            self.assertLess(time.monotonic() - sent, 5)

    def test_serve_arms_the_process_owner(self):
        import ast

        source = Path(__file__).resolve().parents[1] / 'adt_cli.py'
        tree = ast.parse(source.read_text())
        calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)
                 and isinstance(node.func, ast.Attribute) and node.func.attr == 'arm_foreground']
        self.assertEqual(len(calls), 1)
        self.assertTrue(any(keyword.arg == 'process_owner' and isinstance(keyword.value, ast.Constant)
                            and keyword.value.value is True for keyword in calls[0].keywords))

    def test_foreground_arm_registry(self):
        script = """
import sys
case = sys.argv[1]
reader_parked, reader_release, reader_drained = (threading.Event() for _ in range(3))
original_read = os.read
reader_calls = 0
def park_reader(fd, size):
    global reader_calls
    if threading.current_thread().name == 'adt-signal-reader':
        reader_calls += 1
        if reader_calls == 1:
            reader_parked.set()
            assert reader_release.wait(3)
        else:
            reader_drained.set()
    return original_read(fd, size)
if case == 'owner_after_finish':
    os.read = park_reader
a, b = service(), service()
old = signal.getsignal(signal.SIGTERM)
a.arm_foreground(process_owner=case != 'other_then_owner' and case != 'nested_non_owners')
if case == 'nested_non_owners':
    b.arm_foreground()
    assert signal.getsignal(signal.SIGTERM) == b._signal
    b.stop()
    assert signal.getsignal(signal.SIGTERM) == a._signal
    a.stop()
    assert signal.getsignal(signal.SIGTERM) == old
elif case == 'owner_after_finish':
    assert reader_parked.wait(1)
    inherited_fd = wakeup_fd()
    a.stop()
    b.arm_foreground(process_owner=True)
    assert b._foreground.signal_ingress == 'handler'
    assert b._foreground.signal_ingress_reason == 'reader_bound'
    assert wakeup_fd() == inherited_fd
    os.write(inherited_fd, bytes([signal.SIGTERM]))
    reader_release.set()
    assert reader_drained.wait(1) and not b._foreground._stopped.is_set()
    assert b._foreground.attempt is None
    b.stop()
else:
    handler, prior = signal.getsignal(signal.SIGTERM), wakeup_fd()
    try:
        b.arm_foreground(process_owner=case == 'other_then_owner')
    except RuntimeError as error:
        assert str(error) == 'foreground arm conflict: live_epoch'
    else:
        raise AssertionError('live arm was not refused')
    assert wakeup_fd() == prior and signal.getsignal(signal.SIGTERM) == handler
    assert b._foreground is None
    if case == 'mixed_signal':
        def deliver():
            sent = time.monotonic()
            signal.pthread_kill(a._foreground._observer.ident, signal.SIGTERM)
            print(sent, flush=True)
        threading.Thread(target=deliver, daemon=True).start()
        threading.Event().wait()
    a.stop()
    assert signal.getsignal(signal.SIGTERM) == old
"""
        for case in ('owner_then_other', 'other_then_owner', 'nested_non_owners', 'owner_after_finish',
                     'mixed_signal'):
            with self.subTest(case=case):
                mixed = case == 'mixed_signal'
                self.check_watchdog_child(script, case=case, expected=75 if mixed else 0, hard_stop=mixed)

    def test_process_owner_reader(self):
        script = f"CHILD_START_S = {CHILD_START_S}\n" """
import sys
class RecordingFileIO(m.io.FileIO):
    writes_after_close = 0
    def write(self, data):
        if self.closed:
            self.writes_after_close += 1
        return super().write(data)
m.io.FileIO = RecordingFileIO
case = sys.argv[1]
svc = service()
parked, release, read_again, reader_entered = (threading.Event() for _ in range(4))
read = os.read
reading = []
child_closes = []
if case == 'fork_hook_failure':
    import tempfile
    child_stderr = tempfile.TemporaryFile()
    close = os.close
    def fail_detach(*args, **kwargs):
        raise OSError('fixture failed signal wakeup detach')
    def child_close(fd):
        child_closes.append(fd)
        close(fd)
    def prepare_failed_child():
        os.dup2(child_stderr.fileno(), 2)
        signal.set_wakeup_fd = fail_detach
        os.close = child_close
    # after_in_child hooks run in registration order; inject the failure
    # in the child only, just before the real service hook.
    os.register_at_fork(after_in_child=prepare_failed_child)
def park_first_reader(fd, size):
    if threading.current_thread().name == 'adt-signal-reader':
        reading.append(fd)
        reader_entered.set()
        if len(reading) == 1 and case in ('finished_no_op', 'fds_open_after_finish'):
            parked.set()
            assert release.wait(3)
        if len(reading) > 1:
            read_again.set()
    return read(fd, size)
os.read = park_first_reader
if case == 'foreign':
    foreign_read, foreign_write = os.pipe()
    os.set_blocking(foreign_write, False)
    signal.set_wakeup_fd(foreign_write)
svc.arm_foreground(process_owner=case != 'late_non_owner')
epoch = svc._foreground
sigfd = wakeup_fd()
if case == 'foreign':
    assert epoch.signal_ingress == 'handler' and epoch.signal_ingress_reason == 'foreign_wakeup_fd'
    assert sigfd == foreign_write
    sent = time.monotonic()
    signal.pthread_kill(threading.main_thread().ident, signal.SIGTERM)
    print(sent, flush=True)
    threading.Event().wait()
if case != 'late_non_owner':
    assert epoch.signal_ingress == 'wakeup' and reader_entered.wait(1)
if case == 'classify':
    os.write(sigfd, bytes([signal.SIGUSR1]))
    assert read_again.wait(1) and epoch.attempt is None
    gate_read, gate_write = os.pipe()
    gate = m._NotifierGate(gate_write)
    assert epoch.install_notifier_gate(gate)
    signal.pthread_kill(epoch._observer.ident, signal.SIGTERM)
    assert epoch._stopped.wait(1) and epoch.attempt is not None
    ready, _, _ = m.select.select([gate_read], [], [], 1)
    assert ready and os.read(gate_read, 1) == b''
    os.close(gate_read)
    svc.stop()
elif case in ('fds_open_after_finish', 'finished_no_op'):
    assert parked.wait(1)
    assert epoch._wake_pipe.fileno() == epoch._write_fd
    fds = [reading[0], sigfd]
    inodes = [os.fstat(fd).st_ino for fd in fds]
    calls = []
    publish = epoch.publish_stop
    def record(now):
        if threading.current_thread().name == 'adt-signal-reader':
            calls.append(now)
        return publish(now)
    epoch.publish_stop = record
    os.write(sigfd, bytes([signal.SIGTERM]))
    svc.stop()
    assert [os.fstat(fd).st_ino for fd in fds] == inodes
    release.set()
    assert read_again.wait(1) and not calls
elif case in ('in_flight_after_check', 'late_non_owner'):
    owner = case == 'in_flight_after_check'
    ingress_fds = [reading[0], sigfd] if owner else []
    inodes = [os.fstat(fd).st_ino for fd in ingress_fds]
    publish = epoch.publish_stop
    errors = []
    threading.excepthook = errors.append
    def blocked_publish(now):
        if threading.current_thread() is not threading.main_thread():
            parked.set()
            assert release.wait(3)
        return publish(now)
    epoch.publish_stop = blocked_publish
    if owner:
        os.write(sigfd, bytes([signal.SIGTERM]))
    else:
        worker = threading.Thread(target=epoch._observed_signal, args=(time.monotonic(),))
        worker.start()
    try:
        assert parked.wait(CHILD_START_S)
        assert svc.stop() == 0
    finally:
        release.set()
    if owner:
        assert read_again.wait(CHILD_START_S) and not errors, errors
        assert any(t.name == 'adt-signal-reader' and t.is_alive() for t in threading.enumerate())
    else:
        worker.join(CHILD_START_S)
        assert not worker.is_alive()
    if errors:
        raise errors[0].exc_value
    assert epoch._wake_pipe.writes_after_close == 0, 'late wake wrote after close'
    assert epoch._wake_pipe.closed and 'pipe' not in epoch._acquired, 'finished wake pair not closed'
    assert inodes == [os.fstat(fd).st_ino for fd in ingress_fds]
else:
    if case == 'fork_foreign':
        foreign_read, foreign_write = os.pipe()
        os.set_blocking(foreign_write, False)
        signal.set_wakeup_fd(foreign_write)
    if case == 'fork_after_clean_finish':
        svc.stop()
        def sentinel(*args):
            pass
        signal.signal(signal.SIGTERM, sentinel)
    if case == 'fork_lock':
        locked = threading.Event()
        released_at = []
        def hold():
            with m._foreground_registry.lock:
                locked.set()
                time.sleep(0.5)
                released_at.append(time.monotonic())
        threading.Thread(target=hold, daemon=True).start()
        assert locked.wait(1)
    child = os.fork()
    if child == 0:
        signal.alarm(2)
        try:
            if case == 'fork_signal':
                os.kill(os.getpid(), signal.SIGTERM)
            elif case == 'fork_foreign':
                assert wakeup_fd() == foreign_write
                assert os.fstat(sigfd) and os.fstat(reading[0])
            elif case == 'fork_after_clean_finish':
                assert signal.getsignal(signal.SIGTERM) is sentinel
                assert wakeup_fd() == -1 and m._foreground_registry.owner is None
            elif case == 'fork_lock':
                assert m._foreground_registry.owner is None
                service().arm_foreground()
            elif case == 'fork_hook_failure':
                assert not child_closes and fd_open(sigfd) and fd_open(reading[0])
                assert getattr(m, '_fork_isolation_failed', False), 'failed detach not recorded'
            else:
                assert wakeup_fd() == -1
        except BaseException:
            import traceback
            traceback.print_exc()
            os._exit(1)
        os._exit(0)
    if case == 'fork_lock':
        assert released_at and time.monotonic() >= released_at[0], 'fork did not wait for the registry lock'
    status = os.waitpid(child, 0)[1]
    if case == 'fork_hook_failure':
        child_stderr.seek(0)
        output = child_stderr.read()
        child_stderr.close()
        assert not output, output
    assert status == 0
    if case == 'fork_signal':
        assert not epoch._stopped.wait(1) and epoch.attempt is None
    if not epoch.finished:
        svc.stop()
"""
        for case in ('classify', 'foreign', 'fds_open_after_finish', 'finished_no_op', 'in_flight_after_check', 'late_non_owner',
                     'fork_signal', 'fork_probe', 'fork_foreign', 'fork_after_clean_finish', 'fork_lock',
                     'fork_hook_failure'):
            with self.subTest(case=case):
                foreign = case == 'foreign'
                self.check_watchdog_child(script, case=case, expected=75 if foreign else 0, hard_stop=foreign)

    def test_epoch_wake_lifetime(self):
        script = """
import sys
case = sys.argv[1]
trace = []
errors = []
threading.excepthook = errors.append
close = os.close
join = threading.Thread.join
class RecordingFileIO(m.io.FileIO):
    def close(self):
        if not self.closed:
            trace.append(('wrapper_close', self.fileno()))
            if case == 'reentrant_close':
                epoch._wake()
        super().close()
    def write(self, data):
        trace.append(('write', self.closed))
        return super().write(data)
m.io.FileIO = RecordingFileIO
def record_close(fd):
    trace.append(('raw_close', fd))
    close(fd)
def record_join(thread, *args, **kwargs):
    join(thread, *args, **kwargs)
    trace.append(('join', thread.name, thread.is_alive()))
os.close = record_close
threading.Thread.join = record_join
if case == 'finish_reader_bound':
    first = service()
    first.arm_foreground(process_owner=True)
    assert first._foreground.signal_ingress == 'wakeup'
    first.stop()
svc = service()
svc.arm_foreground(process_owner=case in ('finish_owner', 'finish_reader_bound', 'fork_wake_lock'))
epoch = svc._foreground
if case == 'finish_reader_bound':
    assert epoch.signal_ingress_reason == 'reader_bound'
if case in ('finish_owner', 'fork_wake_lock'):
    assert epoch.signal_ingress == 'wakeup'
if case == 'fork_wake_lock':
    # The placeholder lets the held product reach the real inherited handler
    # and fail on the unwanted write even before there is a production lock.
    lock = getattr(epoch, '_pipe_lock', threading.RLock())
    parked = threading.Event()
    release = threading.Event()
    def hold_lock():
        with lock:
            parked.set()
            assert release.wait(7)
    helper = threading.Thread(target=hold_lock, daemon=True)
    helper.start()
    read_counter, write_counter = os.pipe()
    child = None
    reaped = False
    try:
        assert parked.wait(1)
        child = os.fork()
        if child == 0:
            before = len(trace)
            os.kill(os.getpid(), signal.SIGTERM)
            writes = sum(row[0] == 'write' for row in trace[before:])
            os.write(write_counter, str(writes).encode())
            os._exit(0)
        close(write_counter)
        limit = time.monotonic() + 5
        while time.monotonic() < limit:
            pid, status = os.waitpid(child, os.WNOHANG)
            if pid == child:
                reaped = True
                break
            time.sleep(0.01)
        assert reaped, 'fork child blocked on inherited wake lock'
        assert os.waitstatus_to_exitcode(status) == 0, status
        counter = os.read(read_counter, 8)
        assert counter == b'0', ('fork child wrote wake byte', counter)
        assert epoch._acquired['pipe'] == (epoch._wake_pipe, epoch.read_fd)
        assert not epoch._wake_pipe.closed
    finally:
        if child and not reaped:
            os.kill(child, signal.SIGKILL)
            os.waitpid(child, 0)
        release.set()
        helper.join(2)
        close(read_counter)
    assert not errors
    assert svc.stop() == 0
else:
    trace.clear()
    assert svc.stop() == 0
    assert epoch._wake_pipe.closed and 'pipe' not in epoch._acquired, 'finished wake pair not closed'
    assert trace.count(('wrapper_close', epoch._write_fd)) == 1, trace
    assert trace.count(('raw_close', epoch.read_fd)) == 1, trace
    assert ('raw_close', epoch._write_fd) not in trace and ('wrapper_close', epoch.read_fd) not in trace
    joined = trace.index(('join', 'adt-stop-observer', False))
    closed = trace.index(('wrapper_close', epoch._write_fd))
    assert joined < closed < trace.index(('raw_close', epoch.read_fd)), trace
    assert all(row[0] != 'write' for row in trace[closed + 1:]), ('wake after close started', trace)
    assert not errors
    if case == 'reentrant_close':
        print('reentrant close finished')
"""
        for case in ('finish_owner', 'finish_reader_bound', 'finish_non_owner', 'reentrant_close',
                     'fork_wake_lock'):
            with self.subTest(case=case):
                isolated = case in ('reentrant_close', 'fork_wake_lock')
                self.check_watchdog_child(
                    script, case=case, timeout=10 if isolated else 12,
                    expected_stdout='reentrant close finished\n' if case == 'reentrant_close' else None,
                )

    def test_foreground_arm_unwind(self):
        script = """
import sys
from unittest.mock import Mock, patch
case, _, mode = sys.argv[1].partition(':')
svc = service()
signal_pair = (signal.SIGTERM, signal.SIGINT)
handlers = [signal.getsignal(sig) for sig in signal_pair]
trace = []
trace_lock = threading.Lock()
started = {}
pipes = []
fences = []
def record_fence(attempt):
    fences.append(attempt)
    return True
svc._fence_writer = record_fence
pipe = os.pipe
set_blocking = os.set_blocking
close = os.close
join = threading.Thread.join
start = threading.Thread.start
start_worker = m._ForegroundEpoch._start_worker
sig = signal.signal
install = m.ApiService._install_signals
wakeup = signal.set_wakeup_fd
at_fork = os.register_at_fork
def capture_pipe():
    if case == 'reader_pipe' and pipes:
        raise OSError('reader pipe')
    fds = pipe()
    pipes.append(fds)
    return fds
def blocking(fd, block):
    if case == 'after_pipe' or (case == 'reader_blocking' and len(pipes) == 2):
        raise OSError('blocking setup')
    set_blocking(fd, block)
    if case == 'after_blocking':
        raise OSError('post-blocking setup')
def track_close(fd):
    with trace_lock:
        trace.append(('close', fd))
    return close(fd)
class RecordingFileIO(m.io.FileIO):
    def close(self):
        with trace_lock:
            trace.append(('close', self.fileno()))
        super().close()
def track_join(thread, *args, **kwargs):
    join(thread, *args, **kwargs)
    with trace_lock:
        trace.append(('join', thread, thread.is_alive()))
def worker(epoch, role, thread):
    if case == role + '_pre':
        raise RuntimeError('pre-start')
    start_worker(epoch, role, thread)
    started[role] = thread
    if case == role + '_post':
        raise RuntimeError('post-start')
def install_fault(self):
    if case == 'before_handlers':
        raise RuntimeError('before handlers')
    return install(self)
def second_handler_fault(signum, handler):
    if case == 'mid_handlers' and signum == signal.SIGINT and handler == svc._signal:
        raise RuntimeError('mid handlers')
    return sig(signum, handler)
def reader_start(thread):
    if thread.name == 'adt-signal-reader' and case in ('reader_start', 'unwind_incomplete'):
        raise RuntimeError('reader start')
    return start(thread)
def installed_wakeup(fd, **kwargs):
    if case == 'reader_wakeup' and fd >= 0 and len(pipes) == 2:
        raise OSError('fd install')
    if case == 'unwind_incomplete' and fd == -1:
        raise OSError('ownership probe')
    return wakeup(fd, **kwargs)
def fork_hook(**kwargs):
    if case == 'reader_fork':
        raise OSError('fork hook')
    return at_fork(**kwargs)
def assert_registry_clear():
    r = m._foreground_registry
    assert r.owner is None and not r.others

if case == 'reservation':
    other = service()
    other.arm_foreground()
try:
    with (patch.object(os, 'pipe', capture_pipe),
          patch.object(os, 'set_blocking', blocking),
          patch.object(os, 'close', track_close),
          patch.object(m.io, 'FileIO', RecordingFileIO),
          patch.object(os, 'register_at_fork', fork_hook),
          patch.object(threading.Thread, 'join', track_join),
          patch.object(threading.Thread, 'start', reader_start),
          patch.object(signal, 'signal', second_handler_fault),
          patch.object(signal, 'set_wakeup_fd', installed_wakeup),
          patch.object(m._ForegroundEpoch, '_start_worker', worker),
          patch.object(m.ApiService, '_install_signals', install_fault)):
        svc.arm_foreground(process_owner=True)
except (RuntimeError, OSError):
    assert case not in ('reader_pipe', 'reader_blocking', 'reader_wakeup', 'reader_fork',
                        'reader_start', 'unwind_incomplete')
    if case == 'reservation':
        other.stop()
    assert_registry_clear()
    assert svc._foreground is None and not fences
    assert [signal.getsignal(sig) for sig in signal_pair] == handlers
    for pair in pipes:
        assert not any(fd_open(fd) for fd in pair)
    assert not any(t.name in ('adt-store-fence', 'adt-stop-observer') for t in threading.enumerate())
    joiners = [entry[1] for entry in trace if entry[0] == 'join']
    assert set(joiners) == set(started.values())
    if pipes:
        indices = [i for i, event in enumerate(trace) if event[0] == 'close']
        write_fd = pipes[0][1]
        assert sum(trace[i][1] == write_fd for i in indices) == 1, trace
        assert len(indices) == 2 and set(trace[i][1] for i in indices) == set(pipes[0])
        assert all(i < indices[0] and not entry[2] for i, entry in enumerate(trace) if entry[0] == 'join')
else:
    reasons = dict(reader_pipe='pipe_failed', reader_blocking='pipe_failed', reader_wakeup='wakeup_failed',
                   reader_fork='fork_hook_failed', reader_start='reader_failed',
                   unwind_incomplete='unwind_incomplete')
    epoch = svc._foreground
    assert m._foreground_registry.owner is epoch
    assert all(signal.getsignal(sig) == svc._signal for sig in signal_pair)
    assert epoch.signal_ingress == 'handler' and epoch.signal_ingress_reason == reasons[case]
    assert not any(t.name == 'adt-signal-reader' for t in threading.enumerate())
    if case == 'unwind_incomplete':
        assert all(fd_open(fd) for fd in pipes[1])
        assert wakeup_fd() == pipes[1][1]
    else:
        assert wakeup_fd() == -1
        if len(pipes) == 2:
            assert not any(fd_open(fd) for fd in pipes[1])
    # Independently exercise bounded hard stop and ordinary stop cleanup.
    sent = time.monotonic()
    signal.pthread_kill(threading.main_thread().ident, signal.SIGTERM)
    assert epoch.attempt is not None
    if mode == 'hard':
        print(sent, flush=True)
        threading.Event().wait()
    svc.stop()
    assert_registry_clear()
    assert [signal.getsignal(sig) for sig in signal_pair] == handlers
    assert wakeup_fd() == (pipes[1][1] if case == 'unwind_incomplete' else -1)
"""
        cases = ('reservation', 'after_pipe', 'after_blocking', 'observer_pre', 'observer_post', 'fencer_pre',
                 'fencer_post', 'before_handlers', 'mid_handlers', 'reader_pipe', 'reader_blocking',
                 'reader_wakeup', 'reader_fork', 'reader_start', 'unwind_incomplete')
        for case in cases:
            with self.subTest(case=case):
                self.check_watchdog_child(script, case=case)
                if case.startswith('reader_') or case == 'unwind_incomplete':
                    self.check_watchdog_child(script, case=case + ':hard', expected=75, hard_stop=True)

    def test_foreground_stale_handler_and_cli_cleanup(self):
        self.check_watchdog_child(f"CHILD_START_S = {CHILD_START_S}\n" """
import tempfile
from relay_engine import adt_cli
from unittest.mock import Mock, patch
old = signal.getsignal(signal.SIGTERM)
svc = service()
svc.arm_foreground()
stop = threading.Thread(target=svc.stop)
stop.start()
stop.join(CHILD_START_S)
assert not stop.is_alive() and svc._foreground is None and svc._signals_orphaned
assert signal.getsignal(signal.SIGTERM) == svc._signal
def refuse_stale():
    target = service()
    try:
        target.arm_foreground(process_owner=True)
    except RuntimeError as error:
        assert str(error) == 'foreground arm conflict: stale_handler'
    else:
        raise AssertionError('stale handler was accepted')
    assert signal.getsignal(signal.SIGTERM) == svc._signal and wakeup_fd() == -1
refuse_stale()
svc._restore_signals()
assert not svc._signals_orphaned and signal.getsignal(signal.SIGTERM) == old

blocker = service()
blocker.arm_foreground()
idle, retired = os.pipe()
with (tempfile.TemporaryDirectory() as scratch,
      patch.object(adt_cli, '_private_store_channels', return_value=(idle, retired))):
    scratch = os.path.realpath(scratch)
    errors = []
    with patch.object(adt_cli.strings, 'report_diagnostic', side_effect=errors.append):
        rc = adt_cli.main(['engine', 'serve', '--store-root', os.path.join(scratch, 'unused'),
                           '--seal-root', os.path.join(scratch, 'seal')])
    assert rc == 1 and len(errors) == 1
    assert str(errors[0]) == 'foreground arm conflict: live_epoch'
assert not fd_open(idle) and not fd_open(retired)
blocker.stop()
target = service()
target.arm_foreground(process_owner=True)
target.stop()
""")

    def test_saturated_signal_pipe_still_stops(self):
        self.check_hard_stop_with_parked_owner('accept', deliver='thread:saturated')

    def check_hard_stop_with_parked_owner(self, phase, *, deliver='terminate'):
        root = self.base / ('guard-' + phase + ('' if deliver == 'terminate' else '-' + deliver[7:]))
        admission = admitted_store_fixture(root, P, project_name='service')
        tools = Path(__file__).resolve().parents[2]
        # Keep the original process alive with the same actual flock, then park
        # ordinary cleanup. The observer must own the native exit independently.
        script = f"""
import os, threading
from pathlib import Path
from relay_engine.api_service import ApiService
from relay_engine import store_layout

marker = Path({str(self.base)!r}) / {phase!r}

def park(*_args):
    marker.write_text("parked")
    threading.Event().wait()

service = ApiService({str(root)!r}, clock=lambda: 1, stop_report=park,
                     idle_fd=int(os.environ.pop('ADT_PRIVATE_IDLE_FD')))
service.arm_foreground(process_owner=True)
service.start()
if {phase!r} == 'record-sync':
    original_replace = store_layout.IncumbentGuard._replace
    original_fsync = os.fsync

    def park_first_idle_record_sync(guard, expected, record):
        if record.phase == 'idle':
            def parked_sync(fd):
                assert os.fstat(fd).st_size > 0
                park()
            os.fsync = parked_sync
        try:
            return original_replace(guard, expected, record)
        finally:
            os.fsync = original_fsync

    store_layout.IncumbentGuard._replace = park_first_idle_record_sync
if {phase!r} == 'accept':
    class ParkedAccept:
        listener = service._listener

        def accept(self):
            endpoint = self.listener.accept()
            park()
            return endpoint

    service._listener = ParkedAccept()
print(service.socket_path, flush=True)
service.serve_forever()
if {phase!r} == 'cleanup':
    service._stop_owned = park
elif {phase!r} != 'record-sync':
    def refuse(_attempt):
        raise OSError('fixture outstanding')
    service._stop_owned = refuse
service.stop()
"""
        if deliver != 'terminate':
            assert phase == 'accept' and deliver.startswith('thread:')
            target = deliver[7:]
            if target == 'saturated':
                setup = r"""
import signal
reader_parked = threading.Event()
reader_release = threading.Event()
signal_write_fd = None
real_set_fd = signal.set_wakeup_fd
real_read = os.read
def capture_fd(fd, **kwargs):
    global signal_write_fd
    if fd >= 0:
        signal_write_fd = fd
    return real_set_fd(fd, **kwargs)
def parked_read(fd, size):
    if threading.current_thread().name == 'adt-signal-reader':
        reader_parked.set()
        assert reader_release.wait(3)
    return real_read(fd, size)
signal.set_wakeup_fd = capture_fd
os.read = parked_read
"""
                script = script.replace('service.arm_foreground', setup + 'service.arm_foreground', 1)
            helper = f"""
import signal
import time
def deliver_signal():
    while not marker.exists():
        time.sleep(0.005)
    threads = {{item.name: item for item in threading.enumerate()}}
    if {target!r} == 'saturated':
        assert reader_parked.wait(2)
        chunk = bytes([signal.SIGTERM]) * 4096
        while True:
            try:
                os.write(signal_write_fd, chunk)
            except BlockingIOError:
                break
        while True:
            try:
                os.write(signal_write_fd, chunk[:1])
            except BlockingIOError:
                break
        signal.pthread_kill(threads['adt-stop-observer'].ident, signal.SIGTERM)
        try:
            os.write(signal_write_fd, chunk[:1])
        except BlockingIOError:
            pass
        else:
            raise AssertionError('signal pipe did not remain full')
        sent = time.monotonic()
        reader_release.set()
    else:
        thread = threading.main_thread() if {target!r} == 'main' else threads[{target!r}]
        sent = time.monotonic()
        signal.pthread_kill(thread.ident, signal.SIGTERM)
    print('sent', sent, flush=True)
threading.Thread(target=deliver_signal, daemon=True).start()
"""
            accept_setup = '    service._listener = ParkedAccept()\n'
            script = script.replace(accept_setup, accept_setup + helper, 1)
        environment = dict(os.environ, PYTHONPATH=str(tools), PYTHONDONTWRITEBYTECODE='1')
        lock = root / 'api-service.lock'
        with (private_idle(admission, environment) as (idle_fd, child_env),
              subprocess.Popen([sys.executable, '-c', script], env=child_env,
                               pass_fds=(idle_fd,), stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child,
              socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as peer):
            try:
                self._wait_for_child_start(child)
                endpoint = child.stdout.readline().decode().strip()
                self.assertTrue(endpoint, child.stderr.read() if not endpoint else None)
                if phase == 'accept':
                    peer.connect(endpoint)
                    deadline = time.monotonic() + 2
                    while not (self.base / phase).exists():
                        self.assertLess(time.monotonic(), deadline)
                        time.sleep(0.01)
                with lock.open('rb') as observer:
                    original_inode = os.fstat(observer.fileno()).st_ino
                    if deliver == 'terminate':
                        started = time.monotonic()
                        child.terminate()
                    else:
                        self.assertTrue(select.select([child.stdout], [], [], CHILD_START_S)[0],
                                        'missing sent marker')
                        sent = child.stdout.readline().decode().split()
                        self.assertEqual(sent[:1], ['sent'])
                        started = float(sent[1])
                    deadline = started + 2
                    while not (self.base / phase).exists():
                        self.assertLess(time.monotonic(), deadline)
                        time.sleep(0.01)
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(observer, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    _, error = child.communicate(timeout=5)
                    elapsed = time.monotonic() - started
                    self.assertEqual(child.returncode, 75, error)
                    self.assertGreaterEqual(elapsed, 3.8)
                    self.assertLess(elapsed, 5)
                    self.assertEqual(original_inode, lock.stat().st_ino)
                    fcntl.flock(observer, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    if phase == 'accept':
                        peer.settimeout(1)
                        self.assertEqual(peer.recv(1), b'')
                    if phase == 'record-sync':
                        record = json.loads((root / store_layout._INCUMBENT).read_bytes())
                        self.assertEqual(record['phase'], 'armed')
                    print(json.dumps({'parked': phase, 'hard_stop_seconds': round(elapsed, 3),
                                      'status': child.returncode, 'same_inode_kernel_return': True}))
            finally:
                if child.poll() is None:
                    child.kill()
                    child.communicate(timeout=3)

    def _wait_for_child_start(self, child):
        self.assertTrue(select.select([child.stdout], [], [], CHILD_START_S)[0],
                        'missing child startup marker')

    def test_child_start_wait_accepts_delayed_endpoint(self):
        script = "import time; time.sleep(4); print('endpoint', flush=True)"
        with subprocess.Popen([sys.executable, '-c', script], stdout=subprocess.PIPE) as child:
            try:
                self._wait_for_child_start(child)
                self.assertEqual(child.stdout.readline(), b'endpoint\n')
            finally:
                if child.poll() is None:
                    child.kill()
                child.wait(timeout=5)

    def test_child_start_wait_rejects_silent_child(self):
        # The child stays alive past the startup budget but emits no endpoint.
        with subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(40)'],
                              stdout=subprocess.PIPE) as child:
            try:
                started = time.monotonic()
                with self.assertRaisesRegex(AssertionError, 'missing child startup marker'):
                    self._wait_for_child_start(child)
                elapsed = time.monotonic() - started
                self.assertGreaterEqual(elapsed, CHILD_START_S - 0.1)
                self.assertLess(elapsed, CHILD_START_S + 5)
                self.assertIsNone(child.poll())
            finally:
                if child.poll() is None:
                    child.kill()
                child.wait(timeout=5)

    def _stop_diagnostic_child(self, case, *, full_pipe=False, timed_write=False):
        tools = Path(__file__).resolve().parents[2]
        script = r'''
import os
from pathlib import Path
import runpy
import sys
import time
import threading
from relay_engine import api_service as m

case = sys.argv[1]
report = runpy.run_path(str(Path(m.__file__).resolve().parents[1] / 'adt'))['_report_incomplete_stop']
svc = m.ApiService('/unused', clock=lambda: 1, stop_report=report)
svc.arm_foreground()
epoch = svc._foreground
hard_seal = epoch.seal_at_hard_cutoff

def record_hard_seal(attempt):
    os.write(1, f'hard {time.monotonic() - attempt.origin:.6f}\n'.encode())
    hard_seal(attempt)

epoch.seal_at_hard_cutoff = record_hard_seal

class Custody:
    def begin_stop(self, attempt):
        pass
    def retire(self, deadline):
        return False

class Gate:
    def retire(self):
        pass
    def wait_released(self, deadline):
        return False

class Writer:
    def fence_for_stop(self, attempt):
        return True
    def cancel_startup_join_wait(self):
        pass
    def settle_service_stop(self, attempt):
        return False

if case == 'custody':
    svc._notifier_custodian = Custody()
elif case == 'gate':
    epoch.notifier_gate = Gate()
elif case == 'fence':
    epoch.join_fencer = lambda attempt: False
elif case == 'writer':
    svc.writer = Writer()
elif case == 'lost':
    epoch.try_seal_clean = lambda receipt: False
elif case == 'control':
    svc._stop_owned = lambda attempt: threading.Event().wait()
elif case == 'late':
    def late(attempt):
        threading.Event().wait(max(0, attempt.diagnostic + 0.04 - time.monotonic()))
        os.write(1, b'late cause\n')
        raise OSError('too late for the diagnostic gate')
    svc._stop_owned = late
elif case == 'bounded':
    def long_message(attempt):
        raise OSError('first\r\nsecond' + 'x' * 1000)
    svc._stop_owned = long_message

mode = sys.argv[2]
if mode in ('pipe', 'timed'):
    class WitnessedStderr:
        def write(self, data):
            payload = data.encode()
            if mode == 'timed':
                offset = time.monotonic() - epoch.attempt.origin
                os.write(1, f'emitting {offset!r}\n'.encode())
            else:
                os.write(1, b'emitting\n')
            os.write(2, payload)
            return len(data)
        def flush(self):
            pass
    sys.stderr = WitnessedStderr()

raise SystemExit(svc.stop())
'''
        env = dict(os.environ, PYTHONPATH=str(tools), PYTHONDONTWRITEBYTECODE='1')
        mode = 'pipe' if full_pipe else 'timed' if timed_write else 'capture'
        args = [sys.executable, '-c', script, case, mode]
        if full_pipe:
            read_fd, write_fd = os.pipe()
            try:
                os.set_blocking(write_fd, False)
                for chunk in (b'x' * 4096, b'x'):
                    try:
                        while True:
                            os.write(write_fd, chunk)
                    except BlockingIOError:
                        pass
                os.set_blocking(write_fd, True)
                result = subprocess.run(args, env=env, stdout=subprocess.PIPE,
                                        stderr=write_fd, text=True, timeout=8)
            finally:
                os.close(write_fd)
                os.close(read_fd)
        else:
            result = subprocess.run(args, env=env, capture_output=True, text=True, timeout=8)
        self.assertEqual(result.returncode, 75, result.stderr)
        milestones = result.stdout.splitlines()
        self.assertEqual(len([line for line in milestones if line.startswith('hard ')]), 1, milestones)
        elapsed = float(milestones[-1].removeprefix('hard '))
        self.assertGreaterEqual(elapsed, 4, result.stderr)
        self.assertLess(elapsed, 5, result.stderr)
        return result, elapsed, milestones[:-1]

    def test_hard_cutoff_stop_names_its_cause(self):
        control, control_elapsed, control_milestones = self._stop_diagnostic_child('control')
        self.assertEqual((control.stderr, control_milestones), ('', []))
        for case, kind, outstanding in (
            ('lost', 'clean-seal-lost', None),
            ('custody', 'OSError', 'notifier custody unresolved'),
            ('gate', 'OSError', 'notifier writer retirement incomplete'),
            ('fence', 'OSError', 'store fence incomplete'),
            ('writer', 'OSError', 'store retirement incomplete'),
        ):
            with self.subTest(case=case):
                run, elapsed, milestones = self._stop_diagnostic_child(case, timed_write=True)
                self.assertEqual(run.returncode, control.returncode, run.stderr)
                self.assertAlmostEqual(elapsed, control_elapsed, delta=0.25, msg=run.stderr)
                self.assertEqual(len(milestones), 1, (milestones, run.stderr))
                label, write_offset = milestones[0].split()
                self.assertEqual(label, 'emitting', milestones)
                self.assertGreaterEqual(float(write_offset), 0, run.stderr)
                self.assertLess(float(write_offset), 3.5, f'stderr write began after diagnostic cutoff: {run.stderr!r}')
                self.assertTrue(run.stderr.endswith('\n'), f'incomplete diagnostic line: {run.stderr!r}')
                lines = run.stderr.splitlines()
                self.assertEqual(len(lines), 1, run.stderr)
                self.assertIn(f' cause={kind} ', lines[0])
                if outstanding is not None:
                    self.assertIn(f' outstanding={outstanding}', lines[0])
                offset = float(lines[0].split(' offset=', 1)[1].split(' ', 1)[0])
                self.assertGreaterEqual(offset, 0)
                self.assertLess(offset, 3.5)

    def test_stop_line_not_attempted_after_diagnostic_cutoff(self):
        run, _, milestones = self._stop_diagnostic_child('late')
        self.assertEqual(milestones, ['late cause'])
        self.assertEqual(run.stderr, '')

    def test_stop_line_cannot_move_the_cutoff(self):
        _, _, milestones = self._stop_diagnostic_child('custody', full_pipe=True)
        self.assertEqual(milestones, ['emitting'])

    def test_stop_line_is_bounded(self):
        run, _, _ = self._stop_diagnostic_child('bounded')
        lines = run.stderr.splitlines()
        self.assertEqual(len(lines), 1, run.stderr)
        self.assertEqual(lines[0].split(' outstanding=', 1)[1], 'first second' + 'x' * 188)

    def _check_stop_after_gate_eof(self, case):
        self.check_watchdog_child("""
import runpy
import socket
import subprocess
import sys
from pathlib import Path
from relay_engine import api_service
case = sys.argv[1]
svc = service()
svc.arm_foreground()
gate_read, gate_write = os.pipe()
gate = m._NotifierGate(gate_write)
assert svc._foreground.install_notifier_gate(gate)
closed, observed = threading.Event(), threading.Event()
park_seconds = 0.3
close = os.close

def close_then_park(fd):
    close(fd)
    if fd == gate_write:
        closed.set()
        assert observed.wait(5)
        time.sleep(park_seconds)

os.close = close_then_park
owner = threading.Thread(target=gate.retire, daemon=True)
owner.start()
assert closed.wait(2)
assert os.read(gate_read, 1) == b'' and not gate.released
close(gate_read)

# Release the owner only after the success decision has actually entered
# the settled-outcome path, not merely after the stop thread starts.
if (wait_released := getattr(gate, 'wait_released', None)) is not None:
    def witness(deadline):
        if not observed.is_set():
            assert not gate.released
            if case == 'custody':
                assert child.returncode == 0 and custody._ticket is None
            started = time.monotonic()
            observed.set()
            result = wait_released(deadline)
            if result:
                assert gate.released, 'wait returned true before release publication'
                assert time.monotonic() - started >= park_seconds
            return result
        return wait_released(deadline)
    gate.wait_released = witness

svc._stop_report = lambda *fields: print(fields[-1], file=sys.stderr, flush=True)
if case == 'custody':
    adt = runpy.run_path(str(Path(api_service.__file__).resolve().parents[1] / 'adt'))
    parent, peer = socket.socketpair()
    with peer:
        child = subprocess.Popen([sys.executable, '-c', 'pass'])
        custody = adt['_NotifierCustodian'].__new__(adt['_NotifierCustodian'])
        custody._gate = gate
        custody._ticket = None
        custody._epoch = 'gate-stop-witness'
        custody._channel = adt['_Control'](parent)
        custody._process = child
        svc._notifier_custodian = custody
        try:
            assert svc.stop() == 0 and child.returncode == 0
        finally:
            if child.poll() is None:
                child.kill()
            child.wait()
else:
    assert svc.stop() == 0
owner.join(2)
assert not owner.is_alive() and observed.is_set() and gate.released
""", case=case)

    def test_gate_stop_waits_for_published_release(self):
        self._check_stop_after_gate_eof('service')

    def test_custody_waits_for_published_release(self):
        self._check_stop_after_gate_eof('custody')

    def test_gate_reentrant_handler_does_not_block(self):
        self.check_watchdog_child("""
svc = service()
svc.arm_foreground()
reader, writer = os.pipe()
gate = m._NotifierGate(writer)
assert svc._foreground.install_notifier_gate(gate)
close = os.close
closes = []
def interrupt_close(fd):
    if fd == writer:
        closes.append(fd)
        signal.raise_signal(signal.SIGTERM)
        assert not gate.released
    close(fd)
os.close = interrupt_close
gate.retire()
assert gate.released and closes == [writer]
assert os.read(reader, 1) == b''
assert svc.stop() == 0 and closes == [writer]
close(reader)
""")

    def test_gate_close_failure_leaves_failed(self):
        reader, writer = os.pipe()
        gate = self.m._NotifierGate(writer)
        try:
            with patch.object(os, 'close', side_effect=OSError('fixture close failed')) as close:
                gate.retire()
                gate.retire()
                close.assert_called_once_with(writer)
                self.assertFalse(gate.released)
                self.assertFalse(gate.wait_released(time.monotonic() + 2))
        finally:
            os.close(reader)
            os.close(writer)

    def test_release_after_work_cutoff_is_not_clean(self):
        reader, writer = os.pipe()
        gate = self.m._NotifierGate(writer)
        try:
            with patch.object(self.m.time, 'monotonic', return_value=3.5):
                gate.retire()
                self.assertTrue(gate.released)
                self.assertFalse(gate.wait_released(self.m._StopAttempt(0).work))
        finally:
            os.close(reader)

    def test_repeated_gate_retirement_does_not_close_reused_fd(self):
        reader, writer = os.pipe()
        gate = self.m._NotifierGate(writer)
        replacement_read = replacement_write = None
        try:
            gate.retire()
            self.assertTrue(gate.released)
            self.assertEqual(os.read(reader, 1), b'')
            replacement_read, replacement_write = os.pipe()
            if writer not in {replacement_read, replacement_write}:
                os.dup2(replacement_write, writer)
            gate.retire()
            os.fstat(writer)
        finally:
            for fd in {reader, writer, replacement_read, replacement_write} - {None}:
                os.close(fd)

    def test_published_clock_reaps_foreground_with_gate_retirement_parked(self):
        tools = Path(__file__).resolve().parents[2]
        marker = self.base / 'retiring'
        reader, writer = os.pipe()
        os.set_blocking(reader, False)
        script = f"""
import threading
from pathlib import Path
from relay_engine.api_service import ApiService, _NotifierGate
class ParkedGate(_NotifierGate):
    def retire(self):
        Path({str(marker)!r}).touch()
        threading.Event().wait()
service = ApiService({str(self.root)!r}, clock=lambda: 1,
                     idle_fd=int(__import__('os').environ.pop('ADT_PRIVATE_IDLE_FD')))
service.arm_foreground()
service._foreground.install_notifier_gate(ParkedGate({writer}))
service.start()
print('ready', flush=True)
service.serve_forever()
"""
        env = dict(os.environ, PYTHONPATH=str(tools), PYTHONDONTWRITEBYTECODE='1')
        try:
            with private_idle(self.admitted, env) as (idle_fd, child_env):
                child = subprocess.Popen([sys.executable, '-c', script], env=child_env,
                                         pass_fds=(writer, idle_fd), stdout=subprocess.PIPE,
                                         stderr=subprocess.PIPE)
        finally:
            os.close(writer)
        with child:
            try:
                self._wait_for_child_start(child)
                self.assertEqual(child.stdout.readline(), b'ready\n')
                began = time.monotonic()
                child.terminate()
                while not marker.exists():
                    self.assertLess(time.monotonic() - began, 2)
                    time.sleep(0.01)
                with self.assertRaises(BlockingIOError):
                    os.read(reader, 1)
                with (self.root / 'api-service.lock').open('rb') as lock:
                    inode = os.fstat(lock.fileno()).st_ino
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    _, error = child.communicate(timeout=5)
                    elapsed = time.monotonic() - began
                    self.assertEqual(child.returncode, 75, error)
                    self.assertLess(elapsed, 5)
                    self.assertEqual(os.read(reader, 1), b'')
                    self.assertEqual((self.root / 'api-service.lock').stat().st_ino, inode)
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                print(json.dumps({'parked_gate_retirement': True, 'status': 75,
                                  'seconds': round(elapsed, 3), 'post_teardown_eof': True}))
            finally:
                os.close(reader)
                if child.poll() is None:
                    child.kill()
                    child.communicate(timeout=3)

    def test_writer_admission_and_permit_while_original_timestamp_is_unpublished(self):
        diagnostic = self.enterContext(redirect_stderr(StringIO()))
        expected_diagnostics = []
        self.addCleanup(self._assert_expected_stderr, diagnostic, expected_diagnostics)

        service = self.service
        service.arm_foreground()
        self.assertIsNotNone(service.start())
        epoch = service._foreground
        parked, release = threading.Event(), threading.Event()
        waiting = threading.Event()
        original_publish = epoch.publish_stop

        def delay_publication(observed_at):
            waiting.set()
            self.assertTrue(release_publication.wait(3))
            return original_publish(observed_at)

        def pause(phase):
            if phase == 'finishing':
                parked.set()
                self.assertTrue(release.wait(3))

        release_publication = threading.Event()
        writer = service.writer
        writer._phase_hook = pause
        job = api_writer.DeclaredJob(store_steps.Declared('written', {}),
                                     lambda _: api_writer.JobOutcome(True, 'receipt'))
        with ThreadPoolExecutor(3) as pool:
            first = pool.submit(writer.submit_declared, job)
            try:
                self.assertTrue(parked.wait(1))
                with patch.object(epoch, 'publish_stop', side_effect=delay_publication):
                    stopping = pool.submit(service._signal, signal.SIGTERM, None)
                    try:
                        self.assertTrue(waiting.wait(1))
                        self.assertIsNone(epoch.attempt)
                        self.assertFalse(writer._admission_closed())
                        second = pool.submit(writer.submit_declared, job)
                        deadline = time.monotonic() + 1
                        while True:
                            with writer._lock:
                                active = writer._active_request
                                queued = [request for request in writer._requests.values()
                                          if request is not active]
                                if queued:
                                    self.assertEqual(len(queued), 1)
                                    self.assertEqual(queued[0].kind, 'declared')
                                    self.assertFalse(queued[0].withdrawn)
                                    self.assertFalse(active.committing)
                                    break
                            self.assertLess(time.monotonic(), deadline, 'second request was not queued')
                            time.sleep(0.005)
                        with self.assertRaises(TimeoutError):
                            second.result(0.25)
                        self.assertIsNone(epoch.attempt)
                    finally:
                        release_publication.set()
                    stopping.result(1)
                self.assertTrue(writer._admission_closed())
                self.assertIsNotNone(epoch.attempt)
                with self.assertRaisesRegex(api_writer.WriterUnavailable, 'stopped'):
                    second.result(1)
                with self.assertRaisesRegex(api_writer.WriterUnavailable, 'stopped'):
                    writer.submit_declared(job)
                self.assertLess(time.monotonic(), epoch.attempt.active)
            finally:
                release.set()
            self.assertTrue(first.result(1).commit)
        self.assertEqual(service.stop(), 0)
        expected_diagnostics.append(self._stop_line(service))
        self.check_late_receipt_permit_uses_original_a(expected_diagnostics)

    def check_late_receipt_permit_uses_original_a(self, expected_diagnostics):
        from relay_engine.operator_queue import notifier

        root = self.base / 'late-permit'
        note = notifier.Notification('pending', 1, 'fixture', 'pending')

        def seed(path):
            with closing(store_layout.open_catalogue(path)) as catalogue, catalogue:
                catalogue.execute(
                    "INSERT INTO queue_items (item_id,kind,subkind,project_id,raiser,revision,state,"
                    "texts,pins,condition_key,raised_position,raised_at_ms) VALUES "
                    "('pending','notice','project_stopped',?,'fixture',1,'pending','{}','{}',"
                    "'fixture',1,1000)", (P,)).close()
                catalogue.execute("INSERT INTO queue_notifications (item_id,revision,state,next_attempt_at_ms) "
                                  "VALUES ('pending',1,'pending',1000)").close()
                catalogue.execute('INSERT INTO queue_notifier_health VALUES (1,2,7)').close()

        def snapshot(conn):
            with closing(conn.execute('SELECT * FROM queue_notifications')) as rows:
                queue = rows.fetchall()
            with closing(conn.execute('SELECT * FROM queue_notifier_health')) as health:
                return queue, health.fetchall()

        admission = admitted_store_fixture(root, P, project_name='late-permit', seed=seed)
        service = self.m.ApiService(str(root), clock=lambda: 20, admission=admission.receipt)
        service.arm_foreground()
        self.addCleanup(service.stop)
        service.start()
        writer, epoch = service.writer, service._foreground
        before = writer.read_catalogue(snapshot)
        parked, execute = threading.Event(), threading.Event()
        publishing, publish = threading.Event(), threading.Event()
        origin = []
        original = epoch.publish_stop

        def delayed(observed):
            origin.append(observed)
            publishing.set()
            if not publish.wait(3):
                raise AssertionError('fixture never resumed original publication')
            return original(observed)

        def stop_phase(phase):
            if phase == 'finishing':
                parked.set()
                if not execute.wait(3):
                    raise AssertionError('declared receipt not resumed')

        def delivered(bindings):
            notifier.notify_delivered(bindings['catalogue'], note, 20)
            return api_writer.JobOutcome(True, 'delivered')

        writer._phase_hook = stop_phase
        job = api_writer.DeclaredJob(store_steps.Declared('written', {}), delivered)
        with ThreadPoolExecutor(2) as pool:
            result = pool.submit(writer.submit_declared, job)
            try:
                self.assertTrue(parked.wait(1))
                with patch.object(epoch, 'publish_stop', side_effect=delayed):
                    stopping = pool.submit(service._signal, signal.SIGTERM, None)
                    try:
                        self.assertTrue(publishing.wait(1))
                        deadline = origin[0] + 1.55
                        while (remaining := deadline - time.monotonic()) > 0:
                            time.sleep(remaining)
                        self.assertIsNone(epoch.attempt)
                    finally:
                        publish.set()
                    stopping.result(1)
                self.assertIsNotNone(epoch.attempt)
                self.assertGreater(time.monotonic(), origin[0] + 1.5)
                execute.set()
                outcome = result.result(1)
                self.assertEqual((outcome.commit, outcome.fault, outcome.indeterminate),
                                 (False, 'stop_unwritten', False))
            finally:
                execute.set()
                publish.set()
        self.assertEqual(service.stop(), 0)
        expected_diagnostics.append(self._stop_line(service, abandoned=1))
        with closing(store_layout._immutable_incumbent_read(store_layout.catalogue_path(root))) as conn:
            self.assertEqual(snapshot(conn), before)
        print(json.dumps({'late_original_a': True, 'fault': outcome.fault, 'queue_and_health_unchanged': True}))

    def test_declared_turn_stop_distinguishes_body_and_commit_permit(self):
        diagnostic = self.enterContext(redirect_stderr(StringIO()))
        expected_diagnostics = []
        self.addCleanup(self._assert_expected_stderr, diagnostic, expected_diagnostics)

        admission = self.admitted.receipt
        for parked_phase, expected_fault in (('finishing', 'stop_unwritten'),
                                              ('commit_permitted', 'stop_commit_unknown')):
            with self.subTest(phase=parked_phase):
                service = self.m.ApiService(str(self.root), clock=lambda: 1, admission=admission)
                service.arm_foreground()
                service.start()
                parked, release = threading.Event(), threading.Event()

                def pause(phase):
                    if phase == parked_phase:
                        parked.set()
                        release.wait(3)

                service.writer._phase_hook = pause
                original = 22 if parked_phase == 'finishing' else 33

                def body(connections):
                    connections['catalogue'].execute(
                        'UPDATE catalogue_identity SET created_at=?', (original,)).close()
                    return api_writer.JobOutcome(True, 'committed')

                job = api_writer.DeclaredJob(store_steps.Declared('written', {}), body)
                try:
                    with ThreadPoolExecutor(1) as pool:
                        turn = pool.submit(service.writer.submit_declared, job)
                        try:
                            self.assertTrue(parked.wait(1))
                            service._foreground.publish_stop(time.monotonic() - 1.5)
                            outcome = turn.result(1)
                            self.assertEqual(outcome.fault, expected_fault)
                            self.assertEqual(outcome.indeterminate, parked_phase == 'commit_permitted')
                        finally:
                            release.set()
                finally:
                    self.assertEqual(service.stop(), 0)
                    expected_diagnostics.append(self._stop_line(service, abandoned=1))
                    admission = service._retired_admission
                catalogue = store_layout.open_catalogue(self.root)
                try:
                    value, = catalogue.execute('SELECT created_at FROM catalogue_identity').fetchone()
                    self.assertEqual(value == original, parked_phase == 'commit_permitted')
                finally:
                    catalogue.close()

    def test_stop_retains_a_reader_parked_before_open(self):
        diagnostic = self.enterContext(redirect_stderr(StringIO()))
        expected_diagnostics = []
        self.addCleanup(self._assert_expected_stderr, diagnostic, expected_diagnostics)

        self.service.arm_foreground()
        self.assertIsNotNone(self.service.start())
        self.assertEqual(self.service._join_tickets[P].wait(time.monotonic() + 5).state, 'served')
        writer = self.service.writer
        parked, release = threading.Event(), threading.Event()
        original = store_layout.open_ledger_readonly
        used = []

        def park(*args):
            parked.set()
            release.wait(3)
            return original(*args)

        with patch.object(store_layout, 'open_ledger_readonly', side_effect=park):
            with ThreadPoolExecutor(1) as pool:
                reading = pool.submit(writer.read, P, used.append)
                try:
                    self.assertTrue(parked.wait(1))
                    attempt = self.service._foreground.publish_stop(time.monotonic())
                    self.assertIn(None, writer._readers.values())
                    self.assertTrue(self.service._foreground.join_fencer(attempt))
                    self.assertFalse(reading.done())
                finally:
                    release.set()
                with self.assertRaisesRegex(api_writer.WriterUnavailable, 'stopped'):
                    reading.result(1)
        self.assertEqual(used, [])
        self.assertEqual(self.service.stop(), 0)
        expected_diagnostics.append(self._stop_line(self.service))

    def test_admitted_callee_remains_original_owned_after_waiter_cut(self):
        diagnostic = self.enterContext(redirect_stderr(StringIO()))
        expected_diagnostics = []
        self.addCleanup(self._assert_expected_stderr, diagnostic, expected_diagnostics)

        self.service.arm_foreground()
        self.assertIsNotNone(self.service.start())
        self.assertEqual(self.service._join_tickets[P].wait(time.monotonic() + 5).state, 'served')
        writer = self.service.writer
        parked, release = threading.Event(), threading.Event()

        class Callee:
            files = frozenset({writer.ledger_file(P)})

            def run(self, conn):
                parked.set()
                release.wait(3)
                return api_writer.JobOutcome(True, 'late')

        with ThreadPoolExecutor(1) as pool:
            running = pool.submit(writer.submit_callee, P, Callee())
            try:
                self.assertTrue(parked.wait(1))
                attempt = self.service._foreground.publish_stop(time.monotonic() - 1.5)
                outcome = running.result(1)
                self.assertTrue(outcome.indeterminate)
                self.assertEqual(outcome.fault, 'stop_commit_unknown')
                self.assertIsNotNone(writer._active_request)
                with self.assertRaisesRegex(api_writer.WriterUnavailable, 'stopped'):
                    writer.submit_callee(P, Callee())
                self.assertTrue(self.service._foreground.join_fencer(attempt))
            finally:
                release.set()
        self.assertEqual(self.service.stop(), 0)
        expected_diagnostics.append(self._stop_line(self.service, abandoned=1))
        self.assertIsNone(writer._active_request)

    def test_start_writes_ready_file_after_listening(self):
        original = os.replace
        observed = []
        def replace_ready(source, target, **kwargs):
            if Path(target).name == 'ready.json':
                sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                try:
                    sock.connect(json.loads(Path(source).read_bytes())['socket'])
                    observed.append(True)
                finally:
                    sock.close()
            return original(source, target, **kwargs)
        with patch.object(os, 'replace', side_effect=replace_ready):
            ready = Path(self.service.start())
        data = json.loads(ready.read_bytes())
        self.assertEqual(observed, [True])
        self.assertEqual(set(data), {'format', 'socket', 'store_id', 'build_id', 'schema_digest',
                                     'pid', 'store_state', 'held_causes'})
        self.assertEqual((data['store_state'], data['held_causes']), ('serving', []))
        self.assertEqual(data['format'], 'adt-ready-v1')
        self.assertEqual(stat.S_IMODE(ready.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(ready.parent.stat().st_mode), 0o700)
        self.assertTrue(ready.is_absolute())
        self.assertEqual(Path(data['socket']).parent, ready.parent)

    def test_discovery_advertises_kit_version(self):
        from relay_engine import version
        _, ready = self.start()
        result = self.connect(ready).connected['result']
        self.assertEqual(result['engine_version'], version.KIT_VERSION)
        self.assertEqual(result['schema_digest'], ready['schema_digest'])
        self.assertEqual(result['protocol'], '3.0')
        self.assertEqual(result['supported'], {'min': '3.0', 'max': '3.0'})

    def test_existing_callers_unchanged(self):
        original = p.dispatch_api
        recorded = []
        def recording(state, request, runtime, registry, ports, **kwargs):
            recorded.append((getattr(request, 'op', None), state.binding, kwargs))
            return original(state, request, runtime, registry, ports)
        with patch.object(p, 'dispatch_api', side_effect=recording):
            self.start()
            conn = self.connect()
            self.sign_in(conn)
            self.assertIn('result', conn.call('seat.identify', self.keys['planner']))
            self.assertIn('result', conn.call('relay.submit', self.submit_args()))
        self.assertEqual([row[0] for row in recorded],
                         ['protocol.connect', 'session.sign-in', 'seat.identify', 'relay.submit'])
        self.assertIsNotNone(recorded[-1][1])
        self.assertTrue(all(row[2] == {'principal': None} for row in recorded), recorded)

    def test_second_service_refuses_store_locked(self):
        ready, _ = self.start()
        other = self.m.ApiService(str(self.root), clock=lambda: next(self.tick))
        self.addCleanup(other.stop)
        with self.assertRaises(self.m.ServiceStartRefused) as caught:
            other.start()
        self.assertEqual(caught.exception.reason, 'store_locked')
        self.assertEqual([path for base in (self.temp, self.home, self.xdg) for path in base.rglob('ready.json')],
                         [ready])

    def test_unrouted_operation_refuses_start(self):
        platform = api_platform.platform_component()
        admission = self.admitted.receipt
        for mode in ('missing', 'unrouted'):
            with self.subTest(mode=mode):
                service = self.m.ApiService(str(self.root), clock=lambda: 1,
                    components=(replace(platform, port_factory=lambda context: None),), admission=admission)
                self.addCleanup(service.stop)
                if mode == 'missing':
                    action = service.start
                else:
                    # A complete component factory with a damaged routing result.
                    service.components = (platform,)
                    original = api_compose.compose_components
                    def compose(components):
                        value = original(components)
                        return replace(value, owners={k:v for k,v in value.owners.items() if k != 'relay.submit'})
                    def action():
                        return self.start_with_patch(service, compose)
                with self.assertRaises(self.m.ServiceStartRefused) as caught:
                    action()
                self.assertEqual(caught.exception.reason, 'port_missing' if mode == 'missing' else 'port_unrouted')
                admission = service._retired_admission
                self.assertEqual([path for base in (self.temp, self.home, self.xdg)
                                  for path in base.rglob('*.sock')], [])

    @staticmethod
    def start_with_patch(service, compose):
        with patch.object(api_compose, 'compose_components', side_effect=compose):
            return service.start()

    @staticmethod
    def _remove_owned_legacy_socket(directory, identity):
        try:
            current = directory.lstat()
        except FileNotFoundError:
            return
        if (current.st_dev, current.st_ino) != identity:
            return
        endpoint = directory / 's'
        try:
            if stat.S_ISSOCK(endpoint.lstat().st_mode):
                endpoint.unlink()
        except FileNotFoundError:
            pass
        if not any(directory.iterdir()):
            directory.rmdir()

    def _make_legacy_neighbour(self, other_root):
        endpoint = Path(daemon.socket_path(str(other_root), override=''))
        child = """import os
import sys
from pathlib import Path
from relay_engine import daemon
endpoint = Path(daemon.socket_path(sys.argv[1], override=''))
endpoint.parent.parent.mkdir(mode=0o700, exist_ok=True)
try:
    endpoint.parent.mkdir(mode=0o700)
except FileExistsError:
    print(f'conflict: {endpoint.parent}', flush=True)
    sys.exit(3)
owned = endpoint.parent.lstat()
print(f'owned {owned.st_dev} {owned.st_ino}', flush=True)
with daemon.prepare_socket(str(endpoint)):
    print(endpoint, flush=True)
"""
        env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[2]),
                   PYTHONDONTWRITEBYTECODE='1')
        env.pop('RELAY_SOCKET', None)
        cmd = [sys.executable, '-c', child, str(other_root)]
        try:
            completed = subprocess.run(cmd, env=env, capture_output=True, timeout=10)
            status = completed.returncode
            stdout, stderr = completed.stdout, completed.stderr
        except subprocess.TimeoutExpired as error:
            status = 'timeout'
            stdout, stderr = error.stdout or b'', error.stderr or b''
        lines = stdout.decode(errors='replace').splitlines()
        identity = None
        if lines and lines[0].startswith('owned '):
            _, device, inode = lines[0].split()
            identity = (int(device), int(inode))
            self.addCleanup(self._remove_owned_legacy_socket, endpoint.parent, identity)
        details = f'neighbour {endpoint}: {status}; stdout={stdout!r}; stderr={stderr!r}'
        self.assertEqual(status, 0, details)
        self.assertIsNotNone(identity, details)
        self.assertEqual(lines[1:], [str(endpoint)], details)
        info = endpoint.parent.lstat()
        self.assertEqual((info.st_dev, info.st_ino), identity)
        self.assertTrue(stat.S_ISDIR(info.st_mode))
        self.assertEqual((info.st_uid, stat.S_IMODE(info.st_mode)), (os.geteuid(), 0o700))
        self.assertTrue(stat.S_ISSOCK(endpoint.lstat().st_mode))

    def test_no_2_9_7_paths_touched(self):
        self._assert_no_2_9_7_paths(neighbour=False)

    def test_no_2_9_7_paths_touched_beside_a_neighbour_daemon(self):
        self._assert_no_2_9_7_paths(neighbour=True)

    def _assert_no_2_9_7_paths(self, *, neighbour):
        legacy = Path('/tmp/relay-engine')
        bases = (legacy, Path(os.path.realpath(legacy)))
        real_mkdir = os.mkdir
        real_bind = socket.socket.bind

        def deny_legacy(path):
            if not isinstance(path, (str, bytes, os.PathLike)):
                return
            name = os.fsdecode(path)
            if name.startswith('\0'):
                return
            absolute = Path(os.path.abspath(name))
            resolved = Path(os.path.realpath(absolute))
            if any(candidate.is_relative_to(base)
                   for candidate in (absolute, resolved) for base in bases):
                raise AssertionError(f'legacy socket path attempted: {absolute}')

        def mkdir(path, mode=0o777, *, dir_fd=None):
            deny_legacy(path)
            return real_mkdir(path, mode, dir_fd=dir_fd)

        def bind(sock, address):
            deny_legacy(address)
            return real_bind(sock, address)

        real_start = self.service.start

        def start():
            if neighbour:
                with tempfile.TemporaryDirectory() as root:
                    self._make_legacy_neighbour(Path(root).resolve())
            return real_start()

        class Environment(dict):
            def get(self, key, default=None):
                if key == 'RELAY_SOCKET':
                    raise AssertionError('legacy endpoint read')
                return super().get(key, default)
            def __getitem__(self, key):
                if key == 'RELAY_SOCKET':
                    raise AssertionError('legacy endpoint read')
                return super().__getitem__(key)
        with (patch.object(os, 'environ', Environment(os.environ)),
              patch.object(self.service, 'start', start),
              patch.object(os, 'mkdir', mkdir),
              patch.object(socket.socket, 'bind', bind)):
            self.start()
            self.service.stop()
        self.assertFalse((self.root / '.engine').exists())
        own_directory = Path(daemon.socket_path(self.service.store_root, override='')).parent
        self.assertFalse(os.path.lexists(own_directory),
                         f'legacy socket directory remains: {own_directory}')
        self.assertFalse((self.home / '.adt').exists())

    def test_sigterm_drains_and_removes_files(self):
        ready, data = self.start()
        entered, release = threading.Event(), threading.Event()
        class Job:
            files = frozenset({self.service.writer.ledger_file(P)})
            def run(job, conn):
                entered.set()
                if not release.wait(5):
                    raise AssertionError('release absent')
                conn.execute("UPDATE projects SET name='drained'").close()
                return api_writer.JobOutcome(True, 'committed')
        order = []
        real_unlink = os.unlink
        def unlink(path, *args, **kwargs):
            order.append(str(path))
            return real_unlink(path, *args, **kwargs)
        with ThreadPoolExecutor(1) as pool:
            future = pool.submit(self.service.writer.submit, P, Job())
            try:
                self.assertTrue(entered.wait(5))
                timer = threading.Timer(0.05, release.set)
                timer.start()
                try:
                    with patch.object(os, 'unlink', side_effect=unlink):
                        os.kill(os.getpid(), signal.SIGTERM)
                finally:
                    timer.join()
                self.assertEqual(future.result(5).value, 'committed')
            finally:
                release.set()
        self.assertEqual(self.rows('SELECT name FROM projects'), [('drained',)])
        self.assertFalse(ready.exists())
        self.assertFalse(Path(data['socket']).exists())
        self.assertLess(order.index(ready.name), order.index(Path(data['socket']).name))

    def test_second_signal_during_drain_finishes_stop(self):
        import fcntl
        import subprocess
        import sys
        import time

        tools = Path(__file__).resolve().parents[2]
        for first in (signal.SIGTERM, signal.SIGINT):
            with self.subTest(first=first.name):
                root = self.base / first.name
                admitted_store_fixture(root, P, project_name='service')
                script = f'''
import os, signal, sys, threading
sys.path.insert(0, {str(tools)!r})
from relay_engine import api_service
P = {P!r}
service = api_service.ApiService({str(root)!r}, clock=lambda: 1)
service._take_lock()
for name in (signal.SIGTERM, signal.SIGINT):
    service._signals[name] = signal.getsignal(name)
    signal.signal(name, service._signal)
class Writer:
    cancel_startup_join_wait = api_service.StoreWriter.cancel_startup_join_wait
    def __init__(self):
        self.calls = 0
        self._startup_join_cancelled = False
        self._startup_join_waits = {{P: threading.Event()}}
    def settle_private_io(self, deadline):
        assert self._startup_join_cancelled
        assert self._startup_join_waits[P].is_set()
        self.calls += 1
        print('drain-entered', flush=True)
        os.kill(os.getpid(), signal.SIGTERM)
        if service._lock_fd is not None:
            print('lock-held', flush=True)
        return True
writer = Writer()
service.writer = writer
os.kill(os.getpid(), {int(first)})
assert writer.calls == 1, writer.calls
print('stopped', flush=True)
'''
                started = time.monotonic()
                timed_out = False
                try:
                    result = subprocess.run([sys.executable, '-I', '-B', '-c', script],
                        stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10)
                except subprocess.TimeoutExpired as error:
                    timed_out = True
                    self.fail(f'child timed out: {error.stdout!r}')
                finally:
                    if target := os.environ.get('RELAY_ENGINE_RESULTS_ROOT'):
                        with (Path(target) / 'second-signal-timings.jsonl').open('a') as stream:
                            stream.write(json.dumps({'first': first.name,
                                'seconds': time.monotonic() - started,
                                'timed_out': timed_out}) + '\n')
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.splitlines(), ['drain-entered', 'lock-held', 'stopped'])
                with (root / 'api-service.lock').open('r+b') as stream:
                    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    fcntl.flock(stream, fcntl.LOCK_UN)

    def test_connection_bindings_are_independent(self):
        self.start()
        for role in ('planner', 'implementer'):
            conn = self.connect()
            self.sign_in(conn, role)
            result = conn.call('relay.submit', self.submit_args())
            self.assertIn('result', result, result)
        self.assertEqual(set(self.rows('SELECT sender_seat_id FROM relays')), {('planner',), ('implementer',)})

    def test_closed_connection_keeps_session_open(self):
        self.start()
        conn = self.connect()
        signed = self.sign_in(conn)
        conn.close()
        self.assertEqual(self.rows('SELECT ended_at FROM seat_sessions WHERE id=?', (signed['session_id'],)), [(None,)])
        other = self.connect()
        self.assertIn('result', other.call('session.resume', dict(self.keys['planner'], session_id=signed['session_id'])))

    def test_oversized_prefix_refused_before_body(self):
        self.start()
        binding = p.SeatBinding(P, 'team', 'planner', 'occupant', 'key', 'session', 1)
        for bound in (False, True):
            state = replace(p.initial_connection_state(), binding=binding if bound else None)
            budget = self.m.REQUEST_BUDGET_BOUND if bound else self.m.REQUEST_BUDGET_UNBOUND
            fake = PrefixOnlySocket(budget + 1)
            self.service._connection(fake, state)
            self.assertEqual(fake.reads, [4])
            self.assertTrue(fake.closed)
            size = int.from_bytes(fake.written[:4], 'big')
            self.assertEqual(len(fake.written), size + 4)
            value = json.loads(fake.written[4:])
            self.assertIsNone(value['request_id'])
            self.assertEqual(value['error']['cause']['kind'], 'malformed_frame')
        # In-memory read-first control must hit the socket's explicit body assertion.
        fake = PrefixOnlySocket(self.m.REQUEST_BUDGET_UNBOUND + 1)
        def read_first(sock, state):
            prefix = self.service._exact(sock, 4)
            self.service._exact(sock, int.from_bytes(prefix, 'big'))
        with patch.object(self.service, '_read_request', side_effect=read_first):
            with self.assertRaisesRegex(AssertionError, 'body read before refusal'):
                self.service._connection(fake)

    def test_budget_boundaries(self):
        self.start()
        for bound in (False, True):
            conn = self.connect()
            if bound:
                self.sign_in(conn, 'implementer')
            budget = self.m.REQUEST_BUDGET_BOUND if bound else self.m.REQUEST_BUDGET_UNBOUND
            self.assertIn('result', conn.call('protocol.schema', {}, budget))
            conn.sock.sendall((budget + 1).to_bytes(4, 'big'))
            self.assertEqual(response(conn.sock)['error']['cause']['kind'], 'malformed_frame')
            self.assertEqual(conn.sock.recv(1), b'')

    def test_largest_relay_submit_admitted(self):
        self.start()
        conn = self.connect()
        self.sign_in(conn)
        prefix = draft(to='platform.implementer', body='')
        data = prefix + b'x' * (131072 - len(prefix))
        args = {'draft_base64': base64.b64encode(data).decode(), 'submission_key': '\x01' * 256}
        encoded = frame('relay.submit', args, 18446744073709551615)
        self.assertEqual(len(args['draft_base64']), 174764)
        self.assertEqual(len(encoded) - 4, 176404)
        port = self.service.operation_ports['relay.submit'].submit
        with patch.object(port, 'run', wraps=port.run) as called:
            conn.sock.sendall(encoded)
            answer = response(conn.sock)
        called.assert_called_once()
        self.assertEqual(answer['error']['code'], 'E_API_ADMISSION')
        self.assertEqual(answer['error']['cause']['engine_code'], 'E-BODY-SIZE')

    def test_budget_follows_binding(self):
        self.start()
        for role, clear in (('planner', 'end'), ('implementer', 'replace')):
            conn = self.connect()
            signed = self.sign_in(conn, role)
            self.assertIn('result', conn.call('protocol.schema', {}, 200000))
            if clear == 'end':
                answer = conn.call('session.end', dict(self.keys[role], session_id=signed['session_id'], operation_key='end'))
                self.assertIn('result', answer)
            else:
                replace_occupant_for_test(self.root, P, role, next(self.tick))
                self.assertEqual(conn.call('relay.submit', self.submit_args())['error']['cause']['kind'], 'key_replaced')
            conn.sock.sendall((200000).to_bytes(4, 'big'))
            self.assertEqual(response(conn.sock)['error']['cause']['kind'], 'malformed_frame')
            self.assertEqual(conn.sock.recv(1), b'')

    def test_refused_end_keeps_budget(self):
        self.start()
        conn = self.connect()
        signed = self.sign_in(conn)
        bad = dict(self.keys['planner'], key_secret='A' * 43, session_id=signed['session_id'], operation_key='end')
        self.assertEqual(conn.call('session.end', bad)['error']['cause']['kind'], 'key_rejected')
        self.assertIn('result', conn.call('protocol.schema', {}, 200000))
        self.assertEqual(conn.call('session.end', {})['error']['cause']['kind'], 'invalid_args')
        self.assertIn('result', conn.call('protocol.schema', {}, 200000))

    def test_pipelined_sign_in_and_submit(self):
        self.start()
        conn = self.connect()
        args = dict(self.keys['planner'], host='codex', host_session_id='pipeline', operation_key='pipeline')
        conn.sock.sendall(frame('session.sign-in', args, 2) + frame('relay.submit', self.submit_args(), 3, 200000))
        self.assertEqual(response(conn.sock)['request_id'], '2')
        answer = response(conn.sock)
        self.assertEqual(answer['request_id'], '3')
        self.assertIn('result', answer)

    def test_max_connections_value(self):
        self.assertEqual(self.m.MAX_CONNECTIONS, 128)

    def test_connection_bound(self):
        self.start()
        clients = [self.connect() for _ in range(self.m.MAX_CONNECTIONS)]
        extra = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(extra.close)
        extra.settimeout(5)
        extra.connect(json.loads(Path(self.service.ready_path).read_bytes())['socket'])
        self.assertEqual(extra.recv(1), b'')
        clients[0].close()
        with self.service._condition:
            self.assertTrue(self.service._condition.wait_for(
                lambda: len(self.service._clients) < self.m.MAX_CONNECTIONS, timeout=5))
        self.connect()

    def test_start_uses_service_mode_with_hooks(self):
        calls = []
        real = api_writer.StoreWriter
        hook_calls = []

        class Hooks:
            def catalogue_opened(self):
                hook_calls.append('catalogue')

            def ledger_opened(self, project):
                hook_calls.append(('open', project))

            def ledger_serving(self, project):
                hook_calls.append(('serve', project))

            def ledger_closing(self, project, *, deadline=None):
                return True

            def catalogue_closing(self, *, deadline=None):
                return True

        hooks = Hooks()

        def join(_port, _project):
            pass

        service = self.m.ApiService(str(self.root), clock=lambda: next(self.tick),
                                    admission=self.admitted.receipt, writer_hooks=hooks, project_join=join)
        self.addCleanup(service.stop)

        def construct(*args, **kwargs):
            calls.append(('construct', kwargs.get('hooks')))
            return real(*args, **kwargs)

        def start(writer, **kwargs):
            calls.append(('start', kwargs))
            return real_start(writer, **kwargs)

        real_start = real.start
        startup_impl = self.m.ingest.startup_callback
        startup_callback = []
        project_callback = self.m.ingest.project_start_callback()

        def configure_startup(path):
            callback = startup_impl(path)
            startup_callback.append(callback)
            return callback

        with (patch.object(self.m, 'StoreWriter', side_effect=construct),
              patch.object(real, 'start', start),
              patch.object(self.m.ingest, 'startup_callback', side_effect=configure_startup) as startup,
              patch.object(self.m.ingest, 'project_start_callback',
                           return_value=project_callback) as project_start):
            self.assertIsNotNone(service.start())
        path = service.runtime_dir / 'lifecycle.log'
        self.assertFalse(path.exists())
        startup.assert_called_once_with(path)
        project_start.assert_called_once_with()
        self.assertEqual(calls, [('construct', hooks), ('start', {
            'mode': 'service', 'before_joins': startup_callback[0],
            'before_project_join': project_callback, 'project_join': join})])
        self.assertEqual(hook_calls[0], 'catalogue')

    def test_join_called_after_publication(self):
        entered, release = threading.Event(), threading.Event()
        snapshots, tickets = [], []
        real_join = api_writer.StoreWriter.join_project
        locator = self.root / lifecycle_paths._LIVE_LOCATOR

        def join(_port, _project):
            entered.set()
            if not release.wait(5):
                raise RuntimeError('fixture join was not released')

        service = self.m.ApiService(str(self.root), clock=lambda: next(self.tick),
                                    admission=self.admitted.receipt, project_join=join)
        self.addCleanup(service.stop)

        def record(writer, project):
            ready = Path(service.ready_path) if service.ready_path else None
            snapshots.append((project, locator.exists(),
                              json.loads(ready.read_bytes())['store_state'] if ready and ready.exists() else None))
            ticket = real_join(writer, project)
            tickets.append(ticket)
            return ticket

        try:
            with patch.object(api_writer.StoreWriter, 'join_project', record):
                self.assertIsNotNone(service.start())
            self.assertEqual(snapshots, [(P, True, 'serving')])
            self.assertTrue(entered.wait(2))
            self.assertEqual(service.writer.served_projects(), frozenset())
            connect = self.m.api_wire.ApiRequest('1', 'protocol.connect', {
                'supported': {'min': '3.0', 'max': '3.0'},
            })
            accepted = service._dispatch(p.initial_connection_state(), connect)
            self.assertIn('result', accepted.response)
            sign_in = self.m.api_wire.ApiRequest('2', 'session.sign-in', dict(
                self.keys['planner'], host='codex', host_session_id='pre-join', operation_key='pre-join'))
            with patch.object(api_writer, 'STARTUP_PROJECT_JOIN_WAIT_SECONDS', 0.05):
                answer = service._dispatch(accepted.state, sign_in)
                self.assertEqual(answer.response['error'], p.api_error(service.registry, 'runtime_not_ready'))
                with self.assertRaises(api_writer.WriterUnavailable) as not_served:
                    service.writer.read(P, lambda _conn: self.fail('unjoined project ran a ledger read'))
            self.assertEqual(not_served.exception.reason, 'project_not_served')
        finally:
            release.set()
        self.assertEqual(tickets[0].wait(time.monotonic() + 5).state, 'served')
        self.assertEqual(service.writer.served_projects(), frozenset({P}))

    @contextmanager
    def _park_published_join(self, disposition='served', *, sign_in_arrived=None):
        entered, release = threading.Event(), threading.Event()

        def join(_port, project):
            entered.set()
            if not release.wait(5):
                raise RuntimeError('fixture join was not released')
            if disposition == 'held':
                raise api_writer.ProjectHeld(project, 'other', 'fixture_hold')
            if disposition == 'raised':
                raise RuntimeError('fixture join raised')

        api_request = self.m.api_wire.ApiRequest

        class ObservedService(self.m.ApiService):
            def _dispatch(self, state, request, **options):
                if (sign_in_arrived is not None and isinstance(request, api_request)
                        and request.op == 'session.sign-in'):
                    sign_in_arrived.set()
                return super()._dispatch(state, request, **options)

        service = ObservedService(str(self.root), clock=lambda: next(self.tick),
                                  admission=self.admitted.receipt, project_join=join)
        self.addCleanup(service.stop)
        try:
            ready = service.start()
            self.assertIsNotNone(ready)
            self.assertTrue(entered.wait(2))
            self.assertEqual(service.writer.served_projects(), frozenset())
            serve = threading.Thread(target=service.serve_forever)
            serve.start()
            self.addCleanup(serve.join, 5)
            self.addCleanup(service.stop)
            yield service, ready, release
        finally:
            release.set()

    def _one_unix_sign_in(self, ready):
        from relay_engine import api_client

        deadline = time.monotonic() + 4
        with closing(api_client.ApiClient.open(api_client.read_ready_file(ready),
                                              deadline=deadline)) as client:
            return client.sign_in(api_client.SeatKey(**self.keys['planner']), 'codex',
                                  'published-join', 'published-join', deadline=deadline)

    def _assert_runtime_not_ready(self, answer):
        from relay_engine import api_client

        self.assertIsInstance(answer, api_client.ApiErrorValue)
        self.assertEqual((answer.code, answer.cause, answer.remedy), (
            'E_API_UNAVAILABLE', {'kind': 'runtime_not_ready'}, 'restore_expected_runtime'))

    @contextmanager
    def _observe_join_wait(self, writer):
        waiting = threading.Event()
        real_wait = writer._startup_join_waits[P].wait

        def observe(timeout):
            waiting.set()
            return real_wait(timeout)

        with patch.object(writer._startup_join_waits[P], 'wait', side_effect=observe) as wait:
            yield waiting, wait

    def test_unix_client_sign_in_waits_for_published_project_join(self):
        arrived = threading.Event()
        with self._park_published_join(sign_in_arrived=arrived) as (_service, ready, release):
            with ThreadPoolExecutor(max_workers=1) as pool:
                answer = pool.submit(self._one_unix_sign_in, ready)
                replied_early = False
                try:
                    self.assertTrue(arrived.wait(2))
                    try:
                        answer.result(0.15)
                    except FutureTimeout:
                        pass
                    else:
                        replied_early = True
                finally:
                    release.set()
                self.assertIsInstance(answer.result(3), Mapping)
                self.assertFalse(replied_early, 'sign-in replied while the project join was parked')

    def test_unix_client_wait_ends_when_published_join_is_held(self):
        with self._park_published_join('held') as (service, ready, release):
            with self._observe_join_wait(service.writer) as (waiting, wait):
                with ThreadPoolExecutor(max_workers=1) as pool:
                    answer = pool.submit(self._one_unix_sign_in, ready)
                    try:
                        self.assertTrue(waiting.wait(2))
                    finally:
                        release.set()
                    self._assert_runtime_not_ready(answer.result(0.6))
                self.assertEqual(service._join_tickets[P].wait(time.monotonic() + 1),
                                 api_writer.JoinOutcome('held', 'other', 'fixture_hold'))
                self._assert_runtime_not_ready(self._one_unix_sign_in(ready))
                self.assertEqual(wait.call_count, 1)

    def test_unix_client_wait_ends_when_published_join_raises(self):
        with self._park_published_join('raised') as (service, ready, release):
            with self._observe_join_wait(service.writer) as (waiting, wait):
                with ThreadPoolExecutor(max_workers=1) as pool:
                    answer = pool.submit(self._one_unix_sign_in, ready)
                    try:
                        self.assertTrue(waiting.wait(2))
                    finally:
                        release.set()
                    self._assert_runtime_not_ready(answer.result(0.6))
                self.assertEqual(service._join_tickets[P].wait(time.monotonic() + 1).state, 'not_served')
                self._assert_runtime_not_ready(self._one_unix_sign_in(ready))
                self.assertEqual(wait.call_count, 1)

    def test_unix_client_join_wait_cap_does_not_fault_join(self):
        with self._park_published_join() as (service, ready, release):
            with self._observe_join_wait(service.writer) as (_, wait):
                self._assert_runtime_not_ready(self._one_unix_sign_in(ready))
                wait.assert_called_once_with(1.0)
            self.assertEqual(service._join_tickets[P].wait(time.monotonic()).state, 'pending')
            self.assertEqual(service.writer.served_projects(), frozenset())
            release.set()
            self.assertEqual(service._join_tickets[P].wait(time.monotonic() + 2).state, 'served')
            self.assertIsInstance(self._one_unix_sign_in(ready), Mapping)

    def test_unix_client_join_wait_cap_defers_to_current_served_state(self):
        initial_ticket = api_writer.JoinTicket()
        with patch.object(api_writer.StoreWriter, 'join_project', return_value=initial_ticket):
            ready = self.service.start()
        self.assertIsNotNone(ready)
        writer = self.service.writer
        self.assertIs(self.service._join_tickets[P], initial_ticket)
        self.assertEqual(writer.join_project(P).wait(time.monotonic() + 2).state, 'served')
        self.assertEqual(writer.served_projects(), frozenset({P}))
        serve = threading.Thread(target=self.service.serve_forever)
        serve.start()
        self.addCleanup(serve.join, 5)
        self.addCleanup(self.service.stop)
        with (patch.object(api_writer, 'STARTUP_PROJECT_JOIN_WAIT_SECONDS', 0.05),
              self._observe_join_wait(writer) as (_, wait)):
            self.assertIsInstance(self._one_unix_sign_in(ready), Mapping)
            wait.assert_called_once_with(0.05)
        self.assertEqual(initial_ticket.wait(time.monotonic()).state, 'pending')

    def test_stop_closes_unix_client_during_published_join_wait(self):
        from relay_engine import api_client

        with self._park_published_join() as (service, ready, release):
            writer = service.writer
            with self._observe_join_wait(writer) as (waiting, _):
                with ThreadPoolExecutor(max_workers=2) as pool:
                    answer = pool.submit(self._one_unix_sign_in, ready)
                    try:
                        self.assertTrue(waiting.wait(2))
                        stopping = pool.submit(service.stop)
                        with self.assertRaises(api_client.EndpointUnavailable):
                            answer.result(0.6)
                        with service._condition:
                            self.assertTrue(service._condition.wait_for(lambda: not service._clients, timeout=0.6))
                        self.assertTrue(writer._startup_join_waits[P].is_set())
                    finally:
                        release.set()
                    stopping.result(2)

    def test_published_join_does_not_gate_other_projects_or_catalogue(self):
        with self._park_published_join() as (service, _, _release):
            writer = service.writer
            with self._observe_join_wait(writer) as (_, wait):
                with self.assertRaises(api_writer.WriterUnavailable) as caught:
                    writer.read('00000000-0000-0000-0000-000000000000', lambda _conn: None)
                self.assertEqual(caught.exception.reason, 'project_not_served')
                self.assertEqual(writer.read_catalogue(lambda _conn: 'catalogue available'),
                                 'catalogue available')
                wait.assert_not_called()

    def test_start_joins_its_project_once(self):
        with patch.object(api_writer.StoreWriter, 'join_project', autospec=True,
                          side_effect=api_writer.StoreWriter.join_project) as join:
            self.assertIsNotNone(self.service.start())
            join.assert_called_once_with(self.service.writer, P)

    def test_start_serves_with_join_not_served(self):
        def refuse(_port, _project):
            raise RuntimeError('fixture join refused')

        tickets = []
        real_join = api_writer.StoreWriter.join_project

        def capture(writer, project):
            ticket = real_join(writer, project)
            tickets.append(ticket)
            return ticket

        service = self.m.ApiService(str(self.root), clock=lambda: next(self.tick),
                                    admission=self.admitted.receipt, project_join=refuse)
        self.addCleanup(service.stop)
        with patch.object(api_writer.StoreWriter, 'join_project', capture):
            _ready, data = self.start(service)
        self.assertEqual(tickets[0].wait(time.monotonic() + 5).state, 'not_served')
        self.assertEqual(data['store_state'], 'serving')
        self.assertEqual(service.writer.served_projects(), frozenset())
        self.connect(data)

    def test_stopped_store_direct_start_stops(self):
        with closing(store_layout.open_catalogue(self.root)) as conn:
            store_layout.record_stop(conn, 'store', None, by='operator')
            conn.commit()
        reader, writer = os.pipe()
        self.addCleanup(os.close, reader)
        service = self.m.ApiService(str(self.root), clock=lambda: next(self.tick),
                                    admission=self.admitted.receipt, retirement_fd=writer)
        self.addCleanup(service.stop)
        self.assertIsNone(service.start())
        self.assertIsNone(service.writer)
        self.assertFalse((self.root / lifecycle_paths._LIVE_LOCATOR).exists())
        self.assertTrue(os.read(reader, 65536))
        with store_layout.IncumbentGuard.acquire(self.root, expected_lock=self.admitted.idle.lock) as guard:
            self.assertEqual(guard.read().phase, 'idle')

    @staticmethod
    def _failing_ingest(_port):
        raise RuntimeError('fixture ingest refused')

    def _held_start(self, *, bridge_port=None):
        service = self.m.ApiService(str(self.root), clock=lambda: next(self.tick),
                                    admission=self.admitted.receipt, bridge_port=bridge_port, notifier_mode='off')
        self.addCleanup(service.stop)
        with (patch.object(self.m.ingest, 'startup_callback', return_value=self._failing_ingest),
              patch.object(api_writer.StoreWriter, 'join_project') as join):
            ready, data = self.start(service)
            join.assert_not_called()
        return service, ready, data

    def _held_wire_cases(self):
        initial = p.initial_connection_state()
        args = {'supported': {'min': '3.0', 'max': '3.0'}}
        return (
            (initial, frame('protocol.connect', args, 1), 'runtime_not_ready'),
            (initial, b'\0\0\0\x02{}', 'invalid_envelope'),
            (replace(initial, last_request_id=1), frame('protocol.connect', args, 1),
             'non_increasing_request_id'),
            (initial, frame('session.end', {}, 1), 'handshake_required'),
        )

    def test_ingest_fault_start_answers_not_ready(self):
        service, _ready, data = self._held_start()
        self.assertEqual((data.get('store_state'), data.get('held_causes')), ('held', ['ingest_fault']))
        self.assertTrue((self.root / lifecycle_paths._LIVE_LOCATOR).exists())
        with patch.dict(service.operation_ports, {'session.end': Mock()}) as ports:
            for state, payload, kind in self._held_wire_cases():
                with self.subTest(kind=kind), patch.object(p, 'initial_connection_state', return_value=state):
                    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
                        conn.settimeout(5)
                        conn.connect(data['socket'])
                        conn.sendall(payload)
                        answer = response(conn)
                        self.assertEqual(answer['error'], p.api_error(service.registry, kind))
                        self.m.api_wire.encode_api_response(answer, service.registry, None, None)
                        self.assertEqual(conn.recv(1), b'')
            self.assertEqual(ports['session.end'].mock_calls, [])
        service.stop()
        self.assertIsNotNone(service._retired_admission)

    def test_ingest_fault_bridge_answers_not_ready(self):
        service, _ready, _data = self._held_start(bridge_port=0)
        with patch.dict(service.operation_ports, {'session.end': Mock()}) as ports:
            for state, payload, kind in self._held_wire_cases():
                with self.subTest(kind=kind):
                    request = self.m.api_wire.decode_api_frame(payload[4:], service.registry)
                    outcome = service._page_dispatch(state, request)
                    self.assertEqual(outcome.response['error'], p.api_error(service.registry, kind))
                    self.m.api_wire.encode_api_response(outcome.response, service.registry, None, None)
                    self.assertTrue(outcome.close)
            self.assertEqual(ports['session.end'].mock_calls, [])

    def test_project_hold_does_not_block_store_start(self):
        from relay_engine import restore_cancel

        q = 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb'
        with closing(store_layout.open_catalogue(self.root)) as catalogue:
            store_layout.reserve_project(catalogue, q, 'other', 1)
            store_layout.activate_project(catalogue, q)
            catalogue.commit()
        with closing(store_layout.open_ledger(self.root, q, create=True)) as ledger:
            ledger.execute("INSERT INTO projects (id,name,created_at) VALUES (?, 'other', 1)", (q,)).close()
            ledger.commit()
        store_layout.ledger_path(self.root, q).chmod(0o600)
        with closing(store_layout.open_ledger(self.root, P)) as ledger:
            restore_cancel.cancel_all(ledger, P, str(uuid4()), 1)
        _ready, data = self.start()
        self.assertEqual(data['store_state'], 'serving')
        outcome = self.service._join_tickets[P].wait(time.monotonic() + 5)
        self.assertEqual((outcome.state, outcome.kind, outcome.cause), ('held', 'other', 'restore_held'))
        self.assertEqual(self.service.writer.join_project(q).wait(time.monotonic() + 5).state, 'served')
        self.assertEqual(self.service.writer.served_projects(), frozenset({q}))
        self.connect(data)

    def _assert_faulted_start_refusal(self, cause, original, *, stop_error=None):
        class Port:
            def __getattribute__(self, name):
                if name == 'error':
                    return original
                raise AssertionError('read faulted port: ' + name)

        result = api_writer.StartResult('held', (cause,), Port())
        with patch.object(api_writer.StoreWriter, 'wait_started', return_value=result):
            if stop_error is None:
                with self.assertRaises(self.m.ServiceStartRefused) as caught:
                    self.service.start()
            else:
                with patch.object(self.service, 'stop', side_effect=stop_error):
                    with self.assertRaises(self.m.ServiceStartRefused) as caught:
                        self.service.start()
        self.assertEqual(caught.exception.reason, cause)
        self.assertIs(caught.exception.__cause__, original)
        self.assertIsNone(self.service._listener)
        self.assertIsNone(self.service.ready_path)
        self.assertIsNone(self.service._bridge)
        self.assertIsNone(self.service._retired_admission)
        self.assertFalse((self.root / lifecycle_paths._LIVE_LOCATOR).exists())
        return caught.exception

    def test_faulted_start_refuses_without_publication(self):
        self._assert_faulted_start_refusal('start_fault', RuntimeError('fixture start fault'))
        with store_layout.IncumbentGuard.acquire(self.root, expected_lock=self.admitted.idle.lock) as guard:
            self.assertEqual(guard.read().phase, 'armed')

    def test_catalogue_unopenable_start_refuses_without_publication(self):
        self._assert_faulted_start_refusal('catalogue_unopenable', OSError('fixture catalogue fault'))
        with store_layout.IncumbentGuard.acquire(self.root, expected_lock=self.admitted.idle.lock) as guard:
            self.assertEqual(guard.read().phase, 'armed')

    def test_faulted_start_refusal_keeps_cause_when_stop_fails(self):
        caught = self._assert_faulted_start_refusal('start_fault', RuntimeError('fixture start fault'),
                                                    stop_error=OSError('fixture stop failure'))
        self.assertIn('fixture stop failure', '\n'.join(caught.__notes__))

    def test_stop_during_start_is_kept(self):
        waited = []

        def wait(_writer):
            waited.append(True)
            self.service._stopping.set()
            raise api_writer.WriterUnavailable('closed')

        with patch.object(api_writer.StoreWriter, 'wait_started', wait):
            self.assertIsNone(self.service.start())
        self.assertEqual(waited, [True])

    def test_wait_ends_before_blocked_hook(self):
        tools = Path(__file__).resolve().parents[2]
        for released in (True, False):
            with self.subTest(released=released):
                root = self.base / f'blocked-{released}'
                admission = admitted_store_fixture(root, P, project_name='blocked')
                reader, writer = os.pipe()
                script = """
import os
import sys
import threading
from relay_engine import adt_cli, api_writer
from relay_engine.operator_queue import ingest

release = threading.Event()
def hook(_port):
    print('hook', flush=True)
    sys.stdin.readline()
    release.set()

wait_started = api_writer.StoreWriter.wait_started
def wait(writer):
    try:
        return wait_started(writer)
    except api_writer.WriterUnavailable as error:
        print(f'wait:{error.reason}:released={release.is_set()}', flush=True)
        raise

settle_stop = api_writer.StoreWriter.settle_service_stop
def settle(writer, attempt):
    result = settle_stop(writer, attempt)
    print(f'settle:{result}', flush=True)
    return result

api_writer.StoreWriter.wait_started = wait
api_writer.StoreWriter.settle_service_stop = settle
ingest.startup_callback = lambda _log_path: hook
raise SystemExit(adt_cli.main(['engine', 'serve', '--store-root', sys.argv[1],
                              '--seal-root', sys.argv[1] + '-seal']))
"""
                try:
                    with private_idle(admission) as (fd, env), subprocess.Popen(
                        [sys.executable, '-c', script, str(root), P], pass_fds=(fd, writer),
                        env=dict(env, PYTHONPATH=str(tools), ADT_PRIVATE_RETIREMENT_FD=str(writer)),
                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                    ) as child:
                        os.close(writer)
                        writer = None
                        try:
                            self._wait_for_child_start(child)
                            self.assertEqual(child.stdout.readline().strip(), 'hook')
                            child.terminate()
                            self.assertTrue(select.select([child.stdout], [], [], 3)[0])
                            self.assertEqual(child.stdout.readline().strip(), 'wait:closed:released=False')
                            if released:
                                child.stdin.write('release\n')
                                child.stdin.flush()
                            self.assertTrue(select.select([child.stdout], [], [], 6)[0])
                            self.assertEqual(child.stdout.readline().strip(), f'settle:{released}')
                            _out, err = child.communicate(timeout=6)
                            # Owner-started true settle uses status 0 even if the
                            # incomplete admission cannot issue a receipt.
                            self.assertEqual(child.returncode, 0 if released else 75, err)
                        finally:
                            if child.poll() is None:
                                child.kill()
                                child.communicate(timeout=5)
                    self.assertEqual(os.read(reader, 1), b'')
                finally:
                    os.close(reader)
                    if writer is not None:
                        os.close(writer)
                self.assertFalse((root / lifecycle_paths._LIVE_LOCATOR).exists())
                with store_layout.IncumbentGuard.acquire(root, expected_lock=admission.idle.lock) as guard:
                    self.assertEqual(guard.read().phase, 'armed')

    def test_idle_receipt_for_wrong_project_refuses_before_arm(self):
        wrong_idle = replace(self.admitted.idle, project=str(uuid4()))
        service = self.m.ApiService(str(self.root), clock=lambda: next(self.tick),
                                    admission=(wrong_idle, self.admitted.proof))
        self.addCleanup(service.stop)
        with (patch.object(store_layout.IncumbentGuard, 'arm') as arm,
              self.assertRaises(store_layout.LayoutFault) as caught):
            service.start()
        arm.assert_not_called()
        self.assertEqual(caught.exception.cause, 'incumbent-changed')

    def test_verified_idle_for_stopped_project_arms_and_serves_other(self):
        other, other_key = self._second_routed_project()
        with closing(store_layout.open_catalogue(self.root)) as catalogue, catalogue:
            store_layout.record_stop(catalogue, 'project', P, 'operator')
        with private_idle(self.admitted) as (reader, _env):
            service = self.m.ApiService(str(self.root), clock=lambda: next(self.tick), idle_fd=os.dup(reader))
            self.addCleanup(service.stop)
            _, ready = self.start(service)
        self.assertEqual(service._owned_arm.project, P)
        self.assertEqual(service._join_tickets[P].wait(time.monotonic() + 5).state, 'stopped')
        wait_for_served(service, other)
        self.assertEqual(service.writer.served_projects(), {other})
        with self.assertRaises(api_writer.WriterUnavailable) as unserved:
            service.writer.read(P, lambda _conn: self.fail('stopped selected project served'))
        self.assertEqual(unserved.exception.reason, 'project_not_served')
        answer = self.connect(ready).call('seat.identify', other_key)
        self.assertEqual(answer.get('result', {}).get('project_id'), other, answer)

    def test_only_the_service_calls_writer_lifecycle(self):
        diagnostic = self.enterContext(redirect_stderr(StringIO()))
        expected_diagnostics = []
        self.addCleanup(self._assert_expected_stderr, diagnostic, expected_diagnostics)

        calls = []
        real = api_writer.StoreWriter
        class RecordingWriter(real):
            def start(self, **kwargs):
                calls.append(('start', kwargs.get('mode')))
                return super().start(**kwargs)

            def join_project(self, project):
                calls.append(('join_project', project))
                return super().join_project(project)

            def open_project(self, project):
                calls.append(('open_project', project))
                return super().open_project(project)

            def settle_private_io(self, deadline):
                calls.append(('settle',))
                return super().settle_private_io(deadline)

            def fence_for_stop(self, attempt):
                calls.append(('fence_for_stop', attempt))
                return super().fence_for_stop(attempt)

            def settle_service_stop(self, attempt):
                calls.append(('settle_service_stop', attempt))
                return super().settle_service_stop(attempt)

            def stop_report(self, attempt):
                calls.append(('stop_report', attempt))
                return super().stop_report(attempt)

        with patch.object(self.m, 'StoreWriter', RecordingWriter):
            self.service.arm_foreground()
            self.start()
            baseline = list(calls)
            conn = self.connect()
            signed = self.sign_in(conn)
            self.assertIn('result', conn.call('relay.submit', self.submit_args()))
            resumed = self.connect()
            self.assertIn('result', resumed.call('session.resume', dict(self.keys['planner'], session_id=signed['session_id'])))
            self.assertIn('result', resumed.call('session.end', dict(self.keys['planner'], session_id=signed['session_id'], operation_key='end')))
            self.assertEqual(calls, baseline)
            self.assertEqual(baseline, [('start', 'service'), ('join_project', P)])
            self.service.stop()
            expected_diagnostics.append(self._stop_line(self.service))
            stop_calls = calls[len(baseline):]
            self.assertEqual([entry[0] for entry in stop_calls],
                             ['fence_for_stop', 'settle_service_stop', 'stop_report', 'stop_report'])
            self.assertTrue(all(entry[1] is stop_calls[0][1] for entry in stop_calls))
            platform = api_platform.platform_component()
            factory = platform.port_factory
            def wrong_factory(context):
                context.port.open_project(P)
                return factory(context)
            calls.clear()
            control = self.m.ApiService(str(self.root), clock=lambda: next(self.tick),
                                        components=(replace(platform, port_factory=wrong_factory),),
                                        admission=self.service._retired_admission)
            self.addCleanup(control.stop)
            self.assertIsNotNone(control.start())
            self.assertEqual(calls, [('start', 'service'), ('open_project', P), ('join_project', P)])

    def test_ready_file_build_id_is_the_install_fingerprint(self):
        ready, data = self.start()
        tools = Path(__file__).resolve().parents[2]
        self.assertEqual(data['build_id'], version.fingerprint(tools))
        self.assertRegex(data['build_id'], r'^[0-9a-f]{64}$')
        self.assertEqual(self.connect(data).connected['result']['build_id'], data['build_id'])

    def test_fingerprint_fault_refuses_start_before_the_lock(self):
        taken = []
        def take():
            taken.append(True)
        with patch.object(version, 'fingerprint', side_effect=version.FingerprintError('missing-member')):
            with patch.object(self.service, '_take_lock', side_effect=take):
                with self.assertRaises(version.FingerprintError):
                    self.service.start()
                self.assertEqual(taken, [])
                self.assertEqual(list(self.temp.iterdir()), [])
                # Control: taking the lock first violates the same observation.
                take()
                with self.assertRaises(AssertionError):
                    self.assertEqual(taken, [])


    def test_writer_start_fault_propagates_before_any_file(self):
        root = self.base / 'missing-catalogue'
        conn = store_layout.open_ledger(root, P, create=True)
        conn.close()
        for attempt in range(2):
            service = self.m.ApiService(str(root), clock=lambda: next(self.tick))
            self.addCleanup(service.stop)
            caught = None
            try:
                service.start()
            except Exception as error:
                caught = error
            self.assertIsInstance(caught, store_layout.LayoutFault)
            self.assertEqual(caught.cause, 'missing')
            self.assertIsNone(service.runtime_dir)
            self.assertIsNone(service.socket_path)
            self.assertIsNone(service.ready_path)
            self.assertFalse(any(t.name == 'store-writer' and t.is_alive()
                                 for t in threading.enumerate()))

    def test_missing_store_root_refuses_before_any_file(self):
        for kind in ('absent', 'regular-file'):
            with self.subTest(kind=kind):
                root = self.base / kind
                if kind == 'regular-file':
                    root.write_text('not a folder')
                before = {p.relative_to(self.base) for p in self.base.rglob('*')}
                for attempt in range(2):
                    service = self.m.ApiService(str(root), clock=lambda: next(self.tick))
                    self.addCleanup(service.stop)
                    with self.assertRaises(store_layout.LayoutFault) as caught:
                        service.start()
                    self.assertEqual(caught.exception.cause, 'missing')
                    self.assertEqual({p.relative_to(self.base) for p in self.base.rglob('*')}, before)
                    self.assertIsNone(service.runtime_dir)
                    self.assertIsNone(service.socket_path)
                    self.assertIsNone(service.ready_path)


class EngineServeSealSetupTests(unittest.TestCase):
    def setUp(self):
        runtime_home(self)

    def test_install_and_attach_fail_before_store_admission(self):
        from relay_engine import api_service, approval_seal, store_layout

        for step in ('install', 'attach'):
            with self.subTest(step=step), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary).resolve() / 'store'
                root.mkdir()
                catalogue_file = store_layout.catalogue_path(root)
                catalogue_file.write_bytes(b'unchanged')
                if step == 'install':
                    target, attribute = approval_seal, 'install_for_root'
                else:
                    target, attribute = approval_seal.SealService, 'attach_renderer'
                with patch.object(target, attribute, side_effect=RuntimeError('fixture refusal')):
                    service = api_service.ApiService(str(root), clock=lambda: 0,
                                                     seal_root=root.with_name('seal'))
                    self.addCleanup(service.stop)
                    with self.assertRaises(api_service.ServiceStartRefused) as refusal:
                        service.start()
                self.assertEqual(refusal.exception.reason, 'seal_install_incomplete')
                self.assertEqual(list(root.iterdir()), [catalogue_file])
                self.assertEqual(catalogue_file.read_bytes(), b'unchanged')
                with self.assertRaisesRegex(RuntimeError, '^seal_not_installed$'):
                    approval_seal._installed()

    def test_isolated_exclusion_and_renderer_follow_writer_lifetime(self):
        from relay_engine import api_service, approval_seal, seal_wiring

        with tempfile.TemporaryDirectory(prefix='as-seal-', dir='/tmp') as temporary:
            base = Path(temporary).resolve()
            root, seal_root = base / 'store', base / 'seal'
            admission = admitted_store_fixture(root, P, project_name='seal fixture')
            service = api_service.ApiService(str(root), clock=lambda: 1,
                                             admission=admission.receipt,
                                             seal_root=seal_root)
            try:
                with (patch.object(seal_wiring, 'apply_exclusion',
                                   wraps=seal_wiring.apply_exclusion) as apply,
                      patch.object(seal_wiring, '_spawn_tmutil',
                                   side_effect=AssertionError('isolated launch called tmutil')) as spawn):
                    self.assertIsNotNone(service.start())
                    wait_for_served(service, P)
                    self.assertEqual(service.start(), service.ready_path)
                    apply.assert_called_once()
                    self.assertEqual(apply.call_args.args[0], seal_root)
                    self.assertEqual(apply.call_args.args[1].__func__,
                                     seal_wiring.TmutilCustody.run_isolated)
                    spawn.assert_not_called()
                renderer = approval_seal._installed().renderer
                self.assertEqual(renderer.generations(P)[-1].state, 'serving')
            finally:
                service.stop()
            self.assertEqual(renderer.generations(P)[-1].state, 'closed')
            with self.assertRaisesRegex(RuntimeError, '^seal_not_installed$'):
                approval_seal._installed()

    def test_production_records_render_across_restart_and_refuse_old_ledger(self):
        import sqlite3
        from relay_engine import api_service, approval_seal, approvals, authority, merges, owner_start
        from relay_engine import seal_wiring, slips
        from relay_engine.tests import records_seal, records_support, test_merges
        from relay_engine.tests.test_slips import SlipStore
        from relay_engine.tests.test_submit import IMPL, ORCH, PLANNER, draft

        base = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='as-seal-', dir='/tmp'))).resolve()
        root, seal_root = base / 'store', base / 'seal'
        self.enterContext(patch.object(store_layout, 'production_root', return_value=root))
        self.enterContext(patch.object(approval_seal, 'production_root', return_value=seal_root))
        selection = owner_start.StartSelection.checked(
            str(root), str(uuid4()), P, project_name='production fixture', initialize=True)
        frame = owner_start.production_birth(selection, lambda *_: None)
        receipt = store_layout._decode_idle_receipt(frame)
        ledger = store_layout.ledger_path(root, P)
        # Use the Authority fixtures for seats, repositories and draft context.
        # Copy only this project's rows, and use the first chain from birth.
        fixture = test_merges.TestMergeClaims('test_merge_claim_files_request')
        self.addCleanup(fixture.doCleanups)
        SlipStore.setUp(fixture)
        with closing(store_layout.open_ledger(root, P)) as conn:
            fixture_path = fixture.conn.execute('PRAGMA database_list').fetchone()[2]
            conn.execute('ATTACH DATABASE ? AS fixture', (fixture_path,)).close()
            tables = (
                ('team_instances', 'project_id = ?'),
                ('seats', 'team_instance_id IN (SELECT id FROM team_instances WHERE project_id = ?)'),
                ('seat_occupants', 'seat_id IN (SELECT seat.id FROM seats seat JOIN team_instances team'
                                   ' ON team.id = seat.team_instance_id WHERE team.project_id = ?)'),
                ('repositories', 'project_id = ?'),
            )
            for table, condition in tables:
                conn.execute(f'INSERT INTO main.{table} SELECT * FROM fixture.{table} WHERE {condition}',
                             (P,)).close()
            conn.commit()
            chain = approvals._current_chain(conn, P)
            old = ledger.with_name('old.sqlite3')
            with closing(sqlite3.connect(old)) as snapshot:
                conn.backup(snapshot)
        records_seal.retire(fixture)

        def start(admission):
            service = api_service.ApiService(str(root), clock=lambda: fixture.clock,
                                             admission=admission, seal_root=seal_root)
            self.addCleanup(service.stop)
            # This fixture has no parent socket. Keep production Store kind checks real.
            with (patch.object(service, '_check_startup', return_value=('production', None)),
                  patch.object(seal_wiring, 'apply_exclusion', return_value='excluded') as exclusion):
                self.assertIsNotNone(service.start())
                exclusion.assert_called_once()
                self.assertEqual(exclusion.call_args.args[1].__func__, seal_wiring.TmutilCustody.run)
            return service

        class RecordTurns:
            files = frozenset({str(ledger)})

            def run(_, conn):
                previous = fixture.conn
                fixture.conn = conn
                try:
                    note = fixture.submit(draft(kind='SITREP', to=ORCH.address, bundle='seal-proof'), PLANNER)
                    _, _, grant = fixture.build(bundle='seal-proof', prefix=note.relay_id)
                    fixture.bundle_id = fixture.relay(grant.relay_id)['bundle_id']
                    fixture.merge_grant = grant.relay_id
                    conn.execute('BEGIN IMMEDIATE').close()
                    try:
                        effect = slips.Effect('commit', fixture.repository, fixture.head_branch)
                        self.assertEqual(authority.act_entry(conn, IMPL.seat_id, effect, fixture.clock).outcome,
                                         'allow')
                        approvals.commit(conn)
                    finally:
                        if conn.in_transaction:
                            conn.rollback()
                    claim = fixture.merge_claim(target='main')
                    fixture.assert_operator_pending(fixture.request_merge(claim))
                    applied = merges.operator_go_ahead(
                        conn, claim, fixture.repository, fixture.pr, fixture.head, 'main',
                        'operator', fixture.clock, surface='page', apply_key='serve-seal-proof')
                    self.assertEqual(applied.status, 'applied')
                    return approvals.events_after(conn, P, chain, -1)
                finally:
                    fixture.conn = previous

        service = start(receipt)
        wait_for_served(service, P)
        events = service.writer.submit_callee(P, RecordTurns())
        self.assertTrue({'claim-recorded', 'slip-issued', 'merge-go-ahead', 'branch-bound'}
                        <= {event.kind for event in events})
        service.stop()

        restarted = start(service._retired_admission)
        wait_for_served(restarted, P)
        self.assertEqual(approval_seal.current_chain(P), chain)
        self.assertEqual(restarted.writer.read(P, lambda conn: approvals.events_after(conn, P, chain, -1)),
                         events)
        self.assertEqual(approval_seal.rendered_through(P, chain), events[-1].number)
        self.assertFalse(approval_seal._installed().folder.mark_exists(P, chain))
        restarted.stop()

        records_support.put_back_in_place(ledger, old)
        reverted = start(restarted._retired_admission)
        wait_for_served(reverted, P)

        class RefusedTurn:
            files = frozenset({str(ledger)})

            def run(_, conn):
                conn.execute('BEGIN IMMEDIATE').close()
                try:
                    with self.assertRaises(approvals.RecordsFault) as refusal:
                        approvals.check_current(conn, P)
                    self.assertEqual(refusal.exception.cause, 'authority.store-reverted')
                finally:
                    conn.rollback()

        reverted.writer.submit_callee(P, RefusedTurn())

    def test_record_commit_controls_require_installed_renderer(self):
        import sqlite3
        from relay_engine import approval_seal, approvals, schema

        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        ledger = base / 'ledger.sqlite3'
        with closing(sqlite3.connect(ledger, isolation_level=None)) as conn:
            schema.init_v3(conn)
            conn.execute("INSERT INTO projects(id,name,created_at) VALUES (?,'control',1)", (P,)).close()
            conn.execute('BEGIN IMMEDIATE').close()
            chain = approvals.mint_chain(conn, P, predecessor=None, job_id=None)
            conn.commit()
            with approval_seal.install_for_root(base / 'seal', clock_ms=lambda: 1,
                                                report=lambda _entry: None):
                fd = os.open(ledger, os.O_RDONLY)
                try:
                    approval_seal.set_current(P, chain, ledger_fd=fd, expected=None, bind='first')
                finally:
                    os.close(fd)
                conn.execute('BEGIN IMMEDIATE').close()
                approvals.record(conn, P, 'slip-revoked', {'slip_id': 'control'})
                approvals.note_settlement(conn, P, chain)
                with self.assertRaisesRegex(RuntimeError, '^seal_renderer_not_attached$'):
                    approvals.commit(conn)
                conn.execute('BEGIN IMMEDIATE').close()
                approvals.note_settlement(conn, P, chain)
            try:
                with self.assertRaises(approvals.CommitRefused) as missing:
                    approvals.commit(conn)
                self.assertEqual(str(missing.exception.__cause__), 'seal_not_installed')
            finally:
                if conn.in_transaction:
                    conn.rollback()

    def test_stop_after_seal_install_clears_install_before_start_returns(self):
        from relay_engine import api_service, approval_seal, seal_wiring

        temporary = self.enterContext(tempfile.TemporaryDirectory(prefix='as-ss-', dir='/tmp'))
        root = Path(temporary).resolve() / 'store'
        receipt = admitted_store_fixture(root, P, project_name='seal').receipt
        seal = root.with_name('seal')
        first = api_service.ApiService(str(root), clock=lambda: 1, admission=receipt,
                                       seal_root=seal)
        self.addCleanup(first.stop)
        first.arm_foreground()
        real_start_seal = first._start_seal

        def stop_after_install():
            real_start_seal()
            first._stopping.set()

        with (patch.object(first, '_start_seal', side_effect=stop_after_install),
              patch.object(seal_wiring, 'apply_exclusion', return_value='excluded')):
            self.assertIsNone(first.start())
        self.assertIsNone(approval_seal._service)
        first.stop()

        second = api_service.ApiService(str(root), clock=lambda: 1, admission=receipt,
                                        seal_root=seal)
        self.addCleanup(second.stop)
        with patch.object(seal_wiring, 'apply_exclusion', return_value='excluded'):
            self.assertIsNotNone(second.start())
        wait_for_served(second, P)

    def test_renderer_timeout_reports_only_after_store_retires(self):
        from relay_engine import api_service, approval_seal, strings

        temporary = self.enterContext(tempfile.TemporaryDirectory(prefix='as-st-', dir='/tmp'))
        root = Path(temporary).resolve() / 'store'
        receipt = admitted_store_fixture(root, P, project_name='seal').receipt
        service = api_service.ApiService(str(root), clock=lambda: 1, admission=receipt,
                                         seal_root=root.with_name('seal'))
        self.addCleanup(service.stop)
        self.assertIsNotNone(service.start())
        wait_for_served(service, P)
        install = approval_seal._installed()
        renderer = install.renderer
        observed = []

        def report(error):
            observed.append((str(error), service._guard, service._retired_admission))
            with store_layout.IncumbentGuard.acquire(root) as guard:
                self.assertEqual(guard.read().phase, 'idle')

        with (patch.object(renderer, 'stop', return_value=False),
              patch.object(strings, 'report_diagnostic', side_effect=report)):
            service.stop()
        self.assertEqual(observed, [('approval seal retirement incomplete', None,
                                     service._retired_admission)])
        self.assertIsNotNone(service._retired_admission)
        self.assertIs(approval_seal._installed(), install)
        service.stop()
        self.assertIsNone(approval_seal._service)

    def test_stop_during_exclusion_unwinds_install_without_refusal(self):
        from relay_engine import api_service, approval_seal, seal_wiring
        from relay_engine.seal_files import ExclusionStopped

        temporary = self.enterContext(tempfile.TemporaryDirectory(prefix='as-ex-', dir='/tmp'))
        root = Path(temporary).resolve() / 'store'
        receipt = admitted_store_fixture(root, P, project_name='seal').receipt
        service = api_service.ApiService(str(root), clock=lambda: 1, admission=receipt,
                                         seal_root=root.with_name('seal'))
        self.addCleanup(service.stop)
        original = (root / store_layout._INCUMBENT).read_bytes()

        def interrupt(_root, _run):
            service._stopping.set()
            raise ExclusionStopped()

        with patch.object(seal_wiring, 'apply_exclusion', side_effect=interrupt):
            self.assertIsNone(service.start())
        self.assertIsNone(approval_seal._service)
        self.assertIsNone(service.writer)
        self.assertEqual((root / store_layout._INCUMBENT).read_bytes(), original)

    def test_late_retirement_error_uninstalls_seal_and_allows_next_start(self):
        from relay_engine import api_service, approval_seal

        temporary = self.enterContext(tempfile.TemporaryDirectory(prefix='as-wf-', dir='/tmp'))
        root = Path(temporary).resolve() / 'store'
        receipt = admitted_store_fixture(root, P, project_name='seal').receipt
        seal = root.with_name('seal')
        first = api_service.ApiService(str(root), clock=lambda: 1, admission=receipt,
                                       seal_root=seal)
        self.addCleanup(first.stop)
        self.assertIsNotNone(first.start())
        wait_for_served(first, P)
        installed = approval_seal._installed()

        def fail_runtime_withdrawal():
            self.assertIsNone(first.writer)
            self.assertIs(approval_seal._installed(), installed)
            raise OSError('fixture late retirement error')

        with patch.object(first, '_withdraw_runtime', side_effect=fail_runtime_withdrawal):
            with self.assertRaisesRegex(OSError, '^fixture late retirement error$'):
                first.stop()
        self.assertIsNone(approval_seal._service)
        self.assertIsNone(first._seal_install)
        first.stop()

        second = api_service.ApiService(str(root), clock=lambda: 2,
                                        admission=first._retired_admission, seal_root=seal)
        self.addCleanup(second.stop)
        self.assertIsNotNone(second.start())
        wait_for_served(second, P)
        self.assertIsNot(approval_seal._installed(), installed)

    def test_unsettled_writer_keeps_seal_installed(self):
        from relay_engine import api_service, approval_seal

        temporary = self.enterContext(tempfile.TemporaryDirectory(prefix='as-wu-', dir='/tmp'))
        root = Path(temporary).resolve() / 'store'
        receipt = admitted_store_fixture(root, P, project_name='seal').receipt
        service = api_service.ApiService(str(root), clock=lambda: 1, admission=receipt,
                                         seal_root=root.with_name('seal'))
        self.addCleanup(service.stop)
        self.assertIsNotNone(service.start())
        wait_for_served(service, P)
        installed = approval_seal._installed()
        with patch.object(service.writer, 'settle_private_io', return_value=False):
            with self.assertRaisesRegex(OSError, '^store retirement incomplete$'):
                service.stop()
        self.assertIs(approval_seal._installed(), installed)
        service.stop()
        self.assertIsNone(approval_seal._service)

    def test_seal_uninstalls_after_writer_settlement(self):
        from relay_engine import api_service, approval_seal

        for method in ('settle_private_io', 'settle_service_stop'):
            with self.subTest(method=method), ExitStack() as cleanup:
                temporary = cleanup.enter_context(
                    tempfile.TemporaryDirectory(prefix='as-ws-', dir='/tmp'))
                root = Path(temporary).resolve() / 'store'
                receipt = admitted_store_fixture(root, P, project_name='seal').receipt
                service = api_service.ApiService(str(root), clock=lambda: 1, admission=receipt,
                                                 seal_root=root.with_name('seal'))
                cleanup.callback(service.stop)
                if method == 'settle_service_stop':
                    service.arm_foreground()
                self.assertIsNotNone(service.start())
                wait_for_served(service, P)
                installed = approval_seal._installed()
                observations = []
                real_settle = getattr(service.writer, method)

                def settle(argument):
                    observations.append(approval_seal._service)
                    return real_settle(argument)

                with patch.object(service.writer, method, side_effect=settle):
                    service.stop()
                self.assertEqual(observations, [installed])
                self.assertIsNone(approval_seal._service)
