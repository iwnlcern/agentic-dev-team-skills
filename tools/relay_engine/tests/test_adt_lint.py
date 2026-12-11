"""The installed local lint command witnesses each draft-only submit refusal."""
import ast
import builtins
from contextlib import redirect_stderr, redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import runpy
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from relay_engine import adt_cli, api_client, errors, header, refs
from relay_engine.tests import test_adt_cli, test_submit
from relay_engine.tests.test_header import BASE, draft, replace


ADT = Path(__file__).resolve().parents[2] / "adt"
# The children keep an empty environment to witness that lint reads no
# environment variable. That also drops PYTHONDONTWRITEBYTECODE, so -B keeps
# them from writing bytecode into the checkout. Every child starts from here.
CHILD_PYTHON = (sys.executable, "-B")
REVIEW = ["KIND: REVIEW", "TO: v3-engine.planner", "NEEDS: act", "SUBJECT: s",
          "PARENT: #3", "VERDICT: must-revise"]
FOLD = replace("KIND", "REVIEW-FOLD", BASE)
IMPL = replace("NEEDS", "act", replace("KIND", "IMPL"))
LONG = b"SUBJECT: " + b"x" * header.HEADER_CAP


def addressed(to, *extra):
    return draft(replace("TO", to) + list(extra))


def review(*extra):
    return draft(REVIEW + list(extra))


