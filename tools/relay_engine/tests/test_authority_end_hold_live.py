"""Held Store startup, terminal-confirmed release, and rejoin on real ledgers."""
from contextlib import closing, contextmanager, redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
import runpy
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from relay_engine import (adt_cli, api_authority, api_writer, approval_seal, approvals,
                          operator_terminal, restore_cancel, store_layout, submit)
from relay_engine.api_principals import OperatorPrincipal
from relay_engine.authority_cli import authority_group
from relay_engine.tests import records_seal, test_api_service


class LiveEndHoldTests(unittest.TestCase):
    def open_observer(self, root, project):
        # The held ledger has no persistent writer. Before and after the
        # worker's transient turn the ledger is closed and checkpointed.
        return store_layout._immutable_incumbent_read(store_layout.ledger_path(root, project))

    def held_service(self):
        project = test_api_service.P
        fixture = test_api_service.ApiServiceTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        with closing(store_layout.open_ledger(fixture.root, project)) as conn:
            records_seal.bind_existing_ledger(self, conn)
            restore_cancel.cancel_all(conn, project, submit.new_uuid7(1700000000000), 4)
            hold = restore_cancel.row_of(conn, project)
        approval_seal._installed().attach_renderer(Mock(spec_set=('committed', 'drain')))
        self.addCleanup(fixture.service.stop)
        writer, job = self.start_held(fixture, fixture.service)
        return fixture, writer, job, hold, approval_seal.current_chain(project)

    def start_held(self, fixture, service):
        project = test_api_service.P
        service.arm_foreground()
        fixture.start(service)
        writer = service.writer
        self.assertIsNotNone(writer._epoch)
        self.assertEqual(writer.join_project(project).wait(time.monotonic() + 2),
                         api_writer.JoinOutcome('held', 'other', 'restore_held'))
        job = api_authority._ReleaseJob(project, frozenset({writer.hold_release_file(project)}),
                                        lambda: 5)
        return writer, job

    @contextmanager
    def restarted_held(self, fixture):
        original = approval_seal._installed()
        new_seal = approval_seal.SealService(
            original.folder.root, runtime_instance_id=str(uuid4()),
            clock_ms=original.clock_ms, report=original.report)
        admission = getattr(fixture, '_end_hold_admission', fixture.service._retired_admission)
        service = fixture.m.ApiService(str(fixture.root), clock=lambda: next(fixture.tick),
                                       admission=admission)
        new_seal.attach_renderer(Mock(spec_set=('committed', 'drain')))
        with records_seal.using_seal(self, new_seal):
            try:
                yield self.start_held(fixture, service)
            finally:
                service.stop()
                fixture._end_hold_admission = service._retired_admission

    def assert_prompt_void(self, root, writer, project, hold, chain, numbers):
        self.assertEqual(len(numbers), 1)
        number, = numbers
        with closing(self.open_observer(root, project)) as conn:
            events = approvals.events_after(conn, project, chain, number - 1)
            self.assertEqual([(row.number, row.kind) for row in events], [(number, 'void')])
            self.assertEqual(restore_cancel.row_of(conn, project), hold)
        self.assertNotIn(project, writer.served_projects())
        self.assertEqual(writer.join_project(project).wait(time.monotonic() + 2),
                         api_writer.JoinOutcome('held', 'other', 'restore_held'))

    def test_hold_release_voids_failed_event_write(self):
        fixture, writer, job, hold, chain = self.held_service()
        numbers = []
        fault = RuntimeError('release event write failed after reservation')
        write_event = approvals._write_event

        def write(conn, project, chain_id, number, kind, canonical):
            if kind == 'restore-released' and not numbers:
                numbers.append(number)
                raise fault
            return write_event(conn, project, chain_id, number, kind, canonical)

        with patch.object(approvals, '_write_event', side_effect=write):
            with self.assertRaises(RuntimeError) as raised:
                writer.submit_hold_release(job.project_id, job)
        self.assertIs(raised.exception, fault)
        self.assert_prompt_void(fixture.root, writer, job.project_id, hold, chain, numbers)

    def test_hold_release_voids_refused_commit(self):
        fixture, writer, job, hold, chain = self.held_service()
        numbers = []
        fault = RuntimeError('release commit preflight refused')
        close_transaction = approvals.close_transaction

        def close(conn, **kwargs):
            if not numbers and approvals.reserved_attempt(conn) is not None:
                numbers.append(approval_seal.counter_head(job.project_id, chain))
                raise fault
            return close_transaction(conn, **kwargs)

        with patch.object(approvals, 'close_transaction', side_effect=close):
            with self.assertRaises(approvals.CommitRefused) as raised:
                writer.submit_hold_release(job.project_id, job)
        self.assertIs(raised.exception.__cause__, fault)
        self.assert_prompt_void(fixture.root, writer, job.project_id, hold, chain, numbers)

    def stop_release_after_reservation(self, root, writer, job, hold, chain,
                                       *, settled_on_this_turn=(), cutoff_kind='restore-released'):
        numbers = []
        replies = []
        write_event = approvals._write_event
        stop_attempt = writer._stop_attempt
        publish_stop_outcome = writer._publish_stop_outcome
        cutoff = SimpleNamespace(active=time.monotonic() - 1)
        with closing(self.open_observer(root, job.project_id)) as conn:
            before = approvals.events_after(conn, job.project_id, chain, 0)

        def write(conn, project, chain_id, number, kind, canonical):
            write_event(conn, project, chain_id, number, kind, canonical)
            if kind == cutoff_kind:
                numbers.append(number)

        def publish(request):
            if not request.done.is_set():
                replies.append(request.kind)
            publish_stop_outcome(request)

        with (patch.object(approvals, '_write_event', side_effect=write),
              patch.object(approvals, 'commit', wraps=approvals.commit) as commit,
              patch.object(writer, '_publish_stop_outcome', side_effect=publish),
              patch.object(writer, '_stop_attempt',
                           side_effect=lambda: cutoff if numbers else stop_attempt())):
            outcome = writer.submit_hold_release(job.project_id, job)
            # The cutoff can wake the caller before the worker rolls back.
            with writer._changed:
                self.assertTrue(writer._changed.wait_for(
                    lambda: writer._active_request is None, timeout=2))
            self.assertEqual(commit.call_count, int(bool(settled_on_this_turn)))
        self.assertEqual(outcome, api_writer.JobOutcome(False, None, False, 'stop_unwritten'))
        self.assertEqual(replies, ['hold_release'])
        self.assertEqual(len(numbers), 1)
        self.assertEqual(approval_seal.counter_head(job.project_id, chain), numbers[0])
        with closing(self.open_observer(root, job.project_id)) as conn:
            events = approvals.events_after(conn, job.project_id, chain, 0)
            self.assertEqual(events[:len(before)], before)
            self.assertEqual([(row.number, row.kind) for row in events[len(before):]],
                             [(number, 'void') for number in settled_on_this_turn])
            self.assertEqual(restore_cancel.row_of(conn, job.project_id), hold)
        self.assertNotIn(job.project_id, writer.served_projects())
        return numbers[0]

    def assert_ended(self, fixture, writer, job, chain, voids):
        project = job.project_id
        self.assertEqual(writer.join_project(project).wait(time.monotonic() + 2).state, 'served')
        with closing(store_layout.open_ledger_readonly(fixture.root, project)) as conn:
            events = approvals.events_after(conn, project, chain, voids[0] - 1)
            self.assertEqual([(row.number, row.kind) for row in events],
                             [(number, 'void') for number in voids]
                             + [(voids[-1] + 1, 'restore-released')])
            self.assertIsNone(restore_cancel.held(conn, project))

    def test_hold_release_stop_restart_retry(self):
        fixture, writer, job, hold, chain = self.held_service()
        number = self.stop_release_after_reservation(fixture.root, writer, job, hold, chain)
        old_entry, = approval_seal.reservations_above(job.project_id, chain, number - 1)
        self.assertEqual(fixture.service.stop(), 0)
        with self.restarted_held(fixture) as (writer, job):
            self.assertNotEqual(approval_seal.runtime_instance_id(), old_entry.runtime_instance_id)
            with patch.object(approvals, 'note_settlement', wraps=approvals.note_settlement) as note:
                self.assertTrue(writer.submit_hold_release(job.project_id, job).commit)
            note.assert_called_once()
            self.assert_ended(fixture, writer, job, chain, (number,))
            with closing(store_layout.open_ledger_readonly(fixture.root, job.project_id)) as conn:
                with closing(conn.execute(
                    'SELECT o.subkind, o.chain_id, o.runtime_instance_id, o.transaction_ordinal, '
                    'e.number, e.kind, e.subject FROM lifecycle_outbox AS o '
                    'JOIN lifecycle_outbox_events AS e USING (project_id, position) '
                    'WHERE o.project_id = ? AND e.number = ?', (job.project_id, number))) as rows:
                    self.assertEqual(rows.fetchall(), [
                        ('settlement_undone', chain, old_entry.runtime_instance_id,
                         old_entry.transaction, number, 'restore-released', old_entry.subject),
                    ])

    def test_hold_release_second_stop_on_retry(self):
        fixture, writer, job, hold, chain = self.held_service()
        first = self.stop_release_after_reservation(fixture.root, writer, job, hold, chain)
        self.assertEqual(fixture.service.stop(), 0)
        with self.restarted_held(fixture) as (writer, job):
            second = self.stop_release_after_reservation(
                fixture.root, writer, job, hold, chain, settled_on_this_turn=(first,))
            self.assertEqual(second, first + 1)
        with self.restarted_held(fixture) as (writer, job):
            self.assertTrue(writer.submit_hold_release(job.project_id, job).commit)
            self.assert_ended(fixture, writer, job, chain, (first, second))

    def test_hold_release_stop_refuses_settlement_commit(self):
        fixture, writer, job, hold, chain = self.held_service()
        number = self.stop_release_after_reservation(fixture.root, writer, job, hold, chain)
        self.assertEqual(fixture.service.stop(), 0)
        with self.restarted_held(fixture) as (writer, job):
            still_open = self.stop_release_after_reservation(
                fixture.root, writer, job, hold, chain, cutoff_kind='void')
            self.assertEqual(still_open, number)
        with self.restarted_held(fixture) as (writer, job):
            self.assertTrue(writer.submit_hold_release(job.project_id, job).commit)
            self.assert_ended(fixture, writer, job, chain, (number,))

    def test_hold_release_failed_retry_after_settlement(self):
        fixture, writer, job, hold, chain = self.held_service()
        number = self.stop_release_after_reservation(fixture.root, writer, job, hold, chain)
        self.assertEqual(fixture.service.stop(), 0)
        fault = RuntimeError('retry release failed after settlement')
        write_event = approvals._write_event

        def write(conn, project, chain_id, seq, kind, canonical):
            if kind == 'restore-released':
                self.assertEqual(seq, number + 1)
                raise fault
            return write_event(conn, project, chain_id, seq, kind, canonical)

        with self.restarted_held(fixture) as (writer, job):
            with patch.object(approvals, '_write_event', side_effect=write):
                with self.assertRaises(RuntimeError) as raised:
                    writer.submit_hold_release(job.project_id, job)
            self.assertIs(raised.exception, fault)
            self.assert_prompt_void(fixture.root, writer, job.project_id, hold, chain, (number + 1,))
            with closing(self.open_observer(fixture.root, job.project_id)) as conn:
                events = approvals.events_after(conn, job.project_id, chain, number - 1)
                self.assertEqual([(row.number, row.kind) for row in events],
                                 [(number, 'void'), (number + 1, 'void')])
            self.assertTrue(writer.submit_hold_release(job.project_id, job).commit)
            self.assert_ended(fixture, writer, job, chain, (number, number + 1))

    def end_hold_route(self, writer, project):
        port = api_authority._AuthorityPort(SimpleNamespace(port=writer, clock=lambda: 5))
        return port.end_hold(OperatorPrincipal('terminal'), {'project_id': project})

    def test_end_hold_store_reverted_refused(self):
        fixture, writer, job, hold, _ = self.held_service()
        fault = approvals.RecordsFault('authority.store-reverted')
        with patch.object(approvals, '_check_current', side_effect=fault):
            refused = self.end_hold_route(writer, job.project_id)
        self.assertEqual((refused.code, refused.cause_kind, refused.payload),
                         ('E_API_ADMISSION', 'command',
                          {'engine_code': 'E-AUTHORITY-STORE-REVERTED'}))
        with closing(self.open_observer(fixture.root, job.project_id)) as conn:
            self.assertEqual(restore_cancel.row_of(conn, job.project_id), hold)

    def test_end_hold_mapped_fault_after_reservation_keeps_prompt_void(self):
        fixture, writer, job, hold, chain = self.held_service()
        numbers = []
        fault = approvals.RecordsFault('authority.store-reverted')
        write_event = approvals._write_event

        def write(conn, project, chain_id, number, kind, canonical):
            if kind == 'restore-released':
                self.assertIsNotNone(approvals.reserved_attempt(conn))
                numbers.append(number)
                raise fault
            return write_event(conn, project, chain_id, number, kind, canonical)

        with patch.object(approvals, '_write_event', side_effect=write):
            with self.assertRaises(approvals.RecordsFault) as raised:
                self.end_hold_route(writer, job.project_id)
        self.assertIs(raised.exception, fault)
        self.assertFalse(api_writer.rolled_back(fault))
        self.assert_prompt_void(fixture.root, writer, job.project_id, hold, chain, numbers)

    def test_end_hold_mapped_release_fault_keeps_prior_settlement(self):
        fixture, writer, job, hold, chain = self.held_service()
        number = self.stop_release_after_reservation(fixture.root, writer, job, hold, chain)
        self.assertEqual(fixture.service.stop(), 0)
        with self.restarted_held(fixture) as (writer, job):
            with patch.object(restore_cancel, 'release_in_transaction',
                              side_effect=approvals.RecordsFault('authority.store-reverted')):
                refused = self.end_hold_route(writer, job.project_id)
            self.assertEqual((refused.code, refused.cause_kind, refused.payload),
                             ('E_API_ADMISSION', 'command',
                              {'engine_code': 'E-AUTHORITY-STORE-REVERTED'}))
            self.assert_prompt_void(fixture.root, writer, job.project_id, hold, chain, (number,))

    def test_end_hold_question_refuses_with_reservation_unresolved(self):
        fixture, _, job, hold, chain = self.held_service()
        self.assertEqual(fixture.service.stop(), 0)
        # A revoke of a nonexistent slip has no provable roll-forward effect.
        number = approval_seal.reserve(
            job.project_id, chain, kind='slip-revoked', subject='unknown-slip',
            payload=b'{"by_principal":"operator","reason":"fixture","slip_id":"unknown-slip"}',
            transaction=1, declared_kinds=('slip-revoked',))
        with self.restarted_held(fixture) as (writer, job):
            refused = self.end_hold_route(writer, job.project_id)
            self.assertEqual((refused.code, refused.cause_kind, refused.payload),
                             ('E_API_ADMISSION', 'command',
                              {'engine_code': 'E-AUTHORITY-RESERVATION-UNRESOLVED'}))
            self.assertEqual(approval_seal.counter_head(job.project_id, chain), number)
            with closing(self.open_observer(fixture.root, job.project_id)) as conn:
                self.assertEqual(approvals.events_after(conn, job.project_id, chain, number - 1), ())
                self.assertEqual(restore_cancel.row_of(conn, job.project_id), hold)
                with closing(conn.execute(
                    'SELECT 1 FROM lifecycle_outbox WHERE project_id=? AND chain_id=?',
                    (job.project_id, chain))) as rows:
                    self.assertEqual(rows.fetchall(), [])
            self.assertNotIn(job.project_id, writer.served_projects())

    def test_held_start_releases_only_through_confirmed_terminal_act(self):
        project = test_api_service.P
        fixture = test_api_service.ApiServiceTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        with closing(store_layout.open_ledger(fixture.root, project)) as conn:
            records_seal.bind_existing_ledger(self, conn)
            job_id = submit.new_uuid7(1700000000000)
            restore_cancel.cancel_all(conn, project, job_id, 4)
            cut = restore_cancel.cut_of(conn, project)
        fixture.start()
        writer = fixture.service.writer
        self.assertEqual(writer.join_project(project).wait(time.monotonic() + 2),
                         api_writer.JoinOutcome('held', 'other', 'restore_held'))
        self.assertNotIn(project, writer.served_projects())

        launcher = runpy.run_path(str(Path(__file__).resolve().parents[2] / 'adt'))
        shown, signed, verified = [], [], []

        def prove(message, _act):
            signed.append(message)
            return b'fixture-signature'

        def verify(message, signature, **_kwargs):
            verified.append(message)
            self.assertEqual(signature, b'fixture-signature')

        def confirm(client, purpose, args, *, act_line):
            return launcher['confirm_with_service'](
                client, purpose, args, act_line=act_line, prove=prove, show=shown.append)

        def invoke():
            out, err = StringIO(), StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                status = adt_cli.main(['authority', 'end-hold', project],
                                      groups=(authority_group(confirm),))
            return status, out.getvalue(), err.getvalue()

        with (patch.object(store_layout, 'production_root', return_value=fixture.root),
              patch.object(operator_terminal, '_verify_signature', side_effect=verify)):
            self.assertEqual(invoke(), (0, f'The hold on {project} is ended.\n'
                             'Agents can get go-aheads again; every plan and design needs a fresh approval, '
                             'except one you waived.\n', ''))
            self.assertEqual(writer.join_project(project).wait(time.monotonic() + 2).state, 'served')

            def restored_state(conn):
                chain = approval_seal.current_chain(project)
                releases = [row.payload for row in approvals.events_after(conn, project, chain, 0)
                            if row.kind == 'restore-released']
                return restore_cancel.held(conn, project), restore_cancel.cut_of(conn, project), releases

            self.assertEqual(writer.read(project, restored_state), (None, cut, [
                {'project_id': project, 'job_id': job_id, 'by_principal': 'operator', 'surface': 'terminal'},
            ]))
            self.assertEqual(invoke(), (1, f'Project {project} is not held\n', ''))
        self.assertEqual(shown, [f'End the restore hold on project {project}'] * 2)
        self.assertEqual(signed, verified)
        self.assertEqual(len(signed), 2)
