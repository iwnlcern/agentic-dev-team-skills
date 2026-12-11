"""A delivered foreign relay reaches its addressed seat through delivery (xproject erratum 7)."""
import contextlib
import sqlite3
from contextlib import closing
import base64
import threading
import time
from types import SimpleNamespace
from uuid import UUID
import unittest
from unittest import mock

from relay_engine import api_delivery, api_keys, api_protocol, api_sessions, api_submit, api_writer
from relay_engine import api_platform, api_registry, api_xproject, delivery_state, errors
from relay_engine import queries, store_layout, strings, xproject
from relay_engine.api_protocol import ComponentRefusal
from relay_engine.tests import test_xproject_admission as admission
from relay_engine.tests.test_api_writer import Job
from relay_engine.tests.test_submit import draft
from relay_engine.tests import test_api_delivery as delivery_tests
from relay_engine.tests import test_xproject_reads as reads_tests


P, Q = admission.P, admission.Q
STORE = 'foreign-delivery-store'


class ForeignDeliveryFixture(admission._SubmitServiceFixture):
    seed = admission.CrossProjectAdmission.seed
    send = admission.CrossProjectAdmission.send
    durable = admission.CrossProjectAdmission.durable
    admitted = admission.CrossProjectAdmission.admitted
    write = admission.CrossProjectAdmission.write
    first_relay = reads_tests.ForeignInboxTests.first_relay
    catalogue_rows = reads_tests.ForeignInboxTests.catalogue_rows
    clones = reads_tests.ForeignInboxTests.clones

    def setUp(self):
        super().setUp()
        self.without_transfer_recovery()
        self.now = 40000
        self.connections_open = True
        self.delivery = delivery_state.DeliveryState(self.clock, lambda _id: self.connections_open)
        delivery_state.install_state(STORE, self.delivery)
        self.addCleanup(delivery_state.remove_state, STORE)
        self.platform = SimpleNamespace(
            delivery=api_delivery.DeliveryService(self.writer, self.clock, STORE))

    def clock(self):
        self.now += 1
        return self.now

    def sign_in(self, host_session='remote'):
        if getattr(self, 'key', None) is None:
            def provision(conn):
                conn.execute("UPDATE seats SET state='vacant' WHERE id=?", (Q,)).close()
                return api_writer.JobOutcome(True, api_keys.issue_occupant_key(conn, Q, self.clock()))

            self.key = self.writer.submit(Q, Job(provision, frozenset({self.writer.ledger_file(Q)}))).value
            with closing(store_layout.open_catalogue(self.root)) as catalogue, catalogue:
                store_layout.add_key_route(catalogue, self.key[0], Q, self.clock())
        result = api_sessions.SessionService(self.writer, self.clock).run('session.sign-in', dict(
            key_id=self.key[0], key_secret=self.key[1], host='codex', host_session_id=host_session,
            operation_key=host_session), None)
        self.assertIsInstance(result, api_protocol.SessionOutcome, result)
        return result.binding

    def claim(self, binding, relay, holder='holder'):
        result = api_delivery._handle_claim(
            {'relay_id': relay, 'holder_id': holder, 'holder_kind': 'drain'},
            binding, self.platform, connection_id=holder)
        self.assertEqual(result, {'claimed': 'true'})

    def acknowledge(self, binding, relay, holder='holder'):
        return api_delivery._handle_acknowledge(
            {'relay_id': relay, 'holder_id': holder}, binding, self.platform)

    def marks(self):
        return self.q_rows('SELECT relay_id, source_project_id, seat_id, delivered_at,'
                           ' delivered_generation, opened_seen_at FROM foreign_deliveries'
                           ' ORDER BY relay_id')

    def q_rows(self, sql, args=()):
        with closing(store_layout.open_ledger(self.root, Q)) as conn:
            return conn.execute(sql, args).fetchall()

    def clone(self, relay, number, *, body_sha256=None, seat=None):
        """Copy relay in P under a new id, delivered to Q, and project it into the catalogue."""
        rid = str(UUID(int=3000000 + number))

        def insert(conn):
            conn.execute(
                'INSERT INTO relays (id,handle,project_id,team_instance_id,bundle_id,kind,verdict,needs,'
                ' subject,sender_seat_id,sender_role,created_at,body_sha256,meta_sha256,body_bytes,'
                ' header_bytes) SELECT ?,?,project_id,team_instance_id,bundle_id,kind,verdict,needs,'
                ' subject,sender_seat_id,sender_role,?,body_sha256,meta_sha256,body_bytes,'
                ' header_bytes FROM relays WHERE id=?', (rid, 300 + number, 99000 + number, relay)).close()
            conn.execute('INSERT INTO bodies SELECT ?,body FROM bodies WHERE relay_id=?', (rid, relay)).close()
            conn.execute(
                'INSERT INTO xproject_transfers SELECT ?,receiver_project_id,body_sha256,state,reason,'
                ' created_at,changed_at,? FROM xproject_transfers WHERE relay_id=?',
                (rid, 300 + number, relay)).close()
            conn.execute(
                'INSERT INTO xproject_recipients SELECT ?,receiver_project_id,coalesce(?,seat_id),address,'
                'role,NULL FROM xproject_recipients WHERE relay_id=?', (rid, seat, relay)).close()
            conn.execute(
                'INSERT INTO xproject_deliveries SELECT ?,receiver_project_id,coalesce(?,body_sha256),30000'
                ' FROM xproject_deliveries WHERE relay_id=?', (rid, body_sha256, relay)).close()

        self.write(insert)
        self.catalogue_rows(insert=[rid])
        return rid

    def open_in_p(self, relay, at=33000):
        self.write(lambda conn: conn.execute(
            'UPDATE xproject_recipients SET opened_at=? WHERE relay_id=?', (at, relay)).close())

    def local_relay(self, binding, number):
        payload = draft(to='remote.implementer', subject=f'local {number}')
        outcome = api_submit.SubmitService(self.context).run({
            'draft_base64': base64.b64encode(payload).decode(), 'submission_key': f'local-{number}',
        }, binding)
        self.assertIsInstance(outcome, dict, outcome)
        return outcome['relay_id']

    def listing(self, binding, limit=20):
        result = api_delivery._handle_list({'claim': 'false', 'limit': str(limit)}, binding,
                                           self.platform, connection_id='list')
        self.assertIsInstance(result, dict, result)
        return result

    def waiting(self, binding, limit=20, instance='doorbell', after=None):
        args = {'instance_id': instance, 'timeout_ms': '0', 'limit': str(limit)}
        if after is not None:
            args['after_handle'] = str(after)
        result = api_delivery._handle_wait(args, binding, self.platform, connection_id=instance)
        self.assertIsInstance(result, dict, result)
        return result

    def ids(self, result):
        return [row['relay_id'] for row in result['rows']]

    def subject(self, relay):
        return self.durable('SELECT subject FROM relays WHERE id=?', (relay,))[0][0]

    def sweep_worker(self):
        from relay_engine import supervision

        output = supervision.ROW_BUILDERS['xproject_sweep'](supervision.RowContext(
            operation_ports={}, deliver=None, notifier='', store=self.writer, queue=None))
        [spec] = output.specs
        return spec

    def rows_of(self, path):
        """Every table's rows, read through a fresh read-only connection (WAL-safe)."""
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as conn:
            tables = [name for (name,) in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                " ORDER BY name")]
            return {name: sorted(conn.execute('SELECT * FROM "%s"' % name).fetchall(), key=repr)
                    for name in tables}

    def outside_q(self):
        return (self.rows_of(store_layout.ledger_path(self.root, P)),
                self.rows_of(store_layout.catalogue_path(self.root)))

    def second_source(self):
        """Add a catalogue row for source R, whose read the test answers with one offer."""
        source, relay = 'dddddddd-dddd-4ddd-8ddd-dddddddddddd', str(UUID(int=11))
        with closing(store_layout.open_catalogue(self.root)) as conn:
            conn.execute(
                'INSERT INTO xproject_inbox (source_project_id, relay_id, receiver_project_id,'
                " seat_id, role, delivered_at) VALUES (?,?,?,?,'to',30000)",
                (source, relay, Q, Q)).close()
            conn.commit()
        answer = ('other', queries.OfferResult(
            {(source, relay, Q): queries.ForeignOffer(relay, 7, 'SITREP', 31000, 'other.planner', 'from R')},
            frozenset(), frozenset()))
        return source, relay, answer

    def mark_step(self, relay, generation, at_ms):
        def run(conn):
            conn.execute('BEGIN IMMEDIATE').close() if not conn.in_transaction else None
            return api_writer.JobOutcome(True, queries.mark_foreign_delivered_step(
                conn, relay, P, Q, generation, at_ms))
        return self.writer.submit(Q, Job(run, frozenset({self.writer.ledger_file(Q)}))).value


