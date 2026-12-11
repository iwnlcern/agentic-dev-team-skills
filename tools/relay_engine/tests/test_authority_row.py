"""Authority's alpha worker and the read / reconcile ownership boundary."""

from contextlib import closing
from dataclasses import replace
from http.client import HTTPConnection
import itertools
import json
from pathlib import Path
from queue import Queue
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

from relay_engine import (api_delivery, api_platform, api_writer, raisers, store_layout,
                          strings, supervision)
from relay_engine.api_principals import ServicePrincipal
from relay_engine.operator_queue import component, kinds
from relay_engine.operator_queue.records import QueueRefusal
from relay_engine.tests import test_api_service as service_tests

P = service_tests.P
Q = 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb'
HEAD = 'a' * 40


class ReadPort:
    def __init__(self, faults=None):
        self.faults = faults or {}
        self.active = False
        self.reads = []
        self.conn = object()

    def served_projects(self):
        return frozenset((Q, P))

    def read(self, project, callback):
        self.reads.append(project)
        if project in self.faults:
            raise self.faults[project]
        self.active = True
        try:
            return callback(self.conn)
        finally:
            self.active = False


class QueuePort:
    def __init__(self, store, *, ready=True, refusal=None):
        self.store = store
        self.runtime = SimpleNamespace(ready=ready)
        self.refusal = refusal
        self.raised = []
        self.principals = []

    def open_condition_items(self, principal, project):
        assert not self.store.active
        self.principals.append(principal)
        return []

    def run(self, operation, args, principal):
        assert not self.store.active and operation == 'queue.raise'
        assert principal is self.principals[-1]
        project = args['project_id']
        if project == P and self.refusal is not None:
            return self.refusal
        self.raised.append(project)
        return {}


