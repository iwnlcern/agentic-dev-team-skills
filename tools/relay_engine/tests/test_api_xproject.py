"""Cross-project sweep and projection over real Store writer turns."""
from contextlib import closing
import json
from pathlib import Path
from importlib import import_module
from importlib.util import find_spec
import sqlite3
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch

from relay_engine import api_writer, approvals, errors, held_relays, queries, restore_cancel, store_layout, strings, submit, xproject
from relay_engine.api_principals import OperatorPrincipal, ServicePrincipal
from relay_engine.operator_queue import component, kinds, records, saga
from relay_engine.tests import records_seal, test_api_writer, test_schema


P = test_api_writer.P
Q = test_api_writer.Q
R = 'cccccccc-cccc-4ccc-8ccc-cccccccccccc'
DIGEST = 'a' * 64


class SweepTests(test_api_writer.ProjectWriterFixture):
    def add_pending(self, writer, targets, *, sender=P, first=1):
        def seed(conn):
            for handle, target in enumerate(targets, start=first):
                relay = f'relay-{handle}'
                test_schema.Store.relay(self, conn, relay, handle, sender='operator',
                                        body_sha=DIGEST, project=sender)
                held_relays.admit(conn, relay, target, DIGEST, (
                    held_relays.Recipient('receiver-seat', 'team.implementer', 'to'),
                ), 'held',
                                  held_relays.ReceiverFacts('active', False, 'present'), 1)
            return api_writer.JobOutcome(True, None)

        self.assertEqual(writer.submit(sender, self.job(seed, sender)), api_writer.JobOutcome(True, None))

    def run_sweep(self, writer, scope=None, *, stop=None):
        module = 'relay_engine.api_xproject'
        self.assertIsNotNone(find_spec(module), 'Phase 1 sweep is not on the base')
        return import_module(module).xproject_sweep_pass(
            writer, scope, 2, principal=ServicePrincipal('xproject_transfer'),
            stop=Event() if stop is None else stop)

    def states(self, writer, sender=P):
        def read(conn):
            with closing(conn.execute(
                'SELECT receiver_project_id, state, reason FROM xproject_transfers ORDER BY admit_seq'
            )) as rows:
                return rows.fetchall()
        return writer.read(sender, read)

    def allow(self, writer, *receivers, sender=P):
        def seed(conn):
            conn.executemany(
                'INSERT INTO cross_project_allows (receiver_project_id,revision,granted_at,granted_by) '
                "VALUES (?,1,1,'operator')", [(receiver,) for receiver in (receivers or (Q,))],
            ).close()
            return api_writer.JobOutcome(True, None)
        self.assertTrue(writer.submit(sender, self.job(seed, sender)).commit)

    def seat(self, writer, project=Q):
        def seed(conn):
            conn.execute(
                'INSERT INTO team_instances (id,project_id,name,level,opened_at,opened_by) '
                "VALUES ('receiver-team',?,'receiver','pair',1,'operator')", (project,),
            ).close()
            conn.execute(
                'INSERT INTO seats (id,team_instance_id,role,state) '
                "VALUES ('receiver-seat','receiver-team','implementer','vacant')",
            ).close()
            return api_writer.JobOutcome(True, None)
        self.assertTrue(writer.submit(project, self.job(seed, project)).commit)

    @staticmethod
    def missing(index):
        return f'00000000-0000-4000-8000-{index:012d}'

    def test_allowed_row_writes_delivery_and_event_in_its_sender(self):
        writer = self.writer_pair()
        self.seat(writer)
        self.add_pending(writer, [Q])
        self.allow(writer)

        self.run_sweep(writer)
        self.run_sweep(writer)

        self.assertEqual(self.states(writer), [(Q, 'delivered', None)])
        self.assertEqual(writer.read(P, lambda conn: conn.execute(
            'SELECT relay_id, receiver_project_id, delivered_at FROM xproject_deliveries'
        ).fetchall()), [('relay-1', Q, 2)])
        self.assertEqual(writer.read(P, lambda conn: conn.execute(
            'SELECT from_state, to_state FROM xproject_events ORDER BY event_id'
        ).fetchall()), [(None, 'held'), ('held', 'delivered')])

    def test_scope_visits_selected_senders_and_receivers_once(self):
        writer = self.writer_pair()
        first, both, other = (self.missing(i) for i in range(3))
        self.add_pending(writer, [first, both])
        self.add_pending(writer, [both, other], sender=Q)
        report = self.run_sweep(writer, frozenset({P, both}))

        self.assertEqual(report.visited, [P, Q])
        self.assertEqual(self.states(writer), [
            (first, 'returned', 'destination_not_active'),
            (both, 'returned', 'destination_not_active'),
        ])
        self.assertEqual(self.states(writer, Q), [
            (both, 'returned', 'destination_not_active'), (other, 'held', None),
        ])

    def test_300_rows_use_two_ordered_nonoverlapping_pages(self):
        writer = self.writer_pair()
        self.add_pending(writer, [Q] * 300)
        self.allow(writer)
        self.seat(writer)
        pages = []
        submit = writer.submit_transfer

        def observe(job):
            outcome = submit(job)
            if outcome.commit:
                pages.append(sum(state == 'delivered' for _, state, _ in self.states(writer)))
            return outcome

        with patch.object(writer, 'submit_transfer', side_effect=observe) as turns:
            self.run_sweep(writer)
        self.assertEqual(turns.call_count, 2)
        self.assertEqual(pages, [256, 300])
        self.assertEqual(self.states(writer), [(Q, 'delivered', None)] * 300)

    def test_stop_between_pages_leaves_rest_for_next_pass(self):
        writer = self.writer_pair()
        self.add_pending(writer, [Q] * 300)
        self.allow(writer)
        self.seat(writer)
        stop = Event()
        submit = writer.submit_transfer

        def stop_after_first(job):
            outcome = submit(job)
            stop.set()
            return outcome

        with patch.object(writer, 'submit_transfer', side_effect=stop_after_first):
            self.assertTrue(self.run_sweep(writer, stop=stop).stopped)
        self.assertEqual(self.states(writer), [(Q, 'delivered', None)] * 256 +
                         [(Q, 'held', None)] * 44)
        self.run_sweep(writer)
        self.assertEqual(self.states(writer), [(Q, 'delivered', None)] * 300)

    def sweep_worker(self, writer):
        module = import_module('relay_engine.api_xproject')
        constructor = getattr(module, 'XprojectSweepWorker', None)
        self.assertIsNotNone(constructor, 'the sweep worker is not wired on the base')
        return constructor(writer)

    def test_worker_coalesces_wakes_and_tick_absorbs_scope(self):
        worker = self.sweep_worker(object())
        seen = []

        def sweep(_writer, scope, _now, **_kwargs):
            seen.append(scope)
            if len(seen) == 1:
                worker.wake(frozenset({R}))

        worker.wake(frozenset({P}))
        worker.wake(frozenset({Q}))
        with patch('relay_engine.api_xproject.xproject_sweep_pass', side_effect=sweep):
            worker.run_pass(2, stop=Event(), cause='wake')
            self.assertEqual(seen, [frozenset({P, Q}), frozenset({R})])
            worker.wake(frozenset({P}))
            worker.run_pass(3, stop=Event(), cause='tick')
            self.assertEqual(seen, [frozenset({P, Q}), frozenset({R}), None])
            worker.run_pass(4, stop=Event(), cause='wake')
            self.assertEqual(seen, [frozenset({P, Q}), frozenset({R}), None])

    def test_worker_retry_without_pending_wake_runs_global_pass(self):
        writer = object()
        worker = self.sweep_worker(writer)
        stop = Event()
        with patch('relay_engine.api_xproject.xproject_sweep_pass') as sweep:
            worker.run_pass(2, stop=stop, cause='retry')
        sweep.assert_called_once_with(writer, None, 2,
                                      principal=ServicePrincipal('xproject_transfer'), stop=stop)

    def test_worker_stop_between_turns_resumes_on_next_pass(self):
        writer = self.writer_pair()
        self.add_pending(writer, [Q] * 300)
        self.allow(writer)
        self.seat(writer)
        worker = self.sweep_worker(writer)
        stop = Event()
        submit = writer.submit_transfer

        def stop_after_first(job):
            outcome = submit(job)
            stop.set()
            return outcome

        with patch.object(writer, 'submit_transfer', side_effect=stop_after_first) as turns:
            worker.run_pass(2, stop=stop, cause='start')
            self.assertEqual(turns.call_count, 1)
        self.assertEqual(self.states(writer), [(Q, 'delivered', None)] * 256 +
                         [(Q, 'held', None)] * 44)
        worker.run_pass(3, stop=Event(), cause='tick')
        self.assertEqual(self.states(writer), [(Q, 'delivered', None)] * 300)

    def test_held_is_unchanged_after_repeated_passes(self):
        writer = self.writer_pair()
        self.add_pending(writer, [Q])
        for _ in range(3):
            self.run_sweep(writer)
        self.assertEqual(self.states(writer), [(Q, 'held', None)])

    def test_discovery_advances_past_32_groups_even_with_a_missing_route(self):
        writer = self.writer()
        missing = self.missing(0)
        receivers = [self.missing(i) for i in range(1, 41)]

        def activate_routes(conns):
            conns['catalogue'].executemany(
                'INSERT INTO project_routes (project_id,name,state,created_at) '
                "VALUES (?,?,'active',1)", [(target, target) for target in receivers],
            ).close()
            return api_writer.JobOutcome(True, None)

        self.assertTrue(writer.submit_declared(self.declared(activate_routes)).commit)
        self.add_pending(writer, [missing, *receivers])
        self.allow(writer, missing, *receivers)
        self.run_sweep(writer)
        self.assertEqual(self.states(writer), [(missing, 'returned', 'destination_not_active')] +
                         [(receiver, 'allowed', 'receiver_unavailable') for receiver in receivers])

    def test_creating_receiver_is_treated_as_absent(self):
        writer = self.writer()
        creating, absent = self.missing(0), self.missing(1)

        def seed_route(conns):
            conns['catalogue'].execute(
                'INSERT INTO project_routes (project_id,name,state,created_at) '
                "VALUES (?,?,'creating',1)", (creating, creating),
            ).close()
            return api_writer.JobOutcome(True, None)

        self.assertTrue(writer.submit_declared(self.declared(seed_route)).commit)
        self.add_pending(writer, [creating, absent])
        self.allow(writer, creating, absent)

        self.run_sweep(writer)

        self.assertEqual(self.states(writer), [
            (creating, 'returned', 'destination_not_active'),
            (absent, 'returned', 'destination_not_active'),
        ])

    def test_noncanonical_receiver_value_error_propagates(self):
        writer = self.writer_pair()
        receiver = Q.upper()
        self.add_pending(writer, [receiver])

        with self.assertRaisesRegex(ValueError, 'id must be canonical lowercase UUID text'):
            self.run_sweep(writer)

        self.assertEqual(self.states(writer), [(receiver, 'held', None)])

    def test_page_abort_advances_but_before_page_failure_leaves_receiver(self):
        writer = self.writer()
        first, second, third = (self.missing(i) for i in range(3))
        self.add_pending(writer, [first] * 257 + [second, third])
        step = held_relays.step
        select = held_relays.non_terminal_page

        def interrupted_step(conn, relay, receiver, *args):
            if relay == 'relay-2':
                raise sqlite3.OperationalError('fixture abort after first sender write')
            return step(conn, relay, receiver, *args)

        def interrupted_select(conn, receiver, *args, **kwargs):
            if receiver == second:
                raise sqlite3.OperationalError('fixture abort before selecting page')
            return select(conn, receiver, *args, **kwargs)

        with patch.object(held_relays, 'step', side_effect=interrupted_step), patch.object(
                held_relays, 'non_terminal_page', side_effect=interrupted_select):
            report = self.run_sweep(writer)
        self.assertEqual(report.aborted_pages, [(P, first, 256)])
        self.assertEqual(report.failed_receivers, [(P, second)])
        self.assertEqual(self.states(writer), [(first, 'held', None)] * 256 + [
            (first, 'returned', 'destination_not_active'),
            (second, 'held', None),
            (third, 'returned', 'destination_not_active'),
        ])
        self.run_sweep(writer)
        self.assertEqual([state for _, state, _ in self.states(writer)], ['returned'] * 259)

    def test_live_growth_does_not_extend_fence_and_next_pass_refreshes_it(self):
        writer = self.writer_pair()
        old, new, later = (self.missing(i) for i in range(3))
        self.add_pending(writer, [old])
        self.add_pending(writer, [later], sender=Q)
        submit = writer.submit_transfer
        next_handle = 2

        def grow(job):
            nonlocal next_handle
            if job.sender == P:
                self.assertLess(next_handle, 130, 'post-fence growth must not cause unlimited turns')
                self.add_pending(writer, [old, new] * 32, first=next_handle)
                next_handle += 64
            return submit(job)

        with patch.object(writer, 'submit_transfer', side_effect=grow):
            report = self.run_sweep(writer)
        self.assertEqual(report.visited, [P, Q])
        self.assertEqual(self.states(writer)[0], (old, 'returned', 'destination_not_active'))
        self.assertTrue(all(state == 'held' for _, state, _ in self.states(writer)[1:]))
        self.assertEqual(self.states(writer, Q), [(later, 'returned', 'destination_not_active')])

        self.run_sweep(writer)
        self.assertTrue(all(state == 'returned' for _, state, _ in self.states(writer)))

    def test_next_pass_retries_earlier_nonterminal_row(self):
        writer = self.writer_pair()
        self.add_pending(writer, [Q])
        self.run_sweep(writer)
        self.assertEqual(self.states(writer), [(Q, 'held', None)])

        self.seat(writer)
        self.allow(writer)
        self.add_pending(writer, [Q], first=2)
        self.run_sweep(writer)
        self.assertEqual(self.states(writer), [(Q, 'delivered', None)] * 2)

    def test_completed_seat_read_can_return_a_row_but_unavailable_cannot(self):
        writer = self.writer()
        self.make_ledger(Q)
        self.add_pending(writer, [Q])
        self.allow(writer)
        self.run_sweep(writer)
        self.assertEqual(self.states(writer), [(Q, 'allowed', 'receiver_unavailable')])

        test_api_writer.serve_for_test(writer, Q)
        self.run_sweep(writer)
        self.assertEqual(self.states(writer), [(Q, 'returned', 'recipient_not_found')])

    def test_indeterminate_commit_is_reported_and_not_replayed_within_pass(self):
        writer = self.writer()
        self.add_pending(writer, [self.missing(0)])
        commit = api_writer._commit_sender

        def loses_reply(conn):
            commit(conn)
            raise sqlite3.OperationalError('fixture loses commit reply')

        with patch.object(api_writer, '_commit_sender', side_effect=loses_reply) as commits:
            report = self.run_sweep(writer)
        self.assertEqual(commits.call_count, 1)
        self.assertEqual(report.indeterminate_pages, [(P, self.missing(0), 1)])
        self.assertFalse(report.aborted_pages)
        self.assertEqual(self.states(writer), [(self.missing(0), 'returned', 'destination_not_active')])

    def test_sender_read_fault_does_not_starve_later_sender(self):
        for reader in ('horizon', 'pending_receivers'):
            with self.subTest(reader=reader):
                if reader == 'pending_receivers':
                    self.setUp()
                writer = self.writer_pair()
                self.seat(writer, project=P)
                self.add_pending(writer, [self.missing(0)])
                self.add_pending(writer, [P], sender=Q)
                self.allow(writer, P, sender=Q)
                first_reads = 0
                read = writer.read

                def fail_first_sender(sender, fn):
                    nonlocal first_reads
                    if sender == P:
                        first_reads += 1
                        if first_reads == (1 if reader == 'horizon' else 2):
                            raise sqlite3.OperationalError('fixture sender read failed')
                    return read(sender, fn)

                with patch.object(writer, 'read', side_effect=fail_first_sender):
                    report = self.run_sweep(writer)
                self.assertEqual(report.failed_senders, [P])
                self.assertFalse(report.stopped)
                self.assertEqual(self.states(writer), [(self.missing(0), 'held', None)])
                self.assertEqual(self.states(writer, Q), [(P, 'delivered', None)])
                writer.close()


