"""Cross-project read contracts, using only isolated writer fixtures."""
import base64
from contextlib import closing
from dataclasses import replace
import sqlite3
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock
from uuid import UUID

from relay_engine import api_keys, api_protocol, api_service, api_sessions, api_submit, api_wire, api_writer
from relay_engine import queries, store_layout, xproject
from relay_engine import api_relay_reads_service as reads
from relay_engine.api_relay_reads_service import RelayReadsService
from relay_engine.tests import test_xproject_admission as admission
from relay_engine.tests.test_api_writer import Job
from relay_engine.tests.test_submit import draft


P, Q = admission.P, admission.Q


def remote_binding(fixture, clock, host_session, *, seat=Q):
    def provision(conn):
        conn.execute("UPDATE seats SET state='vacant' WHERE id=?", (seat,)).close()
        return api_writer.JobOutcome(True, api_keys.issue_occupant_key(conn, seat, clock()))

    writer = fixture.writer
    key_id, secret = writer.submit(Q, Job(provision, frozenset({writer.ledger_file(Q)}))).value
    with closing(store_layout.open_catalogue(fixture.root)) as catalogue, catalogue:
        store_layout.add_key_route(catalogue, key_id, Q, clock())
    sessions = api_sessions.SessionService(writer, clock)
    result = sessions.run('session.sign-in', dict(
        key_id=key_id, key_secret=secret, host='codex', host_session_id=host_session,
        operation_key=host_session), None)
    fixture.assertIsInstance(result, api_protocol.SessionOutcome)
    return result.binding


