"""A delivered foreign relay reaches its addressed seat through delivery (xproject erratum 7)."""
from contextlib import closing
from types import SimpleNamespace
import unittest
from unittest import mock

from relay_engine import api_delivery, api_keys, api_protocol, api_sessions, api_writer
from relay_engine import delivery_state, queries, store_layout
from relay_engine.api_protocol import ComponentRefusal
from relay_engine.tests import test_xproject_admission as admission
from relay_engine.tests.test_api_writer import Job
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
        self.delivery = delivery_state.DeliveryState(self.clock, lambda _id: True)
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
        p_before = self.ledger_bytes(P)
        catalogue_before = self.catalogue_bytes()
        self.claim(binding, relay)
        self.assertEqual(self.acknowledge(binding, relay), {'outcome': 'first'})
        self.assertEqual(self.ledger_bytes(P), p_before)
        self.assertEqual(self.catalogue_bytes(), catalogue_before)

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

    def ledger_bytes(self, project):
        return store_layout.ledger_path(self.root, project).read_bytes()

    def catalogue_bytes(self):
        return store_layout.catalogue_path(self.root).read_bytes()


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
