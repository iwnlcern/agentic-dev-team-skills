"""Snapshot-safe P9 exemptions across ingest lag and ledger put-backs."""
from contextlib import closing
from dataclasses import replace
import sqlite3
import unittest
from unittest import mock

from relay_engine import api_writer, errors, queries, store_layout, submit
from relay_engine.operator_queue import ingest, liveness, operations, records
from relay_engine.tests.test_queue_ingest import QueueFixture, Port, P, Q
from relay_engine.tests import test_submit as engine
from relay_engine.tests.writer_support import serve_for_test


class TestQueueLiveness(unittest.TestCase):
    def setUp(self):
        self.f = QueueFixture(self)
        self.c = self.f.catalogue
        self.f.ledger.execute('PRAGMA journal_mode=WAL').close()
        self.work()

    def work(self):
        directory = engine.FakeDirectory()
        directory.resolve = lambda address, origin: replace(engine.SEATS[address], project_id=P)
        data = engine.draft(kind='SITREP', to=self.f.sender.address, needs='act', bundle='liveness-work')
        context = submit.SubmitContext(self.f.other, engine.GIT_STATE, lambda: self.f.clock,
                                       directory, submission_key='liveness-work')
        self.work_relay = submit.submit(self.f.ledger, context, data)

    def run_pass(self):
        return ingest.question_ingest_pass(Port(self.f), [P], self.f.clock)

    def item(self, question):
        return next(row for row in self.f.items() if row[1] == question.relay_id)

    def withdraw(self, question):
        row = self.item(question)
        result = operations.withdraw(self.c, self.f.ledger, self.f.binding,
            row[0], row[3], 'No longer waiting', 'withdraw-'+row[0], self.f.clock)
        self.assertEqual(result['state'], 'withdrawn')
        self.c.commit()

    def flags(self, *, ledger=None, catalogue=None, project=P, read_source=None,
              now=None, idle_ms=1):
        self.c.commit()
        return liveness.p9_flags(self.c if catalogue is None else catalogue,
            self.f.ledger if ledger is None else ledger, project,
            self.f.clock+100000 if now is None else now,
            read_source=self.read_source if read_source is None else read_source,
            unopened_ms=1, idle_ms=idle_ms)

    def read_source(self, project, callback):
        self.assertEqual(project, P)
        self.assertFalse(self.c.in_transaction)
        with closing(sqlite3.connect(self.f.path.as_uri() + '?mode=ro', uri=True)) as conn:
            return callback(conn)

    def assert_flagged(self, result):
        self.assertIsInstance(result, liveness.P9Result)
        self.assertIn(self.f.sender.seat_id, [row.seat_id for row in result.flags])

    def assert_exempt(self, result):
        self.assertIsInstance(result, liveness.P9Result)
        self.assertNotIn(self.f.sender.seat_id, [row.seat_id for row in result.flags])

    def foreign_work(self, key, created):
        conn = self.f.ledger
        sender = engine.IMPL
        data = engine.draft(to=self.f.sender.address, needs='act', bundle=key)
        context = submit.SubmitContext(sender, engine.GIT_STATE, lambda: created,
                                       engine.FakeDirectory(), submission_key=key)
        relay = submit.submit(conn, context, data)
        digest = records._one(conn, 'SELECT body_sha256 FROM relays WHERE id=?', (relay.relay_id,))[0]
        conn.execute("INSERT INTO xproject_transfers VALUES (?, ?, ?, 'delivered', NULL, ?, ?, ?)",
                     (relay.relay_id, Q, digest, created, created, relay.handle)).close()
        conn.execute("INSERT INTO xproject_recipients VALUES (?, ?, ?, ?, 'to', NULL)",
                     (relay.relay_id, Q, self.f.foreign.seat_id, self.f.foreign.address)).close()
        conn.execute("INSERT INTO xproject_deliveries VALUES (?, ?, ?, ?)",
                     (relay.relay_id, Q, digest, created)).close()
        conn.commit()
        return relay.relay_id

    def inbox(self, relay_id, *, source=P, role='to'):
        self.c.execute(
            "INSERT INTO xproject_inbox (source_project_id, relay_id, receiver_project_id, "
            "seat_id, role, delivered_at) VALUES (?, ?, ?, ?, ?, ?)",
            (source, relay_id, Q, self.f.foreign.seat_id, role, self.f.clock + 325)).close()

    def foreign_flags(self, *, project=Q, **options):
        result = self.flags(project=project, **options)
        seat = self.f.foreign.seat_id if project == Q else self.f.foreign.address
        self.assertNotIsInstance(result, list)
        return result, [row for row in result.flags if row.seat_id == seat]

    def receiver_question(self):
        q = self.f.admit(sender=self.f.foreign)
        rows = queries.operator_questions(self.f.ledger, Q, 0, 100)
        ingest.ingest_questions(self.c, rows, Q, records.read_cursor(self.c, Q, 'question'),
                                check_rewind=False, now_ms=self.f.clock)
        return q

    def test_waiting_seat_not_flagged(self):
        q = self.f.admit();self.run_pass()
        self.assert_exempt(self.flags())
        self.withdraw(q)
        self.assertTrue(queries.operator_questions(self.f.ledger, P, q.handle-1, 1)[0].answered is False)
        self.assert_flagged(self.flags())

    def test_ingest_lag_exempts_sender(self):
        self.assert_flagged(self.flags())
        self.f.admit()
        self.assertEqual(self.f.items(), [])
        self.assert_exempt(self.flags())

    def test_question_after_scan_invisible(self):
        reader = sqlite3.connect(self.f.path)
        self.addCleanup(reader.close)
        original = queries.operator_questions
        admitted = []
        def after_scan(conn, project, after_handle, limit):
            rows = original(conn, project, after_handle, limit)
            if not rows and not admitted:
                admitted.append(self.f.admit())
            return rows
        with mock.patch.object(queries, 'operator_questions', after_scan):
            first = self.flags(ledger=reader)
        self.assertEqual(len(admitted), 1)
        self.assert_flagged(first)
        self.assertFalse(reader.in_transaction)
        self.assert_exempt(self.flags(ledger=reader))

    def test_p9_treats_unmatched_h_as_zero(self):
        low = self.f.backup('below-h.sqlite3')
        self.f.admit('SITREP');old = self.f.admit(sender=self.f.other);self.run_pass()
        h = records.read_cursor(self.c, P, 'question')
        self.f.restore(low);self.f.clock += 100
        new = self.f.admit()
        self.assertLess(new.handle, h.position)
        self.assertNotEqual(new.relay_id, old.relay_id)
        self.assert_exempt(self.flags())

    def test_p9_flag_returns_after_one_pass(self):
        q = self.f.admit();self.run_pass();self.withdraw(q)
        kept = self.f.backup('keeps-withdrawn.sqlite3')
        later = self.f.admit(sender=self.f.other);self.run_pass()
        self.assertEqual(records.read_cursor(self.c, P, 'question').anchor_id, later.relay_id)
        self.f.restore(kept)
        self.assert_exempt(self.flags())
        self.run_pass()
        self.assert_flagged(self.flags())
        self.assertEqual(records.read_cursor(self.c, P, 'question').anchor_id, q.relay_id)

    def test_p9_result_shape(self):
        result = self.flags()
        self.assertNotIsInstance(result, list)
        self.assert_flagged(result)
        self.assertEqual(result.incomplete, frozenset())

    def test_p9_catalogue_fault_unavailable(self):
        catalogue = sqlite3.connect(':memory:')
        catalogue.close()
        statements = []
        self.f.ledger.set_trace_callback(statements.append)
        try:
            result = self.flags(catalogue=catalogue)
        finally:
            self.f.ledger.set_trace_callback(None)
        self.assertIsInstance(result, liveness.Unavailable)
        self.assertTrue(result.reason)
        self.assertEqual(statements, [])

    def test_p9_foreign_unopened_respects_receiver_question(self):
        relay_id = self.foreign_work('sender-unopened', self.f.clock - 100)
        question = self.receiver_question()
        self.assertEqual(self.foreign_flags(project=P)[1], [])
        self.c.execute("UPDATE queue_items SET state='resolved' WHERE source_relay_id=?",
                       (question.relay_id,)).close()
        _, flagged = self.foreign_flags(project=P)
        self.assertEqual([(f.rule, f.relay_id) for f in flagged], [('unopened', relay_id)])

    def test_p9_source_refusal_marks_incomplete(self):
        old = self.foreign_work('old-work', self.f.clock - 200)
        self.inbox(old)
        self.inbox('cc-projection', source='cc-only', role='cc')
        refusals = (api_writer.WriterUnavailable('project_stopped'),
                    errors.error_for('E-SCHEMA-MISMATCH', found='changed source ledger'))
        for refusal in refusals:
            with self.subTest(refusal=type(refusal).__name__):
                def refused(project, callback):
                    self.assertEqual(project, P)
                    raise refusal
                result, flags = self.foreign_flags(read_source=refused)
                self.assertEqual((result.incomplete, flags), (frozenset({self.f.foreign.seat_id}), []))
        result, flags = self.foreign_flags()
        self.assertEqual(result.incomplete, frozenset())
        self.assertEqual([(f.rule, f.relay_id) for f in flags], [('idle', old)])

    def test_p9_clipped_idle_stays_incomplete(self):
        old = self.foreign_work('old-clipped', self.f.clock + 100)
        latest = self.foreign_work('recent-delivered-first', self.f.clock + 300)
        self.assertEqual([records._one(self.f.ledger, 'SELECT created_at FROM relays WHERE id=?',
                                      (relay,))[0] for relay in (old, latest)],
                         [self.f.clock + 100, self.f.clock + 300])
        self.inbox(latest)
        self.inbox(old)
        for i in range(queries.IDLE_FOREIGN_CANDIDATES - 1):
            self.inbox(f'already-stale-{i}')
        options = dict(now=self.f.clock + 350, idle_ms=100)
        with mock.patch.object(queries, 'confirm_foreign_candidates',
                               wraps=queries.confirm_foreign_candidates) as confirm:
            result, flags = self.foreign_flags(**options)
        self.assertEqual(result.incomplete, frozenset({self.f.foreign.seat_id}))
        self.assertEqual(flags, [])
        self.assertEqual(confirm.call_count, 1)
        keys = confirm.call_args.args[2]
        self.assertEqual(len(keys), queries.IDLE_FOREIGN_CANDIDATES)
        self.assertNotIn(latest, {relay for _, relay, _ in keys})
        self.c.execute('DELETE FROM xproject_inbox WHERE relay_id=?', (latest,)).close()
        result, flags = self.foreign_flags(**options)
        self.assertEqual(result.incomplete, frozenset())
        self.assertEqual([(f.rule, f.relay_id) for f in flags], [('idle', old)])

    def test_p9_clipped_active_is_complete(self):
        old = self.foreign_work('old-active', self.f.clock + 100)
        recent = self.foreign_work('recent-active', self.f.clock + 300)
        self.inbox(old)
        for i in range(queries.IDLE_FOREIGN_CANDIDATES):
            self.inbox(f'older-delivery-{i}')
        options = dict(now=self.f.clock + 350, idle_ms=100)
        queries.note_activity(self.f.ledger, self.f.foreign.seat_id, self.f.clock + 300)
        self.f.ledger.commit()
        result, flags = self.foreign_flags(**options)
        self.assertEqual((result.incomplete, flags), (frozenset(), []))
        self.f.ledger.execute('DELETE FROM seat_activity WHERE seat_id=?',
                              (self.f.foreign.seat_id,)).close()
        self.f.ledger.commit()
        self.inbox(recent)
        with mock.patch.object(queries, 'confirm_foreign_candidates',
                               wraps=queries.confirm_foreign_candidates) as confirm:
            result, flags = self.foreign_flags(**options)
        self.assertEqual((result.incomplete, flags), (frozenset(), []))
        confirm.assert_called_once()
        self.assertIn(recent, {relay for _, relay, _ in confirm.call_args.args[2]})

    def test_p9_catalogue_before_ledger(self):
        self.foreign_work('snapshot-unopened', self.f.clock - 100)
        self.receiver_question()
        trace = []
        self.c.set_trace_callback(lambda sql: trace.append(('catalogue', sql.strip().upper())))
        self.f.ledger.set_trace_callback(lambda sql: trace.append(('ledger', sql.strip().upper())))
        try:
            _, flags = self.foreign_flags(project=P)
        finally:
            self.c.set_trace_callback(None)
            self.f.ledger.set_trace_callback(None)
        self.assertEqual(flags, [])
        ledger_begin = trace.index(('ledger', 'BEGIN'))
        self.assertEqual([sql for origin, sql in trace[ledger_begin:] if origin == 'catalogue'], [])
        catalogue = [sql for origin, sql in trace if origin == 'catalogue']
        self.assertEqual(catalogue.count('BEGIN'), 1)
        waiting = [sql for sql in catalogue if 'FROM QUEUE_ITEMS' in sql]
        self.assertEqual(len(waiting), 1)
        self.assertNotIn('WHERE PROJECT_ID=', waiting[0])
        self.assertEqual(catalogue.count('ROLLBACK'), 1)
        self.assertFalse(self.c.in_transaction)
        self.assertFalse(self.f.ledger.in_transaction)

    def test_p9_reads_never_enter_writer(self):
        third = 'cccccccc-cccc-4ccc-8ccc-cccccccccccc'
        root = self.f.root / 'store'
        self.c.execute("INSERT INTO project_routes (project_id, name, state, created_at) "
                       "VALUES (?, 'third', 'active', 1)", (third,)).close()
        # Newest-first inbox traversal sees the lexically later source first.
        self.inbox('p-stale-a')
        self.inbox('p-stale-b')
        self.inbox('third-stale', source=third)
        self.c.commit()
        inbox = records._rows(self.c, 'SELECT source_project_id FROM xproject_inbox '
                              'WHERE receiver_project_id=? ORDER BY inbox_seq DESC', (Q,))
        self.assertEqual(inbox, [(third,), (P,), (P,)])
        for project, name in ((P, 'p'), (Q, 'q'), (third, 'third')):
            with closing(store_layout.open_ledger(root, project, create=True)) as conn:
                conn.execute('INSERT INTO projects (id, name, created_at) VALUES (?, ?, 1)',
                             (project, name)).close()
                conn.commit()
        with closing(api_writer.StoreWriter(root, runtime_instance_id='p9-test')) as writer:
            writer.start()
            for project in (P, Q, third):
                serve_for_test(writer, project)
            paths = [store_layout.catalogue_path(root)] + [
                store_layout.ledger_path(root, project) for project in (P, Q, third)]
            before = [path.read_bytes() for path in paths]
            seen = []
            def evaluate(catalogue, ledger):
                def read_source(project, callback):
                    self.assertFalse(ledger.in_transaction)
                    seen.append(project)
                    return writer.read(project, callback)
                return liveness.p9_flags(catalogue, ledger, Q, self.f.clock, read_source=read_source)
            result = writer.read_catalogue(lambda catalogue: writer.read(Q, lambda ledger:
                evaluate(catalogue, ledger)))
            self.assertEqual(seen, [P, third])
            self.assertIsInstance(result, liveness.P9Result)
            self.assertEqual((result.flags, result.incomplete), ([], frozenset()))
            self.assertEqual([path.read_bytes() for path in paths], before)

    def test_open_ledger_transaction_skips_source_reads(self):
        self.inbox(self.foreign_work('open-transaction-work', self.f.clock - 100))
        reader = mock.Mock(wraps=self.read_source)
        self.f.ledger.execute('BEGIN').close()
        try:
            result = self.flags(project=Q, read_source=reader)
            self.assertIsInstance(result, liveness.Unavailable)
            self.assertTrue(self.f.ledger.in_transaction)
            reader.assert_not_called()
        finally:
            self.f.ledger.rollback()

    def test_ledger_fault_returns_unavailable(self):
        self.assert_flagged(self.flags())
        reads = []
        original = queries.operator_questions
        def scanned(*args, **kwargs):
            reads.append(True)
            return original(*args, **kwargs)
        with mock.patch.object(queries, 'operator_questions', scanned), mock.patch.object(queries, 'liveness_flags', side_effect=sqlite3.OperationalError('ledger read failed after scan')):
            result = self.flags()
        self.assertTrue(reads)
        self.assertIsInstance(result, liveness.Unavailable)
        self.assertNotIsInstance(result, list)
        self.assertFalse(self.f.ledger.in_transaction)

    def test_evaluation_writes_nothing(self):
        self.f.admit();self.run_pass();self.c.commit()
        before = self.c.total_changes, self.f.ledger.total_changes
        paths = (store_layout.catalogue_path(self.f.root / 'store'), self.f.path)
        with (closing(sqlite3.connect(paths[0])) as catalogue_witness,
              closing(sqlite3.connect(paths[1])) as ledger_witness):
            witnesses = catalogue_witness, ledger_witness

            def versions():
                return tuple(records._one(conn, 'PRAGMA data_version', ())[0] for conn in witnesses)

            before_versions = versions()
            result = self.flags()
            self.assertEqual(versions(), before_versions)
            self.assertIsInstance(result, liveness.P9Result)
        self.assertEqual((self.c.total_changes, self.f.ledger.total_changes), before)
        self.assertFalse(self.c.in_transaction)
        self.assertFalse(self.f.ledger.in_transaction)
