"""Terminal purpose registration and dispatch through a running isolated service."""
import base64
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
import io
import json
from pathlib import Path
import runpy
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from relay_engine import api_platform, api_protocol, api_service, api_wire, api_xproject, jcs, lifecycle_paths
from relay_engine.api_client import ApiErrorValue
from relay_engine.api_principals import OperatorPrincipal, ServicePrincipal
from relay_engine.operator_queue import component, records
from relay_engine.tests import test_api_service


CHALLENGE = 'operator.terminal-challenge'
ACT = 'operator.terminal-act'
PURPOSES = {
    'queue.answer', 'queue.open', 'queue.dismiss', 'queue.dismiss_all',
    'queue.go_ahead_without_review', 'queue.waive_verification',
    'queue.allows', 'queue.revoke',
}


def standing_allow_frame_over_cap():
    template = dict(sender_project_id='src', receiver_project_id='0000',
                    granted_at='1', revision='1', restore_job='')
    limit = 65536
    frame = {'rows': [], 'unreadable': []}
    overhead = len(jcs.jcs_encode(frame))
    row_bytes = len(jcs.jcs_encode(template)) + 1
    frame['rows'] = [dict(template, receiver_project_id=f'{index:04d}')
                     for index in range((limit - overhead) // row_bytes - 1)]
    padding = limit + 1 - len(jcs.jcs_encode(frame)) - 2
    assert 1 <= padding <= 256
    frame['unreadable'] = ['p' * padding]
    assert len(jcs.jcs_encode(frame)) == limit + 1
    rows = tuple(api_xproject.AllowRow('src', row['receiver_project_id'], 1, 1, '')
                 for row in frame['rows'])
    producer = api_xproject.CurrentAllows(rows, tuple(frame['unreadable']))
    return frame, producer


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
            pins = dict(key, repository_id='repo', pr=1, target_branch='main',
                        verification_state='pending', blocking_findings=[], reviewer='assigned')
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

    def test_queue_purposes_registered(self):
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
        bounds = {purpose: bound for purpose, _, bound in claimed}
        self.assertEqual(bounds['queue.allows'], 65536)
        self.assertEqual(bounds['queue.revoke'], 2048)
        for purpose, handler, limit in claimed:
            with self.subTest(purpose=purpose):
                self.assertEqual(acts.handler(purpose), (handler, limit))

    def test_new_terminal_purposes_require_signer_and_registration(self):
        from relay_engine import operator_terminal, xproject

        service = self.start()
        terminal = service.operation_ports[ACT]
        for purpose, args in (
            ('queue.allows', {}),
            ('queue.revoke', dict(sender_project_id='s', receiver_project_id='r',
                 expected_allow_revision='1', expected_restore_job='', apply_key='one')),
        ):
            with self.subTest(purpose=purpose), patch.object(
                api_xproject, 'current_allows', return_value=api_xproject.CurrentAllows((), ())
            ) as read, patch.object(api_xproject, 'xproject_revoke',
                return_value=xproject.ApplyOutcome('applied', 'receipt', None)
            ) as revoke:
                challenge = self.dispatch(service, CHALLENGE, {})['result']
                unsigned = dict(challenge_id=challenge['challenge_id'], purpose=purpose,
                    args_base64=base64.b64encode(jcs.jcs_encode(args)).decode('ascii'),
                    signature_base64='')
                self.assertIn('error', self.dispatch(service, ACT, unsigned))
                with patch.object(terminal, '_verify', side_effect=operator_terminal.OperatorCheckRefused(
                        'bad_signature')):
                    challenge = self.dispatch(service, CHALLENGE, {})['result']
                    bad = dict(unsigned, challenge_id=challenge['challenge_id'], signature_base64='eA==')
                    denied = self.dispatch(service, ACT, bad)['error']
                    self.assertEqual(denied['cause']['kind'], 'bad_signature')
                handlers = {key: value for key, value in terminal._acts._handlers.items()
                            if key != purpose}
                with patch.object(terminal._acts, '_handlers', handlers):
                    self.assertEqual(self.act(service, purpose, args)['cause']['kind'],
                                     'purpose_unhandled')
                read.assert_not_called()
                revoke.assert_not_called()
                if purpose == 'queue.allows':
                    self.assertEqual(self.act(service, purpose, args), {'rows': [], 'unreadable': []})
                    read.assert_called_once()
                else:
                    self.assertEqual(self.act(service, purpose, args), {'kind': 'applied'})
                    revoke.assert_called_once()
                    self.assertEqual(revoke.call_args.kwargs['surface'], 'terminal')

    def test_console_revoke_confirmation_and_retry(self):
        from relay_engine.operator_terminal import ActAnswerLost

        launcher = runpy.run_path(str(Path(__file__).resolve().parents[2] / 'adt'))
        group = launcher['console_group']
        row = dict(sender_project_id='src', receiver_project_id='dst', granted_at='1',
                   revision='7', restore_job='restore-4')
        short_id = launcher['_allow_short_id'](row)
        client = SimpleNamespace(close=lambda: None, call=lambda *_a: {'projects': []})
        invocations = []
        revoked = []

        def terminal(_client, purpose, args, **_kwargs):
            invocations.append(purpose)
            if purpose == 'queue.allows':
                return {'rows': [row] if not revoked else [], 'unreadable': []}
            revoked.append(dict(args))
            if len(revoked) == 1:
                raise ActAnswerLost('test')
            return {'kind': 'applied'}

        def run(*argv, tty=True, answer='n'):
            output = io.StringIO()
            with redirect_stdout(output), redirect_stderr(output), patch(
                    'sys.stdin.isatty', return_value=tty), patch('builtins.input', return_value=answer):
                status = launcher['main'](['console', 'revoke', *argv], groups=(group(),))
            return status, output.getvalue()

        with patch.object(lifecycle_paths, 'console_target', return_value=lifecycle_paths.ConsoleTarget(
                'ready.json', client)), patch.dict(group.__globals__, {'confirm_with_service': terminal}):
            self.assertEqual(run(short_id)[0], 0)
            self.assertEqual(run(short_id, tty=False)[0], 2)
            self.assertEqual(run('unknown', '--yes')[0], 2)
            self.assertEqual(run('--retry', 'garbage')[0], 2)
            self.assertEqual(invocations, ['queue.allows'] * 3)
            status, output = run(short_id, '--yes', tty=False)
            self.assertEqual(status, 3)
            unknown, retry = output.splitlines()[-2:]
            self.assertEqual(unknown, 'v3 did not confirm the revoke. It may have gone through. '
                             'A revoke that went through is not done twice.')
            prefix = 'To send the same revoke again, run adt console revoke --retry '
            self.assertTrue(retry.startswith(prefix))
            token = retry[len(prefix):]
            self.assertEqual(invocations[-2:], ['queue.allows', 'queue.revoke'])
            self.assertEqual(revoked[0]['expected_allow_revision'], '7')
            self.assertEqual(revoked[0]['expected_restore_job'], 'restore-4')
            invocations.clear()
            self.assertEqual(run('--retry', token, tty=False)[0], 0)
            self.assertEqual(invocations, ['queue.revoke'])
            self.assertEqual(revoked, [revoked[0]] * 2)

    def test_console_not_sent(self):
        from relay_engine.operator_terminal import OperatorCheckRefused

        launcher = runpy.run_path(str(Path(__file__).resolve().parents[2] / 'adt'))
        group = launcher['console_group']
        confirm = launcher['confirm_with_service']
        row = dict(sender_project_id='src', receiver_project_id='dst', granted_at='1',
                   revision='7', restore_job='')
        short_id = launcher['_allow_short_id'](row)

        for argv, target, expected in (
            (['allows'], 'queue.allows', 'The allows were not read.'),
            (['revoke', short_id, '--yes'], 'queue.revoke', 'The revoke was not sent.'),
            (['revoke', short_id, '--yes'], 'queue.allows', 'The revoke was not sent.'),
        ):
            checks = (True,) if argv[0] == 'revoke' and target == 'queue.allows' else (True, False)
            for refused in checks:
                with self.subTest(command=argv[0], target=target, refused=refused):
                    calls = []

                    def call(operation, *_args):
                        calls.append(operation)
                        if operation == CHALLENGE:
                            return {'store_id': 'test', 'value': '00' * 32}
                        if operation == 'engine.status':
                            return {'projects': []}
                        self.fail(f'Unexpected terminal request: {operation}')

                    def prove(_message, _line):
                        if refused:
                            raise OperatorCheckRefused('not_installed')
                        raise KeyboardInterrupt

                    def terminal(client, purpose, args, **kwargs):
                        if purpose != target:
                            self.assertEqual(purpose, 'queue.allows')
                            return {'rows': [row], 'unreadable': []}
                        return confirm(client, purpose, args, prove=prove, **kwargs)

                    client = SimpleNamespace(call=call, close=lambda: None)
                    with patch.object(lifecycle_paths, 'console_target', return_value=
                            lifecycle_paths.ConsoleTarget('ready.json', client)), patch.dict(
                            group.__globals__, {'confirm_with_service': terminal}
                    ), redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
                        status = launcher['main'](['console', *argv], groups=(group(),))
                    self.assertEqual(status, 1)
                    self.assertEqual(calls.count(CHALLENGE), 1)
                    self.assertNotIn(ACT, calls)
                    refusal = 'The operator check is missing. Run adt operator install-check.'
                    tail = [refusal, expected] if refused else [expected]
                    self.assertEqual(out.getvalue().splitlines()[-len(tail):], tail)
                    self.assertNotIn(refusal, err.getvalue())
                    if not refused:
                        self.assertNotIn(refusal, out.getvalue())
                    self.assertNotIn('v3 hit a fault', out.getvalue())

    def test_console_unsent_challenge_fault_stays_fault(self):
        launcher = runpy.run_path(str(Path(__file__).resolve().parents[2] / 'adt'))
        group = launcher['console_group']
        confirm = launcher['confirm_with_service']
        row = dict(sender_project_id='src', receiver_project_id='dst', granted_at='1',
                   revision='7', restore_job='')
        short_id = launcher['_allow_short_id'](row)
        fault = 'v3 hit a fault and did not revoke this allow. Run adt engine status.'

        for argv, purpose, text in (
            (['allows'], 'queue.allows', 'v3 could not read the allows. Try again later.'),
            (['revoke', short_id, '--yes'], 'queue.allows', fault),
            (['revoke', short_id, '--yes'], 'queue.revoke', fault),
        ):
            with self.subTest(command=argv[0], purpose=purpose):
                calls = []

                def call(operation, *_args):
                    calls.append(operation)
                    if operation == CHALLENGE:
                        return ApiErrorValue('E_API_UNAVAILABLE', 'unavailable',
                                             {'kind': 'runtime_not_ready'}, 'retry_when_ready')
                    if operation == 'engine.status':
                        return {'projects': []}
                    self.fail(f'Unexpected terminal request: {operation}')

                def prove(_message, _line):
                    self.fail('The operator check ran after the challenge failed.')

                def terminal(client, act, args, **kwargs):
                    if act != purpose:
                        self.assertEqual(act, 'queue.allows')
                        return {'rows': [row], 'unreadable': []}
                    return confirm(client, act, args, prove=prove, **kwargs)

                client = SimpleNamespace(call=call, close=lambda: None)
                with patch.object(lifecycle_paths, 'console_target', return_value=
                        lifecycle_paths.ConsoleTarget('ready.json', client)), patch.dict(
                        group.__globals__, {'confirm_with_service': terminal}
                ), redirect_stdout(io.StringIO()) as out:
                    status = launcher['main'](['console', *argv], groups=(group(),))
                self.assertEqual(status, 1)
                self.assertEqual(calls.count(CHALLENGE), 1)
                self.assertNotIn(ACT, calls)
                self.assertEqual(out.getvalue().splitlines()[-2:],
                                 ['E_API_UNAVAILABLE runtime_not_ready', text])

    def test_console_allows_lost_answer_stays_failed_read(self):
        from relay_engine.operator_terminal import ActAnswerLost

        launcher = runpy.run_path(str(Path(__file__).resolve().parents[2] / 'adt'))
        group = launcher['console_group']
        client = SimpleNamespace(close=lambda: None)

        def lost(_client, purpose, _args, **_kwargs):
            self.assertEqual(purpose, 'queue.allows')
            raise ActAnswerLost('test')

        with patch.object(lifecycle_paths, 'console_target', return_value=
                lifecycle_paths.ConsoleTarget('ready.json', client)), patch.dict(
                group.__globals__, {'confirm_with_service': lost}
        ), redirect_stdout(io.StringIO()) as out:
            status = launcher['main'](['console', 'allows'], groups=(group(),))
        self.assertEqual(status, 1)
        self.assertEqual(out.getvalue(), 'v3 could not read the allows. Try again later.\n')

    def test_console_revoke_texts(self):
        launcher = runpy.run_path(str(Path(__file__).resolve().parents[2] / 'adt'))
        group = launcher['console_group']
        row = dict(sender_project_id='src', receiver_project_id='dst', granted_at='1',
                   revision='7', restore_job='')
        short_id = launcher['_allow_short_id'](row)
        client = SimpleNamespace(close=lambda: None, call=lambda *_a: {'projects': []})

        def terminal(_client, purpose, _args, **_kwargs):
            self.assertEqual(purpose, 'queue.allows')
            return {'rows': [row], 'unreadable': []}

        preview = ['Stop allowing src to send to dst without asking?',
                   'Relays not yet delivered will wait for your answer again.',
                   'Relays already delivered stay delivered.']
        with patch.object(lifecycle_paths, 'console_target', return_value=
                lifecycle_paths.ConsoleTarget('ready.json', client)), patch.dict(
                group.__globals__, {'confirm_with_service': terminal}):
            for args, tty, expected_status, lines in (
                ([short_id], True, 0, preview + ['Kept.']),
                ([short_id], False, 2, preview),
                (['unknown', '--yes'], False, 2, ['No allow has that id. Run adt console allows.']),
                (['--retry', 'garbage'], False, 2, ['That retry token is not valid.']),
            ):
                with self.subTest(args=args, tty=tty), patch('sys.stdin.isatty', return_value=tty), patch(
                        'builtins.input', return_value='n'), redirect_stdout(io.StringIO()) as out:
                    status = launcher['main'](['console', 'revoke', *args], groups=(group(),))
                    self.assertEqual(status, expected_status)
                    self.assertEqual(out.getvalue().splitlines(), lines)

    def test_console_revoke_token_tamper(self):
        launcher = runpy.run_path(str(Path(__file__).resolve().parents[2] / 'adt'))
        group = launcher['console_group']
        request = dict(sender_project_id='src', receiver_project_id='dst',
                       expected_allow_revision='7', expected_restore_job='', apply_key='once')
        noncanonical = base64.urlsafe_b64encode(json.dumps(request).encode()).decode().rstrip('=')
        self.assertNotEqual(noncanonical, launcher['_revoke_token'](request))
        over_cap = base64.urlsafe_b64encode(b'x' * 10243).decode().rstrip('=')
        self.assertGreater(len(over_cap), 13656)
        self.assertEqual(base64.b64decode(over_cap + '=' * (-len(over_cap) % 4), altchars=b'-_',
                                         validate=True), b'x' * 10243)
        for token in (noncanonical, over_cap):
            with self.subTest(length=len(token)), patch.object(
                    lifecycle_paths, 'console_target') as target, patch.object(
                    base64, 'b64decode', wraps=base64.b64decode) as decode, redirect_stdout(io.StringIO()):
                status = launcher['main'](['console', 'revoke', '--retry', token], groups=(group(),))
                self.assertEqual(status, 2)
                target.assert_not_called()
                if token == over_cap:
                    decode.assert_not_called()

    def test_console_revoke_non_applied_terminal_text(self):
        launcher = runpy.run_path(str(Path(__file__).resolve().parents[2] / 'adt'))
        for result, expected in (
            ({'kind': 'stale', 'stale_pin': 'allow_changed'},
             'This allow changed after it was listed. Nothing was revoked. '
             'Run adt console allows to see the allows now.'),
            ({'kind': 'stale', 'stale_pin': 'source_restored'},
             "Origin's store was put back from a backup after the allow was listed. Nothing was revoked. "
             'Run adt console allows to see the allows now.'),
            ({'kind': 'refused', 'code': 'subject-unknown'},
             'This allow is no longer in force. Nothing was revoked. '
             'Run adt console allows to see the allows now.'),
        ):
            with self.subTest(result=result), redirect_stdout(io.StringIO()) as output:
                status = launcher['_console_revoke_result'](result, 'token', 'Origin', 'Target')
                self.assertEqual(status, 1)
                self.assertEqual(output.getvalue(), expected + '\n')

    def test_console_allows_prints_unformattable_time_and_printable_name(self):
        launcher = runpy.run_path(str(Path(__file__).resolve().parents[2] / 'adt'))
        group = launcher['console_group']
        raw = str((1 << 63) - 1)
        row = dict(sender_project_id='src', receiver_project_id='dst', granted_at=raw,
                   revision='7', restore_job='')
        client = SimpleNamespace(close=lambda: None, call=lambda *_a: {
            'projects': [{'project_id': 'src', 'name': 'Origin\nproject'}],
        })
        with patch.object(lifecycle_paths, 'console_target', return_value=lifecycle_paths.ConsoleTarget(
                'ready.json', client)), patch.dict(group.__globals__, {'confirm_with_service': lambda *a, **kw: {
                    'rows': [row], 'unreadable': [],
                }}), redirect_stdout(io.StringIO()) as output:
            status = launcher['main'](['console', 'allows'], groups=(group(),))
        self.assertEqual(status, 0)
        short_id = launcher['_allow_short_id'](row)
        self.assertEqual(output.getvalue(), f'{short_id}  Origin project → dst allowed {raw}\n')

    def test_terminal_allows_one_byte_over_cap(self):
        service = self.start()
        frame, producer = standing_allow_frame_over_cap()
        launcher = runpy.run_path(str(Path(__file__).resolve().parents[2] / 'adt'))
        group = launcher['console_group']
        invocations = []

        def terminal(_client, purpose, args, **_kwargs):
            invocations.append((purpose, args))
            self.assertEqual(purpose, 'queue.allows')
            error = self.act(service, purpose, args)
            self.assertEqual(error.get('code'), 'E_API_UNAVAILABLE')
            self.assertEqual(error['cause'], {'kind': 'allows_too_large'})
            self.assertEqual(error['remedy'], 'use_the_page')
            return ApiErrorValue(error['code'], error['class'], error['cause'], error['remedy'])

        with patch.object(api_xproject, 'current_allows', return_value=producer), patch.object(
                lifecycle_paths, 'console_target', return_value=lifecycle_paths.ConsoleTarget(
                    'ready.json', SimpleNamespace(close=lambda: None, call=lambda *_a: {}))), patch.dict(
                group.__globals__, {'confirm_with_service': terminal}):
            for argv in (['allows'], ['revoke', '01', '--yes']):
                with self.subTest(argv=argv):
                    output = io.StringIO()
                    with redirect_stdout(output), redirect_stderr(output):
                        status = launcher['main'](['console', *argv], groups=(group(),))
                    self.assertEqual(status, 1)
                    self.assertEqual(output.getvalue(), 'There are too many allows to list in the '
                                     'terminal. Use the Allowed always section of the page.\n')
            response = self.dispatch(service, 'queue.allows', {}, OperatorPrincipal('page'))
            self.assertEqual(response.get('result'), frame)
        self.assertEqual(invocations, [('queue.allows', {}), ('queue.allows', {})])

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