class ForeignAcknowledgementTests(ForeignDeliveryFixture, unittest.TestCase):
    def test_foreign_acknowledgement_marks_once_per_generation(self):
        relay = self.first_relay()
        first = self.sign_in('first')
        self.claim(first, relay)
        self.assertEqual(self.acknowledge(first, relay), {'outcome': 'first'})
        [(_, source, seat, delivered_at, generation, opened)] = self.marks()
        self.assertEqual((source, seat, generation, opened), (P, Q, first.generation, None))
        self.assertEqual(self.acknowledge(first, relay), {'outcome': 'repeat'})
        second = self.sign_in('second')
        self.assertGreater(second.generation, first.generation)
        self.claim(second, relay, 'later')
        self.assertEqual(self.acknowledge(second, relay, 'later'), {'outcome': 'reoffer'})
        self.assertEqual(self.mark_step(relay, first.generation, self.clock()), 'stale')
        [(_, _, _, kept, raised, _)] = self.marks()
        self.assertEqual((kept, raised), (delivered_at, second.generation))

    def test_foreign_reoffer_raises_the_generation(self):
        relay = self.first_relay()
        first = self.sign_in('first')
        self.claim(first, relay)
        self.acknowledge(first, relay)
        second = self.sign_in('second')
        self.claim(second, relay, 'later')
        self.assertEqual(self.acknowledge(second, relay, 'later'), {'outcome': 'reoffer'})
        self.assertEqual(self.marks()[0][4], second.generation)
        self.assertEqual(self.ids(self.waiting(second)), [])
        self.assertEqual(self.mark_step(relay, first.generation, self.clock()), 'stale')

    def test_foreign_acknowledgement_refuses_non_recipient(self):
        relay = self.first_relay()
        binding = self.sign_in()
        self.catalogue_rows(delete=[relay])
        before = self.q_rows('SELECT * FROM recipients ORDER BY rowid')
        self.claim(binding, relay)
        self.assertEqual(self.acknowledge(binding, relay),
                         ComponentRefusal('E_API_CONFLICT', 'not_a_recipient'))
        self.assertEqual(self.marks(), [])
        self.assertEqual(self.q_rows('SELECT * FROM recipients ORDER BY rowid'), before)

    def test_foreign_acknowledgement_refuses_a_cc_row(self):
        relay = self.first_relay()
        binding = self.sign_in()
        with closing(store_layout.open_catalogue(self.root)) as conn:
            conn.execute("DELETE FROM xproject_inbox WHERE relay_id=?", (relay,)).close()
            conn.execute(
                'INSERT INTO xproject_inbox (source_project_id, relay_id, receiver_project_id,'
                " seat_id, role, delivered_at) VALUES (?,?,?,?,'cc',30000)", (P, relay, Q, Q)).close()
            conn.commit()
        self.claim(binding, relay)
        self.assertEqual(self.acknowledge(binding, relay),
                         ComponentRefusal('E_API_CONFLICT', 'not_a_recipient'))
        self.assertEqual(self.marks(), [])

    def test_foreign_acknowledgement_writes_nothing_outside_q(self):
        relay = self.first_relay()
        binding = self.sign_in()
        before = self.outside_q()
        self.claim(binding, relay)
        self.assertEqual(self.acknowledge(binding, relay), {'outcome': 'first'})
        self.assertEqual(self.outside_q(), before)

    def test_foreign_acknowledgement_job_checks_the_claim_again(self):
        relay = self.first_relay()
        binding = self.sign_in()
        self.claim(binding, relay)
        real_source = api_delivery._foreign_source

        def then_lapse(*args):
            source = real_source(*args)
            # The drain claim's connection closes after the catalogue read, before the job.
            self.connections_open = False
            return source

        with mock.patch.object(api_delivery, '_foreign_source', side_effect=then_lapse):
            self.assertEqual(self.acknowledge(binding, relay),
                             ComponentRefusal('E_API_CONFLICT', 'claim_not_held'))
        self.assertEqual(self.marks(), [])

    def test_foreign_acknowledgement_on_catalogue_refusal_writes_nothing(self):
        relay = self.first_relay()
        binding = self.sign_in()
        self.claim(binding, relay)
        for fault in (api_writer.WriterUnavailable('stopped'), store_layout.LayoutFault('missing'),
                      api_writer.UndeclaredFile()):
            with self.subTest(fault=type(fault).__name__), \
                    mock.patch.object(self.writer, 'read_catalogue', side_effect=fault):
                self.assertEqual(self.acknowledge(binding, relay),
                                 ComponentRefusal('E_API_UNAVAILABLE', 'runtime_not_ready'))
                self.assertEqual(self.marks(), [])
        self.assertEqual(self.acknowledge(binding, relay), {'outcome': 'first'})



