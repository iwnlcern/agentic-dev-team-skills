"""Cross-project sweep and projection over real Store writer turns."""
from contextlib import closing
from importlib import import_module
from importlib.util import find_spec
import sqlite3
from threading import Event
from unittest.mock import patch

from relay_engine import api_writer, held_relays, store_layout
from relay_engine.api_principals import ServicePrincipal
from relay_engine.operator_queue import component, kinds, records, saga
from relay_engine.tests import test_api_writer, test_schema


P = test_api_writer.P
Q = test_api_writer.Q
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
            writer, scope, 2, stop=Event() if stop is None else stop)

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

    def write_catalogue(self, writer, sql, args=()):
        def write(conns):
            conns['catalogue'].execute(sql, args).close()
            return api_writer.JobOutcome(True, None)

        self.assertTrue(writer.submit_declared(self.declared(write)).commit)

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

    def test_revoke_projects_current_allow_revision_without_touching_delivered(self):
        writer = self.writer_pair()
        self.add_pending(writer, [Q, Q])
        self.allow(writer)
        self.step(writer, 'relay-1', 'allowed', stopped=True)
        self.step(writer, 'relay-2', 'allowed')
        self.assertTrue(self.project(writer).committed)
        self.assertEqual(self.open_items(writer), [])
        delivered = self.inbox(writer)

        self.write_ledger(writer, lambda conn: conn.execute(
            "UPDATE cross_project_allows SET revision=2,revoked_at=4,revoked_by='operator'"
        ).close())
        self.step(writer, 'relay-1', 'held', now=4)

        self.assertTrue(self.project(writer).committed)
        (item,) = self.open_items(writer)
        self.assertEqual(item.pins['expected_allow_revision'], 2)
        self.assertEqual(item.pins['relay_id'], 'relay-1')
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

    def test_old_pins_clear_and_reraise_and_applying_defers_until_answer_settles(self):
        writer = self.writer_pair()
        self.add_pending(writer, [Q])
        self.assertTrue(self.project(writer).committed)
        (original,) = self.open_items(writer)
        self.allow(writer)
        self.write_catalogue(writer, "UPDATE queue_items SET state='applying' WHERE item_id=?",
                             (original.item_id,))
        self.assertTrue(self.project(writer).committed)
        self.assertEqual(self.ask_rows(writer), [('relay-1', 0, original.item_id)])
        self.assertEqual(self.catalogue(writer, 'SELECT clear_requested FROM queue_conditions'), [(1,)])

        self.write_catalogue(writer, "UPDATE queue_items SET state='resolved' WHERE item_id=?",
                             (original.item_id,))
        self.assertTrue(self.project(writer).committed)
        (fresh,) = self.open_items(writer)
        self.assertEqual(fresh.pins['expected_allow_revision'], 1)
        self.assertNotEqual(fresh.item_id, original.item_id)
        self.assertEqual(self.ask_rows(writer), [('relay-1', 1, fresh.item_id)])
        self.assertEqual(self.replay_keys(writer), sorted([
            (held_relays.ask_operation_key(P, 'relay-1', Q, DIGEST, 0, 0),),
            (held_relays.ask_operation_key(P, 'relay-1', Q, DIGEST, 1, 1),),
        ]))

    def test_restore_reasks_with_new_incarnation_and_replays_only_new_receipt(self):
        writer = self.writer_pair()
        self.add_pending(writer, [Q])
        backup = self.root.parent / 'p-backup.sqlite'
        self.backup_to(writer, backup)
        self.assertTrue(self.project(writer).committed)
        (original,) = self.open_items(writer)
        self.step(writer, 'relay-1', 'allowed')
        self.assertTrue(self.project(writer).committed)
        writer = self.restore_p(writer, backup)

        raised = []

        def capture(port):
            queue = self.queue(port)
            real_run = queue.run

            def run(operation, args, principal):
                raised.append((operation, args, principal))
                return real_run(operation, args, principal)

            queue.run = run
            return queue

        self.assertTrue(self.project(writer, make_queue=capture).committed)
        (fresh,) = self.open_items(writer)
        self.assertEqual(fresh.pins, original.pins)
        self.assertNotEqual(fresh.item_id, original.item_id)
        self.assertEqual(self.ask_rows(writer), [('relay-1', 1, fresh.item_id)])
        self.assertEqual(self.inbox(writer), [])
        (request,) = raised
        queue = self.queue(component.PlatformJobPort.over_port(writer))
        result = queue.run(*request)
        self.assertTrue(result['replayed'])
        self.assertEqual(result['item_id'], fresh.item_id)

        self.write_ledger(writer, lambda conn: conn.execute(
            "INSERT INTO restore_cancels (project_id,job_id,cut_handle,held_at) VALUES (?,'restore-p',1,4)",
            (P,),
        ).close())
        self.assertTrue(self.project(writer).committed)
        (restored,) = self.open_items(writer)
        self.assertEqual(restored.pins['expected_restore_job'], 'restore-p')
        self.assertEqual(self.ask_rows(writer), [('relay-1', 2, restored.item_id)])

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

    def test_default_queue_stays_disabled_and_wrong_principal_cannot_write(self):
        writer = self.writer_pair()
        self.add_pending(writer, [Q])
        run = import_module('relay_engine.api_xproject').xproject_project_pass
        result = run(writer, P, self.principal)
        self.assertFalse(result.committed)
        self.assertEqual(result.refusal, records.QueueRefusal('E_QUEUE_INVALID', 'kind_not_raisable'))
        with self.assertRaises(ValueError):
            self.project(writer, principal=ServicePrincipal('authority_service'))
        self.assertEqual(self.ask_rows(writer), [])
        self.assertEqual(self.replay_keys(writer), [])
