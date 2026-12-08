"""Exercise the supervised doorbell row with real predicate and queue records."""

from contextlib import closing
from dataclasses import replace
import itertools
import json
from queue import Queue
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from relay_engine import api_platform, api_service, api_writer, queries, store_layout, strings, supervision
from relay_engine.api_principals import ServicePrincipal
from relay_engine.operator_queue import component, kinds
from relay_engine.tests import test_api_service, test_queue_records, test_submit, test_supervision

P = test_submit.PROJECT
Q = test_submit.PROJECT_Q
SEAT = test_submit.IMPL
PRINCIPAL = ServicePrincipal('engine_liveness')


class ReadPort:
    def __init__(self, conn):
        self.conn = conn
        self.projects = {P}
        self.reads = []
        self.snapshots = 0

    def served_projects(self):
        self.snapshots += 1
        return frozenset(self.projects)

    def read(self, project, fn):
        self.reads.append(project)
        return fn(self.conn)


class LivenessTests(test_submit.Store):
    def setUp(self):
        super().setUp()
        self.fixture = test_queue_records.TestQueueRecords()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        with self.fixture.conn:
            self.fixture.conn.execute('DELETE FROM project_routes').close()
            self.fixture.conn.executemany(
                'INSERT INTO project_routes(project_id,name,state,created_at) VALUES (?,?,?,?)',
                [(P, 'p', 'active', 0), (Q, 'q', 'active', 0)]).close()
        self.store = ReadPort(self.conn)
        self.job_port = test_queue_records.FileJobPort(self.fixture.root)
        tag, = (row.enabled_in for row in kinds.RAISER_MATRIX
                if (row.kind, row.subkind, row.principal)
                == ('notice', 'doorbell_off', 'engine_liveness'))
        self.queue = component.QueueService(
            self.job_port, SimpleNamespace(ready=True), self.now,
            enabled=kinds.ENABLED_TAGS | {tag})
        self.session(1)

    def session(self, generation):
        with self.conn:
            self.conn.execute('UPDATE seat_sessions SET ended_at=? WHERE seat_id=? AND ended_at IS NULL',
                              (self.now(), SEAT.seat_id)).close()
            self.conn.execute(
                "INSERT INTO seat_sessions(id,seat_id,occupant_id,host,host_session_id,generation,"
                "signed_in_at,last_seen_at) VALUES (?,?,?,'codex',?,?,?,?)",
                (f'session-{generation}', SEAT.seat_id, f'o-{SEAT.seat_id}',
                 f'host-{generation}', generation, self.now(), self.now())).close()

    def arrival(self):
        return self.submit(test_submit.draft(kind='SITREP', to=SEAT.address, needs='none'))

    def set_minutes(self, minutes):
        with self.conn:
            self.conn.execute(
                'INSERT OR REPLACE INTO project_settings(project_id,key,value) VALUES (?,?,?)',
                (P, 'doorbell_off_minutes', str(minutes))).close()

    def build(self, queue=None):
        self.assertIn(('engine_liveness', 'platform'), api_service._ALPHA_SUPERVISION_ROWS)
        builder = supervision.ROW_BUILDERS['engine_liveness']
        return builder(supervision.RowContext(
            {}, None, 'off', self.store, self.queue if queue is None else queue))

    def run_pass(self, row=None, *, after_ms=900_001):
        spec, = (self.build() if row is None else row).specs
        spec.run_pass(self.now() + after_ms)

    def items(self):
        return self.queue.open_condition_items(PRINCIPAL, P)

    def test_liveness_raises_and_clears(self):
        row = self.build()
        relay = self.arrival()
        self.run_pass(row)
        item, = self.items()
        self.assertEqual(item.condition_key, {'seat_id': SEAT.seat_id, 'generation': 1})
        self.assertEqual((item.kind, item.subkind), ('notice', 'doorbell_off'))
        actor, key = self.fixture.conn.execute(
            'SELECT actor_address,condition_key FROM queue_items WHERE item_id=?',
            (item.item_id,)).fetchone()
        self.assertEqual(actor, SEAT.address)
        self.assertEqual(json.loads(key), item.condition_key)
        self.run_pass(row)
        self.assertEqual(self.items(), [item])
        self.assertEqual(self.fixture.conn.execute('SELECT count(*) FROM queue_items').fetchone(), (1,))
        with self.conn:
            self.conn.execute('UPDATE recipients SET delivered_at=? WHERE relay_id=?',
                              (self.now(), relay.relay_id)).close()
        self.run_pass(row)
        self.assertEqual(self.items(), [])
        next_relay = self.arrival()
        self.run_pass(row)
        next_item, = self.items()
        self.assertNotEqual(next_item.item_id, item.item_id)
        self.conn.execute('UPDATE recipients SET opened_at=? WHERE relay_id=?',
                          (self.now(), next_relay.relay_id)).close()
        self.run_pass(row)
        self.assertEqual(self.items(), [])

    def test_liveness_reads_the_setting(self):
        self.arrival()
        self.run_pass(after_ms=61_000)
        self.assertEqual(self.items(), [])
        self.set_minutes(1)
        self.run_pass(after_ms=61_000)
        self.assertEqual(len(self.items()), 1)
        self.set_minutes(15)
        self.run_pass(after_ms=61_000)
        self.assertEqual(self.items(), [])

    def test_liveness_stopped_project_left_alone(self):
        self.arrival()
        self.run_pass()
        item, = self.items()
        self.store.projects = set()
        self.store.reads.clear()
        self.store.snapshots = 0
        with patch.object(self.queue, 'open_condition_items', wraps=self.queue.open_condition_items) as read:
            self.run_pass()
            read.assert_not_called()
        self.assertEqual(self.store.reads, [])
        self.assertEqual(self.store.snapshots, 1)
        self.assertEqual(self.items(), [item])

    def test_liveness_clears_after_restart(self):
        relay = self.arrival()
        self.run_pass(self.build())
        item, = self.items()
        self.conn.execute('UPDATE recipients SET opened_at=? WHERE relay_id=?',
                          (self.now(), relay.relay_id)).close()
        queue = component.QueueService(self.job_port, SimpleNamespace(ready=True), self.now,
                                       enabled=self.queue.enabled)
        with patch.object(queue, 'clear_condition', wraps=queue.clear_condition) as clear:
            self.run_pass(self.build(queue))
            clear.assert_called_once_with(PRINCIPAL, item.item_id, 'notice',
                                          'doorbell_off', P, item.condition_key)
        self.assertEqual(self.items(), [])

    def test_liveness_replacement_is_a_new_key(self):
        row = self.build()
        self.arrival()
        self.run_pass(row)
        old, = self.items()
        self.session(2)
        self.run_pass(row)
        new, = self.items()
        self.assertNotEqual(old.item_id, new.item_id)
        self.assertEqual(new.condition_key, {'seat_id': SEAT.seat_id, 'generation': 2})
        self.assertEqual(self.fixture.conn.execute(
            'SELECT actor_address,state FROM queue_items WHERE item_id=?',
            (old.item_id,)).fetchone(), (SEAT.address, 'cleared'))

    def test_liveness_refused_read_clears_nothing(self):
        row = self.build()
        relay = self.arrival()
        self.run_pass(row)
        item, = self.items()
        # An empty successful queue read would raise while the predicate is still true.
        self.queue.runtime.ready = False
        with patch.object(self.queue, 'run') as raise_item, patch.object(self.queue, 'clear_condition') as clear:
            self.run_pass(row)
            raise_item.assert_not_called()
            clear.assert_not_called()
        self.queue.runtime.ready = True
        self.assertEqual(self.items(), [item])
        self.conn.execute('UPDATE recipients SET opened_at=? WHERE relay_id=?',
                          (self.now(), relay.relay_id)).close()
        with (patch.object(queries, 'doorbell_off', side_effect=api_writer.WriterUnavailable('project_not_served')),
              patch.object(self.queue, 'run') as raise_item, patch.object(self.queue, 'clear_condition') as clear):
            self.run_pass(row)
            raise_item.assert_not_called()
            clear.assert_not_called()
        self.assertEqual(self.items(), [item])

    def test_store_wide_read_refusal_ends_pass(self):
        self.arrival()
        self.store.projects.add(Q)
        before = self.fixture.snapshot()
        real_read = self.store.read
        for reason in ('stopped', 'closed', 'store_held'):
            with self.subTest(reason=reason):
                fault = api_writer.WriterUnavailable(reason)

                def read(project, fn):
                    if project == P:
                        raise fault
                    return real_read(project, fn)

                with (patch.object(self.store, 'read', side_effect=read) as store_read,
                      patch.object(self.queue, 'open_condition_items',
                                   wraps=self.queue.open_condition_items) as queue_read,
                      patch.object(strings, 'report_diagnostic') as report):
                    with self.assertRaises(api_writer.WriterUnavailable) as raised:
                        self.run_pass()
                self.assertIs(raised.exception, fault)
                self.assertEqual([call.args[0] for call in store_read.call_args_list], [P])
                queue_read.assert_called_once_with(PRINCIPAL, P)
                report.assert_not_called()
                self.assertEqual(self.fixture.snapshot(), before)

    def test_default_queue_refuses_without_writing(self):
        self.arrival()
        default = component.QueueService(self.job_port, SimpleNamespace(ready=True), self.now)
        self.assertIs(default.enabled, kinds.ENABLED_TAGS)
        before = self.fixture.snapshot()
        with patch.object(strings, 'report_diagnostic') as report:
            self.run_pass(self.build(default))
        diagnostic, = report.call_args.args
        report.assert_called_once()
        self.assertEqual(str(diagnostic), 'kind_not_raisable')
        self.assertEqual(self.fixture.snapshot(), before)