class FeedTests(ForeignDeliveryFixture, unittest.TestCase):
    def test_foreign_arrival_is_offered_to_its_to_seat(self):
        relay = self.first_relay()
        result = self.waiting(self.sign_in())
        self.assertEqual(result['rows'], [{
            'relay_id': relay, 'sender': 'platform.planner', 'subject': self.subject(relay),
            'reoffer': 'false', 'source_project': 'project'}])
        self.assertEqual(result['foreign_more'], 'false')
        self.assertEqual((result['more'], result['newest_handle']), ('0', None))

    def test_acknowledged_foreign_arrival_is_not_offered_again(self):
        relay = self.first_relay()
        first = self.sign_in('first')
        self.claim(first, relay)
        self.assertEqual(self.acknowledge(first, relay), {'outcome': 'first'})
        self.assertEqual(self.ids(self.listing(first)), [])
        second = self.sign_in('second')
        [row] = self.listing(second)['rows']
        self.assertEqual((row['relay_id'], row['reoffer']), (relay, 'true'))

    def test_new_arrival_reaches_past_settled_history(self):
        relay = self.first_relay()
        binding = self.sign_in()
        acknowledged = [relay] + [self.clone(relay, n) for n in range(1, 4)]
        opened = [self.clone(relay, n) for n in range(4, 8)]
        for number, rid in enumerate(acknowledged):
            self.claim(binding, rid, f'h{number}')
            self.assertEqual(self.acknowledge(binding, rid, f'h{number}'), {'outcome': 'first'})
        for rid in opened:
            self.open_in_p(rid)
        self.assertEqual(self.ids(self.listing(binding, limit=100)), [])
        self.assertEqual({row[0] for row in self.marks() if row[5] is not None}, set(opened))
        arrival = self.clone(relay, 9)
        self.assertEqual(self.ids(self.listing(binding, limit=2)), [arrival])

    def test_opened_foreign_arrival_is_settled_and_not_offered(self):
        relay = self.first_relay()
        binding = self.sign_in()
        self.writer.submit_transfer(api_writer.TransferJob(
            P, lambda turn: api_writer.JobOutcome(True, queries.foreign_read(
                turn, relay, queries.ForeignReader(Q, Q), 34000, release=xproject.release))))
        self.assertEqual(self.ids(self.listing(binding)), [])
        [(_, source, seat, delivered_at, _, opened_seen)] = self.marks()
        self.assertEqual((source, seat, delivered_at), (P, Q, None))
        self.assertIsNotNone(opened_seen)
        with mock.patch.object(queries, 'confirm_foreign_offers',
                               wraps=queries.confirm_foreign_offers) as confirm:
            self.assertEqual(self.ids(self.listing(binding)), [])
            confirm.assert_not_called()

    def test_unconfirmed_foreign_candidate_is_not_offered(self):
        relay = self.first_relay()
        binding = self.sign_in()
        self.claim(binding, relay)
        self.acknowledge(binding, relay)
        cases = {
            'digest': self.clone(relay, 1, body_sha256='b' * 64),
            'seat': self.clone(relay, 2, seat=P),
            'denied': self.clone(relay, 3),
            'missing': str(UUID(int=8)),
        }
        self.catalogue_rows(insert=[cases['missing']])
        real = xproject.release

        def release(conn, target):
            return False if target.relay_id == cases['denied'] else real(conn, target)

        with mock.patch.object(xproject, 'release', release):
            result = self.listing(binding)
        self.assertEqual(result['rows'], [])
        self.assertEqual(result['foreign_more'], 'true')

    def test_unserved_source_drops_only_its_rows(self):
        relay = self.first_relay()
        binding = self.sign_in()
        absent = 'cccccccc-cccc-4ccc-8ccc-cccccccccccc'
        with closing(store_layout.open_catalogue(self.root)) as conn:
            conn.execute(
                'INSERT INTO xproject_inbox (source_project_id, relay_id, receiver_project_id,'
                " seat_id, role, delivered_at) VALUES (?,?,?,?,'to',30000)",
                (absent, str(UUID(int=9)), Q, Q)).close()
            conn.commit()
        result = self.listing(binding)
        self.assertEqual((self.ids(result), result['foreign_more']), ([relay], 'true'))
        read = self.writer.read

        def unserved(project, fn):
            if project == P:
                raise api_writer.WriterUnavailable('project_not_served')
            return read(project, fn)

        with mock.patch.object(self.writer, 'read', side_effect=unserved):
            result = self.listing(binding)
        self.assertEqual((self.ids(result), result['foreign_more']), ([], 'true'))
        self.assertEqual(self.ids(self.listing(binding)), [relay])

    def test_store_wide_refusal_ends_the_foreign_part(self):
        relay = self.first_relay()
        binding = self.sign_in()
        local = self.local_relay(binding, 1)
        # A second source, R, whose read the test answers, so P's refusal decides the outcome.
        other_source, other_relay, other_answer = self.second_source()
        read, read_catalogue = self.writer.read, self.writer.read_catalogue

        def sources(fault):
            def run(project, fn):
                if project == other_source:
                    return other_answer
                if project == P and fault is not None:
                    raise fault
                return read(project, fn)
            return run

        def probe_refuses(fault):
            # The scan is the first catalogue read; the probe after a source fault is the second.
            calls = []

            def run(fn):
                calls.append(fn)
                if len(calls) > 1 and fault is not None:
                    raise fault
                return read_catalogue(fn)
            return run

        store_wide, one_source = [local], [local, other_relay]
        for name, source_fault, probe_fault, expected, more in (
                ('healthy', None, None, [local, relay, other_relay], 'false'),
                ('stopped', api_writer.WriterUnavailable('stopped'), None, store_wide, 'true'),
                ('store held', api_writer.WriterUnavailable('store_held'), None, store_wide, 'true'),
                ('not served', api_writer.WriterUnavailable('project_not_served'), None, one_source, 'true'),
                ('layout, catalogue refuses', store_layout.LayoutFault('missing'),
                 api_writer.WriterUnavailable('stopped'), store_wide, 'true'),
                ('layout, one source', store_layout.LayoutFault('missing'), None, one_source, 'true'),
                ('undeclared, one source', api_writer.UndeclaredFile(), None, one_source, 'true')):
            with self.subTest(name), \
                    mock.patch.object(self.writer, 'read', side_effect=sources(source_fault)), \
                    mock.patch.object(self.writer, 'read_catalogue',
                                      side_effect=probe_refuses(probe_fault)):
                result = self.listing(binding)
            self.assertEqual(sorted(self.ids(result)), sorted(expected), name)
            self.assertEqual((result['foreign_more'], result['more']), (more, '0'), name)

    def test_unexpected_source_fault_drops_only_that_source(self):
        relay = self.first_relay()
        binding = self.sign_in()
        local = self.local_relay(binding, 1)
        other_source, other_relay, other_answer = self.second_source()
        read = self.writer.read
        for fault in (ValueError('bad source data'), TypeError('bad source data')):
            def failing(project, fn, fault=fault):
                if project == other_source:
                    return other_answer
                if project == P:
                    raise fault
                return read(project, fn)

            with self.subTest(type(fault).__name__), \
                    mock.patch.object(self.writer, 'read', side_effect=failing), \
                    mock.patch.object(strings, 'report_diagnostic') as diagnostic:
                result = self.listing(binding)
            self.assertEqual(sorted(self.ids(result)), sorted([local, other_relay]))
            self.assertEqual((result['foreign_more'], result['more']), ('true', '0'))
            diagnostic.assert_called_once_with(fault)
        self.assertEqual(self.ids(self.listing(binding)), [local, relay])

    def test_expected_source_fault_writes_no_diagnostic(self):
        self.first_relay()
        binding = self.sign_in()
        read = self.writer.read

        def failing(project, fn):
            if project == P:
                raise errors.error_for('E-SCHEMA-MISMATCH', found='x')
            return read(project, fn)

        with mock.patch.object(self.writer, 'read', side_effect=failing), \
                mock.patch.object(strings, 'report_diagnostic') as diagnostic:
            result = self.listing(binding)
        self.assertEqual((result['rows'], result['foreign_more']), ([], 'true'))
        diagnostic.assert_not_called()

    def test_catalogue_fault_never_fails_a_local_wait(self):
        self.first_relay()
        binding = self.sign_in()
        local = self.local_relay(binding, 1)
        for fault, reported in ((errors.error_for('E-SCHEMA-MISMATCH', found='x'), False),
                                (RuntimeError('catalogue'), True)):
            with self.subTest(type(fault).__name__), \
                    mock.patch.object(self.writer, 'read_catalogue', side_effect=fault), \
                    mock.patch.object(strings, 'report_diagnostic') as diagnostic:
                result = self.waiting(binding, instance=type(fault).__name__)
            self.assertEqual((self.ids(result), result['foreign_more']), ([local], 'true'))
            self.assertEqual(diagnostic.call_args_list, [mock.call(fault)] if reported else [])

    def test_foreign_cc_row_is_not_offered(self):
        relay = self.first_relay()
        binding = self.sign_in()
        with closing(store_layout.open_catalogue(self.root)) as conn:
            conn.execute('DELETE FROM xproject_inbox WHERE relay_id=?', (relay,)).close()
            conn.execute(
                'INSERT INTO xproject_inbox (source_project_id, relay_id, receiver_project_id,'
                " seat_id, role, delivered_at) VALUES (?,?,?,?,'cc',30000)", (P, relay, Q, Q)).close()
            conn.commit()
        result = self.listing(binding)
        self.assertEqual((result['rows'], result['foreign_more']), ([], 'false'))

    def test_foreign_feed_writes_nothing_outside_q(self):
        relay = self.first_relay()
        opened = self.clone(relay, 1)
        self.open_in_p(opened)
        binding = self.sign_in()
        before = self.outside_q()
        self.assertEqual(self.ids(self.waiting(binding)), [relay])
        self.assertEqual(self.ids(self.listing(binding)), [relay])
        self.claim(binding, relay)
        self.assertEqual(self.acknowledge(binding, relay), {'outcome': 'first'})
        self.assertEqual([row[0] for row in self.marks()], sorted([relay, opened]))
        self.assertEqual(self.outside_q(), before)

    def test_local_page_fields_unchanged_with_foreign_rows_present(self):
        relay = self.first_relay()
        binding = self.sign_in()
        local = [self.local_relay(binding, n) for n in (1, 2, 3)]
        handle = self.q_rows('SELECT handle FROM relays WHERE id=?', (local[0],))[0][0]
        port = self.platform.delivery.scoped(binding)
        local_fields = ('more', 'newest_handle', 'held')

        def observe(instance):
            wire = self.waiting(binding, limit=10, instance=instance, after=handle)
            page = port.read_page(binding, instance, 10, handle)
            return wire, page

        with_wire, with_page = observe('a')
        self.assertEqual(self.ids(with_wire), local[1:] + [relay])
        self.catalogue_rows(delete=[relay])
        without_wire, without_page = observe('b')
        self.assertEqual(self.ids(without_wire), local[1:])
        self.assertEqual({k: with_wire[k] for k in local_fields},
                         {k: without_wire[k] for k in local_fields})
        self.assertEqual(with_wire['held'], '1')
        self.assertEqual((with_page.more, with_page.newest_handle, with_page.held,
                          with_page.operator_pending),
                         (without_page.more, without_page.newest_handle, without_page.held,
                          without_page.operator_pending))
        self.assertEqual((with_wire['foreign_more'], without_wire['foreign_more']), ('false', 'false'))

    def test_foreign_more_cases(self):
        relay = self.first_relay()
        binding = self.sign_in()
        opened = self.clone(relay, 3)
        self.open_in_p(opened)
        settled = self.listing(binding, limit=5)
        self.assertEqual((self.ids(settled), settled['foreign_more']), ([relay], 'false'))
        second = self.clone(relay, 1)
        exact = self.listing(binding, limit=2)
        self.assertEqual((self.ids(exact), exact['foreign_more']), ([relay, second], 'false'))
        self.clone(relay, 2)
        over = self.listing(binding, limit=2)
        self.assertEqual((self.ids(over), over['foreign_more']), ([relay, second], 'true'))
        local = self.local_relay(binding, 1)
        full = self.listing(binding, limit=1)
        self.assertEqual((self.ids(full), full['foreign_more']), ([local], 'true'))
        with mock.patch.object(self.writer, 'read_catalogue',
                               side_effect=api_writer.WriterUnavailable('stopped')):
            refused = self.listing(binding, limit=5)
        self.assertEqual((self.ids(refused), refused['foreign_more']), ([local], 'true'))

    def test_acknowledgement_after_opened_settle_keeps_both(self):
        relay = self.first_relay()
        binding = self.sign_in()
        self.open_in_p(relay)
        self.assertEqual(self.ids(self.listing(binding)), [])
        self.claim(binding, relay)
        self.assertEqual(self.acknowledge(binding, relay), {'outcome': 'first'})
        [(_, _, _, delivered_at, generation, opened_seen)] = self.marks()
        self.assertIsNotNone(opened_seen)
        self.assertEqual(generation, binding.generation)
        self.assertIsNotNone(delivered_at)

    def test_opened_settle_after_acknowledgement_keeps_both(self):
        relay = self.first_relay()
        first = self.sign_in('first')
        self.claim(first, relay)
        self.assertEqual(self.acknowledge(first, relay), {'outcome': 'first'})
        [(_, _, _, delivered_at, _, _)] = self.marks()
        self.open_in_p(relay)
        second = self.sign_in('second')
        self.assertEqual(self.ids(self.listing(second)), [])
        [(_, _, _, kept, generation, opened_seen)] = self.marks()
        self.assertEqual((kept, generation), (delivered_at, first.generation))
        self.assertIsNotNone(opened_seen)

    def test_feed_answer_survives_a_failed_settle(self):
        relay = self.first_relay()
        binding = self.sign_in()
        self.open_in_p(relay)
        submit = self.writer.submit
        for fault in (OSError('disk'), errors.error_for('E-SCHEMA-MISMATCH', found='x'),
                      api_writer.WriterUnavailable('stopped'), RuntimeError('settle fails')):
            def failing(project, job, fault=fault):
                if type(job).__name__ == '_ForeignOpenedJob':
                    raise fault
                return submit(project, job)

            with self.subTest(type(fault).__name__), \
                    mock.patch.object(self.writer, 'submit', side_effect=failing):
                self.assertEqual(self.listing(binding)['rows'], [])
                self.assertEqual(self.waiting(binding)['rows'], [])
        self.assertEqual(self.marks(), [])

    def test_inbox_scan_returns_each_relay_once(self):
        relay = self.first_relay()
        with closing(store_layout.open_catalogue(self.root)) as conn:
            conn.execute(
                'INSERT INTO xproject_inbox (source_project_id, relay_id, receiver_project_id,'
                " seat_id, role, delivered_at) VALUES (?,?,?,?,'to',30000)",
                ('eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee', relay, Q, Q)).close()
            conn.commit()
            scanned = queries.foreign_inbox_scan(conn, Q, Q, skip=frozenset(), want=5)
        self.assertEqual([rid for _, rid in scanned], [relay])

    def test_reply_reaches_the_sender_seat(self):
        target = self.first_relay()
        handle = self.durable('SELECT handle FROM relays WHERE id=?', (target,))[0][0]
        binding = self.sign_in()
        reads_tests.ForeignInboxTests.allow_reply(self)
        reply = reads_tests.ForeignInboxTests.reply(
            self, binding, 'reply', parent='#' + str(handle) + '@project')
        self.sweep_worker().run_pass(50000, stop=threading.Event(), cause='tick')
        planner = self.states['planner'].binding
        result = self.listing(planner)
        self.assertIn({'relay_id': reply, 'sender': 'remote.implementer',
                       'subject': self.q_rows('SELECT subject FROM relays WHERE id=?', (reply,))[0][0],
                       'reoffer': 'false', 'source_project': 'receiver'}, result['rows'])

    def test_feed_settle_runs_outside_the_condition(self):
        relay = self.first_relay()
        binding = self.sign_in()
        self.open_in_p(relay)
        entered, release = threading.Event(), threading.Event()
        submit = self.writer.submit

        def held(project, job):
            if type(job).__name__ == '_ForeignOpenedJob':
                entered.set()
                release.wait(10)
            return submit(project, job)

        notified = threading.Event()
        errors = []

        def guarded(call):
            def run():
                try:
                    call()
                except BaseException as error:  # reported by the assertion below
                    errors.append(error)
                    entered.set()
            return run

        with mock.patch.object(self.writer, 'submit', side_effect=held):
            for number, (name, call) in enumerate((('list', lambda: self.listing(binding)),
                                                   ('wait', lambda: self.waiting(binding))), 11):
                with self.subTest(name):
                    entered.clear(); release.clear(); notified.clear()
                    reader = threading.Thread(target=guarded(call))
                    reader.start()
                    self.assertTrue(entered.wait(10), 'the settle job never started')
                    producer = threading.Thread(target=lambda: (
                        delivery_state.notify_admitted(STORE, Q), notified.set()))
                    producer.start()
                    self.assertTrue(notified.wait(2), 'notify waited for the settle job')
                    release.set()
                    reader.join(10)
                    producer.join(10)
                    self.assertFalse(reader.is_alive() or producer.is_alive())
                    self.assertEqual(errors, [])
                    self.open_in_p(self.clone(relay, number))


