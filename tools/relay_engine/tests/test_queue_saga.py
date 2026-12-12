"""Durable operator answers before any owning-ledger apply."""
from contextlib import closing, contextmanager
from dataclasses import replace
import json
from pathlib import Path
import sqlite3
import unittest
from unittest import mock

from relay_engine import api_writer, api_xproject, approval_seal, approvals, claims, header, merges, queries, store_layout, xproject
from relay_engine.api_principals import OperatorPrincipal, ServicePrincipal
from relay_engine.operator_queue import component, ingest, kinds, operations, records, saga
from relay_engine.seal_types import SealUnusable
from relay_engine.tests import records_seal, test_api_writer, test_api_xproject, test_records_slips
from relay_engine.tests import test_apply_calls as authority_cases
from relay_engine.tests.test_queue_ingest import QueueFixture, Port, P, Q


class TestQueueRecordAnswer(unittest.TestCase):
    def setUp(self):
        self.f = QueueFixture(self)
        self.c = self.f.catalogue
        self.page = OperatorPrincipal('page')
        self.panel = OperatorPrincipal('frank_panel')

    def question(self, *, subject='Question', unroutable=False, sender=None):
        q = self.f.admit(sender=sender, subject=subject, body='Question\nChoices:\n- Go exactly\n- Wait\n')
        if unroutable:
            self.f.ledger.execute('UPDATE team_instances SET closed_at=2 WHERE id=?',
                                  ((sender or self.f.sender).team_instance_id,)).close()
            self.f.ledger.commit()
        ingest.question_ingest_pass(Port(self.f), [P], self.f.clock)
        item_id = next(row[0] for row in self.f.items() if row[1] == q.relay_id)
        return self.view(item_id)

    def view(self, item_id):
        row = operations._dicts(self.c, 'SELECT * FROM queue_items WHERE item_id=?', (item_id,))[0]
        row['events_position'] = records._one(self.c, 'SELECT MAX(position) FROM queue_events WHERE item_id=?', (item_id,))[0]
        return records.ItemView(**row)

    def authority_item(self):
        result = records.raise_item(self.c, ServicePrincipal('authority_service'),
            records.RaiseRequest('merge_go_ahead', None, P, {'sentence': 'Allow merge'},
                dict(claim_id='proposal', repository_id='repo', pr=1, head='head', target_branch='main',
                     verification_state='pending', blocking_findings=[], reviewer='assigned'),
                {'proposal_id': 'proposal'}, 'raise-merge'),
            self.f.clock, enabled=frozenset({'pr1', 'pr2'}))
        self.assertNotIsInstance(result, records.QueueRefusal)
        return self.view(result.item_id)

    def answer(self, item, *, principal=None, revision=None, value=None, key='answer', now=25):
        return saga.record_answer(self.c, principal or self.page, item.item_id,
            item.revision if revision is None else revision,
            value if value is not None else {'choice': 'Go exactly', 'text': 'Exact text\nsecond line'},
            key, now, frank_conformed=False, top_seat_address='top.planner')

    def refused(self, item, cause, **kwargs):
        changes, before = self.c.total_changes, self.f.snapshot()
        result = self.answer(item, **kwargs)
        self.assertIsInstance(result, records.QueueRefusal)
        self.assertEqual(result.cause_kind, cause)
        self.assertEqual(self.c.total_changes, changes)
        self.assertEqual(self.f.snapshot(), before)
        return result

    def test_record_answer_refuses_notice(self):
        for subkind, project, condition, enabled, key in (
                ('seat_registered', P, 'seat', frozenset({'pr3'}), 'answer-seat-registered'),
                ('notifier_unhealthy', None, 'notifier', kinds.ENABLED_TAGS, 'answer-notifier-unhealthy')):
            with self.subTest(subkind=subkind):
                result = records.raise_item(self.c, records.InternalWriter(),
                    records.RaiseRequest('notice', subkind, project,
                        {'sentence': 'Notice'}, {}, condition, 'raise-'+subkind),
                    self.f.clock, enabled=enabled)
                self.assertNotIsInstance(result, records.QueueRefusal)
                item = self.view(result.item_id)
                self.assertEqual((item.state, item.revision), ('pending', 1))
                refusal = self.refused(item, 'surface_not_allowed', key=key)
                self.assertEqual(refusal.code, 'E_QUEUE_INVALID')

    def test_answer_draft_parses(self):
        item = self.question()
        # Routing follows answer_to, even if display metadata names somebody else.
        item = replace(item, actor_address='other.planner')
        data = saga.answer_draft(item, 'Go exactly', 'Exact text\nsecond line', 'top.planner')
        parsed = header.parse(data)
        self.assertEqual(parsed.kind, 'SITREP')
        self.assertEqual(parsed.to, (item.answer_to,))
        self.assertEqual(parsed.cc, ('top.planner',))
        self.assertEqual(parsed.parent, item.source_relay_id)
        self.assertEqual(parsed.needs, 'none')
        self.assertEqual(parsed.subject, 'Operator answer: Question')
        self.assertEqual(parsed.body, ('Item: '+item.item_id+'\nChoice: Go exactly\nText: Exact text\nsecond line').encode())
        same = header.parse(saga.answer_draft(item, None, 'Typed', item.answer_to))
        self.assertEqual(same.cc, ())
        self.assertNotIn(b'Choice:', same.body)
        self.assertTrue(same.body.endswith(b'Text: Typed'))

    def test_answer_subject_truncation(self):
        item = self.question(subject='Q'*398+'\u754c\U0001f642')
        parsed = header.parse(saga.answer_draft(item, None, 'Yes', None))
        self.assertEqual(len(parsed.subject), 400)
        self.assertEqual(parsed.subject, ('Operator answer: '+'Q'*398+'\u754c\U0001f642')[:400])
        self.assertEqual(parsed.cc, ())
        # A byte cut drops the multibyte suffix instead of preserving two code points.
        item = self.question(subject='Q' * 381 + '界\U0001f642界')
        parsed = header.parse(saga.answer_draft(item, None, 'Yes', None))
        self.assertEqual(parsed.subject, 'Operator answer: ' + 'Q' * 381 + '界\U0001f642')
        self.assertEqual(len(parsed.subject), 400)
        # Cutting after whitespace must still produce a parseable SUBJECT.
        item = self.question(subject='Q' * 382 + ' ' + 'R' * 17)
        parsed = header.parse(saga.answer_draft(item, None, 'Yes', None))
        self.assertEqual(parsed.subject, 'Operator answer: ' + 'Q' * 382)

    def test_answer_text_too_long(self):
        self.refused(self.question(), 'text_too_long', value={'text': '\u754c'*21846})

    def test_record_is_durable_before_apply(self):
        item = self.question()
        value = {'choice': 'Go exactly', 'text': '  exact\n\u754c\n'}
        result = self.answer(item, value=value, now=123)
        self.assertEqual((result['state'], result['revision']), ('applying', 2))
        self.c.commit()
        # A separate connection sees the recorded bytes and job before any apply runs.
        database = self.c.execute('PRAGMA database_list').fetchone()[2]
        with sqlite3.connect(database) as read:
            row = read.execute('SELECT answer_id,answer,answered_at_ms,apply_key,draft,phase,call_args FROM queue_answers WHERE item_id=?', (item.item_id,)).fetchone()
            store_id = read.execute('SELECT store_id FROM catalogue_identity WHERE id=1').fetchone()[0]
            state = read.execute('SELECT state,revision FROM queue_items WHERE item_id=?', (item.item_id,)).fetchone()
        read.close()
        self.assertEqual(state, ('applying', 2))
        self.assertEqual(row[0], result['answer_id'])
        self.assertEqual(json.loads(row[1]), value)
        self.assertEqual(row[2], 123)
        self.assertEqual(row[3], 'adt-queue-v1:'+store_id+':'+item.item_id+':'+row[0])
        self.assertLessEqual(len(row[3].encode()), 256)
        self.assertNotIn('\x00', row[3])
        self.assertEqual(row[4], saga.answer_draft(item, value['choice'], value['text'], 'top.planner'))
        self.assertEqual(row[5:], ('recorded', None))
        self.assertEqual(records._one(self.c, "SELECT revision,state,event_kind,principal_kind,principal_id,at_ms FROM queue_events WHERE event_kind='answered'"), (2, 'applying', 'answered', 'operator', 'operator', 123))
        self.assertIsNotNone(result['receipt'])

    def test_surface_rule(self):
        item = self.authority_item()
        self.refused(item, 'surface_not_allowed', principal=self.panel, value={'choice': 'go_ahead'})
        result = self.answer(item, value={'choice': 'go_ahead'})
        self.assertEqual(result['state'], 'applying')
        job = saga.load_apply_job(self.c, item.item_id)
        self.assertIsNone(job.draft)
        self.assertEqual(job.call_args, dict(claim_id='proposal', repository_id='repo', pr=1, head='head',
            target_branch='main', call='operator_go_ahead', by_principal='operator', surface='page',
            apply_key=job.apply_key))

    def test_terminal_answers(self):
        item = self.question()
        terminal = OperatorPrincipal('terminal')
        with mock.patch.object(kinds, 'SURFACES', kinds.SURFACES - {'terminal'}):
            refusal = self.refused(item, 'surface_not_allowed', principal=terminal)
        self.assertEqual(refusal.code, 'E_QUEUE_INVALID')
        result = self.answer(item, principal=terminal)
        self.assertNotIsInstance(result, records.QueueRefusal)
        self.assertEqual((result['item_id'], result['revision'], result['state']),
                         (item.item_id, item.revision + 1, 'applying'))
        readback = operations.get_item(self.c, item.item_id, 10, None)
        self.assertEqual(json.loads(readback['item']['answer']['answer']),
                         {'choice': 'Go exactly', 'text': 'Exact text\nsecond line'})

        @contextmanager
        def authority_fixture(case):
            engine = case()
            try:
                engine.setUp()
                yield engine
            finally:
                engine.doCleanups()

        for kind, choice, fixture, call_module, call_name in (
                ('merge_go_ahead', 'go_ahead', authority_cases.TestMergeApply,
                 merges, 'operator_go_ahead'),
                ('verification_held', 'waive', authority_cases.TestWaiverApply,
                 claims, 'apply_waiver')):
            with self.subTest(kind=kind), authority_fixture(fixture) as engine:
                if kind == 'merge_go_ahead':
                    pins = dict(claim_id=engine.requested(), repository_id=engine.repository,
                                pr=engine.pr, head=engine.head, target_branch='main',
                                verification_state='pending', blocking_findings=[], reviewer='assigned')
                else:
                    _, claim = engine.claim()
                    request, _ = engine.request(claim)
                    pins = dict(claim_relay_id=claim.relay_id, claim_kind='plan',
                                expected_request_relay_id=request)
                raised = records.raise_item(self.c, ServicePrincipal('authority_service'),
                    records.RaiseRequest(kind, None, P, {'sentence': 'Operator action'},
                                         pins, pins, f'raise-terminal-{kind}'),
                    self.f.clock, enabled=kinds.ENABLED_TAGS)
                self.assertIsInstance(raised, records.RaiseResult)
                item = self.view(raised.item_id)
                if kind == 'merge_go_ahead':
                    refusal = self.refused(item, 'surface_not_allowed', principal=self.panel,
                        value={'choice': 'go_ahead_without_review'}, key='panel-without-review')
                    self.assertEqual(refusal.code, 'E_QUEUE_INVALID')

                value = {'choice': choice}
                result = self.answer(item, principal=terminal, value=value, key=f'terminal-{choice}')
                self.assertNotIsInstance(result, records.QueueRefusal)
                self.assertEqual((result['item_id'], result['revision'], result['state']),
                                 (item.item_id, item.revision + 1, 'applying'))
                readback = operations.get_item(self.c, item.item_id, 10, None)
                self.assertEqual(json.loads(readback['item']['answer']['answer']), value)
                answered = readback['events'][-1]
                self.assertEqual(answered['event_kind'], 'answered')
                self.assertEqual(json.loads(answered['detail']), {'surface': 'terminal'})
                job = saga.load_apply_job(self.c, item.item_id)
                self.assertEqual((job.call_args['call'], job.call_args['surface']),
                                 (call_name, 'terminal'))

                with mock.patch.object(call_module, call_name, wraps=getattr(call_module, call_name)) as apply:
                    outcome = saga.apply_authority(engine.conn, job, self.f.clock)
                apply.assert_called_once()
                self.assertEqual(apply.call_args.kwargs['surface'], 'terminal')
                self.assertEqual(outcome.status, 'applied', outcome)

    def test_answer_event_stores_surface(self):
        for surface in ('page', 'frank_panel', 'terminal'):
            with self.subTest(surface=surface):
                item = self.question()
                result = self.answer(item, principal=OperatorPrincipal(surface), key=surface)
                self.assertNotIsInstance(result, records.QueueRefusal)
                events = operations.get_item(self.c, item.item_id, 10, None)['events']
                raised, answered = events
                self.assertEqual(raised['event_kind'], 'raised')
                self.assertIsNone(raised['detail'])
                self.assertEqual(answered['event_kind'], 'answered')
                self.assertEqual((answered['principal_kind'], answered['principal_id']),
                                 ('operator', 'operator'))
                self.assertEqual(answered['receipt_id'], result['receipt'])
                self.assertIsNotNone(answered['detail'])
                self.assertEqual(json.loads(answered['detail']), {'surface': surface})

    def test_unknown_stored_surface(self):
        item = self.question()
        result = self.answer(item)
        self.assertNotIsInstance(result, records.QueueRefusal)
        # A historical writer may know a name that this reader does not.
        details = json.dumps({'surface': 'future_surface'})
        self.c.execute("UPDATE queue_events SET detail=? WHERE item_id=? AND event_kind='answered'",
                       (details, item.item_id)).close()
        readback = operations.get_item(self.c, item.item_id, 10, None)
        self.assertEqual(readback['events'][-1]['detail'], details)
        self.assertNotIn('future_surface', kinds.SURFACES)
        replay = self.answer(item, principal=self.panel)
        self.assertTrue(replay['replayed'])
        self.assertEqual(replay['receipt'], result['receipt'])
        self.assertEqual(operations.get_item(self.c, item.item_id, 10, None)['events'],
                         readback['events'])

    def test_stale_revision_on_answer(self):
        item = self.question()
        self.answer(item)
        stale = self.refused(item, 'revision_mismatch', key='old-revision')
        self.assertEqual(stale.payload, {'current_revision': 2, 'current_state': 'applying'})
        self.refused(item, 'item_not_pending', revision=2, key='new-revision')
        fresh = self.question(subject='Another')
        self.assertEqual(self.answer(fresh, key='fresh')['state'], 'applying')

    def test_two_surfaces_race(self):
        item = self.question()
        first = self.answer(item, principal=self.panel, key='panel')
        second = self.refused(item, 'revision_mismatch', principal=self.page, key='page')
        self.assertEqual(first['state'], 'applying')
        self.assertEqual(second.payload['current_state'], 'applying')
        self.assertEqual(records._one(self.c, 'SELECT COUNT(*) FROM queue_answers'), (1,))
        self.assertEqual(records._one(self.c, "SELECT COUNT(*) FROM queue_events WHERE event_kind='answered'"), (1,))

    def test_answer_receipt_replay(self):
        item = self.question()
        first = self.answer(item)
        changes = self.c.total_changes
        again = self.answer(item, principal=self.panel)
        self.assertTrue(again['replayed'])
        self.assertEqual({k:v for k,v in first.items() if k!='replayed'}, {k:v for k,v in again.items() if k!='replayed'})
        self.assertEqual(self.c.total_changes, changes)
        refused = self.refused(item, 'operation_key_reused', value={'text': 'Different'})
        self.assertEqual(refused.code, 'E_API_CONFLICT')

    def test_fixed_choices_only(self):
        item = self.authority_item()
        self.refused(item, 'choice_not_allowed', value={'choice': 'Allow merge'})
        self.assertEqual(self.answer(item, value={'choice': 'go_ahead'})['state'], 'applying')

    def test_without_review_not_offered_on_old_item(self):
        item = self.authority_item()
        pins = json.loads(item.pins)
        for pin in ('verification_state', 'blocking_findings', 'reviewer'):
            del pins[pin]
        self.c.execute('UPDATE queue_items SET pins=? WHERE item_id=?',
                       (records._json(pins), item.item_id)).close()
        self.refused(item, 'choice_not_allowed', value={'choice': 'go_ahead_without_review'})
        self.assertEqual(self.c.execute('SELECT COUNT(*) FROM queue_answers').fetchone(), (0,))

    def test_pr2_rows_enabled(self):
        transfer = ServicePrincipal('xproject_transfer')
        request = records.RaiseRequest('cross_project_permission', None, P, {'sentence': 'Transfer'},
            {'relay_id': 'relay', 'expected_body_sha256': 'a' * 64,
             'expected_allow_revision': 0, 'expected_restore_job': ''},
            {'relay_id': 'relay', 'body_sha256': 'a' * 64, 'receiver_project_id': Q}, 'raise-transfer')
        authority = ServicePrincipal('authority_service')
        for kind, pins in (
            ('merge_go_ahead', dict(claim_id='claim', repository_id='repo', pr=2,
                                   head='head', target_branch='main', verification_state='pending',
                                   blocking_findings=[], reviewer='assigned')),
            ('verification_held', dict(claim_relay_id='claim', claim_kind='plan',
                                       expected_request_relay_id='request')),
        ):
            with self.subTest(kind=kind):
                raised = records.raise_item(self.c, authority, records.RaiseRequest(kind, None, P,
                    {'sentence': 'Authority'}, pins, {'claim_id': 'claim'}, kind), 1,
                    enabled=kinds.ENABLED_TAGS)
                self.assertIsInstance(raised, records.RaiseResult)
        self.assertIsInstance(records.raise_item(self.c, transfer, request, 1,
            enabled=kinds.ENABLED_TAGS), records.RaiseResult)

    def test_record_answer_unroutable(self):
        item = self.question(unroutable=True)
        self.assertIsNone(item.answer_to)
        result = self.refused(item, 'answer_unroutable')
        self.assertEqual(result.code, 'E_QUEUE_STATE')
        addressed = self.question(subject='Addressed', sender=self.f.other)
        self.assertEqual(addressed.answer_to, self.f.other.address)
        self.assertEqual(self.answer(addressed, key='addressed')['state'], 'applying')


