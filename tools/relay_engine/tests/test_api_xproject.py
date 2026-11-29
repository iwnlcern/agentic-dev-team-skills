"""Phase 1 sweep behavior over real Store writer turns."""
from contextlib import closing
from importlib import import_module
from importlib.util import find_spec
import sqlite3
from threading import Event
from unittest.mock import patch

from relay_engine import api_writer, held_relays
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
