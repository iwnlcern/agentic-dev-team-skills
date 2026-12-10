"""Witnesses for the operator queue's recorded Authority apply turn."""

import ast
from contextlib import contextmanager
from dataclasses import replace
from hashlib import sha256
import inspect
import json
from pathlib import Path
import sqlite3
import unittest
from unittest import mock

from relay_engine import approval_seal, approvals, claims, merges, submit, xproject
from relay_engine.api_principals import ServicePrincipal
from relay_engine.jcs import jcs_encode
from relay_engine.tests import test_merges as merge_cases
from relay_engine.tests.test_claims import ClaimStore, IMPL, PLANNER, REVIEWER, SECOND, draft


class TestApplyCensus(unittest.TestCase):
    def test_apply_calls_reached_only_from_queue(self):
        from relay_engine.api_platform import build_platform

        names = {'operator_go_ahead', 'operator_go_ahead_without_review', 'apply_waiver'}
        tree = Path(merges.__file__).parent
        queue = 'operator_queue/saga.py'
        references = set()
        for path in sorted(tree.rglob('*.py')):
            relative = path.relative_to(tree)
            if relative.parts[0] in {'tests', 'generated'}:
                continue
            parsed = ast.parse(path.read_text(encoding='utf-8'))
            allowed_nodes = set()
            if relative.as_posix() == queue:
                apply_step, = [node for node in parsed.body if isinstance(node, ast.FunctionDef)
                               and node.name == 'apply_authority']
                allowed_nodes.update(ast.walk(apply_step))
            for node in ast.walk(parsed):
                if isinstance(node, ast.Attribute):
                    name = node.attr
                elif isinstance(node, ast.Name):
                    name = node.id
                elif isinstance(node, ast.alias):
                    name = node.name.rsplit('.', 1)[-1]
                elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                      and node.func.id == 'getattr' and len(node.args) >= 2
                      and isinstance(node.args[1], ast.Constant)):
                    name = node.args[1].value
                else:
                    continue
                if isinstance(name, str) and name in names:
                    self.assertIn(node, allowed_nodes, (relative.as_posix(), node.lineno, name))
                    references.add(name)
        self.assertTrue({'operator_go_ahead', 'apply_waiver'} <= references)

        registry = build_platform().registry
        for operation, handler in registry.handlers.items():
            with self.subTest(operation=operation):
                self.assertNotIn(operation.replace('-', '_').rsplit('.', 1)[-1], names)
                self.assertNotIn(getattr(handler, '__name__', None), names)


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

    def test_owning_apply_proof_does_not_survive_a_second_raise(self):
        claim = self.requested()
        fault = approvals.RecordsFault('authority.store-reverted')
        proof = getattr(approvals, 'known_unwritten', lambda _: False)
        with mock.patch.object(approvals, '_check_current', side_effect=fault):
            with self.assertRaises(approvals.RecordsFault) as raised:
                self.queued(claim)
        self.assertIs(raised.exception, fault)
        first = proof(fault)
        self.assertFalse(self.conn.in_transaction)

        execute = approvals._execute
        failure = sqlite3.OperationalError('fixture rollback failed')

        def fail_rollback(conn, sql, args=()):
            if sql == 'ROLLBACK':
                self.assertIs(conn, self.conn)
                self.assertTrue(conn.in_transaction)
                raise failure
            return execute(conn, sql, args)

        try:
            with (mock.patch.object(approvals, '_check_current', side_effect=fault),
                  mock.patch.object(approvals, '_execute', side_effect=fail_rollback)):
                with self.assertRaises(sqlite3.DatabaseError) as raised:
                    self.queued(claim)
            self.assertIs(raised.exception, failure)
            self.assertFalse(proof(fault))
        finally:
            if self.conn.in_transaction:
                self.conn.execute('ROLLBACK').close()
        self.assertTrue(first)

    def test_shared_authority_result_types(self):
        self.assertIs(approvals.ApplyOutcome, xproject.ApplyOutcome)
        self.assertIs(approvals.ApplyRefused, xproject.ApplyRefused)

    def test_go_ahead_stale_pins(self):
        claim = self.requested()
        effects = ('merge_intents', 'slips', 'waivers')
        def snapshot():
            return tuple(self.conn.execute(f'SELECT * FROM {table}').fetchall() for table in effects)

        def assert_stale(claim, key, pin, before, **changes):
            result = self.queued(claim, apply_key=key, **changes)
            self.assertEqual((result.status, result.stale_pin), ('stale', pin))
            self.assertEqual(self.assert_receipt(result, 'apply-stale').payload['stale_pin'], pin)
            self.assertEqual(snapshot(), before)

        before = snapshot()
        for key, changes, pin in (
            ('repository', {'repository_id': 'moved'}, 'claim_closed'),
            ('pr', {'pr': self.pr + 1}, 'claim_closed'),
            ('head', {'head': 'b' * 40}, 'head_moved'),
            ('target', {'target_branch': 'other'}, 'target_changed'),
        ):
            with self.subTest(key=key):
                assert_stale(claim, key, pin, before, **changes)
        self.assertEqual(self.queued(claim).status, 'applied')
        assert_stale(claim, 'already', 'already_given', snapshot())

        pr = self.pr + 1
        closed = self.merge_claim(target='main', pr=pr)
        self.assert_operator_pending(self.request_merge(closed))
        merges.pr_closed(self.conn, merge_cases.ORCH.seat_id, closed, self.clock)
        self.assertEqual(self.conn.execute('SELECT state,close_reason FROM merge_claims WHERE id=?',
                                          (closed,)).fetchone(), ('closed', 'pr-closed'))
        assert_stale(closed, 'closed', 'claim_closed', snapshot(), pr=pr)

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

        # There is no same-claim reset: the latest verdict persists across requests.
        # Use the pending-claim input control from Authority ruling
        # v3-authority-gau-t9-item4-ruling-2-20261207-1.
        pr = self.pr + 1
        pending = self.merge_claim(pr=pr, target='main')
        self.assert_operator_pending(self.request_merge(pending))
        self.assertEqual(claims.verification_state(self.conn, pending), 'pending')
        tables = ('merge_intents', 'slips', 'waivers')
        before = [self.conn.execute(f'SELECT * FROM {table}').fetchall() for table in tables]
        result = self.queued(pending, pr=pr, without=True, shown_state='objected',
                             apply_key='objected-input-on-pending-claim')
        self.assertEqual((result.status, result.stale_pin), ('stale', 'verification_changed'))
        self.assertEqual(self.assert_receipt(result, 'apply-stale').payload['stale_pin'],
                         'verification_changed')
        self.assertEqual([self.conn.execute(f'SELECT * FROM {table}').fetchall() for table in tables],
                         before)

    def test_without_review_approved_claim_unverified_report(self):
        self.assign_merge_reviewer()
        for offset, state in enumerate(('absent', 'pending', 'refused', 'approved')):
            with self.subTest(report=state):
                pr = self.pr + offset
                self.clock += 1
                if state != 'absent':
                    report = self.merge_report()
                    if state == 'refused':
                        self.verify_merge_claim(report, verdict='must-revise')
                    elif state == 'approved':
                        self.verify_merge_claim(report)
                    with submit.read_guard(self.conn):
                        self.assertEqual(claims.verification_state(self.conn, report),
                                         'objected' if state == 'refused' else state)
                claim = self.merge_claim(pr=pr, target='main')
                self.assert_operator_pending(self.request_merge(claim))
                self.verify_merge_claim(claim)
                result = self.queued(claim, pr=pr, without=True, shown_state='approved',
                                     apply_key=f'report-{state}')
                if state == 'approved':
                    self.assertEqual((result.status, result.stale_pin), ('stale', 'verification_changed'))
                    result = self.queued(claim, pr=pr, apply_key='approved-plain')
                self.assertEqual(result.status, 'applied')
                effect = merge_cases.slips.Effect('pr-merge', self.repository, pr=pr,
                                                 head=self.head, target='main')
                self.assertEqual(merge_cases.slips.act(self.conn, merge_cases.ORCH.seat_id, effect,
                                                     self.clock, digest=None).outcome, 'allow')

    def test_without_review_longer_list_is_stale(self):
        self.assign_merge_reviewer()
        claim = self.requested()
        review = self.verify_merge_claim(claim, 'must-revise', refs=('file:' + str(self.plan),),
                                         findings=('blocking 1 not shown before waiver', 'blocking 1 still visible on the item'))
        found = merge_cases.queries.blocking_findings(self.conn, self.bundle_id)
        shown = tuple(sorted(f.id for f in found))
        self.assertEqual(len(shown), 2)
        result = self.queued(claim, without=True, shown_state='objected', shown_findings=shown[:1])
        self.assertEqual(result.stale_pin, 'findings_changed')
        withdrawn = next(f for f in found if f.id == shown[-1])
        self.submit(draft(parent=review.relay_id, to=PLANNER.address,
                          resolves=(f'F{withdrawn.handle} withdrawn no longer blocking',)), SECOND)
        current = [f.id for f in merge_cases.queries.blocking_findings(self.conn, self.bundle_id)]
        self.assertEqual(current, list(shown[:1]))
        result = self.queued(claim, without=True, shown_state='objected',
                             shown_findings=shown, apply_key='shown-before-withdrawal')
        self.assertEqual(result.status, 'applied')
        payload = self.assert_receipt(result, 'merge-go-ahead').payload
        self.assertEqual((payload['shown_findings'], payload['unresolved_findings']),
                         (list(shown), current))
        self.assertEqual(set(self.conn.execute(
            'SELECT finding_set,finding_id FROM waiver_findings WHERE claim_relay_id=?', (claim,))),
            {('shown', shown[0]), ('shown', shown[1]), ('unresolved-at-apply', shown[0])})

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


