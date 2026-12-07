"""Closed lifecycle statuses, principal boundaries and terminal registrations."""
import json
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from relay_engine import api_platform, api_protocol, api_terminal, api_wire, operator_terminal, store_layout
from relay_engine.api_principals import OperatorPrincipal

P = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'
STOP = ('stopped', 'already_stopped', 'not_recorded', 'not_known')
START = ('started', 'not_stopped', 'started_not_served', 'still_stopped', 'not_known')


class LifecycleOperationsTests(unittest.TestCase):
    def setUp(self):
        self.registry = api_platform.build_platform().registry

    def test_by_form(self):
        from relay_engine.api_lifecycle import make_by

        for purpose in ('engine_stop', 'engine_start', 'project_stop', 'project_start'):
            for surface in ('terminal', 'page'):
                self.assertEqual(make_by(purpose, surface), f'{purpose}|{surface}')
        for purpose, surface in (('engine_stop', 'instructed'), ('bad|purpose', 'page'),
                                 ('project_stop', 'frank_panel')):
            with self.assertRaises(ValueError):
                make_by(purpose, surface)

    def test_handlers_registered_for_three_purposes(self):
        from relay_engine.api_lifecycle import LifecycleService

        acts = api_terminal.TerminalActs()
        acts.register_ports((LifecycleService(Mock(), None),))
        self.assertEqual([name for name in operator_terminal.PURPOSES if acts.handler(name)],
                         ['engine_stop', 'project_stop', 'project_start'])
        self.assertIn('engine_start', operator_terminal.PURPOSES)
        self.assertIsNone(acts.handler('engine_start'))

    def test_project_act_answer_mapping(self):
        from relay_engine.api_lifecycle import LifecycleService

        store = Mock()
        lifecycle = LifecycleService(store, None)
        for mode, values in (('stop', STOP), ('start', START)):
            name = f'engine.project-{mode}'
            args = {'project_id': P}
            write = getattr(store, f'request_project_{mode}')
            acts = api_terminal.TerminalActs()
            acts.register_ports((lifecycle,))
            run, _ = acts.handler(f'project_{mode}')
            for value in values:
                with self.subTest(operation=name, value=value):
                    write.return_value = value
                    page = self.registry.handlers[name](args, OperatorPrincipal('page'),
                                                         SimpleNamespace(lifecycle=lifecycle))
                    terminal = run(OperatorPrincipal('terminal'), args)
                    frame = api_wire.encode_api_response({'request_id': '1', 'result': page},
                                                         self.registry, name, None)
                    self.assertEqual(json.loads(frame[4:])['result'], {'result': value})
                    self.assertEqual(terminal, page)
                    self.assertEqual(write.call_args.args, (P, f'project_{mode}|terminal'))
            with self.assertRaises(ValueError):
                api_wire.encode_api_response({'request_id': '1', 'result': {'result': 'outside'}},
                                             self.registry, name, None)
            write.return_value = 'outside'
            rejected = run(OperatorPrincipal('terminal'), args)
            self.assertEqual(rejected, api_protocol.ComponentRefusal('E_API_INTERNAL', 'handler_fault'))

    def test_service_projects_is_the_one_builder(self):
        from relay_engine.api_lifecycle import LifecycleService

        routes = [
            SimpleNamespace(project_id='z-id', name='Zulu', state='active'),
            SimpleNamespace(project_id='a-id', name='Alpha', state='active'),
            SimpleNamespace(project_id='m-id', name='Bravo', state='active'),
            SimpleNamespace(project_id='omit', name='Charlie', state='creating'),
        ]
        stops = [SimpleNamespace(project_id='a-id', scope='project',
                                 stopped_at='2001-02-03T04:05:06+00:00')]
        store = Mock()
        store.read_declared.side_effect = lambda _, read: read({'catalogue': 'snapshot'})
        store.served_projects.return_value = frozenset({'z-id', 'a-id'})
        projection = api_platform.service_projects(routes, stops, store.served_projects())
        self.assertEqual(projection, [
            {'project_id': 'z-id', 'name': 'Zulu', 'state': 'served', 'stopped_since': None},
            {'project_id': 'a-id', 'name': 'Alpha', 'state': 'stopped', 'stopped_since': '2001-02-03T04:05:06Z'},
            {'project_id': 'm-id', 'name': 'Bravo', 'state': 'not_served_yet', 'stopped_since': None},
        ])
        with (patch.object(store_layout, 'project_routes', return_value=routes),
              patch.object(store_layout, 'open_stops', return_value=stops),
              patch.object(api_platform, 'service_projects', wraps=api_platform.service_projects) as builder):
            status = self.registry.handlers['engine.status'](
                {}, None, SimpleNamespace(lifecycle=LifecycleService(store, None)))
        builder.assert_called_once_with(routes, stops, store.served_projects())
        self.assertEqual(status['projects'], projection)

    def test_engine_acts_wire_spelling(self):
        for name, literal in (
                ('engine.stop', b'{"request_id":"1","result":{"result":"stopping"}}'),
                ('engine.project-stop', b'{"request_id":"1","result":{"result":"stopped"}}'),
                ('engine.project-start', b'{"request_id":"1","result":{"result":"started"}}')):
            with self.subTest(operation=name):
                encoded = api_wire.encode_api_response(json.loads(literal), self.registry, name, None)
                self.assertEqual(encoded[4:], literal)
                with self.assertRaises(ValueError):
                    api_wire.encode_api_response({'request_id': '1', 'result': {'result': True}},
                                                 self.registry, name, None)

    def test_page_principal_only(self):
        port = Mock()
        for name, args in (('engine.stop', {}), ('engine.project-stop', {'project_id': P}),
                           ('engine.project-start', {'project_id': P})):
            for principal in (None, OperatorPrincipal('terminal'), OperatorPrincipal('frank_panel')):
                outcome = self.registry.handlers[name](args, principal, port)
                self.assertEqual(outcome, api_protocol.ComponentRefusal('E_API_AUTH', 'not_signed_in'))
        self.assertEqual(port.mock_calls, [])