class WakeTests(ForeignDeliveryFixture, unittest.TestCase):
    """The delivery state sits under writer.store_id(), as api_service installs it."""

    def setUp(self):
        super().setUp()
        store = self.writer.store_id()
        self.served_state = delivery_state.DeliveryState(self.clock, lambda _id: True)
        delivery_state.install_state(store, self.served_state)
        self.addCleanup(delivery_state.remove_state, store)
        self.platform = SimpleNamespace(
            delivery=api_delivery.DeliveryService(self.writer, self.clock, store))

    def test_foreign_arrival_wakes_a_parked_wait(self):
        relay = reads_tests.ForeignReadTests.make_relay(self)
        binding = self.sign_in()
        self.assertEqual(self.durable('SELECT count(*) FROM xproject_deliveries'), [(1,)])
        condition = self.served_state.condition(Q)
        answers = []
        waiter = threading.Thread(target=lambda: answers.append(api_delivery._handle_wait(
            {'instance_id': 'doorbell', 'timeout_ms': '5000'}, binding, self.platform,
            connection_id='doorbell')))
        started = time.monotonic()
        waiter.start()
        deadline = time.monotonic() + 5
        while not condition._waiters:
            self.assertLess(time.monotonic(), deadline, 'the wait never parked')
            time.sleep(0.01)
        reports = []
        real_pass = api_xproject.xproject_project_pass

        def recorded(*args, **kwargs):
            reports.append(real_pass(*args, **kwargs))
            return reports[-1]

        with mock.patch.object(api_xproject, 'xproject_project_pass', side_effect=recorded):
            self.sweep_worker().run_pass(50000, stop=threading.Event(), cause='tick')
        waiter.join(6)
        elapsed = time.monotonic() - started
        self.assertFalse(waiter.is_alive())
        [answer] = answers
        self.assertEqual([row['relay_id'] for row in answer['rows']], [relay], answer)
        self.assertLess(elapsed, 4, 'the wait returned on its timeout, not on the wake')
        committed = [report for report in reports if report.committed]
        self.assertIn((Q,), [report.inbox_receivers for report in committed])

    def test_pass_reports_no_receiver_without_a_new_row(self):
        reads_tests.ForeignReadTests.make_relay(self)
        self.sweep_worker().run_pass(50000, stop=threading.Event(), cause='tick')
        with mock.patch.object(delivery_state, 'notify_admitted') as notify:
            report = api_xproject.xproject_project_pass(
                self.writer, P, api_xproject.ServicePrincipal('xproject_transfer'))
        self.assertTrue(report.committed, report)
        self.assertEqual(report.inbox_receivers, ())
        notify.assert_not_called()

    def test_failed_wake_keeps_the_report(self):
        reads_tests.ForeignReadTests.make_relay(self)
        other = 'ffffffff-ffff-4fff-8fff-ffffffffffff'
        real_reconcile = api_xproject._reconcile_projection
        real_store_id = self.writer.store_id

        def two_receivers(*args, **kwargs):
            report = real_reconcile(*args, **kwargs)
            return api_xproject.replace(report, inbox_receivers=(Q, other))

        for case in ('first notify raises', 'store id raises', 'store id raises unexpectedly'):
            woken = []

            def notify(store_id, project):
                woken.append(project)
                if project == Q:
                    raise RuntimeError('wake fails')

            def store_id():
                if case == 'store id raises':
                    raise api_writer.UndeclaredFile()
                if case == 'store id raises unexpectedly':
                    raise RuntimeError('store id fails')
                return real_store_id()

            with self.subTest(case), \
                    mock.patch.object(api_xproject, '_reconcile_projection', side_effect=two_receivers), \
                    mock.patch.object(delivery_state, 'notify_admitted', side_effect=notify), \
                    mock.patch.object(self.writer, 'store_id', side_effect=store_id), \
                    mock.patch.object(strings, 'report_diagnostic') as diagnostic:
                report = api_xproject.xproject_project_pass(
                    self.writer, P, api_xproject.ServicePrincipal('xproject_transfer'))
            # UndeclaredFile is an expected writer fault; a RuntimeError is not.
            self.assertEqual(diagnostic.call_count, 0 if case == 'store id raises' else 1)
            self.assertTrue(report.committed, report)
            self.assertIsNone(report.fault)
            self.assertEqual(report.inbox_receivers, (Q, other))
            self.assertEqual(woken, [Q, other] if case == 'first notify raises' else [])


