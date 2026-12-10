"""Operator-only restore-hold release through the terminal service."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
import runpy
from types import SimpleNamespace
from unittest.mock import patch

from relay_engine import adt_cli, api_client, api_platform, api_terminal, api_writer, approvals, restore_cancel
from relay_engine.api_principals import OperatorPrincipal
from relay_engine.tests import records_seal, test_schema
PROJECT = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'


class EndHoldTests(test_schema.Store):
    def setUp(self):
        self.conn = self.connect()
        self.conn = records_seal.bind_real_seal(self, self.conn)
        self.now = 42
        self.writes = []
        self.confirmations = []
        self.build = api_platform.build_platform()

    def hold_release_file(self, project):
        from relay_engine.api_writer import WriterUnavailable

        self.assertEqual(project, PROJECT)
        if restore_cancel.held(self.conn, PROJECT) is None:
            raise WriterUnavailable('project_not_restore_held')
        return 'fixture-ledger'

    def submit_hold_release(self, project, job):
        self.assertEqual(project, PROJECT)
        self.assertEqual(job.files, frozenset({'fixture-ledger'}))
        self.assertFalse(self.conn.in_transaction)
        self.writes.append(project)
        self.conn.execute('BEGIN IMMEDIATE').close()
        try:
            result = job.run(self.conn)
            self.assertTrue(self.conn.in_transaction)
            if result.commit:
                approvals.commit(self.conn)
            else:
                self.conn.rollback()
            return result
        finally:
            if self.conn.in_transaction:
                self.conn.rollback()

    def context(self):
        return SimpleNamespace(port=self, clock=lambda: self.now)

    def read_catalogue(self, task):
        self.conn.execute('CREATE TEMP TABLE IF NOT EXISTS catalogue_identity(id, store_id)').close()
        self.conn.execute('DELETE FROM catalogue_identity').close()
        self.conn.execute("INSERT INTO catalogue_identity VALUES(1, 'fixture-store')").close()
        self.conn.commit()
        return task(self.conn)

    def snapshot(self):
        return self.conn.execute(
            'SELECT project_id, job_id, cut_handle, held_at, released_at, released_by FROM restore_cancels'
        ).fetchall()

    def invoke(self):
        from relay_engine.authority_cli import authority_group

        terminal = self.build.composition.port_factories['terminal'](self.context())
        authority = self.build.composition.port_factories['authority'](self.context())
        api_terminal.register_port_acts({'terminal': terminal, 'authority': authority})
        terminal._verify = lambda _message, _sig: OperatorPrincipal('terminal')
        launcher = runpy.run_path(str(Path(__file__).resolve().parents[2] / 'adt'))

        class Client:
            def call(self, op, args):
                result = {'operator.terminal-challenge': lambda: terminal.challenge(),
                          'operator.terminal-act': lambda: terminal.act(args)}[op]()
                if not isinstance(result, dict):
                    raise AssertionError(result)
                return result

            def close(self):
                pass

        def confirm(client, purpose, args, *, act_line):
            return launcher['confirm_with_service'](
                client, purpose, args, act_line=act_line, prove=lambda *_: b'fixture-signature',
                show=self.confirmations.append)

        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            status = adt_cli.main(['authority', 'end-hold', PROJECT],
                                  groups=(authority_group(confirm, open_client=Client),))
        self.assertEqual(self.confirmations, [f'End the restore hold on project {PROJECT}'])
        return status, out.getvalue(), err.getvalue()

    def test_end_hold_refuses_seat_before_any_write(self):
        restore_cancel.cancel_all(self.conn, PROJECT, 'restore', 11)
        before = self.snapshot()
        owner = self.build.composition.owners['authority.end-hold']
        self.assertEqual(owner, 'authority')
        port = self.build.composition.port_factories[owner](self.context())
        run = self.build.registry.handlers['authority.end-hold']
        for principal in (SimpleNamespace(seat_id='seat'), OperatorPrincipal('page')):
            with self.subTest(principal=principal):
                rejected = run({'project_id': PROJECT}, principal, port)
                self.assertEqual(rejected.cause_kind, 'not_operator')
                self.assertEqual(self.writes, [])
                self.assertEqual(self.snapshot(), before)

    def test_writer_release_reasons_do_not_escape_the_component(self):
        from relay_engine.api_writer import JobOutcome, WriterUnavailable

        restore_cancel.cancel_all(self.conn, PROJECT, 'restore', 11)
        before = self.snapshot()
        owner = self.build.composition.owners['authority.end-hold']
        port = self.build.composition.port_factories[owner](self.context())
        run = self.build.registry.handlers['authority.end-hold']
        with patch.object(self, 'submit_hold_release',
                          side_effect=WriterUnavailable('project_not_restore_held')):
            self.assertEqual(run({'project_id': PROJECT}, OperatorPrincipal('terminal'), port),
                             {'outcome': 'not-held'})
        with patch.object(self, 'submit_hold_release',
                          side_effect=WriterUnavailable('restore_hold_not_released')):
            refused = run({'project_id': PROJECT}, OperatorPrincipal('terminal'), port)
            self.assertEqual((refused.code, refused.cause_kind), ('E_API_INTERNAL', 'handler_fault'))
        with patch.object(self, 'submit_hold_release',
                          return_value=JobOutcome(False, None, True, 'hold_release_close_failed')):
            refused = run({'project_id': PROJECT}, OperatorPrincipal('terminal'), port)
            self.assertEqual((refused.code, refused.cause_kind), ('E_API_INTERNAL', 'handler_fault'))
        self.assertEqual(self.snapshot(), before)

    def test_end_hold_not_held(self):
        for released in (False, True):
            with self.subTest(released=released):
                if released:
                    restore_cancel.cancel_all(self.conn, PROJECT, 'restore', 11)
                    restore_cancel.release(self.conn, PROJECT, 'operator', 23, surface='terminal')
                    self.confirmations.clear()
                snapshot = self.snapshot()
                self.assertEqual(self.invoke(), (1, f'Project {PROJECT} is not held\n', ''))
                self.assertEqual(self.snapshot(), snapshot)

    def test_unresolved_reservation_has_typed_refusal_and_terminal_line(self):
        from relay_engine.authority_cli import authority_group

        restore_cancel.cancel_all(self.conn, PROJECT, 'restore', 11)
        before = self.snapshot()
        port = self.build.composition.port_factories['authority'](self.context())
        run = self.build.registry.handlers['authority.end-hold']
        with (patch.object(self, 'submit_hold_release',
                           side_effect=approvals.RecordsFault('authority.reservation-unresolved')),
              patch.object(api_writer, 'rolled_back', return_value=True, create=True)):
            refused = run({'project_id': PROJECT}, OperatorPrincipal('terminal'), port)
        self.assertEqual((refused.code, refused.cause_kind, refused.payload),
                         ('E_API_ADMISSION', 'command',
                          {'engine_code': 'E-AUTHORITY-RESERVATION-UNRESOLVED'}))
        answer = api_client.ApiErrorValue(refused.code, 'admission',
                                         {'kind': refused.cause_kind, **refused.payload},
                                         'change_request')
        out, err = StringIO(), StringIO()
        client = SimpleNamespace(close=lambda: None)
        with redirect_stdout(out), redirect_stderr(err):
            status = adt_cli.main(['authority', 'end-hold', PROJECT], groups=(
                authority_group(lambda *_args, **_kw: answer, open_client=lambda: client),))
        self.assertEqual((status, out.getvalue()), (1, ''))
        self.assertIn(PROJECT, err.getvalue())
        self.assertIn('unresolved approval records', err.getvalue())
        self.assertEqual(self.snapshot(), before)

    def test_end_hold_ends_hold(self):
        restore_cancel.cancel_all(self.conn, PROJECT, 'restore', 11)
        before, = self.snapshot()
        self.assertEqual(self.invoke(), (0, f'The hold on {PROJECT} is ended.\n'
            'Agents can get go-aheads again; every plan and design needs a fresh approval, '
            'except one you waived.\n', ''))
        self.assertEqual(self.snapshot(), [(*before[:4], self.now, 'operator')])
        self.assertEqual(self.writes, [PROJECT])
