"""Explicit adt commands on scratch services, including lost-reply recovery."""
import ast
from contextlib import closing, redirect_stdout, redirect_stderr, nullcontext
import io
import hashlib
import tempfile
import json
import os
from pathlib import Path
import runpy
import select
import signal
import socket
import subprocess
import sys
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from relay_engine import api_protocol, api_sessions
from relay_engine.tests import test_api_service as fixture
from relay_engine.tests import test_api_client as client_fixture
from relay_engine.tests.test_submit import draft

CHILD_START_S = 30
# Refusal waits cover child startup and the product hard cutoff (stop origin + 4.0 s).
# Revisit this budget if the cutoff changes.
CHILD_REFUSAL_S = 30


class ScratchSealRefused(BaseException):
    """Stop at install_for_root without entering the CLI error handlers."""


SEAL_GUARD_REFUSAL = 'fixture seal guard refused a non-scratch root'


def guard_scratch_seal_install(scratch_root):
    from relay_engine import approval_seal

    install = approval_seal.install_for_root

    def checked(root, **kwargs):
        # Compare the selected path without resolving or opening it.
        if Path(root) != scratch_root:
            raise ScratchSealRefused(SEAL_GUARD_REFUSAL)
        return install(root, **kwargs)

    return patch.object(approval_seal, 'install_for_root', side_effect=checked)


def forbidden_sign_in(source):
    found = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call):
            continue
        if (isinstance(node.func, ast.Attribute) and node.func.attr == 'sign_in'
                or isinstance(node.func, ast.Name) and node.func.id == 'sign_in'
                or any(isinstance(arg, ast.Constant) and arg.value == 'session.sign-in'
                       for arg in list(node.args) + [k.value for k in node.keywords])):
            found.append(node.lineno)
    return found


class OwnerLauncherTests(unittest.TestCase):
    def setUp(self):
        self.launcher = runpy.run_path(str(Path(__file__).resolve().parents[2] / 'adt'))
        self.args = SimpleNamespace(store_root='/test-store', project_id='project', initialize=False,
                                    project_name=None, bridge_port=None)

    def test_owner_launcher_uses_devnull_and_preserves_spawn_errors(self):
        from relay_engine import owner_start

        def run_owner(*_args, **options):
            return options['launch'](['engine', 'serve'], env={}, pass_fds=(4,), start_new_session=True)

        failure = subprocess.SubprocessError('spawn failed')
        with (patch.object(owner_start, 'run_owner', side_effect=run_owner),
              patch.object(subprocess, 'Popen', side_effect=failure) as popen):
            with self.assertRaises(subprocess.SubprocessError) as raised:
                self.launcher['_run_selected_owner'](self.args)
        self.assertIs(raised.exception, failure)
        popen.assert_called_once_with(
            [sys.executable, self.launcher['__file__'], 'engine', 'serve'],
            env={}, pass_fds=(4,), start_new_session=True, stdin=subprocess.DEVNULL,
        )

    def test_owner_launcher_preserves_cli_spawn_failure_messages(self):
        from relay_engine import adt_cli, owner_start

        def run_owner(*_args, **options):
            return options['launch'](['engine', 'serve'])

        argv = ['engine', 'run', '--store-root', self.args.store_root,
                '--project-id', self.args.project_id]
        for failure, message in (
            (OSError('spawn failed'), 'adt engine run: The selected Store could not be served (owner-unavailable).'),
            (subprocess.SubprocessError('spawn failed'), 'unexpected error'),
        ):
            with self.subTest(failure=type(failure).__name__):
                output = io.StringIO()
                with (patch.object(owner_start, 'run_owner', side_effect=run_owner),
                      patch.object(subprocess, 'Popen', side_effect=failure),
                      patch.object(adt_cli.strings, 'report_diagnostic'),
                      redirect_stderr(output)):
                    status = adt_cli.main(argv, groups=(self.launcher['_engine_owner_group'](),))
                self.assertEqual((status, output.getvalue().strip()), (1, message))

    def test_owner_launcher_preserves_birth_provider_unavailable_guidance(self):
        from relay_engine import owner_start, store_layout

        def run_owner(*_args, **_options):
            return owner_start.production_birth(None, None)

        class Provider:
            @staticmethod
            def _create_new(root, store, project):
                raise AssertionError('incapable provider was called')

        for capability in (None, 1):
            with self.subTest(capability=capability):
                if capability is not None:
                    Provider.ACCEPTS_PRODUCTION_BIRTH = capability
                output = io.StringIO()
                with (patch.object(store_layout, 'IncumbentGuard', Provider),
                      patch.object(owner_start, 'run_owner', side_effect=run_owner),
                      redirect_stderr(output)):
                    status = self.launcher['_run_selected_owner'](self.args)
                self.assertEqual(status, 1)
                self.assertEqual(output.getvalue().strip(),
                                 'adt engine run: This package does not contain the checked production Store provider.')


