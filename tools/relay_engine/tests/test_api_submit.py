"""Service-owned admission contexts on real project ledgers."""
import dataclasses
import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
import hashlib
import itertools
import json
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

from relay_engine import api_keys, api_sessions, queries, slips, store_evidence, store_layout
from relay_engine import approval_seal, approvals, delivery_state, restore_cancel, submit
from relay_engine import api_platform, api_protocol as p, api_schema, api_submit, api_wire, api_writer
from relay_engine import api_registry, api_definitions as d, api_compose, errors, strings
from relay_engine.tests.writer_support import serve_for_test
from relay_engine.tests.test_submit import draft

P = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'


class SubmitContextTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / 'store'
        self.conn = store_layout.open_ledger(self.root, P, create=True)
        self.addCleanup(self.conn.close)
        self.conn.execute('INSERT INTO projects(id,name,created_at) VALUES (?,?,1)',
                          (P, 'project')).close()
        self.conn.execute("INSERT INTO team_instances(id,project_id,name,level,opened_at,opened_by)"
                          " VALUES ('team',?,'platform','pair',1,'operator')", (P,)).close()
        self.conn.execute("INSERT INTO seats(id,team_instance_id,role,state)"
                          " VALUES ('seat','team','implementer','vacant')").close()
        api_keys.issue_occupant_key(self.conn, 'seat', 1000)
        session_id = queries.record_session_step(self.conn, 'host-session', 'codex', 'seat', 2000)
        self.conn.commit()
        self.binding = api_sessions.current_binding(self.conn, session_id)
        self.sender = submit.SeatRef('seat', 'platform.implementer', 'implementer', 'team', P)

    def service(self, port=None, clock=lambda: 7890):
        from relay_engine.api_submit import ServiceContext
        return ServiceContext(port, clock, str(self.root))

    def test_submit_context_installs_authority_hook(self):
        service = self.service()
        def check(conn):
            api_sessions.require_current_binding(conn, self.binding)
        ctx = service.submit_context(self.conn, P, self.sender, 'submission', sender_check=check)
        self.assertIs(ctx.after_admit, slips.on_admitted)
        self.assertEqual(ctx.after_admit_writes, slips.AFTER_ADMIT_WRITES)
        self.assertEqual(ctx.after_admit_reads_denied, slips.AFTER_ADMIT_READS_DENIED)
        self.assertIs(ctx.sender_check, check)
        self.assertIs(ctx.after_rollback, slips.after_rollback)
        self.assertIs(ctx.directory.conn, self.conn)
        self.assertEqual(ctx.directory.project_id, P)
        self.assertEqual(ctx.directory.resolve('platform.implementer', self.sender), self.sender)

    def test_serving_never_builds_store_none(self):
        service = self.service()
        def assert_evidence():
            ctx = service.submit_context(self.conn, P, self.sender, 'submission')
            self.assertIsInstance(ctx.store, store_evidence.LedgerEvidence)
            self.assertIs(ctx.store.conn, self.conn)
            self.assertEqual(ctx.store.root, self.root)
            self.assertEqual(ctx.store.project_id, P)
            self.assertEqual(ctx.store.capture,
                store_evidence.Capture('snapshot', 'host-observed', 'seat', None, None))
            return ctx
        for key in ('first', 'second'):
            with self.subTest(use=key):
                ctx = assert_evidence()
                digest = ctx.store.put(key.encode())
                self.assertEqual(ctx.store.get(digest), key.encode())
        self.assertEqual(self.conn.execute(
            'SELECT DISTINCT party_seat_id,source,captured_by FROM evidence_captures').fetchall(),
            [('seat', 'snapshot', 'host-observed')])
        operator = submit.SeatRef('operator', 'operator', 'operator', None, P)
        operator_ctx = service.submit_context(self.conn, P, operator, 'operator-submission')
        self.assertEqual(operator_ctx.store.capture,
            store_evidence.Capture('snapshot', 'host-observed', None, 'operator', None))
        operator_ctx.store.put(b'operator evidence')
        self.assertEqual(self.conn.execute(
            "SELECT party_seat_id,party_special FROM evidence_captures"
            " WHERE party_special='operator'").fetchall(), [(None, 'operator')])
        with patch('relay_engine.api_submit.LedgerEvidence', return_value=None):
            with self.assertRaises(AssertionError):
                assert_evidence()

    def test_submit_context_uses_service_clock_and_no_git_state(self):
        ticks = iter((7890, 7891))
        clock = lambda: next(ticks)
        service = self.service(clock=clock)
        ctx = service.submit_context(self.conn, P, self.sender, 'submission')
        self.assertIs(ctx.now_ms, clock)
        self.assertEqual((ctx.now_ms(), ctx.now_ms()), (7890, 7891))
        self.assertIsNone(ctx.git_state)
        self.assertEqual(ctx.sender, self.sender)
        self.assertEqual(ctx.submission_key, 'submission')

    def test_sender_ref_from_binding(self):
        from relay_engine.api_submit import sender_ref
        self.assertEqual(sender_ref(self.conn, self.binding),
            submit.SeatRef('seat', 'platform.implementer', 'implementer', 'team', P))
        self.conn.execute("UPDATE team_instances SET name='renamed' WHERE id='team'").close()
        self.assertEqual(sender_ref(self.conn, self.binding),
            submit.SeatRef('seat', 'renamed.implementer', 'implementer', 'team', P))

    def test_service_context_reads_the_port_each_use(self):
        class RecordingPort:
            def __init__(self):
                self.version = 1
                self.calls = []
            def store_id(self):
                self.calls.append(('store_id', self.version))
                return 'store-' + str(self.version)
            def ledger_file(self, project_id):
                self.calls.append(('ledger_file', project_id, self.version))
                return '/ledger-' + str(self.version)
        port = RecordingPort()
        service = self.service(port=port)
        fields = dataclasses.fields(service)
        self.assertEqual([field.name for field in fields],
                         ['port', 'clock', 'store_root', 'delivery_store_id'])
        self.assertTrue(fields[-1].kw_only)
        self.assertIsNone(service.delivery_store_id)
        with self.assertRaises(dataclasses.FrozenInstanceError):
            service.port = None
        observed = []
        for version in (1, 2):
            port.version = version
            service.submit_context(self.conn, P, self.sender, 'submission')
            observed.append((service.port.store_id(), service.port.ledger_file(P)))
        self.assertEqual(observed, [('store-1', '/ledger-1'), ('store-2', '/ledger-2')])
        self.assertEqual(port.calls, [('store_id', 1), ('ledger_file', P, 1),
                                      ('store_id', 2), ('ledger_file', P, 2)])