# Sites are numbered in source order within each function, independent of line
# shifts elsewhere. The traceback check below proves each draft hits its site.
# _enum and _shape are counted at their call sites, not again at their shared
# raise. _check_address translates an exception caught by _addresses, whose
# two distinct terminal raises (alias and other address errors) are counted.
RULES = {
    "parse": (
        (b"SUBJECT: \xff\n", "E-DRAFT-UTF8", 1),
        (draft() + b"\xff", "E-DRAFT-UTF8", None),
        (draft(BASE + ["ROLE: Planner"]), "E-HEADER-UNKNOWN-KEY", 6),
        (draft(BASE + ["SUBJECT: second"]), "E-HEADER-DUPLICATE", 6),
    ),
    "_split": (
        (LONG[:header.HEADER_CAP - 1] + b"\n\n", "E-HEADER-SIZE", None),
        (draft(body="x" * (header.BODY_CAP + 1)), "E-BODY-SIZE", None),
    ),
    "_unterminated": (
        (b"KIND: SITREP\r\n" + LONG, "E-HEADER-CRLF", 1),
        (b"SUBJECT: \xff\n" + LONG, "E-DRAFT-UTF8", 1),
        (b"ROLE: Planner\n" + LONG, "E-HEADER-UNKNOWN-KEY", 1),
        (LONG, "E-HEADER-SIZE", None),
    ),
    "_read_line": (
        (b"\xef\xbb\xbf" + draft(), "E-HEADER-BOM", 1),
        (b"KIND: SITREP\r\n" + draft(), "E-HEADER-CRLF", 1),
        (draft(replace("SUBJECT", "a\x07b")), "E-HEADER-CONTROL", 4),
        (draft(["# old title"] + BASE), "E-HEADER-TITLE-LINE", 1),
        (draft(BASE + ["# late title"]), "E-HEADER-TITLE-LINE", 6),
        (draft(BASE[:4] + ["BUNDLE:"]), "E-HEADER-EMPTY", 5),
        (draft(["Kind: SITREP"] + BASE[1:]), "E-HEADER-GRAMMAR", 1),
    ),
    "_addresses": (
        (addressed("v3-engine.planner ,a.planner"), "E-FIELD-SHAPE", 2),
        (addressed("v3-engine.planner,"), "E-ADDRESS", 2),
        (addressed("v3-engine.pair-planner"), "E-ADDRESS", 2),
        (addressed("v3-engine.Planner"), "E-ADDRESS", 2),
        (addressed("v3-engine.planner", "CC: v3-engine.planner"), "E-ADDRESS", 6),
    ),
    "_validate": (
        (draft(replace("NEEDS", None)), "E-FIELD-REQUIRED", None),
        (draft(replace("KIND", "NOTE")), "E-FIELD-ENUM", 1),
        (draft(replace("NEEDS", "sometimes")), "E-FIELD-ENUM", 3),
        (draft(replace("KIND", "QUESTION")), "E-QUESTION-ADDRESS", 2),
        (draft(replace("SUBJECT", "x" * 401)), "E-FIELD-LENGTH", 4),
        (draft(replace("BUNDLE", None) + ["PARENT: bad"]), "E-FIELD-SHAPE", 5),
        (draft(BASE + ["ANSWERS: bad"]), "E-FIELD-SHAPE", 6),
        (draft(BASE + ["PARENT: #12"]), "E-FIELD-FORBIDDEN", 5),
        (draft(replace("BUNDLE", "Bad")), "E-FIELD-SHAPE", 5),
        (draft(replace("BUNDLE", None)), "E-FIELD-REQUIRED", None),
        (draft(BASE + ["REPO: repo"]), "E-FIELD-FORBIDDEN", 6),
        (draft(IMPL + ["REPO: Bad"]), "E-FIELD-SHAPE", 6),
        (draft(IMPL), "E-FIELD-REQUIRED", None),
    ),
    "_verdict": (
        (draft(BASE + ["VERDICT: approve"]), "E-FIELD-FORBIDDEN", 6),
        (draft(replace("NEEDS", "review", REVIEW)), "E-FIELD-FORBIDDEN", 6),
        (draft(replace("VERDICT", None, REVIEW)), "E-FIELD-REQUIRED", None),
        (draft(replace("VERDICT", "good", REVIEW)), "E-FIELD-ENUM", 6),
    ),
    "_findings": (
        (draft(BASE + ["FINDING: advisory x"]), "E-FIELD-FORBIDDEN", 6),
        (review("FINDING: blocking"), "E-FIELD-SHAPE", 7),
        (review("FINDING: urgent x"), "E-FIELD-ENUM", 7),
        (review("FINDING: blocking 0 bad index"), "E-FIELD-SHAPE", 7),
        (review("FINDING: blocking 1"), "E-FIELD-SHAPE", 7),
        (review("FINDING: advisory " + "x" * 201), "E-FIELD-LENGTH", 7),
        (review("FINDING: blocking no check"), "E-FINDING-NO-CHECK", 7),
        (review("FINDING: advisory 1 missed"), "E-FINDING-NO-CHECK", 7),
        (review("REF: #4", "FINDING: blocking 1 names a relay"), "E-FINDING-NO-CHECK", 8),
    ),
    "_fixes": (
        (draft(BASE + ["FIXES: F1 " + "a" * 40]), "E-FIELD-FORBIDDEN", 6),
        (draft(FOLD + ["FIXES: F1 short"]), "E-FIELD-SHAPE", 6),
    ),
    "_resolves": (
        (draft(BASE + ["RESOLVE: F1 withdrawn"]), "E-FIELD-SHAPE", 6),
        (draft(BASE + ["RESOLVE: F1 closed why"]), "E-FIELD-ENUM", 6),
        (draft(BASE + ["RESOLVE: F1 withdrawn " + "x" * 201]), "E-FIELD-LENGTH", 6),
    ),
    # Both submit fixtures recognize the built-in operator address.
    "parse_ref": tuple(
        (addressed("operator", "REF: " + text), "E-REF-SPELLING", 6)
        for text in (
            "a\tb",
            "#0",
            "file:relative",
            "file:/a/../b",
            "nonsense",
            "Bad@main:a",
            "repo@main",
            "repo@-main:a",
            "repo@main:a#L5-L2",
            "repo@main:/a",
            "repo@main:a#L5-L5",
        )
    ),
}
CASES = {(function, n): case for function, rules in RULES.items()
         for n, case in enumerate(rules, start=1)}


def name_call(node):
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
        return node.func.id
    return None


def refusal_sites(source, entry="parse"):
    functions = {node.name: node for node in ast.parse(source).body
                 if isinstance(node, ast.FunctionDef)}
    seen = set()
    # Count the shared typed refusal helpers at their callers.
    helpers = {"_enum", "_shape", "_spelling"}
    todo = [entry]
    sites = {}
    while todo:
        function = todo.pop()
        if function in seen:
            continue
        seen.add(function)
        nodes = list(ast.walk(functions[function]))
        todo.extend(name for node in nodes
                    if (name := name_call(node)) in functions and
                    name not in helpers | {"_refuse"})
        lines = sorted(node.lineno for node in nodes
                       if name_call(node) in helpers or
                       (isinstance(node, ast.Raise) and
                        name_call(node.exc) not in {"address_refused", "TypeError"}))
        sites.update({(function, n): line for n, line in enumerate(lines, start=1)})
    return sites