class TestApplyContract(unittest.TestCase):
    calls = ('operator_go_ahead', 'operator_go_ahead_without_review', 'apply_waiver')
    tables = ('merge_intents', 'slips', 'waivers', 'waiver_findings', 'apply_outcomes')

    @contextmanager
    def setup_call(self, name, *, renderer=False):
        fixture = TestWaiverApply() if name == 'apply_waiver' else TestMergeApply()
        try:
            fixture.setUp()
            if renderer:
                path = Path(fixture.conn.execute('PRAGMA database_list').fetchone()[2])
                merge_cases.attach_renderer(fixture, fixture.project, path)
            yield self.call_fixture(name, fixture)
        finally:
            fixture.doCleanups()

    def call_fixture(self, name, fixture):
        if name == 'apply_waiver':
            _, claim = fixture.claim()
            args = dict(claim_relay_id=claim.relay_id, kind='plan', words='Waive this one verification',
                        expected_request_relay_id=fixture.request(claim)[0])
            call = claims.apply_waiver
            kind = 'waiver'
            stale = {'expected_request_relay_id': None}, 'request_changed'
            unknown = {'claim_relay_id': 'missing'}
        else:
            args = dict(claim_id=fixture.requested(), repository_id=fixture.repository, pr=fixture.pr,
                        head=fixture.head, target_branch='main')
            call = merges.operator_go_ahead
            if name == 'operator_go_ahead_without_review':
                call = merges.operator_go_ahead_without_review
                args.update(shown_state='pending', shown_findings=[], words='Proceed before verification')
            kind = 'merge-go-ahead'
            stale = {'head': 'b' * 40}, 'head_moved'
            unknown = {'claim_id': 'missing'}
        args.update(by_principal='operator', surface='page', apply_key='apply-contract')

        def invoke(**overrides):
            values = dict(args, now_ms=fixture.clock)
            values.update(overrides)
            return call(fixture.conn, **values)

        return fixture, invoke, args, kind, stale, unknown

    def snapshot(self, fixture):
        return tuple(fixture.conn.execute(f'SELECT * FROM {table}').fetchall()
                     for table in self.tables)

    def event_bytes(self, fixture):
        return fixture.conn.execute(
            "SELECT * FROM authority_events WHERE kind != 'void' ORDER BY chain_id, number"
        ).fetchall()

    def event_count(self, fixture, kind):
        return fixture.conn.execute('SELECT count(*) FROM authority_events WHERE kind=?',
                                    (kind,)).fetchone()[0]

    def test_apply_repeat_returns_first_outcome(self):
        apply = approvals._apply

        for name in self.calls:
            for status in ('applied', 'stale'):
                with self.subTest(call=name, status=status), self.setup_call(name) as parts:
                    f, invoke, _, kind, (changes, pin), _ = parts
                    overrides = changes if status == 'stale' else {}
                    result = invoke(**overrides)
                    self.assertEqual((result.status, result.stale_pin),
                                     (status, pin if status == 'stale' else None))
                    f.assert_receipt(result, kind if status == 'applied' else 'apply-stale')
                    before = self.snapshot(f), self.event_bytes(f), f.conn.total_changes
                    observed = []

                    def watch(label, callback):
                        def watched():
                            observed.append(label)
                            return callback()
                        return watched

                    def observe_apply(*args, **kwargs):
                        for label in ('refuse', 'pins', 'effect'):
                            kwargs[label] = watch(label, kwargs[label])
                        return apply(*args, **kwargs)

                    with mock.patch.object(approvals, '_apply', side_effect=observe_apply):
                        self.assertEqual(invoke(now_ms=f.clock + 1, **overrides), result)
                    self.assertEqual(observed, [])
                    self.assertEqual((self.snapshot(f), self.event_bytes(f), f.conn.total_changes),
                                     before)

    def test_apply_key_other_arguments_raise(self):
        for name in self.calls:
            with self.subTest(call=name), self.setup_call(name) as parts:
                f, invoke, _, _, _, _ = parts
                first = invoke()
                before = self.snapshot(f), self.event_bytes(f), f.conn.total_changes
                with self.assertRaises(ValueError):
                    invoke(surface='terminal')
                self.assertEqual((self.snapshot(f), self.event_bytes(f), f.conn.total_changes), before)
                self.assertEqual(invoke(), first)

    def test_apply_refuses_open_transaction(self):
        for name in self.calls:
            with self.subTest(call=name), self.setup_call(name) as parts:
                f, invoke, _, _, _, _ = parts
                before = self.snapshot(f), self.event_bytes(f), f.conn.total_changes
                f.conn.execute('BEGIN').close()
                try:
                    with self.assertRaises(ValueError):
                        invoke()
                    self.assertTrue(f.conn.in_transaction)
                    self.assertEqual((self.snapshot(f), self.event_bytes(f), f.conn.total_changes), before)
                finally:
                    f.conn.rollback()

    def test_apply_key_shape(self):
        for name in self.calls:
            with self.subTest(call=name), self.setup_call(name) as parts:
                f, invoke, _, _, _, _ = parts
                before = self.snapshot(f), self.event_bytes(f), f.conn.total_changes
                for key in ('', 'bad\x00key', 'é' * 128 + 'a'):
                    with self.subTest(key=key), self.assertRaises(ValueError):
                        invoke(apply_key=key)
                self.assertEqual((self.snapshot(f), self.event_bytes(f), f.conn.total_changes), before)
                self.assertEqual(invoke(apply_key='é' * 128).status, 'applied')

    def test_refusals_write_nothing(self):
        for name in self.calls:
            with self.subTest(call=name), self.setup_call(name) as parts:
                f, invoke, _, kind, _, unknown = parts
                unrequested = None
                if name != 'apply_waiver':
                    pr = f.pr + 1
                    claim = f.merge_claim(pr=pr, target='main')
                    unrequested = dict(claim_id=claim, pr=pr)
                before = self.snapshot(f), self.event_bytes(f)
                surface = 'unknown-surface' if name == 'apply_waiver' else 'frank_panel'
                f.assert_refusal('not-operator', invoke, by_principal=merge_cases.ORCH.seat_id)
                f.assert_refusal('surface-not-allowed', invoke, surface=surface)
                f.assert_refusal('subject-unknown', invoke, **unknown)
                if unrequested is not None:
                    f.assert_refusal('subject-unknown', invoke, **unrequested)
                self.assertEqual((self.snapshot(f), self.event_bytes(f)), before)
                result = invoke()
                f.assert_receipt(result, kind)
                after = self.snapshot(f), self.event_bytes(f)
                self.assertEqual(invoke(), result)
                self.assertEqual((self.snapshot(f), self.event_bytes(f)), after)

    def test_folder_fault_is_transient(self):
        from relay_engine.seal_types import SealUnusable
        for name in self.calls:
            with self.subTest(call=name), self.setup_call(name) as parts:
                f, invoke, _, kind, _, _ = parts
                before = self.snapshot(f), self.event_bytes(f)
                fault = SealUnusable('folder_unwritable', approval_seal.current_chain(f.project))
                with mock.patch.object(approval_seal, 'reserve', side_effect=fault):
                    with self.assertRaises(SealUnusable):
                        invoke()
                self.assertFalse(f.conn.in_transaction)
                self.assertEqual((self.snapshot(f), self.event_bytes(f)), before)
                f.assert_receipt(invoke(), kind)

    def test_stale_stored_and_replayed(self):
        for name in self.calls:
            with self.subTest(call=name), self.setup_call(name) as parts:
                f, invoke, _, kind, (changes, pin), _ = parts
                before = self.snapshot(f)
                first = invoke(**changes)
                self.assertEqual((first.status, first.stale_pin), ('stale', pin))
                self.assertEqual(self.snapshot(f)[:-1], before[:-1])
                event = f.assert_receipt(first, 'apply-stale')
                self.assertEqual(event.payload['stale_pin'], pin)
                f.assert_receipt(invoke(apply_key='current-pin'), kind)
                after = self.snapshot(f), self.event_bytes(f)
                self.assertEqual(invoke(now_ms=f.clock + 1, **changes), first)
                self.assertEqual((self.snapshot(f), self.event_bytes(f)), after)
                self.assertEqual(self.event_count(f, 'apply-stale'), 1)

    def test_one_transaction_per_call(self):
        for name in self.calls:
            with self.subTest(call=name), self.setup_call(name, renderer=True) as parts:
                f, invoke, _, kind, _, _ = parts
                before = self.snapshot(f), self.event_bytes(f)
                counts = []
                def before_commit(conn):
                    if not counts:
                        counts.append((self.snapshot(f), self.event_bytes(f)))
                        raise RuntimeError('stop before COMMIT')
                    return commit(conn)
                commit = approvals.commit
                with mock.patch.object(approvals, 'commit', side_effect=before_commit):
                    with self.assertRaisesRegex(RuntimeError, 'stop before COMMIT'):
                        invoke()
                self.assertEqual(len(counts), 1)
                staged_effects, staged_events = counts[0]
                self.assertNotEqual(staged_effects[:-1], before[0][:-1])
                self.assertEqual(len(staged_effects[-1]), len(before[0][-1]) + 1)
                self.assertEqual(len(staged_events), len(before[1]) + 1)
                self.assertFalse(f.conn.in_transaction)
                # Prompt cleanup may record a void, but cannot retain the rolled-back effect event.
                self.assertEqual((self.snapshot(f), self.event_bytes(f)), before)
                with mock.patch.object(approvals, '_execute', wraps=approvals._execute) as traced:
                    f.assert_receipt(invoke(), kind)
                self.assertEqual([call.args[1] for call in traced.call_args_list
                                  if call.args[1] in ('BEGIN IMMEDIATE', 'COMMIT')],
                                 ['BEGIN IMMEDIATE', 'COMMIT'])

    def test_raised_commit_both_branches(self):
        for name in self.calls:
            for committed in (False, True):
                with self.subTest(call=name, committed=committed), self.setup_call(name, renderer=True) as parts:
                    f, invoke, args, kind, _, _ = parts
                    before = self.snapshot(f), self.event_bytes(f)
                    real = approvals._execute
                    reserved = []

                    def commit_fault(conn, sql, arguments=()):
                        if sql == 'COMMIT' and not reserved:
                            identity, = conn.execute(
                                'SELECT project_id,chain_id,number FROM authority_events'
                                " WHERE kind=? AND json_extract(payload, '$.apply_key')=?",
                                (kind, args['apply_key'])).fetchall()
                            reserved.append(identity)
                            if committed:
                                real(conn, sql, arguments)
                            raise sqlite3.OperationalError('apply COMMIT acknowledgement missing')
                        return real(conn, sql, arguments)

                    with mock.patch.object(approvals, '_execute', side_effect=commit_fault):
                        with self.assertRaises((approvals.OutcomeUnknown, sqlite3.OperationalError)) as raised:
                            invoke()
                    self.assertEqual(isinstance(raised.exception, approvals.OutcomeUnknown), committed)
                    self.assertFalse(f.conn.in_transaction)
                    self.assertEqual(bool(f.outcomes()), committed)
                    identity, = reserved
                    if not committed:
                        self.assertEqual((self.snapshot(f), self.event_bytes(f)), before)
                        self.assertEqual(f.conn.execute(
                            'SELECT kind FROM authority_events WHERE project_id=? AND chain_id=? AND number=?',
                            identity).fetchall(), [('void',)])
                    result = invoke()
                    self.assertEqual(result.status, 'applied')
                    f.assert_receipt(result, kind)
                    self.assertEqual(self.event_count(f, kind), 1)
                    after = self.snapshot(f), self.event_bytes(f)
                    self.assertEqual(invoke(), result)
                    self.assertEqual((self.snapshot(f), self.event_bytes(f)), after)

    def test_receipt_names_event(self):
        for name in self.calls:
            with self.subTest(call=name), self.setup_call(name) as parts:
                f, invoke, args, kind, _, _ = parts
                result = invoke()
                event = f.assert_receipt(result, kind)
                self.assertEqual(event.payload['apply_key'], args['apply_key'])
                self.assertEqual(event.payload['arguments_sha256'], sha256(jcs_encode(args)).hexdigest())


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
        self.principal = ServicePrincipal('authority_service')

    def poll(self, at):
        from relay_engine import raisers
        self.poll_at = at
        with raisers.bind_queue(self.queue, self.principal):
            raisers.poll(self.conn, self.project, at)

    def open_items(self):
        return self.queue.open_condition_items(self.principal, self.project)

    def queue_snapshot(self):
        return tuple(self.catalogue.execute(f'SELECT * FROM {table} ORDER BY rowid').fetchall()
                     for table in ('queue_items', 'queue_conditions', 'queue_events', 'queue_receipts'))


