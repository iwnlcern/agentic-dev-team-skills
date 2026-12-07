"""Witnesses for the operator queue's recorded Authority apply turn."""

from dataclasses import replace
from hashlib import sha256
import inspect
import json
from pathlib import Path
import sqlite3
import unittest
from unittest import mock

from relay_engine import approval_seal, approvals, claims, merges, submit, xproject
from relay_engine.jcs import jcs_encode
from relay_engine.tests import test_merges as merge_cases
from relay_engine.tests.test_claims import ClaimStore, IMPL, PLANNER, REVIEWER, SECOND, draft


class ApplyCases:
    def outcomes(self):
        return self.conn.execute(
            'SELECT apply_key,status,receipt_id,stale_pin,arguments_sha256 FROM apply_outcomes'
            ' ORDER BY apply_key'
        ).fetchall()

    def assert_refusal(self, code, call, **overrides):
        before = self.conn.total_changes
        with self.assertRaises(approvals.ApplyRefused) as raised:
            call(**overrides)
        self.assertEqual(raised.exception.code, code)
        self.assertFalse(self.conn.in_transaction)
        self.assertEqual(self.conn.total_changes, before)

    def assert_receipt(self, outcome, kind):
        chain = approval_seal.current_chain(self.project)
        events = approvals.events_after(self.conn, self.project, chain, -1)
        event, = (event for event in events if f'{chain}:{event.number}' == outcome.receipt_id)
        self.assertEqual(event.kind, kind)
        return event


