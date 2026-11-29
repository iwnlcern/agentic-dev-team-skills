"""Cross-project read contracts, using only isolated writer fixtures."""
from contextlib import closing
import sqlite3
import unittest

from relay_engine import api_writer, queries, store_layout, xproject
from relay_engine.tests import test_xproject_admission as admission
from relay_engine.tests.test_api_writer import Job


P, Q = admission.P, admission.Q


class ForeignReadTests(unittest.TestCase):
    setUp = admission.CrossProjectAdmission.setUp
    call = admission.CrossProjectAdmission.call
    seed = admission.CrossProjectAdmission.seed
    send = admission.CrossProjectAdmission.send
    durable = admission.CrossProjectAdmission.durable
    admitted = admission.CrossProjectAdmission.admitted
    write = admission.CrossProjectAdmission.write

    def make_relay(self, *, delivered=True):
        self.seed()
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
