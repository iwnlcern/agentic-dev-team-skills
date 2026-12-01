"""Adapter sign-in contract, with real seat records and a service stand-in."""
import argparse
from contextlib import redirect_stderr, redirect_stdout
import fcntl
import importlib
import importlib.util
import io
import json
import os
from pathlib import Path
import runpy
import sys
import tempfile
import unittest
from unittest.mock import patch
import uuid

from relay_engine import api_client, strings
from adapters import seat_record
from tools.adapters.tests.test_seat_record import sign_in_census, sign_in_misses

HOST, WINDOW = "codex", "host-session"
IDENTITY = {"seat_id": "seat-a", "seat_address": "lane.implementer", "project_id": "project-a"}
ANSWER = {"session_id": "new-session", "generation": 7, "seat_id": "seat-a",
          "project_id": "project-a", "extension": ["retained"]}
REFUSAL = api_client.ApiErrorValue("E_CUSTOM", "denied", {"kind": "fixture", "detail": 4}, "hold")
UNAVAILABLE = api_client.ApiErrorValue("E_API_UNAVAILABLE", "temporary", {"kind": "busy"}, "wait")
RESTORE_LINE = "refused: this session's seat record could not be put back; run this again"
CHANGED = {
    ("ended", "done"): "refused: this key's seat changed while signing in; that session was ended and this session's seat record is as it was; run this again",
    ("not_established", "done"): "refused: this key's seat changed while signing in; ending that session failed or got no answer, so it may still be signed in; this session's seat record is as it was; run this again",
    ("ended", "failed"): "refused: this key's seat changed while signing in; that session was ended, but this session's seat record could not be put back; run this again",
    ("not_established", "failed"): "refused: this key's seat changed while signing in; ending that session failed or got no answer, so it may still be signed in, and this session's seat record could not be put back; run this again",
}


def wire(value):
    return str(strings.machine_result(value)) + "\n"


def refusal(value):
    return {"code": value.code, "class": value.cls, "cause": dict(value.cause), "remedy": value.remedy}


class SignInTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)

    def module(self):
        name = "adapters.sign_in"
        self.assertIsNotNone(importlib.util.find_spec(name), "Adapter sign-in group is absent")
        return importlib.import_module(name)

    def record(self):
        return seat_record.read(HOST, WINDOW, home=self.home)

    def prior(self):
        return seat_record.write(HOST, WINDOW, "old", "old.implementer", "old-project", home=self.home)

    def run_request(self, *, identified=IDENTITY, signed=ANSWER, end=None, restore_fails=None,
                    write_fails=False, operation_key="request-key"):
        mod = self.module()
        observed = []
        def held():
            fd = os.open(seat_record.sessions_dir(home=self.home), os.O_RDONLY | os.O_DIRECTORY)
            try:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    return True
                return False
            finally:
                os.close(fd)

        def answer(value):
            if isinstance(value, Exception):
                raise value
            return value

        record = self.record
        class Client:
            def identify(self, key):
                observed.append(("identify", record(), held()))
                return answer(identified)

            def sign_in(self, key, host, window, op):
                observed.append(("sign-in", record(), held(), host, window, op))
                return answer(signed)

            def call(self, name, args, *, deadline):
                observed.append((name, args["session_id"], deadline, held()))
                return answer(end if end is not None else {"ended_at": 1})

            def close(self):
                pass

        write = seat_record.SeatTransaction.write
        restore = seat_record.SeatTransaction.restore
        def write_hook(tx, *args):
            observed.append(("write", record(), held(), args))
            if write_fails:
                raise OSError("fixture write failure")
            return write(tx, *args)

        def restore_hook(tx):
            observed.append(("restore", record(), held()))
            if restore_fails != "before":
                restore(tx)
            if restore_fails:
                raise OSError("fixture restore failure")

        out, err = io.StringIO(), io.StringIO()
        with (
            patch.object(api_client, "read_key_file", side_effect=lambda path: api_client.SeatKey(path, "fixture")),
            patch.object(api_client, "read_ready_file", side_effect=lambda path: path),
            patch.object(seat_record.SeatTransaction, "write", write_hook),
            patch.object(seat_record.SeatTransaction, "restore", restore_hook),
            patch.object(mod, "_monotonic", return_value=100.0),
            redirect_stdout(out), redirect_stderr(err),
        ):
            args = argparse.Namespace(host=HOST, host_session_id=WINDOW, key="fixture-key",
                                      ready="fixture-ready", operation_key=operation_key)
            result = mod.run_sign_in(args, {}, open_client=lambda ready: Client(), home=self.home,
                                     clock=lambda: 100.0)
        return result, out.getvalue(), err.getvalue(), observed

    def test_sign_in_identifies_then_writes_then_signs_in(self):
        rc, _, _, trace = self.run_request()
        self.assertEqual(rc, 0)
        self.assertEqual([event[0] for event in trace], ["identify", "write", "sign-in"])
        self.assertTrue(all(event[2] for event in trace))
        self.assertEqual(trace[1][3], ("seat-a", "lane.implementer", "project-a"))
        self.assertIsNone(trace[0][1])
        self.assertEqual(trace[2][1], self.record())
        self.assertEqual(trace[2][3:], (HOST, WINDOW, "request-key"))

    def test_sign_in_refused_identify_writes_nothing(self):
        rc, out, err, trace = self.run_request(identified=REFUSAL)
        self.assertEqual((rc, out, err), (1, "", wire(refusal(REFUSAL))))
        self.assertEqual([step[0] for step in trace], ["identify", "restore"])
        self.assertIsNone(self.record())

    def test_sign_in_prints_answers_whole(self):
        for value, expected in (
            (ANSWER, (0, wire(ANSWER), "")),
            (REFUSAL, (1, "", wire(refusal(REFUSAL)))),
            (UNAVAILABLE, (75, "", wire(refusal(UNAVAILABLE) | {"outcome": "not_performed"}))),
            (api_client.EndpointUnavailable("unknown"), (75, "", wire({"outcome": "unknown", "operation_key": "request-key"}))),
        ):
            with self.subTest(value=value):
                self.assertEqual(self.run_request(signed=value)[:3], expected)

    def test_sign_in_refused_restores(self):
        for before in (None, self.prior):
            with self.subTest(prior=bool(before)):
                old = before() if before else None
                rc, out, err, _ = self.run_request(signed=REFUSAL)
                self.assertEqual((rc, out, err), (1, "", wire(refusal(REFUSAL))))
                self.assertEqual(self.record(), old)

    def test_sign_in_restore_failed_after_refusal(self):
        for step in ("identified", "signed"):
            for value, rc, rendered in (
                (REFUSAL, 1, refusal(REFUSAL)),
                (UNAVAILABLE, 75, refusal(UNAVAILABLE) | {"outcome": "not_performed"}),
                (api_client.EndpointUnavailable("unknown"), 75, {"outcome": "unknown", "operation_key": "request-key"}),
                (api_client.EndpointUnavailable("not_performed"), 75, {"outcome": "not_performed"}),
            ):
                for phase, prior in (("before", False), ("before", True), ("after", True)):
                    with self.subTest(step=step, rc=rc, phase=phase, prior=prior, value=value):
                        path = seat_record.record_path(HOST, WINDOW, home=self.home)
                        path.unlink(missing_ok=True)
                        old = self.prior() if prior else None
                        status, out, err, trace = self.run_request(
                            **{step: value}, restore_fails=phase,
                        )
                        self.assertEqual((status, out, err), (rc, "", wire(rendered) + RESTORE_LINE + "\n"))
                        if step == "identified":
                            self.assertEqual([s[0] for s in trace], ["identify", "restore"])
                        saved = trace[-1][1] if step == "signed" and phase == "before" else old
                        self.assertEqual(self.record(), saved)

    def test_sign_in_write_failed_prints_local_kind(self):
        rc, out, err, trace = self.run_request(write_fails=True)
        self.assertEqual((rc, out, err), (1, "", wire({"local": "seat_record_write_failed"})))
        self.assertEqual([step[0] for step in trace], ["identify", "write"])
        self.assertIsNone(self.record())

    def test_sign_in_missing_operation_key_is_fresh(self):
        keys = [self.run_request(operation_key=None)[3][2][-1] for _ in range(2)]
        self.assertEqual(len(set(keys)), 2)
        self.assertTrue(all(str(uuid.UUID(key)) == key for key in keys))

    def test_sign_in_seat_changed_outcomes(self):
        cases = (
            ({"ended_at": 1}, None, ("ended", "done")),
            (REFUSAL, None, ("not_established", "done")),
            (api_client.EndpointUnavailable("unknown"), None, ("not_established", "done")),
            (api_client.EndpointUnavailable("not_performed"), None, ("not_established", "done")),
            ({"ended_at": 1}, "before", ("ended", "failed")),
            (REFUSAL, "after", ("not_established", "failed")),
        )
        for i, (end, failure, disposition) in enumerate(cases):
            with self.subTest(disposition=disposition, failure=failure, value=end):
                old = self.prior()
                # Either identity field suffices for a mismatch.
                switched = ANSWER | ({"seat_id": "seat-b"} if i % 2 else {"project_id": "project-b"})
                rc, out, err, trace = self.run_request(signed=switched, end=end, restore_fails=failure)
                self.assertEqual((rc, out, err), (1, "", CHANGED[disposition] + "\n"))
                self.assertEqual(trace[3], ("session.end", "new-session", 105.0, True))
                self.assertEqual(self.record(), trace[-1][1] if failure == "before" else old)

    def test_seat_changed_lines_exact(self):
        mod = self.module()
        self.assertEqual(mod.SEAT_CHANGED_LINES, CHANGED)
        self.assertEqual(mod.RESTORE_FAILED_LINE, RESTORE_LINE)

    def test_sign_in_fresh_window(self):
        self.module()
        from relay_engine.tests.test_api_client import ClientTests
        from relay_engine.tests.test_api_service import ApiServiceTests

        ApiServiceTests.setUp(self)
        ready, _ = ApiServiceTests.start(self)
        key = ClientTests.key_path(self)
        target = Path(__file__).resolve().parents[2] / "adt"
        argv = [str(target), "sign-in", "--host", HOST, "--host-session-id", WINDOW,
                "--key", str(key)]
        out, err = io.StringIO(), io.StringIO()
        with (
            patch.dict(os.environ, {"HOME": str(self.home), "TMPDIR": str(self.temp),
                                    "ADT_READY_FILE": str(ready)}, clear=True),
            patch.object(sys, "argv", argv),
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            with self.assertRaises(SystemExit) as exited:
                runpy.run_path(str(target), run_name="__main__")
        self.assertEqual((exited.exception.code, err.getvalue()), (0, ""))
        answer = json.loads(out.getvalue())
        self.assertTrue(answer["session_id"])
        record = self.record()
        self.assertEqual((record.seat_id, record.project_id), (answer["seat_id"], answer["project_id"]))

    def test_connect_calls_are_inside_the_transaction(self):
        rel = "tools/adapters/connect.py"
        file = Path(self.module().__file__).with_name("connect.py")
        source = file.read_text()
        self.assertEqual(len(sign_in_census(source)[0]), 1)
        self.assertEqual(sign_in_misses(rel, source), [])
        for fragment in ("answer = client.sign_in(", "tx.write("):
            with self.subTest(moved=fragment):
                line, = [line for line in source.splitlines() if line.lstrip().startswith(fragment)]
                mutant = source.replace(line, " " * (len(line) - len(line.lstrip())) + "pass", 1)
                mutant += "\ndef _out_of_transaction():\n    " + line.lstrip() + "\n"
                self.assertTrue(sign_in_misses(rel, mutant))

    def test_sign_in_calls_are_inside_the_transaction(self):
        mod = self.module()
        source = Path(mod.__file__).read_text()
        rel = "tools/adapters/sign_in.py"
        self.assertTrue(sign_in_census(source)[0])
        self.assertEqual(sign_in_misses(rel, source), [])
        insertion = "\n\ndef _command(args) -> int:"
        for fragment in ("answer = client.sign_in(", "tx.write("):
            with self.subTest(moved=fragment):
                line, = [line for line in source.splitlines() if line.lstrip().startswith(fragment)]
                mutation = source.replace(line, " " * (len(line) - len(line.lstrip())) + "pass", 1)
                mutation = mutation.replace(insertion, "\n    " + line.lstrip() + insertion, 1)
                self.assertTrue(sign_in_misses(rel, mutation))