class TestMergeApply(ApplyCases, merge_cases.TestMergeClaims):
    project = merge_cases.PROJECT

    def queued(self, claim, *, without=False, **overrides):
        args = dict(claim_id=claim, repository_id=self.repository, pr=self.pr, head=self.head,
                    target_branch='main', by_principal='operator', now_ms=self.clock,
                    surface='page', apply_key='apply-1')
        if without:
            args.update(shown_state='pending', shown_findings=(), words='Proceed before verification')
        args.update(overrides)
        call = merges.operator_go_ahead_without_review if without else merges.operator_go_ahead
        return call(self.conn, **args)

    def requested(self):
        claim = self.merge_claim(target='main')
        self.assert_operator_pending(self.request_merge(claim))
        return claim

    def test_apply_repeat_returns_first_outcome(self):
        claim = self.requested()
        args = dict(by_principal='operator', surface='page')
        for key, stale in (('stale', 'head_moved'), ('applied', None)):
            with self.subTest(key=key):
                if stale:
                    outcome = self.queued(claim, apply_key=key, head='b' * 40)
                    self.assertEqual(outcome.stale_pin, stale)
                else:
                    outcome = self.queued(claim, apply_key=key)
                    self.assertEqual(outcome.status, 'applied')
                before = self.conn.total_changes
                row, = [r for r in self.outcomes() if r[0] == key]
                with mock.patch.object(approvals, 'record', side_effect=AssertionError('record')):
                    self.assertEqual(approvals._apply(
                        self.conn, 'operator_go_ahead', self.project, key,
                        dict(claim_id=claim, repository_id=self.repository, pr=self.pr,
                             head='b' * 40 if stale else self.head, target_branch='main', apply_key=key),
                        refuse=mock.Mock(side_effect=AssertionError('refuse')),
                        pins=mock.Mock(side_effect=AssertionError('pins')),
                        effect=mock.Mock(side_effect=AssertionError('effect')), **args), outcome)
                self.assertEqual(self.conn.total_changes, before)
                self.assertEqual(row[2], outcome.receipt_id)

    def test_shared_authority_result_types(self):
        self.assertIs(approvals.ApplyOutcome, xproject.ApplyOutcome)
        self.assertIs(approvals.ApplyRefused, xproject.ApplyRefused)

    def test_apply_key_other_arguments_raise(self):
        claim = self.requested()
        self.queued(claim)
        before = self.outcomes()
        with self.assertRaises(ValueError):
            self.queued(claim, surface='terminal')
        self.assertEqual(self.outcomes(), before)

    def test_apply_refuses_open_transaction(self):
        claim = self.requested()
        self.conn.execute('BEGIN').close()
        try:
            with self.assertRaises(ValueError):
                self.queued(claim)
            self.assertTrue(self.conn.in_transaction)
        finally:
            self.conn.rollback()
        self.assertEqual(self.outcomes(), [])

    def test_apply_key_shape(self):
        claim = self.requested()
        for key in ('', 'bad\x00key', 'é' * 129):
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.queued(claim, apply_key=key)
        self.assertEqual(self.outcomes(), [])
        self.assertEqual(self.queued(claim, apply_key='é' * 128).status, 'applied')

    def test_refusals_write_nothing(self):
        claim = self.merge_claim(target='main')
        call = lambda **kwargs: self.queued(claim, **kwargs)
        self.assert_refusal('not-operator', call, by_principal=merge_cases.ORCH.seat_id)
        self.assert_refusal('surface-not-allowed', call, surface='frank_panel')
        self.assert_refusal('subject-unknown', call)
        self.assertEqual(self.outcomes(), [])
        self.assert_operator_pending(self.request_merge(claim))
        self.assertEqual(call().status, 'applied')

    def test_go_ahead_stale_pins(self):
        claim = self.requested()
        for key, changes, pin in (
            ('repository', {'repository_id': 'moved'}, 'claim_closed'),
            ('pr', {'pr': self.pr + 1}, 'claim_closed'),
            ('head', {'head': 'b' * 40}, 'head_moved'),
            ('target', {'target_branch': 'other'}, 'target_changed'),
        ):
            with self.subTest(key=key):
                outcome = self.queued(claim, apply_key=key, **changes)
                self.assertEqual((outcome.status, outcome.stale_pin), ('stale', pin))
                self.assertEqual(self.assert_receipt(outcome, 'apply-stale').payload['stale_pin'], pin)
        self.assertEqual(self.queued(claim).status, 'applied')
        self.assertEqual(self.queued(claim, apply_key='new').stale_pin, 'already_given')

    def test_stale_stored_and_replayed(self):
        claim = self.requested()
        first = self.queued(claim, head='b' * 40)
        self.assertEqual(self.queued(claim, apply_key='real').status, 'applied')
        self.assertEqual(self.queued(claim, head='b' * 40, now_ms=self.clock + 1), first)
        self.assertEqual(first.stale_pin, 'head_moved')

    def test_receipt_names_event(self):
        claim = self.requested()
        result = self.queued(claim)
        event = self.assert_receipt(result, 'merge-go-ahead')
        args = dict(claim_id=claim, repository_id=self.repository, pr=self.pr, head=self.head,
                    target_branch='main', by_principal='operator', surface='page', apply_key='apply-1')
        self.assertEqual(event.payload['apply_key'], 'apply-1')
        self.assertEqual(event.payload['arguments_sha256'], sha256(jcs_encode(args)).hexdigest())

    def test_operator_events_carry_surface(self):
        claim = self.requested()
        result = self.queued(claim, surface='terminal')
        payload = self.assert_receipt(result, 'merge-go-ahead').payload
        self.assertEqual((payload['by_principal'], payload['surface']), ('operator', 'terminal'))
        self.assertFalse({'carried_by', 'job_id'} & payload.keys())

    def test_without_review_state_pinned(self):
        self.assign_merge_reviewer()
        claim = self.requested()
        self.verify_merge_claim(claim, verdict='must-revise')
        self.assertEqual(self.queued(claim, without=True).stale_pin, 'verification_changed')
        self.assertEqual(self.queued(claim, without=True, shown_state='objected',
                                     apply_key='moved').status, 'applied')

    def test_without_review_approved_claim_unverified_report(self):
        self.assign_merge_reviewer()
        claim = self.requested()
        self.verify_merge_claim(claim)
        self.assertEqual(self.queued(claim, without=True, shown_state='approved').status, 'applied')
        self.assertEqual(self.merge_effect_answer(target='main').outcome, 'allow')

    def test_without_review_longer_list_is_stale(self):
        self.assign_merge_reviewer()
        claim = self.requested()
        self.verify_merge_claim(claim, 'must-revise', refs=('file:' + str(self.plan),),
                                findings=('blocking 1 not shown before waiver',))
        finding, = merge_cases.queries.blocking_findings(self.conn, self.bundle_id)
        answer = self.queued(claim, without=True, shown_state='objected')
        self.assertEqual(answer.stale_pin, 'findings_changed')
        self.assertEqual(self.queued(claim, without=True, shown_state='objected',
                                     shown_findings=(finding.id,), apply_key='shown').status, 'applied')

    def test_folder_fault_is_transient(self):
        from relay_engine.seal_types import SealUnusable
        claim = self.requested()
        fault = SealUnusable('folder_unwritable', approval_seal.current_chain(self.project))
        with mock.patch.object(approval_seal, 'reserve', side_effect=fault):
            with self.assertRaises(SealUnusable):
                self.queued(claim)
        self.assertEqual(self.outcomes(), [])
        self.assertFalse(self.conn.in_transaction)
        self.assertEqual(self.queued(claim).status, 'applied')

    def test_surface_table(self):
        for offset, surface in enumerate(('page', 'frank_panel', 'terminal')):
            pr = self.pr + offset
            claim = self.merge_claim(pr=pr, target='main')
            self.assert_operator_pending(self.request_merge(claim))
            apply = lambda **kw: self.queued(claim, pr=pr, apply_key=f'surface-{pr}', **kw)
            if surface == 'frank_panel':
                for without in (False, True):
                    self.assert_refusal('surface-not-allowed', apply, surface=surface, without=without)
            else:
                self.assertEqual(apply(surface=surface, without=offset == 2).status, 'applied')

    def test_merge_waiver_written_once(self):
        claim = self.requested()
        result = self.queued(claim, without=True)
        self.assertEqual(self.queued(claim, without=True), result)
        self.assertEqual(self.queued(claim, without=True, apply_key='new').stale_pin, 'already_given')
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM waivers WHERE claim_relay_id=? AND kind='merge'", (claim,)
        ).fetchone(), (1,))

    def test_without_review_only_from_operator_surface(self):
        claim = self.requested()
        call = lambda **kwargs: self.queued(claim, without=True, **kwargs)
        self.assert_refusal('surface-not-allowed', call, surface='frank_panel')
        self.assert_refusal('not-operator', call, by_principal=merge_cases.ORCH.seat_id)
        self.assertEqual(call(surface='terminal').status, 'applied')

    def test_operator_go_ahead_after_release(self):
        self.assign_merge_reviewer()
        predecessor = self.requested()
        first = self.queued(predecessor, without=True)
        old_sid = self.merge_effect_answer(target='main').slip_id
        self.restore()
        self.release_restore()
        self.assertEqual(self.merge_effect_answer(target='main').code, 'authority.slip-invalid')
        self.assert_refusal('subject-unknown',
                            lambda **kw: self.queued(predecessor, **kw), apply_key='fresh')
        self.assertEqual(self.queued(predecessor, without=True), first)
        successor = self.requested()
        self.assertNotEqual(predecessor, successor)
        self.verify_merge_claim(successor)
        self.verify_merge_claim(self.merge_report())
        self.assertEqual(self.queued(successor, apply_key='successor').status, 'applied')
        new = self.merge_effect_answer(target='main')
        self.assertEqual(new.outcome, 'allow')
        self.assert_refusal('subject-unknown',
                            lambda **kw: self.queued(predecessor, **kw), apply_key='fresh')
        self.assertEqual(self.queued(predecessor, without=True), first)
        before = self.conn.total_changes
        repeat = self.request_merge(predecessor)
        self.assertEqual((repeat.code, repeat.slip_id), ('authority.slip-invalid', old_sid))
        self.assertNotEqual(repeat.slip_id, new.slip_id)
        self.assertEqual(self.conn.total_changes, before)

    def test_plain_go_ahead_on_cut_claim_without_intent(self):
        claim = self.requested()
        self.restore()
        self.release_restore()
        self.assertEqual([item.claim_id for item in self.pending()], [claim])
        applied = self.queued(claim)
        self.assertEqual(applied.status, 'applied')
        self.assertEqual(self.merge_effect_answer(target='main').code, 'authority.verification-pending')

    def test_one_transaction_per_call(self):
        claim = self.requested()
        traces = []
        execute = approvals._execute

        def traced(conn, sql, arguments=()):
            traces.append(sql)
            return execute(conn, sql, arguments)

        with mock.patch.object(approvals, '_execute', side_effect=traced):
            self.queued(claim)
        self.assertEqual([sql for sql in traces if sql in ('BEGIN IMMEDIATE', 'COMMIT')],
                         ['BEGIN IMMEDIATE', 'COMMIT'])

    def test_raised_commit_both_branches(self):
        path = Path(self.conn.execute('PRAGMA database_list').fetchone()[2])
        merge_cases.attach_renderer(self, self.project, path)
        for pr, committed in ((self.pr, False), (self.pr + 1, True)):
            with self.subTest(committed=committed):
                claim = self.merge_claim(pr=pr, target='main')
                self.assert_operator_pending(self.request_merge(claim))
                real = approvals._execute
                injected = False

                def commit_fault(conn, sql, arguments=()):
                    nonlocal injected
                    if sql == 'COMMIT' and not injected:
                        injected = True
                        if committed:
                            real(conn, sql, arguments)
                        raise sqlite3.OperationalError('apply COMMIT acknowledgement missing')
                    return real(conn, sql, arguments)

                key = f'commit-fault-{pr}'
                with mock.patch.object(approvals, '_execute', side_effect=commit_fault):
                    with self.assertRaises((approvals.OutcomeUnknown, sqlite3.OperationalError)) as raised:
                        self.queued(claim, pr=pr, apply_key=key)
                self.assertEqual(isinstance(raised.exception, approvals.OutcomeUnknown), committed,
                                 repr(raised.exception.__cause__))
                self.assertEqual(any(row[0] == key for row in self.outcomes()), committed)
                self.assertFalse(self.conn.in_transaction)
                answer = self.queued(claim, pr=pr, apply_key=key)
                self.assertEqual(answer.status, 'applied')
                self.assert_receipt(answer, 'merge-go-ahead')