class DoorbellTests(ForeignDeliveryFixture, unittest.TestCase):
    def inbox(self, relay, delivered_at, *, role='to', seat=Q, source=P):
        """Replace the relay's catalogue row: the inbox is insert-or-delete only."""
        with closing(store_layout.open_catalogue(self.root)) as conn:
            conn.execute('DELETE FROM xproject_inbox WHERE relay_id=? AND source_project_id=?',
                         (relay, source)).close()
            conn.execute(
                'INSERT INTO xproject_inbox (source_project_id, relay_id, receiver_project_id, seat_id,'
                ' role, delivered_at) VALUES (?,?,?,?,?,?)', (source, relay, Q, seat, role, delivered_at)).close()
            conn.commit()

    def doorbell(self, now_ms, threshold_ms=1000):
        def confirm(source, relay_id, seat_id):
            return api_delivery.foreign_candidate_state(self.writer, Q, source, relay_id, seat_id)

        return self.writer.read_catalogue(lambda catalogue: self.writer.read(
            Q, lambda conn: queries.foreign_doorbell_off(conn, catalogue, Q, now_ms, threshold_ms,
                                                         confirm_opened=confirm)))

    def named(self, now_ms):
        result = self.doorbell(now_ms)
        self.assertTrue(result.complete)
        return [(row.seat_id, row.relay_id) for row in result.conditions]

    def test_foreign_doorbell_off_names_an_untaken_old_arrival(self):
        relay = self.first_relay()
        # An older CC row: a walk that read it would name it first.
        cc = self.clone(relay, 61)
        self.write(lambda conn: conn.execute(
            "UPDATE xproject_recipients SET role='cc' WHERE relay_id=?", (cc,)).close())
        self.inbox(cc, 29000, role='cc')
        binding = self.sign_in()
        self.assertEqual(self.named(30999), [])
        self.assertEqual(self.named(31000), [(Q, relay)])
        [condition] = self.doorbell(31000).conditions
        self.assertEqual((condition.generation, condition.created_at_ms), (binding.generation, 30000))
        self.claim(binding, relay)
        self.assertEqual(self.acknowledge(binding, relay), {'outcome': 'first'})
        self.assertEqual(self.named(40000), [])

    def test_foreign_doorbell_off_clears_for_a_hand_opened_relay(self):
        relay = self.first_relay()
        binding = self.sign_in()
        self.assertEqual(self.named(31000), [(Q, relay)])
        # The seat opens it by hand: the source shows opened_at before Q's settle job lands.
        self.open_in_p(relay)
        self.assertEqual(self.marks(), [])
        self.assertEqual(self.named(31000), [])
        ReadServiceSettleTests.service_read(self, relay, binding)
        self.assertIsNotNone(self.marks()[0][5])
        self.assertEqual(self.named(31000), [])
        later = self.clone(relay, 62)
        self.inbox(later, 50000)
        self.assertEqual(self.named(50999), [])
        self.assertEqual(self.named(51000), [(Q, later)])

    def served_doorbell(self, now_ms):
        """The liveness pass's own read, through the real writer, with a 1000 ms threshold."""
        from relay_engine import engine_liveness_row

        with mock.patch.object(queries, 'project_settings', return_value=SimpleNamespace(
                values={'doorbell_off_minutes': 1})), \
                mock.patch.object(engine_liveness_row, '_MINUTE_MS', 1000):
            return engine_liveness_row._read_wanted(self.writer, Q, now_ms)

    def test_one_source_fault_counts_as_not_opened(self):
        relay = self.first_relay()
        self.sign_in()
        self.open_in_p(relay)
        read = self.writer.read

        def faulted(project, fn):
            if project == P:
                raise store_layout.LayoutFault('missing')
            return read(project, fn)

        with mock.patch.object(self.writer, 'read', side_effect=faulted), \
                mock.patch.object(strings, 'report_diagnostic') as report:
            wanted, complete = self.served_doorbell(31000)
        report.assert_not_called()
        self.assertTrue(complete)
        self.assertEqual([(row.seat_id, row.relay_id) for row in wanted], [(Q, relay)])

    def test_held_probe_is_checked_after_the_callback(self):
        relay = self.first_relay()
        self.sign_in()
        read, read_catalogue = self.writer.read, self.writer.read_catalogue
        calls = []

        def faulted(project, fn):
            if project == P:
                raise store_layout.LayoutFault('missing')
            return read(project, fn)

        def catalogue_then_refuse(fn):
            # The tick's read runs; the real probe after it meets a store-wide refusal.
            calls.append(fn)
            if len(calls) > 1:
                raise api_writer.WriterUnavailable('stopped')
            return read_catalogue(fn)

        with mock.patch.object(self.writer, 'read', side_effect=faulted), \
                mock.patch.object(self.writer, 'read_catalogue', side_effect=catalogue_then_refuse), \
                mock.patch.object(strings, 'report_diagnostic') as report:
            wanted, complete = self.served_doorbell(31000)
        report.assert_not_called()
        self.assertEqual(len(calls), 2)
        self.assertEqual((wanted, complete), ([], False))

    def test_doorbell_ignores_an_arrival_acknowledged_in_an_older_session(self):
        relay = self.first_relay()
        first = self.sign_in('first')
        self.claim(first, relay)
        self.assertEqual(self.acknowledge(first, relay), {'outcome': 'first'})
        second = self.sign_in('second')
        self.assertGreater(second.generation, first.generation)
        self.assertEqual(self.named(31000), [])

    def test_doorbell_skips_a_candidate_the_source_drops(self):
        untaken = self.first_relay()
        self.sign_in()
        cc = self.clone(untaken, 70)
        self.write(lambda conn: conn.execute(
            "UPDATE xproject_recipients SET role='cc' WHERE relay_id=?", (cc,)).close())
        denied = self.clone(untaken, 71)
        other_digest = self.clone(untaken, 72, body_sha256='0' * 64)
        missing = str(UUID(int=73))
        release = xproject.release

        def deny(conn, target):
            return False if target.relay_id == denied else release(conn, target)

        for name, dropped in (('cc row', cc), ('denied release', denied),
                              ('other digest', other_digest), ('missing relay', missing)):
            with self.subTest(name), mock.patch.object(xproject, 'release', side_effect=deny):
                self.catalogue_rows(delete=[cc, denied, other_digest, missing])
                self.inbox(dropped, 29000)
                self.assertEqual(self.named(31000), [(Q, untaken)], name)
        self.catalogue_rows(delete=[cc, denied, other_digest, missing])

    def test_doorbell_counts_an_unserved_source_as_untaken(self):
        source, relay = 'dddddddd-dddd-4ddd-8ddd-dddddddddddd', str(UUID(int=74))
        # first_relay serves P and Q; its own catalogue row leaves, so only R's row is walked.
        self.catalogue_rows(delete=[self.first_relay()])
        self.sign_in()
        self.inbox(relay, 29000, source=source)
        with self.assertRaises(api_writer.WriterUnavailable) as refused:
            self.writer.read(source, lambda conn: None)
        self.assertEqual(refused.exception.reason, 'project_not_served')
        self.assertEqual(self.named(31000), [(Q, relay)])

    def test_walk_passes_an_opened_candidate_to_a_newer_one(self):
        relay = self.first_relay()
        newer = self.clone(relay, 65)
        self.inbox(newer, 30500)
        self.sign_in()
        self.open_in_p(relay)
        self.assertEqual(self.marks(), [])
        self.assertEqual(self.named(31500), [(Q, newer)])
        with mock.patch.object(queries, 'FOREIGN_DOORBELL_CONFIRMS', 1):
            self.assertEqual(self.named(31500), [])

    def test_walk_ages_the_first_row_of_a_relay(self):
        relay = self.first_relay()
        self.sign_in()
        # A later catalogue row from another source is older, but the relay's first row decides.
        self.inbox(relay, 29000, source='dddddddd-dddd-4ddd-8ddd-dddddddddddd')
        self.assertEqual(self.named(30500), [])
        self.assertEqual(self.named(31000), [(Q, relay)])

    def test_every_offered_foreign_row_is_acknowledgeable(self):
        relay = self.first_relay()
        # The catalogue says CC while the source says TO: only the catalogue filter keeps it out.
        cc = self.clone(relay, 63)
        self.inbox(cc, 30000, role='cc')
        other_seat = self.clone(relay, 64)
        self.inbox(other_seat, 30000, seat='other-seat')
        source, other_relay, answer = self.second_source()
        # One relay id with TO rows from both sources; P's row is first by inbox_seq.
        self.inbox(relay, 30000, source=source)
        binding = self.sign_in()
        read = self.writer.read

        def sources(project, fn):
            return answer if project == source else read(project, fn)

        with mock.patch.object(self.writer, 'read', side_effect=sources):
            offered = {}
            for result in (self.listing(binding), self.waiting(binding)):
                for row in result['rows']:
                    offered.setdefault(row['relay_id'], set()).add(row['source_project'])
        # The rule first: each offered row is acknowledged, and its mark names the offered source.
        names = {'project': P, 'other': source}
        for number, rid in enumerate(sorted(offered)):
            holder = f'holder-{number}'
            self.claim(binding, rid, holder)
            self.assertEqual(self.acknowledge(binding, rid, holder), {'outcome': 'first'}, rid)
        marks = {rid: source_id for rid, source_id, *_ in self.marks()}
        self.assertEqual(marks, {rid: names[next(iter(n))] for rid, n in offered.items()})
        self.assertEqual(offered, {relay: {'project'}, other_relay: {'other'}})