class RowTests(unittest.TestCase):
    def build(self, store=None, queue=None):
        self.assertIn('authority', supervision.ROW_BUILDERS)
        return supervision.ROW_BUILDERS['authority'](
            supervision.RowContext({}, None, 'off', store=store, queue=queue))

    @staticmethod
    def wants(conn, project, now):
        return raisers.RaiserWants(project, ((('claim', HEAD), ({}, None, 'Waiting.')),), (), ())

    def run_pass(self, store, queue):
        spec, = self.build(store, queue).specs
        with patch.object(raisers, 'read_wants', side_effect=self.wants):
            return spec.run_pass(20)

    def test_row_builds_one_worker(self):
        row = self.build()
        spec, = row.specs
        self.assertEqual((spec.name, spec.owner, spec.tick_s, spec.first_run_at_start),
                         ('authority_raisers', 'authority', 60, True))
        self.assertIsNone(row.queue)
        self.assertIsNone(row.alarm_argv)
        worker = supervision.Supervisor(clock_ms=supervision.default_clock_ms, wall_ms=lambda: 1,
                                        tick=threading.Event.wait, deliver=None, notifier='off')
        self.addCleanup(lambda: worker.stop(SimpleNamespace(work=time.monotonic() + 2)))
        worker.start((row,), ('authority',))

    def test_pass_writes_after_the_read(self):
        store = ReadPort()
        queue = QueuePort(store)

        def wants(conn, project, now):
            self.assertTrue(store.active)
            self.assertIs(conn, store.conn)
            self.assertEqual(now, 20)
            return self.wants(conn, project, now)

        with patch.object(raisers, 'read_wants', side_effect=wants):
            self.build(store, queue).specs[0].run_pass(20)
        self.assertEqual(store.reads, [P, Q])
        self.assertEqual(queue.raised, [P, Q])
        first, second = queue.principals
        self.assertIs(first, second)
        self.assertEqual(first, ServicePrincipal('authority_service'))

    def test_pass_skips_a_project_not_served(self):
        store = ReadPort({P: api_writer.WriterUnavailable('project_not_served')})
        queue = QueuePort(store)
        with patch.object(strings, 'report_diagnostic') as report:
            self.run_pass(store, queue)
        self.assertEqual(queue.raised, [Q])
        report.assert_called_once()
        error, = report.call_args.args
        self.assertIsInstance(error, api_writer.WriterUnavailable)
        self.assertEqual(str(error), 'project_not_served')

    def test_pass_layout_faults_propagate(self):
        for error in (store_layout.LayoutFault('missing'), api_writer.UndeclaredFile(),
                      api_writer.WriterUnavailable('stopped'), api_writer.WriterUnavailable('store_held'),
                      api_writer.WriterUnavailable('closed')):
            with self.subTest(error=error):
                store = ReadPort({P: error})
                queue = QueuePort(store)
                with patch.object(strings, 'report_diagnostic') as report:
                    with self.assertRaises(type(error)) as raised:
                        self.run_pass(store, queue)
                self.assertIs(raised.exception, error)
                self.assertEqual(store.reads, [P])
                self.assertEqual(queue.raised, [])
                report.assert_not_called()

    def test_pass_skips_a_project_queue_refusal(self):
        store = ReadPort()
        queue = QueuePort(store, refusal=QueueRefusal('E_QUEUE_STATE', 'project_not_active'))
        with patch.object(strings, 'report_diagnostic') as report:
            self.run_pass(store, queue)
        self.assertEqual(queue.raised, [Q])
        report.assert_called_once()
        self.assertIn('project_not_active', str(report.call_args.args[0]))
        with patch.object(queue, 'open_condition_items', side_effect=ValueError('unexpected')):
            with self.assertRaisesRegex(ValueError, '^unexpected$'):
                self.run_pass(store, queue)

    def test_pass_without_queue_does_nothing(self):
        for queue in (None, QueuePort(None, ready=False)):
            with self.subTest(queue=queue):
                store = ReadPort()
                self.run_pass(store, queue)
                self.assertEqual(store.reads, [])

    def test_pass_other_error_propagates(self):
        store = ReadPort()
        queue = QueuePort(store)
        row = self.build(store, queue)
        failed = threading.Event()
        worker = supervision.Supervisor(
            clock_ms=supervision.default_clock_ms, wall_ms=lambda: 20,
            tick=lambda stop, seconds: (failed.set() if seconds == 60 else None) or stop.wait(2),
            deliver=None, notifier='off')
        self.addCleanup(lambda: worker.stop(SimpleNamespace(work=time.monotonic() + 3)))
        with patch.object(raisers, 'read_wants', side_effect=ValueError('unexpected')):
            worker.start((row,), ('authority',))
            self.assertTrue(failed.wait(3))
        beat, = worker.status().workers
        self.assertEqual((beat.last_exception, beat.consecutive_raises), ('ValueError', 1))
        self.assertEqual(queue.raised, [])


