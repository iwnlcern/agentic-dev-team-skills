"""Records custody in cross-project admission and its settlement job."""
from contextlib import closing
import sqlite3
import unittest
from unittest import mock

from relay_engine import api_submit, api_writer, approval_seal, approvals, slips, store_layout
from relay_engine.tests.test_submit import draft
from relay_engine.tests import test_xproject_admission as xp


class RecordsTransferTests(xp._SubmitServiceFixture, unittest.TestCase):
    _assign_reviewer_in_setup = False
    seed = xp.CrossProjectAdmission.seed
    durable = xp.CrossProjectAdmission.durable
    refused = xp.CrossProjectAdmission.refused
    intercept = xp.CrossProjectAdmission.intercept
    counts = xp.CrossProjectAdmission.counts
    stop_at = xp.CrossProjectAdmission.stop_at
    prepare = xp.CrossProjectAdmission.prepare
    issue = xp.CrossProjectAdmission.issue
    issued = xp.CrossProjectAdmission.issued

    def setUp(self):
        super().setUp()
        self.seed()
        self.enterContext(approval_seal.install(self.approval_service))
        # Assert the SQL settlement at the writer boundary, before rendering.
        self.enterContext(mock.patch.object(approval_seal, 'drain'))
        self.chain = approval_seal.current_chain(xp.P)
        self.grants = {}

    def events(self):
        return self.durable('SELECT number,kind FROM authority_events ORDER BY number')

    def settlement(self, occasion):
        with closing(store_layout.open_ledger(self.root, xp.P)) as conn:
            conn.execute('BEGIN IMMEDIATE').close()
            result = approvals.void_own_open(conn, xp.P, occasion=occasion,
                                             ledger_path=store_layout.ledger_path(self.root, xp.P))
            approvals.commit(conn)
            return result

    def commit_fault(self, stored):
        real_execute = approvals._execute

        def execute(conn, sql, arguments=()):
            if sql == 'COMMIT' and execute.armed:
                execute.armed = False
                if stored:
                    real_execute(conn, sql, arguments)
                raise sqlite3.OperationalError('injected COMMIT failure')
            return real_execute(conn, sql, arguments)

        execute.armed = True
        return mock.patch.object(approvals, '_execute', side_effect=execute)

    def test_transfer_admission_commits_through_approvals_commit(self):
        for raw in (False, True):
            with self.subTest(raw_commit=raw):
                if raw:
                    self.doCleanups()
                    self.setUp()
                self.prepare()
                real_commit = api_writer._commit_sender

                def commit(conn, **kwargs):
                    if raw:
                        conn.execute('COMMIT').close()
                    else:
                        real_commit(conn, **kwargs)

                with (mock.patch.object(api_writer, '_commit_sender', side_effect=commit) as boundary,
                      mock.patch.object(approval_seal, 'committed', wraps=approval_seal.committed) as signal):
                    self.issued(self.issue())
                self.assertEqual(self.events(), [(0, 'chain-start'), (1, 'claim-recorded'), (2, 'slip-issued')])
                token = boundary.call_args.kwargs['transaction']
                if raw:
                    signal.assert_not_called()
                    self.assertNotIn(token.ordinal, approvals._marks)
                else:
                    self.assertEqual(signal.call_count, 1)
                    self.assertEqual(signal.call_args.args, (xp.P, self.chain))
                    self.assertEqual(approvals._marks[token.ordinal].outcome, 'committed')

    def test_transfer_hook_failure_runs_records_rollback(self):
        self.prepare()
        before = self.counts()
        hook, recover = slips.on_admitted, slips.after_rollback
        holders, answers, errors = [], [], []

        def fail(conn, admitted, parsed, ctx):
            hook(conn, admitted, parsed, ctx)
            holders.append(ctx.hook_state)
            raise ValueError('fixture after reservation')

        def repair(conn, ctx):
            self.assertIs(ctx.hook_state, holders[0])
            self.assertEqual(self.counts(), before)
            answers.append(recover(conn, ctx))
            return answers[-1]

        def capture(error):
            errors.append(error)
            return map_refusal(error)

        map_refusal = api_submit.map_refusal
        with (self.intercept() as outcomes,
              mock.patch.object(slips, 'on_admitted', side_effect=fail),
              mock.patch.object(slips, 'after_rollback', side_effect=repair),
              mock.patch.object(api_submit, 'map_refusal', side_effect=capture),
              mock.patch.object(approvals, 'commit', wraps=approvals.commit) as commit):
            self.refused(self.issue(), 'authority_unavailable')
        self.assertEqual(outcomes, [api_writer.JobOutcome(False, None)])
        self.assertEqual(answers, ['voided'])
        self.assertEqual(self.counts(), (*before[:-1], before[-1] + 1))
        self.assertEqual(self.events(), [(0, 'chain-start'), (1, 'claim-recorded'), (2, 'void')])
        self.assertIsNotNone(holders[0].token)
        self.assertEqual((errors[0].code, errors[0].reservation), ('E-ADMISSION-HOOK', None))
        self.assertEqual(len(commit.call_args_list), 1)
        self.assertEqual(commit.call_args.kwargs, {})
        self.assertEqual(self.settlement('running'), ())

    def test_transfer_commit_raised_reads_back(self):
        for stored in (False, True):
            with self.subTest(stored=stored):
                if stored:
                    self.doCleanups()
                    self.setUp()
                self.prepare()
                resolve = approvals.resolve_commit_raised
                path = store_layout.ledger_path(self.root, xp.P)
                with closing(sqlite3.connect(':memory:')) as before:
                    with closing(store_layout.open_ledger(self.root, xp.P)) as conn:
                        conn.backup(before)
                    with (self.intercept() as outcomes, self.commit_fault(stored),
                          mock.patch.object(approvals, 'resolve_commit_raised', wraps=resolve) as readback):
                        response = self.issue()
                    if stored:
                        before.execute('BEGIN IMMEDIATE').close()
                        with self.assertRaises(approvals.RecordsFault) as reverted:
                            approvals.check_current(before, xp.P, ledger_path=path)
                        self.assertEqual(reverted.exception.cause, 'authority.store-reverted')
                if stored:
                    self.issued(response)
                    self.assertEqual(outcomes[0].fault, 'commit_unknown')
                    readback.assert_called_once()
                    _, token = readback.call_args.args
                    self.assertEqual(approvals._marks[token.ordinal].outcome, 'committed')
                    self.assertEqual(self.events(), [(0, 'chain-start'), (1, 'claim-recorded'), (2, 'slip-issued')])
                else:
                    self.refused(response, 'admission_not_stored')
                    self.assertEqual(outcomes[0].fault, 'commit_failed')
                    readback.assert_not_called()
                    self.assertEqual(self.durable('SELECT code FROM refusals'), [('E-ADMISSION-COMMIT',)])
                    self.assertEqual(self.events(), [(0, 'chain-start'), (1, 'claim-recorded'), (2, 'void')])

    def test_transfer_uncommitted_after_hook_voids_first(self):
        for fault in ('turn_violation', 'stop_unwritten'):
            with self.subTest(fault=fault):
                if fault == 'stop_unwritten':
                    self.doCleanups()
                    self.setUp()
                self.prepare()
                if fault == 'turn_violation':
                    def forbidden(turn, outcome):
                        self.assertIsNotNone(outcome.records)
                        with self.assertRaises(sqlite3.DatabaseError):
                            turn.sender.execute('PRAGMA query_only=OFF').close()
                        return outcome

                    with self.intercept(forbidden) as outcomes:
                        response = self.issue()
                    self.assertEqual(outcomes[0].fault, 'turn_violation')
                    self.refused(response, 'admission_not_stored')
                else:
                    response, outcome = self.stop_at('finishing', 'transfer', call=self.issue)
                    self.refused(response, 'admission_unknown')
                    self.assertEqual(outcome.fault, 'stop_unwritten')
                    self.assertEqual(self.events(), [(0, 'chain-start'), (1, 'claim-recorded')])
                    self.assertEqual(self.settlement('stop'), (2,))
                    self.assertEqual(self.durable('SELECT subkind,occasion FROM lifecycle_outbox'),
                                     [('settlement_undone', 'stop')])
                self.assertEqual(self.events(), [(0, 'chain-start'), (1, 'claim-recorded'), (2, 'void')])
                self.assertEqual(self.durable('SELECT code FROM refusals'), [])

    def test_interposed_attempts_keep_their_own_state(self):
        self.prepare('a')
        self.prepare('b')
        hook, recover = slips.on_admitted, slips.after_rollback
        real_transfer = self.writer.submit_transfer
        prior_events = self.events()
        holders, answers, refused = [], [], []

        def fail_first(conn, admitted, parsed, ctx):
            hook(conn, admitted, parsed, ctx)
            holders.append(ctx.hook_state)
            if ctx.submission_key == 'a':
                raise ValueError('first attempt fails')

        def transfer(job):
            outcome = real_transfer(job)
            if len(holders) == 1:
                self.assertEqual(self.events(), prior_events)
                self.issued(self.issue('b'), 'b')
            return outcome

        def repair(conn, ctx):
            self.assertIs(ctx.hook_state, holders[0])
            answers.append(recover(conn, ctx))
            return answers[-1]

        map_refusal = api_submit.map_refusal

        def capture(error):
            refused.append(error)
            return map_refusal(error)

        with (mock.patch.object(self.writer, 'submit_transfer', side_effect=transfer),
              mock.patch.object(slips, 'on_admitted', side_effect=fail_first),
              mock.patch.object(slips, 'after_rollback', side_effect=repair),
              mock.patch.object(api_submit, 'map_refusal', side_effect=capture)):
            self.refused(self.issue('a'), 'authority_unavailable')
        a, b = (holder.token.ordinal for holder in holders)
        self.assertNotEqual(a, b)
        self.assertEqual(answers, ['already-voided'])
        self.assertEqual(refused[0].reservation, 'undone-with-notice')
        self.assertEqual(self.events(), [(0, 'chain-start'), (1, 'claim-recorded'), (2, 'claim-recorded'),
                                         (3, 'void'), (4, 'slip-issued')])
        self.assertEqual(self.durable('SELECT transaction_ordinal FROM lifecycle_outbox'), [(a,)])
        self.assertEqual(approvals._marks[b].outcome, 'committed')

    def test_lost_attempt_state_answers_unknown(self):
        for stored in (False, True):
            with self.subTest(stored=stored):
                if stored:
                    self.doCleanups()
                    self.setUp()
                self.prepare()
                admit = api_submit._run_transfer

                def lose_receipt(*args, **kwargs):
                    result = admit(*args, **kwargs)
                    if 'attempt' in kwargs:
                        kwargs['attempt'].receipt = None
                    return result

                with (self.commit_fault(stored),
                      mock.patch.object(api_submit, '_run_transfer', side_effect=lose_receipt),
                      mock.patch.object(self.writer, 'submit_callee', wraps=self.writer.submit_callee) as follow):
                    self.refused(self.issue(), 'admission_unknown')
                follow.assert_not_called()
                self.assertEqual(self.durable('SELECT code FROM refusals'), [])
                self.assertEqual(self.settlement('running'), () if stored else (2,))
                self.assertEqual(self.events(), [(0, 'chain-start'), (1, 'claim-recorded'),
                                                 (2, 'slip-issued' if stored else 'void')])
                self.assertEqual(self.durable('SELECT subkind,occasion FROM lifecycle_outbox'),
                                 [] if stored else [('settlement_undone', 'running')])

    def test_reserve_then_record_fault_settles_promptly(self):
        self.prepare()
        write, recover = approvals._write_event, slips.after_rollback
        answers = []

        def fail(conn, project, chain, number, kind, payload):
            if kind == 'slip-issued':
                raise sqlite3.OperationalError('fixture after reserve, before INSERT')
            return write(conn, project, chain, number, kind, payload)

        def repair(conn, ctx):
            self.assertIsNotNone(ctx.hook_state.token)
            answers.append(recover(conn, ctx))
            return answers[-1]

        with (mock.patch.object(approvals, '_write_event', side_effect=fail),
              mock.patch.object(slips, 'after_rollback', side_effect=repair)):
            self.refused(self.issue(), 'authority_unavailable')
        self.assertEqual(answers, ['voided'])
        self.assertEqual(self.events(), [(0, 'chain-start'), (1, 'claim-recorded'), (2, 'void')])
        self.assertEqual(self.durable('SELECT code FROM refusals'), [('E-ADMISSION-HOOK',)])
        self.assertEqual(self.settlement('running'), ())