class TestRaiserBinding(RaiserFixture, TestMergeApply):
    def test_wrong_principal_does_not_bind_or_write(self):
        from relay_engine import raisers
        self.poll_at = self.clock
        before_queue = self.queue_snapshot()
        before_authority = self.conn.total_changes
        other_queue = mock.Mock()
        with raisers.bind_queue(self.queue, self.principal):
            with self.assertRaisesRegex(ValueError, 'authority_service'):
                with raisers.bind_queue(other_queue, ServicePrincipal('supervision')):
                    self.fail('invalid principal reached the bound turn')
            self.assertEqual(self.queue_snapshot(), before_queue)
            self.assertEqual(self.conn.total_changes, before_authority)
            self.assertEqual(other_queue.mock_calls, [])
            with mock.patch.object(self.queue, 'open_condition_items',
                                   wraps=self.queue.open_condition_items) as read:
                raisers.poll(self.conn, self.project, self.clock)
            read.assert_called_once_with(self.principal, self.project)
        self.assertEqual(self.queue_snapshot(), before_queue)
        with self.assertRaises(LookupError):
            raisers.poll(self.conn, self.project, self.clock)

    def test_bound_principal_reaches_read_raise_and_clear(self):
        from relay_engine import raisers
        from relay_engine.operator_queue.records import OpenCondition

        claim = self.requested()
        nested_principal = ServicePrincipal('authority_service')
        row = OpenCondition('merge_go_ahead', None, dict(claim_id=claim, head=self.head), 'item',
                            dict(claim_id=claim, repository_id=self.repository, pr=self.pr,
                                 head=self.head, target_branch='main'), 'pending')
        nested_queue = mock.Mock()
        nested_queue.open_condition_items.return_value = []
        nested_queue.run.return_value = {}
        outer_queue = mock.Mock()
        outer_queue.open_condition_items.return_value = [row]
        with raisers.bind_queue(outer_queue, self.principal):
            with raisers.bind_queue(nested_queue, nested_principal):
                raisers.poll(self.conn, self.project, self.clock)
            self.queued(claim)
            raisers.poll(self.conn, self.project, self.clock)
        nested_queue.open_condition_items.assert_called_once_with(nested_principal, self.project)
        nested_queue.run.assert_called_once()
        self.assertIs(nested_queue.open_condition_items.call_args.args[0], nested_principal)
        self.assertIs(nested_queue.run.call_args.args[2], nested_principal)
        outer_queue.open_condition_items.assert_called_once_with(self.principal, self.project)
        outer_queue.clear_condition.assert_called_once()
        self.assertIs(outer_queue.open_condition_items.call_args.args[0], self.principal)
        self.assertIs(outer_queue.clear_condition.call_args.args[0], self.principal)



    def test_read_wants_touches_no_queue(self):
        from relay_engine import raisers

        go_ahead = self.requested()
        _, verification = self.claim('design', bundle='waiting-design')
        request, reviewer = self.request(verification)
        self.assertEqual(reviewer, REVIEWER.seat_id)
        queue = mock.Mock()
        for method in ('open_condition_items', 'run', 'clear_condition'):
            getattr(queue, method).side_effect = AssertionError(f'unexpected queue call: {method}')
        before = self.conn.total_changes
        at = self.clock + raisers.VERIFICATION_RAISE_AFTER_MS
        with raisers.bind_queue(queue, self.principal):
            wants = raisers.read_wants(self.conn, self.project, at)
        self.assertEqual(self.conn.total_changes, before)
        self.assertEqual(queue.mock_calls, [])
        self.assertEqual(wants.project_id, self.project)
        go_aheads = dict(wants.go_aheads)
        verifications = dict(wants.verifications)
        self.assertEqual(set(go_aheads), {(go_ahead, self.head)})
        self.assertEqual(set(verifications), {(verification.relay_id, request)})
        self.assertEqual(wants.retained, ((verification.relay_id, 'no-reviewer'),))
        self.assertEqual(wants, raisers.read_wants(self.conn, self.project, at))
        with self.assertRaises(TypeError):
            go_aheads[(go_ahead, self.head)][0]['head'] = 'b' * 40

    def _split_queue(self):
        from relay_engine.operator_queue.records import OpenCondition

        stale = OpenCondition('merge_go_ahead', None,
                              dict(claim_id='older-claim', head=self.head), 'old-item',
                              dict(claim_id='older-claim', repository_id=self.repository, pr=self.pr,
                                   head=self.head, target_branch='main'), 'pending')
        queue = mock.Mock()
        queue.open_condition_items.return_value = [stale]
        queue.run.return_value = {}
        return queue, stale

    def test_reconcile_needs_no_connection(self):
        from relay_engine import raisers

        claim = self.requested()
        wants = raisers.read_wants(self.conn, self.project, self.clock)
        self.conn.close()
        queue, stale = self._split_queue()
        with raisers.bind_queue(queue, self.principal):
            raisers.reconcile(wants)
        self.assertEqual([call[0] for call in queue.mock_calls],
                         ['open_condition_items', 'clear_condition', 'run'])
        queue.open_condition_items.assert_called_once_with(self.principal, self.project)
        queue.clear_condition.assert_called_once_with(
            self.principal, stale.item_id, stale.kind, None, self.project, stale.condition_key)
        op, args, principal = queue.run.call_args.args
        self.assertEqual((op, args['project_id'], args['condition_key']),
                         ('queue.raise', self.project, dict(claim_id=claim, head=self.head)))
        self.assertIs(principal, self.principal)
        self.assertIs(queue.clear_condition.call_args.args[0], self.principal)

    def test_reconcile_unbound_raises_first(self):
        from relay_engine import raisers

        self.requested()
        queue, _ = self._split_queue()
        with raisers.bind_queue(queue, self.principal):
            wants = raisers.read_wants(self.conn, self.project, self.clock)
        with self.assertRaises(LookupError):
            raisers.reconcile(wants)
        self.assertEqual(queue.mock_calls, [])

    def test_bind_refuses_lookalike_principal(self):
        from types import SimpleNamespace
        from relay_engine import raisers

        queue, _ = self._split_queue()
        with self.assertRaisesRegex(ValueError, 'authority_service'):
            with raisers.bind_queue(queue, SimpleNamespace(service='authority_service')):
                self.fail('lookalike reached the bound turn')
        with self.assertRaises(LookupError):
            raisers.poll(self.conn, self.project, self.clock)
        self.assertEqual(queue.mock_calls, [])

    def test_poll_unbound_reads_nothing(self):
        from relay_engine import raisers

        class ReadError(Exception):
            pass

        conn = mock.Mock(spec=sqlite3.Connection)
        conn.execute.side_effect = ReadError('ledger read')
        with self.assertRaises(LookupError):
            raisers.poll(conn, self.project, self.clock)
        self.assertEqual(conn.mock_calls, [])
        queue = mock.Mock()
        queue.open_condition_items.return_value = []
        with raisers.bind_queue(queue, self.principal):
            with self.assertRaisesRegex(ReadError, 'ledger read'):
                raisers.poll(conn, self.project, self.clock)
        conn.execute.assert_called_once()

    def test_poll_equals_the_two_steps(self):
        from relay_engine import raisers

        self.requested()
        queue_poll, _ = self._split_queue()
        queue_split, _ = self._split_queue()
        with raisers.bind_queue(queue_poll, self.principal):
            raisers.poll(self.conn, self.project, self.clock)
        wants = raisers.read_wants(self.conn, self.project, self.clock)
        with raisers.bind_queue(queue_split, self.principal):
            raisers.reconcile(wants)

        def trace(queue):
            for name, args, kwargs in queue.mock_calls:
                if name == 'run':
                    op, args_dict, principal = args
                    args = (op, {key: value for key, value in args_dict.items() if key != 'operation_key'},
                            principal)
                yield name, args, kwargs

        self.assertEqual([call[0] for call in queue_poll.mock_calls],
                         ['open_condition_items', 'clear_condition', 'run'])
        self.assertEqual(list(trace(queue_poll)), list(trace(queue_split)))