def lint_in_process(path):
    output, errors_out = io.StringIO(), io.StringIO()
    with (patch.object(sys, "argv", [str(ADT), "lint", str(path)]),
          redirect_stdout(output), redirect_stderr(errors_out)):
        try:
            runpy.run_path(str(ADT), run_name="__main__")
        except SystemExit as done:
            return done.code, output.getvalue(), errors_out.getvalue()
    raise AssertionError("adt did not exit")


def adt_child(*args, adt=ADT):
    return subprocess.run([*CHILD_PYTHON, str(adt), *args],
                          env={}, capture_output=True, text=True, check=False, timeout=30)


def lint_in_child(path, adt=ADT):
    result = adt_child("lint", str(path), adt=adt)
    return result.returncode, result.stdout, result.stderr


def assert_lint_refusal(test, result, code, line):
    status, stdout, stderr = result
    test.assertEqual((status, stdout, len(stderr.splitlines())), (1, "", 1), stderr)
    test.assertEqual(json.loads(stderr), {"engine_code": code, "line": line})


class LocalLintTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "draft.md"

    def test_adt_lint_rule_census_complete(self):
        source = Path(header.__file__).read_text(encoding="utf-8")
        ref_source = Path(refs.__file__).read_text(encoding="utf-8")
        ref_sites = refusal_sites(ref_source, "parse_ref")
        self.assertEqual(set(refusal_sites(source) | ref_sites), set(CASES))
        # A new site with an existing error code must still require a witness.
        duplicate = source.replace(
            '    if len(body) > BODY_CAP:',
            '    if body == b"blocked":\n'
            '        raise _refuse("E-BODY-SIZE", size=len(body), limit=BODY_CAP)\n'
            '    if len(body) > BODY_CAP:', 1)
        self.assertEqual(set(refusal_sites(duplicate)) - set(CASES), {("_split", 3)})
        duplicate_ref = ref_source.replace(
            '    if _unreadable(text):',
            '    if text == "blocked":\n'
            '        _spelling(text, "new place, existing code")\n'
            '    if _unreadable(text):', 1)
        self.assertEqual(set(refusal_sites(duplicate_ref, "parse_ref")) - set(CASES),
                         {("parse_ref", 12)})

    def test_adt_lint_clean_draft_silent(self):
        self.path.write_bytes(draft())
        self.assertEqual(lint_in_child(self.path), (0, "", ""))

    def test_adt_lint_store_free(self):
        denied = AssertionError("lint touched a Store or credential dependency")
        with (patch.dict(os.environ, clear=True),
              patch.object(adt_cli, "_resolve", side_effect=denied),
              patch.object(api_client, "read_key_file", side_effect=denied),
              patch.object(api_client, "read_ready_file", side_effect=denied),
              patch.object(socket, "socket", side_effect=denied),
              patch.object(sqlite3, "connect", side_effect=denied)):
            for site, (data, code, line) in CASES.items():
                with self.subTest(site=site):
                    self.path.write_bytes(data)
                    assert_lint_refusal(self, lint_in_process(self.path), code, line)
            self.path.write_bytes(draft())
            self.assertEqual(lint_in_process(self.path), (0, "", ""))
            self.path.write_bytes(draft(BASE[:4] + ["REF: file:/unopened/readme", BASE[4],
                                                    "REF: nonsense", "REF: #0"]))
            assert_lint_refusal(self, lint_in_process(self.path), "E-REF-SPELLING", 7)
            self.path.write_bytes(draft(BASE + ["REF: nonsense", "SUBJECT: second"]))
            assert_lint_refusal(self, lint_in_process(self.path), "E-HEADER-DUPLICATE", 7)
            self.path.write_bytes(b"x" * 131072)
            assert_lint_refusal(self, lint_in_process(self.path), "E-HEADER-SIZE", None)
            self.path.write_bytes(b"x" * 131073)
            self.assertEqual(lint_in_process(self.path),
                             (1, "", '{"local":"draft_too_large"}\n'))
            self.path.unlink()
            self.assertEqual(lint_in_process(self.path),
                             (1, "", '{"local":"draft_unreadable"}\n'))

    def test_adt_lint_valid_ref_is_never_opened(self):
        target = self.path.with_name("target.txt")
        target.write_text("on-disk fixture", encoding="utf-8")
        self.path.write_bytes(draft(BASE + [f"REF: file:{target}"]))

        def deny_target(original):
            def open_path(path, *args, **kwargs):
                if isinstance(path, (str, bytes, os.PathLike)):
                    self.assertNotEqual(os.fsdecode(path), str(target), "lint opened a REF")
                return original(path, *args, **kwargs)
            return open_path

        with (patch.object(builtins, "open", side_effect=deny_target(builtins.open)),
              patch.object(io, "open", side_effect=deny_target(io.open)),
              patch.object(os, "open", side_effect=deny_target(os.open))):
            self.assertEqual(lint_in_process(self.path), (0, "", ""))

    def test_adt_lint_help_does_not_promise_admission(self):
        result = adt_child("lint", "--help")
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertIn("Exit 0 means no draft-only refusal. It does not mean submit will accept the draft.",
                      " ".join(result.stdout.split()))

    def test_adt_lint_children_write_no_bytecode(self):
        # A fresh copy of tools/ with no bytecode, so bytecode already in the
        # checkout cannot hide a write.
        tools = self.path.parent / "tools"
        shutil.copytree(ADT.parent, tools, symlinks=True,
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        adt = tools / ADT.name

        def bytecode():
            return sorted(str(found.relative_to(tools)) for found in tools.rglob("*")
                          if found.name == "__pycache__" or found.suffix == ".pyc")

        self.assertEqual(bytecode(), [])
        self.path.write_bytes(draft())
        self.assertEqual(lint_in_child(self.path, adt=adt), (0, "", ""))
        result = adt_child("lint", "--help", adt=adt)
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual(bytecode(), [])


class SubmitParityTests(test_submit.Store):
    start = test_adt_cli.AdtTests.start
    rows = test_adt_cli.AdtTests.rows
    key_path = test_adt_cli.AdtTests.key_path
    begin = test_adt_cli.AdtTests.begin
    run_command = test_adt_cli.AdtTests.run_command

    def test_adt_lint_matches_submit_per_rule(self):
        test_adt_cli.AdtTests.setUp(self)
        header_path = Path(header.__file__)
        ref_path = Path(refs.__file__)
        sites = (refusal_sites(header_path.read_text(encoding="utf-8")) |
                 refusal_sites(ref_path.read_text(encoding="utf-8"), "parse_ref"))
        candidate = self.base / "local-only.md"
        # Collect lint before starting even the in-process scratch service.
        self.assertIsNone(self.service.ready_path)
        lint_results = {}
        for site, (data, _, _) in CASES.items():
            candidate.write_bytes(data)
            lint_results[site] = lint_in_child(candidate)
        self.begin()
        for site, (data, code, line) in CASES.items():
            with self.subTest(site=site):
                try:
                    self.submit(data)
                except errors.EngineError as refused:
                    refused_line = refused.params.get("line", getattr(refused, "refusal_line", None))
                    self.assertEqual((refused.code, refused_line), (code, line))
                    frames = []
                    trace = refused.__traceback__
                    while trace is not None:
                        frame = trace.tb_frame
                        if Path(frame.f_code.co_filename) in {header_path, ref_path}:
                            frames.append((frame.f_code.co_name, trace.tb_lineno))
                        trace = trace.tb_next
                    if frames[-1][0] in {"_enum", "_shape", "_spelling"}:
                        frames.pop()
                    self.assertEqual(frames[-1], (site[0], sites[site]))
                else:
                    self.fail("submit did not refuse")
                digest = hashlib.sha256(data).hexdigest()
                rows = self.conn.execute(
                    "SELECT code, line FROM refusals WHERE draft_sha256 = ?", (digest,)
                ).fetchall()
                self.assertEqual(rows, [(code, line)])
                self.draft.write_bytes(data)
                status, out, err = test_adt_cli.AdtTests.submit(self)
                self.assertEqual((status, out), (1, ""))
                self.assertEqual(json.loads(err)["cause"]["engine_code"], code)
                self.assertEqual(self.rows(
                    "SELECT code, line FROM refusals WHERE draft_sha256 = ?", (digest,)
                ), [(code, line)])
                assert_lint_refusal(self, lint_results[site], code, line)

    def test_adt_lint_local_refusals_match_submit(self):
        test_adt_cli.AdtTests.setUp(self)
        self.begin()
        self.draft.unlink()
        for code in ("draft_unreadable", "draft_too_large"):
            with self.subTest(code=code):
                if code == "draft_too_large":
                    self.draft.write_bytes(b"x" * 131073)
                got = lint_in_child(self.draft)
                expected = test_adt_cli.AdtTests.submit(self)
                self.assertEqual(expected, (1, "", '{"local":"' + code + '"}\n'))
                self.assertEqual(got, expected)
        # The submit credential check still precedes its draft read.
        self.assertEqual(self.run_command(["submit", str(self.draft)]),
                         (1, "", '{"local":"no_session","remedy":"run adt connect"}\n'))