class ForeignReadTests(admission._SubmitServiceFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.without_transfer_recovery()

    seed = admission.CrossProjectAdmission.seed
    send = admission.CrossProjectAdmission.send
    durable = admission.CrossProjectAdmission.durable
    admitted = admission.CrossProjectAdmission.admitted
    write = admission.CrossProjectAdmission.write

    def make_relay(self, *, delivered=True, reader_seat=Q):
        self.seed(seat=reader_seat == Q)
        if reader_seat != Q:
            def add_reader(conn):
                conn.execute("INSERT INTO seats(id,team_instance_id,role,state)"
                             " VALUES (?,'remote-team','implementer','occupied')",
                             (reader_seat,)).close()
                return api_writer.JobOutcome(True, None)

            job = Job(add_reader, frozenset({self.writer.ledger_file(Q)}))
            self.assertTrue(self.writer.submit(Q, job).commit)
        if delivered:
            self.write(lambda conn: conn.execute(
                "INSERT INTO cross_project_allows(receiver_project_id,revision,granted_at,granted_by)"
                " VALUES (?,1,1,'operator')", (Q,)).close())
        return self.admitted(self.send())

    def read(self, relay, *, seat=Q, release=xproject.release, at=20000, meta=False):
        return self.writer.submit_transfer(api_writer.TransferJob(
            P, lambda turn: api_writer.JobOutcome(True, queries.foreign_read(
                turn, relay, queries.ForeignReader(Q, seat), at, release=release, meta=meta)))).value

    def opened(self, relay):
        return self.durable('SELECT opened_at FROM xproject_recipients WHERE relay_id=?', (relay,))

    def test_foreign_read_opens_once(self):
        relay = self.make_relay()
        expected = self.durable('SELECT body FROM bodies WHERE relay_id=?', (relay,))[0][0]
        with_meta = self.read(relay, meta=True)
        self.assertEqual(with_meta.body, expected)
        self.assertEqual(with_meta.unopened, [])
        self.assertIn('digests', with_meta.meta)
        self.assertEqual(with_meta.envelope['to'], [Q])
        self.assertEqual(with_meta.meta['read_state'][0]['opened_at'], 20000)
        self.assertNotIn('parent_project', with_meta.envelope)
        again = self.read(relay, at=21000)
        self.assertEqual(again.body, expected)
        self.assertEqual(again.envelope, with_meta.envelope)
        self.assertIsNone(again.meta)
        self.assertEqual(self.opened(relay), [(20000,)])

    def test_service_foreign_read_checks_receiver_and_opens_once(self):
        relay = self.make_relay()
        binding = remote_binding(self, lambda: 21000, 'foreign-read')
        service = RelayReadsService(self.context)
        self.addCleanup(lambda: service.close(time.monotonic() + 3))
        args = {'relay_id': relay, 'source_project': 'project'}
        stale = replace(binding, generation=binding.generation + 1)
        with mock.patch.object(self.writer, 'submit', wraps=self.writer.submit) as notes:
            self.assertEqual(service.read(args, stale),
                             api_protocol.ComponentRefusal('E_API_AUTH', 'session_not_current'))
            notes.assert_not_called()
        self.assertIsNone(getattr(service, '_note_thread', None))
        self.assertEqual(self.opened(relay), [(None,)])
        result = service.read(args, binding)
        self.assertIsInstance(result, dict, result)
        self.assertEqual(result['relay_id'], relay)
        self.assertEqual(result['envelope']['to'], ['remote.implementer@receiver'])
        expected = self.durable('SELECT body FROM bodies WHERE relay_id=?', (relay,))[0][0]
        self.assertEqual(base64.b64decode(result['body_base64']), expected)
        opening = self.opened(relay)
        self.assertIsNotNone(opening[0][0])
        self.assertEqual(service.read(args, binding), result)
        self.assertEqual(self.opened(relay), opening)

    def test_service_unbound_source_checks_receiver_before_refusal(self):
        relay = self.make_relay()
        binding = remote_binding(self, lambda: 21000, 'foreign-route')
        service = RelayReadsService(self.context)
        args = {'relay_id': relay, 'source_project': 'missing'}
        stale = replace(binding, generation=binding.generation + 1)
        self.assertEqual(service.read(args, stale),
                         api_protocol.ComponentRefusal('E_API_AUTH', 'session_not_current'))
        self.assertEqual(service.read(args, binding),
                         api_protocol.ComponentRefusal('E_API_NOT_FOUND', 'project_unknown'))

    def test_service_rechecks_route_and_preserves_open_on_refusal(self):
        relay = self.make_relay()
        binding = remote_binding(self, lambda: 21000, 'foreign-moved')
        service = RelayReadsService(self.context)
        transfer = self.writer.submit_transfer

        def moved(job):
            with closing(store_layout.open_catalogue(self.root)) as conn, conn:
                conn.execute("UPDATE project_routes SET name='moved' WHERE project_id=?",
                             (P,)).close()
            return transfer(job)

        with mock.patch.object(self.writer, 'submit_transfer', side_effect=moved):
            self.assertEqual(service.read({'relay_id': relay, 'source_project': 'project'}, binding),
                             reads._NOT_READY)
        self.assertEqual(self.opened(relay), [(None,)])

    def test_service_distinguishes_release_sql_and_other_faults(self):
        relay = self.make_relay()
        binding = remote_binding(self, lambda: 21000, 'foreign-release')
        service = RelayReadsService(self.context)
        args = {'relay_id': relay, 'source_project': 'project'}
        unknown = api_protocol.ComponentRefusal('E_API_NOT_FOUND', 'relay_unknown')
        for error, expected in ((sqlite3.OperationalError('test fault'), reads._NOT_READY),
                                (RuntimeError('test fault'), unknown), (None, unknown)):
            with self.subTest(error=error), mock.patch.object(xproject, 'release',
                    side_effect=error, return_value=False) as release:
                self.assertEqual(service.read(args, binding), expected)
                release.assert_called_once()
                self.assertEqual(self.opened(relay), [(None,)])
                self.assertIsNone(service._note_thread)

    def test_service_maps_transfer_faults_without_activity(self):
        relay = self.make_relay()
        binding = remote_binding(self, lambda: 21000, 'foreign-faults')
        service = RelayReadsService(self.context)
        args = {'relay_id': relay, 'source_project': 'project'}
        for fault in ('commit_failed', 'commit_unknown', 'receiver_required',
                      'job_ended_transaction', 'rollback_failed', 'stop_unwritten',
                      'turn_violation', 'sender_not_opened'):
            expected = (reads._HANDLER_FAULT if fault in ('turn_violation', 'sender_not_opened')
                        else reads._NOT_READY)
            value = api_writer.ReceiverRequired(Q, 'read_error') if fault == 'receiver_required' else None
            outcome = api_writer.JobOutcome(False, value, fault == 'commit_unknown', fault)
            with (self.subTest(fault=fault),
                  mock.patch.object(self.writer, 'submit_transfer', return_value=outcome) as transfer,
                  mock.patch.object(self.writer, 'submit') as note):
                if fault == 'receiver_required':
                    self.assertEqual(outcome.value.reason, 'read_error')
                self.assertEqual(service.read(args, binding), expected)
                transfer.assert_called_once()
                note.assert_not_called()
                self.assertIsNone(service._note_thread)
                self.assertEqual(self.opened(relay), [(None,)])

    def test_service_foreign_relay_misses_use_one_answer(self):
        relay = self.make_relay(delivered=False)
        binding = remote_binding(self, lambda: 21000, 'foreign-miss')
        service = RelayReadsService(self.context)
        unknown = api_protocol.ComponentRefusal('E_API_NOT_FOUND', 'relay_unknown')

        def read(rid):
            return service.read({'relay_id': rid, 'source_project': 'project'}, binding)

        with mock.patch.object(xproject, 'release') as release:
            self.assertEqual(read('missing'), unknown)
            self.assertEqual(read(relay), unknown)
            self.write(lambda conn: conn.execute(
                'INSERT INTO xproject_deliveries VALUES (?,?,?,?)',
                (relay, Q, '0' * 64, 100)).close())
            self.assertEqual(read(relay), unknown)
            self.write(lambda conn: conn.execute(
                'INSERT INTO cross_project_allows(receiver_project_id,revision,granted_at,granted_by)'
                " VALUES (?,1,1,'operator')", (Q,)).close())
            other = self.admitted(self.send(key='other'))
            self.write(lambda conn: conn.execute(
                'UPDATE xproject_recipients SET seat_id=? WHERE relay_id=?',
                ('another-seat', other)).close())
            self.assertEqual(read(other), unknown)
            release.assert_not_called()
        self.assertEqual(self.opened(relay), [(None,)])
        self.assertEqual(self.opened(other), [(None,)])
        self.assertIsNone(service._note_thread)

    def test_service_reports_not_ready_for_unserved_or_nonactive_routes(self):
        relay = self.make_relay()
        binding = remote_binding(self, lambda: 21000, 'foreign-state')
        stale = replace(binding, generation=binding.generation + 1)
        service = RelayReadsService(self.context)
        args = {'relay_id': relay, 'source_project': 'project'}
        not_current = api_protocol.ComponentRefusal('E_API_AUTH', 'session_not_current')

        with mock.patch.object(self.writer, 'submit_transfer',
                               side_effect=api_writer.WriterUnavailable('project_not_served')):
            self.assertEqual(service.read(args, stale), not_current)
            self.assertEqual(service.read(args, binding), reads._NOT_READY)

        with mock.patch.object(self.writer, 'served_projects', return_value={P}):
            self.assertEqual(service.read(dict(args, source_project='missing'), binding),
                             reads._NOT_READY)

        with closing(store_layout.open_catalogue(self.root)) as conn, conn:
            conn.execute("UPDATE project_routes SET state='creating' WHERE project_id=?", (P,)).close()
        with mock.patch.object(self.writer, 'submit_transfer') as transfer:
            self.assertEqual(service.read(args, stale), not_current)
            self.assertEqual(service.read(args, binding), reads._NOT_READY)
            transfer.assert_not_called()
        self.assertEqual(self.opened(relay), [(None,)])
        self.assertIsNone(service._note_thread)

    def test_service_rechecks_stopped_source_in_transfer(self):
        relay = self.make_relay()
        binding = remote_binding(self, lambda: 21000, 'foreign-stopped-source')
        service = RelayReadsService(self.context)
        self.addCleanup(lambda: service.close(time.monotonic() + 3))
        with closing(store_layout.open_catalogue(self.root)) as conn, conn:
            store_layout.record_stop(conn, 'project', P, 'operator')
        self.assertIn(P, self.writer.served_projects())
        self.assertEqual(self.opened(relay), [(None,)])

        with (mock.patch.object(self.writer, 'submit_transfer',
                               wraps=self.writer.submit_transfer) as transfer,
              mock.patch.object(self.writer, 'submit') as note):
            result = service.read({'relay_id': relay, 'source_project': 'project'}, binding)
            self.assertEqual(result, api_protocol.ComponentRefusal('E_API_UNAVAILABLE', 'runtime_not_ready'))
            transfer.assert_called_once()
            note.assert_not_called()

        self.assertEqual(self.opened(relay), [(None,)])
        self.assertIsNone(service._note_thread)

    def test_service_mark_opened_sql_fault_rolls_back_and_leaves_no_note(self):
        relay = self.make_relay()
        binding = remote_binding(self, lambda: 21000, 'foreign-open-sql')
        service = RelayReadsService(self.context)
        with mock.patch.object(queries.held_relays, 'mark_opened',
                               side_effect=sqlite3.OperationalError('test fault')) as opened:
            self.assertEqual(service.read({'relay_id': relay, 'source_project': 'project'}, binding),
                             reads._NOT_READY)
        opened.assert_called_once()
        self.assertEqual(self.opened(relay), [(None,)])
        self.assertIsNone(service._note_thread)

    def test_service_failed_commit_rolls_back_and_leaves_no_note(self):
        relay = self.make_relay()
        binding = remote_binding(self, lambda: 21000, 'foreign-commit')
        service = RelayReadsService(self.context)
        with mock.patch.object(api_writer, '_commit_sender',
                               side_effect=OSError('test commit fault')) as commit:
            self.assertEqual(service.read({'relay_id': relay, 'source_project': 'project'}, binding),
                             reads._NOT_READY)
        commit.assert_called_once()
        self.assertEqual(self.opened(relay), [(None,)])
        self.assertIsNone(service._note_thread)

    def test_service_notes_after_commit_and_keeps_serving_after_failure(self):
        reader_seat = 'remote-reader-seat'
        relay = self.make_relay(reader_seat=reader_seat)
        clock = lambda: 21000
        binding = remote_binding(self, clock, 'foreign-note', seat=reader_seat)
        self.assertEqual((binding.project_id, binding.seat_id), (Q, reader_seat))
        service = RelayReadsService(replace(self.context, clock=clock))
        self.addCleanup(lambda: service.close(time.monotonic() + 3))
        args = {'relay_id': relay, 'source_project': 'project'}
        self.assertIsNone(getattr(service, '_note_thread', None))
        original_submit = self.writer.submit
        entered, release, settled = threading.Event(), threading.Event(), threading.Event()
        self.addCleanup(release.set)
        observations = []

        def submit(project, job):
            if not isinstance(job, reads._ForeignActivityJob):
                # The foreign read's own settle job (erratum 7 r3) is not a note.
                return original_submit(project, job)
            observations.append((project, self.opened(relay)))
            if len(observations) == 1:
                entered.set()
                if not release.wait(3):
                    raise TimeoutError('test did not release note worker')
                raise RuntimeError('first note fails')
            try:
                return original_submit(project, job)
            finally:
                settled.set()

        with mock.patch.object(self.writer, 'submit', side_effect=submit):
            first = service.read(args, binding)
            self.assertIsInstance(first, dict, first)
            self.assertTrue(entered.wait(3))
            self.assertTrue(service._note_thread.daemon)
            self.assertEqual(service.read(args, binding), first)
            release.set()
            self.assertTrue(settled.wait(3))

        def activity(conn):
            with closing(conn.execute('SELECT seat_id,last_request_at FROM seat_activity')) as cursor:
                return cursor.fetchall()

        self.assertEqual(self.writer.read(Q, activity), [(reader_seat, 21000)])
        self.assertEqual(self.opened(relay), [(21000,)])
        self.assertEqual(observations, [(Q, [(21000,)])] * 2)

    def test_service_drops_note_when_queue_is_full(self):
        relay = self.make_relay()
        binding = remote_binding(self, lambda: 21000, 'foreign-note-full')
        service = RelayReadsService(self.context)
        self.addCleanup(lambda: service.close(time.monotonic() + 3))
        args = {'relay_id': relay, 'source_project': 'project'}
        entered, release, drained = threading.Event(), threading.Event(), threading.Event()
        self.addCleanup(release.set)
        calls = []
        original_submit = self.writer.submit

        def submit(project, job):
            if not isinstance(job, reads._ForeignActivityJob):
                # The foreign read's own settle job (erratum 7 r3) is not a note.
                return original_submit(project, job)
            calls.append(project)
            if len(calls) == 1:
                entered.set()
                if not release.wait(10):
                    raise TimeoutError('test did not release note worker')
            if len(calls) == 65:
                drained.set()
            return api_writer.JobOutcome(True, None)

        with mock.patch.object(self.writer, 'submit', side_effect=submit):
            first = service.read(args, binding)
            self.assertIsInstance(first, dict, first)
            self.assertTrue(entered.wait(3))
            for _ in range(65):
                self.assertEqual(service.read(args, binding), first)
            self.assertEqual(calls, [Q])
            release.set()
            self.assertTrue(drained.wait(3))
            service.close(time.monotonic() + 3)
            self.assertEqual(service.read(args, binding), first)
        self.assertFalse(service._note_thread.is_alive())
        self.assertEqual(calls, [Q] * 65)

    def test_service_stop_abandons_queued_note_and_joins_before_writer_settle(self):
        relay = self.make_relay()
        binding = remote_binding(self, lambda: 21000, 'foreign-note-stop')
        service = RelayReadsService(self.context)
        self.addCleanup(lambda: service.close(time.monotonic() + 3))
        args = {'relay_id': relay, 'source_project': 'project'}
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        original_submit = self.writer.submit
        failures, ordering = [], []

        def submit(project, job):
            if not isinstance(job, reads._ForeignActivityJob):
                # The foreign read's own settle job (erratum 7 r3) is not a note.
                return original_submit(project, job)
            ordering.append(('submit', project))
            entered.set()
            if not release.wait(5):
                raise TimeoutError('test did not release note worker')
            try:
                return original_submit(project, job)
            except api_writer.WriterUnavailable as error:
                failures.append(error)
                raise

        server = api_service.ApiService(str(self.root), clock=self.context.clock)
        server.writer = self.writer
        server.operation_ports = {'relay.read': SimpleNamespace(reads=service)}
        def supervisor_stop(_):
            ordering.append('supervisor-stopped')
            self.writer.fence_for_stop(attempt)

        def release_in_flight():
            # Let the job enter submit after close abandons the queued job.
            with service._note_ready:
                service._note_ready.wait_for(lambda: service._notes_closed, timeout=1)
            release.set()

        def settle_writer(actual_attempt):
            self.assertIs(actual_attempt, attempt)
            self.assertFalse(service._note_thread.is_alive())
            ordering.append('writer-settle')
            return actual_settle(actual_attempt)

        actual_settle = self.writer.settle_service_stop

        with mock.patch.object(self.writer, 'submit', side_effect=submit):
            first = service.read(args, binding)
            self.assertIsInstance(first, dict, first)
            self.assertTrue(entered.wait(3))
            self.assertEqual(service.read(args, binding), first)
            attempt = api_service._StopAttempt(time.monotonic())
            signal = threading.Thread(target=release_in_flight, daemon=True)
            signal.start()
            try:
                with (mock.patch.object(server, '_retire_before_writer'),
                      mock.patch.object(server, '_stop_supervisor', side_effect=supervisor_stop),
                      mock.patch.object(service, 'close', wraps=service.close) as close,
                      mock.patch.object(self.writer, '_stop_attempt', return_value=attempt),
                      mock.patch.object(self.writer, 'settle_service_stop', side_effect=settle_writer)):
                    server._stop_owned(attempt)
                    close.assert_called_once_with(attempt.work)
            finally:
                release.set()
                signal.join(3)
            self.assertLess(time.monotonic(), attempt.work)
        self.assertEqual(ordering, [('submit', Q), 'supervisor-stopped', 'writer-settle'])
        self.assertEqual(len(failures), 1)

    def test_existing_envelope_unchanged(self):
        relay = self.admitted(self.send(to='platform.implementer'))
        with closing(store_layout.open_ledger(self.root, P)) as conn:
            result = queries.read(conn, relay, 'implementer', 20000)
        self.assertEqual(tuple(result.envelope), (
            'handle', 'kind', 'sender', 'to', 'cc', 'subject', 'parent', 'parent_id',
            'verdict', 'needs', 'created_at', 'imported'))
        self.assertEqual(result.envelope['to'], ['implementer'])

    def test_foreign_read_misses_unknown(self):
        relay = self.make_relay(delivered=False)
        for rid, seat in (('not-a-relay', Q), (relay, 'not-the-recipient'), (relay, Q)):
            with self.subTest(rid=rid, seat=seat):
                with self.assertRaises(queries.ForeignReadRefused):
                    self.read(rid, seat=seat, release=lambda *_: self.fail('release called on miss'))
        self.assertEqual(self.opened(relay), [(None,)])
        self.write(lambda conn: conn.execute(
            'INSERT INTO xproject_deliveries VALUES (?,?,?,?)', (relay, Q, '0' * 64, 100)).close())
        with self.assertRaises(queries.ForeignReadRefused):
            self.read(relay, release=lambda *_: self.fail('release called on digest mismatch'))
        self.assertEqual(self.opened(relay), [(None,)])

    def test_delivered_admission_releases(self):
        relay = self.make_relay()
        digest = self.durable('SELECT body_sha256 FROM relays WHERE id=?', (relay,))[0][0]
        calls = []

        def release(conn, target):
            calls.append(target)
            self.assertTrue(xproject.release(conn, target))
            return True

        with self.assertRaises(queries.ForeignReadRefused):
            self.read(relay, release=lambda conn, target: target.recipient_role == 'cc')
        self.assertEqual(self.opened(relay), [(None,)])
        self.read(relay, release=release)
        self.assertEqual(calls, [queries.ForeignReadTarget(relay, digest, P, Q, Q, 'to')])

    def test_foreign_read_release_fault_not_ready(self):
        relay = self.make_relay()
        fault = sqlite3.OperationalError('fixture release fault')

        def broken(_conn, _target):
            raise fault

        with self.assertRaises(sqlite3.Error) as caught:
            self.read(relay, release=broken)
        self.assertIs(caught.exception, fault)
        self.assertEqual(self.opened(relay), [(None,)])

    def test_activity_note_best_effort(self):
        relay = self.make_relay()
        self.read(relay)
        files = frozenset({self.writer.ledger_file(Q)})

        def note(conn):
            queries.note_foreign_activity(conn, Q, 21000)
            raise sqlite3.OperationalError('fixture note failure')

        with self.assertRaisesRegex(sqlite3.OperationalError, 'fixture note failure'):
            self.writer.submit(Q, Job(note, files))
        with closing(store_layout.open_ledger(self.root, Q)) as conn:
            self.assertEqual(conn.execute('SELECT * FROM seat_activity').fetchall(), [])
        self.assertEqual(self.opened(relay), [(20000,)])

        def successful_note(conn):
            queries.note_foreign_activity(conn, Q, 22000)
            return api_writer.JobOutcome(True, None)

        self.assertTrue(self.writer.submit(Q, Job(successful_note, files)).commit)
        with closing(store_layout.open_ledger(self.root, Q)) as conn:
            self.assertEqual(conn.execute('SELECT * FROM seat_activity').fetchall(), [(Q, 22000)])

    def test_foreign_read_guard_keeps_writer_policy(self):
        relay = self.make_relay()
        check = self.make_release_policy_probe(relay)

        for fail in (False, True):
            def run(turn):
                if fail:
                    with self.assertRaises(queries.ForeignReadRefused):
                        queries.foreign_read(turn, relay, queries.ForeignReader(Q, Q), 22000,
                                             release=lambda conn, target: check(conn, target, fail))
                else:
                    queries.foreign_read(turn, relay, queries.ForeignReader(Q, Q), 22000,
                                         release=check)
                self.assertEqual(turn.sender._guards, [])
                self.assertIsNotNone(turn.sender._writer_authorizer)
                return api_writer.JobOutcome(not fail, None)

            outcome = self.writer.submit_transfer(api_writer.TransferJob(P, run))
            self.assertEqual(outcome.commit, not fail)

    def make_release_policy_probe(self, relay):
        def check(conn, target, fail=False):
            self.assertIsInstance(conn, api_writer.TurnConnection)
            self.assertTrue(conn.in_transaction)
            self.assertEqual(len(conn._guards), 1)
            self.assertIsNotNone(conn._writer_authorizer)
            self.assertEqual(target.relay_id, relay)
            if fail:
                raise RuntimeError('fixture semantic refusal')
            return xproject.release(conn, target)
        return check


class ForeignInboxTests(admission._SubmitServiceFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.without_transfer_recovery()

    seed = admission.CrossProjectAdmission.seed
    send = admission.CrossProjectAdmission.send
    durable = admission.CrossProjectAdmission.durable
    admitted = admission.CrossProjectAdmission.admitted
    write = admission.CrossProjectAdmission.write
    def first_relay(self):
        relay = ForeignReadTests.make_relay(self)
        # Admission commits the delivery in P. The catalogue projection is a later job.
        self.catalogue_rows(insert=[relay])
        return relay

    def binding(self):
        return remote_binding(self, lambda: 21000, 'remote')

    def listing(self, binding, *, limit=2, **kwargs):
        return RelayReadsService(self.context).inbox_foreign(dict(limit=str(limit), **kwargs), binding)

    def catalogue_rows(self, *, insert=(), delete=()):
        with closing(store_layout.open_catalogue(self.root)) as conn:
            conn.executemany('DELETE FROM xproject_inbox WHERE relay_id=?',
                             ((rid,) for rid in delete)).close()
            conn.executemany(
                'INSERT INTO xproject_inbox '
                '(source_project_id, relay_id, receiver_project_id, seat_id, role, delivered_at)'
                ' VALUES (?,?,?,?,?,?)',
                ((P, rid, Q, Q, 'to', 30000) for rid in insert)).close()
            conn.commit()

    def clones(self, relay, count):
        ids = [str(UUID(int=1000000 + i)) for i in range(count)]

        def insert(conn):
            # Keep all source ledger facts in P, but give every copy a new identity.
            conn.executemany(
                'INSERT INTO relays (id,handle,project_id,team_instance_id,bundle_id,kind,verdict,needs,'
                ' subject,sender_seat_id,sender_role,created_at,body_sha256,meta_sha256,body_bytes,'
                ' header_bytes) SELECT ?,?,project_id,team_instance_id,bundle_id,kind,verdict,needs,'
                ' subject,sender_seat_id,sender_role,?,body_sha256,meta_sha256,body_bytes,header_bytes'
                ' FROM relays WHERE id=?',
                ((rid, 100 + i, 101000 + i, relay) for i, rid in enumerate(ids))).close()
            conn.executemany('INSERT INTO bodies SELECT ?,body FROM bodies WHERE relay_id=?',
                             ((rid, relay) for rid in ids)).close()
            conn.executemany(
                'INSERT INTO xproject_transfers SELECT ?,receiver_project_id,body_sha256,state,reason,'
                ' created_at,changed_at,? FROM xproject_transfers WHERE relay_id=?',
                ((rid, 100 + i, relay) for i, rid in enumerate(ids))).close()
            conn.executemany(
                'INSERT INTO xproject_recipients SELECT ?,receiver_project_id,seat_id,address,role,NULL'
                ' FROM xproject_recipients WHERE relay_id=?', ((rid, relay) for rid in ids)).close()
            conn.executemany(
                'INSERT INTO xproject_deliveries SELECT ?,receiver_project_id,body_sha256,30000'
                ' FROM xproject_deliveries WHERE relay_id=?', ((rid, relay) for rid in ids)).close()

        self.write(insert)
        self.catalogue_rows(insert=ids)
        return ids

    def reply_setup(self):
        target = self.first_relay()
        handle = self.durable('SELECT handle FROM relays WHERE id=?', (target,))[0][0]
        binding = self.binding()
        return target, handle, '#' + str(handle) + '@project', binding

    def reply(self, binding, key, **fields):
        payload = draft(to='platform.planner@project', **fields)
        outcome = api_submit.SubmitService(self.context).run({
            'draft_base64': base64.b64encode(payload).decode(), 'submission_key': key,
        }, binding)
        self.assertNotIsInstance(outcome, api_protocol.ComponentRefusal, outcome)
        return outcome['relay_id']

    def allow_reply(self):
        def allow(conn):
            conn.execute(
                "INSERT INTO cross_project_allows(receiver_project_id,revision,granted_at,granted_by)"
                " VALUES (?,1,1,'operator')", (P,)).close()
            return api_writer.JobOutcome(True, None)

        self.assertTrue(self.writer.submit(Q, Job(
            allow, frozenset({self.writer.ledger_file(Q)}))).commit)

    def read_reply_foreign(self, relay):
        return self.writer.submit_transfer(api_writer.TransferJob(
            Q, lambda turn: api_writer.JobOutcome(True, queries.foreign_read(
                turn, relay, queries.ForeignReader(P, 'planner'), 31000,
                release=xproject.release)))).value

    def test_reply_envelope_parent(self):
        target, handle, spelling, binding = self.reply_setup()
        self.allow_reply()
        reply = self.reply(binding, 'parent', parent=spelling)
        with closing(store_layout.open_ledger(self.root, Q)) as conn:
            local = queries.read(conn, reply, Q, 30000)
            candidate = reads.read_candidate(conn, reply, Q)
            self.assertEqual(candidate.result['envelope']['parent_project'], 'project')
        remote = self.read_reply_foreign(reply)
        for result in (local, remote):
            self.assertEqual({key: result.envelope[key]
                              for key in ('parent', 'parent_id', 'parent_project')},
                             dict(parent=handle, parent_id=target, parent_project='project'))

    def test_listing_answered_after_reply(self):
        target, _, spelling, binding = self.reply_setup()
        row, = self.listing(binding)['rows']
        self.assertEqual((row['relay_id'], row['state']), (target, 'unanswered'))
        self.reply(binding, 'listing-reply', parent=spelling)
        row, = self.listing(binding)['rows']
        self.assertEqual((row['relay_id'], row['state']), (target, 'answered'))

    def test_foreign_ref_read_lines(self):
        _, _, spelling, binding = self.reply_setup()
        self.allow_reply()
        earlier = self.reply(binding, 'earlier')
        refs = (earlier, spelling, '#1@receiver')
        reply = self.reply(binding, 'mixed-ref', refs=refs)
        expected = [dict(ordinal=str(i), spelling=value)
                    for i, value in enumerate(refs, 1)]
        remote = self.read_reply_foreign(reply)
        with closing(store_layout.open_ledger(self.root, Q)) as conn:
            local = queries.read(conn, reply, Q, 32000)
            candidate = reads.read_candidate(conn, reply, Q)
            reads.check_candidate(self.registry, candidate)
            self.assertEqual(candidate.result['refs'], expected)
            for result in (local, remote):
                self.assertEqual(result.refs, tuple(queries.RefLine(i, value)
                                                    for i, value in enumerate(refs, 1)))
                wire = reads.project_read(conn, reply, replace(result, envelope=local.envelope))
                self.assertEqual(wire['refs'], expected)
                self.assertEqual(reads.answer_size(wire, 0),
                                 reads.answer_size(candidate.result, candidate.body_bytes))

    def test_foreign_ref_never_answers(self):
        for i, control in enumerate(('parent', 'answers')):
            with self.subTest(control=control):
                if i:
                    self.doCleanups()
                    self.setUp()
                target, _, spelling, binding = self.reply_setup()
                self.reply(binding, 'ref-only', refs=(spelling,))
                self.assertEqual(self.durable('SELECT opened_at FROM xproject_recipients'
                                              ' WHERE relay_id=?', (target,)), [(None,)])
                row, = self.listing(binding)['rows']
                self.assertEqual(row['state'], 'unanswered')
                if control == 'answers':
                    ForeignReadTests.read(self, target)
                self.reply(binding, 'reply-control',
                           **{control: spelling if control == 'parent' else (spelling,)})
                row, = self.listing(binding)['rows']
                self.assertEqual(row['state'], 'answered')

    def test_listing_confirmed_only(self):
        relay = self.first_relay()
        binding = self.binding()
        self.catalogue_rows(insert=['catalogue-only'])
        state = replace(self.states['planner'], binding=binding)
        result = api_protocol.dispatch_api(state, api_wire.ApiRequest(
            str(state.last_request_id + 1), 'relay.inbox-foreign', {'limit': '2'}),
            self.runtime, self.registry, self.ports).response
        self.assertIn('result', result, result)
        rows = result['result']['rows']
        self.assertEqual([row['relay_id'] for row in rows], [relay])
        self.assertEqual(rows[0]['source_project'], 'project')
        self.assertEqual(rows[0]['sender'], 'platform.planner@project')
        self.assertEqual(rows[0]['state'], 'unanswered')
        self.assertIsNone(result['result']['next_before_seq'])
        self.assertEqual(self.durable('SELECT opened_at FROM xproject_recipients'), [(None,)])

    def test_listing_all_dropped_page_moves_on(self):
        relay = self.first_relay()
        binding = self.binding()
        self.catalogue_rows(insert=['catalogue-only-1', 'catalogue-only-2'])
        page = self.listing(binding)
        self.assertEqual(page['rows'], [])
        self.assertIsNotNone(page['next_before_seq'])
        older = self.listing(binding, before_seq=page['next_before_seq'])
        self.assertEqual([row['relay_id'] for row in older['rows']], [relay])
        self.assertIsNone(older['next_before_seq'])

    def test_listing_large_tie_group(self):
        relay = self.first_relay()
        binding = self.binding()
        self.catalogue_rows(delete=[relay], insert=[relay])
        clones = self.clones(relay, 1000)
        page = self.listing(binding, limit=500, since_ms='30000')
        found = [row['relay_id'] for row in page['rows']]
        self.assertEqual(len(found), 500)
        for size in (500, 1):
            page = self.listing(binding, limit=500, since_ms='30000',
                                before_seq=page['next_before_seq'])
            self.assertEqual(len(page['rows']), size)
            found.extend(row['relay_id'] for row in page['rows'])
        self.assertEqual(found, [*reversed(clones), relay])
        self.assertIsNone(page['next_before_seq'])

    def test_listing_removal_and_insertion(self):
        relay = self.first_relay()
        binding = self.binding()
        second, third, fourth = self.clones(relay, 3)
        page = self.listing(binding)
        self.assertEqual([r['relay_id'] for r in page['rows']], [fourth, third])
        self.catalogue_rows(delete=[second, fourth], insert=[fourth])
        page = self.listing(binding, before_seq=page['next_before_seq'])
        self.assertEqual([r['relay_id'] for r in page['rows']], [relay])
        self.assertIsNone(page['next_before_seq'])
        self.assertEqual(self.listing(binding)['rows'][0]['relay_id'], fourth)

    def test_listing_high_water_deletion(self):
        relay = self.first_relay()
        binding = self.binding()
        newer, newest = self.clones(relay, 2)
        page = self.listing(binding, limit=1)
        self.catalogue_rows(delete=[relay, newer, newest], insert=[relay])
        self.assertEqual(self.listing(binding, before_seq=page['next_before_seq'])['rows'], [])
        self.assertEqual([r['relay_id'] for r in self.listing(binding)['rows']], [relay])

    def test_listing_range_invalid_args(self):
        self.first_relay()
        binding = self.binding()
        with mock.patch.object(self.writer, 'read_declared') as read:
            for kwargs in ({'before_seq': '0'}, {'before_seq': str(2**63)},
                           {'since_ms': str(2**48)}):
                with self.subTest(kwargs=kwargs):
                    self.assertEqual(self.listing(binding, **kwargs),
                                     api_protocol.ComponentRefusal('E_API_PROTOCOL', 'invalid_args'))
            read.assert_not_called()

    def test_listing_stale_session(self):
        self.first_relay()
        binding = self.binding()
        with mock.patch.object(self.writer, 'read_declared',
                               wraps=self.writer.read_declared) as read:
            self.assertEqual(self.listing(replace(binding, generation=binding.generation + 1)),
                             api_protocol.ComponentRefusal('E_API_AUTH', 'session_not_current'))
            self.assertEqual(read.call_count, 1)
            self.assertEqual(read.call_args.args[0].ledgers, {Q: 'read'})

    def test_relay_inbox_unchanged(self):
        relay = self.admitted(self.send(to='platform.implementer'))
        with closing(store_layout.open_catalogue(self.root)) as conn:
            conn.execute("INSERT OR IGNORE INTO project_routes(project_id,name,state,created_at)"
                         " VALUES (?,'project','active',1)", (P,)).close()
            conn.commit()
        result = RelayReadsService(self.context).inbox({
            'limit': '1', 'seat_address': 'platform.implementer@project'})
        self.assertEqual(result['rows'][0]['relay_id'], relay)
        self.assertEqual(tuple(result['rows'][0]), (
            'relay_id', 'handle', 'created_at', 'sender', 'subject', 'subject_over_bound', 'needs', 'state'))
