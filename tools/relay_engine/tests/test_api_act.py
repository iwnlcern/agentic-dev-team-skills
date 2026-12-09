"""Act lookup's component, wire contract and fail-closed dispatch seam."""
from contextlib import closing
from dataclasses import replace
import hashlib
from pathlib import Path
import sqlite3
import subprocess
import sys
import unittest
import uuid
from types import SimpleNamespace
from unittest.mock import Mock, patch

import relay_engine.api_act as act
from relay_engine import (
    act_lookup as lookup, api_compose, api_definitions as d,
    api_keys, api_platform, api_protocol as p, api_registry, api_schema, api_sessions, api_wire as w,
    api_writer, errors, slips, store_layout, store_steps, strings,
)
from relay_engine.operator_queue.kinds import act_lookup_args_valid
from relay_engine.tests import records_seal, test_act_lookup as probe_fixtures, test_api_writer as writer_fixtures

FIND = 'seat.find'
ACT = 'authority.act'
FIND_ARGS = {'host': 'codex', 'host_session_id': 'h-1', 'record_seat_id': None,
             'deadline_at_ms': '1700000000000'}
ACT_ARGS = {'host': 'codex', 'host_session_id': 'h-1', 'seat_id': 's-1',
            'project_id': 'p-1', 'git_common_dir': '/checkout/.git',
            'deadline_at_ms': '1700000000000', 'effect': {'kind': 'pr-merge',
                'ref': 'refs/heads/x', 'head': 'abc', 'pr': '84', 'target': 'v3'}}
FOUND = lookup.SeatFind('seat', 's-1', 'v3-platform.planner', 'p-1', 'v3', None)
ALLOW = slips.Answer('allow', None, None, None, None, None)


def expected_types():
    ref = d.TypeRef

    def record(fields):
        return d.Record(tuple(d.FieldDef(name, ref(kind)) for name, kind in fields))

    kinds = ('ended', 'not-occupant', 'stood-down', 'team-closed', 'record-other-seat',
             'record-without-row', 'project-unreadable')
    return {
        'ActLookupHost': d.LiteralSet(('claude-code', 'codex')),
        'ActLookupHostSessionId': d.String(r'[^\x00]+', 1, 256),
        'ActLookupEffectKind': d.LiteralSet(('commit', 'pr-merge')),
        'ActLookupOptionalUtf8': d.Nullable(ref('Utf8')),
        'ActLookupOptionalUInt64': d.Nullable(ref('UInt64')),
        'ActLookupOptionalOpaqueId': d.Nullable(ref('OpaqueId')),
        'ActLookupEffectArgs': record((('kind', 'ActLookupEffectKind'), ('ref', 'Utf8'),
            ('head', 'ActLookupOptionalUtf8'), ('pr', 'ActLookupOptionalUInt64'),
            ('target', 'ActLookupOptionalUtf8'))),
        'ActLookupSeatFindArgs': record((('host', 'ActLookupHost'),
            ('host_session_id', 'ActLookupHostSessionId'), ('record_seat_id', 'ActLookupOptionalOpaqueId'),
            ('deadline_at_ms', 'UInt64'))),
        'ActLookupActArgs': record((('effect', 'ActLookupEffectArgs'), ('git_common_dir', 'Utf8'),
            ('host', 'ActLookupHost'), ('host_session_id', 'ActLookupHostSessionId'),
            ('seat_id', 'OpaqueId'), ('project_id', 'OpaqueId'), ('deadline_at_ms', 'UInt64'))),
        'ActLookupNoSeatKind': d.LiteralSet(('no-seat',)),
        'ActLookupSeatKind': d.LiteralSet(('seat',)),
        'ActLookupNotCurrentKind': d.LiteralSet(('not-current',)),
        'ActLookupUnanswerableKind': d.LiteralSet(('unanswerable',)),
        'ActLookupNotCurrentCause': d.LiteralSet(kinds),
        'ActLookupNoSeat': record((('kind', 'ActLookupNoSeatKind'),)),
        'ActLookupSeat': record((('kind', 'ActLookupSeatKind'), ('seat_id', 'OpaqueId'),
            ('seat_address', 'Utf8'), ('project_id', 'OpaqueId'), ('project_name', 'Utf8'))),
        'ActLookupNotCurrent': record((('kind', 'ActLookupNotCurrentKind'),
            ('cause', 'ActLookupNotCurrentCause'), ('project_id', 'ActLookupOptionalOpaqueId'))),
        'ActLookupUnanswerable': record((('kind', 'ActLookupUnanswerableKind'),)),
        'ActLookupSeatFindResult': d.TaggedUnion('kind', tuple(map(ref, (
            'ActLookupNoSeat', 'ActLookupSeat', 'ActLookupNotCurrent', 'ActLookupUnanswerable')))),
        'ActLookupOutcome': d.LiteralSet(('allow', 'deny', 'held', 'unavailable')),
        'ActLookupAnswer': record((('outcome', 'ActLookupOutcome'),
            ('code', 'ActLookupOptionalUtf8'), ('reason', 'ActLookupOptionalUtf8'),
            ('unblocker', 'ActLookupOptionalUtf8'), ('remedy', 'ActLookupOptionalUtf8'),
            ('slip_id', 'ActLookupOptionalOpaqueId'), ('revision', 'ActLookupOptionalUInt64'))),
    }


class ActApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.build = api_platform.build_platform()
        cls.registry = cls.build.registry
        cls.artifact = api_schema.export_schema(cls.registry, '3.0')
        cls.runtime = p.RuntimeContext('store', 'isolated', 'runtime', '3.0.0', 'a' * 64,
                                       True, {'3.0': cls.artifact})

    def setUp(self):
        self.find = Mock(return_value=FOUND)
        self.run_act = Mock(return_value=ALLOW)
        self.port = act.ActPort(self.find, self.run_act)

    def dispatch(self, op, args, port=None):
        connect = w.ApiRequest('1', 'protocol.connect', {'supported': {'min': '3.0', 'max': '3.0'}})
        bound = p.dispatch_discovery(p.initial_connection_state(), connect, self.runtime, self.registry)
        req = w.ApiRequest('2', op, args)
        return p.dispatch_api(bound.state, req, self.runtime, self.registry,
                              {FIND: self.port if port is None else port,
                               ACT: self.port if port is None else port}).response

    def test_operations_compile(self):
        components = api_platform.platform_components()
        act_indexes = tuple(i for i, component in enumerate(components) if component.owner == 'act')
        self.assertEqual(len(act_indexes), 1)
        act_index, = act_indexes
        component = components[act_index]
        graph = component.definitions
        base = api_compose.compose_components(components[:act_index] + components[act_index + 1:])
        self.assertEqual(dict(self.build.composition.owners), dict(base.owners) | {FIND: 'act', ACT: 'act'})
        self.assertEqual(len(graph.types), 21)

        def assert_shapes(types):
            self.assertEqual({node.name: node.shape for node in types}, expected_types())

        assert_shapes(graph.types)
        self.assertEqual({name for name in self.registry.types if name.startswith('ActLookup')},
                         set(expected_types()))
        for op, req, res, effect, retry in (
            (FIND, 'ActLookupSeatFindArgs', 'ActLookupSeatFindResult', 'pure_observation', 'read_repeat'),
            (ACT, 'ActLookupActArgs', 'ActLookupAnswer', 'authority_act', 'none'),
        ):
            row = self.registry.operation(op)
            self.assertEqual((row.request_ref, row.result_ref, row.principal, row.effect, row.retry, row.browser_get),
                             (d.TypeRef(req), d.TypeRef(res), 'unsigned', effect, retry, 'none'))

        def change_node(name, change):
            return tuple(replace(node, shape=change(node.shape)) if node.name == name else node
                         for node in graph.types)

        def compile_changed(**changes):
            replacement = replace(component, definitions=replace(graph, **changes))
            composition = api_compose.compose_components(
                (*components[:act_index], replacement, *components[act_index + 1:]))
            return api_registry.compile_registry(composition.definitions, composition.handlers,
                                                  (errors.api_error_catalog(),))

        with self.assertRaisesRegex(api_compose.CompositionError, '^duplicate_operation$'):
            compile_changed(operations=(*graph.operations, base.definitions.operations[0]))
        with self.assertRaisesRegex(api_registry.RegistryCompileError, '^invalid_definition$'):
            compile_changed(operations=(graph.operations[0], replace(graph.operations[1], effect='unknown')))
        for name in ('OpaqueId', 'Utf8'):
            with self.subTest(duplicate=name), self.assertRaisesRegex(api_compose.CompositionError, '^duplicate_type$'):
                compile_changed(types=(*graph.types, d.TypeDef(name, d.String('.*'))))
        with self.assertRaisesRegex(api_registry.RegistryCompileError, '^unsupported_shape$'):
            compile_changed(types=change_node('ActLookupNoSeatKind', lambda _: d.LiteralSet(('no-seat', 'absent'))))
        with self.assertRaises(AssertionError):
            assert_shapes(change_node('ActLookupSeatFindArgs', lambda node: replace(node, fields=(
                *node.fields, d.FieldDef('target', d.TypeRef('ActLookupOptionalUtf8'))))))

    def test_act_wire_literals(self):
        for found, expected in (
            (FOUND, {'kind': 'seat', 'seat_id': 's-1', 'seat_address': 'v3-platform.planner',
                     'project_id': 'p-1', 'project_name': 'v3'}),
            (lookup.SeatFind('no-seat', None, None, None, None, None), {'kind': 'no-seat'}),
            (lookup.SeatFind('unanswerable', None, None, None, None, None), {'kind': 'unanswerable'}),
            (lookup.SeatFind('not-current', None, None, None, None, 'record-without-row'),
             {'kind': 'not-current', 'cause': 'record-without-row', 'project_id': None}),
            (lookup.SeatFind('not-current', None, None, 'p-2', None, 'project-unreadable'),
             {'kind': 'not-current', 'cause': 'project-unreadable', 'project_id': 'p-2'}),
        ):
            with self.subTest(value=found):
                self.find.return_value = found
                self.assertEqual(self.dispatch(FIND, FIND_ARGS), {'request_id': '2', 'result': expected})
        self.find.assert_called_with('codex', 'h-1', None, deadline_at_ms=1700000000000)

        self.find.return_value = FOUND
        self.run_act.return_value = slips.Answer('deny', 'authority.slip-missing', 'stand-in reason',
                                                'stand-in unblocker', 'slip-1', 3)
        expected = {'outcome': 'deny', 'code': 'authority.slip-missing', 'reason': 'stand-in reason',
                    'unblocker': 'stand-in unblocker',
                    'remedy': strings.render('error-authority-slip-missing-remedy'),
                    'slip_id': 'slip-1', 'revision': '3'}
        self.assertEqual(self.dispatch(ACT, ACT_ARGS), {'request_id': '2', 'result': expected})
        self.run_act.assert_called_once_with(
            FOUND, '/checkout/.git', slips.Effect('pr-merge', None, 'refs/heads/x', 84, 'abc', target='v3'),
            host='codex', host_session_id='h-1', deadline_at_ms=1700000000000)
        self.run_act.return_value = ALLOW
        nullable_target = dict(ACT_ARGS, effect=dict(ACT_ARGS['effect'], target=None))
        self.assertEqual(self.dispatch(ACT, nullable_target)['result'],
                         {'outcome': 'allow', 'code': None, 'reason': None, 'unblocker': None,
                          'remedy': None, 'slip_id': None, 'revision': None})
        self.assertEqual(self.run_act.call_count, 2)
        self.assertIsNone(self.run_act.call_args.args[2].target)

        self.find.reset_mock()
        self.run_act.reset_mock()
        invalid_args = [
            (FIND, dict(FIND_ARGS, deadline_at_ms=1700000000000)),
            (ACT, dict(ACT_ARGS, deadline_at_ms=1700000000000)),
            (ACT, dict(ACT_ARGS, effect=dict(ACT_ARGS['effect'], pr=84))),
            (FIND, {k: v for k, v in FIND_ARGS.items() if k != 'record_seat_id'}),
        ]
        invalid_args.extend((ACT, dict(ACT_ARGS, effect={k: v for k, v in ACT_ARGS['effect'].items() if k != field}))
                            for field in ('target', 'head', 'pr'))
        for op, args in invalid_args:
            with self.subTest(op=op, args=args):
                self.assertEqual(self.dispatch(op, args)['error']['cause']['kind'], 'invalid_args')
        self.find.assert_not_called()
        self.run_act.assert_not_called()

        for op, result in [(ACT, dict(expected, revision=3)), (FIND, {}), (FIND, {'kind': 'seated'}),
                            (FIND, {'kind': 'not-current', 'cause': 'record-without-row'})]:
            with self.subTest(op=op, result=result), self.assertRaisesRegex(ValueError, 'invalid_response'):
                w.encode_api_response({'request_id': '2', 'result': result}, self.registry, op, None)
        class InvalidRevision(slips.Answer):
            def __post_init__(self):
                pass
        with self.assertRaises(TypeError):
            act.act_answer_wire(InvalidRevision('deny', 'authority.slip-missing', 'why', 'operator', 'slip-1', True))
        for cause, project in [('project-unreadable', None), ('ended', 'p-1')]:
            with self.subTest(cause=cause), self.assertRaises(ValueError):
                act.seat_find_answer(lookup.SeatFind('not-current', None, None, project, None, cause))

    def test_act_reruns_probe(self):
        self.find.return_value = replace(FOUND, seat_id='s-other')
        result = self.dispatch(ACT, ACT_ARGS)['result']
        self.find.assert_called_once_with('codex', 'h-1', 's-1', deadline_at_ms=1700000000000)
        self.assertEqual((result['outcome'], result['code']), ('held', 'authority.session-not-current'))
        self.assertEqual((result['reason'], result['remedy']),
                         slips.session_not_current_words('record-other-seat', None))
        self.run_act.assert_not_called()

        self.find.return_value = lookup.SeatFind('no-seat', None, None, None, None, None)
        result = self.dispatch(ACT, ACT_ARGS)['result']
        self.assertEqual((result['outcome'], result['code']), ('held', 'authority.session-not-current'))
        self.assertEqual((result['reason'], result['remedy']),
                         slips.session_not_current_words('record-without-row', None))
        self.run_act.assert_not_called()

        self.find.return_value = lookup.decide(
            (lookup.LedgerRows('p-1', 'v3', (), (), True),), frozenset({'p-2'}), 's-1')
        result = self.dispatch(ACT, ACT_ARGS)['result']
        reason, remedy = slips.session_not_current_words('project-unreadable', 'p-2')
        self.assertIn('p-2', reason)
        self.assertIn('p-2', remedy)
        self.assertEqual(result, {'outcome': 'held', 'code': 'authority.session-not-current',
                                  'reason': reason, 'remedy': remedy, 'unblocker': 'operator',
                                  'slip_id': None, 'revision': None})
        ended = slips.session_not_current_words('ended', None)
        self.assertNotEqual((result['reason'], result['remedy']), ended)
        self.run_act.assert_not_called()

    def test_lookup_never_acts(self):
        self.assertEqual(self.dispatch(FIND, FIND_ARGS)['result']['kind'], 'seat')
        self.run_act.assert_not_called()

    def test_refused_sign_in_id_is_no_seat(self):
        session = 'é' * 256
        self.assertIsInstance(api_registry.validate_type(self.registry, d.TypeRef('OpaqueId'), session),
                              api_registry.ValidationFailure)
        self.find.side_effect = lambda host, session, record, **kwargs: lookup.decide((), frozenset(), record)
        args = dict(FIND_ARGS, host_session_id=session)
        self.assertEqual(self.dispatch(FIND, args)['result'], {'kind': 'no-seat'})
        self.assertEqual(self.dispatch(FIND, dict(args, record_seat_id='s-1'))['result'],
                         {'kind': 'not-current', 'cause': 'record-without-row', 'project_id': None})

    def test_answer_wire_refuses_non_answer_code(self):
        from unittest.mock import patch

        for code in ('authority.no-bundle', 'authority.plan.changed'):
            answer = slips.Answer('held', code, 'fixture reason', 'operator', None, None)
            with self.subTest(code=code):
                with patch.object(errors, 'authority_remedy', create=True) as lookup_remedy:
                    with self.assertRaises(KeyError) as raised:
                        act.act_answer_wire(answer)
                    self.assertEqual(raised.exception.args, (code,))
                    lookup_remedy.assert_not_called()

    def test_answer_remedy_by_code(self):
        deny_job = Mock(side_effect=AssertionError('job must not be created'))
        route = lookup.RouteMatch('checkout', 'p-1', 'repo')
        other = replace(route, project_id='p-other')
        answers = [lookup.act_answer(FOUND, None, False, deny_job),
                   lookup.act_answer(FOUND, other, False, deny_job),
                   lookup.act_answer(FOUND, route, True, deny_job)]
        deny_job.assert_not_called()
        with closing(sqlite3.connect(':memory:')) as conn:
            conn.executescript("""
                CREATE TABLE repositories(id TEXT);
                INSERT INTO repositories VALUES('repo');
                CREATE TABLE seat_sessions(seat_id, occupant_id, ended_at, host, host_session_id);
                CREATE TABLE seat_occupants(id, seat_id, ended_at);
                CREATE TABLE seats(id, team_instance_id, state);
                CREATE TABLE team_instances(id, closed_at);
            """).close()
            job = lookup.ActJob(frozenset(), FOUND, route, slips.Effect('commit', None),
                                'codex', 'h-1', 1, lambda: 0, 0)
            answers.append(job.run(conn).value)
            conn.execute("INSERT INTO seat_sessions VALUES('s-1', 'o-1', NULL, 'codex', 'h-1')").close()
            conn.commit()
            answers.append(job.run(conn).value)
            failing = Mock(wraps=conn)
            failing.execute.side_effect = sqlite3.OperationalError('fault')
            answers.append(lookup._prompt_void(failing, None).value)
        codes = ('checkout-unregistered', 'cross-project-commit', 'project-stopped',
                 'session-not-current', 'session-not-current', 'check-unavailable')
        for answer, code in zip(answers, codes, strict=True):
            with self.subTest(code=code):
                self.assertEqual(answer.code, 'authority.' + code)
                wire = act.act_answer_wire(answer)
                self.assertEqual(wire['remedy'], strings.render(f'error-authority-{code}-remedy'))
                self.assertNotEqual(wire['remedy'], wire['reason'])
        first, second = map(act.act_answer_wire, answers[3:5])
        self.assertNotEqual(first['reason'], second['reason'])
        self.assertEqual(first['remedy'], second['remedy'])
        unavailable = lookup._late_job().value
        self.assertEqual(act.act_answer_wire(unavailable)['remedy'], unavailable.remedy)

    def test_seat_find_refused_probe_is_runtime_not_ready(self):
        self.find.return_value = lookup.ProbeRefused(frozenset({'p-unread'}))
        error = self.dispatch(FIND, FIND_ARGS)['error']
        self.assertEqual((error['code'], error['cause']['kind']),
                         ('E_API_UNAVAILABLE', 'runtime_not_ready'))
        self.run_act.assert_not_called()

    def test_act_does_not_act_on_refused_or_unanswerable_probe(self):
        code = 'seat-found-unavailable'
        reason, remedy = slips.unavailable_words(code)
        expected = {'outcome': 'unavailable', 'code': code, 'reason': reason,
                    'unblocker': None, 'remedy': remedy, 'slip_id': None, 'revision': None}
        for found in (lookup.ProbeRefused(frozenset({'p-unread'})),
                      lookup.SeatFind('unanswerable', None, None, None, None, None)):
            with self.subTest(found=found):
                self.find.return_value = found
                self.assertEqual(self.dispatch(ACT, ACT_ARGS)['result'], expected)
                self.run_act.assert_not_called()

    def scan_fixture(self, routes, results):
        port = Mock()
        port.read_catalogue.return_value = [
            SimpleNamespace(project_id=project, name=project, state=state)
            for project, state in routes
        ]
        read_projects = []

        def read_declared(declaration, callback):
            self.assertIsNone(declaration.catalogue)
            (project, mode), = declaration.ledgers.items()
            self.assertEqual(mode, 'read')
            read_projects.append(project)
            value = results[project]
            if isinstance(value, BaseException):
                raise value
            return callback({project: value})

        port.read_declared.side_effect = read_declared
        return port, read_projects

    def test_probe_stops_at_deadline(self):
        port, seen = self.scan_fixture([('p-b', 'active'), ('p-a', 'active'),
                                       ('p-c', 'creating')], {'p-a': object()})
        ticks = iter((1, 11))
        rows = lookup.LedgerRows('p-a', 'p-a', (), (), False)
        with patch.object(lookup, 'read_ledger', return_value=rows):
            result = act.probe(port, 'codex', 'h', None, deadline_at_ms=10,
                               clock_ms=lambda: next(ticks))
        self.assertEqual(result, lookup.ProbeRefused(frozenset({'p-b'})))
        self.assertEqual(seen, ['p-a'])
        port.submit_declared.assert_not_called()

    def test_probe_unreadable_project_refuses(self):
        for failure in (api_writer.WriterUnavailable('project_not_served'),
                        api_writer.WriterUnavailable('busy'),
                        api_writer.WriterUnavailable('store_held'),
                        api_writer.WriterUnavailable('closed'),
                        store_layout.LayoutFault('missing'), store_layout.LayoutFault('wrong-project'),
                        store_layout.LayoutFault('no-project-row'), api_writer.UndeclaredFile(),
                        errors.error_for('E-SCHEMA-MISMATCH', found='other ledger definitions')):
            with self.subTest(failure=failure):
                port, seen = self.scan_fixture([('p-a', 'active'), ('p-b', 'creating')], {'p-a': failure})
                context = SimpleNamespace(port=port, clock=lambda: 1)
                response = self.dispatch(FIND, FIND_ARGS, act.act_port_factory(context))
                self.assertEqual(response['error']['cause'], {'kind': 'runtime_not_ready'})
                self.assertEqual(seen, ['p-a'])
        port, seen = self.scan_fixture([('p-b', 'creating')], {})
        self.assertEqual(act.probe(port, 'codex', 'h', None, deadline_at_ms=10, clock_ms=lambda: 1),
                         lookup.SeatFind('no-seat', None, None, None, None, None))
        self.assertEqual(seen, [])

    def test_probe_answer_stands_beside_unreadable_project(self):
        p_a, p_b, p_c = 'p-a', 'p-b', 'p-c'
        unread = api_writer.WriterUnavailable('project_not_served')
        ledger = {project: object() for project in (p_a, p_b, p_c)}
        readers = {p_a: ledger[p_a], p_b: unread, p_c: unread}
        store, seen = self.scan_fixture([(p, 'active') for p in (p_c, p_b, p_a)], readers)
        routes = store.read_catalogue.return_value
        route = lookup.RouteMatch('checkout', p_a, 'repo')
        store.read_catalogue.side_effect = lambda callback: routes if callback is store_layout.project_routes else (route, False)
        store.submit_callee.return_value = api_writer.JobOutcome(True, ALLOW)
        posted = Mock(return_value=True)
        wired = act.act_port_factory(SimpleNamespace(port=store, clock=lambda: 1, post=posted))
        bound = lookup.LedgerRows(p_a, 'A', (lookup.SeatHit('s-1', 'team.seat'),), (), False)
        ended = replace(bound, binding=(), ended=True)
        unbound = replace(bound, binding=(), unbound=(lookup.UnboundHit('s-1', 'team.seat', 'stood-down'),))
        nothing = replace(ended, ended=False)
        b_bound = lookup.LedgerRows(p_b, 'B', (lookup.SeatHit('s-1', 'team.seat'),), (), False)
        cases = {p_a: bound, p_b: b_bound}

        def expect_find(record, value):
            count = len(seen)
            result = self.dispatch(FIND, dict(FIND_ARGS, record_seat_id=record), wired)
            self.assertEqual(result['result'], value)
            self.assertEqual(seen[count:], [p_a, p_b, p_c])

        with (patch.object(lookup, 'read_ledger', side_effect=lambda _c, project, *_: cases[project]),
              patch.object(act, 'monotonic_ms', return_value=1)):
            expect_find(None, dict(kind='seat', seat_id='s-1', seat_address='team.seat',
                                   project_id=p_a, project_name='A'))
            posted.assert_called_once()
            self.assertEqual(posted.call_args.args[0].args['subkind'], 'seat_record_missing')
            args = dict(ACT_ARGS, project_id=p_a)
            self.assertEqual(self.dispatch(ACT, args, wired)['result']['outcome'], 'allow')
            store.submit_callee.assert_called_once()
            posted.reset_mock()
            cases[p_a] = unbound
            expect_find(None, dict(kind='not-current', cause='stood-down', project_id=None))
            cases[p_a] = ended
            expected = dict(kind='not-current', cause='project-unreadable', project_id=p_b)
            for record in (None, 's-1'):
                with self.subTest(record=record):
                    expect_find(record, expected)
            posted.assert_not_called()
            why, remedy = slips.session_not_current_words('project-unreadable', p_b)
            held = self.dispatch(ACT, args, wired)['result']
            self.assertEqual((held['outcome'], held['reason'], held['remedy']), ('held', why, remedy))
            cases[p_a] = nothing
            result = self.dispatch(FIND, dict(FIND_ARGS, record_seat_id='s-1'), wired)
            self.assertEqual(result['error']['cause'], {'kind': 'runtime_not_ready'})
            posted.assert_not_called()
            store.submit_callee.assert_called_once()
            # B is readable again. Its binding can now name the seat and act.
            cases[p_a] = ended
            readers[p_b] = ledger[p_b]
            route = lookup.RouteMatch('checkout', p_b, 'repo')
            for record in (None, 's-1'):
                expect_find(record, dict(kind='seat', seat_id='s-1', seat_address='team.seat',
                                         project_id=p_b, project_name='B'))
            posted.assert_called_once()
            args = dict(ACT_ARGS, project_id=p_b)
            self.assertEqual(self.dispatch(ACT, args, wired)['result']['outcome'], 'allow')
            self.assertEqual(store.submit_callee.call_count, 2)

    def test_wired_port_catalogue_refused(self):
        factory = self.build.composition.port_factories['act']
        store = Mock()
        store.read_catalogue.side_effect = api_writer.WriterUnavailable('store_held')
        port = factory(SimpleNamespace(port=store, clock=lambda: 1))
        error = self.dispatch(FIND, FIND_ARGS, port)['error']
        self.assertEqual((error['code'], error['cause']['kind']),
                         ('E_API_UNAVAILABLE', 'runtime_not_ready'))
        self.assertEqual(self.dispatch(ACT, ACT_ARGS, port)['result']['code'], 'seat-found-unavailable')
        store.read_declared.assert_not_called()
        store.submit_callee.assert_not_called()

    @staticmethod
    def notice_found(form):
        return FOUND if form == 'seat' else lookup.SeatFind(form, None, None, None, None, None)

    def test_notice_raise_shape(self):
        sid = 'session'
        digest = hashlib.sha256(sid.encode()).hexdigest()
        for form, kind, pins, condition, key in (
            ('seat', 'seat_record_missing', {'seat_id': 's-1'}, {'seat_id': 's-1'},
             'seat_record_missing:s-1:' + digest),
            ('unanswerable', 'seat_ambiguous', {}, {'host': 'codex'}, 'seat_ambiguous:codex:' + digest),
        ):
            with self.subTest(form=form):
                post = Mock(return_value=True)
                act.post_notice(post, self.notice_found(form), 'codex', sid, None)
                post.assert_called_once()
                entry, = post.call_args.args
                self.assertEqual((entry.principal.service, entry.call, entry.dedupe_key),
                                 ('act_lookup', 'raise', key))
                unique = entry.args['operation_key']
                expected = dict(kind='notice', subkind=kind, project_id=None, actor_address=None,
                                condition_key=condition | {'session_digest': digest}, pins=pins,
                                texts={'sentence': kind}, operation_key=unique)
                self.assertEqual(entry.args, expected)
                self.assertTrue(act_lookup_args_valid(kind, entry.args['condition_key'], entry.args['pins']))
                self.assertFalse(act_lookup_args_valid(
                    kind, entry.args['condition_key'] | {'extra': 'unrecognized'}, entry.args['pins']))
                if form == 'seat':
                    self.assertEqual(entry.args['pins']['seat_id'], entry.args['condition_key']['seat_id'])
                    self.assertEqual(set(entry.args['condition_key']), {'seat_id', 'session_digest'})

    def test_notice_key_hashes_session_id(self):
        sid = 'secret line\n' + 'x' * 1000
        digest = hashlib.sha256(sid.encode()).hexdigest()
        for form in ('seat', 'unanswerable'):
            post = Mock(return_value=True)
            act.post_notice(post, self.notice_found(form), 'codex', sid, None)
            entry, = post.call_args.args
            self.assertEqual(entry.args['condition_key']['session_digest'], digest)
            self.assertTrue(entry.dedupe_key.endswith(':' + digest))
            self.assertNotIn(repr(sid)[1:-1], repr(entry.args) + entry.dedupe_key)
            with patch.object(strings, 'report_diagnostic') as diagnostic:
                entry.on_result(p.ComponentRefusal('E_QUEUE_INVALID', 'kind_not_raisable'))
            diagnostic.assert_called_once()
            logged, = diagnostic.call_args.args
            self.assertEqual(logged.args, (entry.args['subkind'], 'E_QUEUE_INVALID'))
            self.assertNotIn(repr(sid)[1:-1], repr(logged))

    def test_record_presence_decides_notice(self):
        post = Mock(return_value=True)
        act.post_notice(post, FOUND, 'codex', 's', 's-1')
        act.post_notice(post, self.notice_found('no-seat'), 'codex', 's', None)
        post.assert_not_called()
        act.post_notice(post, FOUND, 'codex', 's', None)
        self.assertEqual(post.call_args.args[0].args['subkind'], 'seat_record_missing')

    def test_operation_key_per_post(self):
        post = Mock(return_value=True)
        for sid in ('first', 'first', 'second'):
            act.post_notice(post, FOUND, 'codex', sid, None)
        first, second, third = (call.args[0] for call in post.call_args_list)
        self.assertEqual(first.dedupe_key, second.dedupe_key)
        self.assertNotEqual(first.dedupe_key, third.dedupe_key)
        self.assertEqual(len({e.args['operation_key'] for e in (first, second, third)}), 3)

    def test_probe_ambiguous_rings_once(self):
        entries = []
        rung = set()

        def post(entry):
            entries.append(entry)
            rung.add(entry.dedupe_key)
            return True

        port, _ = self.scan_fixture([('p-a', 'active'), ('p-b', 'active')],
                                    {'p-a': object(), 'p-b': object()})
        def rows(_conn, project, name, *_args):
            return lookup.LedgerRows(project, name, (lookup.SeatHit(project, 'team.seat'),), (), False)

        with patch.object(lookup, 'read_ledger', side_effect=rows):
            wired = act.act_port_factory(SimpleNamespace(port=port, clock=lambda: 1, post=post))
            for _ in range(2):
                self.assertEqual(self.dispatch(FIND, FIND_ARGS, wired)['result'], {'kind': 'unanswerable'})
        self.assertEqual(len(entries), 2)
        self.assertEqual(len(rung), 1)
        keys = [uuid.UUID(entry.args['operation_key']) for entry in entries]
        self.assertEqual([key.version for key in keys], [4, 4])
        self.assertNotEqual(*keys)

    def test_record_without_row_is_not_current(self):
        store, reads = self.scan_fixture([('p-a', 'active')], {'p-a': object()})
        rows = lookup.LedgerRows('p-a', 'p-a', (), (), False)
        port = act.act_port_factory(SimpleNamespace(port=store, clock=lambda: 1))
        with patch.object(lookup, 'read_ledger', return_value=rows):
            self.assertEqual(self.dispatch(FIND, dict(FIND_ARGS, record_seat_id='s-1'), port)['result'],
                             {'kind': 'not-current', 'cause': 'record-without-row', 'project_id': None})
            reason, remedy = slips.session_not_current_words('record-without-row', None)
            for kind, pr in (('commit', None), ('pr-merge', '84')):
                with self.subTest(kind=kind):
                    args = dict(ACT_ARGS, effect=dict(ACT_ARGS['effect'], kind=kind, pr=pr))
                    result = self.dispatch(ACT, args, port)['result']
                    self.assertEqual((result['outcome'], result['code'], result['reason'], result['remedy']),
                                     ('held', 'authority.session-not-current', reason, remedy))
        self.assertEqual(reads, ['p-a'] * 3)
        store.submit_callee.assert_not_called()

    def test_notice_never_changes_the_answer(self):
        for form in ('seat', 'unanswerable'):
            found = self.notice_found(form)
            responses = []
            for mode in ('posted', 'full', 'refused', 'sink_failed', 'post_failed'):
                def post(entry):
                    if mode == 'post_failed':
                        raise RuntimeError('not available')
                    if mode in {'refused', 'sink_failed'}:
                        entry.on_result(p.ComponentRefusal('E_QUEUE_INVALID', 'kind_not_raisable'))
                    return mode != 'full'
                diagnostic_fault = RuntimeError('diagnostics failed') if mode == 'sink_failed' else None
                with (patch.object(act, 'probe', return_value=found),
                      patch.object(strings, 'report_diagnostic', side_effect=diagnostic_fault) as diagnostic):
                    context = SimpleNamespace(port=Mock(), clock=lambda: 1, post=post)
                    responses.append(self.dispatch(FIND, FIND_ARGS, act.act_port_factory(context)))
                if mode == 'full':
                    diagnostic.assert_called_once()
                    logged, = diagnostic.call_args.args
                    subkind = 'seat_record_missing' if form == 'seat' else 'seat_ambiguous'
                    self.assertEqual(logged.args, (subkind, 'post_refused'))
            self.assertEqual(responses[1:], [responses[0]] * 4)
            self.assertEqual(responses[0]['result']['kind'], form)


