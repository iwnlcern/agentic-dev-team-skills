"""Observe supervisor scheduling, clocks and stop with deterministic thread seams."""

from contextlib import redirect_stderr
from io import StringIO
from threading import Event, current_thread
from types import SimpleNamespace
import unittest
from unittest.mock import patch


class SupervisorTests(unittest.TestCase):
    def setUp(self):
        from relay_engine import supervision

        self.module = supervision
        self.ms = 5000
        self.epoch = 1763164800000
        self.threads = []
        self.waits = []
        self.joins = []
        self.ticks_left = 0
        self.real_thread = supervision.threading.Thread

        class Thread:
            def __init__(thread, *, target, name, daemon):
                thread.target = target
                thread.name = name
                thread.daemon = daemon
                thread.active = False

            def start(thread):
                thread.active = True
                self.threads.append(thread)

            def join(thread, timeout):
                self.joins.append(timeout)

            def is_alive(thread):
                return thread.active

        self.enterContext(patch.object(supervision.threading, 'Thread', Thread))
        self.supervisor = self.make_supervisor()

    def make_supervisor(self, tick=None):
        return self.module.Supervisor(clock_ms=lambda: self.ms, wall_ms=lambda: self.epoch,
                                      tick=tick or self.tick, deliver=None, notifier='test')

    def tick(self, stop, seconds):
        self.waits.append(seconds)
        if not self.ticks_left:
            return True
        self.ticks_left -= 1
        self.ms += round(seconds * 1000)
        return stop.is_set()

    def spec(self, name='queue_reconcile', *, owner='console', tick=1, first=True, run=None):
        return self.module.WorkerSpec(name, owner, tick, first, run or (lambda _: None))

    def start(self, *specs):
        self.supervisor.start([self.module.RowOutput(specs)], {'console'})

    def test_start_order_and_first_runs(self):
        seen = []
        first = self.spec(run=lambda _: seen.append(('first', self.ms)))
        later = self.spec('queue_notify', first=False, run=lambda _: seen.append(('later', self.ms)))
        self.start(first, later)
        self.assertEqual(seen, [])
        self.assertTrue(all(thread.daemon for thread in self.threads))
        self.ticks_left = 0
        self.threads[0].target()
        self.ticks_left = 1
        self.threads[1].target()
        self.assertEqual(seen, [('first', 5000), ('later', 6000)])
        with self.assertRaises(RuntimeError):
            self.start(first)

    def test_stop_before_start_prevents_worker_launch(self):
        attempt = SimpleNamespace(work=(self.ms + 1000) / 1000)
        entered = Event()

        def tick(stop, _):
            if current_thread().name == 'queue_reconcile':
                entered.set()
            return stop.wait(3)

        stopped = self.make_supervisor(tick)
        fresh = self.make_supervisor(tick)
        rows = [self.module.RowOutput((self.spec(),))]
        with patch.object(self.module.threading, 'Thread', self.real_thread):
            self.assertEqual(stopped.stop(attempt).stragglers, ())
            try:
                with self.assertRaises(RuntimeError):
                    stopped.start(rows, {'console'})
                self.assertEqual(stopped.status().workers, ())
            finally:
                stopped.stop(attempt)

            try:
                fresh.start(rows, {'console'})
                self.assertTrue(entered.wait(3))
                self.assertTrue(fresh._workers['queue_reconcile'].thread.is_alive())
            finally:
                self.assertEqual(fresh.stop(attempt).stragglers, ())

    def test_workers_follow_registered_components(self):
        with self.assertRaises(RuntimeError):
            self.start(self.spec(owner='not_registered'))
        self.assertEqual(self.threads, [])

    def test_raise_retried_with_backoff(self):
        outcomes = iter([OSError('private path'), OSError('secret'), OSError('argv'), None, None, None])
        in_pass = []

        def run(_):
            in_pass.append(self.supervisor.status().workers[0])
            outcome = next(outcomes)
            if outcome is not None:
                raise outcome

        self.start(self.spec(tick=10, run=run))
        self.ticks_left = 4
        self.threads[0].target()
        self.assertEqual(self.waits, [20, 40, 60, 10, 10])
        self.assertEqual([row.consecutive_raises for row in in_pass], [0, 1, 2, 3, 0])
        self.assertEqual(in_pass[1].last_exception, 'OSError')
        self.assertNotIn('private path', repr(self.supervisor.status()))

    def test_raise_isolated(self):
        seen = []

        def broken(_):
            raise ValueError('private arguments')

        self.start(self.spec(run=broken),
                   self.spec('engine_liveness', run=lambda _: seen.append('healthy')))
        self.threads[0].target()
        self.threads[1].target()
        self.assertEqual(seen, ['healthy'])
        self.assertEqual([(w.name, w.consecutive_raises)
                          for w in self.supervisor.status().workers],
                         [('queue_reconcile', 1), ('engine_liveness', 0)])

    def test_pass_time_is_epoch(self):
        now = []

        def run(wall):
            now.append(wall)
            if len(now) == 1:
                self.epoch -= 3600000
                raise ArithmeticError()

        self.start(self.spec(tick=600, run=run))
        self.ticks_left = 1
        self.threads[0].target()
        (heartbeat,) = self.supervisor.status().workers
        self.assertEqual(now, [1763164800000, 1763161200000])
        self.assertEqual(self.waits, [600, 600])
        self.assertEqual((heartbeat.started_ms, heartbeat.returned_ms), (605000, 605000))
        self.assertEqual(self.supervisor._workers[heartbeat.name].last_exception_ms, 1763161200000)

    def test_wall_clock_step_moves_nothing(self):
        with (patch.object(self.module.time, 'time_ns', return_value=3600000000000) as wall,
              patch.object(self.module.time, 'monotonic_ns', return_value=7000000) as clock):
            self.assertEqual(self.module.default_clock_ms(), 7)
            wall.return_value = 0
            self.assertEqual(self.module.default_clock_ms(), 7)
            self.assertEqual(self.module.default_wall_ms(), 0)
            clock.return_value = 8000000
            wall.return_value = 7200000000000
            self.assertEqual(self.module.default_clock_ms(), 8)
            self.assertEqual(self.module.default_wall_ms(), 7200000)

    def test_supervisor_stop_against_attempt(self):
        blocked = ('queue_reconcile', 'queue_question_ingest')
        idle = 'engine_liveness'
        entered = {name: Event() for name in (*blocked, idle)}
        flags = {}
        threads = []
        release = Event()
        case = self

        class SimulatedJoin(self.real_thread):
            def __init__(thread, **kwargs):
                super().__init__(**kwargs)
                if thread.name in entered:
                    threads.append(thread)

            def start(thread):
                if thread.name in entered:
                    super().start()

            def join(thread, timeout=None):
                case.assertTrue(all(flag.is_set() for flag in flags.values()))
                case.assertEqual(len(flags), 3)
                case.joins.append(timeout)
                if thread is threads[0]:
                    case.real_thread.join(threads[-1], 3)
                    case.assertFalse(threads[-1].is_alive())
                    case.ms += round(timeout * 1000)

        def tick(flag, _):
            name = current_thread().name
            flags[name] = flag
            if name == idle:
                entered[name].set()
                return flag.wait(3)
            return flag.is_set()

        def busy(_):
            entered[current_thread().name].set()
            release.wait(5)

        self.supervisor = self.make_supervisor(tick)
        try:
            with patch.object(self.module.threading, 'Thread', SimulatedJoin):
                self.start(*(self.spec(name, first=False, run=busy) for name in blocked),
                           self.spec(idle, first=False))
            for event in entered.values():
                self.assertTrue(event.wait(3))
            self.assertFalse(any(flag.is_set() for flag in flags.values()))
            stderr = StringIO()
            with redirect_stderr(stderr):
                result = self.supervisor.stop(SimpleNamespace(work=8.0, hard=9.0))
            self.assertEqual(self.joins[0], 3)
            self.assertTrue(all(t == 0 for t in self.joins[1:]))
            self.assertEqual(self.ms, 8000)
            self.assertLess(self.ms, 9000)
            self.assertEqual(result.stragglers, blocked)
            self.assertEqual(tuple(stderr.getvalue().splitlines()), blocked)
        finally:
            release.set()
            for flag in tuple(flags.values()):
                flag.set()
            for thread in threads:
                self.real_thread.join(thread, 3)

    def test_bad_rows_refused_before_threads(self):
        for specs in ((self.spec(), self.spec()), (self.spec('unknown'),), (self.spec(tick=0),)):
            with self.subTest(specs=specs), self.assertRaises(ValueError):
                self.start(*specs)
        for field, value in (('queue', object()), ('alarm_argv', lambda *_: [])):
            with self.subTest(field=field), self.assertRaisesRegex(RuntimeError, 'row_dependency_twice'):
                row = self.module.RowOutput((), **{field: value})
                self.supervisor.start([row, row], {'console'})
        self.assertEqual(self.threads, [])

    def test_start_sets_row_dependencies_before_threads(self):
        seen = []
        queue = SimpleNamespace(run=lambda *_: {}, clear_condition=lambda *_: None,
                                open_condition_items=lambda *_: ())
        alarm = lambda *_: []
        original = self.module.threading.Thread.start

        def immediate(thread):
            original(thread)
            if thread.name == 'queue_reconcile':
                thread.target()

        def tick(_flag, _seconds):
            seen.append((self.supervisor._queue, self.supervisor._alarm_argv))
            return True

        self.supervisor = self.make_supervisor(tick)
        with patch.object(self.module.threading.Thread, 'start', immediate):
            row = self.module.RowOutput((self.spec(first=False),), queue, alarm)
            self.supervisor.start([row], {'console'})
        self.assertEqual(seen, [(queue, alarm)])

    def test_view_registry(self):
        left, right = self.make_supervisor(), self.make_supervisor()
        module = self.module
        self.addCleanup(module.remove_view, 'store-a')
        self.addCleanup(module.remove_view, 'store-b')
        module.install_view('store-a', left)
        module.install_view('store-b', right)
        self.assertIs(module.view_for('store-a'), left)
        self.assertIs(module.view_for('store-b'), right)
        self.assertIsNone(module.view_for('store-c'))
        with self.assertRaises(RuntimeError):
            module.install_view('store-a', right)
        module.remove_view('store-a')
        self.assertIsNone(module.view_for('store-a'))
        self.assertIs(module.view_for('store-b'), right)
