"""Real-ledger sessions, occupant receipts and writer ordering through dispatch_api."""
import base64
from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
import dataclasses
from dataclasses import replace
import hashlib
import itertools
import json
from pathlib import Path
from queue import Queue
import re
import sqlite3
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from relay_engine.tests.writer_support import serve_for_test
from relay_engine import api_keys as keys, api_platform as platform, api_sessions as sessions
from relay_engine import api_protocol as p, api_schema, api_wire as w, api_writer as writer
from relay_engine import api_act, api_delivery, api_relay_reads, delivery_state, jcs, store_layout

P = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'
B = 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb'
C = 'cccccccc-cccc-4ccc-8ccc-cccccccccccc'
TOOLS = Path(__file__).resolve().parents[2]


class Job:
    def __init__(self, run, files):
        self.run = run
        self.files = files


def replace_on_connection(conn, seat_id, at_ms):
    conn.execute('UPDATE seat_occupants SET ended_at=? WHERE seat_id=? AND ended_at IS NULL',
                 (at_ms, seat_id)).close()
    conn.execute("UPDATE seats SET state='vacant' WHERE id=?", (seat_id,)).close()
    return keys.issue_occupant_key(conn, seat_id, at_ms)


def route_fixture_key(root, project_id, key_id, at_ms):
    with closing(store_layout.open_catalogue(root)) as catalogue, catalogue:
        store_layout.add_key_route(catalogue, key_id, project_id, at_ms)


def replace_occupant_for_test(root, project_id, seat_id, at_ms, *, routed=False):
    conn = store_layout.open_ledger(root, project_id)
    conn.isolation_level = None
    try:
        conn.execute('BEGIN IMMEDIATE').close()
        value = replace_on_connection(conn, seat_id, at_ms)
        conn.commit()
    finally:
        conn.close()
    if routed:
        route_fixture_key(root, project_id, value[0], at_ms)
    return value


class SessionValueTests(unittest.TestCase):
    @staticmethod
    def instances():
        binding = p.SeatBinding('project', 'team', 'seat', 'occupant', 'key', 'session', 1)
        return (binding, p.SessionRefusal('key_rejected', 'auth'),
                p.SessionOutcome({}, 'keep', None),
                sessions._SessionJob(None, binding.project_id, 'session.resume', {}, binding))

    def test_session_types_are_frozen(self):
        # Principals erratum 1 E3 names the exact supported-interpreter errors.
        non_field_error = (dataclasses.FrozenInstanceError
                           if sys.version_info >= (3, 14) else TypeError)
        for instance in self.instances():
            fields = dataclasses.fields(instance)
            field = fields[0].name
            original = tuple(getattr(instance, item.name) for item in fields)
            attempts = ((lambda: setattr(instance, field, object()), dataclasses.FrozenInstanceError),
                        (lambda: setattr(instance, 'extra', object()), non_field_error),
                        (lambda: delattr(instance, field), dataclasses.FrozenInstanceError),
                        (lambda: delattr(instance, 'extra'), non_field_error))
            with self.subTest(value_type=type(instance).__name__):
                for index, (attempt, error) in enumerate(attempts):
                    with self.subTest(attempt=index):
                        with self.assertRaises(error) as caught:
                            attempt()
                        self.assertIs(type(caught.exception), error)
                self.assertEqual(tuple(getattr(instance, item.name) for item in fields), original)
                self.assertFalse(hasattr(instance, 'extra'))
                # A test-local mutable slotted copy accepts the same assignment.
                mutable = dataclasses.make_dataclass('MutableCopy',
                    [(item.name, item.type) for item in fields], frozen=False, slots=True)
                control = mutable(*original)
                changed = object()
                setattr(control, field, changed)
                self.assertIs(getattr(control, field), changed)

    def test_session_types_keep_the_api_shape(self):
        for instance in self.instances():
            with self.subTest(value_type=type(instance).__name__):
                self.assertIn('__slots__', type(instance).__dict__)
                self.assertFalse(hasattr(instance, '__dict__'))
                fields = dataclasses.fields(instance)
                # A frozen copy without slots fails both shape conditions.
                unslotted = dataclasses.make_dataclass('UnslottedCopy',
                    [(item.name, item.type) for item in fields], frozen=True)
                control = unslotted(*(getattr(instance, item.name) for item in fields))
                self.assertNotIn('__slots__', unslotted.__dict__)
                self.assertTrue(hasattr(control, '__dict__'))


class SessionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / 'store'
        with closing(store_layout.open_catalogue(self.root, kind='isolated')) as catalogue, catalogue:
            store_layout.reserve_project(catalogue, P, 'test', 1)
            store_layout.activate_project(catalogue, P)
        conn = store_layout.open_ledger(self.root, P, create=True)
        try:
            conn.execute('INSERT INTO projects(id,name,created_at) VALUES (?,?,1)', (P, 'test')).close()
            conn.execute("INSERT INTO team_instances(id,project_id,name,level,opened_at,opened_by)"
                         " VALUES ('team',?,'test','pair',1,'operator')", (P,)).close()
            conn.commit()
        finally:
            conn.close()
        self.n = itertools.count(2000)
        self.seat_n = itertools.count()
        self.phase = None
        self.step = None
        self.worker_conn = None
        self.submitted = []
        self.returned = []
        self.raised = []
        self.multi_project = False
        self.scans = []
        self.unread = set()
        self.writer = writer.StoreWriter(self.root, runtime_instance_id="r1",
            phase_hook=lambda phase: self.phase(phase) if self.phase else None)
        self.writer.start()
        self.addCleanup(self.writer.close)
        serve_for_test(self.writer, P)
        owner = self
        class Probe:
            def ledger_file(self, project_id):
                return owner.writer.ledger_file(project_id)
            def read(self, project_id, fn):
                return owner.writer.read(project_id, fn)
            def read_catalogue(self, fn):
                return owner.writer.read_catalogue(fn)
            def read_declared(self, declared, fn):
                if not owner.multi_project:
                    owner.fail('single-project sign-in made a ledger read')
                (project_id,) = declared.ledgers
                owner.scans.append(project_id)
                if project_id in owner.unread:
                    raise writer.WriterUnavailable('project_not_served')
                return owner.writer.read_declared(declared, fn)
            def submit(self, project_id, job):
                owner.submitted.append((project_id, job.files))
                def run(conn):
                    owner.worker_conn = conn
                    return job.run(conn)
                try:
                    answer = owner.writer.submit(project_id, Job(run, job.files))
                except BaseException as exc:
                    owner.raised.append(exc)
                    raise
                owner.returned.append(answer)
                return answer
        self.service = sessions.SessionService(Probe(), lambda: next(self.n),
            step_hook=lambda phase: self.step(phase) if self.step else None)
        self.registry = platform.build_platform().registry
        artifact = api_schema.export_schema(self.registry, '3.0')
        self.runtime = p.RuntimeContext('store', 'isolated', 'runtime', '3.0.0', 'a' * 64,
                                       True, {'3.0': artifact})
        self.key = self.add_seat()
        self.reads = SimpleNamespace(inbox=lambda args: {
            **dict.fromkeys(('total', 'answered', 'unanswered', 'imported'), '0'),
            'truncated': 'false', 'rows': [],
        }, read=lambda args, binding: {
            'relay_id': args['relay_id'],
            'envelope': dict(handle='1', kind='SITREP', sender='operator', to=[], cc=[],
                             subject='', parent=None, parent_id=None, verdict=None, needs='none',
                             created_at='1', imported='true'),
            'body_base64': '', 'unopened': [], 'refs': [], 'findings': [],
        })
        port = platform.PlatformPort(self.service, None, self.reads, settings=None, delivery=None, provisioning=None)
        self.ports = dict.fromkeys(self.registry.handlers, port)

    def connection(self):
        return p.dispatch_api(p.initial_connection_state(),
            w.ApiRequest('1', 'protocol.connect', {'supported': {'min': '3.0', 'max': '3.0'}}),
            self.runtime, self.registry, self.ports).state

    def add_seat(self, project=P):
        seat = 'seat' + str(next(self.seat_n))
        conn = store_layout.open_ledger(self.root, project)
        try:
            conn.execute("INSERT INTO seats(id,team_instance_id,role,state) VALUES (?,'team',?,'vacant')",
                         (seat, seat)).close()
            key_id, secret = keys.issue_occupant_key(conn, seat, next(self.n))
            conn.commit()
        finally:
            conn.close()
        route_fixture_key(self.root, project, key_id, next(self.n))
        return {'seat': seat, 'key_id': key_id, 'key_secret': secret}

    def add_project(self, project):
        self.multi_project = True
        with closing(store_layout.open_ledger(self.root, project, create=True)) as conn, conn:
            conn.execute('INSERT INTO projects(id,name,created_at) VALUES (?,?,1)',
                         (project, project)).close()
            conn.execute("INSERT INTO team_instances(id,project_id,name,level,opened_at,opened_by)"
                         " VALUES ('team',?,?,'pair',1,'operator')",
                         (project, project)).close()
        with closing(store_layout.open_catalogue(self.root)) as cat, cat:
            store_layout.reserve_project(cat, project, project, 1)
            store_layout.activate_project(cat, project)
        serve_for_test(self.writer, project)
        return self.add_seat(project)

    def signing(self, key=None, *, operation_key='operation', session='shared', **changes):
        args = self.args(key, operation_key)
        args.update(host_session_id=session, **changes)
        return args

    def test_sign_in_refuses_open_session_in_another_project(self):
        first = self.success(self.call(args=self.signing()))
        b = self.add_project(B)
        result = self.refusal(self.call(args=self.signing(b)), 'session_open_on_other_seat')
        self.assertEqual(result.response['error']['cause'],
                         {'kind': 'session_open_on_other_seat',
                          'other_seat': 'test.' + self.key['seat'], 'other_project': P})
        self.assertEqual(first['session_state'], 'open')

    def test_sign_in_refused_past_unreadable_project(self):
        self.add_project(B)
        self.add_project(C)
        self.unread.update((C, B))
        outcome = self.refusal(self.call(args=self.signing()), 'project_unreadable')
        self.assertEqual(outcome.response['error'],
                         {'code': 'E_API_UNAVAILABLE', 'class': 'unavailable',
                          'cause': {'kind': 'project_unreadable', 'project_id': B},
                          'remedy': 'restore_expected_runtime'})
        self.assertEqual(self.submitted, [])

    def test_sign_in_refused_beside_unread_with_found_binding(self):
        self.success(self.call(args=self.signing()))
        self.add_project(B)
        c = self.add_project(C)
        self.unread.add(B)
        self.submitted.clear()
        for changes in ({}, {'key_secret': self.key['key_secret']}):
            outcome = self.refusal(self.call(args=self.signing(c, **changes)), 'project_unreadable')
            self.assertEqual(outcome.response['error']['cause']['project_id'], B)
        self.assertEqual(self.submitted, [])

    def test_sign_in_refuses_unbound_open_row(self):
        self.success(self.call(args=self.signing()))
        with closing(store_layout.open_ledger(self.root, P)) as conn, conn:
            conn.execute("UPDATE seats SET state='stood-down' WHERE id=?",
                         (self.key['seat'],)).close()
        c = self.add_project(C)
        outcome = self.refusal(self.call(args=self.signing(c)), 'session_open_on_other_seat')
        self.assertEqual(outcome.response['error']['cause'],
                         {'kind': 'session_open_on_other_seat',
                          'other_seat': 'test.' + self.key['seat'], 'other_project': P})

    def test_sign_in_refuses_multi_open(self):
        self.success(self.call(args=self.signing()))
        b = self.add_project(B)
        # Restore the multi-ledger starting state without using the sign-in gate.
        with closing(store_layout.open_ledger(self.root, B)) as conn, conn:
            conn.execute('BEGIN IMMEDIATE').close()
            sessions.record_session_step(conn, 'shared', 'codex', b['seat'], 3000)
        c = self.add_project(C)
        outcome = self.refusal(self.call(args=self.signing(c)), 'session_open_on_other_seat')
        self.assertEqual(outcome.response['error']['cause']['other_project'], P)
        self.assertEqual(outcome.response['error']['cause']['other_seat'], 'test.' + self.key['seat'])

    def test_sign_in_other_seat_refused_after_key_check(self):
        self.success(self.call(args=self.signing()))
        b = self.add_project(B)
        self.refusal(self.call(args=self.signing(b, key_secret=self.key['key_secret'])), 'key_rejected')
        self.refusal(self.call(args=self.signing(b)), 'session_open_on_other_seat')
        with closing(store_layout.open_ledger(self.root, B)) as conn, conn:
            conn.execute("UPDATE seats SET state='stood-down' WHERE id=?", (b['seat'],)).close()
        self.refusal(self.call(args=self.signing(b)), 'seat_stood_down')

    def test_sign_in_same_ledger_other_seat_refused(self):
        self.success(self.call(args=self.signing()))
        other = self.add_seat()
        refused = self.refusal(self.call(args=self.signing(other)), 'session_open_on_other_seat')
        expected = {'kind': 'session_open_on_other_seat',
                    'other_seat': 'test.' + self.key['seat'], 'other_project': P}
        self.assertEqual(refused.response['error']['cause'], expected)
        # Bypass only the pre-check. The open-host index must still refuse.
        check = sessions._same_project_open
        record = sessions.record_session_step

        def observe_index(*args, **kwargs):
            with self.assertRaises(sqlite3.IntegrityError) as violation:
                record(*args, **kwargs)
            raise violation.exception

        with (patch.object(sessions, '_same_project_open') as precheck,
              patch.object(sessions, 'record_session_step', side_effect=observe_index) as insert):
            def miss_first(*args):
                return None if precheck.call_count == 1 else check(*args)
            precheck.side_effect = miss_first
            refused = self.refusal(self.call(args=self.signing(other)), 'session_open_on_other_seat')
        insert.assert_called_once()
        self.assertEqual(precheck.call_count, 2)
        self.assertEqual(refused.response['error']['cause'], expected)

    def test_cross_seat_refusal_does_not_wake_but_committed_replacement_does(self):
        old = self.call(args=self.signing())
        self.success(old)
        other = self.add_seat()
        binding = old.state.binding
        delivery = delivery_state.DeliveryState(lambda: 1, lambda _connection: True)
        self.service.delivery_store_id = 'task5-delivery-test'
        delivery_state.install_state(self.service.delivery_store_id, delivery)
        self.addCleanup(delivery_state.remove_state, self.service.delivery_store_id)
        condition = delivery.condition(P)
        parked = threading.Event()
        seen = []
        wait = condition.wait
        notify = delivery_state.notify_session_ended

        def observe_wait(*args, **kwargs):
            parked.set()
            return wait(*args, **kwargs)

        def observe_notify(*args):
            # The job outcome is back, and observers can read committed bytes.
            ended_at = self.writer.read(P, lambda conn: sessions._session(conn, binding.session_id)['ended_at'])
            seen.append((args, self.returned[-1].commit, ended_at))
            return notify(*args)

        port = SimpleNamespace(delivery=api_delivery.DeliveryService(
            self.service.writer, lambda: 1, self.service.delivery_store_id))
        args = {'instance_id': 'instance', 'timeout_ms': '5000'}
        with (patch.object(condition, 'wait', side_effect=observe_wait) as wait_spy,
              patch.object(condition, 'notify_all', wraps=condition.notify_all) as wake,
              patch.object(delivery_state, 'notify_session_ended', side_effect=observe_notify) as notice,
              ThreadPoolExecutor(max_workers=1) as pool):
            pending = pool.submit(api_delivery._handle_wait, args, binding, port, connection_id='test')
            try:
                self.assertTrue(parked.wait(timeout=2))
                self.refusal(self.call(args=self.signing(other)), 'session_open_on_other_seat')
                notice.assert_not_called()
                wake.assert_not_called()
                self.assertFalse(pending.done())
                self.success(self.call(args=self.signing(session='replacement', operation_key='replacement')))
                self.assertEqual(pending.result(timeout=2).cause_kind, 'session_replaced')
                self.assertEqual(wait_spy.call_count, 1)
                wake.assert_called_once()
                notice.assert_called_once_with(self.service.delivery_store_id, P, binding.session_id)
                self.assertEqual(len(seen), 1)
                self.assertTrue(seen[0][1])
                self.assertIsNotNone(seen[0][2])
            finally:
                delivery.relay_admitted(P)

    def test_sign_ins_serialized_across_projects(self):
        b = self.add_project(B)
        first_scanned = threading.Event()
        release_first = threading.Event()
        second_checkpoint = Queue()
        states = [self.connection(), self.connection()]
        real_submit = self.service.writer.submit
        real_scan = api_act.scan
        lock = self.service.sign_in_lock

        class ObserveLock:
            def __enter__(self):
                if first_scanned.is_set():
                    second_checkpoint.put(('lock', lock.locked()))
                return lock.__enter__()

            def __exit__(self, *exc):
                return lock.__exit__(*exc)

        def scan(*args, **kwargs):
            result = real_scan(*args, **kwargs)
            if kwargs.get('exclude') == B:
                second_checkpoint.put(('scan', False))
            return result

        def submit(project, job):
            if project == P:
                # This is after the scan but before the writer receives the job.
                first_scanned.set()
                if not release_first.wait(timeout=10):
                    raise AssertionError('first sign-in was not released')
            return real_submit(project, job)

        with (patch.object(self.service, 'sign_in_lock', ObserveLock()),
              patch.object(self.service.writer, 'submit', side_effect=submit),
              patch.object(api_act, 'scan', side_effect=scan),
              ThreadPoolExecutor(max_workers=2) as pool):
            first = pool.submit(self.call, args=self.signing(), state=states[0])
            try:
                self.assertTrue(first_scanned.wait(timeout=5))
                second = pool.submit(self.call, args=self.signing(b), state=states[1])
                # Without the lock, let B finish writing before A's already-scanned job.
                checkpoint, held_at_b_arrival = second_checkpoint.get(timeout=5)
                if checkpoint == 'scan':
                    second.result(timeout=5)
            finally:
                release_first.set()
            responses = [f.result(timeout=5).response for f in (first, second)]
        self.assertTrue(held_at_b_arrival, 'sign-in lock did not cover submit when B arrived')
        self.assertEqual(sum('result' in response for response in responses), 1)
        (error,) = (response['error'] for response in responses if 'error' in response)
        self.assertEqual(error['cause']['kind'], 'session_open_on_other_seat')

    def test_sign_in_probe_outside_job(self):
        self.add_project(B)
        marked = []
        real_read = self.service.writer.read_declared
        real_submit = self.service.writer.submit

        def read(declared, fn):
            marked.append('scan starts')
            result = real_read(declared, fn)
            marked.append('scan ends')
            return result

        def submit(project, job):
            marked.append('sign-in submitted')
            return real_submit(project, job)

        self.phase = lambda name: marked.append(name)
        with (patch.object(self.service.writer, 'read_declared', side_effect=read),
              patch.object(self.service.writer, 'submit', side_effect=submit)):
            self.success(self.call(args=self.signing()))
        self.assertEqual(marked[0], 'scan starts')
        self.assertIn('dequeued', marked[:marked.index('scan ends')])
        self.assertLess(marked.index('scan ends'), marked.index('sign-in submitted'))
        self.assertIn('dequeued', marked[marked.index('sign-in submitted'):])
        self.assertEqual(len(self.submitted), 1)

    def test_sign_in_scan_deadline_stays_runtime_not_ready(self):
        self.add_project(B)
        with (patch.object(self.service, 'scan_clock', side_effect=(0, 10001)),
              patch.object(self.service.writer, 'read_declared') as read):
            outcome = self.refusal(self.call(args=self.signing()), 'runtime_not_ready')
        self.assertEqual(outcome.response['error']['cause'], {'kind': 'runtime_not_ready'})
        self.assertEqual(self.submitted, [])
        read.assert_not_called()

    def test_session_open_on_other_seat_wire(self):
        expected = {'code': 'E_API_CONFLICT', 'class': 'conflict',
                    'cause': {'kind': 'session_open_on_other_seat',
                              'other_seat': 'v3-platform.planner', 'other_project': 'p-1'},
                    'remedy': 'end_other_session_first'}
        self.assertEqual(p.api_error(self.registry, 'session_open_on_other_seat',
                                     other_seat='v3-platform.planner', other_project='p-1'), expected)
        for data in ({}, {'other_project': ''}):
            with self.assertRaisesRegex(ValueError, 'invalid_api_error'):
                p.api_error(self.registry, 'session_open_on_other_seat',
                            other_seat='v3-platform.planner', **data)

    def args(self, key=None, operation_key='operation', **changes):
        key = self.key if key is None else key
        return dict(key_id=key['key_id'], key_secret=key['key_secret'], host='codex',
                    host_session_id='host-session-' + key['seat'], operation_key=operation_key, **changes)

    def call(self, op='session.sign-in', args=None, state=None):
        state = self.connection() if state is None else state
        return p.dispatch_api(state, w.ApiRequest(str(state.last_request_id + 1), op,
            self.args() if args is None else args), self.runtime, self.registry, self.ports)

    def success(self, result):
        self.assertIn('result', result.response, result.response)
        self.assertFalse(result.close)
        return result.response['result']

    def refusal(self, result, kind):
        self.assertEqual(result.response['error']['cause']['kind'], kind)
        self.assertFalse(result.close)
        return result

    def rows(self, sql, values=()):
        conn = store_layout.open_ledger(self.root, P)
        try:
            return conn.execute(sql, values).fetchall()
        finally:
            conn.close()

    def counts(self):
        return tuple(self.rows('SELECT count(*) FROM ' + name)[0][0]
                     for name in ('seat_sessions', 'mutation_receipts'))

    def resume_args(self, signed, key=None):
        key = self.key if key is None else key
        return {k: key[k] for k in ('key_id', 'key_secret')} | {'session_id': signed['session_id']}

    def end_args(self, signed, key=None, operation_key='end'):
        return self.resume_args(signed, key) | {'operation_key': operation_key}

    def job(self, call):
        return Job(call, frozenset({str(store_layout.ledger_path(self.root, P).absolute())}))

    def identify_args(self, key=None):
        key = self.key if key is None else key
        return {k: key[k] for k in ('key_id', 'key_secret')}

    def test_identify_answers_the_seat(self):
        from relay_engine.submit import TableDirectory, SeatRef
        self.writer.submit(P, self.job(lambda c: (c.execute(
            "UPDATE seats SET role='implementer' WHERE id=?", (self.key['seat'],)).close(),
            writer.JobOutcome(True, None))[1]))
        signed = self.success(self.call())
        answer = self.success(self.call('seat.identify', self.identify_args()))
        self.assertEqual(answer, {'seat_id': signed['seat_id'], 'project_id': signed['project_id'],
                                  'seat_address': 'test.implementer'})
        conn = store_layout.open_ledger(self.root, P)
        try:
            sender = SeatRef(signed['seat_id'], answer['seat_address'], 'implementer', 'team', P)
            self.assertEqual(TableDirectory(conn, P).resolve(answer['seat_address'], sender).seat_id,
                             signed['seat_id'])
            self.assertEqual(sessions.seat_address(conn, signed['seat_id']), answer['seat_address'])
        finally:
            conn.close()

    def test_identify_refuses_as_sign_in_does(self):
        wrong = dict(self.key, key_secret='A' * 43)
        unknown = dict(self.key, key_id='00000000-0000-4000-8000-000000000000')
        def check(key, kind):
            identified = self.refusal(self.call('seat.identify', self.identify_args(key)), kind)
            signed = self.refusal(self.call(args=self.args(key)), kind)
            self.assertEqual(identified.response['error'], signed.response['error'])
        check(wrong, 'key_rejected')
        check(unknown, 'key_rejected')
        replace_occupant_for_test(self.root, P, self.key['seat'], next(self.n))
        check(self.key, 'key_replaced')
        stood = self.add_seat()
        self.writer.submit(P, self.job(lambda c: (c.execute(
            "UPDATE seats SET state='stood-down' WHERE id=?", (stood['seat'],)).close(),
            writer.JobOutcome(True, None))[1]))
        check(stood, 'seat_stood_down')

    def test_identify_writes_nothing(self):
        phases, observed, denied = [], [], []
        self.phase = phases.append
        original = self.writer.read
        def read(project_id, fn):
            def checked(conn):
                before = conn.total_changes
                allowed = {sqlite3.SQLITE_READ, sqlite3.SQLITE_SELECT,
                           sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_RECURSIVE}
                def authorize(action, *args):
                    if action not in allowed:
                        denied.append(action)
                        return sqlite3.SQLITE_DENY
                    return sqlite3.SQLITE_OK
                conn.set_authorizer(authorize)
                try:
                    answer = fn(conn)
                    observed.append((before, conn.total_changes))
                    return answer
                finally:
                    conn.set_authorizer(None)
            return original(project_id, checked)
        before = self.counts()
        with patch.object(self.writer, 'read', side_effect=read) as reading, patch.object(
                self.service.writer, 'submit', side_effect=AssertionError('identify_submitted')) as submit:
            self.success(self.call('seat.identify', self.identify_args()))
            reading.assert_called_once()
            submit.assert_not_called()
        self.assertEqual(observed, [(0, 0)])
        self.assertEqual(denied, [])
        self.assertNotIn('dequeued', phases)
        self.assertEqual(self.counts(), before)

    def test_identify_keeps_binding(self):
        from relay_engine import api_definitions as d, api_registry as r, errors
        graph = platform.platform_component().definitions
        operation = d.OperationDef('test.bound', d.TypeRef('IdentifyBoundArgs'),
            d.TypeRef('IdentifyBoundResult'), d.TypeRef('ApiError'), 'seat_session',
            'pure_observation', 'read_repeat', 'none')
        graph = replace(graph, types=graph.types + (
            d.TypeDef('IdentifyBoundArgs', d.Record(())),
            d.TypeDef('IdentifyBoundResult', d.Record(()))), operations=graph.operations + (operation,))
        seen = []
        def bound(args, principal, port):
            seen.append(principal)
            return {}
        self.registry = r.compile_registry(graph, dict(platform.platform_handlers(), **{'test.bound': bound}),
                                            (errors.api_error_catalog(),))
        self.ports[operation.name] = self.ports['seat.identify']
        self.runtime = replace(self.runtime, schemas={'3.0': api_schema.export_schema(self.registry, '3.0')})
        signed = self.call()
        self.success(signed)
        replace_occupant_for_test(self.root, P, self.key['seat'], next(self.n))
        identified = self.refusal(self.call('seat.identify', self.identify_args(), signed.state), 'key_replaced')
        self.assertEqual(identified.state.binding, signed.state.binding)
        self.assertEqual(self.success(self.call('test.bound', {}, identified.state)), {})
        self.assertEqual(seen, [signed.state.binding])

    def test_session_jobs_declare_the_ledger(self):
        phases = []
        self.phase = phases.append
        signed_result = self.call()
        signed = self.success(signed_result)
        self.success(self.call('session.resume', self.resume_args(signed)))
        self.success(self.call('session.end', self.end_args(signed), signed_result.state))
        self.assertEqual(self.submitted, [(P, frozenset({self.writer.ledger_file(P)}))] * 3)
        self.assertEqual(phases.count('dequeued'), 3)

    def test_session_operations_metadata(self):
        expected = {'session.sign-in': ('seat_key', 'session_write', 'operation_key', 'none'),
                    'session.resume': ('seat_key', 'connection_binding', 'read_repeat', 'none'),
                    'session.end': ('seat_key', 'session_write', 'operation_key', 'none')}
        for name, row in expected.items():
            op = self.registry.operation(name)
            self.assertEqual((op.principal, op.effect, op.retry, op.browser_get), row)

    def test_capabilities_are_exactly_the_handled_operations(self):
        names = ('delivery.acknowledge', 'delivery.claim', 'delivery.list', 'delivery.wait', 'project.settings.get',
                 'project.settings.set', 'protocol.connect', 'protocol.schema', 'relay.inbox', 'relay.inbox-foreign',
                 'relay.read', 'relay.submit', 'seat.claim', 'seat.identify', 'seat.issue', 'seat.replace', 'seat.replace-top', 'session.doorbell-state', 'session.end',
                 'session.is-open', 'session.resume', 'session.sign-in')
        queue = ('queue.allows', 'queue.answer', 'queue.dismiss', 'queue.dismiss-all', 'queue.get',
                 'queue.list', 'queue.open', 'queue.raise', 'queue.revoke', 'queue.withdraw')
        terminal = ('operator.terminal-act', 'operator.terminal-challenge')
        assembled = names + ('console.open-at', 'engine.status', 'engine.stop',
                             'engine.project-stop', 'engine.project-start')
        self.assertEqual(self.registry.capabilities(), tuple(sorted(assembled + queue + terminal + ('authority.act', 'authority.end-hold', 'authority.pr-claim', 'authority.pr-slip-request', 'checkout.route', 'seat.find'))))
        self.assertEqual(set(platform.platform_handlers(include_open_at=True, include_lifecycle=True)), set(assembled))
        self.assertEqual(set(platform.platform_handlers()), set(names))
        with patch.object(p, 'session_handlers', return_value={'protocol.connect': lambda: None}):
            with self.assertRaises(ValueError):
                platform.platform_handlers()

    def test_dispatch_and_generation_share_handlers(self):
        for name, handler in (p.session_handlers() | api_relay_reads.reads_handlers()).items():
            self.assertIs(self.registry.handlers[name], handler)
        with patch.object(self.service, 'run', wraps=self.service.run) as run:
            signed = self.call()
            self.success(signed)
            run.assert_called_once_with('session.sign-in', self.args(), None)
        args = {'seat_address': 'team.planner@project', 'limit': '1'}
        with patch.object(self.reads, 'inbox', wraps=self.reads.inbox) as inbox:
            result = self.success(self.call('relay.inbox', args))
            self.assertEqual(result['rows'], [])
            inbox.assert_called_once_with(args)
        read_args = {'relay_id': 'sample'}
        with patch.object(self.reads, 'read', wraps=self.reads.read) as read:
            result = self.success(self.call('relay.read', read_args, state=signed.state))
            self.assertEqual(result['relay_id'], 'sample')
            read.assert_called_once_with(read_args, signed.state.binding)

    def test_generation_import_boundary_fresh_process(self):
        probe = '''import sys,json
sys.path.insert(0,sys.argv[1])
from relay_engine.api_platform import build_platform
from relay_engine.api_schema import export_schema
assert export_schema(build_platform().registry,'3.0').canonical_bytes
EXTRA
print(json.dumps(sorted(sys.modules)))
'''
        forbidden = {'sqlite3', '_sqlite3', 'socket'} | {'relay_engine.' + x for x in
            ('api_sessions', 'api_writer', 'api_keys', 'submit', 'schema', 'queries', 'daemon', 'cli', 'client')}
        def inspect(extra):
            result = subprocess.run([sys.executable, '-I', '-B', '-c', probe.replace('EXTRA', extra),
                                     str(TOOLS)], capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            return forbidden & set(json.loads(result.stdout))
        self.assertEqual(inspect(''), set())
        self.assertIn('sqlite3', inspect('import sqlite3'))

    def test_key_secret_shape_fails_validation(self):
        # Break caught: a widened alphabet admitting padding or either base64
        # punctuation must still refuse before the session service is called.
        for value in ('short', 'A' * 42, 'A' * 44, 'A' * 42 + '=', '/' * 43,
                      '+' * 43, 'é' * 43):
            with self.subTest(value=value):
                with patch.object(self.service, 'run', wraps=self.service.run) as run:
                    args = self.args(); args['key_secret'] = value
                    self.refusal(self.call(args=args), 'invalid_args'); run.assert_not_called()
        self.success(self.call())

    def test_key_id_must_be_canonical_lowercase_uuid(self):
        # Break caught: accepting braces, or uppercase letters, before lookup.
        for value in ('0190A1B2-C3D4-7E5F-8A6B-7C8D9E0F1A2B',
                      '{' + self.key['key_id'] + '}',
                      self.key['key_id'].replace('-', ''), 'unknown'):
            with self.subTest(value=value):
                with patch.object(self.service, 'run', wraps=self.service.run) as run:
                    args = self.args(); args['key_id'] = value
                    self.refusal(self.call(args=args), 'invalid_args'); run.assert_not_called()
        self.success(self.call())

    def test_host_outside_four_values_refuses(self):
        for host in ('Claude-Code', 'browser'):
            args = self.args(); args['host'] = host
            self.refusal(self.call(args=args), 'invalid_args')
        for host in ('claude-code', 'codex', 'frank', 'other'):
            args = self.args(operation_key=host); args['host'] = host
            self.success(self.call(args=args))

    def test_key_check_outcomes(self):
        signed = self.call(); self.success(signed)
        wrong = self.args(); wrong['key_secret'] = 'A' * 43
        unknown = self.args(); unknown['key_id'] = '00000000-0000-4000-8000-000000000000'
        a = self.refusal(self.call(args=wrong), 'key_rejected')
        b = self.refusal(self.call(args=unknown), 'key_rejected')
        self.assertEqual(jcs.jcs_encode(a.response), jcs.jcs_encode(b.response))
        self.assertEqual(self.success(self.call())['receipt'], 'replayed')
        replace_occupant_for_test(self.root, P, self.key['seat'], next(self.n))
        self.refusal(self.call(), 'key_replaced')
        new = self.add_seat()
        self.writer.submit(P, self.job(lambda c: (c.execute("UPDATE seats SET state='stood-down' WHERE id=?",
            (new['seat'],)).close(), writer.JobOutcome(True, None))[1]))
        self.refusal(self.call(args=self.args(new)), 'seat_stood_down')

    def test_secret_absent_everywhere(self):
        with patch('relay_engine.strings.report_diagnostic') as diagnostic:
            result = self.call(); signed = self.success(result)
            end = self.call('session.end', self.end_args(signed), result.state); self.success(end)
            bad = self.args(); bad['key_secret'] = 'A' * 43
            denied = self.call(args=bad)
        data = [w.encode_api_response(x.response, self.registry,
                'session.end' if x is end else 'session.sign-in', None) for x in (result, end, denied)]
        data += [repr(row).encode() for row in self.rows('SELECT * FROM mutation_receipts')]
        data += [repr(x).encode() for x in diagnostic.call_args_list + self.raised]
        secret = self.key['key_secret']
        for value in data:
            self.assertNotIn(secret.encode(), value)
            self.assertNotIn(base64.urlsafe_b64decode(secret + '='), value)
        args = self.args(); expected = dict(args); expected.pop('key_secret')
        self.assertEqual(sessions.request_digest('session.sign-in', args),
                         hashlib.sha256(jcs.jcs_encode(expected)).hexdigest())
        args['key_secret'] = 'A' * 43
        self.assertEqual(sessions.request_digest('session.sign-in', args),
                         sessions.request_digest('session.sign-in', self.args()))

    def test_generations_and_overlapping_sign_ins(self):
        first = self.call(); self.assertEqual(self.success(first)['generation'], '1')
        for generation in (2, 3):
            value = self.success(self.call(args=self.args(operation_key=str(generation))))
            self.assertEqual(value['generation'], str(generation))
        self.refusal(self.call('session.end', self.end_args(first.response['result']), first.state),
                     'session_not_current')
        barrier = threading.Barrier(2)
        def sign(i):
            barrier.wait(timeout=5)
            return self.call(args=self.args(operation_key=str(i)))
        with ThreadPoolExecutor(2) as pool:
            values = list(pool.map(sign, (4, 5)))
        self.assertEqual(sorted(int(self.success(v)['generation']) for v in values), [4, 5])
        self.assertEqual(self.rows('SELECT count(*) FROM seat_sessions WHERE ended_at IS NULL'), [(1,)])
        self.assertEqual(self.rows('SELECT count(*) FROM seat_sessions WHERE ended_at IS NOT NULL'), [(4,)])

    def test_resume_binds_same_session_without_write(self):
        result = self.call(); signed = self.success(result); before = self.counts()
        resumed = self.call('session.resume', self.resume_args(signed)); value = self.success(resumed)
        self.assertEqual(value['session_id'], signed['session_id'])
        self.assertEqual(value['generation'], signed['generation'])
        self.assertEqual(resumed.state.binding, result.state.binding)
        self.assertEqual(self.counts(), before)
        other = self.add_seat(); other_signed = self.success(self.call(args=self.args(other)))
        self.refusal(self.call('session.resume', self.resume_args(other_signed)), 'session_not_current')
        self.success(self.call('session.resume', self.resume_args(other_signed, other)))
        self.success(self.call('session.end', self.end_args(signed), result.state))
        self.refusal(self.call('session.resume', self.resume_args(signed)), 'session_not_current')

    def test_sign_in_retry_replays_and_changed_args_conflict(self):
        first = self.success(self.call()); replay = self.success(self.call())
        self.assertEqual(dict(replay, receipt='original'), first)
        self.assertEqual(self.counts(), (1, 1))
        args = self.args(); args['host_session_id'] = 'different'
        self.refusal(self.call(args=args), 'operation_key_reused')
        self.assertEqual(self.counts(), (1, 1))

    def test_replayed_sign_in_after_newer_is_ended_and_unbound(self):
        first = self.success(self.call())
        self.success(self.call(args=self.args(operation_key='new')))
        replay = self.call(); value = self.success(replay)
        self.assertEqual(value['session_id'], first['session_id'])
        self.assertEqual((value['receipt'], value['session_state']), ('replayed', 'ended'))
        self.assertIsNone(replay.state.binding)

    def test_bound_sign_in_follows_receipt_first_order(self):
        for case in ('same', 'changed', 'wrong', 'new'):
            key = self.add_seat(); args = self.args(key); original = self.call(args=args)
            signed = self.success(original); changed = dict(args)
            if case == 'changed': changed['host_session_id'] = 'changed'
            if case == 'wrong': changed['key_secret'] = 'A' * 43
            if case == 'new': changed['operation_key'] = 'new'
            answer = self.call(args=changed, state=original.state)
            if case == 'same': self.assertEqual(self.success(answer)['receipt'], 'replayed')
            else: self.refusal(answer, {'changed': 'operation_key_reused', 'wrong': 'key_rejected',
                                       'new': 'already_bound'}[case])
            self.assertEqual(answer.state.binding, original.state.binding)
            self.success(self.call('session.end', self.end_args(signed, key), answer.state))

    def test_writer_ordering_queued_and_outside(self):
        for before in (True, False):
            key = self.add_seat(); entered, release, queued = (threading.Event() for _ in range(3))
            seen = []
            def phase(name):
                if name == 'dequeued' and not seen:
                    seen.append(True); entered.set(); self.assertTrue(release.wait(5))
                if name == 'queued': queued.set()
            self.phase = phase
            def replacement():
                return self.writer.submit(P, self.job(lambda c: writer.JobOutcome(True,
                    replace_on_connection(c, key['seat'], next(self.n))))).value
            with ThreadPoolExecutor(2) as pool:
                try:
                    one = pool.submit(replacement if before else lambda: self.call(args=self.args(key)))
                    self.assertTrue(entered.wait(5)); queued.clear()
                    two = pool.submit((lambda: self.call(args=self.args(key))) if before else replacement)
                    self.assertTrue(queued.wait(5)); release.set()
                    a, b = one.result(5), two.result(5)
                finally:
                    release.set(); self.phase = None
            if before: self.refusal(b, 'key_replaced'); new_key = a
            else: self.success(a); new_key = b
            route_fixture_key(self.root, P, new_key[0], next(self.n))
            self.success(self.call(args=self.args(dict(key, key_id=new_key[0], key_secret=new_key[1]))))
        for operation in ('session.sign-in', 'session.resume', 'session.end'):
            key = self.add_seat(); original = self.call(args=self.args(key)); signed = self.success(original)
            entered, release = threading.Event(), threading.Event()
            def phase(name):
                if name == 'dequeued': entered.set(); self.assertTrue(release.wait(5))
            self.phase = phase
            args = self.args(key, 'new') if operation == 'session.sign-in' else (
                self.resume_args(signed, key) if operation == 'session.resume' else self.end_args(signed, key))
            with ThreadPoolExecutor(1) as pool:
                try:
                    future = pool.submit(self.call, operation, args,
                                         original.state if operation == 'session.end' else None)
                    self.assertTrue(entered.wait(5))
                    new_id, new_secret = replace_occupant_for_test(self.root, P, key['seat'], next(self.n), routed=True)
                    release.set(); denied = future.result(5)
                finally:
                    release.set(); self.phase = None
            self.refusal(denied, 'key_replaced')
            self.assertEqual(self.rows('SELECT count(*) FROM seat_sessions WHERE seat_id=?',
                                      (key['seat'],)), [(1,)])
            fresh = dict(key, key_id=new_id, key_secret=new_secret)
            control = self.call(args=self.args(fresh)); current = self.success(control)
            self.success(self.call('session.resume', self.resume_args(current, fresh)))
            self.success(self.call('session.end', self.end_args(current, fresh), control.state))

    def test_current_binding_contract(self):
        result = self.call(); signed = self.success(result)
        conn = store_layout.open_ledger(self.root, P)
        try:
            self.assertEqual(sessions.current_binding(conn, signed['session_id']), result.state.binding)
            def reason(expected, session_id=signed['session_id']):
                with self.assertRaises(sessions.BindingNotCurrent) as caught:
                    sessions.current_binding(conn, session_id)
                self.assertEqual(caught.exception.reason, expected)
            reason('session_unknown', 'missing')
            conn.execute('UPDATE seat_occupants SET ended_at=9999'); reason('key_replaced'); conn.rollback()
            conn.execute("UPDATE seats SET state='stood-down'"); reason('seat_stood_down'); conn.rollback()
            conn.execute('UPDATE seat_sessions SET ended_at=9999'); reason('session_not_current'); conn.rollback()
            conn.set_authorizer(lambda action, *args: sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_READ
                                else sqlite3.SQLITE_OK)
            with self.assertRaises(sessions.BindingUnavailable):
                sessions.current_binding(conn, signed['session_id'])
        finally:
            conn.close()

    def test_require_current_binding_each_reason(self):
        result = self.call()
        self.success(result)
        binding = result.state.binding
        conn = store_layout.open_ledger(self.root, P)
        self.addCleanup(conn.close)
        conn.execute('BEGIN IMMEDIATE').close()
        self.assertIsNone(sessions.require_current_binding(conn, binding))
        from relay_engine import errors, queries
        def refused(snapshot, reason):
            with self.assertRaises(errors.EngineError) as caught:
                sessions.require_current_binding(conn, snapshot)
            self.assertEqual(caught.exception.code, 'E-SENDER-NOT-CURRENT')
            self.assertEqual(caught.exception.params, {'reason': reason})
            self.assertTrue(conn.in_transaction)
        for sql, reason in (
                ('UPDATE seat_occupants SET ended_at=9999', 'key_replaced'),
                ("UPDATE seats SET state='stood-down'", 'seat_stood_down'),
                ('UPDATE seat_sessions SET ended_at=9999', 'session_not_current')):
            with self.subTest(reason=reason):
                conn.execute('SAVEPOINT changed').close()
                conn.execute(sql).close()
                refused(binding, reason)
                conn.execute('ROLLBACK TO changed').close()
                conn.execute('RELEASE changed').close()
        queries.record_session_step(conn, 'new-host-session', 'codex', binding.seat_id, 9999)
        refused(binding, 'session_not_current')
        conn.rollback()
        conn.execute('BEGIN IMMEDIATE').close()
        refused(replace(binding, session_id='unknown'), 'session_not_current')
        for field in dataclasses.fields(binding):
            if field.name == 'session_id':
                continue
            value = 999 if field.name == 'generation' else 'different'
            with self.subTest(field=field.name):
                refused(replace(binding, **{field.name: value}), 'session_not_current')
        conn.rollback()

    def test_require_current_binding_only_reads(self):
        result = self.call()
        self.success(result)
        conn = store_layout.open_ledger(self.root, P)
        self.addCleanup(conn.close)
        conn.execute('BEGIN IMMEDIATE').close()
        denied = []
        allowed = {sqlite3.SQLITE_READ, sqlite3.SQLITE_SELECT,
                   sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_RECURSIVE}
        def authorize(action, *args):
            if action in allowed:
                return sqlite3.SQLITE_OK
            denied.append(action)
            return sqlite3.SQLITE_DENY
        conn.set_authorizer(authorize)
        try:
            self.assertIsNone(sessions.require_current_binding(conn, result.state.binding))
            self.assertEqual(denied, [])
        finally:
            conn.set_authorizer(None)
            conn.rollback()

    def test_require_current_binding_store_fault_propagates(self):
        result = self.call()
        self.success(result)
        conn = store_layout.open_ledger(self.root, P)
        self.addCleanup(conn.close)
        conn.execute('BEGIN IMMEDIATE').close()
        fault = sessions.BindingUnavailable('store_unavailable')
        before = conn.total_changes
        with patch.object(sessions, 'current_binding', side_effect=fault):
            with self.assertRaises(sessions.BindingUnavailable) as caught:
                sessions.require_current_binding(conn, result.state.binding)
        self.assertIs(caught.exception, fault)
        self.assertEqual(conn.total_changes, before)
        self.assertTrue(conn.in_transaction)
        conn.rollback()

    def test_unsigned_new_end_with_valid_key_is_not_signed_in(self):
        signed = self.success(self.call()); before = self.counts()
        self.refusal(self.call('session.end', self.end_args(signed)), 'not_signed_in')
        self.assertEqual(self.counts(), before)

    def test_fault_between_step_and_receipt_commits_neither(self):
        original = self.call(); signed = self.success(original); before = self.counts()
        def hook(phase):
            if phase == 'stepped': raise RuntimeError('private failure')
        self.step = hook
        self.refusal(self.call(args=self.args(operation_key='new')), 'handler_fault')
        self.assertEqual(self.counts(), before)
        self.assertEqual(self.rows('SELECT ended_at FROM seat_sessions WHERE id=?',
                                   (signed['session_id'],)), [(None,)])
        self.step = None
        self.success(self.call(args=self.args(operation_key='new')))

    def test_base_exception_rolls_back(self):
        original = self.call(); before = self.counts()
        marker = KeyboardInterrupt('test interruption')
        def hook(phase):
            if phase == 'stepped': raise marker
        self.step = hook
        with self.assertRaises(KeyboardInterrupt) as caught:
            self.call(args=self.args(operation_key='interrupted'))
        self.assertIs(caught.exception, marker); self.assertIs(self.raised[-1], marker)
        self.assertEqual(self.counts(), before)
        self.assertEqual(self.rows('SELECT ended_at FROM seat_sessions WHERE id=?',
                        (original.response['result']['session_id'],)), [(None,)])
        self.step = None
        self.success(self.call(args=self.args(operation_key='interrupted')))

    def test_interrupt_ended_transaction_answers_indeterminate(self):
        trace, armed = [], [False]
        def hook(phase):
            if phase == 'checked':
                def traced(sql):
                    trace.append(sql)
                    if sql.startswith('UPDATE seat_sessions'): armed[0] = True
                def progress():
                    if armed[0]: armed[0] = False; return 1
                    return 0
                self.worker_conn.set_trace_callback(traced)
                self.worker_conn.set_progress_handler(progress, 1)
        self.step = hook
        result = self.call(); self.refusal(result, 'handler_fault')
        outcome = self.returned[-1]
        self.assertFalse(outcome.commit); self.assertTrue(outcome.indeterminate)
        self.assertEqual(outcome.fault, 'job_ended_transaction')
        self.assertIsInstance(outcome.value, sqlite3.OperationalError)
        self.assertEqual(str(outcome.value), 'interrupted')
        self.assertTrue(trace[-1].startswith('UPDATE seat_sessions'), trace)
        self.assertFalse(any(sql.startswith(('ROLLBACK', 'ROLLBACK TO')) for sql in trace))
        def clear(conn):
            conn.set_progress_handler(None, 0); conn.set_trace_callback(None)
            return writer.JobOutcome(False, None)
        self.writer.submit(P, self.job(clear)); self.step = None
        self.assertEqual(self.counts(), (0, 0))
        self.success(self.call())

    def test_session_jobs_create_no_platform_savepoint(self):
        trace = []
        self.writer.submit(P, self.job(lambda c: (c.set_trace_callback(trace.append), writer.JobOutcome(False, None))[1]))
        result = self.call(); signed = self.success(result)
        self.success(self.call('session.resume', self.resume_args(signed)))
        self.success(self.call('session.end', self.end_args(signed), result.state))
        self.writer.submit(P, self.job(lambda c: (c.set_trace_callback(None), writer.JobOutcome(False, None))[1]))
        starts = [sql.split()[1] for sql in trace if sql.startswith('SAVEPOINT ')]
        self.assertEqual(len(starts), 1)
        for sql in trace:
            if sql.startswith(('RELEASE ', 'ROLLBACK TO ')): self.assertEqual(sql.split()[-1], starts[0])
        self.assertNotIn('SAVEPOINT', Path(sessions.__file__).read_text())
        self.assertNotEqual(len(starts + ['platform_probe']), 1)

    def test_end_reason_values(self):
        for index, reason in enumerate(('new-conversation', 'operator', 'switch',
                                         'window-gone', None)):
            with self.subTest(reason=reason):
                signed = self.call(args=self.args(operation_key=f'sign-{index}'))
                args = self.end_args(self.success(signed), operation_key=f'end-{index}')
                for invalid in ('other', None):
                    self.refusal(self.call('session.end', dict(args, reason=invalid),
                                           signed.state), 'invalid_args')
                if reason is not None:
                    args['reason'] = reason
                self.success(self.call('session.end', args, signed.state))

    def test_end_reason_bound_by_digest(self):
        signed = self.call()
        args = dict(self.end_args(self.success(signed)), reason='switch')
        original = self.success(self.call('session.end', args, signed.state))
        self.refusal(self.call('session.end', dict(args, reason='operator')), 'operation_key_reused')
        self.assertEqual(self.success(self.call('session.end', args)),
                         dict(original, receipt='replayed'))
        (stored,), = self.rows("SELECT result FROM mutation_receipts WHERE operation='session.end'")
        self.assertNotIn('reason', json.loads(stored))
        self.assertNotIn('reason', original)

    def test_end_writes_ended_at_only(self):
        signed = self.call()
        value = self.success(signed)
        fields = "SELECT ended_at, doorbell_state, doorbell_reason, doorbell_at FROM seat_sessions"
        self.writer.submit(P, self.job(lambda conn: (
            conn.execute("UPDATE seat_sessions SET doorbell_state='off', "
                         "doorbell_reason='window-gone', doorbell_at=42 WHERE id=?",
                         (value['session_id'],)).close(), writer.JobOutcome(True, None))[1]))
        before, = self.rows(fields)
        self.assertEqual(before, (None, 'off', 'window-gone', 42))
        ended = self.success(self.call('session.end', self.end_args(value), signed.state))
        self.assertEqual(self.rows(fields), [(int(ended['ended_at']), *before[1:])])

    def test_end_retry_after_lost_response(self):
        result = self.call(); signed = self.success(result); args = self.end_args(signed)
        ended = self.call('session.end', args, result.state); value = self.success(ended)
        for state in (ended.state, self.connection()):
            replay = self.call('session.end', args, state)
            self.assertEqual(self.success(replay), dict(value, receipt='replayed'))
            self.assertIsNone(replay.state.binding)
        self.refusal(self.call('session.end', dict(args, session_id='changed')), 'operation_key_reused')
        key_id, secret = replace_occupant_for_test(self.root, P, self.key['seat'], next(self.n), routed=True)
        self.refusal(self.call('session.end', args), 'key_replaced')
        fresh = dict(self.key, key_id=key_id, key_secret=secret)
        self.refusal(self.call('session.end', self.end_args(signed, fresh)), 'not_signed_in')
        new = self.call(args=self.args(fresh)); current = self.success(new)
        self.success(self.call('session.end', self.end_args(current, fresh, 'new'), new.state))

    def test_operation_key_scope_includes_operation(self):
        result = self.call(); signed = self.success(result)
        self.success(self.call('session.end', self.end_args(signed, operation_key='operation'), result.state))
        self.assertEqual(self.rows('SELECT operation FROM mutation_receipts ORDER BY operation'),
                         [('session.end',), ('session.sign-in',)])

    def test_end_after_newer_sign_in_is_not_current(self):
        # Break caught: checking currency before queueing misses the newer
        # sign-in that commits ahead of this connection's end job.
        original = self.call(); signed = self.success(original)
        new_state = self.connection()
        began, queued, release = (threading.Event() for _ in range(3))
        first = True

        def phase(name):
            nonlocal first
            if name == 'began' and first:
                first = False
                began.set()
                self.assertTrue(release.wait(5))
            elif name == 'queued' and began.is_set():
                queued.set()

        self.phase = phase
        with ThreadPoolExecutor(2) as pool:
            try:
                signing_in = pool.submit(self.call, args=self.args(operation_key='new'), state=new_state)
                self.assertTrue(began.wait(5))
                ending = pool.submit(self.call, 'session.end', self.end_args(signed), original.state)
                self.assertTrue(queued.wait(5))
            finally:
                release.set()
            newer = signing_in.result(5)
            ended = ending.result(5)
        self.phase = None
        new = self.success(newer)
        self.refusal(ended, 'session_not_current')
        self.assertIsNone(ended.state.binding)
        self.assertEqual(int(new['generation']), int(signed['generation']) + 1)
        self.assertEqual(self.rows('SELECT generation,ended_at FROM seat_sessions WHERE id=?',
                                   (new['session_id'],)), [(int(new['generation']), None)])
        self.success(self.call('session.end', self.end_args(new), newer.state))

    def test_busy_store_is_unavailable_then_retry_commits_once(self):
        conn = store_layout.open_ledger(self.root, P)
        try:
            conn.execute('BEGIN IMMEDIATE').close()
            self.refusal(self.call(), 'runtime_not_ready')
        finally:
            conn.rollback(); conn.close()
        self.success(self.call()); self.success(self.call())
        self.assertEqual(self.counts(), (1, 1))
        for reason in ('busy', 'closed', 'rollback_failed', 'project_not_served', 'store_held',
                       'catalogue_faulted', 'project_fenced', 'catalogue_unopenable'):
            with patch.object(self.writer, 'submit', side_effect=writer.WriterUnavailable(reason)):
                self.refusal(self.call(), 'runtime_not_ready')

    def test_occupant_mismatch_rolls_back_as_handler_fault(self):
        other = self.add_seat(); existing = self.success(self.call(args=self.args(other)))
        before = self.counts(); original_step = sessions.record_session_step
        def mismatch(*args):
            original_step(*args)
            return existing['session_id']
        with patch.object(sessions, 'record_session_step', side_effect=mismatch):
            self.refusal(self.call(), 'handler_fault')
        self.assertEqual(self.counts(), before)
        self.success(self.call())


if __name__ == '__main__':
    unittest.main()