class PrCommandTests(unittest.TestCase):
    repository_id = '27514c75-d9b1-48e4-8568-9e586df3d9bd'
    other_id = '8b804e05-6080-4f74-a451-9ce66c4800af'
    head = 'a' * 40

    def invoke(self, *, route=None, gh='ok', head=None, slip=None, pr='21',
               gh_environment=None, claim_outcome='claimed'):
        from relay_engine import api_client

        source = Path(__file__).resolve().parents[2] / 'adt'
        run = subprocess.run
        route = dict({'registered': 'true', 'open_on_inode': 'true',
                      'repository': 'project-short-name', 'repository_id': self.repository_id},
                     **(route or {}))
        calls, launches = [], []
        out, err = io.StringIO(), io.StringIO()

        class Service:
            closed = False

            def call(client, operation, args, **kwargs):
                calls.append((operation, args))
                return {
                    'checkout.route': route,
                    'session.resume': {'session_id': 'stub-session'},
                    'authority.pr-claim': ({'outcome': 'claimed', 'claim_id': 'claim-id'}
                                           if claim_outcome == 'claimed' else {'outcome': claim_outcome}),
                    'authority.pr-slip-request': slip,
                }[operation]

            def close(client):
                client.closed = True

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            with patch.dict(os.environ, {k: v for k, v in os.environ.items() if not k.startswith('GIT_')},
                            clear=True):
                run(['git', 'init', '-q', str(root)], check=True, capture_output=True)
            bin_dir = root / 'bin'
            bin_dir.mkdir()
            receipt = root / 'gh-receipt'
            if gh != 'absent':
                payload = json.dumps({'headRefName': 'topic', 'baseRefName': 'v3',
                                      'headRefOid': head or self.head})
                result = {
                    'ok': ('', payload, 0),
                    'signed-out': ('not logged into any GitHub hosts', '', 4),
                    'failed': ('remote does not name a GitHub repository', '', 1),
                    'invalid': ('', 'not json', 0),
                    'timeout': ('', payload, 0),
                    'missing-field': ('', '{"headRefName":"topic"}', 0),
                }[gh]
                failure, answer, status = result
                stub = bin_dir / 'gh'
                stub.write_text(
                    '#!/bin/sh\n'
                    'printf "%s\\n" "$PWD" "$@" > "$ADT_TEST_GH_RECEIPT"\n'
                    f"printf '%s\\n' '{answer}'\n"
                    f"printf '%s\\n' '{failure}' >&2\n"
                    f'exit {status}\n')
                stub.chmod(0o755)

            def launch(argv, **kwargs):
                if argv[0] != 'gh':
                    return run(argv, **kwargs)
                launches.append((tuple(argv), kwargs.get('timeout')))
                if gh_environment is not None:
                    gh_environment.update({name: kwargs['env'][name]
                                           for name in ('CLICOLOR_FORCE', 'GH_FORCE_TTY', 'NO_COLOR')
                                           if name in kwargs['env']})
                if gh == 'timeout':
                    raise subprocess.TimeoutExpired(argv, kwargs.get('timeout'))
                if gh == 'absent':
                    raise FileNotFoundError('gh')
                return run(argv, **kwargs)

            command = (['request-slip', '--claim', 'claim-id'] if slip is not None else
                       ['claim', '--repository', self.repository_id, '--pr', pr, '--head', self.head])
            flags = {'ADT_KEY_FILE': str(root / 'stub-key'), 'ADT_SESSION_ID': 'stub-session',
                     'ADT_READY_FILE': str(root / 'stub-ready'), 'ADT_TEST_GH_RECEIPT': str(receipt),
                     'PATH': str(bin_dir) + os.pathsep + os.environ['PATH']}
            before = os.getcwd()
            service = Service()
            try:
                os.chdir(root)
                with (patch.dict(os.environ, flags), patch.object(sys, 'argv', [str(source), 'pr', *command]),
                      patch.object(subprocess, 'run', side_effect=launch),
                      patch.object(api_client, 'read_ready_file', return_value=object()),
                      patch.object(api_client, 'read_key_file',
                                   return_value=SimpleNamespace(key_id='key', key_secret='stub-secret')),
                      patch.object(api_client.ApiClient, 'open', return_value=service),
                      redirect_stdout(out), redirect_stderr(err), self.assertRaises(SystemExit) as ended):
                    runpy.run_path(str(source), run_name='__main__')
            finally:
                os.chdir(before)
            record = receipt.read_text().splitlines() if receipt.exists() else []
            return ended.exception.code, out.getvalue(), err.getvalue(), calls, launches, record, str(root)

    def check_refusal(self, result, line, *, launched=False):
        code, out, err, calls, launches, _, root = result
        self.assertNotEqual(code, 0)
        self.assertFalse(out)
        self.assertIn(line, err)
        self.assertEqual(calls, [('checkout.route', {'git_common_dir': root + '/.git'})])
        self.assertEqual(bool(launches), launched)

    def test_wrong_checkout_id_refuses_before_gh(self):
        result = self.invoke(route={'repository_id': self.other_id})
        self.check_refusal(result, self.repository_id)
        self.assertIn(self.other_id, result[2])

    def test_checkout_must_be_open(self):
        self.check_refusal(self.invoke(route={'open_on_inode': 'false'}), 'registered checkout')

    def test_checkout_must_be_registered(self):
        self.check_refusal(self.invoke(route={'registered': 'false'}), 'registered checkout')

    def test_exact_id_with_a_different_short_name_reaches_gh(self):
        code, out, err, calls, launches, record, root = self.invoke()
        command = ['gh', 'pr', 'view', '21', '--json', 'headRefName,baseRefName,headRefOid']
        self.assertEqual((code, err), (0, ''))
        self.assertIn('claimed', out)
        self.assertIn('claim-id', out)
        self.assertEqual(launches, [(tuple(command), 30)])
        self.assertEqual(record, [root, *command[1:]])
        self.assertEqual(calls, [
            ('checkout.route', {'git_common_dir': root + '/.git'}),
            ('session.resume', {'session_id': 'stub-session', 'key_id': 'key', 'key_secret': 'stub-secret'}),
            ('authority.pr-claim', {'pr': '21', 'repository_id': self.repository_id,
                                    'head': self.head, 'head_branch': 'topic', 'target_branch': 'v3'}),
        ])

    def test_gh_clears_forced_color_and_tty(self):
        environment = {}
        with patch.dict(os.environ, {'CLICOLOR_FORCE': '1', 'GH_FORCE_TTY': '1'}):
            code, _, err, _, launches, _, _ = self.invoke(gh_environment=environment)
        self.assertEqual((code, err), (0, ''))
        self.assertEqual(len(launches), 1)
        self.assertEqual(environment['NO_COLOR'], '1')
        self.assertNotIn('CLICOLOR_FORCE', environment)
        self.assertNotIn('GH_FORCE_TTY', environment)

    def test_pr_number_matches_authoritys_signed_limit(self):
        maximum = str((1 << 63) - 1)
        code, _, err, calls, launches, _, _ = self.invoke(pr=maximum)
        self.assertEqual((code, err), (0, ''))
        self.assertEqual(launches[0][0][3], maximum)
        self.assertEqual(calls[-1][0], 'authority.pr-claim')
        self.assertEqual(calls[-1][1]['pr'], maximum)

        code, out, err, calls, launches, record, _ = self.invoke(pr=str(1 << 63))
        self.assertNotEqual(code, 0)
        self.assertEqual((out, calls, launches, record), ('', [], [], []))
        self.assertIn(f'1 to {maximum}', err)

    def test_nonclaimed_pr_outcome_exits_one(self):
        code, out, err, calls, launches, _, _ = self.invoke(claim_outcome='not-planner')
        self.assertEqual((code, err), (1, ''))
        self.assertIn('not-planner', out)
        self.assertEqual(calls[-1][0], 'authority.pr-claim')
        self.assertEqual(len(launches), 1)

    def test_request_slip_refusals_exit_one(self):
        for answer in ({'decision': 'deny', 'code': 'authority.denied', 'remedy': 'ask the operator'},
                       {'outcome': 'unknown-claim'}):
            with self.subTest(answer=answer):
                code, out, err, calls, launches, record, _ = self.invoke(slip=answer)
                self.assertEqual((code, err), (1, ''))
                for value in answer.values():
                    self.assertIn(value, out)
                self.assertEqual(calls[-1], ('authority.pr-slip-request', {'claim_id': 'claim-id'}))
                self.assertEqual((launches, record), ([], []))

    def test_other_head_refuses_without_authority(self):
        other_head = 'b' * 40
        result = self.invoke(head=other_head)
        self.check_refusal(result, 'PR may belong to another repository', launched=True)
        self.assertIn(self.head, result[2])
        self.assertIn(other_head, result[2])

    def test_gh_failures_have_distinct_diagnostics_and_no_authority_call(self):
        for mode, line in (
            ('absent', 'gh is not installed'),
            ('signed-out', 'gh is not signed in'),
            ('timeout', 'gh did not answer within 30 seconds'),
            ('failed', 'gh pr view failed'),
            ('invalid', 'gh returned an invalid PR reply'),
            ('missing-field', 'gh returned an invalid PR reply'),
        ):
            with self.subTest(mode=mode):
                result = self.invoke(gh=mode)
                self.check_refusal(result, line, launched=True)
                self.assertEqual(result[4][0][1], 30)

    def test_request_slip_uses_the_claim_id_and_does_not_call_gh(self):
        for answer, status in (
            ({'decision': 'allow', 'code': 'authority.allowed', 'remedy': None, 'slip_id': 'slip-id'}, 0),
            ({'decision': 'held', 'code': 'authority.operator-pending', 'remedy': 'wait'}, 0),
            ({'decision': 'deny', 'code': 'authority.denied', 'remedy': 'ask the operator'}, 1),
            ({'outcome': 'unknown-claim'}, 1),
        ):
            with self.subTest(answer=answer):
                code, out, err, calls, launches, record, _ = self.invoke(slip=answer)
                self.assertEqual((code, err), (status, ''))
                for value in answer.values():
                    if value is not None:
                        self.assertIn(value, out)
                self.assertEqual(calls, [
                    ('session.resume', {'session_id': 'stub-session', 'key_id': 'key', 'key_secret': 'stub-secret'}),
                    ('authority.pr-slip-request', {'claim_id': 'claim-id'}),
                ])
                self.assertEqual((launches, record), ([], []))