class ServiceTests(unittest.TestCase):
    setUp = service_tests.ApiServiceTests.setUp
    start = service_tests.ApiServiceTests.start

    def view(self):
        return supervision.view_for(store_layout.read_store_id(self.root))

    def test_view_lists_the_worker(self):
        self.start()
        workers = {beat.name: beat for beat in self.view().status().workers}
        self.assertIn('authority_raisers', workers)
        self.assertIsInstance(workers['authority_raisers'], supervision.Heartbeat)

    def test_owner_less_composition_starts(self):
        self.assertIn('authority', supervision.ROW_BUILDERS)
        self.service.components = (api_platform.platform_component(),)
        self.start()
        self.assertNotIn('authority_raisers', {beat.name for beat in self.view().status().workers})

    def test_guarded_layout_faults_propagate(self):
        self.assertIn('authority', supervision.ROW_BUILDERS)
        self.start()
        writer = self.service.writer
        self.assertIsNotNone(writer._store_guard)
        queue = QueuePort(ReadPort())
        spec, = supervision.ROW_BUILDERS['authority'](
            supervision.RowContext({}, None, 'off', store=writer, queue=queue)).specs
        real_open = store_layout.os.open

        def open_member(path, *args, **kwargs):
            if path == 'projects' and kwargs.get('dir_fd') == writer._store_guard._root_fd:
                raise PermissionError('shared projects directory')
            return real_open(path, *args, **kwargs)

        with patch.object(strings, 'report_diagnostic') as report:
            ledger_error = store_layout.LayoutFault('missing')
            with patch.object(store_layout, 'open_ledger_readonly', side_effect=ledger_error):
                with self.assertRaises(store_layout.LayoutFault) as raised:
                    spec.run_pass(20)
            self.assertIs(raised.exception, ledger_error)
            with patch.object(writer._store_guard, 'read', return_value=object()):
                with self.assertRaisesRegex(store_layout.LayoutFault, '^incumbent-changed$'):
                    spec.run_pass(20)
            with patch.object(store_layout.os, 'open', side_effect=open_member):
                self.assertEqual(writer.read_catalogue(lambda _: 1), 1)
                with self.assertRaisesRegex(store_layout.LayoutFault, '^member-unproved$'):
                    spec.run_pass(20)
        report.assert_not_called()
        self.assertEqual(queue.raised, [])

    def test_running_service_raises_go_ahead(self):
        self.seed_pending_claim()
        self.service.bridge_port = 0
        components = api_platform.platform_components()
        console = next(part for part in components if part.owner == 'console')
        original_factory = console.port_factory

        def factory(context):
            port = original_factory(context)
            tags = {row.enabled_in for row in kinds.RAISER_MATRIX
                    if row.kind in ('merge_go_ahead', 'verification_held')}
            port.enabled = port.enabled | tags
            return port

        self.service.components = tuple(replace(part, port_factory=factory) if part is console else part
                                        for part in components)
        waits = Queue()
        advance = threading.Semaphore(0)
        parent = supervision.Supervisor

        class DrivenSupervisor(parent):
            def __init__(self, **kwargs):
                super().__init__(**dict(kwargs, tick=self.tick))

            @staticmethod
            def tick(stop, seconds):
                if threading.current_thread().name != 'authority_raisers':
                    return stop.wait(seconds)
                waits.put(seconds)
                while not stop.is_set():
                    if advance.acquire(timeout=0.02):
                        return stop.is_set()
                return True

        with patch.object(supervision, 'Supervisor', DrivenSupervisor):
            ready = Path(self.service.start())
        self.assertEqual(waits.get(timeout=3), 60)
        self.assertFalse(self.service._queue.runtime.ready)
        queue = self.service._queue
        self.assertEqual(queue.open_condition_items(ServicePrincipal('authority_service'), P).cause_kind,
                         'runtime_not_ready')
        thread = threading.Thread(target=self.service.serve_forever)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(self.service.stop)
        until = time.monotonic() + 3
        while not queue.runtime.ready and time.monotonic() < until:
            time.sleep(0.01)
        self.assertTrue(queue.runtime.ready)
        origin = json.loads(ready.read_bytes())['bridge_origin']
        bridge = self.service._bridge._server
        session, _ = bridge.create_session(bridge.launch_page._page_secret.value)
        headers = {'Origin': origin, 'Cookie': f'{bridge.cookie_name}={session}'}
        client = HTTPConnection(urlsplit(origin).netloc, timeout=3)
        self.addCleanup(client.close)

        def items():
            client.request('GET', '/api/read/queue.list?scope=machine&state=pending&kind=merge_go_ahead',
                           headers=headers)
            reply = client.getresponse()
            data = json.loads(reply.read())
            self.assertEqual(reply.status, 200, data)
            return data['result']['items']

        self.assertEqual(items(), [])
        advance.release()
        self.assertEqual(waits.get(timeout=3), 60)
        item, = items()
        self.assertEqual((item['kind'], item['state']), ('merge_go_ahead', 'pending'))

        class ClearClaim:
            files = frozenset({self.service.writer.ledger_file(P)})

            def run(self, conn):
                conn.execute("DELETE FROM merge_requests WHERE claim_id='claim'").close()
                return api_writer.JobOutcome(True, 'committed')

        self.service.writer.submit(P, ClearClaim())
        advance.release()
        self.assertEqual(waits.get(timeout=3), 60)
        self.assertEqual(items(), [])

    def test_served_engine_raises_doorbell_off(self):
        for enabled in (True, False):
            with self.subTest(enabled=enabled):
                # Each arm gets a separate service, store and deduplication state.
                fixture = ServiceTests('test_served_engine_raises_doorbell_off')
                try:
                    fixture.setUp()
                    fixture._served_doorbell_arm(enabled)
                finally:
                    fixture.doCleanups()

    def _served_doorbell_arm(self, enabled):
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
        waits = Queue()
        advance = threading.Semaphore(0)
        parent = supervision.Supervisor

        class DrivenSupervisor(parent):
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

        reads = []
        open_session_states = api_delivery.open_session_states

        def record_read(port, project_ids):
            reads.append((port, tuple(project_ids)))
            return open_session_states(port, project_ids)

        read_patch = patch.object(api_delivery, 'open_session_states', record_read)
        read_patch.start()
        self.addCleanup(read_patch.stop)
        with patch.object(supervision, 'Supervisor', DrivenSupervisor):
            ready = Path(self.service.start())
        self.assertEqual(waits.get(timeout=3), 60)
        queue = self.service._queue
        if not enabled:
            queue.enabled = queue.enabled - {'pr5'}
        thread = threading.Thread(target=self.service.serve_forever)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(self.service.stop)
        service_tests.wait_for_served(self.service, P)
        until = time.monotonic() + 3
        while not queue.runtime.ready and time.monotonic() < until:
            time.sleep(0.01)
        self.assertTrue(queue.runtime.ready)
        origin = json.loads(ready.read_bytes())['bridge_origin']
        bridge = self.service._bridge._server
        session, _ = bridge.create_session(bridge.launch_page._page_secret.value)
        headers = {'Origin': origin, 'Cookie': f'{bridge.cookie_name}={session}'}
        client = HTTPConnection(urlsplit(origin).netloc, timeout=3)
        self.addCleanup(client.close)

        def items():
            client.request('GET', '/api/read/queue.list?scope=machine&state=pending&kind=notice',
                           headers=headers)
            reply = client.getresponse()
            data = json.loads(reply.read())
            self.assertEqual(reply.status, 200, data)
            return [item for item in data['result']['items'] if item['subkind'] == 'doorbell_off']

        self.assertEqual(items(), [])
        with patch.object(strings, 'report_diagnostic') as report:
            advance.release()
            self.assertEqual(waits.get(timeout=3), 60)
        if enabled:
            found = items()
            self.assertEqual(len(found), 1, 'production liveness did not raise doorbell_off')
            item, = found
            self.assertEqual((item['kind'], item['state'], item['actor_address']),
                             ('notice', 'pending', 'platform.implementer'))
            self.assertEqual(json.loads(item['texts'])['sentence'].encode('ascii'),
                             b'v3 has no record that this agent got a relay sent to it; '
                             b'look at its window to see why.')
            # The started service wires the queue's session read; without it no read happens.
            self.assertIn((self.service.writer, (P,)), reads)
        else:
            self.assertEqual(items(), [])
            report.assert_called_once()
            self.assertEqual(str(report.call_args.args[0]), 'kind_not_raisable')

    def seed_pending_claim(self):
        with closing(store_layout.open_ledger(self.root, P)) as conn, conn:
            conn.execute("INSERT INTO repositories(id,project_id,name) VALUES ('repo',?,'repo')", (P,)).close()
            conn.execute("INSERT INTO bundles(id,project_id,name,opened_by_special)"
                         " VALUES ('bundle',?,'bundle','operator')", (P,)).close()
            conn.execute("INSERT INTO relays(id,handle,project_id,bundle_id,kind,needs,subject,sender_special,"
                         "created_at,body_sha256,meta_sha256,body_bytes,header_bytes)"
                         " VALUES ('claim',1,?,'bundle','SITREP','none','Fixture','operator',1,?,?,0,0)",
                         (P, 'a' * 64, 'b' * 64)).close()
            conn.execute("INSERT INTO merge_claims(id,project_id,bundle_id,repository_id,pr,head,head_branch,"
                         "target_branch,claimer_seat_id,measured_by,state,created_at)"
                         " VALUES ('claim',?,'bundle','repo',24,?,'work','v3','planner','seat-supplied','open',2)",
                         (P, HEAD)).close()
            conn.execute("INSERT INTO merge_requests VALUES ('claim','planner',3)").close()