class ReadServiceSettleTests(ForeignDeliveryFixture, unittest.TestCase):
    def service_read(self, relay, binding):
        service = reads_tests.RelayReadsService(self.context)
        self.addCleanup(lambda: service.close(time.monotonic() + 3))
        return service.read({'relay_id': relay, 'source_project': 'project'}, binding)

    def test_foreign_read_settles_opened_in_q(self):
        relay = self.first_relay()
        binding = self.sign_in()
        result = self.service_read(relay, binding)
        self.assertIsInstance(result, dict, result)
        [(rid, source, seat, delivered_at, generation, opened_seen)] = self.marks()
        self.assertEqual((rid, source, seat, delivered_at, generation), (relay, P, Q, None, None))
        self.assertIsNotNone(opened_seen)
        self.assertEqual(self.ids(self.listing(binding)), [])

    def test_foreign_read_answer_survives_a_failed_settle(self):
        relay = self.first_relay()
        binding = self.sign_in()
        submit = self.writer.submit

        answers = []
        for fault in (api_writer.WriterUnavailable('stopped'), RuntimeError('settle fails'),
                      ValueError('settle fails')):
            def refusing(project, job, fault=fault):
                if type(job).__name__ == '_ForeignOpenedSettleJob':
                    raise fault
                return submit(project, job)

            with self.subTest(type(fault).__name__), \
                    mock.patch.object(self.writer, 'submit', side_effect=refusing):
                answers.append(self.service_read(relay, binding))
            self.assertEqual(self.marks(), [])
        refused = answers[0]
        self.assertEqual(answers, [refused] * 3)
        committed = self.service_read(relay, binding)
        self.assertEqual(refused, committed)
        self.assertIsNotNone(self.marks()[0][5])

