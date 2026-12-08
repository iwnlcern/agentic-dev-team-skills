"""Cross-project relay admission through the real StoreWriter."""
import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager, nullcontext
from dataclasses import replace
import os
from pathlib import Path
import sqlite3
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock
from uuid import uuid4

from relay_engine import api_submit, api_writer, approval_seal, approvals, claims, errors, header, schema, slips, store_layout, submit
from relay_engine import api_protocol, queries, strings, xproject
from relay_engine.tests import test_api_submit as fixtures
from relay_engine.tests.test_api_writer import Job
from relay_engine.tests.test_submit import draft
from relay_engine.tests.writer_support import serve_for_test


P = fixtures.P
Q = 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb'
R = 'cccccccc-cccc-4ccc-8ccc-cccccccccccc'
REMOTE = 'remote.implementer@receiver'
TABLES = ('relays', 'recipients', 'xproject_transfers', 'xproject_recipients',
          'xproject_events', 'xproject_deliveries', 'refusals')


class _SubmitServiceFixture:
    _assign_reviewer_in_setup = fixtures.SubmitServiceTests._assign_reviewer_in_setup
    setUp = fixtures.SubmitServiceTests.setUp
    seal_for_ledger = fixtures.SubmitServiceTests.seal_for_ledger
    call = fixtures.SubmitServiceTests.call

    def without_transfer_recovery(self):
        real = api_submit.ServiceContext.submit_context

        def context(service, *args, **kwargs):
            ctx = real(service, *args, **kwargs)
            return replace(ctx, after_rollback=None) if kwargs.get('in_transfer') else ctx

        self.enterContext(mock.patch.object(api_submit.ServiceContext, 'submit_context', context))