class TestWaiverApply(ApplyCases, ClaimStore):
    project = merge_cases.PROJECT

    def apply_waiver(self, claim, **kwargs):
        args = dict(kind='plan', words='Waive this one verification', by_principal='operator',
                    now_ms=self.clock, surface='page', apply_key='waive-1',
                    expected_request_relay_id=self.request(claim)[0])
        args.update(kwargs)
        return claims.apply_waiver(self.conn, claim.relay_id, **args)

    def test_queue_waiver_refuses_merge_kinds(self):
        _, claim = self.claim()
        for kind in ('merge', 'implementation'):
            with self.subTest(kind=kind):
                self.assert_refusal('subject-unknown',
                                    lambda **kw: self.apply_waiver(claim, **kw), kind=kind)
        self.assertEqual(self.outcomes(), [])

    def test_apply_waiver_request_pin(self):
        _, claim = self.claim()
        stale = self.apply_waiver(claim, expected_request_relay_id=None)
        self.assertEqual((stale.status, stale.stale_pin, self.state(claim)),
                         ('stale', 'request_changed', 'pending'))
        self.assertEqual(self.apply_waiver(claim, apply_key='current-request').status, 'applied')

    def test_apply_waiver_frank_panel(self):
        _, claim = self.claim()
        applied = self.apply_waiver(claim, surface='frank_panel')
        self.assertEqual(self.assert_receipt(applied, 'waiver').payload['surface'], 'frank_panel')

    def test_apply_waiver_from_terminal(self):
        _, claim = self.claim()
        result = self.apply_waiver(claim, surface='terminal')
        self.assertEqual((result.status, self.state(claim)), ('applied', 'waived'))
        event = self.assert_receipt(result, 'waiver')
        self.assertEqual((event.payload['surface'], event.payload['by_principal']),
                         ('terminal', 'operator'))

    def test_instructed_act_never_applies(self):
        _, claim = self.claim()
        for call in (claims.apply_waiver, claims.waive, merges.operator_go_ahead,
                     merges.operator_go_ahead_without_review):
            self.assertNotIn('instruction', inspect.signature(call).parameters)
        before = self.conn.total_changes
        with self.assertRaises(ValueError):
            claims.waive(self.conn, claim.relay_id, 'plan', merge_cases.ORCH.seat_id,
                         'An instruction cannot waive this', self.clock)
        self.assertEqual(self.conn.total_changes, before)
        self.assertEqual(self.state(claim), 'pending')
        self.assertEqual(self.apply_waiver(claim).status, 'applied')

    def replace_request_fixture(self, claim, reviewer):
        # The ledger permits a new current request on a single-lock claim.
        # File a real request but model the replacement by changing only its row.
        _, bundle = claims.relay_bundle(self.conn, claim.relay_id)
        ctx = replace(self.ctx(), after_admit=None, after_admit_writes=frozenset(), after_rollback=None)
        with self.conn:
            self.conn.execute('BEGIN IMMEDIATE').close()
            request = submit.file_system_review_request(
                self.conn, ctx, bundle=bundle, to=reviewer.address,
                subject='Verify the claim again', body_lines=(claim.relay_id,), restore_authorizer=None)
            rows = self.conn.execute(
                'UPDATE verification_requests SET request_relay_id=?,reviewer_seat_id=?,created_at=?'
                ' WHERE claim_relay_id=?', (request.relay_id, reviewer.seat_id, self.clock, claim.relay_id)
            )
            try:
                self.assertEqual(rows.rowcount, 1)
            finally:
                rows.close()
        return request.relay_id

    def test_apply_waiver_no_reviewer_claim(self):
        self.conn.execute("UPDATE seats SET state='stood-down' WHERE id=?", (REVIEWER.seat_id,)).close()
        self.conn.commit()
        _, claim = self.claim()
        self.assertIsNone(self.request(claim)[0])
        self.assertEqual(self.apply_waiver(claim).status, 'applied')
        self.assertEqual(self.state(claim), 'waived')

        self.clock += 1
        _, changed = self.claim(bundle='new-request')
        self.assertEqual(self.request(changed), (None, None))
        claims.assign_reviewer(self.conn, PLANNER.team_instance_id, SECOND.seat_id,
                               'operator', self.clock, surface='page')
        self.clock += 1
        request = self.replace_request_fixture(changed, SECOND)
        self.assertEqual(self.request(changed), (request, SECOND.seat_id))
        stale = self.apply_waiver(changed, expected_request_relay_id=None, apply_key='shown-no-reviewer')
        self.assertEqual((stale.status, stale.stale_pin, self.state(changed)),
                         ('stale', 'request_changed', 'pending'))
        self.assertEqual(self.apply_waiver(changed, apply_key='shown-request').status, 'applied')


