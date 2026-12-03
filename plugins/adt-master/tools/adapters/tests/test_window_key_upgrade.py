"""Pinned Batch 49 regressions for stable Claude Code keys and monitor handoff."""

import contextlib
import fcntl
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import types
import unittest
from unittest import mock

from tools.adapters import connect, resolver, window, window_record
from tools.adapters.tests import test_connect
from tools.adapters.tests.test_relay_monitor import FollowProcessMixin, TmpEnv, follow_argv, load_script, ns


BEFORE = "Tue Nov 14 22:13:20 2023"
AFTER = "Tue Nov 14 22:13:27 2023"
BOOT = "1085065a-8cfd-4cb7-8527-38e8fa759cfd"
ENV = {"ADT_HOST": "claude-code", "CLAUDE_CODE_SESSION_ID": "window-key-test"}
REFUSAL = (
    "adt connect: this window's start time no longer matches its Claude Code record, "
    "which happens after the system clock changes; restart this Claude Code session, then run adt connect"
)


class HostKeyTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name) / "home"
        self.other = Path(temp.name) / "other"
        self.sessions = self.home / ".claude" / "sessions"
        self.sessions.mkdir(parents=True)
        self.rows = {10: (11, "python", 3), 11: (12, "sh", 4),
                     12: (14, "claude", 30), 14: (1, "claude", 40)}
        self.clock = 1700000000
        self.boot = BOOT
        self.record(12)

    def record(self, pid, start=BEFORE):
        (self.sessions / f"{pid}.json").write_text(json.dumps({"pid": pid, "procStart": start}))

    @contextlib.contextmanager
    def proc(self, monitor_window=None):
        isdir = os.path.isdir

        def read(path, *args, **kwargs):
            if path == "/proc/stat" and self.clock is not None:
                return io.StringIO(f"btime {self.clock}\n")
            if path == "/proc/sys/kernel/random/boot_id" and self.boot is not None:
                return io.StringIO(self.boot + "\n")
            if str(path).startswith("/proc/") and str(path).endswith("/stat"):
                pid = int(str(path).split("/")[2])
                if pid in self.rows:
                    parent, name, ticks = self.rows[pid]
                    return io.StringIO(f"{pid} ({name}) S {parent} " + "0 " * 17 + str(ticks))
            if str(path).startswith("/proc/"):
                raise FileNotFoundError(path)
            return open(path, *args, **kwargs)

        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(window.os.path, "isdir",
                                                  side_effect=lambda p: p == "/proc/self" or isdir(p)))
            stack.enter_context(mock.patch.object(window.os, "sysconf", return_value=100))
            for module in (window,) if monitor_window is None else (window, monitor_window):
                stack.enter_context(mock.patch.object(module, "open", side_effect=read, create=True))
            yield

    def identity(self, **extra):
        return window.window_identity(ENV, 10, sessions_dir=self.sessions, **extra)

    def write(self, key, *, home=None, seat="seat", host="claude-code"):
        record = window_record.WindowRecord(
            key, host, "window-key-test", seat, "fixture.implementer", "project",
            "/" + seat + ".key", "session-" + seat, 1, "/" + seat + ".ready", True, 1,
        )
        window_record.write(record, home=home or self.home)
        return record

    def resolved(self, *, home=None):
        return resolver.window_session(ENV, 10, home=home or self.home, sessions_dir=self.sessions)

    def stable(self, pid, ticks):
        return f"cc-{pid}-l{ticks}-{BOOT}"

    def test_key_step_and_exact_record(self):
        with self.proc():
            before = self.identity()
            self.assertEqual(before.pid, 12)
            record = self.write(before.key)
            self.clock += 7
            self.record(14, AFTER)
            # The outer ancestor is viable even under the predecessor's formatted key.
            for key in (self.stable(14, 40), f"cc-14-{window.lstart_epoch(AFTER)}"):
                self.write(key, seat="outer")
            got = self.resolved()
            self.assertIsNotNone(got)
            self.assertEqual(got.key_path, record.key_path, "rule 4 must not select the connected outer window")
            self.assertEqual(self.identity(home=self.home).key, before.key)

    def test_connect_then_resolver_uses_same_key_across_clock_step(self):
        fixture = test_connect.ConnectTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.home = self.home
        fixture.key = self.home / "fixture.key"
        fixture.key.touch(mode=0o600)
        fixture.ready = str(self.home / "fixture.ready")
        with (
            self.proc(),
            mock.patch.object(fixture, "module", return_value=connect),
            mock.patch.object(connect.os, "getpid", return_value=10),
        ):
            rc, _, stderr = fixture.run_connect(environ=ENV | {"ADT_READY_FILE": fixture.ready})
            self.assertEqual(rc, 0, stderr)
            self.clock += 7
            self.record(14, AFTER)
            resolved = self.resolved()
            self.assertIsNotNone(resolved)
            self.assertEqual(resolved.key_path, str(fixture.key))

    def assert_caller_key(self, gate, expected, *, clock_step=False):
        fixture = test_connect.ConnectTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.home = self.home
        fixture.key = self.home / "fixture.key"
        fixture.key.touch(mode=0o600)
        fixture.ready = str(self.home / "fixture.ready")
        rm = load_script()
        with (
            gate(rm.window),
            mock.patch.dict(os.environ, {"HOME": str(self.home)}, clear=True),
            mock.patch.object(fixture, "module", return_value=connect),
            mock.patch.object(connect.os, "getpid", return_value=10),
            mock.patch.object(window_record, "write", wraps=window_record.write) as write,
        ):
            rc, _, stderr = fixture.run_connect(environ=ENV | {"ADT_READY_FILE": fixture.ready})
            self.assertEqual(rc, 0, stderr)
            write.assert_called_once()
            connect_key = write.call_args.args[0].window_key
            if clock_step:
                self.clock += 7
            monitor = rm.follow_window("claude-code", ENV["CLAUDE_CODE_SESSION_ID"])
            self.assertEqual(getattr(monitor, "key", None), connect_key,
                             "monitor and connect must share the same key")
            self.assertEqual(connect_key, expected)
            with mock.patch.object(window_record, "read", wraps=window_record.read) as read:
                resolved = self.resolved()
            self.assertEqual(getattr(resolved, "key_path", None), str(fixture.key))
            self.assertEqual(read.call_args.args[0], connect_key, "resolver must read that exact window key")

    def test_all_three_callers_share_linux_key_across_clock_step(self):
        self.assert_caller_key(self.proc, self.stable(12, 30), clock_step=True)

    def test_all_three_callers_share_unchanged_macos_key(self):
        isdir = os.path.isdir
        rows = {pid: (row[0], row[1], BEFORE) for pid, row in self.rows.items()}

        @contextlib.contextmanager
        def macos(monitor_window):
            with (
                mock.patch.object(os.path, "isdir", side_effect=lambda p: p != "/proc/self" and isdir(p)),
                mock.patch.object(window, "ps_process_table", side_effect=lambda pid, _: rows.get(pid)),
                mock.patch.object(monitor_window, "ps_process_table", side_effect=lambda pid, _: rows.get(pid)),
            ):
                yield

        self.assert_caller_key(macos, f"cc-12-{window.lstart_epoch(BEFORE)}")

    @contextlib.contextmanager
    def macos_rule4(self, *, inner_start=AFTER):
        isdir = os.path.isdir
        rows = {pid: (row[0], row[1], BEFORE) for pid, row in self.rows.items()}
        self.record(12, inner_start)
        self.record(14, BEFORE)
        outer = self.write(f"cc-14-{window.lstart_epoch(BEFORE)}", seat="outer")
        with (
            mock.patch.object(os.path, "isdir", side_effect=lambda p: p != "/proc/self" and isdir(p)),
            mock.patch.object(window, "ps_process_table", side_effect=lambda pid, _: rows.get(pid)),
            mock.patch.object(Path, "home", return_value=self.home),
        ):
            yield outer

    def test_macos_stale_inner_without_exact_record_refuses_outer(self):
        with self.macos_rule4() as outer:
            self.write(f"cc-12-{window.lstart_epoch(AFTER)}", seat="old-inner")
            self.assertIsNone(self.resolved(), "resolver must not admit the outer window after an inner mismatch")
            found = self.identity()
            self.assertEqual(getattr(found, "reason", None), "start-mismatch")
            self.assertNotEqual(getattr(found, "key", None), outer.window_key)

    def test_macos_stale_inner_with_exact_record_keeps_inner(self):
        with self.macos_rule4():
            key = f"cc-12-{window.lstart_epoch(BEFORE)}"
            record = self.write(key, seat="inner")
            self.assertEqual(getattr(self.identity(), "key", None), key,
                             "the exact inner record must keep the walk from selecting the outer key")
            result = self.resolved()
            self.assertEqual(getattr(result, "key_path", None), record.key_path)

    def test_macos_mismatched_start_uses_only_caller_home(self):
        with self.macos_rule4():
            key = f"cc-12-{window.lstart_epoch(BEFORE)}"
            self.write(key, home=Path.home(), seat="other-home")
            found = self.identity(home=self.other)
            self.assertEqual(getattr(found, "reason", None), "start-mismatch")
            self.assertFalse(hasattr(found, "key"))
            self.assertIsNone(self.resolved(home=self.other))

    def test_macos_mismatched_start_refuses_another_host_at_exact_key(self):
        with self.macos_rule4():
            key = f"cc-12-{window.lstart_epoch(BEFORE)}"
            self.write(key, home=self.other, host="codex")
            found = self.identity(home=self.other)
            self.assertEqual(getattr(found, "reason", None), "start-mismatch")
            self.assertFalse(hasattr(found, "key"))
            self.assertIsNone(self.resolved(home=self.other))

    def test_connect_uses_mismatch_row_system_not_a_second_proc_probe(self):
        with self.macos_rule4():
            macos = self.identity()
        self.record(12)
        with self.proc():
            self.clock += 7
            linux = self.identity()
        macos_message = ("adt connect: this window's start time no longer matches its Claude Code record; "
                         "restart this Claude Code session, then run adt connect")
        for identity, probe_result, message in ((macos, True, macos_message), (linux, False, REFUSAL)):
            with (
                self.subTest(opposite_proc_probe=probe_result),
                mock.patch.object(window, "window_identity", return_value=identity),
                mock.patch.object(connect.os.path, "isdir", return_value=probe_result) as probe,
            ):
                rc, output = self.connect_refusal()
                self.assertEqual(output, message)
                self.assertNotEqual(rc, 0)
                probe.assert_not_called()

    def test_macos_same_second_keeps_identical_key(self):
        with self.macos_rule4(inner_start=BEFORE.replace("Nov ", "Nov  ")):
            self.assertEqual(getattr(self.identity(), "key", None), f"cc-12-{window.lstart_epoch(BEFORE)}")

    def test_macos_connect_refusal_does_not_blame_the_clock(self):
        with self.macos_rule4():
            rc, message = self.connect_refusal()
        self.assertEqual(message,
                         "adt connect: this window's start time no longer matches its Claude Code record; "
                         "restart this Claude Code session, then run adt connect")
        self.assertNotEqual(rc, 0)

    def test_inner_miss_stops_and_cannot_read_outer_seat(self):
        with self.proc():
            self.clock += 7
            self.record(14, AFTER)
            for key in (self.stable(14, 40), f"cc-14-{window.lstart_epoch(AFTER)}"):
                self.write(key, seat="outer")
            self.assertIsNone(self.resolved())
            self.assertEqual(getattr(self.identity(), "reason", None), "start-mismatch")

    def test_home_used_for_both_identity_and_resolver(self):
        with self.proc():
            self.clock += 7
            record = self.write(self.stable(12, 30))
            self.write(self.stable(14, 40), home=self.other, seat="outer")
            self.assertIsNone(self.resolved(home=self.other))
            candidate = self.resolved(home=self.home)
            self.assertIsNotNone(candidate)
            self.assertEqual(candidate.key_path, record.key_path)

    def test_unresolved_like_value_cannot_supply_key(self):
        with mock.patch.object(window, "window_identity",
                               return_value=types.SimpleNamespace(key="cc-12-decoy",
                                                                  reason="start-mismatch")):
            self.write("cc-12-decoy", seat="decoy")
            self.assertIsNone(self.resolved())

    def test_same_second_different_ticks_get_different_keys(self):
        with self.proc():
            before = self.identity()
            self.rows[12] = (14, "claude", 31)
            after = self.identity()
            self.assertNotEqual(before.key, after.key)
            self.assertEqual(before.proc_start_utc, after.proc_start_utc)

    def test_missing_btime_can_use_exact_record(self):
        with self.proc():
            self.clock = None
            record = self.write(self.stable(12, 30))
            got = self.resolved()
            self.assertIsNotNone(got)
            self.assertEqual(got.key_path, record.key_path)

    def test_missing_boot_id_does_not_issue_a_key(self):
        with self.proc():
            self.boot = None
            self.assertEqual(getattr(self.identity(), "reason", None), "identity-unreadable")

    def test_base_legacy_key_is_not_read(self):
        with self.proc():
            legacy = f"cc-12-{window.lstart_epoch(BEFORE)}"
            self.write(legacy)
            with mock.patch.object(window_record, "read", wraps=window_record.read) as read:
                self.assertIsNone(self.resolved())
            self.assertNotIn(legacy, [call.args[0] for call in read.call_args_list])

    def test_macos_key_matches_base_seconds(self):
        isdir = os.path.isdir
        rows = {10: (11, "python", BEFORE), 11: (12, "zsh", BEFORE),
                12: (1, "claude", BEFORE)}
        with mock.patch.object(window.os.path, "isdir", side_effect=lambda p: p != "/proc/self" and isdir(p)):
            result = self.identity(process_table=rows.get)
        self.assertEqual(result.key, f"cc-12-{window.lstart_epoch(BEFORE)}")

    def test_codex_thread_key_unchanged(self):
        env = {"ADT_HOST": "codex", "CODEX_THREAD_ID": "window-key-thread"}
        identity = window.window_identity(env, 10, process_table=mock.Mock(
            side_effect=AssertionError("Codex key must not inspect ancestry"),
        ))
        self.assertEqual((identity.key, identity.thread_id), ("cx-window-key-thread", "window-key-thread"))

    def test_exact_key_lookup_miss_returns_no_session(self):
        with self.proc():
            self.assertIsNone(self.resolved())

    def test_unreadable_target_stat_with_no_candidate_returns_no_identity(self):
        self.rows.clear()
        with self.proc():
            self.assertIsNone(self.identity())

    def test_bad_macos_start_never_yields_pid_only_key(self):
        isdir = os.path.isdir
        with mock.patch.object(window.os.path, "isdir", side_effect=lambda p: p != "/proc/self" and isdir(p)):
            result = self.identity(process_table=lambda p: {10: (11, "python", "bad"),
                                   11: (12, "zsh", "bad"), 12: (1, "claude", "bad")}.get(p))
        self.assertEqual(getattr(result, "reason", None), "identity-unreadable")
        self.assertFalse(hasattr(result, "key"))

    def connect_refusal(self):
        with (
            mock.patch.object(connect.os, "getpid", return_value=10),
            contextlib.redirect_stderr(io.StringIO()) as err,
        ):
            rc = connect.run_connect(ns(key="unused"), ENV, open_client=mock.Mock(),
                                     home=self.home)
        return rc, err.getvalue().strip()

    def test_first_and_old_only_connect_after_step_refuse_with_recovery(self):
        with self.proc():
            self.clock += 7
            for old_only in (False, True):
                with self.subTest(old_only=old_only):
                    if old_only:
                        self.write(f"cc-12-{window.lstart_epoch(BEFORE)}")
                    rc, message = self.connect_refusal()
                    self.assertNotEqual(rc, 0)
                    self.assertEqual(message, REFUSAL)

    def test_unreadable_boot_does_not_claim_start_mismatch(self):
        with self.proc():
            self.boot = None
            self.assertEqual(self.connect_refusal()[1],
                             "adt connect: this window could not be identified")


