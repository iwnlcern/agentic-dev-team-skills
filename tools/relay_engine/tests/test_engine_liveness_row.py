"""Exercise the supervised doorbell row with real predicate and queue records."""

from contextlib import closing
from dataclasses import replace
import itertools
import functools
import json
from queue import Queue
import sqlite3
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from relay_engine import (api_delivery, api_platform, api_service, api_writer, engine_liveness_row, queries,
                          store_layout, strings, submit, supervision)
from relay_engine.api_principals import ServicePrincipal
from relay_engine.operator_queue import component, ingest, kinds, liveness, records
from relay_engine.tests import (test_api_service, test_queue_ingest, test_queue_liveness, test_queue_records,
                               test_submit,
                               test_supervision)

P = test_submit.PROJECT
Q = test_submit.PROJECT_Q
SEAT = test_submit.IMPL
PRINCIPAL = ServicePrincipal('engine_liveness')
UNSERVED = 'eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee'


class ReadPort:
    def __init__(self, conn, catalogue=None):
        self.conn = conn
        self.catalogue = catalogue
        self.unserved = set()
        self.projects = {P}
        self.reads = []
        self.snapshots = 0

    def served_projects(self):
        self.snapshots += 1
        return frozenset(self.projects)

    def read(self, project, fn):
        self.reads.append(project)
        if project in self.unserved:
            raise api_writer.WriterUnavailable('project_not_served')
        return fn(self.conn)

    def read_catalogue(self, fn):
        # The doorbell pass reads Q inside this callback. LivenessTests patch the P9 pass
        # out; P9PassTests drive it.
        return fn(self.catalogue)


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
        self.store = ReadPort(self.conn, self.fixture.conn)
        p9 = patch.object(engine_liveness_row, '_p9_pass')
        p9.start()
        self.addCleanup(p9.stop)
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

    def foreign_arrival(self, relay_id, delivered_at, seat=SEAT):
        """A catalogue TO row for a seat of P from a source this engine does not serve: it is untaken."""
        self.store.unserved.add(UNSERVED)
        with self.fixture.conn:
            self.fixture.conn.execute(
                'INSERT INTO xproject_inbox (source_project_id, relay_id, receiver_project_id, seat_id,'
                " role, delivered_at) VALUES (?,?,?,?,'to',?)",
                (UNSERVED, relay_id, P, seat.seat_id, delivered_at)).close()

    def wanted(self, after_ms=900_001):
        return engine_liveness_row._read_wanted(self.store, P, self.now() + after_ms)

    def test_doorbell_takes_older_condition_once(self):
        row = self.build()
        foreign = 'f0000000-0000-4000-8000-000000000901'
        self.foreign_arrival(foreign, self.now() - 1000)
        local = self.arrival()
        self.run_pass(row)
        item, = self.items()
        [condition], complete = self.wanted()
        self.assertTrue(complete)
        self.assertEqual((condition.seat_id, condition.relay_id), (SEAT.seat_id, foreign))
        # The older, foreign condition settles; the newer, local one holds the same item.
        with self.conn:
            self.conn.execute(
                'INSERT INTO foreign_deliveries (relay_id, source_project_id, seat_id, opened_seen_at)'
                ' VALUES (?,?,?,?)', (foreign, UNSERVED, SEAT.seat_id, self.now())).close()
        self.run_pass(row)
        self.assertEqual(self.items(), [item])
        [condition], _ = self.wanted()
        self.assertEqual(condition.relay_id, local.relay_id)
        self.assertEqual(self.fixture.conn.execute('SELECT count(*) FROM queue_items').fetchone(), (1,))
        with self.conn:
            self.conn.execute('UPDATE recipients SET delivered_at=? WHERE relay_id=?',
                              (self.now(), local.relay_id)).close()
        self.run_pass(row)
        self.assertEqual(self.items(), [])
        self.assertEqual(self.wanted(), ([], True))

    def test_doorbell_foreign_outage_clears_nothing(self):
        row = self.build()
        self.foreign_arrival('f0000000-0000-4000-8000-000000000902', self.now() - 1000)
        self.run_pass(row)
        standing, = self.items()
        with self.conn:
            self.conn.execute(
                "INSERT INTO seat_sessions(id,seat_id,occupant_id,host,host_session_id,generation,"
                "signed_in_at,last_seen_at) VALUES ('planner-1',?,?,'codex','planner-host',1,?,?)",
                (test_submit.PLANNER.seat_id, f'o-{test_submit.PLANNER.seat_id}', self.now(),
                 self.now())).close()
        self.submit(test_submit.draft(kind='SITREP', to=test_submit.PLANNER.address, needs='none'))
        real_read = self.store.read

        def read(project, fn):
            if project == UNSERVED:
                raise api_writer.WriterUnavailable('stopped')
            return real_read(project, fn)

        with patch.object(self.store, 'read', side_effect=read), \
                patch.object(strings, 'report_diagnostic') as report:
            self.assertEqual(self.wanted()[1], False)
            self.run_pass(row)
        report.assert_not_called()
        items = {item.condition_key['seat_id']: item for item in self.items()}
        self.assertEqual(set(items), {SEAT.seat_id, test_submit.PLANNER.seat_id})
        self.assertEqual(items[SEAT.seat_id], standing)

    def test_doorbell_survives_a_raising_sink(self):
        local = self.arrival()
        with patch.object(queries, 'foreign_doorbell_off', side_effect=RuntimeError('walk fails')), \
                patch.object(strings, 'report_diagnostic', side_effect=RuntimeError('sink fails')) as report:
            wanted, complete = self.wanted()
        report.assert_called_once()
        self.assertFalse(complete)
        self.assertEqual([row.relay_id for row in wanted], [local.relay_id])

    def test_doorbell_catalogue_refusal_keeps_local(self):
        row = self.build()
        self.foreign_arrival('f0000000-0000-4000-8000-000000000903', self.now() - 1000)
        self.run_pass(row)
        standing, = self.items()
        with self.conn:
            self.conn.execute(
                "INSERT INTO seat_sessions(id,seat_id,occupant_id,host,host_session_id,generation,"
                "signed_in_at,last_seen_at) VALUES ('planner-2',?,?,'codex','planner-host-2',1,?,?)",
                (test_submit.PLANNER.seat_id, f'o-{test_submit.PLANNER.seat_id}', self.now(),
                 self.now())).close()
        self.submit(test_submit.draft(kind='SITREP', to=test_submit.PLANNER.address, needs='none'))
        with patch.object(self.store, 'read_catalogue',
                          side_effect=api_writer.WriterUnavailable('catalogue_faulted')):
            self.run_pass(row)
        items = {item.condition_key['seat_id']: item for item in self.items()}
        self.assertEqual(set(items), {SEAT.seat_id, test_submit.PLANNER.seat_id})
        self.assertEqual(items[SEAT.seat_id], standing)

    def test_queue_without_doorbell_tag_refuses_without_writing(self):
        self.arrival()
        disabled = component.QueueService(self.job_port, SimpleNamespace(ready=True), self.now,
                                          enabled=kinds.ENABLED_TAGS - {'pr5'})
        before = self.fixture.snapshot()
        with patch.object(strings, 'report_diagnostic') as report:
            self.run_pass(self.build(disabled))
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
        # The doorbell read answers no condition from a complete walk; P9 finds no evidence in it.
        store = SimpleNamespace(served_projects=lambda: (P,), read=lambda *args: ([], [], True),
                                read_catalogue=lambda fn: fn(None))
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