class ApplyPort:
    """Fresh callee connections, with actual catalogue writer boundaries."""
    def __init__(self, test):
        self.test = test
        self.f = test.f
        self.jobs = []
        self.active = None
        self.unavailable = set()
        self.sql = []

    def read_catalogue(self, fn):
        return fn(self.f.catalogue)

    def catalogue(self, fn):
        self.f.catalogue.commit()
        self.f.catalogue.execute('BEGIN IMMEDIATE').close()
        try:
            value = fn(self.f.catalogue)
            self.f.catalogue.commit()
            return value
        except BaseException:
            self.f.catalogue.rollback()
            raise

    def read_ledger(self, project, fn):
        if project in self.unavailable:
            raise records.JobUnavailable('ledger_unavailable')
        conn = sqlite3.connect(self.f.path, isolation_level=None, timeout=0.01)
        conn.execute('PRAGMA foreign_keys=ON').close()
        try:
            return fn(conn)
        finally:
            conn.close()

    def callee_ledger(self, project, fn):
        if project in self.unavailable:
            raise records.JobUnavailable('ledger_unavailable')
        conn = sqlite3.connect(self.f.path, isolation_level=None, timeout=0.01)
        conn.execute('PRAGMA foreign_keys=ON').close()
        conn.set_trace_callback(lambda statement: self.sql.append(statement))
        job = len(self.jobs)
        self.jobs.append((project, conn))
        self.active = job
        try:
            return fn(conn)
        finally:
            self.active = None
            conn.close()