class OwnershipTests(FollowProcessMixin, TmpEnv):
    def lockpath(self, session="psess"):
        return self.rm.note_dir() / (session + ".leader")

    @contextlib.contextmanager
    def old_lock(self):
        fd = os.open(self.lockpath(), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield
        finally:
            os.close(fd)

    def window_lock_paths(self):
        return sorted((Path.home() / ".adt" / "windows").glob("*.lock"))

    def seeded(self):
        store = self.rm.NoteStore("psess")
        store.update(lambda note: note.update(
            leader={"pid": os.getpid(), "instance": "keep", "start_time": "owned"},
            window="sess-psess", frame={"instance": "keep"}, progress={"/fixture": {"file": "r1"}},
        ))
        return store

    def test_held_297_lock_is_silent_and_preserves_note(self):
        store = self.seeded()
        before = store.path.read_bytes()
        with self.old_lock():
            p = self.spawn(extra_env={"ADT_HOST": "codex", "CODEX_THREAD_ID": "mixed"})
            # The base is allowed to reach its startup path so we observe a note write or a live contender.
            deadline = time.monotonic() + 10
            while (p.poll() is None and store.path.read_bytes() == before
                   and not self.window_lock_paths() and time.monotonic() < deadline):
                time.sleep(0.025)
            self.assertEqual(self.window_lock_paths(), [], "second copy must not create or hold a window lock")
            self.assertEqual(store.path.read_bytes(), before)
            self.assertEqual(p.wait(timeout=10), 0)
            self.assertEqual(p.stdout.read(), b"")

    def test_unresolved_beside_owner_leaves_note_untouched(self):
        rm = self.rm
        store = self.seeded()
        before = store.path.read_bytes()
        unresolved = getattr(rm.window, "Unresolved", lambda reason: None)("start-mismatch")
        with (
            self.old_lock(),
            mock.patch.object(rm, "follow_window", return_value=unresolved),
            mock.patch.object(rm, "WindowLock", side_effect=AssertionError("window lock entered")),
        ):
            self.assertEqual(rm.follow(ns(session="psess", host="claude-code")), 0)
        self.assertEqual(store.path.read_bytes(), before)
        self.assertEqual(self.window_lock_paths(), [], "unresolved duplicate must not touch a window lock")

    def test_unresolved_without_owner_reports_without_window_or_session_follower(self):
        rm = self.rm
        unresolved = getattr(rm.window, "Unresolved", lambda reason: None)("start-mismatch")
        acquire = rm.WindowLock.acquire

        def refuse_after_probe(lock):
            # Keep the predecessor's fallback from entering a live follow loop,
            # but let its real lock attempt leave observable filesystem evidence.
            if acquire(lock):
                lock.release()
            return False

        with (
            mock.patch.object(rm, "follow_window", return_value=unresolved),
            mock.patch.object(rm.WindowLock, "acquire", refuse_after_probe),
        ):
            rm.follow(ns(session="psess", host="claude-code"))
        self.assertEqual(self.window_lock_paths(), [], "unresolved start must not acquire a fallback window lock")
        note = rm.NoteStore("psess").load()
        self.assertEqual(note["phase"], "unavailable")
        self.assertEqual(note["reason"], "window-identity-unreadable")

    def test_two_starting_different_windows_in_one_session_admit_one_owner(self):
        gate = self.base / "ownership-gate"
        children = []
        for index in range(2):
            target = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
            self.addCleanup(target.wait, timeout=10)
            self.addCleanup(target.kill)
            ready = self.base / f"ownership-ready-{index}"
            launcher = (
                "import os,pathlib,sys,time; "
                "gate,ready=map(pathlib.Path,sys.argv[1:3]); "
                "ready.touch(); "
                "exec('while not gate.exists(): time.sleep(.01)'); "
                "os.execv(sys.executable,[sys.executable,*sys.argv[3:]])"
            )
            p = subprocess.Popen([sys.executable, "-c", launcher, str(gate), str(ready),
                                  *follow_argv(target.pid)[1:]],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self.addCleanup(p.wait, timeout=10)
            self.addCleanup(p.kill)
            children.append((p, ready))
        deadline = time.monotonic() + 10
        while not all(ready.exists() for _, ready in children) and time.monotonic() < deadline:
            time.sleep(.025)
        self.assertTrue(all(ready.exists() for _, ready in children))
        gate.touch()
        deadline = time.monotonic() + 10
        while all(p.poll() is None for p, _ in children) and time.monotonic() < deadline:
            time.sleep(.025)
        self.assertEqual(sorted(p.poll() == 0 for p, _ in children), [False, True])
        self.assertEqual(sum(p.poll() is None for p, _ in children), 1)
        loser = next(p for p, _ in children if p.poll() == 0)
        self.assertEqual(loser.wait(timeout=10), 0)

    def test_follow_window_does_not_read_window_override(self):
        rm = self.rm
        ancestry = rm.window.Window("claude-code", "cc-12-100", 12, BEFORE, None, "host-record")
        fake_env = {"ADT_WINDOW_PID": "13", "ADT_WINDOW_START": BEFORE}
        with (mock.patch.dict(os.environ, fake_env),
              mock.patch.object(rm.window, "window_identity", return_value=ancestry) as resolve):
            self.assertIs(rm.follow_window("claude-code", "psess"), ancestry)
        resolve.assert_called_once()
        self.assertEqual(resolve.call_args.args[1], os.getpid())
        shipped = Path(rm.__file__).read_text()
        for name in fake_env:
            self.assertNotIn(name, shipped)

    def assert_release_order(self, *, refuse_after_acquire):
        rm = self.rm
        window_key = "cc-23-100"
        found = rm.window.Window("claude-code", window_key, 23, BEFORE, None, "structural")
        releases = []
        session_fds = set()
        open_fd, close_fd = os.open, os.close
        release_window = rm.WindowLock.release
        path = self.lockpath()

        def capture_open(filename, *args, **kwargs):
            fd = open_fd(filename, *args, **kwargs)
            if str(filename) == str(path):
                session_fds.add(fd)
            return fd

        def capture_close(fd):
            if fd in session_fds:
                releases.append("session")
                session_fds.remove(fd)
            return close_fd(fd)

        def capture_window(lock):
            if lock._fd is not None:
                releases.append("window")
            return release_window(lock)

        watch = mock.Mock()
        watch.gone.return_value = True
        refuse = (mock.patch.object(rm.WindowLock, "stamp", return_value=False)
                  if refuse_after_acquire else contextlib.nullcontext())
        with (
            refuse,
            mock.patch.object(rm, "follow_window", return_value=found),
            mock.patch.object(rm.window, "ExitWatch", return_value=watch),
            mock.patch.object(rm, "_finish_window_session", return_value=True),
            mock.patch.object(rm.WindowLock, "release", capture_window),
            mock.patch.object(rm.os, "open", side_effect=capture_open),
            mock.patch.object(rm.os, "close", side_effect=capture_close),
            mock.patch.object(rm, "stop_line"),
        ):
            self.assertEqual(rm.follow(ns(session="psess", host="claude-code")), 0)
        self.assertEqual(releases, ["window", "session"])

    def test_normal_stop_releases_window_then_session(self):
        self.assert_release_order(refuse_after_acquire=False)

    def test_refused_start_releases_owned_window_before_session(self):
        self.assert_release_order(refuse_after_acquire=True)

    def test_refused_window_start_leaves_window_held_and_session_available(self):
        rm = self.rm
        key = "cc-23-100"
        owner = rm.WindowLock(key)
        self.assertTrue(owner.acquire())
        self.addCleanup(owner.release)
        found = rm.window.Window("claude-code", key, 23, BEFORE, None, "structural")
        with mock.patch.object(rm, "follow_window", return_value=found):
            self.assertEqual(rm.follow(ns(session="psess", host="claude-code")), 0)
        self.assertFalse(rm.WindowLock(key).acquire())
        with self.old_lock():
            pass

    def test_status_never_attempts_session_lock(self):
        rm = self.rm
        store = self.seeded()
        before = store.path.read_bytes()
        real_open = os.open

        def guarded(path, *args, **kw):
            self.assertNotEqual(str(path), str(self.lockpath()))
            return real_open(path, *args, **kw)

        for holder in (contextlib.nullcontext, self.old_lock):
            with self.subTest(holder=holder), holder():
                with mock.patch.object(rm.os, "open", side_effect=guarded), contextlib.redirect_stdout(io.StringIO()):
                    rm.status(ns(session="psess", plugin_root=None))
                    rm.readiness(store)
                self.assertEqual(store.path.read_bytes(), before)
                if holder != contextlib.nullcontext:
                    fd = os.open(self.lockpath(), os.O_RDWR)
                    try:
                        with self.assertRaises(BlockingIOError, msg="status must leave the session owner held"):
                            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    finally:
                        os.close(fd)


class StableExitTests(unittest.TestCase):
    def run_watch(self, evidence, observation, *, with_fd=True):
        events = []

        def read(_pid):
            events.append("read")
            return observation

        def open_fd(_pid):
            events.append("pidfd")
            return os.open(os.devnull, os.O_RDONLY)

        fake_select = types.SimpleNamespace(select=lambda *_: ([], [], []))
        fake_os = types.SimpleNamespace(
            path=types.SimpleNamespace(isdir=lambda p: p == "/proc/self"),
            kill=lambda *_: events.append("signal0"), close=os.close,
        )
        if with_fd:
            fake_os.pidfd_open = open_fd
        with mock.patch.object(window, "select", fake_select), mock.patch.object(window, "os", fake_os):
            watch = window.ExitWatch(123, evidence, start_reader=read)
            try:
                return watch.gone(), events
            finally:
                watch.close()

    def test_pidfd_opens_before_identity_is_read(self):
        same = f"linux:{BOOT}:30" if "start_id" in window.Window.__dataclass_fields__ else BEFORE
        gone, events = self.run_watch(same, same)
        self.assertFalse(gone)
        self.assertEqual(events, ["pidfd", "read"])

    def test_bound_pidfd_and_stable_start_survive_formatted_clock_step(self):
        # The pre-change interface uses the formatted value. The new interface carries
        # the selected window's start_id, which does not change when btime moves.
        fields = window.Window.__dataclass_fields__
        stable = f"linux:{BOOT}:30"
        evidence = stable if "start_id" in fields else BEFORE
        observation = stable if "start_id" in fields else AFTER
        gone, events = self.run_watch(evidence, observation)
        self.assertFalse(gone)
        self.assertEqual(events, ["pidfd", "read"])

    def test_linux_watch_controls(self):
        modern = "start_id" in window.Window.__dataclass_fields__
        expected, reused = (f"linux:{BOOT}:30", f"linux:{BOOT}:31") if modern else (BEFORE, AFTER)
        self.assertFalse(self.run_watch(expected, None)[0])
        self.assertTrue(self.run_watch(expected, reused)[0])
        gone, events = self.run_watch(expected, expected, with_fd=False)
        self.assertFalse(gone)
        self.assertEqual(events, ["read", "signal0"])


if __name__ == "__main__":
    unittest.main()