QS_ORCH = submit.SeatRef('seat-q-orch', 'v3.orchestrator-planner@q', 'orchestrator-planner', 'tq', Q)
QS_IMPL = submit.SeatRef('seat-q-impl', 'v3.implementer@q', 'implementer', 'tq', Q)
P_ORCH2 = 'seat-p-orch-2'
MINUTE = 60_000


class FilePort:
    """The store seam over Console's file-backed fixture: ordinary reads, one writer job."""

    def __init__(self, fixture):
        self.f = fixture
        self.projects = {P, Q}
        self.jobs = []
        self.reads = []

    def served_projects(self):
        return frozenset(self.projects)

    def read_catalogue(self, fn):
        self.f.catalogue.commit()
        return fn(self.f.catalogue)

    def read(self, project, fn):
        self.reads.append(project)
        if project not in self.projects:
            raise api_writer.WriterUnavailable('project_not_served')
        with closing(sqlite3.connect(self.f.path.as_uri() + '?mode=ro', uri=True)) as conn:
            return fn(conn)

    def ledger_file(self, project):
        return f'{self.f.path}#{project}'

    def submit(self, project, job):
        if project not in self.projects:
            raise api_writer.WriterUnavailable('project_not_served')
        self.jobs.append(project)
        conn = self.f.ledger
        conn.commit()
        conn.execute('BEGIN IMMEDIATE').close()
        try:
            outcome = job.run(conn)
        except BaseException:
            conn.rollback()
            raise
        if outcome.commit:
            conn.commit()
        else:
            conn.rollback()
        return outcome