class TestAuthoritySaga(unittest.TestCase):
    def setUp(self):
        TestQueueRecordAnswer.setUp(self)
        self.port = ApplyPort(self)

    def ledger(self, fixture):
        engine = fixture()
        self.addCleanup(engine.doCleanups)
        engine.setUp()
        self.port.callee_ledger = lambda project, fn: fn(engine.conn)
        return engine

    def record(self, kind, pins, **answer):
        choice = 'go_ahead' if kind == 'merge_go_ahead' else 'waive'
        authority = ServicePrincipal('authority_service')
        raised = records.raise_item(self.c, authority, records.RaiseRequest(kind, None, P,
            {'sentence': 'Operator action'}, pins, pins, f'raise-{kind}-{len(self.f.items())}'),
            self.f.clock, enabled=kinds.ENABLED_TAGS)
        self.assertIsInstance(raised, records.RaiseResult)
        result = saga.record_answer(self.c, self.page, raised.item_id, raised.revision,
            dict(choice=choice, **answer), f'answer-{raised.item_id}', self.f.clock,
            frank_conformed=False, top_seat_address=None)
        self.assertEqual(result['state'], 'applying')
        self.c.commit()
        return raised.item_id

    def merge_item(self, engine):
        claim = engine.requested()
        return claim, self.record('merge_go_ahead', self.go_ahead_fixture(engine, claim))

    def waive_item(self, claim, kind, request, **answer):
        return self.record('verification_held', dict(claim_relay_id=claim, claim_kind=kind,
            expected_request_relay_id=request), **answer)

    def reconcile(self):
        return saga.reconcile_pass(self.port, saga.QueueRuntime(), lambda: self.f.clock)

    def job(self, item):
        return saga.load_apply_job(self.c, item)

    def phase(self, item):
        return self.c.execute(
            'SELECT i.state,a.phase,a.last_reason FROM queue_items i JOIN queue_answers a USING(item_id)'
            ' WHERE i.item_id=?', (item,)).fetchone()

    def go_ahead_fixture(self, engine, claim, *, findings=(), reviewer='assigned'):
        return dict(claim_id=claim, repository_id=engine.repository, pr=engine.pr,
                    head=engine.head, target_branch='main', verification_state='pending',
                    blocking_findings=list(findings), reviewer=reviewer)

    def raise_go_ahead_fixture(self, pins, key):
        return records.raise_item(self.c, ServicePrincipal('authority_service'),
            records.RaiseRequest('merge_go_ahead', None, P, {'sentence': 'Go ahead'},
                                 pins, dict(claim_id=pins['claim_id'], head=pins['head']), key),
            self.f.clock, enabled=kinds.ENABLED_TAGS)

    def answer_go_ahead_fixture(self, raised, choice, *, text='', surface='page'):
        return saga.record_answer(self.c, OperatorPrincipal(surface), raised.item_id, raised.revision,
            {'choice': choice, 'text': text}, 'answer-' + raised.item_id, self.f.clock,
            frank_conformed=False, top_seat_address=None)

    def record_cross_project(self, choice, *, surface='page'):
        relay_id = f'relay-{len(self.f.items())}'
        digest = 'a' * 64
        pins = dict(relay_id=relay_id, expected_body_sha256=digest,
                    expected_allow_revision=9, expected_restore_job='restore-7')
        condition = dict(relay_id=relay_id, body_sha256=digest, receiver_project_id=Q)
        raised = records.raise_item(self.c, ServicePrincipal('xproject_transfer'),
            records.RaiseRequest('cross_project_permission', None, P, {'sentence': 'Allow transfer'},
                                 pins, condition, 'raise-'+relay_id),
            self.f.clock, enabled=frozenset({'pr2x'}))
        self.assertIsInstance(raised, records.RaiseResult)
        answer = saga.record_answer(self.c, OperatorPrincipal(surface), raised.item_id, raised.revision,
            {'choice': choice}, 'answer-'+relay_id, self.f.clock,
            frank_conformed=False, top_seat_address=None)
        self.assertEqual(answer['state'], 'applying')
        self.c.commit()
        return raised.item_id, pins

    def test_cross_project_call_args(self):
        for offered, mapped, surface in (('allow_always', 'always', 'page'),
                                         ('allow_once', 'once', 'terminal'),
                                         ('deny', 'deny', 'page')):
            with self.subTest(choice=offered, surface=surface):
                item, pins = self.record_cross_project(offered, surface=surface)
                job = self.job(item)
                self.assertEqual(job.call_args, dict(pins, sender=P, receiver_project_id=Q,
                    choice=mapped, by_principal='operator', surface=surface, apply_key=job.apply_key))
                self.assertIsNone(job.draft)

    def test_cross_project_outcomes(self):
        store_port = object()
        self.port.store_port = store_port
        applied = xproject.ApplyOutcome('applied', 'answer-receipt', None)
        cases = (
            (applied, 'resolved', None),
            (xproject.ApplyOutcome('stale', 'restore-receipt', 'source_restored'),
             'superseded', 'source_restored'),
            (xproject.ApplyOutcome('stale', 'allow-receipt', 'allow_changed'),
             'superseded', 'allow_changed'),
            (xproject.ApplyRefused('subject-unknown'), 'refused', 'subject-unknown'),
            (api_writer.WriterUnavailable('layout_fault'), 'applying', 'layout_fault'),
            (api_xproject.AnswerIndeterminate('unused', 'commit_failed'), 'applying', 'commit_failed'),
            (api_xproject.AnswerNotWritten('unused', 'stop_unwritten'), 'applying', 'stop_unwritten'),
            (ValueError('invalid call'), 'faulted', 'ValueError'),
        )
        with mock.patch.object(self.port, 'callee_ledger',
                               side_effect=AssertionError('cross-project opened a callee ledger')):
            for outcome, state, detail in cases:
                with self.subTest(state=state, detail=detail):
                    item, _ = self.record_cross_project('allow_once')
                    job = self.job(item)
                    patch_args = (dict(side_effect=outcome) if isinstance(outcome, Exception)
                                  else dict(return_value=outcome))
                    with mock.patch.object(api_xproject, 'xproject_answer', **patch_args) as entry:
                        self.reconcile()
                    entry.assert_called_once_with(store_port, **job.call_args, now_ms=self.f.clock)
                    actual, phase, reason = self.phase(item)
                    self.assertEqual(actual, state)
                    if state == 'applying':
                        self.assertEqual((phase, reason), ('recorded', detail))
                        with mock.patch.object(api_xproject, 'xproject_answer',
                                               return_value=applied) as retry:
                            self.reconcile()
                        self.assertEqual(retry.call_args, entry.call_args)
                        self.assertEqual(self.phase(item), ('resolved', 'confirmed', None))
                        self.assertEqual(self.job(item).call_args, job.call_args)
                    else:
                        stored, = self.c.execute(
                            'SELECT outcome FROM queue_answers WHERE item_id=?', (item,)).fetchone()
                        result = json.loads(stored)
                        if state == 'resolved':
                            self.assertEqual(result['receipt'], 'answer-receipt')
                        elif state == 'superseded':
                            self.assertEqual(result['stale_pin'], detail)
                        else:
                            self.assertEqual(result['code'], detail)

    def two_cross_project_items(self):
        return [self.record_cross_project('allow_once')[0] for _ in range(2)]

    def test_cross_project_catalogue_only_port_holds_answer(self):
        items = self.two_cross_project_items()
        held = component.catalogue_only(self.port)
        with (mock.patch.object(api_xproject, 'xproject_answer',
                                side_effect=AssertionError('answer entry called')) as entry,
              mock.patch.object(self.port, 'callee_ledger',
                                side_effect=AssertionError('callee job ran')),
              mock.patch.object(self.port, 'read_ledger',
                                side_effect=AssertionError('ledger read ran'))):
            report = saga.reconcile_pass(held, saga.QueueRuntime(), lambda: self.f.clock)
        entry.assert_not_called()
        self.assertEqual((report.visited, report.confirmed, report.transient), (2, 0, 2))
        for item in items:
            self.assertEqual(self.phase(item), ('applying', 'recorded', 'store_held'))

    def test_cross_project_unexpected_answer_error_is_transient(self):
        class UnexpectedAnswerError(Exception):
            pass

        self.port.store_port = object()
        items = self.two_cross_project_items()
        applied = xproject.ApplyOutcome('applied', 'answer-receipt', None)
        with mock.patch.object(api_xproject, 'xproject_answer',
                               side_effect=[UnexpectedAnswerError('fixture'), applied]):
            report = self.reconcile()
        self.assertEqual((report.visited, report.confirmed, report.transient), (2, 1, 1))
        self.assertCountEqual([self.phase(item) for item in items],
                              [('applying', 'recorded', 'UnexpectedAnswerError'),
                               ('resolved', 'confirmed', None)])

    def cross_project_without_fault(self, error):
        self.port.store_port = object()
        item, _ = self.record_cross_project('allow_once')
        with mock.patch.object(api_xproject, 'xproject_answer', side_effect=error):
            report = self.reconcile()
        self.assertEqual((report.visited, report.confirmed, report.transient), (1, 0, 1))
        self.assertEqual(self.phase(item), ('applying', 'recorded', type(error).__name__))

    def test_cross_project_indeterminate_without_fault_names_class(self):
        self.cross_project_without_fault(api_xproject.AnswerIndeterminate('unused', None))

    def test_cross_project_not_written_without_fault_names_class(self):
        self.cross_project_without_fault(api_xproject.AnswerNotWritten('unused', None))

    def test_large_finding_set_raises(self):
        from relay_engine import api_definitions, api_platform, api_registry

        engine = self.ledger(authority_cases.TestMergeApply)
        claim = engine.requested()
        findings = [f'finding-{index:05d}' for index in range(5000)]
        pins = self.go_ahead_fixture(engine, claim, findings=findings)
        validated = api_registry.validate_type(api_platform.build_platform().registry,
            api_definitions.TypeRef('QueuePins'), dict(pins, kind='merge_go_ahead', pr=str(engine.pr)))
        self.assertIsInstance(validated, api_registry.ValidatedValue)
        raised = self.raise_go_ahead_fixture(pins, 'large-finding-set')
        self.assertIsInstance(raised, records.RaiseResult)
        stored, = self.c.execute('SELECT pins FROM queue_items WHERE item_id=?',
                                 (raised.item_id,)).fetchone()
        self.assertEqual(json.loads(stored), pins)
        self.assertEqual(kinds.fixed_choices('merge_go_ahead'), ('go_ahead', 'go_ahead_without_review'))
        self.assertEqual(self.answer_go_ahead_fixture(raised, 'go_ahead')['state'], 'applying')
        self.assertEqual(self.reconcile().confirmed, 1)
        self.assertEqual(self.phase(raised.item_id), ('resolved', 'confirmed', None))

    def test_plain_call_args_exact(self):
        engine = self.ledger(authority_cases.TestMergeApply)
        claim = engine.requested()
        pins = self.go_ahead_fixture(engine, claim, findings=('finding-1',))
        raised = self.raise_go_ahead_fixture(pins, 'plain-eight-pin')
        self.assertIsInstance(raised, records.RaiseResult)
        self.assertEqual(self.answer_go_ahead_fixture(raised, 'go_ahead')['state'], 'applying')
        job = self.job(raised.item_id)
        expected = dict(call='operator_go_ahead', claim_id=claim, repository_id=engine.repository,
                        pr=engine.pr, head=engine.head, target_branch='main', by_principal='operator',
                        surface='page', apply_key=job.apply_key)
        self.assertEqual(job.call_args, expected)
        with mock.patch.object(merges, 'operator_go_ahead', wraps=merges.operator_go_ahead) as call:
            self.assertEqual(self.reconcile().confirmed, 1)
        self.assertEqual(call.call_args.kwargs,
                         dict({k: v for k, v in expected.items() if k != 'call'}, now_ms=self.f.clock))
        self.assertEqual(self.phase(raised.item_id), ('resolved', 'confirmed', None))

    def test_recorded_five_pin_plain_job_keeps_exact_arguments(self):
        engine = self.ledger(authority_cases.TestMergeApply)
        claim = engine.requested()
        eight = self.go_ahead_fixture(engine, claim)
        five = {name: value for name, value in eight.items()
                if name not in {'verification_state', 'blocking_findings', 'reviewer'}}
        raised = self.raise_go_ahead_fixture(eight, 'old-plain')
        self.assertIsInstance(raised, records.RaiseResult)
        self.c.execute('UPDATE queue_items SET pins=? WHERE item_id=?',
                       (records._json(five), raised.item_id)).close()
        self.assertEqual(self.answer_go_ahead_fixture(raised, 'go_ahead')['state'], 'applying')
        query = 'SELECT call_args FROM queue_answers WHERE item_id=?'
        stored, = self.c.execute(query, (raised.item_id,)).fetchone()
        job = self.job(raised.item_id)
        self.assertEqual(json.loads(stored),
                         dict(five, call='operator_go_ahead', by_principal='operator',
                              surface='page', apply_key=job.apply_key))
        self.c.execute('UPDATE queue_items SET pins=? WHERE item_id=?',
                       (records._json(eight), raised.item_id)).close()
        self.assertEqual(self.reconcile().confirmed, 1)
        self.assertEqual(self.c.execute(query, (raised.item_id,)).fetchone(), (stored,))
        self.assertEqual(self.phase(raised.item_id), ('resolved', 'confirmed', None))

    def test_go_ahead_pins_refused(self):
        engine = self.ledger(authority_cases.TestMergeApply)
        claim = engine.requested()
        valid = self.go_ahead_fixture(engine, claim, findings=('a', 'z'))
        cases = {
            'unsorted': dict(valid, blocking_findings=['z', 'a']),
            'repeat': dict(valid, blocking_findings=['a', 'a']),
            'absent': {name: value for name, value in valid.items() if name != 'blocking_findings'},
            'state': dict(valid, verification_state='unrecognized'),
            'reviewer-missing': {name: value for name, value in valid.items() if name != 'reviewer'},
            'reviewer-invalid': dict(valid, reviewer='unrecognized'),
        }
        for name, pins in cases.items():
            with self.subTest(name=name):
                before = self.f.snapshot()
                result = self.raise_go_ahead_fixture(pins, name)
                self.assertEqual(result, records.QueueRefusal('E_QUEUE_INVALID', 'subject_unresolved'))
                self.assertEqual(self.f.snapshot(), before)

    def test_without_review_takes_shown_values_from_pins(self):
        from relay_engine import queries

        engine = self.ledger(authority_cases.TestMergeApply)
        engine.assign_merge_reviewer()
        claim = engine.requested()
        other = engine.merge_claim(pr=engine.pr + 1, target='main')
        engine.assert_operator_pending(engine.request_merge(other))
        engine.verify_merge_claim(other, 'must-revise', refs=('file:' + str(engine.plan),),
                                  findings=('blocking 1 from another claim in the bundle',))
        finding, = queries.blocking_findings(engine.conn, engine.bundle_id)
        self.assertEqual(claims.verification_state(engine.conn, claim), 'pending')
        pins = self.go_ahead_fixture(engine, claim, findings=(finding.id,))
        raised = self.raise_go_ahead_fixture(pins, 'shown-from-stored-pins')
        self.assertIsInstance(raised, records.RaiseResult)
        answer = self.answer_go_ahead_fixture(raised, 'go_ahead_without_review')
        self.assertNotIsInstance(answer, records.QueueRefusal)
        self.assertEqual(answer['state'], 'applying')
        job = self.job(raised.item_id)
        expected = dict(call='operator_go_ahead_without_review', claim_id=claim,
                        repository_id=engine.repository, pr=engine.pr, head=engine.head,
                        target_branch='main', shown_state='pending', shown_findings=[finding.id],
                        words='go ahead without review', by_principal='operator', surface='page',
                        apply_key=job.apply_key)
        self.assertEqual(job.call_args, expected)
        with mock.patch.object(merges, 'operator_go_ahead_without_review',
                               wraps=merges.operator_go_ahead_without_review) as call:
            self.assertEqual(self.reconcile().confirmed, 1)
        actual_args = {k: v for k, v in expected.items() if k != 'call'}
        actual_args.update(now_ms=self.f.clock, shown_findings=(finding.id,))
        self.assertEqual(call.call_args.kwargs, actual_args)
        self.assertEqual(self.phase(raised.item_id), ('resolved', 'confirmed', None))

    def test_without_review_pins_finding_set(self):
        from relay_engine import queries

        engine = self.ledger(authority_cases.TestMergeApply)
        engine.assign_merge_reviewer()
        claim = engine.requested()
        engine.verify_merge_claim(claim, 'must-revise', refs=('file:' + str(engine.plan),),
                                  findings=('blocking 1 in the shown set',))
        shown_before = [f.id for f in queries.blocking_findings(engine.conn, engine.bundle_id)]
        self.assertEqual(len(shown_before), 1)
        for name, wanted in (
                ('new-finding', ('stale', 'findings_changed', 'superseded')),
                ('complete', ('applied', None, 'resolved'))):
            shown = sorted(f.id for f in queries.blocking_findings(engine.conn, engine.bundle_id))
            with self.subTest(name=name):
                pins = dict(self.go_ahead_fixture(engine, claim, findings=shown),
                            verification_state='objected')
                raised = self.raise_go_ahead_fixture(pins, 'shown-findings-' + name)
                self.assertIsInstance(raised, records.RaiseResult)
                if name == 'new-finding':
                    self.assertEqual(shown, shown_before)
                    other = engine.merge_claim(pr=engine.pr + 1, target='main')
                    engine.assert_operator_pending(engine.request_merge(other))
                    engine.verify_merge_claim(other, 'must-revise', refs=('file:' + str(engine.plan),),
                                              findings=('blocking 1 opened after the item was raised',))
                else:
                    self.assertEqual(len(shown), 2)
                answer = self.answer_go_ahead_fixture(raised, 'go_ahead_without_review')
                self.assertNotIsInstance(answer, records.QueueRefusal)
                self.assertEqual(answer['state'], 'applying')
                job = self.job(raised.item_id)
                self.assertEqual(job.call_args['shown_findings'], shown)
                result = saga.apply_authority(engine.conn, job, self.f.clock)
                self.assertEqual((result.status, result.stale_pin), wanted[:2])
                self.port.catalogue(lambda c: saga.confirm(c, raised.item_id, result, self.f.clock))
                self.assertEqual(self.phase(raised.item_id), (wanted[2], 'confirmed', None))

    def store_callee(self, *, waiver=False):
        from relay_engine import api_submit, api_writer, store_layout
        from relay_engine.operator_queue.component import PlatformJobPort
        from relay_engine.tests import records_seal
        from relay_engine.tests.writer_support import serve_for_test

        engine = (authority_cases.TestWaiverApply if waiver else authority_cases.TestMergeApply)()
        self.addCleanup(engine.doCleanups)
        engine.setUp()
        root = self.f.root / 'store'
        with closing(store_layout.open_ledger(root, P, create=True)) as ledger:
            engine.conn.backup(ledger)
            # The Authority fixture has two projects. Store serves one per ledger.
            with ledger:
                # Store will mint a chain for the copy because the scratch seal
                # points to the source file. Give the waiver one root chain.
                guard, = records._one(ledger,
                    "SELECT sql FROM sqlite_master WHERE name='authority_events_kept'")
                ledger.execute('DROP TRIGGER authority_events_kept').close()
                ledger.execute('DELETE FROM authority_events WHERE project_id=?', (Q,)).close()
                if waiver:
                    self.assertEqual(records._rows(ledger,
                        'SELECT kind FROM authority_events WHERE project_id=?', (P,)),
                        [('chain-start',)])
                    ledger.execute('DELETE FROM authority_events WHERE project_id=?', (P,)).close()
                    ledger.execute('DELETE FROM approval_chains WHERE project_id=?', (P,)).close()
                ledger.execute(guard).close()
                for table in ('approval_chains', 'repositories'):
                    ledger.execute(f'DELETE FROM {table} WHERE project_id=?', (Q,)).close()
                seats = 'SELECT s.id FROM seats s JOIN team_instances t ON t.id=s.team_instance_id WHERE t.project_id=?'
                ledger.execute(f'DELETE FROM seat_occupants WHERE seat_id IN ({seats})', (Q,)).close()
                ledger.execute(f'DELETE FROM seats WHERE id IN ({seats})', (Q,)).close()
                ledger.execute('DELETE FROM team_instances WHERE project_id=?', (Q,)).close()
                ledger.execute('DELETE FROM projects WHERE id=?', (Q,)).close()
            self.assertEqual(records._rows(ledger, 'PRAGMA foreign_key_check'), [])
            engine.conn = records_seal.bind_existing_ledger(engine, ledger)
            if waiver:
                _, prepared = engine.claim(bundle='waiver-fixture')
                request, _ = engine.request(prepared)
                claim = prepared.relay_id
                self.assertEqual(claims.verification_state(ledger, claim), 'pending')
                item = self.waive_item(claim, 'plan', request)
            else:
                claim, item = self.merge_item(engine)

        writer = api_writer.StoreWriter(root, runtime_instance_id='queue-authority-callee')
        writer.start()
        self.addCleanup(writer.close)
        serve_for_test(writer, P)
        now = lambda: self.f.clock
        port = PlatformJobPort(api_submit.ServiceContext(writer, now, str(root)))
        return claim, item, writer, port, now

    def test_go_ahead_reconciles_through_store_callee(self):
        claim, item, _, port, now = self.store_callee()
        job = port.read_catalogue(lambda conn: saga.load_apply_job(conn, item))
        report = saga.reconcile_pass(port, saga.QueueRuntime(), now)
        self.assertEqual((report.visited, report.confirmed, report.transient), (1, 1, 0))
        self.assertEqual(self.phase(item), ('resolved', 'confirmed', None))
        outcome, = records._one(self.c, 'SELECT outcome FROM queue_answers WHERE item_id=?', (item,))
        receipt = json.loads(outcome)['receipt']
        stored = port.read_ledger(P, lambda conn: records._one(conn,
            'SELECT status,receipt_id FROM apply_outcomes WHERE apply_key=?', (job.apply_key,)))
        self.assertEqual(stored, ('applied', receipt))
        chain = approval_seal.current_chain(P)
        events = port.read_ledger(P, lambda conn: approvals.events_after(conn, P, chain, -1))
        event, = (e for e in events if f'{chain}:{e.number}' == receipt)
        self.assertEqual((event.kind, event.payload['claim_id'], event.payload['apply_key']),
                         ('merge-go-ahead', claim, job.apply_key))

    def ledger_snapshot(self, port):
        return port.read_ledger(P, lambda conn: tuple(conn.iterdump()))

    def assert_records_refusal(self, item):
        self.assertEqual(self.phase(item), ('refused', 'confirmed', None))
        outcome, = records._one(self.c, 'SELECT outcome FROM queue_answers WHERE item_id=?', (item,))
        self.assertEqual(json.loads(outcome)['code'], 'E-AUTHORITY-STORE-REVERTED')

    def records_refusal(self, *, waiver):
        _, item, _, port, now = self.store_callee(waiver=waiver)
        before = self.ledger_snapshot(port)
        with mock.patch.object(approvals, '_check_current',
                               side_effect=approvals.RecordsFault('authority.store-reverted')) as check:
            saga.reconcile_pass(port, saga.QueueRuntime(), now)
        check.assert_called_once()
        self.assert_records_refusal(item)
        self.assertEqual(self.ledger_snapshot(port), before)

    def test_go_ahead_records_refusal(self):
        self.records_refusal(waiver=False)

    def test_waiver_records_refusal(self):
        self.records_refusal(waiver=True)

    def test_go_ahead_unmapped_records_fault_is_retried(self):
        _, item, _, port, now = self.store_callee()
        before = self.ledger_snapshot(port)
        with mock.patch.object(approvals, '_check_current',
                               side_effect=approvals.RecordsFault('authority.transaction-required')):
            report = saga.reconcile_pass(port, saga.QueueRuntime(), now)
        self.assertEqual(report.transient, 1)
        self.assertEqual(self.phase(item), ('applying', 'recorded', 'RecordsFault'))
        self.assertEqual(self.ledger_snapshot(port), before)
        self.assertEqual(saga.reconcile_pass(port, saga.QueueRuntime(), now).confirmed, 1)
        self.assertEqual(self.phase(item), ('resolved', 'confirmed', None))

    def test_go_ahead_real_counter_behind(self):
        _, item, writer, port, now = self.store_callee()
        seal = approval_seal._installed()
        chain = seal.current_chain(P)
        number = seal.counter_head(P, chain) + 1

        def seed(conn):
            conn.execute("INSERT INTO authority_events VALUES (?, ?, ?, 'void', '{}', 42)",
                         (P, chain, number)).close()
            return api_writer.JobOutcome(True, None)

        path = writer.ledger_file(P)
        writer.submit(P, test_api_writer.Job(seed, frozenset({path})))
        before = self.ledger_snapshot(port)
        mark = seal.folder._item(P, chain, '.broken')
        self.assertFalse(mark.exists())
        saga.reconcile_pass(port, saga.QueueRuntime(), now)
        self.assert_records_refusal(item)
        first_mark = mark.read_bytes()
        self.assertEqual(json.loads(first_mark)['mark']['cause'], 'counter_behind')
        authority = ServicePrincipal('authority_service')
        condition, = records.open_condition_items(self.c, authority, P)
        self.assertEqual(condition.item_id, item)
        cleared = records.clear_condition(self.c, authority, item, 'merge_go_ahead',
                                          None, P, condition.condition_key, now())
        self.assertEqual(cleared.outcome, 'closed')
        again = self.record('merge_go_ahead', condition.pins)
        self.assertNotEqual(again, item)
        report = saga.reconcile_pass(port, saga.QueueRuntime(), now)
        self.assertEqual((report.visited, report.confirmed, report.transient), (1, 1, 0))
        self.assert_records_refusal(again)
        self.assert_records_refusal(item)
        self.assertEqual(mark.read_bytes(), first_mark)
        self.assertEqual(self.ledger_snapshot(port), before)

    def test_go_ahead_reservation_recovery_keeps_fault_transient(self):
        _, item, writer, port, now = self.store_callee()
        test_records_slips.attach_renderer(self, P, Path(writer.ledger_file(P)))
        original = approvals.RecordsFault('authority.store-reverted')
        write_event = approvals._write_event
        failed = []
        offered = []
        original_callee = port.callee_ledger

        def write(conn, project, chain, number, kind, canonical):
            if kind == 'merge-go-ahead' and not failed:
                failed.append((chain, number))
                raise original
            return write_event(conn, project, chain, number, kind, canonical)

        def call(project, fn):
            try:
                return original_callee(project, fn)
            except approvals.RecordsFault as fault:
                offered.append(fault)
                raise

        with (mock.patch.object(approvals, '_write_event', side_effect=write),
              mock.patch.object(port, 'callee_ledger', side_effect=call)):
            report = saga.reconcile_pass(port, saga.QueueRuntime(), now)
        chain, number = failed[0]
        self.assertEqual(port.read_ledger(P, lambda conn: records._one(conn,
            'SELECT kind FROM authority_events WHERE chain_id=? AND number=?',
            (chain, number))), ('void',))
        self.assertEqual(report.transient, 1)
        self.assertEqual(self.phase(item), ('applying', 'recorded', 'RecordsFault'))
        if hasattr(approvals, 'known_unwritten'):
            self.assertEqual(offered, [original])
            self.assertFalse(approvals.known_unwritten(original))

    def test_go_ahead_rollback_failure_keeps_recorded_answer(self):
        _, item, _, port, now = self.store_callee()
        # Raise the second item one millisecond later, so its id sorts after the first and
        # the pass visits the CalleeLeftTransaction item first.
        self.f.clock += 1
        other, _ = self.record_cross_project('allow_once')
        self.assertLess(item, other)
        original = approvals.RecordsFault('authority.store-reverted')
        execute = approvals._execute
        failed = []
        raised = []
        visits = []
        original_callee = port.callee_ledger
        self.assertEqual(self.phase(item)[:2], ('applying', 'recorded'))
        ledger_before = self.ledger_snapshot(port)

        def fail_first_rollback(conn, sql, args=()):
            if sql == 'ROLLBACK' and not failed:
                self.assertTrue(conn.in_transaction)
                failed.append(conn)
                raise sqlite3.OperationalError('fixture rollback failed')
            return execute(conn, sql, args)

        def call(project, fn):
            visits.append(item)
            try:
                return original_callee(project, fn)
            except BaseException as error:
                raised.append(error)
                raise

        applied = xproject.ApplyOutcome('applied', 'answer-receipt', None)

        def answer(*args, **kwargs):
            visits.append(other)
            return applied

        with (mock.patch.object(approvals, '_check_current', side_effect=original),
              mock.patch.object(approvals, '_execute', side_effect=fail_first_rollback),
              mock.patch.object(port, 'callee_ledger', side_effect=call),
              mock.patch.object(api_xproject, 'xproject_answer', side_effect=answer)):
            report = saga.reconcile_pass(port, saga.QueueRuntime(), now)
        # The pass answers the CalleeLeftTransaction item, then goes on to the second item.
        self.assertEqual(visits, [item, other])
        self.assertEqual((report.visited, report.confirmed, report.transient), (2, 1, 1))
        self.assertEqual(len(failed), 1)
        error, = raised
        self.assertIsInstance(error, api_writer.CalleeLeftTransaction)
        self.assertFalse(approvals.known_unwritten(error))
        self.assertFalse(api_writer.rolled_back(error))

        def check_callee(conn):
            self.assertIs(conn, failed[0])
            self.assertFalse(conn.in_transaction)

        port.callee_ledger(P, check_callee)
        self.assertEqual(self.phase(item), ('applying', 'recorded', 'CalleeLeftTransaction'))
        self.assertEqual(self.phase(other), ('resolved', 'confirmed', None))
        self.assertEqual(self.ledger_snapshot(port), ledger_before)

    def indeterminate_callee(self, fault, *, bare=False):
        # The writer answers the go-ahead's callee turn as indeterminate. The port raises
        # TurnIndeterminate(fault) for it, in the form it raises with no fault too. With
        # bare, the callee port itself raises TurnIndeterminate() with no argument.
        _, item, writer, port, now = self.store_callee()
        # Raise the second item one millisecond later, so its id sorts after the first and
        # the pass visits the indeterminate item first.
        self.f.clock += 1
        other, _ = self.record_cross_project('allow_once')
        self.assertLess(item, other)
        ledger_before = self.ledger_snapshot(port)
        visits = []

        def indeterminate(project, job):
            visits.append(item)
            return api_writer.JobOutcome(False, None, True, fault)

        def bare_indeterminate(project, fn):
            visits.append(item)
            raise api_writer.TurnIndeterminate()

        def answer(*args, **kwargs):
            visits.append(other)
            return xproject.ApplyOutcome('applied', 'answer-receipt', None)

        callee = (mock.patch.object(port, 'callee_ledger', side_effect=bare_indeterminate) if bare
                  else mock.patch.object(writer, 'submit_callee', side_effect=indeterminate))
        with (callee,
              mock.patch.object(api_xproject, 'xproject_answer', side_effect=answer)):
            report = saga.reconcile_pass(port, saga.QueueRuntime(), now)
        # The pass answers the indeterminate item, then goes on to the second item.
        self.assertEqual(visits, [item, other])
        self.assertEqual((report.visited, report.confirmed, report.transient), (2, 1, 1))
        self.assertEqual(self.phase(other), ('resolved', 'confirmed', None))
        self.assertEqual(self.ledger_snapshot(port), ledger_before)
        return self.phase(item)

    def test_indeterminate_callee_turn_is_transient_with_its_fault(self):
        self.assertEqual(self.indeterminate_callee('stop_commit_unknown'),
                         ('applying', 'recorded', 'stop_commit_unknown'))

    def test_indeterminate_callee_turn_without_fault_names_class(self):
        # The port raises TurnIndeterminate(None) when the outcome carries no fault.
        self.assertEqual(self.indeterminate_callee(None),
                         ('applying', 'recorded', 'TurnIndeterminate'))

    def test_indeterminate_callee_turn_with_no_argument_names_class(self):
        self.assertEqual(self.indeterminate_callee(None, bare=True),
                         ('applying', 'recorded', 'TurnIndeterminate'))

    def test_indeterminate_callee_turn_that_committed_replays_outcome_first(self):
        # The callee job commits the go-ahead, and the writer still answers the turn
        # indeterminate. The next pass repeats the job, and the keyed outcome-first
        # replay returns the first outcome, so one go-ahead event exists.
        claim, item, writer, port, now = self.store_callee()
        job = port.read_catalogue(lambda conn: saga.load_apply_job(conn, item))
        submit_callee = writer.submit_callee
        committed = []

        def commit_then_indeterminate(project, callee):
            outcome = submit_callee(project, callee)
            committed.append(outcome)
            return api_writer.JobOutcome(False, None, True, 'stop_commit_unknown')

        with mock.patch.object(writer, 'submit_callee', side_effect=commit_then_indeterminate):
            first = saga.reconcile_pass(port, saga.QueueRuntime(), now)
        self.assertEqual((first.visited, first.confirmed, first.transient), (1, 0, 1))
        self.assertEqual(len(committed), 1)
        self.assertEqual(self.phase(item), ('applying', 'recorded', 'stop_commit_unknown'))
        stored = port.read_ledger(P, lambda conn: records._one(conn,
            'SELECT status,receipt_id FROM apply_outcomes WHERE apply_key=?', (job.apply_key,)))
        self.assertEqual(stored[0], 'applied')

        second = saga.reconcile_pass(port, saga.QueueRuntime(), now)
        self.assertEqual((second.visited, second.confirmed, second.transient), (1, 1, 0))
        self.assertEqual(self.phase(item), ('resolved', 'confirmed', None))
        outcome, = records._one(self.c, 'SELECT outcome FROM queue_answers WHERE item_id=?', (item,))
        self.assertEqual(json.loads(outcome)['receipt'], stored[1])
        chain = approval_seal.current_chain(P)
        events = port.read_ledger(P, lambda conn: approvals.events_after(conn, P, chain, -1))
        go_aheads = [e for e in events if e.kind == 'merge-go-ahead' and e.payload['claim_id'] == claim]
        self.assertEqual([f'{chain}:{e.number}' for e in go_aheads], [stored[1]])

    def test_other_callee_error_leaves_pass(self):
        _, item, writer, port, now = self.store_callee()

        def fail(project, job):
            raise RuntimeError('fixture callee failure')

        with mock.patch.object(writer, 'submit_callee', side_effect=fail):
            with self.assertRaisesRegex(RuntimeError, 'fixture callee failure'):
                saga.reconcile_pass(port, saga.QueueRuntime(), lambda: self.f.clock)
        self.assertEqual(self.phase(item), ('applying', 'recorded', None))

    def test_stale_head_supersedes(self):
        engine = self.ledger(authority_cases.TestMergeApply)
        claim, item = self.merge_item(engine)
        with engine.conn:
            engine.conn.execute('UPDATE merge_claims SET head=? WHERE id=?', ('b' * 40, claim)).close()
        self.assertEqual(self.reconcile().confirmed, 1)
        self.assertEqual(self.phase(item), ('superseded', 'confirmed', None))
        events = self.c.execute("SELECT detail FROM queue_events WHERE item_id=? AND state='superseded' AND detail IS NOT NULL",
                                (item,)).fetchall()
        self.assertIn({'stale_pin': 'head_moved'}, [json.loads(row[0]) for row in events])
        self.assertEqual(engine.conn.execute('SELECT count(*) FROM merge_intents WHERE claim_id=?',
                                             (claim,)).fetchone(), (0,))
        before = self.f.snapshot()
        self.port.catalogue(lambda c: saga.confirm(c, item,
            saga.ApplyResult('stale', None, 'head_moved', None, None), self.f.clock))
        self.assertEqual(self.f.snapshot(), before)
        with engine.conn:
            engine.conn.execute('UPDATE merge_claims SET head=? WHERE id=?', (engine.head, claim)).close()
        fresh = self.record('merge_go_ahead', self.go_ahead_fixture(engine, claim))
        self.assertEqual(self.reconcile().confirmed, 1)
        self.assertEqual(self.phase(fresh), ('resolved', 'confirmed', None))

    def test_merge_pins_target_and_verification(self):
        engine = self.ledger(authority_cases.TestMergeApply)
        claim, item = self.merge_item(engine)
        with engine.conn:
            engine.conn.execute('UPDATE merge_claims SET target_branch=? WHERE id=?',
                                ('moved-target', claim)).close()
        outcome = saga.apply_authority(engine.conn, self.job(item), self.f.clock)
        self.assertEqual((outcome.status, outcome.stale_pin), ('stale', 'target_changed'))
        self.port.catalogue(lambda c: saga.confirm(c, item, outcome, self.f.clock))
        self.assertEqual(self.phase(item), ('superseded', 'confirmed', None))
        fresh = self.record('merge_go_ahead',
                            dict(self.go_ahead_fixture(engine, claim), target_branch='moved-target'))
        self.assertEqual(self.reconcile().confirmed, 1)
        self.assertEqual(self.phase(fresh), ('resolved', 'confirmed', None))

        without_engine = self.ledger(authority_cases.TestMergeApply)
        without_engine.assign_merge_reviewer()
        without_claim = without_engine.requested()
        pinned = self.raise_go_ahead_fixture(
            self.go_ahead_fixture(without_engine, without_claim), 'stale-verification')
        self.assertIsInstance(pinned, records.RaiseResult)
        answer = self.answer_go_ahead_fixture(pinned, 'go_ahead_without_review')
        self.assertNotIsInstance(answer, records.QueueRefusal)
        self.assertEqual(answer['state'], 'applying')
        without_engine.verify_merge_claim(without_claim, 'must-revise',
            refs=('file:' + str(without_engine.plan),), findings=('blocking 1 after the answer',))
        outcome = saga.apply_authority(without_engine.conn, self.job(pinned.item_id), self.f.clock)
        self.assertEqual((outcome.status, outcome.stale_pin), ('stale', 'verification_changed'))
        self.port.catalogue(lambda c: saga.confirm(c, pinned.item_id, outcome, self.f.clock))
        self.assertEqual(self.phase(pinned.item_id), ('superseded', 'confirmed', None))

    def test_outcome_first_replay(self):
        engine = self.ledger(authority_cases.TestMergeApply)
        claim, item = self.merge_item(engine)
        job = self.job(item)
        first = saga.apply_authority(engine.conn, job, self.f.clock)
        self.assertEqual(first.status, 'applied')
        self.assertEqual(saga.apply_authority(engine.conn, job, self.f.clock + 1), first)
        with engine.conn:
            engine.conn.execute('UPDATE merge_claims SET head=? WHERE id=?', ('b' * 40, claim)).close()
        self.assertEqual(saga.apply_authority(engine.conn, job, self.f.clock + 2), first)
        self.assertEqual(self.reconcile().confirmed, 1)
        self.assertEqual(self.phase(item), ('resolved', 'confirmed', None))

    def test_authority_call_owns_transaction(self):
        engine = self.ledger(authority_cases.TestMergeApply)
        _, item = self.merge_item(engine)
        before = engine.conn.total_changes
        engine.conn.execute('BEGIN IMMEDIATE').close()
        try:
            self.assertEqual(self.reconcile().confirmed, 1)
            self.assertTrue(engine.conn.in_transaction)
            self.assertEqual(engine.conn.total_changes, before)
        finally:
            engine.conn.rollback()
        self.assertEqual(self.phase(item), ('faulted', 'faulted', 'ValueError'))

    def test_authority_records_unusable_then_retries(self):
        engine = self.ledger(authority_cases.TestMergeApply)
        _, item = self.merge_item(engine)
        job = self.job(item)
        fault = SealUnusable('folder_unwritable', approval_seal.current_chain(engine.project))
        with mock.patch.object(approval_seal, 'reserve', side_effect=fault):
            self.assertEqual(self.reconcile().transient, 1)
        self.assertEqual(self.phase(item), ('applying', 'recorded', 'SealUnusable'))
        self.assertEqual(engine.outcomes(), [])
        self.assertFalse(engine.conn.in_transaction)
        self.assertEqual(self.job(item), job)
        self.assertEqual(self.reconcile().confirmed, 1)
        self.assertEqual(self.phase(item), ('resolved', 'confirmed', None))

    def test_reviewer_absent_offers_one_choice(self):
        engine = self.ledger(authority_cases.TestMergeApply)
        claim = engine.requested()
        pins = self.go_ahead_fixture(engine, claim, reviewer='absent')
        raised = self.raise_go_ahead_fixture(pins, 'reviewer-absent')
        self.assertIsInstance(raised, records.RaiseResult)
        with mock.patch.object(merges, 'operator_go_ahead', wraps=merges.operator_go_ahead) as plain, \
                mock.patch.object(merges, 'operator_go_ahead_without_review',
                                  wraps=merges.operator_go_ahead_without_review) as without:
            for surface in ('page', 'terminal'):
                with self.subTest(surface=surface):
                    before = self.f.snapshot()
                    refused = self.answer_go_ahead_fixture(raised, 'go_ahead', surface=surface)
                    self.assertEqual(refused, records.QueueRefusal('E_QUEUE_INVALID', 'choice_not_allowed'))
                    self.assertEqual(self.f.snapshot(), before)
                    with self.assertRaises(KeyError):
                        self.job(raised.item_id)
            self.assertEqual(self.reconcile().visited, 0)
            plain.assert_not_called()
            without.assert_not_called()
            self.assertEqual(self.answer_go_ahead_fixture(raised, 'go_ahead_without_review')['state'], 'applying')
            self.c.commit()
            self.assertEqual(self.reconcile().confirmed, 1)
            plain.assert_not_called()
            without.assert_called_once()
        self.assertEqual(self.phase(raised.item_id), ('resolved', 'confirmed', None))

        assigned = self.ledger(authority_cases.TestMergeApply)
        assigned.assign_merge_reviewer()
        claim = assigned.requested()
        control = self.raise_go_ahead_fixture(self.go_ahead_fixture(assigned, claim), 'reviewer-assigned')
        self.assertIsInstance(control, records.RaiseResult)
        self.assertEqual(self.answer_go_ahead_fixture(control, 'go_ahead')['state'], 'applying')
        self.c.commit()
        self.assertEqual(self.reconcile().confirmed, 1)
        self.assertEqual(self.phase(control.item_id), ('resolved', 'confirmed', None))

    def test_without_review_needs_new_pins(self):
        engine = self.ledger(authority_cases.TestMergeApply)
        claim = engine.requested()
        eight = self.go_ahead_fixture(engine, claim)
        five = {name: value for name, value in eight.items()
                if name not in {'verification_state', 'blocking_findings', 'reviewer'}}
        raised = self.raise_go_ahead_fixture(eight, 'legacy-pending')
        self.assertIsInstance(raised, records.RaiseResult)
        with mock.patch.object(merges, 'operator_go_ahead', wraps=merges.operator_go_ahead) as plain, \
                mock.patch.object(merges, 'operator_go_ahead_without_review') as without:
            for present in (dict(five, verification_state='pending'),
                            dict(five, blocking_findings=[]),
                            dict(five, verification_state='pending', blocking_findings=[]), five):
                with self.subTest(keys=tuple(present)):
                    self.c.execute('UPDATE queue_items SET pins=? WHERE item_id=?',
                                   (records._json(present), raised.item_id)).close()
                    before = self.f.snapshot()
                    result = self.answer_go_ahead_fixture(raised, 'go_ahead_without_review')
                    self.assertEqual(result, records.QueueRefusal('E_QUEUE_INVALID', 'choice_not_allowed'))
                    self.assertEqual(self.f.snapshot(), before)
                    with self.assertRaises(KeyError):
                        self.job(raised.item_id)
            self.assertEqual(self.reconcile().visited, 0)
            plain.assert_not_called()
            without.assert_not_called()
            result = self.answer_go_ahead_fixture(raised, 'go_ahead')
            self.assertEqual(result['state'], 'applying')
            self.c.commit()
            self.assertEqual(self.reconcile().confirmed, 1)
            plain.assert_called_once()
            without.assert_not_called()
        self.assertEqual(self.phase(raised.item_id), ('resolved', 'confirmed', None))

        fresh = self.ledger(authority_cases.TestMergeApply)
        fresh_claim = fresh.requested()
        control = self.raise_go_ahead_fixture(self.go_ahead_fixture(fresh, fresh_claim), 'new-pending')
        self.assertIsInstance(control, records.RaiseResult)
        answer = self.answer_go_ahead_fixture(control, 'go_ahead_without_review')
        self.assertNotIsInstance(answer, records.QueueRefusal)
        self.assertEqual(answer['state'], 'applying')
        self.assertEqual(self.reconcile().confirmed, 1)
        self.assertEqual(self.phase(control.item_id), ('resolved', 'confirmed', None))

    def test_authority_commit_unknown_then_replays(self):
        engine = self.ledger(authority_cases.TestMergeApply)
        engine_path = engine.conn.execute('PRAGMA database_list').fetchone()[2]
        authority_cases.merge_cases.attach_renderer(engine, engine.project, Path(engine_path))
        _, item = self.merge_item(engine)
        job = self.job(item)
        execute = approvals._execute
        calls = []

        def commit_fault(conn, sql, args=()):
            result = execute(conn, sql, args)
            if sql == 'COMMIT':
                calls.append(sql)
                raise sqlite3.OperationalError('apply COMMIT acknowledgement missing')
            return result

        with mock.patch.object(approvals, '_execute', side_effect=commit_fault):
            self.assertEqual(self.reconcile().transient, 1)
        self.assertEqual(calls, ['COMMIT'])
        self.assertEqual(self.phase(item), ('applying', 'recorded', 'OutcomeUnknown'))
        self.assertEqual(self.job(item), job)
        self.assertEqual(self.reconcile().confirmed, 1)
        self.assertEqual(self.phase(item), ('resolved', 'confirmed', None))

    def test_authority_stop_after_record(self):
        engine = self.ledger(authority_cases.TestWaiverApply)
        _, claim = engine.claim()
        item = self.waive_item(claim.relay_id, 'plan', engine.request(claim)[0], text='retained')
        job = self.job(item)
        with self.c:
            self.c.execute('UPDATE queue_items SET texts=? WHERE item_id=?',
                           ('{"sentence":"changed"}', item)).close()
            self.c.execute('UPDATE queue_answers SET answer=? WHERE item_id=?',
                           ('{"choice":"waive","text":"different"}', item)).close()
        with mock.patch.object(claims, 'apply_waiver', wraps=claims.apply_waiver) as apply:
            self.assertEqual(self.reconcile().confirmed, 1)
            apply.assert_called_once_with(engine.conn, now_ms=self.f.clock,
                **{k: v for k, v in job.call_args.items() if k != 'call'})
        self.assertEqual(self.phase(item), ('resolved', 'confirmed', None))
        self.assertTrue(job.call_args['words'].endswith('\nretained'))

    def test_authority_refusal_lost_before_confirm(self):
        engine = self.ledger(authority_cases.TestWaiverApply)
        for fix in (False, True):
            _, claim = engine.claim(bundle='claim-fixed' if fix else 'claim-lost')
            rows = engine.conn.execute(
                'SELECT * FROM verification_requests WHERE claim_relay_id=?', (claim.relay_id,)).fetchall()
            request, _ = engine.request(claim)
            with engine.conn:
                engine.conn.execute('DELETE FROM verification_requests WHERE claim_relay_id=?',
                                    (claim.relay_id,)).close()
            item = self.waive_item(claim.relay_id, 'plan', request)
            job = self.job(item)
            with mock.patch.object(saga, 'confirm', side_effect=InterruptedError) as confirm:
                with self.assertRaises(InterruptedError):
                    self.reconcile()
                self.assertEqual(confirm.call_args.args[2].code, 'subject-unknown')
            self.assertEqual(self.phase(item), ('applying', 'recorded', None))
            if fix:
                with engine.conn:
                    engine.conn.executemany(
                        'INSERT INTO verification_requests VALUES (?,?,?,?,?,?,?,?,?)', rows).close()
            self.assertEqual(self.job(item), job)
            self.assertEqual(self.reconcile().confirmed, 1)
            self.assertEqual(self.phase(item)[0], 'resolved' if fix else 'refused')

    def test_no_reviewer_sentence_and_waiver(self):
        engine = self.ledger(authority_cases.TestWaiverApply)
        reviewer = authority_cases.REVIEWER
        for request_expected in (False, True):
            state = 'occupied' if request_expected else 'stood-down'
            with engine.conn:
                engine.conn.execute('UPDATE seats SET state=? WHERE id=?',
                                    (state, reviewer.seat_id)).close()
            _, claim = engine.claim(bundle='with-reviewer' if request_expected else 'no-reviewer')
            request, _ = engine.request(claim)
            self.assertEqual(bool(request), request_expected)
            item = self.waive_item(claim.relay_id, 'plan', request)
            self.assertEqual(self.job(item).call_args['expected_request_relay_id'], request)
            self.assertEqual(self.reconcile().confirmed, 1)
            self.assertEqual((self.phase(item)[0], engine.state(claim)), ('resolved', 'waived'))

    def test_waiver_claim_kind_maps_to_kind(self):
        engine = self.ledger(authority_cases.TestWaiverApply)
        for kind in ('plan', 'design'):
            _, claim = engine.claim(kind, bundle=kind)
            item = self.waive_item(claim.relay_id, kind, engine.request(claim)[0])
            with mock.patch.object(claims, 'apply_waiver', wraps=claims.apply_waiver) as apply:
                self.assertEqual(self.reconcile().confirmed, 1)
                self.assertEqual(apply.call_args.kwargs['kind'], kind)
                self.assertNotIn('claim_kind', apply.call_args.kwargs)
            self.assertEqual(engine.state(claim), 'waived')

    def test_principal_at_authority_calls(self):
        engine = self.ledger(authority_cases.TestWaiverApply)
        _, claim = engine.claim()
        item = self.waive_item(claim.relay_id, 'plan', engine.request(claim)[0])
        args = dict(self.job(item).call_args)
        args.pop('call')
        self.assertEqual((args['kind'], args['by_principal'], args['surface']), ('plan', 'operator', 'page'))
        with self.assertRaises(approvals.ApplyRefused) as caught:
            claims.apply_waiver(engine.conn, now_ms=self.f.clock, **dict(args, by_principal=self.page))
        self.assertEqual(caught.exception.code, 'not-operator')
        self.assertEqual(self.reconcile().confirmed, 1)
        self.assertEqual(self.phase(item)[0], 'resolved')

    def test_waiver_words_are_the_label(self):
        without_engine = self.ledger(authority_cases.TestMergeApply)
        merge_claim = without_engine.requested()
        control = self.raise_go_ahead_fixture(
            self.go_ahead_fixture(without_engine, merge_claim), 'without-review-label')
        self.assertIsInstance(control, records.RaiseResult)
        with mock.patch.object(kinds, 'CONTROL_LABELS', {'go_ahead_without_review': 'Go ahead without review'}):
            answer = self.answer_go_ahead_fixture(control, 'go_ahead_without_review', text='ship it')
        self.assertNotIsInstance(answer, records.QueueRefusal)
        self.assertEqual(answer['state'], 'applying')
        self.assertEqual(self.job(control.item_id).call_args['words'], 'Go ahead without review\nship it')
        with mock.patch.object(merges, 'operator_go_ahead_without_review',
                               wraps=merges.operator_go_ahead_without_review) as without:
            self.assertEqual(self.reconcile().confirmed, 1)
        self.assertEqual(without.call_args.kwargs['words'], 'Go ahead without review\nship it')
        self.assertEqual(self.phase(control.item_id), ('resolved', 'confirmed', None))

        engine = self.ledger(authority_cases.TestWaiverApply)
        for kind, text in (('plan', ''), ('design', 'typed by operator')):
            _, claim = engine.claim(kind, bundle=kind)
            with mock.patch.object(kinds, 'CONTROL_LABELS', {'waive': 'Waive this check'}):
                item = self.waive_item(claim.relay_id, kind, engine.request(claim)[0], text=text)
            expected = 'Waive this check' + ('\n' + text if text else '')
            args = dict(self.job(item).call_args)
            self.assertEqual(args['words'], expected)
            self.assertEqual(args['kind'], kind)
            self.assertNotIn('claim_kind', args)
            with mock.patch.object(claims, 'apply_waiver', wraps=claims.apply_waiver) as apply:
                self.assertEqual(self.reconcile().confirmed, 1)
            self.assertEqual(apply.call_args.kwargs['words'], expected)
            self.assertEqual(self.phase(item)[0], 'resolved')

    def test_authority_value_error_is_faulted(self):
        engine = self.ledger(authority_cases.TestMergeApply)
        _, item = self.merge_item(engine)
        job = self.job(item)
        applied = saga.apply_authority(engine.conn, job, self.f.clock)
        self.assertEqual(applied.status, 'applied')
        with mock.patch.object(merges, 'operator_go_ahead', side_effect=approvals.OutcomeUnknown('unknown')):
            self.assertEqual(self.reconcile().transient, 1)
        self.assertEqual(self.phase(item), ('applying', 'recorded', 'OutcomeUnknown'))
        self.assertEqual(saga.apply_authority(engine.conn, job, self.f.clock), applied)
        with self.c:
            self.c.execute('UPDATE queue_answers SET call_args=? WHERE item_id=?',
                           (records._json(dict(job.call_args, target_branch='other')), item)).close()
        with mock.patch.object(kinds, 'ANSWER_FAULTED_TEXTS', {'merge_go_ahead': 'A', 'question': 'Q'}):
            self.assertEqual(self.reconcile().confirmed, 1)
        self.assertEqual(self.phase(item), ('faulted', 'faulted', 'ValueError'))
        self.assertEqual(self.c.execute(
            "SELECT count(*) FROM queue_events WHERE item_id=? AND event_kind='faulted'", (item,)).fetchone(),
            (1,))
        texts, = self.c.execute("SELECT texts FROM queue_items WHERE subkind='answer_faulted'").fetchone()
        self.assertEqual(json.loads(texts), {'sentence': 'A'})
        with mock.patch.object(merges, 'operator_go_ahead') as apply:
            self.assertEqual(self.reconcile().visited, 0)
            apply.assert_not_called()

    def test_authority_faulted_text_by_kind(self):
        engine = self.ledger(authority_cases.TestMergeApply)
        _, item = self.merge_item(engine)
        question = TestQueueApply()
        self.addCleanup(question.doCleanups)
        question.setUp()
        other = question.recorded()
        question.apply(other)
        question.change_draft(other, question.job(other).draft + b'changed')
        with mock.patch.object(kinds, 'ANSWER_FAULTED_TEXTS', {'merge_go_ahead': 'A', 'question': 'Q'}):
            with mock.patch.object(merges, 'operator_go_ahead', side_effect=ValueError):
                self.assertEqual(self.reconcile().confirmed, 1)
            question.reconcile()
        for conn, expected in ((self.c, 'A'), (question.c, 'Q')):
            text, = conn.execute("SELECT texts FROM queue_items WHERE subkind='answer_faulted'").fetchone()
            self.assertEqual(json.loads(text), {'sentence': expected})

    def test_other_kind_is_not_applied(self):
        engine = self.ledger(authority_cases.TestMergeApply)
        _, item = self.merge_item(engine)
        with mock.patch.object(merges, 'operator_go_ahead') as apply:
            other = replace(self.job(item), kind='cross_project_permission')
            self.assertEqual(saga.apply_authority(engine.conn, other, self.f.clock).code, 'ValueError')
            apply.assert_not_called()


