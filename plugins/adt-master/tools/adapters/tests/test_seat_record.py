"""Seat records and the sign-in transaction (hooks design section 2.2)."""

import ast
import hashlib
import importlib
import json
import os
from pathlib import Path
import select
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

REPO = Path(__file__).resolve().parents[3]
# Bound a hung child only. The test checks the child output for ready and busy.
DIRECTORY_LOCK_WAITER_HANG_GUARD_SECONDS = 60
# These test modules build requests on scratch ledgers or mock ports.
# Every call in these files is exempt from the seat-record obligation check.
SIGN_IN_STANDINS: frozenset[str] = frozenset({
    # Relay-reads fixtures sign in to a test-owned service on a scratch store.
    "tools/relay_engine/tests/relay_reads_fixtures.py",
    # CLI fixtures sign in to a test-owned service on a scratch store.
    "tools/relay_engine/tests/test_adt_cli.py",
    # Read CLI fixtures sign in through the relay-reads scratch-store helper.
    "tools/relay_engine/tests/test_adt_reads_cli.py",
    # Installed-hooks tests sign in to a test-owned service on a scratch store.
    "tools/relay_engine/tests/test_act_end_to_end.py",
    # Act lookup tests sign in to a test-owned service on a scratch store.
    "tools/relay_engine/tests/test_api_act.py",
    # Client tests use a scratch service or a scripted mock peer.
    "tools/relay_engine/tests/test_api_client.py",
    # Protocol tests dispatch sign-in in process through the codec to a scripted session port.
    "tools/relay_engine/tests/test_api_protocol.py",
    # Inbox tests dispatch sign-in to a test-owned API service on an isolated temporary store.
    "tools/relay_engine/tests/test_api_relay_inbox.py",
    # Relay-read API tests sign in to a test-owned service on a scratch store.
    "tools/relay_engine/tests/test_api_relay_read.py",
    # Session API tests dispatch sign-in in process with a test-owned writer on a scratch store.
    "tools/relay_engine/tests/test_api_sessions.py",
    # Service API tests sign in to a test-owned API service on an admitted scratch store.
    "tools/relay_engine/tests/test_api_service.py",
    # Settings API tests sign in to a test-owned service on a scratch store.
    "tools/relay_engine/tests/test_api_settings.py",
    # Delivery API tests sign in through test_api_submit's helper to a test-owned service on a scratch store.
    "tools/relay_engine/tests/test_api_delivery.py",
    # Submit API tests dispatch sign-in in process through test-owned service ports on a scratch store.
    "tools/relay_engine/tests/test_api_submit.py",
    # Foreign-delivery tests sign in to a test-owned service on a scratch store.
    "tools/relay_engine/tests/test_foreign_delivery.py",
    # Daemon join tests sign in through a helper against test-owned scratch daemons.
    "tools/relay_engine/tests/test_operator_daemon_join.py",
    "tools/relay_engine/tests/test_xproject_reads.py",  # Cross-project read tests sign in to a test-owned service on a scratch store.
})
# The API handler receives sign-in and forwards it to the session port: it is
# the operation's callee. Only its own body is exempt, not nested functions.
SIGN_IN_RECEIVERS: frozenset[tuple[str, str]] = frozenset({
    ("tools/relay_engine/api_protocol.py", "_session_sign_in"),
})
# Client methods send sign-in for callers; their own bodies are excused.
# Their calls are counted and checked at the caller.
SIGN_IN_CLIENT_METHODS: frozenset[tuple[str, str]] = frozenset({
    ("tools/relay_engine/api_client.py", "sign_in"),
})


