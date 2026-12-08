"""Act lookup's component, wire contract and fail-closed dispatch seam."""
from contextlib import closing
from dataclasses import replace
import sqlite3
import unittest
from unittest.mock import Mock

import relay_engine.api_act as act
from relay_engine import (
    act_lookup as lookup, api_compose, api_definitions as d,
    api_platform, api_protocol as p, api_registry, api_schema, api_wire as w,
    errors, slips, strings,
)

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
            FOUND, '/checkout/.git', slips.Effect('pr-merge', None, 'refs/heads/x', 84, 'abc'),
            host='codex', host_session_id='h-1', deadline_at_ms=1700000000000)
        self.run_act.return_value = ALLOW
        nullable_target = dict(ACT_ARGS, effect=dict(ACT_ARGS['effect'], target=None))
        self.assertEqual(self.dispatch(ACT, nullable_target)['result'],
                         {'outcome': 'allow', 'code': None, 'reason': None, 'unblocker': None,
                          'remedy': None, 'slip_id': None, 'revision': None})
        self.assertEqual(self.run_act.call_count, 2)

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

    def test_unwired_port_refuses_without_doing_store_work(self):
        factory = self.build.composition.port_factories['act']
        for make_port in (act.act_port_factory, factory):
            context = Mock()
            port = make_port(context)
            for op, args in ((FIND, FIND_ARGS), (ACT, ACT_ARGS)):
                with self.subTest(factory=make_port, op=op):
                    error = self.dispatch(op, args, port)['error']
                    self.assertEqual((error['code'], error['cause']['kind']),
                                     ('E_API_UNAVAILABLE', 'runtime_not_ready'))
            self.assertEqual(context.mock_calls, [])