class CurrentAllowsTests(test_api_writer.ProjectWriterFixture):
    def pair_with_allows(self):
        from relay_engine import approval_seal, seal_renderer

        self.make_ledger(Q)
        for project in (P, Q):
            with closing(store_layout.open_ledger(self.root, project)) as conn:
                records_seal.bind_existing_ledger(self, conn)
        writer = self.writer()
        test_api_writer.serve_for_test(writer, Q)
        service = approval_seal._installed()
        renderer = seal_renderer.SealRenderer(
            service, store_root=self.root,
            open_reader=lambda root, project: sqlite3.connect(
                store_layout.ledger_path(root, project), isolation_level=None),
            events_after=approvals.events_after, clock_ms=approvals._at_ms,
            tick=lambda _seconds: False, wait=lambda event, seconds: event.wait(seconds), bound_s=5,
        )
        service.attach_renderer(renderer)
        self.addCleanup(renderer.stop)
        for sender, receiver, handle in ((P, Q, 1), (Q, P, 2)):
            renderer.ledger_opened(sender)
            self.addCleanup(renderer.ledger_closing, sender)
            def seed(conn, project=sender):
                conn.execute(
                    'INSERT INTO team_instances (id,project_id,name,level,opened_at,opened_by) '
                    "VALUES ('receiver-team',?,'receiver','pair',1,'operator')", (project,),
                ).close()
                conn.execute(
                    'INSERT INTO seats (id,team_instance_id,role,state) '
                    "VALUES ('receiver-seat','receiver-team','implementer','vacant')",
                ).close()
                return api_writer.JobOutcome(True, None)
            self.assertTrue(writer.submit(sender, self.job(seed, sender)).commit)
            SweepTests.add_pending(self, writer, [receiver], sender=sender, first=handle)
        for sender, receiver, handle in ((P, Q, 1), (Q, P, 2)):
            result = self.entry().xproject_answer(
                writer, sender, f'relay-{handle}', receiver, 'always', 'operator', 10 + handle,
                surface='page', apply_key=f'allow-{handle}', expected_body_sha256=DIGEST,
                expected_allow_revision=0, expected_restore_job='',
            )
            self.assertEqual(result.status, 'applied')
        return writer

    @staticmethod
    def entry():
        return import_module('relay_engine.api_xproject')

    def current_allows(self, writer):
        entry = self.entry()
        self.assertTrue(hasattr(entry, 'current_allows'), 'current_allows is not on the base')
        return entry.current_allows(writer)

    def revoke_row(self, writer, row):
        result = self.entry().xproject_revoke(
            writer, row.sender_project_id, row.receiver_project_id, 'operator', 20,
            surface='terminal', apply_key='revoke-listed', expected_allow_revision=row.revision,
            expected_restore_job=row.restore_job,
        )
        self.assertEqual(result.status, 'applied')
        self.assertIsNone(result.stale_pin)

    @staticmethod
    def select(conn, sql):
        with closing(conn.execute(sql)) as cursor:
            return cursor.fetchall()

    def test_current_allows_rows(self):
        writer = self.pair_with_allows()
        def restored(conn):
            conn.execute(
                'INSERT INTO restore_cancels VALUES (?, ?, 0, 2, 3, ?)',
                (P, 'restore-job-p', 'operator'),
            ).close()
            return api_writer.JobOutcome(True, None)
        self.assertTrue(writer.submit(P, self.job(restored, P)).commit)
        expected = [
            (sender, receiver, granted_at, revision, job)
            for sender in (P, Q)
            for receiver, granted_at, revision, job in writer.read(
                sender, lambda conn: self.select(conn,
                    'SELECT a.receiver_project_id, a.granted_at, a.revision, '
                    "COALESCE(r.job_id, '') FROM cross_project_allows a "
                    'LEFT JOIN restore_cancels r ON 1=1 WHERE a.revoked_at IS NULL ORDER BY a.receiver_project_id'),
            )
        ]
        self.assertEqual(expected, [(P, Q, 11, 1, 'restore-job-p'), (Q, P, 12, 1, '')])
        with patch.object(xproject, 'restore_generation', wraps=xproject.restore_generation) as generation:
            listed = self.current_allows(writer)
        self.assertEqual([call.args[1] for call in generation.call_args_list], [P, Q])
        self.assertEqual(listed.unreadable, ())
        self.assertEqual(listed.rows, tuple(self.entry().AllowRow(*row) for row in expected))
        self.revoke_row(writer, listed.rows[0])
        self.assertEqual(self.current_allows(writer).rows, listed.rows[1:])

    def test_listed_row_revokes_without_stale_pin(self):
        writer = self.pair_with_allows()
        row = next(row for row in self.current_allows(writer).rows if row.sender_project_id == P)
        self.revoke_row(writer, row)
        self.assertNotIn(row, self.current_allows(writer).rows)

    def test_project_not_served_is_named(self):
        writer = self.pair_with_allows()
        underlying = writer.read

        def read(project, fn):
            if project == P:
                with writer._lock:
                    writer._served.remove(P)
            return underlying(project, fn)

        with patch.object(writer, 'read', side_effect=read) as calls:
            listed = self.current_allows(writer)
        self.assertEqual([call.args[0] for call in calls.call_args_list], [P, Q])
        self.assertEqual(listed.unreadable, (P,))
        self.assertEqual(listed.rows, (self.entry().AllowRow(Q, P, 12, 1, ''),))

    def assert_read_fault(self, writer, fault):
        with (patch.object(writer, 'read', side_effect=fault) as read,
              self.assertRaises(type(fault)) as raised):
            self.current_allows(writer)
        self.assertIs(raised.exception, fault)
        read.assert_called_once()
        self.assertEqual(read.call_args.args[0], P)

    def assert_guard_fault(self, writer, cause, fault_type=store_layout.LayoutFault):
        underlying, seen = writer.read, []

        def read(project, fn):
            try:
                return underlying(project, fn)
            except fault_type as fault:
                seen.append((project, fault))
                raise

        with (patch.object(writer, 'read', side_effect=read) as calls,
              self.assertRaises(fault_type) as caught):
            self.current_allows(writer)
        self.assertEqual(seen, [(P, caught.exception)])
        self.assertIs(seen[0][1], caught.exception)
        if cause is not None:
            self.assertEqual(caught.exception.cause, cause)
        calls.assert_called_once()

    def test_layout_faults_propagate(self):
        import os

        from relay_engine.tests.test_store_layout import TestRuntimeAdmission

        fixture = TestRuntimeAdmission()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        writer = api_writer.StoreWriter(fixture.root, runtime_instance_id='current-allows-guard')
        writer.start()
        self.addCleanup(writer.close)
        for project in (P, Q):
            test_api_writer.serve_for_test(writer, project)
            writer._project_members[project] = fixture.guard.runtime_members(
                fixture.armed, project, phase='connected',
            )
        writer.bind_store_arm(fixture.guard, fixture.armed, lambda: False, ())
        self.addCleanup(setattr, writer, '_store_guard', None)

        def blocked_ledger(root, project):
            self.assertEqual((root, project), (fixture.root, P))
            raise store_layout.LayoutFault('missing')

        with (self.subTest(fault='ledger unreadable'),
              patch.object(store_layout, 'open_ledger_readonly', side_effect=blocked_ledger)):
            self.assert_guard_fault(writer, 'missing')

        with (self.subTest(fault='undeclared file'),
              patch.object(writer, '_check_binding', side_effect=api_writer.UndeclaredFile())):
            self.assert_guard_fault(writer, None, api_writer.UndeclaredFile)

        open_ = os.open

        def blocked_projects(path, flags, *args, **kwargs):
            if path == 'projects' and kwargs.get('dir_fd') == fixture.guard._root_fd:
                raise PermissionError('test projects directory unavailable')
            return open_(path, flags, *args, **kwargs)

        with (self.subTest(fault='shared projects folder'),
              patch.object(store_layout.os, 'open', side_effect=blocked_projects)):
            self.assertEqual(writer.read_catalogue(
                lambda conn: self.select(conn, 'SELECT 1')), [(1,)])
            self.assert_guard_fault(writer, 'member-unproved')

        with self.subTest(fault='shared incumbent record'):
            fixture._replace_arm()
            self.assert_guard_fault(writer, 'incumbent-changed')

    def test_store_wide_fault_propagates(self):
        writer = self.writer_pair()
        for reason in ('stopped', 'closed', 'store_held'):
            with self.subTest(reason=reason):
                self.assert_read_fault(writer, api_writer.WriterUnavailable(reason))

    def test_current_allows_writes_nothing(self):
        writer = self.pair_with_allows()
        approvals_rows = lambda conn: self.select(conn, 'SELECT * FROM approvals ORDER BY id')
        before = writer.read(P, approvals_rows)
        underlying = writer.read
        changes = []

        def read(project, fn):
            def checked(conn):
                before_changes = conn.total_changes
                result = fn(conn)
                changes.append((project, before_changes, conn.total_changes))
                return result
            return underlying(project, checked)

        with patch.object(writer, 'read', side_effect=read):
            self.current_allows(writer)
        self.assertEqual([project for project, _, _ in changes], [P, Q])
        self.assertTrue(all(before == after for _, before, after in changes))
        self.assertEqual(writer.read(P, approvals_rows), before)