class TestCrossProjectSaga(test_api_writer.ProjectWriterFixture):
    def setUp(self):
        super().setUp()
        with closing(store_layout.open_ledger(self.root, P)) as conn:
            records_seal.bind_existing_ledger(self, conn)
        self.writer_port = self.writer_pair()
        self.queue_port = component.PlatformJobPort.over_port(self.writer_port)
        test_records_slips.attach_renderer(self, P, Path(self.writer_port.ledger_file(P)))
        test_api_xproject.SweepTests.seat(self, self.writer_port)
        self.clock = 1700000100000

    def seed(self, first):
        test_api_xproject.SweepTests.add_pending(self, self.writer_port, [Q], first=first)
        return f'relay-{first}'

    def project(self):
        result = api_xproject.xproject_project_pass(
            self.writer_port, P, ServicePrincipal('xproject_transfer'))
        self.assertTrue(result.committed, result)
        return result

    def item_for(self, relay):
        def find(conn):
            rows = records._rows(conn, '''
                SELECT i.item_id, i.revision FROM queue_items i
                JOIN queue_conditions c USING(item_id)
                WHERE i.kind='cross_project_permission' AND i.state='pending'
                AND json_extract(c.condition_key, '$.relay_id')=?
                AND c.closed_at_ms IS NULL
            ''', (relay,))
            self.assertEqual(len(rows), 1, rows)
            result, = rows
            return result
        return self.queue_port.read_catalogue(find)

    def record(self, relay, choice):
        item, revision = self.item_for(relay)
        result = self.queue_port.catalogue(lambda conn: saga.record_answer(
            conn, OperatorPrincipal('page'), item, revision, {'choice': choice},
            'answer-'+item, self.clock, frank_conformed=False, top_seat_address=None))
        self.assertEqual(result['state'], 'applying')
        return item

    def reconcile(self):
        return saga.reconcile_pass(self.queue_port, saga.QueueRuntime(), lambda: self.clock)

    def saved_job(self, item):
        return self.queue_port.read_catalogue(lambda conn: saga.load_apply_job(conn, item))

    def phase(self, item):
        return self.queue_port.read_catalogue(lambda conn: records._one(conn, '''
            SELECT i.state, a.last_reason, a.outcome FROM queue_items i
            JOIN queue_answers a USING(item_id) WHERE i.item_id=?
        ''', (item,)))

    def current(self, relay):
        def read(conn):
            transfer = records._one(conn, 'SELECT state FROM xproject_transfers WHERE relay_id=?',
                                    (relay,))
            decisions = records._rows(conn, 'SELECT choice FROM cross_project_decisions WHERE relay_id=?',
                                     (relay,))
            delivery = records._rows(conn, 'SELECT seat_id FROM xproject_deliveries d '
                                    'JOIN xproject_recipients r USING (relay_id,receiver_project_id)'
                                    ' WHERE d.relay_id=?', (relay,))
            return transfer, decisions, delivery
        return self.writer_port.read(P, read)

    def sender_outcome(self, item):
        key = self.saved_job(item).apply_key
        return self.writer_port.read(P, lambda conn: records._one(conn,
            'SELECT status, receipt_id FROM cross_project_outcomes WHERE apply_key=?', (key,)))

    def test_cross_project_stopped_sender_retries(self):
        relay = self.seed(1)
        self.assertEqual(self.project().raised, 1)
        item = self.record(relay, 'allow_once')
        before = self.saved_job(item)
        self.assertEqual(self.writer_port.request_project_stop(P, 'operator'), 'stopped')
        self.assertEqual(self.reconcile().transient, 1)
        self.assertEqual(self.phase(item), ('applying', 'project_not_served', None))
        self.assertEqual(self.saved_job(item), before)
        self.assertEqual(self.writer_port.request_project_start(P, 'operator'), 'started')
        self.flush(self.writer_port)
        self.assertIn(P, self.writer_port.served_projects())
        self.assertEqual(self.reconcile().confirmed, 1)
        self.assertEqual(self.saved_job(item), before)
        state, _, outcome = self.phase(item)
        self.assertEqual(state, 'resolved')
        self.assertEqual(self.sender_outcome(item), ('applied', json.loads(outcome)['receipt']))
        self.assertEqual(self.current(relay), (('delivered',), [('once',)], [('receiver-seat',)]))

    def apply_before_confirmation(self, item):
        # Run the exact saved call. Do not perform the catalogue confirm step.
        # This leaves phase recorded and models a stop between steps 2 and 3.
        job = self.saved_job(item)
        return api_xproject.xproject_answer(self.writer_port, **job.call_args, now_ms=self.clock)

    def adopt_sender_snapshot(self, job_id):
        # Close all handles before replacing the sender file inside this fixture.
        self.writer_port.close()
        live = store_layout.ledger_path(self.root, P)
        with closing(store_layout.open_ledger(self.root, P)) as source:
            source.execute('PRAGMA wal_checkpoint(TRUNCATE)').close()
            copy = records_seal.adopt_copy(self, source, P, job_id, self.clock)
        with closing(copy):
            replacement = Path(next(path for _, name, path in records._rows(
                copy, 'PRAGMA database_list') if name == 'main'))
            copy.execute('PRAGMA wal_checkpoint(TRUNCATE)').close()
        self.assertEqual(self.root.resolve().parent, Path(self.tmp.name).resolve())
        self.assertFalse(live.with_name(live.name+'-wal').exists())
        self.assertFalse(replacement.with_name(replacement.name+'-wal').exists())
        replacement.replace(live)
        self.writer_port = self.writer()
        test_api_writer.serve_for_test(self.writer_port, Q)
        self.queue_port = component.PlatformJobPort.over_port(self.writer_port)
        self.assertEqual(self.writer_port.read(P, lambda conn: xproject.restore_generation(conn, P)),
                         job_id)

    def test_cross_project_answer_end_to_end(self):
        for index, (choice, accepted, state) in enumerate((
                ('allow_once', 'once', 'delivered'), ('deny', 'deny', 'denied'),
                ('allow_always', 'always', 'delivered')), 1):
            relay = self.seed(index)
            self.assertEqual(self.project().raised, 1)
            item = self.record(relay, choice)
            self.assertEqual(self.reconcile().confirmed, 1)
            self.assertEqual(self.phase(item)[0], 'resolved')
            outcome = json.loads(self.phase(item)[2])
            self.assertEqual(outcome['status'], 'applied')
            self.assertEqual(self.sender_outcome(item), ('applied', outcome['receipt']))
            expected_delivery = [('receiver-seat',)] if state == 'delivered' else []
            expected_decision = [] if accepted == 'always' else [(accepted,)]
            self.assertEqual(self.current(relay), ((state,), expected_decision, expected_delivery))
            if accepted == 'always':
                self.assertEqual(self.writer_port.read(P, lambda conn: xproject.allow_revision(conn, Q)), 1)

        # Remove the standing allow before seeding restore cases. Use the real entry.
        api_xproject.xproject_revoke(self.writer_port, P, Q, 'operator', self.clock,
            surface='page', apply_key='fixture-revoke', expected_allow_revision=1,
            expected_restore_job='')
        relay = self.seed(4)
        self.assertEqual(self.project().raised, 1)
        old_item = self.record(relay, 'allow_once')
        self.adopt_sender_snapshot('without-outcome')
        self.assertIsNone(self.sender_outcome(old_item))
        self.assertEqual(self.reconcile().confirmed, 1)
        self.assertEqual(self.phase(old_item)[0], 'superseded')
        self.assertEqual(json.loads(self.phase(old_item)[2])['stale_pin'], 'source_restored')
        self.assertEqual(self.project().raised, 1)
        self.assertNotEqual(self.item_for(relay)[0], old_item)
        self.assertEqual(self.project().raised, 0)
        fresh = self.record(relay, 'allow_once')
        self.assertEqual(self.reconcile().confirmed, 1)
        self.assertEqual(self.phase(fresh)[0], 'resolved')

        relay = self.seed(5)
        self.assertEqual(self.project().raised, 1)
        item = self.record(relay, 'allow_once')
        parked = self.saved_job(item)
        applied = self.apply_before_confirmation(item)
        self.assertEqual(applied.status, 'applied')
        self.assertEqual(self.phase(item)[0], 'applying')
        self.adopt_sender_snapshot('retained-outcome')
        before = self.writer_port.read(P, lambda conn: tuple(records._rows(
            conn, 'SELECT * FROM '+table+' ORDER BY rowid') for table in
            ('cross_project_decisions', 'xproject_deliveries', 'cross_project_allows')))
        self.assertEqual(self.reconcile().confirmed, 1)
        self.assertEqual(self.saved_job(item), parked)
        self.assertEqual(self.phase(item)[0], 'resolved')
        self.assertEqual(json.loads(self.phase(item)[2])['receipt'], applied.receipt_id)
        self.assertEqual(self.sender_outcome(item), ('applied', applied.receipt_id))
        self.assertEqual(self.project().raised, 0)
        after = self.writer_port.read(P, lambda conn: tuple(records._rows(
            conn, 'SELECT * FROM '+table+' ORDER BY rowid') for table in
            ('cross_project_decisions', 'xproject_deliveries', 'cross_project_allows')))
        self.assertEqual(after, before)