class P9PassTests(unittest.TestCase):
    def setUp(self):
        self.f = test_queue_ingest.QueueFixture(self)
        self.f.ledger.execute('PRAGMA journal_mode=WAL').close()
        ledger = self.f.ledger
        ledger.execute("INSERT INTO team_instances (id, project_id, name, level, opened_at, opened_by)"
                       " VALUES ('tq', ?, 'v3', 'pair', 1, 'operator')", (Q,)).close()
        for seat in (QS_ORCH, QS_IMPL):
            ledger.execute("INSERT INTO seats (id, team_instance_id, role, state)"
                           " VALUES (?, 'tq', ?, 'occupied')", (seat.seat_id, seat.role)).close()
            ledger.execute("INSERT INTO seat_occupants (id, seat_id, key_id, key_verifier, issued_at)"
                           " VALUES (?, ?, ?, 'v', 1)", ('o-' + seat.seat_id, seat.seat_id,
                                                        'k-' + seat.seat_id)).close()
        ledger.commit()
        self.store = FilePort(self.f)
        self.sequence = 0
        self.start = self.f.clock

    # Fixture actions.

    def row(self):
        return supervision.ROW_BUILDERS['engine_liveness'](
            supervision.RowContext({}, None, 'off', self.store, None))

    def tick(self, minutes, row=None):
        spec, = (self.row() if row is None else row).specs
        spec.run_pass(self.start + minutes * MINUTE)

    def local(self, *, to=None, sender=None, needs='act', at=None, parent=None):
        to = self.f.sender if to is None else to
        sender = self.f.other if sender is None else sender
        self.sequence += 1
        seats = {seat.address: seat for seat in (
            *test_submit.SEATS.values(), QS_ORCH, QS_IMPL, self.f.foreign)}
        directory = test_submit.FakeDirectory()
        directory.resolve = lambda address, origin: replace(seats[address], project_id=origin.project_id) \
            if seats[address].project_id == origin.project_id else seats[address]
        state = (replace(test_submit.GIT_STATE, repository_id='repo-q')
                 if sender.project_id == Q else test_submit.GIT_STATE)
        context = submit.SubmitContext(sender, state, lambda: self.start if at is None else at,
                                       directory, submission_key=f'p9-{self.sequence}')
        relay = submit.submit(self.f.ledger, context, test_submit.draft(
            to=to.address, needs=needs, parent=parent,
            bundle=None if parent else f'p9-work-{self.sequence}'))
        self.f.ledger.commit()
        return relay

    def open_relay(self, relay, seat):
        self.f.ledger.execute('UPDATE recipients SET opened_at=? WHERE relay_id=? AND seat_id=?',
                              (self.start, relay.relay_id, seat.seat_id)).close()
        self.f.ledger.commit()

    def activity(self, seat, minutes):
        queries.note_activity(self.f.ledger, seat.seat_id, self.start + minutes * MINUTE)
        self.f.ledger.commit()

    def foreign_work(self, *, at=None, opened=False, inbox=True):
        """P's must-act relay delivered to Q's seat, with Q's inbox row."""
        at = self.start if at is None else at
        relay = self.local(to=self.f.sender, at=at)
        self.open_relay(relay, self.f.sender)
        conn = self.f.ledger
        digest, = conn.execute('SELECT body_sha256 FROM relays WHERE id=?', (relay.relay_id,)).fetchone()
        conn.execute("INSERT INTO xproject_transfers VALUES (?, ?, ?, 'delivered', NULL, ?, ?, ?)",
                     (relay.relay_id, Q, digest, at, at, relay.handle)).close()
        conn.execute("INSERT INTO xproject_recipients VALUES (?, ?, ?, ?, 'to', ?)",
                     (relay.relay_id, Q, self.f.foreign.seat_id, self.f.foreign.address,
                      at if opened else None)).close()
        conn.execute("INSERT INTO xproject_deliveries VALUES (?, ?, ?, ?)",
                     (relay.relay_id, Q, digest, at)).close()
        conn.commit()
        if inbox:
            self.inbox(relay.relay_id, at)
        return relay

    def inbox(self, relay_id, at=None):
        self.f.catalogue.execute(
            "INSERT INTO xproject_inbox (source_project_id, relay_id, receiver_project_id,"
            " seat_id, role, delivered_at) VALUES (?, ?, ?, ?, 'to', ?)",
            (P, relay_id, Q, self.f.foreign.seat_id, self.start if at is None else at)).close()
        self.f.catalogue.commit()

    def second_orchestrator(self):
        conn = self.f.ledger
        conn.execute("INSERT INTO team_instances (id, project_id, name, level, opened_at, opened_by)"
                     " VALUES ('tp2', ?, 'v3-second', 'pair', 1, 'operator')", (P,)).close()
        conn.execute("INSERT INTO seats (id, team_instance_id, role, state)"
                     " VALUES (?, 'tp2', 'orchestrator-planner', 'occupied')", (P_ORCH2,)).close()
        conn.commit()

    def stand_down(self, seat_id):
        self.f.ledger.execute("UPDATE seats SET state='stood-down' WHERE id=?", (seat_id,)).close()
        self.f.ledger.commit()

    # Observations.

    def notices(self, project=P):
        conn = self.f.ledger
        conn.commit()
        rows = conn.execute(
            "SELECT r.id, r.subject, r.bundle_id FROM relays r WHERE r.project_id=?"
            " AND r.sender_special='system' AND r.subject LIKE 'Liveness:%' ORDER BY r.handle",
            (project,)).fetchall()
        return [(rid, subject, bundle, tuple(seat for seat, in conn.execute(
            "SELECT seat_id FROM recipients WHERE relay_id=? AND role='to' ORDER BY seat_id",
            (rid,)))) for rid, subject, bundle in rows]

    def open_rows(self, project=P):
        self.f.ledger.commit()
        return queries.open_liveness_notices(self.f.ledger, project)

    def all_rows(self, project=P):
        return self.f.ledger.execute(
            'SELECT condition_key, notice_relay_id, cleared_at FROM liveness_notices'
            ' WHERE project_id=? ORDER BY filed_at, condition_key', (project,)).fetchall()

    def key(self, rule, relay=None, seat=None):
        seat = self.f.sender.seat_id if seat is None else seat
        return f'unopened:{relay.relay_id}:{seat}' if rule == 'unopened' else f'idle:{seat}'

    # Behaviours through the worker path.

    def test_p9_unopened_files_one_notice(self):
        relay = self.local(needs='act')
        self.tick(14)
        self.assertEqual(self.notices(), [])
        self.tick(16)
        notice, = self.notices()
        self.assertEqual(notice[3], (test_submit.ORCH.seat_id,))
        self.assertIn('has not opened relay', notice[1])
        self.assertEqual(self.open_rows(), ((self.key('unopened', relay), self.f.sender.seat_id, None),))
        with patch.object(submit, 'file_liveness_notice', wraps=submit.file_liveness_notice) as filer, \
             patch.object(strings, 'report_diagnostic') as report:
            self.tick(17)
        filer.assert_not_called()
        report.assert_not_called()
        self.assertEqual(len(self.notices()), 1)

    def test_p9_idle_one_notice_per_condition(self):
        # A foreign relay admitted long ago, delivered late: it becomes visible past the threshold.
        relay = self.local(to=self.f.foreign, sender=QS_ORCH, needs='act')
        self.open_relay(relay, self.f.foreign)
        # Admitted after the seat's current newest relay, so the idle flag names a new relay.
        late = self.foreign_work(at=self.start + MINUTE, opened=True, inbox=False)
        seat = self.f.foreign
        about = lambda: [n for n in self.notices(Q) if seat.address in n[1]]
        self.tick(61)
        first, = about()
        self.assertIn('no activity for 61 minutes', first[1])
        self.tick(61)
        self.inbox(late.relay_id, self.start + 61 * MINUTE)
        seen = []
        real = liveness.p9_flags

        @functools.wraps(real)
        def spy(*args, **kwargs):
            result = real(*args, **kwargs)
            seen.extend(flag.relay_id for flag in result.flags
                        if args[2] == Q and flag.rule == 'idle' and flag.seat_id == seat.seat_id)
            return result

        with patch.object(liveness, 'p9_flags', spy):
            self.tick(62)
        # The flag now names the late relay, and the key stays one per seat.
        self.assertEqual(seen, [late.relay_id])
        self.tick(62)
        self.assertEqual(about(), [first])
        self.activity(seat, 62)
        self.tick(63)
        self.assertEqual(about(), [first])
        self.assertNotIn(f'idle:{seat.seat_id}', [key for key, _, _ in self.open_rows(Q)])
        self.assertEqual([cleared is not None for key, _, cleared in self.all_rows(Q)
                          if key == f'idle:{seat.seat_id}'], [True])
        self.tick(123)
        self.assertEqual(len(about()), 2)
        self.assertIn(f'idle:{seat.seat_id}', [key for key, _, _ in self.open_rows(Q)])

    def test_p9_idle_minutes_are_idle_time(self):
        relay = self.local(needs='act', at=self.start - 119 * MINUTE)
        self.open_relay(relay, self.f.sender)
        self.activity(self.f.sender, 0)
        self.tick(61)
        notice, = self.notices()
        self.assertIn('no activity for 61 minutes', notice[1])
        self.assertNotIn('180 minutes', notice[1])

    def test_p9_foreign_relay_named_with_origin(self):
        foreign = self.foreign_work(opened=True)
        while True:
            local = self.local(to=QS_IMPL, sender=QS_ORCH, needs='act')
            if local.handle >= foreign.handle:
                break
        self.assertEqual(local.handle, foreign.handle)
        self.open_relay(local, QS_IMPL)
        self.tick(61)
        by_seat = {subject.split(' has ')[0]: (subject, bundle, rid) for rid, subject, bundle, _
                   in self.notices(Q)}
        foreign_subject, foreign_bundle, foreign_id = by_seat['Liveness: ' + self.f.foreign.address]
        local_subject, local_bundle, _ = by_seat['Liveness: ' + QS_IMPL.address]
        self.assertTrue(foreign_subject.endswith(f'its newest is relay #{foreign.handle} of project p.'))
        self.assertTrue(local_subject.endswith(f'its newest is relay #{local.handle}.'))
        self.assertEqual(self.f.ledger.execute(
            "SELECT count(*) FROM edges WHERE from_relay_id=? AND kind='parent'",
            (foreign_id,)).fetchone(), (0,))
        self.assertNotEqual(foreign_bundle, local_bundle)
        self.assertEqual(self.f.ledger.execute(
            'SELECT name FROM bundles WHERE id=?', (foreign_bundle,)).fetchone(), ('@liveness',))

    def test_p9_local_parent_trusted(self):
        relay = self.local(needs='act')
        before = self.f.ledger.execute(
            'SELECT seat_id, answered_by FROM recipients WHERE relay_id=? ORDER BY seat_id',
            (relay.relay_id,)).fetchall()
        self.tick(16)
        notice, = self.notices()
        self.assertEqual(notice[2], self.f.ledger.execute(
            'SELECT bundle_id FROM relays WHERE id=?', (relay.relay_id,)).fetchone()[0])
        self.assertEqual(self.f.ledger.execute(
            "SELECT target_relay_id FROM edges WHERE from_relay_id=? AND kind='parent'",
            (notice[0],)).fetchall(), [(relay.relay_id,)])
        self.assertEqual(self.f.ledger.execute(
            'SELECT seat_id, answered_by FROM recipients WHERE relay_id=? ORDER BY seat_id',
            (relay.relay_id,)).fetchall(), before)

    def test_p9_foreign_unopened_on_sender(self):
        relay = self.foreign_work()
        foreign_key = f'unopened:{relay.relay_id}:{self.f.foreign.address}'
        question = self.f.admit(sender=self.f.foreign)
        rows = queries.operator_questions(self.f.ledger, Q, 0, 100)
        ingest.ingest_questions(self.f.catalogue, rows, Q,
                                records.read_cursor(self.f.catalogue, Q, 'question'),
                                check_rewind=False, now_ms=self.f.clock)
        self.f.catalogue.commit()
        self.tick(16)
        self.assertNotIn(foreign_key, [key for key, _, _ in self.open_rows()])
        self.f.catalogue.execute("UPDATE queue_items SET state='withdrawn' WHERE source_relay_id=?",
                                 (question.relay_id,)).close()
        self.f.catalogue.commit()
        self.tick(17)
        self.assertIn((foreign_key, None, self.f.foreign.address), self.open_rows())
        subject = next(s for _, s, _, _ in self.notices() if self.f.foreign.address in s)
        self.assertTrue(subject.startswith(f'Liveness: {self.f.foreign.address} has not opened'
                                           f' relay #{relay.handle} for'))

    def test_p9_no_orchestrator_defers(self):
        self.stand_down(test_submit.ORCH.seat_id)
        relay = self.local(needs='act')
        with patch.object(submit, 'file_liveness_notice', wraps=submit.file_liveness_notice) as filer, \
             patch.object(strings, 'report_diagnostic') as report:
            self.tick(16)
        filer.assert_not_called()
        report.assert_not_called()
        self.assertEqual((self.notices(), self.all_rows()), ([], []))
        self.f.ledger.execute("UPDATE seats SET state='occupied' WHERE id=?",
                              (test_submit.ORCH.seat_id,)).close()
        self.f.ledger.commit()
        self.tick(17)
        self.tick(18)
        self.assertEqual(len(self.notices()), 1)
        self.assertEqual(self.open_rows(), ((self.key('unopened', relay), self.f.sender.seat_id, None),))

    def test_p9_orchestrator_idle_goes_to_others(self):
        orch = test_submit.ORCH
        relay = self.local(to=orch, needs='act')
        self.open_relay(relay, orch)
        self.tick(61)
        self.assertEqual(self.notices(), [])
        self.assertEqual(self.all_rows(), [])
        self.second_orchestrator()
        self.tick(62)
        notice, = self.notices()
        self.assertEqual(notice[3], (P_ORCH2,))
        self.assertEqual(self.open_rows(), ((f'idle:{orch.seat_id}', orch.seat_id, None),))

    def test_p9_survives_restart(self):
        self.local(needs='act')
        self.tick(16, self.row())
        with patch.object(submit, 'file_liveness_notice', wraps=submit.file_liveness_notice) as filer, \
             patch.object(strings, 'report_diagnostic') as report:
            self.tick(17, self.row())
        filer.assert_not_called()
        report.assert_not_called()
        self.assertEqual(len(self.notices()), 1)

    def test_p9_unavailable_changes_nothing(self):
        relay = self.local(needs='act')
        self.tick(16)
        filed = self.all_rows()
        self.assertEqual(len(filed), 1)
        self.open_relay(relay, self.f.sender)
        later = self.local(to=self.f.other, sender=self.f.sender, needs='act')
        faults = {
            'catalogue': patch.object(liveness, '_catalogue_inputs',
                                      side_effect=sqlite3.OperationalError('catalogue fault')),
            'ledger': patch.object(queries, 'liveness_flags',
                                   side_effect=sqlite3.OperationalError('ledger fault')),
        }
        for name, fault in faults.items():
            with self.subTest(fault=name), fault:
                self.tick(40)
                self.assertEqual(self.all_rows(), filed)
                self.assertEqual(len(self.notices()), 1)
        # The same worker on a complete tick clears the stale row and files the new condition.
        self.tick(40)
        keys = [key for key, _, _ in self.open_rows()]
        self.assertEqual(keys, [self.key('unopened', later, self.f.other.seat_id)])
        self.assertEqual(len(self.notices()), 2)

    def test_p9_incomplete_seat_holds(self):
        self.foreign_work()
        self.f.ledger.execute('UPDATE recipients SET opened_at=? WHERE seat_id=?',
                              (self.start, self.f.sender.seat_id)).close()
        self.f.ledger.commit()
        complete = self.local(to=QS_IMPL, sender=QS_ORCH, needs='act')
        self.open_relay(complete, QS_IMPL)
        idle_key = f'idle:{self.f.foreign.seat_id}'
        self.tick(61)
        self.assertIn(idle_key, [key for key, _, _ in self.open_rows(Q)])
        filed = len(self.notices(Q))
        with patch.object(self.store, 'read', side_effect=self._lose(P)):
            self.tick(62)
        self.assertIn(idle_key, [key for key, _, _ in self.open_rows(Q)])
        # The complete seat in the same project still clears on the same tick.
        self.activity(QS_IMPL, 62)
        with patch.object(self.store, 'read', side_effect=self._lose(P)):
            self.tick(63)
        keys = [key for key, _, _ in self.open_rows(Q)]
        self.assertIn(idle_key, keys)
        self.assertNotIn(f'idle:{QS_IMPL.seat_id}', keys)
        self.tick(64)
        self.assertEqual(len(self.notices(Q)), filed)
        self.activity(self.f.foreign, 64)
        self.tick(65)
        self.assertNotIn(idle_key, [key for key, _, _ in self.open_rows(Q)])
        self.tick(126)
        self.assertIn(idle_key, [key for key, _, _ in self.open_rows(Q)])
        self.assertEqual(len([n for n in self.notices(Q) if self.f.foreign.address in n[1]]), 2)
        self.assertEqual(len(self.notices(Q)), filed + 2)

    def _lose(self, source):
        """Refuse only the source-confirmation reads of one source project."""
        real_read = FilePort.read.__get__(self.store)
        depth = {'n': 0}

        def read(project, fn):
            depth['n'] += 1
            try:
                # The first read of a tick is the receiving ledger; later reads confirm sources.
                if project == source and depth['n'] > 1:
                    raise api_writer.WriterUnavailable('project_not_served')
                return real_read(project, fn)
            finally:
                depth['n'] -= 1
        return read

    def test_p9_lost_newer_candidate_no_false_idle(self):
        # Case 1: the worker's own rule. A result that names an idle flag for a seat it also
        # marks incomplete files nothing for that seat; a complete seat in the same tick files.
        held_seat, complete_seat = self.f.sender, self.f.other
        for seat, sender in ((held_seat, self.f.other), (complete_seat, self.f.sender)):
            relay = self.local(to=seat, sender=sender, needs='act')
            self.open_relay(relay, seat)
        real = liveness.p9_flags

        @functools.wraps(real)
        def incomplete_result(*args, **kwargs):
            result = real(*args, **kwargs)
            if args[2] != P:
                return result
            idle = {flag.seat_id for flag in result.flags if flag.rule == 'idle'}
            self.assertEqual(idle, {held_seat.seat_id, complete_seat.seat_id})
            return liveness.P9Result(result.flags, frozenset({held_seat.seat_id}))

        with patch.object(liveness, 'p9_flags', incomplete_result), \
             patch.object(submit, 'file_liveness_notice', wraps=submit.file_liveness_notice) as filer:
            self.tick(61)
        self.assertEqual([call.args[2].key for call in filer.call_args_list],
                         [f'idle:{complete_seat.seat_id}'])
        self.assertEqual([key for key, _, _ in self.open_rows()], [f'idle:{complete_seat.seat_id}'])
        self._lost_newer_from_console()

    def _lost_newer_from_console(self):
        # Case 2: Console's own exclusion, end to end with a lost source.
        older = self.local(to=self.f.foreign, sender=QS_ORCH, needs='act',
                           at=self.start - 120 * MINUTE)
        self.open_relay(older, self.f.foreign)
        self.foreign_work(at=self.start + 30 * MINUTE)
        with patch.object(self.store, 'read', side_effect=self._lose(P)):
            self.tick(61)
        self.assertNotIn(f'idle:{self.f.foreign.seat_id}', [key for key, _, _ in self.open_rows(Q)])
        self.assertEqual([s for _, s, _, _ in self.notices(Q) if self.f.foreign.address in s], [])
        # Control: with the source readable the newer candidate is recent, so still no idle notice,
        # and once it ages the seat files its one idle notice.
        self.tick(85)
        self.assertNotIn(f'idle:{self.f.foreign.seat_id}', [key for key, _, _ in self.open_rows(Q)])
        self.tick(151)
        self.assertIn(f'idle:{self.f.foreign.seat_id}', [key for key, _, _ in self.open_rows(Q)])

    def test_p9_bound_clipping_holds(self):
        old = self.foreign_work(at=self.start, opened=True)
        complete = self.local(to=QS_IMPL, sender=QS_ORCH, needs='act')
        self.open_relay(complete, QS_IMPL)
        self.tick(61)
        idle_key = f'idle:{self.f.foreign.seat_id}'
        self.assertIn(idle_key, [key for key, _, _ in self.open_rows(Q)])
        # The witness: a more recently admitted eligible relay sits earlier in inbox order
        # than the older eligible relay, which was delivered late, and more rows than the
        # bound follow, none of them must-act or open; the bounded scan never reaches the
        # recent relay, so it cannot certify the older one as newest.
        recent = self.foreign_work(at=self.start + 61 * MINUTE, opened=True, inbox=False)
        self.f.catalogue.execute('DELETE FROM xproject_inbox WHERE relay_id=?', (old.relay_id,)).close()
        self.inbox(recent.relay_id, self.start + 61 * MINUTE)
        self.inbox(old.relay_id, self.start + 62 * MINUTE)
        for i in range(queries.IDLE_FOREIGN_CANDIDATES - 1):
            self.inbox(f'already-stale-{i}', self.start + 62 * MINUTE)
        filed = len(self.notices(Q))
        rows = [r for r in self.all_rows(Q) if r[0] == idle_key]
        for minute in (62, 63, 64):
            self.tick(minute)
            self.assertEqual([r for r in self.all_rows(Q) if r[0] == idle_key], rows)
        # The complete seat in the same project files and clears normally.
        self.activity(QS_IMPL, 64)
        self.tick(65)
        self.assertNotIn(f'idle:{QS_IMPL.seat_id}', [key for key, _, _ in self.open_rows(Q)])
        self.assertEqual(len(self.notices(Q)), filed)
        self.tick(126)
        self.assertIn(f'idle:{QS_IMPL.seat_id}', [key for key, _, _ in self.open_rows(Q)])
        self.assertEqual([r for r in self.all_rows(Q) if r[0] == idle_key], rows)

    def test_p9_stopped_project_left_alone(self):
        relay = self.local(needs='act')
        self.tick(16)
        filed = self.all_rows()
        self.assertEqual(len(filed), 1)
        self.open_relay(relay, self.f.sender)
        self.store.projects = {Q}
        self.store.reads.clear()
        self.store.jobs.clear()
        self.tick(30)
        self.assertNotIn(P, self.store.reads)
        self.assertNotIn(P, self.store.jobs)
        self.assertEqual(self.all_rows(), filed)
        # Comparison: once served, the same worker clears the row on its next tick.
        self.store.projects = {P, Q}
        self.tick(31)
        self.assertEqual(self.open_rows(), ())

    def test_p9_never_the_operator(self):
        before = self.f.snapshot()
        relay = self.local(needs='act')
        self.tick(16)
        self.open_relay(relay, self.f.sender)
        self.tick(61)
        self.activity(self.f.sender, 61)
        self.tick(62)
        self.assertEqual(len(self.notices()), 2)
        self.assertEqual(self.f.snapshot(), before)
        self.assertEqual(self.f.ledger.execute(
            "SELECT count(*) FROM recipients r JOIN relays x ON x.id=r.relay_id"
            " WHERE x.sender_special='system' AND r.special IS NOT NULL").fetchone(), (0,))

    def test_p9_notice_never_flags(self):
        self.local(needs='act')
        self.tick(16)
        notice, = self.notices()
        self.tick(16 + 200)
        flagged = [key for key, _, _ in self.open_rows()]
        self.assertFalse(any(notice[0] in key for key in flagged))
        self.assertEqual(len([n for n in self.notices() if 'has not opened' in n[1]]), 1)
        self.assertEqual(sum(1 for key in flagged if key.startswith('idle:' + test_submit.ORCH.seat_id)), 0)

    # Dependency behaviours, rerun here against the landed code.

    def test_p9_duplicate_rows_rejected(self):
        conn = self.f.ledger
        relay = self.local(needs='act')
        self.tick(16)
        key, = [key for key, _, _ in self.open_rows()]
        with self.subTest(rule='unopened'):
            with self.assertRaisesRegex(sqlite3.IntegrityError, 'UNIQUE'):
                conn.execute("INSERT INTO liveness_notices (project_id, rule, condition_key, seat_id,"
                             " notice_relay_id, filed_at) VALUES (?, 'unopened', ?, ?, ?, 1)",
                             (P, key, self.f.sender.seat_id, relay.relay_id))
            conn.rollback()
            first = self.notices()[0][0]
            self.open_relay(relay, self.f.sender)
            self.tick(17)
            self.assertEqual(self.open_rows(), ())
            conn.execute("UPDATE recipients SET opened_at=NULL WHERE relay_id=?", (relay.relay_id,)).close()
            conn.commit()
            self.tick(18)
            self.assertEqual([k for k, _, _ in self.open_rows()], [key])
            self.assertNotEqual(self.notices()[-1][0], first)
        with self.subTest(rule='idle'):
            self.open_relay(relay, self.f.sender)
            self.tick(61)
            idle_key = self.key('idle')
            self.assertEqual([k for k, _, _ in self.open_rows()], [idle_key])
            with self.assertRaisesRegex(sqlite3.IntegrityError, 'UNIQUE'):
                conn.execute("INSERT INTO liveness_notices (project_id, rule, condition_key, seat_id,"
                             " notice_relay_id, filed_at) VALUES (?, 'idle', ?, ?, ?, 1)",
                             (P, idle_key, self.f.sender.seat_id, relay.relay_id))
            conn.rollback()
            filed = len(self.notices())
            self.activity(self.f.sender, 61)
            self.tick(62)
            self.assertEqual(self.open_rows(), ())
            self.tick(122)
            self.assertEqual([k for k, _, _ in self.open_rows()], [idle_key])
            self.assertEqual(len(self.notices()), filed + 1)
            self.assertEqual([k for k, _, c in self.all_rows() if k == idle_key and c is not None],
                             [idle_key])

    def test_p9_seat_reference_check(self):
        relay = self.local(needs='act')
        conn = self.f.ledger
        for seat, address in ((self.f.sender.seat_id, self.f.foreign.address), (None, None)):
            with self.subTest(seat=seat), self.assertRaisesRegex(sqlite3.IntegrityError, 'CHECK'):
                conn.execute("INSERT INTO liveness_notices (project_id, rule, condition_key, seat_id,"
                             " foreign_address, notice_relay_id, filed_at)"
                             " VALUES (?, 'idle', 'idle:x', ?, ?, ?, 1)", (P, seat, address, relay.relay_id))
            conn.rollback()

    def test_p9_filer_rolls_back_whole(self):
        faulted = self.local(needs='act')
        healthy = self.local(to=self.f.other, sender=self.f.sender, needs='act')
        self.local(to=QS_IMPL, sender=QS_ORCH, needs='act')
        before_q = self.notices(Q)
        self.f.ledger.execute(
            "CREATE TEMP TRIGGER fault BEFORE INSERT ON liveness_notices"
            " WHEN NEW.condition_key = 'unopened:%s:%s'"
            " BEGIN SELECT RAISE(ABORT, 'injected notice failure'); END"
            % (faulted.relay_id, self.f.sender.seat_id)).close()
        self.f.ledger.commit()
        with patch.object(strings, 'report_diagnostic') as report:
            self.store.projects = {P}
            self.tick(16)
        self.assertIn('injected notice failure', str(report.call_args.args[0]))
        # The faulted condition left no relay and no row; the healthy one in the same job filed.
        self.assertEqual([key for key, _, _ in self.open_rows()],
                         [self.key('unopened', healthy, self.f.other.seat_id)])
        self.assertEqual(len(self.notices()), 1)
        self.assertEqual(self.f.ledger.execute(
            "SELECT count(*) FROM relays r WHERE r.sender_special='system' AND NOT EXISTS"
            " (SELECT 1 FROM liveness_notices n WHERE n.notice_relay_id = r.id)").fetchone(), (0,))
        self.assertEqual(self.notices(Q), before_q)
        self.f.ledger.execute('DROP TRIGGER temp.fault').close()
        self.f.ledger.commit()
        self.store.projects = {P, Q}
        self.tick(17)
        self.assertEqual(len(self.notices()), 2)
        self.assertEqual(len(self.notices(Q)), 1)

    def test_p9_reserved_bundle_distinct(self):
        ordinary = self.local(to=QS_IMPL, sender=QS_ORCH, needs='none')
        self.f.ledger.execute("UPDATE bundles SET name='liveness' WHERE id=(SELECT bundle_id FROM relays"
                              " WHERE id=?)", (ordinary.relay_id,)).close()
        self.f.ledger.commit()
        ordinary_bundle, = self.f.ledger.execute('SELECT bundle_id FROM relays WHERE id=?',
                                                 (ordinary.relay_id,)).fetchone()
        self.foreign_work(opened=True)
        self.tick(61)
        notice = next(n for n in self.notices(Q) if self.f.foreign.address in n[1])
        self.assertNotEqual(notice[2], ordinary_bundle)
        self.assertEqual(self.f.ledger.execute('SELECT name FROM bundles WHERE id=?',
                                               (notice[2],)).fetchone(), ('@liveness',))