class AdtTests(unittest.TestCase):
    def setUp(self):
        fixture.ApiServiceTests.setUp(self)
        from relay_engine import adt_cli, api_client
        self.cli, self.c = adt_cli, api_client
        self.adt_env = patch.dict(os.environ, {})
        self.adt_env.start(); self.addCleanup(self.adt_env.stop)
        for name in ('ADT_KEY_FILE', 'ADT_SESSION_ID', 'ADT_READY_FILE'):
            os.environ.pop(name, None)

    start = fixture.ApiServiceTests.start
    rows = fixture.ApiServiceTests.rows
    key_path = client_fixture.ClientTests.key_path

    def begin(self):
        if self.service.ready_path is None:
            self.ready, _ = self.start()
        path = self.key_path()
        client = self.c.ApiClient.open(self.c.read_ready_file(str(self.ready)))
        try:
            result = client.sign_in(self.c.read_key_file(str(path)), 'codex', 'window', 'sign-once')
        finally:
            client.close()
        self.assertIsInstance(result, dict)
        self.signed = result
        self.flags = ['--key', str(path), '--session-id', result['session_id'], '--ready', str(self.ready)]
        self.draft = self.base / 'draft.md'
        self.draft.write_bytes(draft(to='platform.implementer'))
        return result

    def run_command(self, argv, **kwargs):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            status = self.cli.main(argv, **kwargs)
        return status, out.getvalue(), err.getvalue()

    def submit(self, *extra):
        return self.run_command(['submit', str(self.draft), *self.flags, *extra])

    def drop_reply(self, field):
        original = socket.socket.sendall
        captured = []
        def send(peer, data, *args, **kwargs):
            envelope = json.loads(data[4:])
            if field in envelope.get('result', {}):
                captured.append(envelope['result'])
                peer.close()
                raise OSError('test reply dropped after commit')
            return original(peer, data, *args, **kwargs)
        return patch.object(socket.socket, 'sendall', send), captured

    def test_end_to_end_submit(self):
        self.begin()
        status, out, err = self.submit()
        self.assertEqual((status, err), (0, ''))
        result = json.loads(out)
        self.assertEqual(set(result), {'relay_id', 'handle', 'created_at'})
        self.assertEqual(self.rows('SELECT id FROM relays'), [(result['relay_id'],)])

    def test_restart_with_project_stop_admits_transfer(self):
        self.check_receiver_submit(restore_held=False)

    def test_restore_held_receiver_escalates_without_admission(self):
        self.check_receiver_submit(restore_held=True)

    def check_receiver_submit(self, *, restore_held):
        from relay_engine import restore_cancel, store_layout

        receiver = 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb'
        with closing(store_layout.open_ledger(self.root, receiver, create=True)) as conn, conn:
            conn.execute("INSERT INTO projects(id,name,created_at) VALUES (?,'receiver',1)",
                         (receiver,)).close()
            conn.execute("INSERT INTO team_instances(id,project_id,name,level,opened_at,opened_by)"
                         " VALUES ('remote-team',?,'remote','pair',1,'operator')", (receiver,)).close()
            conn.execute("INSERT INTO seats(id,team_instance_id,role,state)"
                         " VALUES ('receiver-seat','remote-team','implementer','occupied')").close()
        receiver_file = store_layout.ledger_path(self.root, receiver)
        receiver_file.chmod(0o600)
        with closing(store_layout.open_ledger(self.root, fixture.P)) as conn, conn:
            conn.execute("INSERT INTO cross_project_allows"
                         "(receiver_project_id,revision,granted_at,granted_by)"
                         " VALUES (?,1,1,'operator')", (receiver,)).close()
        with closing(store_layout.open_catalogue(self.root)) as conn, conn:
            store_layout.reserve_project(conn, receiver, 'receiver', 1)
            store_layout.activate_project(conn, receiver)
            if not restore_held:
                # This stopped row is the sole stand-in for the earlier engine run.
                store_layout.record_stop(conn, 'project', receiver, 'fixture')

        tools = Path(__file__).resolve().parents[2]
        cli = [sys.executable, '-B', str(tools / 'adt')]
        key = str(self.key_path())

        def sign_sender(ready):
            signed = subprocess.run([*cli, 'sign-in', '--host', 'codex',
                '--host-session-id', 'row60-test', '--operation-key', 'row60-sign',
                '--key', key, '--ready', str(ready)],
                capture_output=True, text=True, timeout=CHILD_START_S)
            self.assertEqual(signed.returncode, 0, signed.stderr)
            return json.loads(signed.stdout)['session_id']

        admission = self.admitted
        if restore_held:
            initial_ready, _ = self.start()
            fixture.wait_for_served(self.service, receiver)
            session_id = sign_sender(initial_ready)
            # Stop the writer before placing the hold on the receiver ledger.
            self.service.stop()
            admission = fixture.AdmissionFixture(*self.service._retired_admission)
            with closing(store_layout.open_catalogue(self.root)) as conn, conn:
                store_layout.record_stop(conn, 'project', receiver, 'fixture')
            with closing(store_layout.open_ledger(self.root, receiver)) as conn:
                restore_cancel.cancel_all(conn, receiver, 'fixture-restore', 1)
        before = receiver_file.read_bytes()

        with fixture.private_idle(admission) as (fd, env), subprocess.Popen(
            [*cli, 'engine', 'serve', '--store-root', str(self.root),
             '--seal-root', str(self.base / 'seal')], stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env, pass_fds=(fd,),
        ) as engine:
            try:
                self.assertTrue(select.select([engine.stdout], [], [], CHILD_START_S)[0],
                                'engine did not publish a ready line')
                ready = engine.stdout.readline().strip()
                self.assertTrue(Path(ready).is_file(), ready)
                flags = ['--key', key, '--ready', ready]
                if restore_held:
                    # Ready can precede the sender project's writer join on restart.
                    deadline = time.monotonic() + CHILD_START_S
                    while True:
                        try:
                            sender = store_layout.open_ledger_readonly(self.root, fixture.P)
                            break
                        except store_layout.LayoutFault as fault:
                            if (fault.cause != 'no-writer' or engine.poll() is not None
                                    or time.monotonic() >= deadline):
                                raise
                            time.sleep(0.01)
                    with closing(sender):
                        self.assertEqual(sender.execute(
                            "SELECT id FROM seat_sessions WHERE host='codex'"
                            " AND host_session_id='row60-test' AND ended_at IS NULL"
                        ).fetchall(), [(session_id,)], 'pre-hold CLI session did not survive restart')
                else:
                    session_id = sign_sender(ready)

                def sender_snapshot():
                    with closing(store_layout.open_ledger_readonly(self.root, fixture.P)) as sender:
                        return tuple(sender.iterdump())

                sender_before = sender_snapshot() if restore_held else None
                path = self.base / 'receiver.md'
                path.write_bytes(draft(to='remote.implementer@receiver'))
                sent = subprocess.run([*cli, 'submit', str(path), '--submission-key', 'row60-submit',
                    '--session-id', session_id, *flags],
                    capture_output=True, text=True, timeout=CHILD_START_S)
                if restore_held:
                    self.assertEqual((sent.returncode, sent.stdout), (75, ''), sent.stderr)
                    self.assertEqual(json.loads(sent.stderr), {
                        'code': 'E_API_UNAVAILABLE', 'class': 'unavailable',
                        'cause': {'kind': 'receiver_unavailable'}, 'remedy': 'ask_top_seat',
                    })
                    self.assertEqual(sender_snapshot(), sender_before)
                    self.assertEqual(receiver_file.read_bytes(), before)
                    return
                self.assertEqual(sent.returncode, 0, sent.stderr)
                relay = json.loads(sent.stdout)['relay_id']
            finally:
                if engine.poll() is None:
                    engine.terminate()
                try:
                    engine.communicate(timeout=CHILD_REFUSAL_S)
                except subprocess.TimeoutExpired:
                    engine.kill()
                    engine.communicate()
                    raise

        self.assertEqual(self.rows(
            "SELECT receiver_project_id,state FROM xproject_transfers WHERE relay_id=?", (relay,)),
            [(receiver, 'allowed')])
        self.assertEqual(self.rows(
            "SELECT to_state,reason FROM xproject_events WHERE relay_id=?", (relay,)),
            [('allowed', 'receiver_stopped')])
        self.assertEqual(self.rows(
            "SELECT relay_id FROM xproject_deliveries WHERE relay_id=?", (relay,)), [])
        self.assertEqual(receiver_file.read_bytes(), before)

    def test_adt_submit_record_unchanged_but_slip(self):
        self.begin()
        status, out, err = self.submit()
        self.assertEqual((status, err), (0, ''))
        receipt = json.loads(out)
        self.assertEqual(set(receipt), {'relay_id', 'handle', 'created_at'})
        operation_result = dict(receipt, slip={
            'kind': 'live', 'slip_id': 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa',
            'handle': '1',
        })
        original = self.c.ApiClient.call

        def call(client, operation, args):
            if operation == 'relay.submit':
                return operation_result
            return original(client, operation, args)

        with patch.object(self.c.ApiClient, 'call', call):
            status, out, err = self.submit()
        self.assertEqual((status, err, len(out.splitlines())), (0, '', 1))
        self.assertEqual(json.loads(out), operation_result)

    def test_adt_submit_real_service_reports_live_slip(self):
        from relay_engine import api_keys, approval_seal, store_layout
        from relay_engine.tests.test_api_submit import SubmitServiceTests

        project = fixture.P
        with closing(store_layout.open_ledger(self.root, project)) as conn:
            conn.execute("INSERT INTO repositories(id,project_id,name) VALUES (?,?,?)",
                         ('cli-repository', project, 'cli-fixture')).close()
            conn.execute("INSERT INTO team_instances(id,project_id,name,level,opened_at,opened_by)"
                         " VALUES ('root-team',?,'v3','pair',1,'operator')", (project,)).close()
            conn.execute("INSERT INTO seats(id,team_instance_id,role,state)"
                         " VALUES ('root','root-team','orchestrator-planner','vacant')").close()
            root_key_id, root_secret = api_keys.issue_occupant_key(conn, 'root', next(self.tick))
            conn.commit()
            seal = SubmitServiceTests.seal_for_ledger(self, conn, self.root)
        with closing(store_layout.open_catalogue(self.root)) as catalogue, catalogue:
            store_layout.add_key_route(catalogue, root_key_id, project, next(self.tick))
        self.keys['root'] = {'key_id': root_key_id, 'key_secret': root_secret}

        def sign_in(role):
            key = self.keys[role]
            path = self.base / ('key-' + role)
            path.write_text(f"adt-seat-key-v1 {key['key_id']} {key['key_secret']}\n")
            path.chmod(0o600)
            client = self.c.ApiClient.open(self.c.read_ready_file(str(ready)))
            try:
                signed = client.sign_in(self.c.read_key_file(str(path)), 'codex', role, role)
            finally:
                client.close()
            self.assertIsInstance(signed, dict)
            return ['--key', str(path), '--session-id', signed['session_id'], '--ready', str(ready)]

        def submit_line(data, flags):
            path = self.base / 'grant-draft.md'
            path.write_bytes(data)
            status, out, err = self.run_command(['submit', str(path), *flags])
            self.assertEqual((status, err, len(out.splitlines())), (0, '', 1), (out, err))
            return json.loads(out)

        plan_file = self.base / 'grant-plan.md'
        plan_file.write_bytes(b'CLI grant plan\n')
        refs = ('file:' + str(plan_file),)
        with approval_seal.install(seal):
            ready, _ = self.start()
            plan = submit_line(draft('PLAN', needs='review', refs=refs, to='platform.implementer'),
                               sign_in('planner'))
            review = submit_line(draft('PLAN-REVIEW', verdict='approve', refs=refs,
                to='platform.planner', cc='v3.orchestrator-planner', parent=plan['relay_id']),
                sign_in('implementer'))
            data = draft('IMPL', needs='act', to='platform.implementer', parent=review['relay_id'])
            data = data.replace(b'\n\n', b'\nREPO: cli-fixture\n\n', 1)
            result = submit_line(data, sign_in('root'))

        relay_id, handle, created_at, slip_id, slip_handle = self.rows(
            "SELECT r.id,r.handle,r.created_at,s.id,s.handle FROM relays r JOIN slips s "
            "ON s.issued_in=r.id JOIN slip_events e ON e.slip_id=s.id "
            "AND e.revision=1 AND e.event='issue' WHERE r.kind='IMPL'")[0]
        self.assertEqual(result, {'relay_id': relay_id, 'handle': str(handle),
                                 'created_at': str(created_at),
                                 'slip': {'kind': 'live', 'slip_id': slip_id, 'handle': str(slip_handle)}})

    def test_lost_submit_response_rerun_replays(self):
        self.begin(); dropped, captured = self.drop_reply('relay_id')
        with dropped:
            status, out, err = self.submit()
        self.assertEqual((status, out), (75, ''))
        refusal = json.loads(err)
        self.assertEqual(refusal['outcome'], 'unknown')
        self.assertTrue(refusal['submission_key'].startswith('sha256:'))
        self.assertEqual(len(captured), 1)
        status, out, err = self.submit()
        self.assertEqual((status, err), (0, ''))
        self.assertEqual(json.loads(out), captured[0])
        self.assertEqual(self.rows('SELECT count(*) FROM relays'), [(1,)])

    def test_session_kept_across_submits(self):
        original = self.c.ApiClient.call; operations = []
        def call(client, operation, args):
            operations.append(operation)
            return original(client, operation, args)
        with patch.object(self.c.ApiClient, 'call', call):
            signed = self.begin()
            before = self.rows('SELECT id,generation,ended_at FROM seat_sessions')
            for number in range(3):
                self.draft.write_bytes(draft(to='platform.implementer', subject=str(number)))
                self.assertEqual(self.submit()[0], 0)
                self.assertEqual(self.rows('SELECT id,generation,ended_at FROM seat_sessions'), before)
            self.assertEqual(self.run_command(['sign-out', *self.flags])[0], 0)
        self.assertEqual(sum(op == 'session.sign-in' for op in operations), 1)
        rows = self.rows('SELECT id,generation,ended_at FROM seat_sessions')
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][:2], (signed['session_id'], int(signed['generation'])))
        self.assertIsNotNone(rows[0][2])

    def test_secret_absent_from_all_output(self):
        self.begin(); secret = self.keys['planner']['key_secret']
        texts = []
        texts.extend(self.submit()[1:])
        for kind in ('endpoint_not_selected', 'ready_file_invalid', 'ready_file_mismatch',
                     'key_file_invalid', 'key_file_unprotected', 'mixed_credentials',
                     'no_session', 'draft_unreadable', 'draft_too_large'):
            for command in (['submit', str(self.draft), *self.flags], ['sign-out', *self.flags]):
                with patch.object(self.c, 'read_key_file', side_effect=self.c.LocalRefusal(kind)):
                    texts.extend(self.run_command(command)[1:])
        for kind, payload in [('key_rejected', {}), ('invalid_args', {}),
                              ('runtime_not_ready', {}), ('handler_fault', {}),
                              ('submission_key_reused', {}), ('policy', {'engine_code': 'E-ADDRESS'})]:
            error = api_protocol.api_error(self.service.registry, kind, **payload)
            value = self.c.ApiErrorValue(error['code'], error['class'], error['cause'], error['remedy'])
            for command in (['submit', str(self.draft), *self.flags], ['sign-out', *self.flags]):
                with patch.object(self.c.ApiClient, 'call', return_value=value):
                    # Leave endpoint negotiation real; only the operation's response is scripted.
                    with patch.object(self.c.ApiClient, 'open') as opened:
                        opened.return_value.call.return_value = value
                        texts.extend(self.run_command(command)[1:])
        texts.extend(self.run_command(['sign-out', *self.flags])[1:])
        self.assertNotIn(secret, ''.join(texts))
        for path in self.home.rglob('*'):
            if path.is_file(): self.assertNotIn(secret.encode(), path.read_bytes())

    def test_sign_out_retry_reaches_end_replay(self):
        self.begin(); original_end = api_sessions.end_session_step
        dropped, captured = self.drop_reply('ended_at')
        with patch.object(api_sessions, 'end_session_step', wraps=original_end) as ended:
            with dropped:
                status, out, err = self.run_command(['sign-out', *self.flags, '--operation-key', 'end-once'])
            self.assertEqual((status, out), (75, ''))
            self.assertEqual(json.loads(err)['operation_key'], 'end-once')
            self.assertEqual(json.loads(err)['outcome'], 'unknown')
            status, out, err = self.run_command(['sign-out', *self.flags, '--operation-key', 'end-once'])
            self.assertEqual((status, err), (0, ''))
            result = json.loads(out)
            self.assertEqual(result['ended_at'], captured[0]['ended_at'])
            self.assertEqual(result['receipt'], 'replayed')
            self.assertEqual(ended.call_count, 1)
        self.assertEqual(self.rows('SELECT count(*) FROM seat_sessions'), [(1,)])
        # A fresh session with no end receipt must first resume, then end.
        other = self.c.ApiClient.open(self.c.read_ready_file(str(self.ready)))
        try:
            signed = other.sign_in(self.c.read_key_file(str(self.base / 'key')), 'codex', 'second', 'second-sign')
        finally: other.close()
        flags = list(self.flags); flags[3] = signed['session_id']
        original_call = self.c.ApiClient.call; operations = []
        def call(client, op, args):
            operations.append(op); return original_call(client, op, args)
        with patch.object(self.c.ApiClient, 'call', call):
            self.assertEqual(self.run_command(['sign-out', *flags, '--operation-key', 'fresh-end'])[0], 0)
        self.assertEqual(operations, ['protocol.connect', 'session.end', 'session.resume', 'session.end'])

    def test_credential_tiers(self):
        self.begin()
        os.environ['ADT_SESSION_ID'] = self.signed['session_id']
        status, out, err = self.run_command(['submit', str(self.draft), '--key', str(self.base / 'key'), '--ready', str(self.ready)])
        self.assertEqual((status, out), (1, '')); self.assertEqual(json.loads(err)['local'], 'mixed_credentials')
        os.environ.pop('ADT_SESSION_ID')
        status, out, err = self.run_command(['submit', str(self.draft)])
        self.assertEqual((status, out), (1, '')); self.assertEqual(json.loads(err)['local'], 'no_session')
        self.assertEqual(json.loads(err)['remedy'], 'run adt connect')
        record = self.cli.WindowSession(str(self.base / 'key'), self.signed['session_id'], str(self.ready))
        self.assertEqual(self.run_command(['submit', str(self.draft)], resolver=lambda: record)[0], 0)
        os.environ.update(ADT_KEY_FILE=record.key_path, ADT_SESSION_ID=record.session_id, ADT_READY_FILE=record.ready_path)
        self.assertEqual(self.run_command(['submit', str(self.draft)])[0], 0)
        status, out, err = self.run_command(['submit', str(self.draft), '--ready', ''])
        self.assertEqual((status, out), (1, ''))
        self.assertEqual(json.loads(err)['local'], 'endpoint_not_selected')

    def test_adt_sends_no_sign_in(self):
        from adapters.sign_in import SIGN_IN_GROUP
        status, out, err = self.run_command(['sign-in'], groups=(SIGN_IN_GROUP,))
        self.assertEqual((status, out), (2, ''))
        self.assertRegex(err, r'(?m)error: .*required: --host(?:,|$)')
        unknown_status, _, unknown_error = self.run_command(['sign-in'])
        self.assertEqual(unknown_status, 2)
        self.assertIn('invalid choice', unknown_error)
        self.assertNotIn('--host', unknown_error)
        tools = Path(__file__).resolve().parents[2]
        self.assertEqual(forbidden_sign_in((tools / 'relay_engine/adt_cli.py').read_text()), [])
        self.assertEqual(forbidden_sign_in('client.sign_in(key, host, window, operation)'), [1])
        launcher = ast.parse((tools / 'adt').read_text())
        calls = [n for n in ast.walk(launcher) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == 'main']
        self.assertEqual(len(calls), 1)
        keywords = {keyword.arg: keyword.value for keyword in calls[0].keywords}
        self.assertEqual(set(keywords),
                         {'groups', 'queue_notifier', 'resolver', 'stop_report',
                          'installed_serve_process', 'lifecycle_hooks'})
        self.assertEqual(
            ast.unparse(keywords['lifecycle_hooks']),
            "{'prove': _default_terminal_prove, 'confirm_live': confirm_with_service, 'manager_start': _start_manager}",
        )
        mode = keywords['installed_serve_process']
        self.assertIsInstance(mode, ast.Constant)
        self.assertIs(mode.value, True)

    def test_seam_registers_a_group(self):
        def build(commands):
            commands.add_parser('probe').set_defaults(handler=lambda args: 0)
        self.assertEqual(self.run_command(['probe'], groups=(self.cli.CommandGroup('probe', build),)), (0, '', ''))

    def test_relay_engine_never_imports_adapters(self):
        tools = Path(__file__).resolve().parents[2]
        prefix = 'import sys,json,importlib,pkgutil; sys.path[:0]=' + repr([str(tools), str(tools.parent)]) + '; '
        imports = 'import relay_engine; [importlib.import_module(m.name) for m in pkgutil.walk_packages(relay_engine.__path__, "relay_engine.") if ".tests" not in m.name]; '
        query = 'print(json.dumps(sorted(n for n in sys.modules if n=="adapters" or n.startswith("adapters.") or n.startswith("tools.adapters"))))'
        for extra, expected in [('', False), ('import tools.adapters.seat_record; ', True)]:
            proc = subprocess.run([sys.executable, '-I', '-B', '-c', prefix + imports + extra + query],
                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(bool(json.loads(proc.stdout)), expected)

    def test_exit_statuses(self):
        self.begin(); self.assertEqual(self.submit()[0], 0)
        self.assertEqual(self.run_command(['inbox', 'platform.implementer@service',
                                          '--ready', str(self.ready)])[0], 3)
        for command in (['submit', str(self.draft), *self.flags, '--submission-key', ''],
                        ['sign-out', *self.flags, '--operation-key', '']):
            with self.subTest(empty_explicit=command[0]):
                self.assertEqual(self.run_command(command)[0], 1)
        self.assertEqual(self.run_command(['submit'])[0], 2)
        with patch.object(self.c, 'read_key_file', side_effect=self.c.LocalRefusal('key_file_invalid')):
            self.assertEqual(self.submit()[0], 1)
        for outcome in ('not_performed', 'endpoint_mismatch', 'unknown'):
            with patch.object(self.c.ApiClient, 'open', side_effect=self.c.EndpointUnavailable(outcome)):
                status, out, err = self.submit()
            self.assertEqual((status, out), (75, '')); self.assertEqual(json.loads(err)['outcome'], outcome)
        for cause in ('runtime_not_ready', 'admission_unknown'):
            error = api_protocol.api_error(self.service.registry, cause)
            value = self.c.ApiErrorValue(error['code'], error['class'], error['cause'], error['remedy'])
            with patch.object(self.c.ApiClient, 'open') as opened:
                opened.return_value.call.return_value = value
                status, out, err = self.submit()
            self.assertEqual((status, out), (75, '')); self.assertEqual(json.loads(err), error)
        data = json.loads(self.ready.read_bytes()); data['socket'] = str(self.ready.parent / 'refused')
        self.ready.write_text(json.dumps(data))
        status, out, err = self.submit()
        self.assertEqual((status, out), (75, '')); self.assertEqual(json.loads(err)['outcome'], 'not_performed')

    def _start_with_retirement_channel(self, root, admission, script):
        from relay_engine import lifecycle_paths, store_layout

        tools = Path(__file__).resolve().parents[2]
        reader, writer = os.pipe()
        try:
            with fixture.private_idle(admission) as (idle, env), subprocess.Popen(
                [sys.executable, '-c', script, str(root), fixture.P],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                env=dict(env, PYTHONPATH=str(tools), ADT_PRIVATE_RETIREMENT_FD=str(writer)),
                pass_fds=(idle, writer),
            ) as child:
                os.close(writer)
                writer = None
                try:
                    out, err = child.communicate(timeout=CHILD_REFUSAL_S)
                finally:
                    if child.poll() is None:
                        child.kill()
                        child.communicate(timeout=5)
            self.assertFalse((root / lifecycle_paths._LIVE_LOCATOR).exists())
            with store_layout.IncumbentGuard.acquire(root, expected_lock=admission.idle.lock) as guard:
                phase = guard.read().phase
            return child.returncode, out, err, os.read(reader, 65536), phase
        finally:
            os.close(reader)
            if writer is not None:
                os.close(writer)

    def test_stopped_store_retires_with_receipt(self):
        from contextlib import closing
        from relay_engine import store_layout

        with closing(store_layout.open_catalogue(self.root)) as conn:
            store_layout.record_stop(conn, 'store', None, by='operator')
            conn.commit()
        script = """
import sys
from relay_engine import adt_cli, api_service, api_writer

def unexpected(*_, **_kwargs):
    raise AssertionError('stopped store should not join or publish')

api_writer.StoreWriter.join_project = unexpected
api_service.StoreWriter = unexpected
api_service.ApiService._publish_locator = unexpected
raise SystemExit(adt_cli.main(['engine', 'serve', '--store-root', sys.argv[1],
                              '--seal-root', sys.argv[1] + '-seal']))
"""
        status, out, err, receipt, phase = self._start_with_retirement_channel(self.root, self.admitted, script)
        self.assertEqual((status, out, err, phase), (0, '', '', 'idle'))
        idle, proof = store_layout._decode_idle_receipt(receipt)
        self.assertEqual((idle.store, idle.project, idle.phase, proof.kind),
                         (self.admitted.idle.store, fixture.P, 'idle', 'retirement'))

    def test_held_store_retires_with_receipt(self):
        from contextlib import closing
        from relay_engine import store_layout

        with closing(store_layout.open_catalogue(self.root)) as conn:
            store_layout.take_holds(conn, '019a7850-0000-7000-8000-000000000001',
                                    'cutover', [store_layout.project_scope(fixture.P)], 1)
            conn.commit()
        script = """
import sys
from relay_engine import adt_cli, api_service, api_writer

def unexpected(*_, **_kwargs):
    raise AssertionError('held store should not join or publish')

api_writer.StoreWriter.join_project = unexpected
api_service.StoreWriter = unexpected
api_service.ApiService._publish_locator = unexpected
raise SystemExit(adt_cli.main(['engine', 'serve', '--store-root', sys.argv[1],
                              '--seal-root', sys.argv[1] + '-seal']))
"""
        status, out, err, receipt, phase = self._start_with_retirement_channel(self.root, self.admitted, script)
        self.assertEqual((status, out, phase), (75, '', 'idle'), err)
        self.assertIn('store_held', err)
        idle, proof = store_layout._decode_idle_receipt(receipt)
        self.assertEqual((idle.store, idle.project, idle.phase, proof.kind),
                         (self.admitted.idle.store, fixture.P, 'idle', 'retirement'))

    def test_faulted_start_foreground_result(self):
        from relay_engine import api_writer

        tools = Path(__file__).resolve().parents[2]
        script = """
import sys
from relay_engine import adt_cli, api_service, api_writer

def unexpected(*_):
    raise AssertionError('faulted store should not publish')

api_service.ApiService._publish_locator = unexpected
cause = {cause}
api_writer.StoreWriter.wait_started = lambda _: api_writer.StartResult(
    'held', (cause,), api_writer._FaultedPort(cause, RuntimeError('fixture open fault')))
raise SystemExit(adt_cli.main(['engine', 'serve', '--store-root', sys.argv[1],
                              '--seal-root', sys.argv[1] + '-seal']))
"""
        for cause in ('start_fault', 'catalogue_unopenable'):
            with self.subTest(cause=cause):
                root = self.base / cause
                admission = fixture.admitted_store_fixture(root, fixture.P, project_name='faulted')
                status, out, err, receipt, phase = self._start_with_retirement_channel(
                    root, admission, script.format(cause=repr(cause)))
                expected = f'adt engine serve: the store at {root} cannot be opened ({cause})\n'
                self.assertEqual((status, out, err, receipt, phase),
                                 (75, '', expected, b'', 'armed'))
                self.assertEqual(api_writer.read_stop_records(root), ())
            with self.subTest(cause=cause, retirement_channel=False):
                root = self.base / f'managed-{cause}'
                admission = fixture.admitted_store_fixture(root, fixture.P, project_name='faulted')
                environment = dict(os.environ, PYTHONPATH=str(tools))
                environment.pop('ADT_PRIVATE_RETIREMENT_FD', None)
                with fixture.private_idle(admission, environment) as (idle, env):
                    child = subprocess.run(
                        [sys.executable, '-c', script.format(cause=repr(cause)), str(root)],
                        stdin=subprocess.DEVNULL, capture_output=True, text=True,
                        env=env, pass_fds=(idle,), timeout=CHILD_REFUSAL_S,
                    )
                expected = f'adt engine serve: the store at {root} cannot be opened ({cause})\n'
                self.assertEqual((child.returncode, child.stdout, child.stderr), (75, '', expected))
                self.assertEqual(api_writer.read_stop_records(root), ())

    def test_post_writer_refusal_foreground_result(self):
        from relay_engine import api_writer, lifecycle_paths, store_layout

        tools = Path(__file__).resolve().parents[2]
        unreadable = 'adt engine serve: the store at {path} cannot be opened ({cause})'
        incomplete = 'adt engine serve: this install cannot serve the store at {path} ({reason}); reinstall the kit'
        unsafe = ("adt engine serve: the engine's runtime folder {runtime} for the store at {path} cannot be used. "
                  'It may be left from an engine that did not stop cleanly, it may not be a folder private to you, '
                  'or its path may be too long. If no engine is running for this store, remove that folder, '
                  'then run this again.')
        script = """
from dataclasses import replace
import os
from pathlib import Path
import socket
import sys
from unittest.mock import patch

from relay_engine import adt_cli, api_platform, api_service, api_writer, store_layout

argv = ['engine', 'serve', '--store-root', sys.argv[1], '--seal-root', sys.argv[1] + '-seal']

if site == 'register':
    def register(_):
        raise ValueError('fixture port registration failed')
    api_service.register_port_acts = register
elif site in ('port_unrouted', 'port_missing'):
    build_platform = api_platform.build_platform

    def build():
        build = build_platform()
        composition = build.composition
        owners = dict(composition.owners)
        if site == 'port_unrouted':
            del owners['relay.submit']
        else:
            owners['relay.submit'] = 'fixture-with-no-port'
        return replace(build, composition=replace(composition, owners=owners))
    api_platform.build_platform = build
elif site in ('active_routes', 'identity'):
    read_catalogue = api_writer.StoreWriter.read_catalogue

    def read(self, fn):
        if site == 'identity' and fn.__name__ == 'identity':
            return None
        if site == 'active_routes' and 'project_routes' in fn.__code__.co_names:
            raise OSError('fixture route read failed')
        return read_catalogue(self, fn)
    api_writer.StoreWriter.read_catalogue = read
elif site == 'ready_link':
    link = os.link

    def link_without_ready(source, target, **kwargs):
        if Path(target).name == 'ready.json':
            raise FileExistsError('fixture ready link collision')
        return link(source, target, **kwargs)
    os.link = link_without_ready
    argv += ['--bridge-port', '0']
elif site == 'locator':
    publish = api_service.ApiService._publish_locator

    def publish_with_changed_incumbent(self):
        with patch.object(self._guard, '_current',
                          side_effect=store_layout.LayoutFault('incumbent-changed')):
            publish(self)
    api_service.ApiService._publish_locator = publish_with_changed_incumbent

if site == 'bridge_bind':
    with socket.socket() as occupied:
        occupied.bind(('127.0.0.1', 0))
        occupied.listen()
        raise SystemExit(adt_cli.main([*argv, '--bridge-port', str(occupied.getsockname()[1])]))
raise SystemExit(adt_cli.main(argv))
"""
        for site, template, fields in (
            ('register', unreadable, {'cause': 'start_fault'}),
            ('port_unrouted', incomplete, {'reason': 'port_unrouted'}),
            ('port_missing', incomplete, {'reason': 'port_missing'}),
            ('active_routes', unreadable, {'cause': 'catalogue_unopenable'}),
            ('ready_link', unsafe, {}),
            ('bridge_bind', incomplete, {'reason': 'bridge_port_unavailable'}),
            ('locator', unreadable, {'cause': 'incumbent-changed'}),
            ('identity', unreadable, {'cause': 'member-unproved'}),
        ):
            for owner in (False, True):
                with self.subTest(site=site, owner=owner):
                    root = self.base / f'{site}-{owner}'
                    admission = fixture.admitted_store_fixture(root, fixture.P, project_name='refused')
                    command = f'site = {site!r}\n' + script
                    if owner:
                        status, out, err, receipt, phase = self._start_with_retirement_channel(
                            root, admission, command)
                    else:
                        environment = dict(os.environ, PYTHONPATH=str(tools))
                        environment.pop('ADT_PRIVATE_RETIREMENT_FD', None)
                        with fixture.private_idle(admission, environment) as (idle_fd, env):
                            child = subprocess.run(
                                [sys.executable, '-c', command, str(root)], stdin=subprocess.DEVNULL,
                                capture_output=True, text=True, env=env, pass_fds=(idle_fd,),
                                timeout=CHILD_REFUSAL_S,
                            )
                        status, out, err = child.returncode, child.stdout, child.stderr
                        with store_layout.IncumbentGuard.acquire(
                                root, expected_lock=admission.idle.lock) as guard:
                            phase = guard.read().phase
                    cutoff = site == 'identity'
                    if site == 'ready_link':
                        store_id = lifecycle_paths.store_target(str(root)).store_id
                        fields = {'runtime': lifecycle_paths.runtime_dir(
                            store_id, platform=sys.platform, environ=os.environ, home=os.environ['HOME'])}
                    expected = template.format(path=str(root), **fields) + '\n'
                    self.assertEqual((status, out, err), (75 if cutoff else 1, '', expected))
                    self.assertEqual(api_writer.read_stop_records(root), ())
                    self.assertEqual(phase, 'armed' if cutoff else 'idle')
                    if owner and cutoff:
                        self.assertEqual(receipt, b'')
                    elif owner:
                        idle, proof = store_layout._decode_idle_receipt(receipt)
                        self.assertEqual((idle.store, idle.project, idle.phase, proof.kind),
                                         (admission.idle.store, fixture.P, 'idle', 'retirement'))

    def test_writer_refusal_retains_provisional_stop_diagnostic(self):
        import re
        from relay_engine import api_writer, store_layout

        tools = Path(__file__).resolve().parents[2]
        script = """
from pathlib import Path
import runpy
import sys
from relay_engine import adt_cli, api_writer

report = runpy.run_path(str(Path(adt_cli.__file__).resolve().parents[1] / 'adt'))[
    '_report_incomplete_stop']
if cause == 'member-unproved':
    read_catalogue = api_writer.StoreWriter.read_catalogue

    def read(self, fn):
        return None if fn.__name__ == 'identity' else read_catalogue(self, fn)
    api_writer.StoreWriter.read_catalogue = read
else:
    api_writer.StoreWriter.wait_started = lambda _: api_writer.StartResult(
        'held', (cause,), api_writer._FaultedPort(cause, RuntimeError('fixture open fault')))
raise SystemExit(adt_cli.main(['engine', 'serve', '--store-root', sys.argv[1],
                              '--seal-root', sys.argv[1] + '-seal'],
                             stop_report=report))
"""
        for cause in ('start_fault', 'catalogue_unopenable', 'member-unproved'):
            for owner in (False, True):
                with self.subTest(cause=cause, owner=owner):
                    root = self.base / f'diagnostic-{cause}-{owner}'
                    admission = fixture.admitted_store_fixture(root, fixture.P, project_name='refused')
                    command = f'cause = {cause!r}\n' + script
                    if owner:
                        status, out, err, receipt, phase = self._start_with_retirement_channel(
                            root, admission, command)
                        self.assertEqual(receipt, b'')
                    else:
                        environment = dict(os.environ, PYTHONPATH=str(tools))
                        environment.pop('ADT_PRIVATE_RETIREMENT_FD', None)
                        with fixture.private_idle(admission, environment) as (idle_fd, env):
                            child = subprocess.run(
                                [sys.executable, '-c', command, str(root)], stdin=subprocess.DEVNULL,
                                capture_output=True, text=True, env=env, pass_fds=(idle_fd,),
                                timeout=CHILD_REFUSAL_S,
                            )
                        status, out, err = child.returncode, child.stdout, child.stderr
                        with store_layout.IncumbentGuard.acquire(
                                root, expected_lock=admission.idle.lock) as guard:
                            phase = guard.read().phase
                    self.assertEqual((status, out, phase), (75, '', 'armed'), err)
                    refusal = f'adt engine serve: the store at {root} cannot be opened ({cause})\n'
                    diagnostic = (r'adt engine serve: provisional stop instance=[0-9a-f]{32} '
                                  r'origin=\d+\.\d{6} holder=\(\d+, \d+\) '
                                  r'cause=OSError offset=[0-3]\.\d{6} '
                                  r'outstanding=Store admission unresolved; original arm remains fenced\n')
                    self.assertRegex(err, r'\A' + re.escape(refusal) + diagnostic + r'\Z')
                    self.assertEqual(api_writer.read_stop_records(root), ())

    def _run_open_file_limit_child(self, mode):
        tools = Path(__file__).resolve().parents[2]
        code = """
import resource, runpy, sys
mode = sys.argv.pop(1)
limit = resource.RLIMIT_NOFILE
_, hard = resource.getrlimit(limit)
resource.setrlimit(limit, (256, hard))
if mode != 'raise':
    real_setrlimit = resource.setrlimit

    def setrlimit(which, limits):
        if which != limit:
            return real_setrlimit(which, limits)
        if mode == 'failure':
            raise OSError('injected open-file raise failure')
        # Deliberately report success without raising the live limit.
        return None

    resource.setrlimit = setrlimit
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name='__main__')
"""
        with fixture.private_idle(self.admitted) as (idle_fd, environment):
            proc = subprocess.Popen([sys.executable, '-c', code, mode, str(tools / 'adt'),
                                     'engine', 'serve', '--store-root', str(self.root),
                                     '--seal-root', str(self.base / 'seal')],
                                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, text=True, env=environment,
                                    pass_fds=(idle_fd,))
        try:
            self.assertTrue(select.select([proc.stdout], [], [], CHILD_START_S)[0], 'no ready line')
            ready = proc.stdout.readline().strip()
            if not ready:
                self.fail(proc.communicate(timeout=5)[1])
            self.assertTrue(Path(ready).is_file(), ready)
            proc.send_signal(signal.SIGTERM)
            stdout, stderr = proc.communicate(timeout=10)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate(timeout=10)
        self.assertEqual((proc.returncode, stdout), (75, ''), stderr)
        return [line for line in stderr.splitlines() if line.startswith('adt engine serve: open-file ')]

    def test_service_raises_open_file_limit(self):
        lines = self._run_open_file_limit_child('raise')
        self.assertEqual(len(lines), 1, lines)
        expected_prefix = 'adt engine serve: open-file soft limit '
        self.assertTrue(lines[0].startswith(expected_prefix), lines)
        raised = int(lines[0][len(expected_prefix):])
        if sys.platform == 'linux':
            import resource

            self.assertEqual(raised, resource.getrlimit(resource.RLIMIT_NOFILE)[1])
        else:
            self.assertGreater(raised, 256)

    def test_open_file_limit_no_raise_control(self):
        self.assertEqual(self._run_open_file_limit_child('no-raise'),
                         ['adt engine serve: open-file soft limit 256'])

    def test_raise_failure_keeps_limit(self):
        self.assertCountEqual(self._run_open_file_limit_child('failure'), [
            'adt engine serve: open-file soft limit 256',
            'adt engine serve: open-file limit raise failed',
        ])

    def test_darwin_open_file_limit_is_capped_and_never_lowered(self):
        import resource
        from relay_engine import adt_cli

        limit = resource.RLIMIT_NOFILE
        for soft, hard, ceiling, target in (
            (256, resource.RLIM_INFINITY, 10240, 10240),
            (256, 4096, 10240, 4096),
            (256, 20000, 10240, 10240),
            (12000, 20000, 10240, 12000),
        ):
            with (self.subTest(soft=soft, hard=hard, ceiling=ceiling),
                  patch.object(sys, 'platform', 'darwin'),
                  patch.object(adt_cli, '_darwin_open_file_ceiling', return_value=ceiling),
                  patch.object(resource, 'getrlimit', side_effect=[(soft, hard), (target, hard)]),
                  patch.object(resource, 'setrlimit') as adjust):
                self.assertEqual(adt_cli._raise_serve_open_file_limit(), (target, False))
                if target > soft:
                    adjust.assert_called_once_with(limit, (target, hard))
                else:
                    adjust.assert_not_called()

    def test_installed_serve_refusal_has_no_open_file_line(self):
        tool = Path(__file__).resolve().parents[2] / 'adt'
        absent = self.base / 'absent-for-installed-serve'
        child = subprocess.run([sys.executable, str(tool), 'engine', 'serve',
                                '--store-root', str(absent), '--seal-root', str(self.base / 'seal')],
                               capture_output=True, text=True, timeout=CHILD_START_S)
        self.assertEqual(
            (child.returncode, child.stdout, child.stderr),
            (1, '', f'adt engine serve: no store at {absent}: there is no folder there\n'),
        )

    def test_in_process_cli_start_leaves_limit_and_stderr(self):
        import resource
        from relay_engine import api_service

        with fixture.low_open_file_limit() as constrained:
            with fixture.private_idle(self.admitted) as (fd, environment):
                environment['ADT_PRIVATE_IDLE_FD'] = str(os.dup(fd))
                with patch.dict(os.environ, environment), patch.object(
                    api_service.ApiService, 'serve_forever'
                ) as served, patch.object(resource, 'setrlimit') as adjust:
                    status, out, err = self.run_command(
                        ['engine', 'serve', '--store-root', str(self.root),
                         '--seal-root', str(self.base / 'seal')])
            served.assert_called_once()
            adjust.assert_not_called()
            self.assertEqual(status, 0, err)
            self.assertTrue(Path(out.strip()).is_absolute(), out)
            self.assertNotIn('open-file', err)
            self.assertEqual(resource.getrlimit(resource.RLIMIT_NOFILE), constrained)

    def test_notifier_ack_wait_past_fd_setsize(self):
        tools = Path(__file__).resolve().parents[2]
        code = """
import fcntl, json, resource, runpy, select, socket, sys, time
from types import SimpleNamespace

limit = resource.RLIMIT_NOFILE
soft, hard = resource.getrlimit(limit)
if soft < 2048:
    resource.setrlimit(limit, (2048, hard))
custody_type = runpy.run_path(sys.argv[1])['_NotifierCustodian']
left, right = socket.socketpair()
with left, right, socket.socket(fileno=fcntl.fcntl(left, fcntl.F_DUPFD, 1025)) as high:
    try:
        select.select([high], [], [], 0)
    except ValueError:
        pass
    else:
        raise AssertionError('select control accepted high socket')
    custody = object.__new__(custody_type)
    custody._epoch = 'fixture'
    custody._read_identity = [11, 22]
    custody._channel = SimpleNamespace(socket=high)
    custody._disabled = True
    payload = {'epoch': 'fixture', 'kind': 'ready', 'gate': [11, 22]}
    right.sendall(json.dumps(payload).encode() + bytes([10]))
    assert custody.acknowledge(time.monotonic() + 1, lambda: False)
    assert not custody._disabled
"""
        result = subprocess.run([sys.executable, '-B', '-c', code, str(tools / 'adt')],
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_custodian_watches_a_high_gate(self):
        tools = Path(__file__).resolve().parents[2]
        child = """
import runpy, select, sys

m = runpy.run_path(sys.argv[1])
gate, channel = map(int, sys.argv[2:])
try:
    select.select([gate], [], [], 0)
except ValueError:
    pass
else:
    raise AssertionError('select control accepted inherited high gate')
g = m['_custody_loop'].__globals__
g['_notifier_path'] = lambda *args: '/unused-fixture-path'
g['_launch_notification'] = (
    lambda fd, cancelled, *_: 'refused' if fd == gate and cancelled.wait(1) else 'unknown'
)
raise SystemExit(m['_custodian'](gate, channel, 'fixture', None))
"""
        parent = """
import fcntl, os, resource, runpy, socket, subprocess, sys

tool, child_code = sys.argv[1:]
m = runpy.run_path(tool)
limit = resource.RLIMIT_NOFILE
soft, hard = resource.getrlimit(limit)
if soft < 2048:
    resource.setrlimit(limit, (2048, hard))
r, w = os.pipe()
os.set_blocking(r, False)
high = fcntl.fcntl(r, fcntl.F_DUPFD, 1025)
os.close(r)
left, right = socket.socketpair()
with left, right:
    left.settimeout(5)
    with subprocess.Popen([sys.executable, '-B', '-c', child_code, tool, str(high),
                           str(right.fileno())], pass_fds=(high, right.fileno()),
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as proc:
        try:
            right.close()
            os.close(high)
            control = m['_Control'](left)
            ready = control.receive()
            assert ready['epoch'] == 'fixture' and ready['kind'] == 'ready', ready
            ticket = [1, 'fixture-ticket', 0]
            control.send({'kind': 'offer', 'epoch': 'fixture', 'ticket': ticket,
                          'argv': [m['_builtin_notifier']()]})
            os.close(w)
            reply = control.receive()
            if reply and reply.get('outcome') == 'refused':
                control.send({'kind': 'settled', 'epoch': 'fixture', 'ticket': ticket})
            left.shutdown(socket.SHUT_WR)
            out, err = proc.communicate(timeout=5)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate(timeout=5)
assert (reply, proc.returncode) == (
    {'epoch': 'fixture', 'ticket': ticket, 'outcome': 'refused'}, 0
), (reply, proc.returncode, out, err)
assert err == '', err
"""
        result = subprocess.run([sys.executable, '-B', '-c', parent, str(tools / 'adt'), child],
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_serve_command_prints_ready_path(self):
        tools = Path(__file__).resolve().parents[2]
        with fixture.private_idle(self.admitted) as (idle_fd, environment):
            proc = subprocess.Popen([sys.executable, str(tools / 'adt'), 'engine', 'serve',
                '--store-root', str(self.root),
                '--seal-root', str(self.base / 'seal')], stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                env=environment, pass_fds=(idle_fd,))
        def finish():
            if proc.poll() is None: proc.terminate()
            proc.communicate(timeout=10)
        self.addCleanup(finish)
        self.assertTrue(select.select([proc.stdout], [], [], CHILD_START_S)[0], 'no ready line')
        line = proc.stdout.readline().strip()
        self.assertTrue(Path(line).is_absolute(), line)
        self.assertTrue(Path(line).is_file())
        proc.send_signal(signal.SIGTERM)
        out, err = proc.communicate(timeout=10)
        self.assertEqual((proc.returncode, out), (75, ''), err)
        self.assertRegex(err, r'\Aadt engine serve: open-file soft limit -?\d+\n'
                              r'adt engine: run [0-9a-f]{32} stopped, exit 75, '
                              r'0 abandoned, stop record none\n\Z')
        self.assertFalse(Path(line).exists())

    def _assert_production_refusal(self, spelling, canonical, reason, *, seal_root=None,
                                   guard_seal=False):
        from relay_engine import api_service, approval_seal, store_layout

        record = self.root / store_layout._INCUMBENT
        original = record.read_bytes()
        argv = ['engine', 'serve', '--store-root', str(spelling)]
        if seal_root is not None:
            argv.extend(['--seal-root', str(seal_root)])
        scratch_seal = self.base.resolve() / 'refusal-seal'
        seal_guard = guard_scratch_seal_install(scratch_seal) if guard_seal else nullcontext()
        seal_route = (patch.object(approval_seal, 'production_root', return_value=scratch_seal)
                      if guard_seal else nullcontext())
        if guard_seal:
            self.assertFalse(scratch_seal.exists())
        with fixture.private_idle(self.admitted) as (fd, environment):
            environment['ADT_PRIVATE_IDLE_FD'] = str(os.dup(fd))
            with patch.dict(os.environ, environment), patch.object(
                store_layout, 'production_root', return_value=canonical
            ), patch.object(api_service.ApiService, 'arm_foreground'), patch.object(
                store_layout.IncumbentGuard, 'arm', side_effect=store_layout.LayoutFault('test-arm-reached')
            ) as arm, patch.object(api_service.StoreWriter, 'start') as writer, seal_route, seal_guard as install:
                try:
                    status, output, error = self.run_command(argv)
                except ScratchSealRefused as refusal:
                    self.fail(str(refusal))
        if guard_seal:
            install.assert_called_once()
            self.assertTrue(scratch_seal.is_dir())
        self.assertEqual((status, output), (1, ''))
        self.assertIn(reason, error)
        arm.assert_not_called()
        writer.assert_not_called()
        self.assertEqual(record.read_bytes(), original)

    def test_child_refuses_receipt_only_production_before_open(self):
        self._assert_production_refusal(self.root, self.root, 'startup-unverified', guard_seal=True)

    def test_canonical_production_inode_cannot_use_isolated_intake(self):
        actual = self.root.resolve()
        canonical = actual.with_name(actual.name.upper())
        original_lstat = Path.lstat

        def case_insensitive_lstat(path):
            return original_lstat(actual if path == canonical else path)

        with patch.object(Path, 'lstat', case_insensitive_lstat):
            self._assert_production_refusal(actual, canonical, 'startup-unverified', guard_seal=True)

    def _mark_fixture_production(self):
        import sqlite3

        from relay_engine import store_layout

        with sqlite3.connect(store_layout.catalogue_path(self.root)) as catalogue:
            catalogue.execute("UPDATE catalogue_identity SET kind='production' WHERE id=1")
        catalogue.close()

    def test_production_alias_cannot_use_isolated_intake(self):
        self._mark_fixture_production()
        alias = self.base / 'alias'
        alias.symlink_to(self.root, target_is_directory=True)
        self._assert_production_refusal(
            alias, self.base / 'original-production-root', 'wrong-kind',
            seal_root=self.base / 'seal',
        )

    def test_production_alias_without_seal_root_refuses_before_catalogue(self):
        self._mark_fixture_production()
        alias = self.base / 'alias'
        alias.symlink_to(self.root, target_is_directory=True)
        self._assert_production_refusal(
            alias, self.base / 'original-production-root', 'seal_root_required',
        )

    def test_production_child_checks_expiry_under_original_lock(self):
        from relay_engine import operator_terminal, owner_start, store_layout
        from relay_engine.tests.test_owner_start import EXPIRES, ISSUED, installed_key

        self._mark_fixture_production()
        root = self.root.resolve()
        record = root / store_layout._INCUMBENT
        original = record.read_bytes()
        key = self.base / 'synthetic-signer'
        subprocess.run(['/usr/bin/ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-f', str(key)],
                       check=True, capture_output=True, timeout=10)
        public_key = key.with_suffix('.pub')
        raw_key = installed_key(public_key, None)

        def prove(message):
            return subprocess.run(['/usr/bin/ssh-keygen', '-Y', 'sign', '-f', str(key),
                                   '-n', 'adt-terminal-check-v1'], input=message, check=True,
                                  capture_output=True, timeout=10).stdout

        child_script = """
from pathlib import Path
import runpy
import sys
from unittest.mock import patch
from relay_engine import adt_cli, api_service, approval_seal, operator_terminal, owner_start, store_layout
from relay_engine.tests.test_adt_cli import ScratchSealRefused, guard_scratch_seal_install
from relay_engine.tests.test_owner_start import installed_key
root, project, pub, clock, expiry_cut, scratch_seal = sys.argv[1:]
current = [int(clock)]

create_runtime = api_service.ApiService._create_runtime
witness_child_epoch = owner_start.witness_child_epoch

def at_runtime(service, store):
    create_runtime(service, store)
    if expiry_cut == 'runtime':
        current[0] += 1

def at_witness(*args, **kwargs):
    witness_child_epoch(*args, **kwargs)
    if expiry_cut == 'witness':
        current[0] += 1

with (patch.object(store_layout, 'production_root', return_value=Path(root)),
      patch.object(operator_terminal, '_installed_key', return_value=installed_key(pub, None)),
      patch.object(owner_start, '_clock_ns', side_effect=lambda: current[0]),
      patch.object(api_service.ApiService, '_create_runtime', at_runtime),
      patch.object(owner_start, 'witness_child_epoch', at_witness),
      patch.object(store_layout.IncumbentGuard, 'arm',
                   side_effect=store_layout.LayoutFault('checked-startup-gate')),
      patch.object(approval_seal, 'production_root', return_value=Path(scratch_seal)),
      guard_scratch_seal_install(Path(scratch_seal)) as install):
    try:
        status = adt_cli.main(['engine', 'serve', '--store-root', root])
    except ScratchSealRefused as refusal:
        print(refusal, file=sys.stderr)
        raise SystemExit(1) from None
    install.assert_called_once()
    raise SystemExit(status)
"""
        with (patch.object(store_layout, 'production_root', return_value=root),
              patch.object(operator_terminal, '_installed_key', return_value=raw_key),
              patch.object(owner_start, '_clock_ns', return_value=ISSUED)):
            selection = owner_start.StartSelection.checked(root, self.admitted.idle.store, fixture.P)
            owner = owner_start.NativeIdentity.current()
            cases = ((EXPIRES - 1, 'none', True, 'checked-startup-gate'),
                     (EXPIRES, 'none', False, 'startup_expired'),
                     (EXPIRES - 1, 'runtime', False, 'startup_expired'),
                     (EXPIRES - 1, 'witness', True, 'startup_expired'),
                     (EXPIRES - 1, 'no-ack', False, 'startup_witness'))
            for now, expiry_cut, expect_witness, reason in cases:
                with self.subTest(now=now, expiry_cut=expiry_cut):
                    scratch_seal = self.base.resolve() / f'expiry-seal-{now}-{expiry_cut}'
                    self.assertFalse(scratch_seal.exists())
                    attempt = owner_start.authorize_owner_start(selection, owner, prove=prove, show=lambda _: None)
                    with owner_start.startup_listener() as (listener, path):
                        with fixture.private_idle(self.admitted) as (fd, environment):
                            environment['ADT_PRIVATE_START_SOCKET'] = str(path)
                            child = attempt.spawn(lambda: subprocess.Popen(
                                [sys.executable, '-c', child_script, str(root), fixture.P, str(public_key), str(now),
                                 expiry_cut, str(scratch_seal)],
                                env=environment, pass_fds=(fd,), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True))
                        try:
                            deadline = time.monotonic() + 5
                            with owner_start.offer_child_start(listener, child, attempt, deadline=deadline) as peer:
                                if expect_witness:
                                    owner_start.read_child_epoch(peer, child, deadline=deadline, idle=self.admitted.idle)
                                output, error = child.communicate(timeout=6)
                            self.assertEqual((child.returncode, output), (1, ''), error)
                            self.assertNotIn(SEAL_GUARD_REFUSAL, error)
                            self.assertIn(reason, error)
                        except owner_start.StartupRefused as failure:
                            if child.poll() is None:
                                raise
                            output, error = child.communicate(timeout=5)
                            self.assertNotIn(SEAL_GUARD_REFUSAL, error)
                            self.fail(f'{failure.reason}: {child.returncode} {output} {error}')
                        finally:
                            if child.poll() is None:
                                child.kill()
                                child.communicate(timeout=5)
                    self.assertTrue(scratch_seal.is_dir())
                    self.assertEqual(record.read_bytes(), original)

    def test_serve_missing_console_page_names_roster_entry(self):
        from relay_engine import api_operator_bridge, version
        page = self.base / 'console_page'
        page.mkdir()
        (page / 'index.html').write_bytes(b'fixture html')
        (page / 'page.css').write_bytes(b'fixture css')
        with (patch.object(api_operator_bridge, '_PAGE_DIRECTORY', page),
              patch.object(version, 'fingerprint',
                           side_effect=version.FingerprintError('missing-member')) as fingerprint):
            status, out, err = self.run_command(
                ['engine', 'serve', '--store-root', str(self.root),
                 '--seal-root', str(self.base / 'seal'), '--bridge-port', '0'])
        self.assertEqual((status, out), (1, ''))
        self.assertEqual(err, f'adt engine serve: this install cannot serve the store at {self.root} '
                              '(console_page_unavailable: relay_engine/console_page/page.js); '
                              'reinstall the kit\n')
        fingerprint.assert_not_called()

    def test_serve_start_refusals_print_one_line(self):
        from relay_engine import api_service, store_layout, version
        # Literal copies of the serve refusal words, not strings.INVENTORY.
        templates = {'serve-no-folder': 'adt engine serve: no store at {path}: there is no folder there', 'serve-no-catalogue': 'adt engine serve: no store at {path}: the folder has no store catalogue', 'serve-store-unreadable': 'adt engine serve: the store at {path} cannot be opened ({cause})', 'serve-store-locked': 'adt engine serve: the store at {path} is already served by another adt engine serve; stop that one first', 'serve-project-unavailable': 'adt engine serve: project {project} cannot be opened in the store at {path}', 'serve-runtime-unsafe': "adt engine serve: the engine's runtime folder {runtime} for the store at {path} cannot be used. It may be left from an engine that did not stop cleanly, it may not be a folder private to you, or its path may be too long. If no engine is running for this store, remove that folder, then run this again.", 'serve-runtime-unnamed': "adt engine serve: the engine's runtime folder for the store at {path} could not be found. Check that HOME is your own folder, and on Linux that XDG_RUNTIME_DIR is unset or a folder private to you, then run this again.", 'serve-install-incomplete': 'adt engine serve: this install cannot serve the store at {path} ({reason}); reinstall the kit', 'serve-install-mismatch': "adt engine serve: this install's files do not match its roster ({cause}), so it will not serve the store at {path}; reinstall the kit"}
        empty = self.base / 'empty-folder'
        empty.mkdir()
        absent = self.base / 'absent-folder'
        cases = [
            ('serve-no-folder', absent, None, {}),
            ('serve-no-catalogue', empty, None, {}),
            ('serve-store-unreadable', self.root, store_layout.LayoutFault('bad-kind'), {'cause': 'bad-kind'}),
            ('serve-store-locked', self.root, api_service.ServiceStartRefused('store_locked'), {}),
            ('serve-project-unavailable', self.root, api_service.ServiceStartRefused('ledger_unavailable', project=fixture.P), {'project': fixture.P}),
            ('serve-runtime-unsafe', self.root, api_service.ServiceStartRefused('runtime_dir_unsafe', runtime=str(self.base / 'runtime-left')), {'runtime': str(self.base / 'runtime-left')}),
            ('serve-runtime-unnamed', self.root, api_service.ServiceStartRefused('runtime_dir_unsafe'), {}),
            ('serve-install-incomplete', self.root, api_service.ServiceStartRefused('port_missing'), {'reason': 'port_missing'}),
            ('serve-install-incomplete', self.root, api_service.ServiceStartRefused('port_unrouted'), {'reason': 'port_unrouted'}),
            ('serve-install-mismatch', self.root, version.FingerprintError('missing-member'), {'cause': 'missing-member'}),
            ('serve-no-folder', self.base / 'missing\nfolder', None, {}),
            ('serve-install-mismatch', self.base / 'mismatch\nfolder', version.FingerprintError('missing-member'), {'cause': 'missing-member'}),
        ]
        for key, root, error, fields in cases:
            with self.subTest(key=key, path=str(root), reason=fields.get('reason')):
                absolute = os.path.abspath(root)
                if '\n' in absolute:
                    raw = os.fsencode(absolute)
                    shown = 'unrecognized-input (sha256:' + hashlib.sha256(raw).hexdigest()[:12] + ', length ' + str(len(raw)) + ')'
                else:
                    shown = absolute
                expected = templates[key].format(path=shown, **fields) + '\n'
                control = (patch.object(api_service.ApiService, 'start', side_effect=error)
                           if error is not None else nullcontext())
                with control:
                    status, out, err = self.run_command(
                        ['engine', 'serve', '--store-root', str(root),
                         '--seal-root', str(self.base / 'seal')])
                self.assertEqual((status, out), (1, ''))
                self.assertEqual(err, expected)


class EngineServeSealRootTests(unittest.TestCase):
    def test_refuses_wrong_root_before_constructing_service(self):
        from relay_engine import adt_cli, store_layout

        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary).resolve()
            production = base / 'production'
            isolated = base / 'isolated'
            production.mkdir()
            isolated.mkdir()
            for root, extra, reason in (
                (production, ['--seal-root', str(base / 'seal')], 'seal_root_not_allowed'),
                (isolated, [], 'seal_root_required'),
                (isolated, ['--seal-root', 'relative'], 'seal_root_required'),
                (isolated, ['--seal-root', str(isolated / 'seal')], 'seal_root_required'),
            ):
                with self.subTest(root=root, extra=extra):
                    err = io.StringIO()
                    with (patch.object(store_layout, 'production_root', return_value=production),
                          patch.object(adt_cli.api_service, 'ApiService') as service,
                          redirect_stderr(err)):
                        result = adt_cli.main(['engine', 'serve', '--store-root', str(root), *extra])
                    self.assertEqual(result, 1)
                    self.assertIn(reason, err.getvalue())
                    self.assertNotIn('reinstall', err.getvalue())
                    service.assert_not_called()
                    self.assertEqual(list(root.iterdir()), [])

    def test_passes_selected_root_to_service(self):
        from relay_engine import adt_cli, approval_seal, store_layout

        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary).resolve()
            canonical_store = base / 'production'
            canonical_seal = base / 'production-seal'
            isolated_store = base / 'isolated'
            isolated_seal = base / 'isolated-seal'
            for root, explicit, selected in (
                (canonical_store, None, canonical_seal),
                (isolated_store, isolated_seal, isolated_seal),
            ):
                with self.subTest(root=root):
                    argv = ['engine', 'serve', '--store-root', str(root)]
                    if explicit is not None:
                        argv.extend(['--seal-root', str(explicit)])
                    with (patch.object(store_layout, 'production_root', return_value=canonical_store),
                          patch.object(approval_seal, 'production_root', return_value=canonical_seal),
                          patch.object(adt_cli.api_service, 'ApiService') as service):
                        service.return_value.start.return_value = None
                        self.assertEqual(adt_cli.main(argv), 0)
                    self.assertEqual(service.call_args.kwargs['seal_root'], selected)
                    service.return_value.stop.assert_called_once()