class ProjectionTests(test_api_writer.ProjectWriterFixture):
    principal = ServicePrincipal('xproject_transfer')
    add_pending = SweepTests.add_pending
    states = SweepTests.states
    allow = SweepTests.allow

    def queue(self, port):
        tag, = (row.enabled_in for row in kinds.RAISER_MATRIX
                if row.kind == 'cross_project_permission' and row.principal == self.principal.service)
        runtime = saga.QueueRuntime()
        runtime.ready = True
        return component.QueueService(port, runtime, lambda: 100, kinds.ENABLED_TAGS | {tag})

    def project(self, writer, *, make_queue=None, principal=None):
        run = import_module('relay_engine.api_xproject').xproject_project_pass
        return run(writer, P, self.principal if principal is None else principal,
                   make_queue=self.queue if make_queue is None else make_queue)

    @staticmethod
    def select(conn, sql, args=()):
        with closing(conn.execute(sql, args)) as cursor:
            return cursor.fetchall()

    def catalogue(self, writer, sql, args=()):
        return writer.read_catalogue(lambda conn: self.select(conn, sql, args))

    def write_ledger(self, writer, fn):
        def write(conn):
            fn(conn)
            return api_writer.JobOutcome(True, None)
        self.assertTrue(writer.submit(P, self.job(write)).commit)

    def step(self, writer, relay, decision, now=3, *, stopped=False):
        facts = held_relays.ReceiverFacts('active', stopped, 'not_read' if stopped else 'present')
        self.write_ledger(writer, lambda conn: held_relays.step(conn, relay, Q, decision, facts, now))

    def open_items(self, writer):
        port = component.PlatformJobPort.over_port(writer)
        return self.queue(port).open_condition_items(self.principal, P)

    def ask_rows(self, writer):
        return self.catalogue(writer, 'SELECT relay_id,incarnation,last_item_id FROM xproject_asks '
                                      'WHERE source_project_id=? ORDER BY relay_id', (P,))

    def inbox(self, writer):
        return self.catalogue(writer, 'SELECT relay_id,delivered_at,inbox_seq FROM xproject_inbox '
                                      'WHERE source_project_id=? ORDER BY relay_id', (P,))

    def replay_keys(self, writer):
        return self.catalogue(writer, "SELECT operation_key FROM queue_receipts "
                                      "WHERE operation='queue.raise' ORDER BY operation_key")

    def backup_to(self, writer, path):
        def save(conn):
            with closing(sqlite3.connect(path)) as backup:
                conn.backup(backup)
        writer.read(P, save)

    def restore_p(self, writer, backup):
        writer.close()
        with closing(sqlite3.connect(backup)) as source:
            with closing(sqlite3.connect(store_layout.ledger_path(self.root, P))) as target:
                source.backup(target)
        writer = self.writer()
        test_api_writer.serve_for_test(writer, Q)
        return writer

    def sealed_pair(self):
        with closing(store_layout.open_ledger(self.root, P)) as conn:
            records_seal.bind_existing_ledger(self, conn)
        return self.writer_pair()

    def call_ledger(self, writer, fn):
        def call(conn):
            conn.execute('BEGIN IMMEDIATE').close()
            outcome = fn(conn)
            approvals.commit(conn)
            return api_writer.JobOutcome(True, outcome)

        result = writer.submit_callee(P, self.job(call, P))
        self.assertTrue(result.commit)
        return result.value

    @staticmethod
    def facts(stopped=False):
        return held_relays.ReceiverFacts('active', stopped, 'not_read' if stopped else 'present')

    def authority_answer(self, writer, relay, choice, *, stopped=False, revision=0,
                         restore_job='', apply_key=None):
        return self.call_ledger(writer, lambda conn: xproject.answer(
            conn, relay, Q, choice, 'operator', 5, surface='page',
            apply_key=apply_key or 'answer-' + relay, expected_body_sha256=DIGEST,
            expected_allow_revision=revision, expected_restore_job=restore_job,
            facts=self.facts(stopped),
        ))

    def record_answer(self, writer, item):
        port = component.PlatformJobPort.over_port(writer)
        answer = self.queue(port).run('queue.answer', dict(
            item_id=item.item_id, expected_revision=1,
            answer={'choice': 'allow_once'}, operation_key='answer-' + item.item_id,
        ), OperatorPrincipal('page'))
        self.assertEqual(answer['state'], 'applying')
        return writer.read_catalogue(lambda conn: saga.load_apply_job(conn, item.item_id)).apply_key

    def settle_answer(self, writer, item, apply_key, *, stopped=False):
        outcome = self.authority_answer(
            writer, item.pins['relay_id'], 'once', stopped=stopped, apply_key=apply_key,
            revision=item.pins['expected_allow_revision'],
            restore_job=item.pins['expected_restore_job'],
        )
        result = saga.ApplyResult(outcome.status, outcome.receipt_id, outcome.stale_pin, None, None)
        port = component.PlatformJobPort.over_port(writer)
        port.catalogue(lambda catalogue: saga.confirm(catalogue, item.item_id, result, 101))
        return outcome.status

    def restore_released_p(self, writer, backup):
        writer.close()
        with closing(sqlite3.connect(backup)) as source:
            restored = records_seal.adopt_copy(self, source, P, 'restore-p', 110)
        with closing(restored):
            restore_cancel.release(restored, P, 'operator', 111, surface='page')
            with closing(restored.execute('PRAGMA database_list')) as cursor:
                stage = Path(cursor.fetchone()[2])
        stage.replace(store_layout.ledger_path(self.root, P))
        writer = self.writer()
        test_api_writer.serve_for_test(writer, Q)
        return writer

    def sweep(self, writer, *, make_queue=None):
        module = import_module('relay_engine.api_xproject')
        return module.xproject_sweep_pass(writer, None, 50, principal=self.principal,
                                          stop=Event(), make_queue=make_queue)

    def test_initial_raise_and_keep_use_one_declared_turn_and_leave_p_read_only(self):
        writer = self.writer_pair()
        self.add_pending(writer, [Q])
        self.add_pending(writer, [P], sender=Q)
        submit = writer.submit_declared
        shapes = []

        def observe(job):
            shapes.append(job.declared)
            return submit(job)

        with patch.object(writer, 'submit_declared', side_effect=observe):
            self.assertTrue(self.project(writer).committed)
            self.assertTrue(self.project(writer).committed)
        self.assertEqual(shapes, [self.declared(None, P).declared] * 2)
        (item,) = self.open_items(writer)
        self.assertEqual(item.state, 'pending')
        self.assertEqual(item.pins, dict(relay_id='relay-1', expected_body_sha256=DIGEST,
                                        expected_allow_revision=0, expected_restore_job=''))
        self.assertEqual(self.ask_rows(writer), [('relay-1', 0, item.item_id)])
        self.assertEqual(self.replay_keys(writer), [
            (held_relays.ask_operation_key(P, 'relay-1', Q, DIGEST, 0, 0),),
        ])
        self.assertEqual(self.states(writer), [(Q, 'held', None)])
        self.assertEqual(self.states(writer, Q), [(P, 'held', None)])
        self.assertEqual(self.inbox(writer), [])

    def test_revoke_projects_current_revision_and_keeps_once_and_delivered(self):
        writer = self.sealed_pair()
        self.add_pending(writer, [Q, Q, Q])
        self.assertEqual(self.authority_answer(writer, 'relay-1', 'once', stopped=True).status, 'applied')
        self.assertEqual(self.authority_answer(writer, 'relay-2', 'always', stopped=True).status, 'applied')
        self.step(writer, 'relay-3', 'allowed')
        self.assertTrue(self.project(writer).committed)
        self.assertEqual(self.open_items(writer), [])
        before = writer.read(P, lambda conn: self.select(conn,
            "SELECT * FROM xproject_events WHERE relay_id='relay-1'"))
        delivered = self.inbox(writer)

        revoke = self.call_ledger(writer, lambda conn: xproject.revoke_always(
            conn, Q, 'operator', 8, surface='terminal', apply_key='revoke-q',
            expected_allow_revision=1, expected_restore_job='', facts=self.facts(True),
        ))
        self.assertEqual(revoke.status, 'applied')
        self.assertTrue(self.project(writer).committed)
        (item,) = self.open_items(writer)
        self.assertEqual((item.pins['relay_id'], item.pins['expected_allow_revision']), ('relay-2', 2))
        self.assertEqual(self.states(writer), [
            (Q, 'allowed', 'receiver_stopped'), (Q, 'held', None), (Q, 'delivered', None),
        ])
        self.assertEqual(writer.read(P, lambda conn: self.select(conn,
            "SELECT * FROM xproject_events WHERE relay_id='relay-1'")), before)
        self.assertEqual(self.inbox(writer), delivered)

    def test_platform_9_and_10_project_terminal_row_after_interruption_and_keep_inbox(self):
        writer = self.writer_pair()
        self.add_pending(writer, [Q])
        self.assertTrue(self.project(writer).committed)
        (before,) = self.open_items(writer)

        self.step(writer, 'relay-1', 'allowed')
        self.assertEqual(self.open_items(writer), [before])
        self.assertEqual(self.inbox(writer), [])

        self.assertTrue(self.project(writer).committed)
        self.assertEqual(self.open_items(writer), [])
        self.assertEqual(self.catalogue(writer, 'SELECT state FROM queue_items'), [('cleared',)])
        projected = self.inbox(writer)
        self.assertEqual([(relay, at) for relay, at, _ in projected], [('relay-1', 3)])
        self.assertTrue(self.project(writer).committed)
        self.assertEqual(self.inbox(writer), projected)

    def test_old_pins_defer_real_answer_then_raise_and_replay_new_receipt(self):
        writer = self.sealed_pair()
        self.add_pending(writer, [Q])
        self.assertTrue(self.project(writer).committed)
        (original,) = self.open_items(writer)
        key = self.record_answer(writer, original)
        self.allow(writer)
        self.assertTrue(self.project(writer).committed)
        self.assertEqual(self.ask_rows(writer), [('relay-1', 0, original.item_id)])
        self.assertEqual(self.catalogue(writer, 'SELECT clear_requested FROM queue_conditions'), [(1,)])
        self.assertEqual(self.settle_answer(writer, original, key), 'stale')

        raised = []
        self.assertTrue(self.project(writer, make_queue=lambda port: self.capture(port, raised)).committed)
        (fresh,) = self.open_items(writer)
        self.assertEqual(fresh.pins['expected_allow_revision'], 1)
        self.assertNotEqual(fresh.item_id, original.item_id)
        self.assertEqual(self.ask_rows(writer), [('relay-1', 1, fresh.item_id)])
        self.assertEqual(self.replay_keys(writer), sorted([
            (held_relays.ask_operation_key(P, 'relay-1', Q, DIGEST, 0, 0),),
            (held_relays.ask_operation_key(P, 'relay-1', Q, DIGEST, 1, 1),),
        ]))
        self.assert_replays(writer, raised, fresh)

    def capture(self, port, captured):
        queue = self.queue(port)
        real_run = queue.run

        def run(operation, args, principal):
            captured.append((operation, args, principal))
            return real_run(operation, args, principal)
        queue.run = run
        return queue

    def assert_replays(self, writer, raised, item):
        (request,) = raised
        queue = self.queue(component.PlatformJobPort.over_port(writer))
        result = queue.run(*request)
        self.assertTrue(result['replayed'])
        self.assertEqual(result['item_id'], item.item_id)

    def test_restore_reasks_after_real_allow_once_and_replays_only_new_receipt(self):
        writer = self.sealed_pair()
        self.add_pending(writer, [Q])
        backup = self.root.parent / 'p-backup.sqlite'
        self.backup_to(writer, backup)
        self.assertTrue(self.project(writer).committed)
        (original,) = self.open_items(writer)
        key = self.record_answer(writer, original)
        self.assertEqual(self.settle_answer(writer, original, key), 'applied')
        self.assertTrue(self.project(writer).committed)
        self.assertEqual(self.open_items(writer), [])
        self.assertEqual(self.catalogue(writer, 'SELECT state FROM queue_items'), [('resolved',)])

        writer = self.restore_released_p(writer, backup)
        raised = []
        self.assertTrue(self.project(writer, make_queue=lambda port: self.capture(port, raised)).committed)
        (fresh,) = self.open_items(writer)
        self.assertEqual(fresh.pins, original.pins | {'expected_restore_job': 'restore-p'})
        self.assertNotEqual(fresh.item_id, original.item_id)
        self.assertEqual(self.ask_rows(writer), [('relay-1', 1, fresh.item_id)])
        self.assertEqual(self.inbox(writer), [])
        self.assert_replays(writer, raised, fresh)
        self.assertEqual(self.settle_answer(writer, fresh, self.record_answer(writer, fresh)), 'applied')

    def test_redelivery_replaces_only_changed_inbox_entry(self):
        writer = self.writer_pair()
        self.add_pending(writer, [Q, Q])
        self.step(writer, 'relay-1', 'allowed')
        backup = self.root.parent / 'p-backup.sqlite'
        self.backup_to(writer, backup)
        self.step(writer, 'relay-2', 'allowed', now=4)
        self.assertTrue(self.project(writer).committed)
        first, second = self.inbox(writer)

        writer = self.restore_p(writer, backup)
        self.step(writer, 'relay-2', 'allowed', now=5)
        self.assertTrue(self.project(writer).committed)
        kept, changed = self.inbox(writer)
        self.assertEqual(kept, first)
        self.assertEqual(changed[:2], ('relay-2', 5))
        self.assertGreater(changed[2], second[2])

    def test_platform_13_projection_failure_rolls_back_receipt_and_retries_same_identity(self):
        writer = self.writer_pair()
        self.add_pending(writer, [Q])
        self.assertTrue(self.project(writer).committed)
        (stale,) = self.open_items(writer)
        self.allow(writer)
        before = self.ask_rows(writer), self.replay_keys(writer)
        raised = []

        def capture(port):
            queue = self.queue(port)
            real_run = queue.run

            def run(operation, args, principal):
                raised.append(args['operation_key'])
                return real_run(operation, args, principal)

            queue.run = run
            return queue

        with patch.object(held_relays, 'apply_ask_rows',
                          side_effect=sqlite3.OperationalError('fixture projection failure')):
            report = self.project(writer, make_queue=capture)
        self.assertFalse(report.committed)
        self.assertFalse(report.indeterminate)
        self.assertEqual(self.open_items(writer), [stale])
        self.assertEqual((self.ask_rows(writer), self.replay_keys(writer)), before)

        self.assertTrue(self.project(writer, make_queue=capture).committed)
        (fresh,) = self.open_items(writer)
        self.assertNotEqual(fresh.item_id, stale.item_id)
        self.assertEqual(raised, [held_relays.ask_operation_key(P, 'relay-1', Q, DIGEST, 1, 1)] * 2)

    def test_tag_off_commits_clears_and_inbox_without_moving_markers(self):
        writer = self.writer_pair()
        self.add_pending(writer, [Q, Q])
        self.assertTrue(self.project(writer).committed)
        original = self.ask_rows(writer), self.replay_keys(writer)
        self.step(writer, 'relay-1', 'allowed')
        self.allow(writer)
        self.add_pending(writer, [Q], first=3)

        run = import_module('relay_engine.api_xproject').xproject_project_pass
        tag, = (row.enabled_in for row in kinds.RAISER_MATRIX
                if row.kind == 'cross_project_permission'
                and row.principal == self.principal.service)
        self.assertIn(tag, kinds.ENABLED_TAGS)
        with patch.object(kinds, 'ENABLED_TAGS', kinds.ENABLED_TAGS - {tag}):
            report = run(writer, P, self.principal)
        self.assertTrue(report.committed)
        self.assertEqual(report.cleared, 2)
        self.assertEqual(report.inbox_inserted, 1)
        self.assertEqual(report.skipped, (
            (('relay-2', Q), 'E_QUEUE_INVALID', 'kind_not_raisable'),
            (('relay-3', Q), 'E_QUEUE_INVALID', 'kind_not_raisable'),
        ))
        self.assertEqual((self.ask_rows(writer), self.replay_keys(writer)), original)
        self.assertEqual(self.open_items(writer), [])
        self.assertEqual([(relay, at) for relay, at, _ in self.inbox(writer)], [('relay-1', 3)])

    def test_wrong_principal_cannot_write(self):
        writer = self.writer_pair()
        self.add_pending(writer, [Q])
        report = self.project(writer, principal=ServicePrincipal('authority_service'))
        self.assertFalse(report.committed)
        self.assertEqual(report.fault, 'invalid_principal')
        self.assertEqual(self.ask_rows(writer), [])
        self.assertEqual(self.replay_keys(writer), [])

    def test_sweep_rejects_wrong_principal_before_reading_served_senders(self):
        writer = self.writer_pair()
        run = import_module('relay_engine.api_xproject').xproject_sweep_pass
        with patch.object(writer, 'served_projects', wraps=writer.served_projects) as served:
            with self.assertRaises(ValueError):
                run(writer, None, 50, principal=ServicePrincipal('authority_service'), stop=Event())
        served.assert_not_called()

    def test_one_refused_raise_does_not_block_other_key_or_inbox(self):
        writer = self.writer_pair()
        self.add_pending(writer, [Q, Q, R])
        self.step(writer, 'relay-1', 'allowed')

        report = self.project(writer)
        self.assertTrue(report.committed)
        self.assertEqual(report.skipped, ((('relay-3', R), 'E_QUEUE_STATE', 'project_not_active'),))
        (item,) = self.open_items(writer)
        self.assertEqual(self.ask_rows(writer), [('relay-2', 0, item.item_id)])
        self.assertEqual(self.replay_keys(writer), [
            (held_relays.ask_operation_key(P, 'relay-2', Q, DIGEST, 0, 0),),
        ])
        self.assertEqual(len(self.inbox(writer)), 1)

    def test_two_receivers_have_independent_asks_for_one_relay(self):
        writer = self.writer_pair()
        self.make_ledger(R)
        test_api_writer.serve_for_test(writer, R)
        self.add_pending(writer, [Q])
        self.write_ledger(writer, lambda conn: held_relays.admit(
            conn, 'relay-1', R, DIGEST,
            (held_relays.Recipient('r-seat', 'team.implementer', 'cc'),),
            'held', self.facts(), 1,
        ))
        self.assertTrue(self.project(writer).committed)
        items = {item.condition_key['receiver_project_id']: item for item in self.open_items(writer)}
        self.assertEqual(set(items), {Q, R})
        self.assertNotEqual(items[Q].item_id, items[R].item_id)
        self.assertEqual(len(self.replay_keys(writer)), 2)

    def test_stopped_receiver_sentence_uses_receiver_scope(self):
        writer = self.writer_pair()
        self.add_pending(writer, [Q])
        with closing(store_layout.open_catalogue(self.root)) as conn:
            store_layout.record_stop(conn, 'project', Q, by='operator')
            conn.commit()
        self.assertTrue(self.project(writer).committed)
        (item,) = self.open_items(writer)
        texts = self.catalogue(writer, 'SELECT texts FROM queue_items WHERE item_id=?', (item.item_id,))
        self.assertIn('held: the receiving project is stopped', json.loads(texts[0][0])['sentence'])

    def test_stop_on_other_project_does_not_change_receiver_sentence(self):
        writer = self.writer_pair()
        self.make_ledger(R)
        self.add_pending(writer, [Q])
        with closing(store_layout.open_catalogue(self.root)) as conn:
            store_layout.record_stop(conn, 'project', R, by='operator')
            conn.commit()
        self.assertTrue(self.project(writer).committed)
        (item,) = self.open_items(writer)
        texts = self.catalogue(writer, 'SELECT texts FROM queue_items WHERE item_id=?', (item.item_id,))
        self.assertEqual(json.loads(texts[0][0])['sentence'], 'Allow this cross-project relay?')

    def test_store_stop_sentence_uses_store_scope_on_projection_snapshot(self):
        writer = self.writer_pair()
        self.add_pending(writer, [Q])
        submit = writer.submit_declared

        def with_stop(job):
            def run(conns):
                store_layout.record_stop(conns['catalogue'], 'store', None, by='operator')
                return job.run(conns)
            return submit(api_writer.DeclaredJob(job.declared, run))

        with patch.object(writer, 'submit_declared', side_effect=with_stop):
            self.assertTrue(self.project(writer).committed)
        with closing(store_layout.open_catalogue(self.root)) as conn:
            texts = self.select(conn, 'SELECT texts FROM queue_items')
        self.assertIn('held: the receiving project is stopped', json.loads(texts[0][0])['sentence'])

    def test_unexpected_failure_reports_diagnostic_and_rolls_back(self):
        writer = self.writer_pair()
        self.add_pending(writer, [Q])
        self.assertTrue(self.project(writer).committed)
        before = self.open_items(writer), self.ask_rows(writer), self.replay_keys(writer)
        self.allow(writer)
        error = ValueError('fixture projection plan failure')
        with (patch.object(held_relays, 'plan_raises', side_effect=error),
              patch.object(strings, 'report_diagnostic') as diagnostic):
            report = self.project(writer)
        diagnostic.assert_called_once_with(error)
        self.assertEqual(report.fault, 'unexpected')
        self.assertFalse(report.committed)
        self.assertEqual((self.open_items(writer), self.ask_rows(writer), self.replay_keys(writer)), before)
        self.assertTrue(self.project(writer).committed)

    def test_diagnostic_sink_failure_does_not_escape_projection(self):
        writer = self.writer_pair()
        self.add_pending(writer, [Q])
        with (patch.object(held_relays, 'plan_raises', side_effect=ValueError('fixture plan failure')),
              patch.object(strings, 'report_diagnostic', side_effect=RuntimeError('fixture sink failure'))):
            report = self.project(writer)
        self.assertFalse(report.committed)
        self.assertEqual(report.fault, 'unexpected')
        self.assertEqual(self.ask_rows(writer), [])

    def test_refused_clear_rolls_back_other_clears_and_inbox(self):
        writer = self.writer_pair()
        self.add_pending(writer, [Q, Q])
        self.assertTrue(self.project(writer).committed)
        before = self.open_items(writer)
        self.step(writer, 'relay-1', 'allowed')
        self.step(writer, 'relay-2', 'allowed')
        refusal = records.QueueRefusal('E_QUEUE_INVALID', 'subject_unresolved')
        calls = []

        def refuse_second(port):
            queue = self.queue(port)
            clear = queue.clear_condition

            def run(*args):
                calls.append(args[1])
                return refusal if len(calls) == 2 else clear(*args)

            queue.clear_condition = run
            return queue

        report = self.project(writer, make_queue=refuse_second)
        self.assertEqual(len(calls), 2)
        self.assertFalse(report.committed)
        self.assertEqual(report.refusal, refusal)
        self.assertEqual(self.open_items(writer), before)
        self.assertEqual(self.inbox(writer), [])
        control = self.project(writer)
        self.assertEqual((control.cleared, control.inbox_inserted), (2, 2))

    def test_sweep_projects_after_terminal_delivery_even_when_phase_one_is_empty(self):
        writer = self.writer_pair()
        self.add_pending(writer, [Q])
        self.assertTrue(self.project(writer).committed)
        self.step(writer, 'relay-1', 'allowed')
        self.assertEqual(self.inbox(writer), [])
        self.assertEqual(len(self.open_items(writer)), 1)

        report = self.sweep(writer)
        self.assertEqual(list(report.projections), [P, Q])
        self.assertEqual(report.projections[P].cleared, 1)
        self.assertEqual(report.projections[P].inbox_inserted, 1)
        self.assertEqual(report.projections[Q].inbox_inserted, 0)
        self.assertEqual(len(self.inbox(writer)), 1)
        self.assertEqual(self.open_items(writer), [])
        control = self.sweep(writer)
        self.assertEqual(control.projections[P].inbox_inserted, 0)

    def test_sweep_continues_projection_for_later_sender_after_catalogue_job_fault(self):
        writer = self.writer_pair()
        self.add_pending(writer, [Q])
        self.add_pending(writer, [P], sender=Q)
        self.step(writer, 'relay-1', 'allowed')

        def deliver_q(conn):
            held_relays.step(conn, 'relay-1', P, 'allowed', self.facts(), 4)
            return api_writer.JobOutcome(True, None)
        self.assertTrue(writer.submit(Q, self.job(deliver_q, Q)).commit)

        write = held_relays.apply_inbox

        def fail_p(conn, sender, plan):
            if sender == P:
                raise sqlite3.OperationalError('fixture sender projection failure')
            write(conn, sender, plan)
        with patch.object(held_relays, 'apply_inbox', side_effect=fail_p):
            report = self.sweep(writer)
        self.assertEqual(list(report.projections), [P, Q])
        self.assertFalse(report.projections[P].committed)
        self.assertTrue(report.projections[Q].committed)
        self.assertEqual(self.inbox(writer), [])
        self.assertEqual(self.catalogue(writer, 'SELECT source_project_id FROM xproject_inbox'), [(Q,)])
        self.assertTrue(self.sweep(writer).projections[P].committed)

    def test_sweep_uses_same_stop_faults_in_transfer_and_projection(self):
        writer = self.writer_pair()
        self.add_pending(writer, [Q])
        for fault in ('stopped', 'closed', 'store_held', 'catalogue_unopenable',
                      'stop_unwritten', 'stop_commit_unknown'):
            for phase, method in (('transfer', 'submit_transfer'), ('projection', 'submit_declared')):
                with self.subTest(fault=fault, phase=phase):
                    if fault.startswith('stop_'):
                        result = api_writer.JobOutcome(False, None, fault=fault)
                        mocked = patch.object(writer, method, return_value=result)
                    else:
                        mocked = patch.object(writer, method, side_effect=api_writer.WriterUnavailable(fault))
                    with mocked:
                        report = self.sweep(writer)
                    self.assertTrue(report.stopped)
                    self.assertEqual(report.visited, [P])
                    if phase == 'projection':
                        self.assertEqual(list(report.projections), [P])
                        self.assertEqual(report.projections[P].fault, fault)
                    else:
                        self.assertEqual(report.projections, {})

    def test_restore_while_pending_clears_and_raises_at_incarnation_two(self):
        writer = self.sealed_pair()
        self.add_pending(writer, [Q])
        self.assertTrue(self.project(writer).committed)
        (original,) = self.open_items(writer)
        queue = self.queue(component.PlatformJobPort.over_port(writer))
        self.assertEqual(queue.clear_condition(self.principal, original.item_id, original.kind,
                                               original.subkind, P, original.condition_key).outcome, 'cleared')
        self.assertTrue(self.project(writer).committed)
        (pending,) = self.open_items(writer)
        self.assertEqual(pending.state, 'pending')
        self.assertEqual(self.ask_rows(writer), [('relay-1', 1, pending.item_id)])

        backup = self.root.parent / 'p-backup.sqlite'
        self.backup_to(writer, backup)
        writer = self.restore_released_p(writer, backup)
        raised = []
        report = self.project(writer, make_queue=lambda port: self.capture(port, raised))
        self.assertTrue(report.committed)
        self.assertEqual((report.cleared, report.raised), (1, 1))
        self.assertEqual(self.catalogue(writer, 'SELECT state FROM queue_items WHERE item_id=?',
                                         (pending.item_id,)), [('cleared',)])
        (fresh,) = self.open_items(writer)
        self.assertEqual(fresh.state, 'pending')
        self.assertEqual(fresh.pins, pending.pins | {'expected_restore_job': 'restore-p'})
        self.assertNotEqual(fresh.item_id, pending.item_id)
        self.assertEqual(self.ask_rows(writer), [('relay-1', 2, fresh.item_id)])
        self.assert_replays(writer, raised, fresh)

    def test_sweep_after_restore_reasks_for_always_and_keeps_delivery_readable(self):
        writer = self.sealed_pair()
        self.add_pending(writer, [Q, Q])
        self.assertEqual(self.authority_answer(writer, 'relay-1', 'always', stopped=True).status, 'applied')
        self.step(writer, 'relay-2', 'allowed')
        self.assertTrue(self.project(writer).committed)
        delivered = self.inbox(writer)
        backup = self.root.parent / 'p-backup.sqlite'
        self.backup_to(writer, backup)
        writer = self.restore_released_p(writer, backup)

        report = self.sweep(writer, make_queue=self.queue)
        self.assertTrue(report.projections[P].committed)
        self.assertEqual(self.states(writer), [(Q, 'held', None), (Q, 'delivered', None)])
        (item,) = self.open_items(writer)
        self.assertEqual((item.pins['relay_id'], item.pins['expected_allow_revision']), ('relay-1', 2))
        self.assertEqual(self.inbox(writer), delivered)
        target = queries.ForeignReadTarget('relay-2', DIGEST, P, Q, 'receiver-seat', 'to')
        self.assertTrue(writer.read(P, lambda conn: xproject.release(conn, target)))