class RaiserFixture:
    def setUp(self):
        super().setUp()
        from pathlib import Path
        import tempfile
        from relay_engine import store_layout
        from relay_engine.operator_queue import component, saga
        from relay_engine.tests.test_queue_records import FileJobPort

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name) / 'store'
        self.catalogue = store_layout.open_catalogue(root)
        self.addCleanup(self.catalogue.close)
        self.catalogue.execute('INSERT INTO project_routes(project_id,name,state,created_at) VALUES(?,?,?,?)',
                               (self.project, 'Apply fixture', 'active', 0)).close()
        self.catalogue.commit()
        runtime = saga.QueueRuntime()
        runtime.ready = True
        self.queue = component.QueueService(FileJobPort(root), runtime, lambda: self.poll_at)

    def poll(self, at):
        from relay_engine import raisers
        self.poll_at = at
        with raisers.bind_queue(self.queue):
            raisers.poll(self.conn, self.project, at)

    def open_items(self):
        from relay_engine.api_principals import ServicePrincipal
        return self.queue.open_condition_items(ServicePrincipal('authority_service'), self.project)

    def queue_snapshot(self):
        return tuple(self.catalogue.execute(f'SELECT * FROM {table} ORDER BY rowid').fetchall()
                     for table in ('queue_items', 'queue_conditions', 'queue_events', 'queue_receipts'))