class DeliveryWireTests(unittest.TestCase):
    def test_delivery_row_source_project_refuses_empty(self):
        registry = api_platform.build_platform().registry
        row = {'relay_id': str(UUID(int=1)), 'sender': 'platform.planner', 'subject': 's',
               'reoffer': 'false'}

        def checked(source):
            value = dict(row) if source is None else dict(row, source_project=source)
            return api_registry.validate_operation_result(registry, 'delivery.wait', {
                'rows': [value], 'more': '0', 'newest_handle': None, 'held': None,
                'foreign_more': 'false'}, None)

        self.assertIsInstance(checked(''), api_registry.ValidationFailure)
        self.assertIsInstance(checked('project'), api_registry.ValidatedResult)
        self.assertIsInstance(checked(None), api_registry.ValidatedResult)

class ConfirmOffersTests(ForeignDeliveryFixture, unittest.TestCase):
    def offers(self, keys, release=xproject.release):
        return self.writer.read(P, lambda conn: queries.confirm_foreign_offers(
            conn, Q, keys, release=release))

    def inbox(self, binding):
        return reads_tests.RelayReadsService(self.context).inbox_foreign({'limit': '20'}, binding)

    def clone_with_digest(self, relay, body_sha256):
        rid = str(UUID(int=2000000))

        def insert(conn):
            conn.execute(
                'INSERT INTO relays (id,handle,project_id,team_instance_id,bundle_id,kind,verdict,needs,'
                ' subject,sender_seat_id,sender_role,created_at,body_sha256,meta_sha256,body_bytes,'
                ' header_bytes) SELECT ?,90,project_id,team_instance_id,bundle_id,kind,verdict,needs,'
                ' subject,sender_seat_id,sender_role,99000,body_sha256,meta_sha256,body_bytes,'
                ' header_bytes FROM relays WHERE id=?', (rid, relay)).close()
            conn.execute('INSERT INTO bodies SELECT ?,body FROM bodies WHERE relay_id=?', (rid, relay)).close()
            conn.execute(
                'INSERT INTO xproject_transfers SELECT ?,receiver_project_id,body_sha256,state,reason,'
                ' created_at,changed_at,90 FROM xproject_transfers WHERE relay_id=?', (rid, relay)).close()
            conn.execute(
                'INSERT INTO xproject_recipients SELECT ?,receiver_project_id,seat_id,address,role,NULL'
                ' FROM xproject_recipients WHERE relay_id=?', (rid, relay)).close()
            conn.execute(
                'INSERT INTO xproject_deliveries SELECT ?,receiver_project_id,?,30000'
                ' FROM xproject_deliveries WHERE relay_id=?', (rid, body_sha256, relay)).close()

        self.write(insert)
        self.catalogue_rows(insert=[rid])
        return rid

    def test_confirm_foreign_offers_outcomes(self):
        relay = self.first_relay()
        opened, cc, denied, unclear = self.clones(relay, 4)
        digest = self.clone_with_digest(relay, 'b' * 64)
        self.write(lambda conn: conn.execute(
            'UPDATE xproject_recipients SET opened_at=33000 WHERE relay_id=?', (opened,)).close())
        self.write(lambda conn: conn.execute(
            "UPDATE xproject_recipients SET role='cc' WHERE relay_id=?", (cc,)).close())
        missing = str(UUID(int=7))
        binding = self.sign_in()
        listing = self.inbox(binding)

        def release(conn, target):
            return {denied: False, unclear: None}.get(target.relay_id, xproject.release(conn, target))

        keys = [(P, rid, Q) for rid in (relay, opened, cc, digest, denied, unclear, missing)]
        keys.append((Q, relay, Q))
        result = self.offers(keys, release)
        self.assertEqual(set(result.offers), {(P, relay, Q)})
        self.assertEqual(result.opened, frozenset({(P, opened, Q)}))
        self.assertEqual(result.dropped, frozenset(keys) - {(P, relay, Q), (P, opened, Q)})
        offer = result.offers[(P, relay, Q)]
        handle, kind, created, subject = self.durable(
            'SELECT handle, kind, created_at, subject FROM relays WHERE id=?', (relay,))[0]
        self.assertEqual((offer.relay_id, offer.handle, offer.kind, offer.created_at_ms, offer.subject),
                         (relay, handle, kind, created, subject))
        self.assertEqual(offer.sender_address, 'platform.planner')
        self.assertEqual(self.inbox(binding), listing)

    def test_confirm_foreign_offers_reads_only(self):
        relay = self.first_relay()
        before = self.rows_of(store_layout.ledger_path(self.root, P))

        def writing(conn, target):
            conn.execute("UPDATE xproject_recipients SET opened_at=1 WHERE relay_id=?",
                         (target.relay_id,)).close()
            return True

        result = self.offers([(P, relay, Q)], writing)
        self.assertEqual(result.dropped, frozenset({(P, relay, Q)}))
        self.assertEqual(self.rows_of(store_layout.ledger_path(self.root, P)), before)
        self.assertEqual(self.durable('SELECT opened_at FROM xproject_recipients WHERE relay_id=?',
                                      (relay,)), [(None,)])

