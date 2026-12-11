"""Machine-wide host notice aggregation over real queue catalogue jobs."""
from contextlib import closing
from dataclasses import replace
import importlib.util
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from relay_engine import api_definitions, api_delivery, api_service, store_layout
from relay_engine.api_principals import OperatorPrincipal, ServicePrincipal
from relay_engine.operator_queue import component, kinds, notice_text, notifier, operations, records
from relay_engine.tests import test_engine_liveness_row as liveness_fixtures
from relay_engine.tests import test_queue_records as fixtures
from relay_engine.tests.test_catalogue import P, Q, QUEUE_TABLES


KEY = {'host': 'codex', 'reason': 'monitor-tool'}
LIVENESS = ServicePrincipal('engine_liveness')


def session(index, project_id=P, address='some.planner'):
    return api_delivery.SessionState(f'session-{index}', project_id, f'seat-{index}', 1,
                                     address, 'codex', 'unavailable', 'monitor-tool', 90)


class TestHostNoticePass(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name) / 'store'
        self.conn = store_layout.open_catalogue(root)
        self.addCleanup(self.conn.close)
        for project, name in ((P, 'Payments'), (Q, 'Books')):
            self.conn.execute("INSERT INTO project_routes (project_id,name,state,created_at) "
                              "VALUES (?,?, 'active',0)", (project, name)).close()
        self.conn.commit()
        self.port = fixtures.FileJobPort(root)
        self.two = (session(1, Q, None), session(2, P, 'a.planner'))

    def run_pass(self, rows, projects=(P, Q), read=None):
        self.assertIsNotNone(importlib.util.find_spec('relay_engine.operator_queue.host_notice'),
                             'the host notice pass is absent')
        from relay_engine.operator_queue import host_notice

        if read is None:
            def read(selected):
                self.assertEqual(tuple(selected), projects)
                return tuple(row for row in rows if row.project_id in selected)
        host_notice.host_notice_pass(self.port, projects, 100, read)

    def rows(self, sql):
        with closing(self.conn.execute(sql)) as cursor:
            return cursor.fetchall()

    def snapshot(self):
        return {table: self.rows(f'SELECT * FROM {table} ORDER BY rowid')
                for table in sorted(QUEUE_TABLES)}

    def notices(self):
        return self.rows("SELECT item_id, state, condition_key, pins, project_id FROM queue_items "
                         "WHERE kind='notice' AND subkind='host_unavailable' ORDER BY raised_position")

    def rings(self):
        return [row[0] for row in self.rows('SELECT item_id FROM queue_notifications ORDER BY rowid')]

    def single(self, state='pending'):
        item, = self.notices()
        item_id, actual, key, pins, project = item
        self.assertEqual(actual, state)
        self.assertEqual(json.loads(key), KEY)
        self.assertIsNone(project)
        return item_id, json.loads(pins)

    def test_session_hosts_match_wire_and_have_sentences(self):
        wire_host, = (definition.shape for definition in api_definitions.platform_definitions().types
                      if definition.name == 'SessionHost')
        self.assertIsInstance(wire_host, api_definitions.LiteralSet)
        self.assertEqual(kinds.SESSION_HOSTS, frozenset(wire_host.values))
        self.assertEqual(set(notice_text.HOST_NOTICE_SENTENCES),
                         {(host, reason) for host in kinds.SESSION_HOSTS
                          for reason in kinds.UNAVAILABLE_REASONS})

    def test_two_unavailable_raise_one(self):
        self.run_pass(self.two, projects=(P,))
        self.assertEqual(self.notices(), [])
        self.run_pass(self.two)
        item, pins = self.single()
        self.assertEqual(pins, {'count': 2, 'seats': [
            {'project_id': P, 'seat_address': 'a.planner'},
            {'project_id': Q, 'seat_address': None},
        ]})
        self.assertEqual(self.rings(), [item])
        fields, = self.rows('SELECT fields FROM queue_items')
        self.assertIsNotNone(fields[0])
        self.assertEqual(json.loads(fields[0]), {'project_names': {P: 'Payments', Q: 'Books'}})

    def test_missing_route_leaves_the_seat_and_count_intact(self):
        self.conn.execute('DELETE FROM project_routes WHERE project_id=?', (Q,)).close()
        self.conn.commit()
        self.run_pass(self.two)
        _, pins = self.single()
        self.assertEqual(pins, {'count': 2, 'seats': [
            {'project_id': P, 'seat_address': 'a.planner'},
            {'project_id': Q, 'seat_address': None},
        ]})
        fields, = self.rows('SELECT fields FROM queue_items')
        self.assertIsNotNone(fields[0])
        self.assertEqual(json.loads(fields[0]), {'project_names': {P: 'Payments'}})

    def test_none_never_counts(self):
        one, two = self.two
        self.run_pass((one, replace(two, state=None, reason=None, state_at_ms=None)))
        self.assertEqual(self.notices(), [])
        self.run_pass(self.two)
        self.single()

    def test_repeat_pass_writes_nothing(self):
        self.run_pass(self.two)
        before = self.snapshot()
        with patch.object(self.port, 'catalogue', wraps=self.port.catalogue) as write:
            self.run_pass(self.two)
        write.assert_not_called()
        self.assertEqual(self.snapshot(), before)

    def test_clears_below_two(self):
        first, second = self.two
        for rows in ((first, replace(second, state='armed', reason=None)), (first,)):
            with self.subTest(rows=rows):
                self.run_pass(self.two)
                pending = self.notices()[-1][0]
                never = replace(session(3), state=None, reason=None, state_at_ms=None)
                before = self.snapshot()
                self.run_pass((*self.two, never))
                self.assertEqual(self.snapshot(), before)
                self.run_pass(rows)
                self.assertEqual(self.notices()[-1][:2], (pending, 'cleared'))
                self.assertEqual(self.rows('SELECT item_id FROM queue_conditions '
                                           'WHERE closed_at_ms IS NULL'), [])

    def test_dismissed_stays_quiet(self):
        self.run_pass(self.two)
        item, _ = self.single()
        result = self.port.catalogue(lambda conn: operations.dismiss(
            conn, OperatorPrincipal('page'), item, 1, 'dismiss-host', 101))
        self.assertEqual(result['state'], 'dismissed')
        before = self.snapshot()
        self.run_pass(self.two)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.rings(), [item])

    def test_reraise_after_clear_rings(self):
        self.run_pass(self.two)
        first, _ = self.single()
        self.run_pass(self.two[:1])
        self.run_pass(self.two)
        old, new = self.notices()
        self.assertEqual(old[:2], (first, 'cleared'))
        self.assertEqual(new[1], 'pending')
        self.assertNotEqual(first, new[0])
        self.assertEqual(self.rings(), [first, new[0]])

    def test_read_failure_changes_nothing(self):
        first, _ = self.two
        self.run_pass(self.two)
        original, _ = self.single()
        before = self.snapshot()
        def unavailable(_):
            raise OSError('injected read failure')
        with patch.object(self.port, 'catalogue', wraps=self.port.catalogue) as write:
            self.run_pass((), read=unavailable)
        write.assert_not_called()
        self.assertEqual(self.snapshot(), before)
        self.run_pass((first,))
        self.assertEqual(self.notices()[0][:2], (original, 'cleared'))
        self.run_pass(self.two)
        self.assertEqual(self.rings(), [original, self.notices()[1][0]])

    def test_seats_capped_at_twenty(self):
        rows = tuple(session(i, P, f'seat-{i:02}.planner') for i in reversed(range(23)))
        self.run_pass(rows)
        _, pins = self.single()
        self.assertEqual(pins, {'count': 23, 'seats': [
            {'project_id': P, 'seat_address': f'seat-{i:02}.planner'} for i in range(20)
        ]})

    def test_queue_pass_runs_host_pass(self):
        trace = []
        writer = object()
        runtime = SimpleNamespace(ready=True, doorbell_gone_since={})
        service = SimpleNamespace(_queue=SimpleNamespace(port=self.port, runtime=runtime),
                                  writer=writer, clock=lambda: 100, is_stopping=lambda: False)
        runtime.read_sessions = lambda selected: api_service.ApiService._read_queue_sessions(service, selected)

        def read(port, projects):
            trace.append(('host', port, list(projects)))
            raise OSError('injected delivery read failure')

        with (patch.object(api_service.ingest, 'question_ingest_pass',
                           side_effect=lambda port, projects, now: trace.append(('ingest', port, projects, now))),
              patch.object(api_delivery, 'open_session_states', side_effect=read),
              patch.object(api_service.saga, 'reconcile_pass',
                           side_effect=lambda port, rt, clock, *, stopping:
                           trace.append(('reconcile', port, rt, clock, stopping)))):
            before = self.snapshot()
            api_service.ApiService._queue_pass(service, {Q, P})
            self.assertEqual(trace, [('ingest', self.port, [P, Q], 100), ('host', writer, [P, Q]),
                                     ('reconcile', self.port, runtime, service.clock, service.is_stopping)])
            self.assertEqual(self.snapshot(), before)
            self.assertTrue(runtime.ready)

        with (patch.object(api_service.ingest, 'question_ingest_pass'),
              patch.object(api_delivery, 'open_session_states', return_value=self.two),
              patch.object(self.port, 'catalogue', side_effect=records.JobUnavailable('test writer')),
              patch.object(api_service.saga, 'reconcile_pass') as reconcile):
            with self.assertRaises(records.JobUnavailable):
                api_service.ApiService._queue_pass(service, {P, Q})
            self.assertFalse(runtime.ready)
            reconcile.assert_not_called()