class P9LivePathTests(unittest.TestCase):
    """Live-path witness: the service's own writer, with its owner and store arm bound, two served
    ledgers, a foreign source and no stubbed opener."""

    setUp = test_api_service.ApiServiceTests.setUp
    _second_routed_project = test_api_service.ApiServiceTests._second_routed_project

    def test_p9_live_path_one_notice(self):
        t0 = 1_700_000_000_000
        q, _ = self._second_routed_project()
        with closing(store_layout.open_ledger(self.root, q)) as conn, conn:
            conn.execute("INSERT INTO seats(id,team_instance_id,role,state)"
                         " VALUES ('q-orch','team','orchestrator-planner','occupied')").close()
        planner = submit.SeatRef('planner', 'platform.planner', 'planner', 'team', P)
        implementer = submit.SeatRef('implementer', 'platform.implementer', 'implementer', 'team', P)
        directory = test_submit.FakeDirectory()
        directory.resolve = lambda address, origin: implementer
        with closing(store_layout.open_ledger(self.root, P)) as conn:
            conn.execute('PRAGMA foreign_keys=ON').close()
            relay = submit.submit(conn, submit.SubmitContext(
                planner, None, lambda: t0, directory, submission_key='p9-live'),
                test_submit.draft(to='platform.implementer', needs='act', bundle='p9-live'))
            digest, = conn.execute('SELECT body_sha256 FROM relays WHERE id=?',
                                   (relay.relay_id,)).fetchone()
            conn.execute('UPDATE recipients SET opened_at=? WHERE relay_id=?', (t0, relay.relay_id)).close()
            queries.note_activity(conn, 'implementer', t0 + 61 * MINUTE)
            conn.execute("INSERT INTO xproject_transfers VALUES (?, ?, ?, 'delivered', NULL, ?, ?, ?)",
                         (relay.relay_id, q, digest, t0, t0, relay.handle)).close()
            conn.execute("INSERT INTO xproject_recipients VALUES (?, ?, 'second-seat',"
                         " 'second.planner@z-second', 'to', ?)", (relay.relay_id, q, t0)).close()
            conn.execute("INSERT INTO xproject_deliveries VALUES (?, ?, ?, ?)",
                         (relay.relay_id, q, digest, t0)).close()
            conn.commit()
        with closing(store_layout.open_catalogue(self.root)) as conn, conn:
            conn.execute("INSERT INTO xproject_inbox (source_project_id, relay_id, receiver_project_id,"
                         " seat_id, role, delivered_at) VALUES (?, ?, ?, 'second-seat', 'to', ?)",
                         (P, relay.relay_id, q, t0)).close()

        # Keep the service's own liveness worker idle; drive one tick on the store it was given.
        stores = []
        real_builder = supervision.ROW_BUILDERS['engine_liveness']

        def capture(context):
            stores.append(context.store)
            return supervision.RowOutput(())

        self.service.bridge_port = 0
        with patch.dict(supervision.ROW_BUILDERS, {'engine_liveness': capture}):
            self.service.start()
        server = threading.Thread(target=self.service.serve_forever)
        server.start()
        self.addCleanup(server.join, 5)
        self.addCleanup(self.service.stop)
        test_api_service.wait_for_served(self.service, P)
        test_api_service.wait_for_served(self.service, q)
        store, = stores
        self.assertIs(self.service.writer._epoch, self.service._foreground)
        self.assertIsNotNone(self.service.writer._store_guard)
        spec, = real_builder(supervision.RowContext({}, None, 'off', store, None)).specs
        with patch.object(strings, 'report_diagnostic') as report, \
             patch.object(store_layout, 'open_ledger_readonly',
                          wraps=store_layout.open_ledger_readonly) as reader:
            spec.run_pass(t0 + 62 * MINUTE)
        report.assert_not_called()
        self.assertGreaterEqual(len(reader.call_args_list), 3)

        def notices(project):
            with closing(store_layout.open_ledger(self.root, project)) as conn:
                return (conn.execute(
                    "SELECT r.subject, c.seat_id FROM relays r JOIN recipients c ON c.relay_id=r.id"
                    " WHERE r.sender_special='system' AND r.subject LIKE 'Liveness:%'").fetchall(),
                    conn.execute('SELECT condition_key FROM liveness_notices').fetchall())

        self.assertEqual(notices(P), ([], []))
        (subject, recipient), = notices(q)[0]
        self.assertEqual(recipient, 'q-orch')
        self.assertTrue(subject.startswith('Liveness: second.planner@z-second has open must-act work'),
                        subject)
        self.assertTrue(subject.endswith(f'its newest is relay #{relay.handle} of project service.'),
                        subject)
        self.assertEqual(notices(q)[1], [('idle:second-seat',)])
