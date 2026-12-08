"""Operator answer and revoke entries at the Store transfer boundary."""
from contextlib import closing, redirect_stderr
from dataclasses import replace
import io
from pathlib import Path
import sqlite3
from types import SimpleNamespace
from unittest.mock import patch

from relay_engine import api_writer, api_xproject, approvals, held_relays, store_layout, xproject
from relay_engine.tests import records_seal, test_api_writer, test_api_xproject, test_records_slips, test_xproject


P = test_xproject.PROJECT
Q = test_xproject.PROJECT_Q
SHA = test_xproject.SHA


class EntryTests(test_api_writer.ProjectWriterFixture):
    def setUp(self):
        super().setUp()
        with closing(store_layout.open_ledger(self.root, P)) as conn:
            records_seal.bind_existing_ledger(self, conn)
            with closing(conn.execute('SELECT chain_id FROM approval_chains WHERE project_id=?',
                                      (P,))) as rows:
                self.chain_id, = rows.fetchone()
        self.port = self.writer_pair()
        test_records_slips.attach_renderer(self, P, Path(self.port.ledger_file(P)))
        test_api_xproject.SweepTests.seat(self, self.port)
        test_api_xproject.SweepTests.add_pending(self, self.port, [Q])

    query = test_xproject.TestTransferCustody.query
    records = test_xproject.TestTransferCustody.records
    snapshot = test_xproject.TestTransferCustody.snapshot

    def answer(self, choice='always', *, relay='relay-1', principal='operator', **overrides):
        kwargs = dict(surface='page', apply_key='answer', expected_body_sha256=SHA,
                      expected_allow_revision=0, expected_restore_job='')
        kwargs.update(overrides)
        return api_xproject.xproject_answer(self.port, P, relay, Q, choice, principal, 10, **kwargs)

    def revoke(self, *, principal='operator', **overrides):
        kwargs = dict(surface='terminal', apply_key='revoke', expected_allow_revision=1,
                      expected_restore_job='')
        kwargs.update(overrides)
        return api_xproject.xproject_revoke(self.port, P, Q, principal, 11, **kwargs)

    def write(self, fn):
        def run(conn):
            fn(conn)
            return api_writer.JobOutcome(True, None)
        self.assertTrue(self.port.submit(P, self.job(run, P)).commit)

    def ask(self, status, result, kind, *, pin=None, call='answer'):
        self.assertEqual((result.status, result.stale_pin), (status, pin))
        self.assertIn((call, status, result.receipt_id, pin), self.query(
            'SELECT call,status,receipt_id,stale_pin FROM cross_project_outcomes'))
        self.assertEqual(self.records()[-1].kind, kind)
        if pin is not None:
            self.assertEqual(self.records()[-1].payload['stale_pin'], pin)
            self.assertEqual(self.records()[-1].payload['receipt_id'], result.receipt_id)

    def readonly(self, *, receiver_unavailable):
        if receiver_unavailable:
            return patch.object(self.port, '_check_binding', side_effect=self._reject_receiver)
        return patch.object(self.port, '_check_binding', wraps=self.port._check_binding)

    def _reject_receiver(self, project, binding):
        if project == Q:
            raise api_writer.WriterUnavailable('project_not_served')
        return type(self.port)._check_binding(self.port, project, binding)

    def test_entry_applies_each_choice(self):
        test_api_xproject.SweepTests.add_pending(self, self.port, [Q] * 4, first=2)
        for index, (choice, revision, state) in enumerate((
                ('once', 0, 'delivered'), ('always', 0, 'delivered'),
                ('deny', 1, 'denied'), ('once', 1, 'returned'), ('always', 1, 'returned')), 1):
            with self.subTest(choice=choice, state=state):
                if index == 4:
                    def stand_down(conn):
                        conn.execute("UPDATE seats SET state='stood-down'").close()
                        return api_writer.JobOutcome(True, None)
                    self.assertTrue(self.port.submit(Q, self.job(stand_down, Q)).commit)
                relay = f'relay-{index}'
                result = self.answer(choice, relay=relay, apply_key=relay,
                                     expected_allow_revision=revision)
                self.ask('applied', result, 'xproject-denied' if choice == 'deny' else 'xproject-allowed')
                reason = 'recipient_not_found' if state == 'returned' else None
                self.assertEqual(self.query('SELECT state,reason FROM xproject_transfers WHERE relay_id=?',
                                            (relay,)), [(state, reason)])
        self.assertEqual(self.query('SELECT relay_id, choice FROM cross_project_decisions ORDER BY relay_id'),
                         [('relay-1', 'once'), ('relay-3', 'deny'), ('relay-4', 'once')])
        self.assertEqual(self.query('SELECT revision FROM cross_project_allows'), [(2,)])
        self.assertEqual(len(self.records()), 5)

    def test_entry_stale_pins(self):
        test_api_xproject.SweepTests.add_pending(self, self.port, [Q], first=2)
        self.write(lambda conn: held_relays.step(conn, 'relay-2', Q, 'allowed',
                                                  held_relays.ReceiverFacts('active', False, 'present'), 2))
        baseline = self.snapshot()
        for pin, overrides in (
                ('source_restored', dict(expected_restore_job='old')),
                ('relay_not_held', dict(relay='relay-2')),
                ('body_changed', dict(expected_body_sha256='b' * 64)),
                ('allow_changed', dict(expected_allow_revision=9)),
                ('destination_unavailable', {})):
            with self.subTest(pin=pin), patch.object(
                    store_layout, 'route_state', return_value='creating' if pin ==
                    'destination_unavailable' else 'active'):
                self.ask('stale', self.answer(apply_key=pin, **overrides), 'xproject-refused', pin=pin)
        after = self.snapshot()
        self.assertEqual(after[:2] + after[3:-1], baseline[:2] + baseline[3:-1])
        self.assertEqual(len(after[2]), 5)
        self.assertEqual(len(self.records()), 5)

    def test_entry_reads_receiver_before_sender_write(self):
        observed = []
        read, opening = api_writer.TransferTurn.read_receiver, api_writer.TransferTurn.open_sender_writes
        def witness_read(turn, *args, **kwargs):
            observed.append('read')
            return read(turn, *args, **kwargs)
        def witness_open(turn):
            observed.append('open')
            return opening(turn)
        def backwards(turn):
            turn.open_sender_writes()
            turn.read_receiver(Q, 'optional', lambda _: None)
        with self.assertRaises(api_writer.ReceiverAfterWrite):
            self.port.submit_transfer(api_writer.TransferJob(P, backwards))
        with patch.object(api_writer.TransferTurn, 'read_receiver', witness_read), patch.object(
                api_writer.TransferTurn, 'open_sender_writes', witness_open):
            self.answer()
        self.assertEqual(observed, ['read', 'open'])

    def test_entry_receiver_unread_is_unavailable(self):
        with self.readonly(receiver_unavailable=True), patch.object(
                xproject, 'answer', wraps=xproject.answer) as called:
            self.answer()
        self.assertEqual(called.call_args.kwargs['facts'].seats, 'unavailable')

    def test_entry_refusal_writes_nothing(self):
        baseline = self.snapshot()
        for code, overrides in (('not-operator', dict(principal='other')),
                                ('surface-not-allowed', dict(surface='other')),
                                ('subject-unknown', dict(relay='missing'))):
            with self.subTest(code=code):
                with self.assertRaises(xproject.ApplyRefused) as caught:
                    self.answer(**overrides)
                self.assertEqual(caught.exception.code, code)
                self.assertEqual(self.snapshot(), baseline)

    def test_entry_repeat_returns_first_outcome(self):
        first = self.answer()
        baseline = self.snapshot()
        with patch.object(store_layout, 'route_state', return_value='missing'), patch.object(
                held_relays, 'step', side_effect=AssertionError('repeat stepped')):
            self.assertEqual(self.answer(), first)
        self.assertEqual(self.snapshot(), baseline)

    def test_entry_sender_not_served(self):
        def snapshot():
            # The stopped project no longer accepts StorePort.read.
            with closing(store_layout.open_ledger_readonly(self.root, P)) as conn:
                tables = (*test_xproject.TABLES, 'xproject_transfers',
                          'xproject_deliveries', 'xproject_events')
                rows = []
                for table in tables:
                    with closing(conn.execute('SELECT * FROM ' + table + ' ORDER BY rowid')) as cursor:
                        rows.append(cursor.fetchall())
                events = approvals.events_after(conn, P, self.chain_id, 0)
                return rows, tuple(event for event in events if event.kind.startswith('xproject-'))

        baseline = snapshot()
        self.assertEqual(self.port.request_project_stop(P, 'operator'), 'stopped')
        with self.assertRaises(api_writer.WriterUnavailable) as caught:
            self.answer()
        self.assertEqual(caught.exception.reason, 'project_not_served')
        self.assertEqual(snapshot(), baseline)

    def classes(self, invoke, indeterminate, unwritten):
        result = xproject.ApplyOutcome('applied', 'receipt', None)
        cases = [(api_writer.JobOutcome(False, None, True, fault), api_xproject.AnswerIndeterminate)
                 for fault in indeterminate]
        cases.extend((api_writer.JobOutcome(False, result, False, fault), api_xproject.AnswerNotWritten)
                     for fault in unwritten)
        if 'job_ended_transaction' in indeterminate:
            cases.append((api_writer.JobOutcome(False, result, True, 'job_ended_transaction'),
                          api_xproject.AnswerIndeterminate))
        for outcome, error in cases:
            with self.subTest(outcome=outcome), patch.object(
                    self.port, 'submit_transfer', return_value=outcome):
                with self.assertRaises(error) as caught:
                    invoke()
                self.assertEqual((caught.exception.apply_key, caught.exception.fault),
                                 ('answer' if invoke == self.answer else 'revoke', outcome.fault))
        stderr = io.StringIO()
        with patch.object(self.port, 'submit_transfer', return_value=api_writer.JobOutcome(
                True, result, fault='rollback_failed')), redirect_stderr(stderr):
            self.assertIs(invoke(), result)
        self.assertIn('rollback failed', stderr.getvalue())

    def test_entry_outcome_classes(self):
        self.classes(self.answer, ('stop_commit_unknown', 'commit_unknown', 'job_ended_transaction',
                                   'rollback_failed', 'hold_release_close_failed', 'another'),
                     ('stop_unwritten', 'commit_failed', 'sender_not_opened', 'turn_violation',
                      'receiver_required', 'another'))

    def test_entry_unwritten_without_refusal(self):
        with patch.object(self.port, 'submit_transfer', return_value=api_writer.JobOutcome(False, None)):
            with self.assertRaises(api_xproject.AnswerNotWritten) as caught:
                self.answer()
        self.assertEqual((caught.exception.apply_key, caught.exception.fault), ('answer', None))

    def test_entry_faulted_refusal_is_unwritten(self):
        refusal = xproject.ApplyRefused('not-operator')
        with patch.object(self.port, 'submit_transfer', return_value=api_writer.JobOutcome(
                False, refusal, fault='turn_violation')):
            with self.assertRaises(api_xproject.AnswerNotWritten) as caught:
                self.answer()
        self.assertEqual((caught.exception.apply_key, caught.exception.fault), ('answer', 'turn_violation'))

    def retry_committed_outcome(self, fault):
        commit = api_writer._commit_sender
        epoch = SimpleNamespace(attempt=None, admission_closed=False)

        def lose_acknowledgement(conn, **kwargs):
            commit(conn, **kwargs)
            if fault == 'commit_unknown':
                raise sqlite3.OperationalError('lost acknowledgement')
            # The worker reaches its real stop-publication path after the commit.
            epoch.attempt = SimpleNamespace(active=0.0)
            epoch.admission_closed = True

        with patch.object(self.port, '_epoch', epoch), patch.object(
                api_writer, '_commit_sender', side_effect=lose_acknowledgement), self.assertRaises(
                api_xproject.AnswerIndeterminate) as caught:
            self.answer()
        self.assertEqual(caught.exception.fault, fault)
        [(receipt,)] = self.query('SELECT receipt_id FROM cross_project_outcomes')
        baseline = self.snapshot()
        self.assertEqual(self.answer(), xproject.ApplyOutcome('applied', receipt, None))
        self.assertEqual(self.snapshot(), baseline)

    def test_entry_commit_unknown_then_retry(self):
        self.retry_committed_outcome('commit_unknown')

    def test_entry_stop_unwritten(self):
        baseline = self.snapshot()
        epoch = SimpleNamespace(attempt=None, admission_closed=False)
        def stop(phase):
            if phase == 'finishing':
                epoch.attempt = SimpleNamespace(active=0.0)
                epoch.admission_closed = True
        with patch.object(self.port, '_epoch', epoch), patch.object(self.port, '_phase_hook', stop):
            with self.assertRaises(api_xproject.AnswerNotWritten) as caught:
                self.answer()
        self.assertEqual(caught.exception.fault, 'stop_unwritten')
        self.assertEqual(self.snapshot(), baseline)

    def test_entry_indeterminate_then_retry(self):
        self.retry_committed_outcome('stop_commit_unknown')

    def test_sweep_unchanged_by_helper(self):
        test_api_xproject.SweepTests.add_pending(self, self.port, [Q], first=2)
        test_api_xproject.SweepTests.allow(self, self.port)
        self.write(lambda conn: conn.execute('DELETE FROM xproject_recipients WHERE relay_id=?',
                                             ('relay-1',)).close())
        self.write(lambda conn: conn.execute(
            'INSERT INTO cross_project_decisions VALUES (?,?,?,?,?,?)',
            ('relay-2', Q, SHA, 'deny', 3, 'operator')).close())
        for unavailable, stopped, expected in (
                (False, True, 'not_read'), (True, False, 'unavailable'), (False, False, 'present')):
            stops = [SimpleNamespace(scope='project', project_id=Q)] if stopped else []
            with self.subTest(expected=expected), self.readonly(
                    receiver_unavailable=unavailable), patch.object(
                    store_layout, 'open_stops', return_value=stops), patch.object(
                    held_relays, 'step') as captured:
                outcome, _, _ = api_xproject._step_page(self.port, P, Q, None, 2, 9)
            self.assertTrue(outcome.commit)
            self.assertEqual([(call.args[1], call.args[3], call.args[4])
                              for call in captured.call_args_list], [
                ('relay-1', 'allowed', held_relays.ReceiverFacts('active', stopped, expected)),
                ('relay-2', 'denied', held_relays.ReceiverFacts('active', stopped, 'not_read')),
            ])

    def seed_revoke(self):
        test_api_xproject.SweepTests.add_pending(self, self.port, [Q, Q, Q], first=2)
        test_api_xproject.SweepTests.allow(self, self.port)
        def seed(conn):
            for index in range(1, 5):
                relay = f'relay-{index}'
                held_relays.step(conn, relay, Q, 'allowed', held_relays.ReceiverFacts(
                    'active', False, 'present' if index == 3 else 'unavailable'), 2)
            conn.execute('INSERT INTO cross_project_decisions VALUES (?,?,?,?,?,?)',
                         ('relay-4', Q, SHA, 'once', 2, 'operator')).close()
        self.write(seed)

    def test_revoke_entry_revokes_and_reholds(self):
        self.seed_revoke()
        self.ask('applied', self.revoke(), 'xproject-revoked', call='revoke_always')
        self.assertEqual(self.query('SELECT revision,revoked_at FROM cross_project_allows'), [(2, 11)])
        self.assertEqual(self.query('SELECT state FROM xproject_transfers ORDER BY admit_seq'),
                         [('held',), ('held',), ('delivered',), ('allowed',)])

    def test_revoke_entry_inactive_receiver(self):
        self.seed_revoke()
        with patch.object(store_layout, 'route_state', return_value='creating'):
            self.revoke()
        self.assertEqual(self.query('SELECT state,reason FROM xproject_transfers WHERE admit_seq<=2 '
                                    'ORDER BY admit_seq'),
                         [('returned', 'destination_not_active')] * 2)

    def test_revoke_entry_stale_pins(self):
        test_api_xproject.SweepTests.allow(self, self.port)
        baseline = self.snapshot()
        for pin, kw in (('source_restored', dict(expected_restore_job='old')),
                        ('allow_changed', dict(expected_allow_revision=0))):
            self.ask('stale', self.revoke(apply_key=pin, **kw), 'xproject-refused',
                     pin=pin, call='revoke_always')
        after = self.snapshot()
        self.assertEqual(after[:2] + after[3:-1], baseline[:2] + baseline[3:-1])

    def test_revoke_entry_refusals(self):
        baseline = self.snapshot()
        for code, kw in (('subject-unknown', {}), ('not-operator', dict(principal='other')),
                         ('surface-not-allowed', dict(surface='frank_panel'))):
            with self.subTest(code=code):
                with self.assertRaises(xproject.ApplyRefused) as caught:
                    self.revoke(**kw)
                self.assertEqual(caught.exception.code, code)
                self.assertEqual(self.snapshot(), baseline)

    def test_revoke_entry_reads_no_seats(self):
        test_api_xproject.SweepTests.allow(self, self.port)
        with patch.object(api_writer.TransferTurn, 'read_receiver') as read:
            self.revoke()
        read.assert_not_called()

    def test_revoke_entry_stopped_receiver(self):
        test_api_xproject.SweepTests.allow(self, self.port)
        with patch.object(store_layout, 'open_stops', return_value=[
                SimpleNamespace(scope='project', project_id=Q)]), patch.object(
                xproject, 'revoke_always', wraps=xproject.revoke_always) as called:
            self.revoke()
        self.assertEqual(called.call_args.kwargs['facts'],
                         held_relays.ReceiverFacts('active', True, 'not_read'))

    def test_revoke_entry_repeat(self):
        self.seed_revoke()
        first = self.revoke()
        baseline = self.snapshot()
        with patch.object(held_relays, 'step', side_effect=AssertionError('repeat stepped')):
            self.assertEqual(self.revoke(), first)
        self.assertEqual(self.snapshot(), baseline)

    def test_revoke_entry_outcome_classes(self):
        self.classes(self.revoke, ('stop_commit_unknown',), ('stop_unwritten',))

    def omit_custody(self, fn, invoke):
        original = getattr(xproject, fn)
        baseline = self.snapshot()
        def no_holder(*args, **kwargs):
            kwargs.pop('custody')
            return original(*args, **kwargs)
        with patch.object(xproject, fn, side_effect=no_holder), self.assertRaises(
                api_xproject.AnswerNotWritten) as caught:
            invoke()
        self.assertEqual(caught.exception.fault, 'turn_violation')
        self.assertEqual(self.snapshot(), baseline)

    def test_entry_answer_commits_approval_in_turn(self):
        self.omit_custody('answer', self.answer)
        self.ask('applied', self.answer(), 'xproject-allowed')
        self.assertEqual(self.query('SELECT revision FROM cross_project_allows'), [(1,)])

    def test_entry_revoke_commits_approval_in_turn(self):
        test_api_xproject.SweepTests.allow(self, self.port)
        self.omit_custody('revoke_always', self.revoke)
        self.ask('applied', self.revoke(), 'xproject-revoked', call='revoke_always')
        self.assertEqual(self.query('SELECT revision FROM cross_project_allows'), [(2,)])

    def test_entry_ends_records_turn_by_outcome(self):
        observations = []
        original = approvals.end_turn
        def observe(holder, label):
            observations.append((holder, label, holder.token))
            original(holder, label)
        with patch.object(approvals, 'end_turn', side_effect=observe):
            self.answer()
            with self.assertRaises(xproject.ApplyRefused):
                self.answer(principal='other', apply_key='refused')
            with patch.object(xproject, 'answer', side_effect=RuntimeError('fault')):
                with self.assertRaisesRegex(RuntimeError, 'fault'):
                    self.answer(apply_key='exception')
            test_api_xproject.SweepTests.add_pending(self, self.port, [Q], first=2)
            with patch.object(self.port, '_permit_commit', return_value=False), self.assertRaises(
                    api_xproject.AnswerNotWritten):
                self.answer(relay='relay-2', apply_key='rolled-back', expected_allow_revision=1)
            result = xproject.ApplyOutcome('applied', 'receipt', None)
            for outcome, expected in (
                    (api_writer.JobOutcome(True, result, fault='rollback_failed'), None),
                    (api_writer.JobOutcome(False, None, True, 'rollback_failed'),
                     api_xproject.AnswerIndeterminate)):
                with patch.object(self.port, 'submit_transfer', return_value=outcome), redirect_stderr(
                        io.StringIO()):
                    if expected is None:
                        self.answer()
                    else:
                        with self.assertRaises(expected):
                            self.answer()
        self.assertEqual([label for _, label, _ in observations],
                         ['committed', 'discarded', 'discarded', 'discarded', 'committed', 'discarded'])
        self.assertEqual(len({id(holder) for holder, _, _ in observations}), len(observations))
        self.assertIsNotNone(observations[0][2])
        self.assertIsNotNone(observations[3][2])
        for holder, _, token in observations:
            self.assertIsNone(holder._records_turn)
            self.assertNotIn(token, approvals._attempts)

    def test_entry_passes_reservation_to_commit(self):
        baseline = self.snapshot()
        transfer = self.port.submit_transfer
        seen = []
        def strip_token(job):
            def run(turn):
                result = job.run(turn)
                self.assertIsNotNone(result.records)
                return replace(result, records=None)
            failed = transfer(replace(job, run=run))
            seen.append(failed)
            return failed
        with patch.object(self.port, 'submit_transfer', side_effect=strip_token), self.assertRaises(
                api_xproject.AnswerNotWritten) as caught:
            self.answer()
        self.assertEqual(caught.exception.fault, 'commit_failed')
        self.assertEqual(seen[0].value.cause, 'authority.reservation-token-required')
        self.assertEqual(self.snapshot(), baseline)
        self.ask('applied', self.answer(), 'xproject-allowed')

    def test_entry_stale_records_in_turn(self):
        outcome = self.answer(expected_body_sha256='b' * 64)
        self.ask('stale', outcome, 'xproject-refused', pin='body_changed')
        self.assertEqual(self.query('SELECT * FROM cross_project_allows'), [])