class SchedulingTests(unittest.TestCase):
    def test_liveness_runs_as_its_row(self):
        driver = test_supervision.SupervisorTests()
        driver.setUp()
        self.addCleanup(driver.doCleanups)
        calls = []

        def queue_read(principal, project):
            calls.append((principal, project, driver.ms))
            if len(calls) > 2:
                raise RuntimeError('witness')
            return []

        queue = SimpleNamespace(open_condition_items=queue_read)
        store = SimpleNamespace(served_projects=lambda: (P,), read=lambda *args: [])
        row = supervision.ROW_BUILDERS['engine_liveness'](
            supervision.RowContext({}, None, 'off', store, queue))
        driver.supervisor.start((row,), {'platform'})
        driver.ticks_left = 6
        driver.threads[0].target()
        self.assertEqual(calls[:2], [(PRINCIPAL, P, 5000), (PRINCIPAL, P, 65000)])
        self.assertEqual(driver.waits, [60] * 7)
        beat, = driver.supervisor.status().workers
        self.assertEqual(beat.consecutive_raises, supervision.STALL_RAISES)
        driver.supervisor._check_workers(ServicePrincipal('supervision'))
        self.assertTrue(driver.supervisor.status().workers[0].stalled)


class ServiceTests(unittest.TestCase):
    setUp = test_api_service.ApiServiceTests.setUp

    def test_running_service_raises_with_only_doorbell_enabled_in_fixture(self):
        self.service.bridge_port = 0
        ticks = itertools.count(1_000_000)
        self.service.clock = lambda: next(ticks)
        with closing(store_layout.open_ledger(self.root, P)) as conn, conn:
            conn.execute(
                "INSERT INTO seat_sessions(id,seat_id,occupant_id,host,host_session_id,"
                "generation,signed_in_at,last_seen_at) SELECT 'session',seat_id,id,"
                "'codex','host-session',1,2,2 FROM seat_occupants WHERE seat_id='implementer'").close()
            conn.execute(
                "INSERT INTO relays(id,handle,project_id,kind,needs,subject,sender_special,"
                "created_at,body_sha256,meta_sha256,body_bytes,header_bytes)"
                " VALUES ('relay',1,?,'SITREP','none','Fixture','operator',1,?,?,0,0)",
                (P, 'a' * 64, 'b' * 64)).close()
            conn.execute(
                "INSERT INTO recipients(relay_id,seat_id,role)"
                " VALUES ('relay','implementer','to')").close()
        parts = api_platform.platform_components()
        console = next(part for part in parts if part.owner == 'console')
        factory = console.port_factory
        tag, = (row.enabled_in for row in kinds.RAISER_MATRIX
                if (row.kind, row.subkind, row.principal)
                == ('notice', 'doorbell_off', 'engine_liveness'))

        def enable_doorbell(context):
            port = factory(context)
            self.assertEqual(port.enabled, kinds.ENABLED_TAGS)
            self.assertNotIn(tag, port.enabled)
            port.enabled = port.enabled | {tag}
            return port

        self.service.components = tuple(replace(part, port_factory=enable_doorbell)
                                        if part is console else part for part in parts)
        waits = Queue()
        advance = threading.Semaphore(0)
        real_supervisor = supervision.Supervisor

        class DrivenSupervisor(real_supervisor):
            def __init__(self, **kwargs):
                super().__init__(**dict(kwargs, tick=self.tick))

            @staticmethod
            def tick(stop, seconds):
                if threading.current_thread().name != 'engine_liveness':
                    return stop.wait(seconds)
                waits.put(seconds)
                while not stop.is_set():
                    if advance.acquire(timeout=0.02):
                        return stop.is_set()
                return True

        with patch.object(supervision, 'Supervisor', DrivenSupervisor):
            self.service.start()
        self.assertEqual(waits.get(timeout=3), 60)
        queue = self.service._queue
        self.assertFalse(queue.runtime.ready)
        server = threading.Thread(target=self.service.serve_forever)
        server.start()
        self.addCleanup(server.join, 5)
        self.addCleanup(self.service.stop)
        deadline = time.monotonic() + 3
        while not queue.runtime.ready and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(queue.runtime.ready)
        test_api_service.wait_for_served(self.service, P)
        self.assertEqual(queue.open_condition_items(PRINCIPAL, P), [])
        advance.release()
        self.assertEqual(waits.get(timeout=3), 60)
        item, = queue.open_condition_items(PRINCIPAL, P)
        self.assertEqual((item.kind, item.subkind, item.condition_key),
                         ('notice', 'doorbell_off', {'seat_id': 'implementer', 'generation': 1}))
        with closing(store_layout.open_catalogue(self.root)) as conn:
            row = conn.execute('SELECT actor_address,state FROM queue_items WHERE item_id=?',
                               (item.item_id,)).fetchone()
        self.assertEqual(row, ('platform.implementer', 'pending'))