def sign_in_census(source):
    """Find bare or attribute sign_in calls and direct sign-in arguments.

    Payload dicts/lists, variables and f-strings are not followed. Transactions
    use seat_record.transaction or the exact unaliased import-from spelling;
    other import aliases are not followed. A with-name.write or seat_record.write
    must occur earlier by line inside the with, not necessarily by execution.
    Counting includes named stand-in files and the receiving handler;
    sign_in_misses filters their exceptions. Those files hide any future real
    client added there; the handler's own body hides one if its role changes.
    Other files and other or nested functions in the receiver file stay checked.
    """
    tree = ast.parse(source)
    imported_transaction = any(
        isinstance(node, ast.ImportFrom) and node.level == 0
        and node.module == "tools.adapters.seat_record"
        and any(alias.name == "transaction" and alias.asname is None for alias in node.names)
        for node in ast.walk(tree))
    parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    found, bad = [], []
    for call in ast.walk(tree):
        if not isinstance(call, ast.Call):
            continue
        named_sign_in = ((isinstance(call.func, ast.Attribute) and call.func.attr == "sign_in")
                         or (isinstance(call.func, ast.Name) and call.func.id == "sign_in"))
        if not named_sign_in and not any(
                isinstance(arg, ast.Constant) and arg.value == "session.sign-in"
                for arg in [*call.args, *(k.value for k in call.keywords)]):
            continue
        found.append(call.lineno)
        node, valid = call, False
        while node in parents:
            node = parents[node]
            if isinstance(node, (ast.With, ast.AsyncWith)):
                for item in node.items:
                    ctx = item.context_expr
                    if not isinstance(ctx, ast.Call):
                        continue
                    module_transaction = (isinstance(ctx.func, ast.Attribute)
                                          and isinstance(ctx.func.value, ast.Name)
                                          and ctx.func.value.id == "seat_record"
                                          and ctx.func.attr == "transaction")
                    bare_transaction = (imported_transaction and isinstance(ctx.func, ast.Name)
                                        and ctx.func.id == "transaction")
                    if module_transaction or bare_transaction:
                        writer = item.optional_vars.id if isinstance(item.optional_vars, ast.Name) else None
                        valid = any(isinstance(n, ast.Call) and n.lineno < call.lineno
                                    and isinstance(n.func, ast.Attribute) and n.func.attr == "write"
                                    and isinstance(n.func.value, ast.Name)
                                    and n.func.value.id in (writer, "seat_record")
                                    for statement in node.body for n in ast.walk(statement))
                        if valid:
                            break
            if valid:
                break
        if not valid:
            bad.append(call.lineno)
    return found, bad


def innermost_def_name(parents: dict[ast.AST, ast.AST], node: ast.AST) -> str | None:
    while node in parents:
        node = parents[node]
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            return node.name
    return None


def sign_in_misses(rel: str, source: str) -> list[int]:
    """Filter census misses by the named file and innermost-function exceptions.

    Stand-in files hide every call, including a future real client there. The
    receiver hides its own calls even if it later signs a host session in;
    other files and other or nested functions remain checked. SIGN_IN_CENSUS
    reports every found call, including those in excused bodies.
    A named client method's own body is excused, not its callers.
    """
    _, misses = sign_in_census(source)
    if rel in SIGN_IN_STANDINS:
        return []
    tree = ast.parse(source)
    parents = {child: node for node in ast.walk(tree)
               for child in ast.iter_child_nodes(node)}
    excused = set()
    for call in ast.walk(tree):
        if not isinstance(call, ast.Call) or call.lineno not in misses:
            continue
        if (rel, innermost_def_name(parents, call)) in SIGN_IN_RECEIVERS | SIGN_IN_CLIENT_METHODS:
            excused.add(call.lineno)
    return [line for line in misses if line not in excused]