class CrossProjectAdmission(_SubmitServiceFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.without_transfer_recovery()

    def seed(self, project=Q, name='receiver', *, seat=True, served=True, creating=False):
        with closing(store_layout.open_ledger(self.root, project, create=True)) as conn:
            conn.execute('INSERT INTO projects(id,name,created_at) VALUES (?,?,1)', (project, name)).close()
            conn.execute("INSERT INTO team_instances (id,project_id,name,level,opened_at,opened_by)"
                         " VALUES ('remote-team',?,'remote','pair',1,'operator')", (project,)).close()
            if seat:
                conn.execute("INSERT INTO seats(id,team_instance_id,role,state)"
                             " VALUES (?,'remote-team','implementer','occupied')", (project,)).close()
            conn.commit()
        with closing(store_layout.open_catalogue(self.root)) as conn:
            row = conn.execute('SELECT state FROM project_routes WHERE project_id=?', (project,)).fetchone()
            state = 'creating' if creating else 'active'
            if row is None:
                conn.execute('INSERT INTO project_routes(project_id,name,state,created_at)'
                             ' VALUES (?,?,?,1)', (project, name, state)).close()
            conn.commit()
        if self.writer._store_guard is not None:
            store_layout.ledger_path(self.root, project).chmod(0o600)
        if served:
            serve_for_test(self.writer, project)

    def send(self, to=REMOTE, key='xp', **kw):
        return self.call(draft(to=to, **kw), key=key).response

    def durable(self, sql, params=()):
        path = store_layout.ledger_path(self.root, P)
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as conn, \
                closing(conn.execute(sql, params)) as cursor:
            return cursor.fetchall()

    def counts(self):
        return tuple(self.durable('SELECT count(*) FROM ' + t)[0][0] for t in TABLES)

    def refused(self, result, kind, *, engine=None):
        self.assertIn('error', result, result)
        cause = result['error']['cause']
        self.assertEqual(cause, {'kind': kind} if engine is None
                         else {'kind': kind, 'engine_code': engine})

    def admitted(self, result):
        self.assertIn('result', result, result)
        return result['result']['relay_id']

    def write(self, callback):
        def run(conn):
            callback(conn)
            return api_writer.JobOutcome(True, None)
        self.assertTrue(self.writer.submit(P, Job(run, frozenset({self.writer.ledger_file(P)}))).commit)

    @contextmanager
    def intercept(self, callback=lambda _turn, value: value):
        real = self.writer.submit_transfer
        outcomes = []

        def forward(job):
            def run(turn):
                self.assertIsInstance(turn.sender, api_writer.TurnConnection)
                return callback(turn, job.run(turn))
            outcome = real(replace(job, run=run))
            outcomes.append(outcome)
            return outcome

        with mock.patch.object(self.writer, 'submit_transfer', side_effect=forward):
            yield outcomes

    def trace_sender(self):
        trace = []
        self.write(lambda conn: conn.set_trace_callback(trace.append))
        trace.clear()
        return trace

    def test_local_draft_unchanged(self):
        with self.intercept() as outcomes:
            relay = self.admitted(self.send(to='platform.implementer'))
        self.assertEqual(outcomes, [])
        self.assertEqual(self.durable('SELECT relay_id,seat_id FROM recipients'),
                         [(relay, 'implementer')])

    def test_held_admission(self):
        self.seed()
        relay = self.admitted(self.send(to='platform.implementer, ' + REMOTE))
        self.assertEqual(self.durable('SELECT relay_id,state FROM xproject_transfers'), [(relay, 'held')])
        self.assertEqual(self.durable('SELECT relay_id,seat_id FROM recipients'), [(relay, 'implementer')])
        self.assertEqual(self.durable('SELECT relay_id,seat_id FROM xproject_recipients'), [(relay, Q)])

    def test_unknown_or_creating_project(self):
        self.seed(served=False, creating=True)
        for name in ('missing', 'receiver'):
            with self.subTest(name=name), self.intercept() as outcomes, mock.patch.object(
                    self.writer, 'read_catalogue', wraps=self.writer.read_catalogue) as classify:
                self.refused(self.send(to='remote.implementer@' + name, key=name),
                             'integrity', engine='E-ADDRESS')
                self.assertEqual(outcomes, [])
                self.assertEqual(classify.call_count, 1)
        self.assertEqual(self.counts(), (0, 0, 0, 0, 0, 0, 2))

    def test_absent_seat_refused_recorded(self):
        self.seed(seat=False)
        with self.intercept() as outcomes:
            self.refused(self.send(), 'integrity', engine='E-ADDRESS')
        self.assertEqual(len(outcomes), 1)
        self.assertTrue(outcomes[0].commit)
        self.assertEqual(self.counts(), (0, 0, 0, 0, 0, 0, 1))

    def test_unreadable_receiver_not_stored(self):
        self.seed(served=False)
        self.refused(self.send(), 'admission_not_stored')
        self.assertEqual(self.counts(), (0,) * len(TABLES))

    def sender_dump(self):
        path = store_layout.ledger_path(self.root, P)
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as conn:
            return tuple(conn.iterdump())

    def receiver_refusal(self, expected, remedy, *, check_receiver=False):
        real = self.writer.submit_transfer
        before = self.sender_dump()
        receiver_path = store_layout.ledger_path(self.root, Q)
        # A normal SQLite reader can create WAL sidecars, which would exercise a
        # different guard before the restore hold. Observe the stopped file directly.
        receiver_before = receiver_path.read_bytes() if check_receiver else None
        for raised in (False, True):
            def submit_transfer(job):
                outcome = real(job)
                self.assertEqual((outcome.commit, outcome.fault), (False, 'receiver_required'))
                if raised:
                    raise outcome.value
                return outcome

            with self.subTest(raised=raised), mock.patch.object(
                    self.writer, 'submit_transfer', side_effect=submit_transfer):
                reply = self.send(key=f'receiver-{raised}')
                self.assertEqual(self.sender_dump(), before)
                if check_receiver:
                    self.assertEqual(receiver_path.read_bytes(), receiver_before)
                self.assertEqual(reply['error'], {
                    'code': 'E_API_UNAVAILABLE', 'class': 'unavailable',
                    'cause': {'kind': expected}, 'remedy': remedy,
                })

    def seed_stopped_restore_hold(self):
        from relay_engine import restore_cancel

        self.guarded_setup()
        self.seed()
        self.assertEqual(self.writer.request_project_stop(Q, 'fixture'), 'stopped')
        # A subsequent writer job drains the posted stop before reading the route.
        self.write(lambda _conn: None)
        with self.writer._lock:
            self.assertEqual(self.writer._transfer_receiver_route(Q), 'stopped')
        path = store_layout.ledger_path(self.root, Q)
        with closing(store_layout.open_ledger(self.root, Q)) as receiver:
            receiver.execute('BEGIN IMMEDIATE').close()
            chain = approvals.mint_chain(receiver, Q, predecessor=None, job_id=None)
            receiver.commit()
            with path.open('rb') as ledger:
                self.approval_service.set_current(Q, chain, ledger_fd=ledger.fileno(),
                                                  expected=None, bind='first')
            restore_cancel.cancel_all(receiver, Q, 'fixture-restore', 1)

    def release_stopped_restore_hold(self):
        from relay_engine import restore_cancel

        with closing(store_layout.open_ledger(self.root, Q)) as receiver, \
                approval_seal.install(self.approval_service):
            restore_cancel.release(receiver, Q, 'operator', 2, surface='terminal')
            self.assertIsNone(restore_cancel.held(receiver, Q))

    def test_stopped_restore_held_receiver_escalates_until_release(self):
        self.seed_stopped_restore_hold()
        self.receiver_refusal('receiver_unavailable', 'ask_top_seat', check_receiver=True)
        self.release_stopped_restore_hold()
        self.admitted(self.send(key='receiver-released'))

    def test_restore_released_stopped_receiver_admits(self):
        # An independently runnable base control, even when the preceding test is red.
        self.seed_stopped_restore_hold()
        self.release_stopped_restore_hold()
        self.admitted(self.send(key='receiver-released'))

    def test_held_receiver_transition_guards_keep_retry_remedy(self):
        self.seed(served=False)
        guards = {'pending_start': self.writer._pending_project_start,
                  'pending_stop': self.writer._pending_project_stop,
                  'unavailable': self.writer._closing_projects}
        with mock.patch.dict(self.writer._held, {Q: api_writer.Hold('other', 'fixture')}):
            for state, guard in guards.items():
                with self.subTest(state=state):
                    with self.writer._lock:
                        guard.add(Q)
                    try:
                        self.receiver_refusal('admission_not_stored', 'retry_same_submission')
                    finally:
                        with self.writer._lock:
                            guard.discard(Q)

    def test_held_receiver_escalates_on_both_reply_routes(self):
        self.seed(served=False)
        # The CLI witness exercises the actual held join; drive both handler
        # reply shapes here from the writer's resulting state.
        with mock.patch.dict(self.writer._held, {Q: api_writer.Hold('other', 'fixture')}):
            self.receiver_refusal('receiver_unavailable', 'ask_top_seat')

    def test_queued_receiver_still_retries_on_both_reply_routes(self):
        self.seed(served=False)
        slot = api_writer._JoinSlot(Q, api_writer.JoinTicket())
        with (mock.patch.dict(self.writer._held, {Q: api_writer.Hold('other', 'fixture')}),
              mock.patch.dict(self.writer._join_slot, {Q: slot})):
            self.receiver_refusal('admission_not_stored', 'retry_same_submission')

    def test_receiver_rollback_failed_escalates_on_both_reply_routes(self):
        self.seed()
        # Stand in for an unresolved close recorded by the writer.
        with mock.patch.dict(self.writer._rollback_errors, {Q: OSError('fixture-close')}):
            self.receiver_refusal('receiver_unavailable', 'ask_top_seat')

    def test_receiver_identity_changed_escalates_on_both_reply_routes(self):
        self.seed()
        path = store_layout.ledger_path(self.root, Q)
        os.rename(path, path.with_suffix('.orig'))
        try:
            path.touch(mode=0o600)
            self.receiver_refusal('receiver_unavailable', 'ask_top_seat')
        finally:
            path.with_suffix('.orig').replace(path)

    def test_receiver_read_error_still_retries_on_both_reply_routes(self):
        self.seed()
        with mock.patch.object(submit, 'check_project', side_effect=sqlite3.OperationalError('busy')):
            self.receiver_refusal('admission_not_stored', 'retry_same_submission')

    def test_retryable_layout_discriminators_keep_wire_remedy(self):
        self.seed()
        # The guarded writer tests independently reach both source sites.
        for reason in ('stopped_read_changed', 'guard_catalogue_unavailable', 'layout_fault'):
            with self.subTest(reason=reason), mock.patch.object(
                    self.writer, '_transfer_read_receiver',
                    return_value=api_writer.ReceiverUnavailable(Q, reason)):
                self.receiver_refusal('admission_not_stored', 'retry_same_submission')

    def test_route_changed_not_stored(self):
        self.seed()
        real = self.writer.submit_transfer

        def withdraw_route(job):
            with closing(store_layout.open_catalogue(self.root)) as conn:
                conn.execute("UPDATE project_routes SET name='moved' WHERE project_id=?", (Q,)).close()
                conn.commit()
            return real(job)

        with mock.patch.object(self.writer, 'submit_transfer', side_effect=withdraw_route):
            self.refused(self.send(), 'admission_not_stored')
        self.assertEqual(self.counts(), (0,) * len(TABLES))

    def test_two_receivers_all_or_nothing(self):
        self.seed()
        self.seed(R, 'other', seat=False)
        with self.intercept() as outcomes:
            self.refused(self.send(to=REMOTE + ', remote.implementer@other'),
                         'integrity', engine='E-ADDRESS')
        self.assertEqual(len(outcomes), 1)
        self.assertTrue(outcomes[0].commit)
        self.assertEqual(self.counts(), (0, 0, 0, 0, 0, 0, 1))

    def test_replay_with_receiver_unreadable(self):
        self.seed()
        first = self.admitted(self.send())
        self.writer.request_project_stop(Q, 'fixture')
        with self.intercept() as outcomes, mock.patch.object(
                api_writer.TransferTurn, 'read_receiver', side_effect=AssertionError('read on replay')):
            self.assertEqual(self.admitted(self.send()), first)
        self.assertEqual(outcomes, [])

    def test_allowed_delivers_in_commit(self):
        self.seed()
        self.write(lambda conn: conn.execute(
            "INSERT INTO cross_project_allows(receiver_project_id,revision,granted_at,granted_by)"
            " VALUES (?,1,1,'operator')", (Q,)).close())
        relay = self.admitted(self.send())
        self.assertEqual(self.durable('SELECT state FROM xproject_transfers'), [('delivered',)])
        self.assertEqual(self.durable('SELECT relay_id FROM xproject_deliveries'), [(relay,)])
        self.assertEqual(self.durable('SELECT to_state FROM xproject_events'), [('delivered',)])

    def test_no_outer_transaction_control(self):
        self.seed()
        trace = self.trace_sender()
        self.admitted(self.send())
        controls = [s for s in trace if s in ('BEGIN IMMEDIATE', 'BEGIN', 'COMMIT', 'END', 'ROLLBACK')]
        self.assertEqual(controls[-2:], ['BEGIN IMMEDIATE', 'COMMIT'])
        self.assertEqual(controls.count('COMMIT'), 1)
        self.assertIn('SAVEPOINT engine_transfer_admission', trace)
        self.assertIn('RELEASE engine_transfer_admission', trace)

    def test_hook_failure_rollback_answer(self):
        self.seed()
        self.write(lambda conn: conn.execute('CREATE TABLE rollback_witness (label TEXT)').close())
        self.enterContext(mock.patch.dict(schema.TABLE_OWNERS, {'rollback_witness': 'authority'}))
        real = api_submit.ServiceContext.submit_context

        holders, refusals = [], []
        marker = object()

        def fail(_conn, _admitted, _draft, ctx):
            holders.append(ctx.hook_state)
            ctx.hook_state.token = marker
            raise ValueError('test hook failure')

        for label in ('already-voided', 'voided', None):
            def repair(conn, ctx):
                self.assertIs(ctx.hook_state, holders[-1])
                self.assertIs(ctx.hook_state.token, marker)
                conn.execute('INSERT INTO rollback_witness VALUES (?)', (label,)).close()
                return label

            def configure(service, *args, **kwargs):
                return replace(real(service, *args, **kwargs), after_admit=fail, after_rollback=repair,
                               after_admit_writes=frozenset({'rollback_witness'}))

            refuse = api_submit.map_refusal

            def record_refusal(error):
                refusals.append(error)
                return refuse(error)

            with (self.subTest(label=label), self.intercept() as outcomes,
                  mock.patch.object(api_submit.ServiceContext, 'submit_context', configure),
                  mock.patch.object(api_submit, 'map_refusal', side_effect=record_refusal)):
                before = self.counts()
                with (mock.patch.object(approvals, 'commit', wraps=approvals.commit) as commit,
                      mock.patch.object(self.writer, 'submit_callee', wraps=self.writer.submit_callee) as follow):
                    remote = self.send(key='remote-' + str(label))['error']
                self.assertEqual(outcomes, [api_writer.JobOutcome(False, None)])
                self.assertEqual(follow.call_count, 1)
                self.assertEqual(len(commit.call_args_list), 1)
                self.assertEqual(commit.call_args.kwargs, {})
                self.assertEqual(self.counts(), (*before[:-1], before[-1] + 1))
                err = refusals[-1]
                local = self.send(to='platform.implementer', key='local-' + str(label))['error']
                self.assertEqual(local['cause'], {'kind': 'authority_unavailable'})
                self.assertEqual(remote, local)
                self.assertEqual(err.code, 'E-ADMISSION-HOOK')
                if label == 'already-voided':
                    self.assertEqual(err.reservation, 'undone-with-notice')
                    self.assertEqual(err.as_dict()['reservation_note'],
                        'what the admission hook ' + submit._hook_name(fail)
                        + ' reserved was undone by another writer, and the operator was told')
                else:
                    self.assertIsNone(err.reservation)
                    self.assertEqual(set(err.as_dict()), {'code', 'cls', 'cause', 'remedy'})
        self.assertEqual(self.counts(), (0, 0, 0, 0, 0, 0, 6))
        self.assertEqual(self.durable('SELECT label FROM rollback_witness'),
                         [(x,) for x in ('already-voided', 'already-voided', 'voided', 'voided', None, None)])

    def prepare(self, key='a'):
        source = Path(self.tmp.name) / f'{key}.md'
        source.write_bytes(b'plan\n')
        refs = ('file:' + str(source),)
        plan = self.call(draft('PLAN', to='platform.implementer', needs='review',
                               bundle=key, refs=refs), key + '-plan').response
        self.assertIn('result', plan, plan)
        review = self.call(draft('PLAN-REVIEW', to='platform.planner', verdict='approve',
                                 refs=refs, parent=plan['result']['relay_id'],
                                 cc='v3.orchestrator-planner'), key + '-review', 'implementer').response
        self.assertIn('result', review, review)
        payload = draft('IMPL', to='platform.implementer', cc=REMOTE, needs='act',
                        parent=review['result']['relay_id'])
        self.grants[key] = payload.replace(b'\n\n', b'\nREPO: platform-fixture\n\n', 1)

    def issue(self, key='a'):
        return self.call(self.grants[key], key, 'orchestrator-planner').response

    def issued(self, response, key='a'):
        self.assertIn('result', response, response)
        receipt = response['result']
        row, = self.durable('SELECT id,handle,created_at FROM relays WHERE submission_key=?', (key,))
        self.assertEqual({k: v for k, v in receipt.items() if k != 'slip'},
                         dict(relay_id=row[0], handle=str(row[1]), created_at=str(row[2])))
        self.assertEqual(self.durable('SELECT issuer_seat_id,seat_id FROM slips WHERE issued_in=?',
                                      (row[0],)), [('orchestrator-planner', 'implementer')])
        return receipt

    @contextmanager
    def with_recovery(self, after_admit, after_rollback, *, writes=frozenset(), transform=lambda ctx: ctx):
        real = api_submit.ServiceContext.submit_context

        def context(service, *args, **kwargs):
            return transform(replace(real(service, *args, **kwargs), after_admit=after_admit,
                                     after_rollback=after_rollback, after_admit_writes=frozenset(writes)))

        with mock.patch.object(api_submit.ServiceContext, 'submit_context', context):
            yield

    def test_verified_empty_holder_refuses_ordinarily(self):
        self.seed()
        holders = []

        def fail(_conn, _admitted, _draft, ctx):
            holders.append(ctx.hook_state)
            raise ValueError('fixture')

        def repair(_conn, ctx):
            self.assertIs(ctx.hook_state, holders[0])
            self.assertIsNone(ctx.hook_state.token)

        recovery = mock.Mock(side_effect=repair)
        with self.with_recovery(fail, recovery), self.intercept() as outcomes:
            self.refused(self.send(), 'authority_unavailable')
        recovery.assert_called_once()
        self.assertEqual(outcomes, [api_writer.JobOutcome(False, None)])
        self.assertEqual(self.durable('SELECT code FROM refusals'), [('E-ADMISSION-HOOK',)])

    def test_submit_reports_no_slip_with_reason_for_sole_foreign_to(self):
        self.doCleanups()
        fixtures.SubmitServiceTests.setUp(self)
        self.seed()
        self.grants = {}
        self.enterContext(approval_seal.install(self.approval_service))
        self.prepare()
        target = REMOTE.encode()
        before = self.grants['a']
        self.grants['a'] = before.replace(b'TO: platform.implementer\n', b'TO: ' + target + b'\n', 1)
        self.grants['a'] = self.grants['a'].replace(b'CC: ' + target + b'\n', b'', 1)
        self.assertNotEqual(before, self.grants['a'])
        first = self.issue()
        relay_id = self.admitted(first)
        self.assertEqual(self.durable("SELECT seat_id FROM recipients WHERE relay_id=? AND role='to'",
                                     (relay_id,)), [])
        self.assertEqual(self.durable('SELECT id FROM slips WHERE issued_in=?', (relay_id,)), [])
        self.assertEqual(first['result'].get('slip'), {
            'kind': 'none', 'reason': 'no single TO seat in the sender\'s project',
        })
        replay = self.issue()
        self.assertEqual(self.admitted(replay), relay_id)
        self.assertEqual(replay['result'].get('slip'), {'kind': 'none', 'reason': 'not-reported'})

    def test_recovered_transfer_success_reports_outcome(self):
        self.check_recovered_transfer_outcome(readable=True)

    def test_racing_transfer_replay_reports_original_issuance(self):
        self.seed()
        self.grants = {}
        self.enterContext(approval_seal.install(self.approval_service))
        self.prepare()
        first = self.issued(self.issue())
        # Simulate the preflight snapshot missing a receipt now visible under lock.
        with (mock.patch.object(submit, 'replay_in_snapshot', return_value=None) as preflight,
              mock.patch.object(slips, 'issuance_outcome', wraps=slips.issuance_outcome) as outcome):
            retry = self.issued(self.issue())
        preflight.assert_called_once()
        outcome.assert_called_once()
        conn, relay_id = outcome.call_args.args
        self.assertIsInstance(conn, api_writer.TurnConnection)
        self.assertEqual(relay_id, first['relay_id'])
        self.assertEqual(retry, first)
        self.assertEqual(retry['slip']['kind'], 'live')

    def test_outcome_read_failure_keeps_transfer_success(self):
        self.check_recovered_transfer_outcome(readable=False)

    def check_recovered_transfer_outcome(self, *, readable):
        self.doCleanups()
        fixtures.SubmitServiceTests.setUp(self)
        self.seed()
        self.grants = {}
        self.enterContext(approval_seal.install(self.approval_service))
        self.prepare()
        commit = api_writer._commit_sender

        def commit_then_report_error(conn, **kwargs):
            commit(conn, **kwargs)
            raise sqlite3.IntegrityError('test-only transfer commit answer lost')

        read_context = nullcontext()
        if not readable:
            read_context = mock.patch.object(slips, 'issuance_outcome', create=True,
                side_effect=sqlite3.OperationalError('test-only outcome read refused'))
        with (self.intercept() as outcomes,
              mock.patch.object(api_writer, '_commit_sender', side_effect=commit_then_report_error),
              read_context):
            receipt = self.issued(self.issue())
        self.assertEqual([outcome.fault for outcome in outcomes], ['commit_unknown'])
        [(slip_id, handle)] = self.durable('SELECT id,handle FROM slips WHERE issued_in=?',
                                         (receipt['relay_id'],))
        expected = {'kind': 'live', 'slip_id': slip_id, 'handle': str(handle)}
        self.assertEqual(receipt.get('slip'), expected if readable else {'kind': 'unread'})

    def test_commit_raised_read_back_answers(self):
        self.seed()
        self.write(lambda conn: (
            conn.execute('CREATE TABLE fk_target (id INTEGER PRIMARY KEY)').close(),
            conn.execute('CREATE TABLE fk_deferred (id INTEGER REFERENCES fk_target(id)'
                         ' DEFERRABLE INITIALLY DEFERRED)').close()))
        real_commit = api_writer._commit_sender

        def stored(conn, **kwargs):
            real_commit(conn, **kwargs)
            raise sqlite3.IntegrityError('COMMIT answer lost')

        def orphan(turn, outcome):
            turn.sender.execute('INSERT INTO fk_deferred VALUES (1)').close()
            return outcome

        for committed in (False, True):
            with self.subTest(committed=committed):
                repair = mock.Mock(return_value=None)
                with (self.with_recovery(mock.Mock(), repair),
                      self.intercept((lambda _t, outcome: outcome) if committed else orphan) as outcomes,
                      mock.patch.object(api_writer, '_commit_sender',
                                        side_effect=stored if committed else real_commit),
                      mock.patch.object(approvals, 'resolve_commit_raised') as resolve):
                    result = self.send(key=f'read-back-{committed}')
                resolve.assert_not_called()
                if committed:
                    self.assertEqual(outcomes[0].fault, 'commit_unknown')
                    relay = self.admitted(result)
                    self.assertEqual(self.durable('SELECT id FROM relays'), [(relay,)])
                    repair.assert_not_called()
                else:
                    self.assertEqual(outcomes[0].fault, 'commit_failed')
                    self.refused(result, 'admission_not_stored')
                    repair.assert_called_once()
                self.assertEqual(self.durable('SELECT code FROM refusals'), [('E-ADMISSION-COMMIT',)])

        for committed in (False, True):
            with self.subTest(callee_unavailable=True, committed=committed):
                recover = mock.Mock(return_value=None)
                refuse = api_submit.map_refusal
                seen = []

                def capture(error):
                    seen.append(error)
                    return refuse(error)

                with (self.with_recovery(mock.Mock(), recover),
                      self.intercept((lambda _t, outcome: outcome) if committed else orphan) as outcomes,
                      mock.patch.object(api_writer, '_commit_sender',
                                        side_effect=stored if committed else real_commit),
                      mock.patch.object(self.writer, 'submit_callee',
                                        side_effect=api_writer.WriterUnavailable('stopped')) as follow,
                      mock.patch.object(api_submit, 'map_refusal', side_effect=capture)):
                    self.refused(self.send(key=f'no-read-back-{committed}'), 'admission_unknown')
                follow.assert_called_once()
                recover.assert_not_called()
                expected = errors.error_for('E-ADMISSION-UNKNOWN',
                    variant='commit-unconfirmed' if committed else None, **seen[0].params)
                self.assertEqual(seen[0].cause, expected.cause)
                self.assertEqual(len(outcomes), 1)
                self.assertEqual(self.durable('SELECT code FROM refusals'), [('E-ADMISSION-COMMIT',)])

        with self.subTest(published_token=True):
            self.doCleanups()
            # Use the real production context, not the no-recovery control above.
            fixtures.SubmitServiceTests.setUp(self)
            self.seed()
            self.grants = {}
            self.enterContext(approval_seal.install(self.approval_service))
            self.prepare()
            hook = slips.on_admitted
            resolver = approvals.resolve_commit_raised
            holders, transactions = [], []

            def remember(conn, admitted, parsed, ctx):
                hook(conn, admitted, parsed, ctx)
                holders.append(ctx.hook_state)

            def resolve(conn, token):
                transactions.append(conn.in_transaction)
                resolver(conn, token)

            def phase(site):
                if site == 'returned':
                    transactions.append(self.writer._conn.in_transaction)

            with (mock.patch.object(slips, 'on_admitted', side_effect=remember),
                  mock.patch.object(approvals, 'resolve_commit_raised', side_effect=resolve) as readback,
                  mock.patch.object(api_writer, '_commit_sender', side_effect=stored),
                  mock.patch.object(self.writer, '_phase_hook', side_effect=phase)):
                self.issued(self.issue())
            readback.assert_called_once()
            self.assertIs(readback.call_args.args[1], holders[0].token)
            self.assertEqual(transactions, [True, False])
            self.assertEqual(self.durable('SELECT code FROM refusals'), [])

        for phase in ('began', 'finishing', 'commit_permitted'):
            with self.subTest(stopped_at=phase):
                self.doCleanups()
                self.setUp()
                self.seed()
                hook, recover = mock.Mock(), mock.Mock()
                with self.with_recovery(hook, recover):
                    result, outcome = self.stop_at(phase, 'transfer')
                self.refused(result, 'admission_not_stored' if phase == 'began' else 'admission_unknown')
                self.assertEqual(hook.call_count, int(phase != 'began'))
                self.assertEqual(outcome.fault,
                                 'stop_commit_unknown' if phase == 'commit_permitted' else 'stop_unwritten')
                recover.assert_not_called()

    def stop_at(self, phase, kind, *, call=None):
        parked, release = threading.Event(), threading.Event()
        epoch = SimpleNamespace(attempt=None, admission_closed=False)
        real = getattr(self.writer, 'submit_' + kind)
        outcomes = []

        def pause(site):
            if site == phase and getattr(self.writer._active_request, 'kind', None) == kind:
                parked.set()
                if not release.wait(10):
                    raise RuntimeError('test did not release the parked writer')

        def submit_job(*args):
            result = real(*args)
            outcomes.append(result)
            return result

        worker = self.writer._worker
        with (mock.patch.object(self.writer, '_epoch', epoch),
              mock.patch.object(self.writer, '_phase_hook', pause),
              mock.patch.object(self.writer, 'submit_' + kind, side_effect=submit_job),
              ThreadPoolExecutor(1) as pool):
            pending = pool.submit(call or (lambda: self.send(key=f'{kind}-{phase}')))
            try:
                self.assertTrue(parked.wait(4),
                                f'{kind} did not reach {phase}: {pending.result() if pending.done() else ""}')
                now = time.monotonic()
                epoch.attempt = SimpleNamespace(active=now, work=now + 3)
                epoch.admission_closed = True
                self.assertTrue(self.writer.fence_for_stop(epoch.attempt))
                response = pending.result(4)
            finally:
                release.set()
            worker.join(10)
            self.assertFalse(worker.is_alive(), 'writer did not join after its stop')
        outcome, = outcomes
        return response, outcome

    def test_custody_failure_writes_nothing(self):
        self.seed()
        for follow_up in (False, True):
            for changed in ('foreign-holder', 'context-empty', 'attempt-empty', 'both-empty', 'reference'):
                with self.subTest(follow_up=follow_up, changed=changed):
                    ran = mock.Mock(side_effect=ValueError('fixture'))
                    repair = mock.Mock(return_value=None)
                    admit = api_submit._run_transfer
                    callee = self.writer.submit_callee

                    def damage(ctx):
                        if changed == 'foreign-holder':
                            return replace(ctx, hook_state=submit.HookState(ledger_path=None))
                        if changed in ('context-empty', 'both-empty'):
                            return replace(ctx, hook_state=None)
                        return ctx

                    def turn(*args, **kwargs):
                        if not follow_up and 'attempt' in kwargs:
                            if changed == 'reference':
                                kwargs['attempt'] = None
                            if changed in ('attempt-empty', 'both-empty'):
                                kwargs['attempt'].holder = None
                        return admit(*args, **kwargs)

                    def follow(project, job):
                        if follow_up:
                            if changed == 'reference':
                                job = replace(job, attempt=None)
                            if changed in ('attempt-empty', 'both-empty'):
                                job.attempt.holder = None
                        return callee(project, job)

                    # Alter the job's context only at the requested job entry;
                    # replay reads may also construct a context but never use custody.
                    def transform(ctx):
                        if bool(ran.call_count) == follow_up:
                            return damage(ctx)
                        return ctx

                    trace = self.trace_sender()
                    with (self.with_recovery(ran, repair, transform=transform),
                          mock.patch.object(api_submit, '_run_transfer', side_effect=turn),
                          mock.patch.object(self.writer, 'submit_callee', side_effect=follow) as recovery_job):
                        self.refused(self.send(key=f'{follow_up}-{changed}'), 'admission_unknown')
                    repair.assert_not_called()
                    self.assertEqual(ran.call_count, int(follow_up))
                    self.assertEqual(recovery_job.call_count, int(follow_up))
                    self.assertEqual(trace.count('BEGIN IMMEDIATE'), 1)
                    self.assertEqual(self.counts(), (0,) * len(TABLES))

    def test_before_hook_answers_unchanged_with_rollback(self):
        # Check the adapter boundary, separately from the writer's own file
        # validation after dispatch. The transfer holder needs no local read.
        port = mock.Mock(spec=api_writer.StorePort)
        port.ledger_file.side_effect = api_writer.WriterUnavailable('store_held')
        port.submit_callee.return_value = {'local': 'dispatched'}
        service = api_submit.SubmitService(replace(self.context, port=port))
        binding = self.states['planner'].binding
        local = base64.b64encode(draft(to='platform.implementer')).decode()
        with self.subTest(local_adapter=True):
            self.assertEqual(service.run({'submission_key': 'local', 'draft_base64': local}, binding),
                             {'local': 'dispatched'})
            port.ledger_file.assert_not_called()
            port.submit_callee.assert_called_once()
        port.reset_mock()
        with self.subTest(malformed_local=True):
            refusal = service.run({'submission_key': 'bad', 'draft_base64': '!'}, binding)
            self.assertEqual((refusal.code, refusal.cause_kind), ('E_API_INTERNAL', 'handler_fault'))
            self.assertEqual(port.mock_calls, [])

        for case in ('proof', 'foreign-parent', 'receiver-required', 'route-changed', 'stop-unwritten'):
            results = []
            for recovery in (False, True):
                with self.subTest(case=case, recovery=recovery):
                    self.doCleanups()
                    self.setUp()
                    self.seed(seat=case != 'proof', served=case != 'receiver-required')
                    recover = mock.Mock()
                    real = self.writer.submit_transfer

                    def withdraw_route(job):
                        with closing(store_layout.open_catalogue(self.root)) as conn:
                            conn.execute("UPDATE project_routes SET name='moved' WHERE project_id=?", (Q,)).close()
                            conn.commit()
                        return real(job)

                    with (self.with_recovery(mock.Mock(), recover if recovery else None),
                          mock.patch.object(self.writer, 'submit_callee', wraps=self.writer.submit_callee) as follow):
                        if case == 'stop-unwritten':
                            response, _ = self.stop_at('began', 'transfer')
                        elif case == 'foreign-parent':
                            response = self.send(to='platform.implementer', parent='#1@receiver')
                        elif case == 'route-changed':
                            with mock.patch.object(self.writer, 'submit_transfer', side_effect=withdraw_route):
                                response = self.send()
                        else:
                            response = self.send()
                    refusals = self.durable('SELECT code, draft_sha256 FROM refusals')
                    results.append((response['error'], self.counts(), refusals))
                    recover.assert_not_called()
                    follow.assert_not_called()
            self.assertEqual(len(results), 2)
            self.assertEqual(*results)

    def ended_fixture(self):
        def initialize(conn):
            conn.execute('CREATE TABLE ended_witness (id INTEGER PRIMARY KEY)').close()
            conn.execute('INSERT INTO ended_witness VALUES (1)').close()
        self.write(initialize)
        self.enterContext(mock.patch.dict(schema.TABLE_OWNERS, {'ended_witness': 'authority'}))

    def end_in_hook(self, conn):
        # SQLite's progress guard can interrupt as ROLLBACK ends the turn,
        # yielding OperationalError with the UNIQUE diagnostic on macOS.
        with self.assertRaisesRegex(sqlite3.DatabaseError, r'UNIQUE constraint failed: ended_witness\.id'):
            conn.execute('INSERT OR ROLLBACK INTO ended_witness VALUES (1)').close()
        self.assertFalse(conn.in_transaction)

    def test_indeterminate_after_hook_answers_unknown(self):
        self.seed()
        self.ended_fixture()
        recovery = mock.Mock()

        def hook(conn, *_args):
            self.end_in_hook(conn)
            raise ValueError('fixture')

        real_cleanup = self.writer._cleanup_transfer_connections

        def cleanup(*args, **kwargs):
            failures = real_cleanup(*args, **kwargs)
            if fault == 'rollback_failed':
                self.assertEqual(failures, {})
                return {P: sqlite3.OperationalError('fixture cleanup failure')}
            return failures

        for fault in ('job_ended_transaction', 'rollback_failed'):
            with (self.subTest(fault=fault), self.with_recovery(hook, recovery, writes={'ended_witness'}),
                  self.intercept() as outcomes,
                  mock.patch.object(self.writer, '_cleanup_transfer_connections', side_effect=cleanup),
                  mock.patch.object(self.writer, 'submit_callee', wraps=self.writer.submit_callee) as follow):
                self.refused(self.send(key=fault), 'admission_unknown')
            self.assertEqual(outcomes[0].fault, fault)
            self.assertTrue(outcomes[0].indeterminate)
            recovery.assert_not_called()
            follow.assert_not_called()
            self.assertEqual(self.counts(), (0,) * len(TABLES))

    def test_base_exception_after_hook_propagates(self):
        self.seed()
        self.ended_fixture()
        real_commit = api_writer._commit_sender
        recovery = mock.Mock()

        class Abandon(BaseException):
            pass

        for mode in ('live', 'ended', 'committed'):
            with self.subTest(mode=mode):
                failure = Abandon(mode)

                def hook(conn, *_args):
                    if mode == 'ended':
                        self.end_in_hook(conn)
                    if mode != 'committed':
                        raise failure

                def commit(conn, **kw):
                    real_commit(conn, **kw)
                    raise failure

                with (self.with_recovery(hook, recovery, writes={'ended_witness'}),
                      self.intercept() as outcomes,
                      mock.patch.object(api_writer, '_commit_sender', side_effect=commit)):
                    with self.assertRaises(Abandon) as caught:
                        response = self.send(key=mode)
                        self.fail(f'expected abandonment, got {response!r} from {outcomes!r}')
                self.assertIs(caught.exception, failure)
                if mode != 'live':
                    self.assertEqual(outcomes[0].fault,
                                     'job_ended_transaction' if mode == 'ended' else 'commit_unknown')
                self.assertEqual(self.durable('SELECT submission_key FROM relays'),
                                 [('committed',)] if mode == 'committed' else [])
                self.assertEqual(self.durable('SELECT code FROM refusals'), [])
        recovery.assert_not_called()

    def test_follow_up_result_only_after_commit(self):
        self.seed()
        marker = object()

        class Abandon(BaseException):
            pass

        def fail(_conn, _admitted, _draft, ctx):
            ctx.hook_state.token = marker
            raise ValueError('fixture')

        def raises(conn, _ctx):
            self.assertIsInstance(conn, sqlite3.Connection)
            if mode == 'closed':
                conn.close()
            raise failure

        self.write(lambda conn: conn.execute('CREATE TABLE rollback_witness (label TEXT)').close())
        self.enterContext(mock.patch.dict(schema.TABLE_OWNERS, {'rollback_witness': 'authority'}))

        def write_witness(conn, _ctx):
            conn.execute("INSERT INTO rollback_witness VALUES ('settled')").close()
            return 'voided'

        with (self.with_recovery(fail, write_witness, writes={'rollback_witness'}),
              mock.patch.object(approvals, 'commit', wraps=approvals.commit) as commit):
            response, outcome = self.stop_at('handed', 'callee')
        self.refused(response, 'admission_unknown')
        self.assertEqual(outcome, api_writer.JobOutcome(False, None, True, 'stop_commit_unknown'))
        self.assertLessEqual(self.counts()[-1], 1)
        self.assertLessEqual(len(self.durable('SELECT label FROM rollback_witness')), 1)
        for call in commit.call_args_list:
            self.assertEqual(call.kwargs, {})

        self.doCleanups()
        self.setUp()
        self.seed()

        for mode in ('ordinary', 'unrecognized', 'open', 'closed'):
            with self.subTest(mode=mode):
                failure = ValueError('fixture') if mode == 'ordinary' else Abandon('fixture')
                opts = {'return_value': object()} if mode == 'unrecognized' else {'wraps': self.writer.submit_callee}
                with (self.with_recovery(fail, raises),
                      mock.patch.object(self.writer, 'submit_callee', **opts) as follow):
                    if mode in ('open', 'closed'):
                        with self.assertRaises(Abandon) as caught:
                            self.send(key=mode)
                        self.assertIs(caught.exception, failure)
                        self.assertEqual(failure.args, ('fixture',))
                        if mode == 'closed':
                            self.assertEqual(failure.__notes__, ['writer handle closed by the job'])
                    else:
                        self.refused(self.send(key=mode), 'admission_unknown')
                    follow.assert_called_once()
                self.assertEqual(self.counts(), (0,) * len(TABLES))
        self.refused(self.send(key='after-closed'), 'runtime_not_ready')

    def test_committed_outcome_survives_cleanup_failure(self):
        for admit in (True, False):
            with self.subTest(admit=admit):
                if not admit:
                    # A reported sender cleanup failure retires its connection.
                    self.doCleanups()
                    self.setUp()
                self.seed(seat=admit)
                real_cleanup = self.writer._cleanup_transfer_connections
                injected = []

                def cleanup_with_failure(conns, *args, **kwargs):
                    failures = real_cleanup(conns, *args, **kwargs)
                    self.assertEqual(failures, {})
                    if P in conns:
                        injected.append(P)
                        return {P: sqlite3.OperationalError('observed cleanup failure')}
                    return failures

                if not admit:
                    local = self.send(to='absent.planner', key='local-refusal')
                    self.refused(local, 'integrity', engine='E-ADDRESS')
                with self.intercept() as outcomes, mock.patch.object(
                        self.writer, '_cleanup_transfer_connections', side_effect=cleanup_with_failure):
                    response = self.send(key='cleanup-outcome')
                self.assertEqual(injected, [P])
                self.assertEqual(len(outcomes), 1)
                outcome, = outcomes
                self.assertTrue(outcome.commit)
                self.assertFalse(outcome.indeterminate)
                self.assertEqual(outcome.fault, 'rollback_failed')
                if admit:
                    self.assertIsInstance(outcome.value, submit.Admitted)
                    self.assertEqual(self.durable('SELECT id FROM relays'), [(outcome.value.relay_id,)])
                    self.assertEqual(self.admitted(response), outcome.value.relay_id)
                else:
                    self.assertIsInstance(outcome.value, submit.TurnRefusal)
                    self.assertEqual(self.counts()[0], 0)
                    self.assertEqual(self.counts()[-1], 2)
                    self.assertEqual(response['error'], local['error'])

    def test_writer_outcome_map(self):
        self.seed()

        def deferred_fk(conn):
            conn.execute('CREATE TABLE fk_parent (id INTEGER PRIMARY KEY)').close()
            conn.execute('CREATE TABLE fk_child (pid INTEGER REFERENCES fk_parent(id)'
                         ' DEFERRABLE INITIALLY DEFERRED)').close()

        self.write(deferred_fk)

        def orphan(turn, outcome):
            self.assertTrue(outcome.commit)
            self.assertIsInstance(outcome.value, submit.Admitted)
            turn.sender.execute('INSERT INTO fk_child VALUES (1)').close()
            return outcome

        real_commit = api_writer._commit_sender

        def committed_then_raise(conn):
            real_commit(conn)
            raise sqlite3.IntegrityError('fixture after commit')

        with self.subTest(fault='commit_failed'), self.intercept(orphan) as outcomes:
            self.refused(self.send(), 'admission_not_stored')
            self.assertEqual(outcomes[0].fault, 'commit_failed')
            self.assertEqual(outcomes[0].value.sqlite_errorname, 'SQLITE_CONSTRAINT_FOREIGNKEY')
            self.assertEqual(self.counts(), (0,) * len(TABLES))
            self.assertEqual(self.durable('SELECT * FROM fk_child'), [])

        with self.subTest(fault='commit_unknown'), self.intercept() as outcomes, mock.patch.object(
                api_writer, '_commit_sender', committed_then_raise):
            self.refused(self.send(key='after'), 'admission_unknown')
            self.assertEqual(outcomes[0].fault, 'commit_unknown')
            self.assertIsInstance(outcomes[0].value, sqlite3.IntegrityError)
            self.assertEqual(self.durable("SELECT submission_key FROM relays"), [('after',)])

        for committing in (False, True):
            with self.subTest(committing=committing):
                self.setUp()
                self.seed()
                self.stopped(committing)

    def stopped(self, committing):
        parked, release, interrupted = (threading.Event() for _ in range(3))
        phase = 'commit_permitted' if committing else 'finishing'
        real_interrupt = self.writer._interrupt
        request = None

        def pause(site):
            if site != phase:
                return
            nonlocal request
            active = self.writer._active_request
            if active.kind == 'transfer':
                request = active
                parked.set()
                self.assertTrue(release.wait(4))

        def interrupt(conns):
            real_interrupt(conns)
            interrupted.set()

        epoch = SimpleNamespace(attempt=None, admission_closed=False)
        with self.intercept() as outcomes, mock.patch.object(self.writer, '_epoch', epoch), \
                mock.patch.object(self.writer, '_phase_hook', pause), \
                mock.patch.object(self.writer, '_interrupt', interrupt), ThreadPoolExecutor(2) as pool:
            pending = pool.submit(self.send, key=f'stop-{committing}')
            try:
                self.assertTrue(parked.wait(2), 'actual transfer did not reach stop seam')
                now = time.monotonic()
                epoch.attempt = SimpleNamespace(active=now + (0.2 if committing else 0), work=now + 3)
                epoch.admission_closed = True
                fence = pool.submit(self.writer.fence_for_stop, epoch.attempt)
                self.assertTrue(interrupted.wait(2))
                if not committing:
                    release.set()
                self.refused(pending.result(3), 'admission_unknown' if committing
                             else 'admission_not_stored')
                self.assertEqual(outcomes[0].fault, 'stop_commit_unknown' if committing else 'stop_unwritten')
            finally:
                release.set()
            fence.result(3)
            # The stop fence can answer before the writer has finished the transfer.
            with self.writer._changed:
                self.assertTrue(self.writer._changed.wait_for(
                    lambda: self.writer._active_request is not request, 3),
                    'writer did not retire the transfer before restoring the epoch')
        if not committing:
            self.assertEqual(self.durable("SELECT id FROM relays WHERE submission_key='stop-False'"), [])

    def test_in_lock_replay_hit(self):
        self.seed()
        real = self.writer.submit_transfer
        earlier = []

        def insert_first(job):
            earlier.append(real(job).value)
            return real(job)

        trace = self.trace_sender()
        with mock.patch.object(self.writer, 'submit_transfer', insert_first):
            relay = self.admitted(self.send())
        self.assertEqual(earlier[0].relay_id, relay)
        self.assertEqual(self.durable('SELECT id FROM relays'), [(relay,)])
        self.assertEqual(trace.count('SAVEPOINT engine_transfer_admission'), 2)
        self.assertEqual(trace.count('RELEASE engine_transfer_admission'), 2)

    def test_refusal_order_declared_first(self):
        self.seed(seat=False)
        self.seed(R, 'other', seat=False)
        with self.intercept() as outcomes:
            self.refused(self.send(to='remote.implementer@other', cc=REMOTE), 'integrity', engine='E-ADDRESS')
        self.assertEqual(len(outcomes), 1, 'refusal did not enter a transfer turn')
        self.assertEqual(outcomes[0].value.error.params['field'], 'CC')

    def test_turn_guards_keep_writer_policy(self):
        self.seed()
        real = api_submit.ServiceContext.submit_context
        seen = []
        checked_on = []

        def hook(conn, _admitted, _draft, ctx):
            self.assertIsInstance(conn, api_writer.TurnConnection)
            seen.append(submit.file_system_relay(conn, ctx, draft(to='platform.implementer',
                                                                bundle='nested', subject='nested')))

        def configure(service, *args, **kwargs):
            ctx = real(service, *args, **kwargs)

            def check(conn):
                ctx.sender_check(conn)
                checked_on.append(isinstance(conn, api_writer.TurnConnection))
                if isinstance(conn, api_writer.TurnConnection):
                    with self.assertRaisesRegex(sqlite3.DatabaseError, 'not authorized'):
                        conn.execute('INSERT INTO guard_witness VALUES (0)').close()

            return replace(ctx, sender_check=check, after_admit=hook)

        def probe(turn, outcome):
            self.assertTrue(outcome.commit)
            self.assertNotIn(turn.sender, submit._CHECK_FRAMES)
            self.assertNotIn(turn.sender, submit._HOOK_FRAMES)
            turn.sender.execute('INSERT INTO guard_witness VALUES (1)').close()
            return outcome

        self.write(lambda conn: conn.execute('CREATE TABLE guard_witness (n INTEGER)').close())
        with mock.patch.object(api_submit.ServiceContext, 'submit_context', configure), self.intercept(probe):
            self.admitted(self.send())
        self.assertEqual(self.durable('SELECT id FROM relays WHERE sender_special=\'system\''), [(seen[0].relay_id,)])
        self.assertEqual(checked_on, [False, True])
        self.assertEqual(self.durable('SELECT n FROM guard_witness'), [(1,)])

    def source_binding(self):
        from relay_engine.tests.test_xproject_reads import remote_binding

        self.seed()
        return remote_binding(self, lambda: next(self.tick), 'reply-source')

    def source_write(self, callback):
        def run(conn):
            callback(conn)
            return api_writer.JobOutcome(True, None)
        self.assertTrue(self.writer.submit(Q, Job(run, frozenset({self.writer.ledger_file(Q)}))).commit)

    def reply_source(self, *, allow=True, to='platform.planner@project', receiver=P):
        binding = self.source_binding()
        if allow:
            self.source_write(lambda conn: conn.execute(
                "INSERT INTO cross_project_allows(receiver_project_id,revision,granted_at,granted_by)"
                " VALUES (?,1,1,'operator')", (receiver,)).close())
        receipt = api_submit.SubmitService(self.context).run({
            'draft_base64': base64.b64encode(draft(to=to)).decode(),
            'submission_key': 'reply-source-relay',
        }, binding)
        self.assertNotIsInstance(receipt, api_protocol.ComponentRefusal, receipt)
        return receipt['relay_id'], f"#{receipt['handle']}@receiver", int(receipt['handle'])

    def source_bytes(self):
        db = store_layout.ledger_path(self.root, Q)
        return tuple(p.read_bytes() if p.exists() else None for p in (db, Path(str(db) + '-wal')))

    def foreign_edges(self, relay):
        return self.durable(
            'SELECT kind,ordinal,source_project_id,target_relay_id,target_handle,spelling'
            ' FROM foreign_edges WHERE relay_id=? ORDER BY ordinal', (relay,))

    def test_report_on_foreign_parent_is_not_a_grant(self):
        _, spelling, _ = self.reply_source(to='platform.implementer@project')
        data = draft(kind='IMPL', needs='review', to='platform.planner', parent=spelling)
        tables = [name for name, in self.durable(
            "SELECT name FROM sqlite_schema WHERE type='table'"
            " AND name NOT IN ('refusals', 'sqlite_sequence') ORDER BY name")]
        before = {table: self.durable(f'SELECT * FROM "{table}"') for table in tables}
        source = self.source_bytes()
        prior = self.durable('SELECT project_id,seat_id,code,line FROM refusals ORDER BY id')
        ledger = store_layout.ledger_path(self.root, P)
        with closing(sqlite3.connect(ledger.as_uri() + '?mode=ro', uri=True)) as conn:
            counts = queries.refusal_counts(conn, P)
            with self.intercept() as outcomes:
                result = self.call(data, key='foreign-report', role='implementer').response
            after = queries.refusal_counts(conn, P)

        self.assertEqual(len(outcomes), 1)
        self.assertTrue(outcomes[0].commit)
        self.assertEqual({table: self.durable(f'SELECT * FROM "{table}"') for table in tables},
                         before)
        self.assertEqual(self.source_bytes(), source)
        expected = 'E-PARENT-NOT-GRANT'
        with self.subTest(witness='served reply'):
            self.refused(result, 'integrity', engine=expected)
        with self.subTest(witness='durable row'):
            self.assertEqual(self.durable(
                'SELECT project_id,seat_id,code,line FROM refusals ORDER BY id'),
                prior + [(P, 'implementer', expected, 3)])
        with self.subTest(witness='per-code counts'):
            counts[expected] = counts.get(expected, 0) + 1
            self.assertEqual(after, counts)

    def test_foreign_parent_admitted(self):
        target, spelling, handle = self.reply_source()
        before = self.source_bytes()
        relay = self.admitted(self.send(to='platform.implementer', parent=spelling))
        self.assertEqual(self.foreign_edges(relay), [('parent', 1, Q, target, handle, spelling)])
        self.assertEqual(self.durable(
            'SELECT parent_id,bundle_id FROM relays WHERE id=?', (relay,)), [(None, None)])
        child = self.admitted(self.send(to='platform.implementer', parent=relay, key='local-descendant'))
        ledger = store_layout.ledger_path(self.root, P)
        with closing(sqlite3.connect(ledger.as_uri() + '?mode=ro', uri=True)) as conn:
            with self.assertRaises(errors.EngineError) as err:
                claims.relay_bundle(conn, child)
        self.assertEqual(err.exception.code, 'E-AUTHORITY-NO-BUNDLE')
        self.assertEqual(self.durable(
            "SELECT 1 FROM edges WHERE from_relay_id=? AND kind='parent'", (relay,)), [])
        self.assertEqual(self.source_bytes(), before)

    def test_foreign_ref_admitted(self):
        target, spelling, handle = self.reply_source()
        before = self.source_bytes()
        relay = self.admitted(self.send(to='platform.implementer', refs=(spelling,)))
        self.assertEqual(self.foreign_edges(relay), [('ref', 1, Q, target, handle, spelling)])
        self.assertEqual(self.durable(
            "SELECT 1 FROM edges WHERE from_relay_id=? AND kind='ref'", (relay,)), [])
        self.assertEqual(self.source_bytes(), before)

    def test_foreign_ref_finding_check_refused(self):
        _, spelling, _ = self.reply_source()
        parent = self.admitted(self.send(to='platform.implementer', key='review-parent'))
        baseline = self.counts()
        source = self.source_bytes()
        fields = dict(to='platform.implementer', parent=parent, verdict='must-revise',
                      findings=('advisory 1 check this',))
        with self.intercept() as outcomes:
            response = self.send(key='foreign-finding',
                                 kind='PLAN-REVIEW', refs=(spelling,),
                                 **fields)
        code = 'E-FINDING-NO-CHECK'
        self.refused(response, 'integrity', engine=code)
        self.assertEqual(len(outcomes), 1)
        self.assertEqual(outcomes[0].value.error.cause_key,
                         errors.ERROR_VARIANTS[(code, 'foreign')].cause_key)
        self.assertEqual(self.counts(), (*baseline[:-1], baseline[-1] + 1))
        self.assertEqual(self.durable('SELECT code FROM refusals'), [(code,)])
        self.assertEqual(self.durable('SELECT 1 FROM findings'), [])
        self.assertEqual(self.durable('SELECT 1 FROM foreign_edges'), [])
        self.assertEqual(self.source_bytes(), source)
        with self.intercept() as local_outcomes:
            local_response = self.send(key='local-finding', kind='PLAN-REVIEW',
                                       refs=(parent, spelling), **fields)
        self.assertEqual(len(local_outcomes), 1)
        admitted = self.admitted(local_response)
        self.assertEqual(self.durable(
            'SELECT e.ordinal,e.target_relay_id FROM findings f JOIN edges e ON e.id=f.check_edge_id'
            ' WHERE f.raised_in=?', (admitted,)), [(1, parent)])

    def test_foreign_misses_give_their_own_remedies(self):
        cases = (
            ('E-REF-UNRESOLVED', {'refs': ('#1@receiver',)},
             'cite a relay of that project that this seat has received, or remove the REF'),
            ('E-PARENT-UNKNOWN', {'parent': '#1@receiver'},
             'name a relay you received from that project, or a relay of this project'),
            ('E-ANSWERS-UNKNOWN', {'answers': ('#1@receiver',)},
             'name a relay you received from that project, or a relay of this project that was sent to you'),
            ('E-FINDING-NO-CHECK', {},
             'cite a REF line naming a local path or a Git-pinned file; '
             'an advisory finding may instead cite a relay of this project'),
        )
        for i, (code, fields, remedy) in enumerate(cases):
            with self.subTest(code=code):
                if i:
                    self.doCleanups()
                    self.setUp()
                spelling = '#1@receiver'
                if code == 'E-FINDING-NO-CHECK':
                    _, spelling, _ = self.reply_source()
                    parent = self.admitted(self.send(to='platform.implementer', key='remedy-parent'))
                    fields = dict(parent=parent, kind='PLAN-REVIEW', verdict='must-revise',
                                  refs=(spelling,), findings=('advisory 1 check this',))
                else:
                    self._reply_miss('held')
                with self.intercept() as outcomes:
                    response = self.send(to='platform.implementer', key='remedy', **fields)
                self.refused(response, 'integrity', engine=code)
                self.assertEqual(len(outcomes), 1)
                error = outcomes[0].value.error
                if code == 'E-REF-UNRESOLVED':
                    cause = f'REF {spelling} names no relay this seat has received from that project'
                elif code == 'E-FINDING-NO-CHECK':
                    cause = (f"line {error.params['line']}: the finding's check, REF line 1, names relay "
                             f"{spelling} from another project; a finding's check is a local path, "
                             "a Git-pinned file, or a relay of this project")
                else:
                    field = 'PARENT' if code == 'E-PARENT-UNKNOWN' else 'ANSWERS'
                    cause = (f"line {error.params['line']}: {field} {spelling} "
                             "names no relay you received from that project")
                self.assertEqual((error.code, error.cls, error.cause, error.remedy),
                                 (code, 'integrity', cause, remedy))

    def test_foreign_ref_order_and_digest(self):
        target, spelling, _ = self.reply_source()
        parent = self.admitted(self.send(to='platform.implementer', key='parent'))
        local = self.admitted(self.send(to='platform.implementer', key='local-ref-target'))
        parent_handle, = self.durable('SELECT handle FROM relays WHERE id=?', (parent,))[0]
        spellings = (f'#{parent_handle}', spelling, local)
        payload = draft(to='platform.implementer', parent=parent, refs=spellings)
        relay = self.admitted(self.call(payload, key='mixed').response)
        rows = self.durable(
            "SELECT ordinal,target_relay_id FROM edges WHERE kind='ref' AND from_relay_id=?"
            " UNION ALL SELECT ordinal,target_relay_id FROM foreign_edges"
            " WHERE kind='ref' AND relay_id=? ORDER BY ordinal", (relay, relay))
        self.assertEqual(rows, [(1, parent), (2, target), (3, local)])
        parsed = header.parse(payload)
        targets = [(text, dict(target_type='relay', target_relay_id=rid))
                   for text, rid in zip(spellings, (parent, target, local))]
        actual, = self.durable('SELECT meta_sha256 FROM relays WHERE id=?', (relay,))[0]
        self.assertEqual(actual, submit.meta_digest(parsed, parent_id=parent, targets=targets))
        wrong = [targets[0], (spelling, dict(target_type='relay', target_relay_id=local)),
                 targets[2]]
        for control in (wrong, [targets[1], targets[0], targets[2]]):
            self.assertNotEqual(actual, submit.meta_digest(parsed, parent_id=parent, targets=control))

    def _reply_miss(self, kind):
        if kind == 'wrong-project':
            self.seed(R, 'other')
            self.reply_source(receiver=R, to='remote.implementer@other')
            self.assertEqual(self.source_rows('SELECT receiver_project_id FROM xproject_deliveries'),
                             [(R,)])
        else:
            relay, spelling, _ = self.reply_source(allow=kind not in ('held', 'digest'))
            self.assertEqual(spelling, '#1@receiver')
            if kind == 'digest':
                self.source_write(lambda conn: conn.execute(
                    'INSERT INTO xproject_deliveries VALUES (?,?,?,?)',
                    (relay, P, '0' * 64, 100)).close())

    def source_rows(self, sql, params=()):
        with closing(store_layout.open_ledger(self.root, Q)) as conn, \
                closing(conn.execute(sql, params)) as cursor:
            return cursor.fetchall()

    def test_foreign_parent_unknown_never_member(self):
        for i, kind in enumerate(('held', 'wrong-project')):
            with self.subTest(kind=kind):
                if i:
                    self.doCleanups()
                    self.setUp()
                self._reply_miss(kind)
                release = mock.Mock(wraps=xproject.release)
                with (self.intercept() as outcomes, mock.patch.object(xproject, 'release', release),
                      mock.patch.object(queries, '_foreign_recipient',
                                        wraps=queries._foreign_recipient) as recipient):
                    self.refused(self.send(to='platform.implementer', parent='#1@receiver'),
                                 'integrity', engine='E-PARENT-UNKNOWN')
                error = outcomes[0].value.error
                self.assertEqual(error.cause, errors.error_for(
                    error.code, variant='foreign', **error.params).cause)
                self.assertEqual(self.durable('SELECT code FROM refusals'), [('E-PARENT-UNKNOWN',)])
                release.assert_not_called()
                # The refusal must follow the required-source proof, not the old
                # blanket refusal before the reply-target check.
                self.assertGreater(recipient.call_count, 0)

    def test_foreign_ref_unknown_never_exists(self):
        rendered = []
        code = 'E-REF-UNRESOLVED'
        spelling = '#1@receiver'
        for i, kind in enumerate(('held', 'wrong-project', 'digest', 'unreleased', 'sqlite')):
            with self.subTest(kind=kind):
                if i:
                    self.doCleanups()
                    self.setUp()
                self._reply_miss(kind)
                patch = (mock.patch.object(xproject, 'release', return_value=False)
                         if kind == 'unreleased' else mock.patch.object(
                             xproject, 'release', side_effect=sqlite3.OperationalError('fixture fault'))
                         if kind == 'sqlite' else nullcontext())
                baseline = self.counts()
                relays = self.durable('SELECT * FROM relays ORDER BY id')
                foreign_edges = self.durable('SELECT * FROM foreign_edges ORDER BY relay_id,kind,ordinal')
                with self.intercept() as outcomes, patch:
                    response = self.send(to='platform.implementer', refs=(spelling,))
                if kind == 'sqlite':
                    self.refused(response, 'admission_not_stored')
                    self.assertEqual(self.durable('SELECT code FROM refusals'), [])
                    continue
                self.refused(response, 'integrity', engine=code)
                self.assertEqual(self.counts(), (*baseline[:-1], baseline[-1] + 1))
                self.assertEqual(self.durable('SELECT * FROM relays ORDER BY id'), relays)
                self.assertEqual(self.durable(
                    'SELECT * FROM foreign_edges ORDER BY relay_id,kind,ordinal'), foreign_edges)
                self.assertEqual(self.durable('SELECT code FROM refusals'), [(code,)])
                self.assertEqual(len(outcomes), 1, "no required source read entered")
                error = outcomes[0].value.error
                spec = errors.ERROR_VARIANTS[(code, 'foreign')]
                self.assertEqual(error.cause_key, spec.cause_key)
                self.assertEqual(error.params['value'], spelling)
                rendered.append((error.cause.encode(), strings.render(spec.explain_key).encode()))
        self.assertEqual(rendered, [(
            b'REF #1@receiver names no relay this seat has received from that project',
            b"a seat can cite another project's relay only after it has received it; "
            b'the engine does not say whether any other relay exists there',
        )] * 4)

    @contextmanager
    def trace_reply_bindings(self):
        steps = []
        read = api_writer.TransferTurn.read_receiver
        open_writes = api_writer.TransferTurn.open_sender_writes

        def receiver(turn, project, kind, fn, *, route='served'):
            steps.append((project, kind, route))
            return read(turn, project, kind, fn, route=route)

        def writes(turn):
            steps.append('open_sender_writes')
            return open_writes(turn)

        with (mock.patch.object(api_writer.TransferTurn, 'read_receiver', receiver),
              mock.patch.object(api_writer.TransferTurn, 'open_sender_writes', writes)):
            yield steps

    def guarded_setup(self):
        """Reuse the signed-in fixture with a real Store guard for stopped reads."""
        from relay_engine.tests.test_store_lifecycle import _incumbent_birth, _incumbent_boot

        self.doCleanups()
        open_catalogue = store_layout.open_catalogue
        make_writer = api_writer.StoreWriter
        store_id = str(uuid4())

        def guarded_catalogue(root, *, kind=None):
            if kind == 'isolated':
                self.guard, proof = store_layout.IncumbentGuard._create_new(root, store_id, P)
                self.addCleanup(self.guard.close)
                idle, _ = self.guard.enroll_new(proof)
                owner = store_layout._IncumbentOwner(
                    str(uuid4()), os.getpid(), _incumbent_birth(os.getpid()),
                    _incumbent_boot(), 'test', 'off')
                self.arm = self.guard.arm(idle, owner)
            conn = open_catalogue(root, kind=kind)
            if kind == 'isolated':
                conn.execute("UPDATE catalogue_identity SET store_id=?", (store_id,)).close()
                conn.commit()
                store_layout.catalogue_path(root).chmod(0o600)
            return conn

        def guarded_writer(root, **kwargs):
            store_layout.ledger_path(root, P).chmod(0o600)
            writer = make_writer(root, **kwargs)
            writer.bind_store_arm(self.guard, self.arm, lambda: False,
                                  self.guard._admit_members(self.arm))
            return writer

        with (mock.patch.object(store_layout, 'open_catalogue', side_effect=guarded_catalogue),
              mock.patch.object(api_writer, 'StoreWriter', side_effect=guarded_writer)):
            self.setUp()

    def _shared_binding(self, field, *, stopped=False):
        if stopped:
            self.guarded_setup()
        _, spelling, _ = self.reply_source()
        self.seed(R, 'other')
        if stopped:
            self.assertEqual(self.writer.request_project_stop(Q, 'fixture'), 'stopped')
        with self.trace_reply_bindings() as steps:
            relay = self.admitted(self.send(to='remote.implementer@other, ' + REMOTE,
                                            **{field: (spelling,) if field == 'refs' else spelling}))
        self.assertEqual(steps, [(Q, 'required', 'stopped' if stopped else 'served'),
                                 (R, 'required', 'served'), 'open_sender_writes'])
        self.assertEqual(self.foreign_edges(relay)[0][0], 'ref' if field == 'refs' else 'parent')
        transfers = self.durable(
            'SELECT receiver_project_id,state FROM xproject_transfers'
            ' WHERE relay_id=? ORDER BY receiver_project_id', (relay,))
        self.assertEqual(transfers, [(Q, 'held'), (R, 'held')])

    def test_shared_project_one_binding(self):
        self._shared_binding('parent')

    def test_shared_project_stopped(self):
        self._shared_binding('parent', stopped=True)

    def test_foreign_ref_shared_binding(self):
        self._shared_binding('refs')

    def test_foreign_ref_check_only_binding(self):
        for stopped in (False, True):
            with self.subTest(stopped=stopped):
                if stopped:
                    self.guarded_setup()
                target, spelling, _ = self.reply_source()
                if stopped:
                    self.assertEqual(self.writer.request_project_stop(Q, 'fixture'), 'stopped')
                with (self.trace_reply_bindings() as steps,
                      mock.patch.object(queries, '_mark_opened', wraps=queries._mark_opened) as opened,
                      mock.patch.object(queries.held_relays, 'mark_opened',
                                        wraps=queries.held_relays.mark_opened) as foreign_opened):
                    reply = self.admitted(self.send(to='platform.implementer', refs=(spelling,)))
                self.assertEqual(steps, [(Q, 'required', 'stopped' if stopped else 'served'),
                                         'open_sender_writes'])
                self.assertEqual(self.durable('SELECT 1 FROM xproject_transfers WHERE relay_id=?',
                                             (reply,)), [])
                self.assertEqual(self.source_rows(
                    'SELECT opened_at FROM xproject_recipients WHERE relay_id=?', (target,)), [(None,)])
                opened.assert_not_called()
                foreign_opened.assert_not_called()

    def test_reply_source_guard_keeps_writer_policy(self):
        target, spelling, _ = self.reply_source()
        release = xproject.release
        observed = []

        def checked(conn, witness):
            self.assertEqual(witness.relay_id, target)
            self.assertTrue(conn.in_transaction)
            self.assertIsNotNone(conn._writer_authorizer)
            self.assertEqual(len(conn._guards), 1)
            observed.append(conn)
            return release(conn, witness)

        real = submit.check_project

        def probe(conn, *args, **kwargs):
            writer = conn._writer_authorizer
            before = list(conn._guards)
            result = real(conn, *args, **kwargs)
            self.assertIs(conn._writer_authorizer, writer)
            self.assertEqual(conn._guards, before)
            return result

        with (mock.patch.object(xproject, 'release', side_effect=checked),
              mock.patch.object(submit, 'check_project', side_effect=probe)):
            self.admitted(self.send(to='platform.implementer', parent=spelling))
        self.assertEqual(len(observed), 1)

    def test_foreign_ref_preserves_reported_slip(self):
        _, spelling, _ = self.reply_source(to='v3.orchestrator-planner@project')
        self.grants = {}
        self.enterContext(approval_seal.install(self.approval_service))
        self.prepare()
        self.grants['a'] = self.grants['a'].replace(
            b'\n\n', f'\nREF: {spelling}\n\n'.encode(), 1)
        with self.intercept() as outcomes:
            result = self.issued(self.issue())
        self.assertEqual(len(outcomes), 1)
        self.assertEqual(result['slip']['kind'], 'live')
        self.assertEqual(self.foreign_edges(result['relay_id'])[0][0], 'ref')

    def test_foreign_ref_uuid_stays_local(self):
        target, spelling, _ = self.reply_source()
        refusal = []
        resolve = submit._resolve

        def observe(*args, **kwargs):
            try:
                return resolve(*args, **kwargs)
            except errors.EngineError as error:
                refusal.append(error)
                raise

        with mock.patch.object(submit, '_resolve', side_effect=observe), self.intercept() as outcomes:
            result = self.send(to='platform.implementer', refs=(target, spelling))
        self.refused(result, 'integrity', engine='E-REF-UNRESOLVED')
        self.assertEqual(len(outcomes), 1)
        self.assertTrue(refusal)
        for error in refusal:
            self.assertEqual(error.params['value'], target)
            self.assertEqual(error.cause, errors.error_for(error.code, **error.params).cause)
        local = self.send(to='platform.implementer', key='local-target')
        self.admitted(local)
        own = f"#{local['result']['handle']}@project"
        self.admitted(self.send(to='platform.implementer', key='local-ref', refs=(own,)))

    def test_foreign_answers_unopened_and_repeated(self):
        target, spelling, _ = self.reply_source()
        by_id = target + '@receiver'
        self.refused(self.send(to='platform.implementer', answers=(spelling,), key='unopened'),
                     'integrity', engine='E-ANSWERS-UNOPENED')
        self.writer.submit_transfer(api_writer.TransferJob(
            Q, lambda turn: api_writer.JobOutcome(True, queries.foreign_read(
                turn, target, queries.ForeignReader(P, 'planner'), next(self.tick),
                release=xproject.release))))
        self.refused(self.send(to='platform.implementer', parent=spelling, answers=(by_id,),
                               key='parent-repeat'), 'integrity', engine='E-ANSWERS-REPEATED')
        self.refused(self.send(to='platform.implementer', answers=(spelling, by_id),
                               key='answer-repeat'), 'integrity', engine='E-ANSWERS-REPEATED')
        for key in ('first-answer', 'second-answer'):
            relay = self.admitted(self.send(to='platform.implementer', answers=(spelling,), key=key))
            self.assertEqual(self.foreign_edges(relay)[0][:4], ('answers', 1, Q, target))

    def test_foreign_ref_no_route(self):
        self.seed(creating=True)
        make_error = errors.error_for
        seen = []

        def observe(code, *args, **kwargs):
            error = make_error(code, *args, **kwargs)
            if code == 'E-REF-UNRESOLVED':
                seen.append((kwargs.get('variant'), error))
            return error

        with mock.patch.object(errors, 'error_for', side_effect=observe), self.intercept() as outcomes:
            result = self.send(to='platform.implementer', refs=('#1@receiver',))
        self.refused(result, 'integrity', engine='E-REF-UNRESOLVED')
        self.assertEqual(outcomes, [])
        self.assertTrue(seen)
        self.assertTrue(all(variant == 'foreign' for variant, _ in seen), seen)

    def test_reply_source_release_fault(self):
        _, spelling, _ = self.reply_source()
        with mock.patch.object(xproject, 'release',
                               side_effect=sqlite3.OperationalError('required source read fault')):
            result = self.send(to='platform.implementer', parent=spelling)
        self.refused(result, 'admission_not_stored')
        self.assertEqual(self.durable('SELECT code FROM refusals'), [])

    def call_notice(self, conn, event, kind='xproject-notice-held', *, restore=None, project=P):
        return submit.file_xproject_notice(conn, project, event, kind, 'Delivery notice',
                                           ['Notice line.'], 25000, restore_authorizer=restore)

    def notice_event(self):
        self.seed()
        relay = self.admitted(self.send())
        event = self.durable('SELECT event_id FROM xproject_events WHERE relay_id=?', (relay,))[0][0]
        return relay, event

    def test_notice_files_once(self):
        relay, event = self.notice_event()
        filed = []

        def run(conn):
            conn.execute('SAVEPOINT fixture_event').close()
            filed.append(self.call_notice(conn, event))
            self.assertIsNone(self.call_notice(conn, event))
            conn.execute('RELEASE fixture_event').close()
            self.assertTrue(conn.in_transaction)

        self.write(run)
        (notice,) = filed
        self.assertEqual(self.durable(
            "SELECT kind,needs,parent_id,sender_special,bundle_id FROM relays WHERE id=?", (notice,)),
            [('SITREP', 'none', relay, 'system',
              self.durable('SELECT bundle_id FROM relays WHERE id=?', (relay,))[0][0])])
        self.assertEqual(self.durable(
            'SELECT kind,spelling,target_relay_id FROM edges WHERE from_relay_id=?', (notice,)),
            [('parent', relay, relay)])
        self.assertEqual(self.durable('SELECT seat_id,role FROM recipients WHERE relay_id=?', (notice,)),
                         [('planner', 'to')])
        self.assertEqual(self.durable('SELECT * FROM xproject_notices'), [(event, notice, 25000)])
        self.assertEqual(self.durable('SELECT body FROM bodies WHERE relay_id=?', (notice,)),
                         [(b'Notice line.\n',)])

    def test_notice_restores_authorizer_and_guards(self):
        relay, event = self.notice_event()

        def authorizer(action, table, _column, _db, _source):
            if action == sqlite3.SQLITE_READ and table == 'bodies':
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        def run(conn):
            self.assertIsInstance(conn, sqlite3.Connection)
            conn.set_authorizer(authorizer)
            try:
                with self.assertRaises(ValueError):
                    self.call_notice(conn, event, 'xproject-notice-denied', restore=authorizer)
                with self.assertRaises(sqlite3.DatabaseError):
                    conn.execute('SELECT body FROM bodies WHERE relay_id=?', (relay,)).close()
                self.assertIsNotNone(self.call_notice(conn, event, restore=authorizer))
                with self.assertRaises(sqlite3.DatabaseError):
                    conn.execute('SELECT body FROM bodies WHERE relay_id=?', (relay,)).close()
            finally:
                conn.set_authorizer(None)

        self.write(run)
        self.assertEqual(len(self.durable('SELECT * FROM xproject_notices')), 1)

    def test_notice_refuses_bad_kind_or_event(self):
        relay, event = self.notice_event()
        with closing(store_layout.open_ledger(self.root, P)) as conn:
            with self.assertRaises(RuntimeError):
                self.call_notice(conn, event)

        def run(conn):
            for event_arg, kind, project in (
                (event, 'other-kind', P),
                (event + 1, 'xproject-notice-held', P),
                (event, 'xproject-notice-denied', P),
                (event, 'xproject-notice-held', Q),
            ):
                with self.subTest(event=event_arg, kind=kind, project=project):
                    with self.assertRaises(ValueError):
                        self.call_notice(conn, event_arg, kind, project=project)
                    self.assertTrue(conn.in_transaction)

        self.write(run)
        self.assertEqual(self.durable('SELECT id FROM relays'), [(relay,)])
        self.assertEqual(self.durable('SELECT * FROM xproject_notices'), [])


    def test_notice_lineage_binds_only_the_event_relay(self):
        relay, event = self.notice_event()
        data = draft(to='platform.implementer', bundle=None)
        ordinary = self.call(data, key='missing-lineage').response
        self.refused(ordinary, 'integrity', engine='E-FIELD-REQUIRED')
        with self.assertRaises(errors.EngineError) as missing:
            header.parse(data)
        self.assertEqual((missing.exception.code, missing.exception.params['field']),
                         ('E-FIELD-REQUIRED', 'PARENT'))

        bundle = self.durable('SELECT bundle_id FROM relays WHERE id=?', (relay,))[0][0]
        with closing(store_layout.open_ledger(self.root, P)) as conn:
            directory = submit.TableDirectory(conn, P)
            sys_sender = submit.SeatRef(submit.SYSTEM, submit.SYSTEM, submit.SYSTEM, 'team', P)
            ctx = submit.SubmitContext(sys_sender, None, lambda: 25000, directory, 'fixture')
            conn.execute('BEGIN IMMEDIATE').close()
            exact = draft(to='platform.planner', parent=relay)
            other = draft(to='platform.planner', parent='00000000-0000-7000-8000-000000000001')
            with_bundle = exact.replace(b'NEEDS: none', b'BUNDLE: notice-bundle\nNEEDS: none')
            for data, system in ((other, True), (with_bundle, True), (exact, False)):
                with self.subTest(data=data, system=system):
                    with self.assertRaises(RuntimeError):
                        submit._admit(conn, ctx, data, 25000, _system=system,
                                      _notice_parent=(relay, bundle))
            with self.assertRaises(errors.EngineError) as nonmember:
                submit._admit(conn, ctx, exact, 25000, _system=True)
            self.assertEqual(nonmember.exception.code, 'E-PARENT-NOT-MEMBER')
            self.assertTrue(conn.in_transaction)
            conn.rollback()

        ordinary = self.call(draft(to='platform.implementer', parent=relay),
                             key='nonmember-parent', role='reviewer').response
        self.refused(ordinary, 'integrity', engine='E-PARENT-NOT-MEMBER')
        self.assertEqual(self.durable('SELECT id FROM relays'), [(relay,)])
        self.assertEqual(self.durable('SELECT * FROM xproject_notices'), [])

        with mock.patch.object(header, 'parse', wraps=header.parse) as parser:
            self.write(lambda conn: self.assertIsNotNone(self.call_notice(conn, event)))
            (candidate,) = parser.call_args.args
        draft_header = candidate.split(b'\n\n', 1)[0].split(b'\n')
        self.assertIn(f'PARENT: {relay}'.encode(), draft_header)
        self.assertFalse(any(line.startswith(b'BUNDLE:') for line in draft_header))

    def test_notice_receipt_failure_rolls_back_only_the_notice(self):
        relay, event = self.notice_event()

        def run(conn):
            conn.execute("CREATE TEMP TRIGGER fixture_receipt_fail BEFORE INSERT ON xproject_notices"
                         " BEGIN SELECT RAISE(ABORT, 'fixture receipt failure'); END").close()
            try:
                with self.assertRaisesRegex(sqlite3.IntegrityError, 'fixture receipt failure'):
                    self.call_notice(conn, event)
                self.assertTrue(conn.in_transaction)
                self.assertEqual(conn.execute('SELECT id FROM relays').fetchall(), [(relay,)])
            finally:
                conn.execute('DROP TRIGGER fixture_receipt_fail').close()

        self.write(run)
        self.assertEqual(self.durable('SELECT * FROM xproject_notices'), [])
        self.assertEqual(self.durable('SELECT id FROM relays'), [(relay,)])

class RecordsTransferCustody(_SubmitServiceFixture, unittest.TestCase):
    """Observe custody through the API, real transfer job, and sender ledger."""

    _assign_reviewer_in_setup = False
    seed = CrossProjectAdmission.seed
    send = CrossProjectAdmission.send
    durable = CrossProjectAdmission.durable
    counts = CrossProjectAdmission.counts
    refused = CrossProjectAdmission.refused
    admitted = CrossProjectAdmission.admitted
    intercept = CrossProjectAdmission.intercept

    def setUp(self):
        from relay_engine import approval_seal

        super().setUp()
        self.without_transfer_recovery()
        self.seed()
        # The shared setup already minted the sender chain.
        self.enterContext(approval_seal.install(self.approval_service))
        self.chain = approval_seal.current_chain(P)

    def record(self, conn, admitted, draft, ctx):
        from relay_engine import approvals

        self.assertIsNotNone(ctx.hook_state, "API transfer did not supply its Records holder")
        approvals.record(conn, P, "slip-revoked", {"slip_id": admitted.relay_id},
                         custody=ctx.hook_state)

    def test_transfer_records_has_one_commit_helper(self):
        import ast
        import inspect

        tree = ast.parse(inspect.getsource(api_writer))
        definitions = [node for node in tree.body
                       if isinstance(node, ast.FunctionDef) and node.name == "_commit_sender"]
        self.assertEqual(len(definitions), 1)

    def test_transfer_records_holder_ends_only_after_token_commit(self):
        from relay_engine import approvals, slips

        def see_before_commit(turn, outcome):
            self.assertTrue(turn.sender.in_transaction)
            ended.assert_not_called()
            self.assertIsNotNone(outcome.records)
            return outcome

        with (self.intercept(see_before_commit),
              mock.patch.object(slips, "on_admitted", side_effect=self.record),
              mock.patch.object(approvals, "end_turn", wraps=approvals.end_turn) as ended,
              mock.patch.object(approvals, "commit", wraps=approvals.commit) as committed):
            relay = self.admitted(self.send())
        holder, outcome = ended.call_args.args
        ended.assert_called_once_with(holder, "committed")
        self.assertEqual(outcome, "committed")
        self.assertEqual(committed.call_args.kwargs["transaction"], holder.token)
        self.assertEqual(self.durable("SELECT id FROM relays"), [(relay,)])
        self.assertEqual(self.durable("SELECT kind FROM authority_events ORDER BY number"),
                         [("chain-start",), ("slip-revoked",)])

    def test_transfer_records_refusal_preserves_landed_response_without_prompt_void(self):
        from relay_engine import approvals, slips

        def fail(conn, admitted, draft, ctx):
            self.assertIsNone(ctx.after_rollback)
            self.record(conn, admitted, draft, ctx)
            raise ValueError("refuse recorded admission")

        def see_before_commit(turn, outcome):
            self.assertTrue(turn.sender.in_transaction)
            ended.assert_not_called()
            self.assertIsInstance(outcome.value, submit.TurnRefusal)
            self.assertIsNone(outcome.records)
            return outcome

        with (self.intercept(see_before_commit),
              mock.patch.object(slips, "on_admitted", side_effect=fail),
              mock.patch.object(slips, "after_rollback", wraps=slips.after_rollback) as recovery,
              mock.patch.object(approvals, "end_turn", wraps=approvals.end_turn) as ended):
            self.refused(self.send(), "authority_unavailable")
        recovery.assert_not_called()
        holder, _ = ended.call_args.args
        ended.assert_called_once_with(holder, "discarded")
        self.assertIsNotNone(holder.token)
        self.assertEqual(self.counts(), (0, 0, 0, 0, 0, 0, 1))
        self.assertEqual(self.durable("SELECT kind FROM authority_events"), [("chain-start",)])

    def test_transfer_records_early_exit_discards_holder(self):
        from relay_engine import approvals, slips

        def fail(_turn, _outcome):
            ended.assert_not_called()
            raise submit.RouteChanged()

        with (self.intercept(fail),
              mock.patch.object(slips, "on_admitted", side_effect=self.record),
              mock.patch.object(approvals, "end_turn", wraps=approvals.end_turn) as ended):
            self.refused(self.send(), "admission_not_stored")
        holder, _ = ended.call_args.args
        ended.assert_called_once_with(holder, "discarded")
        self.assertIsNotNone(holder.token)
        self.assertEqual(self.counts(), (0,) * len(TABLES))
        self.assertEqual(self.durable("SELECT kind FROM authority_events"), [("chain-start",)])

    def test_transfer_records_preflight_refusal_is_definite_and_discards_holder(self):
        from relay_engine import approvals, slips

        def fail(turn, outcome):
            ended.assert_not_called()
            return replace(outcome, records=replace(outcome.records, ordinal=-1))

        with (self.intercept(fail) as outcomes,
              mock.patch.object(slips, "on_admitted", side_effect=self.record),
              mock.patch.object(approvals, "end_turn", wraps=approvals.end_turn) as ended):
            self.refused(self.send(), "admission_not_stored")
        holder, _ = ended.call_args.args
        ended.assert_called_once_with(holder, "discarded")
        self.assertFalse(outcomes[0].commit)
        self.assertFalse(outcomes[0].indeterminate)
        self.assertEqual(outcomes[0].fault, "commit_failed")
        self.assertEqual(self.counts(), (0,) * len(TABLES))
        self.assertEqual(self.durable("SELECT kind FROM authority_events"), [("chain-start",)])
        self.assertEqual(self.durable("SELECT count(*) FROM lifecycle_outbox"), [(0,)])

    def check_unknown(self, fault, stored):
        from relay_engine import approvals, slips

        real_execute = approvals._execute
        real_transfer = self.writer.submit_transfer
        precommit_void_calls = []

        def raise_at_commit(conn, sql, arguments=()):
            if sql != "COMMIT":
                return real_execute(conn, sql, arguments)
            precommit_void_calls[:] = void.call_args_list
            if stored:
                real_execute(conn, sql, arguments)
            raise sqlite3.OperationalError("commit answer lost")

        def transfer(job):
            outcome = real_transfer(job)
            self.assertEqual(outcome.fault, "commit_unknown")
            # The active-stop fence publishes this alternate outcome to the adapter.
            return replace(outcome, fault=fault)

        with (mock.patch.object(self.writer, "submit_transfer", side_effect=transfer),
              mock.patch.object(api_writer, "_sender_in_transaction", side_effect=ValueError("probe lost")),
              mock.patch.object(slips, "on_admitted", side_effect=self.record),
              mock.patch.object(slips, "after_rollback", wraps=slips.after_rollback) as recovery,
              mock.patch.object(approvals, "_execute", side_effect=raise_at_commit),
              mock.patch.object(approvals, "void_own_open", wraps=approvals.void_own_open) as void,
              mock.patch.object(approvals, "resolve_commit_raised",
                                wraps=approvals.resolve_commit_raised) as readback,
              mock.patch.object(approvals, "end_turn", wraps=approvals.end_turn) as ended):
            self.refused(self.send(), "admission_unknown")
        holder, _ = ended.call_args.args
        ended.assert_called_once_with(holder, "discarded")
        recovery.assert_not_called()
        self.assertEqual(void.call_args_list, precommit_void_calls)
        readback.assert_not_called()
        self.assertEqual(self.durable("SELECT count(*) FROM relays"), [(int(stored),)])
        self.assertEqual(self.durable("SELECT count(*) FROM authority_events WHERE kind='slip-revoked'"),
                         [(int(stored),)])
        mark = approvals._marks[holder.token.ordinal]
        self.assertEqual(mark.outcome, "commit-raised")
        with closing(store_layout.open_ledger(self.root, P)) as conn:
            conn.execute("BEGIN").close()
            try:
                approvals.check_current(conn, P)
            finally:
                conn.rollback()
        self.assertEqual(mark.outcome, "committed" if stored else "rolled-back")

    def test_transfer_records_commit_unknown_stored(self):
        self.check_unknown("commit_unknown", stored=True)

    def test_transfer_records_commit_unknown_absent(self):
        self.check_unknown("commit_unknown", stored=False)

    def test_transfer_records_stop_commit_unknown_stored(self):
        self.check_unknown("stop_commit_unknown", stored=True)

    def test_transfer_records_stop_commit_unknown_absent(self):
        self.check_unknown("stop_commit_unknown", stored=False)
