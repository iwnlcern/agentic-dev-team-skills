"""S16 project creation through the service writer."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, contextmanager, nullcontext
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock

from relay_engine import api_service, api_writer, approval_seal, store_create, store_layout, store_steps, submit
from relay_engine.tests import test_api_service as service_tests
from relay_engine.tests import test_api_writer as writer_tests


P = writer_tests.P
NAME = 'creation-request'
NOW = 1000


def creation_seal(base):
    return approval_seal.install_for_root(
        (base / 'create-seal').resolve(), clock_ms=lambda: NOW, report=lambda _: None)


class _CreationService(api_service.ApiService):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.creation_scope = ExitStack()

    def stop(self, *, exit_status=None):
        try:
            return super().stop(exit_status=exit_status)
        finally:
            self.creation_scope.close()


class CreateRequestTests(writer_tests.ProjectWriterFixture):
    def start_writer(self, **kwargs):
        self.enterContext(creation_seal(self.root.parent))
        writer = api_writer.StoreWriter(self.root, runtime_instance_id='s16')
        self.addCleanup(writer.close)
        writer.start(mode='service', **kwargs)
        return writer, writer.wait_started()

    def create(self, port, name=NAME):
        request = getattr(port, 'request_project_create', None)
        self.assertTrue(callable(request), 'StorePort.request_project_create is missing')
        return request(name, NOW)

    def assert_answer(self, result, project, outcome, answer):
        self.assertIsInstance(result, api_writer.CreateAnswer)
        self.assertEqual((result.project_id, result.outcome, result.answer),
                         (project, outcome, answer))

    def assert_job_admitted(self, writer, project, *, root=None):
        root = self.root if root is None else root
        files = frozenset({str(store_layout.ledger_path(root, project).absolute())})
        self.assertTrue(writer.submit(project, writer_tests.Job(self.success, files)).commit)

    def guarded_service(self, *, project_join=None, before_joins=None, seed=None,
                        with_seal=True, scope=None):
        scratch = tempfile.TemporaryDirectory(prefix='s16-', dir='/tmp')
        self.addCleanup(scratch.cleanup)
        base = Path(scratch.name)
        root = base / 'store'
        (base / 'xdg').mkdir(mode=0o700)
        env = mock.patch.dict(os.environ, {'HOME': str(base), 'TMPDIR': str(base),
                                           'XDG_RUNTIME_DIR': str(base / 'xdg')})
        env.start()
        self.addCleanup(env.stop)
        fixture = service_tests.admitted_store_fixture(root, P, project_name='first', seed=seed)
        service = self.creation_service(root, admission=fixture.receipt,
                                        project_join=project_join, with_seal=with_seal, scope=scope)
        if before_joins is None:
            service.start()
            service_tests.wait_for_served(service, P)
        else:
            with mock.patch.object(api_service.ingest, 'startup_callback', return_value=before_joins):
                service.start()
        self.assertIsNotNone(service._owned_arm)
        return root, service

    def creation_service(self, root, *, with_seal=True, scope=None, **kwargs):
        service = _CreationService(str(root), clock=lambda: NOW, **kwargs)
        (self.addCleanup if scope is None else scope.callback)(service.stop)
        if with_seal:
            service.creation_scope.enter_context(creation_seal(root.parent))
        return service

    def route(self, writer, name):
        return writer.read_catalogue(lambda c: c.execute(
            'SELECT project_id,state FROM project_routes WHERE name=?', (name,)).fetchone())

    def test_request_project_create_guarded_members(self):
        root, service = self.guarded_service()
        writer = service.writer
        catalogue = store_layout.catalogue_path(root)
        for suffix in ('-wal', '-shm'):
            self.assertTrue(catalogue.with_name(catalogue.name + suffix).exists())
        guard, arm = service._guard, service._owned_arm
        observe = guard.runtime_members

        self.assertTrue(hasattr(guard, 'runtime_create'), 'guard runtime_create is missing')
        make = guard.runtime_create
        created = []

        def materialize(armed, project, connection, *, on_failed_close):
            result = make(armed, project, connection, on_failed_close=on_failed_close)
            self.assertEqual(result, observe(arm, project, phase='initial'))
            created.append((project, result))
            return result

        with mock.patch.object(guard, 'runtime_create', side_effect=materialize):
            answer = self.create(writer)
        self.assert_answer(answer, answer.project_id, 'created', 'served')
        members = observe(arm, answer.project_id, phase='connected')
        self.assertEqual(created, [(answer.project_id, members)] * 2)
        self.assert_job_admitted(writer, answer.project_id, root=root)

    def test_request_project_create_resumes(self):
        root, service = self.guarded_service()
        writer = service.writer
        activate = store_layout.activate_project

        class Interrupted(Exception):
            pass

        for step in ('insert', 'activate'):
            with self.subTest(step=step):
                name = 'resume-' + step
                self.assertTrue(hasattr(writer, '_submit_created'), 'private created turn is missing')
                submit_created = writer._submit_created

                def interrupted(job):
                    def body(conns):
                        job.run(conns)
                        raise Interrupted(step)
                    return submit_created(api_writer.DeclaredJob(job.declared, body))

                fault = (mock.patch.object(writer, '_submit_created', side_effect=interrupted)
                         if step == 'insert' else
                         mock.patch.object(store_layout, 'activate_project',
                                           side_effect=Interrupted(step)))
                with fault, self.assertRaisesRegex(Interrupted, step):
                    self.create(writer, name)
                project, state = tuple(self.route(writer, name))
                self.assertEqual(state, 'creating')
                with closing(store_layout._immutable_incumbent_read(
                        store_layout.ledger_path(root, project))) as ledger:
                    rows = ledger.execute('SELECT id FROM projects').fetchall()
                    self.assertEqual(rows, [] if step == 'insert' else [(project,)])
                self.assertIs(store_layout.activate_project, activate)
                answer = self.create(writer, name)
                self.assert_answer(answer, project, 'resumed', 'served')

    def _creating_route(self, root):
        project = writer_tests.Q
        with closing(store_layout.open_catalogue(root)) as catalogue, catalogue:
            store_layout.reserve_project(catalogue, project, NAME, NOW)
        return project, store_layout.ledger_path(root, project)

    def _kill_during_ledger_open(self, path, journal):
        path.parent.mkdir(mode=0o700)
        path.touch(mode=0o600)
        # The join ledger-open hooks do not run in the private created turn.
        # Position a real child at the corresponding SQLite open boundary.
        child = r'''
from contextlib import closing
from pathlib import Path
import os, sqlite3, sys, time
from relay_engine import schema, store_layout

path, mode, ready = Path(sys.argv[1]), sys.argv[2], Path(sys.argv[3])

def park():
    ready.touch()
    while True:
        time.sleep(1)

class AtSchemaWrite(sqlite3.Connection):
    def execute(self, sql, parameters=()):
        cursor = super().execute(sql, parameters)
        if mode == 'rollback' and sql.startswith('INSERT INTO schema_version'):
            park()
        return cursor

os.umask(0o077)
with closing(sqlite3.connect(path.as_uri() + '?mode=rw', uri=True,
                            factory=AtSchemaWrite)) as connection:
    connection.execute('PRAGMA cache_size=2').close()
    schema.init_v3(connection)
    assert mode == 'wal'
    store_layout._configure(connection)
    connection.execute('BEGIN IMMEDIATE').close()
    connection.execute('CREATE TABLE scratch_wal (data BLOB)').close()
    connection.execute('INSERT INTO scratch_wal VALUES (zeroblob(131072))').close()
    park()
'''
        ready = path.parent.parent.parent / 'erratum-7-child-ready'
        with subprocess.Popen([sys.executable, '-B', '-c', child, str(path), journal,
                               str(ready)], stderr=subprocess.PIPE) as process:
            try:
                ends = time.monotonic() + 30
                while not ready.exists() and process.poll() is None and time.monotonic() < ends:
                    time.sleep(0.01)
                if not ready.exists():
                    if process.poll() is None:
                        process.kill()
                    _, stderr = process.communicate(timeout=5)
                    self.fail(f'child did not reach the {journal} write boundary: {stderr!r}')
                process.kill()
                process.wait(timeout=5)
                self.assertEqual(process.returncode, -signal.SIGKILL)
            finally:
                if process.poll() is None:
                    process.kill()
        sidecar = path.with_name(path.name + ('-wal' if journal == 'wal' else '-journal'))
        self.assertGreater(sidecar.stat().st_size, 0)
        if journal == 'rollback':
            self.assertEqual(sidecar.read_bytes()[:8], bytes.fromhex('d9d505f920a163d7'))

    def _assert_resume_after_hard_kill(self, journal):
        def seed(root):
            nonlocal project, path
            project, path = self._creating_route(root)
            self._kill_during_ledger_open(path, journal)

        project = path = None
        _, service = self.guarded_service(seed=seed)
        writer = service.writer
        materialize = service._guard.runtime_create
        settled = []

        def before_created_open(*args, **kwargs):
            members = materialize(*args, **kwargs)
            for suffix in ('-journal', '-wal', '-shm'):
                self.assertFalse(path.with_name(path.name + suffix).exists(), suffix)
            settled.append(project)
            return members

        with mock.patch.object(service._guard, 'runtime_create', side_effect=before_created_open):
            answer = self.create(writer)
        self.assert_answer(answer, project, 'resumed', 'served')
        self.assertEqual(settled, [project, project])
        with closing(store_layout._immutable_incumbent_read(path)) as ledger:
            self.assertEqual(ledger.execute('SELECT id FROM projects').fetchall(), [(project,)])

    def test_request_project_create_resumes_after_hard_kill(self):
        self._assert_resume_after_hard_kill('wal')

    def test_request_project_create_resumes_after_hot_rollback_journal(self):
        self._assert_resume_after_hard_kill('rollback')

    def test_runtime_create_settle_close_failure_fences(self):
        for handoff_fails in (False, True):
            with self.subTest(handoff_fails=handoff_fails), ExitStack() as scope:
                self._assert_settle_close_failure_fences(handoff_fails, scope)

    def _assert_settle_close_failure_fences(self, handoff_fails, scope):
        root, service = self.guarded_service(scope=scope)
        writer = service.writer
        project, path = self._creating_route(root)
        self._kill_during_ledger_open(path, 'wal')
        real_connect = sqlite3.connect
        failure = sqlite3.OperationalError('settle close fault')
        opened, errors = [], []
        materialize = service._guard.runtime_create

        def record_faults(*args, **kwargs):
            try:
                return materialize(*args, **kwargs)
            except store_layout.LayoutFault as error:
                errors.append(error)
                raise

        class UncloseableOnce(sqlite3.Connection):
            fail_close = True

            def close(self):
                if self.fail_close:
                    self.fail_close = False
                    raise failure
                return super().close()

        # ApiService resolves the root, including macOS /tmp -> /private/tmp.
        settling_uri = path.resolve().as_uri() + '?mode=rw'

        def connect(database, *args, **kwargs):
            if str(database) == settling_uri:
                kwargs['factory'] = UncloseableOnce
                kwargs['check_same_thread'] = False
                conn = real_connect(database, *args, **kwargs)
                opened.append(conn)
                return conn
            return real_connect(database, *args, **kwargs)

        handoff = (mock.patch.object(writer, '_guarded_failed_close',
                                     side_effect=RuntimeError('settle handoff fault'))
                   if handoff_fails else nullcontext())
        try:
            with (mock.patch.object(store_layout.sqlite3, 'connect', side_effect=connect),
                  mock.patch.object(service._guard, 'runtime_create', side_effect=record_faults),
                  handoff):
                self.assert_answer(self.create(writer), project, 'resumed', 'refused')
                self.assertEqual(len(opened), 1)
                self.assertEqual(errors[0].cause, 'member-changed')
                self.assertIs(errors[0].__cause__, failure)
                if handoff_fails:
                    self.assertIn((str(path.resolve()), opened[0], failure),
                                  store_layout._UNOWNED_CLOSES)
                    self.assertIn('failed-close handoff raised: RuntimeError', errors[0].__notes__)
                    self.assertIn('settling close failed: OperationalError', errors[0].__notes__)
                else:
                    self.assertIn(opened[0], writer._failed_closes)
                    self.assertIs(writer._rollback_errors[project], failure)
                if handoff_fails:
                    self.assert_answer(self.create(writer), project, 'resumed', 'refused')
                else:
                    with self.assertRaises(api_writer.UndeclaredFile):
                        self.create(writer)
                self.assertEqual(len(opened), 1)
                self.assertEqual([error.cause for error in errors],
                                 ['member-changed', 'close-unresolved'] if handoff_fails
                                 else ['member-changed'])
        finally:
            # This disposable connection is intentionally retained by the
            # writer. Release it only after checking both custody and the fence.
            for conn in opened:
                sqlite3.Connection.close(conn)
                with writer._lock:
                    if conn in writer._failed_closes:
                        writer._failed_closes.remove(conn)
                store_layout._UNOWNED_CLOSES[:] = [
                    entry for entry in store_layout._UNOWNED_CLOSES if entry[1] is not conn]

    @contextmanager
    def _fault_create_admission(self, writer, guard, *, fail_at):
        pragma, row, admit = store_layout._pragma, store_layout._row, guard._runtime_create_admission
        connection = writer._catalogue
        calls, faults = [], []
        failure = sqlite3.OperationalError(f'admission {fail_at} fault')
        in_admission = False

        def admission(*args):
            nonlocal in_admission
            in_admission = True
            try:
                return admit(*args)
            except store_layout.LayoutFault as error:
                faults.append(error)
                raise
            finally:
                in_admission = False

        def fail_pragma(conn, statement):
            if in_admission and conn is connection:
                calls.append(statement)
                if statement == fail_at:
                    raise failure
            return pragma(conn, statement)

        def refuse(conn, query, *args):
            if (fail_at == 'ROLLBACK' and in_admission and conn is connection
                    and query.startswith('SELECT store_id FROM catalogue_identity')):
                raise store_layout.LayoutFault('member-unproved')
            return row(conn, query, *args)

        with (mock.patch.object(store_layout, '_pragma', side_effect=fail_pragma),
              mock.patch.object(store_layout, '_row', side_effect=refuse),
              mock.patch.object(guard, '_runtime_create_admission', side_effect=admission)):
            yield calls, faults, failure

    def test_runtime_create_admission_begin_failure(self):
        root, service = self.guarded_service()
        writer = service.writer
        project, path = self._creating_route(root)
        with self._fault_create_admission(writer, service._guard, fail_at='BEGIN') as observed:
            self.assert_answer(self.create(writer), project, 'resumed', 'refused')
        calls, faults, failure = observed
        self.assertEqual(calls, ['BEGIN'])
        self.assertEqual([error.cause for error in faults], ['member-unproved'])
        self.assertIs(faults[0].__cause__, failure)
        self.assertFalse(path.exists())
        self.assertIsNotNone(writer._catalogue)

    def test_runtime_create_admission_rollback_failure(self):
        root, service = self.guarded_service()
        writer = service.writer
        project, path = self._creating_route(root)
        with self._fault_create_admission(writer, service._guard, fail_at='ROLLBACK') as observed:
            self.assert_answer(self.create(writer), project, 'resumed', 'refused')
        calls, faults, failure = observed
        self.assertEqual(calls, ['BEGIN', 'ROLLBACK'])
        self.assertEqual([error.cause for error in faults], ['catalogue-rollback-failed'])
        self.assertIs(faults[0].__cause__, failure)
        self.assertIn('member-unproved', ' '.join(faults[0].__notes__))
        self.assertFalse(path.exists())
        self.assertIsNone(writer._catalogue)
        self.assertNotIn('catalogue', writer._bindings)

    def test_request_project_create_guarded_refusals(self):
        for kind in ('hold', 'store', 'project', 'job'):
            with self.subTest(kind=kind), ExitStack() as scope:
                root, service = self.guarded_service(scope=scope)
                writer = service.writer
                project = writer_tests.Q
                holder = submit.new_uuid7(NOW)
                with closing(store_layout.open_catalogue(root)) as conn, conn:
                    store_layout.reserve_project(conn, project, NAME, NOW,
                                                 held_by_job=holder if kind == 'job' else None)
                    if kind == 'hold':
                        store_layout.take_holds(conn, holder, 'cutover',
                                                [store_layout.project_scope(P)], NOW)
                    elif kind in ('store', 'project'):
                        store_layout.record_stop(conn, kind, project if kind == 'project' else None,
                                                 's16-test')
                with mock.patch.object(writer, 'join_project', wraps=writer.join_project) as join:
                    result = self.create(writer)
                    join.assert_not_called()
                if kind == 'job':
                    self.assert_answer(result, None, None, 'project_held')
                else:
                    self.assert_answer(result, project, 'resumed',
                                       'held' if kind == 'hold' else 'stopped')
                self.assertFalse(store_layout.ledger_path(root, project).exists())

    def test_request_project_create_stop_during_insert(self):
        root, service = self.guarded_service()
        writer = service.writer
        self.assertTrue(hasattr(writer, '_submit_created'), 'private created turn is missing')
        enter, release = threading.Event(), threading.Event()
        original = writer._submit_created

        def gate(job):
            enter.set()
            if not release.wait(5):
                raise AssertionError('insert did not receive stop release')
            return original(job)

        with mock.patch.object(writer, '_submit_created', side_effect=gate), \
             ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(self.create, writer)
            try:
                self.assertTrue(enter.wait(5))
                project, state = tuple(self.route(writer, NAME))
                self.assertEqual(state, 'creating')
                with writer._lock:
                    writer._request_close()
            finally:
                release.set()
            self.assert_answer(future.result(5), project, 'created', 'stopped')
        service.stop()
        resumed = self.creation_service(root, admission=service._retired_admission)
        resumed.start()
        self.assert_answer(self.create(resumed.writer), project, 'resumed', 'served')

    def test_request_project_create_timeout_then_completes(self):
        writer, _ = self.start_writer()
        enter, release, joined = (threading.Event() for _ in range(3))
        real_create, real_join = store_create.create_project, writer.join_project
        result = []

        def gate(*args, **kwargs):
            enter.set()
            if not release.wait(5):
                raise AssertionError('creation gate did not release')
            return real_create(*args, **kwargs)

        def join(project):
            ticket = real_join(project)
            result.append((project, ticket))
            joined.set()
            return ticket

        with mock.patch.object(store_create, 'create_project', side_effect=gate), \
             mock.patch.object(writer, 'join_project', side_effect=join), \
             mock.patch.object(api_writer, 'CREATE_WAIT_S', 0.2, create=True):
            try:
                self.assert_answer(self.create(writer), None, None, 'timeout')
                self.assertTrue(enter.wait(5))
                self.assertFalse(joined.is_set())
            finally:
                release.set()
            self.assertTrue(joined.wait(5))
            project, ticket = result[0]
            self.assertEqual(ticket.wait(time.monotonic() + 5).state, 'served')
            self.assert_job_admitted(writer, project)

    def test_request_project_create_same_name_ordered(self):
        writer, _ = self.start_writer()
        first_running, release, second_call = (threading.Event() for _ in range(3))
        real_create = store_create.create_project

        def gate(*args, **kwargs):
            if not first_running.is_set():
                first_running.set()
                if not release.wait(5):
                    raise AssertionError('first creation did not receive release')
            return real_create(*args, **kwargs)

        def second():
            second_call.set()
            return self.create(writer)

        with mock.patch.object(store_create, 'create_project', side_effect=gate), \
             ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(self.create, writer)
            try:
                if first.done():
                    first.result()
                self.assertTrue(first_running.wait(5))
                later = pool.submit(second)
                self.assertTrue(second_call.wait(5))
            finally:
                release.set()
            initial = first.result(5)
            self.assert_answer(initial, initial.project_id, 'created', 'served')
            self.assert_answer(later.result(5), initial.project_id, 'active', 'served')
        self.assertEqual(tuple(self.route(writer, NAME)), (initial.project_id, 'active'))

    def assert_created_shape_refused_at_admission(self, writer, project, body):
        declared = store_steps.Declared
        # A later missing-route refusal must not mask admission of a malformed turn.
        with mock.patch.object(writer, '_run_created_turn',
                               side_effect=AssertionError('malformed declaration reached the created turn')):
            for shape in (declared('read', {project: 'written'}),
                          declared('read', {project: 'read'}),
                          declared(None, {project: 'created'})):
                with self.subTest(shape=shape), self.assertRaises(api_writer.UndeclaredFile):
                    writer._submit_created(api_writer.DeclaredJob(shape, body))

    def test_created_turn_admission(self):
        writer, _ = self.start_writer()
        self.assertEqual(writer.join_project(P).wait(time.monotonic() + 5).state, 'served')
        body = mock.Mock(side_effect=AssertionError('refused job ran'))
        other = writer_tests.Q
        declared = store_steps.Declared
        with self.assertRaises(api_writer.UndeclaredFile):
            writer.submit_declared(api_writer.DeclaredJob(declared('read', {other: 'created'}), body))
        self.assertTrue(hasattr(writer, '_submit_created'), 'private created turn is missing')
        for shape in (declared('read', {P: 'created'}),
                      declared('read', {other: 'created'}),
                      declared('written', {other: 'created'}),
                      declared('read', {P: 'written', other: 'created'}),
                      declared('read', {P: 'created', other: 'created'})):
            with self.subTest(shape=shape), self.assertRaises(api_writer.UndeclaredFile):
                writer._submit_created(api_writer.DeclaredJob(shape, body))
        self.assert_created_shape_refused_at_admission(writer, other, body)
        body.assert_not_called()
        self.assertFalse(store_layout.ledger_path(self.root, other).exists())

    def test_created_turn_admission_guarded(self):
        root, service = self.guarded_service()
        writer, other = service.writer, writer_tests.Q
        declared = store_steps.Declared
        existing = store_layout.ledger_path(root, P)
        before = existing.stat()
        body = mock.Mock(side_effect=AssertionError('refused job ran'))
        for shape in (declared('read', {P: 'created'}),
                      declared('written', {other: 'created'}),
                      declared('read', {other: 'created', P: 'written'}),
                      declared('read', {other: 'created', P: 'created'})):
            with self.subTest(shape=shape), self.assertRaises(api_writer.UndeclaredFile):
                writer._submit_created(api_writer.DeclaredJob(shape, body))
        self.assert_created_shape_refused_at_admission(writer, other, body)
        after = existing.stat()
        self.assertEqual((after.st_dev, after.st_ino), (before.st_dev, before.st_ino))
        with closing(store_layout.open_catalogue(root)) as conn, conn:
            store_layout.reserve_project(conn, other, NAME, NOW)
            store_layout.activate_project(conn, other)
        with self.assertRaises(store_layout.LayoutFault) as fault:
            writer._submit_created(api_writer.DeclaredJob(declared('read', {other: 'created'}), body))
        self.assertEqual(fault.exception.cause, 'member-unproved')
        body.assert_not_called()
        self.assertFalse(store_layout.ledger_path(root, other).exists())

    def test_request_project_create_timeout_then_completes_guarded(self):
        root, service = self.guarded_service()
        writer = service.writer
        enter, release, delivered = (threading.Event() for _ in range(3))
        real_create, real_join = store_create.create_project, writer.join_project
        real_publish = api_writer._CreateReply.publish
        finished = []
        tickets = []

        def gate(*args, **kwargs):
            enter.set()
            self.assertTrue(release.wait(5), 'creation gate did not release')
            return real_create(*args, **kwargs)

        def join(project):
            ticket = real_join(project)
            tickets.append((project, ticket))
            return ticket

        def publish(reply, **kwargs):
            real_publish(reply, **kwargs)
            if kwargs.get('answer') is not None or kwargs.get('error') is not None:
                finished.append(reply)
                delivered.set()

        with mock.patch.object(store_create, 'create_project', side_effect=gate), \
             mock.patch.object(writer, 'join_project', side_effect=join), \
             mock.patch.object(api_writer._CreateReply, 'publish', autospec=True, side_effect=publish), \
             mock.patch.object(api_writer, 'CREATE_WAIT_S', 0.25):
            try:
                self.assert_answer(self.create(writer), None, None, 'timeout')
                self.assertTrue(enter.wait(5))
                self.assertEqual(tickets, [])
            finally:
                release.set()
            self.assertTrue(delivered.wait(5), 'creation did not finish')
            self.assertEqual(len(tickets), 1)
            project, ticket = tickets[0]
            self.assertEqual(ticket.wait(time.monotonic() + 5).state, 'served')
            self.assert_job_admitted(writer, project, root=root)
            self.assertIsNone(finished[0].creation, 'receipt accepted a late creation')
            self.assertIsNone(finished[0].answer, 'receipt accepted a late answer')
            self.assertIsNone(finished[0].error)

    def test_request_project_create_same_name_ordered_guarded(self):
        _, service = self.guarded_service()
        writer = service.writer
        first_running, release, second_waiting = (threading.Event() for _ in range(3))
        real_create, real_wait = store_create.create_project, api_writer._CreateReply.wait
        second_ident = []
        started = []

        def gate(*args, **kwargs):
            started.append(args[1])
            if not first_running.is_set():
                first_running.set()
                self.assertTrue(release.wait(5), 'first creation did not receive release')
            return real_create(*args, **kwargs)

        def second():
            second_ident.append(threading.get_ident())
            return self.create(writer)

        def wait(reply):
            if second_ident and threading.get_ident() == second_ident[0]:
                second_waiting.set()
            return real_wait(reply)

        with mock.patch.object(store_create, 'create_project', side_effect=gate), \
             mock.patch.object(api_writer._CreateReply, 'wait', autospec=True, side_effect=wait), \
             ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(self.create, writer)
            try:
                self.assertTrue(first_running.wait(5))
                jobs, _ = writer._creation_lane
                later = pool.submit(second)
                self.assertTrue(second_waiting.wait(5))
                self.assertEqual(jobs.qsize(), 1, 'second request did not queue on the first lane')
                self.assertEqual(started, [NAME])
            finally:
                release.set()
            initial = first.result(5)
            self.assert_answer(initial, initial.project_id, 'created', 'served')
            self.assert_answer(later.result(5), initial.project_id, 'active', 'served')
        self.assertEqual(tuple(self.route(writer, NAME)), (initial.project_id, 'active'))

    def test_request_project_create_queued_at_close_answers_stopped(self):
        second_name = NAME + '-queued'
        real_create, real_wait = store_create.create_project, api_writer._CreateReply.wait
        for admitted in (False, True):
            with self.subTest(admitted_before_close=admitted), ExitStack() as scope:
                root, service = self.guarded_service(scope=scope)
                writer = service.writer
                entered, release, posted, second_entered, second_release = (
                    threading.Event() for _ in range(5))
                second_ident = []

                def gate(turns, name, **kwargs):
                    if name == NAME:
                        entered.set()
                        self.assertTrue(release.wait(5))
                    elif name == second_name:
                        second_entered.set()
                        self.assertTrue(second_release.wait(5))
                    return real_create(turns, name, **kwargs)

                def second():
                    second_ident.append(threading.get_ident())
                    return self.create(writer, second_name)

                def wait(reply):
                    if second_ident and threading.get_ident() == second_ident[0]:
                        posted.set()
                    return real_wait(reply)

                with mock.patch.object(store_create, 'create_project', side_effect=gate), \
                     mock.patch.object(api_writer._CreateReply, 'wait', autospec=True, side_effect=wait), \
                     ThreadPoolExecutor(max_workers=2) as pool:
                    first = pool.submit(self.create, writer)
                    try:
                        self.assertTrue(entered.wait(5))
                        later = pool.submit(second)
                        self.assertTrue(posted.wait(5))
                        self.assertEqual(writer._creation_lane[0].qsize(), 1)
                        if admitted:
                            release.set()
                            self.assertTrue(second_entered.wait(5))
                        with writer._lock:
                            writer._request_close()
                    finally:
                        release.set()
                        second_release.set()
                    self.assert_answer(later.result(5), None, None, 'stopped')
                    first.result(5)
                    self.assertEqual(second_entered.is_set(), admitted)
                writer.close()
                with closing(store_layout._immutable_incumbent_read(
                        store_layout.catalogue_path(root))) as cat:
                    self.assertIsNone(cat.execute(
                        'SELECT project_id FROM project_routes WHERE name=?', (second_name,)).fetchone())

    def test_request_project_create_commit_unknown_answers_indeterminate(self):
        _, service = self.guarded_service()
        writer = service.writer
        self.addCleanup(writer.bind_service_owner, writer._holder, writer._epoch)
        writer.bind_service_owner(writer._holder, SimpleNamespace(attempt=None, admission_closed=False))
        submit_created = writer._submit_created
        observed = []

        def submit_with_deferred_violation(job):
            project, = job.declared.ledgers

            def insert(conns):
                outcome = job.run(conns)
                ledger = conns[project]
                ledger.execute('CREATE TABLE commit_parent (id INTEGER PRIMARY KEY)').close()
                ledger.execute(
                    'CREATE TABLE commit_child (parent INTEGER REFERENCES commit_parent(id) '
                    'DEFERRABLE INITIALLY DEFERRED)').close()
                ledger.execute('INSERT INTO commit_child VALUES (42)').close()
                return outcome

            outcome = submit_created(api_writer.DeclaredJob(job.declared, insert))
            observed.append(outcome)
            return outcome

        with mock.patch.object(writer, '_submit_created', side_effect=submit_with_deferred_violation), \
             mock.patch.object(writer, 'join_project', wraps=writer.join_project) as join:
            answer = self.create(writer)
            join.assert_not_called()
        project, state = tuple(self.route(writer, NAME))
        self.assertEqual(state, 'creating')
        self.assert_answer(answer, project, 'created', 'indeterminate')
        outcome, = observed
        self.assertEqual(outcome, api_writer.JobOutcome(False, outcome.value, True, 'commit_unknown'))
        self.assertIsInstance(outcome.value, sqlite3.IntegrityError)
        self.assertEqual(outcome.value.sqlite_errorname, 'SQLITE_CONSTRAINT_FOREIGNKEY')

    def test_created_turn_catalogue_is_read_only(self):
        root, service = self.guarded_service()
        writer, project = service.writer, writer_tests.Q
        with closing(store_layout.open_catalogue(root)) as conn, conn:
            store_layout.reserve_project(conn, project, NAME, NOW)
        with closing(store_layout.open_catalogue_readonly(root)) as conn:
            before = list(conn.iterdump())
        attempted = threading.Event()

        def body(conns):
            conns[project].execute('INSERT INTO projects (id, name, created_at) VALUES (?, ?, ?)',
                                   (project, NAME, NOW)).close()
            attempted.set()
            conns['catalogue'].execute('UPDATE project_routes SET name=? WHERE project_id=?',
                                       (NAME + '-changed', project)).close()
            return api_writer.JobOutcome(True, None)

        with self.assertRaisesRegex(sqlite3.OperationalError, 'readonly'):
            writer._submit_created(api_writer.DeclaredJob(
                store_steps.Declared('read', {project: 'created'}), body))
        self.assertTrue(attempted.is_set())
        with closing(store_layout._immutable_incumbent_read(
                store_layout.ledger_path(root, project))) as ledger:
            self.assertEqual(ledger.execute('SELECT id FROM projects').fetchall(), [])
        with closing(store_layout.open_catalogue_readonly(root)) as conn:
            self.assertEqual(list(conn.iterdump()), before)
        self.assertEqual(tuple(self.route(writer, NAME)), (project, 'creating'))

    def test_served_create_sets_first_pointer(self):
        root, service = self.guarded_service(with_seal=False)
        scratch_seal = (root.parent / 'create-seal').resolve()
        with approval_seal.install_for_root(scratch_seal, clock_ms=lambda: NOW,
                                            report=lambda _: None):
            answer = self.create(service.writer)
            project = answer.project_id
            self.assert_answer(answer, project, 'created', 'served')
            self.assertEqual(tuple(self.route(service.writer, NAME)), (project, 'active'))
            with closing(store_layout.open_ledger_readonly(root, project)) as ledger:
                chains = ledger.execute(
                    'SELECT chain_id, predecessor_chain_id FROM approval_chains WHERE project_id=?',
                    (project,)).fetchall()
            [(chain, predecessor)] = chains
            self.assertIsNone(predecessor)
            self.assertEqual(approval_seal.current_chain(project), chain)

    def test_served_create_without_seal_stays_creating(self):
        _, service = self.guarded_service(with_seal=False)
        writer = service.writer
        with mock.patch.object(writer, 'join_project', wraps=writer.join_project) as join:
            with self.assertRaisesRegex(RuntimeError, '^seal_not_installed$'):
                self.create(writer)
            project, state = tuple(self.route(writer, NAME))
            self.assertIsNotNone(project)
            self.assertEqual(state, 'creating')
            self.assertNotIn(project, writer.served_projects())
            join.assert_not_called()

    def test_request_project_create_serves(self):
        root, service = self.guarded_service()
        writer = service.writer
        with mock.patch.object(writer, 'join_project', wraps=writer.join_project) as join, \
             mock.patch.object(writer, 'open_project',
                               side_effect=AssertionError('creation must use join')):
            first = self.create(writer)
            project = first.project_id
            self.assertIsNotNone(project)
            self.assert_answer(first, project, 'created', 'served')
            self.assertIn(project, writer.served_projects())
            self.assert_job_admitted(writer, project, root=root)
            second = self.create(writer)
            self.assert_answer(second, project, 'active', 'served')
            self.assertEqual(join.call_args_list, [mock.call(project), mock.call(project)])
        routes = writer.read_catalogue(lambda conn: conn.execute(
            'SELECT project_id, state FROM project_routes WHERE name=?', (NAME,)).fetchall())
        self.assertEqual([tuple(row) for row in routes], [(project, 'active')])

    def test_request_project_create_held_name(self):
        project = writer_tests.Q

        def seed(root):
            with closing(store_layout.open_catalogue(root)) as conn, conn:
                store_layout.reserve_project(conn, project, NAME, NOW,
                                             held_by_job=submit.new_uuid7(NOW))

        root, service = self.guarded_service(seed=seed)
        writer = service.writer
        with mock.patch.object(writer, 'join_project', wraps=writer.join_project) as join:
            self.assert_answer(self.create(writer), None, None, 'project_held')
            join.assert_not_called()
        self.assertFalse(store_layout.ledger_path(root, project).parent.exists())

    def test_request_project_create_join_answers(self):
        case = None

        def callback(_, project):
            if case == 'held':
                raise api_writer.ProjectHeld(project, 'other', 'test_hold')
            if case == 'refused':
                raise RuntimeError('test join error')

        root, service = self.guarded_service(project_join=callback)
        writer = service.writer
        real_join = writer.join_project

        def join(project):
            if case == 'not_served':
                with writer._lock:
                    writer._project_admission[project] = 'starting'
            elif case == 'stopped':
                with closing(store_layout.open_catalogue(root)) as conn, conn:
                    store_layout.record_stop(conn, 'store', None, self.principal)
            return real_join(project)

        with mock.patch.object(writer, 'join_project', side_effect=join):
            for case in ('held', 'refused', 'not_served', 'stopped'):
                with self.subTest(answer=case):
                    answer = self.create(writer, 'creation-' + case.replace('_', '-'))
                    self.assertIsNotNone(answer.project_id)
                    self.assert_answer(answer, answer.project_id, 'created', case)
                    self.assert_unavailable(
                        lambda: self.assert_job_admitted(writer, answer.project_id, root=root),
                        'project_not_served')

    def test_request_project_create_admission_race(self):
        for state in ('stopping', 'starting', 'closed', 'open'):
            with self.subTest(state=state), ExitStack() as scope:
                root, service = self.guarded_service(scope=scope)
                writer = service.writer
                name = 'race-' + state
                initial = self.create(writer, name)
                project = initial.project_id
                self.assert_answer(initial, project, 'created', 'served')
                arrived, release = threading.Event(), threading.Event()
                real_join = writer.join_project

                def paused_join(project_id):
                    ticket = real_join(project_id)
                    self.assertEqual(ticket.wait(time.monotonic()).state, 'served')
                    arrived.set()
                    self.assertTrue(release.wait(4))
                    return ticket

                try:
                    with mock.patch.object(writer, 'join_project', side_effect=paused_join), \
                         ThreadPoolExecutor(max_workers=1) as pool:
                        future = pool.submit(self.create, writer, name)
                        try:
                            self.assertTrue(arrived.wait(4))
                            # Hold the original ledger-served observation while
                            # varying only the admission or writer-close gate.
                            with writer._lock:
                                self.assertIn(project, writer._served)
                                if state == 'closed':
                                    writer._closed = True
                                elif state != 'open':
                                    writer._project_admission[project] = state
                            release.set()
                            expected = 'served' if state == 'open' else 'not_served'
                            self.assert_answer(future.result(4), project, 'active', expected)
                            if state == 'open':
                                self.assert_job_admitted(writer, project, root=root)
                            else:
                                reason = 'closed' if state == 'closed' else 'project_not_served'
                                self.assert_unavailable(
                                    lambda: self.assert_job_admitted(writer, project, root=root), reason)
                        finally:
                            with writer._lock:
                                if state == 'closed':
                                    writer._closed = False
                            release.set()
                finally:
                    service.stop()

    def test_request_project_create_timeout(self):
        entered, decided, release = (threading.Event() for _ in range(3))

        def hold_join(_port, project):
            if project == P:
                return
            entered.set()
            self.assertTrue(release.wait(30))

        _, service = self.guarded_service(project_join=hold_join)
        writer = service.writer
        wait = api_writer._CreateReply.wait
        publish = api_writer._CreateReply.publish
        await_join = api_writer.JoinTicket._await_creation_join

        def at_join(ticket):
            decided.set()
            return await_join(ticket)

        def observe_reply(reply, **kwargs):
            publish(reply, **kwargs)
            if kwargs.get('answer') is not None or kwargs.get('error') is not None:
                decided.set()

        def expire_at_held_join(reply):
            self.assertTrue(entered.wait(10), 'creation did not reach the join hook')
            self.assertTrue(decided.wait(10), 'writer neither waited for join nor answered')
            # Exercise the actual timeout reply with creation already published.
            # No filesystem or join-start latency is part of the caller's deadline here.
            with reply.condition:
                reply.deadline = time.monotonic()
            return wait(reply)

        try:
            with mock.patch.object(api_writer, 'CREATE_WAIT_S', 30), \
                 mock.patch.object(api_writer._CreateReply, 'wait',
                                   autospec=True, side_effect=expire_at_held_join), \
                 mock.patch.object(api_writer._CreateReply, 'publish',
                                   autospec=True, side_effect=observe_reply), \
                 mock.patch.object(api_writer.JoinTicket, '_await_creation_join',
                                   autospec=True, side_effect=at_join):
                answer = self.create(writer)
            project = answer.project_id
            self.assertIsNotNone(project)
            self.assert_answer(answer, project, 'created', 'timeout')
        finally:
            release.set()
        self.assertEqual(writer.join_project(project).wait(time.monotonic() + 4).state, 'served')
        self.assert_answer(self.create(writer), project, 'active', 'served')

    def test_request_project_create_refusals(self):
        from_ingest = []

        def hold_start(port):
            try:
                self.create(port)
            except (api_writer.WriterUnavailable, AssertionError) as error:
                from_ingest.append(error)
            raise ValueError('hold the public port')

        _, held_service = self.guarded_service(before_joins=hold_start)
        held_writer = held_service.writer
        start = held_writer.wait_started()
        with mock.patch.object(held_writer, 'join_project') as held_join:
            self.assertEqual(start.state, 'held')
            self.assertEqual(len(from_ingest), 1)
            self.assertIsInstance(from_ingest[0], api_writer.WriterUnavailable)
            self.assertEqual(from_ingest[0].reason, 'store_held')
            self.assert_unavailable(lambda: self.create(start.port), 'store_held')
            held_join.assert_not_called()
        held_service.stop()

        _, service = self.guarded_service()
        writer = service.writer
        fault = api_writer._FaultedPort('catalogue_faulted', RuntimeError('fixture fault'))
        with mock.patch.object(writer, 'join_project') as join, \
             mock.patch.object(store_create, 'create_project') as create:
            self.assert_unavailable(lambda: self.create(fault), 'catalogue_faulted')
            with self.assertRaises(api_writer.NestedWriterJob):
                writer.read_catalogue(lambda _: self.create(writer))
            writer.close()
            self.assert_unavailable(lambda: self.create(writer), 'closed')
            join.assert_not_called()
            create.assert_not_called()


if __name__ == '__main__':
    unittest.main()