class TestSupersededCondition(unittest.TestCase):
    setUp = TestQueueRecordAnswer.setUp
    view = TestQueueRecordAnswer.view
    answer = TestQueueRecordAnswer.answer

    raiser = ServicePrincipal('authority_service')

    def raise_merge(self, key, *, proposal='proposal', verification='old'):
        result = records.raise_item(self.c, self.raiser,
            records.RaiseRequest('merge_go_ahead', None, P, {'sentence': 'Allow merge'},
                dict(claim_id=proposal, repository_id='repo', pr=1, head='head', target_branch=verification,
                     verification_state='pending', blocking_findings=[], reviewer='assigned'),
                {'proposal_id': proposal}, key),
            20, enabled=frozenset({'pr1', 'pr2'}))
        return result

    def applying_merge(self, *, proposal='proposal'):
        raised = self.raise_merge('raise-' + proposal, proposal=proposal)
        answered = self.answer(self.view(raised.item_id), key='answer-' + proposal,
                               value={'choice': 'go_ahead'})
        self.assertEqual(answered['state'], 'applying')
        self.c.commit()
        return raised

    def clear_merge(self, item_id, *, proposal='proposal'):
        return records.clear_condition(self.c, self.raiser, item_id, 'merge_go_ahead',
                                       None, P, {'proposal_id': proposal}, now_ms=40)

    def close_events(self, item_id):
        return records._rows(self.c, "SELECT revision,state,at_ms FROM queue_events "
                             "WHERE item_id=? AND event_kind='condition_closed'", (item_id,))

    def confirm_stale(self, item_id):
        saga.confirm(self.c, item_id, saga.ApplyResult('stale', None, 'verification', None, None), 30)

    def test_superseded_closes_condition(self):
        original = self.applying_merge()
        with self.c:
            self.confirm_stale(original.item_id)
            self.assertEqual(self.view(original.item_id).state, 'superseded')
            renewed = self.raise_merge('fresh-raise', verification='new')
            self.assertNotEqual(renewed.item_id, original.item_id,
                                'fresh raise must not return the superseded item')
            self.assertEqual(renewed.state, 'pending')
            self.assertEqual(self.close_events(original.item_id), [(3, 'superseded', 30)])
            self.assertEqual(records._one(self.c,
                'SELECT closed_at_ms FROM queue_conditions WHERE item_id=?', (original.item_id,)), (30,))
            self.assertEqual(json.loads(self.view(renewed.item_id).pins),
                             dict(claim_id='proposal', repository_id='repo', pr=1, head='head', target_branch='new',
                              verification_state='pending', blocking_findings=[], reviewer='assigned'))
            self.assertEqual(records._rows(self.c,
                'SELECT revision,state FROM queue_notifications WHERE item_id=? ORDER BY revision',
                (original.item_id,)), [(1, 'pending'), (3, 'pending')])
            self.assertEqual(records._rows(self.c,
                'SELECT revision,state FROM queue_notifications WHERE item_id=?',
                (renewed.item_id,)), [(1, 'pending')])
        self.assert_late_clear_is_inert(original.item_id, renewed.item_id)

    def test_original_raise_replay_unchanged(self):
        original = self.applying_merge()
        self.confirm_stale(original.item_id)
        before, changes = self.f.snapshot(), self.c.total_changes
        self.assertEqual(self.raise_merge('raise-proposal'), replace(original, replayed=True))
        self.assertEqual(self.view(original.item_id).state, 'superseded')
        refused = self.raise_merge('raise-proposal', verification='new')
        self.assertEqual((refused.code, refused.cause_kind), ('E_API_CONFLICT', 'operation_key_reused'))
        self.assertEqual(self.c.total_changes, changes)
        self.assertEqual(self.f.snapshot(), before)

    def assert_late_clear_is_inert(self, original, renewed):
        before, changes = self.f.snapshot(), self.c.total_changes
        self.assertEqual(self.clear_merge(original), records.ClearResult('already_closed'))
        self.assertEqual(self.c.total_changes, changes)
        self.assertEqual(self.f.snapshot(), before)
        self.assertEqual(self.view(renewed).state, 'pending')
        self.assertEqual(records._one(self.c,
            'SELECT closed_at_ms FROM queue_conditions WHERE item_id=?', (renewed,)), (None,))

    def test_late_clear_of_already_closed_item_is_inert(self):
        original = self.applying_merge()
        self.assertEqual(self.clear_merge(original.item_id), records.ClearResult('clear_pending'))
        self.confirm_stale(original.item_id)
        renewed = self.raise_merge('fresh-raise', verification='new')
        self.assertNotEqual(renewed.item_id, original.item_id)
        self.assert_late_clear_is_inert(original.item_id, renewed.item_id)

    def test_other_outcomes_keep_unflagged_condition_open(self):
        for outcome, expected in (('applied', 'resolved'), ('refused', 'refused')):
            with self.subTest(outcome=outcome):
                original = self.applying_merge(proposal=outcome)
                result = (saga.ApplyResult('applied', 'receipt', None, None, None) if outcome == 'applied'
                          else saga.ApplyResult('refused', None, None, 'subject-unknown', None))
                saga.confirm(self.c, original.item_id, result, 30)
                self.assertEqual(self.view(original.item_id).state, expected)
                self.assertEqual(self.close_events(original.item_id), [])
                repeated = self.raise_merge('repeat-' + outcome, proposal=outcome)
                self.assertEqual((repeated.item_id, repeated.state), (original.item_id, expected))
                self.assertEqual(self.clear_merge(original.item_id, proposal=outcome), records.ClearResult('closed'))

    def test_flagged_stale_condition_closes_only_once(self):
        original = self.applying_merge()
        self.assertEqual(self.clear_merge(original.item_id), records.ClearResult('clear_pending'))
        self.confirm_stale(original.item_id)
        self.confirm_stale(original.item_id)
        self.assertEqual(self.close_events(original.item_id), [(3, 'superseded', 30)])


