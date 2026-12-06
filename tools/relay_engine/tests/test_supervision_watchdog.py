"""Exercise supervision's watchdog and bounded queue-call inbox."""

import ast
from pathlib import Path
from queue import Empty, Queue
from threading import Event, Thread, current_thread
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from relay_engine import supervision
from relay_engine.api_principals import ServicePrincipal
from relay_engine.operator_queue.records import JobUnavailable, QueueRefusal


class RecordingQueue:
    def __init__(self):
        self.calls = []
        self.run_effect = lambda args: {"item_id": args["condition_key"]}
        self.read_effect = lambda: ()
        self.clear_effect = lambda: SimpleNamespace(outcome="cleared")

    def run(self, operation, args, principal):
        self.calls.append((operation, args, principal))
        return self.run_effect(args)

    def open_condition_items(self, principal, project_id):
        self.calls.append(("open_items", project_id, principal))
        return self.read_effect()

    def clear_condition(self, principal, item_id, kind, subkind, project_id, condition_key):
        self.calls.append(("clear", item_id, kind, subkind, project_id, condition_key, principal))
        return self.clear_effect()


class WatchdogTests(unittest.TestCase):
    def setUp(self):
        self.ms = 5_000
        self.wall = 1_763_164_800_000
        self.queue = RecordingQueue()
        self.principal = ServicePrincipal("supervision")
        self.releases = []

    def start(self, *workers, queued=True, alarm=None, tick=None):
        self.supervisor = supervision.Supervisor(
            clock_ms=lambda: self.ms, wall_ms=lambda: self.wall,
            tick=tick or (lambda stop, _seconds: stop.wait()),
            deliver=alarm, notifier="test",
        )
        self.addCleanup(self.stop)
        row = supervision.RowOutput(
            workers, queue=self.queue if queued else None,
            alarm_argv=lambda title, text, notifier: [notifier, title, text],
        )
        self.supervisor.start([row], {"console"})

    def stop(self):
        return self.supervisor.stop(SimpleNamespace(work=self.ms / 1000 + 2))

    def entry(self, key, callback=None):
        return supervision.QueueEntry(
            principal=self.principal, call="raise", args={"condition_key": key},
            dedupe_key=key, on_result=callback,
        )

    def test_post_entry_point(self):
        release, entered, filled, received, recovered = (Event() for _ in range(5))
        result = []
        producer = []

        def wait_on_queue(args):
            if args["condition_key"] == "first":
                entered.set()
                if not release.wait(5):
                    raise TimeoutError()
            return self.queue_result(args)

        def broken_callback(answer):
            result.append((current_thread(), answer))
            raise ValueError("not for the service log")

        def idle_watchdog(stop, _seconds):
            recovered.set()
            return stop.wait()

        self.queue.run_effect = wait_on_queue
        self.start(tick=idle_watchdog)
        self.addCleanup(release.set)
        self.assertTrue(callable(getattr(self.supervisor, "post", None)), "no queue entry point")
        if getattr(self.supervisor, "_watchdog_thread", None) is not None:
            self.assertTrue(recovered.wait(2), "startup recovery still owns an inbox slot")

        def post_first():
            producer.append(self.supervisor.post(self.entry("first", broken_callback)))

        caller = Thread(target=post_first, daemon=True)
        caller.start()
        caller.join(2)
        self.assertFalse(caller.is_alive(), "post waited for the caller's queue result")
        self.assertEqual(producer, [True])
        self.assertTrue(entered.wait(2))

        accepted = []

        def fill_and_probe():
            accepted.append(self.supervisor.post(self.entry("first")))
            accepted.extend(self.supervisor.post(self.entry(str(n))) for n in range(62))
            accepted.append(self.supervisor.post(self.entry("last", lambda _: received.set())))
            accepted.append(self.supervisor.post(self.entry("overflow")))
            filled.set()

        filler = Thread(target=fill_and_probe, daemon=True)
        filler.start()
        self.assertTrue(filled.wait(2), "post waited for space behind a blocked call")
        self.assertEqual(accepted, [False] + [True] * 63 + [False])
        release.set()
        self.assertTrue(received.wait(2), "an exception in on_result ended queue dispatch")
        self.assertEqual(len(result), 1)
        self.assertIsNot(result[0][0], caller)
        self.assertIsNot(result[0][0], current_thread())
        self.assertEqual(result[0][1], {"item_id": "first"})
        self.assertFalse(self.stop().stragglers)
        self.assertFalse(self.supervisor.post(self.entry("after-stop")))

    def test_post_without_queue_refuses(self):
        self.start(queued=False)
        self.assertTrue(callable(getattr(self.supervisor, "post", None)), "no queue entry point")
        self.assertFalse(self.supervisor.post(self.entry("no-queue")))
        self.assertEqual(self.queue.calls, [])

    def test_no_queue_watchdog_shows_stall_and_rings(self):
        alarms = []
        raised = True

        def run(_now):
            if raised:
                raise ValueError()

        name = "queue_notify"
        post = self.enterContext(patch.object(supervision.Supervisor, "post", autospec=True,
                                              side_effect=supervision.Supervisor.post))
        self.start_controlled(self.worker(name, run), queued=False,
                              alarm=lambda argv, _: alarms.append(argv) or "delivered")
        self.advance_worker(name, 5)
        self.check()
        self.assertTrue(self.beat(name).stalled)
        self.assertEqual(len(alarms), 1)
        raised = False
        self.advance_worker(name)
        self.check()
        self.assertFalse(self.beat(name).stalled)
        raised = True
        self.advance_worker(name, 5)
        self.check()
        self.assertTrue(self.beat(name).stalled)
        self.assertEqual(len(alarms), 2)
        post.assert_not_called()
        self.assertFalse(self.supervisor.post(self.entry("no-queue")))
        self.assertEqual(self.queue.calls, [])

    def test_stop_reports_a_no_queue_watchdog_that_exceeds_budget(self):
        entered, release = Event(), Event()

        def tick(_stop, _seconds):
            entered.set()
            return release.wait(3)

        self.start(queued=False, tick=tick)
        self.addCleanup(release.set)
        self.assertTrue(entered.wait(2))
        result = self.supervisor.stop(SimpleNamespace(work=self.ms / 1000))
        self.assertEqual(result.stragglers, ("supervision-watchdog",))

    def test_invalid_queue_is_refused_before_launch(self):
        self.queue = object()
        with patch.object(supervision.threading, "Thread") as factory:
            factory.return_value.is_alive.return_value = False
            with self.assertRaisesRegex(TypeError, "invalid_supervision_queue"):
                self.start(self.worker("queue_notify", lambda _now: None))
            factory.assert_not_called()
        self.assertEqual(self.supervisor.status().workers, ())

    def test_supervision_has_no_operator_queue_import(self):
        source = Path(supervision.__file__).read_text(encoding="utf-8")
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.ImportFrom):
                self.assertNotIn("operator_queue", (node.module or "").split("."))
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                for imported in node.names:
                    self.assertNotIn("operator_queue", imported.name.split("."))

    def tick(self, stop, _seconds):
        name = current_thread().name
        if name not in self.controls:
            return stop.wait()
        request = Event()
        self.controls[name].put(request)
        while not stop.is_set():
            if request.wait(.01):
                return stop.is_set()
        return True

    def start_controlled(self, *workers, alarm=None, queued=True):
        self.controls = {name: Queue() for name in
                         ("supervision-watchdog", *(worker.name for worker in workers))}
        self.start(*workers, tick=self.tick, alarm=alarm, queued=queued)
        for release in self.releases:
            self.addCleanup(release.set)
        self.assertTrue(hasattr(self.supervisor, "_watchdog_thread"), "no watchdog thread")
        self.remember_tick("supervision-watchdog")

    def grant_tick(self, name):
        try:
            self.controls[name].get(timeout=2).set()
        except Empty:
            self.fail(f"{name} did not reach its next tick")

    def remember_tick(self, name):
        try:
            waiting = self.controls[name].get(timeout=2)
        except Empty:
            self.fail(f"{name} did not complete the pass")
        self.controls[name].put(waiting)

    def check(self, advance=1_000):
        self.ms += advance
        self.grant_tick("supervision-watchdog")
        self.remember_tick("supervision-watchdog")

    def worker(self, name, run, interval=1, *, first=False):
        return supervision.WorkerSpec(name, "console", interval, first, run)

    def beat(self, name):
        return next(worker for worker in self.supervisor.status().workers if worker.name == name)

    def queue_calls(self, operation):
        return [call for call in self.queue.calls if call[0] == operation]

    def advance_worker(self, name, count=1):
        for _ in range(count):
            self.grant_tick(name)
            self.remember_tick(name)

    def test_stall_raise_args(self):
        fail = True
        first = True

        def run(_now):
            if fail:
                raise RuntimeError()

        def raise_once(args):
            nonlocal first
            if first:
                first = False
                raise JobUnavailable("test")
            return self.queue_result(args)

        self.queue.run_effect = raise_once
        post = self.enterContext(patch.object(supervision.Supervisor, "post", autospec=True,
                                              side_effect=supervision.Supervisor.post))
        self.start_controlled(self.worker("queue_reconcile", run), self.worker("queue_notify", run))
        self.remember_tick("supervision-watchdog")
        self.advance_worker("queue_reconcile", 5)
        self.check()
        first_calls = self.queue_calls("queue.raise")
        self.assertEqual(len(first_calls), 1)
        first_call = first_calls[0]
        self.assertEqual(first_call[1]["condition_key"], "queue_reconcile")
        self.advance_worker("queue_notify", 5)
        self.check()
        self.check()
        calls = self.queue_calls("queue.raise")
        reconcile = [call for call in calls if call[1]["condition_key"] == "queue_reconcile"]
        notify_calls = [call for call in calls if call[1]["condition_key"] == "notify_worker"]
        self.assertEqual(len(notify_calls), 1)
        notify = notify_calls[0]
        self.assertEqual(len(reconcile), 2)
        self.assertEqual(reconcile[0][1]["operation_key"], reconcile[1][1]["operation_key"])
        self.assertEqual(reconcile[0], first_call)
        for call, subkind, key in ((reconcile[0], "worker_stalled", "queue_reconcile"),
                                   (notify, "notifier_unhealthy", "notify_worker")):
            args, principal = call[1:]
            self.assertEqual(principal, self.principal)
            self.assertEqual({k: v for k, v in args.items() if k != "operation_key"}, {
                "kind": "notice", "subkind": subkind, "project_id": None, "condition_key": key,
                "pins": {}, "texts": {"sentence": f"{subkind} {key}"}, "actor_address": None,
            })
        self.assertEqual([(entry.principal, entry.call, entry.dedupe_key)
                          for _, entry in (call.args for call in post.call_args_list)
                          if entry.call == "raise"], [
            (self.principal, "raise", "worker_stalled:queue_reconcile"),
            (self.principal, "raise", "worker_stalled:queue_reconcile"),
            (self.principal, "raise", "notifier_unhealthy:notify_worker"),
        ])
        fail = False
        self.advance_worker("queue_reconcile")
        self.advance_worker("queue_notify")
        self.check()
        self.assertCountEqual(self.queue_calls("clear"), [
            ("clear", "queue_reconcile", "notice", "worker_stalled", None, "queue_reconcile", self.principal),
            ("clear", "notify_worker", "notice", "notifier_unhealthy", None, "notify_worker", self.principal),
        ])
        fail = True
        self.advance_worker("queue_reconcile", 5)
        self.check()
        reconcile = [call for call in self.queue_calls("queue.raise")
                     if call[1]["condition_key"] == "queue_reconcile"]
        self.assertEqual(len(reconcile), 3)
        self.assertNotEqual(reconcile[2][1]["operation_key"], first_call[1]["operation_key"])

    def test_recovery_at_start_clears_stale_notice(self):
        stale = SimpleNamespace(kind="notice", subkind="worker_stalled", item_id="stale",
                                condition_key="queue_reconcile")
        inactive = SimpleNamespace(kind="notice", subkind="notifier_unhealthy", item_id="old-notify",
                                   condition_key="notify_worker")
        foreign = SimpleNamespace(kind="notice", subkind="notifier_unhealthy", item_id="foreign",
                                  condition_key="notifier")
        unsupported_worker = SimpleNamespace(kind="notice", subkind="worker_stalled",
                                             item_id="backup", condition_key="store_backup_daily")
        refused = QueueRefusal("E_API_UNAVAILABLE", "runtime_not_ready")
        answers = iter((refused, refused, (stale, inactive, foreign, unsupported_worker)))
        self.queue.read_effect = lambda: next(answers)
        self.start_controlled(self.worker("queue_reconcile", lambda _now: None))
        self.remember_tick("supervision-watchdog")
        self.assertEqual(self.queue_calls("clear"), [])
        self.check()
        self.assertEqual(self.queue_calls("clear"), [])
        self.check()
        self.assertEqual([call[1] for call in self.queue_calls("clear")], ["old-notify"])
        self.advance_worker("queue_reconcile")
        self.check()
        self.assertEqual([call[1] for call in self.queue_calls("clear")], ["old-notify", "stale"])

    def test_watchdog_continues_after_malformed_recovery_row(self):
        stale = SimpleNamespace(kind="notice", subkind="notifier_unhealthy", item_id="stale",
                                condition_key="notify_worker")
        answers = iter(((object(),), (stale,)))
        self.queue.read_effect = lambda: next(answers)
        self.start_controlled()
        self.remember_tick("supervision-watchdog")
        self.assertEqual(self.supervisor._watchdog_failure, "AttributeError")
        self.check()
        self.assertEqual(self.supervisor.status().watchdog_last_check_ms, self.ms)
        self.assertEqual([call[1] for call in self.queue_calls("clear")], ["stale"])

    def test_clear_requires_a_protocol_success_outcome(self):
        stale = SimpleNamespace(kind="notice", subkind="notifier_unhealthy", item_id="stale",
                                condition_key="notify_worker")
        self.queue.read_effect = lambda: (stale,)
        answers = iter((SimpleNamespace(outcome="unrecognized"), {"item_id": "stale"},
                        SimpleNamespace(outcome="already_closed")))
        self.queue.clear_effect = lambda: next(answers)
        self.start_controlled()
        self.remember_tick("supervision-watchdog")
        for _ in range(3):
            self.check()
        self.assertEqual([call[1] for call in self.queue_calls("clear")], ["stale"] * 3)

    def test_start_recovers_notify_without_ringing(self):
        old = SimpleNamespace(kind="notice", subkind="notifier_unhealthy", item_id="old-notify",
                              condition_key="notify_worker")
        self.queue.read_effect = lambda: (old,)
        alarms = []
        self.start_controlled(self.worker("queue_notify", lambda _now: None),
                              alarm=lambda argv, _: alarms.append(argv) or "delivered")
        self.remember_tick("supervision-watchdog")
        self.assertTrue(self.beat("queue_notify").stalled)
        self.assertEqual(self.queue_calls("clear"), [])
        self.advance_worker("queue_notify")
        self.check()
        self.assertEqual([call[1] for call in self.queue_calls("clear")], ["old-notify"])
        self.assertFalse(self.beat("queue_notify").stalled)
        self.assertEqual(alarms, [])

    def test_alarm_and_raise_while_startup_read_refused(self):
        raised = True
        alarms = []

        def run(_now):
            if raised:
                raise ValueError()

        refused = QueueRefusal("E_API_UNAVAILABLE", "runtime_not_ready")
        self.queue.read_effect = lambda: refused
        self.start_controlled(self.worker("queue_notify", run),
                              alarm=lambda argv, _: alarms.append(argv) or "delivered")
        self.advance_worker("queue_notify", 5)
        self.check()
        self.check()
        self.assertEqual(len(alarms), 1, "refused recovery suppressed the direct alarm")
        self.assertTrue(self.beat("queue_notify").stalled)
        self.assertEqual(len(self.queue_calls("queue.raise")), 1)
        raised = False
        self.advance_worker("queue_notify")
        self.check()
        self.assertFalse(self.beat("queue_notify").stalled)
        self.assertEqual(len(alarms), 1)
        self.assertEqual(self.queue_calls("clear"), [])
        self.assertEqual(len(self.queue_calls("open_items")), 4)
        raised = True
        self.advance_worker("queue_notify", 5)
        self.check()
        self.assertEqual(len(alarms), 2, "an uncleared notice swallowed a distinct alarm")
        self.assertEqual(len(self.queue_calls("queue.raise")), 1)
        self.assertEqual(self.queue_calls("clear"), [])

    def test_recovery_keeps_live_stall_epoch(self):
        raised = False
        permitted = False
        alarms = []

        def run(_now):
            if raised:
                raise ValueError()

        def read():
            if permitted:
                return (SimpleNamespace(kind="notice", subkind="notifier_unhealthy",
                                        condition_key="notify_worker", item_id="notify_worker"),)
            return QueueRefusal("E_API_UNAVAILABLE", "runtime_not_ready")

        self.queue.read_effect = read
        self.start_controlled(self.worker("queue_notify", run),
                              alarm=lambda argv, _: alarms.append(argv) or "delivered")
        self.advance_worker("queue_notify")
        raised = True
        self.advance_worker("queue_notify", 5)
        self.check()
        self.assertTrue(self.beat("queue_notify").stalled)
        self.assertEqual(len(alarms), 1)
        permitted = True
        self.check()
        self.assertTrue(self.beat("queue_notify").stalled)
        self.assertEqual(len(alarms), 1, "recovery rearmed the live stall's alarm")
        self.assertEqual(self.queue_calls("clear"), [], "recovery replaced the live return count")
        raised = False
        self.advance_worker("queue_notify")
        self.check()
        self.assertEqual([call[1] for call in self.queue_calls("clear")], ["notify_worker"])

    def test_hung_worker_is_stalled(self):
        entered, release = Event(), Event()
        raises = True
        alarms = []

        def run(_now):
            entered.set()
            release.wait(5)
            if raises:
                raise ValueError()

        self.releases.append(release)
        self.start_controlled(self.worker("queue_notify", run, first=True),
                              alarm=lambda argv, _: alarms.append(argv) or "delivered")
        self.assertTrue(entered.wait(2))
        self.check(10_000)
        self.assertFalse(self.beat("queue_notify").stalled)
        self.check(49_999)
        self.assertFalse(self.beat("queue_notify").stalled)
        self.check(1)
        self.assertTrue(self.beat("queue_notify").stalled)
        release.set()
        self.remember_tick("queue_notify")
        self.check()
        self.assertTrue(self.beat("queue_notify").stalled, "a raise incorrectly ended the latch")
        self.assertEqual(len(alarms), 1)
        raises = False
        self.advance_worker("queue_notify")
        self.check()
        self.assertFalse(self.beat("queue_notify").stalled)

    def test_reconciler_hang_uses_its_tick_bound(self):
        entered, release = Event(), Event()
        self.releases.append(release)

        def run(_now):
            entered.set()
            release.wait(5)

        name = "queue_reconcile"
        self.start_controlled(self.worker(name, run, interval=60, first=True))
        self.assertTrue(entered.wait(2))
        self.check(299_999)
        self.assertFalse(self.beat(name).stalled)
        self.check(1)
        self.assertTrue(self.beat(name).stalled)
        self.assertEqual(self.queue_calls("queue.raise")[0][1]["condition_key"], name)
        release.set()

    def test_notify_stall_rings_directly(self):
        raised = True
        alarms = []

        def run(_now):
            if raised:
                raise ValueError()

        def alarm(argv, deadline):
            alarms.append((argv, deadline, len(self.queue_calls("queue.raise"))))
            return "delivered"

        self.start_controlled(self.worker("queue_notify", run), alarm=alarm)
        self.advance_worker("queue_notify", 5)
        self.check()
        self.assertEqual(alarms, [(["test", "v3", "v3 notifications have stopped. Run adt engine status."],
                                   self.ms / 1000 + 12, 0)])
        for _ in range(10):
            self.check()
        self.assertEqual(len(alarms), 1)
        raised = False
        self.advance_worker("queue_notify")
        self.check()
        self.assertEqual([call[1] for call in self.queue_calls("clear")], ["notify_worker"])
        raised = True
        self.advance_worker("queue_notify", 5)
        self.check()
        self.assertEqual(len(alarms), 2)

    def test_other_stall_raises_and_clears(self):
        raised = True
        attempts = []

        def run(_now):
            if raised:
                raise ValueError()

        def lose_two_answers(args):
            attempts.append(args["operation_key"])
            if len(attempts) <= 2:
                raise JobUnavailable("lost")
            return self.queue_result(args)

        self.queue.run_effect = lose_two_answers
        name = "queue_question_ingest"
        self.start_controlled(self.worker(name, run))
        self.advance_worker(name, 5)
        self.check()
        self.assertEqual(len(attempts), 1)
        self.assertEqual(self.queue_calls("clear"), [])
        raised = False
        self.advance_worker(name)
        self.check()
        self.assertEqual(len(attempts), 2)
        self.assertEqual(self.queue_calls("clear"), [], "cleared without an item id")
        self.check()
        self.assertEqual(len(self.queue_calls("queue.raise")), 3)
        self.assertEqual(len(set(attempts)), 1)
        self.assertEqual([call[1] for call in self.queue_calls("clear")], [name])

    def test_watchdog_survives_its_own_failures(self):
        alarm_started, release = Event(), Event()
        self.releases.append(release)

        def run(_now):
            raise ValueError()

        def alarm(_argv, _deadline):
            alarm_started.set()
            if not release.wait(5):
                raise TimeoutError()
            raise ValueError()

        self.start_controlled(self.worker("queue_notify", run), alarm=alarm)
        self.advance_worker("queue_notify", 5)
        self.grant_tick("supervision-watchdog")
        self.assertTrue(alarm_started.wait(2))
        initial = self.supervisor.status().watchdog_last_check_ms
        received = Event()
        self.assertTrue(self.supervisor.post(self.entry("independent", lambda _: received.set())))
        self.assertTrue(received.wait(2))
        self.advance_worker("queue_notify")
        self.ms += 60_000
        status = self.supervisor.status()
        self.assertEqual(status.watchdog_last_check_ms, initial)
        self.assertTrue(status.watchdog_stalled)
        release.set()
        self.remember_tick("supervision-watchdog")
        self.check()
        self.assertEqual(self.supervisor.status().watchdog_last_check_ms, self.ms)
        self.assertEqual(len([call for call in self.queue_calls("queue.raise")
                              if call[1]["condition_key"] == "notify_worker"]), 1)
        self.assertEqual(self.supervisor._alarm_failure, "ValueError")

    def test_alarm_timeout_is_not_retried(self):
        calls = []

        def alarm(argv, deadline):
            calls.append((argv, deadline))
            return "timeout"

        def run(_now):
            raise ValueError()

        self.start_controlled(self.worker("queue_notify", run), alarm=alarm)
        self.advance_worker("queue_notify", 5)
        self.check()
        self.check()
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.supervisor._alarm_failure, "timeout")
        self.assertEqual(len(self.queue_calls("queue.raise")), 1)

    def test_missing_alarm_still_records_the_stall(self):
        def run(_now):
            raise ValueError()

        self.start_controlled(self.worker("queue_notify", run))
        self.advance_worker("queue_notify", 5)
        self.check()
        self.assertEqual(self.supervisor._alarm_failure, "alarm_unavailable")
        self.assertEqual(self.queue_calls("queue.raise")[0][1]["condition_key"], "notify_worker")

    def test_blocked_queue_does_not_hold_watchdog_or_duplicate(self):
        release, called = Event(), Event()
        self.releases.append(release)

        def block(args):
            called.set()
            if not release.wait(5):
                raise TimeoutError()
            return self.queue_result(args)

        def run(_now):
            raise ValueError()

        self.queue.run_effect = block
        name = "queue_lifecycle_ingest"
        self.start_controlled(self.worker(name, run))
        self.advance_worker(name, 5)
        with patch.object(supervision, "INBOX_WAIT_S", .05):
            self.check()
            self.assertTrue(called.is_set())
            self.check(60_000)
            status = self.supervisor.status()
            self.assertEqual(status.watchdog_last_check_ms, self.ms)
            self.assertEqual(status.oldest_entry_age_ms, 60_000)
            self.assertTrue(status.queue_thread_stalled)
            self.assertEqual(len(self.queue_calls("queue.raise")), 1)
            self.assertEqual(len(self.supervisor._outstanding), 1)
        release.set()


    @staticmethod
    def queue_result(args):
        return {"item_id": args["condition_key"]}


if __name__ == "__main__":
    unittest.main()