class TestMergeRaisers(RaiserFixture, TestMergeApply):
    def test_raise_go_ahead_keys_and_clears(self):
        claim = self.requested()
        self.poll(self.clock)
        item, = self.open_items()
        self.assertEqual((item.kind, item.condition_key),
                         ('merge_go_ahead', dict(claim_id=claim, head=self.head)))
        self.queued(claim)
        self.poll(self.clock + 1)
        self.assertEqual(self.open_items(), [])

    def test_unchanged_poll_writes_nothing(self):
        self.requested()
        self.poll(self.clock)
        before = self.queue_snapshot()
        self.assertEqual(len(self.open_items()), 1)
        self.poll(self.clock + 1)
        self.assertEqual(self.queue_snapshot(), before)

    def test_raise_after_superseded_item_is_fresh(self):
        from relay_engine.api_principals import OperatorPrincipal
        from relay_engine.operator_queue import saga
        self.assign_merge_reviewer()
        claim = self.requested()
        self.poll(self.clock)
        original, = self.open_items()
        recorded = self.queue.run('queue.answer', {
            'item_id': original.item_id, 'expected_revision': 1,
            'answer': {'choice': 'go_ahead_without_review', 'shown_state': 'pending',
                       'shown_findings': []},
            'operation_key': 'supersede-fixture',
        }, OperatorPrincipal('page'))
        self.assertEqual(recorded['state'], 'applying')
        self.verify_merge_claim(claim, verdict='must-revise')
        job = saga.load_apply_job(self.catalogue, original.item_id)
        outcome = saga.apply_authority(self.conn, job, self.clock + 1)
        self.assertEqual((outcome.status, outcome.stale_pin), ('stale', 'verification_changed'))
        with self.catalogue:
            saga.confirm(self.catalogue, original.item_id, outcome, self.clock + 1)
        self.assertEqual(self.open_items(), [])
        self.poll(self.clock + 2)
        current, = self.open_items()
        self.assertNotEqual(current.item_id, original.item_id)
        pins, = self.catalogue.execute('SELECT pins FROM queue_items WHERE item_id=?',
                                      (current.item_id,)).fetchone()
        self.assertEqual(json.loads(pins), dict(claim_id=claim, repository_id=self.repository,
                                               pr=self.pr, head=self.head, target_branch='main'))

    def test_unavailable_condition_read_raises_nothing(self):
        from relay_engine.operator_queue.records import QueueRefusal
        self.requested()
        before = self.queue_snapshot()
        for fault in (None, QueueRefusal('E_API_UNAVAILABLE', 'runtime_not_ready')):
            with self.subTest(fault=fault):
                with mock.patch.object(self.queue, 'open_condition_items', return_value=fault):
                    with self.assertRaises(RuntimeError):
                        self.poll(self.clock)
                self.assertEqual(self.queue_snapshot(), before)


