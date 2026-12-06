# tools/adapters/tests/test_relay_monitor.py
import ast
import base64
import copy
import contextlib
import dataclasses
import errno
import importlib.util
import io
import json
import os
import pathlib
import re
import select
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock
from typing import Mapping

HERE = pathlib.Path(__file__).resolve().parent
SCRIPT = HERE.parent / "relay-monitor.py"
WINDOW_FIXTURE = HERE / "window_follow_fixture.py"


def follow_argv(pid=None, start=None, *, session="psess", script=SCRIPT):
    base = [sys.executable, str(script)]
    if pid is not None:
        base = [sys.executable, str(WINDOW_FIXTURE), str(script), str(pid), start or ""]
    return [*base, "follow", "--host", "claude-code", "--session", session]
REPO = HERE.parent.parent.parent
STARTUP_WAIT_SECONDS = 10.0


def load_script():
    spec = importlib.util.spec_from_file_location("relay_monitor", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules["relay_monitor"] = module
    spec.loader.exec_module(module)
    return module


INLINE_ROOT_READS_SOURCE = """\
import errno
def _inline_root_call(fn):
    try:
        return m.RootResult("ok", fn())
    except OSError as exc:
        return m.RootResult("failed", detail=errno.errorcode.get(exc.errno, type(exc).__name__), exc=exc)
    except BaseException as exc:
        return m.RootResult("failed", detail=type(exc).__name__, exc=exc)
m.bounded_root_call = _inline_root_call
"""


@contextlib.contextmanager
def inline_root_reads(module):
    original = module.bounded_root_call
    exec(INLINE_ROOT_READS_SOURCE, {"m": module})
    try:
        yield
    finally:
        module.bounded_root_call = original


INLINE_ROOT_READS_CLASSES = frozenset({"BindTests", "BindOrderTests", "PanelFoldTests"})
REAL_ROOT_READS = {
    "BindTests.test_discovery_stall_is_typed": "stalled discovery read is the subject",
    "BindTests.test_path_check_stall_is_typed": "stalled path check or INDEX read is the subject",
    "BindTests.test_three_concurrent_hooks_one_stalled_child_fails_the_assertion": "a child with a spent budget is the subject",
    "BindOrderTests.test_hook_stall_points_return_within_bound": "hook stall points answering within the budget are the subject",
    "BindOrderTests.test_hook_budget_is_shared_across_stall_points": "shared root budget is the subject",
    "PanelFoldTests.test_operator_budget_is_per_root": "per-root budget is the subject",
    "PanelFoldTests.test_failed_thread_start_leaves_no_outstanding_mark": "bounded_root_call thread start is the subject",
}


def root_reads_inline(test_id: str) -> bool:
    return test_id.split(".", 1)[0] in INLINE_ROOT_READS_CLASSES and test_id not in REAL_ROOT_READS


LAUNCHER_SOURCE = """\
import importlib.util, sys
path = sys.argv[1]
sys.argv = sys.argv[1:]
spec = importlib.util.spec_from_file_location("relay_monitor", path)
m = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = m
spec.loader.exec_module(m)
""" + INLINE_ROOT_READS_SOURCE + "\nraise SystemExit(m.main(sys.argv[1:]))\n"


def inline_script_argv(*args: str) -> list[str]:
    return [sys.executable, "-c", LAUNCHER_SOURCE, str(SCRIPT), *args]


RAW_SCRIPT_LAUNCHES = {
    "BindTests._b7_bind_probe": "two real-read tests and PR 83's existing inline-thread seam",
    "BindTests.test_three_concurrent_hooks_one_stalled_child_fails_the_assertion": "deliberately spent child budget",
    "BindTests.test_inline_seam_control_forced_zero_budget": "forced-zero control's plain-script arm",
    "BindOrderTests._b7_hook_probe": "two real-read stall/budget tests",
    "BindOrderTests._race": "member e's existing inline-thread seam and no-op spend",
    "PanelFoldTests.test_operator_budget_is_per_root": "per-root budget witness",
    "PanelFoldTests.test_failed_thread_start_leaves_no_outstanding_mark": "real thread-start witness",
}


def script_launch_findings(source: str, classes: frozenset[str], raw: Mapping[str, str]) -> list[str]:
    """Census script launches, resolving local argv/code assignments conservatively."""
    findings = []
    launched = set()
    for cls in ast.parse(source).body:
        if not isinstance(cls, ast.ClassDef) or cls.name not in classes:
            continue
        for fn in cls.body:
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            key = f"{cls.name}.{fn.name}"
            assignments = {}
            for node in ast.walk(fn):
                if isinstance(node, ast.Assign):
                    for target in node.targets:
                        if isinstance(target, ast.Name):
                            assignments.setdefault(target.id, []).append(node.value)
                elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
                    assignments.setdefault(node.target.id, []).append(node.value)

            def values(node, seen=frozenset()):
                if isinstance(node, ast.Name) and node.id in assignments and node.id not in seen:
                    return [value for item in assignments[node.id] for value in values(item, seen | {node.id})]
                return [node]

            def names(node, name):
                return any(isinstance(item, ast.Name) and item.id == name for item in ast.walk(node))

            def inline_argv(node):
                return isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "inline_script_argv"

            def script_argv(node):
                if inline_argv(node):
                    return True
                if not isinstance(node, (ast.List, ast.Tuple)):
                    return False
                if names(node, "SCRIPT"):
                    return True
                return any(names(value, "SCRIPT") for item in node.elts for value in values(item))

            def seamed_argv(node):
                if inline_argv(node):
                    return True
                if not isinstance(node, (ast.List, ast.Tuple)):
                    return False
                # Only a Python -c code operand can install a seam in a raw argv.
                for i, item in enumerate(node.elts[:-1]):
                    if isinstance(item, ast.Constant) and item.value == "-c":
                        return all(names(code, "INLINE_ROOT_READS_SOURCE") for code in values(node.elts[i + 1]))
                return False

            for call in ast.walk(fn):
                if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Attribute):
                    continue
                owner = call.func.value
                child = isinstance(owner, ast.Name) and owner.id == "FifoCallersTests" and call.func.attr == "_child"
                subprocess_call = isinstance(owner, ast.Name) and owner.id == "subprocess" and call.func.attr in {"run", "Popen", "check_output"}
                if child:
                    body = call.args[1] if len(call.args) > 1 else None
                    accepted = body is not None and all(names(value, "INLINE_ROOT_READS_SOURCE") for value in values(body))
                elif subprocess_call and call.args:
                    arguments = values(call.args[0])
                    if not any(script_argv(value) for value in arguments):
                        continue
                    accepted = all(seamed_argv(value) for value in arguments)
                else:
                    continue
                launched.add(key)
                if not accepted and key not in raw:
                    findings.append(f"{key}:{call.lineno}")
    findings.extend(f"stale {key}" for key in raw if key not in launched)
    return findings


def run_detached_shell(argv: list[str], script: str | None = None, timeout: float = 10) -> subprocess.CompletedProcess[str]:
    """Keep interactive probes from opening the caller's controlling terminal."""
    stdin = {"input": script} if script is not None else {"stdin": subprocess.DEVNULL}
    return subprocess.run(
        argv, **stdin, capture_output=True, text=True, timeout=timeout,
        start_new_session=True,
    )


def ns(**kw):
    """Argument namespace for mode functions (no class-scope lookups)."""
    base = dict(
        host="auto",
        session=None,
        plugin_root=None,
        anchor=None,
        manual=False,
        root=None,
        deadline=5.0,
        since=None,
        notifier="none",
        after=None,
        limit=50,
        token=None,
    )
    base.update(kw)
    return types.SimpleNamespace(**base)


# PL-v3-adapter-timed-tests r2: test headroom above observed save times.
# Calls that take longer than this finite real-time budget still fail.
ROOMY_DEADLINE_S = 30.0

HEADER = (
    "| time | phase | role | dispatch | parent | from | t"
    "o | cc | status | file |\n|---|---|---|---|---|---|--"
    "-|---|---|---|\n"
)


def row(
    n, frm="a.planner", to="orch.orchestrator-planner", cc="—", file=None, status="—"
):
    return (
        f"| 20260912-{n:06d} | SITREP | Pair Planner | d{n} | "
        f"— | {frm} | {to} | {cc} | {status} | "
        f"{file or f'lane/r{n}.md'} "
        f"|\n"
    )


def write_index(path, rows_text):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(HEADER + rows_text, encoding="utf-8")
    os.replace(tmp, path)


def lock_home_census(source: str) -> tuple[list[str], dict[str, list[str]]]:
    """Trace concrete test classes through inherited methods and module helpers.

    Subprocess calls are conservatively treated as possible doorbell launches.
    The returned helper users make the mixin/module-helper coverage reviewable.
    """
    tree = ast.parse(source)
    classes = {n.name: n for n in tree.body if isinstance(n, ast.ClassDef)}
    functions = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}
    findings, users = [], {}

    def lineage(name, seen=frozenset()):
        if name in seen:
            return set()
        bases = {ast.unparse(b) for b in classes[name].bases} if name in classes else set()
        return {name} | set().union(*(lineage(b, seen | {name}) for b in bases))

    def methods(name):
        result = {}
        def visit(base, seen):
            if base in seen or base not in classes:
                return
            seen.add(base)
            for node in classes[base].body:
                if isinstance(node, ast.FunctionDef):
                    result.setdefault(node.name, (base + "." + node.name, node))
            for parent in classes[base].bases:
                visit(ast.unparse(parent), seen)
        visit(name, set())
        return result

    for name in classes:
        ancestors = lineage(name)
        if "unittest.TestCase" not in ancestors:
            continue
        available = methods(name)
        pending = list(available.values())
        visited, needs_home = set(), False
        while pending:
            label, fn = pending.pop()
            if label in visited:
                continue
            visited.add(label)
            for node in ast.walk(fn):
                if not isinstance(node, ast.Call):
                    continue
                spelling = ast.unparse(node.func)
                if spelling.endswith(".WindowLock") or spelling in {"WindowLock", "self.spawn", "subprocess.Popen", "subprocess.run", "subprocess.check_output"}:
                    needs_home = True
                    users.setdefault(label, set()).add(name)
                if isinstance(node.func, ast.Name) and node.func.id in functions:
                    pending.append((node.func.id, functions[node.func.id]))
                elif isinstance(node.func, ast.Attribute):
                    owner = node.func.value
                    if isinstance(owner, ast.Name) and owner.id == "self" and node.func.attr in available:
                        pending.append(available[node.func.attr])
                    elif isinstance(owner, ast.Name) and owner.id in classes:
                        target = methods(owner.id).get(node.func.attr)
                        if target:
                            pending.append(target)
        if needs_home and "TmpEnv" not in ancestors:
            findings.append(name)
    return sorted(findings), {k: sorted(v) for k, v in sorted(users.items())}


class TmpEnv(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = pathlib.Path(self.tmp.name).resolve()
        self.env = mock.patch.dict(
            os.environ,
            {"HOME": str(self.base / "home"), "TMPDIR": str(self.base), "ADT_PACE_WINDOW": "0.5", "ADT_PACE_LINES": "5"},
            clear=False,
        )
        self.env.start()
        self.addCleanup(self.env.stop)
        self.assertTrue(pathlib.Path.home().resolve().is_relative_to(self.base),
                        "test HOME escaped its scratch base")
        for k in (
            "ADT_SEAT",
            "ADT_RELAY_ROOT",
            "ADT_RELAY_ANCHOR",
            "ADT_HOST",
            "CLAUDE_CODE_SESSION_ID",
            "CODEX_THREAD_ID",
            "PLUGIN_ROOT",
            "CLAUDE_PROJECT_DIR",
            "CLAUDE_PLUGIN_ROOT",
        ):
            os.environ.pop(k, None)
        self.rm = load_script()
        if root_reads_inline(f"{type(self).__name__}.{self._testMethodName}"):
            self.enterContext(inline_root_reads(self.rm))
        self.root = self.base / "sprint" / ".relays" / "v1"
        (self.root / ".engine" / "seats" / "a.planner").mkdir(parents=True)
        (self.root / "lane").mkdir()
        self.index = self.root / "INDEX.md"


class LockHomeCensusTests(TmpEnv):
    def test_lock_users_run_under_the_scratch_home(self):
        source = pathlib.Path(__file__).read_text()
        findings, users = lock_home_census(source)
        self.assertEqual(findings, [])
        self.assertIn("FollowProcessTests", users["FollowProcessMixin.spawn"])
        self.assertIn("EnvRestartReplayTests", users["FollowProcessMixin.spawn"])
        self.assertIn("run_detached_shell", users)
        # Retain the actual transitive caller list in the run output.
        print("LOCK_HOME_HELPER_USERS " + json.dumps(users, sort_keys=True))
        outside = source + "\nclass Unisolated(unittest.TestCase):\n    def test_lock(self):\n        self.rm.WindowLock('cx-unsafe')\n"
        self.assertEqual(lock_home_census(outside)[0], ["Unisolated"])
        tree = ast.parse(source)
        cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "TmpEnv")
        setup = copy.deepcopy(next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == "setUp"))
        removed = 0
        for node in ast.walk(setup):
            if isinstance(node, ast.Dict):
                for index in range(len(node.keys) - 1, -1, -1):
                    key = node.keys[index]
                    if isinstance(key, ast.Constant) and key.value == "HOME":
                        del node.keys[index]; del node.values[index]; removed += 1
        self.assertEqual(removed, 1)
        namespace = dict(globals())
        exec(compile(ast.fix_missing_locations(ast.Module(body=[setup], type_ignores=[])), "<without-HOME>", "exec"), namespace)
        probe = TmpEnv()
        try:
            with self.assertRaises(AssertionError):
                namespace["setUp"](probe)
        finally:
            probe.doCleanups()


class RootReadSeamTests(unittest.TestCase):
    def test_inline_reads_answer_as_the_original(self):
        module = load_script()

        def result_tuple(result):
            return result.kind, result.value, result.detail

        def read_error(exc):
            def read():
                raise exc
            return read

        reads = [
            lambda: "value",
            read_error(FileNotFoundError(errno.ENOENT, "fixture")),
            read_error(PermissionError(errno.EACCES, "fixture")),
            read_error(ValueError("fixture")),
        ]
        for read in reads:
            with self.subTest(read=read):
                with module.root_budget(5.0):
                    expected = result_tuple(module.bounded_root_call(read))
                with inline_root_reads(module):
                    actual = result_tuple(module.bounded_root_call(read))
                self.assertEqual(actual, expected)

        # A seam which loses an OSError must fail the same comparison.
        read = reads[1]
        with module.root_budget(5.0):
            expected = result_tuple(module.bounded_root_call(read))

        def wrong_inline(fn):
            try:
                return module.RootResult("ok", fn())
            except OSError:
                return module.RootResult("ok")

        with self.assertRaises(AssertionError):
            self.assertEqual(result_tuple(wrong_inline(read)), expected)

    def test_root_read_sets_name_real_tests(self):
        for entries, tests_only in ((REAL_ROOT_READS, True), (RAW_SCRIPT_LAUNCHES, False)):
            for key, reason in entries.items():
                with self.subTest(key=key):
                    cls, method = key.split(".")
                    self.assertIn(cls, INLINE_ROOT_READS_CLASSES)
                    self.assertTrue(callable(getattr(globals()[cls], method)))
                    if tests_only:
                        self.assertTrue(method.startswith("test_"))
                    self.assertTrue(reason.strip())
        self.assertTrue(root_reads_inline("BindTests.test_hook_nul_receipt_exits_zero"))
        self.assertFalse(root_reads_inline("BindTests.test_discovery_stall_is_typed"))
        self.assertFalse(root_reads_inline("DrainTests.test_total_deadline_holds_with_lock_held_and_with_index_missing"))

    def test_every_script_launch_goes_through_the_seam(self):
        fixtures = (
            ("class BindTests:\n def probe(self):\n  subprocess.run([sys.executable, str(SCRIPT), 'bind'])\n", {}, ["BindTests.probe:3"]),
            ("class BindTests:\n def probe(self):\n  subprocess.run(inline_script_argv('bind'))\n", {}, []),
            ("class BindTests:\n def probe(self):\n  FifoCallersTests._child(self, 'pass')\n", {}, ["BindTests.probe:3"]),
            ("class BindTests:\n def probe(self):\n  pass\n", {"BindTests.probe": "fixture"}, ["stale BindTests.probe"]),
        )
        for source, raw, expected in fixtures:
            with self.subTest(source=source):
                self.assertEqual(script_launch_findings(source, INLINE_ROOT_READS_CLASSES, raw), expected)
        self.assertEqual(script_launch_findings(pathlib.Path(__file__).read_text(), INLINE_ROOT_READS_CLASSES, RAW_SCRIPT_LAUNCHES), [])


class SessionIdentityTests(TmpEnv):
    def test_invalid_storage_ids_are_rejected_before_filesystem_access(self):
        invalid = (
            "../../escaped-note",
            "",
            "../x",
            "a/b",
            "a\\b",
            "a..b",
            "a b",
            "$(x)",
            "é",
            "x" * 129,
            None,
            42,
        )
        for session in invalid:
            for constructor in (self.rm.NoteStore,):
                with self.subTest(session=session, store=constructor.__name__):
                    with self.assertRaisesRegex(ValueError, "invalid-session-id"):
                        constructor(session)
        self.assertFalse((self.base / "adt-relay-monitor").exists())
        for key in ("a..b", "a b", "$(x)", "é", "", None, 42):
            with self.subTest(window_key=key):
                with self.assertRaisesRegex(ValueError, "invalid-window-key"):
                    self.rm.WindowLock(key)

    def test_normal_session_ids_store_inside_note_directory(self):
        for session in (
            "sess-1",
            "019c6e27-e55b-73d1-87d8-4e01f1f75043",
            "thread_A.1",
            "x" * 128,
        ):
            with self.subTest(session=session):
                store = self.rm.NoteStore(session)
                store.update(lambda note: note.update({"seat": "a.planner"}))
                self.assertEqual(
                    store.path.resolve().parent,
                    (self.base / "adt-relay-monitor").resolve(),
                )
                self.assertEqual(store.load()["seat"], "a.planner")

    def invalid_entry(self, mode, session, source):
        with tempfile.TemporaryDirectory(dir=self.base) as scratch:
            scratch = pathlib.Path(scratch)
            tmpdir = scratch / "one" / "two"
            tmpdir.mkdir(parents=True)
            before = set(scratch.rglob("*"))
            env = dict(os.environ, TMPDIR=str(tmpdir))
            cmd = [sys.executable, str(SCRIPT), mode, "--host", "codex"]
            payload = {
                "hook_event_name": "PostToolUse",
                "tool_input": {"command": "tools/relay submit d.md | head"},
                "tool_response": {"stdout": ""},
            }
            if source == "payload":
                payload["session_id"] = session
                env["CLAUDE_CODE_SESSION_ID"] = "valid-fallback"
            elif source == "flag":
                cmd.extend(["--session", session])
                env["CLAUDE_CODE_SESSION_ID"] = "valid-fallback"
            else:
                env[source] = session
            if mode == "bind" and source != "payload":
                cmd.extend(
                    [
                        "--manual",
                        "--root",
                        str(self.root),
                        "--anchor",
                        "lane/r1.md",
                    ]
                )
            try:
                result = subprocess.run(
                    cmd,
                    input=json.dumps(payload),
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=10,
                )
            except subprocess.TimeoutExpired:
                self.fail("invalid session entry did not refuse to start")
            self.assertEqual(set(scratch.rglob("*")), before)
            return result

    def test_invalid_hook_sessions_exit_zero_without_writes(self):
        for mode in ("bind", "drain", "session-start", "session-end"):
            for session in ("../../escaped-note", ""):
                for source in (
                    "payload",
                    "flag",
                    "CLAUDE_CODE_SESSION_ID",
                    "CODEX_THREAD_ID",
                ):
                    with self.subTest(mode=mode, session=session, source=source):
                        result = self.invalid_entry(mode, session, source)
                        if mode == "bind" and source != "payload":
                            self.assertEqual(result.returncode, 2, result.stderr)
                            self.assertIn("invalid-session-id", result.stderr)
                        else:
                            self.assertEqual(result.returncode, 0, result.stderr)

    def test_invalid_cli_sessions_report_reason_and_refuse(self):
        for mode in ("status", "follow", "replay"):
            for session in ("../../escaped-note", ""):
                for source in (
                    "flag",
                    "CLAUDE_CODE_SESSION_ID",
                    "CODEX_THREAD_ID",
                ):
                    with self.subTest(mode=mode, session=session, source=source):
                        result = self.invalid_entry(mode, session, source)
                        self.assertEqual(result.returncode, 2, result.stderr)
                        self.assertIn("invalid-session-id", result.stderr)


class NoteStoreTests(TmpEnv):
    def test_note_dir_is_private_and_under_tmpdir(self):
        d = self.rm.note_dir()
        self.assertEqual(d, self.base / "adt-relay-monitor")
        self.assertEqual(oct(d.stat().st_mode & 0o777), "0o700")

    def test_load_returns_defaults_when_absent(self):
        note = self.rm.NoteStore("sess-1").load()
        self.assertEqual(
            (note["binding_gen"], note["phase"], note["progress"], note["frame"]),
            (0, "not-started", {}, None),
        )

    def test_save_is_atomic_and_private(self):
        store = self.rm.NoteStore("sess-1")
        with store.state_lock():
            note = store.load()
            note["seat"] = "a.planner"
            store.save(note)
        self.assertEqual(oct(store.path.stat().st_mode & 0o777), "0o600")
        self.assertEqual(json.loads(store.path.read_text())["seat"], "a.planner")
        self.assertEqual(
            [p.name for p in store.path.parent.iterdir() if p.name.endswith(".tmp")], []
        )

    def test_update_is_read_modify_write_under_lock(self):
        store = self.rm.NoteStore("sess-1")
        store.update(lambda n: n.__setitem__("seat", "a.planner"))
        store.update(lambda n: n.__setitem__("root", "/r"))
        note = store.load()
        self.assertEqual((note["seat"], note["root"]), ("a.planner", "/r"))

    def test_observer_reports_one_event_per_acquisition(self):
        store = self.rm.NoteStore("sess-1")
        seen = []
        store.observer = lambda ev: seen.append(ev)
        with store.state_lock():
            pass
        self.assertEqual(seen, ["lock-attempt"])  # uncontended: one event
        holder = self.rm.NoteStore("sess-1")
        seen.clear()
        with holder.state_lock():
            with self.assertRaises(self.rm.LockTimeout):
                with store.state_lock(
                    timeout=0.15
                ):  # contended: several 10 ms retries, still one event
                    pass
        self.assertEqual(seen, ["lock-attempt"])

    def test_state_lock_is_bounded(self):
        store = self.rm.NoteStore("sess-1")
        other = self.rm.NoteStore("sess-1")
        with store.state_lock():
            t0 = time.monotonic()
            with self.assertRaises(self.rm.LockTimeout):
                with other.state_lock(timeout=0.2):
                    pass
            self.assertLess(time.monotonic() - t0, 1.0)

    def test_session_sources_in_order(self):
        rm = self.rm
        with mock.patch.dict(
            os.environ, {"CLAUDE_CODE_SESSION_ID": "c", "CODEX_THREAD_ID": "x"}
        ):
            self.assertEqual(rm.resolve_session(ns(session="flag")), "flag")
            self.assertEqual(rm.resolve_session(ns()), "c")
        with mock.patch.dict(os.environ, {"CODEX_THREAD_ID": "x"}):
            os.environ.pop("CLAUDE_CODE_SESSION_ID", None)
            self.assertEqual(rm.resolve_session(ns()), "x")
        self.assertIsNone(rm.resolve_session(ns()))


class WindowLockTests(TmpEnv):
    def test_probe_out_of_range_pid_reads_dead(self):
        for pid in (2**31, 2**63, -(2**63)-1):
            with self.subTest(pid=pid):
                self.assertEqual(self.rm.process_probe(pid), "dead")

    def test_probe_eperm_reads_alive(self):
        probe_os = types.SimpleNamespace(
            kill=mock.Mock(side_effect=PermissionError(errno.EPERM, "denied"))
        )
        with mock.patch.object(self.rm, "os", probe_os):
            self.assertEqual(self.rm.process_probe(os.getpid()), "alive")

    def test_window_lock_second_acquire_fails_and_holder_is_readable(self):
        a = self.rm.WindowLock("w-s")
        b = self.rm.WindowLock("w-s")
        self.assertTrue(a.acquire())
        a.stamp("inst-a")
        self.assertFalse(b.acquire())
        self.assertEqual(b.holder_instance(), "inst-a")
        a.release()
        self.assertTrue(b.acquire())
        b.release()

    @contextlib.contextmanager
    def linux_start_fixture(self, pid, *, ticks, clock, boot_id):
        # Exercise the real kernel readers against controlled /proc bytes on either host.
        w = self.rm.window
        isdir = os.path.isdir

        def read(path, *args, **kwargs):
            if path == f"/proc/{pid}/stat":
                if ticks is None:
                    raise PermissionError(path)
                fields = ["S"] + ["0"] * 18 + [str(ticks)]
                return io.StringIO(f"{pid} (test (follower)) " + " ".join(fields))
            if path == "/proc/stat":
                return io.StringIO(f"cpu 0 0 0 0\nbtime {clock[0]}\n")
            if path == "/proc/sys/kernel/random/boot_id":
                if boot_id is None:
                    raise FileNotFoundError(path)
                return io.StringIO(boot_id + "\n")
            raise AssertionError(f"unexpected kernel read: {path}")

        with (
            mock.patch.object(w.os.path, "isdir", side_effect=lambda p: p == "/proc/self" or isdir(p)),
            mock.patch.object(w, "open", side_effect=read, create=True),
            mock.patch.object(w.os, "sysconf", return_value=100),
        ):
            yield

    def test_clock_move_keeps_follower_armed(self):
        rm = self.rm
        pid = os.getpid()
        boot_id = "1085065a-8cfd-4cb7-8527-38e8fa759cfd"
        clock = [1700000000]
        store = rm.NoteStore("clock-test")
        key = rm.session_window_key(store.session)
        lock = rm.WindowLock(key)
        self.assertTrue(lock.acquire())
        self.addCleanup(lock.release)
        with self.linux_start_fixture(pid, ticks=12345, clock=clock, boot_id=boot_id):
            stamp = dict(instance="clock-test", pid=pid, start_time=rm.process_start_time(pid),
                         start_id=f"linux:{boot_id}:12345")
            # A wire-format fixture so the base can exercise its real stamp reader.
            lock._path.write_text(json.dumps(stamp))
            store.update(lambda n: n.update(window=key, leader=stamp, phase="following",
                                           root="/fixture", progress={"/fixture": {"file": "lane/r1.md"}}))
            clock[0] += 7
            self.assertEqual(rm.readiness(store)[0], "armed")

    def test_reused_pid_is_dead_even_with_equal_legacy_start_time(self):
        rm = self.rm
        pid = os.getpid()
        boot_id = "1085065a-8cfd-4cb7-8527-38e8fa759cfd"
        with self.linux_start_fixture(pid, ticks=12346, clock=[1700000000], boot_id=boot_id):
            record = dict(pid=pid, start_time=rm.process_start_time(pid),
                          start_id=f"linux:{boot_id}:12345")
            self.assertEqual(rm.process_liveness(record), "dead")

    def test_missing_observed_identity_does_not_fall_back_to_legacy_start(self):
        rm = self.rm
        pid = os.getpid()
        with self.linux_start_fixture(pid, ticks=12345, clock=[1700000007], boot_id=None):
            record = dict(pid=pid, start_time="1970-01-01 00:00:00",
                          start_id="linux:1085065a-8cfd-4cb7-8527-38e8fa759cfd:12345")
            self.assertEqual(rm.process_liveness(record), "alive")

    def test_dead_pid_probe_wins_even_with_equal_start_identity(self):
        rm = self.rm
        pid = os.getpid()
        boot_id = "1085065a-8cfd-4cb7-8527-38e8fa759cfd"
        with (
            self.linux_start_fixture(pid, ticks=12345, clock=[1700000000], boot_id=boot_id),
            mock.patch.object(rm, "process_probe", return_value="dead"),
        ):
            record = dict(pid=pid, start_time=rm.process_start_time(pid),
                          start_id=f"linux:{boot_id}:12345")
            self.assertEqual(rm.process_liveness(record), "dead")

    def test_followup_malformed_id_uses_equal_legacy_time(self):
        rm = self.rm
        for value in (None, 42, ""):
            with (
                self.subTest(value=value),
                mock.patch.object(rm, "process_probe", return_value="alive"),
                mock.patch.object(rm.window, "process_start_id", return_value="darwin:1700000000.000000"),
                mock.patch.object(rm, "process_start_time", return_value="Tue Nov 14 22:13:20 2023"),
            ):
                record = dict(pid=23, start_id=value, start_time="Tue Nov 14 22:13:20 2023")
                self.assertEqual(rm.process_liveness(record), "alive")

    def test_followup_malformed_id_unequal_legacy_time(self):
        rm = self.rm
        for value in (None, 42, ""):
            with (
                self.subTest(value=value),
                mock.patch.object(rm, "process_probe", return_value="alive"),
                mock.patch.object(rm.window, "process_start_id", return_value="darwin:1700000000.000000"),
                mock.patch.object(rm, "process_start_time", return_value="Tue Nov 14 22:13:22 2023"),
            ):
                record = dict(pid=23, start_id=value, start_time="Tue Nov 14 22:13:20 2023")
                self.assertEqual(rm.process_liveness(record), "dead")

    def _followup_darwin_liveness(self, start):
        rm = self.rm
        w = rm.window
        row = (1, "monitor", start) if start else None
        isdir = os.path.isdir
        with (
            mock.patch.object(w.os.path, "isdir", side_effect=lambda p: p != "/proc/self" and isdir(p)),
            mock.patch.object(w, "_darwin_start", return_value=None),
            mock.patch.object(rm.sys, "platform", "darwin"),
            mock.patch.object(w, "ps_process_table", return_value=row),
            mock.patch.object(rm, "process_probe", return_value="alive"),
        ):
            record = dict(pid=23, start_id="darwin:1700000000.000000", start_time="Tue Nov 14 22:13:20 2023")
            return rm.process_liveness(record, timeout=0.25)

    def test_followup_darwin_ps_mismatch(self):
        self.assertEqual(self._followup_darwin_liveness("Tue Nov 14 22:14:00 2023"), "dead")

    def test_followup_darwin_ps_boundary(self):
        self.assertEqual(self._followup_darwin_liveness("Tue Nov 14 22:13:21 2023"), "alive")
        self.assertEqual(self._followup_darwin_liveness("Tue Nov 14 22:13:22 2023"), "dead")

    def test_followup_darwin_ps_controls(self):
        for start in ("Tue Nov 14 22:13:20 2023", None, "unparseable"):
            with self.subTest(start=start):
                self.assertEqual(self._followup_darwin_liveness(start), "alive")

    def _followup_linux_liveness(self, ticks, boot_id):
        rm = self.rm
        pid = os.getpid()
        record = dict(pid=pid, start_id="linux:1085065a-8cfd-4cb7-8527-38e8fa759cfd:12345",
                      start_time="Tue Nov 14 22:13:20 2023")
        with (
            self.linux_start_fixture(pid, ticks=ticks, clock=[1700000007], boot_id=boot_id),
            mock.patch.object(rm, "process_probe", return_value="alive"),
            mock.patch.object(rm, "process_start_time", side_effect=AssertionError("Linux identity used legacy time")),
        ):
            return rm.process_liveness(record)

    def test_followup_linux_partial_ticks_mismatch(self):
        self.assertEqual(self._followup_linux_liveness(12346, None), "dead")

    def test_followup_linux_partial_controls(self):
        self.assertEqual(self._followup_linux_liveness(None, None), "alive")
        self.assertEqual(self._followup_linux_liveness(12345, None), "alive")
        self.assertEqual(self._followup_linux_liveness(12345, "1085065a-8cfd-4cb7-8527-38e8fa759cfe"), "dead")

    def test_followup_linux_known_boot_unreadable_stat_uses_probe(self):
        self.assertEqual(
            self._followup_linux_liveness(None, "1085065a-8cfd-4cb7-8527-38e8fa759cfd"),
            "alive",
        )

    def test_followup_readiness_rejects_reused_pid(self):
        rm = self.rm
        store = rm.NoteStore("reused-pid")
        key = rm.session_window_key(store.session)
        lock = rm.WindowLock(key)
        self.assertTrue(lock.acquire())
        self.addCleanup(lock.release)
        stamp = dict(instance="prior", pid=os.getpid(), start_id="darwin:1700000000.000000")
        lock._path.write_text(json.dumps(stamp))
        store.update(lambda n: n.update(window=key, leader=stamp, phase="following",
                                       root="/fixture", progress={"/fixture": {"file": "lane/r1.md"}}))
        with (
            mock.patch.object(rm.window, "process_start_id", return_value="darwin:1700000001.000000"),
            mock.patch.object(rm, "process_probe", return_value="alive"),
        ):
            self.assertEqual(rm.readiness(store)[0], "not-started")

    def test_leader_record_matches_live_process(self):
        rec = self.rm.leader_record()
        self.assertEqual(rec["pid"], os.getpid())
        self.assertEqual(self.rm.process_liveness(rec), "alive")
        start_id = rec.get("start_id")
        if sys.platform == "darwin":
            self.assertRegex(start_id or "", r"^darwin:[0-9]+\.[0-9]{6}$")
        elif sys.platform.startswith("linux"):
            self.assertRegex(start_id or "", r"^linux:[0-9a-f-]+:[0-9]+$")
        wrong_time = {**rec, "start_time": "1970-01-01 00:00:00"}
        if start_id is not None:
            self.assertEqual(self.rm.process_liveness(wrong_time), "alive")
        wrong_time.pop("start_id", None)
        self.assertEqual(self.rm.process_liveness(wrong_time), "dead")
        self.assertEqual(self.rm.process_liveness({**rec, "pid": 2**22 - 1}), "dead")
        for pid in (0, -1, True, "invalid"):
            with self.subTest(pid=pid):
                self.assertEqual(self.rm.process_liveness({"pid": pid}), "dead")

    def test_probe_classifies_by_errno(self):
        for error, expected in (
            (None, "alive"),
            (errno.EPERM, "alive"),
            (errno.ESRCH, "dead"),
            (errno.EINVAL, "unknown"),
        ):
            with self.subTest(error=error):
                side_effect = None if error is None else OSError(error, "probe failed")
                with mock.patch.object(self.rm.os, "kill", side_effect=side_effect):
                    self.assertEqual(self.rm.process_probe(os.getpid()), expected)

    def test_absent_process_reads_dead(self):
        child = subprocess.Popen([sys.executable, "-c", "pass"])
        child.wait(timeout=STARTUP_WAIT_SECONDS)
        self.assertEqual(self.rm.process_liveness({"pid": child.pid}), "dead")

    def test_start_time_evidence(self):
        for recorded, observed, expected in (
            (None, "A", "alive"),
            ("A", None, "alive"),
            (None, None, "alive"),
            ("A", "A", "alive"),
            ("A", "B", "dead"),
        ):
            with self.subTest(recorded=recorded, observed=observed):
                with (
                    mock.patch.object(self.rm, "process_probe", return_value="alive"),
                    mock.patch.object(
                        self.rm, "process_start_time", return_value=observed
                    ),
                ):
                    self.assertEqual(
                        self.rm.process_liveness(
                            {"pid": os.getpid(), "start_time": recorded}
                        ),
                        expected,
                    )
        with (
            mock.patch.object(
                self.rm.os, "kill", side_effect=OSError(errno.EPERM, "refused")
            ),
            mock.patch.object(self.rm, "process_start_time", return_value="B"),
        ):
            self.assertEqual(
                self.rm.process_liveness({"pid": os.getpid(), "start_time": "A"}),
                "dead",
            )

    def test_unknown_propagates_through_liveness(self):
        with mock.patch.object(self.rm, "process_start_time", return_value=None):
            for error, expected in ((errno.EINVAL, "unknown"), (errno.ESRCH, "dead")):
                with self.subTest(error=error):
                    with mock.patch.object(
                        self.rm.os, "kill", side_effect=OSError(error, "probe failed")
                    ):
                        self.assertEqual(
                            self.rm.process_liveness(
                                {"pid": os.getpid(), "start_time": "A"}
                            ),
                            expected,
                        )


class SinkTests(TmpEnv):
    def test_fd_sink_is_nonblocking_and_waits_bounded(self):
        r, w = os.pipe()
        sink = self.rm.FdSink(w)
        total = 0
        while True:
            n = sink.write(b"x" * 65536)
            if n == 0:
                break
            total += n
        self.assertGreater(total, 0)
        t0 = time.monotonic()
        self.assertFalse(sink.wait_writable(0.1))
        self.assertLess(time.monotonic() - t0, 0.5)
        os.read(r, total)
        self.assertTrue(sink.wait_writable(0.5))
        os.close(r)
        os.close(w)


class HostTableTests(TmpEnv):
    def decide(self, flag="auto", env=None, payload=None):
        return self.rm.decide_host(ns(host=flag), payload, env or {})

    def test_row1_flag_and_env_override_win(self):
        self.assertEqual(
            self.decide(
                flag="codex",
                env={"CLAUDE_PLUGIN_ROOT": "/p"},
                payload={"prompt_id": "x"},
            ),
            "codex",
        )
        self.assertEqual(
            self.decide(env={"ADT_HOST": "claude-code", "PLUGIN_ROOT": "/x"}),
            "claude-code",
        )

    def test_row2_environment_evidence(self):
        fresh = {
            "cwd": "/w",
            "hook_event_name": "SessionStart",
            "model": "m",
            "permission_mode": "default",
            "session_id": "s",
            "source": "startup",
            "transcript_path": None,
        }
        self.assertEqual(self.decide(env={"PLUGIN_ROOT": "/x"}, payload=fresh), "codex")
        self.assertEqual(
            self.decide(env={"CLAUDE_PLUGIN_ROOT": "/plug"}, payload=fresh),
            "claude-code",
        )  # the measured Claude plugin-hook environment (hook-env capture, v2.0.26)
        self.assertEqual(
            self.decide(env={"CLAUDE_PROJECT_DIR": "/p"}, payload=fresh), "host-unknown"
        )  # documented but absent in the capture: not consulted
        self.assertEqual(
            self.decide(env={"CLAUDE_PLUGIN_ROOT": ""}, payload=fresh), "host-unknown"
        )  # empty is unset (the monitor process sees it empty)
        self.assertEqual(
            self.decide(
                env={
                    "PLUGIN_ROOT": "/x",
                    "CLAUDE_PLUGIN_ROOT": "/x",
                    "PLUGIN_DATA": "/d",
                    "CLAUDE_PLUGIN_DATA": "/d",
                },
                payload=fresh,
            ),
            "codex",
            # the exact pinned Codex plugin-route export set (discovery.rs:265-270)
            # decides
            # codex
        )
        self.assertEqual(
            self.decide(env={"CLAUDE_PLUGIN_ROOT": "/plug"}, payload={"turn_id": "t"}),
            "host-ambiguous",
            # Claude environment against Codex payload evidence: the reverse-direction
            # conflict
        )

    def test_row3_payload_evidence(self):
        self.assertEqual(
            self.decide(payload={"turn_id": "t", "session_id": "s"}), "codex"
        )
        self.assertEqual(self.decide(payload={"prompt_id": "p"}), "claude-code")
        self.assertEqual(
            self.decide(payload={"effort": {"level": "high"}}), "claude-code"
        )

    def test_ambiguity_and_unknown(self):
        self.assertEqual(
            self.decide(payload={"turn_id": "t", "prompt_id": "p"}), "host-ambiguous"
        )
        self.assertEqual(
            self.decide(env={"PLUGIN_ROOT": "/x"}, payload={"prompt_id": "p"}),
            "host-ambiguous",
        )
        fresh = {
            "cwd": "/w",
            "hook_event_name": "SessionStart",
            "model": "m",
            "permission_mode": "default",
            "session_id": "s",
            "source": "startup",
            "transcript_path": None,
        }
        self.assertEqual(self.decide(payload=fresh), "host-unknown")
        self.assertEqual(
            self.decide(
                env={"CLAUDECODE": "1"},
                payload={"hook_event_name": "SessionStart", "session_id": "s"},
            ),
            "host-unknown",
        )
        self.assertEqual(
            self.decide(env={"ADT_HOST": "codex", "CLAUDECODE": "1"}, payload=fresh),
            "codex",
        )


class IndexReaderTests(TmpEnv):
    def test_missing_and_malformed_header(self):
        self.assertEqual(self.rm.read_index(self.index).error, "index-missing")
        self.index.write_text("| a | b |\n|---|---|\n")
        self.assertEqual(self.rm.read_index(self.index).error, "index-malformed")

    def test_rows_parse_with_positions_and_unescaping(self):
        write_index(self.index, row(1, to=r"x\|y.planner") + row(2))
        snap = self.rm.read_index(self.index)
        self.assertIsNone(snap.error)
        self.assertEqual([r.position for r in snap.rows], [1, 2])
        self.assertEqual(snap.rows[0].cells["to"], "x|y.planner")
        self.assertIsNone(snap.rows[1].cells["cc"])
        self.assertEqual(self.rm.unescape_cell(r"a\\b"), r"a\b")

    def test_partial_trailing_row_is_ignored_and_flagged(self):
        self.index.write_text(HEADER + row(1) + "| 20260912-000002 | SITREP | Pair")
        snap = self.rm.read_index(self.index)
        self.assertEqual(len(snap.rows), 1)
        self.assertTrue(snap.partial_tail)
        self.assertIsNone(snap.error)

    def test_malformed_complete_row_and_duplicate_file_halt(self):
        write_index(self.index, row(1) + "| only | three | cells |\n" + row(3))
        snap = self.rm.read_index(self.index)
        self.assertEqual(snap.error, "index-malformed-row:2")
        self.assertEqual(len(snap.rows), 1)
        write_index(
            self.index,
            row(1, file="lane/same.md") + row(2, file="lane/same.md") + row(3),
        )
        snap = self.rm.read_index(self.index)
        self.assertEqual(snap.error, "duplicate-file-cell:2")
        self.assertEqual(len(snap.rows), 1)

    def test_line_grammar(self):
        write_index(self.index, row(1, to="B.Implementer, c.planner"))
        line = self.rm.row_to_line(
            self.rm.read_index(self.index).rows[0], "docs/x/.relays/v1"
        )
        self.assertTrue(line.endswith("\n"))
        obj = json.loads(line)
        self.assertEqual(list(obj), sorted(obj))
        self.assertEqual(obj["root"], "docs/x/.relays/v1")
        self.assertIsNone(obj["cc"])
        self.assertIsNone(obj["parent"])
        self.assertEqual(obj["file"], "lane/r1.md")
        self.assertNotIn(": ", line)

    def test_seat_matching_and_locate(self):
        write_index(
            self.index,
            row(
                1,
                frm="A.Planner",
                to="B.Implementer, c.planner",
                cc="ORCH.orchestrator-reviewer",
            )
            + row(2),
        )
        snap = self.rm.read_index(self.index)
        r = snap.rows[0]
        self.assertTrue(self.rm.names_seat(r, "c.planner"))
        self.assertTrue(self.rm.names_seat(r, "orch.orchestrator-reviewer"))
        self.assertFalse(self.rm.names_seat(r, "a.planner"))
        self.assertTrue(self.rm.is_own(r, "a.planner"))
        self.assertEqual(self.rm.locate(snap, self.rm.SENTINEL), -1)
        self.assertEqual(self.rm.locate(snap, {"file": "lane/r2.md", "position": 2}), 1)
        self.assertIsNone(self.rm.locate(snap, {"file": "lane/gone.md", "position": 9}))


class StallingSink:
    """
    Accepts `accept_first` bytes of the first write, then returns 0 until `released`.
    """

    def __init__(self, accept_first):
        self.buf = bytearray()
        self.accept_first = accept_first
        self.calls = 0
        self.released = False

    def write(self, data):
        self.calls += 1
        if self.calls == 1 and self.accept_first:
            self.buf += data[: self.accept_first]
            return self.accept_first
        if not self.released:
            return 0
        self.buf += data
        return len(data)

    def wait_writable(self, timeout):
        time.sleep(min(timeout, 0.01))
        return self.released

    def flush(self):
        pass


class GateSink:
    """
    Signals `entered` when a consumer is inside its locked write, then blocks until
    `release` is set.
    """

    def __init__(self):
        self.buf = bytearray()
        self.entered = threading.Event()
        self.release = threading.Event()

    def write(self, data):
        self.entered.set()
        self.release.wait(5.0)
        self.buf += data
        return len(data)

    def wait_writable(self, timeout):
        return True

    def flush(self):
        pass


def hold_owner_lock(test, path):
    """
    Start a child that holds an exclusive flock on `path` for the test's life; returns
    once it reports the hold.
    """
    code = (
        "import fcntl, sys, time; f = open(sys.argv[1], 'w');"
        " fcntl.flock(f, fcntl.LOCK_EX); print('held', flush="
        "True); time.sleep(60)"
    )
    p = subprocess.Popen(
        [sys.executable, "-c", code, str(path)],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    test.addCleanup(lambda: (p.kill(), p.wait(), p.stdout.close()))
    test.assertEqual(p.stdout.readline().strip(), "held")
    return p


class DeliveryTests(TmpEnv):
    def setUp(self):
        super().setUp()
        self.store = self.rm.NoteStore("sess")
        self.inst = "leader-1"

    def test_stop_requested_before_delivery_writes_nothing(self):
        # fold F1: the stop is checked under the state lock before each row
        self.bind()
        write_index(self.index, "".join(row(k, to="b.implementer") for k in range(1, 4)))
        sink = self.rm.ByteSink()
        result, _ = self.deliver(sink=sink, stop=lambda: True)
        self.assertEqual((bytes(sink.buf), result.aborted), (b"", "stopped"))
        self.assertIsNone(self.store.load()["progress"][str(self.root)]["file"])

    def test_stop_during_a_write_leaves_that_row_for_the_successor(self):
        # fold F1: a row written after the stop request does not advance progress, so it is offered again
        self.bind()
        write_index(self.index, "".join(row(k, to="b.implementer") for k in range(1, 4)))
        stopped = []

        class StoppingSink(self.rm.ByteSink):
            def write(inner, data):
                stopped.append(True)
                return super().write(data)

        sink = StoppingSink()
        result, _ = self.deliver(sink=sink, stop=lambda: bool(stopped))
        self.assertEqual([json.loads(l)["file"] for l in bytes(sink.buf).splitlines()], ["lane/r1.md"])
        self.assertEqual(result.aborted, "stopped")
        self.assertIsNone(self.store.load()["progress"][str(self.root)]["file"])

    def bind(self, anchor=None):
        cur = dict(self.rm.SENTINEL) if anchor is None else anchor

        def fn(n):
            n.update(
                {
                    "seat": "b.implementer",
                    "root": str(self.root),
                    "anchor": cur["file"],
                    "binding_gen": 1,
                    "binding_source": "hook",
                    "leader": {
                        "pid": os.getpid(),
                        "start_time": "x",
                        "instance": self.inst,
                    },
                }
            )
            n["progress"][str(self.root)] = dict(cur)
            self.rm.record_floor(n, str(self.root), "b.implementer", cur)

        self.store.update(fn)

    def deliver(self, sink=None, deadline=ROOMY_DEADLINE_S, snap=None, **kw):
        sink = sink if sink is not None else self.rm.ByteSink()
        binding = kw.pop("binding", None) or self.rm.resolve_binding(
            self.store.load(), {}, None
        )
        snap = snap or self.rm.read_index(self.index)
        return self.rm.deliver_once(
            self.store,
            sink,
            binding,
            snap,
            end=time.monotonic() + deadline,
            leader_instance=self.inst,
            **kw,
        ), sink

    def files(self, sink):
        return [
            json.loads(line)["file"] for line in bytes(sink.buf).decode().splitlines()
        ]

    def test_env_override_wins_and_partial_is_ignored(self):
        self.bind()
        with mock.patch.dict(
            os.environ, {"ADT_SEAT": "z.planner", "ADT_RELAY_ROOT": "/other"}
        ):
            b = self.rm.resolve_binding(self.store.load(), os.environ, None)
            self.assertEqual((b.seat, b.root, b.source), ("z.planner", "/other", "env"))
        with mock.patch.dict(os.environ, {"ADT_SEAT": "z.planner"}):
            note = self.store.load()
            b = self.rm.resolve_binding(note, os.environ, None)
            self.assertEqual(b.source, "hook")
            self.assertEqual(note["reason"], "override-incomplete")

    def test_cc_only_counts_hold_with_slow_saves(self):
        original_write = self.rm.NoteStore._write

        def slow_write(store, note):
            time.sleep(0.02)
            return original_write(store, note)

        with mock.patch.object(self.rm.NoteStore, "_write", slow_write):
            self.bind()
            write_index(self.index, "".join(row(i, cc="b.implementer") for i in range(1, 66)))
            result, _ = self.deliver()
            self.assertEqual(result.emitted, 65)
            result, _ = self.deliver()
            self.assertEqual(result.emitted, 0)
            write_index(self.index, "".join(row(i, cc="b.implementer") for i in range(1, 130)))
            result, sink = self.deliver()
            self.assertEqual(result.emitted, 64)
            self.assertEqual(self.files(sink), [f"lane/r{i}.md" for i in range(66, 130)])

    def test_past_deadline_delivers_nothing_and_says_deadline(self):
        self.bind()
        write_index(self.index, "".join(row(i, to="b.implementer") for i in range(1, 4)))
        result, sink = self.deliver(deadline=-1.0)
        self.assertEqual((result.emitted, result.aborted), (0, "deadline"))
        self.assertEqual(bytes(sink.buf), b"")
        note = self.store.load()
        self.assertIsNone(note["frame"])
        self.assertEqual(note["progress"][str(self.root)], self.rm.SENTINEL)

    def test_cc_only_65_then_129_once_across_rereads_restart_and_status_only(self):
        self.bind()
        write_index(
            self.index, "".join(row(i, cc="b.implementer") for i in range(1, 66))
        )
        r, s = self.deliver()
        self.assertEqual(r.emitted, 65)
        r, s = self.deliver()
        self.assertEqual(r.emitted, 0)
        write_index(
            self.index, "".join(row(i, cc="b.implementer") for i in range(1, 130))
        )
        r, s = self.deliver()
        self.assertEqual(r.emitted, 64)
        self.assertEqual(self.files(s), [f"lane/r{i}.md" for i in range(66, 130)])
        self.rm = load_script()
        self.store = self.rm.NoteStore("sess")  # restart: fresh module, same note
        r, s = self.deliver()
        self.assertEqual(r.emitted, 0)
        write_index(
            self.index,
            "".join(
                row(i, cc="b.implementer", status=("superseded" if i == 3 else "—"))
                for i in range(1, 130)
            ),
        )
        r, s = self.deliver()
        self.assertEqual(r.emitted, 0)

    def test_pending_row_survives_binding_refresh(self):
        self.bind()
        write_index(
            self.index,
            row(1, to="b.implementer") + row(2, frm="b.implementer", to="a.planner"),
        )
        self.store.update(
            lambda n: n.update({"anchor": "lane/r2.md", "binding_gen": 2})
        )
        r, s = self.deliver()
        self.assertEqual(self.files(s), ["lane/r1.md"])
        self.assertEqual(
            self.store.load()["progress"][str(self.root)]["file"], "lane/r2.md"
        )

    def test_two_consumers_same_snapshot_emit_once_with_barriers(self):
        self.bind()
        write_index(self.index, row(1, to="b.implementer"))
        snap = self.rm.read_index(self.index)
        binding = self.rm.resolve_binding(self.store.load(), {}, None)
        first_sink, second_sink, results = GateSink(), self.rm.ByteSink(), {}
        second_store = self.rm.NoteStore("sess")
        attempt = threading.Event()
        second_store.observer = lambda ev: attempt.set()
        t1 = threading.Thread(
            target=lambda: results.update(
                first=self.rm.deliver_once(
                    self.store,
                    first_sink,
                    binding,
                    snap,
                    end=time.monotonic() + ROOMY_DEADLINE_S,
                    leader_instance=self.inst,
                )
            )
        )
        t2 = threading.Thread(
            target=lambda: results.update(
                second=self.rm.deliver_once(
                    second_store,
                    second_sink,
                    binding,
                    snap,
                    end=time.monotonic() + ROOMY_DEADLINE_S,
                    leader_instance=self.inst,
                    start_cursor=dict(self.rm.SENTINEL),
                )
            )
        )
        self.addCleanup(
            lambda: (
                first_sink.release.set(),
                [t.join(5) for t in (t1, t2) if t.ident is not None],
            )
        )  # join only threads that started
        t1.start()
        self.assertTrue(
            first_sink.entered.wait(5.0)
        )  # first is inside its locked write
        t2.start()
        self.assertTrue(attempt.wait(5.0))
        time.sleep(0.05)  # second has begun its lock attempt and is blocked
        first_sink.release.set()
        t1.join(5)
        t2.join(5)
        self.assertEqual((results["first"].emitted, results["second"].emitted), (1, 0))
        self.assertEqual(results["second"].aborted, "progress-moved")

    def test_captured_binding_is_validated_not_fresh_note(self):
        self.bind()
        write_index(self.index, row(1, to="b.implementer"))
        snap = self.rm.read_index(self.index)
        binding = self.rm.resolve_binding(self.store.load(), {}, None)
        self.store.update(
            lambda n: n.update({"seat": "z.planner"})
        )  # same root, seat switched, gen unchanged
        r = self.rm.deliver_once(
            self.store,
            self.rm.ByteSink(),
            binding,
            snap,
            end=time.monotonic() + ROOMY_DEADLINE_S,
            leader_instance=self.inst,
        )
        self.assertEqual((r.emitted, r.aborted), (0, "binding-changed"))

    def rebase_setup(self, seat="b.implementer"):
        """
        Seat a binding with a cursor the index no longer holds; the next scan must
        rebase on anchor r1.
        """
        self.bind(anchor={"file": "lane/r1.md", "position": 1})
        write_index(
            self.index, "".join(row(i, to="b.implementer") for i in range(1, 4))
        )
        self.store.update(
            lambda n: (
                n.update({"seat": seat}),
                n["progress"].__setitem__(
                    str(self.root), {"file": "lane/gone.md", "position": 9}
                ),
            )
        )
        return self.rm.resolve_binding(self.store.load(), {}, None)

    def interleave_before_lock(self, nth, action):
        """
        Run action just before the nth state-lock acquisition of this test's store.
        """
        real, calls = self.rm.NoteStore.state_lock, {"n": 0}

        def hooked(store, *a, **kw):
            calls["n"] += 1
            if calls["n"] == nth:
                action()
            return real(store, *a, **kw)

        patcher = mock.patch.object(self.rm.NoteStore, "state_lock", hooked)
        patcher.start()
        self.addCleanup(patcher.stop)
        return patcher

    def test_rebase_is_compare_and_update_against_a_newer_binding(
        self,
    ):  # final review FR2
        binding = self.rebase_setup(seat="a.planner")

        def bind_b():  # seat b binds at r3 between the stale read and the rebase lock
            self.store.update(
                lambda n: (
                    n.update({"seat": "b.implementer", "binding_gen": 2}),
                    n["progress"].__setitem__(
                        str(self.root), {"file": "lane/r3.md", "position": 3}
                    ),
                )
            )

        patcher = self.interleave_before_lock(2, bind_b)
        r, _ = self.deliver(binding=binding)
        self.assertEqual((r.emitted, r.aborted), (0, "binding-changed"))
        n = self.store.load()
        self.assertEqual(
            n["progress"][str(self.root)], {"file": "lane/r3.md", "position": 3}
        )
        self.assertNotEqual(n.get("reason"), "rebased")
        patcher.stop()
        r2, sink = self.deliver(binding=self.rm.resolve_binding(n, {}, None))
        self.assertEqual((r2.emitted, r2.aborted), (0, None))
        self.assertEqual(
            self.files(sink), []
        )  # no addressed b row precedes b's floor r3

    def test_rebase_is_compare_and_update_against_competing_progress(
        self,
    ):  # final review FR2
        binding = self.rebase_setup()
        self.interleave_before_lock(
            2,
            lambda: self.store.update(
                lambda n: n["progress"].__setitem__(
                    str(self.root), {"file": "lane/r2.md", "position": 2}
                )
            ),
        )  # another consumer moved progress
        r, _ = self.deliver(binding=binding)
        self.assertEqual((r.emitted, r.aborted), (0, "progress-moved"))
        self.assertEqual(
            self.store.load()["progress"][str(self.root)],
            {"file": "lane/r2.md", "position": 2},
        )

    def test_ordinary_rebase_still_recovers_on_the_anchor(self):  # FR2 control
        binding = self.rebase_setup()
        r, sink = self.deliver(binding=binding)
        self.assertEqual((r.emitted, r.aborted), (2, None))
        self.assertEqual(self.files(sink), ["lane/r2.md", "lane/r3.md"])
        n = self.store.load()
        self.assertEqual(n["progress"][str(self.root)]["file"], "lane/r3.md")
        self.assertEqual(n["reason"], "rebased")

    def test_prefix_stall_then_resume_yields_one_framed_line(self):
        self.bind()
        write_index(self.index, row(1, to="b.implementer"))
        sink = StallingSink(accept_first=7)
        r, _ = self.deliver(sink=sink)
        self.assertEqual((r.emitted, r.aborted), (0, "output-stalled"))
        note = self.store.load()
        self.assertEqual(note["frame"]["accepted"], 7)
        self.assertEqual(note["frame"]["identity"]["leader"], self.inst)
        self.assertEqual(note["progress"][str(self.root)], self.rm.SENTINEL)
        sink.released = True
        r, _ = self.deliver(sink=sink)
        self.assertEqual(r.emitted, 1)
        lines = bytes(sink.buf).decode().split("\n")
        self.assertEqual(json.loads(lines[0])["file"], "lane/r1.md")
        self.assertEqual(lines[1], "")
        self.assertIsNone(self.store.load()["frame"])

    def test_partial_frame_invalidated_by_drain_or_bind_abandons(self):
        self.bind()
        write_index(self.index, row(1, to="b.implementer") + row(2, to="b.implementer"))
        sink = StallingSink(accept_first=5)
        self.deliver(sink=sink)
        self.store.update(
            lambda n: n["progress"].__setitem__(
                str(self.root), {"file": "lane/r1.md", "position": 1}
            )
        )  # drain committed r1 meanwhile
        sink.released = True
        with self.assertRaises(self.rm.TransportFailed):
            self.deliver(sink=sink)
        self.bind()
        write_index(self.index, row(1, to="b.implementer"))
        sink = StallingSink(accept_first=5)
        self.deliver(sink=sink)
        self.store.update(
            lambda n: n.update({"root": "/elsewhere", "binding_gen": 9})
        )  # bind switched root
        sink.released = True
        with self.assertRaises(self.rm.TransportFailed):
            binding = self.rm.Binding("b.implementer", "/elsewhere", None, 9, "hook")
            self.rm.deliver_once(
                self.store,
                sink,
                binding,
                self.rm.read_index(self.index),
                end=time.monotonic() + ROOMY_DEADLINE_S,
                leader_instance=self.inst,
            )

    def test_foreign_frame_alive_dead_unknown(self):
        self.bind()
        write_index(self.index, row(1, to="b.implementer"))

        def plant(lock, leader="drain-other"):
            return self.store.update(
                lambda n: n.__setitem__(
                    "frame",
                    {
                        "identity": {
                            "root": str(self.root),
                            "seat": "b.implementer",
                            "binding_gen": 1,
                            "leader": leader,
                            "file": "lane/r1.md",
                            "owner": {"lock": str(lock)},
                        },
                        "data": "00",
                        "accepted": 1,
                    },
                )
            )

        live = self.store.owner_lock_path("drain-live")
        holder = hold_owner_lock(self, live)  # alive: a child holds the flock
        plant(live)
        with mock.patch.object(
            self.rm.subprocess, "run", side_effect=AssertionError("external probe")
        ):
            t0 = time.monotonic()
            r, s = self.deliver()
            probe = time.monotonic() - t0
        self.assertEqual((r.emitted, r.aborted), (0, "frame-busy"))
        self.assertLess(probe, 0.5)
        self.assertEqual(bytes(s.buf), b"")
        with self.rm.NoteStore("sess").state_lock(timeout=0.1):
            pass  # the state lock is free immediately after the probe
        holder.kill()
        holder.wait()  # dead: the flock is released by the kernel
        r, s = self.deliver()
        self.assertEqual((r.emitted, r.aborted), (1, None))
        self.assertIsNone(self.store.load()["frame"])
        self.assertFalse(live.exists())
        self.assertEqual(
            json.loads(bytes(s.buf))["file"], "lane/r1.md"
        )  # reclaimed: the full row from byte zero
        self.bind()
        unheld = self.store.owner_lock_path("drain-unheld")
        unheld.touch()
        plant(unheld)
        r, s = self.deliver()
        self.assertEqual(r.emitted, 1)
        self.assertFalse(unheld.exists())  # dead: a file nobody holds
        self.bind()
        plant(self.store.owner_lock_path("drain-missing"))  # unknown: no such file
        r, s = self.deliver()
        self.assertEqual(r.aborted, "frame-busy")
        self.assertIsNotNone(self.store.load()["frame"])
        directory = self.store.owner_lock_path("drain-dir")
        directory.mkdir()
        plant(directory)  # unknown: unreadable path
        r, s = self.deliver()
        self.assertEqual(r.aborted, "frame-busy")
        self.assertIsNotNone(self.store.load()["frame"])
        self.store.update(
            lambda n: n.__setitem__(
                "frame",
                {
                    "identity": {
                        "root": str(self.root),
                        "seat": "b.implementer",
                        "binding_gen": 1,
                        "leader": "other-follower",
                        "file": "lane/r1.md",
                    },
                    "data": "00",
                    "accepted": 1,
                },
            )
        )
        r, s = self.deliver()
        self.assertEqual(
            r.aborted, "frame-busy"
        )  # a follower frame without an owner is never stale; a new leader clears it

    def plant_owner_frame(self, lock, leader="drain-other"):
        frame = {
            "identity": {
                "root": str(self.root),
                "seat": "b.implementer",
                "binding_gen": 1,
                "leader": leader,
                "file": "lane/r1.md",
                "owner": {"lock": str(lock)},
            },
            "data": "00",
            "accepted": 1,
        }
        self.store.update(lambda n: n.__setitem__("frame", frame))
        return frame

    def test_owner_probe_is_repeatable_and_reclaim_saves_before_unlink(self):
        self.bind()
        write_index(self.index, row(1, to="b.implementer"))
        unheld = self.store.owner_lock_path("drain-unheld")
        unheld.touch()
        frame = self.plant_owner_frame(unheld)
        with self.store.state_lock():
            self.assertEqual(self.rm.owner_state(frame), "dead")
            self.assertTrue(unheld.exists())
            self.assertEqual(self.rm.owner_state(frame), "dead")
            self.assertTrue(
                unheld.exists()
            )  # observational: the evidence survives repeated probes
            saved = []
            real_save = self.store.save

            def save_then_check(note):
                real_save(note)
                saved.append(
                    unheld.exists()
                )  # the file must still exist at the moment of the durable save

            with mock.patch.object(self.store, "save", side_effect=save_then_check):
                self.rm.reclaim_frame(self.store, self.store.load(), frame)
        self.assertEqual(saved, [True])
        self.assertFalse(unheld.exists())
        self.assertIsNone(self.store.load()["frame"])  # unlink only after the save

    def test_failure_between_detection_and_durable_clear_is_recoverable(self):
        self.bind()
        write_index(self.index, row(1, to="b.implementer"))
        unheld = self.store.owner_lock_path("drain-unheld")
        unheld.touch()
        frame = self.plant_owner_frame(unheld)
        with mock.patch.object(
            self.rm.NoteStore,
            "save",
            side_effect=OSError("simulated crash before the durable clear"),
        ):
            with self.assertRaises(OSError):
                self.deliver()
        self.assertEqual(self.store.load()["frame"], frame)
        self.assertTrue(unheld.exists())  # detection consumed nothing
        r, s = self.deliver()
        self.assertEqual(r.emitted, 1)
        self.assertIsNone(self.store.load()["frame"])
        self.assertFalse(unheld.exists())  # the next invocation reclaims

    def test_owner_creation_is_invisible_to_the_sweep(self):
        opened, resume, result = threading.Event(), threading.Event(), {}

        def between():
            opened.set()
            resume.wait(5.0)

        t = threading.Thread(
            target=lambda: result.update(
                me=self.rm.stream_owner(
                    self.store, time.monotonic() + 5.0, _between=between
                )
            )
        )
        self.addCleanup(lambda: (resume.set(), t.join(5)))
        t.start()
        self.assertTrue(opened.wait(5.0))  # creator parked between open and flock
        sweeper = self.rm.NoteStore("sess")
        with self.assertRaises(self.rm.LockTimeout):
            with sweeper.state_lock(timeout=0.3):
                self.rm.sweep_owner_files(
                    sweeper
                )  # the actual sweep cannot run: the creator holds the state lock
        resume.set()
        t.join(5)
        me = result["me"]
        self.assertIsNotNone(me)
        path = pathlib.Path(me["lock"])
        self.assertTrue(path.exists())
        frame = {"identity": {"owner": {"lock": str(path)}}}
        with self.store.state_lock():
            self.assertEqual(self.rm.owner_state(frame), "alive")  # published and held
            self.assertEqual(self.rm.sweep_owner_files(self.store), 0)
            self.assertTrue(path.exists())  # a held file is never swept
        me["_lock"].release(unlink=False)
        with self.store.state_lock():
            self.assertEqual(self.rm.owner_state(frame), "dead")
            self.assertEqual(
                self.rm.sweep_owner_files(self.store), 1
            )  # released: reclaimable, then swept as unreferenced
        self.assertFalse(path.exists())

    def test_sweep_removes_only_unreferenced_acquirable_owner_files(self):
        self.bind()
        referenced = self.store.owner_lock_path("drain-referenced")
        referenced.touch()
        self.plant_owner_frame(referenced)
        orphan = self.store.owner_lock_path("drain-orphan")
        orphan.touch()
        live = self.store.owner_lock_path("drain-live")
        hold_owner_lock(self, live)
        with self.store.state_lock():
            self.assertEqual(self.rm.sweep_owner_files(self.store), 1)
        self.assertTrue(referenced.exists())
        self.assertFalse(orphan.exists())
        self.assertTrue(live.exists())
        self.assertIsNotNone(self.store.load()["frame"])

    def test_write_error_raises_transport_failed_and_commits_nothing(self):
        self.bind()
        write_index(self.index, row(1, to="b.implementer"))

        class Dead:
            def write(self, d):
                raise BrokenPipeError()

            def wait_writable(self, t):
                return True

            def flush(self):
                pass

        with self.assertRaises(self.rm.TransportFailed):
            self.deliver(sink=Dead())
        self.assertEqual(
            self.store.load()["progress"][str(self.root)], self.rm.SENTINEL
        )

    def test_slow_positive_writes_respect_deadline_and_lock_is_bounded(self):
        self.bind()
        write_index(self.index, row(1, to="b.implementer"))

        class Trickle:
            def __init__(self):
                self.buf = bytearray()

            def write(self, d):
                time.sleep(0.05)
                self.buf += d[:1]
                return 1

            def wait_writable(self, t):
                return True

            def flush(self):
                pass

        t0 = time.monotonic()
        r, _ = self.deliver(sink=Trickle(), deadline=0.2)
        self.assertEqual(r.aborted, "output-stalled")
        self.assertLess(time.monotonic() - t0, 1.0)
        other = self.rm.NoteStore("sess")
        with other.state_lock():
            t0 = time.monotonic()
            r, _ = self.deliver(deadline=0.2)
            self.assertEqual(r.aborted, "lock-timeout")
            self.assertLess(time.monotonic() - t0, 1.0)
            self.index.unlink()
            t0 = time.monotonic()
            r, _ = self.deliver(deadline=0.2)
            self.assertIn(r.aborted, ("lock-timeout",))
            self.assertLess(
                time.monotonic() - t0, 1.0
            )  # error-state update is bounded too
        write_index(self.index, row(1, to="b.implementer"))

        class ZeroOnce:
            def __init__(self):
                self.buf = bytearray()
                self.calls = 0

            def write(self, d):
                self.calls += 1
                return 0 if self.calls == 1 else (self.buf.extend(d) or len(d))

            def wait_writable(self, t):
                return True

            def flush(self):
                pass

        t0 = time.monotonic()
        r, _ = self.deliver(sink=ZeroOnce())
        self.assertEqual(r.aborted, "output-stalled")
        self.assertLess(
            time.monotonic() - t0, 0.5
        )  # zero progress returns at once: no waiting under the lock

    def test_pacing_is_per_row_and_leaves_rows_pending(self):
        self.bind()
        write_index(
            self.index, "".join(row(i, to="b.implementer") for i in range(1, 13))
        )
        pacer = self.rm.Pacer(5, 60.0)
        r, s = self.deliver(pacer=pacer)
        self.assertEqual((r.emitted, r.aborted), (5, "paced"))
        self.assertEqual(
            self.store.load()["progress"][str(self.root)]["file"], "lane/r5.md"
        )
        r, s = self.deliver(pacer=self.rm.Pacer(100, 60.0))
        self.assertEqual(r.emitted, 7)

    def test_rebase_when_progress_row_absent_and_anchor_present(self):
        write_index(
            self.index, "".join(row(i, to="b.implementer") for i in range(1, 4))
        )
        self.bind(anchor={"file": "lane/r1.md", "position": 1})
        self.store.update(
            lambda n: n["progress"].__setitem__(
                str(self.root), {"file": "lane/gone.md", "position": 2}
            )
        )
        r, s = self.deliver()
        self.assertEqual(self.files(s), ["lane/r2.md", "lane/r3.md"])
        self.assertEqual(self.store.load()["reason"], "rebased")

    def test_header_only_index_then_first_row_is_delivered(self):
        self.bind()
        self.index.write_text(HEADER)
        r, _ = self.deliver()
        self.assertEqual(r.emitted, 0)
        write_index(self.index, row(1, to="b.implementer"))
        r, s = self.deliver()
        self.assertEqual(self.files(s), ["lane/r1.md"])

    def test_completed_empty_scan_establishes_following(
        self,
    ):  # final review FR1, in-process half
        self.bind(anchor={"file": "lane/r1.md", "position": 1})
        write_index(self.index, row(1, to="b.implementer"))
        self.store.update(lambda n: n.update({"phase": "waiting-for-binding"}))
        r, sink = self.deliver()
        self.assertEqual((r.emitted, r.aborted, r.halted), (0, None, None))
        self.assertEqual(self.store.load()["phase"], "following")
        self.store.update(
            lambda n: n.update(
                {"phase": "waiting-for-binding", "binding_degraded": "x"}
            )
        )
        self.deliver()
        self.assertEqual(
            self.store.load()["phase"], "following"
        )  # legacy observation does not block recovery
        self.store.update(lambda n: n.update({"binding_degraded": None}))
        self.index.unlink()
        r, _ = self.deliver()
        self.assertEqual(r.halted, "index-missing")
        self.assertEqual(self.store.load()["phase"], "unavailable")


class FollowProcessMixin:
    """
    Helpers for real-subprocess witnesses; mixed into FollowProcessTests (T3) and
    EnvRestartReplayTests (T6).
    """

    def spawn(self, seat="b.implementer", extra_env=None, anchor=None, *,
              window_pid=None, window_start=None, session="psess"):
        env = dict(
            os.environ,
            ADT_SEAT=seat,
            ADT_RELAY_ROOT=str(self.root),
            **(extra_env or {}),
        )
        if anchor:
            env["ADT_RELAY_ANCHOR"] = anchor
        p = subprocess.Popen(
            follow_argv(window_pid, window_start, session=session),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )
        self.addCleanup(
            lambda: (p.kill(), p.wait(timeout=10), p.stdout.close(), p.stderr.close())
        )
        return p

    def wait_note(self, pred, timeout=STARTUP_WAIT_SECONDS, *, session="psess"):
        store, end = self.rm.NoteStore(session), time.monotonic() + timeout
        while time.monotonic() < end:
            note = store.load()
            if pred(note):
                return note
            time.sleep(0.05)
        self.fail(
            "note condition not observed: "
            + json.dumps(store.load(), default=str)[:300]
        )

    def wait_for_own_leader(self, proc, *, session="psess"):
        return self.wait_note(
            lambda note: (note.get("leader") or {}).get("pid") == proc.pid, session=session
        )

    def bound(self, note):
        return (
            note.get("phase") in ("following", "waiting-for-binding")
            and note.get("leader")
            and str(self.root) in note.get("progress", {})
        )

    def read_lines(self, proc, count, timeout=STARTUP_WAIT_SECONDS):
        out, end = [], time.monotonic() + timeout
        fd = proc.stdout.fileno()
        os.set_blocking(fd, False)
        buf = b""
        while len(out) < count and time.monotonic() < end:
            r, _, _ = select.select([fd], [], [], 0.2)
            if r:
                chunk = os.read(fd, 65536)
                if not chunk:
                    break
                buf += chunk
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    out.append(json.loads(line))
        return out


def utc_lstart(pid):
    """A live process's start time in `ps`'s TZ=UTC lstart format (the window test seam's format), read the
    way the doorbell reads it: from the kernel, so the tests run where no `ps` is installed (G-A1 linux leg)."""
    if str(HERE.parent) not in sys.path:
        sys.path.insert(0, str(HERE.parent))
    import window  # the module relay-monitor.py imports, beside it

    start = window.process_start(pid)
    if start is None:
        raise AssertionError(f"no start time for live pid {pid}")
    return start


def bounded(fn, timeout=STARTUP_WAIT_SECONDS):
    """Run `fn` in a thread and fail fast if it blocks (fold T3: a blocking-lock regression fails in seconds)."""
    box = {}

    def run():
        try:
            box["value"] = fn()
        except BaseException as exc:  # re-raised in the caller
            box["error"] = exc

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(timeout)
    if worker.is_alive():
        raise AssertionError(f"blocked for more than {timeout} s")
    if "error" in box:
        raise box["error"]
    return box.get("value")


class WindowDoorbellTests(FollowProcessMixin, TmpEnv):
    """One doorbell per window (DD-v3-adapter § 4.2, A4; plan Task 2)."""

    def window_key(self, pid=None):
        from .window_follow_fixture import fixed_window

        return fixed_window(self.rm.window, pid or os.getpid()).key

    def other_window(self):
        sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        self.addCleanup(lambda: (sleeper.kill(), sleeper.wait()))
        return sleeper.pid

    def test_second_doorbell_in_window_exits_silently(self):
        write_index(self.index, row(1, to="b.implementer"))
        first = self.spawn(window_pid=os.getpid())
        self.wait_note(lambda n: n.get("leader") and n.get("window") == self.window_key())
        second = self.spawn(window_pid=os.getpid())
        second.wait(timeout=STARTUP_WAIT_SECONDS)
        self.assertEqual(second.returncode, 0)
        self.assertEqual(second.stdout.read(), b"")
        self.assertEqual(second.stderr.read(), b"")
        self.assertIsNone(first.poll())

    def test_no_standby_records_are_written(self):
        write_index(self.index, row(1, to="b.implementer"))
        self.spawn(window_pid=os.getpid())
        self.wait_note(lambda n: n.get("leader"))
        second = self.spawn(window_pid=os.getpid())
        second.wait(timeout=STARTUP_WAIT_SECONDS)
        self.assertNotIn("standbys", self.rm.NoteStore("psess").load())

    def test_lock_released_on_exit_admits_next(self):
        write_index(self.index, row(1, to="b.implementer"))
        first = self.spawn(window_pid=os.getpid())
        old = self.wait_note(lambda n: n.get("leader"))["leader"]["instance"]
        first.kill()
        first.wait(timeout=STARTUP_WAIT_SECONDS)
        nxt = self.spawn(window_pid=os.getpid())
        self.wait_note(lambda n: n.get("leader") and n["leader"]["instance"] != old)
        self.assertIsNone(nxt.poll())

    def test_status_reports_window_holder(self):
        write_index(self.index, row(1, to="b.implementer"))
        self.spawn(window_pid=os.getpid())
        self.wait_note(lambda n: n.get("leader") and n.get("window"))
        state, note = bounded(lambda: self.rm.readiness(self.rm.NoteStore("psess")))
        self.assertNotIn(state, ("starting", "not-started", "standby-only"))
        line = bounded(lambda: self.rm.status_line(self.rm.NoteStore("psess"), None)).splitlines()[0]
        self.assertIn(" window=%s " % self.window_key(), line + " ")

    def test_readiness_never_takes_the_window_lock(self):
        # fold F2: a probe that takes the lock, even briefly, makes a doorbell starting then exit silently
        write_index(self.index, row(1, to="b.implementer"))
        self.spawn(window_pid=os.getpid())
        self.wait_note(lambda n: self.bound(n) and n.get("phase") == "following" and n.get("window"))

        def refuse(_lock):
            raise AssertionError("readiness took the window lock")

        with mock.patch.object(self.rm.WindowLock, "acquire", refuse):
            state, _ = bounded(lambda: self.rm.readiness(self.rm.NoteStore("psess")))
        self.assertEqual(state, "armed")

    def test_doorbell_started_during_a_probe_keeps_running(self):
        # fold F2, C's p9 shape: start a doorbell while a readiness probe runs; the no-probe control first
        write_index(self.index, row(1, to="b.implementer"))
        win = self.other_window()
        store = self.rm.NoteStore("psess")
        store.update(lambda n: n.update(window=self.window_key(win)))
        started = []

        def start_doorbell():
            started.append(self.spawn(window_pid=win))
            self.wait_for_own_leader(started[-1])

        start_doorbell()  # control: no probe running
        self.assertIsNone(started[0].poll())
        started[0].kill()
        started[0].wait(timeout=10)
        bounded(lambda: self.rm.readiness(store, _between=start_doorbell), timeout=10)
        self.assertIsNone(started[1].poll(), "the doorbell started during the probe exited")

    def test_real_window_path_uses_the_host_record(self):
        # fold T2: no ADT_WINDOW_* seam; HOME holds a sessions record for this test process, the doorbell's parent
        home = self.base / "home"
        sessions = home / ".claude" / "sessions"
        sessions.mkdir(parents=True)
        start = utc_lstart(os.getpid())
        (sessions / f"{os.getpid()}.json").write_text(json.dumps({"pid": os.getpid(), "procStart": start}))
        write_index(self.index, row(1, to="b.implementer"))
        self.spawn(extra_env={"HOME": str(home)})
        note = self.wait_note(lambda n: n.get("leader") and n.get("window"))
        self.assertEqual(note["window"], self.window_key())

    def test_different_windows_both_run(self):
        write_index(self.index, row(1, to="b.implementer"))
        a = self.spawn(window_pid=os.getpid())
        self.wait_note(lambda n: n.get("leader"))
        b = self.spawn(window_pid=self.other_window(), session="other-window")
        self.wait_for_own_leader(b, session="other-window")
        self.assertIsNone(a.poll())
        self.assertIsNone(b.poll())


def script_digest8():
    import hashlib

    return hashlib.sha256(SCRIPT.read_bytes()).hexdigest()[:8]


def kit_version():
    text = (REPO / "tools" / "relay_engine" / "version.py").read_text()
    return re.search(r'^KIT_VERSION = "([^"]+)"', text, re.M).group(1)


class BoundedStatusTests(TmpEnv):
    """`status` and SessionStart fit the locked 2 s on a wedged engine and name the doorbell (DD § 4.4, A6; Task 4)."""

    def setUp(self):
        super().setUp()
        self.store = self.rm.NoteStore("sess")
        self.store.update(lambda n: n.update(root=str(self.root)))
        self.wedged = self.base / "wedged-plugin"
        (self.wedged / "tools").mkdir(parents=True)
        (self.wedged / "tools" / "relay").write_text("import time\ntime.sleep(30)\n")

    def timed(self, argv, stdin=""):
        start = time.monotonic()
        proc = subprocess.run([sys.executable, str(SCRIPT), *argv], input=stdin, capture_output=True, text=True,
                              env=dict(os.environ), timeout=40)
        return time.monotonic() - start, proc

    def no_answer_remedy(self, plugin_root):
        # DD-v3-adapter erratum 2: the remedy names the program run_relay starts, quoted so it pastes as a command
        command = shlex.join(["python3", str(pathlib.Path(plugin_root) / "tools" / "relay"), "status", "--root", str(self.root)])
        return f"remedy: the engine check did not answer within 1.0 s; run {command} to see the daemon's state"

    def assert_no_answer(self, text, plugin_root):
        first = text.splitlines()[0] + " "
        self.assertIn(" daemon=- ", first)
        self.assertIn(" engine=no-answer ", first)
        self.assertNotIn("engine=wedged", text)
        self.assertIn(self.no_answer_remedy(plugin_root), text.splitlines())

    def test_status_returns_within_two_seconds_on_wedged_engine(self):
        elapsed, proc = self.timed(["status", "--session", "sess", "--plugin-root", str(self.wedged)])
        self.assertLess(elapsed, 2.0, proc.stdout)
        self.assert_no_answer(proc.stdout, self.wedged)

    def test_session_start_is_bounded_too(self):
        payload = json.dumps({"session_id": "sess", "hook_event_name": "SessionStart", "source": "startup"})
        elapsed, proc = self.timed(
            ["session-start", "--host", "claude-code", "--plugin-root", str(self.wedged)], stdin=payload
        )
        self.assertLess(elapsed, 2.0, proc.stdout)
        self.assert_no_answer(json.loads(proc.stdout)["hookSpecificOutput"]["additionalContext"], self.wedged)

    def test_status_names_own_version(self):
        # fold T1: the cell comes from the leader record, not from the status process's own file
        leader = dict(self.rm.leader_record(None), doorbell={"kit": "7.7.7", "sha": "abcdef12"})
        self.store.update(lambda n: n.update(leader=leader))
        line = self.rm.status_line(self.store, None).splitlines()[0] + " "
        self.assertIn(" doorbell=7.7.7@abcdef12 ", line)
        self.assertNotIn(script_digest8(), line)

    def fake_plugin(self, name, relay_source):
        root = self.base / name
        (root / "tools").mkdir(parents=True)
        (root / "tools" / "relay").write_text(relay_source)
        return root

    def test_status_bounded_when_engine_status_hangs(self):
        # fold F3, T's c2 stub: `version` answers at once and `status` hangs
        stub = self.fake_plugin("status-wedge", (
            "import json, sys, time\n"
            "if sys.argv[1] == 'version':\n"
            "    print(json.dumps({'kit': '9.9.9', 'fingerprint': 'f' * 16}))\n"
            "    sys.exit(0)\n"
            "time.sleep(30)\n"))
        elapsed, proc = self.timed(["status", "--session", "sess", "--plugin-root", str(stub)])
        self.assertLess(elapsed, 2.0, proc.stdout)
        self.assert_no_answer(proc.stdout, stub)

    def test_status_bounded_while_state_lock_held(self):
        # fold F3: another process holding the note's state lock must not hold status past 2 s
        with self.store.state_lock():
            elapsed, proc = self.timed(["status", "--session", "sess", "--plugin-root", str(self.wedged)])
        self.assertLess(elapsed, 2.0, proc.stdout + proc.stderr)
        self.assertTrue(proc.stdout.startswith("relay-monitor: "), proc.stdout + proc.stderr)

    def _virtual_status(self, mode: str, *, engine: str = "wedged") -> dict:
        # Keep the actual status path; only its blocking operations advance this clock.
        code = '''import contextlib, hashlib, importlib.util, io, json, pathlib, sys, time, subprocess
script, mode, plugin, engine = sys.argv[1:]
spec = importlib.util.spec_from_file_location("virtual_monitor", script)
m = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = m
spec.loader.exec_module(m)
identity = {"script": str(pathlib.Path(script).resolve()),
            "script_sha256": hashlib.sha256(pathlib.Path(script).read_bytes()).hexdigest(),
            "window": str(pathlib.Path(m.window.__file__).resolve()),
            "window_sha256": hashlib.sha256(pathlib.Path(m.window.__file__).read_bytes()).hexdigest()}
now, waits, cache_writes = [1024.0], [], []
class Clock:
    def monotonic(self):
        return now[0]
    def sleep(self, seconds):
        now[0] += seconds
    def __getattr__(self, name):
        return getattr(time, name)
class Process:
    def run(self, argv, **kwargs):
        timeout = kwargs["timeout"]
        waits.append(["run", argv[2], timeout])
        if engine == "late-answer" and argv[2] == "version":
            now[0] += timeout - 0.01
            return subprocess.CompletedProcess(
                argv, 0, stdout=json.dumps({"kit": "2.9.7", "fingerprint": "0" * 64}), stderr="")
        now[0] += timeout
        raise subprocess.TimeoutExpired(argv, timeout)
    def __getattr__(self, name):
        return getattr(subprocess, name)
class Window:
    def process_start(self, pid, timeout):
        waits.append(["ps", timeout])
        now[0] += timeout
        return None
    def __getattr__(self, name):
        return getattr(real_window, name)
real_window = m.window
if engine == "late-answer":
    real_update = m.NoteStore.update
    def record_update(self, fn, *args, **kwargs):
        note = self.load()
        note.pop("identity_cache", None)
        try:
            fn(note)
        except Exception:
            pass
        else:
            if "identity_cache" in note:
                cache_writes.append(note["identity_cache"])
        return real_update(self, fn, *args, **kwargs)
    m.NoteStore.update = record_update
    # Install after exec_module: bounded_root_call keeps its real _root_gate lock.
    real_threading = m.threading
    class RootEvent:
        def wait(self, seconds):
            waits.append(["root", seconds])
            now[0] += seconds
            return False
        def is_set(self):
            return False
        def set(self):
            pass
    class RootThread:
        def __init__(self, *args, **kwargs):
            pass
        def start(self):
            pass
    class Threading:
        def Event(self):
            return RootEvent()
        def Thread(self, *args, **kwargs):
            return RootThread(*args, **kwargs)
        def __getattr__(self, name):
            return getattr(real_threading, name)
    m.threading = Threading()
m.time, m.subprocess, m.window = Clock(), Process(), Window()
argv = (["status", "--session", "sess"] if mode == "status" else
        ["session-start", "--host", "claude-code"])
output = io.StringIO()
with contextlib.redirect_stdout(output):
    exit_code = m.main([*argv, "--plugin-root", plugin])
print(json.dumps({"elapsed": now[0] - 1024.0, "waits": waits, "cache_writes": cache_writes,
                  "output": output.getvalue(), "exit": exit_code, "identity": identity}))
'''
        payload = json.dumps({"session_id": "sess", "hook_event_name": "SessionStart", "source": "startup"})
        lock = self.rm.WindowLock(self.rm.session_window_key("sess"))
        self.assertTrue(lock.acquire())
        try:
            self.assertTrue(lock.stamp("virtual-status-parent", os.getpid(), None))
            with self.store.state_lock():
                proc = subprocess.run(
                    [sys.executable, "-c", code, str(SCRIPT), mode, str(self.wedged), engine],
                    input=payload if mode == "session-start" else "", capture_output=True,
                    text=True, env=dict(os.environ), timeout=10,
                )
        finally:
            lock.release()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(len(proc.stdout.splitlines()), 1, proc.stdout + proc.stderr)
        return json.loads(proc.stdout)

    def test_combined_worst_case_fits_status_budget(self):
        # Reverting G2, restarting the deadline or unbounded waits must exceed 1.33 virtual seconds.
        for mode in ("status", "session-start"):
            with self.subTest(mode=mode):
                record = self._virtual_status(mode)
                print("STATUS_BUDGET_PROBE " + json.dumps({
                    "mode": mode, "elapsed": record["elapsed"], "waits": record["waits"],
                }))
                self.assertEqual(record["identity"]["script"], str(pathlib.Path(SCRIPT).resolve()), "script_identity")
                self.assertTrue(any(w[0] == "ps" for w in record["waits"]), "ps_reached")
                self.assertLessEqual(record["elapsed"], 1.33, "elapsed_bound")
                versions = [w for w in record["waits"] if w[:2] == ["run", "version"]]
                self.assertEqual(len(versions), 1, "version_wait")
                self.assertLessEqual(versions[0][2], 1.0, "version_wait")
                self.assertFalse(any(w[:2] == ["run", "status"] for w in record["waits"]), "version_wait")
                self.assertIn(["ps", 0.25], record["waits"], "ps_wait")
                self.assertEqual(self.rm.STATUS_BUDGET, 1.3, "constants")
                self.assertEqual(self.rm.LOCK_STEP, 0.01, "constants")
                text = (record["output"] if mode == "status" else
                        json.loads(record["output"])["hookSpecificOutput"]["additionalContext"])
                self.assertIn("engine=no-answer", text)
                self.assertNotIn("engine=wedged", text)
                self.assert_no_answer(text, self.wedged)
                self.assertEqual(record["exit"], 0)

    def test_root_reads_stay_inside_the_status_deadline(self):
        # A late identity answer followed by a stalled root read shares one deadline.
        for mode in ("status", "session-start"):
            with self.subTest(mode=mode):
                record = self._virtual_status(mode, engine="late-answer")
                print("ROOT_CAP_PROBE " + json.dumps({
                    "mode": mode, "elapsed": record["elapsed"], "waits": record["waits"],
                }))
                self.assertEqual(record["identity"]["script"], str(pathlib.Path(SCRIPT).resolve()), "script_identity")
                self.assertTrue(any(w[0] == "root" for w in record["waits"]), "root_reached")
                self.assertLessEqual(record["elapsed"], 1.33, "elapsed_bound")
                versions = [w for w in record["waits"] if w[:2] == ["run", "version"]]
                self.assertEqual(len(versions), 1, "version_wait")
                self.assertLessEqual(versions[0][2], 1.0, "version_wait")
                self.assertFalse(any(w[:2] == ["run", "status"] for w in record["waits"]), "version_wait")
                text = (record["output"] if mode == "status" else
                        json.loads(record["output"])["hookSpecificOutput"]["additionalContext"])
                self.assertEqual(record["exit"], 0, "exit")
                self.assertNotIn("engine=wedged", text, "exit")

    def test_unchecked_identity_is_not_cached(self):
        # Reusing an unchecked identity would hide a recovered root for the cache TTL.
        for mode in ("status", "session-start"):
            with self.subTest(mode=mode):
                record = self._virtual_status(mode, engine="late-answer")
                text = (record["output"] if mode == "status" else
                        json.loads(record["output"])["hookSpecificOutput"]["additionalContext"])
                first_line = text.splitlines()[0]
                self.assertIn(" daemon=- ", first_line, "daemon_unchecked")
                self.assertNotIn("engine=no-answer", first_line, "daemon_unchecked")
                self.assertTrue(record["cache_writes"], "cache_write_seen")
                self.assertTrue(all(value is None for value in record["cache_writes"]), "no_cache")

    def test_session_start_bounded_while_state_lock_held(self):
        payload = json.dumps({"session_id": "sess", "hook_event_name": "SessionStart", "source": "startup"})
        with self.store.state_lock():
            elapsed, proc = self.timed(
                ["session-start", "--host", "claude-code", "--plugin-root", str(self.wedged)], stdin=payload)
        self.assertLess(elapsed, 2.0, proc.stdout + proc.stderr)
        self.assertIn("relay-monitor: ", json.loads(proc.stdout)["hookSpecificOutput"]["additionalContext"])

    def test_status_bounded_with_hung_ps(self):
        # fold F3: a hung `ps` (process start time) shares the 2 s deadline
        bindir = self.base / "bin"
        bindir.mkdir()
        (bindir / "ps").write_text("#!/bin/sh\nsleep 30\n")
        (bindir / "ps").chmod(0o755)
        leader = {"pid": os.getpid(), "start_time": "Tue Nov  3 09:00:00 2026", "instance": "i-1",
                  "identity": None, "doorbell": {"kit": "1", "sha": "1"}}
        self.store.update(lambda n: n.update(leader=leader, window="cc-1-1"))
        lock = self.rm.WindowLock("cc-1-1")
        self.assertTrue(lock.acquire())
        self.addCleanup(lock.release)
        lock.stamp("i-1")
        start = time.monotonic()
        proc = subprocess.run([sys.executable, str(SCRIPT), "status", "--session", "sess", "--plugin-root", str(self.wedged)],
                              capture_output=True, text=True, timeout=40,
                              env=dict(os.environ, PATH=f"{bindir}:{os.environ['PATH']}"))
        self.assertLess(time.monotonic() - start, 2.0, proc.stdout + proc.stderr)

    def test_identity_cache_keyed_by_plugin_root_and_never_no_answer(self):
        # fold F3/M3: another plugin root is its own cache entry; a no-answer result is never reused (erratum 2)
        calls, answers = [], {"a": "ok", "b": "ok"}

        def relay(plugin_root, *argv, **kw):
            calls.append((plugin_root, argv[0]))
            if answers[plugin_root] == "no-answer":
                return {"code": "E-NO-ANSWER", "detail": "x"}, 124
            if argv[0] == "version":
                return {"kit": "9", "fingerprint": "f" * 16}, 0
            return {"daemon": {"identity": {"kit": "9", "fp": "f" * 16}}}, 0

        with mock.patch.object(self.rm, "run_relay", relay):
            self.rm.status_line(self.store, "a")
            self.rm.status_line(self.store, "b")
            self.assertEqual([c for c in calls if c[1] == "version"], [("a", "version"), ("b", "version")])
            answers["a"] = "no-answer"
            self.store.update(lambda n: n.pop("identity_cache", None))
            self.assertIn("engine=no-answer", self.rm.status_line(self.store, "a"))
            answers["a"] = "ok"
            self.assertNotIn("engine=no-answer", self.rm.status_line(self.store, "a"))

    def test_no_answer_when_no_time_is_left(self):
        # erratum 2 paths 2 and 4: the share is spent before `relay status` can start, so none is started
        self.assertTrue((self.root / ".engine").is_dir())  # else check_identity stops at hand-root first
        with self.subTest("path-2"):
            calls = []

            def spends_the_share(plugin_root, *argv, timeout=10.0):
                calls.append(argv[0])
                if argv[0] == "version":
                    time.sleep(timeout)  # answers, but only once its whole share has gone
                    return {"kit": "9", "fingerprint": "f" * 16}, 0
                return {"daemon": {"identity": {"kit": "9", "fp": "f" * 16}}}, 0

            with mock.patch.object(self.rm, "run_relay", spends_the_share):
                ident, client, _ = self.rm.check_identity(None, str(self.root), budget=0.2)
            self.assertEqual(ident, "no-answer")
            self.assertEqual(client, {"kit": "9", "fp": "f" * 16})
            self.assertEqual(calls, ["version"])
        with self.subTest("path-4"):
            calls = []
            with mock.patch.object(self.rm, "run_relay", lambda *a, **k: calls.append(a) or ({}, 1)):
                text = self.rm.status_line(self.store, str(self.wedged), end=time.monotonic() - 1)
            self.assertEqual(calls, [])
            self.assert_no_answer(text, self.wedged)

    def test_identity_cache_reused_within_60s(self):
        calls, clock = [], [1000.0]

        def relay(plugin_root, *argv, **kw):
            calls.append(argv[0])
            if argv[0] == "version":
                return {"kit": "9", "fingerprint": "f" * 16}, 0
            return {"daemon": {"identity": {"kit": "9", "fp": "f" * 16}}}, 0

        fake_time = types.SimpleNamespace(**{**vars(time), "time": lambda: clock[0]})
        with mock.patch.object(self.rm, "run_relay", relay), mock.patch.object(self.rm, "time", fake_time):
            self.rm.status_line(self.store, None)
            clock[0] += 1
            self.rm.status_line(self.store, None)
            self.assertEqual(calls.count("version"), 1)
            clock[0] += 61  # negative control: the cache has expired
            self.rm.status_line(self.store, None)
            self.assertEqual(calls.count("version"), 2)

    def test_own_identity_without_plugin_root(self):
        for root in (None, ""):
            with self.subTest(plugin_root=root):
                self.assertEqual(self.rm.own_identity(root), {"kit": kit_version(), "sha": script_digest8()})


class DoorbellExitTests(FollowProcessMixin, TmpEnv):
    """The doorbell's own exits in stage A: window gone, terminated; nothing else (DD § 4.2, A5; plan Task 3)."""

    def setUp(self):
        source_only = {
            "test_handlers_ready_follows_early_handler_registration",
            "test_handlers_ready_order_check_rejects_bad_variants",
            "test_startup_lock_ready_follows_acquisition_and_release_handoff",
            "test_source_order_checks_do_not_load_monitor",
        }
        if self._testMethodName not in source_only:
            super().setUp()

    def sleeper(self):
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
        self.addCleanup(lambda: (p.poll() is None and p.kill(), p.wait()))
        return p

    def finish(self, proc, timeout=10):
        proc.wait(timeout=timeout)
        return proc.returncode, proc.stdout.read().splitlines(), proc.stderr.read()

    def startup_process(self, hold):
        ready = self.base / "handlers-ready"
        lock_ready = self.base / "startup-lock-ready"
        self.assertFalse(ready.exists(), "early readiness marker must be fresh")
        self.assertFalse(lock_ready.exists(), "acquired-lock readiness marker must be fresh")
        from .window_follow_fixture import fixed_window

        key = fixed_window(self.rm.window, os.getpid()).key
        lock = self.rm.WindowLock(key)._path
        started = time.monotonic()
        extra = dict(ADT_TEST_HANDLERS_READY=str(ready), **{hold: "2.0"})
        if hold == "ADT_TEST_STARTUP_DELAY":
            extra["ADT_TEST_STARTUP_LOCK_READY"] = str(lock_ready)
        proc = self.spawn(window_pid=os.getpid(), extra_env=extra)
        self.wait_startup_state(proc, ready.exists, "handlers-ready file", missing_at=lock.exists)
        return proc, lock, started

    def wait_startup_state(self, proc, predicate, state, missing_at=lambda: False):
        end = time.monotonic() + 30
        while time.monotonic() < end:
            if predicate():
                return
            if proc.poll() is not None:
                self.fail(f"startup state not observed: {state}; child exited {proc.returncode}")
            if missing_at():
                self.fail(f"startup state not observed: {state}; child reached window lock first")
            time.sleep(0.005)  # bounded observation, never a delay choosing the signal phase
        self.fail(f"startup state not observed: {state}")

    def signal_startup(self, proc, started, phase):
        proc.send_signal(signal.SIGTERM)
        signalled = time.monotonic()
        print(f"A2_PHASE {phase} spawn={started:.9f} signal={signalled:.9f} hold=2.0", file=sys.stderr)
        self.assertLess(signalled, started + 2.0,
                        f"startup phase missed: {phase}; spawn={started}, signal={signalled}, hold=2.0")
        rc, lines, err = self.finish(proc)
        self.assertEqual(rc, 0, err)
        self.assertEqual([line for line in lines if line.startswith(b"relay-monitor: stopped:")],
                         [b"relay-monitor: stopped: terminated"])
        self.assertIsNone(self.rm.NoteStore("psess").load().get("leader"))

    def early_handlers_layout(self, tree):
        guard_test = ast.parse('__name__ == "__main__" and _sys.argv[1:2] == ["follow"]').body[0].value
        guards = [node for node in tree.body if isinstance(node, ast.If)
                  and ast.dump(node.test) == ast.dump(guard_test)]
        self.assertEqual(len(guards), 1, "one main/follow early-handler guard required")
        guard = guards[0]
        loops = [node for node in guard.body if isinstance(node, ast.For)
                 and isinstance(node.iter, ast.Tuple)
                 and {ast.unparse(item) for item in node.iter.elts}
                 == {"_signal.SIGTERM", "_signal.SIGHUP", "_signal.SIGINT"}]
        self.assertEqual(len(loops), 1, "all three early stop signals must be registered")
        loop = loops[0]
        self.assertTrue(any(isinstance(node, ast.Call) and ast.unparse(node.func) == "_signal.signal"
                            and node.args and ast.unparse(node.args[0]) == ast.unparse(loop.target)
                            for node in ast.walk(loop)), "early loop must register its signals")
        ready = [node for node in guard.body if isinstance(node, ast.If)
                 and any(isinstance(part, ast.Constant) and part.value == "ADT_TEST_HANDLERS_READY"
                         for part in ast.walk(node.test))]
        self.assertEqual(len(ready), 1, "readiness publication must be in main/follow guard")
        publication = ready[0]
        self.assertTrue(any(isinstance(node, ast.Call) and ast.unparse(node.func) == "_os.open"
                            for node in ast.walk(publication)), "readiness must publish its file")
        first, last = guard.body.index(loop), guard.body.index(publication)
        self.assertLess(first, last, "readiness must follow early signal registration")
        self.assertFalse(any(isinstance(node, (ast.Import, ast.ImportFrom))
                             for statement in guard.body[first + 1:last]
                             for node in ast.walk(statement)), "no intervening import before readiness")
        delays = [node for node in tree.body if isinstance(node, ast.If)
                  and any(isinstance(part, ast.Constant) and part.value == "ADT_TEST_IMPORT_DELAY"
                          for part in ast.walk(node.test))]
        self.assertEqual(len(delays), 1, "existing import-delay boundary required")
        self.assertLess(tree.body.index(guard), tree.body.index(delays[0]),
                        "readiness must precede the import hold")
        return guard, loop, publication

    def assert_window_free(self):
        key = self.rm.NoteStore("psess").load()["window"]
        lock = self.rm.WindowLock(key)
        self.assertTrue(lock.acquire())
        lock.release()

    def test_unbound_doorbell_does_not_rewrite_note_each_poll(self):
        class StopLoop(Exception):
            pass

        saves, marks = [], []
        real_save = self.rm.NoteStore.save

        def counting_save(store, note):
            saves.append(1)
            return real_save(store, note)

        def sleep(_seconds):
            marks.append(len(saves))
            if len(marks) > 5:
                raise StopLoop()

        with (
            mock.patch.object(self.rm.NoteStore, "save", counting_save),
            mock.patch.object(self.rm, "_follow_wait", sleep),
        ):
            with self.assertRaises(StopLoop):
                self.rm.follow(ns(session="unbound-sess", host="claude-code"))
        self.assertLessEqual(marks[5] - marks[0], 1, marks)

    def test_window_gone_exits_with_one_line(self):
        write_index(self.index, row(1, to="b.implementer"))
        win = self.sleeper()
        proc = self.spawn(window_pid=win.pid)
        self.wait_note(lambda n: self.bound(n) and n.get("phase") == "following")
        win.kill()
        win.wait()
        rc, lines, _ = self.finish(proc)
        self.assertEqual(rc, 0)
        self.assertEqual(lines[-1:], [b"relay-monitor: stopped: window gone"])
        self.assertEqual(sum(1 for l in lines if l.startswith(b"relay-monitor: stopped:")), 1)
        self.assert_window_free()

    def test_pid_reuse_is_not_alive(self):
        write_index(self.index, row(1, to="b.implementer"))
        proc = self.spawn(window_pid=os.getpid(), window_start="Tue Nov  3 09:00:00 2026")
        rc, lines, _ = self.finish(proc)
        self.assertEqual((rc, lines[-1:]), (0, [b"relay-monitor: stopped: window gone"]))

    def test_unbound_doorbell_still_exits_when_window_goes(self):
        win = self.sleeper()
        env = {k: v for k, v in os.environ.items() if k not in ("ADT_SEAT", "ADT_RELAY_ROOT")}
        proc = subprocess.Popen(
            follow_argv(win.pid),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
        )
        self.addCleanup(lambda: (proc.poll() is None and proc.kill(), proc.wait(), proc.stdout.close(), proc.stderr.close()))
        self.wait_note(lambda n: n.get("leader") and n.get("phase") == "waiting-for-binding")
        win.kill()
        win.wait()
        rc, lines, _ = self.finish(proc)
        self.assertEqual((rc, lines[-1:]), (0, [b"relay-monitor: stopped: window gone"]))
        self.assert_window_free()

    def test_sigterm_cleans_up(self):
        for signum in (signal.SIGTERM, signal.SIGHUP):
            with self.subTest(signal=signum):
                write_index(self.index, row(1, to="b.implementer"))
                proc = self.spawn(window_pid=os.getpid())
                self.wait_note(lambda n: self.bound(n) and n.get("phase") == "following")
                proc.send_signal(signum)
                rc, lines, _ = self.finish(proc)
                self.assertEqual((rc, lines[-1:]), (0, [b"relay-monitor: stopped: terminated"]))
                note = self.rm.NoteStore("psess").load()
                self.assertIsNone(note["leader"])
                self.assertEqual(note["exit"]["reason"], "terminated")
                self.assert_window_free()

    def test_stop_then_start_hands_the_window_over(self):
        # final review I1: a host that stops a doorbell and starts another in the same window at once
        # (Codex `monitor stop` then `monitor start`; a Monitor-tool restart) must end with one live doorbell
        write_index(self.index, row(1, to="b.implementer"))
        first = self.spawn(window_pid=os.getpid())
        self.wait_note(lambda n: self.bound(n) and n.get("phase") == "following")
        first.send_signal(signal.SIGTERM)
        time.sleep(0.2)
        second = self.spawn(window_pid=os.getpid())
        rc, lines, _ = self.finish(first)
        self.assertEqual((rc, lines[-1:]), (0, [b"relay-monitor: stopped: terminated"]))
        time.sleep(3.0)  # past POLL_NOTE: the old doorbell has acted on its stop
        self.assertIsNone(second.poll(), "the replacement doorbell exited: the window has no doorbell")
        note = self.rm.NoteStore("psess").load()
        self.assertEqual((note.get("leader") or {}).get("pid"), second.pid)  # the old exit did not clear it
        self.assertIsNone(note.get("exit"))

    def test_session_lock_release_tolerates_already_closed_descriptor(self):
        lock = self.rm.SessionLock("psess")
        self.assertTrue(lock.acquire())
        self.addCleanup(lock.release)
        os.close(lock._fd)
        lock.release()
        self.assertIsNone(lock._fd)

    def test_stop_delay_is_inert_unless_set(self):
        trace = io.StringIO()
        with (mock.patch.dict(os.environ, clear=True),
              mock.patch.object(self.rm.time, "sleep") as sleep,
              contextlib.redirect_stderr(trace)):
            self.rm._test_stop_delay()
            sleep.assert_not_called()
            self.assertEqual(trace.getvalue(), "")
            os.environ["ADT_TEST_STOP_DELAY"] = "2"
            self.rm._test_stop_delay()
            sleep.assert_called_once_with(2.0)
            self.assertEqual(trace.getvalue(), "relay-monitor: ADT_TEST_STOP_DELAY\n")

    def test_stop_then_start_survives_a_slow_shutdown(self):
        write_index(self.index, row(1, to="b.implementer"))
        stop_delay = STARTUP_WAIT_SECONDS + 2
        first = self.spawn(window_pid=os.getpid(), extra_env={"ADT_TEST_STOP_DELAY": str(stop_delay)})
        self.wait_note(
            lambda n: self.bound(n) and n.get("phase") == "following"
            and (n.get("leader") or {}).get("pid") == first.pid
        )
        first.send_signal(signal.SIGTERM)
        marker = b"relay-monitor: ADT_TEST_STOP_DELAY\n"
        deadline = time.monotonic() + STARTUP_WAIT_SECONDS
        stderr = bytearray()
        while marker not in stderr:
            ready, _, _ = select.select([first.stderr], [], [], max(0, deadline - time.monotonic()))
            if not ready or time.monotonic() >= deadline:
                break
            block = os.read(first.stderr.fileno(), 4096)
            if not block:
                break
            stderr.extend(block)
        self.assertIn(marker, stderr, "first doorbell never entered the stop delay")
        second = self.spawn(window_pid=os.getpid())
        self.wait_for_own_leader(second)
        self.assertIsNone(first.poll(), "replacement became leader only after the first exited")
        rc, lines, _ = self.finish(first, timeout=stop_delay + STARTUP_WAIT_SECONDS)
        self.assertEqual((rc, lines[-1:]), (0, [b"relay-monitor: stopped: terminated"]))
        time.sleep(3.0)  # survival interval after the predecessor exits, not a startup allowance
        self.assertIsNone(second.poll(), "replacement exited after taking over during shutdown")
        note = self.rm.NoteStore("psess").load()
        self.assertEqual((note.get("leader") or {}).get("pid"), second.pid)
        self.assertIsNone(note.get("exit"))

    def test_engine_outage_does_not_exit(self):
        # fold T4: the doorbell runs from a tree whose `tools/relay` fails on every call
        tree = self.base / "outage-tree"
        (tree / "tools" / "adapters").mkdir(parents=True)
        for name in ("relay-monitor.py", "window.py"):
            shutil.copyfile(SCRIPT.parent / name, tree / "tools" / "adapters" / name)
        (tree / "tools" / "relay").write_text("import sys\nprint('E-DAEMON-DOWN', file=sys.stderr)\nsys.exit(3)\n")
        write_index(self.index, row(1, to="b.implementer"))
        env = dict(os.environ, ADT_SEAT="b.implementer", ADT_RELAY_ROOT=str(self.root))
        script = tree / "tools" / "adapters" / "relay-monitor.py"
        proc = subprocess.Popen(follow_argv(os.getpid(), script=script),
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
        self.addCleanup(lambda: (proc.poll() is None and proc.kill(), proc.wait(timeout=10), proc.stdout.close(), proc.stderr.close()))
        self.wait_note(lambda n: self.bound(n) and n.get("phase") == "following")
        for _ in range(3):  # every engine call this tree makes fails while the doorbell runs
            status = subprocess.run([sys.executable, str(script), "status", "--session", "psess"],
                                    capture_output=True, text=True, timeout=10, env=env)
            self.assertNotIn(" daemon=ok", status.stdout)
            self.wait_for_own_leader(proc)
        self.assertIsNone(proc.poll())
        self.assertEqual(self.rm.NoteStore("psess").load()["phase"], "following")
        write_index(self.index, row(1, to="b.implementer") + row(2, to="b.implementer"))
        self.assertEqual([d["file"] for d in self.read_lines(proc, 1)], ["lane/r2.md"])  # still delivering

    def stop_mid_backlog(self, signum, rows=6, lag=0.5):
        """L's p2e shape: the host stops reading at the stop, closes the stream `lag` later, starts a successor.

        The first doorbell holds after its first row until the stop arrives (`ADT_TEST_PAUSE_AFTER_FIRST_ROW`), so
        the stop always lands mid-backlog: unheld, a fast writer on a loaded machine emptied the backlog into the
        unread pipe between the host's read and the signal, a loss no version can prevent (G-A1 linux leg)."""
        write_index(self.index, row(1, to="b.implementer"))
        pace = {"ADT_PACE_LINES": "100000", "ADT_PACE_WINDOW": "1"}
        first = self.spawn(window_pid=os.getpid(), extra_env=dict(ADT_TEST_PAUSE_AFTER_FIRST_ROW="10", **pace))
        self.wait_note(lambda n: self.bound(n) and n.get("phase") == "following")
        write_index(self.index, "".join(row(k, to="b.implementer") for k in range(1, rows + 1)))
        fd, buf = first.stdout.fileno(), b""
        os.set_blocking(fd, False)
        while b"\n" not in buf:  # the host reads its first arrival, in small reads as L's probe does
            if select.select([fd], [], [], 0.05)[0]:
                buf += os.read(fd, 400)
        shown = {json.loads(l)["file"] for l in buf.split(b"\n")[:-1]}
        first.send_signal(signum)
        time.sleep(lag)
        first.stdout.close()
        first.wait(timeout=10)
        second = self.spawn(window_pid=os.getpid(), extra_env=dict(**pace))
        wanted = {f"lane/r{k}.md" for k in range(2, rows + 1)}
        later = {d["file"] for d in self.read_lines(second, len(wanted), timeout=STARTUP_WAIT_SECONDS)}  # re-offers may repeat
        second.kill()
        second.wait(timeout=10)
        lost = sorted(wanted - shown - later)
        return lost, dict(first=sorted(shown), second=sorted(later), rc=first.returncode,
                          progress=self.rm.NoteStore("psess").load()["progress"])

    def test_stop_mid_backlog_loses_no_arrival(self):
        # fold F1: a stopping doorbell writes no further row and leaves progress at the last row it wrote
        lost, detail = self.stop_mid_backlog(signal.SIGTERM)
        self.assertEqual(lost, [], detail)

    def test_stop_mid_backlog_control_sigkill(self):
        # the differential's control: a killed doorbell cannot write on, and lost nothing before F1 either
        lost, detail = self.stop_mid_backlog(signal.SIGKILL)
        self.assertEqual(lost, [], detail)

    def test_sigint_stops_like_sigterm(self):
        write_index(self.index, row(1, to="b.implementer"))
        proc = self.spawn(window_pid=os.getpid())
        self.wait_note(lambda n: self.bound(n) and n.get("phase") == "following")
        proc.send_signal(signal.SIGINT)
        rc, lines, err = self.finish(proc)
        self.assertEqual((rc, lines[-1:]), (0, [b"relay-monitor: stopped: terminated"]), err)
        self.assertIsNone(self.rm.NoteStore("psess").load()["leader"])

    def test_sigterm_during_startup_prints_one_line(self):
        # Missing early handlers must not be masked by the later runtime handlers.
        write_index(self.index, row(1, to="b.implementer"))
        proc, lock, started = self.startup_process("ADT_TEST_IMPORT_DELAY")
        self.assertFalse(lock.exists(), "primary startup stop reached the window lock")
        self.signal_startup(proc, started, "primary-import-hold")

    def test_sigterm_inside_the_startup_gap_stops_cleanly(self):
        # fold 2 G1: a stop after the lock is taken and before the first stamp freed the lock, and the
        # stamp then wrote through a closed descriptor (TypeError, rc 1, no stopped: line)
        write_index(self.index, row(1, to="b.implementer"))
        proc, lock, started = self.startup_process("ADT_TEST_STARTUP_DELAY")
        lock_ready = self.base / "startup-lock-ready"

        def held_empty_lock():
            return lock_ready.exists() and lock.exists() and not lock.read_bytes()

        self.wait_startup_state(proc, held_empty_lock, "held, unstamped window lock")
        self.assertIsNone(proc.poll(), "acquired-lock marker outlived the startup child")
        self.signal_startup(proc, started, "held-empty-lock")
        import fcntl
        with lock.open("rb") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                self.assertEqual(stream.read(), b"", "completed startup child left a stamp")
            finally:
                fcntl.flock(stream, fcntl.LOCK_UN)

    def test_startup_gap_probes_release_only_after_completion(self):
        import fcntl
        captured, probes = {}, []
        startup, real_flock = self.startup_process, fcntl.flock

        def capture_startup(hold):
            proc, lock, started = startup(hold)
            captured.update(proc=proc, lock=lock)
            return proc, lock, started

        def track_probe(fd, operation):
            if captured and operation == fcntl.LOCK_EX | fcntl.LOCK_NB:
                fileno = fd.fileno() if hasattr(fd, "fileno") else fd
                observed, expected = os.fstat(fileno), captured["lock"].stat()
                if (observed.st_dev, observed.st_ino) == (expected.st_dev, expected.st_ino):
                    self.assertIsNotNone(captured["proc"].poll(), "gap release probe ran before child completion")
                    probes.append(fd)
            return real_flock(fd, operation)

        with mock.patch.object(self, "startup_process", capture_startup), \
             mock.patch.object(fcntl, "flock", track_probe):
            self.test_sigterm_inside_the_startup_gap_stops_cleanly()
        self.assertEqual(len(probes), 1, "gap success must probe release on its exact lock after completion")

    def test_sigterm_before_the_imports_finish_stops_cleanly(self):
        # fold 2 G4: the stop handlers are installed before the module's imports, so a stop while they load
        # still ends with one stopped: line and exit 0, not -15
        write_index(self.index, row(1, to="b.implementer"))
        proc, lock, started = self.startup_process("ADT_TEST_IMPORT_DELAY")
        self.assertFalse(lock.exists(), "pre-import stop reached runtime state")
        self.signal_startup(proc, started, "before-imports-finish")

    def test_handlers_ready_seam_is_inert_unless_set(self):
        ready = self.base / "handlers-ready"
        write_index(self.index, row(1, to="b.implementer"))
        with mock.patch.dict(os.environ):
            os.environ.pop("ADT_TEST_HANDLERS_READY", None)
            proc = self.spawn(window_pid=os.getpid())
        self.wait_note(lambda note: self.bound(note) and note.get("phase") == "following")
        proc.send_signal(signal.SIGTERM)
        rc, lines, err = self.finish(proc)
        self.assertEqual((rc, lines[-1:]), (0, [b"relay-monitor: stopped: terminated"]), err)
        self.assertFalse(ready.exists(), "unset readiness instrumentation wrote a file")
        self.assertIsNone(self.rm.NoteStore("psess").load().get("leader"))
        ready.write_text("existing marker")
        proc = self.spawn(window_pid=os.getpid(), extra_env=dict(ADT_TEST_HANDLERS_READY=str(ready)))
        try:
            rc, _, err = self.finish(proc, timeout=STARTUP_WAIT_SECONDS)
        except subprocess.TimeoutExpired:
            self.fail("existing readiness marker was ignored instead of reporting FileExistsError")
        self.assertNotEqual(rc, 0)
        self.assertIn(b"FileExistsError", err)
        self.assertEqual(ready.read_text(), "existing marker")

    def test_handlers_ready_follows_early_handler_registration(self):
        self.early_handlers_layout(ast.parse(SCRIPT.read_text()))

    def test_handlers_ready_order_check_rejects_bad_variants(self):
        source = ast.parse(SCRIPT.read_text())
        self.early_handlers_layout(source)  # a broken candidate cannot validate its own negative fixtures
        for name in ("missing-registrations", "publication-first"):
            with self.subTest(variant=name):
                variant = copy.deepcopy(source)
                guard, loop, ready = self.early_handlers_layout(variant)
                guard.body.remove(loop if name == "missing-registrations" else ready)
                if name == "publication-first":
                    guard.body.insert(0, ready)
                # Round-trip to independently establish that rejection is not a syntax failure.
                parsed = ast.parse(ast.unparse(variant))
                with self.assertRaisesRegex(AssertionError, "early stop signals|readiness must follow"):
                    self.early_handlers_layout(parsed)

    def test_startup_lock_ready_seam_is_inert_unless_set(self):
        ready = self.base / "startup-lock-ready"
        write_index(self.index, row(1, to="b.implementer"))
        with mock.patch.dict(os.environ):
            os.environ.pop("ADT_TEST_STARTUP_LOCK_READY", None)
            proc = self.spawn(window_pid=os.getpid())
        self.wait_note(lambda note: self.bound(note) and note.get("phase") == "following")
        proc.send_signal(signal.SIGTERM)
        rc, lines, err = self.finish(proc)
        self.assertEqual((rc, lines[-1:]), (0, [b"relay-monitor: stopped: terminated"]), err)
        self.assertFalse(ready.exists(), "unset acquired-lock instrumentation wrote a marker")

        # Each failure gets fresh runtime storage, so earlier notes/stamps cannot satisfy cleanup.
        for case in ("existing", "missing-parent"):
            with self.subTest(case=case):
                runtime = self.base / case
                runtime.mkdir()
                marker = runtime / ("ready" if case == "existing" else "missing/ready")
                if case == "existing":
                    marker.write_text("existing marker")
                proc = self.spawn(window_pid=os.getpid(), extra_env=dict(TMPDIR=str(runtime),
                                                ADT_TEST_STARTUP_LOCK_READY=str(marker)))
                try:
                    rc, _, err = self.finish(proc, timeout=5)
                except subprocess.TimeoutExpired:
                    self.fail(f"{case} startup-lock marker creation was ignored")
                self.assertNotEqual(rc, 0, "startup-lock marker creation failure was hidden")
                self.assertIn(b"Traceback", err)
                self.assertIn(b"FileExistsError" if case == "existing" else b"FileNotFoundError", err)
                self.assertEqual(marker.read_text() if case == "existing" else marker.exists(),
                                 "existing marker" if case == "existing" else False)
                with mock.patch.dict(os.environ, {"TMPDIR": str(runtime)}):
                    self.assertIsNone(self.rm.NoteStore("psess").load().get("leader"))
                locks = list((self.base / "home" / ".adt" / "windows").glob("*.lock"))
                self.assertEqual(len(locks), 1, "failure did not reach acquired/pre-stamp point")
                import fcntl
                with locks[0].open("rb") as stream:
                    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    try:
                        self.assertEqual(stream.read(), b"", "failed marker allowed a first stamp")
                    finally:
                        fcntl.flock(stream, fcntl.LOCK_UN)

    def startup_lock_layout(self, tree):
        functions = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "_follow"]
        self.assertEqual(len(functions), 1, "one follow implementation required")
        body = functions[0].body
        acquisition = [node for node in body if isinstance(node, ast.If)
                       and ast.unparse(node.test) == "not leader.acquire()"]
        handoff = [node for node in body if isinstance(node, ast.Assign)
                   and ast.unparse(node) == "_STOP_RELEASE[:] = [leader]"]
        marker = [node for node in body if isinstance(node, ast.If)
                  and any(isinstance(part, ast.Constant) and part.value == "ADT_TEST_STARTUP_LOCK_READY"
                          for part in ast.walk(node.test))]
        hold = [node for node in body if isinstance(node, ast.If) and ast.unparse(node.test) == "TEST_STARTUP_DELAY"]
        stamps = [node for node in body if any(isinstance(part, ast.Call)
                  and ast.unparse(part.func) == "leader.stamp" for part in ast.walk(node))]
        self.assertEqual(len(acquisition), 1, "successful acquisition guard required")
        self.assertTrue(any(isinstance(node, ast.Return) for node in acquisition[0].body),
                        "failed acquisition must return before publication")
        self.assertEqual(len(handoff), 1, "release handoff required")
        self.assertEqual(len(marker), 1, "one child-owned startup-lock readiness publication required")
        self.assertEqual(len(hold), 1, "existing startup hold required")
        self.assertTrue(stamps, "first stamp required")
        self.assertLess(body.index(acquisition[0]), body.index(marker[0]), "readiness must follow successful acquire")
        self.assertLess(body.index(handoff[0]), body.index(marker[0]), "readiness must follow release handoff")
        self.assertLess(body.index(marker[0]), body.index(hold[0]), "readiness must precede startup hold")
        self.assertLess(body.index(marker[0]), body.index(stamps[0]), "readiness must precede first stamp")
        calls = [node for node in ast.walk(marker[0]) if isinstance(node, ast.Call)]
        self.assertTrue(any(ast.unparse(node.func) == "os.open" and len(node.args) == 3
                            and ast.unparse(node.args[1]) == "os.O_CREAT | os.O_EXCL | os.O_WRONLY"
                            and isinstance(node.args[2], ast.Constant) and node.args[2].value == 0o600
                            for node in calls), "startup-lock marker must be exclusive0600")
        self.assertTrue(any(ast.unparse(node.func) == "os.close" for node in calls),
                        "startup-lock publication must close its marker descriptor")
        return functions[0], acquisition[0], handoff[0], marker[0]

    def test_startup_lock_ready_follows_acquisition_and_release_handoff(self):
        source = ast.parse(SCRIPT.read_text())
        self.startup_lock_layout(source)
        for target in ("acquisition", "handoff"):
            with self.subTest(before=target):
                variant = copy.deepcopy(source)
                follow, acquire, handoff, marker = self.startup_lock_layout(variant)
                follow.body.remove(marker)
                follow.body.insert(follow.body.index(acquire if target == "acquisition" else handoff), marker)
                parsed = ast.parse(ast.unparse(variant))
                with self.assertRaisesRegex(AssertionError, "readiness must follow"):
                    self.startup_lock_layout(parsed)

    def test_source_order_checks_do_not_load_monitor(self):
        names = ("test_handlers_ready_follows_early_handler_registration",
                 "test_handlers_ready_order_check_rejects_bad_variants",
                 "test_startup_lock_ready_follows_acquisition_and_release_handoff")
        suite = unittest.TestSuite(type(self)(name) for name in names)
        output = io.StringIO()
        refusal = AssertionError("source-only isolation: monitor load/exec forbidden")
        loader_type = importlib.machinery.SourceFileLoader
        real_execute = loader_type.exec_module
        execute = mock.Mock(side_effect=refusal)

        def guarded_execute(loader, module):
            if pathlib.Path(loader.path).resolve() == SCRIPT.resolve():
                return execute(loader, module)
            return real_execute(loader, module)

        with mock.patch(__name__ + ".load_script", side_effect=refusal) as load, \
             mock.patch.object(loader_type, "exec_module", guarded_execute):
            # Calibrate the installed guard without executing monitor code, then count only
            # execution attempts from the actual source-order methods and their setup.
            with self.assertRaisesRegex(AssertionError, "monitor load/exec forbidden"):
                loader_type("refused_monitor", str(SCRIPT)).exec_module(types.ModuleType("refused_monitor"))
            execute.assert_called_once()
            execute.reset_mock()
            result = unittest.TextTestRunner(stream=output, verbosity=2).run(suite)
        self.assertEqual((load.call_count, execute.call_count), (0, 0),
                         "source-only isolation guard caught monitor execution:\n" + output.getvalue())
        self.assertFalse(result.errors, "source-only isolation guard caught setup/import execution:\n" + output.getvalue())
        self.assertTrue(result.wasSuccessful(), "source-only AST assertions failed:\n" + output.getvalue())
        self.assertEqual((result.testsRun, len(result.skipped), load.call_count, execute.call_count), (3, 0, 0, 0))
        print("A2_SOURCE_ONLY monitor load/exec refused; three actual source-order methods completed", file=sys.stderr)

    def test_startup_lock_observation_does_not_compete_for_lock(self):
        # Execute the actual nested parent observer, with actual WindowLock acquisition paused
        # after open. A legacy observer is held at its flock until the worker attempts acquire.
        import fcntl
        tree = ast.parse(pathlib.Path(__file__).read_text())
        cls = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "DoorbellExitTests")
        method = next(node for node in cls.body if isinstance(node, ast.FunctionDef)
                      and node.name == "test_sigterm_inside_the_startup_gap_stops_cleanly")
        observers = [node for node in method.body if isinstance(node, ast.FunctionDef) and node.name == "held_empty_lock"]
        self.assertEqual(len(observers), 1, "actual parent observer required for interference control")
        leader = self.rm.WindowLock("observer-interleaving")
        marker = self.base / "worker-acquired"
        scope = {"lock": leader._path, "lock_ready": marker}
        exec(compile(ast.fix_missing_locations(ast.Module(body=[copy.deepcopy(observers[0])], type_ignores=[])),
                     "actual-parent-observer", "exec"), scope)
        observer = scope["held_empty_lock"]
        opened, allow_acquire, attempted, release = (threading.Event() for _ in range(4))
        result = {}
        real_open, real_flock = os.open, fcntl.flock
        parent = threading.current_thread()

        def gated_open(path, *args, **kwargs):
            fd = real_open(path, *args, **kwargs)
            if threading.current_thread() is not parent and pathlib.Path(path) == leader._path:
                opened.set()
                if not allow_acquire.wait(2):
                    os.close(fd)
                    raise RuntimeError("observer control acquire gate timed out")
            return fd

        def observed_flock(fd, operation):
            value = real_flock(fd, operation)
            if threading.current_thread() is parent and operation == fcntl.LOCK_EX | fcntl.LOCK_NB:
                allow_acquire.set()
                if not attempted.wait(2):
                    real_flock(fd, fcntl.LOCK_UN)
                    raise RuntimeError("observer control worker did not attempt acquisition")
            return value

        def worker():
            try:
                result["acquired"] = leader.acquire()
                if result["acquired"]:
                    fd = real_open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                    os.close(fd)
                attempted.set()
                if result["acquired"] and not release.wait(2):
                    raise RuntimeError("observer control release gate timed out")
            except BaseException as error:
                result["error"] = repr(error)
                attempted.set()
            finally:
                leader.release()

        thread = threading.Thread(target=worker)
        with mock.patch.object(self.rm, "os", types.SimpleNamespace(**{**vars(os), "open": gated_open})), \
             mock.patch.object(fcntl, "flock", observed_flock):
            thread.start()
            try:
                self.assertTrue(opened.wait(2), "worker did not open the lock")
                self.assertFalse(observer(), "observer accepted unpublished readiness")
                allow_acquire.set()
                self.assertTrue(attempted.wait(2), "worker did not attempt acquisition")
                self.assertNotIn("error", result)
                self.assertIs(result.get("acquired"), True, "parent observer interfered with actual acquisition")
                self.assertTrue(observer(), "observer missed child-owned acquired readiness")
            finally:
                allow_acquire.set()
                release.set()
                thread.join(timeout=STARTUP_WAIT_SECONDS)
                self.assertFalse(thread.is_alive(), "owned observer-control worker leaked")

    def test_stamp_after_release_writes_nothing(self):
        lock = self.rm.WindowLock("w-gap")
        self.assertTrue(lock.acquire())
        lock.release()
        lock.stamp("late", os.getpid(), "x")  # the stop handler released it first: no write, no error
        self.assertIsNone(lock.holder())

    def test_leader_record_engine_call_has_the_identity_budget(self):
        seen = []

        def relay(plugin_root, *argv, timeout=10.0):
            seen.append((argv, timeout))
            return {}, 1

        with mock.patch.object(self.rm, "run_relay", relay):
            self.rm.leader_record(None)
        self.assertEqual([a for a, _ in seen], [("version",)])
        self.assertLessEqual(seen[0][1], self.rm.IDENTITY_BUDGET)


class IdleCostTests(TmpEnv):
    """Fold F6: an idle bound doorbell starts no process per liveness poll (L C3: ps 59 times a minute)."""

    def test_idle_bound_doorbell_spawns_nothing_per_poll(self):
        class StopLoop(Exception):
            pass

        write_index(self.index, row(1, to="b.implementer"))
        spawns, marks = [], []
        real_run, real_popen = subprocess.run, subprocess.Popen

        def counting_run(*a, **kw):
            spawns.append(a[0] if a else kw.get("args"))
            return real_run(*a, **kw)

        class CountingPopen(real_popen):
            def __init__(self, *a, **kw):
                spawns.append(a[0] if a else kw.get("args"))
                super().__init__(*a, **kw)

        def sleep(_seconds):
            marks.append(len(spawns))
            if len(marks) > 12:
                raise StopLoop()

        from .window_follow_fixture import fixed_window

        env = {"ADT_SEAT": "b.implementer", "ADT_RELAY_ROOT": str(self.root)}
        fixture = fixed_window(self.rm.window, os.getpid())
        with (
            mock.patch.dict(os.environ, env),
            mock.patch.object(self.rm, "follow_window", return_value=fixture),
            mock.patch("subprocess.run", counting_run),
            mock.patch("subprocess.Popen", CountingPopen),
            mock.patch.object(self.rm, "_follow_wait", sleep),
        ):
            with self.assertRaises(StopLoop):
                self.rm.follow(ns(session="idle-sess", host="claude-code"))
        self.assertEqual(marks[12] - marks[2], 0, spawns[marks[2]:])


class FollowProcessTests(FollowProcessMixin, TmpEnv):
    """
    Real subprocess witnesses: crash injection, takeover on real streams, backlog
    pacing, note-refresh recovery.
    """

    def _b7_stop(self, p):
        if p.poll() is None:
            p.kill()
        p.wait(timeout=10)
        for stream in (p.stdin, p.stdout, p.stderr):
            if stream and not stream.closed:
                stream.close()

    def _b7_spawn(self, fault=None, anchor=None):
        marker=self.base/'fault-entered';gate=self.base/'fault-release';counts=self.base/'signature-count'
        marker.unlink(missing_ok=True);gate.unlink(missing_ok=True);counts.unlink(missing_ok=True)
        code=f'''
import importlib.util,sys,os,threading
from pathlib import Path
from types import SimpleNamespace
spec=importlib.util.spec_from_file_location('relay_monitor',{str(SCRIPT)!r})
m=importlib.util.module_from_spec(spec);sys.modules[spec.name]=m;spec.loader.exec_module(m)
index=Path({str(self.index)!r});marker=Path({str(marker)!r});gate=Path({str(gate)!r});counts=Path({str(counts)!r});fault={fault!r};used=False;fds=set()
raw_open=os.open;raw_read=os.read;raw_close=os.close;raw_stat=Path.stat;signature=m.index_signature
waiter=threading.Event()
def barrier():
    global used
    if not used:
        used=True;marker.write_text('entered')
        while not gate.exists(): waiter.wait(.01)
def opening(path,*a,**k):
    fd=raw_open(path,*a,**k)
    if str(path)==str(index): fds.add(fd)
    return fd
def reading(fd,*a,**k):
    if fd in fds: barrier()
    return raw_read(fd,*a,**k)
def closing(fd):
    fds.discard(fd);return raw_close(fd)
def stating(path,*a,**k):
    if path==index: barrier()
    return raw_stat(path,*a,**k)
def counted(path):
    with counts.open('a') as f: f.write('scan\\n')
    return signature(path)
if fault=='read': m.os.open=opening;m.os.read=reading;m.os.close=closing
elif fault=='stat': Path.stat=stating
elif fault=='count': m.index_signature=counted
m.follow(SimpleNamespace(session='psess',host='claude-code',root=None,anchor={anchor!r},plugin_root=None))
'''
        env=dict(os.environ,ADT_SEAT='b.implementer',ADT_RELAY_ROOT=str(self.root))
        if anchor: env['ADT_RELAY_ANCHOR']=anchor
        p=subprocess.Popen([sys.executable,'-c',code],stdout=subprocess.PIPE,stderr=subprocess.PIPE,env=env)
        self.addCleanup(self._b7_stop,p)
        # each case's windows time the follower, not its start: the leader record lands before the first read,
        # after Python's start and the engine identity call, which a loaded machine stretches (G-A1 linux leg)
        self.wait_note(lambda n:(n.get('leader') or {}).get('pid')==p.pid,timeout=STARTUP_WAIT_SECONDS)
        return p,gate,marker,counts

    def _b7_seed(self, file='lane/r1.md', position=1):
        self.rm.NoteStore('psess').update(lambda n:n.update(seat='b.implementer',root=str(self.root),binding_source='hook',anchor=file,progress={str(self.root):dict(file=file,position=position)}))

    def _b7_status(self):
        with mock.patch.object(self.rm,'check_identity',return_value=('ok',{},{})):
            return self.rm.status_line(self.rm.NoteStore('psess'),None)

    def _b7_unavailable(self, token='index-unreadable', timeout=1.5):
        return self.wait_note(lambda n:n.get('phase')=='unavailable' and n.get('reason')==token,timeout=timeout)

    def test_follower_seed_signature_and_scan_share_one_budget(self):
        FifoCallersTests._child(self, """
index.write_text(header)
original=m.read_index;calls=[]
original_start=m.process_start_time
def startup_poll(pid):
    # subprocess timeout polling may sleep before the follower's first wake.
    time.sleep(.001)
    return original_start(pid)
m.process_start_time=startup_poll
first=[]
def read(path):
    calls.append('read')
    if len(calls)==1:
        first.append(time.monotonic())  # the shared budget starts at the first root read, not at startup (G-A1)
        t.assertEqual(m.bounded_root_call(lambda:threading.Event().wait(.6)).kind,'ok')
    return original(path)
def signature(path):
    calls.append('signature');m.bounded_root_call(blocked);return m.SIGNATURE_STALLED
class End(BaseException): pass
def stop(seconds): raise End()
m.read_index=read;m.index_signature=signature
with mock.patch.dict(os.environ,ADT_SEAT='b.implementer',ADT_RELAY_ROOT=str(root)),mock.patch.object(m,'_follow_wait',stop):
    try: m.follow(args())
    except End: pass
    t.assertLess(time.monotonic()-first[0],1.25)  # one 1.0 s budget for both calls; two would pass 1.6 s
t.assertEqual(calls,['read','signature','read'])
t.assertEqual(m.NoteStore('fifo').load()['reason'],'root-stalled')
""")

    def test_healthy_follower_retains_idle_polling(self):
        write_index(self.index,'');self._b7_seed(None,0)
        p,gate,marker,counts=self._b7_spawn('count')
        try:
            self.wait_note(lambda n:n.get('phase')=='following',timeout=2)
            before=len(counts.read_text().splitlines())
            threading.Event().wait(self.rm.POLL_INDEX*1.2)
            after=len(counts.read_text().splitlines())
            self.assertLessEqual(after-before,3,'healthy empty scans spin instead of polling')
        finally: self._b7_stop(p)

    def test_follower_survives_each_unreadable_form(self):
        import socket
        for form in ('rename','inplace','directory','fifo','socket','utf8','root','large'):
            with self.subTest(form=form):
                self.rm.NoteStore('psess').path.unlink(missing_ok=True)
                self._b7_seed();write_index(self.index,row(1,to='b.implementer')+row(2,to='b.implementer'))
                sock=None;p=None;detail='EACCES'
                try:
                    if form=='rename':
                        replacement=self.root/'replacement';replacement.write_text(HEADER);replacement.chmod(0);replacement.replace(self.index)
                    elif form=='inplace': self.index.chmod(0)
                    elif form=='directory': self.index.unlink();self.index.mkdir();detail='not-regular-file'
                    elif form=='fifo': self.index.unlink();os.mkfifo(self.index);detail='not-regular-file'
                    elif form=='socket':
                        self.index.unlink();sock=socket.socket(socket.AF_UNIX)
                        # A short relative socket path avoids the Darwin address limit.
                        old=os.getcwd()
                        try: os.chdir(self.root);sock.bind('INDEX.md')
                        finally: os.chdir(old)
                        try: fd=os.open(self.index,os.O_RDONLY|os.O_NONBLOCK)
                        except OSError as exc: detail=errno.errorcode[exc.errno]
                        else: os.close(fd);detail='not-regular-file'
                    elif form=='utf8': self.index.write_bytes(b'\xff');detail='not-utf-8'
                    elif form=='root': self.root.chmod(0)
                    elif form=='large': self.index.write_bytes(b'x'*(16*1024*1024+1));detail='too-large'
                    p,_,_,_=self._b7_spawn()
                    note=self._b7_unavailable()
                    self.assertEqual(note['reason_detail'],detail)
                    threading.Event().wait(3*self.rm.POLL_INDEX)
                    self.assertIsNone(p.poll())
                finally:
                    self.root.chmod(0o700)
                    if p: self._b7_stop(p)
                    if sock: sock.close()
                    if form=='directory': self.index.rmdir()
                    else: self.index.chmod(0o600);self.index.unlink()

    def test_follower_stall_reports_root_stalled_and_stays_alive(self):
        for fault in ('read','stat'):
            with self.subTest(fault=fault):
                self.rm.NoteStore('psess').path.unlink(missing_ok=True)
                write_index(self.index,row(1,to='b.implementer'));self._b7_seed()
                p,gate,marker,_=self._b7_spawn(fault)
                try:
                    self._b7_unavailable('root-stalled',timeout=1.5)
                    self.assertTrue(marker.exists())
                    threading.Event().wait(self.rm.POLL_INDEX)
                    self.assertIsNone(p.poll())
                    gate.touch()
                    self.wait_note(lambda n:n.get('phase')=='following' and not n.get('reason'),timeout=2.5)
                    self.assertIn('relay-monitor: armed',self._b7_status())
                finally: gate.touch();self._b7_stop(p)

    def test_follower_recovers_after_restore_including_in_place_chmod(self):
        write_index(self.index,row(1,to='b.implementer')+row(2,to='b.implementer'));self._b7_seed()
        signature=self.rm.index_signature(self.index);self.index.chmod(0)
        p,_,_,_=self._b7_spawn()
        try:
            self._b7_unavailable();self.index.chmod(0o644)
            self.assertEqual(self.rm.index_signature(self.index),signature)
            self.wait_note(lambda n:n.get('phase')=='following' and not n.get('reason'),timeout=2*self.rm.POLL_INDEX)
            self.assertIn('relay-monitor: armed',self._b7_status())
            self.assertEqual([d['file'] for d in self.read_lines(p,1,timeout=1)],['lane/r2.md'])
            self.assertEqual(self.read_lines(p,1,timeout=.2),[])
        finally: self.index.chmod(0o600);self._b7_stop(p)

    def test_recovery_on_empty_scan_clears_reason_and_detail(self):
        write_index(self.index,row(1,to='b.implementer'));self._b7_seed();self.index.chmod(0)
        p,_,_,_=self._b7_spawn()
        try:
            self._b7_unavailable();self.index.chmod(0o644)
            note=self.wait_note(lambda n:n.get('phase')=='following' and not n.get('reason'),timeout=2*self.rm.POLL_INDEX)
            self.assertIsNone(note.get('reason_detail'));self.assertIn('relay-monitor: armed',self._b7_status())
            self.assertEqual(self.read_lines(p,1,timeout=.2),[])
        finally: self.index.chmod(0o600);self._b7_stop(p)

    def test_first_read_with_anchor_defers_seed(self):
        write_index(self.index,row(1,to='b.implementer')+row(2,to='b.implementer'));self.index.chmod(0)
        p,_,_,_=self._b7_spawn(anchor='lane/r1.md')
        try:
            note=self._b7_unavailable();self.assertNotIn(str(self.root),note['progress']);self.assertIsNone(note.get('anchor'))
            self.index.chmod(0o644)
            self.assertEqual([d['file'] for d in self.read_lines(p,1,timeout=2)],['lane/r2.md'])
            self.assertEqual(self.read_lines(p,1,timeout=.2),[])
        finally: self.index.chmod(0o600);self._b7_stop(p)

    def test_first_read_without_anchor_seeds_at_first_readable_tail(self):
        for token in ('index-unreadable','root-stalled','index-malformed'):
            with self.subTest(token=token):
                self.rm.NoteStore('psess').path.unlink(missing_ok=True)
                write_index(self.index,row(1,to='b.implementer')+row(2,to='b.implementer'))
                if token=='index-unreadable': self.index.chmod(0)
                elif token=='index-malformed': self.index.write_text('bad header\n'+row(1)+row(2))
                p,gate,_,_=self._b7_spawn('read' if token=='root-stalled' else None)
                try:
                    note=self._b7_unavailable(token)
                    self.assertNotIn(str(self.root),note['progress']);self.assertIsNone(note.get('anchor'))
                    self.index.chmod(0o644)
                    write_index(self.index,''.join(row(i,to='b.implementer') for i in (1,2,3)))
                    gate.touch()
                    note=self.wait_note(lambda n:n.get('phase')=='following',timeout=2.5)
                    self.assertEqual(note['progress'][str(self.root)],dict(file='lane/r3.md',position=3))
                    self.assertEqual(self.read_lines(p,1,timeout=.2),[])
                    write_index(self.index,''.join(row(i,to='b.implementer') for i in (1,2,3,4)))
                    self.assertEqual([d['file'] for d in self.read_lines(p,1,timeout=2)],['lane/r4.md'])
                finally: gate.touch();self.index.chmod(0o600);self._b7_stop(p)

    def test_first_read_empty_readable_index_seeds_none(self):
        write_index(self.index,'');self.index.chmod(0);p,_,_,_=self._b7_spawn()
        try:
            self._b7_unavailable();self.index.chmod(0o644)
            note=self.wait_note(lambda n:n.get('phase')=='following',timeout=2.5)
            self.assertEqual(note['progress'][str(self.root)],dict(file=None,position=0))
            write_index(self.index,row(1,to='b.implementer'))
            self.assertEqual([d['file'] for d in self.read_lines(p,1,timeout=2)],['lane/r1.md'])
        finally: self.index.chmod(0o600);self._b7_stop(p)

    def test_first_read_missing_index_keeps_base_seed(self):
        p,_,_,_=self._b7_spawn()
        try:
            note=self._b7_unavailable('index-missing')
            self.assertEqual(note['progress'][str(self.root)],dict(file=None,position=0))
            write_index(self.index,row(1,to='b.implementer'))
            self.assertEqual([d['file'] for d in self.read_lines(p,1,timeout=2)],['lane/r1.md'])
        finally: self._b7_stop(p)

    def test_restored_index_replay_is_pinned(self):
        write_index(self.index,row(1,to='b.implementer')+row(2,to='b.implementer'))
        saved=self.root/'saved-index';self.index.rename(saved);p,_,_,_=self._b7_spawn()
        try:
            self._b7_unavailable('index-missing');saved.rename(self.index)
            self.assertEqual([d['file'] for d in self.read_lines(p,2,timeout=2)],['lane/r1.md','lane/r2.md'])
        finally: self._b7_stop(p)

    def test_established_progress_is_not_reseeded(self):
        self._b7_seed();write_index(self.index,row(1,to='b.implementer')+row(2,to='b.implementer'));self.index.chmod(0)
        p,_,_,_=self._b7_spawn()
        try:
            note=self._b7_unavailable();self.assertEqual(note['progress'][str(self.root)],dict(file='lane/r1.md',position=1))
            self.index.chmod(0o644)
            self.assertEqual([d['file'] for d in self.read_lines(p,1,timeout=2)],['lane/r2.md'])
        finally: self.index.chmod(0o600);self._b7_stop(p)

    def test_note_written_during_scan_wakes_without_index_change(self):
        self._assert_note_wake()

    def test_note_wake_survives_polling_process_probe(self):
        self._assert_note_wake(force_poll=True)

    def _assert_note_wake(self, force_poll=False):
        polls = []

        class PollingProcess(subprocess.Popen):
            def _try_wait(child, wait_flags):
                if wait_flags == os.WNOHANG and not getattr(child, "forced_poll", False):
                    child.forced_poll = True
                    polls.append(child.pid)
                    return 0, 0
                return super()._try_wait(wait_flags)

        def polling_probe(args, **kwargs):
            with PollingProcess(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=kwargs.get("text", False)) as child:
                stdout, stderr = child.communicate(timeout=kwargs.get("timeout"))
                return subprocess.CompletedProcess(args, child.returncode, stdout, stderr)

        probe_module = types.SimpleNamespace(**{
            **vars(subprocess), "run": polling_probe if force_poll else subprocess.run,
        })
        # fold 2 G3: start times come from the kernel; the `ps` fallback is the remaining process probe, so
        # force it (kernel read refused) and make its child enter the polling wait; the `ps` it starts is a
        # stand-in printing this process's real row, so the case runs where no `ps` is installed (G-A1)
        kernel = (lambda pid: None) if force_poll else self.rm.window._kernel_start_epoch
        bindir = pathlib.Path(tempfile.mkdtemp(dir=self.base))
        (bindir / "ps").write_text("#!/bin/sh\necho '%d %s python3'\n" % (os.getppid(), utc_lstart(os.getpid())))
        (bindir / "ps").chmod(0o755)
        path = f"{bindir}{os.pathsep}{os.environ.get('PATH', '')}" if force_poll else os.environ.get("PATH", "")
        with (
            mock.patch.object(self.rm.window, "subprocess", probe_module),
            mock.patch.object(self.rm.window, "_kernel_start_epoch", kernel),
            mock.patch.dict(os.environ, {"PATH": path}),
        ):
            self._exercise_note_wake()
        if force_poll:
            self.assertGreaterEqual(len(polls), 1, "probe never entered polling wait")

    def _exercise_note_wake(self):
        write_index(self.index, row(1, to="b.implementer"))
        store = self.rm.NoteStore("scan-session")
        store.update(
            lambda note: note.update(
                {
                    "seat": "b.implementer",
                    "root": str(self.root),
                    "binding_source": "hook",
                    "binding_gen": 1,
                    "progress": {str(self.root): {"file": "lane/r1.md", "position": 1}},
                }
            )
        )
        index_before = self.rm.index_signature(self.index)
        lock = self.rm.WindowLock("sess-scan-session")
        self.addCleanup(lock.release)
        seen = []

        class StopLoop(Exception):
            pass

        def scan(*args, **kwargs):
            seen.append(store.load().get("reason"))
            if len(seen) == 2:
                raise StopLoop()
            old_mtime = store.mtime()
            store.update(lambda note: note.update({"reason": "mid-scan-edit"}))
            os.utime(store.path, ns=(old_mtime + 1000000, old_mtime + 1000000))
            return self.rm.DeliverResult()

        with (
            mock.patch.object(self.rm, "deliver_once", side_effect=scan),
            mock.patch.object(self.rm, "WindowLock", return_value=lock),
            mock.patch.object(self.rm, "FdSink", return_value=self.rm.ByteSink()),
            mock.patch.object(self.rm, "_follow_wait", side_effect=StopLoop),
        ):
            with self.assertRaises(StopLoop):
                self.rm.follow(ns(session="scan-session", host="claude-code"))
        self.assertEqual(seen, [None, "mid-scan-edit"])
        self.assertEqual(self.rm.index_signature(self.index), index_before)

    def test_closed_stdout_records_transport_failure_and_releases_lock(self):
        write_index(self.index, row(1, to="b.implementer"))
        proc = self.spawn()
        before = self.wait_note(self.bound)
        progress = before["progress"]
        self.assertEqual(progress[str(self.root)]["file"], "lane/r1.md")
        proc.stdout.close()
        write_index(self.index, row(1, to="b.implementer") + row(2, to="b.implementer"))
        proc.wait(timeout=STARTUP_WAIT_SECONDS)
        after = self.rm.NoteStore("psess").load()
        with self.subTest("exit"):
            self.assertEqual(proc.returncode, 1)
        with self.subTest("phase"):
            self.assertEqual(after["phase"], "unavailable")
        with self.subTest("reason"):
            self.assertEqual(after["reason"], "transport-failed")
        with self.subTest("leader"):
            self.assertIsNone(after["leader"])
        with self.subTest("progress"):
            self.assertEqual(after["progress"], progress)
        probe = self.rm.WindowLock(after["window"])
        self.addCleanup(probe.release)
        self.assertTrue(probe.acquire())

    def test_crash_after_flush_before_persist_reemits_exactly_one_row(self):
        write_index(
            self.index,
            row(1, to="b.implementer")
            + row(2, to="b.implementer")
            + row(3, to="b.implementer"),
        )
        p = self.spawn(
            extra_env={"ADT_TEST_CRASH_AFTER_FLUSH": "1"}, anchor="lane/r1.md"
        )
        first = self.read_lines(p, 1)
        p.wait(STARTUP_WAIT_SECONDS)
        self.assertEqual(p.returncode, 9)
        self.assertEqual(first[0]["file"], "lane/r2.md")
        p = self.spawn(anchor="lane/r1.md")
        got = self.read_lines(p, 2)
        self.assertEqual(
            [g["file"] for g in got], ["lane/r2.md", "lane/r3.md"]
        )  # r2 once more (the ruled bound), then r3

    def test_backlog_above_pace_is_delivered_paced_without_loss(self):
        self.index.write_text(HEADER)  # bind at a header-only index: sentinel cursor
        p = self.spawn(extra_env={"ADT_PACE_LINES": "5", "ADT_PACE_WINDOW": "1.0"})
        self.wait_note(
            lambda n: self.bound(n)
            and n["progress"][str(self.root)] == self.rm.SENTINEL
        )  # observed bound at the sentinel before rows exist
        write_index(
            self.index, "".join(row(i, to="b.implementer") for i in range(1, 13))
        )  # twelve rows arrive at once
        early = self.read_lines(p, 12, timeout=0.6)
        self.assertLessEqual(len(early), 5)
        rest = self.read_lines(p, 12 - len(early), timeout=6.0)
        self.assertEqual(
            [g["file"] for g in early + rest], [f"lane/r{i}.md" for i in range(1, 13)]
        )

    def _assert_tail_readiness_armed(self):
        rm = self.rm
        w = rm.window
        samples = {}

        def capture(owner, name, label, stack, pick=lambda value: value):
            original = getattr(owner, name)

            def wrapped(*args, **kwargs):
                value = original(*args, **kwargs)
                samples.setdefault(label, []).append(pick(value))
                return value

            stack.enter_context(mock.patch.object(owner, name, wrapped))

        @contextlib.contextmanager
        def read_proc_stat(*args, **kwargs):
            with open(*args, **kwargs) as handle:
                def lines():
                    for line in handle:
                        if line.startswith("btime "):
                            samples.setdefault("observed_btime", []).append(line.strip())
                        yield line
                yield lines()

        def record_open(path, *args, **kwargs):
            if path == "/proc/stat":
                return read_proc_stat(path, *args, **kwargs)
            return open(path, *args, **kwargs)

        load = rm.NoteStore.load
        note_reads = 0

        def capture_note(store):
            nonlocal note_reads
            value = load(store)
            note_reads += 1
            sample = {"window": value.get("window"), "leader": value.get("leader")}
            if note_reads == 1:
                samples["note_read_1_window_key"] = sample
            elif note_reads == 2:
                samples["note_read_2_state"] = sample
            else:
                samples.setdefault("reread", []).append(sample)
            return value

        with contextlib.ExitStack() as stack:
            capture(rm.WindowLock, "holder", "stamp", stack)
            stack.enter_context(mock.patch.object(rm.NoteStore, "load", capture_note))
            capture(rm, "process_probe", "pid_probe", stack)
            capture(rm, "process_start_time", "observed_start_time", stack)
            capture(w, "process_start_id", "observed_start_id", stack)
            capture(w, "_linux_start_ticks", "observed_ticks", stack)
            stack.enter_context(mock.patch.object(w, "open", record_open, create=True))
            actual, note = rm.readiness(rm.NoteStore("psess"))

        if actual != "armed":
            stamp = (samples.get("stamp") or [None])[-1] or {}
            leader = note.get("leader") or {}
            process = stamp if stamp.get("pid") is not None else (
                leader if stamp and leader.get("instance") == stamp.get("instance") else {}
            )
            diagnostic = {
                **samples,
                "phase": note.get("phase"),
                "pid": process.get("pid"),
                "recorded_start_time": process.get("start_time"),
                "recorded_start_id": process.get("start_id"),
                "stamp_time_btime": "unavailable",
                "stamp_time_raw_ticks": "unavailable",
            }
            for label in ("observed_start_time", "observed_start_id", "observed_btime", "observed_ticks"):
                diagnostic.setdefault(label, "not read")
            self.assertEqual(actual, "armed", "readiness inputs: " + json.dumps(diagnostic, sort_keys=True))

    def test_followup_tail_diagnostic_labels_decision_reads(self):
        rm = self.rm
        first = {"window": "sess-psess", "leader": {"instance": "first"}}
        second = {"window": "sess-other", "leader": {"instance": "second"}, "phase": "following"}
        sequence = mock.Mock()
        sequence.read.side_effect = [first, second]
        sequence.holder.return_value = None
        with (
            mock.patch.object(rm.NoteStore, "load", sequence.read),
            mock.patch.object(rm.WindowLock, "holder", sequence.holder),
            self.assertRaises(AssertionError) as failure,
        ):
            self._assert_tail_readiness_armed()
        self.assertEqual([call[0] for call in sequence.mock_calls], ["read", "holder", "read"])
        msg = str(failure.exception)
        payload = json.loads(msg.split("readiness inputs: ", 1)[1])
        self.assertIn("note_read_1_window_key", payload)
        self.assertIn("note_read_2_state", payload)
        self.assertEqual(payload["note_read_1_window_key"],
                         {"window": "sess-psess", "leader": {"instance": "first"}})
        self.assertEqual(payload["note_read_2_state"],
                         {"window": "sess-other", "leader": {"instance": "second"}})
        self.assertNotIn("reread", payload)  # the two decision-time reads are not later samples

    def test_followup_tail_diagnostic_labels_extra_read_as_reread(self):
        rm = self.rm
        first = {"window": "sess-psess", "leader": {"instance": "first"}}
        second = {"window": "sess-psess", "leader": {"instance": "second"}, "phase": "following"}
        extra = {"window": "sess-extra", "leader": {"instance": "extra"}}

        def probe_with_extra_read(*_args):
            # This probe runs inside real readiness, after it has loaded the decision note.
            rm.NoteStore("psess").load()
            return rm.PROC_DEAD

        with (
            mock.patch.object(rm.NoteStore, "load", side_effect=[first, second, extra]) as reads,
            mock.patch.object(rm.WindowLock, "holder", return_value={"pid": 123, "instance": "second"}),
            mock.patch.object(rm, "process_liveness", side_effect=probe_with_extra_read) as probe,
            self.assertRaises(AssertionError) as failure,
        ):
            self._assert_tail_readiness_armed()
        probe.assert_called_once()
        self.assertEqual(reads.call_count, 3)
        payload = json.loads(str(failure.exception).split("readiness inputs: ", 1)[1])
        self.assertEqual(payload["note_read_1_window_key"], first)
        self.assertEqual(payload["note_read_2_state"], {"window": second["window"], "leader": second["leader"]})
        self.assertEqual(payload["reread"], [extra])

    def test_env_bound_follower_at_index_tail_is_armed_without_new_rows(
        self,
    ):  # final review FR1
        write_index(self.index, row(1, to="b.implementer"))
        p = self.spawn(seat="b.implementer")
        note = self.wait_note(lambda n: self.bound(n) and n.get("phase") == "following")
        self.assertEqual(note["progress"][str(self.root)]["file"], "lane/r1.md")
        self._assert_tail_readiness_armed()
        write_index(self.index, row(1, to="b.implementer") + row(2, to="b.implementer"))
        self.assertEqual(
            self.read_lines(p, 1)[0]["file"], "lane/r2.md"
        )  # arrival control
        self._assert_tail_readiness_armed()
        p.kill()
        p.wait()
        q = self.spawn(seat="b.implementer")
        self.wait_note(
            lambda n: n.get("phase") == "following"
            and n.get("leader", {}).get("pid") == q.pid
        )  # resume at the tail: armed with no backlog
        self._assert_tail_readiness_armed()
        q.kill()
        q.wait()

    def test_unbound_or_indexless_follower_is_not_armed(self):  # FR1 negatives
        p = self.spawn(seat="b.implementer")  # no INDEX.md yet
        self.wait_note(
            lambda n: n.get("leader")
            and n.get("phase") in ("unavailable", "waiting-for-binding")
        )
        self.assertNotEqual(self.rm.readiness(self.rm.NoteStore("psess"))[0], "armed")
        p.kill()
        p.wait()

    def test_env_restart_with_new_seat_on_known_root_gets_its_own_floor(
        self,
    ):  # D8-R1 (floors half; the replay half is EnvRestartReplayTests in T6)
        self.index.write_text(HEADER)
        p = self.spawn(seat="b.implementer")
        first = self.wait_note(
            lambda n: self.bound(n) and len(n.get("floors", [])) == 1
        )
        old_floor = dict(first["floors"][0])
        write_index(self.index, row(1, to="b.implementer"))
        self.assertEqual(self.read_lines(p, 1)[0]["file"], "lane/r1.md")
        self.wait_note(
            lambda n: n["progress"][str(self.root)].get("file") == "lane/r1.md"
            # D9-R2: the checkpoint is persisted before the kill (output precedes
            # persistence by design)
        )
        p.kill()
        p.wait()
        q = self.spawn(seat="c.reviewer")  # same session, same root, new seat
        note = self.wait_note(
            lambda n: n.get("seat") == "c.reviewer" and len(n.get("floors", [])) == 2
        )
        self.assertEqual(note["floors"][0], old_floor)
        self.assertEqual(note["floors"][1]["seat"], "c.reviewer")
        self.assertEqual(note["floors"][1]["root"], str(self.root))
        self.assertEqual(
            note["floors"][1]["file"], "lane/r1.md"
        )  # the new pair's floor is the preserved progress, not a reset
        self.assertEqual(note["binding_source"], "env")
        self.assertEqual(note["progress"][str(self.root)]["file"], "lane/r1.md")
        write_index(self.index, row(1, to="b.implementer") + row(2, to="c.reviewer"))
        self.assertEqual(self.read_lines(q, 1)[0]["file"], "lane/r2.md")
        after = self.wait_note(
            lambda n: n["progress"][str(self.root)].get("file") == "lane/r2.md"
        )  # D9-R2: clean checkpointed transition; the crash window keeps its own test
        q.kill()
        q.wait()
        self.assertEqual(len(after["floors"]), 2)
        self.assertEqual(
            after["floors"][0], old_floor
        )  # the restart added exactly one floor and moved nothing

    def test_missing_anchor_recovers_on_note_refresh_without_index_change(self):
        write_index(self.index, row(1, to="b.implementer") + row(2, to="b.implementer"))
        store = self.rm.NoteStore("psess")
        store.update(
            lambda n: (
                n.update(
                    {
                        "seat": "b.implementer",
                        "root": str(self.root),
                        "anchor": "lane/gone.md",
                        "binding_gen": 1,
                        "binding_source": "hook",
                    }
                ),
                n["progress"].__setitem__(
                    str(self.root), {"file": "lane/gone.md", "position": 5}
                ),
            )
        )
        p = subprocess.Popen(
            [
                sys.executable,
                str(SCRIPT),
                "follow",
                "--host",
                "claude-code",
                "--session",
                "psess",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=dict(os.environ),
        )
        self.addCleanup(
            lambda: (p.kill(), p.wait(), p.stdout.close(), p.stderr.close())
        )
        self.wait_note(lambda n: n.get("reason") == "anchor-not-found")
        store.update(
            lambda n: n.update({"anchor": "lane/r1.md", "binding_gen": 2})
        )  # a bind refresh, index bytes unchanged
        got = self.read_lines(p, 1, timeout=STARTUP_WAIT_SECONDS)
        self.assertEqual(got[0]["file"], "lane/r2.md")


class BindTests(TmpEnv):
    def _b7_bind_probe(self, body):
        setup="""
index.write_text(header+one);(root/'lane'/'r1.md').write_text('relay')
store=m.NoteStore('fifo')
payload=dict(session_id='fifo',cwd=str(root),hook_event_name='PostToolUse',tool_input={'command':'tools/relay submit d.md --root '+str(root)},tool_response={'stdout':json.dumps(dict(path='lane/r1.md',render_state='rendered',duplicate=False))})
output=io.StringIO();errors=io.StringIO()
def invoke(mode):
    with __import__('contextlib').redirect_stdout(output),__import__('contextlib').redirect_stderr(errors):
        if mode=='manual': return m.bind(args(manual=True,root=str(root),anchor='lane/r1.md'))
        sys.stdin=io.StringIO(json.dumps(payload));return m.bind(args())
"""
        FifoCallersTests._child(self,setup+body)

    def test_bind_refusal_names_index_condition(self):
        for token in ('index-unreadable','index-missing','index-malformed','root-stalled'):
            for mode in ('manual','hook'):
                with self.subTest(token=token,mode=mode):
                    self._b7_bind_probe(f"""
m.read_index=lambda path:m.IndexSnapshot(error={token!r})
real_threading = m.threading
class RootThread:
    def __init__(self, *, target, **kwargs): self.target = target
    def start(self): self.target()
class Threading:
    def Thread(self, *args, **kwargs): return RootThread(*args, **kwargs)
    def __getattr__(self, name): return getattr(real_threading, name)
# Root reads run inline so the result does not depend on the 1.0 s root budget.
m.threading = Threading()
rc=invoke({mode!r})
if {mode!r}=='manual':
    t.assertEqual(rc,1);t.assertEqual(errors.getvalue(),'relay-monitor: manual bind refused: '+{token!r}+'\\n')
else:
    t.assertEqual(rc,0);t.assertEqual(store.load()['bind_observation']['reason'],{token!r})
t.assertIsNone(store.load().get('seat'))
""")

    def test_discovery_stall_is_typed(self):
        for mode in ('manual','hook'):
            with self.subTest(mode=mode):
                self._b7_bind_probe(f"""
m.discover_root_like_cli=lambda operand,cwd,plugin_root:blocked()
start=time.monotonic();rc=invoke({mode!r})
t.assertLess(time.monotonic()-start,1.5);t.assertTrue(entered.is_set())
if {mode!r}=='manual':
    t.assertEqual(rc,1);t.assertEqual(errors.getvalue(),'relay-monitor: manual bind refused: root-stalled\\n')
else:
    t.assertEqual(rc,0);t.assertEqual(store.load()['bind_observation']['reason'],'root-stalled')
t.assertIsNone(store.load().get('seat'));t.assertIsNone(store.load().get('root'))
""")

    def test_path_check_stall_is_typed(self):
        for mode,site in (('manual','path'),('hook','path'),('hook','read')):
            with self.subTest(mode=mode,site=site):
                self._b7_bind_probe(f"""
site={site!r}
if site=='path': m.path_under_root=lambda root,rel:blocked()
with __import__('contextlib').ExitStack() as stack:
    if site=='read':
        stack.enter_context(mock.patch.object(m.os,'open',track_open));stack.enter_context(mock.patch.object(m.os,'read',stalled_read))
    start=time.monotonic();rc=invoke({mode!r})
    t.assertLess(time.monotonic()-start,1.5);t.assertTrue(entered.is_set())
    if {mode!r}=='manual':
        t.assertEqual(rc,1);t.assertEqual(errors.getvalue(),'relay-monitor: manual bind refused: root-stalled\\n')
    else:
        t.assertEqual(rc,0);t.assertEqual(store.load()['bind_observation']['reason'],'root-stalled')
""")

    def test_rebind_checks_observation_root_instead_of_bound_root(self):
        import shlex
        observed = self.other_root()
        self.store.update(lambda note: note.update(root=str(self.root)))
        for provenance in ("command", "inferred"):
            for row_in_observation in (False, True):
                with self.subTest(provenance=provenance, row_in_observation=row_in_observation):
                    write_index(self.index, "" if row_in_observation else row(1))
                    write_index(observed / "INDEX.md", row(1) if row_in_observation else "")
                    self.store.update(lambda note: note.update(bind_observation={"root": str(observed), "root_provenance": provenance, "receipts": ["lane/r1.md"]}))
                    line = self.rm.rebind_line(self.store.load(), "sess")
                    if row_in_observation:
                        prefix = "rebind, may need operator approval: " if provenance == "command" else "rebind (root inferred, check it, may need operator approval): "
                        self.assertTrue(line.startswith(prefix))
                        words = shlex.split(line.removeprefix(prefix))
                        self.assertEqual(words[words.index("--root") + 1], str(observed))
                        self.assertEqual(words[words.index("--anchor") + 1], "lane/r1.md")
                    else:
                        self.assertTrue(line.startswith("# rebind: incomplete"))
                        self.assertNotIn("bind --manual", line)
                    self.assertEqual(self.store.load()["root"], str(self.root))

    def test_lookup_rejects_nul_root_and_requires_exact_file_cell(self):
        self.assertEqual(self.rm.receipt_row_lookup(str(self.root) + "\0", "lane/r1.md"), "unreadable")
        self.assertEqual(self.rm.receipt_row_lookup(str(self.root), "lane/r1.md"), "match")
        self.assertEqual(self.rm.receipt_row_lookup(str(self.root), "lane/./r1.md"), "no-match")

    def test_nonrow_receipt_under_command_provenance_gets_incomplete_hint(self):
        (self.root / "lane/missing.md").write_text("not filed")
        rc, output = self._hook_output(self._submit(anchor="lane/missing.md"))
        self.assertEqual(rc, 0)
        record = self.store.load()["bind_observation"]
        self.assertEqual((record["reason"], record["root_provenance"]), ("receipt-mismatch", "command"))
        hint = json.loads(output)["hookSpecificOutput"]["additionalContext"]
        self.assertTrue(hint.startswith("# rebind: incomplete"))
        self.assertNotIn("bind --manual", hint)
        with mock.patch.object(self.rm, "check_identity", return_value=("ok", {}, {})):
            status = self.rm.status_line(self.store, None)
        self.assertIn("# rebind: incomplete", status)
        self.assertNotIn("bind --manual", status)

    def test_complete_hint_appears_once_row_exists(self):
        import shlex
        self._hook_output(self._submit(anchor="lane/missing.md"))
        before = self.store.load()["bind_observation"]
        self.assertTrue(self.rm.rebind_line(self.store.load(), "sess").startswith("# rebind: incomplete"))
        with self.index.open("a") as stream:
            stream.write(row(2, file="lane/missing.md"))
        with mock.patch.object(self.rm, "check_identity", return_value=("ok", {}, {})):
            status = self.rm.status_line(self.store, None)
        hint = next(line for line in status.splitlines() if line.startswith("rebind, may need operator approval: "))
        words = shlex.split(hint.removeprefix("rebind, may need operator approval: "))
        self.assertEqual(words[-4:], ["--root", str(self.root), "--anchor", "lane/missing.md"])
        self.assertEqual(self.store.load()["bind_observation"], before)

    def test_command_observation_with_unreadable_index_gets_incomplete_hint(self):
        self._hook_output(self._submit(anchor="lane/missing.md"))
        with mock.patch.object(self.rm, "read_index", side_effect=PermissionError("fixture unreadable")):
            hint = self.rm.rebind_line(self.store.load(), "sess")
        self.assertTrue(hint.startswith("# rebind: incomplete"))
        self.assertNotIn("bind --manual", hint)

    def test_inferred_observation_follows_index_readability(self):
        self._hook_output(self._miss())
        record = self.store.load()["bind_observation"]
        self.assertEqual(record["root_provenance"], "inferred")
        self.assertTrue(self.rm.rebind_line(self.store.load(), "sess").startswith("rebind (root inferred, check it, may need operator approval): "))
        with mock.patch.object(self.rm, "read_index", side_effect=PermissionError("fixture unreadable")):
            self.assertTrue(self.rm.rebind_line(self.store.load(), "sess").startswith("# rebind: incomplete"))
        self.assertTrue(self.rm.rebind_line(self.store.load(), "sess").startswith("rebind (root inferred, check it, may need operator approval): "))
        self.assertEqual(self.store.load()["bind_observation"], record)

    def test_refused_manual_bind_exits_one_with_reason(self):
        self._manual()
        before = self.store.path.read_bytes()
        (self.root / "lane/missing.md").write_text("not filed")
        result = subprocess.run(inline_script_argv("bind", "--manual", "--session", "sess", "--root", str(self.root), "--anchor", "lane/missing.md"), capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stderr, "relay-monitor: manual bind refused: receipt-mismatch\n")
        self.assertEqual(result.stdout, "")
        self.assertEqual(self.store.path.read_bytes(), before)

    def test_manual_bind_usage_and_session_errors_exit_two(self):
        before = set(self.base.rglob("*"))
        for operands, reason in ((["--root", str(self.root)], "manual bind needs"), (["--anchor", "lane/r1.md"], "manual bind needs"), (["--root", str(self.root), "--anchor", "lane/r1.md", "--session", "../bad"], "invalid-session-id")):
            with self.subTest(operands=operands):
                result = subprocess.run(inline_script_argv("bind", "--manual", "--session", "sess", *operands), capture_output=True, text=True, timeout=10)
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stdout, "")
                self.assertEqual(len(result.stderr.splitlines()), 1)
                self.assertIn(reason, result.stderr)
                self.assertEqual(set(self.base.rglob("*")), before)

    def test_successful_manual_bind_is_silent(self):
        result = subprocess.run(inline_script_argv("bind", "--manual", "--session", "sess", "--root", str(self.root), "--anchor", "lane/r1.md"), capture_output=True, text=True, timeout=10)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))
        self.assertEqual(self.store.load()["anchor"], "lane/r1.md")
        self.assertEqual(self.store.load()["seat"], "a.planner")

    def test_manual_bind_unexpected_error_is_not_swallowed(self):
        bootstrap = """import importlib.util, sys
from pathlib import Path
spec = importlib.util.spec_from_file_location('fault_adapter', sys.argv[1])
m = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = m
spec.loader.exec_module(m)
""" + INLINE_ROOT_READS_SOURCE + """
def fail(*args, **kwargs):
    Path(sys.argv[2]).write_text('bind fault reached')
    raise RuntimeError('injected bind fault')
m.bind_from_receipt = fail
raise SystemExit(m.main(sys.argv[3:]))
"""
        for manual in (False, True):
            with self.subTest(manual=manual):
                marker = self.base / ("manual-fault" if manual else "hook-fault")
                self.assertFalse(marker.exists())
                args = ["bind", "--host", "codex"]
                if manual:
                    args += ["--manual", "--session", "sess", "--root", str(self.root), "--anchor", "lane/r1.md"]
                result = subprocess.run([sys.executable, "-c", bootstrap, str(SCRIPT), str(marker), *args], input=self._submit(), capture_output=True, text=True, timeout=10)
                self.assertEqual(marker.read_text(), "bind fault reached")
                self.assertEqual(result.stdout, "")
                if manual:
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("RuntimeError: injected bind fault", result.stderr)
                else:
                    self.assertEqual(result.returncode, 0)
                    self.assertNotIn("Traceback", result.stderr)

    def test_probe_shells_report_interactive(self):
        # Dropping -i would make the comment probes vacuous.
        self.assertTrue(callable(globals().get("run_detached_shell")), "missing run_detached_shell")
        check = "case $- in *i*) printf 'INTERACTIVE\\n';; *) printf 'NOT_INTERACTIVE\\n';; esac\nexit\n"
        shapes = (["zsh", "-f", "-i"], ["bash", "--noprofile", "--norc", "-i"], ["zsh", "-f", "-i", "-c"])
        for shell in shapes:
            for interactive in (True, False):
                with self.subTest(shell=shell, interactive=interactive):
                    argv = shell if interactive else [arg for arg in shell if arg != "-i"]
                    result = run_detached_shell([*argv, check]) if "-c" in argv else run_detached_shell(argv, check)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stdout, "INTERACTIVE\n" if interactive else "NOT_INTERACTIVE\n", result.stderr)

    def test_probe_launch_completes_under_a_controlling_terminal(self):
        # Removing detachment must fail even when the outer runner has no tty.
        self.assertTrue(callable(globals().get("run_detached_shell")), "missing run_detached_shell")
        report = self.base / "pty-probe.json"
        harness = r'''
import errno, importlib.util, json, os, pathlib, pty, select, signal, subprocess, sys, time
report = pathlib.Path(sys.argv[2])
state = {}
def interrupted(signum, frame):
    raise RuntimeError("harness interrupted")
signal.signal(signal.SIGTERM, interrupted)
pid, fd = pty.fork()
if pid == 0:
    children = []
    real_popen = subprocess.Popen
    class ObservedPopen(real_popen):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            children.append(self)
    try:
        state["isatty"] = os.isatty(0)
        tty = os.open("/dev/tty", os.O_RDWR)
        os.close(tty)
        state["controlling_terminal"] = True
        assert state["isatty"]
        spec = importlib.util.spec_from_file_location("b12_probe_tests", sys.argv[1])
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        subprocess.Popen = ObservedPopen  # observe real child handles for reaping proof
        script = "printf 'AFTER_HINT\\n'\nexit\n"
        try:
            result = module.run_detached_shell(["zsh", "-f", "-i"], script)
            state["main"] = {"stdout": result.stdout, "returncode": result.returncode}
        except subprocess.TimeoutExpired:
            state["main"] = {"error": "TimeoutExpired"}
        state["control_launch_reached"] = True
        report.write_text(json.dumps(state))
        try:
            subprocess.run(["zsh", "-f", "-i"], input=script, capture_output=True, text=True, timeout=3)
            state["control"] = "unexpected completion"
        except subprocess.TimeoutExpired:
            state["control"] = "TimeoutExpired from shell launch"
    except BaseException as exc:
        state["error"] = repr(exc)
    finally:
        subprocess.Popen = real_popen
        for child in children:
            if child.poll() is None:
                child.kill()
            child.wait()
        state["children"] = [{"pid": child.pid, "returncode": child.returncode} for child in children]
        state["shells_reaped"] = all(child.returncode is not None for child in children)
        report.write_text(json.dumps(state))
    os._exit(0 if "error" not in state else 1)
status = None
try:
    deadline = time.monotonic() + 25
    while status is None:
        if time.monotonic() >= deadline:
            raise TimeoutError("pty harness budget expired")
        if select.select([fd], [], [], .1)[0]:
            try:
                os.read(fd, 65536)
            except OSError as exc:
                if exc.errno != errno.EIO:
                    raise
        done, value = os.waitpid(pid, os.WNOHANG)
        if done:
            status = value
finally:
    if status is None:
        os.kill(pid, signal.SIGTERM)  # grandchild finally kills and waits for its shells
        deadline = time.monotonic() + float(sys.argv[3])
        while status is None and time.monotonic() < deadline:
            done, value = os.waitpid(pid, os.WNOHANG)
            if done:
                status = value
            else:
                time.sleep(.05)
        if status is None:
            os.kill(pid, signal.SIGKILL)
            _, status = os.waitpid(pid, 0)
    os.close(fd)
state = json.loads(report.read_text())
state["pty_child_reaped"] = True
state["pty_child_exit"] = os.waitstatus_to_exitcode(status)
report.write_text(json.dumps(state))
'''
        process = subprocess.Popen(
            [sys.executable, "-c", harness, str(pathlib.Path(__file__).resolve()), str(report), str(STARTUP_WAIT_SECONDS)],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, start_new_session=True,
        )
        try:
            stdout, stderr = process.communicate(timeout=40)
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.communicate(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.communicate()
        self.assertEqual(process.returncode, 0, stderr)
        self.assertEqual(stdout, "")
        result = json.loads(report.read_text())
        self.assertNotIn("error", result)
        self.assertTrue(result["isatty"])
        self.assertTrue(result["controlling_terminal"])
        self.assertTrue(result["control_launch_reached"])
        self.assertEqual(result["control"], "TimeoutExpired from shell launch")
        self.assertTrue(result["pty_child_reaped"])
        self.assertEqual(result["pty_child_exit"], 0)
        self.assertTrue(result["shells_reaped"])
        self.assertEqual(len(result["children"]), 2)
        self.assertEqual(result["main"], {"stdout": "AFTER_HINT\n", "returncode": 0})

    def test_every_hint_form_is_inert_or_runnable_in_shells(self):
        import shlex
        marker = self.base / "must-not-exist"
        shells = (["sh", "-c"], ["bash", "-c"], ["zsh", "-f", "-i", "-c"])
        for provenance in ("none", "command", "inferred"):
            record = dict(root=str(self.root), root_provenance=provenance, receipts=["lane/r1.md"])
            if provenance == "none":
                record["receipts"] = [f"$(touch {marker})", f"`touch {marker}`", "a'; touch nope; '"]
            hint = self.rm.rebind_line({"bind_observation": record}, "sess")
            if provenance == "none":
                for shell in shells:
                    result = run_detached_shell([*shell, hint], timeout=10)
                    self.assertFalse(marker.exists())
                    self.assertEqual(result.stdout, "")
            else:
                prefix = "rebind, may need operator approval: " if provenance == "command" else "rebind (root inferred, check it, may need operator approval): "
                words = shlex.split(hint.removeprefix(prefix))
                self.assertEqual(words, ["python3", str(SCRIPT.resolve()), "bind", "--manual", "--session", "sess", "--root", str(self.root), "--anchor", "lane/r1.md"])
                for shell in shells:
                    # Shell parsing, without executing a real manual bind.
                    result = run_detached_shell([*shell, "printf '%s\\n' " + hint.removeprefix(prefix)], timeout=10)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stdout.splitlines(), words)

    def _assert_incomplete_in_interactive_shells(self, hint):
        import shlex
        # Sentinel executables cover all fixed words, including an old separator
        # mutant and the dropped-value marker, without defining a hash command.
        sentinels = self.base / "hint-sentinels"
        sentinels.mkdir(exist_ok=True)
        names = ["rebind:", "incomplete", "incomplete,", "supply", "--root",
                 "and", "--anchor", "seen=", "command", "text="]
        names += [word for word in shlex.split(hint) if word.startswith("dropped=")]
        for name in names:
            executable = sentinels / name
            executable.write_text("#!/bin/sh\nprintf 'FIXED_WORD_EXECUTED\\n'\n")
            executable.chmod(0o755)
        modes = [(["zsh", "-f", "-i"], "unsetopt interactivecomments"),
                 (["zsh", "-f", "-i"], "setopt interactivecomments"),
                 (["bash", "--noprofile", "--norc", "-i"], "shopt -u interactive_comments"),
                 (["bash", "--noprofile", "--norc", "-i"], "shopt -s interactive_comments"),
                 (["sh"], "")]
        for shell, option in modes:
            with self.subTest(shell=shell, option=option, hint=hint):
                script = option + "\nPATH=" + shlex.quote(str(sentinels)) + ":$PATH\n"
                script += hint + "\nprintf 'AFTER_HINT\\n'\nexit\n"
                result = run_detached_shell(shell, script, timeout=10)
                self.assertEqual(result.stdout, "AFTER_HINT\n", result.stderr)
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_incomplete_hint_fixed_words_are_inert_with_comments_disabled(self):
        marker = self.base / "incomplete-hostile-marker"
        cases = [(["lane/r1.md"], []),
                 ([f"$(touch {marker})", f"`touch {marker}`", f"a'; touch {marker}; '"],
                  [f"$(touch {marker})", "a|b&c;d<e>f(g)\nnext"])]
        for receipts, operands in cases:
            hint = self.rm.rebind_line({"bind_observation": dict(
                receipts=receipts, command_roots=operands, root_provenance="none")}, "sess")
            self._assert_incomplete_in_interactive_shells(hint)
            self.assertFalse(marker.exists())
            self.assertNotIn("\n", hint)

    def test_incomplete_hint_truncation_keeps_complete_quoted_values(self):
        import shlex
        prefix = "# rebind: incomplete, supply --root and --anchor seen="
        # A quoted value exactly fills the bound; the next value forces a cut.
        value = "a b" + "x" * (1024 - len(prefix) - 2 - 3)
        exact = self.rm.rebind_line({"bind_observation": dict(receipts=[value])}, "sess")
        self.assertEqual(len(exact), 1024)
        self.assertEqual(shlex.split(exact)[-1], "seen=" + value)
        self._assert_incomplete_in_interactive_shells(exact)
        for receipts, operands in [([value, "last"], []),
                                    (["lane/r1.md", value], ["root with spaces"]),
                                    (["lane/r1.md"], [value, "last"])]:
            with self.subTest(receipts=receipts, operands=operands):
                hint = self.rm.rebind_line({"bind_observation": dict(
                    receipts=receipts, command_roots=operands)}, "sess")
                self.assertLessEqual(len(hint), 1024)
                try:
                    words = shlex.split(hint)
                except ValueError as error:
                    self.fail(f"truncation left an open quote: {error}")
                self.assertRegex(words[-1], r"^dropped=[1-9][0-9]*$")
                self._assert_incomplete_in_interactive_shells(hint)

    def test_runnable_approval_prefixes_preserve_hook_and_status_arguments(self):
        import shlex
        root = self.base / "root with ' quote: text"
        (root / ".engine").mkdir(parents=True)
        receipt = "lane/it's a: receipt.md"
        write_index(root / "INDEX.md", row(1, file=receipt))
        response = json.dumps(dict(path=receipt, render_state="rendered", duplicate=False))
        expected = ["python3", str(SCRIPT.resolve()), "bind", "--manual", "--session", "sess",
                    "--root", str(root), "--anchor", receipt]
        for provenance, prefix in [("command", "rebind, may need operator approval: "),
                                   ("inferred", "rebind (root inferred, check it, may need operator approval): ")]:
            with self.subTest(provenance=provenance):
                command = ("tools/relay submit d.md --root " + shlex.quote(str(root))
                           if provenance == "command" else "time tools/relay submit d.md")
                payload = json.loads(self.payload(command, response, call_id=provenance))
                payload["cwd"] = str(root)
                rc, output = self._hook_output(json.dumps(payload))
                self.assertEqual(rc, 0)
                self.assertEqual(self.store.load()["bind_observation"]["root_provenance"], provenance)
                context = json.loads(output)["hookSpecificOutput"]["additionalContext"]
                with mock.patch.object(self.rm, "check_identity", return_value=("ok", {}, {})):
                    status = self.rm.status_line(self.store, None).splitlines()[-1]
                for line in (context, status):
                    self.assertTrue(line.startswith(prefix))
                    self.assertEqual(shlex.split(line.split(": ", 1)[1]), expected)
                    self.assertLessEqual(len(line), 1024)
                    self.assertTrue(all(32 <= ord(c) <= 126 for c in line))

    def test_runnable_approval_prefixes_count_toward_line_bound(self):
        import shlex
        for provenance, prefix in [("command", "rebind, may need operator approval: "),
                                   ("inferred", "rebind (root inferred, check it, may need operator approval): ")]:
            with self.subTest(provenance=provenance):
                record = dict(root=str(self.root), root_provenance=provenance, receipts=["lane/r1.md"])
                args = ["python3", str(SCRIPT.resolve()), "bind", "--manual", "--session", "s",
                        "--root", str(self.root), "--anchor", "lane/r1.md"]
                session = "s" + "x" * (1024 - len(prefix + shlex.join(args)))
                args[args.index("--session") + 1] = session
                line = self.rm.rebind_line({"bind_observation": record}, session)
                self.assertTrue(line.startswith(prefix))
                self.assertEqual(len(line), 1024)
                self.assertEqual(shlex.split(line.split(": ", 1)[1]), args)
                overflow = self.rm.rebind_line({"bind_observation": record}, session + "x")
                self.assertTrue(overflow.startswith("# rebind: incomplete, supply "))
                self.assertNotIn("bind --manual", overflow)
                self.assertLessEqual(len(overflow), 1024)

    def test_lookup_reports_match_no_match_and_unreadable(self):
        self.assertEqual(self.rm.receipt_row_lookup(str(self.root), "lane/r1.md"), "match")
        self.assertEqual(self.rm.receipt_row_lookup(str(self.root), "lane/missing.md"), "no-match")
        with mock.patch.object(self.rm, "read_index", side_effect=PermissionError("fixture unreadable")):
            self.assertEqual(self.rm.receipt_row_lookup(str(self.root), "lane/r1.md"), "unreadable")
        self.index.unlink()
        self.assertEqual(self.rm.receipt_row_lookup(str(self.root), "lane/r1.md"), "unreadable")
        self.index.write_text("malformed index\n")
        self.assertEqual(self.rm.receipt_row_lookup(str(self.root), "lane/r1.md"), "unreadable")

    def test_inference_allows_readable_nonmatching_second_candidate(self):
        other = self.other_root()
        write_index(other / "INDEX.md", "")
        with mock.patch.object(self.rm, "discover_root_like_cli", return_value=str(other)):
            result = self.rm.attribute_root(self.rm.SubmitParse(False), str(other), {"root": str(self.root)}, [{"path": "lane/r1.md"}], None, ([], False))
        self.assertEqual(result, (str(self.root), "inferred"))

    def test_inference_withheld_when_second_candidate_unreadable_in_either_order(self):
        other = self.other_root()
        real_read = self.rm.read_index
        ordered = []
        def observe_order(path):
            ordered.append(str(path.parent))
            return real_read(path)
        with mock.patch.object(self.rm, "discover_root_like_cli", return_value=str(self.root)), mock.patch.object(self.rm, "read_index", side_effect=observe_order):
            self.rm.attribute_root(self.rm.SubmitParse(False), str(self.root), {"root": str(other)}, [{"path": "lane/r1.md"}], None, ([], False))
        self.assertEqual(len(ordered), 2)
        self.assertEqual(set(ordered), {str(self.root), str(other)})
        for bad_position in (0, 1):
            for malformed in (False, True):
                with self.subTest(bad_position=bad_position, malformed=malformed):
                    bad = ordered[bad_position]
                    good = ordered[1 - bad_position]
                    write_index(pathlib.Path(good) / "INDEX.md", row(1))
                    pathlib.Path(bad, "INDEX.md").write_text("malformed\n")
                    reads = []
                    def read(path):
                        reads.append(str(path.parent))
                        if str(path.parent) == bad and not malformed:
                            raise PermissionError("fixture unreadable")
                        return real_read(path)
                    with mock.patch.object(self.rm, "discover_root_like_cli", return_value=str(self.root)), mock.patch.object(self.rm, "read_index", side_effect=read):
                        result = self.rm.attribute_root(self.rm.SubmitParse(False), str(self.root), {"root": str(other)}, [{"path": "lane/r1.md"}], None, ([], False))
                    self.assertEqual(result, (None, "none"))
                    self.assertEqual(reads, ordered[:bad_position + 1])

    def _advance_stamps(self):
        # A stray save must change persisted bytes even within one real second.
        import itertools
        ticks = itertools.count()
        patcher = mock.patch.object(self.rm, "now_stamp", side_effect=lambda: f"test-stamp-{next(ticks):08d}")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_fd_duplication_before_submit_verb_binds(self):
        command = f"tools/relay 2>&1 submit d.md --root {self.root} --key {self.key}"
        self.assertTrue(self.rm.parse_submit_command(command).ok)
        rc, out = self._hook_output(self.payload(command, self.receipt))
        self.assertEqual(rc, 0)
        self.assertEqual(out, "")
        self.assertEqual(self.store.load()["anchor"], "lane/r1.md")
        self.assertEqual(self.store.load()["binding_gen"], 1)

    def test_hook_context_escapes_non_ascii_and_control_receipts(self):
        for char in ("\v", "\f", "\x85", "\u2028", "\x1b", "é"):
            with self.subTest(char=repr(char)):
                receipt = json.dumps(dict(path=f"lane/a{char}b.md", render_state="rendered", duplicate=False))
                rc, out = self._hook_output(self.payload(f"tools/relay submit d.md --root {self.root}", receipt))
                self.assertEqual(rc, 0)
                hint = json.loads(out)["hookSpecificOutput"]["additionalContext"]
                self.assertEqual(len(hint.splitlines()), 1)
                self.assertTrue(all(32 <= ord(c) <= 126 for c in hint))
                self.assertNotIn("bind --manual", hint)
                self.assertIn(ascii(char)[1:-1], hint)

    def test_hook_context_escapes_non_ascii_and_control_roots(self):
        import shlex
        for char in ("\v", "\f", "\x85", "\u2028", "\x1b", "é"):
            with self.subTest(char=repr(char)):
                root = self.base / f"root{char}name"
                (root / ".engine").mkdir(parents=True)
                rc, out = self._hook_output(self.payload(f"tools/relay submit d.md --root {shlex.quote(str(root))}", self.receipt))
                self.assertEqual(rc, 0)
                self.assertEqual(self.store.load()["bind_observation"]["root"], str(root))
                hint = json.loads(out)["hookSpecificOutput"]["additionalContext"]
                self.assertEqual(len(hint.splitlines()), 1)
                self.assertTrue(all(32 <= ord(c) <= 126 for c in hint))
                self.assertNotIn("bind --manual", hint)
                self.assertIn(ascii(char)[1:-1], hint)

    def _assert_hook_input_is_total(self, payload, mode="bind"):
        result = subprocess.run(inline_script_argv(mode, "--host", "codex"),
                                input=payload, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        if result.stdout.strip():
            self.assertIsInstance(json.loads(result.stdout), dict)

    def _assert_hook_observation(self, payload, reason, provenance, receipt_path, *, argv: list[str] | None = None):
        self.store.path.unlink(missing_ok=True)
        if argv is None:
            argv = inline_script_argv("bind", "--host", "codex")
        result = subprocess.run(argv,
                                input=payload, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertTrue(result.stdout.strip(), "seen receipt must produce a hint")
        context = json.loads(result.stdout)["hookSpecificOutput"]
        self.assertEqual(context["hookEventName"], "PostToolUse")
        hint = context["additionalContext"]
        self.assertTrue(hint.startswith("# rebind: incomplete"))
        self.assertIn("seen=", hint)
        self.assertEqual(len(hint.splitlines()), 1)
        self.assertTrue(self.store.path.exists(), "seen receipt must record an observation")
        observation = self.store.load()["bind_observation"]
        self.assertEqual(observation["reason"], reason)
        self.assertEqual(observation["root_provenance"], provenance)
        self.assertEqual(observation["receipts"], [receipt_path])
        self.assertEqual(observation["root"], str(self.root) if provenance == "command" else None)

    def test_inline_seam_control_forced_zero_budget(self):
        receipt = json.dumps(dict(path="lane/nu\0l.md", render_state="rendered", duplicate=False))
        payload = self.payload(f"tools/relay submit d.md --root {self.root}", receipt)
        with mock.patch.dict(os.environ, {"ADT_TEST_ROOT_BUDGET": "0"}):
            self.store.path.unlink(missing_ok=True)
            subprocess.run(
                [sys.executable, str(SCRIPT), "bind", "--host", "codex"],
                input=payload, capture_output=True, text=True, timeout=10,
            )
            self.assertEqual(self.store.load()["bind_observation"]["reason"], "root-stalled")
            self._assert_hook_observation(
                payload, "receipt-mismatch", "command", "lane/nu\0l.md",
                argv=inline_script_argv("bind", "--host", "codex"),
            )

    def test_setup_default_reads_inline_under_a_spent_budget(self):
        with self.rm.root_budget(0.0):
            actual = self.rm.bounded_root_call(lambda: "value")
        reference = load_script()
        with reference.root_budget(0.0):
            control = reference.bounded_root_call(lambda: "value")
        self.assertEqual(control.kind, "stalled")
        self.assertEqual(actual.kind, "ok")
        self.assertEqual(actual.value, "value")

    def test_hook_nul_receipt_exits_zero(self):
        receipt = json.dumps(dict(path="lane/nu\0l.md", render_state="rendered", duplicate=False))
        self._assert_hook_observation(self.payload(f"tools/relay submit d.md --root {self.root}", receipt),
                                      "receipt-mismatch", "command", "lane/nu\0l.md")

    def test_hook_nul_root_and_cwd_exit_zero(self):
        for field in ("root", "cwd"):
            with self.subTest(field=field):
                payload = json.loads(self.payload("tools/relay submit d.md", self.receipt))
                if field == "root":
                    payload["tool_input"]["command"] += " --root '/nu\0l'"
                else:
                    payload["cwd"] = "/nu\0l"
                self._assert_hook_observation(json.dumps(payload), "no-root", "none", "lane/r1.md")

    def test_hook_overlong_root_and_cwd_exit_zero(self):
        for field in ("root", "cwd"):
            with self.subTest(field=field):
                payload = json.loads(self.payload("tools/relay submit d.md", self.receipt))
                value = "/" + "x" * 300
                if field == "root":
                    payload["tool_input"]["command"] += " --root " + value
                else:
                    payload["cwd"] = value
                self._assert_hook_observation(json.dumps(payload), "no-root", "none", "lane/r1.md")

    def test_hook_deep_json_exits_zero(self):
        # Inject the decoder failure: actual depth thresholds vary by interpreter.
        for mode in ("bind", "drain", "session-start", "session-end"):
            with self.subTest(mode=mode):
                output, errors = io.StringIO(), io.StringIO()
                with (
                    mock.patch.object(self.rm.json, "load", side_effect=RecursionError("injected payload recursion")),
                    mock.patch("sys.stdin", io.StringIO("{}")),
                    mock.patch("sys.stdout", output),
                    mock.patch("sys.stderr", errors),
                ):
                    self.assertEqual(self.rm.main([mode, "--host", "codex"]), 0)
                if mode in ("bind", "session-end"):
                    self.assertEqual(output.getvalue(), "")
                elif mode == "drain":
                    self.assertEqual(json.loads(output.getvalue()), {})
                else:
                    self.assertEqual(json.loads(output.getvalue()), {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": "relay-monitor: no-session-identity"}})
                self.assertNotIn("Traceback", errors.getvalue())
                self.assertFalse(self.store.path.exists())

    def test_hook_deep_receipt_json_exits_zero(self):
        # Initial payload decoding remains real; inject only receipt decoding.
        decoder = json.JSONDecoder()
        output, errors = io.StringIO(), io.StringIO()
        with (
            mock.patch.object(decoder, "raw_decode", side_effect=RecursionError("injected receipt recursion")),
            mock.patch.object(self.rm.json, "JSONDecoder", return_value=decoder),
            mock.patch("sys.stdin", io.StringIO(self.payload("tools/relay submit d.md", self.receipt))),
            mock.patch("sys.stdout", output),
            mock.patch("sys.stderr", errors),
        ):
            self.assertEqual(self.rm.main(["bind", "--host", "codex"]), 0)
        self.assertEqual(output.getvalue(), "")
        self.assertNotIn("Traceback", errors.getvalue())
        self.assertFalse(self.store.path.exists())

    def test_quoted_equals_root_option_is_not_an_indication(self):
        command = "tools/relay submit d.md '--root=/B' | cat"
        self.assertEqual(self.rm.root_indications(command), ([], False))
        self.assertEqual(self._indicated_miss(command)["root_provenance"], "inferred")

    def test_submit_ending_in_fd_duplication_parses(self):
        for suffix in ("2>&1", ">&2", "2>&-", "1>&-"):
            with self.subTest(suffix=suffix):
                parsed = self.rm.parse_submit_command(
                    "tools/relay submit d.md --key K --root R " + suffix)
                self.assertTrue(parsed.ok)
                self.assertEqual((parsed.key, parsed.root_operand), ("K", "R"))

    def test_adjacent_fd_is_consumed_separated_number_is_argument(self):
        p = self.rm.parse_submit_command
        for suffix in ("2>&1", "2 >&1"):
            self.assertTrue(p("tools/relay submit d.md " + suffix).ok)
        self.assertIsNone(p("tools/relay submit d.md --root 2>&1").root_operand)
        self.assertEqual(p("tools/relay submit d.md --root 2 >&1").root_operand, "2")
        self.assertEqual(p("tools/relay submit d.md --root '2'>&1").root_operand, "2")

    def test_separated_gt_amp_is_backgrounding(self):
        self.assertEqual(self.rm.parse_submit_command(
            "tools/relay submit d.md > &1").reason, "unsupported-syntax")

    def test_dup_operand_may_follow_blanks(self):
        self.assertTrue(self.rm.parse_submit_command("tools/relay submit d.md 2>& 1").ok)

    def test_dup_with_non_fd_operand_refused(self):
        for suffix in (">&out.txt", ">&", ">&; echo hi"):
            self.assertEqual(self.rm.parse_submit_command(
                "tools/relay submit d.md " + suffix).reason, "unsupported-syntax")

    def test_submit_with_ampersand_redirect_refused(self):
        for suffix in ("&>out", "&>>out"):
            self.assertEqual(self.rm.parse_submit_command(
                "tools/relay submit d.md " + suffix).reason, "unsupported-syntax")

    def test_submit_backgrounded_refused(self):
        self.assertEqual(self.rm.parse_submit_command(
            "tools/relay submit d.md &").reason, "unsupported-syntax")

    def test_heredoc_controls_report_unsupported_syntax(self):
        for suffix in ("<<EOF\nx\nEOF", "<<<x"):
            self.assertEqual(self.rm.parse_submit_command(
                "tools/relay submit d.md " + suffix).reason, "unsupported-syntax")

    def setUp(self):
        super().setUp()
        write_index(self.index, row(1, frm="a.planner", to="orch.orchestrator-planner"))
        (self.root / "lane" / "r1.md").write_text("x\n")
        self.store = self.rm.NoteStore("sess")
        self.receipt = (
            '{"advisories":[],"duplicate":false,"path":"lane/r1.m'
            'd","render_state":"rendered"}'
        )
        self.key = str(self.root / ".engine" / "seats" / "a.planner" / "k.key")

    def payload(self, command, stdout=None, host="claude", call_id=None):
        base = {
            "session_id": "sess",
            "cwd": str(self.root),
            "hook_event_name": "PostToolUse",
            "tool_name": "Bash",
            "tool_input": {"command": command},
        }
        if host == "claude":
            base["prompt_id"] = "p"
            base["tool_response"] = {
                "stdout": stdout or "",
                "stderr": "",
                "interrupted": False,
            }
        else:
            base.update(
                {
                    "turn_id": "t",
                    "tool_use_id": "u",
                    "transcript_path": None,
                    "model": "m",
                    "permission_mode": "default",
                }
            )
            base["tool_response"] = {
                "output": stdout or "",
                "metadata": {"exit_code": 0},
            }
        if call_id is not None:
            base["tool_use_id"] = call_id
        return json.dumps(base)

    def run_bind(self, payload_text):
        with mock.patch("sys.stdin", io.StringIO(payload_text)):
            return self.rm.bind(ns())

    def test_submit_parse_table(self):
        cases = (
            ("tools/relay submit d.md --key K --root R", "K", "R"),
            ("relay submit d.md --root R --key K", "K", "R"),
            ("/opt/relay submit d.md --key K --root R", "K", "R"),
            ("RELAY_KEY=K tools/relay submit d.md --root R", "K", "R"),
            ("X=1 RELAY_KEY=K tools/relay submit d.md --root R", "K", "R"),
            (
                "tools/relay submit d.md --admits-against boot.md --key K --root R",
                "K",
                "R",
            ),
        )
        for bare, key, root in cases:
            for cd in ("", "cd X && "):
                for interpreter in (
                    "",
                    "python3 ",
                    "python ",
                    "py ",
                    "python3.12 ",
                    "/usr/bin/python3 ",
                ):
                    with self.subTest(bare=bare, cd=cd, interpreter=interpreter):
                        words = bare.split(" ")
                        prefix = next(
                            (
                                i
                                for i, word in enumerate(words)
                                if word.endswith("relay")
                            ),
                            0,
                        )
                        command = cd + " ".join(
                            words[:prefix]
                            + ([interpreter.strip()] if interpreter else [])
                            + words[prefix:]
                        )
                        got = self.rm.parse_submit_command(command)
                        self.assertEqual(
                            (
                                got.ok,
                                got.reason,
                                got.key,
                                got.root_operand,
                                got.cd_prefix,
                            ),
                            (True, None, key, root, "X" if cd else None),
                        )
        for command in (
            "python3 tools/relay submit d.md --key K --admits-against boot.md --root R",
            "python3 tools/relay submit d.md --admits-against boot.md --root R --key K",
        ):
            with self.subTest(command=command):
                got = self.rm.parse_submit_command(command)
                self.assertEqual((got.ok, got.key, got.root_operand), (True, "K", "R"))

    def test_interpreter_prefixed_submit_binds(self):
        command = f"python3 tools/relay submit d.md --key {self.key} --root {self.root}"
        self.assertEqual(self.run_bind(self.payload(command, self.receipt)), 0)
        note = self.store.load()
        self.assertEqual(
            (note["seat"], note["binding_source"], note["bind_observation"]),
            ("a.planner", "hook", None),
        )

    def test_near_miss_reason(self):
        for command in (
            "python3 -B tools/relay submit d.md",
            "env python3 tools/relay submit d.md",
            "/usr/bin/env python3 tools/relay submit d.md",
        ):
            with self.subTest(command=command):
                self.assertEqual(
                    self.rm.parse_submit_command(command).reason, "submit-near-miss"
                )

    def test_near_miss_requires_executed_relay(self):
        for command in (
            "python3 other.py tools/relay submit d.md",
            "python3 -c 'pass' tools/relay submit d.md",
            "python3 -cpass tools/relay submit d.md",
            "python3 -mhttp.server tools/relay submit d.md",
            "env echo tools/relay submit d.md",
            "echo tools/relay submit d.md",
            "python3 -B 'tools/relay' submit d.md",
            "python3 -B tools/relay 'submit' d.md",
        ):
            with self.subTest(command=command):
                self.assertEqual(
                    self.rm.parse_submit_command(command).reason, "no-submit"
                )

    def test_launcher_and_option_operand_near_misses(self):
        commands = (
            "uv run tools/relay submit d.md",
            "uv run python3 tools/relay submit d.md",
            "/usr/bin/uv run python3 -W ignore tools/relay submit d.md",
            "python3 -W ignore tools/relay submit d.md",
            "python3 -X dev tools/relay submit d.md",
            "python3 -BW ignore -Xdev tools/relay submit d.md",
            "env python3 -W ignore tools/relay submit d.md",
            "python3 -- tools/relay submit d.md",
        )
        for command in commands:
            with self.subTest(command=command, bound=False):
                self.store.path.unlink(missing_ok=True)
                self.assertEqual(
                    self.rm.parse_submit_command(command).reason, "submit-near-miss"
                )
                before = self.rm.readiness(self.store)[0]
                self.assertEqual(self.run_bind(self.payload(command, self.receipt)), 0)
                self.assertEqual(self.rm.readiness(self.store)[0], before)
                self.assertEqual(self.store.load()["bind_observation"]["reason"], "submit-near-miss")
                self.assertRegex(
                    self.rm.status_line(self.store, None).splitlines()[0],
                    r" binding=none .* miss=submit-near-miss$",
                )
        self.store.path.unlink(missing_ok=True)
        self._bound_following()
        fields = (
            "seat",
            "root",
            "anchor",
            "binding_source",
            "binding_gen",
            "phase",
            "progress",
            "printed",
        )
        before = self.store.load()
        for command in commands:
            with self.subTest(command=command, bound=True):
                self.assertEqual(self.run_bind(self.payload(command, self.receipt)), 0)
                after = self.store.load()
                self.assertEqual(
                    {field: after[field] for field in fields},
                    {field: before[field] for field in fields},
                )
                self.assertEqual(after["bind_observation"]["reason"], "submit-near-miss")
                self.assertEqual(self.rm.readiness(self.store)[0], "armed")
                with mock.patch.object(
                    self.rm, "check_identity", return_value=("ok", {}, {})
                ):
                    self.assertTrue(
                        self.rm.status_line(self.store, None)
                        .splitlines()[0]
                        .endswith("miss=submit-near-miss")
                    )

    def test_terminal_combined_and_launcher_data_stay_silent(self):
        self._advance_stamps()
        commands = (
            "python3 -Bcpass tools/relay submit d.md",
            "python3 -Bmhttp.server tools/relay submit d.md",
            "python3 -V tools/relay submit d.md",
            "python3 -BV tools/relay submit d.md",
            "python3 --version tools/relay submit d.md",
            "python3 -h tools/relay submit d.md",
            "python3 --help tools/relay submit d.md",
            "python3 -W tools/relay submit d.md",
            "python3 -X tools/relay submit d.md",
            "uv run echo tools/relay submit d.md",
            "uv run python3 -Bcpass tools/relay submit d.md",
            "uv run python3 -V tools/relay submit d.md",
            "uv run 'tools/relay' submit d.md",
            "uv run tools/relay 'submit' d.md",
            "env -u tools/relay submit d.md",
        )
        for bound in (False, True):
            if bound:
                self._bound_following()
            for command in commands:
                with self.subTest(command=command, bound=bound):
                    self.assertEqual(
                        self.rm.parse_submit_command(command).reason, "no-submit"
                    )
                    before = (
                        self.store.path.read_bytes()
                        if self.store.path.exists()
                        else None
                    )
                    binding_before = self.store.load()
                    readiness_before = self.rm.readiness(self.store)[0]
                    self.assertEqual(
                        self.run_bind(self.payload(command, self.receipt)), 0
                    )
                    after = (
                        self.store.path.read_bytes()
                        if self.store.path.exists()
                        else None
                    )
                    if "'tools/relay'" in command or "'submit'" in command:
                        self.assertEqual(after, before)
                    else:
                        note = self.store.load()
                        self.assertEqual(note["bind_observation"]["reason"], "submit-near-miss")
                        for field in ("seat", "root", "anchor", "binding_source", "binding_gen", "progress", "printed"):
                            self.assertEqual(note[field], binding_before[field])
                        self.assertEqual(self.rm.readiness(self.store)[0], readiness_before)

    def test_launcher_near_miss_preserves_mixed_precedence(self):
        good = f"tools/relay submit d.md --key {self.key} --root {self.root}"
        for bad in (
            "uv run tools/relay submit other.md",
            "python3 -W ignore tools/relay submit other.md",
        ):
            for command in (f"{good}; {bad}", f"{bad}; {good}"):
                with self.subTest(command=command):
                    self.store.path.unlink(missing_ok=True)
                    self.assertTrue(self.rm.parse_submit_command(command).ok)
                    self.assertEqual(
                        self.run_bind(self.payload(command, self.receipt)), 0
                    )
                    note = self.store.load()
                    self.assertEqual(note["seat"], "a.planner")
                    self.assertIsNone((note.get("bind_observation") or {}).get("reason"))
                    self.assertIsNone(note["bind_observation"])

    def test_unrelated_commands_stay_silent(self):
        self._advance_stamps()
        for command in (
            "git status",
            "tools/relay show d.md",
            "python3 tools/relay lint d.md",
            "python3 tools/adapters/relay-monitor.py status",
            "echo 'tools/relay submit d.md'",
        ):
            with self.subTest(command=command):
                self.assertEqual(
                    self.rm.parse_submit_command(command).reason, "no-submit"
                )
                before = (
                    self.store.path.read_bytes() if self.store.path.exists() else None
                )
                self.assertEqual(self.run_bind(self.payload(command, self.receipt)), 0)
                after = (
                    self.store.path.read_bytes() if self.store.path.exists() else None
                )
                self.assertEqual(after, before)

    def test_near_miss_visible_when_unbound(self):
        before = self.rm.readiness(self.store)[0]
        self.assertEqual(
            self.run_bind(
                self.payload("python3 -B tools/relay submit d.md", self.receipt)
            ),
            0,
        )
        self.assertEqual(self.rm.readiness(self.store)[0], before)
        self.assertEqual(self.store.load()["bind_observation"]["reason"], "submit-near-miss")
        self.assertRegex(
            self.rm.status_line(self.store, None).splitlines()[0],
            r" binding=none .* miss=submit-near-miss$",
        )

    def _bound_following(self):
        command = f"tools/relay submit d.md --key {self.key} --root {self.root}"
        self.assertEqual(self.run_bind(self.payload(command, self.receipt)), 0)
        leader = self.rm.leader_record()
        lock = self.rm.WindowLock("sess-sess")
        self.assertTrue(lock.acquire())
        self.addCleanup(lock.release)
        lock.stamp(leader["instance"])
        self.store.update(
            lambda note: note.update({"leader": leader, "phase": "following"})
        )

    def test_near_miss_leaves_bound_seat_delivering(self):
        self._bound_following()
        fields = (
            "seat",
            "root",
            "anchor",
            "binding_source",
            "binding_gen",
            "phase",
            "progress",
            "printed",
        )
        before = self.store.load()
        self.assertEqual(self.rm.readiness(self.store)[0], "armed")
        self.assertEqual(
            self.run_bind(
                self.payload("env python3 tools/relay submit d.md", self.receipt)
            ),
            0,
        )
        after = self.store.load()
        self.assertEqual(
            {field: after[field] for field in fields},
            {field: before[field] for field in fields},
        )
        self.assertEqual(after["bind_observation"]["reason"], "submit-near-miss")
        self.assertEqual(self.rm.readiness(self.store)[0], "armed")
        with mock.patch.object(self.rm, "check_identity", return_value=("ok", {}, {})):
            self.assertTrue(
                self.rm.status_line(self.store, None)
                .splitlines()[0]
                .endswith("miss=submit-near-miss")
            )

    def test_successful_bind_clears_miss(self):
        self.assertEqual(
            self.run_bind(
                self.payload("python3 -B tools/relay submit d.md", self.receipt)
            ),
            0,
        )
        self.assertTrue(
            self.rm.status_line(self.store, None)
            .splitlines()[0]
            .endswith("miss=submit-near-miss")
        )
        command = f"python3 tools/relay submit d.md --key {self.key} --root {self.root}"
        self.assertEqual(self.run_bind(self.payload(command, self.receipt)), 0)
        with mock.patch.object(self.rm, "check_identity", return_value=("ok", {}, {})):
            self.assertNotIn("miss=", self.rm.status_line(self.store, None))

        self.run_bind(self._miss())
        self.assertEqual(self._manual(), 0)
        self.assertIsNone(self.store.load().get("bind_observation"))

    def test_later_near_miss_survives_successful_bind(self):
        first_miss = "python3 -B tools/relay submit first.md"
        later_miss = "env python3 tools/relay submit later.md"
        self.assertEqual(self.run_bind(self.payload(first_miss, self.receipt)), 0)
        original = self.rm.bind_from_receipt

        def bind_then_miss(*args, **kwargs):
            result = original(*args, **kwargs)
            self.assertTrue(result[0])
            self.assertEqual(self.run_bind(self.payload(later_miss, self.receipt)), 0)
            return result

        command = f"tools/relay submit d.md --key {self.key} --root {self.root}"
        with mock.patch.object(
            self.rm, "bind_from_receipt", side_effect=bind_then_miss
        ):
            self.assertEqual(self.run_bind(self.payload(command, self.receipt)), 0)
        note = self.store.load()
        self.assertEqual(
            (note["seat"], note["binding_source"], note["bind_observation"]["reason"]),
            ("a.planner", "hook", "submit-near-miss"),
        )
        self.assertEqual((note.get("bind_observation") or {}).get("reason"), "submit-near-miss")
        with mock.patch.object(self.rm, "check_identity", return_value=("ok", {}, {})):
            self.assertTrue(
                self.rm.status_line(self.store, None)
                .splitlines()[0]
                .endswith("miss=submit-near-miss")
            )

    def test_earlier_near_miss_clears_at_successful_bind(self):
        command = f"tools/relay submit d.md --key {self.key} --root {self.root}"
        prior = "python3 -B tools/relay submit prior.md"
        just_before = "env python3 tools/relay submit just-before.md"
        original = self.rm.bind_from_receipt
        for has_prior in (False, True):
            with self.subTest(has_prior=has_prior):
                self.store.path.unlink(missing_ok=True)
                if has_prior:
                    self.assertEqual(
                        self.run_bind(self.payload(prior, self.receipt)), 0
                    )

                def miss_then_bind(*args, **kwargs):
                    self.assertEqual(
                        self.run_bind(self.payload(just_before, self.receipt)), 0
                    )
                    return original(*args, **kwargs)

                with mock.patch.object(
                    self.rm, "bind_from_receipt", side_effect=miss_then_bind
                ):
                    self.assertEqual(
                        self.run_bind(self.payload(command, self.receipt)), 0
                    )
                    self.assertEqual(self._manual(), 0)
                note = self.store.load()
                self.assertEqual((note["seat"], note["binding_gen"]), ("a.planner", 1))
                self.assertIsNone((note.get("bind_observation") or {}).get("reason"))
                with mock.patch.object(
                    self.rm, "check_identity", return_value=("ok", {}, {})
                ):
                    self.assertNotIn("miss=", self.rm.status_line(self.store, None))

    def test_mixed_accepted_and_near_miss_keep_todays_result(self):
        good = f"tools/relay submit d.md --key {self.key} --root {self.root}"
        bad = "python3 -B tools/relay submit other.md"
        for command in (f"{good}; {bad}", f"{bad}; {good}", f"{good} && {bad}"):
            with self.subTest(command=command):
                self.store.path.unlink(missing_ok=True)
                parsed = self.rm.parse_submit_command(command)
                self.assertEqual(
                    (parsed.ok, parsed.key, parsed.root_operand),
                    (True, self.key, str(self.root)),
                )
                self.assertEqual(self.run_bind(self.payload(command, self.receipt)), 0)
                note = self.store.load()
                self.assertEqual(
                    (note["seat"], note["bind_observation"], (note.get("bind_observation") or {}).get("reason")),
                    ("a.planner", None, None),
                )
                self.assertEqual(
                    self.run_bind(
                        self.payload(command, self.receipt + "\n" + self.receipt)
                    ),
                    0,
                )
                self.assertEqual(
                    self.store.load()["bind_observation"]["reason"], "ambiguous-receipt"
                )

    def test_interpreter_submits_follow_bare_rules(self):
        for command, reason in (
            (
                "python3 tools/relay submit a; python3 tools/relay submit b",
                "ambiguous-command",
            ),
            ("python3 tools/relay submit a --key K | tail -3", "unsupported-syntax"),
        ):
            with self.subTest(command=command):
                bare = command.replace("python3 tools/relay", "tools/relay")
                self.assertEqual(self.rm.parse_submit_command(command).reason, reason)
                self.assertEqual(self.rm.parse_submit_command(bare).reason, reason)

    def test_near_miss_inside_unsupported_shell(self):
        for command in (
            "python3 -B tools/relay submit a 2>&1 | tail -3",
            "python3 -B tools/relay submit a; python3 -B tools/relay submit b",
        ):
            with self.subTest(command=command):
                self.assertEqual(
                    self.rm.parse_submit_command(command).reason, "submit-near-miss"
                )
        self._bound_following()
        self.assertEqual(
            self.run_bind(
                self.payload(
                    "python3 -B tools/relay submit a 2>&1 | tail -3", self.receipt
                )
            ),
            0,
        )
        self.assertEqual(self.store.load()["bind_observation"]["reason"], "submit-near-miss")
        self.assertEqual(self.rm.readiness(self.store)[0], "armed")
        with mock.patch.object(self.rm, "check_identity", return_value=("ok", {}, {})):
            self.assertTrue(
                self.rm.status_line(self.store, None)
                .splitlines()[0]
                .endswith("miss=submit-near-miss")
            )

    def test_lexer_and_grammar(self):
        p = self.rm.parse_submit_command
        self.assertTrue(p("tools/relay submit .engine/drafts/x.md --key K --root R").ok)
        self.assertEqual(
            p(
                "tools/relay submit a.md --key K\ntools/relay submit b.md --key K"
            ).reason,
            "ambiguous-command",
        )  # newline-separated submits (P5)
        self.assertEqual(
            p("tools/relay submit d.md --root ';' --key K").root_operand, ";"
        )  # quoted punctuation is an operand
        self.assertEqual(
            p("ls\ncd /w && tools/relay submit d.md --key K").reason,
            "unsupported-syntax",
        )  # non-leading cd after a newline
        self.assertTrue(p("cd /w && tools/relay submit d.md --key K").ok)
        self.assertTrue(p("RELAY_KEY=K tools/relay submit d.md").ok)
        self.assertEqual(p("RELAY_KEY='K' tools/relay submit d.md").key, "K")
        self.assertEqual(p('RELAY_KEY="K" tools/relay submit d.md').key, "K")
        self.assertEqual(
            p("RELAY_KEY='/p/with space/k' ADT_X=1 tools/relay submit d.md").key,
            "/p/with space/k",
        )
        self.assertEqual(p('"RELAY_KEY=K" tools/relay submit d.md').reason, "no-submit")
        self.assertEqual(
            p("echo 'RELAY_KEY=K tools/relay submit d.md'").reason, "no-submit"
        )
        for bad in (
            'RELAY_"KEY"=K tools/relay submit d.md',
            'RELAY_KEY"="K tools/relay submit d.md',
            "RELAY_KEY\\=K tools/relay submit d.md",
            "\\RELAY_KEY=K tools/relay submit d.md",
        ):
            self.assertEqual(p(bad).reason, "no-submit", bad)
        self.assertEqual(
            p('tools/relay submit d.md --root "/p/with space" --key K').root_operand,
            "/p/with space",
        )
        self.assertEqual(p("echo 'tools/relay submit d.md'").reason, "no-submit")
        self.assertEqual(
            p("tools/relay submit a.md --key K;tools/relay submit b.md --key K").reason,
            "ambiguous-command",
        )
        self.assertEqual(
            p(
                "tools/relay submit a.md --key K; tools/relay submit b.md --key K"
            ).reason,
            "ambiguous-command",
        )
        self.assertEqual(
            p("(cd /x; tools/relay submit d.md --key K)").reason, "unsupported-syntax"
        )
        self.assertEqual(
            p("cat d.md | tools/relay submit - --key K").reason, "unsupported-syntax"
        )
        self.assertEqual(
            p("tools/relay submit d.md --key K 2>&1 | tail -3").reason,
            "unsupported-syntax",
        )
        self.assertEqual(
            p("echo x; cd /w && tools/relay submit d.md --key K").reason,
            "unsupported-syntax",
        )
        self.assertEqual(
            p("tools/relay submit d.md --key K # --root R").root_operand, None
        )
        self.assertEqual(p("tools/relay submit 'd#1.md' --key K").ok, True)
        self.assertEqual(p("tools/relay submit d.md --key K >/dev/null").ok, True)
        self.assertEqual(p("tools/relay submit d.md a=b --key K").key, "K")
        self.assertEqual(
            p("tools/relay submit d.md --key K; echo 'a\"b").reason, "unsupported-syntax"
        )

    def test_quoted_assignment_key_binds_and_a_quoted_foreign_key_degrades(self):
        self.assertEqual(
            self.run_bind(
                self.payload(
                    f"RELAY_KEY='{self.key}' tools/relay submit d.md "
                    f"--root "
                    f"{self.root}",
                    self.receipt,
                )
            ),
            0,
        )
        n = self.store.load()
        self.assertEqual(
            (n["seat"], n["binding_gen"], n.get("bind_observation")),
            ("a.planner", 1, None),
        )
        foreign = (
            f'RELAY_KEY="{self.root}/.engine/seats/z.planner/k.key" '
            f"tools/relay submit d.md --root "
            f"{self.root}"
        )
        self.run_bind(self.payload(foreign, self.receipt))
        n = self.store.load()
        self.assertEqual(n["bind_observation"]["reason"], "key-mismatch")
        self.assertEqual(n["binding_gen"], 1)

    def test_plain_submit_binds_and_initializes_progress_once(self):
        self._advance_stamps()
        cmd = f"tools/relay submit d.md --key {self.key} --root {self.root}"
        self.assertEqual(self.run_bind(self.payload(cmd, self.receipt)), 0)
        n = self.store.load()
        self.assertEqual(
            (n["seat"], n["root"], n["anchor"], n["binding_gen"], n["binding_source"]),
            ("a.planner", str(self.root), "lane/r1.md", 1, "hook"),
        )
        self.assertEqual(
            n["progress"][str(self.root)], {"file": "lane/r1.md", "position": 1}
        )
        self.assertEqual(
            n["floors"],
            [
                {
                    "root": str(self.root),
                    "seat": "a.planner",
                    "file": "lane/r1.md",
                    "position": 1,
                }
            ],
        )
        self.store.update(
            lambda x: (
                x["progress"].__setitem__(
                    str(self.root), {"file": "lane/r9.md", "position": 9}
                ),
                x["printed"].__setitem__(str(self.root), ["lane/r9.md"]),
            )
        )
        before_repeat = self.store.path.read_bytes()
        self.run_bind(self.payload(cmd, self.receipt))
        self.assertEqual(self.store.path.read_bytes(), before_repeat)
        n = self.store.load()
        self.assertEqual(n["binding_gen"], 1)
        self.assertEqual(n["progress"][str(self.root)]["file"], "lane/r9.md")
        self.assertEqual(n["printed"][str(self.root)], ["lane/r9.md"])
        self.assertEqual(n["floors"][0]["file"], "lane/r1.md")
        self.assertEqual(len(n["floors"]), 1)  # a rebind appends nothing

    def other_root(self):
        other = self.base / "other" / ".relays" / "v2"
        (other / ".engine" / "seats" / "a.planner").mkdir(parents=True)
        (other / "lane").mkdir()
        write_index(other / "INDEX.md", row(1, frm="a.planner", to="orch"))
        (other / "lane" / "r1.md").write_text("y\n")
        return other

    def test_root_or_seat_change_resets_progress_and_ring_but_leaves_frame(self):
        self.run_bind(
            self.payload(
                f"tools/relay submit d.md --key {self.key} --root {self.root}",
                self.receipt,
            )
        )
        frame = {
            "identity": {
                "root": str(self.root),
                "seat": "a.planner",
                "binding_gen": 1,
                "leader": "L",
                "file": "lane/r9.md",
            },
            "data": "00",
            "accepted": 1,
        }
        self.store.update(
            lambda x: (
                x["printed"].__setitem__(str(self.root), ["lane/r1.md"]),
                x.__setitem__("frame", frame),
            )
        )
        other = self.other_root()
        self.run_bind(
            self.payload(
                f"tools/relay submit d.md --key "
                f"{other}/.engine/seats/a.planner/k.key --root "
                f"{other}",
                self.receipt,
            )
        )
        n = self.store.load()
        self.assertEqual(n["root"], str(other))
        self.assertEqual(n["frame"], frame)
        self.assertEqual(n["printed"].get(str(other), []), [])
        self.assertEqual(n["progress"][str(other)]["file"], "lane/r1.md")

    def _real_bind_mid_frame(self, other_rows):
        # follower bound to root1, addressed row r2 from orch; the bind then switches to
        # a root whose index holds `other_rows`
        write_index(
            self.index,
            row(1, frm="a.planner", to="orch")
            + row(2, frm="orch.orchestrator-planner", to="a.planner"),
        )
        self.run_bind(
            self.payload(
                f"tools/relay submit d.md --key {self.key} --root {self.root}",
                self.receipt,
            )
        )
        binding = self.rm.resolve_binding(self.store.load(), {}, None)
        snap = self.rm.read_index(self.index)
        sink = StallingSink(accept_first=5)
        r = self.rm.deliver_once(
            self.store,
            sink,
            binding,
            snap,
            end=time.monotonic() + ROOMY_DEADLINE_S,
            leader_instance="L",
        )
        self.assertEqual(r.aborted, "output-stalled")
        other = self.other_root()
        write_index(other / "INDEX.md", other_rows)
        ok, _ = self.rm.bind_from_receipt(
            self.store,
            root=str(other),
            receipt_path="lane/r1.md",
            key_seat=None,
            source="hook",
        )
        self.assertTrue(ok)
        self.assertIsNotNone(
            self.store.load()["frame"]
        )  # the real bind left the prefix evidence in place
        sink.released = True
        new_binding = self.rm.resolve_binding(self.store.load(), {}, None)
        with self.assertRaises(self.rm.TransportFailed):
            self.rm.deliver_once(
                self.store,
                sink,
                new_binding,
                self.rm.read_index(other / "INDEX.md"),
                end=time.monotonic() + ROOMY_DEADLINE_S,
                leader_instance="L",
            )
        self.assertEqual(len(sink.buf), 5)  # no new-root bytes on the damaged stream

    def test_real_bind_during_paused_follower_frame_abandons_with_empty_tail(self):
        self._real_bind_mid_frame(
            row(1, frm="a.planner", to="orch")
        )  # only the anchor: zero candidates, still abandons (R2)

    def test_real_bind_during_paused_follower_frame_abandons_with_addressed_row_control(
        self,
    ):
        self._real_bind_mid_frame(
            row(1, frm="a.planner", to="orch")
            + row(2, frm="orch.orchestrator-planner", to="a.planner")
        )  # an addressed row waits in the new root: still abandons, still no bytes

    def test_discovery_forms(self):
        below = self.root / "lane"
        self.run_bind(
            self.payload(
                f"tools/relay submit d.md --key {self.key} --root {below}", self.receipt
            )
        )
        self.assertEqual(self.store.load()["root"], str(self.root))
        self.store.path.unlink()
        self.run_bind(
            self.payload(f"tools/relay submit d.md --key {self.key}", self.receipt)
        )
        self.assertEqual(self.store.load()["root"], str(self.root))
        self.store.path.unlink()
        self.run_bind(
            self.payload(f"cd {self.root} && tools/relay submit d.md", self.receipt)
        )
        self.assertEqual(self.store.load()["seat"], "a.planner")

    def test_codex_shaped_payload_binds_through_string_leaves(self):
        self.run_bind(
            self.payload(
                f"tools/relay submit d.md --key {self.key} --root {self.root}",
                self.receipt,
                host="codex",
            )
        )
        self.assertEqual(self.store.load()["seat"], "a.planner")

    def test_response_strings_keeps_document_order_and_every_leaf(self):  # T4-R1
        rs = self.rm.response_strings
        self.assertEqual(
            rs({"z": "first", "a": "second"}), ["first", "second"]
        )  # insertion order, not sorted
        self.assertEqual(
            rs({"output": "same", "metadata": {"repeat": "same"}}), ["same", "same"]
        )  # equal strings at distinct leaves stay distinct
        self.assertEqual(
            rs({"stdout": "s", "stderr": "e", "nested": {"stdout": "inner"}}),
            ["s", "e", "inner"],
            # prioritized top-level stdout once; a nested key named stdout is an
            # ordinary
            # leaf
        )
        self.assertEqual(rs("bare"), ["bare"])
        self.assertEqual(rs({"a": ["x", {"b": "y"}]}), ["x", "y"])

    def test_equal_receipts_are_ambiguous_and_single_stdout_is_scanned_once(
        self,
    ):  # T4-R1
        self.run_bind(
            self.payload(
                f"tools/relay submit d.md --key {self.key} --root {self.root}",
                self.receipt,
            )
        )
        before = self.store.load()
        self.assertEqual(
            len(
                self.rm.response_strings(
                    json.loads(self.payload("x", self.receipt))["tool_response"]
                )
            ),
            2,
        )  # stdout once, stderr once; interrupted is a boolean, not a leaf
        self.assertEqual(before["binding_gen"], 1)
        self.assertIsNone(
            before["bind_observation"]
        )  # the single-stdout control: bound exactly once
        codex = json.loads(
            self.payload(
                f"tools/relay submit d.md --key {self.key} --root {self.root}",
                self.receipt,
                host="codex",
            )
        )
        codex["tool_response"]["metadata"]["repeat"] = (
            self.receipt
        )  # the same receipt at a second leaf
        self.assertEqual(self.run_bind(json.dumps(codex)), 0)
        n = self.store.load()
        self.assertEqual(n["bind_observation"]["reason"], "ambiguous-receipt")
        self.assertEqual(
            (n["seat"], n["root"], n["binding_gen"]),
            (before["seat"], before["root"], before["binding_gen"]),
        )  # prior binding preserved

    def test_negatives_preserve_prior_binding(self):
        self._advance_stamps()
        self.run_bind(
            self.payload(
                f"tools/relay submit d.md --key {self.key} --root {self.root}",
                self.receipt,
            )
        )
        before = self.store.load()
        cases = {
            "quoted": (
                f"echo 'tools/relay submit d.md --key {self.key}'",
                self.receipt,
                None,
            ),
            "two-attached": (
                f"tools/relay submit a.md --key "
                f"{self.key};tools/relay submit b.md --key "
                f"{self.key}",
                self.receipt + "\n" + self.receipt,
                "ambiguous-command",
            ),
            "two-newline": (
                f"tools/relay submit a.md --key "
                f"{self.key}\ntools/relay submit b.md --key "
                f"{self.key}",
                self.receipt + "\n" + self.receipt,
                "ambiguous-command",
            ),
            "subshell": (
                f"(tools/relay submit d.md --key {self.key})",
                self.receipt,
                "unsupported-syntax",
            ),
            "key-mismatch": (
                f"tools/relay submit d.md --key "
                f"{self.root}/.engine/seats/z.planner/k.key",
                self.receipt,
                "key-mismatch",
            ),
            "foreign-row": (
                f"tools/relay submit d.md --key {self.key}",
                self.receipt.replace("lane/r1.md", "lane/nope.md"),
                "receipt-mismatch",
            ),
            "escape-path": (
                f"tools/relay submit d.md --key {self.key}",
                self.receipt.replace("lane/r1.md", "../../x.md"),
                "receipt-mismatch",
            ),
            "redirected": (
                f"tools/relay submit d.md --key {self.key} >/dev/null",
                "",
                "no-receipt",
            ),
            "escaped-envelope": (
                f"tools/relay submit d.md --key {self.key}",
                json.dumps(self.receipt),
                "no-receipt",
            ),
            "failed": (
                f"tools/relay submit d.md --key {self.key}",
                '{"code":"E-ENVELOPE"}',
                "no-receipt",
            ),
            "two-receipts": (
                f"tools/relay submit d.md --key {self.key}",
                self.receipt + "\n" + self.receipt,
                "ambiguous-receipt",
            ),
        }
        for name, (cmd, out, reason) in cases.items():
            with self.subTest(name):
                prior_bytes = self.store.path.read_bytes()
                self.assertEqual(self.run_bind(self.payload(cmd, out)), 0)
                n = self.store.load()
                self.assertEqual(
                    (n["seat"], n["root"], n["binding_gen"]),
                    (before["seat"], before["root"], before["binding_gen"]),
                )
                if reason is None or reason == "no-receipt":
                    self.assertEqual(self.store.path.read_bytes(), prior_bytes)
                else:
                    self.assertEqual(n["bind_observation"]["reason"], reason)

    def test_non_submit_shell_commands_preserve_note_bytes(self):
        self._advance_stamps()
        self.run_bind(
            self.payload(
                f"tools/relay submit d.md --key {self.key} --root {self.root}",
                self.receipt,
            )
        )
        before = self.store.path.read_bytes()
        commands = (
            "ls | head",
            "sleep 5 &",
            "(cd x && make)",
            "cat < f",
            "echo 'unfinished",
            'echo "unfinished',
            "echo 'tools/relay submit unfinished",
            "echo tools/relay submit | head",
            "ls; cd x",
            "cat <<'EOF'\ntools/relay submit draft.md\nEOF\n",
            "cat <<EOF\ntools/relay submit draft.md\nEOF\n",
            "cat <<-EOF\n\ttools/relay submit draft.md\n\tEOF\n",
        )
        for command in commands:
            with self.subTest(command=command):
                self.store.path.write_bytes(before)
                self.assertEqual(self.run_bind(self.payload(command)), 0)
                self.assertEqual(self.store.path.read_bytes(), before)

    def test_heredoc_data_preserves_binding_and_pending_stop_delivery(self):
        self._advance_stamps()
        commands = (
            "cat <<'EOF'\ntools/relay submit draft.md\nEOF\n",
            "cat <<EOF\ntools/relay submit draft.md\nEOF\n",
            "cat <<-EOF\n\ttools/relay submit draft.md\n\tEOF\n",
        )
        for command in commands:
            with self.subTest(command=command):
                self.store.path.unlink(missing_ok=True)
                write_index(self.index, row(1, frm="a.planner", to="orch"))
                self.assertEqual(
                    self.run_bind(
                        self.payload(
                            f"tools/relay submit d.md --key {self.key} "
                            f"--root {self.root}",
                            self.receipt,
                        )
                    ),
                    0,
                )
                before = self.store.path.read_bytes()
                write_index(
                    self.index,
                    row(1, frm="a.planner", to="orch")
                    + row(2, frm="b.planner", to="a.planner"),
                )
                self.assertEqual(self.run_bind(self.payload(command)), 0)
                self.assertEqual(self.store.path.read_bytes(), before)
                self.assertIsNone(self.store.load()["bind_observation"])
                drain = subprocess.run(
                    inline_script_argv("drain",
                        "--host",
                        "codex",
                        "--session",
                        "sess",
                    ),
                    input=json.dumps({"session_id": "sess", "turn_id": "t"}),
                    capture_output=True,
                    text=True,
                    env=dict(os.environ),
                    timeout=5,
                )
                self.assertEqual(drain.returncode, 0, drain.stderr)
                document = json.loads(drain.stdout)
                self.assertEqual(document["decision"], "block")
                self.assertIn('"file":"lane/r2.md"', document["reason"])
                self.assertEqual(
                    self.store.load()["progress"][str(self.root)],
                    {"file": "lane/r2.md", "position": 2},
                )

    def test_submit_after_heredoc_and_uncertainty_controls(self):
        parse = self.rm.parse_submit_command
        for command in (
            "cat <<'EOF'\ndata\nEOF\ntools/relay submit draft.md",
            "cat <<EOF\ntools/relay submit draft.md\n",
            "tools/relay submit draft.md; cat <<'EOF\ndata",
            "cat <<$'E\\x4fF'\ntools/relay submit draft.md\nEOF\n",
        ):
            with self.subTest(command=command):
                self.assertEqual(parse(command).reason, "unsupported-syntax")
        for command in (
            "cat <<EOF\nordinary data\n",
            "cat <<'EOF\nordinary data\n",
            "cat <<$'E\\x4fF'\nordinary data\nEOF\n",
        ):
            with self.subTest(command=command):
                self.assertEqual(parse(command).reason, "no-submit")
        self.assertEqual(
            parse("tools/relay submit a.md; tools/relay submit b.md").reason,
            "ambiguous-command",
        )

    def test_unreadable_submit_with_receipt_records_observation(self):
        commands = (
            "tools/relay submit d.md | head",
            "ls | tools/relay submit d.md",
            "(tools/relay submit d.md)",
            "tools/relay submit 'unfinished",
        )
        self.run_bind(self._submit())
        before = self.store.load()
        for command in commands:
            with self.subTest(command=command):
                self.assertEqual(self.run_bind(self.payload(command, self.receipt)), 0)
                self.assertEqual(
                    self.store.load()["bind_observation"]["reason"],
                    "unsupported-syntax",
                )

                for field in ("seat", "root", "anchor", "binding_gen", "progress"):
                    self.assertEqual(self.store.load()[field], before[field])

    def test_failure_payload_is_negative_control_and_manual_rebind_works(self):
        failure = {
            "session_id": "sess",
            "cwd": str(self.root),
            "hook_event_name": "PostToolUseFailure",
            "tool_name": "Bash",
            "tool_input": {
                "command": f"tools/relay submit d.md --key {self.key}; false"
            },
            "error": "Command failed: ...interleaved " + self.receipt[:20],
            "prompt_id": "p",
        }
        self.assertEqual(self.run_bind(json.dumps(failure)), 0)
        self.assertIsNone(self.store.load()["seat"])
        self.assertEqual(
            self.rm.bind(
                ns(
                    session="sess",
                    manual=True,
                    root=str(self.root),
                    anchor="lane/r1.md",
                )
            ),
            0,
        )
        self.assertEqual(self.store.load()["seat"], "a.planner")

    def _hook_output(self, payload):
        output = io.StringIO()
        with mock.patch("sys.stdout", output):
            rc = self.run_bind(payload)
        return rc, output.getvalue()

    def test_hook_emits_additional_context_on_new_observation(self):
        rc, text = self._hook_output(self._miss("one"))
        self.assertEqual(rc, 0)
        doc = json.loads(text)
        self.assertEqual(set(doc), {"hookSpecificOutput"})
        self.assertEqual(doc["hookSpecificOutput"], {"hookEventName": "PostToolUse", "additionalContext": self.rm.rebind_line(self.store.load(), "sess")})
        self.assertTrue(doc["hookSpecificOutput"]["additionalContext"].startswith("rebind"))

    def test_hook_emits_nothing_for_handled_call(self):
        first = self._miss("one")
        self._hook_output(first)
        self.assertEqual(self._hook_output(first), (0, ""))
        self._manual()
        self.assertEqual(self._hook_output(first), (0, ""))

    def test_hook_emits_nothing_on_successful_bind(self):
        self.assertEqual(self._hook_output(self._submit("one")), (0, ""))
        self.assertEqual(self._hook_output(self._submit("one")), (0, ""))

    def test_hook_never_blocks(self):
        outcomes = ["invalid-json", "[]", self.payload("tools/relay submit d.md"), self.payload("ls", self.receipt), self._submit("ok"), self._miss("miss"), self.payload("tools/relay submit d.md | head", self.receipt), self.payload("tools/relay submit d.md --root /missing", self.receipt), self.payload("tools/relay submit d.md", self.receipt + self.receipt), self.payload("tools/relay submit d.md", self.receipt.replace("r1.md", "missing.md")), self.payload("tools/relay submit d.md --key /x/.engine/seats/z.planner/key", self.receipt)]
        emitted = 0
        for payload in outcomes:
            rc, text = self._hook_output(payload)
            self.assertEqual(rc, 0)
            if text:
                doc = json.loads(text)
                self.assertEqual(set(doc), {"hookSpecificOutput"})
                self.assertEqual(set(doc["hookSpecificOutput"]), {"hookEventName", "additionalContext"})
                self.assertEqual(doc["hookSpecificOutput"]["hookEventName"], "PostToolUse")
                self.assertLessEqual(len(doc["hookSpecificOutput"]["additionalContext"]), 1024)
                emitted += 1
        self.assertEqual(emitted, 6)

    def test_second_call_same_display_emits_again(self):
        rc, first = self._hook_output(self._miss("one"))
        rc2, second = self._hook_output(self._miss("two"))
        self.assertEqual((rc, rc2), (0, 0))
        self.assertEqual(json.loads(first), json.loads(second))
        self.assertNotEqual(self.rm.call_identity("sess", {"tool_use_id": "one"}), self.rm.call_identity("sess", {"tool_use_id": "two"}))

    def _submit(self, call=None, root=None, anchor="lane/r1.md"):
        root = root or self.root
        command = f"tools/relay submit d.md --root {root}"
        receipt = self.receipt.replace("lane/r1.md", anchor)
        return self.payload(command, receipt, call_id=call)

    def _manual(self, root=None, anchor="lane/r1.md"):
        return self.rm.bind(ns(manual=True, session="sess", root=str(root or self.root), anchor=anchor))

    def _miss(self, call=None):
        return self.payload("env tools/relay submit d.md", self.receipt, call_id=call)

    def _observation(self, *, include_seq=False):
        value = self.store.load().get("bind_observation")
        self.assertIsInstance(value, dict)
        expected = {"reason", "stamp", "receipts", "root", "root_provenance", "call"}
        if include_seq:
            expected.add("seq")
            self.assertIsInstance(value["seq"], int)
            self.assertGreater(value["seq"], 0)
        self.assertEqual(set(value), expected)
        return value

    def test_help_piped_to_head_leaves_armed_note_unchanged(self):
        self._advance_stamps()
        self._bound_following()
        before = self.store.path.read_bytes()
        self.assertEqual(self.run_bind(self.payload("tools/relay submit --help | head")), 0)
        self.assertEqual(self.store.path.read_bytes(), before)
        self.assertEqual(self.rm.readiness(self.store)[0], "armed")

    def test_refused_submit_records_nothing(self):
        self._advance_stamps()
        for bound in (False, True):
            if bound:
                self.run_bind(self._submit())
            before = self.store.path.read_bytes() if self.store.path.exists() else None
            self.assertEqual(self.run_bind(self.payload("tools/relay submit bad.md", '{"code":"E-ENVELOPE"}')), 0)
            self.assertEqual(self.store.path.read_bytes() if self.store.path.exists() else None, before)

    def test_near_miss_shapes_record_observation(self):
        for command in ("py -3 tools/relay submit d.md", "for x in a; do tools/relay submit d.md; done", "if tools/relay submit d.md; then true; fi", "time tools/relay submit d.md"):
            with self.subTest(command=command):
                self.store.path.unlink(missing_ok=True)
                self.run_bind(self.payload(command, self.receipt))
                self.assertEqual(self._observation(include_seq=True)["reason"], "submit-near-miss")
                self.assertIsNone(self.store.load()["seat"])

    def test_verb_in_heredoc_body_is_not_a_verb(self):
        for command in ("cat <<EOF\ntools/relay submit d.md\nEOF\n", "echo 'tools/relay submit d.md'"):
            self.run_bind(self.payload(command, self.receipt))
            self.assertFalse(self.store.path.exists())

    def test_displayed_receipt_without_verb_records_nothing(self):
        for command in ("echo receipt", "tools/relay show d.md", "git status"):
            self.run_bind(self.payload(command, self.receipt))
            self.assertFalse(self.store.path.exists())

    def test_unterminated_quote_naming_verb_exits_zero(self):
        self.assertEqual(self.run_bind(self.payload("tools/relay submit d.md 'unfinished", self.receipt)), 0)
        self.assertEqual(self._observation(include_seq=True)["reason"], "unsupported-syntax")
        self.store.path.unlink()
        self.run_bind(self.payload("echo 'tools/relay submit unfinished", self.receipt))
        self.assertFalse(self.store.path.exists())

    def test_echo_with_fabricated_receipt_records_suspicion_only(self):
        self.run_bind(self.payload("echo tools/relay submit d.md", self.receipt.replace("r1.md", "fake.md")))
        record = self._observation(include_seq=True)
        self.assertEqual((record["root"], record["root_provenance"], record["receipts"]), (None, "none", ["lane/fake.md"]))
        self.assertIsNone(self.store.load()["seat"])

    def test_unexecuted_branch_beside_receipt_binds_nothing(self):
        self.run_bind(self.payload("if false; then tools/relay submit d.md; fi; echo receipt", self.receipt))
        self.assertEqual(self._observation(include_seq=True)["reason"], "submit-near-miss")
        self.assertIsNone(self.store.load()["seat"])

    def _indicated_miss(self, command, cwd=None):
        payload = json.loads(self.payload(command, self.receipt))
        if cwd is not None:
            payload["cwd"] = str(cwd)
        self.run_bind(json.dumps(payload))
        return self.store.load()["bind_observation"]

    def test_unreadable_other_root_with_colliding_path_gets_incomplete_hint(self):
        self.run_bind(self._submit("initial"))
        other = self.other_root()
        before = self.store.load()
        record = self._indicated_miss(f"tools/relay submit d.md --root {other} | cat")
        self.assertEqual(record["root_provenance"], "none")
        self.assertEqual(record["command_roots"], [str(other)])
        line = self.rm.rebind_line(self.store.load(), "sess")
        self.assertIn("command text", line)
        self.assertIn(str(other), line)
        self.assertNotIn("bind --manual", line)
        for key in ("seat", "root", "anchor", "binding_gen", "progress"):
            self.assertEqual(self.store.load()[key], before[key])

    def test_unreadable_same_root_operand_keeps_inferred_hint(self):
        record = self._indicated_miss(f"tools/relay submit d.md --root {self.root} | cat")
        self.assertEqual(record["root_provenance"], "inferred")

    def test_quoted_and_equals_root_spellings_withhold_inference(self):
        for operand in ('--root "/B with space"', '--root=/B', '--root="/B with space"'):
            with self.subTest(operand=operand):
                record = self._indicated_miss(f"tools/relay submit d.md {operand} | cat")
                self.assertEqual(record["root_provenance"], "none")

    def test_dynamic_root_operand_withholds_inference(self):
        record = self._indicated_miss('tools/relay submit d.md --root "$R" | cat')
        self.assertEqual(record["root_provenance"], "none")
        self.assertEqual(record["command_roots"], ['"$R"'])

    def test_single_quoted_dollar_is_static_double_quoted_is_dynamic(self):
        candidate = self.base / "$literal"
        (candidate / ".engine").mkdir(parents=True)
        write_index(candidate / "INDEX.md", row(1))
        for quote, provenance in (("'", "inferred"), ('"', "none")):
            command = f"tools/relay submit d.md --root {quote}{candidate}{quote} | cat"
            record = self._indicated_miss(command, candidate)
            self.assertEqual(record["root_provenance"], provenance)
            indications, directory = self.rm.root_indications(command)
            self.assertEqual(indications, [(f"{quote}{candidate}{quote}", str(candidate), quote == '"')])
            self.assertFalse(directory)

    def test_quoted_static_operand_resolves_without_its_quotes(self):
        candidate = self.base / "root with space"
        (candidate / ".engine").mkdir(parents=True)
        write_index(candidate / "INDEX.md", row(1))
        record = self._indicated_miss(f'tools/relay submit d.md --root "{candidate}" | cat', candidate)
        self.assertEqual(record["root_provenance"], "inferred")
        self.assertEqual(record["command_roots"], [f'"{candidate}"'])

    def test_multiple_distinct_root_operands_withhold_inference(self):
        record = self._indicated_miss(f"tools/relay submit d.md --root {self.root} --root {self.root}/. | cat")
        self.assertEqual(record["root_provenance"], "none")
        self.assertEqual(record["command_roots"], [str(self.root), str(self.root) + "/."])

    def test_directory_word_withholds_inference(self):
        for word in ("cd", "pushd"):
            record = self._indicated_miss(f"{word} /B; time tools/relay submit d.md")
            self.assertEqual(record["root_provenance"], "none")

    def test_quoted_root_option_token_is_not_an_indication(self):
        command = "tools/relay submit d.md '--root' /B | cat"
        self.assertEqual(self.rm.root_indications(command), ([], False))
        self.assertEqual(self._indicated_miss(command)["root_provenance"], "inferred")

    def test_inference_uses_untruncated_operand(self):
        candidate = self.base / ("a" * 80) / ("b" * 80) / ("c" * 80)
        (candidate / ".engine").mkdir(parents=True)
        write_index(candidate / "INDEX.md", row(1))
        record = self._indicated_miss(f"tools/relay submit d.md --root {candidate} | cat", candidate)
        self.assertEqual(record["root_provenance"], "inferred")
        self.assertEqual(record["root"], str(candidate))
        self.assertEqual(record["command_roots"], [str(candidate)[:200]])

    def test_indications_never_bind(self):
        self._indicated_miss(f"time tools/relay submit d.md --root {self.root}")
        self.assertIsNone(self.store.load()["seat"])
        self.assertEqual(self.store.load()["binding_gen"], 0)

    def test_bound_to_a_filing_to_b_records(self):
        self.run_bind(self._submit())
        before = self.store.load()
        self.run_bind(self.payload("ssh elsewhere tools/relay submit d.md", self.receipt.replace("r1.md", "r99.md")))
        record = self._observation(include_seq=True)
        self.assertEqual((record["root"], record["root_provenance"]), (None, "none"))
        self.assertEqual(self.store.load()["anchor"], before["anchor"])

    def test_same_path_in_two_roots_is_not_duplicate(self):
        self.run_bind(self._submit())
        other = self.other_root()
        payload = json.loads(self._miss())
        payload["cwd"] = str(other)
        self.run_bind(json.dumps(payload))
        record = self._observation(include_seq=True)
        self.assertEqual((record["root"], record["root_provenance"]), (None, "none"))
        self.assertEqual(self.store.load()["root"], str(self.root))

    def test_unreadable_index_and_unrendered_row_still_record(self):
        for unreadable in (False, True):
            with self.subTest(unreadable=unreadable):
                self.store.path.unlink(missing_ok=True)
                if unreadable:
                    self.index.unlink()
                else:
                    write_index(self.index, "")
                self.run_bind(self._miss())
                self.assertEqual(self._observation(include_seq=True)["root_provenance"], "none")

    def test_manual_bind_to_current_anchor_clears_without_advancing(self):
        self.run_bind(self._submit("file"))
        self.run_bind(self._miss("miss"))
        self._observation(include_seq=True)
        before = self.store.load()
        self.assertEqual(self._manual(), 0)
        after = self.store.load()
        self.assertIsNone(after.get("bind_observation"))
        self.assertEqual(after["binding_gen"], before["binding_gen"])
        self.assertEqual(after["progress"], before["progress"])

    def test_delayed_duplicate_hook_leaves_newer_observation(self):
        self._advance_stamps()
        payload = self._submit("file")
        self.run_bind(payload)
        self.run_bind(self._miss("miss"))
        before = self.store.path.read_bytes()
        self.run_bind(payload)
        self.assertEqual(self.store.path.read_bytes(), before)

    def test_repeat_r_then_s_then_delayed_repeat_keeps_s(self):
        self._advance_stamps()
        write_index(self.index, row(1) + row(2))
        (self.root / "lane/r2.md").write_text("r2\n")
        self.run_bind(self._submit("initial"))
        repeat = self._submit("repeat")
        self.run_bind(repeat)
        self.run_bind(self._submit("later", anchor="lane/r2.md"))
        self.run_bind(self._miss("observation"))
        before = self.store.path.read_bytes()
        self.run_bind(repeat)
        self.assertEqual(self.store.path.read_bytes(), before)
        self.assertEqual(self.store.load()["anchor"], "lane/r2.md")
        self.assertEqual(self.store.load()["binding_gen"], 2)

    def test_bind_s_clears_observation_recorded_before_it(self):
        write_index(self.index, row(1) + row(2))
        (self.root / "lane/r2.md").write_text("r2\n")
        self.run_bind(self._submit("initial"))
        self.run_bind(self._submit("repeat"))
        self.run_bind(self._miss("observation"))
        self.assertIsNotNone(self.store.load()["bind_observation"])
        self.run_bind(self._submit("later", anchor="lane/r2.md"))
        self.assertIsNone(self.store.load()["bind_observation"])
        self.assertEqual(self.store.load()["binding_gen"], 2)

    def test_repeat_sequence_across_root_change_keeps_new_binding(self):
        self._advance_stamps()
        self.run_bind(self._submit("initial"))
        repeat = self._submit("repeat")
        self.run_bind(repeat)
        other = self.other_root()
        self.run_bind(self._submit("later", root=other))
        self.run_bind(self._miss("observation"))
        before = self.store.path.read_bytes()
        self.run_bind(repeat)
        self.assertEqual(self.store.path.read_bytes(), before)
        self.assertEqual(self.store.load()["root"], str(other))
        self.assertEqual(self.store.load()["binding_gen"], 2)

    def test_same_anchor_identified_call_records_only_its_identity(self):
        self.run_bind(self._submit("initial"))
        self.run_bind(self._miss("observation"))
        before = self.store.load()
        with mock.patch.object(self.rm, "now_stamp", return_value="later-stamp"):
            self.run_bind(self._submit("repeat"))
        expected = dict(before)
        expected["handled_calls"] = before["handled_calls"] + [
            self.rm.call_identity("sess", {"tool_use_id": "repeat"})
        ]
        self.assertEqual(self.store.load(), expected)

    def test_same_anchor_without_identifier_is_byte_identical(self):
        self._advance_stamps()
        self.run_bind(self._submit("initial"))
        self.run_bind(self._miss("observation"))
        before = self.store.path.read_bytes()
        self.run_bind(self._submit())
        self.assertEqual(self.store.path.read_bytes(), before)

    def test_identified_help_and_refused_submit_not_remembered(self):
        self._advance_stamps()
        self.run_bind(self._submit("initial"))
        before = self.store.path.read_bytes()
        for command, response in (("tools/relay submit --help", "usage"),
                                  ("tools/relay submit bad.md", '{"code":"E-ENVELOPE"}')):
            self.run_bind(self.payload(command, response, call_id=command))
            self.assertEqual(self.store.path.read_bytes(), before)

    def test_eight_unrelated_identified_calls_do_not_evict(self):
        self._advance_stamps()
        original = self._submit("initial")
        self.run_bind(original)
        before = self.store.path.read_bytes()
        for i in range(8):
            self.run_bind(self.payload("echo unrelated", self.receipt, call_id=f"unrelated-{i}"))
            self.assertEqual(self.store.path.read_bytes(), before)
        self.run_bind(original)
        self.assertEqual(self.store.path.read_bytes(), before)

    def test_r_then_s_then_delayed_r_keeps_s(self):
        self._advance_stamps()
        write_index(self.index, row(1) + row(2))
        (self.root / "lane/r2.md").write_text("r2\n")
        first = self._submit("r")
        self.run_bind(first)
        self.run_bind(self._submit("s", anchor="lane/r2.md"))
        before = self.store.path.read_bytes()
        self.run_bind(first)
        self.assertEqual(self.store.path.read_bytes(), before)
        self.assertEqual(self.store.load()["binding_gen"], 2)
        self.assertEqual(self.store.load()["anchor"], "lane/r2.md")

    def test_separate_call_same_content_binds_again(self):
        self.run_bind(self._submit("first"))
        self._manual(root=self.other_root())
        self.run_bind(self._submit("second"))
        self.assertEqual(self.store.load()["root"], str(self.root))
        self.assertEqual(self.store.load()["binding_gen"], 3)

    def test_separate_call_same_display_records_again(self):
        self._advance_stamps()
        self.run_bind(self._submit("file"))
        first = self._miss("first")
        self.run_bind(first)
        self._manual()
        before = self.store.path.read_bytes()
        self.run_bind(first)
        self.assertEqual(self.store.path.read_bytes(), before)
        self.run_bind(self._miss("second"))
        self.assertEqual(self._observation(include_seq=True)["call"], self.rm.call_identity("sess", {"tool_use_id": "second"}))

    def test_same_anchor_absent_progress_establishes_progress(self):
        self.run_bind(self._submit())
        self.store.update(lambda n: n["progress"].clear())
        self.run_bind(self._submit())
        self.assertEqual(self.store.load()["progress"][str(self.root)], {"file": "lane/r1.md", "position": 1})
        self.assertEqual(self.store.load()["binding_gen"], 2)

    def test_miss_after_bind_survives(self):
        for source in ("hook", "manual"):
            with self.subTest(source=source):
                self.store.path.unlink(missing_ok=True)
                if source == "hook":
                    self.run_bind(self._submit())
                else:
                    self._manual()
                self.run_bind(self._miss())
                self.assertEqual(self._observation(include_seq=True)["reason"], "submit-near-miss")
                self.assertEqual(self.store.load()["binding_source"], source)

    def test_three_concurrent_hooks_one_call_advance_once(self):
        # Children read the root inline under this plan; the 5 s budget no longer bounds them.
        # Adapter 174510 and root 174740: known on v3 until delivery plan r3 Task 6
        # removes bind. A tier hook whose root read stalls can mark the call handled
        # before a sibling binds, and the sibling then does not bind.
        # 5 s is a finite test budget, not shown to be enough: session L measured
        # failures at 1.0 s, and no run has measured the longest root-read delay on
        # a saturated Linux leg.
        # A child past 5 s takes the degraded path: if it records first, its hint
        # fails the tuple assertion and prevents sibling binding. If a sibling
        # binds first, it returns without output and the method can pass.
        # communicate(timeout=10) waits on each child in turn, each with its own
        # 10 s from when that wait begins, after the previous wait ended.
        # Either failure is reported with Tests' in-run load under root 174740
        # item 4: no retry, pair classification or budget increase without a grant.
        payload = self._submit("concurrent")
        env = dict(os.environ, ADT_TEST_ROOT_BUDGET="5")
        children = [subprocess.Popen(inline_script_argv("bind"), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env) for _ in range(3)]
        for child in children:
            self.addCleanup(lambda p=child: p.kill() if p.poll() is None else None)
            child.stdin.write(payload)
            child.stdin.close()
            child.stdin = None
        for child in children:
            out, err = child.communicate(timeout=10)
            self.assertEqual((child.returncode, out, err), (0, "", ""))
        self.assertEqual(self.store.load()["binding_gen"], 1)
        self.assertEqual(len(self.store.load()["handled_calls"]), 1)

    def test_three_concurrent_hooks_one_stalled_child_fails_the_assertion(self):
        # Adapter 174510, root 174740: the first hook handles the call without
        # binding; its siblings do not bind. Known until delivery plan r3 Task 6.
        # binding_gen == 0 witnesses that fault only when both siblings finish their root reads within 5 s.
        payload = self._submit("concurrent")
        first = subprocess.Popen(
            [sys.executable, str(SCRIPT), "bind"], stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            env=dict(os.environ, ADT_TEST_ROOT_BUDGET="0"),
        )
        self.addCleanup(lambda: first.kill() if first.poll() is None else None)
        out, err = first.communicate(payload, timeout=10)
        self.assertEqual((first.returncode, err), (0, ""))
        self.assertEqual(len(out.splitlines()), 1)
        context = json.loads(out)["hookSpecificOutput"]["additionalContext"]
        self.assertTrue(context.startswith("# rebind: incomplete"), context)
        self.assertNotEqual((first.returncode, out, err), (0, "", ""))
        children = [subprocess.Popen(
            [sys.executable, str(SCRIPT), "bind"], stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            env=dict(os.environ, ADT_TEST_ROOT_BUDGET="5"),
        ) for _ in range(2)]
        for child in children:
            self.addCleanup(lambda p=child: p.kill() if p.poll() is None else None)
            child.stdin.write(payload)
            child.stdin.close()
            child.stdin = None
        for child in children:
            out, err = child.communicate(timeout=10)
            self.assertEqual((child.returncode, out, err), (0, "", ""))
        self.assertEqual(self.store.load()["binding_gen"], 0)

    def test_root_budget_knob_parsing(self):
        for value, expected in ((None, None), ("", None), ("abc", None),
                                ("-1", 0.0), ("9", 5.0), ("0.25", 0.25)):
            with self.subTest(value=value), mock.patch.dict(os.environ):
                os.environ.pop("ADT_TEST_ROOT_BUDGET", None)
                if value is not None:
                    os.environ["ADT_TEST_ROOT_BUDGET"] = value
                self.assertEqual(load_script().TEST_ROOT_BUDGET, expected)

    def test_no_call_id_only_consecutive_duplicates_collapse(self):
        # Deliberately exercise the weaker guarantee of hosts without a call id.
        self._advance_stamps()
        self.run_bind(self._submit())
        before = self.store.path.read_bytes()
        self.run_bind(self._submit())
        self.assertEqual(self.store.path.read_bytes(), before)
        self.run_bind(self._miss())
        before = self.store.path.read_bytes()
        self.run_bind(self._miss())
        self.assertEqual(self.store.path.read_bytes(), before)
        self._manual()
        self.run_bind(self._miss())
        self._observation(include_seq=True)
        self.assertEqual(self.store.load()["handled_calls"], [])

    def test_ninth_call_evicts_oldest(self):
        for i in range(9):
            self.run_bind(self._miss(str(i)))
        self.assertEqual(self.store.load()["handled_calls"], [self.rm.call_identity("sess", {"tool_use_id": str(i)}) for i in range(1, 9)])
        self.run_bind(self._miss("0"))
        self.assertEqual(self._observation(include_seq=True)["call"], self.rm.call_identity("sess", {"tool_use_id": "0"}))

    def test_receipt_with_findings_and_routed_notice_binds_author_relay(self):
        output = '{"findings":[{"path":"other.md"}]}\n' + self.receipt + '\nMONITOR-NOTICE: {"file":"lane/notice.md"}'
        self.run_bind(self.payload("tools/relay submit d.md", output))
        self.assertEqual(self.store.load()["anchor"], "lane/r1.md")
        self.assertIsNone(self.store.load().get("bind_observation"))

    def test_legacy_note_keys_read_and_cleared(self):
        self.run_bind(self._submit())
        self.store.update(lambda n: n.update(binding_degraded={"reason": "no-receipt", "stamp": "old"}, submit_miss="submit-near-miss", submit_miss_binding_gen=1))
        self.assertEqual(self.store.load()["submit_miss"], "submit-near-miss")
        self._manual()
        raw = json.loads(self.store.path.read_text())
        for key in ("binding_degraded", "submit_miss", "submit_miss_binding_gen"):
            self.assertNotIn(key, raw)



class DrainTests(TmpEnv):

    def test_drain_cap_is_computed_once(self):
        for expired in (False, True):
            with self.subTest(expired=expired):
                FifoCallersTests._child(self, f"""
expired={expired!r}
index.write_text(header+one)
store=m.NoteStore('fifo');store.path.unlink(missing_ok=True)
store.update(lambda n:n.update(seat='b.implementer',root=str(root),anchor='lane/r1.md',binding_source='hook'))
sys.stdin=io.StringIO(json.dumps(dict(session_id='fifo')))
clock=time.monotonic;times=[];ends=[];documents=[];reads=[];old_read=m.read_index
m.emit_json=lambda doc:documents.append(doc) or 0
m.stream_owner=lambda store,end:ends.append(end)
def tick():
    value=clock();times.append(value);return value
def read(path):
    budget=m.current_budget();reads.append((clock(),budget.cap if budget else None))
    return old_read(path)
m.read_index=read
with mock.patch.object(m.time,'monotonic',tick),mock.patch.object(m.os,'open',track_open),mock.patch.object(m.os,'read',stalled_read):
    start=clock();rc=m.drain(args(deadline=-1.0 if expired else 1.0));elapsed=clock()-start
t.assertEqual(rc,0);t.assertEqual(documents,[{{}}])
if expired:
    t.assertEqual(reads,[]);t.assertFalse(entered.is_set());t.assertEqual(ends,[])
else:
    t.assertTrue(entered.is_set());t.assertLess(elapsed,.75)
    t.assertEqual(len(reads),1);t.assertEqual(len(ends),1)
    t.assertAlmostEqual(ends[0],times[0]+1.0,places=6)
    t.assertIsNotNone(reads[0][1]);t.assertLessEqual(reads[0][1],reads[0][0]+.5)
    t.assertGreater(reads[0][1],times[0]+.45)
""")

    def test_recovered_empty_scan_restores_phase_with_observation(self):
        for path in ("shared-follower", "codex-drain"):
            with self.subTest(path=path):
                self.store.path.unlink(missing_ok=True)
                self.bind_and_rows(1)
                leader = self.rm.leader_record()
                lock = self.rm.WindowLock("sess-sess")
                if path == "shared-follower":
                    self.assertTrue(lock.acquire())
                    lock.stamp(leader["instance"])
                observation = {"reason": "submit-near-miss", "receipts": ["lane/seen.md"], "root_provenance": "none"}
                self.store.update(lambda n: (n.update(phase="unavailable", reason="index-missing", leader=leader if path == "shared-follower" else None, bind_observation=observation), n["progress"].update({str(self.root): {"file": "lane/r1.md", "position": 1}})))
                try:
                    if path == "shared-follower":
                        sink = self.rm.ByteSink()
                        result = self.rm.deliver_once(self.store, sink, self.rm.resolve_binding(self.store.load(), {}, None), self.rm.read_index(self.index), end=time.monotonic() + ROOMY_DEADLINE_S, leader_instance=leader["instance"])
                        self.assertEqual(result.emitted, 0)
                        self.assertEqual(bytes(sink.buf), b"")
                    else:
                        rc, out = self.run_drain(self.codex_stop())
                        self.assertEqual(rc, 0)
                        self.assertEqual(json.loads(out), {})
                    self.assertEqual(self.store.load()["phase"], "following")
                    self.assertEqual(self.store.load()["bind_observation"], observation)
                finally:
                    lock.release()

    def setUp(self):
        super().setUp()
        self.store = self.rm.NoteStore("sess")

    def _matrix(self, case):
        # Followers share deliver_once; drain uses its real Stop entry point.
        # Separate notes and real leader/owner locks isolate all three paths.
        for path in ("codex-follower", "codex-drain", "claude-code-follower"):
            with self.subTest(path=path, case=case):
                self.store.path.unlink(missing_ok=True)
                write_index(self.index, row(1, to="b.implementer") + row(2, to="b.implementer"))
                leader = self.rm.leader_record()
                lock = self.rm.WindowLock("sess-sess")
                owner = None
                has_leader = case != "no-leader"
                if has_leader:
                    self.assertTrue(lock.acquire())
                    lock.stamp(leader["instance"])
                try:
                    def seed(n):
                        n.update(seat="b.implementer", root=str(self.root), anchor="lane/r1.md", binding_gen=1, binding_source="hook", phase="following", host="claude-code" if path.startswith("claude") else "codex", leader=leader if has_leader else None)
                        n["progress"][str(self.root)] = {"file": "lane/r1.md", "position": 1}
                        if case == "unbound":
                            n.update(seat=None, root=None, anchor=None, phase="waiting-for-binding")
                        if case in ("observation", "recovered"):
                            n["bind_observation"] = {"reason": "unsupported-syntax", "root": None, "root_provenance": "none", "receipts": ["lane/seen.md"], "call": None, "stamp": "s"}
                        if case in ("legacy", "recovered"):
                            n["binding_degraded"] = {"reason": "no-receipt", "stamp": "s"}
                        if case == "recovered":
                            n.update(phase="unavailable", reason="index-missing")
                        if case in ("lost", "fallback"):
                            n["progress"][str(self.root)] = {"file": "lane/gone.md", "position": 9}
                            if case == "lost":
                                n["anchor"] = "lane/missing.md"
                        if case == "sentinel":
                            n["progress"][str(self.root)] = dict(self.rm.SENTINEL)
                        if case == "foreign":
                            n["phase"] = "waiting-for-binding"
                    self.store.update(seed)
                    if case == "missing-index":
                        self.index.unlink()
                    elif case == "malformed-index":
                        self.index.write_text("not an index\n")
                    if case == "foreign":
                        owner = self.rm.stream_owner(self.store, time.monotonic() + 2)
                        self.assertIsNotNone(owner)
                        binding = self.rm.resolve_binding(self.store.load(), {}, None)
                        frame = {"identity": self.rm.frame_identity(binding, owner["instance"], "lane/r2.md", owner), "data": "00", "accepted": 0}
                        self.store.update(lambda n: n.update(frame=frame))
                    expected = case not in ("unbound", "missing-index", "malformed-index", "lost", "foreign") and (has_leader or path == "codex-drain")
                    wanted_file = "lane/r1.md" if case == "sentinel" else "lane/r2.md"
                    if path == "codex-drain":
                        rc, output = self.run_drain(self.codex_stop())
                        self.assertEqual(rc, 0)
                        document = json.loads(output)
                        if expected:
                            self.assertEqual(document["decision"], "block")
                            self.assertIn('"file":"' + wanted_file + '"', document["reason"])
                        else:
                            self.assertEqual(document, {})
                    else:
                        sink = self.rm.ByteSink()
                        if has_leader:
                            result = self.rm.deliver_once(self.store, sink, self.rm.resolve_binding(self.store.load(), {}, None), self.rm.read_index(self.index), end=time.monotonic() + ROOMY_DEADLINE_S, leader_instance=leader["instance"], limit=1 if case == "sentinel" else None)
                            self.assertEqual(result.emitted, int(expected))
                        lines = bytes(sink.buf).decode().splitlines()
                        self.assertEqual([json.loads(line)["file"] for line in lines], [wanted_file] if expected else [])
                    state = self.rm.readiness(self.store)[0]
                    expected_state = "not-started" if not has_leader else "waiting-for-binding" if case in ("unbound", "foreign") else "unavailable" if case in ("missing-index", "malformed-index", "lost") else "armed"
                    self.assertEqual(state, expected_state)
                    identity = "version-mismatch" if case == "mismatch" else "ok"
                    with mock.patch.object(self.rm, "check_identity", return_value=(identity, {}, {})):
                        line = self.rm.status_line(self.store, None).splitlines()[0]
                    self.assertTrue(line.startswith("relay-monitor: " + expected_state))
                    if case == "lost":
                        self.assertTrue(line.startswith("relay-monitor: unavailable: anchor-not-found "))
                    if case == "mismatch":
                        self.assertTrue(line.endswith("identity=mismatch"))
                    if expected:
                        self.assertEqual(self.store.load()["progress"][str(self.root)]["file"], wanted_file)
                    if case == "foreign":
                        self.assertEqual(self.store.load()["frame"], frame)
                finally:
                    if owner:
                        owner["_lock"].release(unlink=True)
                    lock.release()

    def test_matrix_healthy_delivers(self):
        self._matrix("healthy")

    def test_matrix_observation_delivers(self):
        self._matrix("observation")
        self._matrix("legacy")

    def test_matrix_unbound_delivers_nothing(self):
        self._matrix("unbound")

    def test_matrix_index_missing_or_malformed_delivers_nothing(self):
        self._matrix("missing-index")
        self._matrix("malformed-index")

    def test_matrix_missing_cursor_and_anchor_delivers_nothing(self):
        self._matrix("lost")

    def test_matrix_fallback_anchor_rebases_and_delivers(self):
        self._matrix("fallback")

    def test_matrix_start_sentinel_delivers_first_row(self):
        self._matrix("sentinel")

    def test_matrix_recovered_fault_restores_phase(self):
        self._matrix("recovered")

    def test_matrix_no_leader_follower_none_drain_delivers(self):
        self._matrix("no-leader")

    def test_matrix_version_mismatch_delivers(self):
        self._matrix("mismatch")

    def test_matrix_foreign_frame_waits(self):
        self._matrix("foreign")

    def test_armed_across_arrivals_without_commands(self):
        for host in ("codex", "claude-code"):
            with self.subTest(host=host):
                self.store.path.unlink(missing_ok=True)
                self.bind_and_rows(0)
                leader = self.rm.leader_record()
                lock = self.rm.WindowLock("sess-sess")
                self.assertTrue(lock.acquire())
                lock.stamp(leader["instance"])
                try:
                    self.store.update(lambda n: n.update(leader=leader, phase="following", host=host))
                    for number in range(1, 4):
                        write_index(self.index, "".join(row(i, to="b.implementer") for i in range(1, number + 1)))
                        sink = self.rm.ByteSink()
                        result = self.rm.deliver_once(self.store, sink, self.rm.resolve_binding(self.store.load(), {}, None), self.rm.read_index(self.index), end=time.monotonic() + ROOMY_DEADLINE_S, leader_instance=leader["instance"])
                        self.assertEqual(result.emitted, 1)
                        self.assertEqual(json.loads(bytes(sink.buf))["file"], f"lane/r{number}.md")
                        self.assertEqual(self.rm.readiness(self.store)[0], "armed")
                finally:
                    lock.release()

    def codex_stop(self, active=False):
        return {
            "session_id": "sess",
            "cwd": str(self.root),
            "hook_event_name": "Stop",
            "turn_id": "t",
            "stop_hook_active": active,
            "last_assistant_message": None,
            "model": "m",
            "permission_mode": "default",
            "transcript_path": None,
        }

    def bind_and_rows(self, n):
        write_index(
            self.index, "".join(row(i, to="b.implementer") for i in range(1, n + 1))
        )
        self.store.update(
            lambda x: (
                x.update(
                    {
                        "seat": "b.implementer",
                        "root": str(self.root),
                        "binding_gen": 1,
                        "binding_source": "hook",
                        "host": "codex",
                    }
                ),
                x["progress"].__setitem__(str(self.root), dict(self.rm.SENTINEL)),
            )
        )

    def run_drain(self, payload, deadline=5.0, env=None):
        r, w = os.pipe()
        writer = os.fdopen(w, "w")
        out = b""
        try:
            with (
                mock.patch("sys.stdin", io.StringIO(json.dumps(payload))),
                mock.patch.dict(os.environ, env or {}),
                mock.patch.object(sys, "stdout", writer),
            ):
                rc = self.rm.drain(ns(deadline=deadline))
            writer.close()
            while True:
                chunk = os.read(r, 65536)
                if not chunk:
                    break
                out += chunk
        finally:
            with contextlib.suppress(OSError):
                writer.close()
            with contextlib.suppress(OSError):
                os.close(r)
        return (
            rc,
            out.decode(),
            # the writer is closed before the read so EOF arrives; both ends closed
            # exactly
            # once (P4-R2)
        )

    def test_claude_and_unknown_hosts_return_empty(self):
        self.assertEqual(
            json.loads(
                self.run_drain(
                    {"session_id": "sess", "hook_event_name": "Stop", "prompt_id": "p"}
                )[1]
            ),
            {},
        )
        self.assertEqual(
            json.loads(
                self.run_drain({"session_id": "sess", "hook_event_name": "Stop"})[1]
            ),
            {},
        )

    def test_unbound_degraded_and_no_arrival_return_empty(self):
        self.assertEqual(json.loads(self.run_drain(self.codex_stop())[1]), {})
        self.bind_and_rows(0)
        self.assertEqual(json.loads(self.run_drain(self.codex_stop())[1]), {})
        self.bind_and_rows(1)
        self.store.update(
            lambda n: n.update(
                {"binding_degraded": {"reason": "no-receipt", "stamp": "s"}}
            )
        )
        doc = json.loads(self.run_drain(self.codex_stop())[1])
        self.assertEqual(doc["decision"], "block")
        self.assertIn('"file":"lane/r1.md"', doc["reason"])

    def test_one_row_per_stop_then_next_then_empty(self):
        self.bind_and_rows(2)
        doc = json.loads(self.run_drain(self.codex_stop())[1])
        self.assertEqual(doc["decision"], "block")
        self.assertIn('"file":"lane/r1.md"', doc["reason"])
        self.assertEqual(doc["reason"].count("\n"), 1)
        self.assertEqual(
            self.store.load()["progress"][str(self.root)]["file"], "lane/r1.md"
        )
        self.assertIn(
            '"file":"lane/r2.md"',
            json.loads(self.run_drain(self.codex_stop(True))[1])["reason"],
        )
        self.assertEqual(json.loads(self.run_drain(self.codex_stop(True))[1]), {})

    def test_deadline_before_output_leaves_row_eligible(self):
        self.bind_and_rows(1)
        self.assertEqual(
            json.loads(self.run_drain(self.codex_stop(), deadline=0.0)[1]), {}
        )
        self.assertEqual(
            self.store.load()["progress"][str(self.root)], self.rm.SENTINEL
        )

    def test_total_deadline_holds_with_lock_held_and_with_index_missing(self):
        self.bind_and_rows(1)

        def run(deadline):
            t0 = time.monotonic()
            p = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPT),
                    "drain",
                    "--host",
                    "codex",
                    "--deadline",
                    str(deadline),
                ],
                input=json.dumps(self.codex_stop()),
                capture_output=True,
                text=True,
                env=dict(os.environ),
                timeout=deadline + 5,
            )
            return time.monotonic() - t0, p

        with self.store.state_lock():  # the lock is held for the whole budget
            elapsed, p = run(1.5)
        self.assertLess(elapsed, 2.5)
        self.assertEqual(json.loads(p.stdout), {})
        self.assertEqual(
            self.store.load()["progress"][str(self.root)], self.rm.SENTINEL
        )
        self.index.unlink()
        with self.store.state_lock():
            elapsed, p = run(1.5)
        self.assertLess(elapsed, 2.5)
        self.assertEqual(json.loads(p.stdout), {})

    def test_frame_created_between_load_and_lock_is_frame_busy(self):
        self.bind_and_rows(1)
        binding = self.rm.resolve_binding(self.store.load(), {}, None)
        snap = self.rm.read_index(self.index)
        pre_read = dict(
            self.store.load()["progress"][str(self.root)]
        )  # drain's unlocked read happens here, before any frame exists
        stalled = StallingSink(accept_first=5)
        r = self.rm.deliver_once(
            self.store,
            stalled,
            binding,
            snap,
            end=time.monotonic() + ROOMY_DEADLINE_S,
            leader_instance="L",
        )
        self.assertEqual(r.aborted, "output-stalled")
        frame = self.store.load()["frame"]
        self.assertEqual(
            frame["identity"]["leader"], "L"
        )  # the follower's partial frame now exists and its lock is released
        out = self.rm.ByteSink()
        r = self.rm.deliver_once(
            self.store,
            out,
            binding,
            snap,
            end=time.monotonic() + ROOMY_DEADLINE_S,
            leader_instance="drain-probe",
            limit=1,
            encode=self.rm.stop_document,
            start_cursor=pre_read,
        )
        self.assertEqual((r.emitted, r.aborted), (0, "frame-busy"))
        self.assertEqual(bytes(out.buf), b"")
        self.assertEqual(
            self.store.load()["frame"], frame
        )  # drain neither failed nor touched the follower's frame

    def wait_note(self, pred, timeout=STARTUP_WAIT_SECONDS):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            note = self.store.load()
            if pred(note):
                return note
            time.sleep(0.02)
        self.fail(
            "note condition not observed: "
            + json.dumps(self.store.load(), default=str)[:300]
        )

    def test_two_stops_two_sinks_never_resume_each_others_prefix(self):
        self.bind_and_rows(1)
        binding = self.rm.resolve_binding(self.store.load(), {}, None)
        snap = self.rm.read_index(self.index)
        far = time.monotonic() + 5.0
        a_owner, b_owner = (
            self.rm.stream_owner(self.store, far),
            self.rm.stream_owner(self.store, far),
        )
        self.assertNotEqual(a_owner["instance"], b_owner["instance"])
        self.addCleanup(
            lambda: [o["_lock"].release(unlink=True) for o in (a_owner, b_owner)]
        )
        a_sink = StallingSink(accept_first=5)
        r = self.rm.deliver_once(
            self.store,
            a_sink,
            binding,
            snap,
            end=time.monotonic() + ROOMY_DEADLINE_S,
            leader_instance=a_owner["instance"],
            owner=a_owner,
            limit=1,
            encode=self.rm.stop_document,
        )
        self.assertEqual(
            r.aborted, "output-stalled"
        )  # A's transaction released with accepted=5 saved; A has not cleaned up yet
        b_sink = self.rm.ByteSink()
        r = self.rm.deliver_once(
            self.store,
            b_sink,
            binding,
            snap,
            end=time.monotonic() + ROOMY_DEADLINE_S,
            leader_instance=b_owner["instance"],
            owner=b_owner,
            limit=1,
            encode=self.rm.stop_document,
        )
        self.assertEqual((r.emitted, r.aborted), (0, "frame-busy"))
        self.assertEqual(
            bytes(b_sink.buf), b""
        )  # B never writes data[5:] to its fresh pipe
        self.assertEqual(
            self.store.load()["progress"][str(self.root)], self.rm.SENTINEL
        )

        def clear_a(n):
            if (
                n.get("frame")
                and n["frame"]["identity"]["leader"] == a_owner["instance"]
            ):
                n["frame"] = None

        def clear_b(n):
            if (
                n.get("frame")
                and n["frame"]["identity"]["leader"] == b_owner["instance"]
            ):
                n["frame"] = None

        self.store.update(clear_b)
        self.assertIsNotNone(
            self.store.load()["frame"]
        )  # B's cleanup cannot clear A's frame
        self.store.update(clear_a)
        self.assertIsNone(self.store.load()["frame"])  # A's exact-identity cleanup does
        c_owner, c_sink = self.rm.stream_owner(self.store, far), self.rm.ByteSink()
        self.addCleanup(lambda: c_owner["_lock"].release(unlink=True))
        r = self.rm.deliver_once(
            self.store,
            c_sink,
            binding,
            snap,
            end=time.monotonic() + ROOMY_DEADLINE_S,
            leader_instance=c_owner["instance"],
            owner=c_owner,
            limit=1,
            encode=self.rm.stop_document,
        )
        self.assertEqual(r.emitted, 1)
        doc = json.loads(bytes(c_sink.buf))
        self.assertEqual(
            doc["decision"], "block"
        )  # a fresh Stop starts at byte zero and emits the whole document

    def test_stale_stop_frame_is_reclaimed_and_live_or_unknown_owner_is_not(self):
        self.bind_and_rows(1)

        def plant(lock):
            return self.store.update(
                lambda n: n.__setitem__(
                    "frame",
                    {
                        "identity": {
                            "root": str(self.root),
                            "seat": "b.implementer",
                            "binding_gen": 1,
                            "leader": "drain-other",
                            "file": "lane/r1.md",
                            "owner": {"lock": str(lock)},
                        },
                        "data": "00",
                        "accepted": 1,
                    },
                )
            )

        unheld = self.store.owner_lock_path("drain-unheld")
        unheld.touch()
        plant(unheld)
        with mock.patch.object(
            self.rm.subprocess, "run", side_effect=AssertionError("external probe")
        ):
            t0 = time.monotonic()
            rc, out = self.run_drain(self.codex_stop())
            took = time.monotonic() - t0
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)["decision"], "block")
        self.assertIsNone(self.store.load()["frame"])
        self.assertLess(
            took, 0.5
        )  # dead owner reclaimed, no external probe, short budget respected
        self.bind_and_rows(1)
        live = self.store.owner_lock_path("drain-live")
        hold_owner_lock(self, live)
        plant(live)
        rc, out = self.run_drain(self.codex_stop(), deadline=0.5)
        self.assertEqual(json.loads(out), {})
        self.assertIsNotNone(self.store.load()["frame"])  # live owner: {} and intact
        plant(self.store.owner_lock_path("drain-missing"))
        rc, out = self.run_drain(self.codex_stop(), deadline=0.5)
        self.assertEqual(json.loads(out), {})
        self.assertIsNotNone(self.store.load()["frame"])  # unknown owner: {} and intact
        self.assertEqual(
            self.store.load()["progress"][str(self.root)], self.rm.SENTINEL
        )
        self.assertLess(time.monotonic() - t0, 3.0)

    def test_stream_owner_is_cheap_and_probe_free(self):
        with mock.patch.object(
            self.rm.subprocess, "run", side_effect=AssertionError("external probe")
        ):
            t0 = time.monotonic()
            me = self.rm.stream_owner(self.store, t0 + 1.0)
            took = time.monotonic() - t0
        self.assertIsNotNone(me)
        self.assertLess(took, 0.05)
        self.assertTrue(pathlib.Path(me["lock"]).exists())
        with self.rm.NoteStore("sess").state_lock():
            t0 = time.monotonic()
            self.assertIsNone(self.rm.stream_owner(self.store, t0 + 0.2))
            self.assertLess(
                time.monotonic() - t0, 0.6
            )  # contended: bounded by the budget, None
        self.assertEqual(
            self.rm.owner_state({"identity": {"owner": {"lock": me["lock"]}}}), "alive"
        )  # held by this process: would block
        me["_lock"].release(unlink=True)
        self.assertFalse(pathlib.Path(me["lock"]).exists())

    def test_combined_stop_budget_lock_wait_prefix_stall_and_contended_cleanup(self):
        self.bind_and_rows(1)
        flag = self.base / "release-cleanup"
        env = dict(
            os.environ,
            ADT_TEST_SINK_ACCEPT="5",
            ADT_TEST_PAUSE_BEFORE_CLEANUP=str(flag),
        )
        with (
            self.store.state_lock()
        ):  # the drain spends most of its 1.5 s budget waiting for this lock
            p = subprocess.Popen(
                [
                    sys.executable,
                    str(SCRIPT),
                    "drain",
                    "--host",
                    "codex",
                    "--deadline",
                    "1.5",
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
            )
            t_start = time.monotonic()  # timing anchor: observed subprocess start
            self.addCleanup(
                lambda: (
                    p.kill(),
                    p.wait(),
                    p.stdin.close(),
                    p.stdout.close(),
                    p.stderr.close(),
                )
            )
            p.stdin.write(json.dumps(self.codex_stop()).encode())
            p.stdin.close()
            while time.monotonic() < t_start + 1.2:
                time.sleep(0.01)  # hold until 1.2 s after start
        note = self.wait_note(
            lambda n: n.get("frame")
            and n["frame"]["identity"]["leader"].startswith("drain-")
        )  # prefix written, stall recorded, transaction lock released
        with self.store.state_lock():  # cleanup is contended for the rest of the budget
            flag.touch()
            p.wait(timeout=STARTUP_WAIT_SECONDS)
            t_exit = time.monotonic()
        out = p.stdout.read()
        # Bound: exit within budget + 0.5 s startup tolerance = 2.0 s after start. With
        # the remaining-budget cleanup the drain exits by
        # t_start + startup + 1.5 <= 1.8 s (startup < 0.3 s measured at T0). A fresh 1.0
        # s cleanup timeout, which starts no earlier than
        # 1.2 s, cannot exit before 2.2 s and fails this bound; the mutation control in
        # Step 6 shows that failure.
        self.assertLess(t_exit - t_start, 2.0)
        self.assertEqual(p.returncode, 1)
        self.assertEqual(len(out), 5)  # only the prefix reached the pipe
        after = self.store.load()
        self.assertEqual(after["progress"][str(self.root)], self.rm.SENTINEL)
        self.assertEqual(
            after["frame"], note["frame"]
        )  # eligibility unchanged, frame left for reclaim
        self.assertTrue(
            pathlib.Path(after["frame"]["identity"]["owner"]["lock"]).exists()
        )
        with self.store.state_lock():
            self.assertEqual(self.rm.owner_state(after["frame"]), "dead")
            self.assertEqual(
                self.rm.owner_state(after["frame"]), "dead"
            )  # observational: repeatable, file left in place
        self.assertTrue(
            pathlib.Path(after["frame"]["identity"]["owner"]["lock"]).exists()
        )  # the recovery evidence survives the assertion (P5-R1)
        q = subprocess.run(
            [
                sys.executable,
                str(SCRIPT),
                "drain",
                "--host",
                "codex",
                "--deadline",
                "5",
            ],
            input=json.dumps(self.codex_stop()),
            capture_output=True,
            text=True,
            env=dict(os.environ),
            timeout=10,
        )
        self.assertEqual(json.loads(q.stdout)["decision"], "block")
        self.assertIsNone(self.store.load()["frame"])
        self.assertEqual(
            self.store.load()["progress"][str(self.root)]["file"], "lane/r1.md"
        )  # recovery from byte zero

    def test_crash_before_output_and_between_output_and_persist(self):
        self.bind_and_rows(1)
        env = dict(os.environ)
        p = subprocess.run(
            [sys.executable, str(SCRIPT), "drain", "--host", "codex"],
            input=json.dumps(self.codex_stop()),
            capture_output=True,
            text=True,
            env={**env, "ADT_TEST_CRASH_BEFORE_OUTPUT": "1"},
        )
        self.assertEqual((p.returncode, p.stdout), (9, ""))
        self.assertEqual(
            self.store.load()["progress"][str(self.root)], self.rm.SENTINEL
        )
        p = subprocess.run(
            [sys.executable, str(SCRIPT), "drain", "--host", "codex"],
            input=json.dumps(self.codex_stop()),
            capture_output=True,
            text=True,
            env={**env, "ADT_TEST_CRASH_AFTER_OUTPUT": "1"},
        )
        self.assertEqual(p.returncode, 9)
        self.assertEqual(json.loads(p.stdout)["decision"], "block")
        self.assertEqual(
            self.store.load()["progress"][str(self.root)], self.rm.SENTINEL
        )  # output happened, persist did not: one re-emission allowed
        self.assertIn(
            '"file":"lane/r1.md"',
            json.loads(self.run_drain(self.codex_stop())[1])["reason"],
        )  # the ruled single replay

    def test_write_failure_appends_nothing(self):
        self.bind_and_rows(1)
        r, w = os.pipe()
        os.close(r)
        writer = os.fdopen(w, "w")

        def close_writer():
            with contextlib.suppress(OSError):
                writer.close()

        self.addCleanup(close_writer)
        with (
            mock.patch("sys.stdin", io.StringIO(json.dumps(self.codex_stop()))),
            mock.patch.object(sys, "stdout", writer),
        ):
            self.assertEqual(self.rm.drain(ns()), 1)
        self.assertEqual(
            self.store.load()["progress"][str(self.root)], self.rm.SENTINEL
        )

    def test_concurrent_follow_and_bind_around_stop(self):
        self.bind_and_rows(1)
        (self.root / "lane" / "r1.md").write_text("x\n")
        binding = self.rm.resolve_binding(self.store.load(), {}, None)
        snap = self.rm.read_index(self.index)
        held = GateSink()
        res = {}
        t = threading.Thread(
            target=lambda: res.update(
                f=self.rm.deliver_once(
                    self.store,
                    held,
                    binding,
                    snap,
                    end=time.monotonic() + ROOMY_DEADLINE_S,
                    leader_instance="L",
                )
            )
        )
        self.addCleanup(lambda: (held.release.set(), t.join(5)))
        t.start()
        self.assertTrue(
            held.entered.wait(5.0)
        )  # follower paused inside its locked write
        bind_store = self.rm.NoteStore("sess")
        attempt = threading.Event()
        bind_store.observer = lambda ev: attempt.set()
        tb = threading.Thread(
            target=lambda: self.rm.bind_from_receipt(
                bind_store,
                root=str(self.root),
                receipt_path="lane/r1.md",
                key_seat=None,
                source="hook",
            )
        )  # a real bind arrives concurrently
        tb.start()
        self.assertTrue(attempt.wait(5.0))
        self.addCleanup(lambda: tb.join(5))
        t2 = threading.Thread(
            target=lambda: res.update(d=self.run_drain(self.codex_stop()))
        )
        t2.start()
        self.addCleanup(lambda: t2.join(5))
        time.sleep(0.1)
        held.release.set()
        t.join(5)
        tb.join(5)
        t2.join(5)
        self.assertEqual(res["f"].emitted, 1)
        self.assertEqual(
            json.loads(res["d"][1]),
            {},
            # follower won r1 while holding the lock; the bind then refreshed the same
            # seat/root; drain found nothing
        )
        n = self.store.load()
        self.assertEqual(n["binding_gen"], 2)
        self.assertEqual(n["progress"][str(self.root)]["file"], "lane/r1.md")


class SessionStartTests(TmpEnv):
    FRESH_CODEX = {
        "cwd": "/w",
        "hook_event_name": "SessionStart",
        "model": "m",
        "permission_mode": "default",
        "session_id": "sess",
        "source": "startup",
        "transcript_path": None,
    }

    # Literal hook-output contract from approved PL-v297-b11 revision 2.
    B11_BOOT = (
        'If the `monitor` tool is present in your advertised tool surface (the complete capability '
        'surface exposed to you, including nested code-mode definitions): On this boot turn, first '
        'call the `monitor` tool with action `list`; only if no watch is running a `relay-'
        'monitor.py` `follow --host codex --session sess` command, call the `monitor` tool '
        'with action `start`, command `python3 "/plug/tools/adapters/relay-monitor.py" follow '
        '--host codex --session sess --plugin-root "/plug"`, and description `Relay arrivals for '
        'the seat bound to this session`; then call the `monitor` tool with action `list` to '
        'confirm the watch id; then run `python3 "/plug/tools/adapters/relay-monitor.py" status '
        '--session sess` through the shell and quote its line as the delivery state in your '
        'acknowledgment. If `monitor` is absent from your advertised tool surface, make no call '
        'against it: report `unavailable: monitor-tool` as the delivery state and `fallback: '
        "pointer` in your acknowledgment, and rely on the operator's pointer block."
    )
    B11_NON_BOOT = (
        'This session continues after `<label>`; it is not a new boot, and it needs no '
        'acknowledgment. If the `monitor` tool is present in your advertised tool surface (the '
        'complete capability surface exposed to you, including nested code-mode definitions): call '
        'the `monitor` tool with action `list`; only if no watch is running a `relay-monitor.py` '
        '`follow --host codex --session sess` command, call the `monitor` tool with action '
        '`start`, command `python3 "/plug/tools/adapters/relay-monitor.py" follow --host codex '
        '--session sess --plugin-root "/plug"`, and description `Relay arrivals for the seat bound '
        'to this session`. If `monitor` is absent from your advertised tool surface, make no call '
        "against it; delivery stays `unavailable: monitor-tool`, with the operator's pointer block "
        'as the fallback. Then carry on with the work that was in progress before this point, in '
        'this same turn; if nothing was in progress, wait as before.'
    )
    B11_CASES = (
        ({"source": "startup"}, None),
        ({"source": "resume"}, "resume"),
        ({"source": "clear"}, "clear"),
        ({"source": "compact"}, "compact"),
        ({"source": "fork"}, "fork"),
        ({"source": "weird"}, "restart"),
        ({}, "restart"),
    )

    def b11_payload(self, fields):
        payload = dict(self.FRESH_CODEX)
        payload.pop("source")
        payload.update(fields)
        return payload

    def b11_run_ss_at_root(self, payload, env, plugin_root):
        out = io.StringIO()
        with (
            mock.patch("sys.stdin", io.StringIO(json.dumps(payload))),
            mock.patch("sys.stdout", out),
            mock.patch.dict(os.environ, env),
            mock.patch.object(
                self.rm,
                "check_identity",
                return_value=(
                    "ok",
                    {"kit": "2.9.3", "fp": "deadbeef"},
                    {"kit": "2.9.3", "fp": "deadbeef"},
                ),
            ),
            mock.patch.object(
                self.rm.subprocess,
                "run",
                side_effect=AssertionError("session-start must not spawn a process"),
            ),
            # A6.1: the identity check is stubbed (it is unchanged and tested in
            # StatusTests); anything else spawning is the removed probe
        ):
            self.rm.session_start(ns(plugin_root=plugin_root))
        return json.loads(out.getvalue())["hookSpecificOutput"]["additionalContext"]

    def test_each_source_gets_its_wording_class(self):
        for fields, label in self.B11_CASES:
            with self.subTest(fields=fields):
                ctx = self.run_ss(self.b11_payload(fields), {"ADT_HOST": "codex"})
                expected = self.B11_BOOT if label is None else self.B11_NON_BOOT.replace("<label>", label)
                self.assertEqual(ctx.splitlines()[1], expected)

    def test_non_boot_wording_asks_for_no_acknowledgment(self):
        for fields, label in self.B11_CASES:
            if label is None:
                continue
            with self.subTest(fields=fields):
                ctx = self.run_ss(self.b11_payload(fields), {"ADT_HOST": "codex"})
                self.assertIn("it is not a new boot", ctx)
                self.assertIn("carry on with the work that was in progress", ctx)
                for forbidden in ("boot turn", "in your acknowledgment", "status --session"):
                    self.assertNotIn(forbidden, ctx)

    def test_every_source_arms_list_first(self):
        for fields, _ in self.B11_CASES:
            ctx = self.run_ss(self.b11_payload(fields), {"ADT_HOST": "codex"})
            with self.subTest(fields=fields, check="match"):
                self.assertIn("no watch is running a `relay-monitor.py` `follow --host codex --session sess` command", ctx)
            with self.subTest(fields=fields, check="order"):
                self.assertLess(ctx.index("action `list`"), ctx.index("action `start`"))

    def test_every_plugin_copy_names_the_same_watch(self):
        for fields, _ in self.B11_CASES:
            with self.subTest(fields=fields):
                clauses = []
                for root in ("/a", "/b", "/c"):
                    ctx = self.b11_run_ss_at_root(self.b11_payload(fields), {"ADT_HOST": "codex"}, root)
                    self.assertEqual(len(ctx.splitlines()), 2)
                    self.assertIn("only if no watch is running", ctx)
                    start = ctx.index("only if no watch is running")
                    self.assertIn("command,", ctx[start:])
                    end = ctx.index("command,", start) + len("command,")
                    clause = ctx[start:end]
                    self.assertIn("follow --host codex --session sess", clause)
                    for plugin_root in ("/a", "/b", "/c"):
                        self.assertNotIn(plugin_root, clause)
                    clauses.append(clause)
                self.assertEqual(clauses, [clauses[0]] * 3)

    def test_unknown_source_is_never_echoed(self):
        for source in ("x`; run rm -rf /", 7):
            with self.subTest(source=source):
                ctx = self.run_ss(self.b11_payload({"source": source}), {"ADT_HOST": "codex"})
                self.assertIn("continues after `restart`", ctx)
                self.assertNotIn("rm -rf", ctx)
                self.assertNotIn("x`;", ctx)

    def test_absent_tool_branch_is_non_boot_outside_startup(self):
        ctx = self.run_ss(self.b11_payload({"source": "compact"}), {"ADT_HOST": "codex"})
        self.assertIn("delivery stays `unavailable: monitor-tool`", ctx)
        self.assertNotIn("fallback: pointer` in your acknowledgment", ctx)

    def test_repeated_same_source_start_emits_again(self):
        contexts = [self.run_ss(self.b11_payload({"source": "compact"}), {"ADT_HOST": "codex"}) for _ in range(2)]
        for ctx in contexts:
            self.assertEqual(len(ctx.splitlines()), 2)
            self.assertIn("action `start`", ctx.splitlines()[1])
        self.assertEqual(contexts[0].splitlines()[1], contexts[1].splitlines()[1])

    def test_override_falls_back_on_every_non_boot_source(self):
        for fields, label in self.B11_CASES:
            if label is None:
                continue
            with self.subTest(fields=fields):
                ctx = self.run_ss(
                    self.b11_payload(fields),
                    {"ADT_HOST": "codex", "ADT_CODEX_FORK": "0"},
                )
                self.assertIn("fallback: pointer (ADT_CODEX_FORK=0)", ctx)
                self.assertNotIn("action `start`", ctx)

    def test_source_spelling_must_match_exactly(self):
        for source in ("STARTUP", " startup", "startup\n", "x startup y"):
            with self.subTest(source=source):
                ctx = self.run_ss(
                    self.b11_payload({"source": source}), {"ADT_HOST": "codex"}
                )
                self.assertEqual(
                    ctx.splitlines()[1], self.B11_NON_BOOT.replace("<label>", "restart")
                )

    def run_ss(self, payload, env):
        out = io.StringIO()
        with (
            mock.patch("sys.stdin", io.StringIO(json.dumps(payload))),
            mock.patch("sys.stdout", out),
            mock.patch.dict(os.environ, env),
            mock.patch.object(
                self.rm,
                "check_identity",
                return_value=(
                    "ok",
                    {"kit": "2.9.3", "fp": "deadbeef"},
                    {"kit": "2.9.3", "fp": "deadbeef"},
                ),
            ),
            mock.patch.object(
                self.rm.subprocess,
                "run",
                side_effect=AssertionError("session-start must not spawn a process"),
            ),
            # A6.1: the identity check is stubbed (it is unchanged and tested in
            # StatusTests); anything else spawning is the removed probe
        ):
            self.rm.session_start(ns(plugin_root="/plug"))
        return json.loads(out.getvalue())["hookSpecificOutput"]["additionalContext"]

    def test_session_start_context_uses_new_grammar(self):
        self.rm.NoteStore("sess").update(lambda n: n.update(binding_source="hook", binding_degraded={"reason": "unsupported-shell"}))
        ctx = self.run_ss(self.FRESH_CODEX, {"ADT_HOST": "codex"})
        self.assertIn("binding=hook", ctx.splitlines()[0])
        self.assertIn("last-bind=unsupported-shell", ctx.splitlines()[0])
        self.assertTrue(ctx.splitlines()[1].startswith("# rebind: incomplete"))

    def test_fresh_codex_arms_under_plugin_route_env_and_under_launcher(self):
        ctx = self.run_ss(
            self.FRESH_CODEX,
            {
                "PLUGIN_ROOT": "/plug",
                "CLAUDE_PLUGIN_ROOT": "/plug",
                "PLUGIN_DATA": "/d",
                "CLAUDE_PLUGIN_DATA": "/d",
            },
        )
        self.assertIn("action `start`", ctx)
        self.assertIn("follow --host codex --session sess", ctx)
        [
            os.environ.pop(k, None)
            for k in (
                "PLUGIN_ROOT",
                "PLUGIN_DATA",
                "CLAUDE_PLUGIN_ROOT",
                "CLAUDE_PLUGIN_DATA",
            )
        ]
        ctx = self.run_ss(self.FRESH_CODEX, {"ADT_HOST": "codex"})
        self.assertIn("action `start`", ctx)

    def test_evidence_free_claude_session_start_gets_status_only_and_writes_no_host(
        self,
    ):
        ctx = self.run_ss(
            {
                "session_id": "sess",
                "hook_event_name": "SessionStart",
                "source": "startup",
                "cwd": "/w",
                "transcript_path": "/t",
            },
            {},
        )
        self.assertIn("relay-monitor:", ctx)
        self.assertNotIn("action `start`", ctx)
        self.assertIsNone(self.rm.NoteStore("sess").load()["host"])

    def test_override_falls_back_without_arming(self):  # A6.2
        ctx = self.run_ss(
            self.FRESH_CODEX, {"ADT_HOST": "codex", "ADT_CODEX_FORK": "0"}
        )
        self.assertIn("fallback: pointer (ADT_CODEX_FORK=0)", ctx)
        self.assertNotIn("action `start`", ctx)
        self.assertTrue(self.rm.NoteStore("sess").load()["codex_fork_override"])
        ctx = self.run_ss(
            self.FRESH_CODEX, {"ADT_HOST": "codex", "ADT_CODEX_FORK": "1"}
        )
        self.assertIn("action `start`", ctx)  # any other value arms

    def test_arming_context_order_and_absent_tool_report(self):  # A6.3
        ctx = self.run_ss(self.FRESH_CODEX, {"ADT_HOST": "codex"})
        marks = [
            ctx.index("advertised tool surface"),
            ctx.index("action `list`"),
            ctx.index("action `start`"),
            ctx.index('relay-monitor.py" status --session sess'),
            ctx.index("unavailable: monitor-tool"),
        ]
        self.assertEqual(marks, sorted(marks))
        self.assertIn("nested code-mode", ctx)
        self.assertIn("make no call", ctx)

    def test_shipped_script_never_invokes_codex(self):  # A6.4 (source-level)
        text = SCRIPT.read_text()
        self.assertNotIn('"codex", "features"', text)
        self.assertNotIn("features list", text)
        self.assertNotIn("fork_marker", text)

    def test_resume_instructs_list_first(self):
        ctx = self.run_ss(
            {**self.FRESH_CODEX, "source": "resume"}, {"ADT_HOST": "codex"}
        )
        self.assertLess(ctx.index("action `list`"), ctx.index("action `start`"))

    def test_ambiguous_host_writes_no_host(self):
        self.run_ss({**self.FRESH_CODEX, "prompt_id": "p"}, {"PLUGIN_ROOT": "/plug"})
        self.assertIsNone(self.rm.NoteStore("sess").load()["host"])


class StatusTests(TmpEnv):

    def _b7_status_probe(self,body):
        setup="""
index.write_text(header+one);(root/'lane'/'r1.md').write_text('relay')
store=m.NoteStore('fifo');store.update(lambda n:n.update(identity_cache=None,seat='b.implementer',root=str(root),binding_source='hook',bind_observation=dict(reason='unsupported-syntax',root=str(root),root_provenance='command',receipts=['lane/r1.md'])))
commands=[];hint_calls=[];old_hint=m.rebind_line
engine=str(root/'.engine');isdir=m.os.path.isdir
def relay(plugin_root,*argv,**kw):
    commands.append(argv[0])
    return ({'kit':'v','fingerprint':'fp'} if argv[0]=='version' else {'daemon':{'identity':{'kit':'v','fp':'fp'}}}),0
m.run_relay=relay
def hint(note,session): hint_calls.append(session);return old_hint(note,session)
m.rebind_line=hint;m.read_payload=lambda:{}
def invoke(mode):
    output=io.StringIO()
    with __import__('contextlib').redirect_stdout(output):
        if mode=='status': rc=m.status(args())
        else: rc=m.session_start(args())
    t.assertEqual(rc,0)
    return output.getvalue() if mode=='status' else json.loads(output.getvalue())['hookSpecificOutput']['additionalContext']
"""
        FifoCallersTests._child(self,setup+body)

    def test_identity_engine_check_stall_is_bounded(self):
        for mode in ('status','session'):
            with self.subTest(mode=mode):
                self._b7_status_probe(f"""
def check(path):
    if str(path)==engine: blocked()
    return isdir(path)
m.os.path.isdir=check
start=time.monotonic();output=invoke({mode!r})
t.assertLess(time.monotonic()-start,1.5);t.assertTrue(entered.is_set())
t.assertIn('daemon=-',output);t.assertNotIn('hand-root',output)
t.assertEqual(commands,['version']);t.assertEqual(hint_calls,['fifo'])
""")

    def test_status_hint_lookup_stall_is_bounded(self):
        for mode in ('status','session'):
            for delay in (0.0,0.6):
                with self.subTest(mode=mode,engine_delay=delay):
                    self._b7_status_probe(f"""
def check(path):
    if str(path)==engine: threading.Event().wait({delay!r})
    return isdir(path)
m.os.path.isdir=check
old_read=m.read_index;durations=[]
def read(path):
    start=time.monotonic();snap=old_read(path);durations.append(time.monotonic()-start);return snap
m.read_index=read
with mock.patch.object(m.os,'open',track_open),mock.patch.object(m.os,'read',stalled_read):
    start=time.monotonic();output=invoke({mode!r})
    t.assertLess(time.monotonic()-start,1.5)
t.assertIn('# rebind: incomplete',output);t.assertEqual(hint_calls,['fifo'])
t.assertEqual(len(durations),1);t.assertLess(durations[0],1.0-{delay!r}+.15)
t.assertGreater(durations[0],1.0-{delay!r}-.2)
""")

    def test_identity_subprocess_time_does_not_consume_budget(self):
        for mode in ('status','session'):
            with self.subTest(mode=mode):
                self._b7_status_probe(f"""
def slow_relay(plugin_root,*argv,**kw):
    now[0] += 0.55
    return relay(plugin_root,*argv,**kw)
now = [1000.0]
class Clock:
    def monotonic(self): return now[0]
    def sleep(self, seconds): now[0] += seconds
    def __getattr__(self, name): return getattr(time, name)
real_threading = m.threading
class RootThread:
    def __init__(self, *, target, **kwargs): self.target = target
    def start(self): self.target()
class Threading:
    def Thread(self, *args, **kwargs): return RootThread(*args, **kwargs)
    def __getattr__(self, name): return getattr(real_threading, name)
# Engine calls spend 1.10 virtual seconds, exceeding the 1.0 s root pool;
# the hint retains 0.20 s of status time and a full pool, with root reads inline.
m.time, m.threading = Clock(), Threading()
m.run_relay=slow_relay
output=invoke({mode!r})
t.assertIn('rebind, may need operator approval:',output)
t.assertNotIn('# rebind: incomplete',output)
t.assertEqual(commands,['version','status']);t.assertEqual(hint_calls,['fifo'])
""")

    def test_incomplete_hint_is_inert_in_shell(self):
        marker = self.base / "must-not-exist"
        for value in (f"lane/`touch {marker}`.md", f"lane/$(touch {marker}).md", "lane/a\nb\x1b.md"):
            with self.subTest(value=value):
                self._record(provenance="none", receipts=[value])
                hint = self.rm.rebind_line(self.store.load(), "sess")
                parsed = subprocess.run(["sh", "-n"], input=hint, text=True, capture_output=True)
                self.assertEqual(parsed.returncode, 0, parsed.stderr)
                ran = subprocess.run(["sh", "-c", hint], cwd=self.base, text=True, capture_output=True)
                self.assertEqual(ran.returncode, 0, ran.stderr)
                self.assertFalse(marker.exists())
                self.assertEqual(ran.stdout, "")
                self.assertTrue(hint.startswith("#"))
                self.assertEqual(len(hint.splitlines()), 1)

    def test_status_escapes_non_ascii_and_control_arguments(self):
        for char in ("\v", "\f", "\x85", "\u2028", "\x1b", "é"):
            for provenance, field in ((p, f) for p in ("command", "inferred") for f in ("root", "receipt")):
                with self.subTest(char=repr(char), provenance=provenance):
                    root = f"/a{char}b" if field == "root" else "/a/b"
                    receipt = f"lane/a{char}b.md" if field == "receipt" else "lane/r1.md"
                    self._record(provenance=provenance, root=root, receipts=[receipt])
                    self.store.update(lambda n: (n.update(root=root), n["progress"].update({root: {"file": receipt, "position": 1}})))
                    status = self._status()
                    self.assertEqual(len(status.splitlines()), 2)
                    self.assertTrue(all(c == "\n" or 32 <= ord(c) <= 126 for c in status))
                    self.assertNotIn("bind --manual", status)
                    self.assertIn(ascii(char)[1:-1], status)

    def setUp(self):
        super().setUp()
        self.store = self.rm.NoteStore("sess")

    def test_record_without_command_roots_renders_hint(self):
        self._record(provenance="none")
        self.assertTrue(self.rm.rebind_line(self.store.load(), "sess").startswith("# rebind: incomplete"))

    def test_incomplete_hint_shows_operands_as_command_text_on_one_line(self):
        self._record(provenance="none")
        self.store.update(lambda n: n["bind_observation"].update(command_roots=["/B with space", "line\nnext", "x" * 200] * 10))
        line = self.rm.rebind_line(self.store.load(), "sess")
        self.assertIn("command text", line)
        self.assertIn("'/B with space'", line)
        self.assertNotIn("\n", line)
        self.assertNotIn("\r", line)
        self.assertLessEqual(len(line), 1024)
        self.assertNotIn("bind --manual", line)

    def _live_status(self, phase="following", bound=True):
        lock = self.rm.WindowLock("sess-sess")
        self.assertTrue(lock.acquire())
        self.addCleanup(lock.release)
        me = self.rm.leader_record()
        lock.stamp(me["instance"])
        def seed(note):
            note.update(leader=me, phase=phase)
            if bound:
                note.update(seat="a.planner", root=str(self.root), binding_source="hook")
                note["progress"][str(self.root)] = {"file": "lane/r1.md", "position": 1}
        self.store.update(seed)

    def _record(self, reason="unsupported-syntax", provenance="command", root=None, receipts=None):
        self.store.update(lambda n: n.update(bind_observation={"reason": reason, "root": str(root or self.root) if provenance != "none" else None, "root_provenance": provenance, "receipts": receipts or ["lane/r1.md"], "stamp": "s", "call": None}))

    def _status(self, identity="ok"):
        with mock.patch.object(self.rm, "check_identity", return_value=(identity, {"kit": "new", "fp": "aa"}, {"kit": "old" if identity == "version-mismatch" else "new", "fp": "bb"})):
            return self.rm.status_line(self.store, None)

    def test_observation_does_not_produce_unavailable(self):
        self._live_status()
        self._record()
        self.store.update(lambda n: n.update(binding_degraded={"reason": "no-receipt"}))
        self.assertEqual(self.rm.readiness(self.store)[0], "armed")

    def test_phase_unavailable_still_reads_unavailable(self):
        self._live_status(phase="unavailable")
        self.assertEqual(self.rm.readiness(self.store)[0], "unavailable")

    def test_unbound_live_follower_reads_waiting_for_binding_after_any_command(self):
        self._live_status(phase="waiting-for-binding", bound=False)
        for command, response in (("ls", ""), ("tools/relay submit d.md", ""), ("time tools/relay submit d.md", '{"path":"lane/r1.md","render_state":"rendered","duplicate":false}')):
            payload = dict(session_id="sess", cwd=str(self.root), hook_event_name="PostToolUse", tool_input={"command": command}, tool_response=response)
            with mock.patch("sys.stdin", io.StringIO(json.dumps(payload))):
                self.assertEqual(self.rm.bind(ns()), 0)
            self.assertEqual(self.rm.readiness(self.store)[0], "waiting-for-binding")

    def test_binding_cell_reports_source_only(self):
        self.store.update(lambda n: n.update(binding_degraded={"reason": "no-receipt"}))
        for source in (None, "hook", "manual", "env"):
            self.store.update(lambda n: n.update(binding_source=source))
            self.assertEqual(next(x for x in self._status().splitlines()[0].split() if x.startswith("binding=")), "binding=" + (source or "none"))

    def test_one_record_prints_one_cell(self):
        for reason, cell, absent in (("submit-near-miss", "miss=submit-near-miss", "last-bind="), ("unsupported-syntax", "last-bind=unsupported-syntax", "miss=")):
            self._record(reason=reason)
            first = self._status().splitlines()[0]
            self.assertEqual(first.split().count(cell), 1)
            self.assertNotIn(absent, first)

    def test_legacy_degraded_beside_new_record_prints_new_only(self):
        self._record()
        self.store.update(lambda n: n.update(binding_degraded={"reason": "unsupported-shell"}))
        self.assertEqual([v for v in self._status().splitlines()[0].split() if v.startswith("last-bind=")], ["last-bind=unsupported-syntax"])

    def test_legacy_miss_and_new_last_bind_can_coexist(self):
        self._record()
        self.store.update(lambda n: n.update(submit_miss="submit-near-miss"))
        first = self._status().splitlines()[0]
        self.assertIn(" miss=submit-near-miss last-bind=unsupported-syntax", first)

    def test_rebind_complete_form_round_trips_shell_quoting(self):
        import shlex
        root = "/a space/it's-root"
        self._record(root=root, receipts=["lane/it's here.md"])
        self.assertTrue(self.rm.rebind_line(self.store.load(), "session quoted").startswith("# rebind: incomplete"))
        fixture = self.base / "quoting-index.md"
        write_index(fixture, row(1, file="lane/it's here.md"))
        snapshot = self.rm.read_index(fixture)
        with mock.patch.object(self.rm, "read_index", return_value=snapshot) as reader:
            line = self.rm.rebind_line(self.store.load(), "session quoted")
        reader.assert_called_once_with(pathlib.Path(root) / "INDEX.md")
        self.assertTrue(line.startswith("rebind, may need operator approval: "))
        words = shlex.split(line[len("rebind, may need operator approval: "):])
        self.assertEqual(words[words.index("--root") + 1], root)
        self.assertEqual(words[words.index("--anchor") + 1], "lane/it's here.md")
        self.assertEqual(words[words.index("--session") + 1], "session quoted")
        self.assertIn("--manual", words)

    def test_rebind_inferred_form_is_labelled(self):
        self._record(provenance="inferred")
        self.assertTrue(self.rm.rebind_line(self.store.load(), "sess").startswith("# rebind: incomplete"))
        write_index(self.index, row(1))
        self.assertTrue(self.rm.rebind_line(self.store.load(), "sess").startswith("rebind (root inferred, check it, may need operator approval): "))

    def test_rebind_incomplete_form_is_not_runnable_and_omits_anchor(self):
        self.store.update(lambda n: n.update(anchor="lane/old-anchor.md"))
        self._record(provenance="none", receipts=["lane/seen.md"])
        line = self.rm.rebind_line(self.store.load(), "sess")
        self.assertTrue(line.startswith("# rebind: incomplete, supply "))
        self.assertNotIn("lane/old-anchor.md", line)
        self.assertNotIn("--manual", line)
        self.assertIn("lane/seen.md", line)
        self._record(provenance="none", receipts=["x" * 5000])
        self.assertLessEqual(len(self.rm.rebind_line(self.store.load(), "sess")), 1024)

    def test_mismatch_on_armed_seat_reads_armed_with_cell_and_remedy(self):
        self._live_status()
        lines = self._status("version-mismatch").splitlines()
        self.assertTrue(lines[0].startswith("relay-monitor: armed "))
        self.assertTrue(lines[0].endswith("identity=mismatch"))
        self.assertTrue(lines[1].startswith("remedy: "))

    def test_mismatch_with_no_follower_reads_not_started_with_cell(self):
        self.store.update(lambda n: n.update(root=str(self.root)))
        line = self._status("version-mismatch").splitlines()[0]
        self.assertTrue(line.startswith("relay-monitor: not-started "))
        self.assertTrue(line.endswith("identity=mismatch"))

    def test_mismatch_cell_on_every_reading(self):
        self.store.update(lambda n: n.update(root=str(self.root)))
        for _ in range(2):
            text = self._status("version-mismatch")
            self.assertTrue(text.splitlines()[0].endswith("identity=mismatch"))
            self.assertTrue(text.splitlines()[1].startswith("remedy: "))

    def test_leader_record_carries_own_install_identity(self):
        with mock.patch.object(self.rm, "run_relay", return_value=({"kit": "2.9.7", "fingerprint": "abc"}, 0)):
            self.assertEqual(self.rm.leader_record()["identity"], {"kit": "2.9.7", "fp": "abc"})

    def test_status_returns_word_for_out_of_range_leader_pid(self):
        lock = self.rm.WindowLock("sess-sess")
        self.assertTrue(lock.acquire())
        self.addCleanup(lock.release)
        lock.stamp("oversized")
        self.store.update(lambda n: n.update({
            "leader": {"pid": 2**31, "instance": "oversized"},
        }))
        # fold F2: holding is read from the stamp's process, and no process has this pid
        self.assertTrue(self.rm.status_line(self.store, None).startswith(
            "relay-monitor: not-started "
        ))

    def test_refused_probe_never_reads_dead(self):
        rm = self.rm
        leader = rm.leader_record()
        leader.pop("start_id", None)  # legacy stamp/leader pair exercises the old time comparison
        lock = rm.WindowLock("sess-sess")
        self.assertTrue(lock.acquire())
        self.addCleanup(lock.release)
        lock.stamp(leader["instance"])
        self.store.update(
            lambda note: note.update(
                {
                    "leader": leader,
                    "phase": "following",
                    "root": str(self.root),
                    "progress": {str(self.root): {"file": "x", "position": 1}},
                }
            )
        )
        for error, observed, expected in (
            (errno.EPERM, None, "armed"),
            (errno.EINVAL, None, "armed"),
            (errno.ESRCH, None, "not-started"),  # fold F2: the stamp's process is gone, so nobody holds it
            (errno.EPERM, "different-start", "not-started"),
        ):
            with self.subTest(error=error, observed=observed):
                with (
                    mock.patch.object(
                        rm.os, "kill", side_effect=OSError(error, "probe failed")
                    ),
                    mock.patch.object(rm, "process_start_time", return_value=observed),
                ):
                    self.assertEqual(rm.readiness(self.store)[0], expected)

    def test_readiness_states_tied_to_lock_holder(self):
        rm = self.rm
        self.assertEqual(rm.readiness(self.store)[0], "not-started")
        lock = rm.WindowLock("sess-sess")
        lock.acquire()
        lock.stamp(None, os.getpid(), rm.process_start_time(os.getpid()))  # fold F2: follow's first stamp
        self.assertEqual(
            rm.readiness(self.store)[0], "starting"
        )  # lock taken, no leader record yet
        me = rm.leader_record()
        lock.stamp(me["instance"], me["pid"], me["start_time"])  # fold F2: the stamp follow writes
        self.store.update(
            lambda n: n.update({"leader": me, "phase": "waiting-for-binding"})
        )
        self.assertEqual(rm.readiness(self.store)[0], "waiting-for-binding")
        self.store.update(
            lambda n: (
                n.update({"phase": "following", "seat": "a", "root": str(self.root)}),
                n["progress"].__setitem__(str(self.root), {"file": "x", "position": 1}),
            )
        )
        self.assertEqual(rm.readiness(self.store)[0], "armed")
        self.assertEqual(
            rm.readiness(self.store, _between=lambda: self.store.update(
                lambda n: n.update({"leader": {**me, "instance": "someone-else"}})))[0],
            "starting",
        )  # takeover between the stamp read and the record read (fold F2)
        lock.stamp(me["instance"], me["pid"], "1970")
        self.store.update(lambda n: n.update({"leader": {**me, "start_time": "1970"}}))
        self.assertEqual(rm.readiness(self.store)[0], "not-started")  # pid reuse: the stamp's process is gone (F2)
        lock.stamp(me["instance"], me["pid"], me["start_time"])
        self.store.update(
            lambda n: n.update(
                {
                    "leader": me,
                    "binding_degraded": {"reason": "no-receipt", "stamp": "s"},
                }
            )
        )
        self.assertEqual(rm.readiness(self.store)[0], "armed")
        lock.release()
        self.store.update(lambda n: n.update({"binding_degraded": None}))
        self.assertEqual(rm.readiness(self.store)[0], "not-started")  # no doorbell holds the window

    def test_real_stopped_daemon_classification_and_status_remedy(self):
        self.store.update(lambda note: note.update({"root": str(self.root)}))
        direct = subprocess.run(
            [
                sys.executable,
                str(SCRIPT.parents[1] / "relay"),
                "status",
                "--root",
                str(self.root),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(direct.returncode, 1)
        self.assertEqual(direct.stderr.splitlines()[0], "E-DAEMON-DOWN")
        remedy = next(
            line for line in direct.stderr.splitlines() if line.startswith("remedy:")
        )
        # erratum 2: these assert the classifier, so they give the real CLI 10 s instead of the 1.0 s share,
        # and no longer depend on two process starts finishing inside one second on a busy machine
        with self.subTest("classification"):
            self.assertEqual(
                self.rm.check_identity(None, str(self.root), budget=10.0)[0], "daemon-down"
            )
        out = io.StringIO()
        with (
            mock.patch("sys.stdout", out),
            mock.patch.object(self.rm, "IDENTITY_BUDGET", 10.0),
            mock.patch.object(self.rm, "STATUS_BUDGET", 10.0),
        ):
            self.assertEqual(self.rm.status(ns(session="sess")), 0)
        with self.subTest("rendered daemon"):
            self.assertIn("daemon=down", out.getvalue())
        with self.subTest("rendered remedy"):
            self.assertIn(remedy, out.getvalue().splitlines())

    def test_non_json_cli_errors_classify_first_stderr_line(self):
        client = {"kit": "2.9.5", "fingerprint": "aa"}
        for text, expected in (
            ("E-DAEMON-DOWN\ncause: not running", "daemon-down"),
            ("E-WIRE-VERSION\ncause: incompatible", "wire-version"),
            ("E-ROOT-MISSING\nremedy: choose root", "root-missing"),
            ("unrecognized socket diagnostic", "unknown"),
        ):
            with (
                self.subTest(text=text),
                mock.patch.object(
                    self.rm.subprocess,
                    "run",
                    side_effect=[
                        subprocess.CompletedProcess([], 0, json.dumps(client), ""),
                        subprocess.CompletedProcess([], 1, "diagnostic stdout", text),
                    ],
                ),
            ):
                self.assertEqual(
                    self.rm.check_identity(None, str(self.root))[0], expected
                )

    def test_identity_comparison_requires_both_valid_identities(self):
        client = {"kit": "2.9.5", "fingerprint": "aa"}
        daemon = {"daemon": {"identity": {"kit": "2.9.5", "fp": "aa"}}}
        for client_doc, daemon_doc in (
            ({"raw": "invalid version"}, daemon),
            (client, {"daemon": {"identity": {}}}),
            ({}, {}),
            ([], daemon),
            (client, {"daemon": {"identity": "invalid"}}),
        ):
            with self.subTest(client=client_doc, daemon=daemon_doc):
                with mock.patch.object(
                    self.rm,
                    "run_relay",
                    side_effect=[
                        (client_doc, 0),
                        (daemon_doc, 0),
                    ],
                ):
                    self.assertEqual(
                        self.rm.check_identity(None, str(self.root))[0], "unknown"
                    )

    def test_status_line_renders_identity_outcomes(self):
        client = {"kit": "2.9.5", "fingerprint": "aa"}
        hand = self.base / "hand-status"
        hand.mkdir()
        for root, responses, expected in (
            (hand, [(client, 0)], "daemon=hand-root"),
            (self.root, [(client, 0), ({"code": "E-DAEMON-DOWN"}, 1)], "daemon=down"),
            (
                self.root,
                [
                    (client, 0),
                    (
                        {
                            "daemon": {
                                "identity": {
                                    "kit": "2.9.4",
                                    "fp": "bb",
                                }
                            }
                        },
                        0,
                    ),
                ],
                "identity=mismatch",
            ),
        ):
            with self.subTest(expected=expected):
                self.store.update(lambda note: note.update({"root": str(root), "identity_cache": None}))
                with mock.patch.object(
                    self.rm,
                    "run_relay",
                    side_effect=responses,
                ):
                    self.assertIn(expected, self.rm.status_line(self.store, None))

    def test_identity_paths(self):
        rm = self.rm
        engine_root = str(self.root)
        with mock.patch.object(
            rm,
            "run_relay",
            side_effect=[
                ({"kit": "2.9.5", "fingerprint": "aa"}, 0),
                ({"daemon": {"identity": {"kit": "2.9.5", "fp": "aa"}}}, 0),
            ],
        ):
            self.assertEqual(rm.check_identity("/plug", engine_root)[0], "ok")
        with mock.patch.object(
            rm,
            "run_relay",
            side_effect=[
                ({"kit": "2.9.5", "fingerprint": "aa"}, 0),
                ({"daemon": {"identity": {"kit": "2.9.3", "fp": "bb"}}}, 0),
            ],
        ):
            self.assertEqual(
                rm.check_identity("/plug", engine_root)[0], "version-mismatch"
            )
        with mock.patch.object(
            rm,
            "run_relay",
            side_effect=[
                ({"kit": "2.9.5", "fingerprint": "aa"}, 0),
                ({"code": "E-WIRE-VERSION"}, 1),
            ],
        ):
            self.assertEqual(rm.check_identity("/plug", engine_root)[0], "wire-version")
        with mock.patch.object(
            rm,
            "run_relay",
            side_effect=[
                ({"kit": "2.9.5", "fingerprint": "aa"}, 0),
                ({"code": "E-DAEMON-DOWN"}, 1),
            ],
        ):
            self.assertEqual(rm.check_identity("/plug", engine_root)[0], "daemon-down")
        hand = self.base / "hand"
        hand.mkdir()
        with mock.patch.object(
            rm, "run_relay", side_effect=[({"kit": "2.9.5", "fingerprint": "aa"}, 0)]
        ):
            self.assertEqual(rm.check_identity("/plug", str(hand))[0], "hand-root")


class OperatorReplayTests(TmpEnv):
    def setUp(self):
        super().setUp()
        self.store = self.rm.NoteStore("sess")

    def rows(self, specs):
        write_index(
            self.index,
            "".join(row(i, frm=frm, to=to, cc=cc) for i, frm, to, cc in specs),
        )

    def test_operator_fires_once_per_new_row_not_for_backlog_and_not_after_restart(
        self,
    ):
        self.rows(
            [
                (1, "a.planner", "operator", "—"),
                (2, "a.planner", "b.implementer", "operator"),
            ]
        )
        fired = []
        with mock.patch.object(
            self.rm, "notify", side_effect=lambda t, x, notifier: fired.append(x)
        ):
            self.assertEqual(
                self.rm.operator_scan([str(self.root)], notifier="osascript"), 0
            )
            self.rows(
                [
                    (1, "a.planner", "operator", "—"),
                    (2, "a.planner", "b.implementer", "operator"),
                    (3, "a.planner", "operator", "—"),
                    (4, "a.planner", "x.planner", "—"),
                ]
            )
            self.assertEqual(
                self.rm.operator_scan([str(self.root)], notifier="osascript"), 1
            )
            self.assertIn("lane/r3.md", fired[0])
        self.rm = load_script()
        with mock.patch.object(
            self.rm, "notify", side_effect=lambda t, x, notifier: fired.append(x)
        ):
            self.assertEqual(
                self.rm.operator_scan([str(self.root)], notifier="osascript"), 0
            )

    def test_notifier_failure_is_recorded_and_does_not_stall(self):
        self.rows([(1, "a.planner", "operator", "—")])
        self.rm.operator_scan([str(self.root)], notifier="none")
        self.rows(
            [(1, "a.planner", "operator", "—"), (2, "a.planner", "operator", "—")]
        )
        with mock.patch.object(self.rm, "notify", side_effect=OSError("no osascript")):
            self.assertEqual(
                self.rm.operator_scan([str(self.root)], notifier="osascript"), 1
            )
        op = self.rm.NoteStore("operator").load()
        self.assertEqual(op["progress"][str(self.root)]["file"], "lane/r2.md")
        self.assertIn("notify-failed", op["reason"])

    def run_replay(self, **kw):
        out = io.StringIO()
        with mock.patch("sys.stdout", out):
            rc = self.rm.replay(ns(session="sess", **kw))
        return rc, out.getvalue().splitlines()

    def seed(
        self, progress_file, progress_pos, floor=None, root=None, seat="b.implementer"
    ):
        root = str(root or self.root)
        self.store.update(
            lambda n: (
                n.update(
                    {
                        "seat": seat,
                        "root": root,
                        "binding_gen": n.get("binding_gen", 0) + 1,
                        "binding_source": "hook",
                        "anchor": progress_file,
                    }
                ),
                n["progress"].__setitem__(
                    root, {"file": progress_file, "position": progress_pos}
                ),
                n["floors"].append(
                    {"root": root, "seat": seat, **(floor or dict(self.rm.SENTINEL))}
                ),
            )
        )

    def other_root(self, name):
        other = self.base / name / ".relays" / "v2"
        (other / "lane").mkdir(parents=True)
        return other

    def test_two_bindings_replayed_each_from_own_floor(self):  # B6.1
        self.rows([(i, "a.planner", "b.implementer", "—") for i in range(1, 4)])
        self.seed("lane/r3.md", 3)  # root A, seat X: floor sentinel, upper r3
        other = self.other_root("B")
        write_index(
            other / "INDEX.md",
            row(1, frm="q.planner", to="c.reviewer")
            + row(2, frm="q.planner", to="c.reviewer")
            + row(3, frm="q.planner", to="c.reviewer"),
        )
        self.seed(
            "lane/r3.md",
            3,
            floor={"file": "lane/r1.md", "position": 1},
            root=other,
            seat="c.reviewer",
        )  # root B, seat Y: floor r1, upper r3
        rc, lines = self.run_replay(limit=2)
        token = json.loads(lines[-1])["continue"]
        page1 = [json.loads(line) for line in lines[:-1]]
        rc, lines = self.run_replay(limit=10, token=token)
        page2 = [json.loads(line) for line in lines[:-1]]
        self.assertEqual(json.loads(lines[-1]), {"done": True})
        self.assertEqual(rc, 0)
        got = [(d["root"], d["file"]) for d in page1 + page2]
        self.assertEqual(
            got,
            [
                (str(self.root), "lane/r1.md"),
                (str(self.root), "lane/r2.md"),
                (str(self.root), "lane/r3.md"),
                (str(other), "lane/r2.md"),
                (str(other), "lane/r3.md"),
            ],
        )
        n = self.store.load()
        self.assertEqual(n["progress"][str(self.root)]["file"], "lane/r3.md")
        self.assertEqual(
            n["progress"][str(other)]["file"], "lane/r3.md"
        )  # progress unchanged in both roots

    def test_rebind_and_rebase_leave_floors_unchanged(self):  # B6.2
        self.rows(
            [
                (1, "a.planner", "b.implementer", "—"),
                (2, "b.implementer", "a.planner", "—"),
            ]
        )
        (self.root / "lane" / "r1.md").write_text("x\n")
        (self.root / "lane" / "r2.md").write_text("y\n")
        ok, _ = self.rm.bind_from_receipt(
            self.store,
            root=str(self.root),
            receipt_path="lane/r2.md",
            key_seat=None,
            source="hook",
        )
        self.assertTrue(ok)
        floors = self.store.load()["floors"]
        self.assertEqual(len(floors), 1)
        ok, _ = self.rm.bind_from_receipt(
            self.store,
            root=str(self.root),
            receipt_path="lane/r2.md",
            key_seat=None,
            source="hook",
        )  # rebind, same pair
        self.assertEqual(self.store.load()["floors"], floors)
        self.store.update(
            lambda n: n["progress"].__setitem__(
                str(self.root), {"file": "lane/gone.md", "position": 9}
            )
        )  # lost progress → rebase on the next transaction
        binding = self.rm.resolve_binding(self.store.load(), {}, None)
        self.rm.deliver_once(
            self.store,
            self.rm.ByteSink(),
            binding,
            self.rm.read_index(self.index),
            end=time.monotonic() + ROOMY_DEADLINE_S,
            leader_instance="L",
        )
        n = self.store.load()
        self.assertEqual(n["reason"], "rebased")
        self.assertEqual(n["floors"], floors)

    def test_same_root_two_seats_each_from_own_floor(self):  # A/X then A/Y
        self.rows(
            [
                (1, "a.planner", "b.implementer", "—"),
                (2, "a.planner", "c.reviewer", "—"),
                (3, "a.planner", "c.reviewer", "—"),
            ]
        )
        self.seed("lane/r3.md", 3, seat="b.implementer")
        self.seed(
            "lane/r3.md",
            3,
            floor={"file": "lane/r2.md", "position": 2},
            seat="c.reviewer",
        )
        rc, lines = self.run_replay(limit=50)
        docs = [json.loads(line) for line in lines[:-1]]
        self.assertEqual(
            [(d["file"], d["to"]) for d in docs],
            [("lane/r1.md", "b.implementer"), ("lane/r3.md", "c.reviewer")],
        )
        self.assertEqual(rc, 0)

    def test_binding_appended_mid_walk_is_not_incorporated_and_failure_persists(self):
        self.seed(
            "lane/r1.md",
            1,
            root=self.base / "missing" / ".relays" / "v2",
            seat="c.reviewer",
        )  # unreadable entry first
        self.rows([(i, "a.planner", "b.implementer", "—") for i in range(1, 4)])
        self.seed("lane/r3.md", 3)
        rc, lines = self.run_replay(limit=2)
        docs = [json.loads(line) for line in lines]
        self.assertEqual(docs[0]["error"], "cannot-establish-recovery")
        self.assertEqual([d["file"] for d in docs[1:-1]], ["lane/r1.md", "lane/r2.md"])
        token = docs[-1]["continue"]
        late = self.other_root("late")
        write_index(late / "INDEX.md", row(1, frm="q.planner", to="b.implementer"))
        self.seed("lane/r1.md", 1, root=late)  # appended after page 1
        rc, lines = self.run_replay(limit=50, token=token)
        docs = [json.loads(line) for line in lines]
        self.assertEqual([d.get("file") for d in docs if "file" in d], ["lane/r3.md"])
        self.assertEqual(docs[-1], {"done": True})
        self.assertEqual(rc, 3)  # frozen set; earlier failure kept
        rc, lines = self.run_replay(limit=50)
        self.assertIn(
            str(late),
            [
                json.loads(line).get("root")
                for line in lines
                if "file" in json.loads(line)
            ],
        )  # a fresh walk includes it

    def test_after_round_trip_across_pages_with_producer_advance(self):  # D10-R1
        self.rows([(i, "a.planner", "b.implementer", "—") for i in range(1, 5)])
        self.seed("lane/r4.md", 4)
        rc, lines = self.run_replay(limit=1, after="lane/r1.md")
        self.assertEqual(rc, 0)
        self.assertEqual(
            [json.loads(line)["file"] for line in lines[:-1]], ["lane/r2.md"]
        )
        token = json.loads(lines[-1])["continue"]
        frozen = json.loads(base64.b64decode(token))
        self.assertEqual(
            (frozen["floors"][0]["floor_file"], frozen["floors"][0]["floor_position"]),
            ("lane/r1.md", 1),
        )  # consistent pair
        self.rows([(i, "a.planner", "b.implementer", "—") for i in range(1, 7)])
        self.store.update(
            lambda n: n["progress"].__setitem__(
                str(self.root), {"file": "lane/r6.md", "position": 6}
            )
        )  # producer advanced
        rc, lines = self.run_replay(limit=1, after="lane/r1.md", token=token)
        self.assertEqual(rc, 0)
        self.assertEqual(
            [json.loads(line)["file"] for line in lines[:-1]], ["lane/r3.md"]
        )
        token = json.loads(lines[-1])["continue"]
        rc, lines = self.run_replay(limit=1, after="lane/r1.md", token=token)
        self.assertEqual(rc, 0)
        self.assertEqual(
            [json.loads(line)["file"] for line in lines[:-1]], ["lane/r4.md"]
        )
        self.assertEqual(
            json.loads(lines[-1]), {"done": True}
        )  # r5, r6 never emitted: upper fixed at r4
        self.assertEqual(
            self.store.load()["progress"][str(self.root)]["file"], "lane/r6.md"
        )
        rc, lines = self.run_replay(limit=50, after="lane/absent.md")
        docs = [json.loads(line) for line in lines]
        self.assertEqual(rc, 3)
        self.assertEqual(
            docs[0], {"error": "cannot-establish-recovery", "root": str(self.root)}
        )
        self.assertEqual(docs[-1], {"done": True})
        self.assertEqual(len(docs), 2)

    def test_unreadable_root_yields_one_error_and_continues(self):  # B6.3
        self.rows([(1, "a.planner", "b.implementer", "—")])
        self.seed("lane/r1.md", 1)
        self.seed(
            "lane/r1.md",
            1,
            root=self.base / "missing" / ".relays" / "v2",
            seat="c.reviewer",
        )  # no INDEX.md there
        rc, lines = self.run_replay(limit=50)
        docs = [json.loads(line) for line in lines]
        self.assertEqual(rc, 3)
        self.assertEqual([d.get("file") for d in docs if "file" in d], ["lane/r1.md"])
        errors = [d for d in docs if "error" in d]
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0]["error"], "cannot-establish-recovery")
        self.assertIn("missing", errors[0]["root"])
        self.assertEqual(docs[-1], {"done": True})

    def test_schedule_a_dropped_b_then_received_c(self):
        self.rows(
            [
                (1, "a.planner", "b.implementer", "—"),
                (2, "a.planner", "b.implementer", "—"),
                (3, "a.planner", "b.implementer", "—"),
            ]
        )
        self.seed(
            "lane/r3.md", 3
        )  # B=r2 dropped by the host, C=r3 received; progress past both
        rc, lines = self.run_replay(limit=50)
        self.assertEqual(rc, 0)
        self.assertIn("lane/r2.md", [json.loads(line).get("file") for line in lines])
        self.assertEqual(json.loads(lines[-1]), {"done": True})
        self.assertEqual(
            self.store.load()["progress"][str(self.root)]["file"], "lane/r3.md"
        )

    def test_schedule_b_dropped_b_then_own_d_refreshes_binding(self):
        self.rows([(1, "a.planner", "b.implementer", "—")])
        (self.root / "lane" / "r1.md").write_text("x\n")
        self.seed("lane/r1.md", 1)  # B=r1 dropped; nothing received yet
        self.rows(
            [
                (1, "a.planner", "b.implementer", "—"),
                (2, "b.implementer", "a.planner", "—"),
            ]
        )
        (self.root / "lane" / "r2.md").write_text("d\n")
        ok, _ = self.rm.bind_from_receipt(
            self.store,
            root=str(self.root),
            receipt_path="lane/r2.md",
            key_seat=None,
            source="hook",
        )  # own D filed → binding refresh
        self.assertTrue(ok)
        self.assertEqual(self.store.load()["anchor"], "lane/r2.md")
        rc, lines = self.run_replay(limit=50)
        self.assertEqual(
            [json.loads(line).get("file") for line in lines[:-1]], ["lane/r1.md"]
        )

    def test_paging_keeps_first_upper_bound_while_producer_advances(self):
        self.rows([(i, "a.planner", "b.implementer", "—") for i in range(1, 4)])
        self.seed("lane/r3.md", 3)
        rc, lines = self.run_replay(limit=2)
        token = json.loads(lines[-1])["continue"]
        self.assertEqual(
            [json.loads(line)["file"] for line in lines[:-1]],
            ["lane/r1.md", "lane/r2.md"],
        )
        self.rows([(i, "a.planner", "b.implementer", "—") for i in range(1, 6)])
        self.store.update(
            lambda n: n["progress"].__setitem__(
                str(self.root), {"file": "lane/r5.md", "position": 5}
            )
        )  # producer advanced
        rc, lines = self.run_replay(limit=2, token=token)
        self.assertEqual(
            [json.loads(line)["file"] for line in lines[:-1]], ["lane/r3.md"]
        )
        self.assertEqual(json.loads(lines[-1]), {"done": True})
        self.assertEqual(
            self.store.load()["progress"][str(self.root)]["file"], "lane/r5.md"
        )

    def test_cannot_establish_recovery(self):
        self.rows([(1, "a.planner", "b.implementer", "—")])
        self.seed("lane/r1.md", 1, floor={"file": "lane/gone.md", "position": 7})
        rc, lines = self.run_replay(limit=50)
        self.assertEqual(
            (rc, json.loads(lines[0])),
            (3, {"error": "cannot-establish-recovery", "root": str(self.root)}),
        )
        self.assertEqual(json.loads(lines[-1]), {"done": True})
        self.store.update(lambda n: n.__setitem__("floors", []))
        self.seed("lane/r1.md", 1)

        def tok(**kw):
            base = {
                "floors": [
                    {
                        "root": str(self.root),
                        "seat": "b.implementer",
                        "floor_file": None,
                        "floor_position": 0,
                        "upper_file": "lane/r1.md",
                        "upper_position": 1,
                    }
                ],
                "index": 0,
                "next_position": 1,
                "failed": False,
            }
            base.update(kw)
            return base64.b64encode(json.dumps(base).encode()).decode()

        malformed = [
            tok(
                floors=[
                    {
                        "root": "/elsewhere",
                        "seat": "b.implementer",
                        "floor_file": None,
                        "floor_position": 0,
                        "upper_file": "lane/r1.md",
                        "upper_position": 1,
                    }
                ]
            ),  # a root this session never bound
            tok(floors=[]),  # D8-R2: empty walk
            tok(index=999),  # D8-R2: impossible index
            tok(index=1),  # index at the end: nothing left to visit is not success
            tok(
                floors=[{"root": str(self.root), "seat": "b.implementer"}]
            ),  # D8-R2: entry missing its bounds at a valid index
            tok(next_position=0),
            tok(failed="no"),
            tok(next_position=999),  # D9-R1: cursor beyond the frozen upper bound
            tok(next_position=2),  # D9-R1: cursor beyond upper (upper is r1)
            tok(
                floors=[
                    {
                        "root": str(self.root),
                        "seat": "b.implementer",
                        "floor_file": "lane/r1.md",
                        "floor_position": 1,
                        "upper_file": "lane/r1.md",
                        "upper_position": 1,
                    }
                ],
                next_position=1,
            ),  # cursor at the floor
            tok(
                floors=[
                    {
                        "root": str(self.root),
                        "seat": "b.implementer",
                        "floor_file": "lane/r1.md",
                        "floor_position": 1,
                        "upper_file": "lane/r1.md",
                        "upper_position": 1,
                    }
                ],
                next_position=0,
            ),  # cursor before the floor
            tok(
                floors=[
                    {
                        "root": str(self.root),
                        "seat": "b.implementer",
                        "floor_file": None,
                        "floor_position": True,
                        "upper_file": "lane/r1.md",
                        "upper_position": 1,
                    }
                ]
            ),  # boolean position
            tok(
                floors=[
                    {
                        "root": str(self.root),
                        "seat": "b.implementer",
                        "floor_file": None,
                        "floor_position": 0,
                        "upper_file": "lane/r1.md",
                        "upper_position": -1,
                    }
                ]
            ),  # negative position
            tok(
                floors=[
                    {
                        "root": str(self.root),
                        "seat": "b.implementer",
                        "floor_file": None,
                        "floor_position": 0,
                        "unavailable": "yes",
                    }
                ]
            ),  # truthy non-boolean marker
            tok(
                floors=[
                    {
                        "root": str(self.root),
                        "seat": "b.implementer",
                        "floor_file": None,
                        "floor_position": 4,
                        "upper_file": "lane/r1.md",
                        "upper_position": 1,
                    }
                ]
            ),  # inconsistent sentinel
            tok(
                floors=[
                    {
                        "root": str(self.root),
                        "seat": "b.implementer",
                        "floor_file": "lane/r1.md",
                        "floor_position": 1,
                        "upper_file": None,
                        "upper_position": 0,
                    }
                ],
                next_position=1,
            ),  # upper below floor
        ]
        for bad in malformed:
            rc, lines = self.run_replay(limit=50, token=bad)
            docs = [json.loads(line) for line in lines]
            self.assertEqual(rc, 3, bad)
            self.assertEqual(
                docs[0], {"error": "cannot-establish-recovery", "root": None}
            )
            self.assertEqual(docs[-1], {"done": True})
            self.assertEqual(len(docs), 2)
        rc, lines = self.run_replay(limit=50, token=tok())
        self.assertEqual(rc, 0)
        self.assertEqual(
            json.loads(lines[0])["file"], "lane/r1.md"
        )  # the well-formed token still walks
        self.rows([(i, "a.planner", "b.implementer", "—") for i in range(1, 4)])
        self.store.update(
            lambda n: n["progress"].__setitem__(
                str(self.root), {"file": "lane/r3.md", "position": 3}
            )
        )
        edge = tok(
            floors=[
                {
                    "root": str(self.root),
                    "seat": "b.implementer",
                    "floor_file": None,
                    "floor_position": 0,
                    "upper_file": "lane/r3.md",
                    "upper_position": 3,
                }
            ],
            next_position=3,
        )
        rc, lines = self.run_replay(limit=50, token=edge)
        self.assertEqual(rc, 0)
        self.assertEqual(
            [json.loads(line)["file"] for line in lines[:-1]], ["lane/r3.md"]
        )  # a valid continuation exactly at the boundary row
        gap = tok(
            floors=[
                {
                    "root": str(self.root),
                    "seat": "b.implementer",
                    "floor_file": None,
                    "floor_position": 0,
                    "upper_file": "lane/r3.md",
                    "upper_position": 3,
                }
            ],
            next_position=2,
        )
        self.index.write_text(
            HEADER + row(1, to="b.implementer") + row(3, to="b.implementer")
        )  # a rewritten index: r3 now sits at position 2, not its frozen 3
        rc, lines = self.run_replay(limit=50, token=gap)
        docs = [json.loads(line) for line in lines]
        self.assertEqual(rc, 3)
        self.assertEqual(
            docs,
            [
                {"error": "cannot-establish-recovery", "root": str(self.root)},
                {"done": True},
            ],
        )  # the entry fails as recovery, not as a malformed token
        self.store.update(lambda n: n.__setitem__("floors", []))
        self.rows([(i, "a.planner", "b.implementer", "—") for i in range(1, 5)])
        self.seed("lane/r4.md", 4, floor={"file": "lane/r2.md", "position": 2})
        rc, lines = self.run_replay(limit=1)
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(lines[0])["file"], "lane/r3.md")
        moved = json.loads(lines[-1])["continue"]  # a real emitted token, cursor at r4
        self.index.write_text(
            HEADER
            + row(2, to="b.implementer")
            + row(1, to="b.implementer")
            + row(3, to="b.implementer")
            + row(4, to="b.implementer")
        )  # floor r2 now sits at position 1; upper r4 unchanged
        rc, lines = self.run_replay(limit=50, token=moved)
        docs = [json.loads(line) for line in lines]
        self.assertEqual(rc, 3)
        self.assertEqual(
            docs,
            [
                {"error": "cannot-establish-recovery", "root": str(self.root)},
                {"done": True},
            ],
        )  # the moved floor fails the entry on the continuation page too (D24-R1)


class EnvRestartReplayTests(FollowProcessMixin, TmpEnv):
    """
    The replay half of the D8-R1 witness: a real follower restart with a new seat, then
    the real replay subprocess.
    """

    def test_env_restart_then_replay_recovers_the_new_seats_dropped_row(self):
        self.index.write_text(HEADER)
        p = self.spawn(seat="b.implementer")
        first = self.wait_note(
            lambda n: self.bound(n) and len(n.get("floors", [])) == 1
        )
        old_floor = dict(first["floors"][0])
        write_index(self.index, row(1, to="b.implementer"))
        self.assertEqual(self.read_lines(p, 1)[0]["file"], "lane/r1.md")
        self.wait_note(
            lambda n: n["progress"][str(self.root)].get("file") == "lane/r1.md"
        )
        p.kill()
        p.wait()
        q = self.spawn(seat="c.reviewer")
        self.wait_note(
            lambda n: n.get("seat") == "c.reviewer" and len(n.get("floors", [])) == 2
        )
        write_index(self.index, row(1, to="b.implementer") + row(2, to="c.reviewer"))
        self.assertEqual(self.read_lines(q, 1)[0]["file"], "lane/r2.md")
        self.wait_note(
            lambda n: n["progress"][str(self.root)].get("file") == "lane/r2.md"
        )
        q.kill()
        q.wait()
        write_index(
            self.index,
            row(1, to="b.implementer")
            + row(2, to="c.reviewer")
            + row(3, to="c.reviewer"),
        )
        self.rm.NoteStore("psess").update(
            lambda n: n["progress"].__setitem__(
                str(self.root), {"file": "lane/r3.md", "position": 3}
            )
        )  # r3 checkpointed but dropped by the host
        out = subprocess.run(
            [
                sys.executable,
                str(SCRIPT),
                "replay",
                "--session",
                "psess",
                "--limit",
                "50",
            ],
            capture_output=True,
            text=True,
            env=dict(os.environ),
            timeout=20,
        )
        docs = [json.loads(line) for line in out.stdout.splitlines()]
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(
            [(d["file"], d["to"]) for d in docs if "file" in d],
            [
                ("lane/r1.md", "b.implementer"),
                ("lane/r2.md", "c.reviewer"),
                ("lane/r3.md", "c.reviewer"),
            ],
        )  # X's floor and Y's floor both walked; Y's dropped r3 recovered
        after = self.rm.NoteStore("psess").load()
        self.assertEqual(len(after["floors"]), 2)
        self.assertEqual(after["floors"][0], old_floor)


class CliSmokeTests(TmpEnv):
    def test_help_and_status_run_as_a_script(self):
        p = subprocess.run(
            [sys.executable, str(SCRIPT), "--help"],
            capture_output=True,
            text=True,
            env=dict(os.environ),
        )
        self.assertEqual(p.returncode, 0)
        for mode in (
            "follow",
            "bind",
            "drain",
            "session-start",
            "session-end",
            "status",
            "operator",
            "replay",
        ):
            self.assertIn(mode, p.stdout)
        p = subprocess.run(
            [sys.executable, str(SCRIPT), "status", "--session", "smoke"],
            capture_output=True,
            text=True,
            env=dict(os.environ),
        )
        self.assertEqual(p.returncode, 0)
        self.assertTrue(p.stdout.startswith("relay-monitor: not-started"))
        p = subprocess.run(
            [sys.executable, str(SCRIPT), "drain", "--host", "claude-code"],
            input="{}",
            capture_output=True,
            text=True,
            env=dict(os.environ),
        )
        self.assertEqual(json.loads(p.stdout), {})


class BoundedRootCallTests(TmpEnv):
    """Catch unbounded waits, duplicate workers and budget resets using raw barriers."""

    def _probe(self, body):
        import textwrap
        bootstrap = '''import importlib.util, sys, threading, time, unittest, errno, hashlib, json, pathlib
spec = importlib.util.spec_from_file_location("budget_probe", sys.argv[1])
m = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = m
spec.loader.exec_module(m)
print("BUDGET_PROBE_IDENTITY " + json.dumps({
    "script": str(pathlib.Path(m.__file__).resolve()),
    "script_sha256": hashlib.sha256(pathlib.Path(m.__file__).read_bytes()).hexdigest(),
    "window": str(pathlib.Path(m.window.__file__).resolve()),
    "window_sha256": hashlib.sha256(pathlib.Path(m.window.__file__).read_bytes()).hexdigest(),
}), flush=True)
t = unittest.TestCase()
release = threading.Event()
entered = threading.Event()
def blocked():
    entered.set()
    release.wait()
    return "late"
def reap():
    release.set()
    for worker in threading.enumerate():
        if worker is not threading.current_thread():
            worker.join(float(sys.argv[2]))
            t.assertFalse(worker.is_alive(), "worker not reaped")
'''
        code = bootstrap + "\ntry:\n" + textwrap.indent(textwrap.dedent(body), "    ") + "\nfinally:\n    reap()\n"
        try:
            result = subprocess.run([sys.executable, "-c", code, str(SCRIPT), str(STARTUP_WAIT_SECONDS)],
                                    capture_output=True, text=True, timeout=10,
                                    env=dict(os.environ))
        except subprocess.TimeoutExpired as exc:
            self.fail(f"blocked past SUPERVISOR_TIMEOUT; stdout={exc.stdout!r}; stderr={exc.stderr!r}")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_stalled_call_reports_and_starts_one_worker(self):
        self._probe('''
            start = time.monotonic()
            result = m.bounded_root_call(blocked)
            t.assertEqual(result.kind, "stalled")
            t.assertTrue(entered.is_set())
            t.assertLess(time.monotonic() - start, 1.25)
            count = threading.active_count()
            start = time.monotonic()
            t.assertEqual(m.bounded_root_call(lambda: t.fail("second worker")).kind, "stalled")
            t.assertLess(time.monotonic() - start, .5)  # half the 1.0 s root budget: a call that waits fails, scheduling has margin
            t.assertEqual(threading.active_count(), count)
            reap()
            t.assertEqual(m.bounded_root_call(lambda: 7).value, 7)
        ''')

    def test_late_result_is_discarded(self):
        self._probe('''
            store = m.NoteStore("late-result")
            before = store.load()
            with m.root_budget(.02):
                result = m.bounded_root_call(blocked)
            t.assertEqual(result.kind, "stalled")
            reap()
            t.assertIsNone(result.value)
            t.assertEqual(store.load(), before)
            t.assertEqual(m.bounded_root_call(lambda: "fresh").value, "fresh")
        ''')

    def test_immediate_stall_consumes_no_budget(self):
        self._probe('''
            from types import SimpleNamespace
            original = m.threading
            starts, callbacks = [], []
            def worker_thread(*args, **kwargs):
                starts.append(1)
                return threading.Thread(*args, **kwargs)
            m.threading = SimpleNamespace(Thread=worker_thread, Event=threading.Event)
            try:
                with m.root_budget(.02):
                    t.assertEqual(m.bounded_root_call(blocked).kind, "stalled")
                t.assertTrue(entered.is_set())
                with m.root_budget() as budget:
                    before = budget.remaining()
                    t.assertEqual(m.bounded_root_call(lambda: callbacks.append(1)).kind, "stalled")
                    t.assertEqual(budget.remaining(), before, "immediate_stall_balance")
                    t.assertEqual(starts, [1])
                    t.assertEqual(callbacks, [])
            finally:
                m.threading = original
                reap()
        ''')

    def _accounting_probe(self, scenario):
        self._probe("scenario = " + repr(scenario) + "\n" + '''
from types import SimpleNamespace
clock = SimpleNamespace(now=16.0)
states, workers, timeouts = [], [], []
original_time, original_threading = m.time, m.threading
schedule = [(0.125, False, None)] if scenario == "cap" else [(0.125, True, 0.25)]
if scenario == "shared":
    schedule += [(0.0, False, None), (0.0, False, None)]

class Completion:
    def __init__(self):
        self.pre_wait, self.complete, self.caller_wait = schedule[len(states)]
        self.done = threading.Event()
        self.entered = threading.Event()
        self.release = threading.Event()
        self.callbacks = 0
        states.append(self)

    def is_set(self):
        return self.done.is_set()

    def set(self):
        self.done.set()

    def wait(self, timeout):
        timeouts.append(timeout)
        if self.complete:
            self.release.set()
            finished = self.done.wait(2)
            t.assertTrue(finished, "actual worker did not complete")
            clock.now += self.caller_wait
        else:
            finished = self.done.wait(0)
            t.assertFalse(finished, "incomplete worker escaped its barrier")
            clock.now += timeout
        return finished

class Worker:
    def __init__(self, **kwargs):
        self.state = states[-1]
        self.thread = threading.Thread(**kwargs)
        workers.append(self.thread)

    def start(self):
        self.thread.start()
        t.assertTrue(self.state.entered.wait(2), "worker did not enter callback")
        # Advance before the caller samples started_wait, never the real clock.
        clock.now += self.state.pre_wait

def callback():
    state = states[-1]
    state.callbacks += 1
    state.entered.set()
    if not state.release.wait(2):
        raise AssertionError("callback release timed out")
    return "actual-value"

def release_workers():
    for state in states:
        state.release.set()
    for worker in workers:
        worker.join(float(sys.argv[2]))
        t.assertFalse(worker.is_alive(), "controlled worker not reaped")

m.time = SimpleNamespace(monotonic=lambda: clock.now)
m.threading = SimpleNamespace(Event=Completion, Thread=Worker)
try:
    t.assertIsNone(m.current_budget())
    with m.root_budget(1.0, cap=16.5 if scenario == "cap" else None) as budget:
        t.assertIs(m.current_budget(), budget)
        t.assertEqual(budget.remaining(), 1.0)
        result = m.bounded_root_call(callback)
        if scenario == "cap":
            t.assertEqual(timeouts, [0.375], "absolute_deadline_timeout")
            t.assertEqual(result.kind, "stalled")
            t.assertIsNone(result.value)
            t.assertEqual(budget.remaining(), 0.625)
            t.assertFalse(states[0].is_set())
        else:
            t.assertEqual((result.kind, result.value), ("ok", "actual-value"))
            t.assertEqual(budget.remaining(), 0.75,
                          "shared_scope_balance" if scenario == "shared" else "caller_wait_balance")
            t.assertEqual(timeouts, [0.875], "completed_deadline_timeout")
            t.assertTrue(states[0].is_set())
        t.assertEqual(len(workers), 1)
        t.assertEqual([state.callbacks for state in states], [1])
        if scenario == "shared":
            result = m.bounded_root_call(callback)
            t.assertEqual(timeouts, [0.875, 0.75], "shared_scope_timeout")
            t.assertEqual(result.kind, "stalled")
            t.assertIsNone(result.value)
            t.assertEqual(budget.remaining(), 0.0, "exhausted_scope_balance")
            t.assertFalse(states[1].is_set())
            t.assertEqual(m.bounded_root_call(lambda: t.fail("spent callback")).kind, "stalled")
            t.assertEqual(len(workers), 2, "spent scope started another worker")
            t.assertEqual(timeouts, [0.875, 0.75])
            t.assertEqual([state.callbacks for state in states], [1, 1])
    t.assertIsNone(m.current_budget())
    if scenario == "shared":
        release_workers()
        with m.root_budget(1.0) as fresh:
            t.assertEqual(fresh.remaining(), 1.0)
            result = m.bounded_root_call(callback)
            t.assertEqual(timeouts, [0.875, 0.75, 1.0], "fresh_scope_timeout")
            t.assertEqual(result.kind, "stalled")
            t.assertEqual(fresh.remaining(), 0.0)
            t.assertEqual(len(workers), 3)
            t.assertEqual([state.callbacks for state in states], [1, 1, 1])
        t.assertIsNone(m.current_budget())
finally:
    try:
        release_workers()
    finally:
        m.time, m.threading = original_time, original_threading
''')

    def test_completed_call_debits_only_caller_wait(self):
        self._accounting_probe("completed")

    def test_scoped_remainder_and_fresh_scope_are_distinct(self):
        self._accounting_probe("shared")

    def test_pre_worker_deadline_remains_absolute(self):
        self._accounting_probe("cap")

    def test_spent_budget_returns_stalled_without_a_thread(self):
        self._probe('''
            with m.root_budget(0):
                count = threading.active_count()
                t.assertEqual(m.bounded_root_call(lambda: t.fail("started")).kind, "stalled")
                t.assertEqual(threading.active_count(), count)
        ''')

    def test_cap_bounds_the_deadline(self):
        self._probe('''
            start = time.monotonic()
            with m.root_budget(cap=start + .2):
                t.assertEqual(m.bounded_root_call(blocked).kind, "stalled")
            t.assertLess(time.monotonic() - start, .45)
        ''')

    def test_failed_carries_errno_name(self):
        self._probe('''
            def denied(): raise PermissionError(errno.EACCES, "denied")
            def invalid(): raise ValueError("invalid")
            for fn, detail in [(denied, "EACCES"), (invalid, "ValueError")]:
                result = m.bounded_root_call(fn)
                t.assertEqual((result.kind, result.detail), ("failed", detail))
        ''')

    def test_scoped_budget_is_shared_across_calls(self):
        self._probe('''
            with m.root_budget():
                t.assertEqual(m.bounded_root_call(lambda: threading.Event().wait(.6)).kind, "ok")
                start = time.monotonic()
                t.assertEqual(m.bounded_root_call(blocked).kind, "stalled")
                t.assertLess(time.monotonic() - start, .55)
            reap()
            release.clear()
            start = time.monotonic()
            with m.root_budget():
                t.assertEqual(m.bounded_root_call(blocked).kind, "stalled")
            t.assertGreaterEqual(time.monotonic() - start, .95)
        ''')

    def test_nested_scope_reuses_outer_budget(self):
        self._probe('''
            with m.root_budget() as outer:
                outer.spend(.8)
                with m.root_budget() as inner:
                    t.assertIs(inner, outer)
                    t.assertLessEqual(inner.remaining(), .2)
            for outer_cap, inner_cap in [(1, .1), (.1, 1)]:
                start = time.monotonic()
                release.clear()
                with m.root_budget(cap=start + outer_cap):
                    with m.root_budget(cap=start + inner_cap):
                        t.assertEqual(m.bounded_root_call(blocked).kind, "stalled")
                t.assertLess(time.monotonic() - start, .25)
                reap()
        ''')

    def test_scope_resets_on_normal_and_exceptional_exit(self):
        self._probe('''
            t.assertIsNone(m.current_budget())
            with m.root_budget() as outer:
                for throw in [False, True]:
                    try:
                        with m.use_budget(m.RootBudget(.2)):
                            t.assertIsNot(m.current_budget(), outer)
                            if throw: raise ValueError("scope")
                    except ValueError: pass
                    t.assertIs(m.current_budget(), outer)
            t.assertIsNone(m.current_budget())
            try:
                with m.root_budget(): raise ValueError("outer")
            except ValueError: pass
            t.assertIsNone(m.current_budget())
        ''')

    def test_use_budget_reactivates_a_retained_budget(self):
        self._probe('''
            a, b = m.RootBudget(), m.RootBudget()
            with m.use_budget(a):
                t.assertEqual(m.bounded_root_call(lambda: threading.Event().wait(.3)).kind, "ok")
                remaining = a.remaining()
            with m.use_budget(b):
                t.assertEqual(b.remaining(), 1)
                b.spend(.1)
            with m.use_budget(a):
                t.assertEqual(m.current_budget().remaining(), remaining)
            t.assertAlmostEqual(b.remaining(), .9)
        ''')

    def test_no_scope_gives_one_call_budget(self):
        self._probe('''
            t.assertIsNone(m.current_budget())
            start = time.monotonic()
            t.assertEqual(m.bounded_root_call(blocked).kind, "stalled")
            t.assertLess(time.monotonic() - start, 1.25)
            t.assertIsNone(m.current_budget())
        ''')


class ExitRecordTests(FollowProcessMixin, TmpEnv):
    """Exit durability, legacy interoperation, and follower-only recovery."""

    def setUp(self):
        super().setUp()
        self.store = self.rm.NoteStore("psess")
        write_index(self.index, "")
        self.store.update(lambda n: n.update(
            seat="b.implementer", root=str(self.root), binding_source="hook",
            progress={str(self.root): {"file": None, "position": 0}}))

    def _status(self):
        with mock.patch.object(self.rm, "check_identity", return_value=("ok", {}, {})):
            return self.rm.status_line(self.store, None)

    def _seed_exit(self, reason="follower-error"):
        # A persisted B7 record is a fixture, not a call to the helper under test.
        record = dict(reason=reason, detail="ValueError", at="20261015-000000", instance="b7")
        self.store.update(lambda n: n.update(exit=record, reason=reason, leader=None, phase="unavailable"))
        return record

    def _legacy_exit(self):
        self.store.update(lambda n: n.update(phase="unavailable", reason="transport-failed", leader=None))

    def _child_error(self, lock_failure=False):
        # Inject at the raw signature boundary, after follower leader setup.
        code = f'''
import importlib.util, sys, os, subprocess
from types import SimpleNamespace
spec = importlib.util.spec_from_file_location("relay_monitor", {str(SCRIPT)!r})
m = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = m
spec.loader.exec_module(m)
holder = None
def fail(path):
    global holder
    if {lock_failure!r}:
        holder = subprocess.Popen([sys.executable, "-c", "import fcntl,sys; f=open(sys.argv[1],'a'); fcntl.flock(f,fcntl.LOCK_EX); print('ready',flush=True); sys.stdin.read()", str(m.NoteStore('psess').path.parent / 'psess.state')], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        assert holder.stdout.readline() == b'ready\\n'
    raise ValueError("original-loop-error")
m.index_signature = fail
try:
    m.follow(SimpleNamespace(session="psess", host="claude-code", root=None, anchor=None, plugin_root=None))
finally:
    if holder:
        holder.communicate(timeout={STARTUP_WAIT_SECONDS!r})
'''
        return subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=10)

    def test_recorded_exit_is_shown_and_cleared(self):
        p = self.spawn()
        self.wait_note(lambda n: n.get("phase") == "following")
        p.stdout.close()
        write_index(self.index, row(1, to="b.implementer"))
        p.wait(timeout=10)
        self.assertIn("relay-monitor: unavailable: transport-failed", self._status())
        self.assertEqual(self.store.load()["exit"]["reason"], "transport-failed")
        self.assertIn("Broken pipe", self.store.load()["exit"]["detail"] or "")
        # Empty scan, with established progress, must also clear a prior exit.
        write_index(self.index, "")
        self.store.update(lambda n: n["progress"].update({str(self.root): dict(file=None, position=0)}))
        q = self.spawn()
        self.wait_note(lambda n: n.get("phase") == "following" and not n.get("exit"))
        q.kill()
        q.wait(timeout=10)
        failed = self._child_error()
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn("ValueError: original-loop-error", failed.stderr)
        self.assertEqual(self.store.load()["exit"]["detail"], "ValueError")
        self.assertIn("relay-monitor: unavailable: follower-error", self._status())
        self.spawn()
        self.wait_note(lambda n: n.get("phase") == "following" and not n.get("exit"))
        self.assertIsNone(self.store.load().get("reason"))

    def _drain(self):
        result = subprocess.run([sys.executable, str(SCRIPT), "drain", "--host", "codex", "--session", "psess"], input="{}", text=True, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result

    def test_drain_scan_does_not_hide_or_clear_follower_exit(self):
        for unavailable in (False, True):
            with self.subTest(unavailable=unavailable):
                record = self._seed_exit()
                if unavailable:
                    self.index.unlink()
                self._drain()
                self.assertEqual(self.store.load()["exit"], record)
                self.assertIn("relay-monitor: unavailable: follower-error", self._status())

    def test_last_resort_record_failure_keeps_original(self):
        failed = self._child_error(lock_failure=True)
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn("follower error: ValueError (not recorded:", failed.stderr)
        self.assertIn("ValueError: original-loop-error", failed.stderr)
        self.assertNotIn("raise LockTimeout", failed.stderr)

    def test_legacy_leader_sequence_follows_contract(self):
        self._seed_exit()
        lock = self.rm.WindowLock("sess-psess")
        self.assertTrue(lock.acquire())
        legacy = self.rm.leader_record()
        lock.stamp(legacy["instance"])
        try:
            self.store.update(lambda n: n.update(leader=legacy, phase="following", reason=None))
            self.assertIn("relay-monitor: armed", self._status())
            self.assertNotIn("follower-error", self._status())
            self._legacy_exit()
        finally:
            lock.release()
        self.assertIn("relay-monitor: unavailable: transport-failed", self._status())

    def test_reason_writer_preserves_later_exit(self):
        for writer in ("drain", "operator", "session"):
            with self.subTest(writer=writer):
                self.store = self.rm.NoteStore("operator" if writer == "operator" else "psess")
                write_index(self.index, "")
                self._seed_exit()
                self._legacy_exit()
                if writer == "drain":
                    self.index.unlink()
                    self._drain()
                elif writer == "operator":
                    self.store.update(lambda n: n["progress"].update({str(self.root): dict(file="gone.md", position=9)}))
                    self.rm.operator_scan([str(self.root)], notifier="none")
                else:
                    with mock.patch.object(self.rm, "read_payload", return_value={}), mock.patch.object(self.rm, "decide_host", return_value="host-unknown"), mock.patch.object(self.rm, "check_identity", return_value=("ok", {}, {})), contextlib.redirect_stdout(io.StringIO()):
                        self.rm.session_start(ns(session="psess"))
                self.assertEqual(self.store.load()["exit"], dict(reason="transport-failed", detail=None, at=None, instance=None, inferred=True))
                self.assertIn("relay-monitor: unavailable: transport-failed", self._status())

    def test_legacy_writer_residual_is_pinned(self):
        self._seed_exit()
        self._legacy_exit()
        self.store.update(lambda n: n.update(reason="index-missing"))
        self.assertIn("relay-monitor: unavailable: follower-error", self._status())

    def test_same_reason_exit_keeps_reason(self):
        self._seed_exit("transport-failed")
        self._legacy_exit()
        self.assertIn("relay-monitor: unavailable: transport-failed", self._status())
        self.assertEqual(self.store.load()["exit"]["instance"], "b7")

    def test_uninferred_same_reason_record_is_not_latest_provenance(self):
        self._seed_exit("transport-failed")
        self._legacy_exit()
        self.assertIn("relay-monitor: unavailable: transport-failed", self._status())
        record = self.store.load()["exit"]
        self.assertNotIn("inferred", record)
        self.assertEqual(record["instance"], "b7")
        self.assertNotEqual(record["instance"], "legacy")

    def test_signal_killed_follower_still_not_started(self):
        p = self.spawn()
        self.wait_note(lambda n: n.get("phase") == "following")
        p.kill()
        p.wait(timeout=10)
        self.assertFalse(self.store.load().get("exit"))
        self.assertIn("relay-monitor: not-started", self._status())

    def _bind(self, receipt=False):
        if receipt:
            write_index(self.index, row(1))
            (self.root / "lane" / "r1.md").write_text("relay\n")
        payload = dict(session_id="psess", cwd=str(self.root), hook_event_name="PostToolUse", tool_name="Bash", prompt_id="p", tool_input={"command": f"tools/relay submit d.md --root {self.root}"}, tool_response={"stdout": json.dumps(dict(path="lane/r1.md" if receipt else "lane/missing.md", render_state="rendered", duplicate=False)), "stderr": "", "interrupted": False})
        with mock.patch("sys.stdin", io.StringIO(json.dumps(payload))), contextlib.redirect_stdout(io.StringIO()):
            self.rm.bind(ns())

    def test_legacy_note_loads_in_every_mode(self):
        note = self.store.load()
        for key in ("exit", "reason_detail", "observation_seq", "seq"):
            note.pop(key, None)
        self.store.save(note)
        self._status()
        with mock.patch.object(self.rm, "read_payload", return_value={}), mock.patch.object(self.rm, "check_identity", return_value=("ok", {}, {})), contextlib.redirect_stdout(io.StringIO()):
            self.rm.session_start(ns(session="psess", host="claude-code"))
        self._drain()
        self._bind()
        self.spawn()
        self.wait_note(lambda n: n.get("phase") == "following")

    def test_bind_hook_never_writes_top_level_reason(self):
        for receipt in (False, True):
            self._seed_exit()
            self._legacy_exit()
            before = self.store.load()
            self._bind(receipt)
            after = self.store.load()
            if receipt:
                self.assertEqual(after["anchor"], "lane/r1.md")
            else:
                self.assertIsNotNone(after.get("bind_observation"))
            self.assertEqual(after["reason"], before["reason"])
            self.assertEqual(after["exit"], before["exit"])


class BindOrderTests(TmpEnv):
    def _b7_hook_probe(self,body):
        setup="""
index.write_text(header+one);(root/'lane'/'r1.md').write_text('relay')
store=m.NoteStore('fifo');store.path.unlink(missing_ok=True)
store.update(lambda n:n.update(seat='a.planner',root=str(root),anchor='lane/r1.md',binding_source='hook',binding_gen=1))
payload=dict(session_id='fifo',cwd=str(root),hook_event_name='PostToolUse',tool_input={'command':'tools/relay submit d.md | cat'},tool_response={'stdout':json.dumps(dict(path='lane/r1.md',render_state='rendered',duplicate=False))})
active=None;old_attr=m.attribute_root;old_hint=m.rebind_line
m.discover_root_like_cli=lambda operand,cwd,plugin_root:str(root)
def attribute(*a,**k):
    global active
    active='attribute'
    try: return old_attr(*a,**k)
    finally: active=None
def hint(*a,**k):
    global active
    active='hint'
    try: return old_hint(*a,**k)
    finally: active=None
m.attribute_root=attribute;m.rebind_line=hint
output=io.StringIO()
def invoke():
    sys.stdin=io.StringIO(json.dumps(payload))
    with __import__('contextlib').redirect_stdout(output): rc=m.bind(args())
    t.assertEqual(rc,0)
    return store.load()['bind_observation']
"""
        FifoCallersTests._child(self,setup+body)

    def test_hook_stall_points_return_within_bound(self):
        for stage in ('discovery','lookup','realpath','hint'):
            with self.subTest(stage=stage):
                self._b7_hook_probe(f"""
stage={stage!r};realpath=m.os.path.realpath
if stage=='discovery': m.discover_root_like_cli=lambda operand,cwd,plugin_root:blocked()
def real(path,*a,**k):
    if stage=='realpath' and active=='attribute' and str(path)==str(root): blocked()
    return realpath(path,*a,**k)
def reading(fd,*a,**k):
    if fd in fds and ((stage=='lookup' and active=='attribute') or (stage=='hint' and active=='hint')): blocked()
    return raw_read(fd,*a,**k)
with mock.patch.object(m.os,'open',track_open),mock.patch.object(m.os,'read',reading),mock.patch.object(m.os.path,'realpath',real):
    start=time.monotonic();observation=invoke()
    t.assertLess(time.monotonic()-start,1.5);t.assertTrue(entered.is_set())
if stage=='hint':
    t.assertIn('# rebind: incomplete',json.loads(output.getvalue())['hookSpecificOutput']['additionalContext'])
    t.assertEqual(observation['root_provenance'],'inferred')
else:
    t.assertIsNone(observation['root']);t.assertEqual(observation['root_provenance'],'none')
""")

    def test_hook_budget_is_shared_across_stall_points(self):
        first_case = """
first=True;old_read=m.read_index;durations=[]
def discover(operand,cwd,plugin_root):
    global first
    if first: first=False;threading.Event().wait(.6)
    return str(root)
def reading(fd,*a,**k):
    if fd in fds and active=='hint': blocked()
    return raw_read(fd,*a,**k)
def read(path):
    start=time.monotonic();snap=old_read(path)
    if active=='hint': durations.append(time.monotonic()-start)
    return snap
m.discover_root_like_cli=discover;m.read_index=read
with mock.patch.object(m.os,'open',track_open),mock.patch.object(m.os,'read',reading):
    start=time.monotonic();invoke();t.assertLess(time.monotonic()-start,1.25)
t.assertEqual(len(durations),1);t.assertLess(durations[0],.55);t.assertGreater(durations[0],.2)
t.assertIn('# rebind: incomplete',output.getvalue())
"""
        second_case = """
other=root.parent/'candidate-b';other.mkdir();(other/'INDEX.md').write_text(header+one)
m.discover_root_like_cli=lambda operand,cwd,plugin_root:str(other)
by_fd={};delayed=set();original=m.read_index;results=[]
def opening(path,*a,**k):
    fd=raw_open(path,*a,**k)
    if str(path) in (str(index),str(other/'INDEX.md')): by_fd[fd]=str(path);delayed.discard(fd)
    return fd
def reading(fd,*a,**k):
    if fd in by_fd and fd not in delayed: delayed.add(fd);threading.Event().wait(.6)
    return raw_read(fd,*a,**k)
def read(path):
    snap=original(path);results.append((str(path),snap.error));return snap
m.read_index=read
with mock.patch.object(m.os,'open',opening),mock.patch.object(m.os,'read',reading):
    start=time.monotonic();observation=invoke();t.assertLess(time.monotonic()-start,1.15)
t.assertEqual(len(results),2);t.assertEqual([error for _,error in results],[None,'root-stalled'])
t.assertEqual({path for path,_ in results},{str(index),str(other/'INDEX.md')})
t.assertIsNone(observation['root']);t.assertEqual(observation['root_provenance'],'none')
"""

        for name, body in (("discovery-hint", first_case), ("two-candidates", second_case)):
            with self.subTest(case=name):
                self._b7_hook_probe(body)

    def setUp(self):
        super().setUp()
        write_index(self.index, row(1) + row(2))
        for n in (1, 2):
            (self.root / 'lane' / f'r{n}.md').write_text('relay\n')
        self.store = self.rm.NoteStore('order')
        self.store.update(lambda n: n.update(seat='a.planner', root=str(self.root), anchor='lane/r1.md', binding_source='hook', binding_gen=1))

    def _ready(self, child):
        ready, _, _ = select.select([child.stderr], [], [], 10)
        self.assertTrue(ready, 'child did not reach barrier')
        line = child.stderr.readline()
        if line == b'':
            out, _ = child.communicate(timeout=STARTUP_WAIT_SECONDS)
            self.fail(f'child closed stderr before READY: returncode={child.returncode} stdout={out.decode(errors="replace")[:2000]!r}')
        self.assertEqual(line, b'READY\n')

    def _race(self, stage, change=None, call=None):
        # Child setup is outside the measured interval. Raw root operations are
        # stalled individually; their callers and the real flock remain intact.
        code = f'''
import importlib.util,sys,os,io,json
from types import SimpleNamespace
spec=importlib.util.spec_from_file_location('relay_monitor',{str(SCRIPT)!r})
m=importlib.util.module_from_spec(spec);sys.modules[spec.name]=m;spec.loader.exec_module(m)
root={str(self.root)!r}; stage={stage!r}; active=None; used=False
real_threading = m.threading
class RootThread:
    def __init__(self, *, target, **kwargs): self.target = target
    def start(self): self.target()
class Threading:
    def Thread(self, *args, **kwargs): return RootThread(*args, **kwargs)
    def __getattr__(self, name): return getattr(real_threading, name)
# Root reads run inline and the budget debits nothing, so the barrier does not depend on time.
m.threading = Threading()
m.RootBudget.spend = lambda self, waited: None
old_attr=m.attribute_root; old_hint=m.rebind_line; old_discover=m.discover_root_like_cli; old_lookup=m.receipt_row_lookup; old_real=m.os.path.realpath
def barrier():
    global used
    if not used:
        used=True
        os.write(2,b'READY\\n')
        assert os.read(0,1)==b'x'
def attr(*a,**k):
    global active
    active='attr'
    try:
        if stage=='attr': barrier()
        return old_attr(*a,**k)
    finally: active=None
def hint(*a,**k):
    global active
    active='hint'
    try: return old_hint(*a,**k)
    finally: active=None
def discover(*a,**k):
    if (stage=='discover' and active=='attr') or (stage=='initial' and active is None): barrier()
    return old_discover(*a,**k)
def lookup(*a,**k):
    if (stage=='lookup' and active=='attr') or (stage=='hint' and active=='hint'): barrier()
    return old_lookup(*a,**k)
def real(path,*a,**k):
    if stage=='realpath' and active=='attr' and str(path)==root: barrier()
    return old_real(path,*a,**k)
m.attribute_root=attr;m.rebind_line=hint;m.discover_root_like_cli=discover;m.receipt_row_lookup=lookup;m.os.path.realpath=real
m.now_stamp=lambda:'20261015-000000'
command='tools/relay submit d.md' + (' --root '+root if stage=='initial' else ' | cat')
payload=dict(session_id='order',cwd=root,hook_event_name='PostToolUse',tool_input={{'command':command}},tool_response={{'stdout':json.dumps(dict(path='lane/r1.md',render_state='rendered',duplicate=False))}})
if {call!r}: payload['tool_use_id']={call!r}
sys.stdin=io.StringIO(json.dumps(payload))
m.bind(SimpleNamespace(manual=False,session=None,plugin_root=None,host='auto',root=None,anchor=None))
'''
        probe_code = r'''
import fcntl,os,sys,time,json
f=open(sys.argv[1],'a');os.write(2,b'READY\n');sys.stdin.readline();start=time.monotonic();ok=False
while time.monotonic()-start < 1.0:  # A held lock stays held until the parent's signal.
    try: fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB);ok=True;break
    except BlockingIOError: time.sleep(.001)
print(json.dumps(dict(ok=ok,elapsed=time.monotonic()-start)),flush=True)
'''
        probe = subprocess.Popen([sys.executable, '-c', probe_code, str(self.store._state_path)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        child = None
        try:
            self._ready(probe)
            child = subprocess.Popen([sys.executable, '-c', code], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            self._ready(child)
            signalled = time.monotonic()
            probe_out, probe_err = probe.communicate(b'go\n', timeout=STARTUP_WAIT_SECONDS)  # A held lock stays held until the parent's signal.
            elapsed = time.monotonic() - signalled
            result = json.loads(probe_out)
            self.assertTrue(result['ok'], 'state_lock held across raw root call')
            self.assertLess(elapsed, 2.0)  # A held lock stays held until the parent's signal.
            if change:
                change()
            out, err = child.communicate(b'x', timeout=STARTUP_WAIT_SECONDS)
            self.assertEqual(child.returncode, 0, err.decode())
            return out.decode()
        finally:
            for process in (child, probe):
                if process is None:
                    continue
                if process.poll() is None:
                    try:
                        process.communicate(b'x\n', timeout=STARTUP_WAIT_SECONDS)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.communicate(timeout=STARTUP_WAIT_SECONDS)
                for stream in (process.stdin, process.stdout, process.stderr):
                    if stream and not stream.closed:
                        stream.close()

    def test_bind_hook_stall_points_hold_no_lock(self):
        for stage in ('initial', 'discover', 'lookup', 'realpath', 'hint'):
            with self.subTest(stage=stage):
                self.store.update(lambda n: n.update(bind_observation=None))
                self._race(stage)

    def _change(self, kind):
        if kind == 'manual':
            ok, why = self.rm.bind_from_receipt(self.store, root=str(self.root), receipt_path='lane/r2.md', key_seat=None, source='manual')
            self.assertTrue(ok, why)
        elif kind == 'env':
            self.store.update(lambda n: n.update(root=str(self.base/'another'), binding_source='env'))
        elif kind == 'observation':
            with mock.patch.object(self.rm, 'now_stamp', return_value='20261015-000000'):
                self.store.update(lambda n: self.rm.record_observation(n, reason='unsupported-syntax', receipts=['lane/r2.md'], root=str(self.root), provenance='inferred', call=None))
        elif kind == 'legacy':
            self.store.update(lambda n: n['bind_observation'].pop('seq', None))

    def _reset(self):
        self.store.update(lambda n: n.update(seat='a.planner',root=str(self.root),anchor='lane/r1.md',binding_source='hook',binding_gen=1,bind_observation=None,handled_calls=[]))

    def test_superseded_hint_is_not_emitted(self):
        for kind in ('manual', 'env', 'observation'):
            with self.subTest(kind=kind):
                self._reset()
                self.assertEqual(self._race('hint', lambda: self._change(kind)), '')

    def test_superseded_attribution_is_not_recorded(self):
        for kind in ('manual', 'env'):
            with self.subTest(kind=kind):
                self._reset()
                self.assertEqual(self._race('attr', lambda: self._change(kind), call='a'), '')
                note = self.store.load()
                self.assertIsNone(note.get('bind_observation'))
                self.assertIn('["order","a"]', note['handled_calls'])

    def test_observation_without_seq_suppresses_hint(self):
        self.assertEqual(self._race('hint', lambda: self._change('legacy')), '')

    def test_observation_seq_changes_only_on_replace_or_clear(self):
        args = dict(reason='unsupported-syntax',receipts=['lane/r1.md'],root=str(self.root),provenance='inferred',call=None)
        note = self.store.load()
        initial = note.get('observation_seq', 0)
        self.assertTrue(self.rm.record_observation(note, **args))
        self.assertEqual(note['observation_seq'], initial+1)
        self.assertEqual(note['bind_observation']['seq'], initial+1)
        self.assertFalse(self.rm.record_observation(note, **args))
        self.assertEqual(note['observation_seq'], initial+1)
        args['call']='handled'
        note['handled_calls']=['handled']
        self.assertFalse(self.rm.record_observation(note, **args))
        self.assertEqual(note['observation_seq'], initial+1)
        self.rm.clear_observations(note)
        self.assertEqual(note['observation_seq'], initial+2)
        self.assertIsNone(note['bind_observation'])


class FifoCallersTests(FollowProcessMixin, TmpEnv):
    def _child(self, body):
        import textwrap
        code = f'''
import importlib.util,sys,os,io,json,time,threading,socket,stat
from pathlib import Path
from unittest import TestCase,mock
from types import SimpleNamespace
spec=importlib.util.spec_from_file_location('relay_monitor',{str(SCRIPT)!r})
m=importlib.util.module_from_spec(spec);sys.modules[spec.name]=m;spec.loader.exec_module(m)
t=TestCase();root=Path({str(self.root)!r});index=root/'INDEX.md'
header={HEADER!r};one={row(1, to='b.implementer, operator')!r};two={row(2, to='b.implementer, operator')!r}
release=threading.Event();entered=threading.Event()
def args(**kw):
    values=dict(session='fifo',after=None,token=None,limit=50,host='codex',plugin_root=None,root=None,anchor=None,manual=False,deadline=5.0)
    values.update(kw);return SimpleNamespace(**values)
def blocked():
    entered.set();release.wait();return None
raw_open=os.open;raw_read=os.read;raw_io_open=io.open;fds=set()
def track_open(path,*a,**k):
    fd=raw_open(path,*a,**k)
    if str(path)==str(index): fds.add(fd)
    return fd
def stalled_read(fd,*a,**k):
    if fd in fds: blocked()
    return raw_read(fd,*a,**k)
def stalled_io(path,*a,**k):
    if str(path)==str(index): blocked()
    return raw_io_open(path,*a,**k)
try:
{textwrap.indent(textwrap.dedent(body), '    ')}
finally:
    release.set()
    for worker in threading.enumerate():
        if worker is not threading.current_thread(): worker.join(2)
'''
        try:
            p = subprocess.run([sys.executable, '-c', code], capture_output=True, text=True, timeout=10)
        except subprocess.TimeoutExpired as exc:
            self.fail(f'blocked past SUPERVISOR_TIMEOUT: {exc.stdout!r} {exc.stderr!r}')
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)

    def test_each_unreadable_form_is_a_snapshot_error(self):
        for form, detail in [('rename', 'EACCES'), ('inplace', 'EACCES'), ('directory', 'not-regular-file'), ('fifo', 'not-regular-file'), ('socket', 'ENXIO'), ('utf8', 'not-utf-8'), ('root', 'EACCES'), ('large', 'too-large')]:
            with self.subTest(form=form):
                if self.index.is_dir() and not self.index.is_symlink(): self.index.rmdir()
                else: self.index.unlink(missing_ok=True)
                self._child(f'''
form={form!r};sock=None;expected_detail={detail!r}
index.write_text(header+one)
try:
    if form=='rename':
        replacement=root/'replacement';replacement.write_text(header);replacement.chmod(0);replacement.replace(index)
    elif form=='inplace': index.chmod(0)
    elif form=='directory': index.unlink();index.mkdir()
    elif form=='fifo': index.unlink();os.mkfifo(index)
    elif form=='socket':
        index.unlink();sock=socket.socket(socket.AF_UNIX);os.chdir(root);sock.bind('INDEX.md')
        # Socket-open errno differs by host; obtain the kernel's independent oracle.
        try:
            fd=raw_open(index,os.O_RDONLY|os.O_NONBLOCK|os.O_CLOEXEC)
        except OSError as exc: expected_detail=__import__('errno').errorcode[exc.errno]
        else: os.close(fd);expected_detail='not-regular-file'
    elif form=='utf8': index.write_bytes(b'\\xff')
    elif form=='root': root.chmod(0)
    elif form=='large': index.write_bytes(b'x'*(16*1024*1024+1))
    start=time.monotonic();snap=m.read_index(index)
    t.assertLess(time.monotonic()-start,1.0)
    t.assertEqual(snap.error,'index-unreadable');t.assertEqual(snap.detail,expected_detail)
finally:
    root.chmod(0o700)
    if form in ('rename','inplace'): index.chmod(0o600)
    if sock: sock.close()
    if form=='directory': index.rmdir()
    else: index.unlink(missing_ok=True)
''')

    def test_symlink_to_fifo_or_directory_is_refused(self):
        for form in ('fifo', 'directory', 'regular'):
            with self.subTest(form=form):
                if self.index.is_dir() and not self.index.is_symlink(): self.index.rmdir()
                else: self.index.unlink(missing_ok=True)
                self._child(f'''
index.unlink(missing_ok=True);target=root/'target-{form}'
if {form!r}=='fifo': os.mkfifo(target)
elif {form!r}=='directory': target.mkdir()
else: target.write_text(header+one)
index.symlink_to(target)
start=time.monotonic();snap=m.read_index(index)
t.assertLess(time.monotonic()-start,.5)  # half the 1.0 s root budget: a call that waits fails, scheduling has margin
if {form!r}=='regular': t.assertIsNone(snap.error);t.assertEqual(len(snap.rows),1)
else: t.assertEqual((snap.error,snap.detail),('index-unreadable','not-regular-file'))
index.unlink()
''')

    def test_growth_past_cap_reports_too_large(self):
        self._child('''
index.write_bytes(b'x'*(m.INDEX_MAX_BYTES+2));actual_fstat=os.fstat;requests=[]
def fstat(fd):
    original=actual_fstat(fd)
    return SimpleNamespace(st_mode=original.st_mode,st_size=m.INDEX_MAX_BYTES)
def read(fd,n):
    requests.append(n);return raw_read(fd,n)
with mock.patch.object(m.os,'fstat',fstat),mock.patch.object(m.os,'read',read):
    snap=m.read_index(index)
t.assertEqual((snap.error,snap.detail),('index-unreadable','too-large'))
t.assertTrue(requests);t.assertLessEqual(sum(requests),m.INDEX_MAX_BYTES+1)
''')

    def test_stalled_read_is_root_stalled(self):
        self._child('''
index.write_text(header+one)
with mock.patch.object(m.os,'open',track_open),mock.patch.object(m.os,'read',stalled_read),mock.patch.object(m.io if hasattr(m,'io') else io,'open',stalled_io):
    start=time.monotonic();snap=m.read_index(index)
    t.assertTrue(entered.is_set());t.assertLess(time.monotonic()-start,1.25)
    t.assertEqual((snap.error,snap.detail),('root-stalled','stalled'))
''')

    def test_unavailable_snapshot_keeps_progress_and_frame(self):
        self._child('''
store=m.NoteStore('fifo')
for token in ('index-missing','index-malformed','index-unreadable','root-stalled'):
    store.update(lambda n:n.update(seat='b.implementer',root=str(root),binding_source='hook',anchor='lane/r1.md',progress={str(root):dict(file='lane/r1.md',position=1)},printed={str(root):['lane/r1.md']},frame={'identity':{'leader':'old'},'sent':2}))
    before=store.load();binding=m.resolve_binding(before,{},None)
    snap=m.IndexSnapshot(error=token);snap.detail='diagnostic'
    result=m.deliver_once(store,m.ByteSink(),binding,snap,end=time.monotonic()+2,leader_instance='new')
    after=store.load()
    for key in ('progress','anchor','printed','frame'): t.assertEqual(after[key],before[key])
    t.assertEqual(after['phase'],'unavailable');t.assertEqual(after['reason'],token);t.assertEqual(after.get('reason_detail'),'diagnostic')
    t.assertEqual(result.halted,token)
''')

    def test_fifo_index_never_blocks_any_caller(self):
        # Each short-lived command gets an independent external supervisor.
        for mode in ('status', 'session-start', 'session-end', 'bind-manual', 'bind-hook', 'drain'):
            with self.subTest(mode=mode):
                self.index.unlink(missing_ok=True)
                os.mkfifo(self.index)
                self._child(f'''
store=m.NoteStore('fifo');store.update(lambda n:n.update(identity_cache=None,seat='b.implementer',root=str(root),binding_source='hook',progress={{str(root):dict(file=None,position=0)}},bind_observation=dict(reason='unsupported-syntax',receipts=['lane/r1.md'],root=str(root),root_provenance='command')))
(root/'lane'/'r1.md').write_text('relay')
m.run_relay=lambda *a,**k:({{}},0)
mode={mode!r};start=time.monotonic()
if mode=='status': m.status_line(store,None)
elif mode=='session-start':
    m.read_payload=lambda:{{}};m.session_start(args())
elif mode=='session-end':
    m.read_payload=lambda:{{'session_id':'fifo'}};m.session_end(args(host='codex'))
elif mode=='bind-manual': m.bind(args(manual=True,root=str(root),anchor='lane/r1.md'))
elif mode=='bind-hook':
    sys.stdin=io.StringIO(json.dumps(dict(session_id='fifo',cwd=str(root),hook_event_name='PostToolUse',tool_input={{'command':'tools/relay submit d.md --root '+str(root)}},tool_response={{'stdout':json.dumps(dict(path='lane/r1.md',render_state='rendered',duplicate=False))}})))
    m.bind(args())
else: m.read_payload=lambda:{{}};m.drain(args())
t.assertLess(time.monotonic()-start,1.25)
''')
                self.index.unlink()
        self.index.unlink(missing_ok=True)
        os.mkfifo(self.index)
        # Established cursor exercises recovery without the later startup policy.
        self.rm.NoteStore('psess').update(lambda n:n.update(seat='b.implementer',root=str(self.root),binding_source='hook',progress={str(self.root):dict(file=None,position=0)}))
        # Start-up alone outlasts the 1.25 s budget-plus-slack window, so a clock started at spawn fails here.
        p=self.spawn(extra_env={'ADT_TEST_STARTUP_DELAY':'1.5'})
        # B7's promise is one 1.0 s budget per follower wake plus 0.25 s slack, so the window starts at the
        # follower's own leader record, written before its first index read, as _b7_spawn does; 9.5 s is that
        # helper's 8 s start-up allowance plus the 1.5 s delay
        self.wait_note(lambda n:(n.get('leader') or {}).get('pid')==p.pid,timeout=STARTUP_WAIT_SECONDS)
        self.wait_note(lambda n:n.get('reason')=='index-unreadable',timeout=1.25)
        time.sleep(self.rm.POLL_INDEX)
        self.assertIsNone(p.poll())
        write_index(self.index,row(1,to='b.implementer'))
        self.assertEqual(len(self.read_lines(p,1,timeout=2)),1)
        self.wait_note(lambda n:n.get('phase')=='following' and not n.get('reason'),timeout=2)

    def test_operator_and_replay_treat_new_tokens_as_unavailable(self):
        setup = '''
other=root.parent/'other';other.mkdir(exist_ok=True);other_index=other/'INDEX.md'
index.write_text(header+one+two);other_index.write_text(header+one+two)
roots=[str(root),str(other)];store=m.NoteStore('fifo');op=m.NoteStore('operator')
store.update(lambda n:n.update(root=str(root),seat='b.implementer',floors=[dict(root=r,seat='b.implementer',file='lane/r1.md',position=1) for r in roots],progress={r:dict(file='lane/r2.md',position=2) for r in roots}))
op.update(lambda n:n.update(progress={r:dict(file='lane/r1.md',position=1) for r in roots}))
original=m.read_index;visits=[];counts={};notifications=[]
m.notify=lambda *a,**k:notifications.append(a)
def run_replay(after=None):
    capture=io.StringIO()
    with __import__('contextlib').redirect_stdout(capture): rc=m.replay(args(after=after))
    return rc,[json.loads(line) for line in capture.getvalue().splitlines()]
'''
        for token in ('index-unreadable', 'root-stalled'):
            for site in ('capture', 'page', 'after', 'operator'):
                with self.subTest(variant='prompt', token=token, site=site):
                    self._child(setup+f'''
site={site!r}
def read(path):
    visits.append(str(path));counts[str(path)]=counts.get(str(path),0)+1
    if path==index and (site!='page' or counts[str(path)]==2): return m.IndexSnapshot(error={token!r})
    return original(path)
m.read_index=read;before=store.path.read_bytes()
if site=='operator':
    with __import__('contextlib').redirect_stdout(io.StringIO()): fired=m.operator_scan(roots,notifier='none')
    t.assertEqual(fired,1);t.assertEqual(len(notifications),1)
    t.assertEqual(op.load()['progress'][str(root)]['file'],'lane/r1.md')
    t.assertEqual(op.load()['progress'][str(other)]['file'],'lane/r2.md')
else:
    rc,docs=run_replay('lane/r1.md' if site=='after' else None)
    t.assertEqual(rc,3);errors=[d for d in docs if 'error' in d]
    t.assertEqual(errors,[dict(error='cannot-establish-recovery',root=str(root))]);t.assertEqual(docs[-1],dict(done=True))
    if site=='after': t.assertEqual(len(docs),2);t.assertEqual(visits,[str(index)])
    else: t.assertEqual([(d['root'],d['file']) for d in docs if 'file' in d],[(str(other),'lane/r2.md')])
    t.assertEqual(store.path.read_bytes(),before)
''')
        for mode in ('operator', 'stored', 'after'):
            with self.subTest(variant='held-released', mode=mode):
                self._child(setup+f'''
mode={mode!r};thread_counts=[]
def read(path):
    visits.append(str(path));thread_counts.append(threading.active_count())
    return original(path)
m.read_index=read;before=store.path.read_bytes();op_before=op.path.read_bytes()
with mock.patch.object(m.os,'open',track_open),mock.patch.object(m.os,'read',stalled_read),mock.patch.object(io,'open',stalled_io):
    start=time.monotonic()
    if mode=='operator':
        with __import__('contextlib').redirect_stdout(io.StringIO()): fired=m.operator_scan(roots,notifier='none')
        t.assertEqual(fired,0);t.assertEqual(notifications,[]);t.assertEqual(op.path.read_bytes(),op_before)
    else:
        rc,docs=run_replay('lane/r1.md' if mode=='after' else None)
        t.assertEqual(rc,3);t.assertEqual([d['root'] for d in docs if 'error' in d],[str(root)] if mode=='after' else roots)
        t.assertEqual(docs[-1],dict(done=True));t.assertEqual(store.path.read_bytes(),before)
        if mode=='after': t.assertEqual(visits,[str(index)])
    t.assertLess(time.monotonic()-start,1.3);t.assertTrue(entered.is_set())
    t.assertLessEqual(max(thread_counts),thread_counts[0]+1)
    release.set()
    t.assertTrue(m._root_pending[0].wait(1))
# A new operation after observed completion has a new budget and free slot.
if mode=='operator':
    with __import__('contextlib').redirect_stdout(io.StringIO()): fired=m.operator_scan(roots,notifier='none')
    t.assertEqual(fired,2);t.assertEqual(len(notifications),2)
else:
    rc,docs=run_replay('lane/r1.md' if mode=='after' else None)
    t.assertEqual(rc,0);t.assertEqual([d['root'] for d in docs if 'file' in d],[str(root)] if mode=='after' else roots)
''')

    def test_replay_budget_is_retained_per_root(self):
        for delay in (0.6, 0.0):
            with self.subTest(capture_delay=delay):
                self._child(f'''
other=root.parent/'other';other.mkdir(exist_ok=True);other_index=other/'INDEX.md'
index.write_text(header+one+two);other_index.write_text(header+one+two)
roots=[str(root),str(other)];store=m.NoteStore('fifo')
store.update(lambda n:n.update(root=str(root),seat='b.implementer',floors=[dict(root=r,seat='b.implementer',file='lane/r1.md',position=1) for r in roots],progress={{r:dict(file='lane/r2.md',position=2) for r in roots}}))
original=m.read_index;counts={{}};durations=[];seen=[];budgets={{}}
def read(path):
    key=str(path.parent);counts[key]=counts.get(key,0)+1
    budget=m.current_budget();t.assertIsNotNone(budget)
    if counts[key]==1:
        budgets[key]=budget;t.assertGreater(budget.remaining(),.9)
    else: t.assertIs(budget,budgets[key])
    seen.append((key,counts[key]))
    if path==index and counts[key]==1:
        # Account real waiting through the production primitive.
        result=m.bounded_root_call(lambda:threading.Event().wait({delay!r}))
        t.assertEqual(result.kind,'ok')
    if path==index and counts[key]==2:
        start=time.monotonic();result=m.bounded_root_call(blocked);durations.append(time.monotonic()-start)
        t.assertEqual(result.kind,'stalled')
        release.set();t.assertTrue(m._root_pending[0].wait(1))
        return m.IndexSnapshot(error='root-stalled')
    return original(path)
m.read_index=read
capture=io.StringIO()
with __import__('contextlib').redirect_stdout(capture): rc=m.replay(args())
t.assertEqual(rc,3);t.assertEqual(seen,[(str(root),1),(str(other),1),(str(root),2),(str(other),2)])
t.assertGreater(durations[0],(1-{delay!r})-.15);t.assertLess(durations[0],(1-{delay!r})+.15)
t.assertIsNot(budgets[str(root)],budgets[str(other)])
t.assertGreater(budgets[str(other)].remaining(),.9)
docs=[json.loads(line) for line in capture.getvalue().splitlines()]
t.assertEqual([d['root'] for d in docs if 'file' in d],[str(other)])
''')

class PanelFoldTests(TmpEnv):
    """Regression witnesses for the PR #33 panel's six bounded folds."""

    def test_failed_discovery_and_path_check_propagate(self):
        # A fault at an earlier discovery must not mask the attribution sites.
        for site in ('manual-discovery', 'manual-path', 'hook-discovery',
                     'hook-path', 'command-attribution', 'inferred-attribution'):
            with self.subTest(site=site):
                write_index(self.index, row(1))
                (self.root / 'lane/r1.md').write_text('relay')
                marker = self.base / 'fault-reached'
                marker.unlink(missing_ok=True)
                store = self.rm.NoteStore('panel')
                before = {k: store.load().get(k) for k in ('bind_observation', 'observation_seq', 'reason')}
                code = f'''
import importlib.util,sys,json,io
from pathlib import Path
spec=importlib.util.spec_from_file_location('panel_monitor',{str(SCRIPT)!r})
m=importlib.util.module_from_spec(spec);sys.modules[spec.name]=m;spec.loader.exec_module(m)
{INLINE_ROOT_READS_SOURCE}
site={site!r};root={str(self.root)!r};marker=Path({str(marker)!r})
def fail(*a,**k):
    marker.write_text(site)
    raise RuntimeError('panel escaped fault')
manual=site.startswith('manual')
if site.endswith('path'):
    m.discover_root_like_cli=lambda *a,**k:root
    m.path_under_root=fail
else:
    m.discover_root_like_cli=fail
command='tools/relay submit d.md --root '+root
if site.endswith('attribution'):
    # A named submit in a pipeline is a near miss: no initial discovery.
    command=('tools/relay submit d.md --root '+root if site=='command-attribution' else 'tools/relay submit d.md')+' | cat'
payload=dict(session_id='panel',cwd=root,hook_event_name='PostToolUse',tool_input=dict(command=command),tool_response=dict(stdout=json.dumps(dict(path='lane/r1.md',render_state='rendered',duplicate=False))))
sys.stdin=io.StringIO(json.dumps(payload))
argv=['bind','--session','panel']+(['--manual','--root',root,'--anchor','lane/r1.md'] if manual else [])
raise SystemExit(m.main(argv))
'''
                result = subprocess.run([sys.executable, '-c', code], capture_output=True, text=True, timeout=10)
                self.assertTrue(marker.exists(), result.stdout + result.stderr)
                self.assertEqual(marker.read_text(), site)
                if site.startswith('manual'):
                    self.assertEqual(result.returncode, 1, result.stderr)
                    self.assertIn('RuntimeError: panel escaped fault', result.stderr)
                    self.assertNotIn('refused', result.stderr)
                else:
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stdout, '')
                    self.assertEqual({k: store.load().get(k) for k in before}, before)

    def test_unsearchable_root_bind_names_index_unreadable(self):
        for form in ('mode', 'file', 'absent-receipt', 'removed-receipt'):
            with self.subTest(form=form):
                write_index(self.index, row(1))
                receipt = self.root / 'lane/r1.md'
                receipt.write_text('relay')
                backup = self.root.with_name('saved-root')
                anchor = 'lane/r1.md'
                try:
                    if form == 'mode': self.root.chmod(0)
                    elif form == 'file':
                        self.root.rename(backup)
                        self.root.write_text('not a directory')
                    elif form == 'absent-receipt': anchor = 'lane/absent.md'
                    else: receipt.unlink()
                    result = subprocess.run(inline_script_argv('bind', '--manual', '--session', 'panel', '--root', str(self.root), '--anchor', anchor), capture_output=True, text=True, timeout=10)
                finally:
                    if form == 'mode': self.root.chmod(0o700)
                    elif form == 'file':
                        self.root.unlink()
                        backup.rename(self.root)
                self.assertEqual(result.returncode, 1, result.stderr)
                token = 'index-unreadable' if form in ('mode', 'file') else 'receipt-mismatch'
                self.assertEqual(result.stderr, 'relay-monitor: manual bind refused: '+token+'\n')
                self.assertEqual(result.stdout, '')
                self.assertIsNone(self.rm.NoteStore('panel').load().get('seat'))

    def test_operator_budget_is_per_root(self):
        # Sharing A's budget with B loses B's notification or shortens its wait.
        for stalled in (False, True):
            with self.subTest(stalled=stalled):
                FifoCallersTests._child(self, f'''
stalled={stalled!r}
other=root/'other';other.mkdir(exist_ok=True)
index.write_text(header+one);(other/'INDEX.md').write_text(header+two)
store=m.NoteStore('operator')
store.update(lambda n:n.update(progress={{str(root):dict(file=None,position=0),str(other):dict(file=None,position=0)}}))
original=m.os.read;raw=m.os.open;paths={{}};timers=[];seen=[];notified=[];measure=[]
def opened(path,*a,**k):
    fd=raw(path,*a,**k)
    if str(path) in (str(index),str(other/'INDEX.md')): paths[fd]=str(path)
    return fd
def delayed(fd,*a,**k):
    path=paths.pop(fd,None)
    if path:
        seen.append(path)
        if path==str(other/'INDEX.md') and stalled: release.wait()
        else:
            gate=threading.Event();timer=threading.Timer(0.6 if path==str(index) else 0.5,gate.set)
            timers.append(timer);timer.start();gate.wait()
    return original(fd,*a,**k)
read_index=m.read_index
def measured(path):
    start=time.monotonic();snap=read_index(path)
    measure.append((str(path),time.monotonic()-start,snap.error));return snap
try:
    with mock.patch.object(m.os,'open',opened),mock.patch.object(m.os,'read',delayed),mock.patch.object(m,'read_index',measured),mock.patch.object(m,'notify',side_effect=lambda title,text,notifier:notified.append(text)):
        m.operator_scan([str(root),str(other)],notifier='none')
    t.assertEqual(seen,[str(index),str(other/'INDEX.md')])
    if stalled:
        t.assertEqual(len(notified),1)
        t.assertEqual(measure[1][2],'root-stalled')
        t.assertGreaterEqual(measure[1][1],0.85)
        t.assertLess(measure[1][1],1.5)
        t.assertEqual(store.load()['progress'][str(other)],dict(file=None,position=0))
    else:
        t.assertEqual(len(notified),2)
        t.assertIn('lane/r1.md',notified[0]);t.assertIn('lane/r2.md',notified[1])
finally:
    release.set()
    for timer in timers: timer.join(2)
''')

    def test_healthy_drain_scan_clears_index_reason(self):
        for delivering in (False, True):
            for recorded_exit in (False, True):
                with self.subTest(delivering=delivering, recorded_exit=recorded_exit):
                    FifoCallersTests._child(self, INLINE_ROOT_READS_SOURCE + f'''
delivering={delivering!r};recorded_exit={recorded_exit!r}
store=m.NoteStore('fifo')
record=dict(reason='follower-error',detail='ValueError',at='20261015-000000',instance='old')
store.update(lambda n:n.update(seat='b.implementer',root=str(root),binding_source='hook',phase='following',leader=None,exit=record if recorded_exit else None,reason='follower-error' if recorded_exit else None,progress={{str(root):dict(file=None,position=0)}}))
index.write_bytes(b'\\xff')
with mock.patch('sys.stdin',io.StringIO(json.dumps(dict(session_id='fifo',hook_event_name='Stop')))), (root/'fault-output').open('w+') as out, __import__('contextlib').redirect_stdout(out): m.drain(args())
t.assertEqual(store.load()['reason'],'index-unreadable')
# Two pending rows exercise the drain's one-row early return.
index.write_text(header+(one+two if delivering else ''))
with mock.patch('sys.stdin',io.StringIO(json.dumps(dict(session_id='fifo',hook_event_name='Stop')))), (root/'healthy-output').open('w+') as out, __import__('contextlib').redirect_stdout(out): m.drain(args())
output=(root/'healthy-output').read_text()
note=store.load()
t.assertIsNone(note['reason']);t.assertIsNone(note['reason_detail'])
if delivering: t.assertIn('lane/r1.md',output)
if recorded_exit:
    t.assertEqual(note['exit'],record)
    with mock.patch.object(m,'check_identity',return_value=('ok',{{}},{{}})):
        t.assertIn('unavailable: follower-error',m.status_line(store,None))
else: t.assertIsNone(note['exit'])
''')

    def test_failed_thread_start_leaves_no_outstanding_mark(self):
        FifoCallersTests._child(self, '''
with mock.patch.object(m.threading.Thread,'start',side_effect=RuntimeError('cannot start')):
    with t.assertRaisesRegex(RuntimeError,'cannot start'): m.bounded_root_call(lambda: 'unused')
result=m.bounded_root_call(lambda: 'next call')
t.assertEqual(result.kind,'ok');t.assertEqual(result.value,'next call')
''')


class NewlineCompatibilityTests(TmpEnv):
    """Keep the text-mode reader's measured newline semantics after bounding IO."""

    def test_index_line_endings_match_base(self):
        # Literal answers measured at b8d87eb, independent of the new decoder.
        complete = HEADER + row(1)
        cases = [
            ('LF', complete, None, ['lane/r1.md'], False),
            ('CRLF', complete.replace('\n', '\r\n'), None, ['lane/r1.md'], False),
            ('CR', complete.replace('\n', '\r'), None, ['lane/r1.md'], False),
            ('LF-header-CRLF-row', HEADER + row(1).replace('\n', '\r\n'), None, ['lane/r1.md'], False),
            ('CRLF-header-LF-row', HEADER.replace('\n', '\r\n') + row(1), None, ['lane/r1.md'], False),
            ('partial-tail-LF', complete + row(2).rstrip('\n'), None, ['lane/r1.md'], True),
            ('partial-tail-lone-CR', complete + row(2).rstrip('\n') + '\r', None, ['lane/r1.md', 'lane/r2.md'], False),
            ('partial-tail-CRLF', (complete + row(2).rstrip('\n')).replace('\n', '\r\n'), None, ['lane/r1.md'], True),
            ('CR-inside-cell', HEADER + row(1, file='lane/r\r1.md'), 'index-malformed-row:1', [], False),
        ]
        for name, text, error, files, partial in cases:
            with self.subTest(case=name):
                self.index.write_bytes(text.encode('utf-8'))
                snap = self.rm.read_index(self.index)
                self.assertEqual((snap.error, [r.cells['file'] for r in snap.rows], snap.partial_tail),
                                 (error, files, partial))
        # Normalizing first would shrink this below the cap and lose the refusal.
        for name, raw, detail in [
            ('raw-cap', b'\r\n' * (self.rm.INDEX_MAX_BYTES // 2) + b'\r', 'too-large'),
            ('strict-utf8', complete.replace('\n', '\r\n').encode() + b'\xff\r\n', 'not-utf-8'),
        ]:
            with self.subTest(control=name):
                self.index.write_bytes(raw)
                snap = self.rm.read_index(self.index)
                self.assertEqual((snap.error, snap.detail), ('index-unreadable', detail))

    def test_crlf_and_cr_index_bind_and_deliver(self):
        for label, ending in [('CRLF', '\r\n'), ('CR', '\r')]:
            with self.subTest(ending=label):
                session = 'newline-' + label.lower()
                # The own receipt anchors binding; a separate addressed row is pending.
                text = HEADER + row(1) + row(2, frm='b.implementer', to='a.planner')
                self.index.write_bytes(text.replace('\n', ending).encode())
                (self.root / 'lane/r1.md').write_text('receipt')
                result = subprocess.run(
                    [sys.executable, str(SCRIPT), 'bind', '--manual', '--session', session,
                     '--root', str(self.root), '--anchor', 'lane/r1.md'],
                    capture_output=True, text=True, timeout=10)
                self.assertEqual((result.returncode, result.stdout, result.stderr), (0, '', ''))
                store = self.rm.NoteStore(session)
                self.assertEqual(store.load()['seat'], 'a.planner')
                self.assertEqual(store.load()['progress'][str(self.root)]['file'], 'lane/r1.md')
                for scan in range(2):
                    with tempfile.TemporaryFile(mode='w+') as output:
                        with (
                            mock.patch('sys.stdin', io.StringIO(json.dumps(
                                dict(session_id=session, hook_event_name='Stop')))),
                            contextlib.redirect_stdout(output),
                        ):
                            self.assertEqual(self.rm.drain(ns(session=session, host='codex')), 0)
                        output.seek(0)
                        emitted = output.read()
                    if scan == 0:
                        lines = emitted.splitlines()
                        self.assertEqual(len(lines), 1, emitted)
                        document = json.loads(lines[0])
                        self.assertEqual(document['decision'], 'block')
                        self.assertEqual(json.loads(document['reason'].split('\n', 1)[1])['file'], 'lane/r2.md')
                    else:
                        self.assertEqual(json.loads(emitted), {})
                    note = store.load()
                    self.assertEqual(note['phase'], 'following')
                    self.assertEqual(note['progress'][str(self.root)], dict(file='lane/r2.md', position=2))


class DropTests(TmpEnv):
    def setUp(self):
        super().setUp()
        import pending_ends
        import window_record
        self.pending_ends, self.records = pending_ends, window_record
        self.home = pathlib.Path.home()
        self.claude = self.rm.window.Window("claude-code", "cc-test-window", 1, None, None, "test")
        self.key = self.home / "keys" / "the seat.key"
        self.key.parent.mkdir(parents=True)
        self.key.write_text("adt-seat-key-v1 12345678-abcd-1234-abcd-123456789abc " + "a" * 43 + "\n")
        self.key.chmod(0o600)
        self.calls = []
        self.refuse = False
        self.hang = False

        class Refused(Exception):
            pass

        class Unavailable(Exception):
            pass

        self.unavailable = Unavailable
        fixture = self

        class Client:
            @classmethod
            def open(cls, ready, *, deadline):
                fixture.trace("open", {"path": ready}, deadline)
                if fixture.refuse:
                    raise Unavailable()
                return cls()

            def call(self, operation, payload, *, deadline):
                fixture.trace(operation, payload, deadline)
                if operation == "session.end" and fixture.hang:
                    threading.Event().wait(max(0, deadline - time.monotonic()))
                    raise Unavailable()
                return {"session_id": payload["session_id"]}

            def close(self):
                pass

        self.api = types.SimpleNamespace(
            ApiClient=Client, LocalRefusal=Refused, EndpointUnavailable=Unavailable,
            ApiErrorValue=type("ApiErrorValue", (), {}),
            read_ready_file=lambda ready: ready,
            read_key_file=lambda _: types.SimpleNamespace(key_id="fake-id", key_secret="test-only"),
        )
        self.enterContext(mock.patch.object(self.rm, "_session_api", return_value=self.api, create=True))
        self.enterContext(mock.patch.object(self.rm, "follow_window", return_value=self.claude))
        self.enterContext(mock.patch.object(self.rm, "status_line", return_value="relay-monitor: test"))

    def pending(self):
        return self.pending_ends._scan(home=self.home)[0]

    def trace(self, op, args, deadline):
        records = self.pending()
        self.assertEqual(len(records), 1, "must persist exactly one end before any transport")
        self.assertFalse(self.record_read().connected, "disconnect must precede any transport")
        self.assertGreater(deadline, time.monotonic())
        self.calls.append((op, args.copy(), deadline, records[0]))

    def record(self, host="claude-code", connected=True):
        self.window_key = self.claude.key if host == "claude-code" else "cx-codex-thread"
        record = self.records.WindowRecord(
            self.window_key, host, "old-conversation" if host == "claude-code" else "codex-thread",
            "seat-id", "lane.implementer", "project-id", str(self.key),
            "internal-session", 4, str(self.home / "ready.json"), connected, 300)
        self.records.write(record, home=self.home)
        return record

    def record_read(self):
        return self.records.read(self.window_key, home=self.home)

    def hook(self, mode, host, session, source=None):
        args = types.SimpleNamespace(host=host, session=session, plugin_root="/plug")
        payload = {"session_id": session}
        if source is not None:
            payload["source" if mode == "session_start" else "reason"] = source
        out = io.StringIO()
        with mock.patch.object(self.rm, "read_payload", return_value=payload), contextlib.redirect_stdout(out):
            self.assertEqual(getattr(self.rm, mode)(args), 0)
        return out.getvalue()

    def start(self, source, host="claude-code", session="new-conversation"):
        output = self.hook("session_start", host, session, source)
        return json.loads(output)["hookSpecificOutput"]["additionalContext"]

    def assert_end(self, record):
        self.assertEqual([row[0] for row in self.calls], ["open", "session.resume", "session.end"])
        opened, resume, end = self.calls
        self.assertEqual(opened[1]["path"], record.ready_path)
        self.assertEqual(resume[1], dict(key_id="fake-id", key_secret="test-only", session_id=record.session_id))
        self.assertEqual(end[1], dict(resume[1], operation_key=opened[3].operation_key))
        self.assertTrue(opened[3].operation_key)
        self.assertEqual(opened[3].host_session_id, record.host_session_id)
        self.assertEqual(opened[3].generation, record.generation)
        self.assertEqual(self.pending(), [])
        self.assertFalse(self.record_read().connected)
        self.assertEqual(self.record_read().key_path, record.key_path)

    def assert_no_carried_record(self):
        self.assertEqual(list((self.home / ".adt/sessions").glob("*.json")), [])

    def test_drop_clear_and_branch_end_without_record(self):
        for source in ("clear", "fork"):
            with self.subTest(source=source):
                self.calls.clear()
                record = self.record()
                self.assertIn("not connected — ask for your seat name and key", self.start(source))
                self.assert_end(record)
                self.assert_no_carried_record()

    def test_drop_resume_ends_without_carry(self):
        record = self.record()
        self.start("resume")
        self.assert_end(record)
        self.assert_no_carried_record()

    def _entrypoint_window_fixture(self):
        from .window_follow_fixture import fixed_window

        own_pid = os.getpid()
        own = fixed_window(self.rm.window, own_pid)
        sessions = self.home / ".claude" / "sessions"
        sessions.mkdir(parents=True, exist_ok=True)
        (sessions / f"{own_pid}.json").write_text(
            json.dumps({"pid": own_pid, "procStart": own.proc_start_utc}),
        )
        other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        self.addCleanup(other.wait, timeout=5)
        self.addCleanup(other.kill)
        decoy = fixed_window(self.rm.window, other.pid)
        record = self.records.WindowRecord(
            decoy.key, "claude-code", "other-conversation",
            "seat-id", "lane.implementer", "project-id", str(self.home / "no-key"),
            "synthetic-session", 4, str(self.home / "no-endpoint"), True, 300,
        )
        self.records.write(record, home=self.home)
        env = dict(os.environ, ADT_WINDOW_PID=str(other.pid), ADT_WINDOW_START=decoy.proc_start_utc)
        return own.key, other, record, env

    def test_shipped_entrypoint_ignores_obsolete_window_inputs_before_session_start_close(self):
        from dataclasses import replace

        key, _, record, env = self._entrypoint_window_fixture()
        own = replace(record, window_key=key, host_session_id="old-conversation", session_id="old-session")
        self.records.write(own, home=self.home)
        result = subprocess.run(
            [sys.executable, str(SCRIPT), "session-start", "--host", "claude-code", "--session", "psess"],
            input=json.dumps({"source": "clear", "session_id": "psess"}), text=True,
            capture_output=True, env=env, timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.records.read(key, home=self.home), replace(own, connected=False),
                         "SessionStart must end the old session under its own key")
        self.assertEqual(self.records.read(record.window_key, home=self.home), record)
        pending = self.pending()
        self.assertEqual([(item.host_session_id, item.session_id) for item in pending],
                         [(own.host_session_id, own.session_id)])

    def test_shipped_entrypoint_ignores_obsolete_window_inputs_before_window_gone_close(self):
        key, other, record, env = self._entrypoint_window_fixture()
        proc = subprocess.Popen(follow_argv(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
        self.addCleanup(lambda: (proc.kill(), proc.wait(timeout=STARTUP_WAIT_SECONDS), proc.stdout.close(), proc.stderr.close()))
        store = self.rm.NoteStore("psess")
        deadline = time.monotonic() + STARTUP_WAIT_SECONDS
        while not store.load().get("leader") and proc.poll() is None and time.monotonic() < deadline:
            time.sleep(0.05)
        sampled = store.load()
        self.assertIsNotNone(sampled.get("leader"), sampled)
        other.kill()
        other.wait(timeout=STARTUP_WAIT_SECONDS)
        try:
            proc.wait(timeout=0.6)
        except subprocess.TimeoutExpired:
            proc.terminate()
            proc.wait(timeout=STARTUP_WAIT_SECONDS)
        self.assertEqual(self.records.read(record.window_key, home=self.home), record)
        self.assertEqual(self.pending(), [])
        self.assertEqual(sampled.get("window"), key)

    def test_claude_start_does_not_end_the_hooks_current_session(self):
        for source in ("clear", "fork", "resume"):
            with self.subTest(source=source):
                self.calls.clear()
                record = self.record()
                self.start(source, session=record.host_session_id)
                self.assertEqual(self.record_read(), record)
                self.assertEqual(self.calls, [])
                self.assertEqual(self.pending(), [])

    def test_claude_start_without_a_resolved_window_leaves_record_untouched(self):
        unresolved = getattr(self.rm.window, "Unresolved", lambda reason: None)("identity-unreadable")
        for found in (None, unresolved):
            with self.subTest(found=found):
                record = self.record()
                with mock.patch.object(self.rm, "follow_window", return_value=found):
                    self.start("clear")
                self.assertEqual(self.record_read(), record)
                self.assertEqual(self.calls, [])
                self.assertEqual(self.pending(), [])

    def test_drop_uses_the_registry_cause_kind(self):
        with mock.patch.object(sys, "path", [str(HERE.parent.parent), *sys.path]):
            from relay_engine.api_client import ApiErrorValue, _registry_and_digest
            from relay_engine.api_protocol import api_error

        registry, _ = _registry_and_digest()
        for operation, kind, state in (
            ("session.resume", "session_not_current", "deleted"),
            ("session.end", "session_not_current", "deleted"),
            ("session.resume", "key_rejected", "credential-failed"),
            ("session.end", "key_replaced", "credential-failed"),
            ("session.resume", "seat_stood_down", "deleted"),
            ("session.end", "seat_stood_down", "deleted"),
            ("session.end", "runtime_not_ready", "kept"),
            ("session.resume", None, "kept"),
        ):
            with self.subTest(operation=operation, kind=kind):
                self.calls.clear()
                record = self.record()
                if kind is None:
                    result = ApiErrorValue("E_API_AUTH", "auth", {"reason": "session_not_current"}, "")
                else:
                    wire = api_error(registry, kind)
                    result = ApiErrorValue(wire["code"], wire["class"], wire["cause"], wire["remedy"])
                call = self.api.ApiClient.call

                def refuse(client, op, payload, *, deadline):
                    answer = call(client, op, payload, deadline=deadline)
                    return result if op == operation else answer

                with (mock.patch.object(self.api, "ApiErrorValue", ApiErrorValue),
                      mock.patch.object(self.api.ApiClient, "call", refuse)):
                    self.start("clear")
                self.assertFalse(self.record_read().connected)
                self.assertEqual(self.calls[-1][0], operation)
                stamped = self.calls[-1][3]
                expected = [] if state == "deleted" else [dataclasses.replace(
                    stamped, credential_failed=(state == "credential-failed"),
                    next_eligible_ms=stamped.last_attempt_ms + 3600000
                    if state == "credential-failed" else 0)]
                remaining = self.pending()
                # Isolate the next case even if the current state is wrong.
                for pending in remaining:
                    self.assertTrue(self.pending_ends.replace_if(pending, None, home=self.home))
                self.assertEqual(stamped.session_id, record.session_id)
                self.assertEqual(remaining, expected)

    def test_drop_with_engine_down_ends_later(self):
        record = self.record()
        self.refuse = True
        self.start("clear")
        self.assertEqual([c[0] for c in self.calls], ["open"])
        pending, = self.pending()
        self.assertEqual((pending.session_id, pending.ready_path), (record.session_id, record.ready_path))
        self.assertFalse(self.record_read().connected)
        self.refuse = False
        attempts = []
        class Retry:
            def call(self, operation, args, *, deadline):
                attempts.append((operation, args.copy()))
                return {"session_id": args["session_id"]}
            def close(self):
                pass

        # Later service availability is consumed by Task 3's sender; do not run the hook again.
        with mock.patch.object(sys, "path", [str(HERE.parent.parent), *sys.path]):
            report = self.pending_ends.drain_share(open_record=lambda *, deadline: Retry(), ready_path=pending.ready_path,
                                                    home=self.home, share_s=2, clock=time)
        self.assertEqual(report.deleted, 1)
        self.assertEqual([a[0] for a in attempts], ["session.resume", "session.end"])
        self.assertEqual(attempts[1][1]["operation_key"], pending.operation_key)
        self.assertEqual(self.pending(), [])

    def follower_exit(self, session="old-conversation"):
        args = types.SimpleNamespace(host="claude-code", session=session, plugin_root=None)
        lines = []
        watch = mock.Mock()
        watch.gone.return_value = True
        with (mock.patch.object(self.rm.window, "ExitWatch", return_value=watch),
              mock.patch.object(self.rm, "FdSink"),
              mock.patch("sys.stdout", mock.Mock()),
              mock.patch.object(self.rm, "stop_line", side_effect=lambda fd, why: lines.append(why))):
            self.assertEqual(self.rm.follow(args), 0)
        self.assertEqual(lines, ["window gone"])
        watch.close.assert_called_once()

    def test_window_gone_ends_session(self):
        record = self.record()
        self.follower_exit()
        self.assert_end(record)
        record = self.record("codex")
        self.calls.clear()
        self.assertEqual(self.hook("session_end", "codex", "codex-thread"), "")
        self.assert_end(record)

    def test_window_gone_ends_same_windows_reconnected_session(self):
        record = self.record()
        self.assertNotEqual(record.host_session_id, "before-reconnect")
        self.follower_exit(session="before-reconnect")
        self.assert_end(record)

    def test_codex_resume_after_sessionend_names_connect(self):
        record = self.record("codex")
        connected_line = self.start("resume", "codex", "codex-thread")
        self.assertNotIn("adt connect --key", connected_line)
        self.hook("session_end", "codex", "codex-thread")
        self.assert_end(record)
        resumed = self.start("resume", "codex", "codex-thread")
        self.assertIn("adt connect --key " + shlex.quote(record.key_path), resumed)
        self.assertIn('follow --host codex --session codex-thread', resumed)
        self.assertLess(resumed.index("adt connect"), resumed.index("follow --host codex"))

    def test_claude_sessionend_clear_keeps_doorbell(self):
        record = self.record()
        with mock.patch.object(self.rm, "stop_line") as stop:
            for reason in ("clear", "resume", "prompt_input_exit"):
                self.assertEqual(self.hook("session_end", "claude-code", "old-conversation", reason), "")
        stop.assert_not_called()
        self.assertEqual((self.calls, self.pending(), self.record_read()), ([], [], record))

    def test_drop_within_sessionstart_budget(self):
        self.record()
        self.hang = True
        start = time.monotonic()
        self.start("clear")
        elapsed = time.monotonic() - start
        self.assertLess(elapsed, 1.3)
        self.assertEqual([c[0] for c in self.calls], ["open", "session.resume", "session.end"])
        self.assertEqual(len(self.pending()), 1)
        self.assertFalse(self.record_read().connected)

    def test_drop_bounded_while_write_blocked(self):
        record = self.record()
        r, w = os.pipe()
        try:
            os.set_blocking(w, False)
            while True:
                try:
                    os.write(w, b"x" * 4096)
                except BlockingIOError:
                    break
            leader = self.rm.WindowLock(record.window_key)
            self.assertTrue(leader.acquire())
            try:
                start = time.monotonic()
                self.start("clear")
                self.assertLess(time.monotonic() - start, 1.3)
                self.assert_end(record)
            finally:
                leader.release()
        finally:
            os.close(r)
            os.close(w)

    def test_drop_without_connected_record_does_nothing(self):
        for connected in (None, False):
            for mode in ("start", "follower", "codex"):
                with self.subTest(connected=connected, mode=mode):
                    windows = self.home / ".adt/windows"
                    windows.mkdir(parents=True, exist_ok=True)
                    for path in windows.glob("*.json"):
                        path.unlink()
                    if connected is not None:
                        self.record("codex" if mode == "codex" else "claude-code", connected)
                    before = {p.name: p.read_bytes() for p in windows.glob("*.json")}
                    if mode == "start":
                        self.start("clear")
                    elif mode == "follower":
                        self.follower_exit()
                    else:
                        self.hook("session_end", "codex", "codex-thread")
                    self.assertEqual((self.calls, self.pending()), ([], []))
                    self.assertEqual({p.name: p.read_bytes() for p in windows.glob("*.json")}, before)
                    self.assert_no_carried_record()

    def test_session_end_hook_declared(self):
        expected = 'relay-monitor.py" session-end --host auto'
        for tier in ("adt-pair", "adt-orchestrator", "adt-master"):
            hooks = json.loads((REPO / f"plugins/{tier}/hooks/hooks.json").read_text())["hooks"]
            self.assertTrue(any(expected in h["command"] for item in hooks.get("SessionEnd", [])
                                for h in item["hooks"]), tier)