class StoppedProbeTests(writer_fixtures.GuardedWriterFixture):
    def seed_bound_checkout(self):
        project = writer_fixtures.P

        def sign_in(conn):
            with closing(conn.execute(
                    'INSERT INTO team_instances (id,project_id,name,level,opened_at,opened_by)'
                    " VALUES ('team',?,'team','pair',1,'operator')", (project,))):
                pass
            probe_fixtures.ProbeTests.row(self, conn)
            conn.execute("INSERT INTO repositories VALUES ('repo', ?, 'repo')", (project,)).close()
            return api_writer.JobOutcome(True, None)

        path = store_layout.ledger_path(self.root, project)
        self.assertTrue(self.writer.submit(
            project, writer_fixtures.Job(sign_in, frozenset({str(path)}))).commit)
        common = self.root.parent / 'fixture.git'
        common.mkdir()
        marker = common / 'adt-checkout-id'
        marker.write_text('checkout\n', encoding='ascii')
        directory = common.stat()
        cat = self.catalogue_conn
        cat.execute("INSERT INTO checkout_routes VALUES ('checkout', ?, 'repo', ?, ?, ?, ?, 1, NULL, NULL, NULL)",
                    (project, str(common), str(common.parent), directory.st_dev, directory.st_ino)).close()
        cat.commit()
        return project, path, common, marker

    def dispatch_on_store(self):
        build = api_platform.build_platform()
        registry = build.registry
        runtime = p.RuntimeContext('store', 'isolated', 'runtime', '3.0.0', 'a' * 64, True,
                                   {'3.0': api_schema.export_schema(registry, '3.0')})
        discover = w.ApiRequest('1', 'protocol.connect', {'supported': {'min': '3.0', 'max': '3.0'}})
        state = p.dispatch_discovery(p.initial_connection_state(), discover, runtime, registry).state
        wired = act.act_port_factory(SimpleNamespace(port=self.writer, clock=lambda: 1))

        def dispatch(op, args):
            return p.dispatch_api(state, w.ApiRequest('2', op, args), runtime, registry,
                                  {FIND: wired, ACT: wired}).response
        return dispatch

    def test_no_record_merge_one_command(self):
        project, _, common, _ = self.seed_bound_checkout()
        with closing(store_layout.open_ledger(self.root, project)) as conn:
            records_seal.bind_existing_ledger(self, conn)
        dispatch = self.dispatch_on_store()
        with patch.object(act, 'monotonic_ms', return_value=1):
            found = dispatch(FIND, dict(FIND_ARGS, host_session_id='host-session'))['result']
            self.assertEqual((found['kind'], found['seat_address'], found['project_id']),
                             ('seat', 'team.seat', project))
            response = dispatch(ACT, dict(ACT_ARGS, host_session_id='host-session',
                                seat_id=found['seat_id'], project_id=project, git_common_dir=str(common)))
        self.assertEqual((response['result']['outcome'], response['result']['code']),
                         ('deny', 'authority.slip-missing'))

    def test_no_seat_needs_no_checkout(self):
        project, _, common, marker = self.seed_bound_checkout()
        dispatch = self.dispatch_on_store()
        absent = dict(FIND_ARGS, host_session_id='unknown-host')
        present = dict(FIND_ARGS, host_session_id='host-session')
        cases = [(common.parent / 'missing', 'authority.checkout-unregistered'),
                 (common, 'authority.checkout-unregistered'), (common, 'authority.project-stopped')]
        with patch.object(act, 'monotonic_ms', return_value=1):
            for index, (directory, expected) in enumerate(cases):
                if index == 1:
                    marker.write_text('not-registered\n', encoding='ascii')
                if index == 2:
                    marker.write_text('checkout\n', encoding='ascii')
                    self.close_project(project)
                for kind in ('commit', 'pr-merge'):
                    with self.subTest(directory=directory, expected=expected, kind=kind):
                        with patch.object(lookup, 'match_checkout', wraps=lookup.match_checkout) as checkout:
                            self.assertEqual(dispatch(FIND, absent)['result'], {'kind': 'no-seat'})
                            found = dispatch(FIND, present)['result']
                            checkout.assert_not_called()
                            self.assertEqual(found['kind'], 'seat')
                            effect = dict(ACT_ARGS['effect'], kind=kind, pr=None if kind == 'commit' else '84')
                            response = dispatch(ACT, dict(ACT_ARGS, host_session_id='host-session',
                                                seat_id=found['seat_id'], project_id=project,
                                                git_common_dir=str(directory), effect=effect))
                            self.assertEqual(response['result']['code'], expected)
                            checkout.assert_called_once()

    def close_project(self, project):
        self.assertEqual(self.writer.request_project_stop(project, 'test'), 'stopped')
        self.writer.submit_declared(api_writer.DeclaredJob(
            store_steps.Declared('written', {}), lambda _: api_writer.JobOutcome(False, None)))
        self.assertNotIn(project, self.writer.served_projects())

    def test_no_record_probe(self):
        project, path, _, _ = self.seed_bound_checkout()
        self.close_project(project)
        sidecars = [Path(str(path) + suffix) for suffix in ('-wal', '-shm')]
        declaration = store_steps.Declared(None, {project: 'read'})
        expected = lookup.SeatFind('seat', 'seat', 'team.seat', project, 'example', None)
        for crashed in (False, True):
            with self.subTest(crashed=crashed):
                self.assertEqual([p.exists() for p in sidecars], [False, False])
                if crashed:
                    child = subprocess.run(
                        [sys.executable, '-B', '-c',
                         'import os, sqlite3, sys; db=sqlite3.connect(sys.argv[1]); '
                         'db.execute("BEGIN").close(); db.execute("SELECT id FROM projects").fetchall(); '
                         'os._exit(17)', str(path)], capture_output=True, timeout=10)
                    self.assertEqual(child.returncode, 17, child.stderr)
                    self.assertEqual([p.exists() for p in sidecars], [True, True])
                    snapshots = {member: member.read_bytes() for member in [path, *sidecars]}
                    callback = Mock(side_effect=AssertionError('crash read callback ran'))
                    with self.assertRaises(api_writer.WriterUnavailable) as refusal:
                        self.writer.read_declared(declaration, callback)
                    self.assertEqual(refusal.exception.reason, 'project_not_served')
                    self.assertIsInstance(refusal.exception.__cause__, store_layout.LayoutFault)
                    self.assertEqual(refusal.exception.__cause__.cause, 'journal-unresolved')
                    callback.assert_not_called()
                    with self.subTest(check='probe marks project unread'):
                        try:
                            self.assertEqual(act.probe(self.writer, 'codex', 'host-session', None,
                                deadline_at_ms=10, clock_ms=lambda: 1),
                                lookup.ProbeRefused(frozenset({project})))
                            dispatch = self.dispatch_on_store()
                            args = dict(FIND_ARGS, host_session_id='host-session')
                            with patch.object(act, 'monotonic_ms', return_value=1):
                                actual = dispatch(FIND, args)
                                self.assertEqual(actual['error']['cause'], {'kind': 'runtime_not_ready'})
                                real_read = self.writer.read_declared

                                def no_rows(declared, read):
                                    try:
                                        return real_read(declared, read)
                                    except api_writer.WriterUnavailable:
                                        return lookup.LedgerRows(project, 'example', (), (), False)

                                with patch.object(self.writer, 'read_declared', side_effect=no_rows):
                                    mutant = dispatch(FIND, args)
                                self.assertEqual(mutant['result'], {'kind': 'no-seat'})

                                other = writer_fixtures.Q
                                self.admit_second()
                                other_path = store_layout.ledger_path(self.root, other)
                                self.writer.open_project(other)

                                def seed_ended(conn):
                                    conn.execute('INSERT INTO team_instances (id,project_id,name,level,opened_at,opened_by)'
                                                 " VALUES ('team',?,'team','pair',1,'operator')", (other,)).close()
                                    probe_fixtures.ProbeTests.row(self, conn, ended=2)
                                    conn.execute("INSERT INTO seats VALUES ('new','team','new','vacant')").close()
                                    key = api_keys.issue_occupant_key(conn, 'new', 7)
                                    return api_writer.JobOutcome(True, key)

                                signed = self.writer.submit(other, writer_fixtures.Job(
                                    seed_ended, frozenset({str(other_path)})))
                                self.assertTrue(signed.commit)
                                key_id, key_secret = signed.value
                                store_layout.add_key_route(self.catalogue_conn, key_id, other, 8)
                                self.catalogue_conn.commit()
                                expected = {'kind': 'not-current', 'cause': 'project-unreadable',
                                            'project_id': project}
                                for record in (None, 'seat'):
                                    self.assertEqual(dispatch(FIND, dict(args, record_seat_id=record))['result'],
                                                     expected)
                                service = api_sessions.SessionService(self.writer, lambda: 7,
                                                                      scan_clock=lambda: 1)
                                signing = {'host': 'codex', 'host_session_id': 'host-session',
                                           'key_id': key_id, 'key_secret': key_secret, 'operation_key': 'sign'}
                                with patch.object(self.writer, 'submit') as submit:
                                    self.assertEqual(service.run('session.sign-in', signing, None),
                                        p.ComponentRefusal('E_API_UNAVAILABLE', 'project_unreadable',
                                                           {'project_id': project}))
                                    submit.assert_not_called()
                        finally:
                            self.assertEqual({member: member.read_bytes() for member in snapshots},
                                             snapshots)
                else:
                    with self.assertRaises(store_layout.LayoutFault) as refused:
                        store_layout.open_ledger_readonly(self.root, project)
                    self.assertEqual(refused.exception.cause, 'no-writer')
                    rows = self.writer.read_declared(
                        declaration, lambda conns: lookup.read_ledger(
                            conns[project], project, 'example', 'codex', 'host-session'))
                    self.assertEqual(rows.binding, (lookup.SeatHit('seat', 'team.seat'),))
                    self.assertEqual(act.probe(self.writer, 'codex', 'host-session', None,
                                               deadline_at_ms=10, clock_ms=lambda: 1), expected)