def removal_census(source, *, seat_module=False):
    """Census lexical persistent paths, distinguishing proven temporary fixtures.

    Operations are unlink/remove/rmtree/rename/replace on any method receiver,
    or on arguments/keywords of bare calls and os/shutil/pathlib attributes.
    str(record) is ignored only as a method receiver, not as a removal argument.
    Records come from record_path/sessions_dir, strings containing .adt/sessions,
    the .adt folder itself as a right operand of /, or bound names.
    Plain/annotated assignments are followed only within their own scope; loop,
    comprehension, with-as, walrus and tuple targets, helper returns and import
    aliases are not followed. Passed-in arguments count only where the receiving
    scope has its own record binding. TemporaryDirectory-derived expressions are
    scratch; a name once bound to a record stays so, even after scratch rebinding.
    Any binary expression with a .tmp- constant is taken as the writer's
    temporary, even when it also names .adt/sessions.
    """
    tree = ast.parse(source)
    parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    bindings = {}

    def scope(node, kind):
        while node in parents:
            node = parents[node]
            if isinstance(node, kind):
                return id(node)
        return 0

    def key(node):
        if isinstance(node, ast.Name):
            return (scope(node, (ast.FunctionDef, ast.AsyncFunctionDef)), node.id)
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "self":
            return (scope(node, ast.ClassDef), "self." + node.attr)
        return None

    def kind(node):
        k = key(node)
        if k in bindings:
            return bindings[k]
        if seat_module and isinstance(node, ast.Attribute) and node.attr == "_path":
            return "record"
        if isinstance(node, ast.Name) and node.id == "path" and seat_module:
            parent = node
            while parent in parents:
                parent = parents[parent]
                if isinstance(parent, ast.FunctionDef):
                    if parent.name == "_replace_bytes":
                        return "record"
                    break
        if isinstance(node, ast.Call):
            name = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
            if name == "TemporaryDirectory":
                return "scratch"
            if name in ("record_path", "sessions_dir"):
                home = next((kw.value for kw in node.keywords if kw.arg == "home"), None)
                return "scratch" if home is not None and kind(home) == "scratch" else "record"
        children = [kind(n) for n in ast.iter_child_nodes(node)]
        if "scratch" in children:
            return "scratch"
        strings = [n.value for n in ast.walk(node) if isinstance(n, ast.Constant) and isinstance(n.value, str)]
        if isinstance(node, ast.BinOp) and any(x.startswith(".tmp-") for x in strings):
            return "temporary"
        if (isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div)
                and isinstance(node.right, ast.Constant) and node.right.value == ".adt"):
            return "folder"
        if "record" in children or any(".adt/sessions" in x for x in strings) or {".adt", "sessions"} <= set(strings):
            return "record"
        # The folder itself is persistent; an arbitrary descendant is not
        # classified just because its left operand is that folder.
        if not isinstance(node, ast.BinOp) and "folder" in children:
            return "folder"
        return None

    assignments = [n for n in ast.walk(tree) if isinstance(n, (ast.Assign, ast.AnnAssign))]
    for _ in range(len(assignments) + 1):
        changed = False
        for node in assignments:
            value = kind(node.value) if node.value is not None else None
            if value is None:
                continue
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                k = key(target)
                if k is not None and bindings.get(k) != value and bindings.get(k) not in ("record", "folder"):
                    bindings[k] = value
                    changed = True
        if not changed:
            break
    found, bad = [], []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if isinstance(node.func, ast.Attribute):
            operation, receiver = node.func.attr, [node.func.value]
            if (isinstance(node.func.value, ast.Call)
                    and isinstance(node.func.value.func, ast.Name)
                    and node.func.value.func.id == "str"):
                receiver = []
            read_arguments = (isinstance(node.func.value, ast.Name)
                              and node.func.value.id in ("os", "shutil", "pathlib"))
        elif isinstance(node.func, ast.Name):
            operation, receiver = node.func.id, []
            read_arguments = True
        else:
            continue
        if operation not in ("unlink", "remove", "rmtree", "rename", "replace"):
            continue
        arguments = [*node.args, *(k.value for k in node.keywords)] if read_arguments else []
        if not any(kind(n) in ("record", "folder") for n in [*receiver, *arguments]):
            continue
        found.append(node.lineno)
        parent, owner = node, []
        while parent in parents:
            parent = parents[parent]
            if isinstance(parent, (ast.FunctionDef, ast.ClassDef)):
                owner.append(parent.name)
        allowed = seat_module and (owner == ["restore", "SeatTransaction"]
                                  or operation in ("rename", "replace") and owner == ["_replace_bytes"])
        if not allowed:
            bad.append(node.lineno)
    return found, bad