class TestVerificationRaisers(RaiserFixture, TestWaiverApply):
    def assert_held(self, claim, request, *, kind='design', actor=REVIEWER.address):
        item, = self.open_items()
        self.assertEqual((item.kind, item.condition_key),
                         ('verification_held', dict(claim_relay_id=claim.relay_id,
                           request_relay_id=request if request is not None else 'no-reviewer')))
        row = self.catalogue.execute('SELECT pins,actor_address FROM queue_items WHERE item_id=?',
                                     (item.item_id,)).fetchone()
        self.assertEqual((json.loads(row[0]), row[1]), (dict(claim_relay_id=claim.relay_id,
                          claim_kind=kind, expected_request_relay_id=request), actor))
        return item

    def test_raise_verification_keys_and_clears(self):
        _, verified = self.claim('design', bundle='verified')
        request, _ = self.request(verified)
        self.poll(self.clock + 899_999)
        self.assertEqual(self.open_items(), [])
        self.poll(self.clock + 900_000)
        self.assert_held(verified, request)
        before = self.queue_snapshot()
        self.poll(self.clock + 900_001)
        self.assertEqual(self.queue_snapshot(), before)
        self.clock += 900_002
        self.verify(verified)
        self.poll(self.clock)
        self.assertEqual(self.open_items(), [])

        self.clock += 1
        _, renewed = self.claim('design', bundle='renewed')
        request, _ = self.request(renewed)
        self.poll(self.clock + 900_000)
        original = self.assert_held(renewed, request)
        self.clock += 900_001
        replacement = self.replace_request_fixture(renewed, REVIEWER)
        self.assertNotEqual(replacement, request)
        self.poll(self.clock + 899_999)
        self.assertEqual(self.open_items(), [])
        self.assertIsNotNone(self.catalogue.execute(
            'SELECT closed_at_ms FROM queue_conditions WHERE item_id=?',
            (original.item_id,)).fetchone()[0])
        self.poll(self.clock + 900_000)
        latest = self.assert_held(renewed, replacement)
        self.assertNotEqual(latest.item_id, original.item_id)

        self.clock += 900_001
        self.assertEqual(self.apply_waiver(renewed, kind='design').status, 'applied')
        self.poll(self.clock)
        self.assertEqual(self.open_items(), [])

        grant = self.submit(draft(kind='IMPL', needs='act', to=IMPL.address).replace(
            b'\n\n', b'\nREPO: bivpak\n\n', 1), PLANNER)
        report = self.submit(draft(kind='IMPL', needs='review', parent=grant.relay_id), IMPL)
        self.assertIsNotNone(self.request(report)[0])
        self.assertEqual(self.state(report), 'pending')
        before = self.queue_snapshot()
        self.poll(self.clock + 900_000)
        self.assertEqual(self.open_items(), [])
        self.assertEqual(self.queue_snapshot(), before)

        # The landing claim creates its own verification request. Do not request a go-ahead.
        landing = TestMergeRaisers()
        self.addCleanup(landing.doCleanups)
        landing.setUp()
        merge = landing.merge_claim(target='main')
        with submit.read_guard(landing.conn):
            self.assertEqual(claims.verification_state(landing.conn, merge), 'pending')
        self.assertEqual(landing.conn.execute(
            'SELECT kind,request_relay_id FROM verification_requests WHERE claim_relay_id=?',
            (merge,)).fetchone(), ('merge', merge))
        before = landing.queue_snapshot()
        landing.poll(landing.clock + 900_000)
        self.assertEqual(landing.open_items(), [])
        self.assertEqual(landing.queue_snapshot(), before)

    def test_raise_verification_no_reviewer(self):
        self.conn.execute("UPDATE seats SET state='stood-down' WHERE id=?", (REVIEWER.seat_id,)).close()
        self.conn.commit()
        _, claim = self.claim()
        self.poll(self.clock + 899_999)
        self.assertEqual(self.open_items(), [])
        self.poll(self.clock + 900_000)
        item = self.assert_held(claim, None, kind='plan', actor=None)
        before = self.queue_snapshot()
        self.clock += 900_001
        claims.assign_reviewer(self.conn, PLANNER.team_instance_id, SECOND.seat_id,
                               'operator', self.clock, surface='page')
        self.poll(self.clock)
        self.assertEqual(self.queue_snapshot(), before)
        self.assertEqual(self.assert_held(claim, None, kind='plan', actor=None), item)

        self.assertEqual(self.apply_waiver(claim).status, 'applied')
        self.poll(self.clock + 1)
        self.assertEqual(self.open_items(), [])

        self.clock += 2
        _, requested = self.claim(parent=claim.relay_id)
        self.assertNotEqual(requested.relay_id, claim.relay_id)
        request, reviewer = self.request(requested)
        self.assertEqual(reviewer, SECOND.seat_id)
        self.poll(self.clock + 899_999)
        self.assertEqual(self.open_items(), [])
        self.poll(self.clock + 900_000)
        self.assert_held(requested, request, kind='plan', actor=SECOND.address)


def load_tests(loader, tests, pattern):
    from relay_engine.operator_queue.kinds import ENABLED_TAGS
    # Authority's apply tests run on Task 9. The raiser integration needs the
    # actual PR2 enablement, never an injected enablement set.
    classes = [TestMergeApply, TestWaiverApply]
    if 'pr2' in ENABLED_TAGS:
        classes.extend((TestMergeRaisers, TestVerificationRaisers))
    return unittest.TestSuite(
        cls(name)
        for cls in classes
        for name in vars(cls)
        if name.startswith(loader.testMethodPrefix)
    )