class TestQueueApply(unittest.TestCase):
    view = TestQueueRecordAnswer.view

    def question(self, *, sender=None):
        project = (sender or self.f.sender).project_id
        q = self.f.admit(sender=sender)
        ingest.question_ingest_pass(Port(self.f), [project], self.f.clock)
        item_id = next(row[0] for row in self.f.items() if row[1] == q.relay_id)
        return self.view(item_id)

    def answer(self, item, *, key):
        return saga.record_answer(self.c, self.page, item.item_id, item.revision,
            {'text': 'Answer exactly'}, key, 25, frank_conformed=False,
            top_seat_address='v3.orchestrator-planner')

    def setUp(self):
        TestQueueRecordAnswer.setUp(self)
        self.port = ApplyPort(self)
        self.runtime = saga.QueueRuntime(self.make_context)

    def make_context(self, conn, project, sender, key):
        from relay_engine import submit
        from relay_engine.tests import test_submit as engine
        directory = engine.FakeDirectory()
        directory.resolve = lambda address, origin: replace(engine.SEATS[address], project_id=origin.project_id)
        state = engine.GIT_STATE if project == P else replace(engine.GIT_STATE, repository_id='repo-q')
        return submit.SubmitContext(sender, state, lambda: self.f.clock,
                                     directory, submission_key=key)

    def recorded(self, *, sender=None):
        item = self.question(sender=sender)
        self.answer(item, key='answer-'+item.item_id)
        self.c.commit()
        return item

    def job(self, item):
        return saga.load_apply_job(self.c, item.item_id)

    def apply(self, item):
        job = self.job(item)
        return self.port.callee_ledger(job.project_id, lambda conn: saga.apply_question(conn, job, self.make_context))

    def reconcile(self):
        return saga.reconcile_pass(self.port, self.runtime, lambda: 500)

    def relay_count(self):
        return records._one(self.f.ledger, "SELECT COUNT(*) FROM relays WHERE sender_special='operator'")[0]

    def outcome(self, item):
        return records._one(self.c, 'SELECT state,revision FROM queue_items WHERE item_id=?', (item.item_id,))

    def close_reopen(self):
        team = self.f.sender.team_instance_id
        row = operations._dicts(self.f.ledger, 'SELECT * FROM team_instances WHERE id=?', (team,))[0]
        self.f.ledger.execute('UPDATE team_instances SET closed_at=2 WHERE id=?', (team,)).close()
        row.update(id=team+'-successor', opened_at=3, closed_at=None)
        self.f.ledger.execute('INSERT INTO team_instances ('+','.join(row)+') VALUES ('+','.join('?' for _ in row)+')', tuple(row.values())).close()
        self.f.ledger.commit()

    def change_draft(self, item, data):
        self.c.execute('UPDATE queue_answers SET draft=? WHERE item_id=?', (data, item.item_id)).close()
        self.c.commit()

    def test_question_records_fault_is_transient(self):
        first, second = self.recorded(), self.recorded()
        fault = approvals.RecordsFault('authority.store-reverted')
        admission = queries.operator_admission
        calls = []

        def admit(conn, key, draft):
            calls.append(key)
            if len(calls) == 1:
                raise fault
            return admission(conn, key, draft)

        with mock.patch.object(queries, 'operator_admission', side_effect=admit):
            report = self.reconcile()
        self.assertEqual((report.visited, report.confirmed, report.transient), (2, 1, 1))
        self.assertFalse(approvals.known_unwritten(fault))
        answers = [records._one(self.c, 'SELECT i.state,a.phase,a.last_reason FROM queue_items i '
                                'JOIN queue_answers a USING(item_id) WHERE i.item_id=?', (item.item_id,))
                   for item in (first, second)]
        self.assertCountEqual(answers, [('applying', 'recorded', 'RecordsFault'),
                                        ('resolved', 'confirmed', None)])
        self.assertEqual(records._one(self.c,
            "SELECT COUNT(*) FROM queue_events WHERE event_kind='refused'"), (0,))

    def test_faulted_notice_refused_raise_rolls_back(self):
        from unittest import mock
        item = self.recorded()
        self.apply(item)
        self.change_draft(item, self.job(item).draft + b'changed')
        with mock.patch.object(records, 'raise_item',
                               return_value=records.QueueRefusal('E_QUEUE_STATE', 'project_not_active')):
            with self.assertRaisesRegex(RuntimeError, 'project_not_active'):
                self.reconcile()
        self.assertEqual(records._one(self.c, 'SELECT phase FROM queue_answers WHERE item_id=?',
                                     (item.item_id,)), ('recorded',))
        self.assertEqual(self.outcome(item), ('applying', 2))
        self.assertEqual(records._one(self.c, "SELECT COUNT(*) FROM queue_items WHERE subkind='answer_faulted'"), (0,))

    def test_record_answer_refuses_faulted_notice(self):
        item = self.recorded()
        saga.confirm(self.c, item.item_id,
            saga.ApplyResult('faulted', None, None, 'E-SUBMISSION-KEY-REUSED', None), 500)
        notice_id = records._one(self.c,
            "SELECT item_id FROM queue_items WHERE subkind='answer_faulted'")[0]
        notice = self.view(notice_id)
        self.assertEqual((notice.kind, notice.project_id, notice.state), ('notice', P, 'pending'))
        changes, before = self.c.total_changes, self.f.snapshot()
        result = saga.record_answer(self.c, OperatorPrincipal('page'), notice.item_id,
            notice.revision, {'text': 'Answer exactly'}, 'answer-faulted-notice', 600,
            frank_conformed=False, top_seat_address='v3.orchestrator-planner')
        self.assertIsInstance(result, records.QueueRefusal)
        self.assertEqual((result.code, result.cause_kind), ('E_QUEUE_INVALID', 'surface_not_allowed'))
        self.assertEqual(self.c.total_changes, changes)
        self.assertEqual(self.f.snapshot(), before)

    def test_apply_admits_one_answer(self):
        item = self.recorded()
        result = self.apply(item)
        self.assertEqual(result.status, 'applied')
        self.assertEqual(records._one(self.f.ledger, 'SELECT parent_id,sender_special FROM relays WHERE id=?', (result.receipt,)), (item.source_relay_id, 'operator'))
        from relay_engine import queries
        self.assertTrue(queries.operator_questions(self.f.ledger, P, item.source_handle-1, 1)[0].answered)
        self.assertEqual(records._one(self.f.ledger, "SELECT COUNT(*) FROM seat_activity WHERE seat_id='operator'"), (0,))
        self.assertEqual(self.outcome(item), ('applying', 2))

    def test_crash_after_record(self):
        item = self.recorded()
        draft = self.job(item).draft
        self.assertFalse(self.runtime.ready)
        from relay_engine import submit
        from unittest import mock
        with mock.patch.object(submit, 'submit', wraps=submit.submit) as actual:
            self.reconcile()
        self.assertTrue(self.runtime.ready)
        self.assertEqual(self.outcome(item), ('resolved', 3))
        self.assertEqual(self.relay_count(), 1)
        self.assertEqual(actual.call_args.args[2], draft)

    def test_crash_after_apply(self):
        item = self.recorded()
        first = self.apply(item)
        self.assertEqual(self.outcome(item), ('applying', 2))
        self.reconcile()
        self.assertEqual(self.outcome(item), ('resolved', 3))
        self.assertEqual(self.relay_count(), 1)
        self.assertEqual(json.loads(records._one(self.c, 'SELECT outcome FROM queue_answers')[0])['receipt'], first.receipt)

    @contextmanager
    def raised_engine_error(self, code):
        from relay_engine import errors
        from unittest import mock
        source = 'registered' if code in errors.ERRORS else 'placeholder'
        spec = (errors.ERRORS[code] if source == 'registered' else
                replace(errors.ERRORS['E-ADMISSION-HOOK'], cls='integrity'))
        error = errors.EngineError.__new__(errors.EngineError)
        error.code = code
        error.cause_key = spec.cause_key
        error.remedy_key = spec.remedy_key
        error.cls = spec.cls
        error.params = {}
        with mock.patch.dict(errors.ERRORS, {code: spec}):
            yield error, source

    def test_store_busy_answer_stays_applying(self):
        from relay_engine import submit
        from unittest import mock
        with self.raised_engine_error('E-STORE-BUSY') as (error, source):
            with self.subTest(source=source):
                item = self.recorded()
                actual_submit = submit.submit
                calls = []
                def busy_once(*args, **kwargs):
                    calls.append(args)
                    if len(calls) == 1:
                        raise error
                    return actual_submit(*args, **kwargs)
                with mock.patch.object(submit, 'submit', side_effect=busy_once):
                    self.reconcile()
                    self.assertEqual(self.outcome(item)[0], 'applying')
                    self.assertEqual(records._one(self.c,
                        'SELECT phase,last_reason FROM queue_answers WHERE item_id=?',
                        (item.item_id,)), ('recorded', 'E-STORE-BUSY'))
                    self.assertEqual(self.relay_count(), 0)
                    self.assertEqual(records._one(self.c,
                        "SELECT COUNT(*) FROM queue_events WHERE item_id=? AND event_kind='refused'",
                        (item.item_id,)), (0,))
                    self.reconcile()
                self.assertEqual(self.outcome(item)[0], 'resolved')
                self.assertEqual(self.relay_count(), 1)
                self.assertEqual(len(calls), 2)

    def test_store_busy_retry_settles_by_key(self):
        from relay_engine import queries, submit
        from unittest import mock
        with self.raised_engine_error('E-STORE-BUSY') as (error, source):
            for resend in (False, True):
                with self.subTest(source=source, resend=resend):
                    item = self.recorded()
                    job = self.job(item)
                    before = self.relay_count()
                    with mock.patch.object(submit, 'submit', side_effect=error):
                        self.reconcile()
                    self.assertEqual(self.outcome(item)[0], 'applying')
                    admitted = self.port.callee_ledger(job.project_id, lambda conn:
                        submit.submit(conn, self.make_context(conn, job.project_id,
                            submit.SeatRef('operator', 'operator', 'operator', None, job.project_id),
                            job.apply_key), job.draft))
                    with mock.patch.object(queries, 'operator_admission',
                            **({'return_value': None} if resend else
                               {'wraps': queries.operator_admission})), \
                         mock.patch.object(submit, 'submit', wraps=submit.submit) as actual:
                        self.reconcile()
                    self.assertEqual(actual.call_count, int(resend))
                    self.assertEqual(self.outcome(item)[0], 'resolved')
                    outcome = json.loads(records._one(self.c,
                        'SELECT outcome FROM queue_answers WHERE item_id=?', (item.item_id,))[0])
                    self.assertEqual(outcome['receipt'], admitted.relay_id)
                    self.assertEqual(self.relay_count(), before + 1)
                    self.assertEqual(records._one(self.f.ledger,
                        "SELECT COUNT(*) FROM relays WHERE sender_special='operator' AND submission_key=?",
                        (job.apply_key,)), (1,))

    def test_other_engine_code_still_refused(self):
        from relay_engine import submit
        from unittest import mock
        for code, expected in (('E-ADMISSION-UNKNOWN', 'refused'),
                               ('E-SUBMISSION-KEY-REUSED', 'faulted')):
            with self.raised_engine_error(code) as (error, source):
                with self.subTest(code=code, source=source):
                    item = self.recorded()
                    with mock.patch.object(submit, 'submit', side_effect=error):
                        self.reconcile()
                    self.assertEqual(self.outcome(item)[0], expected)
                    detail = json.loads(records._one(self.c,
                        'SELECT detail FROM queue_events WHERE item_id=? AND event_kind=?',
                        (item.item_id, expected))[0])
                    self.assertEqual(detail['code'], code)
                    with mock.patch.object(submit, 'submit',
                            side_effect=AssertionError('terminal job retried')):
                        changes = self.c.total_changes
                        self.reconcile()
                        self.assertEqual(self.c.total_changes, changes)

    def test_refused_admission_is_final(self):
        from relay_engine import submit
        from unittest import mock
        item = self.recorded()
        self.change_draft(item, b'KIND: SITREP\n')
        self.reconcile()
        self.assertEqual(self.outcome(item)[0], 'refused')
        code = json.loads(records._one(self.c, "SELECT detail FROM queue_events WHERE event_kind='refused'")[0])['code']
        self.assertEqual(code, 'E-FIELD-REQUIRED')
        with mock.patch.object(submit, 'submit', side_effect=AssertionError('terminal job retried')):
            changes = self.c.total_changes
            self.reconcile()
            self.assertEqual(self.c.total_changes, changes)
        other = self.recorded(sender=self.f.other)
        blocker = sqlite3.connect(self.f.path, timeout=0.01)
        blocker.execute('BEGIN IMMEDIATE').close()
        try:
            self.reconcile()
            self.assertEqual(self.outcome(other)[0], 'applying')
            from relay_engine import errors
            reason = records._one(self.c, 'SELECT last_reason FROM queue_answers WHERE item_id=?', (other.item_id,))[0]
            if 'E-STORE-BUSY' in errors.ERRORS:
                self.assertEqual(reason, 'E-STORE-BUSY')
            else:
                self.assertIn('locked', reason)
        finally:
            blocker.rollback();blocker.close()
        self.reconcile()
        self.assertEqual(self.outcome(other)[0], 'resolved')

    def test_answer_to_successor_refused(self):
        item = self.recorded()
        self.close_reopen()
        self.reconcile()
        self.assertEqual(self.outcome(item)[0], 'refused')
        self.assertEqual(self.relay_count(), 0)
        self.assertEqual(json.loads(records._one(self.c, "SELECT detail FROM queue_events WHERE event_kind='refused'")[0])['code'], 'E_QUEUE_STATE answer_unroutable')
        current = self.recorded(sender=self.f.other)
        self.reconcile()
        self.assertEqual(self.outcome(current)[0], 'resolved')
        self.assertEqual(records._one(self.f.ledger, "SELECT seat_id FROM recipients JOIN relays ON relay_id=relays.id WHERE sender_special='operator' AND role='to'"), (self.f.other.seat_id,))

    def test_admitted_answer_survives_close(self):
        item = self.recorded()
        first = self.apply(item)
        self.close_reopen()
        self.reconcile()
        self.assertEqual(self.outcome(item)[0], 'resolved')
        self.assertEqual(self.relay_count(), 1)
        self.assertEqual(json.loads(records._one(self.c, 'SELECT outcome FROM queue_answers')[0])['receipt'], first.receipt)

    def test_faulted_answer_raises_one_notice(self):
        from unittest import mock
        from relay_engine.operator_queue import notifier
        item = self.recorded()
        # The question's own outbox row exists; deliver it before the stopped-answer notice.
        notifier.notify_pass(self.port, lambda argv: None, self.f.clock + 1, notifier='notify-send')
        self.apply(item)
        self.change_draft(item, self.job(item).draft + b'changed')
        self.reconcile()
        rows = operations._dicts(self.c, "SELECT * FROM queue_items WHERE subkind='answer_faulted'")
        self.assertEqual(len(rows), 1)
        notice = rows[0]
        self.assertEqual(self.outcome(item)[0], 'faulted')
        self.assertEqual(notice['project_id'], P)
        self.assertEqual(notice['actor_address'], item.actor_address)
        key = {'project_id': P, 'item_id': item.item_id}
        self.assertEqual(notice['condition_key'], kinds.condition_key('notice', 'answer_faulted', key))
        self.assertEqual(json.loads(notice['condition_key']), key)
        self.assertEqual(json.loads(notice['texts']), {'sentence': kinds.ANSWER_FAULTED_TEXTS['question']})
        self.assertEqual(records._one(self.c, 'SELECT COUNT(*) FROM queue_notifications WHERE item_id=?',
                                     (notice['item_id'],)), (1,))
        calls = []
        notifier.notify_pass(self.port, calls.append, self.f.clock + 2, notifier='notify-send')
        self.assertEqual(calls, [['notify-send', '--', 'p: ' + item.actor_address,
                                kinds.ANSWER_FAULTED_TEXTS['question']]])
        changes = self.c.total_changes
        self.reconcile()
        notifier.notify_pass(self.port, calls.append, self.f.clock + 3, notifier='notify-send')
        self.assertEqual(self.c.total_changes, changes)
        self.assertEqual(len(calls), 1)
        control = self.recorded()
        self.apply(control)
        self.change_draft(control, self.job(control).draft + b'changed')
        with mock.patch.object(kinds, 'RING_SET', kinds.RING_SET - {'notice/answer_faulted'}):
            self.reconcile()
        key = kinds.condition_key('notice', 'answer_faulted', {'project_id': P, 'item_id': control.item_id})
        control_rows = records._rows(self.c, 'SELECT item_id FROM queue_items WHERE condition_key=?', (key,))
        self.assertEqual(len(control_rows), 1)
        count = records._one(self.c, 'SELECT COUNT(*) FROM queue_notifications WHERE item_id=?', control_rows[0])[0]
        self.assertEqual(count, 0)
        with self.assertRaises(AssertionError):
            self.assertEqual(count, 1)

    def test_faulted_notice_shares_confirm_transaction(self):
        from unittest import mock
        item = self.recorded()
        self.apply(item)
        self.change_draft(item, self.job(item).draft + b'changed')
        with mock.patch.object(records, 'raise_item', side_effect=RuntimeError('notice write failed')):
            with self.assertRaisesRegex(RuntimeError, 'notice write failed'):
                self.reconcile()
        self.assertEqual(records._one(self.c, 'SELECT phase FROM queue_answers WHERE item_id=?',
                                     (item.item_id,)), ('recorded',))
        self.assertEqual(self.outcome(item), ('applying', 2))
        self.assertEqual(records._one(self.c, "SELECT COUNT(*) FROM queue_items WHERE subkind='answer_faulted'"), (0,))
        self.assertEqual(records._one(self.c, "SELECT COUNT(*) FROM queue_events WHERE item_id=? AND event_kind='faulted'",
                                     (item.item_id,)), (0,))
        self.reconcile()
        self.assertEqual(self.outcome(item), ('faulted', 3))
        self.assertEqual(records._one(self.c, "SELECT COUNT(*) FROM queue_items WHERE subkind='answer_faulted'"), (1,))
        changes = self.c.total_changes
        self.reconcile()
        self.assertEqual(self.c.total_changes, changes)

    def test_faulted_notice_without_address(self):
        from relay_engine.operator_queue import notifier
        item = self.recorded()
        # E6 keeps the answer route and recorded job intact while removing only the display address.
        self.c.execute('UPDATE queue_items SET actor_address=NULL WHERE item_id=?', (item.item_id,)).close()
        self.c.commit()
        self.assertEqual(self.view(item.item_id).answer_to, item.answer_to)
        notifier.notify_pass(self.port, lambda argv: None, self.f.clock + 1, notifier='notify-send')
        self.apply(item)
        self.change_draft(item, self.job(item).draft + b'changed')
        self.reconcile()
        rows = operations._dicts(self.c, "SELECT * FROM queue_items WHERE subkind='answer_faulted'")
        self.assertEqual(len(rows), 1)
        self.assertIsNone(rows[0]['actor_address'])
        calls = []
        notifier.notify_pass(self.port, calls.append, self.f.clock + 2, notifier='notify-send')
        self.assertEqual(calls, [['notify-send', '--', 'p: console_queue', kinds.ANSWER_FAULTED_TEXTS['question']]])

    def test_admission_with_other_bytes_is_faulted_once(self):
        from relay_engine import queries, submit
        from unittest import mock
        item = self.recorded()
        original = self.apply(item)
        self.assertEqual(self.apply(item).receipt, original.receipt)
        self.change_draft(item, self.job(item).draft+b'changed')
        self.reconcile()
        self.assertEqual(self.outcome(item), ('faulted', 3))
        self.assertEqual(records._one(self.c, 'SELECT phase,last_reason FROM queue_answers'), ('faulted', 'E-SUBMISSION-KEY-REUSED'))
        self.assertEqual(records._one(self.c, "SELECT COUNT(*) FROM queue_events WHERE event_kind='faulted'"), (1,))
        self.assertEqual(self.relay_count(), 1)
        changes = self.c.total_changes
        with mock.patch.object(queries, 'operator_admission', side_effect=AssertionError('fault retried')), mock.patch.object(submit, 'submit', side_effect=AssertionError('fault resubmitted')):
            self.reconcile();self.reconcile()
        self.assertEqual(self.c.total_changes, changes)
        other = self.recorded(sender=self.f.other)
        self.port.unavailable.add(P)
        self.reconcile()
        self.assertEqual(records._one(self.c, 'SELECT phase FROM queue_answers WHERE item_id=?', (other.item_id,)), ('recorded',))
        self.port.unavailable.clear();self.reconcile()
        self.assertEqual(self.outcome(other)[0], 'resolved')

    def test_undo_runs_past_faulted_item(self):
        item = self.recorded()
        notice = records.raise_item(self.c, records.InternalWriter(), records.RaiseRequest('notice', 'seat_registered', P, {'sentence': 'Registered'}, {}, 'seat', 'notice'), 100, enabled=frozenset({'pr3'}))
        self.assertNotIsInstance(notice, records.QueueRefusal)
        changes = self.c.total_changes
        with self.assertRaises(records.UndoBlocked) as caught:
            records.undo_step(self.c, P, 'blocked', now_ms=400)
        self.assertIn(item.item_id, [row.item_id for row in caught.exception.items])
        self.assertEqual(self.c.total_changes, changes)
        saga.confirm(self.c, item.item_id, saga.ApplyResult('faulted', None, None, 'E-SUBMISSION-KEY-REUSED', None), 450)
        records.undo_step(self.c, P, 'undo', now_ms=500)
        self.assertEqual(self.outcome(notice)[0], 'retired')

    def test_faulted_confirm_closes_flagged_condition(self):
        for flagged in (True, False):
            with self.subTest(flagged=flagged):
                item = self.recorded()
                if flagged:
                    records.clear_condition(self.c, records.InternalWriter(), item.item_id, 'question', None, P,
                        json.loads(item.condition_key), now_ms=400)
                result = saga.ApplyResult('faulted', None, None, 'E-SUBMISSION-KEY-REUSED', None)
                saga.confirm(self.c, item.item_id, result, 500)
                self.assertEqual(self.outcome(item)[0], 'faulted')
                self.assertEqual(records._one(self.c, "SELECT COUNT(*) FROM queue_events WHERE item_id=? AND event_kind='condition_closed'", (item.item_id,)), (int(flagged),))
                changes = self.c.total_changes;saga.confirm(self.c, item.item_id, result, 501)
                self.assertEqual(self.c.total_changes, changes)

    def test_reread_in_submit_job(self):
        from relay_engine import queries, submit
        from unittest import mock
        item = self.recorded()
        events = []
        read, write = queries.operator_questions, submit.submit
        def spy_read(conn, *args):
            events.append(('read', conn, self.port.active, len(self.port.sql)))
            return read(conn, *args)
        def spy_submit(conn, *args):
            events.append(('submit', conn, self.port.active, len(self.port.sql)))
            return write(conn, *args)
        with mock.patch.object(queries, 'operator_questions', spy_read), mock.patch.object(submit, 'submit', spy_submit):
            self.reconcile()
        self.assertEqual([e[0] for e in events], ['read', 'submit'])
        self.assertIs(events[0][1], events[1][1])
        self.assertIsNotNone(events[0][2])
        self.assertEqual(events[0][2], events[1][2])
        between = self.port.sql[events[0][3]:events[1][3]]
        self.assertFalse(any(sql.strip().upper().startswith(('COMMIT', 'ROLLBACK')) for sql in between))
        self.assertEqual(self.outcome(item)[0], 'resolved')

    def test_reread_moved_question_refused(self):
        self.f.admit('SITREP');low = self.f.backup('before-question.sqlite3')
        item = self.recorded()
        self.f.restore(low);self.f.admit('SITREP')
        result = self.apply(item)
        self.assertEqual((result.status, result.code), ('refused', 'E_QUEUE_STATE answer_unroutable'))
        self.assertEqual(self.relay_count(), 0)
        current = self.recorded()
        self.assertEqual(self.apply(current).status, 'applied')
        self.assertEqual(self.relay_count(), 1)

    def test_refusal_lost_before_confirm(self):
        for remove_cause in (False, True):
            with self.subTest(remove_cause=remove_cause):
                item = self.recorded()
                valid = self.job(item).draft
                self.change_draft(item, b'KIND: SITREP\n')
                self.assertEqual(self.apply(item).status, 'refused')
                self.assertEqual(records._one(self.c, 'SELECT phase FROM queue_answers WHERE item_id=?', (item.item_id,)), ('recorded',))
                if remove_cause:
                    self.change_draft(item, valid)
                self.reconcile()
                self.assertEqual(self.outcome(item)[0], 'resolved' if remove_cause else 'refused')
                self.assertEqual(self.relay_count(), int(remove_cause))

    def test_callee_owns_transaction(self):
        item = self.recorded();job = self.job(item)
        def call(conn):
            self.assertFalse(conn.in_transaction)
            result = saga.apply_question(conn, job, self.make_context)
            self.assertFalse(conn.in_transaction)
            return result
        self.assertEqual(self.port.callee_ledger(P, call).status, 'applied')
        def prohibited(conn):
            conn.execute('BEGIN IMMEDIATE').close()
            try:
                with self.assertRaises((AssertionError, ValueError)):
                    saga.apply_question(conn, job, self.make_context)
            finally:
                conn.rollback()
        self.port.callee_ledger(P, prohibited)
        self.assertEqual(self.relay_count(), 1)

    def test_confirm_closes_flagged_condition_once(self):
        item = self.recorded()
        records.clear_condition(self.c, records.InternalWriter(), item.item_id, 'question', None, P,
            json.loads(item.condition_key), now_ms=400)
        result = self.apply(item);saga.confirm(self.c, item.item_id, result, 500)
        self.assertEqual(self.outcome(item)[0], 'resolved')
        self.assertIsNotNone(records._one(self.c, 'SELECT closed_at_ms FROM queue_conditions WHERE item_id=?', (item.item_id,))[0])
        self.assertEqual(records._one(self.c, "SELECT COUNT(*) FROM queue_events WHERE item_id=? AND event_kind='condition_closed'", (item.item_id,)), (1,))
        changes = self.c.total_changes;saga.confirm(self.c, item.item_id, result, 501)
        self.assertEqual(self.c.total_changes, changes)

    def test_reconciler_ready_despite_one_unavailable_ledger(self):
        from relay_engine.tests.test_queue_ingest import Q
        a = self.recorded()
        b = self.recorded(sender=self.f.foreign)
        self.port.unavailable.add(Q)
        self.reconcile()
        self.assertTrue(self.runtime.ready)
        self.assertEqual(self.outcome(a)[0], 'resolved')
        self.assertEqual(self.outcome(b)[0], 'applying')
        self.assertEqual(records._one(self.c, 'SELECT last_reason FROM queue_answers WHERE item_id=?', (b.item_id,)), ('ledger_unavailable',))

    def test_confirm_records_internal_writer(self):
        item = self.recorded();self.reconcile()
        self.assertEqual(records._one(self.c, "SELECT principal_kind,principal_id,at_ms FROM queue_events WHERE item_id=? AND event_kind='applied'", (item.item_id,)), ('service', 'console_queue', 500))
        self.assertEqual(records._one(self.c, 'SELECT state,next_attempt_at_ms FROM queue_notifications WHERE item_id=? AND revision=3', (item.item_id,)), ('pending', 500))
