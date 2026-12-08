"""The alpha supervisor is owned by the actual service start and stop."""

from contextlib import ExitStack, redirect_stderr
from dataclasses import asdict
from io import StringIO
import json
import os
import subprocess
import sys
import threading
import time
import unittest
from unittest.mock import patch

from relay_engine import api_platform, api_schema, api_writer, lifecycle_state, store_layout, supervision
from relay_engine.tests import test_api_service as service_tests


class SupervisionServiceTests(unittest.TestCase):
    setUp = service_tests.ApiServiceTests.setUp
    start = service_tests.ApiServiceTests.start
    connect = service_tests.ApiServiceTests.connect

    def view(self):
        return supervision.view_for(store_layout.read_store_id(self.root))

    @staticmethod
    def row(name, run_pass, *, at_start=True):
        return supervision.WorkerSpec(name, 'platform', 60, at_start, run_pass)

    def test_service_starts_supervisor(self):
        with patch.object(supervision, 'ROW_BUILDERS', {}):
            ready, _ = self.start()
        self.assertTrue(ready.is_file())
        view = self.view()
        self.assertIsInstance(view, supervision.Supervisor)
        self.assertEqual(view.status().workers, ())
        self.assertTrue(view._watchdog_thread.is_alive())
        self.service.stop()
        self.assertIsNone(self.view())
        self.assertFalse(view._watchdog_thread.is_alive())

    def test_alpha_row_set_only(self):
        ran = threading.Event()

        def build(context):
            self.assertIsNone(context.deliver)
            self.assertIn('engine.status', context.operation_ports)
            return supervision.RowOutput((self.row('engine_liveness', lambda _: ran.set()),))

        def ignored(_):
            self.fail('a non-alpha builder was invoked')

        with patch.object(supervision, 'ROW_BUILDERS', {
            'queue_reconcile': ignored, 'engine_liveness': build,
        }):
            self.start()
        self.assertTrue(ran.wait(2))
        self.assertEqual(tuple(worker.name for worker in self.view().status().workers), ('engine_liveness',))

    def test_supervisor_start_fault_after_a_worker_started(self):
        ran = threading.Event()
        started = []
        real_start = threading.Thread.start

        def start(thread):
            if thread.name == 'queue_question_ingest':
                self.assertTrue(ran.wait(2))
                raise RuntimeError('second supervision worker refused')
            real_start(thread)
            if thread.name in ('engine_liveness', 'supervision-watchdog'):
                started.append(thread)

        def build(_):
            return supervision.RowOutput((
                self.row('engine_liveness', lambda _: ran.set()),
                self.row('queue_question_ingest', lambda _: None),
            ))

        with (patch.object(supervision, 'ROW_BUILDERS', {'engine_liveness': build}),
              patch.object(threading.Thread, 'start', start)):
            with self.assertRaisesRegex(self.m.ServiceStartRefused, '^start_fault$'):
                self.service.start()
        self.assertEqual([thread.name for thread in started], ['engine_liveness'])
        self.addCleanup(started[0].join, 4)
        self.assertFalse(started[0].is_alive())
        self.assertIsNone(self.view())
        self.assertIsNone(self.service.ready_path)

    def test_service_start_fault_after_supervisor_started(self):
        acquired = []
        ran = threading.Event()

        def build(_):
            return supervision.RowOutput((self.row('engine_liveness', lambda _: ran.set()),))

        def export(*_args, **_kwargs):
            view = self.view()
            self.assertIsInstance(view, supervision.Supervisor)
            self.assertTrue(view._watchdog_thread.is_alive())
            self.assertTrue(ran.wait(2))
            worker = view._workers['engine_liveness'].thread
            self.assertTrue(worker.is_alive())
            acquired.append((view, worker))
            raise self.m.ServiceStartRefused('start_fault')

        with (patch.object(supervision, 'ROW_BUILDERS', {'engine_liveness': build}),
              patch.object(api_schema, 'export_schema', side_effect=export)):
            with self.assertRaisesRegex(self.m.ServiceStartRefused, '^start_fault$'):
                self.service.start()
        self.assertEqual(len(acquired), 1)
        view, worker = acquired[0]
        self.assertFalse(view._watchdog_thread.is_alive())
        self.assertFalse(worker.is_alive())
        self.assertIsNone(self.view())

    def test_engine_status_keys_unchanged_with_supervision(self):
        ran = threading.Event()

        def build(_):
            return supervision.RowOutput((self.row('engine_liveness', lambda _: ran.set()),))

        with patch.object(supervision, 'ROW_BUILDERS', {'engine_liveness': build}):
            self.start()
        self.assertTrue(ran.wait(2))
        observed = []
        state_json = lifecycle_state.state_json

        def capture(state):
            observed.append(state.workers)
            return state_json(state)

        with patch.object(lifecycle_state, 'state_json', capture):
            response = self.connect().call('engine.status', {})
        self.assertEqual(set(response['result']), {
            'state', 'pid', 'held_causes', 'stopped_at', 'stopped_by', 'holder', 'projects',
        })
        self.assertEqual(observed, [(asdict(self.view().status().workers[0]),)])

    def test_queue_loops_unchanged_in_7a(self):
        queue_pass = threading.Event()
        notify_pass = threading.Event()
        self.service.bridge_port = 0
        self.service._notifier_mode = 'configured'
        self.service.queue_notifier = ('notify-send', lambda _: None)
        real_queue_pass = self.service._queue_pass

        def reconcile(projects):
            real_queue_pass(projects)
            queue_pass.set()

        def unexpected_row(_):
            self.fail('the legacy queue must not become a supervisor row')

        with (patch.object(supervision, 'ROW_BUILDERS', {'queue_reconcile': unexpected_row}),
              patch.object(self.service, '_queue_pass', side_effect=reconcile),
              patch.object(self.m.notifier, 'notify_pass', side_effect=lambda *a, **k: notify_pass.set())):
            self.start()
            self.assertTrue(queue_pass.wait(4))
            self.assertTrue(notify_pass.wait(4))
            view = self.view()
            self.assertIsInstance(view, supervision.Supervisor)
            self.assertEqual(view.status().workers, ())
            self.assertIsNone(view._queue_thread)
            self.service.stop()

    def test_supervisor_stop_inside_landed_attempt(self):
        for mode in ('blocked', 'idle'):
            with self.subTest(mode=mode):
                child = subprocess.run(
                    [sys.executable, '-B', '-c',
                     'from relay_engine.tests.test_supervision_service import run_stop_witness; '
                     'run_stop_witness()'],
                    env=dict(os.environ, RELAY_7A_STOP_MODE=mode),
                    capture_output=True, text=True, timeout=20,
                )
                events = [json.loads(line) for line in child.stdout.splitlines() if line.startswith('[')]
                observed = dict((event[0], event[1:]) for event in events)
                failure = (child.returncode, child.stdout, child.stderr)
                self.assertIn('supervisor', observed, failure)
                self.assertIn('writer', observed, failure)
                names = [event[0] for event in events]
                self.assertEqual(len(names), len(set(names)), failure)
                _, origin, active, work, hard = observed['supervisor']
                self.assertEqual(observed['writer'][1], origin, failure)
                self.assertLess(observed['writer'][0], hard, failure)
                self.assertLess(observed['supervisor'][0], active, failure)
                self.assertLess(names.index('listener-closed'), names.index('supervisor'), failure)
                self.assertIn('flag', observed, failure)
                self.assertLess(observed['flag'][0], active, failure)
                self.assertLess(names.index('supervisor-return'), names.index('writer'), failure)
                if mode == 'blocked':
                    self.assertLess(names.index('flag'), names.index('worker-joined'), failure)
                    self.assertEqual(observed['join-budget'][1], work, failure)
                    self.assertGreater(observed['join-budget'][0], 0, failure)
                    self.assertLess(names.index('worker-joined'), names.index('straggler-flushed'), failure)
                    self.assertLess(names.index('straggler-flushed'), names.index('writer'), failure)
                    self.assertEqual(observed['straggler-flushed'][0], 'engine_liveness', failure)
                    self.assertEqual(observed['supervisor-return'][0], ['engine_liveness'], failure)
                    self.assertIn('hard-observer', observed, failure)
                    self.assertGreaterEqual(observed['hard-observer'][0], hard, failure)
                    self.assertEqual(observed['hard-observer'][1], origin, failure)
                    self.assertNotIn('stop-return', observed, failure)
                    self.assertNotIn('Ran ', child.stderr, failure)
                else:
                    self.assertEqual(child.returncode, 0, failure)
                    self.assertEqual(observed['supervisor-return'][0], [], failure)
                    self.assertNotIn('straggler-flushed', observed, failure)
                    self.assertNotIn('hard-observer', observed, failure)
                    self.assertFalse(observed['stop-return'][2], failure)
                    self.assertEqual(observed['stop-return'][1], 0, failure)
                    self.assertLess(observed['stop-return'][0], work, failure)

    def stop_witness(self, mode):
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def run_pass(_):
            entered.set()
            if mode == 'blocked':
                release.wait(8)

        def build(_):
            return supervision.RowOutput((self.row('engine_liveness', run_pass),))

        def emit(event, *payload):
            print(json.dumps([event, *payload]), flush=True)

        class Stderr(StringIO):
            flushed = False

            def flush(self):
                if not self.flushed and 'engine_liveness' in self.getvalue().splitlines():
                    self.flushed = True
                    emit('straggler-flushed', 'engine_liveness')

        self.service.arm_foreground()
        epoch = self.service._foreground
        with patch.object(supervision, 'ROW_BUILDERS', {'engine_liveness': build}):
            self.start()
        self.assertTrue(entered.wait(2))
        view = self.view()
        worker = view._workers['engine_liveness']
        if mode == 'idle':
            until = time.monotonic() + 2
            while worker.heartbeat.returned_ms is None and time.monotonic() < until:
                time.sleep(0.005)
            self.assertIsNotNone(worker.heartbeat.returned_ms)
        self.addCleanup(worker.thread.join, 6)
        self.addCleanup(release.set)
        actual_join = worker.thread.join
        actual_begin = view.begin_stop
        actual_stop = view.stop
        actual_retire = self.service._stop_supervisor
        actual_settle = self.service.writer.settle_service_stop
        actual_hard = epoch.seal_at_hard_cutoff
        actual_clock = view._clock_ms
        control = os.environ.get('RELAY_7A_STOP_CONTROL')
        last_clock = None

        def clock():
            nonlocal last_clock
            value = actual_clock()
            if threading.current_thread() is threading.main_thread():
                last_clock = value
            return value

        def begin():
            already_flagged = worker.stop.is_set()
            actual_begin()
            if not already_flagged:
                self.assertTrue(worker.stop.is_set())
                emit('flag', time.monotonic())

        def join(timeout=None):
            attempt = epoch.attempt
            if mode == 'blocked':
                self.assertEqual(timeout, max(0, int(attempt.work * 1000) - last_clock) / 1000)
                emit('join-budget', timeout, attempt.work)
            actual_join(75 if control == 'fixed-75' else timeout)
            if mode == 'blocked' and worker.thread.is_alive():
                # The production millisecond clock may return from join just
                # below work. Exercise the legal schedule where the next step
                # runs at the cutoff, after observing the actual join budget.
                while (remaining := attempt.work - time.monotonic()) > 0:
                    time.sleep(remaining)
            emit('worker-joined')

        def stop(attempt):
            self.assertIsNone(self.service._listener)
            emit('listener-closed')
            emit('supervisor', time.monotonic(), attempt.origin, attempt.active, attempt.work, attempt.hard)
            if control == 'idle-wait-until-work':
                time.sleep(max(0, attempt.work - time.monotonic()))
            result = actual_stop(attempt)
            emit('supervisor-return', result.stragglers)
            return result

        def settle(attempt):
            emit('writer', time.monotonic(), attempt.origin)
            result = actual_settle(attempt)
            if control == 'writer-first':
                actual_retire(attempt)
            return result

        def hard(attempt):
            emit('hard-observer', time.monotonic(), attempt.origin)
            actual_hard(attempt)

        with ExitStack() as stack:
            stack.enter_context(redirect_stderr(Stderr()))
            for target, method, replacement in (
                (view, '_clock_ms', clock), (view, 'begin_stop', begin), (view, 'stop', stop),
                (worker.thread, 'join', join), (self.service.writer, 'settle_service_stop', settle),
                (epoch, 'seal_at_hard_cutoff', hard),
            ):
                stack.enter_context(patch.object(target, method, replacement))
            if control == 'writer-first':
                stack.enter_context(patch.object(self.service, '_stop_supervisor', lambda _: None))
            result = self.service.stop()
            emit('stop-return', time.monotonic(), result, worker.thread.is_alive())


def run_stop_witness():
    # Blocked mode deliberately exits through the product hard observer in its own process.
    case = SupervisionServiceTests('test_supervisor_stop_inside_landed_attempt')
    case.setUp()
    try:
        case.stop_witness(os.environ['RELAY_7A_STOP_MODE'])
    finally:
        case.doCleanups()