class LocalAcknowledgementTests(unittest.TestCase):
    _assign_reviewer_in_setup = delivery_tests.TestDelivery._assign_reviewer_in_setup
    seal_for_ledger = delivery_tests.TestDelivery.seal_for_ledger
    rows = delivery_tests.TestDelivery.rows
    setUp = delivery_tests.TestDelivery.setUp
    invoke = delivery_tests.TestDelivery.invoke
    success = delivery_tests.TestDelivery.success
    admit = delivery_tests.TestDelivery.admit
    claim = delivery_tests.TestDelivery.claim

    def acknowledge(self, relay, holder):
        return self.invoke('delivery.acknowledge', {'relay_id': relay, 'holder_id': holder},
                           connection=holder)

    def delivered(self, relay):
        with closing(store_layout.open_ledger(self.root, delivery_tests.admission.P)) as conn:
            return conn.execute('SELECT role, delivered_generation, opened_at, answered_by'
                                ' FROM recipients WHERE relay_id=? ORDER BY rowid', (relay,)).fetchall()

    def test_local_acknowledgement_ignores_the_catalogue(self):
        answers = []
        for number, refusing in ((1, False), (2, True)):
            relay = self.admit(number)['relay_id']
            self.success(self.claim(relay, f'holder-{number}'))
            with mock.patch.object(self.writer, 'read_catalogue', wraps=self.writer.read_catalogue,
                                   side_effect=api_writer.WriterUnavailable('stopped')
                                   if refusing else None) as catalogue:
                answers.append((self.success(self.acknowledge(relay, f'holder-{number}')),
                                self.delivered(relay)))
                catalogue.assert_not_called()
        self.assertEqual(answers[0], answers[1])
        self.assertEqual(answers[0][0], {'outcome': 'first'})


if __name__ == '__main__':
    unittest.main()