class TestHeldDoorbells(unittest.TestCase):
    rows = TestHostNoticePass.rows
    run_pass = TestHostNoticePass.run_pass
    notices = TestHostNoticePass.notices
    single = TestHostNoticePass.single

    def setUp(self):
        TestHostNoticePass.setUp(self)
        self.target = session(3, P, 'billing.implementer')
        self.current = self.target
        self.read = lambda projects: (self.current,) if P in projects else ()
        self.runtime = SimpleNamespace(ready=True, read_sessions=lambda projects: self.read(projects),
                                       doorbell_gone_since={})
        self.now = 100
        self.queue = component.QueueService(self.port, self.runtime, lambda: self.now,
                                            enabled=kinds.ENABLED_TAGS | {'pr5'})

    def doorbell(self, target=None, operation='doorbell'):
        row = self.target if target is None else target
        result = self.queue.run('queue.raise', dict(
            kind='notice', subkind='doorbell_off', project_id=row.project_id,
            texts={'sentence': 'Producer text.'}, pins={},
            condition_key=self.condition(row), operation_key=operation,
            actor_address=row.seat_address), LIVENESS)
        self.assertIsInstance(result, dict)
        return result['item_id']

    def condition(self, row):
        return {'seat_id': row.seat_id, 'generation': row.generation}

    def outbox(self, item, state, due=None):
        rows = self.conn.execute(
            'SELECT revision,state,attempts,last_error_class,next_attempt_at_ms '
            'FROM queue_notifications WHERE item_id=?', (item,)).fetchall()
        self.assertEqual(rows, [(1, state, 0, None, due)])

    def step(self, seconds, rows=None, *, projects=(P, Q), read=None):
        from relay_engine.operator_queue import host_notice

        if read is None:
            values = (*self.two, self.current) if rows is None else rows
            read = lambda selected: tuple(row for row in values if row.project_id in selected)
        self.now = 100 + 1000 * seconds
        host_notice.host_notice_pass(self.port, projects, self.now, read,
                                     gone_since=self.runtime.doorbell_gone_since)

    def arm_target(self):
        self.current = replace(self.target, state='armed', reason=None)

    def failed_read(self, projects):
        raise OSError('injected unavailable read')

    def start_hold(self):
        self.run_pass(self.two)
        item = self.doorbell(operation=f'hold-{self.target.generation}')
        self.outbox(item, 'held')
        return item

    def close_doorbell(self, item):
        result = self.queue.clear_condition(
            LIVENESS, item, 'notice', 'doorbell_off', P, self.condition(self.target))
        self.assertNotIsInstance(result, records.QueueRefusal)

    def test_doorbell_quiet_writes_one_held_row(self):
        other = replace(self.target, generation=2)
        self.current = other
        pending = self.doorbell(other, 'no-host')
        self.outbox(pending, 'pending', self.now)
        self.current = self.target
        held = self.start_hold()
        self.assertEqual(self.doorbell(operation='repeat-raise'), held)
        self.outbox(held, 'held')
        self.outbox(self.doorbell(replace(self.target, generation=3), 'other-generation'),
                    'pending', self.now)

    def test_doorbell_pending_without_read(self):
        self.run_pass(self.two)
        for idx, read in enumerate((None, self.failed_read)):
            with self.subTest(read=read):
                self.runtime.read_sessions = read
                self.outbox(self.doorbell(replace(self.target, generation=idx + 1), f'raise-{idx}'),
                            'pending', self.now)

    def test_held_released_after_armed_race(self):
        def read(projects):
            captured = self.current
            self.arm_target()
            return (captured,)

        self.read = read
        item = self.start_hold()
        self.step(0)
        self.step(59)
        self.outbox(item, 'held')
        self.step(60)
        self.outbox(item, 'pending', self.now)

    def test_held_retired_after_replacement_race(self):
        fixture = liveness_fixtures.LivenessTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.port, self.conn = fixture.job_port, fixture.fixture.conn
        self.queue = fixture.queue
        fixture.queue.runtime = self.runtime
        self.target = replace(self.target, seat_id=liveness_fixtures.SEAT.seat_id,
                              seat_address=liveness_fixtures.SEAT.address)
        self.current = self.target
        fixture.arrival()

        def read(projects):
            return (self.current,)

        self.read = read
        self.run_pass(self.two)
        catalogue = self.port.catalogue

        def replace_before_write(write):
            fixture.session(2)
            self.current = replace(self.target, generation=2, session_id='replacement')
            return catalogue(write)

        with patch.object(self.port, 'catalogue', side_effect=replace_before_write):
            fixture.run_pass()
        old, = fixture.items()
        self.assertEqual(old.condition_key, self.condition(self.target))
        self.outbox(old.item_id, 'held')
        self.step(0)
        self.step(70)
        self.outbox(old.item_id, 'held')
        fixture.run_pass()
        new, = fixture.items()
        self.assertEqual(new.condition_key, self.condition(self.current))
        self.assertNotEqual(old.item_id, new.item_id)
        self.step(71)
        self.outbox(old.item_id, 'retired')
        self.assertNotIn(old.item_id, {n.item_id for n in notifier.due_notifications(
            self.conn, 999_000, 100)})

    def test_held_timer_policy(self):
        item = self.start_hold()
        self.arm_target()
        self.step(0)
        for second in range(1, 60):
            self.step(second, read=self.failed_read)
        self.outbox(item, 'held')
        self.step(60)
        self.outbox(item, 'pending', self.now)

        self.target = replace(self.target, generation=2)
        self.current = self.target
        reset = self.start_hold()
        self.arm_target()
        self.step(0)
        self.current = self.target
        self.step(30)
        self.arm_target()
        self.step(40)
        self.step(99)
        self.outbox(reset, 'held')
        self.step(100)
        self.outbox(reset, 'pending', self.now)

        self.target = replace(self.target, generation=3)
        self.current = self.target
        omitted = self.start_hold()
        self.arm_target()
        self.step(0)
        self.step(200, projects=(Q,))
        self.outbox(omitted, 'held')
        self.step(201)
        self.outbox(omitted, 'pending', self.now)

    def test_held_retire_wins(self):
        item = self.start_hold()
        self.arm_target()
        self.step(0)
        self.close_doorbell(item)
        self.step(60)
        self.outbox(item, 'retired')

    def test_host_close_is_not_retire(self):
        item = self.start_hold()
        self.step(0, rows=(self.target,))
        self.assertEqual(self.notices()[0][1], 'cleared')
        self.outbox(item, 'held')
        self.close_doorbell(item)
        self.step(60, rows=(self.target,))
        self.outbox(item, 'retired')

    def test_held_rows_not_selected_and_undone(self):
        held = self.start_hold()
        pending = self.doorbell(replace(self.target, generation=2), 'pending')
        host, _ = self.single()
        # A held row of another subkind whose condition is closed: the held-row step must not
        # read it, or it would retire it.
        supervision = ServicePrincipal('supervision')
        stalled_key = {'kind': 'worker_stalled', 'value': 'queue_reconcile'}
        stalled = self.queue.run('queue.raise', dict(
            kind='notice', subkind='worker_stalled', project_id=None,
            texts={'sentence': 'Producer text.'}, pins={'kind': 'worker_stalled'},
            condition_key=stalled_key, operation_key='stalled', actor_address=None),
            supervision)['item_id']
        cleared = self.queue.clear_condition(
            supervision, stalled, 'notice', 'worker_stalled', None, stalled_key)
        self.assertNotIsInstance(cleared, records.QueueRefusal)
        with self.conn:
            self.conn.execute("UPDATE queue_notifications SET state='held',next_attempt_at_ms=NULL "
                              "WHERE item_id IN (?,?)", (host, stalled)).close()
        self.assertIsNotNone(self.conn.execute(
            'SELECT closed_at_ms FROM queue_conditions WHERE item_id=?', (stalled,)).fetchone()[0])
        self.outbox(stalled, 'held')
        self.assertEqual([note.item_id for note in notifier.due_notifications(self.conn, 1_000, 10)],
                         [pending])
        self.step(1)
        self.outbox(host, 'held')
        self.outbox(stalled, 'held')
        self.port.catalogue(lambda conn: records.undo_step(conn, P, 'undo', now_ms=self.now))
        self.outbox(held, 'retired')
        self.outbox(pending, 'retired', 100)
        self.outbox(host, 'held')


if __name__ == '__main__':
    unittest.main()