class TestMergeRaisers(RaiserFixture, TestMergeApply):
    def _merge_item(self, *, branch='main'):
        item, = self.open_items()
        self.assertEqual(item.kind, 'merge_go_ahead')
        self.assertEqual(item.pins['target_branch'], branch)
        return item

    def _merge_answer(self, item, choice='go_ahead_without_review'):
        from relay_engine.api_principals import OperatorPrincipal
        revision, = self.catalogue.execute('SELECT revision FROM queue_items WHERE item_id=?',
                                           (item.item_id,)).fetchone()
        return self.queue.run('queue.answer', {
            'item_id': item.item_id, 'expected_revision': revision,
            'answer': {'choice': choice}, 'operation_key': 'answer-' + item.item_id,
        }, OperatorPrincipal('page'))

    def _apply_merge_answer(self, item):
        from relay_engine.operator_queue import saga
        job = saga.load_apply_job(self.catalogue, item.item_id)
        result = saga.apply_authority(self.conn, job, self.clock)
        with self.catalogue:
            saga.confirm(self.catalogue, item.item_id, result, self.clock)
        return result, job

    def _blocking_review(self, claim, text):
        return self.verify_merge_claim(claim, 'must-revise', refs=('file:' + str(self.plan),),
                                       findings=('blocking 1 ' + text,))

    def _blocking_findings(self):
        return sorted(merge_cases.queries.blocking_findings(self.conn, self.bundle_id),
                      key=lambda finding: finding.id)

    def _replace_stored_pins(self, item, pins):
        with self.catalogue:
            self.catalogue.execute('UPDATE queue_items SET pins=? WHERE item_id=?',
                                   (json.dumps(pins), item.item_id)).close()

    def _receipt_count(self):
        return self.catalogue.execute('SELECT count(*) FROM queue_receipts').fetchone()[0]

    def test_go_ahead_item_pins_state_and_findings(self):
        self.assign_merge_reviewer()
        claim = self.requested()
        other = self.merge_claim(pr=self.pr + 1, target='main')
        self._blocking_review(other, 'open on the bundle')
        finding, = self._blocking_findings()
        self.assertEqual(claims.verification_state(self.conn, claim), 'pending')
        self.poll(self.clock)
        item = self._merge_item()
        self.assertEqual(item.pins, dict(claim_id=claim, repository_id=self.repository,
                         pr=self.pr, head=self.head, target_branch='main',
                         verification_state='pending', blocking_findings=[finding.id], reviewer='assigned'))

    def test_go_ahead_item_pins_reviewer_absent(self):
        claim = self.requested()
        # The earlier claim path requires a reviewer. Model the stored no-reviewer row.
        with self.conn:
            self.conn.execute(
                'UPDATE verification_requests SET request_relay_id=NULL,reviewer_seat_id=NULL'
                ' WHERE claim_relay_id=? AND kind=?', (claim, 'merge')).close()
        route = self.conn.execute('SELECT request_relay_id,reviewer_seat_id FROM verification_requests'
                                  ' WHERE claim_relay_id=?', (claim,)).fetchone()
        self.assertEqual(route, (None, None))
        self.poll(self.clock)
        self.assertEqual(self._merge_item().pins, dict(claim_id=claim, repository_id=self.repository,
                         pr=self.pr, head=self.head, target_branch='main',
                         verification_state='pending', blocking_findings=[], reviewer='absent'))

    def test_go_ahead_item_pins_reviewer_unanswerable(self):
        for arm in ('stood-down', 'team-closed', 'renewed'):
            with self.subTest(arm=arm):
                fixture = TestMergeRaisers()
                self.addCleanup(fixture.doCleanups)
                fixture.setUp()
                fixture.assign_merge_reviewer()
                claim = fixture.requested()

                def recorded_route():
                    return fixture.conn.execute(
                        'SELECT request_relay_id, reviewer_seat_id FROM verification_requests'
                        ' WHERE claim_relay_id=? AND kind=?', (claim, 'merge')).fetchone()

                route = recorded_route()
                self.assertIsNotNone(route[0])
                self.assertEqual(route[1], SECOND.seat_id)
                previous = None
                if arm == 'renewed':
                    fixture.poll(fixture.clock)
                    previous = fixture._merge_item()
                    self.assertEqual(previous.pins['reviewer'], 'assigned')
                with fixture.conn:
                    if arm == 'team-closed':
                        fixture.conn.execute(
                            'UPDATE team_instances SET closed_at=? WHERE id=?',
                            (fixture.clock, SECOND.team_instance_id)).close()
                    else:
                        fixture.conn.execute("UPDATE seats SET state='stood-down' WHERE id=?",
                                             (SECOND.seat_id,)).close()
                fixture.poll(fixture.clock + 1)
                item = fixture._merge_item()
                self.assertEqual(item.pins['reviewer'], 'absent')
                self.assertEqual(item.pins['claim_id'], claim)
                self.assertEqual(recorded_route(), route)
                if previous is not None:
                    self.assertEqual(item.condition_key, previous.condition_key)
                    self.assertNotEqual(item.item_id, previous.item_id)
                    closed_at, = fixture.catalogue.execute(
                        'SELECT closed_at_ms FROM queue_conditions WHERE item_id=?',
                        (previous.item_id,)).fetchone()
                    self.assertIsNotNone(closed_at)

    def test_go_ahead_item_renews_on_change(self):
        from relay_engine.operator_queue import records

        self.assign_merge_reviewer()
        claim = self.requested()
        self.poll(self.clock)
        pending = self._merge_item()

        def renew(previous, shown):
            receipts = self._receipt_count()
            self.poll(self.clock + 1)
            current = self._merge_item()
            self.assertEqual(current.condition_key, previous.condition_key)
            self.assertNotEqual(current.item_id, previous.item_id)
            self.assertEqual(current.pins['verification_state'], 'objected')
            self.assertEqual(current.pins['blocking_findings'], shown)
            self.assertEqual(self._receipt_count(), receipts + 1)
            self.assertIsNotNone(self.catalogue.execute(
                'SELECT closed_at_ms FROM queue_conditions WHERE item_id=?', (previous.item_id,)
            ).fetchone()[0])
            return current

        self._blocking_review(claim, 'opened on the claim')
        first, = self._blocking_findings()
        objected = renew(pending, [first.id])
        before = self.queue_snapshot()
        refused = self._merge_answer(pending)
        self.assertIsInstance(refused, records.QueueRefusal)
        self.assertEqual(refused.cause_kind, 'item_not_pending')
        self.assertEqual(self.queue_snapshot(), before)

        other = self.merge_claim(pr=self.pr + 1, target='main')
        review = self._blocking_review(other, 'opened later on the bundle')
        both = self._blocking_findings()
        self.assertEqual(len(both), 2)
        latest = renew(objected, [finding.id for finding in both])
        second, = (finding for finding in both if finding.id != first.id)
        self.submit(draft(parent=review.relay_id, to=PLANNER.address,
                          resolves=(f'F{second.handle} withdrawn no longer blocking',)), SECOND)
        self.assertEqual([finding.id for finding in self._blocking_findings()], [first.id])
        renew(latest, [first.id])

    def test_go_ahead_unchanged_poll_writes_nothing(self):
        self.assign_merge_reviewer()
        claim = self.requested()
        self._blocking_review(claim, 'already shown')
        self.poll(self.clock)
        before = self.queue_snapshot()
        item = self._merge_item()
        with mock.patch.object(self.queue, 'run', wraps=self.queue.run) as raise_it, \
                mock.patch.object(self.queue, 'clear_condition', wraps=self.queue.clear_condition) as clear_it:
            self.poll(self.clock + 1)
            raise_it.assert_not_called()
            clear_it.assert_not_called()
        self.assertEqual(self.queue_snapshot(), before)
        self.assertEqual(self._merge_item(), item)

    def test_go_ahead_renewal_waits_for_applying_item(self):
        from relay_engine.operator_queue import records

        self.assign_merge_reviewer()
        claim = self.requested()
        self.poll(self.clock)
        item = self._merge_item()
        self.assertEqual(self._merge_answer(item)['state'], 'applying')
        self._blocking_review(claim, 'opened while applying')
        receipts = self._receipt_count()
        with mock.patch.object(self.queue, 'run', wraps=self.queue.run) as raise_it, \
                mock.patch.object(self.queue, 'clear_condition', wraps=self.queue.clear_condition) as clear_it:
            for tick in (1, 2):
                with self.subTest(tick=tick):
                    self.poll(self.clock + tick)
                    still_open = self._merge_item()
                    self.assertEqual((still_open.item_id, still_open.state, still_open.pins),
                                     (item.item_id, 'applying', item.pins))
                    self.assertEqual(self._receipt_count(), receipts)
                    raise_it.assert_not_called()
                    self.assertEqual(clear_it.call_count, tick)
                    self.assertEqual(self.catalogue.execute(
                        'SELECT clear_requested FROM queue_conditions WHERE item_id=?',
                        (item.item_id,)).fetchone(), (1,))
                    if tick == 1:
                        after_first_clear = self.queue_snapshot()
                    else:
                        self.assertEqual(self.queue_snapshot(), after_first_clear)
        self.assertEqual(self.catalogue.execute(
            "SELECT count(*) FROM queue_events WHERE item_id=? AND event_kind='clear_requested'",
            (item.item_id,)).fetchone(), (1,))
        result, _ = self._apply_merge_answer(item)
        self.assertEqual((result.status, result.stale_pin), ('stale', 'verification_changed'))
        self.assertEqual(self.open_items(), [])
        self.poll(self.clock + 3)
        fresh = self._merge_item()
        self.assertNotEqual(fresh.item_id, item.item_id)
        self.assertEqual(fresh.condition_key, item.condition_key)
        self.assertEqual(fresh.pins['verification_state'], 'objected')
        self.assertEqual(fresh.pins['blocking_findings'], [f.id for f in self._blocking_findings()])

    def test_go_ahead_old_item_renews_malformed_refuses(self):
        from relay_engine.operator_queue import records

        self.assign_merge_reviewer()
        claim = self.requested()
        five = dict(claim_id=claim, repository_id=self.repository, pr=self.pr,
                    head=self.head, target_branch='main')
        seven = dict(five, verification_state='pending', blocking_findings=[])
        eight = dict(seven, reviewer='assigned')
        self.poll_at = self.clock
        raised = self.queue.run('queue.raise', {
            'kind': 'merge_go_ahead', 'subkind': None, 'project_id': self.project,
            'condition_key': dict(claim_id=claim, head=self.head), 'pins': eight,
            'operation_key': 'legacy-fixture', 'actor_address': None, 'texts': {'sentence': 'Old item'},
        }, self.principal)
        self.assertEqual(raised['state'], 'pending')
        current = self._merge_item()
        for old in (five, seven):
            with self.subTest(pins=len(old)):
                self._replace_stored_pins(current, old)
                self.assertEqual(self._merge_item().pins, old)
                self.poll(self.clock + 1)
                renewed = self._merge_item()
                self.assertNotEqual(renewed.item_id, current.item_id)
                self.assertEqual(renewed.condition_key, current.condition_key)
                self.assertEqual(renewed.pins, eight)
                current = renewed
        for malformed in ({}, dict(five, blocking_findings=[]),
                          dict(eight, reviewer='unknown'), dict(eight, extra='unsupported')):
            with self.subTest(malformed=malformed):
                self._replace_stored_pins(current, malformed)
                before = self.queue_snapshot()
                with mock.patch.object(self.queue, 'run', wraps=self.queue.run) as raise_it, \
                        mock.patch.object(self.queue, 'clear_condition', wraps=self.queue.clear_condition) as clear_it:
                    with self.assertRaisesRegex(RuntimeError, 'condition read unavailable'):
                        self.poll(self.clock + 2)
                    raise_it.assert_not_called()
                    clear_it.assert_not_called()
                self.assertEqual(self.queue_snapshot(), before)

        self._replace_stored_pins(current, five)
        self.assertEqual(self._merge_answer(current, 'go_ahead')['state'], 'applying')
        self.poll(self.clock + 3)
        self.assertEqual(self._merge_item().item_id, current.item_id)
        self.assertEqual(self.catalogue.execute(
            'SELECT clear_requested FROM queue_conditions WHERE item_id=?', (current.item_id,)).fetchone(),
            (1,))
        outcome, job = self._apply_merge_answer(current)
        self.assertEqual(outcome.status, 'applied')
        self.assertEqual({key: job.call_args[key] for key in five}, five)
        self.assertFalse({'verification_state', 'blocking_findings', 'reviewer'} & job.call_args.keys())
        self.assertEqual(self.open_items(), [])

    def test_without_review_from_item_pins(self):
        for change, expected in (
                ('unchanged', ('applied', None)), ('state', ('stale', 'verification_changed')),
                ('findings', ('stale', 'findings_changed'))):
            with self.subTest(change=change):
                f = TestMergeRaisers()
                self.addCleanup(f.doCleanups)
                f.setUp()
                f.assign_merge_reviewer()
                claim = f.requested()
                other = f.merge_claim(pr=f.pr + 1, target='main')
                f._blocking_review(other, 'was shown')
                shown, = f._blocking_findings()
                f.poll(f.clock)
                item = f._merge_item()
                self.assertEqual((item.pins['verification_state'], item.pins['blocking_findings']),
                                 ('pending', [shown.id]))
                self.assertEqual(f._merge_answer(item)['state'], 'applying')
                if change == 'state':
                    f._blocking_review(claim, 'changed verification')
                elif change == 'findings':
                    third = f.merge_claim(pr=f.pr + 2, target='main')
                    f._blocking_review(third, 'opened after the answer')
                    self.assertEqual(claims.verification_state(f.conn, claim), 'pending')
                result, job = f._apply_merge_answer(item)
                self.assertEqual((result.status, result.stale_pin), expected)
                self.assertEqual((job.call_args['shown_state'], job.call_args['shown_findings']),
                                 ('pending', [shown.id]))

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
            'answer': {'choice': 'go_ahead'},
            'operation_key': 'supersede-fixture',
        }, OperatorPrincipal('page'))
        self.assertEqual(recorded['state'], 'applying')
        with self.conn:
            self.conn.execute('UPDATE merge_claims SET target_branch=? WHERE id=?',
                              ('moved-target', claim)).close()
        job = saga.load_apply_job(self.catalogue, original.item_id)
        outcome = saga.apply_authority(self.conn, job, self.clock + 1)
        self.assertEqual((outcome.status, outcome.stale_pin), ('stale', 'target_changed'))
        with self.catalogue:
            saga.confirm(self.catalogue, original.item_id, outcome, self.clock + 1)
        self.assertEqual(self.open_items(), [])
        self.poll(self.clock + 2)
        current, = self.open_items()
        self.assertNotEqual(current.item_id, original.item_id)
        self.assertEqual(current.condition_key, original.condition_key)
        pins, = self.catalogue.execute('SELECT pins FROM queue_items WHERE item_id=?',
                                      (current.item_id,)).fetchone()
        self.assertEqual(json.loads(pins), dict(claim_id=claim, repository_id=self.repository,
                                               pr=self.pr, head=self.head, target_branch='moved-target',
                                               verification_state='pending', blocking_findings=[],
                                               reviewer='assigned'))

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
    classes = [TestMergeApply, TestWaiverApply, TestApplyContract, TestRaiserBinding]
    if 'pr2' in ENABLED_TAGS:
        classes.extend((TestMergeRaisers, TestVerificationRaisers))
    return unittest.TestSuite(
        cls(name)
        for cls in classes
        for name in vars(cls)
        if name.startswith(loader.testMethodPrefix)
    )