class SeatRecordTests(unittest.TestCase):
    def setUp(self):
        self.sr = importlib.import_module("tools.adapters.seat_record")
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / "home ü space"
        self.home.mkdir()

    def child(self, code, *args):
        p = subprocess.Popen([sys.executable, "-c", code, str(self.home), *map(str, args)],
                             cwd=REPO, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

        def cleanup():
            if p.poll() is None:
                p.kill()
            out, err = p.communicate(timeout=5)
            print("SEAT_RECORD_CHILD " + json.dumps({"pid": p.pid, "exit": p.returncode,
                                                       "stdout": out, "stderr": err}))
        self.addCleanup(cleanup)
        return p

    def test_record_path_is_host_and_sha256(self):
        self.assertEqual(self.sr.record_path("claude-code", "abc", home=self.home),
                         self.home / ".adt/sessions" / ("claude-code-" + hashlib.sha256(b"abc").hexdigest()))

    def test_write_then_read_round_trips(self):
        old = os.umask(0o777)
        try:
            record = self.sr.write("codex", "id", "seat-id", "a.planner", "project", home=self.home)
        finally:
            os.umask(old)
        self.assertEqual(self.sr.read("codex", "id", home=self.home), record)
        self.assertEqual((record.host, record.host_session_id, record.seat_id, record.seat_address, record.project_id),
                         ("codex", "id", "seat-id", "a.planner", "project"))
        self.assertIs(type(record.written_at_ms), int)
        self.assertEqual(stat.S_IMODE(self.sr.sessions_dir(home=self.home).stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(self.sr.record_path("codex", "id", home=self.home).stat().st_mode), 0o600)

    def test_read_absent_is_none(self):
        self.assertIsNone(self.sr.read("codex", "absent", home=self.home))

    def test_unreadable_record_raises(self):
        path = self.sr.record_path("codex", "id", home=self.home)
        path.parent.mkdir(parents=True)
        for text in ('{"host":', '[]', '{"host":"codex"}'):
            with self.subTest(text=text):
                path.write_text(text)
                with self.assertRaises(self.sr.SeatRecordUnreadable):
                    self.sr.read("codex", "id", home=self.home)
        path.unlink()
        path.mkdir()
        with self.assertRaises(self.sr.SeatRecordUnreadable) as caught:
            self.sr.read("codex", "id", home=self.home)
        self.assertEqual(caught.exception.cause, "type or owner")
        path.rmdir()
        self.sr.write("codex", "id", "s", "a.planner", "p", home=self.home)
        real = os.fstat

        def wrong_owner(fd):
            fields = list(real(fd))
            fields[4] = os.getuid() + 1
            return os.stat_result(fields)
        with mock.patch.object(self.sr.os, "fstat", side_effect=wrong_owner):
            with self.assertRaises(self.sr.SeatRecordUnreadable):
                self.sr.read("codex", "id", home=self.home)

    def test_deeply_nested_record_is_unreadable(self):
        path = self.sr.record_path("codex", "id", home=self.home)
        path.parent.mkdir(parents=True)
        path.write_bytes(b"[" * 50_000)
        with self.assertRaises(self.sr.SeatRecordUnreadable) as caught:
            self.sr.read("codex", "id", home=self.home)
        self.assertEqual(caught.exception.cause, "invalid record")
        parser = mock.Mock()
        parser.loads.side_effect = RecursionError("nested record")
        with mock.patch.object(self.sr, "json", parser):
            with self.assertRaises(self.sr.SeatRecordUnreadable) as caught:
                self.sr.read("codex", "id", home=self.home)
        self.assertEqual(caught.exception.cause, "invalid record")

    def test_oversized_record_is_unreadable(self):
        path = self.sr.record_path("codex", "id", home=self.home)
        path.parent.mkdir(parents=True)
        path.write_bytes(b"x" * (self.sr.RECORD_MAX_BYTES + 1))
        with self.assertRaises(self.sr.SeatRecordUnreadable) as caught:
            self.sr.read("codex", "id", home=self.home)
        self.assertEqual(caught.exception.cause, "too large")
        path.unlink()
        with self.assertRaises(self.sr.SeatRecordUnreadable) as caught:
            self.sr.write("codex", "id", "s", "x" * self.sr.RECORD_MAX_BYTES, "p", home=self.home)
        self.assertEqual(caught.exception.cause, "too large")
        self.assertFalse(path.exists())
        self.assertEqual(list(path.parent.iterdir()), [])

    def test_write_is_atomic(self):
        self.sr.write("codex", "id", "initial", "a.planner", "p", home=self.home)
        stop, ready = threading.Event(), threading.Event()
        errors, seen = [], []

        def reader():
            ready.set()
            while not stop.is_set():
                try:
                    record = self.sr.read("codex", "id", home=self.home)
                    if record is None or record.seat_address != "a.planner":
                        errors.append(record)
                    seen.append(record)
                except BaseException as exc:
                    errors.append(repr(exc))
        thread = threading.Thread(target=reader)
        thread.start()
        try:
            self.assertTrue(ready.wait(2))
            for i in range(40):
                self.sr.write("codex", "id", str(i), "a.planner", "p", home=self.home)
        finally:
            stop.set()
            thread.join(timeout=5)
        self.assertFalse(thread.is_alive())
        self.assertTrue(seen)
        self.assertEqual(errors, [])
        self.assertEqual(list(self.sr.sessions_dir(home=self.home).iterdir()),
                         [self.sr.record_path("codex", "id", home=self.home)])

    def waiter(self, wait=2, *, elapsed=False):
        return self.child('''import sys,time
from pathlib import Path
from tools.adapters import seat_record as s
print("ready", flush=True)
started = time.monotonic()
try:
    with s.transaction("codex", "id", home=Path(sys.argv[1]), wait_s=float(sys.argv[2])):
        print("acquired", flush=True)
except s.SeatRecordBusy:
    print("busy", flush=True)
    if sys.argv[3] == "1":
        print(time.monotonic() - started, flush=True)
''', wait, "1" if elapsed else "0")

    def test_transaction_serialises(self):
        with self.sr.transaction("codex", "id", home=self.home):
            p = self.waiter()
            self.assertEqual(p.stdout.readline(), "ready\n")
            self.assertEqual(select.select([p.stdout], [], [], 0.05)[0], [])
        out, err = p.communicate(timeout=5)
        self.assertEqual((p.returncode, out, err), (0, "acquired\n", ""))

    def test_transaction_busy_after_wait(self):
        with self.sr.transaction("codex", "id", home=self.home):
            p = self.waiter(0.2, elapsed=True)
            self.assertEqual(p.stdout.readline(), "ready\n")
            started = time.monotonic()
            out, err = p.communicate(timeout=0.5)
            self.assertLess(time.monotonic() - started, 0.5)
            lines = out.splitlines()
            self.assertEqual((p.returncode, lines[0], err), (0, "busy", ""))
            self.assertEqual(len(lines), 2)
            self.assertGreaterEqual(float(lines[1]), 0.2)

    def test_lock_is_on_the_directory(self):
        with self.sr.transaction("codex", "id", home=self.home) as tx:
            tx.write("s", "a.planner", "p")
            for path in self.sr.sessions_dir(home=self.home).iterdir():
                path.unlink()
                path.write_text("recreated")
            p = self.waiter(0.2)
            out, err = p.communicate(timeout=DIRECTORY_LOCK_WAITER_HANG_GUARD_SECONDS)
            self.assertEqual((p.returncode, out, err), (0, "ready\nbusy\n", ""))

    def test_death_releases_the_lock(self):
        p = self.child('''import sys,time
from pathlib import Path
from tools.adapters import seat_record as s
with s.transaction("codex", "id", home=Path(sys.argv[1])):
    print("locked", flush=True)
    time.sleep(20)
''')
        self.assertEqual(p.stdout.readline(), "locked\n")
        os.kill(p.pid, signal.SIGKILL)
        p.communicate(timeout=3)
        self.assertEqual(p.returncode, -signal.SIGKILL)
        with self.sr.transaction("codex", "id", home=self.home, wait_s=0.2):
            pass

    def test_restore_puts_back_or_removes(self):
        self.sr.write("codex", "id", "s", "a.planner", "p", home=self.home)
        path = self.sr.record_path("codex", "id", home=self.home)
        before = path.read_bytes()
        with self.sr.transaction("codex", "id", home=self.home) as tx:
            tx.write("other", "a.implementer", "p")
            tx.restore()
        self.assertEqual(path.read_bytes(), before)
        with self.sr.transaction("codex", "absent", home=self.home) as tx:
            tx.write("s", "a.planner", "p")
            tx.restore()
        self.assertIsNone(self.sr.read("codex", "absent", home=self.home))

    def test_sign_in_exceptions_are_exact(self):
        self.assertEqual(SIGN_IN_STANDINS, frozenset({
            "tools/relay_engine/tests/relay_reads_fixtures.py",
            "tools/relay_engine/tests/test_adt_cli.py",
            "tools/relay_engine/tests/test_adt_reads_cli.py",
            "tools/relay_engine/tests/test_act_end_to_end.py",
            "tools/relay_engine/tests/test_api_act.py",
            "tools/relay_engine/tests/test_api_client.py",
            "tools/relay_engine/tests/test_api_protocol.py",
            "tools/relay_engine/tests/test_api_relay_inbox.py",
            "tools/relay_engine/tests/test_api_relay_read.py",
            "tools/relay_engine/tests/test_api_sessions.py",
            "tools/relay_engine/tests/test_api_service.py",
            "tools/relay_engine/tests/test_api_settings.py",
            "tools/relay_engine/tests/test_api_delivery.py",
            "tools/relay_engine/tests/test_api_submit.py",
            "tools/relay_engine/tests/test_foreign_delivery.py",
            "tools/relay_engine/tests/test_operator_daemon_join.py",
            "tools/relay_engine/tests/test_xproject_reads.py",
        }))
        self.assertEqual(SIGN_IN_RECEIVERS, frozenset({
            ("tools/relay_engine/api_protocol.py", "_session_sign_in"),
        }))
        self.assertEqual(SIGN_IN_CLIENT_METHODS, frozenset({
            ("tools/relay_engine/api_client.py", "sign_in"),
        }))
        for rel in SIGN_IN_STANDINS:
            with self.subTest(standin=rel):
                path = REPO / rel
                self.assertTrue(path.is_file())
                self.assertTrue(sign_in_census(path.read_text(encoding="utf-8"))[0])
        for rel, name in SIGN_IN_RECEIVERS | SIGN_IN_CLIENT_METHODS:
            with self.subTest(receiver=(rel, name)):
                path = REPO / rel
                self.assertTrue(path.is_file())
                source = path.read_text(encoding="utf-8")
                hits, _ = sign_in_census(source)
                tree = ast.parse(source)
                parents = {child: node for node in ast.walk(tree)
                           for child in ast.iter_child_nodes(node)}
                receiver_hits = []
                for call in ast.walk(tree):
                    if not isinstance(call, ast.Call) or call.lineno not in hits:
                        continue
                    if innermost_def_name(parents, call) == name:
                        receiver_hits.append(call.lineno)
                self.assertTrue(receiver_hits)

    def test_every_sign_in_caller_writes_the_seat_record_first(self):
        receiver = ('def _session_sign_in(args, binding, port):\n'
                    '    return port.run("session.sign-in", args, binding)\n')
        controls = [
            ("client.call(\"session.sign-in\")\n", "tools/adapters/connect.py", [1]),
            ('def client_sign_in(port):\n    port.run("session.sign-in")\n',
             "tools/relay_engine/api_protocol.py", [2]),
            (receiver, "tools/relay_engine/api_protocol.py", []),
            (receiver, "tools/adapters/connect.py", [2]),
            ('def _session_sign_in(args, binding, port):\n'
             '    def inner():\n        port.run("session.sign-in")\n',
             "tools/relay_engine/api_protocol.py", [3]),
            ("client.call(\"session.sign-in\")\n",
             "tools/relay_engine/tests/test_api_sessions.py", []),
        ]
        for source, rel, expected in controls:
            with self.subTest(source=source, rel=rel):
                self.assertEqual(sign_in_misses(rel, source), expected)
        client_method = 'def sign_in(self):\n    return self.call("session.sign-in")\n'
        client_controls = [
            ('b2', 'def other(client):\n    client.call("session.sign-in")\n',
             "tools/relay_engine/api_client.py", [2]),
            ('c2', client_method, "tools/relay_engine/api_client.py", []),
            ('c3', client_method, "tools/adapters/connect.py", [2]),
            ('d2', 'def sign_in(self):\n    def inner():\n        self.call("session.sign-in")\n',
             "tools/relay_engine/api_client.py", [3]),
        ]
        for name, source, rel, expected in client_controls:
            with self.subTest(control=name):
                with mock.patch.object(sys.modules[__name__], 'SIGN_IN_CLIENT_METHODS',
                                       frozenset({("tools/relay_engine/api_client.py", "sign_in")})):
                    self.assertEqual(sign_in_misses(rel, source), expected)
        with self.subTest(control='g'):
            with mock.patch.object(sys.modules[__name__], 'SIGN_IN_CLIENT_METHODS', frozenset()):
                self.assertEqual(sign_in_misses("tools/relay_engine/api_client.py", client_method), [2])
        rel = "tools/adapters/sign_in.py"
        self.assertEqual(sign_in_misses(rel, "client.sign_in(key, host, window, operation_key)\n"), [1])
        self.assertEqual(sign_in_misses(rel, "sign_in(key, host, window, operation_key)\n"), [1])
        transaction = 'with seat_record.transaction("codex", "id") as tx:\n'
        write = '    tx.write("s", "a.planner", "p")\n'
        sign_in = '    client.sign_in(key, host, window, operation_key)\n'
        self.assertEqual(sign_in_misses(rel, transaction + write + sign_in), [])
        self.assertEqual(sign_in_misses(rel, transaction + sign_in + write), [2])
        found, bad = [], []
        for path in sorted((REPO / "tools").rglob("*.py")):
            source = path.read_text(encoding="utf-8")
            hits, _ = sign_in_census(source)
            rel = str(path.relative_to(REPO))
            found.extend((rel, line) for line in hits)
            bad.extend((rel, line) for line in sign_in_misses(rel, source))
        print("SIGN_IN_CENSUS " + json.dumps(found))
        self.assertEqual(bad, [])
        self.assertTrue(sign_in_census('with seat_record.transaction("codex", "id") as tx:\n    client.call("session.sign-in")\n    tx.write("s", "a.planner", "p")\n')[1])
        self.assertFalse(sign_in_census('with seat_record.transaction("codex", "id") as tx:\n    tx.write("s", "a.planner", "p")\n    client.call("session.sign-in")\n')[1])
        self.assertEqual(sign_in_census('matched = any(op == "session.sign-in" for op in operations)\n'), ([], []))
        controls = [
            ('from tools.adapters.seat_record import transaction\n'
             'with transaction("codex", "id") as tx:\n'
             '    tx.write("s", "a.planner", "p")\n'
             '    client.call("session.sign-in")\n', False),
            ('from tools.adapters.seat_record import transaction\n'
             'with transaction("codex", "id") as tx:\n'
             '    client.call("session.sign-in")\n'
             '    tx.write("s", "a.planner", "p")\n', True),
            ('with seat_record.transaction("codex", "id"):\n'
             '    seat_record.write("codex", "id", "s", "a.planner", "p")\n'
             '    client.call("session.sign-in")\n', False),
            ('with seat_record.transaction("codex", "id"):\n'
             '    client.call("session.sign-in")\n'
             '    seat_record.write("codex", "id", "s", "a.planner", "p")\n', True),
        ]
        for source, flagged in controls:
            with self.subTest(source=source):
                found, bad = sign_in_census(source)
                self.assertEqual(len(found), 1)
                self.assertEqual(bool(bad), flagged)

    def test_no_record_removal_outside_restore(self):
        found, bad = [], []
        for path in sorted((REPO / "tools").rglob("*.py")):
            hits, misses = removal_census(path.read_text(encoding="utf-8"), seat_module=path == REPO / "tools/adapters/seat_record.py")
            rel = str(path.relative_to(REPO))
            found.extend((rel, line) for line in hits)
            bad.extend((rel, line) for line in misses)
        print("REMOVAL_CENSUS " + json.dumps(found))
        self.assertEqual(bad, [])
        self.assertTrue(removal_census('p = seat_record.record_path("codex", "id")\np.unlink()\n')[1])
        self.assertEqual(removal_census(
            'p = seat_record.record_path("codex", "id")\n'
            'p.unlink()\n'
            'tmp = tempfile.TemporaryDirectory()\n'
            'p = seat_record.record_path("codex", "id", home=Path(tmp.name))\n'),
            ([2], [2]))
        self.assertEqual(removal_census(
            'tmp = tempfile.TemporaryDirectory()\n'
            'p = seat_record.record_path("codex", "id", home=Path(tmp.name))\n'
            'p.unlink()\n'), ([], []))
        self.assertEqual(removal_census(
            'from shutil import rmtree\n'
            'p = seat_record.record_path("codex", "id")\n'
            'rmtree(p)\n'), ([3], [3]))
        self.assertEqual(removal_census(
            'from shutil import rmtree\n'
            'tmp = tempfile.TemporaryDirectory()\n'
            'p = seat_record.record_path("codex", "id", home=Path(tmp.name))\n'
            'rmtree(p)\n'), ([], []))
        record = 'path = seat_record.record_path("codex", "id")\n'
        controls = [
            ('p = Path.home() / ".adt/sessions" / "x"\np.unlink()\n', True),
            ('shutil.rmtree(Path.home() / ".adt")\n', True),
            (record + 'os.remove(path)\n', True),
            (record + 'path.unlink()\n', True),
            (record + 'os.remove(str(path))\n', True),
            ('shutil.rmtree(Path.home() / ".adt" / name)\n', False),
            (record + 'str(path).replace(home, "~")\n', False),
            (record + 'seen.remove(path)\n', False),
        ]
        for source, flagged in controls:
            with self.subTest(source=source):
                found, bad = removal_census(source)
                self.assertEqual(bool(found), flagged)
                self.assertEqual(bool(bad), flagged)

    def test_transaction_wait_constant(self):
        self.assertEqual(self.sr.TRANSACTION_WAIT_S, 15.0)
