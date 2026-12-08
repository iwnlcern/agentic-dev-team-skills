"""Terminal purpose registration and dispatch through a running isolated service."""
import base64
from dataclasses import replace
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from relay_engine import api_platform, api_protocol, api_service, api_wire, jcs
from relay_engine.api_principals import OperatorPrincipal, ServicePrincipal
from relay_engine.operator_queue import component, records
from relay_engine.tests import test_api_service


CHALLENGE = 'operator.terminal-challenge'
ACT = 'operator.terminal-act'
PURPOSES = {
    'queue.answer', 'queue.open', 'queue.dismiss', 'queue.dismiss_all',
    'queue.go_ahead_without_review', 'queue.waive_verification',
}


class TestQueueTerminalActs(unittest.TestCase):
    def setUp(self):
        self.terminal_principal = OperatorPrincipal('terminal')

    def fixture(self, components=None):
        fixture = test_api_service.ApiServiceTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        fixture.service.components = components
        return fixture

    def start(self, components=None):
        fixture = self.fixture(components)
        ready = fixture.service.start()
        self.assertTrue(ready and Path(ready).is_file())
        queue = fixture.service.operation_ports['queue.answer']
        queue.runtime.ready = True
        return fixture.service

    def dispatch(self, service, operation, args, principal=None):
        connected = service._dispatch(
            api_protocol.initial_connection_state(),
            api_wire.ApiRequest('1', 'protocol.connect', {'supported': {'min': '3.0', 'max': '3.0'}}))
        self.assertEqual(connected.state.phase, 'connected')
        return service._dispatch(connected.state, api_wire.ApiRequest('2', operation, args),
                                 principal=principal).response

    def act(self, service, purpose, args):
        challenge = self.dispatch(service, CHALLENGE, {})['result']
        params = dict(challenge_id=challenge['challenge_id'], purpose=purpose,
                      args_base64=base64.b64encode(jcs.jcs_encode(args)).decode('ascii'),
                      signature_base64=base64.b64encode(b'isolated-test').decode('ascii'))
        terminal = service.operation_ports[ACT]
        with patch.object(terminal, '_verify', return_value=self.terminal_principal):
            response = self.dispatch(service, ACT, params)
        if 'result' in response:
            return json.loads(base64.b64decode(response['result']['result_base64']))
        return response['error']

    def raise_item(self, service, kind):
        if kind == 'notice':
            subkind = 'doorbell_off'
            principal = ServicePrincipal('engine_liveness')
            key = {'seat_id': 'planner', 'generation': 1}
            tag = 'pr5'
        elif kind == 'merge_go_ahead':
            subkind = None
            principal = ServicePrincipal('authority_service')
            key = {'claim_id': 'claim', 'head': 'head'}
            tag = 'pr2'
        else:
            self.assertEqual(kind, 'verification_held')
            subkind = None
            principal = ServicePrincipal('authority_service')
            key = {'claim_relay_id': 'claim', 'request_relay_id': 'request'}
            tag = 'pr2'
        queue = service.operation_ports['queue.answer']
        pins = key
        if kind == 'merge_go_ahead':
            pins = dict(key, repository_id='repo', pr=1, target_branch='main')
        elif kind == 'verification_held':
            pins = dict(claim_relay_id=key['claim_relay_id'], claim_kind='design',
                        expected_request_relay_id=key['request_relay_id'])
        request = records.RaiseRequest(kind, subkind, test_api_service.P,
                                       {'sentence': 'Isolated test item'}, pins, key, kind)
        item = queue.port.catalogue(lambda conn: records.raise_item(
            conn, principal, request, 10_001, enabled=frozenset({tag})))
        self.assertIsInstance(item, records.RaiseResult)
        return item.item_id

    def rows(self, service, sql, params=()):
        port = service.operation_ports['queue.answer'].port
        return tuple(port.read_catalogue(lambda conn: records._rows(conn, sql, params)))

    def snapshot(self, service):
        return (
            self.rows(service, 'SELECT * FROM queue_items ORDER BY item_id'),
            self.rows(service, 'SELECT * FROM queue_receipts ORDER BY receipt_id'),
            self.rows(service, 'SELECT * FROM queue_events ORDER BY position'),
            self.rows(service, 'SELECT * FROM queue_answers ORDER BY answer_id'),
        )

    @staticmethod
    def item_args(item_id, key):
        return dict(item_id=item_id, expected_revision='1', operation_key=key)

    def assert_choice_refusal(self, response):
        self.assertEqual((response.get('code'), response.get('cause', {}).get('kind')),
                         ('E_QUEUE_INVALID', 'choice_not_allowed'))

    def test_six_registered(self):
        registrations = {}
        register = component.QueueService.terminal_registrations

        def capture(queue):
            claimed = tuple(register(queue))
            registrations[queue] = claimed
            return claimed

        # Capture the exact handler objects the queue hands to the composed service.
        with patch.object(component.QueueService, 'terminal_registrations', capture):
            service = self.start()
        queue = service.operation_ports['queue.answer']
        claimed = registrations[queue]
        acts = service.operation_ports[ACT]._acts
        self.assertEqual({purpose for purpose, _, _ in claimed}, PURPOSES)
        for purpose, handler, limit in claimed:
            with self.subTest(purpose=purpose):
                self.assertEqual(acts.handler(purpose), (handler, limit))

    def test_answer_purpose_refuses_waiver_choice(self):
        service = self.start()
        for kind, purpose, choice in (
                ('merge_go_ahead', 'queue.go_ahead_without_review', 'go_ahead_without_review'),
                ('verification_held', 'queue.waive_verification', 'waive')):
            with self.subTest(purpose=purpose):
                item_id = self.raise_item(service, kind)
                args = dict(self.item_args(item_id, kind + '-answer'), answer={'choice': choice})
                before = self.snapshot(service)
                self.assert_choice_refusal(self.act(service, 'queue.answer', args))
                self.assertEqual(self.snapshot(service), before)
                accepted = self.act(service, purpose, args)
                if kind == 'merge_go_ahead':
                    self.assert_choice_refusal(accepted)
                    self.assertEqual(self.snapshot(service), before)
                    continue
                self.assertEqual(accepted.get('state'), 'applying', accepted)
                self.assertEqual(self.rows(service, 'SELECT item_id FROM queue_answers WHERE item_id=?',
                                           (item_id,)), ((item_id,),))

    def test_waiver_purposes_bind_their_choice(self):
        service = self.start()
        for kind, purpose, correct in (
                ('merge_go_ahead', 'queue.go_ahead_without_review', 'go_ahead_without_review'),
                ('verification_held', 'queue.waive_verification', 'waive')):
            item_id = self.raise_item(service, kind)
            before = self.snapshot(service)
            for wrong in ('go_ahead', 'go_ahead_without_review', 'waive', 'deny', None):
                if wrong == correct:
                    continue
                with self.subTest(purpose=purpose, choice=wrong):
                    args = dict(self.item_args(item_id, 'wrong-' + kind),
                                answer={'choice': wrong} if wrong is not None else {'text': 'No choice'})
                    self.assert_choice_refusal(self.act(service, purpose, args))
                    self.assertEqual(self.snapshot(service), before)

    def test_principal_is_the_terminal_one(self):
        service = self.start()
        item_id = self.raise_item(service, 'merge_go_ahead')
        args = dict(self.item_args(item_id, 'terminal-answer'), answer={'choice': 'go_ahead'})
        queue = service.operation_ports['queue.answer']
        with patch.object(queue, 'run', wraps=queue.run) as run:
            result = self.act(service, 'queue.answer', args)
        self.assertEqual(result.get('state'), 'applying', result)
        run.assert_called_once()
        self.assertIs(run.call_args.args[2], self.terminal_principal)
        row, = self.rows(service, "SELECT principal_kind, principal_id, detail FROM queue_events"
                         " WHERE item_id=? AND event_kind='answered'", (item_id,))
        self.assertEqual(row[:2], ('operator', 'operator'))
        self.assertEqual(json.loads(row[2]), {'surface': 'terminal'})

    def test_unhandled_without_registration(self):
        queue = component.queue_component()

        def plain_port(context):
            original = queue.port_factory(context)
            return SimpleNamespace(run=original.run, runtime=original.runtime, port=original.port)

        components = tuple(replace(queue, port_factory=plain_port) if source.owner == 'console' else source
                           for source in api_platform.platform_components())
        unregistered = self.start(components)
        response = self.act(unregistered, 'queue.answer', {})
        self.assertEqual((response.get('code'), response.get('cause', {}).get('kind')),
                         ('E_TERMINAL_INVALID', 'purpose_unhandled'))
        registered = self.start()
        self.assertIsNotNone(registered.operation_ports[ACT]._acts.handler('queue.answer'))

    def test_dismiss_all_purpose_dispatches_registered_operation(self):
        service = self.start()
        notice_id = self.raise_item(service, 'notice')
        highwater, = self.rows(service, 'SELECT MAX(position) FROM queue_events')[0]
        args = dict(scope='machine', up_to_event_position=str(highwater), operation_key='dismiss-all')
        before = self.snapshot(service)
        self.assertIsNone(service.registry.operation('queue.dismiss_all'))
        wrong = self.dispatch(service, 'queue.dismiss_all', args, self.terminal_principal)
        self.assertEqual(wrong['error']['cause']['kind'], 'invalid_envelope')
        self.assertEqual(self.snapshot(service), before)
        with patch.object(api_protocol, 'dispatch_api', wraps=api_protocol.dispatch_api) as dispatch:
            result = self.act(service, 'queue.dismiss_all', args)
        self.assertEqual(result.get('item_ids'), [notice_id], result)
        act_calls = [call for call in dispatch.call_args_list
                     if call.args[1].op == 'queue.dismiss-all']
        self.assertEqual(len(act_calls), 1)
        self.assertEqual(act_calls[0].args[1].args, args)
        self.assertIs(act_calls[0].kwargs['principal'], self.terminal_principal)
        self.assertEqual(self.rows(service, "SELECT principal_kind, principal_id FROM queue_receipts"
                                   " WHERE operation='queue.dismiss_all'"), (('operator', 'operator'),))
        self.assertEqual(self.rows(service, 'SELECT event_kind, principal_kind, detail FROM queue_events'
                                   ' WHERE item_id=? ORDER BY position', (notice_id,)),
                         (('raised', 'service', None), ('dismissed_all', 'operator', None)))

    def test_terminal_registrations_are_per_service(self):
        components = api_platform.platform_components()
        first, second = self.start(components), self.start(components)
        first_port, second_port = first.operation_ports[ACT], second.operation_ports[ACT]
        self.assertIsNot(first_port._acts, second_port._acts)
        first_notice = self.raise_item(first, 'notice')
        self.raise_item(second, 'notice')
        untouched = self.snapshot(second)
        opened = self.act(first, 'queue.open', self.item_args(first_notice, 'first-open'))
        self.assertEqual(opened.get('item_id'), first_notice, opened)
        self.assertEqual(self.snapshot(second), untouched)
        # This is what the second registration would have hit on a shared registry.
        registered, bound = first_port._acts.handler('queue.open')
        with self.assertRaises(ValueError):
            first_port._acts.register('queue.open', registered, max_result_bytes=bound)

    def test_platform_terminal_registration_uses_the_routed_port(self):
        received = []

        def registrations(port):
            def act(principal, args):
                received.append((port, principal, args))
                return {'has_open_at': callable(port.open_at)}

            return (('engine_start', act, 256),)

        with patch.object(api_platform.PlatformPort, 'terminal_registrations',
                          registrations, create=True):
            service = self.start()
        args = {'root': '/isolated'}
        self.assertEqual(self.act(service, 'engine_start', args), {'has_open_at': True})
        [(port, principal, submitted)] = received
        self.assertIs(port, service.operation_ports['console.open-at'])
        self.assertIs(principal, self.terminal_principal)
        self.assertEqual(submitted, args)

    def test_terminal_registration_refusals_stop_start(self):
        def registering_port(purpose, limit=256):
            def factory(_context):
                def handler(_principal, _args):
                    self.fail('a startup registration must not run the handler')
                return SimpleNamespace(terminal_registrations=lambda: ((purpose, handler, limit),))
            return factory

        for name in ('duplicate', 'unknown', 'bound'):
            with self.subTest(case=name):
                components = tuple(
                    replace(source, port_factory=registering_port('queue.open'))
                    if source.owner == 'platform' and name == 'duplicate' else
                    replace(source, port_factory=registering_port(
                        'queue.not_registered' if name == 'unknown' else 'queue.open',
                        0 if name == 'bound' else 256))
                    if source.owner == 'console' else source
                    for source in api_platform.platform_components())
                fixture = self.fixture(components)
                try:
                    with self.assertRaises(api_service.ServiceStartRefused):
                        fixture.service.start()
                    self.assertFalse(list(fixture.base.rglob('ready.json')))
                finally:
                    fixture.doCleanups()

    def test_unregistered_purpose_still_unhandled(self):
        service = self.start()
        error = self.act(service, 'seat_unseat', {})
        self.assertEqual(error['cause']['kind'], 'purpose_unhandled')