class NoticeTests(test_api_writer.ProjectWriterFixture):
    principal = ProjectionTests.principal
    select = staticmethod(ProjectionTests.select)
    write_ledger = ProjectionTests.write_ledger
    inbox = ProjectionTests.inbox
    catalogue = ProjectionTests.catalogue
    backup_to = ProjectionTests.backup_to
    sealed_pair = ProjectionTests.sealed_pair
    restore_released_p = ProjectionTests.restore_released_p
    queue = ProjectionTests.queue
    seat = SweepTests.seat
    allow = SweepTests.allow

    @staticmethod
    def relay_id(handle):
        return f'00000000-0000-7000-8000-{handle:012x}'

    def seed(self, writer, count=1, *, decision='held', first=None, receiver=Q, name='receiver',
             missing_recipient=None):
        def insert(conn):
            conn.execute(
                "INSERT OR IGNORE INTO team_instances (id,project_id,name,level,opened_at,opened_by)"
                " VALUES ('sender-team',?,'sender','pair',1,'operator')", (P,),
            ).close()
            conn.execute(
                "INSERT OR IGNORE INTO seats (id,team_instance_id,role,state)"
                " VALUES ('sender-seat','sender-team','planner','vacant')"
            ).close()
            rows = self.select(conn, 'SELECT coalesce(max(handle),0)+1 FROM relays')
            start = rows[0][0] if first is None else first
            for handle in range(start, start + count):
                relay = self.relay_id(handle)
                test_schema.Store.relay(self, conn, relay, handle, sender='sender-seat',
                                        body_sha=DIGEST, project=P)
                recipients = () if handle == missing_recipient else (
                    held_relays.Recipient('receiver-seat', f'receiver.implementer@{name}', 'to'),
                )
                held_relays.admit(conn, relay, receiver, DIGEST, recipients, decision,
                                  held_relays.ReceiverFacts('active', False, 'present'), 1)
        self.write_ledger(writer, insert)

    @property
    def module(self):
        return import_module('relay_engine.api_xproject')

    def notices(self, writer):
        return writer.read(P, lambda conn: self.select(conn,
            'SELECT n.event_id,r.kind,r.sender_special,r.parent_id,a.seat_id,a.role,r.subject,b.body '
            'FROM xproject_notices n JOIN relays r ON r.id=n.notice_relay_id '
            'JOIN recipients a ON a.relay_id=r.id JOIN bodies b ON b.relay_id=r.id ORDER BY n.event_id'))

    def ids(self, writer):
        return [row[0] for row in self.notices(writer)]

    def phase(self, writer, cursor=0, *, stop=None):
        run = getattr(self.module, 'xproject_notice_phase', None)
        self.assertIsNotNone(run, 'The sender notice phase is absent')
        return run(writer, P, cursor, stop=Event() if stop is None else stop)

    def sweep(self, writer, *, stop=None):
        return self.module.xproject_sweep_pass(writer, None, 50, principal=self.principal,
                                              stop=Event() if stop is None else stop,
                                              make_queue=self.queue)

    def test_notice_row_1_delivered_and_projected_once(self):
        writer = self.writer_pair()
        self.seed(writer, decision='allowed')
        relay = self.relay_id(1)
        self.assertEqual(self.inbox(writer), [])
        self.assertEqual(self.sweep(writer).projections[P].inbox_inserted, 1)
        self.assertEqual([r[0] for r in self.inbox(writer)], [relay])
        self.assertEqual(self.notices(writer), [
            (1, 'SITREP', 'system', relay, 'sender-seat', 'to',
             f'Cross-project relay {relay} to receiver: delivered',
             f'Your relay {relay} was delivered to receiver.\n'.encode()),
        ])
        self.sweep(writer)
        self.assertEqual(self.ids(writer), [1])

    def test_notice_row_10_stop_after_projection(self):
        writer = self.writer_pair()
        self.seed(writer, decision='allowed')
        stop = Event()
        project = self.module.xproject_project_pass

        def cut(*args, **kwargs):
            result = project(*args, **kwargs)
            stop.set()
            return result

        phase = getattr(self.module, 'xproject_notice_phase', None)
        with patch.object(self.module, 'xproject_project_pass', side_effect=cut), \
                patch.object(self.module, 'xproject_notice_phase', wraps=phase, create=True) as notice:
            report = self.sweep(writer, stop=stop)
        notice.assert_not_called()
        self.assertTrue(report.stopped)
        self.assertEqual(report.projections[P].inbox_inserted, 1)
        self.assertEqual(self.ids(writer), [])
        self.sweep(writer)
        self.assertEqual(self.ids(writer), [1])
        self.sweep(writer)
        self.assertEqual(self.ids(writer), [1])

    def test_notice_row_11_restore_reuses_event_id(self):
        writer = self.sealed_pair()
        self.seat(writer)
        self.allow(writer)
        self.seed(writer, first=1)
        self.assertEqual(self.phase(writer).filed, 1)
        path = self.root.parent / 'notice-pre-delivery.sqlite'
        self.backup_to(writer, path)
        self.sweep(writer)
        self.assertEqual(self.ids(writer), [1, 2])
        live_delivery = self.notices(writer)[-1]
        self.assertIn(b'was delivered', live_delivery[-1])
        writer = self.restore_released_p(writer, path)
        self.assertEqual(self.ids(writer), [1])
        # A restored ledger may fence prior allows. Use the same Store
        # transition that the transfer turn applies once the allow is proved.
        self.write_ledger(writer, lambda conn: held_relays.step(
            conn, self.relay_id(1), Q, 'allowed',
            held_relays.ReceiverFacts('active', False, 'present'), 120))
        self.sweep(writer)
        self.assertEqual(self.notices(writer)[-1], live_delivery)
        self.assertEqual(self.ids(writer), [1, 2])
        self.sweep(writer)
        self.assertEqual(self.ids(writer), [1, 2])

    def test_notice_row_12_per_event_rollback_and_pages(self):
        writer = self.writer()
        self.seed(writer, 130)
        file_notice, write = submit.file_xproject_notice, writer.submit
        pages = []
        refused = 1

        def page(project, job):
            pages.append([])
            return write(project, job)

        def fail_after_write(conn, project, event_id, *args, **kwargs):
            pages[-1].append(event_id)
            result = file_notice(conn, project, event_id, *args, **kwargs)
            if event_id == refused:
                raise ValueError('fixture refusal after a write')
            return result

        with patch.object(writer, 'submit', side_effect=page), \
                patch.object(submit, 'file_xproject_notice', side_effect=fail_after_write):
            report = self.phase(writer)
        self.assertEqual(pages, [list(range(1, 65)), list(range(65, 129)), [129, 130]])
        self.assertEqual((report.filed, report.cursor, report.failures), (129, 130, ()))
        self.assertEqual([(r.event_id, r.kind) for r in report.per_event], [(1, 'per_event')])
        self.assertEqual(self.ids(writer), list(range(2, 131)))
        refused = None
        pages.clear()
        with patch.object(writer, 'submit', side_effect=page), \
                patch.object(submit, 'file_xproject_notice', side_effect=fail_after_write):
            retry = self.phase(writer)
        self.assertEqual(retry.filed, 1)
        self.assertEqual(pages, [[1]])
        self.assertEqual(self.ids(writer), list(range(1, 131)))

        # A refusal in mid-page must not discard a successful earlier event.
        refused = 132
        self.seed(writer, 3)
        with patch.object(writer, 'submit', side_effect=page), \
                patch.object(submit, 'file_xproject_notice', side_effect=fail_after_write):
            middle = self.phase(writer)
        self.assertEqual(middle.filed, 2)
        self.assertEqual([(r.event_id, r.kind) for r in middle.per_event], [(132, 'per_event')])
        self.assertEqual(self.ids(writer), list(range(1, 132)) + [133])

    def test_notice_preparation_faults_refuse_only_the_event(self):
        writer = self.writer()
        self.seed(writer, 3, missing_recipient=2)
        report = self.phase(writer)
        self.assertEqual(self.ids(writer), [1, 3])
        self.assertEqual([(r.event_id, r.kind) for r in report.per_event], [(2, 'per_event')])
        self.assertEqual((report.filed, report.failures), (2, ()))

        self.seed(writer, 2, first=6)
        render = strings.render

        def refuse(key, **fields):
            if key == 'xproject-notice-subject' and fields.get('relay') == self.relay_id(6):
                raise ValueError('fixture invalid notice field')
            return render(key, **fields)

        with patch.object(strings, 'render', side_effect=refuse):
            report = self.phase(writer, cursor=3)
        self.assertEqual(self.ids(writer), [1, 3, 5])
        self.assertEqual([(r.event_id, r.kind) for r in report.per_event], [(4, 'per_event')])
        self.assertEqual((report.filed, report.failures), (1, ()))

        with self.subTest(fault='sqlite3.Error during destination lookup'):
            self.seed(writer, 3, first=128)
            destination = self.module._notice_destination

            def fail(conn, relay_id, receiver):
                if relay_id == self.relay_id(129):
                    raise sqlite3.OperationalError('fixture notice destination read failure')
                return destination(conn, relay_id, receiver)

            with patch.object(self.module, '_notice_destination', side_effect=fail):
                report = self.phase(writer, cursor=5)
            self.assertEqual([(f.event_range, f.kind) for f in report.failures],
                             [((6, 8), 'after_select')])
            self.assertEqual((report.filed, report.per_event), (0, ()))
            self.assertEqual(self.ids(writer), [1, 3, 5])

    def test_sweep_reports_notice_refusals_and_failed_pages(self):
        writer = self.writer_pair()
        self.seed(writer, 3)
        file_notice = submit.file_xproject_notice

        def refuse(conn, project, event_id, *args, **kwargs):
            if event_id == 1:
                raise ValueError('fixture refusal')
            if event_id == 2:
                raise RuntimeError('fixture page failure')
            return file_notice(conn, project, event_id, *args, **kwargs)

        with patch.object(submit, 'file_xproject_notice', side_effect=refuse):
            report = self.sweep(writer)
        self.assertEqual([(sender, r.event_id, r.kind) for sender, r in report.notice_refusals],
                         [(P, 1, 'per_event')])
        self.assertEqual([(sender, f.event_range, f.kind) for sender, f in report.notice_failures],
                         [(P, (1, 3), 'after_select')])
        self.assertEqual(self.ids(writer), [])

    def test_notice_stop_during_first_job_prevents_more_pages(self):
        writer = self.writer()
        self.seed(writer, 130)
        stop = Event()
        file_notice = submit.file_xproject_notice

        def cut(conn, project, event_id, *args, **kwargs):
            if event_id == 1:
                stop.set()
            return file_notice(conn, project, event_id, *args, **kwargs)

        with patch.object(writer, 'submit', wraps=writer.submit) as write, \
                patch.object(submit, 'file_xproject_notice', side_effect=cut):
            report = self.phase(writer, stop=stop)
        self.assertEqual(write.call_count, 1)
        self.assertEqual((report.filed, report.cursor, report.stopped), (64, 64, True))
        self.assertEqual(self.ids(writer), list(range(1, 65)))

    def test_notice_horizon_begins_in_first_write_and_does_not_grow(self):
        writer = self.writer()
        self.seed(writer, 63)
        file_notice, write = submit.file_xproject_notice, writer.submit
        pages = []

        def page(project, job):
            pages.append([])
            if len(pages) == 1:
                with patch.object(writer, 'submit', side_effect=write):
                    self.seed(writer)
            return write(project, job)

        def grow_after_select(conn, project, event_id, *args, **kwargs):
            pages[-1].append(event_id)
            if event_id == 1:
                conn.execute(
                    'INSERT INTO xproject_events (relay_id,receiver_project_id,to_state,at) '
                    "VALUES (?,?,'held',9)", (self.relay_id(1), Q),
                ).close()
            return file_notice(conn, project, event_id, *args, **kwargs)

        with patch.object(writer, 'submit', side_effect=page), \
                patch.object(submit, 'file_xproject_notice', side_effect=grow_after_select):
            report = self.phase(writer)
        self.assertEqual((report.filed, report.cursor), (64, 64))
        self.assertEqual(pages, [list(range(1, 65))])
        self.assertEqual(self.phase(writer).filed, 1)
        self.assertEqual(self.ids(writer), list(range(1, 66)))

    def test_notice_empty_ledger_needs_only_first_job(self):
        writer = self.writer()
        with patch.object(writer, 'submit', wraps=writer.submit) as write:
            report = self.phase(writer)
        self.assertEqual(write.call_count, 1)
        self.assertEqual((report.filed, report.cursor, report.per_event, report.failures, report.stopped),
                         (0, 0, (), (), False))

    def test_notice_row_12a_before_and_after_select(self):
        writer = self.writer()
        self.seed(writer, 66)
        with patch.object(writer, 'submit', side_effect=sqlite3.OperationalError('before selection')) as write:
            before = self.phase(writer, 1)
        self.assertEqual(write.call_count, 1)
        self.assertEqual((before.filed, before.cursor), (0, 1))
        self.assertEqual([failure.kind for failure in before.failures], ['before_select'])

        file_notice = submit.file_xproject_notice
        attempted = []

        def fail(conn, project, event_id, *args, **kwargs):
            attempted.append(event_id)
            result = file_notice(conn, project, event_id, *args, **kwargs)
            if len(attempted) == 2:
                raise sqlite3.OperationalError('after selection')
            return result

        with patch.object(submit, 'file_xproject_notice', side_effect=fail):
            after = self.phase(writer)
        self.assertEqual(attempted, [1, 2, 65, 66])
        self.assertEqual((after.filed, after.cursor, after.per_event), (2, 66, ()))
        self.assertEqual([(f.kind, f.event_range) for f in after.failures], [('after_select', (1, 64))])
        self.assertEqual(self.ids(writer), [65, 66])
        self.assertEqual(self.phase(writer).filed, 64)
        self.assertEqual(self.ids(writer), list(range(1, 67)))

    def test_notice_row_12b_indeterminate_resolves_by_receipt(self):
        writer = self.writer()
        self.seed(writer, 65)
        file_notice = submit.file_xproject_notice
        attempted = []

        def end_transaction(conn, project, event_id, *args, **kwargs):
            attempted.append(event_id)
            result = file_notice(conn, project, event_id, *args, **kwargs)
            if event_id == 64:
                # Model a lost result after a durable commit.
                conn.execute('COMMIT').close()
            return result

        with patch.object(submit, 'file_xproject_notice', side_effect=end_transaction):
            result = self.phase(writer)
        self.assertEqual(attempted, list(range(1, 66)))
        self.assertEqual((result.filed, result.cursor, result.per_event), (1, 65, ()))
        self.assertEqual([(f.kind, f.event_range) for f in result.failures], [('indeterminate', (1, 64))])
        self.assertEqual(self.ids(writer), list(range(1, 66)))
        self.assertEqual(self.phase(writer).filed, 0)

        self.seed(writer, 65)
        attempted.clear()

        def lose_rolled_back_result(conn, project, event_id, *args, **kwargs):
            attempted.append(event_id)
            result = file_notice(conn, project, event_id, *args, **kwargs)
            if event_id == 129:
                conn.execute('ROLLBACK').close()
            return result

        with patch.object(submit, 'file_xproject_notice', side_effect=lose_rolled_back_result):
            result = self.phase(writer)
        self.assertEqual(attempted, list(range(66, 131)))
        self.assertEqual((result.filed, result.cursor, result.per_event), (1, 130, ()))
        self.assertEqual([(f.kind, f.event_range) for f in result.failures],
                         [('indeterminate', (66, 129))])
        self.assertEqual(self.ids(writer), list(range(1, 66)) + [130])
        self.assertEqual(self.phase(writer).filed, 64)
        self.assertEqual(self.ids(writer), list(range(1, 131)))

    def test_notice_row_18_known_transitions_and_original_destination_name(self):
        writer = self.writer()
        self.seed(writer, receiver=R, name='departed')
        events = (
            ('allowed', 'held', None), ('held', 'allowed', 'receiver_stopped'),
            ('allowed', 'delivered', None), ('held', 'denied', None),
            ('allowed', 'returned', 'destination_not_active'),
            ('allowed', 'returned', 'recipient_not_found'),
            ('held', 'allowed', None), ('allowed', 'allowed', 'receiver_unavailable'),
        )
        parent = self.relay_id(1)
        self.write_ledger(writer, lambda conn: conn.executemany(
            'INSERT INTO xproject_events (relay_id,receiver_project_id,from_state,to_state,reason,at)'
            ' VALUES (?,?,?,?,?,2)', [(parent, R, *event) for event in events]).close())
        self.assertEqual(self.phase(writer).filed, 7)
        rows = self.notices(writer)
        self.assertEqual([row[0] for row in rows], list(range(1, 8)))
        self.assertTrue(all(row[1:6] == ('SITREP', 'system', parent, 'sender-seat', 'to') for row in rows))
        self.assertEqual([row[6] for row in rows], [
            f'Cross-project relay {parent} to departed: {state}'
            for state in ('held', 'held', 'allowed', 'delivered', 'denied', 'returned', 'returned')
        ])
        clauses = ('is held until', 'withdrew the allow', 'is allowed and waits', 'was delivered',
                   'operator denied', 'no longer an active project', 'a seat it names in departed is gone')
        for row, clause in zip(rows, clauses, strict=True):
            self.assertIn(clause.encode(), row[7])
        self.assertEqual(self.phase(writer).filed, 0)

    def test_notice_refusal_classes(self):
        faults = (
            (errors.error_for('E-ADDRESS', line=2, field='TO', value='sender.planner', reason='vacant'), True),
            (ValueError('invalid event'), True),
            (RuntimeError('invalid connection'), False),
            (sqlite3.OperationalError('worker error'), False),
        )
        for fault, refusal in faults:
            with self.subTest(fault=type(fault).__name__):
                writer = self.writer()
                self.seed(writer, 2)
                first = writer.read(P, lambda conn: self.select(conn,
                    'SELECT max(event_id)-1 FROM xproject_events')[0][0])
                file_notice = submit.file_xproject_notice

                def fail(conn, project, event_id, *args, **kwargs):
                    if event_id == first:
                        raise fault
                    return file_notice(conn, project, event_id, *args, **kwargs)

                with patch.object(submit, 'file_xproject_notice', side_effect=fail):
                    report = self.phase(writer)
                self.assertEqual(report.filed, int(refusal))
                self.assertEqual(len(report.per_event), int(refusal))
                self.assertEqual([(f.kind, f.event_range) for f in report.failures],
                                 [] if refusal else [('after_select', (first, first + 1))])
                self.assertEqual(self.phase(writer).filed, 1 if refusal else 2)
                writer.close()

    def test_notice_row_19_denied_lines_belong_to_authority(self):
        writer = self.writer()
        real_error = errors.error_for
        code = 'E-AUTHORITY-CROSS-PROJECT-DENIED'
        for expected in (real_error(code), SimpleNamespace(code='Fixture code', cause='Fixture cause',
                                                           remedy='Fixture remedy')):
            with self.subTest(code=expected.code):
                self.seed(writer, decision='denied')
                with patch.object(errors, 'error_for', side_effect=lambda key, *args, **kwargs:
                                  expected if key == code else real_error(key, *args, **kwargs)):
                    self.assertEqual(self.phase(writer).filed, 1)
                self.assertEqual(self.notices(writer)[-1][-1].decode().splitlines()[-3:],
                                 [expected.code, expected.cause, expected.remedy])

    def test_notice_row_20_render_calls_and_validators(self):
        writer = self.writer()
        self.seed(writer, decision='allowed')
        relay = self.relay_id(1)
        with patch.object(strings, 'render', wraps=strings.render) as render:
            self.assertEqual(self.phase(writer).filed, 1)
        self.assertEqual([call.args[0] for call in render.call_args_list
                          if call.args[0].startswith('xproject-notice-')],
                         ['xproject-notice-subject', 'xproject-notice-delivered'])
        for key in submit.NOTICE_KINDS | {'xproject-notice-subject'}:
            params = {'relay': relay, 'project': 'receiver'}
            if key.endswith('-subject'):
                params['state'] = 'delivered'
            self.assertTrue(strings.render(key, **params))
            for field in params:
                with self.subTest(key=key, invalid=field), self.assertRaises(ValueError):
                    strings.render(key, **(params | {field: '\ninvalid'}))