class SubmitServiceTests(unittest.TestCase):
    _assign_reviewer_in_setup = True

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / 'store'
        catalogue_conn = store_layout.open_catalogue(self.root, kind='isolated')
        catalogue_conn.close()
        self.tick = itertools.count(10000)
        self.keys = {}
        conn = store_layout.open_ledger(self.root, P, create=True)
        try:
            conn.execute('INSERT INTO projects(id,name,created_at) VALUES (?,?,1)', (P, 'project')).close()
            conn.execute('INSERT INTO repositories(id,project_id,name) VALUES (?,?,?)',
                ('platform-repository', P, 'platform-fixture')).close()
            for team, name in [('team', 'platform'), ('root-team', 'v3')]:
                conn.execute("INSERT INTO team_instances(id,project_id,name,level,opened_at,opened_by)"
                    " VALUES (?,?,?,'pair',1,'operator')", (team, P, name)).close()
            for role in ('planner', 'implementer', 'reviewer', 'orchestrator-planner'):
                team = 'root-team' if role == 'orchestrator-planner' else 'team'
                conn.execute("INSERT INTO seats(id,team_instance_id,role,state) VALUES (?,?,?,'vacant')",
                    (role, team, role)).close()
                self.keys[role] = api_keys.issue_occupant_key(conn, role, next(self.tick))
            conn.commit()
            self.approval_service = self.seal_for_ledger(conn, self.root)
            if self._assign_reviewer_in_setup:
                from relay_engine import claims
                with approval_seal.install(self.approval_service):
                    claims.assign_reviewer(conn, 'team', 'reviewer', 'operator', next(self.tick), surface='page')
        finally:
            conn.close()
        with closing(store_layout.open_catalogue(self.root)) as catalogue, catalogue:
            store_layout.reserve_project(catalogue, P, 'project', 1)
            store_layout.activate_project(catalogue, P)
            for key_id, _secret in self.keys.values():
                store_layout.add_key_route(catalogue, key_id, P, next(self.tick))
        self.build = api_platform.build_platform()
        self.registry = self.build.registry
        self.phase = None
        self.writer = api_writer.StoreWriter(self.root, runtime_instance_id='test',
            phase_hook=lambda name: self.phase(name) if self.phase else None)
        self.writer.start()
        self.addCleanup(self.writer.close)
        serve_for_test(self.writer, P)
        from relay_engine.api_submit import ServiceContext
        self.context = ServiceContext(self.writer, lambda: next(self.tick), str(self.root),
                                      delivery_store_id=self.writer.store_id())
        owner_ports = {owner: factory(self.context)
                       for owner, factory in self.build.composition.port_factories.items()}
        self.ports = {op: owner_ports[owner] for op, owner in self.build.composition.owners.items()}
        artifact = api_schema.export_schema(self.registry, '3.0')
        self.runtime = p.RuntimeContext('scratch-store', 'isolated', 'test', '3.0.0',
                                       'a' * 64, True, {'3.0': artifact})
        # Cross-module fixtures call this setup without inheriting its methods.
        self.states = {role: SubmitServiceTests.sign_in(self, role, role) for role in self.keys}

    def sign_in(self, role, host_session_id):
        key_id, secret = self.keys[role]
        connected = p.dispatch_api(p.initial_connection_state(), api_wire.ApiRequest('1',
            'protocol.connect', {'supported': {'min': '3.0', 'max': '3.0'}}),
            self.runtime, self.registry, self.ports)
        signed = p.dispatch_api(connected.state, api_wire.ApiRequest('2', 'session.sign-in',
            dict(key_id=key_id, key_secret=secret, host='codex', host_session_id=host_session_id,
                 operation_key=host_session_id)), self.runtime, self.registry, self.ports)
        self.assertIn('result', signed.response, signed.response)
        return signed.state

    def rows(self, sql, args=()):
        conn = store_layout.open_ledger(self.root, P)
        try:
            return conn.execute(sql, args).fetchall()
        finally:
            conn.close()

    def seal_for_ledger(self, conn, root):
        service = approval_seal.SealService(
            root / 'test-seal', runtime_instance_id=str(uuid4()),
            clock_ms=lambda: next(self.tick), report=lambda _report: None,
        )
        conn.execute('BEGIN IMMEDIATE').close()
        chain = approvals.mint_chain(conn, P, predecessor=None, job_id=None)
        conn.commit()
        with open(store_layout.ledger_path(root, P), 'rb') as ledger:
            service.set_current(P, chain, ledger_fd=ledger.fileno(), expected=None, bind='first')
        return service

    def call(self, data=None, key='submission', role='planner', state=None):
        data = draft(to='platform.implementer') if data is None else data
        state = self.states[role] if state is None else state
        result = p.dispatch_api(state, api_wire.ApiRequest(str(state.last_request_id + 1),
            'relay.submit', {'draft_base64': base64.b64encode(data).decode(), 'submission_key': key}),
            self.runtime, self.registry, self.ports)
        self.states[role] = result.state
        return result

    def admitted(self, result):
        self.assertIn('result', result.response, result.response)
        value = result.response['result']
        row = self.rows('SELECT id,handle,created_at FROM relays WHERE id=?', (value['relay_id'],))[0]
        receipt = {key: val for key, val in value.items() if key != 'slip'}
        self.assertEqual(receipt, {'relay_id': row[0], 'handle': str(row[1]), 'created_at': str(row[2])})
        if 'slip' in value:
            self.assertEqual(self.rows('SELECT kind,needs FROM relays WHERE id=?', (row[0],)),
                             [('IMPL', 'act')])
        return value

    def report_grant_draft(self, plan_file=None, *, delegated_lineage=False):
        # The caller may submit or refuse more relays after creating the grant.
        self.enterContext(approval_seal.install(self.approval_service))
        if plan_file is None:
            plan_file = Path(self.tmp.name) / 'report-parent-plan.md'
        plan_file.write_bytes(b'report parent plan\n')
        ref = 'file:' + str(plan_file)
        delegation = None
        if delegated_lineage:
            delegation = self.admitted(self.call(draft(kind='PLAN', to='platform.planner',
                cc='platform.implementer', needs='act'), 'delegate', 'orchestrator-planner'))['relay_id']
        plan = self.admitted(self.call(draft(kind='PLAN', to='platform.implementer',
            needs='review', refs=(ref,), parent=delegation), 'report-plan'))
        review = self.admitted(self.call(draft(kind='PLAN-REVIEW', to='platform.planner',
            parent=plan['relay_id'], verdict='approve', refs=(ref,), cc='v3.orchestrator-planner'),
            'report-plan-review', 'implementer'))
        grant_data = draft(kind='IMPL', needs='act', to='platform.implementer',
                           parent=review['relay_id'])
        return grant_data.replace(b'\n\n', b'\nREPO: platform-fixture\n\n', 1)

    def report_grant(self):
        grant_data = self.report_grant_draft()
        grant = self.admitted(self.call(grant_data, 'report-grant', 'orchestrator-planner'))
        self.assertEqual(self.rows(
            'SELECT seat_id,repository_id FROM slips WHERE kind=? AND issued_in=?',
            ('implement', grant['relay_id'])), [('implementer', 'platform-repository')])
        return grant, grant_data

    def issued_live_outcome(self, relay_id):
        [(slip_id, handle)] = self.rows(
            "SELECT s.id,s.handle FROM slips s JOIN slip_events e ON e.slip_id=s.id"
            " AND e.revision=1 AND e.event='issue' WHERE s.issued_in=?", (relay_id,))
        return {'kind': 'live', 'slip_id': slip_id, 'handle': str(handle)}

    def test_submit_reports_live_slip(self):
        with patch.object(slips, 'issuance_outcome', create=True) as read:
            result, _ = self.report_grant()
        read.assert_not_called()
        self.assertEqual(result.get('slip'), self.issued_live_outcome(result['relay_id']))

    def test_submit_answer_survives_wake_failure(self):
        grant_data = self.report_grant_draft()
        store_id = self.writer.store_id()
        role = 'orchestrator-planner'

        def catalogue_read_after_commit():
            [(count,)] = self.rows("SELECT count(*) FROM relays WHERE kind='IMPL'")
            self.assertEqual(count, 1, 'injected store ID failure must be post-commit')
            raise api_writer.WriterUnavailable('stopped')

        with patch.object(self.writer, 'store_id', side_effect=catalogue_read_after_commit) as read:
            first_answer = self.call(grant_data, 'wake-failure', role)
            self.assertEqual(self.rows("SELECT count(*) FROM relays WHERE kind='IMPL'"), [(1,)])
            first = self.admitted(first_answer)
            read.assert_not_called()
        self.assertEqual(first['slip'], self.issued_live_outcome(first['relay_id']))

        with patch.object(delivery_state, 'notify_admitted', side_effect=RuntimeError('wake failed')) as wake:
            retry = self.admitted(self.call(grant_data, 'wake-failure', role))
            wake.assert_called_once_with(store_id, P)
        self.assertEqual(retry, first)
        self.assertEqual(self.rows("SELECT count(*) FROM relays WHERE kind='IMPL'"), [(1,)])

    def test_local_grant_real_counter_behind_refuses_and_preserves_mark(self):
        data = self.report_grant_draft()
        seal = self.approval_service
        chain = seal.current_chain(P)
        number = seal.counter_head(P, chain) + 1
        with closing(store_layout.open_ledger(self.root, P)) as conn:
            conn.execute('BEGIN IMMEDIATE').close()
            conn.execute("INSERT INTO authority_events VALUES (?, ?, ?, 'void', '{}', 42)",
                         (P, chain, number)).close()
            conn.commit()

        def snapshot():
            return (
                self.rows('SELECT * FROM authority_events ORDER BY project_id,chain_id,number'),
                self.rows('SELECT * FROM relays ORDER BY handle'),
                self.rows('SELECT * FROM recipients ORDER BY rowid'),
                self.rows('SELECT * FROM slips ORDER BY handle'),
                self.rows('SELECT * FROM slip_events ORDER BY slip_id,revision'),
            )

        before = snapshot()
        mark = seal.folder._item(P, chain, '.broken')
        self.assertFalse(mark.exists())
        first = self.call(data, 'counter-behind-first', 'orchestrator-planner').response
        first_mark = mark.read_bytes()
        self.assertEqual(json.loads(first_mark)['mark']['cause'], 'counter_behind')
        self.assertEqual(snapshot(), before)
        self.assertNotIn('result', first)
        self.assertEqual(first['error']['code'], 'E_API_ADMISSION', first)
        self.assertEqual(first['error']['cause'],
                         {'kind': 'command', 'engine_code': 'E-AUTHORITY-STORE-REVERTED'})

        second = self.call(data, 'counter-behind-second', 'orchestrator-planner').response
        self.assertNotIn('result', second)
        self.assertEqual(second['error']['code'], 'E_API_ADMISSION', second)
        self.assertEqual(second['error']['cause'], first['error']['cause'])
        self.assertEqual(mark.read_bytes(), first_mark)
        self.assertEqual(snapshot(), before)
        self.assertEqual(self.rows('SELECT code FROM refusals ORDER BY id'),
                         [('E-AUTHORITY-STORE-REVERTED',)] * 2)

    def test_submit_reports_no_slip_with_reason(self):
        seat = slips._seat
        issuer = slips._issuer

        def target_not_implementer(conn, seat_id):
            row = seat(conn, seat_id)
            return (*row[:2], 'planner', *row[3:]) if seat_id == 'implementer' else row

        cases = (
            ('target', patch.object(slips, '_seat', side_effect=target_not_implementer),
             {'reason': "the one TO seat is not an Implementer in the sender's project"}),
            ('lineage', patch.object(slips, '_evidence',
                                    return_value=('lineage-incomplete', {}, None)),
             {'reason': 'the lineage evidence failed', 'code': 'lineage-incomplete'}),
            ('principal', patch.object(slips, '_open_principal', return_value=False),
             {'reason': 'the issuer has no open principal'}),
            ('repository', patch.object(submit, '_repository', return_value=None),
             {'reason': 'the repository is not in the project'}),
        )
        for case, isolation, expected in cases:
            with self.subTest(case=case):
                data = self.report_grant_draft()
                with isolation:
                    result = self.admitted(self.call(data, 'no-slip-' + case, 'orchestrator-planner'))
                    self.assertEqual(self.rows('SELECT id FROM slips WHERE issued_in=?',
                                               (result['relay_id'],)), [])
                    self.assertEqual(result.get('slip'), dict(kind='none', **expected))
            self.doCleanups()
            self.setUp()

        def pair_for_filing(conn, principal, target):
            return 'pair' if principal == 'orchestrator-planner' else issuer(conn, principal, target)

        data = self.report_grant_draft()
        with (patch.object(slips, '_evidence', return_value=(None, {}, None)),
              patch.object(slips, '_issuer', side_effect=pair_for_filing),
              patch.object(slips, '_open_delegation', return_value=False)):
            result = self.admitted(self.call(data, 'no-slip-delegation', 'orchestrator-planner'))
        self.assertEqual(self.rows('SELECT id FROM slips WHERE issued_in=?', (result['relay_id'],)), [])
        self.assertEqual(result.get('slip'),
                         {'kind': 'none', 'reason': 'a pair grant has no open delegation'})

    def test_submit_reports_restore_hold_in_isolation(self):
        data = self.report_grant_draft()
        with closing(store_layout.open_ledger(self.root, P)) as conn:
            restore_cancel.cancel_all(conn, P, 'test-restore-hold', next(self.tick))
        result = self.admitted(self.call(data, 'no-slip-hold', 'orchestrator-planner'))
        self.assertEqual(self.rows('SELECT id FROM slips WHERE issued_in=?', (result['relay_id'],)), [])
        self.assertEqual(result.get('slip'), {'kind': 'none', 'reason': 'a restore hold refused it'})

    def test_slip_outcome_does_not_change_issuance(self):
        def exercise(plan_file, *, report_outcome):
            # Keep real UUID generation but make its random counter reproducible, so the
            # parent references, exact draft bytes and stored hashes can be compared too.
            ids = itertools.count(1 << 32)
            records_clock = itertools.count(20000)
            with (patch.object(submit, 'secrets', SimpleNamespace(randbits=lambda _n: next(ids))),
                  patch.object(approvals, '_at_ms', side_effect=lambda: next(records_clock))):
                data = self.report_grant_draft(plan_file, delegated_lineage=True)
                [(authority_baseline,)] = self.rows('SELECT max(number) FROM authority_events')
                receipts = []
                for role, key in (('orchestrator-planner', 'first-issue'),
                                  ('planner', 'superseding-issue')):
                    if report_outcome:
                        result = self.admitted(self.call(data, key, role))
                        self.assertEqual(result.pop('slip'), self.issued_live_outcome(result['relay_id']))
                    else:
                        args = {'draft_base64': base64.b64encode(data).decode(), 'submission_key': key}
                        binding = self.states[role].binding
                        job = api_submit._SubmitJob(self.context, args, binding)
                        result = self.writer.submit_callee(P, job)
                        self.assertNotIn('slip', result)
                    receipts.append(result)
            self.assertEqual(self.rows('SELECT issuer_seat_id,state,revision FROM slips ORDER BY handle'),
                             [('orchestrator-planner', 'ended', 2), ('planner', 'live', 1)])
            events = self.rows(
                'SELECT number,kind,payload,at_ms FROM authority_events WHERE number>? ORDER BY number',
                (authority_baseline,))
            self.assertEqual([event[1] for event in events].count('slip-issued'), 2)
            return data, receipts, [
                self.rows('SELECT * FROM slips ORDER BY handle'),
                self.rows('SELECT * FROM slip_events ORDER BY slip_id,revision'),
                self.rows('SELECT * FROM approvals ORDER BY request_relay_id,approver_seat_id'),
                events,
                self.rows("SELECT * FROM relays WHERE submission_key IN ('first-issue','superseding-issue')"
                          ' ORDER BY handle'),
            ]

        with tempfile.TemporaryDirectory() as shared:
            plan_file = Path(shared) / 'plan.md'
            without = exercise(plan_file, report_outcome=False)
            self.doCleanups()
            self.setUp()
            with_outcome = exercise(plan_file, report_outcome=True)
        self.assertEqual(with_outcome, without)

    def test_local_no_slip_replay_reports_not_reported(self):
        data = self.report_grant_draft()
        with patch.object(slips, '_open_principal', return_value=False):
            first = self.admitted(self.call(data, 'local-none-replay', 'orchestrator-planner'))
        retry = self.admitted(self.call(data, 'local-none-replay', 'orchestrator-planner'))
        self.assertEqual(first.pop('slip'), {'kind': 'none', 'reason': 'the issuer has no open principal'})
        self.assertEqual(retry.pop('slip'), {'kind': 'none', 'reason': 'not-reported'})
        self.assertEqual(retry, first)

    def test_local_declared_read_refusal_keeps_replay_success(self):
        first, data = self.report_grant()
        with (patch.object(self.writer, 'read_declared', side_effect=api_writer.WriterUnavailable('stopped')) as read,
              patch.object(slips, 'issuance_outcome') as issuance):
            retry = self.admitted(self.call(data, 'report-grant', 'orchestrator-planner'))
        read.assert_called_once()
        issuance.assert_not_called()
        self.assertEqual(retry, dict(first, slip={'kind': 'unread'}))

    def test_exact_key_retry_reports_issuance(self):
        first, data = self.report_grant()
        original = self.issued_live_outcome(first['relay_id'])
        queries = (
            'SELECT * FROM slips ORDER BY id',
            'SELECT * FROM slip_events ORDER BY slip_id, revision',
            'SELECT * FROM approvals ORDER BY id',
            'SELECT * FROM authority_events ORDER BY chain_id, number',
            'SELECT * FROM relays ORDER BY id',
        )
        submit_local = submit.submit
        replay_local = submit._replay
        read_declared = self.writer.read_declared
        issuance = getattr(slips, 'issuance_outcome', None)

        def checked_retry(*, miss_before_lock=False, state=None):
            trace = []

            def replay(conn, ctx, data, *, before_lock):
                trace.append(('replay', before_lock, conn.in_transaction))
                if before_lock and miss_before_lock:
                    # Inject a pre-lock miss to exercise the real under-lock replay.
                    return None
                return replay_local(conn, ctx, data, before_lock=before_lock)

            def submit_once(conn, ctx, data):
                receipt = submit_local(conn, ctx, data)
                trace.append(('returned', receipt.relay_id, conn.in_transaction))
                return receipt

            def declared(declaration, fn):
                trace.append(('declared', declaration.catalogue, dict(declaration.ledgers)))
                return read_declared(declaration, fn)

            def read_outcome(conn, relay_id):
                trace.append(('read', relay_id, conn.in_transaction))
                return issuance(conn, relay_id) if issuance is not None else original

            with (patch.object(submit, '_replay', side_effect=replay),
                  patch.object(submit, 'submit', side_effect=submit_once),
                  patch.object(self.writer, 'read_declared', side_effect=declared),
                  patch.object(slips, 'issuance_outcome', side_effect=read_outcome, create=True)):
                result = self.admitted(self.call(data, 'report-grant', 'orchestrator-planner',
                                                 state=state))
            expected = [('replay', True, True)]
            if miss_before_lock:
                expected.append(('replay', False, True))
            expected.extend([
                ('returned', first['relay_id'], False),
                ('declared', None, {P: 'read'}),
                ('read', first['relay_id'], True),
            ])
            return result, trace, expected

        old_state = self.states['orchestrator-planner']
        before = [self.rows(query) for query in queries]
        retry = checked_retry()
        new_state = self.sign_in('orchestrator-planner', 'fresh-retry-window')
        self.assertNotEqual(old_state.binding, new_state.binding)
        new_session_retry = checked_retry(miss_before_lock=True, state=new_state)
        self.assertEqual([self.rows(query) for query in queries], before)

        with closing(store_layout.open_ledger(self.root, P)) as conn:
            answer = slips.revoke(conn, original['slip_id'], 'orchestrator-planner',
                                  'test revocation', next(self.tick))
        self.assertEqual(answer.outcome, 'allow')
        self.assertEqual(self.rows('SELECT state,revision FROM slips WHERE id=?',
                                   (original['slip_id'],)), [('revoked', 2)])
        revoked = [self.rows(query) for query in queries]
        revoked_retry = checked_retry()
        self.assertEqual([self.rows(query) for query in queries], revoked)
        for result, trace, expected in (retry, new_session_retry, revoked_retry):
            self.assertEqual(result['relay_id'], first['relay_id'])
            self.assertEqual(result.get('slip'), original)
            self.assertEqual(trace, expected)

    def test_outcome_read_failure_keeps_replay_success(self):
        first, data = self.report_grant()
        with patch.object(slips, 'issuance_outcome', create=True,
                          side_effect=OSError('test-only outcome read refused')):
            retry = self.admitted(self.call(data, 'report-grant', 'orchestrator-planner'))
        self.assertEqual(retry['relay_id'], first['relay_id'])
        self.assertEqual(retry.get('slip'), {'kind': 'unread'})
        self.assertEqual(self.rows('SELECT count(*) FROM slips WHERE issued_in=?',
                                   (first['relay_id'],)), [(1,)])

    def test_recovered_local_success_reports_outcome_without_read(self):
        data = self.report_grant_draft()
        execute = approvals._execute
        raised = []

        def commit_then_report_error(conn, sql, *args, **kwargs):
            result = execute(conn, sql, *args, **kwargs)
            if sql == 'COMMIT' and not raised:
                raised.append(sql)
                raise OSError('test-only commit result lost')
            return result

        with (patch.object(approvals, '_execute', side_effect=commit_then_report_error),
              patch.object(slips, 'issuance_outcome', create=True) as read):
            result = self.admitted(self.call(data, 'local-recovered', 'orchestrator-planner'))
        self.assertEqual(raised, ['COMMIT'])
        read.assert_not_called()
        self.assertEqual(result.get('slip'), self.issued_live_outcome(result['relay_id']))

    def test_recovered_local_no_slip_keeps_first_reason(self):
        data = self.report_grant_draft()
        execute = approvals._execute
        raised = []

        def commit_then_report_error(conn, sql, *args, **kwargs):
            result = execute(conn, sql, *args, **kwargs)
            if sql == 'COMMIT' and not raised:
                raised.append(sql)
                raise OSError('test-only commit result lost')
            return result

        with (patch.object(approvals, '_execute', side_effect=commit_then_report_error),
              patch.object(slips, '_open_principal', return_value=False),
              patch.object(slips, 'issuance_outcome', create=True) as read):
            result = self.admitted(self.call(data, 'local-no-slip-recovered',
                                             'orchestrator-planner'))
        self.assertEqual(raised, ['COMMIT'])
        read.assert_not_called()
        self.assertEqual(self.rows('SELECT id FROM slips WHERE issued_in=?', (result['relay_id'],)), [])
        self.assertEqual(result.get('slip'),
                         {'kind': 'none', 'reason': 'the issuer has no open principal'})

    def test_unconfirmed_local_recovery_does_not_report_slip(self):
        data = self.report_grant_draft()
        execute = approvals._execute
        raised = []

        def commit_then_report_error(conn, sql, *args, **kwargs):
            result = execute(conn, sql, *args, **kwargs)
            if sql == 'COMMIT' and not raised:
                raised.append(sql)
                raise OSError('test-only commit result lost')
            return result

        with (patch.object(approvals, '_execute', side_effect=commit_then_report_error),
              patch.object(approvals, 'resolve_commit_raised',
                           side_effect=OSError('test-only approval settlement unavailable')) as resolve,
              patch.object(slips, 'issuance_outcome', create=True) as read):
            reply = self.call(data, 'local-unconfirmed', 'orchestrator-planner').response
        self.assertEqual(raised, ['COMMIT'])
        resolve.assert_called_once()
        read.assert_not_called()
        self.assertNotIn('result', reply)
        self.assertEqual(reply['error']['cause']['kind'], 'admission_unknown')
        self.assertNotIn('slip', reply['error'])

    def test_non_issuing_relay_has_no_slip_field(self):
        ordinary = self.admitted(self.call(key='non-issuing-sitrep'))
        note = self.admitted(self.call(draft(kind='IMPL', needs='none',
            to='platform.implementer', bundle='non-issuing-note'), 'non-issuing-impl'))
        for result in (ordinary, note):
            self.assertNotIn('slip', result)
            self.assertEqual(self.rows('SELECT id FROM slips WHERE issued_in=?',
                                       (result['relay_id'],)), [])

    def implementation_report(self, parent=None, **kwargs):
        values = dict(kind='IMPL', needs='review', to='platform.planner', bundle='report-without-parent')
        values.update(kwargs)
        return draft(parent=parent, **values)

    def assert_report_refused(self, data, key, code):
        tables = [name for name, in self.rows("SELECT name FROM sqlite_schema"
                  " WHERE type='table' AND name NOT IN ('refusals','sqlite_sequence') ORDER BY name")]
        before = {table: self.rows('SELECT * FROM "' + table + '"') for table in tables}
        prior = self.rows('SELECT project_id,seat_id,special,code,draft_sha256 FROM refusals ORDER BY id')
        answer = self.call(data, key, 'implementer').response
        self.assertEqual(answer['error']['code'], 'E_API_ADMISSION', answer)
        self.assertEqual(answer['error']['cause']['engine_code'], code)
        self.assertEqual(self.rows('SELECT project_id,seat_id,special,code,draft_sha256 FROM refusals ORDER BY id'),
                         prior + [(P, 'implementer', None, code, hashlib.sha256(data).hexdigest())])
        self.assertEqual({table: self.rows('SELECT * FROM "' + table + '"') for table in tables}, before)

    def test_report_parent_grant_admitted(self):
        grant, _ = self.report_grant()
        report = self.admitted(self.call(self.implementation_report(grant['relay_id']),
                                        'report-good', 'implementer'))
        self.assertEqual(self.rows('SELECT parent_id FROM relays WHERE id=?',
                                  (report['relay_id'],)), [(grant['relay_id'],)])
        self.assertEqual(self.rows("SELECT target_relay_id FROM edges WHERE from_relay_id=? AND kind='parent'",
                                  (report['relay_id'],)), [(grant['relay_id'],)])

    def test_report_parent_wrong_kind(self):
        grant, _ = self.report_grant()
        wrong = self.admitted(self.call(draft(to='platform.implementer', bundle='wrong-kind'), 'wrong-kind'))
        good = self.implementation_report(grant['relay_id'])
        self.admitted(self.call(good, 'report-positive', 'implementer'))
        self.assert_report_refused(good.replace(grant['relay_id'].encode(), wrong['relay_id'].encode()),
                                   'report-wrong-kind', 'E-PARENT-WRONG-KIND')

    def test_report_parent_wrong_needs(self):
        self.report_grant()
        note = self.admitted(self.call(draft(kind='IMPL', needs='none', to='platform.implementer',
                                             bundle='implementation-note'), 'impl-note-parent'))
        self.assert_report_refused(self.implementation_report(note['relay_id']),
                                   'report-wrong-needs', 'E-PARENT-WRONG-KIND')

    def test_report_parent_requires_one_to(self):
        self.report_grant()
        multi = draft(kind='IMPL', needs='act', to='platform.implementer, platform.reviewer',
                      bundle='multi-to').replace(b'\n\n', b'\nREPO: platform-fixture\n\n', 1)
        grant = self.admitted(self.call(multi, 'multi-to-parent'))
        self.assert_report_refused(self.implementation_report(grant['relay_id']),
                                   'report-multi-to', 'E-PARENT-NOT-GRANT')

    def test_report_parent_cc_not_grant(self):
        self.report_grant()
        conn = store_layout.open_ledger(self.root, P)
        try:
            conn.execute("INSERT INTO seats (id,team_instance_id,role,state)"
                         " VALUES ('other-impl','root-team','implementer','vacant')")
            conn.commit()
        finally:
            conn.close()
        # The grant-like shape is an isolated fixture. The report is checked
        # only by the real served admission implementation.
        other = self.admitted(self.call(draft(kind='IMPL', needs='act', to='v3.implementer',
            cc='platform.implementer', bundle='cc-grant').replace(
                b'\n\n', b'\nREPO: platform-fixture\n\n', 1), 'other-grant', 'planner'))
        self.assert_report_refused(self.implementation_report(other['relay_id']), 'report-cc',
                                   'E-PARENT-NOT-GRANT')

    def test_report_parent_not_native(self):
        grant, _ = self.report_grant()
        system_data = draft(kind='IMPL', needs='act', to='platform.implementer',
                            bundle='system-grant').replace(
                                b'\n\n', b'\nREPO: platform-fixture\n\n', 1)
        made = []

        def system_filing(conn, admitted, draft_value, ctx):
            made.append(submit.file_system_relay(conn, ctx, system_data))

        with patch.object(slips, 'on_admitted', side_effect=system_filing):
            self.admitted(self.call(draft(to='platform.implementer', bundle='system-producer'),
                                    'system-producer'))
        self.assertEqual(len(made), 1)
        self.assertEqual(self.rows('SELECT sender_special,submission_key,draft_sha256 FROM relays WHERE id=?',
                                  (made[0].relay_id,)), [('system', None, None)])
        self.assert_report_refused(self.implementation_report(made[0].relay_id),
                                   'report-system-parent', 'E-PARENT-NOT-GRANT')

        # A persisted provenance row is sufficient to disqualify even a relay
        # with populated submit columns. It is created only in this fixture.
        conn = store_layout.open_ledger(self.root, P)
        try:
            conn.execute("INSERT INTO imported_relays (relay_id,root_uuid,seq,stamp,zone,utc_offset_s,"
                         "rendered_path,origin,headers_json,source_sha256,delivery_marked_at)"
                         " VALUES (?, ?, 1, '20261128-000000', 'UTC', 0, 'test.md', 'hand', '{}', ?, 1)",
                         (grant['relay_id'], P, 'a' * 64))
            conn.commit()
        finally:
            conn.close()
        self.assert_report_refused(self.implementation_report(grant['relay_id']),
                                   'report-imported-parent', 'E-PARENT-NOT-GRANT')

    def test_report_parent_omitted(self):
        self.assert_report_refused(self.implementation_report(), 'report-no-parent', 'E-FIELD-REQUIRED')

    def test_report_parent_generic_outcomes(self):
        grant, _ = self.report_grant()
        self.assert_report_refused(self.implementation_report('#80000'), 'report-unknown', 'E-PARENT-UNKNOWN')
        nonmember = self.admitted(self.call(draft(to='platform.reviewer', bundle='unrelated'), 'unrelated'))
        self.assert_report_refused(self.implementation_report(nonmember['relay_id']),
                                   'report-nonmember', 'E-PARENT-NOT-MEMBER')
        data = self.implementation_report(grant['relay_id'])
        first = self.admitted(self.call(data, 'report-replay', 'implementer'))
        self.assertEqual(self.admitted(self.call(data, 'report-replay', 'implementer')), first)
        self.assertEqual(self.rows('SELECT count(*) FROM relays WHERE submission_key = ?', ('report-replay',)),
                         [(1,)])

    def test_report_parent_refusal_audit_only(self):
        self.report_grant()
        wrong = self.admitted(self.call(draft(to='platform.implementer', bundle='non-grant'), 'non-grant'))
        self.assert_report_refused(self.implementation_report(wrong['relay_id']),
                                   'report-audit', 'E-PARENT-WRONG-KIND')

    def test_report_parent_preserves_impl_needs_none(self):
        self.admitted(self.call(self.implementation_report(needs='none'),
                                'impl-note', 'implementer'))

    def test_report_parent_preserves_other_kind(self):
        data = self.implementation_report(kind='PLAN')
        self.admitted(self.call(data, 'non-impl-plan', 'implementer'))

    def test_report_parent_preserves_other_role(self):
        self.admitted(self.call(self.implementation_report(to='platform.implementer'),
                                'non-implementer-report', 'planner'))

    def test_report_parent_preserves_system_filing(self):
        made = []

        def system_filing(conn, admitted, draft_value, ctx):
            made.append(submit.file_system_relay(conn, ctx, self.implementation_report()))

        with patch.object(slips, 'on_admitted', side_effect=system_filing):
            self.admitted(self.call(draft(to='platform.implementer', bundle='system-producer'),
                                    'system-producer'))
        self.assertEqual(len(made), 1)
        self.assertEqual(self.rows('SELECT kind,needs,sender_special,submission_key FROM relays WHERE id=?',
                                  (made[0].relay_id,)), [('IMPL', 'review', 'system', None)])

    def test_submit_admits_once_and_runs_authority_hook(self):
        active_seal = self.enterContext(ExitStack())
        active_seal.enter_context(approval_seal.install(self.approval_service))
        plan_file = Path(self.tmp.name) / 'plan.md'
        plan_file.write_bytes(b'one plan\n')
        ref = 'file:' + str(plan_file)
        plan_data = draft(kind='PLAN', to='platform.implementer', needs='review', refs=(ref,))
        plan = self.admitted(self.call(plan_data, 'plan'))
        review_data = draft(kind='PLAN-REVIEW', to='platform.planner', parent=plan['relay_id'],
                            verdict='approve', refs=(ref,), cc='v3.orchestrator-planner')
        review = self.admitted(self.call(review_data, 'review', 'implementer'))
        requests = self.rows('SELECT request_relay_id,reviewer_seat_id FROM verification_requests'
                             ' WHERE claim_relay_id=?', (review['relay_id'],))
        self.assertEqual(len(requests), 1)
        request_id, reviewer = requests[0]
        self.assertEqual(reviewer, 'reviewer')
        self.assertEqual(self.rows("SELECT r.kind,r.needs,r.sender_special,c.seat_id FROM relays r"
            " JOIN recipients c ON c.relay_id=r.id WHERE r.id=? AND c.role='to'", (request_id,)),
            [('REVIEW', 'review', 'system', 'reviewer')])
        self.assertEqual(self.rows("SELECT count(*) FROM relays WHERE sender_special='system'"), [(1,)])
        impl_data = draft(kind='IMPL', needs='act', to='platform.implementer', parent=review['relay_id'])
        # Claims are relay rows plus verification/waiver state, not a separate claims table.
        untouched_tables = ('relays', 'bodies', 'recipients', 'edges', 'snapshots',
            'verification_requests', 'reviewer_assignments', 'waivers', 'slips',
            'slip_events', 'bundles', 'findings', 'finding_events',
            'seat_activity', 'token_counts', 'evidence_objects', 'evidence_captures')
        before = {table: self.rows('SELECT * FROM ' + table + ' ORDER BY rowid')
                  for table in untouched_tables}
        refusal_sql = ('SELECT project_id,seat_id,special,code,at,draft_sha256'
                       ' FROM refusals ORDER BY id')
        prior_refusals = self.rows(refusal_sql)
        refused_at = next(self.tick) + 1
        refused = self.call(impl_data, 'impl-refused', 'orchestrator-planner')
        self.assertEqual(refused.response['error']['code'], 'E_API_ADMISSION')
        self.assertEqual(refused.response['error']['cause']['engine_code'], 'E-FIELD-REQUIRED')
        self.assertEqual(self.rows(refusal_sql), prior_refusals + [
            (P, 'orchestrator-planner', None, 'E-FIELD-REQUIRED', refused_at,
             hashlib.sha256(impl_data).hexdigest())])
        for table, rows in before.items():
            with self.subTest(refused_table=table):
                self.assertEqual(self.rows('SELECT * FROM ' + table + ' ORDER BY rowid'), rows)
        self.assertEqual(self.rows(
            'SELECT id FROM relays WHERE submission_key=?', ('impl-refused',)), [])
        self.assertEqual(self.rows('SELECT count(*) FROM slips'), [(0,)])
        conn = store_layout.open_ledger(self.root, P)
        try:
            conn.execute('BEGIN IMMEDIATE').close()
            answer = slips.act(conn, 'implementer', slips.Effect('commit', None), next(self.tick),
                               digest=lambda path: None)
            self.assertEqual((answer.outcome, answer.code, answer.reason),
                ('deny', 'authority.slip-missing', strings.render('authority-missing')))
            conn.rollback()
        finally:
            conn.close()
        impl_data = impl_data.replace(b'\n\n', b'\nREPO: platform-fixture\n\n', 1)
        impl = self.admitted(self.call(impl_data, 'impl', 'orchestrator-planner'))
        self.assertEqual(self.rows('SELECT repository_id FROM relays WHERE id=?',
                                  (impl['relay_id'],)), [('platform-repository',)])
        expected_slip = [('implement', 'implementer', P, 'platform-repository', impl['relay_id'])]
        self.assertEqual(self.rows(
            'SELECT kind,seat_id,project_id,repository_id,issued_in FROM slips'), expected_slip)
        issued_events = self.rows('SELECT * FROM slip_events ORDER BY rowid')
        self.assertEqual(len(issued_events), 1)
        self.assertEqual(self.rows("SELECT count(*) FROM relays WHERE sender_special='system'"), [(1,)])
        self.assertEqual(self.rows('SELECT request_relay_id,reviewer_seat_id FROM verification_requests'
                                  ' WHERE claim_relay_id=?', (review['relay_id'],)), requests)
        self.assertEqual(self.admitted(self.call(review_data, 'review', 'implementer')), review)
        self.assertEqual(self.admitted(self.call(impl_data, 'impl', 'orchestrator-planner')), impl)
        self.assertEqual(self.rows(
            'SELECT kind,seat_id,project_id,repository_id,issued_in FROM slips'), expected_slip)
        self.assertEqual(self.rows('SELECT * FROM slip_events ORDER BY rowid'), issued_events)
        self.assertEqual(self.rows("SELECT count(*) FROM relays WHERE sender_special='system'"), [(1,)])
        self.assertEqual(self.rows('SELECT request_relay_id,reviewer_seat_id FROM verification_requests'
                                  ' WHERE claim_relay_id=?', (review['relay_id'],)), requests)
        # Independent ledgers make both controls prove the absence of a system REVIEW.
        for no_hook in (True, False):
            with self.subTest(control='no-hook' if no_hook else 'no-reviewer'):
                root = Path(self.tmp.name) / ('control-' + str(no_hook).lower())
                conn = store_layout.open_ledger(root, P, create=True)
                try:
                    conn.execute('INSERT INTO projects(id,name,created_at) VALUES (?,?,1)', (P, 'control')).close()
                    conn.execute("INSERT INTO team_instances(id,project_id,name,level,opened_at,opened_by)"
                        " VALUES ('team',?,'platform','pair',1,'operator')", (P,)).close()
                    roles = ('planner', 'implementer', 'reviewer') if no_hook else ('planner', 'implementer')
                    for role in roles:
                        conn.execute("INSERT INTO seats(id,team_instance_id,role,state) VALUES (?,'team',?,'vacant')",
                                     (role, role)).close()
                    conn.commit()
                    control_seal = self.seal_for_ledger(conn, root)
                    active_seal.close()
                    active_seal.enter_context(approval_seal.install(control_seal))
                    if no_hook:
                        from relay_engine import claims
                        claims.assign_reviewer(conn, 'team', 'reviewer', 'operator', next(self.tick), surface='page')
                    from relay_engine.api_submit import ServiceContext
                    service = ServiceContext(None, lambda: next(self.tick), str(root))
                    def context(role, key):
                        sender = submit.SeatRef(role, 'platform.' + role, role, 'team', P)
                        ctx = service.submit_context(conn, P, sender, key)
                        return dataclasses.replace(ctx, after_admit=None, after_rollback=None) if no_hook else ctx
                    control_plan = submit.submit(conn, context('planner', 'plan'), plan_data)
                    control_review = draft(kind='PLAN-REVIEW', to='platform.planner', parent=control_plan.relay_id,
                                           verdict='approve', refs=(ref,))
                    value = submit.submit(conn, context('implementer', 'review'), control_review)
                    rows = conn.execute('SELECT request_relay_id,reviewer_seat_id FROM verification_requests'
                                        ' WHERE claim_relay_id=?', (value.relay_id,)).fetchall()
                    self.assertEqual(rows, [] if no_hook else [(None, None)])
                    self.assertEqual(conn.execute(
                        "SELECT count(*) FROM relays WHERE sender_special='system'").fetchone(), (0,))
                    if no_hook:
                        with self.assertRaises(AssertionError):
                            self.assertEqual(len(rows), 1)
                    else:
                        with self.assertRaises(AssertionError):
                            self.assertIsNotNone(rows[0][0])
                finally:
                    active_seal.close()
                    active_seal.enter_context(approval_seal.install(self.approval_service))
                    conn.close()

    def test_same_key_same_bytes_replays(self):
        first = self.admitted(self.call())
        self.assertEqual(self.admitted(self.call()), first)
        self.assertEqual(self.rows('SELECT count(*) FROM relays'), [(1,)])

    def test_same_key_other_bytes_conflict(self):
        self.admitted(self.call())
        error = self.call(draft(subject='different')).response['error']
        self.assertEqual((error['code'], error['cause']['kind']),
                         ('E_API_CONFLICT', 'submission_key_reused'))

    def test_replay_survives_removed_cited_file(self):
        file = Path(self.tmp.name) / 'cited.md'
        file.write_bytes(b'cited')
        data = draft(to='platform.implementer', refs=('file:' + str(file),))
        first = self.admitted(self.call(data))
        file.unlink()
        with patch.object(submit, '_resolve', side_effect=AssertionError('resolved replay')), \
             patch.object(slips, 'on_admitted', side_effect=AssertionError('hook replay')):
            self.assertEqual(self.admitted(self.call(data)), first)
        self.assertEqual(self.call(data + b'changed').response['error']['cause']['kind'], 'submission_key_reused')
        from relay_engine.tests.test_api_sessions import replace_occupant_for_test
        replace_occupant_for_test(self.root, P, 'planner', next(self.tick))
        self.assertEqual(self.call(data).response['error']['cause']['kind'], 'key_replaced')

    def test_replaced_occupant_gets_no_replay(self):
        self.admitted(self.call())
        entered, release = threading.Event(), threading.Event()
        def phase(name):
            if name == 'dequeued':
                entered.set()
                if not release.wait(10):
                    raise RuntimeError('test release timed out')
        self.phase = phase
        from relay_engine.tests.test_api_sessions import replace_occupant_for_test
        try:
            with ThreadPoolExecutor(1) as pool:
                future = pool.submit(self.call)
                try:
                    self.assertTrue(entered.wait(10))
                    replace_occupant_for_test(self.root, P, 'planner', next(self.tick))
                finally:
                    release.set()
                answer = future.result(10)
            self.assertEqual(answer.response['error']['cause']['kind'], 'key_replaced')
            self.assertIsNone(answer.state.binding)
            self.assertEqual(self.rows('SELECT count(*) FROM relays'), [(1,)])
        finally:
            release.set()
            self.phase = None
        self.admitted(self.call(key='current-control', role='implementer'))

    def test_unsigned_submit_never_calls_submit(self):
        state = dataclasses.replace(self.states['planner'], binding=None)
        with patch.object(submit, 'submit', side_effect=AssertionError('unsigned call')):
            self.assertEqual(self.call(state=state).response['error']['cause']['kind'], 'not_signed_in')

    def test_closed_team_stale_binding_keeps_its_refusal(self):
        from relay_engine.tests.test_api_sessions import replace_occupant_for_test
        for reason in ('key_replaced', 'seat_stood_down'):
            with self.subTest(reason=reason):
                case = type(self)()
                case.setUp()
                try:
                    data = draft(to='platform.implementer')
                    case.admitted(case.call(data))
                    if reason == 'key_replaced':
                        replace_occupant_for_test(case.root, P, 'planner', next(case.tick))
                    conn = store_layout.open_ledger(case.root, P)
                    try:
                        if reason == 'seat_stood_down':
                            conn.execute("UPDATE seats SET state='stood-down' WHERE id='planner'").close()
                        conn.execute('UPDATE team_instances SET closed_at=? WHERE id=?',
                                     (next(case.tick), 'team')).close()
                        conn.commit()
                    finally:
                        conn.close()
                    answer = case.call(data)
                    self.assertEqual(answer.response['error']['code'], 'E_API_AUTH')
                    self.assertEqual(answer.response['error']['cause']['kind'], reason)
                    self.assertIsNone(answer.state.binding)
                    self.assertEqual(case.rows('SELECT count(*) FROM relays'), [(1,)])
                    self.assertEqual(case.call(data).response['error']['cause']['kind'], 'not_signed_in')
                finally:
                    case.doCleanups()

    def test_hook_fault_is_authority_unavailable_then_admits_once(self):
        from relay_engine.claims import AuthorityFilingFault
        class ReservationHold(Exception):
            pass
        for index, fault in enumerate((AuthorityFilingFault, ReservationHold)):
            with self.subTest(case='authority-filing' if index == 0 else 'reservation-hold'):
                key = 'fault-' + str(index)
                before = self.rows('SELECT count(*) FROM relays')
                with patch.object(slips, 'on_admitted', side_effect=fault):
                    error = self.call(key=key).response['error']
                self.assertEqual((error['code'], error['cause']['kind'], error['remedy']),
                    ('E_API_UNAVAILABLE', 'authority_unavailable', 'retry_same_submission'))
                self.assertEqual(self.rows('SELECT count(*) FROM relays'), before)
                self.assertEqual(self.rows('SELECT count(*) FROM refusals'), [(index + 1,)])
                first = self.admitted(self.call(key=key))
                self.assertEqual(self.admitted(self.call(key=key)), first)

    def records_transfer_grant(self):
        # Import on use: the cross-project fixture also uses this module's setup.
        from relay_engine.tests.test_xproject_admission import CrossProjectAdmission

        CrossProjectAdmission.seed(self)
        self.grants = {}
        self.enterContext(approval_seal.install(self.approval_service))
        CrossProjectAdmission.prepare(self)
        return self.grants['a']

    def assert_records_transfer_not_admitted(self):
        self.assertEqual(self.rows("SELECT id FROM relays WHERE submission_key='records-fault'"), [])
        self.assertEqual(self.rows('SELECT id FROM slips'), [])

    def assert_records_transfer_refusal(self, response):
        self.assertNotIn('result', response)
        self.assertEqual(response['error']['code'], 'E_API_ADMISSION')
        self.assertEqual(response['error']['cause'],
                         {'kind': 'command', 'engine_code': 'E-AUTHORITY-STORE-REVERTED'})

    def test_transfer_records_fault_in_slip_hook_uses_follow_up(self):
        data = self.records_transfer_grant()
        fault = approvals.RecordsFault('authority.store-reverted')
        record = approvals.record
        reserved = []

        def refuse_after_record(conn, project_id, kind, payload, **kw):
            number = record(conn, project_id, kind, payload, **kw)
            if kind == 'slip-issued':
                self.assertIsNotNone(kw['custody'].token)
                reserved.append(number)
                raise fault
            return number

        # Like the Records transfer fixture, check SQL settlement without a renderer.
        with (patch.object(approvals, 'record', side_effect=refuse_after_record),
              patch.object(self.writer, 'submit_callee', wraps=self.writer.submit_callee) as follow,
              patch.object(approval_seal, 'drain') as drain):
            response = self.call(data, 'records-fault', 'orchestrator-planner').response

        [number] = reserved
        follow.assert_called_once()
        self.assertEqual(follow.call_args.args[1].path, 'hook')
        drain.assert_called_once_with(P, approval_seal.current_chain(P), through=number)
        self.assert_records_transfer_refusal(response)
        self.assert_records_transfer_not_admitted()
        self.assertEqual(self.rows('SELECT code FROM refusals'), [('E-AUTHORITY-STORE-REVERTED',)])
        self.assertEqual(self.rows('SELECT kind FROM authority_events WHERE number=?', (number,)),
                         [('void',)])

    def test_transfer_records_fault_before_slip_hook_uses_writer_proof(self):
        data = self.records_transfer_grant()
        fault = approvals.RecordsFault('authority.store-reverted')
        with (patch.object(submit, 'admit_in_turn', side_effect=fault),
              patch.object(slips, 'on_admitted', side_effect=AssertionError('unexpected hook')) as hook,
              patch.object(self.writer, 'submit_callee', wraps=self.writer.submit_callee) as follow,
              patch.object(api_submit, 'map_refusal', wraps=api_submit.map_refusal) as mapper):
            response = self.call(data, 'records-fault', 'orchestrator-planner').response

        self.assertTrue(api_writer.rolled_back(fault))
        self.assert_records_transfer_refusal(response)
        mapper.assert_called_once()
        hook.assert_not_called()
        follow.assert_not_called()
        self.assert_records_transfer_not_admitted()
        self.assertEqual(self.rows('SELECT code FROM refusals'), [])

    def test_transfer_records_fault_follow_up_write_keeps_unknown(self):
        data = self.records_transfer_grant()
        fault = approvals.RecordsFault('authority.store-reverted')
        follow_fault = approvals.RecordsFault('authority.reservation-unresolved')
        with (patch.object(approvals, 'record', side_effect=fault) as record,
              patch.object(submit, '_refusal_row', side_effect=follow_fault) as write,
              patch.object(self.writer, 'submit_callee', wraps=self.writer.submit_callee) as follow):
            response = self.call(data, 'records-fault', 'orchestrator-planner').response

        record.assert_called_once()
        write.assert_called_once()
        follow.assert_called_once()
        self.assertEqual(follow.call_args.args[1].path, 'hook')
        self.assertNotIn('result', response)
        self.assertEqual(response['error']['cause'], {'kind': 'admission_unknown'})
        self.assert_records_transfer_not_admitted()
        self.assertEqual(self.rows('SELECT code FROM refusals'), [])

    def test_transfer_records_fault_unknown_commit_keeps_unknown(self):
        data = self.records_transfer_grant()
        fault = approvals.RecordsFault('authority.store-reverted')
        real_transfer = self.writer.submit_transfer
        outcomes = []

        def transfer(job):
            outcome = real_transfer(job)
            outcomes.append(outcome)
            return outcome

        with (patch.object(self.writer, 'submit_transfer', side_effect=transfer),
              patch.object(api_writer, '_commit_sender', side_effect=fault),
              patch.object(api_writer, '_sender_in_transaction', side_effect=sqlite3.Error('probe lost')),
              patch.object(self.writer, 'submit_callee',
                           side_effect=api_writer.WriterUnavailable('stopped')) as follow):
            response = self.call(data, 'records-fault', 'orchestrator-planner').response

        [outcome] = outcomes
        self.assertEqual(outcome.fault, 'commit_unknown')
        self.assertTrue(outcome.indeterminate)
        self.assertIs(outcome.value, fault)
        self.assertFalse(api_writer.rolled_back(fault))
        follow.assert_called_once()
        self.assertEqual(follow.call_args.args[1].path, 'commit')
        self.assertNotIn('result', response)
        self.assertEqual(response['error']['cause'], {'kind': 'admission_unknown'})
        self.assert_records_transfer_not_admitted()

    def test_transfer_records_fault_unknown_commit_before_hook_keeps_unknown(self):
        data = self.records_transfer_grant()
        fault = approvals.RecordsFault('authority.store-reverted')
        refusal = errors.error_for('E-SUBMISSION-KEY-REUSED')
        real_transfer = self.writer.submit_transfer
        outcomes = []

        def transfer(job):
            outcome = real_transfer(job)
            outcomes.append(outcome)
            return outcome

        with (patch.object(self.writer, 'submit_transfer', side_effect=transfer),
              patch.object(submit, '_admit', side_effect=refusal) as admit,
              patch.object(slips, 'on_admitted', side_effect=AssertionError('unexpected hook')) as hook,
              patch.object(api_writer, '_commit_sender', side_effect=fault),
              patch.object(api_writer, '_sender_in_transaction', side_effect=sqlite3.Error('probe lost')),
              patch.object(self.writer, 'submit_callee', wraps=self.writer.submit_callee) as follow):
            response = self.call(data, 'records-fault', 'orchestrator-planner').response

        admit.assert_called_once()
        hook.assert_not_called()
        follow.assert_not_called()
        [outcome] = outcomes
        self.assertEqual(outcome.fault, 'commit_unknown')
        self.assertTrue(outcome.indeterminate)
        self.assertIs(outcome.value, fault)
        self.assertFalse(api_writer.rolled_back(fault))
        self.assertNotIn('result', response)
        self.assertEqual(response['error']['cause'], {'kind': 'admission_unknown'})
        self.assert_records_transfer_not_admitted()

    def test_transfer_records_fault_rollback_failed_keeps_unavailable(self):
        data = self.records_transfer_grant()
        fault = approvals.RecordsFault('authority.store-reverted')
        pragma = store_layout._pragma
        reached = []
        denied = []

        def fail_admission(*args, **kwargs):
            reached.append(True)
            raise fault

        def deny_sender_rollback(conn, sql):
            if sql == 'ROLLBACK' and reached and not denied:
                with closing(conn.execute('PRAGMA database_list')) as cursor:
                    filename = Path(cursor.fetchone()[2]).resolve()
                if filename == store_layout.ledger_path(self.root, P).resolve():
                    denied.append(sql)
                    raise sqlite3.OperationalError('fixture sender rollback refused')
            return pragma(conn, sql)

        with (patch.object(submit, 'admit_in_turn', side_effect=fail_admission) as run,
              patch.object(store_layout, '_pragma', side_effect=deny_sender_rollback),
              patch.object(self.writer, 'submit_callee', wraps=self.writer.submit_callee) as follow):
            response = self.call(data, 'records-fault', 'orchestrator-planner').response

        run.assert_called_once()
        self.assertEqual(denied, ['ROLLBACK'])
        self.assertFalse(api_writer.rolled_back(fault))
        self.assertNotIn('result', response)
        self.assertEqual(response['error']['cause'], {'kind': 'runtime_not_ready'})
        follow.assert_not_called()
        self.assert_records_transfer_not_admitted()

    def test_transfer_unproved_records_fault_keeps_internal(self):
        data = self.records_transfer_grant()
        fault = approvals.RecordsFault('authority.store-reverted')
        # The API can receive a raw raise, but only the writer can prove rollback.
        with (patch.object(self.writer, 'submit_transfer', side_effect=fault) as transfer,
              patch.object(self.writer, 'submit_callee', wraps=self.writer.submit_callee) as follow):
            response = self.call(data, 'records-fault', 'orchestrator-planner').response

        transfer.assert_called_once()
        self.assertFalse(api_writer.rolled_back(fault))
        self.assertNotIn('result', response)
        self.assertEqual(response['error']['cause'], {'kind': 'handler_fault'})
        follow.assert_not_called()
        self.assert_records_transfer_not_admitted()

    def test_transfer_unmapped_records_fault_keeps_internal(self):
        data = self.records_transfer_grant()
        fault = approvals.RecordsFault('authority.transaction-required')
        with patch.object(submit, 'admit_in_turn', side_effect=fault):
            response = self.call(data, 'records-fault', 'orchestrator-planner').response

        self.assertTrue(api_writer.rolled_back(fault))
        self.assertNotIn('result', response)
        self.assertEqual(response['error']['cause'], {'kind': 'handler_fault'})
        self.assert_records_transfer_not_admitted()

    def test_transfer_plain_hook_fault_keeps_authority_unavailable(self):
        data = self.records_transfer_grant()
        with (patch.object(slips, 'on_admitted', side_effect=RuntimeError('fixture')),
              patch.object(self.writer, 'submit_callee', wraps=self.writer.submit_callee) as follow):
            response = self.call(data, 'records-fault', 'orchestrator-planner').response

        self.assertNotIn('result', response)
        self.assertEqual(response['error']['cause'], {'kind': 'authority_unavailable'})
        follow.assert_called_once()
        self.assertEqual(follow.call_args.args[1].path, 'hook')
        self.assertEqual(self.rows('SELECT code FROM refusals'), [('E-ADMISSION-HOOK',)])
        self.assert_records_transfer_not_admitted()

    def test_refusal_hides_draft_text(self):
        data = draft(to='absent.planner', body='distinctive-private-draft-token')
        error = self.call(data).response['error']
        self.assertEqual(error['code'], 'E_API_ADMISSION')
        self.assertEqual(error['cause']['engine_code'], 'E-ADDRESS')
        self.assertNotIn('distinctive-private-draft-token', json.dumps(error))

    @staticmethod
    def engine_error(code, spec):
        value = errors.EngineError.__new__(errors.EngineError)
        value.code, value.cause_key, value.remedy_key, value.cls = (
            code, spec.cause_key, spec.remedy_key, spec.cls)
        value.params = {}
        return value

    def mapped(self, error):
        from relay_engine.api_submit import map_refusal
        refusal = map_refusal(error)
        try:
            response = p.api_error(self.registry, refusal.cause_kind, **(refusal.payload or {}))
        except ValueError as invalid:
            if str(invalid) != 'invalid_api_error':
                raise
            self.fail('response for ' + error.code + ' is not a catalogue response')
        self.assertEqual(refusal.code, response['code'])
        self.assertNotIsInstance(api_registry.validate_type(self.registry, d.TypeRef('ApiError'), response),
                                 api_registry.ValidationFailure)
        return response

    def test_admission_codes_answer_unavailable(self):
        codes = ('E-ADMISSION-COMMIT', 'E-ADMISSION-UNKNOWN')
        present = [code in errors.ERRORS for code in codes]
        self.assertEqual(present[0], present[1])
        source = 'registered' if all(present) else 'placeholder'
        if all(present):
            self.assertTrue(any(code == codes[1] for code, variant in errors.ERROR_VARIANTS))
        with ExitStack() as stack:
            if not any(present):
                spec = dataclasses.replace(errors.ERRORS['E-ADMISSION-HOOK'])
                stack.enter_context(patch.dict(errors.ERRORS, dict.fromkeys(codes, spec)))
                stack.enter_context(patch.dict(errors.ERROR_VARIANTS,
                    {('E-ADMISSION-UNKNOWN', 'commit-unconfirmed'): spec}))
            for code, kind in zip(codes, ('admission_not_stored', 'admission_unknown')):
                specs = [(None, errors.ERRORS[code])] + [(v, spec) for (c, v), spec in
                                                       errors.ERROR_VARIANTS.items() if c == code]
                expected = {'code': 'E_API_UNAVAILABLE', 'class': 'unavailable',
                            'cause': {'kind': kind}, 'remedy': 'retry_same_submission'}
                for variant, spec in specs:
                    with self.subTest(code=code, variant=variant, source=source):
                        self.assertEqual(self.mapped(self.engine_error(code, spec)), expected)
                error = self.engine_error(code, errors.ERRORS[code])
                with patch.object(submit, 'submit', side_effect=error):
                    self.assertEqual(self.call(key=code).response['error'], expected)
                self.assertEqual(self.rows('SELECT count(*) FROM relays'), [(0,)])
                self.assertEqual(self.rows('SELECT count(*) FROM refusals'), [(0,)])
                self.assertFalse(self.writer.read(P, lambda conn: conn.in_transaction))

    def test_map_refusal_emits_only_errors_keys(self):
        legacy = {'no-top-seat', 'seat-occupied', 'commission-conflict', 'commission-late',
                  'run-id-mismatch', 'run-id-uninitialized', 'run-id-invalid'}
        self.assertTrue(legacy <= {code for code in errors.ERRORS if not re.fullmatch(r'E-[A-Z0-9-]{1,63}', code)})
        special = {'E-SUBMISSION-KEY-REUSED': 'E_API_CONFLICT', 'E-SENDER-NOT-CURRENT': 'E_API_AUTH',
                   'E-ADMISSION-HOOK': 'E_API_UNAVAILABLE', 'E-ADMISSION-COMMIT': 'E_API_UNAVAILABLE',
                   'E-ADMISSION-UNKNOWN': 'E_API_UNAVAILABLE'}
        for code, variant, spec in [(c, None, s) for c, s in errors.ERRORS.items()] + [
                (c, v, s) for (c, v), s in errors.ERROR_VARIANTS.items()]:
            with self.subTest(code=code, variant=variant):
                error = self.engine_error(code, spec)
                if code == 'E-SENDER-NOT-CURRENT':
                    error.params = {'reason': 'key_replaced'}
                value = self.mapped(error)
                if not re.fullmatch(r'E-[A-Z0-9-]{1,63}', code):
                    self.assertEqual((value['code'], value['cause']['kind']), ('E_API_INTERNAL', 'handler_fault'))
                else:
                    self.assertEqual(value['code'], special.get(code, 'E_API_ADMISSION'))
                    if value['code'] == 'E_API_ADMISSION':
                        self.assertEqual(value['cause'], {'kind': spec.cls, 'engine_code': code})
        self.assertEqual(self.mapped(self.engine_error('E-NOT-REGISTERED', errors.ERRORS['E-ADDRESS']))['cause'],
                         {'kind': 'handler_fault'})

    def test_snapshot_bytes_stored_in_admission_transaction(self):
        path = Path(self.tmp.name) / 'snapshot.md'
        path.write_bytes(b'plan contents')
        data = draft(kind='PLAN', to='platform.implementer', needs='review', refs=('file:' + str(path),))
        first = self.admitted(self.call(data))
        self.assertEqual(self.rows('SELECT content_sha256,has_bytes FROM snapshots WHERE relay_id=?',
                                   (first['relay_id'],)), [(hashlib.sha256(path.read_bytes()).hexdigest(), 1)])
        before = self.rows('SELECT count(*) FROM snapshots')
        real = slips.on_admitted
        def fault(conn, admitted, draft, ctx):
            real(conn, admitted, draft, ctx)
            raise RuntimeError('after hook')
        with patch.object(slips, 'on_admitted', side_effect=fault):
            result = self.call(data.replace(b'BUNDLE: b1', b'BUNDLE: fault'), 'fault')
        self.assertIn('error', result.response)
        self.assertEqual(self.rows('SELECT count(*) FROM snapshots'), before)
        self.assertEqual(self.rows('SELECT count(*) FROM relays'), [(1,)])

    def test_draft_bound_is_api_then_engine(self):
        prefix = draft(to='platform.implementer', body='')
        for size in (131073, 131072):
            data = prefix + b'a' * (size - len(prefix))
            with self.subTest(size=size), patch.object(self.writer, 'submit_callee',
                    wraps=self.writer.submit_callee) as queued:
                result = self.call(data, key=str(size))
                error = result.response['error']
                if size == 131073:
                    self.assertEqual(error['cause']['kind'], 'invalid_args')
                    queued.assert_not_called()
                else:
                    self.assertEqual(error['code'], 'E_API_ADMISSION')
                    self.assertEqual(error['cause']['engine_code'], 'E-BODY-SIZE')
                    queued.assert_called_once()
                self.assertEqual(self.rows('SELECT count(*) FROM relays'), [(0,)])

    def test_platform_is_one_component(self):
        components = api_platform.platform_components()
        self.assertCountEqual([component.owner for component in components],
                              ['platform', 'console', 'authority', 'terminal', 'act', 'checkout'])
        platform = ('engine.status', 'engine.stop', 'engine.project-stop', 'engine.project-start',
                    'console.open-at', 'delivery.acknowledge', 'delivery.claim', 'delivery.list',
                    'delivery.wait', 'project.settings.get', 'project.settings.set', 'protocol.connect', 'protocol.schema',
                    'relay.inbox', 'relay.inbox-foreign', 'relay.read', 'relay.submit', 'seat.claim', 'seat.identify', 'seat.issue', 'seat.replace', 'seat.replace-top',
                    'session.doorbell-state', 'session.end', 'session.is-open', 'session.resume', 'session.sign-in')
        queue = ('queue.allows', 'queue.answer', 'queue.dismiss', 'queue.dismiss-all', 'queue.get',
                 'queue.list', 'queue.open', 'queue.raise', 'queue.revoke', 'queue.withdraw')
        terminal = ('operator.terminal-act', 'operator.terminal-challenge')
        owners = dict.fromkeys(platform, 'platform') | dict.fromkeys(queue, 'console')
        owners.update(dict.fromkeys(terminal, 'terminal'))
        owners['authority.end-hold'] = 'authority'
        owners['authority.pr-claim'] = 'authority'
        owners['authority.pr-slip-request'] = 'authority'
        owners.update(dict.fromkeys(('authority.act', 'seat.find'), 'act'))
        owners['checkout.route'] = 'checkout'
        self.assertEqual(self.build.composition.owners, owners)
        authority = next(component for component in components if component.owner == 'authority')
        act = next(component for component in components if component.owner == 'act')
        existing = next(op for op in authority.definitions.operations if op.name == 'authority.end-hold')
        clash = dataclasses.replace(act,
            definitions=dataclasses.replace(act.definitions, operations=(*act.definitions.operations, existing)),
            handlers=act.handlers | {existing.name: authority.handlers[existing.name]})
        with self.assertRaisesRegex(api_compose.CompositionError, '^duplicate_operation$'):
            api_compose.compose_components(tuple(clash if c.owner == 'act' else c for c in components))
        self.assertIs(self.ports['relay.submit'], self.ports['session.sign-in'])
        self.assertIs(self.ports['relay.inbox'], self.ports['relay.submit'])
        self.assertIs(self.ports['relay.inbox-foreign'], self.ports['relay.submit'])
        self.assertIs(self.ports['relay.read'], self.ports['relay.submit'])
        op = d.OperationDef('test.echo', d.TypeRef('EchoArgs'), d.TypeRef('EchoArgs'),
            d.TypeRef('ApiError'), 'unsigned', 'pure_observation', 'read_repeat', 'none')
        graph = d.DefinitionGraph((d.TypeDef('EchoArgs', d.Record(())),), (op,), d.TypeRef('ApiError'))
        seen = []
        other_port = object()
        def echo(args, binding, port):
            seen.append(port)
            return {}
        other = api_compose.ApiComponent('other', graph, {'test.echo': echo}, lambda ctx: other_port)
        for components in ((api_platform.platform_component(), other), (other, api_platform.platform_component())):
            composition = api_compose.compose_components(components)
            registry = api_registry.compile_registry(composition.definitions, composition.handlers,
                                                     (errors.api_error_catalog(),))
            owner_ports = {owner: factory(self.context) for owner, factory in composition.port_factories.items()}
            ports = {name: owner_ports[owner] for name, owner in composition.owners.items()}
            for name, owner in composition.owners.items():
                self.assertIs(ports[name], owner_ports[owner])
            runtime = dataclasses.replace(self.runtime, schemas={'3.0': api_schema.export_schema(registry, '3.0')})
            connected = p.dispatch_api(p.initial_connection_state(), api_wire.ApiRequest('1',
                'protocol.connect', {'supported': {'min': '3.0', 'max': '3.0'}}), runtime, registry, ports)
            result = p.dispatch_api(connected.state, api_wire.ApiRequest('2', 'test.echo', {}), runtime, registry, ports)
            self.assertEqual(result.response['result'], {})
            self.assertIs(seen[-1], other_port)
            self.assertIs(ports['relay.submit'], owner_ports['platform'])

    def test_dispatch_and_generation_share_handlers(self):
        for name, handler in dict(p.session_handlers(), **p.submit_handlers()).items():
            self.assertIs(self.registry.handlers[name], handler)
        with patch.object(self.ports['relay.submit'].submit, 'run', return_value={
                'relay_id': 'test', 'handle': '1', 'created_at': '2'}) as run:
            result = self.call()
        self.assertEqual(result.response['result'], {'relay_id': 'test', 'handle': '1', 'created_at': '2'})
        self.assertEqual(run.call_args.args[1], self.states['planner'].binding)

    def test_generation_import_boundary_fresh_process(self):
        tools = str(Path(__file__).resolve().parents[2])
        script = """import sys,json
sys.path.insert(0,sys.argv[1])
from relay_engine.api_platform import build_platform
from relay_engine.api_schema import export_schema
b=build_platform()
assert export_schema(b.registry,'3.0').canonical_bytes
print(json.dumps(sorted(sys.modules)))
"""
        result = subprocess.run([sys.executable, '-I', '-B', '-c', script, tools],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        loaded = set(json.loads(result.stdout))
        self.assertFalse(loaded & {'sqlite3', 'socket', 'relay_engine.submit', 'relay_engine.slips',
            'relay_engine.api_submit', 'relay_engine.api_sessions', 'relay_engine.api_writer',
            'relay_engine.api_service', 'relay_engine.store_layout', 'relay_engine.store_evidence'})
        control_script = script + """from types import SimpleNamespace
b.composition.port_factories['platform'](SimpleNamespace(
    port=None,clock=lambda:0,store_root='',project_id='P',delivery_store_id=None))
print(json.dumps(sorted(sys.modules)))
"""
        control = subprocess.run([sys.executable, '-I', '-B', '-c', control_script, tools],
                                 capture_output=True, text=True, timeout=30)
        self.assertEqual(control.returncode, 0, control.stderr)
        self.assertIn('relay_engine.api_submit', json.loads(control.stdout.splitlines()[-1]))
