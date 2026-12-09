"""Teardown custody at the store boundaries, with real files and kernel locks."""

import ast
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from relay_engine import api_client, api_protocol
from tools.adapters.tests.test_relay_monitor import load_script


ADAPTERS = Path(__file__).resolve().parents[1]
# Bound a hung child only. The test checks the pending end left after death.
DEATH_CHILD_HANG_GUARD_SECONDS = 60
HOLDER = """
import fcntl, os, sys
fd = os.open(sys.argv[1], os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
fcntl.flock(fd, fcntl.LOCK_EX)
print("held", flush=True)
sys.stdin.buffer.read()
os.close(fd)
"""
DEATH = """
import os, sys, signal, time
from tools.adapters.tests.test_relay_monitor import load_script
rm = load_script()
import pending_ends
original = pending_ends.write
def write_then_die(record, *, home):
    original(record, home=home)
    os.kill(os.getpid(), signal.SIGKILL)
pending_ends.write = write_then_die
rm._finish_window_session("cx-window", "codex", end=time.monotonic() + 2)
"""


class Service:
    """One session, which cannot resume once an end is applied."""

    def __init__(self):
        self.calls = []
        self.applied = []
        self.on_end = None

    def open(self, ready, *, deadline):
        self.calls.append(("open", ready))
        return self

    def call(self, name, payload, *, deadline):
        self.calls.append((name, payload.get("operation_key")))
        if name == "session.resume" and self.applied:
            registry, _ = api_client._registry_and_digest()
            wire = api_protocol.api_error(registry, "session_not_current")
            return api_client.ApiErrorValue(wire["code"], wire["class"], wire["cause"], wire["remedy"])
        if name == "session.end":
            self.applied.append(payload["operation_key"])
            if self.on_end:
                self.on_end()
        return {}

    def close(self):
        pass


class StoreLocksTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.dict(os.environ, {"HOME": str(self.home)}))
        self.rm = load_script()
        import pending_ends
        import window_record
        self.pending, self.windows = pending_ends, window_record
        self.window = window_record.WindowRecord(
            "cx-window", "codex", "host", "seat", "pair.implementer", "project",
            "fixture.key", "session", 7, "fixture.ready", True, 1,
        )
        self.windows.write(self.window, home=self.home)
        self.service = Service()
        self.enterContext(mock.patch.object(self.rm, "_session_api", return_value=api_client))
        self.enterContext(mock.patch.object(api_client, "read_key_file",
                                           return_value=api_client.SeatKey("test", "fixture")))
        self.enterContext(mock.patch.object(api_client, "read_ready_file", side_effect=lambda p: p))
        self.enterContext(mock.patch.object(api_client.ApiClient, "open", side_effect=self.service.open))

    def claim(self, budget=4):
        return self.rm._finish_window_session("cx-window", "codex", end=time.monotonic() + budget)

    def record(self):
        return self.windows.read("cx-window", home=self.home)

    def records(self):
        return self.pending._scan(home=self.home)[0]

    def seed_pending(self):
        p = self.pending.PendingEnd("codex", "host", "project", "session", 7, "fixture.key",
                                   1, None, False, 0, "seed-key", "fixture.ready")
        self.pending.write(p, home=self.home)
        return p

    def sender(self, *, share=2):
        return self.pending.drain_share(open_record=lambda *, deadline: self.service, ready_path="fixture.ready",
                                        home=self.home, share_s=share, clock=time)

    def attempt(self, pe, *, client_for=None):
        return self.pending._attempt(
            pe, home=self.home, clock=time, deadline_for=lambda: time.monotonic() + 2,
            client_for=client_for or (lambda _: self.service),
        )

    @contextmanager
    def held_by_child(self, store):
        folder = self.home / ".adt" / store
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        with subprocess.Popen([sys.executable, "-c", HOLDER, str(folder)],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE) as child:
            try:
                self.assertTrue(select.select([child.stdout], [], [], 3)[0])
                self.assertEqual(child.stdout.readline(), b"held\n")
                yield
            finally:
                child.stdin.close()
                try:
                    child.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait()

    def test_claim_spares_a_published_successor(self):
        successor = replace(self.window, session_id="successor", generation=8)
        read = self.rm._read_matching_window

        def capture_then_publish(*args, **kwargs):
            captured = read(*args, **kwargs)
            self.windows.write(successor, home=self.home)
            return captured

        with mock.patch.object(self.rm, "_read_matching_window", side_effect=capture_then_publish):
            self.assertFalse(self.claim())
        self.assertEqual(self.record(), successor)
        self.assertEqual(self.records(), [])
        self.assertEqual(self.service.calls, [])

    def test_sender_waits_out_a_live_claim(self):
        # Run the sender immediately after the pending write, before the mark.
        # Without the pending lock the sender steals the record from the claim.
        mark_name = ("mark_not_connected_if" if hasattr(self.windows, "mark_not_connected_if")
                     else "mark_not_connected")
        mark = getattr(self.windows, mark_name)

        def send_before_mark(*args, **kwargs):
            records = self.records()
            self.assertEqual(len(records), 1, "pending publication must precede the mark")
            pe, = records
            self.assertIsNone(self.attempt(pe))
            self.assertEqual(self.records(), [pe])
            self.assertEqual(self.service.calls, [])
            return mark(*args, **kwargs)

        with mock.patch.object(self.windows, mark_name, side_effect=send_before_mark):
            self.assertTrue(self.claim())
        self.assertEqual(len(self.service.applied), 1)
        self.assertEqual(self.records(), [])

    def test_lost_stamp_reaches_no_call(self):
        newer = []
        try:
            import store_lock
        except ImportError:
            self.assertTrue(self.claim())
        else:
            original = store_lock.held

            @contextmanager
            def supersede_before_stamp(store, **kwargs):
                if store == store_lock.PENDING_ENDS and not self.record().connected and not newer:
                    with original(store, **kwargs):
                        pe, = self.records()
                        newer.append(replace(pe, operation_key="other-key"))
                        self.pending.write(newer[0], home=self.home)
                with original(store, **kwargs):
                    yield

            with mock.patch.object(store_lock, "held", side_effect=supersede_before_stamp):
                self.assertTrue(self.claim())
        self.assertFalse(self.record().connected)
        self.assertEqual(len(newer), 1)
        self.assertEqual(self.records(), newer)
        self.assertEqual(self.service.calls, [])

    def test_teardown_claim_holds_a_successor_writer_out(self):
        import fcntl
        successor = replace(self.window, session_id="successor", generation=8)
        attempted = threading.Event()
        acquired_early = []
        folder = self.home / ".adt/windows"
        mark_name = ("mark_not_connected_if" if hasattr(self.windows, "mark_not_connected_if")
                     else "mark_not_connected")
        mark = getattr(self.windows, mark_name)

        def publish():
            fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
            try:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    acquired_early.append(False)
                    attempted.set()
                    fcntl.flock(fd, fcntl.LOCK_EX)
                else:
                    acquired_early.append(True)
                    attempted.set()
                self.windows.write(successor, home=self.home)
            finally:
                os.close(fd)

        # Wrap the boundary between the comparison and the mark, not transport.
        with ThreadPoolExecutor(max_workers=1) as pool:
            writers = []

            def at_mark(*args, **kwargs):
                writers.append(pool.submit(publish))
                self.assertTrue(attempted.wait(2))
                self.assertEqual(acquired_early, [False])
                return mark(*args, **kwargs)

            with mock.patch.object(self.windows, mark_name, side_effect=at_mark):
                self.assertTrue(self.claim())
            writers[0].result(timeout=2)
        self.assertEqual(self.record(), successor)

    def assert_second_key_is_refused(self, first):
        self.assertEqual(self.sender().deleted, 1)
        self.assertEqual(self.service.applied, [first.operation_key])
        self.assertEqual(self.records(), [])
        self.service.calls.clear()
        keys = []
        transport = self.rm._send_window_end

        def observe(record, pending, *, end, drop):
            self.assertFalse(drop, "a Codex teardown is not a Claude conversation drop")
            keys.append(pending.operation_key)
            return transport(record, pending, end=end, drop=drop)

        with mock.patch.object(self.rm, "_send_window_end", side_effect=observe):
            self.assertTrue(self.claim())
        self.assertEqual(len(keys), 1)
        self.assertNotEqual(keys[0], first.operation_key)
        self.assertEqual(self.service.calls, [("open", "fixture.ready"), ("session.resume", None)])
        self.assertEqual(self.service.applied, [first.operation_key])
        self.assertEqual(self.records(), [])
        self.assertFalse(self.record().connected)

    def test_second_key_after_a_failed_mark_ends_nothing(self):
        path = self.home / ".adt/windows/cx-window.json"
        original = path.read_bytes()
        with mock.patch.object(self.windows, "write", side_effect=OSError("failed mark")):
            self.assertFalse(self.claim())
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(self.service.calls, [])
        first, = self.records()
        self.assert_second_key_is_refused(first)

    def test_second_key_after_a_death_ends_nothing(self):
        child = subprocess.run(
            [sys.executable, "-c", DEATH],
            timeout=DEATH_CHILD_HANG_GUARD_SECONDS, capture_output=True,
        )
        self.assertEqual(child.returncode, -signal.SIGKILL, child.stderr)
        self.assertEqual(self.record(), self.window)
        first, = self.records()
        self.assertIsNone(first.last_attempt_ms)
        self.assert_second_key_is_refused(first)

    def test_one_key_per_generation_across_delete(self):
        for schedule in ("after-delete", "together"):
            with self.subTest(schedule=schedule):
                self.windows.write(self.window, home=self.home)
                self.service.calls.clear()
                self.service.applied.clear()
                capture = self.rm._read_matching_window
                both = threading.Barrier(2)
                first_done = threading.Event()
                original = self.pending.write
                keys = []

                def capture_both(*args, **kwargs):
                    record = capture(*args, **kwargs)
                    both.wait(timeout=2)
                    if schedule == "after-delete" and threading.current_thread().name.endswith("_1"):
                        self.assertTrue(first_done.wait(2))
                    return record

                def capture_key(pe, *, home):
                    keys.append(pe.operation_key)
                    return original(pe, home=home)

                def first():
                    try:
                        return self.claim()
                    finally:
                        first_done.set()

                with (mock.patch.object(self.rm, "_read_matching_window", side_effect=capture_both),
                      mock.patch.object(self.pending, "write", side_effect=capture_key),
                      ThreadPoolExecutor(max_workers=2) as pool):
                    a = pool.submit(first)
                    b = pool.submit(self.claim)
                    self.assertCountEqual([a.result(timeout=5), b.result(timeout=5)], [True, False])
                self.assertEqual(len(set(keys)), 1)
                self.assertEqual(self.service.applied, [keys[0]])
                self.assertEqual(self.records(), [])

    def test_sender_keeps_a_newer_record(self):
        # Replace after the outcome lock begins but before the compare. A
        # mutant that compares outside that lock deletes the replacement.
        from contextlib import nullcontext
        try:
            import store_lock
        except ImportError:
            store_lock = None
        pe = self.seed_pending()
        newer = replace(pe, operation_key="newer-key")
        calls = self.service.calls

        @contextmanager
        def interrupt_before_compare(store, **kwargs):
            inner = store_lock_held(store, **kwargs) if store_lock else nullcontext()
            if calls:
                with store_lock_held(store, **kwargs):
                    self.pending.write(newer, home=self.home)
            with inner:
                yield

        if store_lock is None:
            # No locked outcome transition on the base.
            self.assertEqual(self.attempt(pe), "kept")
        else:
            store_lock_held = store_lock.held
            with mock.patch.object(store_lock, "held", side_effect=interrupt_before_compare):
                self.assertEqual(self.attempt(pe), "kept")
        self.assertEqual(self.records(), [newer])
        self.assertEqual(self.service.applied, [pe.operation_key])

    def test_busy_acquire_preserves_existing_directory_mode(self):
        import stat
        import store_lock

        store = store_lock.WINDOWS
        folder = self.home / ".adt" / store
        folder.chmod(0o750)
        self.assertEqual(folder.stat().st_uid, os.getuid())
        self.assertEqual(stat.S_IMODE(folder.stat().st_mode), 0o750)
        with self.held_by_child(store):
            with self.assertRaises(store_lock.StoreLockBusy):
                with store_lock.held(store, home=self.home, deadline=time.monotonic() + 0.1):
                    self.fail("contender acquired the store while the child held it")
            self.assertEqual(stat.S_IMODE(folder.stat().st_mode), 0o750)

    def test_lock_expiry_outcomes(self):
        for store in ("windows", "pending-ends"):
            with self.subTest(claim=store), self.held_by_child(store):
                start = time.monotonic()
                self.assertFalse(self.claim(budget=0.23))
                self.assertLess(time.monotonic() - start, 0.38)
                self.assertEqual(self.record(), self.window)
                self.assertEqual(self.records(), [])
                self.assertEqual(self.service.calls, [])

        pe = self.seed_pending()
        with self.held_by_child("pending-ends"):
            self.assertIsNone(self.attempt(pe))
        self.assertEqual(self.records(), [pe])
        self.assertEqual(self.service.calls, [])

        holder = None

        def hold_outcome():
            nonlocal holder
            holder = self.held_by_child("pending-ends")
            holder.__enter__()

        self.service.on_end = hold_outcome
        try:
            self.assertEqual(self.attempt(pe), "kept")
        finally:
            if holder is not None:
                holder.__exit__(None, None, None)
        stamped, = self.records()
        self.assertEqual(stamped.operation_key, pe.operation_key)
        self.assertIsNotNone(stamped.last_attempt_ms)
        self.assertEqual(self.service.applied, [pe.operation_key])

    def test_teardown_stamp_and_outcome_expiry_keep_the_claim(self):
        try:
            import store_lock
        except ImportError:
            self.assertTrue(self.claim())
            self.assertEqual(self.service.calls, [])
            return
        original = store_lock.held

        for boundary in ("stamp", "outcome"):
            with self.subTest(boundary=boundary):
                self.windows.write(self.window, home=self.home)
                self.service.calls.clear()
                self.service.applied.clear()
                for pe in self.records():
                    with original(store_lock.PENDING_ENDS, home=self.home, deadline=None):
                        self.assertTrue(self.pending.replace_if(pe, None, home=self.home))
                before = []

                @contextmanager
                def held(store, **kwargs):
                    if (store == store_lock.PENDING_ENDS and not self.record().connected
                            and bool(self.service.calls) == (boundary == "outcome")):
                        before.extend(self.records())
                        with self.held_by_child(store), original(store, **kwargs):
                            self.fail("a competing process holds the store")
                    else:
                        with original(store, **kwargs):
                            yield

                with mock.patch.object(store_lock, "held", side_effect=held):
                    self.assertTrue(self.claim())
                self.assertFalse(self.record().connected)
                pe, = before
                self.assertEqual(self.records(), [pe])
                if boundary == "stamp":
                    self.assertIsNone(pe.last_attempt_ms)
                    self.assertEqual(self.service.calls, [])
                else:
                    self.assertIsNotNone(pe.last_attempt_ms)
                    self.assertEqual(self.service.applied, [pe.operation_key])

    def test_store_locks_keep_their_order(self):
        def path(expr):
            if isinstance(expr, ast.Name):
                return expr.id
            if isinstance(expr, ast.Attribute):
                return path(expr.value) + "." + expr.attr
            return ""

        def locks(node):
            if isinstance(node, ast.With):
                return [path(item.context_expr.args[0]).split(".")[-1]
                        for item in node.items if isinstance(item.context_expr, ast.Call)
                        and path(item.context_expr.func) == "store_lock.held"
                        and item.context_expr.args]
            return []

        def violations(tree):
            errors = []
            for node in ast.walk(tree):
                for outer in locks(node):
                    for statement in node.body:
                        for child in ast.walk(statement):
                            if outer == "PENDING_ENDS" and "WINDOWS" in locks(child):
                                errors.append("reverse lock order")
                            if isinstance(child, ast.Call) and path(child.func) == "seat_record.transaction":
                                errors.append("seat transaction under store lock")
            return errors

        locks_seen = []
        for source in sorted(ADAPTERS.glob("*.py")):
            tree = ast.parse(source.read_text(), filename=str(source))
            self.assertEqual(violations(tree), [], str(source))
            locks_seen.extend(lock for node in ast.walk(tree) for lock in locks(node))
        self.assertEqual(set(locks_seen), {"WINDOWS", "PENDING_ENDS"})
        mutant = ast.parse("with store_lock.held(store_lock.PENDING_ENDS):\n"
                           "    with store_lock.held(store_lock.WINDOWS):\n        pass\n")
        self.assertEqual(violations(mutant), ["reverse lock order"])
