"""Seat replacement through the provisioning writer and signed terminal route."""

import base64
from contextlib import closing, redirect_stderr, redirect_stdout
from functools import partial
from io import StringIO
import json
from pathlib import Path
import runpy
import sys
import unittest
from unittest.mock import Mock, patch

from relay_engine import adt_cli, api_client, api_provisioning_service, jcs, lifecycle_outbox
from relay_engine import api_sessions, operator_terminal, provisioning_cli, provisioning_files, seat_cli, store_layout, submit
from relay_engine.api_principals import OperatorPrincipal
from relay_engine.api_protocol import ComponentRefusal
from relay_engine.seat_cli import seat_group
from relay_engine.tests import test_api_provisioning as issue_fixture
from relay_engine.tests import test_api_relay_read as read_fixture
from relay_engine.tests import test_provisioning_claim as claim_fixture
from relay_engine.tests.test_api_terminal import arguments


class ReplacementTests(unittest.TestCase):
    setUp = read_fixture.RelayReadTests.setUp
    start = read_fixture.RelayReadTests.start
    client = read_fixture.RelayReadTests.client
    open_signed = read_fixture.RelayReadTests.sign_in
    success = read_fixture.RelayReadTests.success
    refuse = read_fixture.RelayReadTests.refuse
    read = read_fixture.RelayReadTests.read
    submit = read_fixture.RelayReadTests.submit
    write = read_fixture.RelayReadTests.write
    observe = read_fixture.RelayReadTests.observe
    add_team = read_fixture.RelayReadTests.add_team
    start_claim = claim_fixture.ClaimTests.start_claim
    seed_seats = claim_fixture.ClaimTests.seed_seats
    setup_issue = issue_fixture.ProvisioningTests.setup_issue
    issue = issue_fixture.ProvisioningTests.issue
    key_path = issue_fixture.ProvisioningTests.key_path
    boot_path = issue_fixture.ProvisioningTests.boot_path
    sign_in_issued = issue_fixture.ProvisioningTests.sign_in_issued
    rows = issue_fixture.ProvisioningTests.rows

    def set_up_issued_seat(self):
        self.setup_issue()
        return self.success(self.issue())

    def new_request(self):
        return self.request | {'key_id': submit.new_uuid7(next(self.clock))}

    def replace_seat(self, request=None, client=None):
        return (client or self.planner).call('seat.replace',
            request if request is not None else self.new_request())

    def planner_binding(self):
        def read(conn):
            with closing(conn.execute(
                "SELECT id FROM seat_sessions WHERE host_session_id='test-planner-original' AND ended_at IS NULL"
            )) as rows:
                session_id = rows.fetchone()[0]
            return api_sessions.current_binding(conn, session_id)
        return self.observe(read)

    def test_replace_refuses_vacant_seat(self):
        self.setup_issue()
        self.refuse(self.replace_seat(self.request), 'E_API_CONFLICT', 'seat_vacant')
        self.assertEqual(self.rows(), [])
        self.assertEqual(self.seat_events(), [])
        self.assertFalse(self.key_path().exists())

    def seat_events(self, seat=issue_fixture.TARGET):
        def read(conn):
            with closing(conn.execute(
                    'SELECT subkind,actor_kind FROM lifecycle_outbox WHERE seat_id=?', (seat,))) as rows:
                return rows.fetchall()
        return self.observe(read)

    def test_replace_ends_old_issues_new(self):
        self.set_up_issued_seat()
        old = self.sign_in_issued()
        untouched = self.key_path().with_name('foreign')
        untouched.write_text('keep')
        answer = self.success(self.replace_seat())
        self.assertFalse(self.key_path().exists())
        self.assertFalse(self.boot_path().exists())
        self.assertEqual(untouched.read_text(), 'keep')
        self.assertTrue(Path(answer['key_path']).exists())
        self.assertTrue(Path(answer['boot_path']).exists())
        self.refuse(self.read(old, self.boot), 'E_API_AUTH', 'key_replaced')
        self.assertEqual(self.seat_events(), [('seat_registered', 'occupant'), ('seat_replaced', 'occupant')])
        def actor(conn):
            with closing(conn.execute(
                "SELECT actor_occupant_id FROM lifecycle_outbox WHERE seat_id=? AND subkind='seat_replaced'",
                (issue_fixture.TARGET,),
            )) as rows:
                return rows.fetchall()
        self.assertEqual(self.observe(actor), [(self.planner_binding().occupant_id,)])

    def test_replace_index_order_and_rollback(self):
        self.set_up_issued_seat()
        self.sign_in_issued()
        before = self.rows(), self.seat_events()
        request = self.new_request()
        with patch.object(lifecycle_outbox, 'append_seat_row', side_effect=ValueError('fixture')):
            self.refuse(self.replace_seat(request), 'E_API_INTERNAL', 'handler_fault')
        self.assertEqual((self.rows(), self.seat_events()), before)
        def sessions(conn):
            with closing(conn.execute('SELECT ended_at FROM seat_sessions WHERE seat_id=?',
                                      (issue_fixture.TARGET,))) as rows:
                return rows.fetchall()
        self.assertEqual(self.observe(sessions), [(None,)])
        self.assertTrue(self.key_path().exists())
        self.assertTrue(self.boot_path().exists())
        self.success(self.replace_seat(request))
        self.assertEqual(sum(ended is None for _, _, ended in self.rows()), 1)
        self.assertNotEqual(self.observe(sessions), [(None,)])

    def test_queued_replace_stale_binding(self):
        self.set_up_issued_seat()
        writer = self.service.writer
        normal = writer.submit
        before = self.rows()

        def submit_after_move(project, job):
            if isinstance(job, api_provisioning_service.ProvisionJob):
                self.open_signed('planner', suffix='moved')
            return normal(project, job)

        with patch.object(writer, 'submit', side_effect=submit_after_move):
            self.refuse(self.replace_seat(), 'E_API_AUTH', 'session_not_current')
        self.assertEqual(self.rows(), before)
        self.assertTrue(self.key_path().exists())

    def test_queued_replace_ended_session(self):
        self.set_up_issued_seat()
        session_id = self.planner_binding().session_id
        writer = self.service.writer
        normal = writer.submit
        before = self.rows(), self.seat_events()

        def submit_after_end(project, job):
            if isinstance(job, api_provisioning_service.ProvisionJob):
                ended_at = next(self.clock)
                self.write(lambda conn: conn.execute(
                    'UPDATE seat_sessions SET ended_at=? WHERE id=?', (ended_at, session_id)).close())
            return normal(project, job)

        with patch.object(writer, 'submit', side_effect=submit_after_end):
            self.refuse(self.replace_seat(), 'E_API_AUTH', 'session_not_current')
        self.assertEqual((self.rows(), self.seat_events()), before)
        self.assertTrue(self.key_path().exists())
        self.assertTrue(self.boot_path().exists())

    def test_late_cleanup_spares_newer(self):
        self.set_up_issued_seat()
        deletions = []
        with patch.object(provisioning_files, 'delete_occupant_files',
                          side_effect=lambda *args: deletions.append(args)):
            first = self.success(self.replace_seat())
            second = self.success(self.replace_seat())
        self.assertEqual(len(deletions), 2)
        for args in reversed(deletions):
            provisioning_files.delete_occupant_files(*args)
        self.assertFalse(Path(first['key_path']).exists())
        self.assertTrue(Path(second['key_path']).exists())
        self.assertTrue(Path(second['boot_path']).exists())

    def test_replace_post_commit_delete_fault_keeps_success(self):
        self.set_up_issued_seat()
        old = self.rows()[0][1]
        with patch.object(provisioning_files, 'delete_occupant_files',
                          side_effect=OSError('fixture: post-commit deletion')) as delete:
            answer = self.replace_seat()
        delete.assert_called_once()
        self.assertIsNotNone(next(row[2] for row in self.rows() if row[1] == old))
        self.assertTrue(self.key_path().is_file())
        self.assertTrue(self.boot_path().is_file())
        answer = self.success(answer)
        self.assertTrue(Path(answer['key_path']).is_file())
        self.assertTrue(Path(answer['boot_path']).is_file())

    def test_run_seat_replace_resumes_and_prints_boot_path(self):
        self.set_up_issued_seat()
        key = api_client.SeatKey(**self.keys['planner'])

        session_id = self.planner_binding().session_id
        stdout, stderr = StringIO(), StringIO()
        argv = [self.request['seat_address'], '--skill', self.request['skill'],
                '--boot', self.boot, '--key', 'fixture-key', '--session-id', session_id,
                '--ready', self.ready.path]
        with (patch.object(api_client, 'read_key_file', return_value=key),
              redirect_stdout(stdout), redirect_stderr(stderr)):
            status = provisioning_cli.run_seat_replace(argv)
        self.assertFalse(key.key_secret in stdout.getvalue() or key.key_secret in stderr.getvalue())
        self.assertEqual(status, 0)
        new_key_id = next(row[1] for row in self.rows() if row[2] is None)
        root = store_layout.resolve_root(self.root)
        boot = store_layout.boot_path(root, read_fixture.PROJECT, issue_fixture.TARGET, new_key_id)
        new_secret = api_client.read_key_file(boot.with_suffix('.key')).key_secret
        self.assertFalse(new_secret in stdout.getvalue() or new_secret in stderr.getvalue(),
                         'replace leaked the new key secret')
        self.assertEqual(stderr.getvalue(), '')
        self.assertTrue(boot.is_file())
        self.assertEqual(stdout.getvalue(), f"{self.request['seat_address']} {boot}\n")

    def test_replaced_k_not_republished(self):
        self.set_up_issued_seat()
        first_request = self.new_request()
        first = self.success(self.replace_seat(first_request))
        self.success(self.replace_seat())
        self.refuse(self.replace_seat(first_request), 'E_API_CONFLICT', 'key_superseded')
        self.assertFalse(Path(first['key_path']).exists())
        self.assertFalse(Path(first['boot_path']).exists())

    def terminal_request(self):
        return {'seat_address': 'claim-team.planner@project',
                'key_id': submit.new_uuid7(next(self.clock))}

    def signed_replace_top(self, request):
        client = self.client()
        challenge = self.success(client.call('operator.terminal-challenge', {}))
        terminal = self.service.operation_ports['operator.terminal-act']
        with patch.object(terminal, '_verify', return_value=OperatorPrincipal('terminal')):
            return client.call('operator.terminal-act', arguments(
                challenge, raw=jcs.jcs_encode(request), purpose='seat_replace_top'))

    def start_with_claimed_top(self):
        self.start_claim()
        self.success(self.client().call('seat.claim', {
            'role': 'planner', 'project': 'project', 'team': 'claim-team',
            'key_id': submit.new_uuid7(next(self.clock)),
        }))

    def test_replace_top_actor_operator(self):
        self.start_with_claimed_top()
        request = self.terminal_request()
        response = self.success(self.signed_replace_top(request))
        answer = json.loads(base64.b64decode(response['result_base64']))
        root = store_layout.resolve_root(self.root)
        path = store_layout.key_path(root, read_fixture.PROJECT, claim_fixture.TOP, request['key_id'])
        self.assertEqual(answer, {'seat_address': request['seat_address'], 'key_path': str(path)})
        self.assertTrue(path.is_file())
        self.assertEqual(list(path.parent.glob('*.boot')), [])
        self.assertEqual(self.seat_events(claim_fixture.TOP),
                         [('seat_registered', 'occupant'), ('seat_replaced', 'operator')])

    def test_replace_top_refuses_non_top_seat(self):
        self.set_up_issued_seat()
        request = self.terminal_request() | {'seat_address': self.request['seat_address']}
        self.refuse(self.signed_replace_top(request), 'E_API_AUTH', 'not_top_seat')
        self.assertEqual(self.seat_events(), [('seat_registered', 'occupant')])
        self.assertTrue(self.key_path().is_file())

    def test_replace_top_refuses_closed_team_or_stood_down_seat(self):
        self.start_with_claimed_top()
        self.write(lambda conn: conn.execute(
            'UPDATE team_instances SET closed_at=2 WHERE id=?', (claim_fixture.TEAM,)).close())
        self.refuse(self.signed_replace_top(self.terminal_request()), 'E_API_AUTH', 'seat_stood_down')

        def stand_down(conn):
            conn.execute('UPDATE team_instances SET closed_at=NULL WHERE id=?', (claim_fixture.TEAM,)).close()
            conn.execute("UPDATE seats SET state='stood-down' WHERE id=?", (claim_fixture.TOP,)).close()
        self.write(stand_down)
        self.refuse(self.signed_replace_top(self.terminal_request()), 'E_API_AUTH', 'seat_stood_down')
        self.assertEqual(self.seat_events(claim_fixture.TOP), [('seat_registered', 'occupant')])

    def test_replace_top_service_requires_a_terminal_operator(self):
        self.setup_issue()
        service = self.service.operation_ports['seat.replace-top'].provisioning
        for principal in (self.planner_binding(), OperatorPrincipal('page'), OperatorPrincipal('frank_panel')):
            with self.subTest(principal=type(principal).__name__, surface=getattr(principal, 'surface', None)):
                with patch.object(service, '_provision', return_value={}) as provision:
                    self.assertEqual(service.replace_top(self.terminal_request(), principal),
                                     ComponentRefusal('E_API_AUTH', 'not_signed_in'))
                    provision.assert_not_called()

    def test_replace_top_principal_and_team_reach(self):
        self.setup_issue()
        self.refuse(self.planner.call('seat.replace-top', self.terminal_request()),
                    'E_API_AUTH', 'not_signed_in')
        foreign = self.new_request() | {'seat_address': 'elsewhere.implementer@project'}
        self.refuse(self.replace_seat(foreign), 'E_API_AUTH', 'not_top_seat')

    def test_replace_top_cli_uses_terminal_callback_once(self):
        self.start_claim()
        address = 'claim-team.planner@project'
        self.success(self.client().call('seat.claim', {
            'role': 'planner', 'project': 'project', 'team': 'claim-team',
            'key_id': submit.new_uuid7(next(self.clock)),
        }))
        argv = ['seat', 'replace-top', address, '--ready', self.ready.path]
        terminal = self.service.operation_ports['operator.terminal-act']
        launcher = str(Path(__file__).resolve().parents[2] / 'adt')
        proved = []

        def prove(message, line):
            proved.append((message, line))
            return b'stand-in'

        def with_signer(*, resolver=None, confirm=None):
            self.assertIsNotNone(confirm, 'adt did not pass its terminal confirmation callback')
            return seat_group(resolver=resolver, confirm=partial(confirm, prove=prove))

        with patch.object(terminal, '_verify', return_value=OperatorPrincipal('terminal')) as verify:
            stdout, stderr = StringIO(), StringIO()
            with redirect_stdout(stdout), redirect_stderr(stderr):
                self.assertEqual(adt_cli.main(argv, groups=(seat_group(),)), 1)
            self.assertEqual(stdout.getvalue(), '')
            self.assertIn('operator_check_unavailable', stderr.getvalue())
            verify.assert_not_called()
            self.assertEqual(self.seat_events(claim_fixture.TOP), [('seat_registered', 'occupant')])
            stdout, stderr = StringIO(), StringIO()
            with (patch.object(seat_cli, 'seat_group', with_signer),
                  patch.object(sys, 'argv', [launcher, *argv]),
                  redirect_stdout(stdout), redirect_stderr(stderr),
                  self.assertRaises(SystemExit) as exited):
                runpy.run_path(launcher, run_name='__main__')
            self.assertEqual(exited.exception.code, 0)
            verify.assert_called_once()
        self.assertEqual(len(proved), 1)
        line = stdout.getvalue()
        path = Path(line.removeprefix(address + ' ').rstrip('\n'))
        self.assertTrue(path.is_absolute())
        secret = api_client.read_key_file(path).key_secret
        self.assertFalse(secret in line or secret in stderr.getvalue(), 'replace-top leaked a key secret')
        self.assertEqual(line, f'{address} {path}\n')
        self.assertEqual(self.seat_events(claim_fixture.TOP),
                         [('seat_registered', 'occupant'), ('seat_replaced', 'operator')])

    def assert_replace_top_cli_refuses(self, reason, confirm):
        stdout, stderr = StringIO(), StringIO()
        args = ['claim-team.planner@project', '--ready', '/fixture/adt.ready']
        with (patch.object(api_client, 'read_ready_file', return_value=object()),
              patch.object(api_client.ApiClient, 'open', return_value=Mock()),
              redirect_stdout(stdout), redirect_stderr(stderr)):
            status = provisioning_cli.run_seat_replace_top(args, confirm=confirm)
        confirm.assert_called_once()
        self.assertEqual(status, 1)
        self.assertEqual(stdout.getvalue(), '')
        self.assertEqual(len(stderr.getvalue().splitlines()), 1)
        self.assertEqual(json.loads(stderr.getvalue()), {'local': reason})

    def test_replace_top_cli_refuses_malformed_answer(self):
        address = 'claim-team.planner@project'
        for reply in ({'seat_address': address}, {'seat_address': address, 'key_path': 42},
                      {'seat_address': address, 'key_path': '/key', 'boot_path': '/boot'}, None):
            with self.subTest(reply=reply):
                self.assert_replace_top_cli_refuses('operator_check_invalid_answer', Mock(return_value=reply))

    def test_replace_top_cli_refuses_if_signer_refuses(self):
        self.assert_replace_top_cli_refuses('operator_check_not_sent',
                                           Mock(side_effect=operator_terminal.ActNotSent('signer refused')))

    def test_replace_top_cli_refuses_if_answer_is_lost(self):
        self.assert_replace_top_cli_refuses('operator_check_answer_lost',
                                           Mock(side_effect=operator_terminal.ActAnswerLost('answer unavailable')))

    def test_terminal_registration_retained_on_lifecycle_replay(self):
        self.start()
        terminal = self.service.operation_ports['operator.terminal-act']
        self.assertIsNotNone(terminal._acts.handler('seat_replace_top'))
        if 'engine.stop' in self.service.registry.operations:
            for purpose in ('engine_stop', 'project_stop', 'project_start'):
                with self.subTest(purpose=purpose):
                    self.assertIsNotNone(terminal._acts.handler(purpose))
