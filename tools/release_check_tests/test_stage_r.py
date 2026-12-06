"""Stage R entry contracts. All full-leg seams are local fakes, never live runs."""

import contextlib
import importlib.util
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

TOOLS = Path(__file__).resolve().parents[1]
ROWS = ("R1", "R3", "R4", "R5", "R7", "R8", "R9", "R10", "R11", "R12", "R14")
RUN_TIME = "2026-12-03T08:00:00+00:00"
R6_DEFERRAL = {"row": "R6", "disposition": "out of 3.0", "date": "2026-12-03",
               "authority": "v3-run/SITREP-orchestrator-planner-20261113-230349.md item 1b"}


class StageR(unittest.TestCase):
    def setUp(self):
        spec = importlib.util.spec_from_file_location("stage_r_runner_test", TOOLS / "release-check.py")
        self.runner = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.runner)
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.environ = {"HOME": str(self.home)}
        self.enterContext(mock.patch.object(sys, "path", [str(TOOLS), *sys.path]))
        self.enterContext(mock.patch.object(self.runner, "_now", return_value=RUN_TIME))

    def call(self, command, *args, name="out"):
        out = self.home / name
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors):
            try:
                code = self.runner.main([command, "--out", str(out), *args], environ=self.environ)
            except SystemExit as error:
                code = error.code
        return code, out, errors.getvalue()

    def test_default_rows_held_without_running_anything(self):
        with mock.patch.object(self.runner, "_run_host") as full:
            code, out, _ = self.call("stage-r", "--rows", "all")
        self.assertEqual(code, 3)
        full.assert_not_called()
        result = self.report(out)
        self.assertEqual(tuple(row["row"] for row in result["rows"]), ROWS)
        for row in result["rows"]:
            with self.subTest(row=row["row"]):
                self.assertEqual(row["outcome"], "held")
                self.assertTrue(row["held"])
                self.assertEqual(row["steps"], [])
        frank = next(row for row in result["rows"] if row["row"] == "R5")
        self.assertIn("Frank runner path and flags", frank["held"])
        self.assertNotIn("deferrals", result)

    def report(self, out):
        files = list(out.glob("*.json"))
        self.assertEqual(len(files), 1, files)
        return json.loads(files[0].read_text())

    def test_aliases_and_named_selection(self):
        for command, selection, names in (
            ("consumers", (), ("R1", "R3", "R4")),
            ("docs", (), ("R14",)),
            ("frank", (), ("R5",)),
            ("stage-r", ("--rows", "R8,R7"), ("R8", "R7")),
        ):
            with self.subTest(command=command):
                code, out, _ = self.call(command, *selection, name=command)
                self.assertEqual(code, 3)
                self.assertEqual(tuple(row["row"] for row in self.report(out)["rows"]), names)

    def test_docs_reports_r14_gates_and_one_dated_r6_deferral(self):
        code, out, _ = self.call("docs")
        self.assertEqual(code, 3)
        report = self.report(out)
        self.assertEqual(report["deferrals"], [R6_DEFERRAL])
        row, = report["rows"]
        self.assertEqual((row["row"], row["outcome"], row["steps"]), ("R14", "held", []))
        self.assertEqual(row["held"], [
            "G12 isolated start (Packet A and first-project gate)",
            "adt seat claim", "adt seat issue", "Adapter ringing doorbell (Task 7)",
            "adt connect --list (Adapter Task 8)", "Kit shipped setup and delivery text (Units 3 and 4)",
            "Platform step 2 of Authority r22 section 1.10 with Kit's template edits",
        ])

    def test_explicit_r6_is_refused_without_creating_results(self):
        code, out, errors = self.call("stage-r", "--rows", "R6")
        self.assertEqual(code, 2)
        self.assertIn("unknown row 'R6'", errors)
        self.assertFalse(out.exists())

    def test_unknown_row_is_a_usage_error_without_output(self):
        code, out, errors = self.call("stage-r", "--rows", "R1,UNKNOWN_CASE")
        self.assertEqual(code, 2)
        self.assertIn("unknown row", errors)
        self.assertIn("UNKNOWN_CASE", errors)
        self.assertFalse(out.exists())

    def test_existing_output_is_not_replaced_or_reused(self):
        code, out, _ = self.call("docs")
        self.assertEqual(code, 3)
        (path,) = out.glob("*.json")
        original = path.read_bytes()
        code, _, errors = self.call("all")
        self.assertEqual(code, 2)
        self.assertIn("new directory", errors)
        self.assertEqual(path.read_bytes(), original)
        self.assertFalse((out / "full").exists())

    def test_outside_home_is_refused_before_any_run(self):
        self.environ["HOME"] = str(self.home / "private-home")
        code, out, errors = self.call("docs")
        self.assertEqual(code, 2)
        self.assertIn("$HOME", errors)
        self.assertFalse(out.exists())

    def test_legacy_full_routes_unchanged(self):
        pin = "sha256:" + "a" * 64
        with mock.patch.object(self.runner, "_run_host", return_value=27) as full:
            code, out, _ = self.call("full", "--leg", "mac", "--workers", "2", "--cap-seconds", "9",
                                     "--image", pin)
        self.assertEqual(code, 27)
        args = full.call_args.args[0]
        self.assertEqual((args.command, args.out, args.leg, args.workers, args.cap_seconds,
                          args.image, args.release), ("full", str(out), "mac", 2, 9, pin, False))

    def test_all_retains_full_leg_outcomes_and_failure_beats_held_or_pass(self):
        from release_stage_r import rows

        for failed_leg, row_outcome, expected in (
            ("mac", "pass", 1), ("linux", "held", 1), (None, "held", 3),
            (None, "fail", 1), (None, "pass", 0),
        ):
            with self.subTest(failed_leg=failed_leg, row_outcome=row_outcome):
                events = []
                legs = {name: {"exit": int(name == failed_leg), "results": name + "/results.json"}
                        for name in ("mac", "linux")}

                def full(args, *_):
                    self.assertEqual((args.command, args.leg, args.release), ("full", "both", True))
                    directory = Path(args.out)
                    directory.mkdir()
                    (directory / "release-check.json").write_text(json.dumps({"legs": legs}))
                    events.append("full")
                    return int(failed_leg is not None)

                def run_row():
                    events.append("row")
                    return rows.RowResult("R7", row_outcome, (), ("gate",) if row_outcome == "held" else ())

                def run_docs():
                    events.append("R14")
                    return rows.RowResult("R14", "pass", (), ())

                registry = (rows.Row("R7", (), run_row), rows.Row("R14", (), run_docs))
                with mock.patch.object(self.runner, "_run_host", side_effect=full):
                    with mock.patch.object(rows, "ROWS", registry):
                        code, out, _ = self.call("all", name=f"{failed_leg}-{row_outcome}")
                self.assertEqual(code, expected)
                self.assertEqual(events, ["full", "row", "R14"])
                result = self.report(out)
                self.assertEqual(result["legs"], legs)
                self.assertEqual(result["exit"], expected)
                self.assertEqual(result["rows"][0]["outcome"], row_outcome)
                self.assertEqual([row["row"] for row in result["rows"]], ["R7", "R14"])
                self.assertEqual(result["deferrals"], [R6_DEFERRAL])

    def test_full_preflight_refusal_keeps_both_legs_not_run(self):
        pin = "sha256:" + "b" * 64
        with mock.patch.object(self.runner, "_run_host", return_value=2) as full:
            code, out, _ = self.call("all", "--image", pin)
        self.assertEqual(code, 1)
        self.assertEqual(full.call_args.args[0].image, pin)
        report = self.report(out)
        self.assertEqual(report["full_exit"], 2)
        self.assertEqual(report["legs"], {
            "mac": {"exit": None, "results": None},
            "linux": {"exit": None, "results": None},
        })

    def test_frank_handoff_does_not_unlock_unbuilt_row(self):
        code, out, _ = self.call("frank", "--frank-runner", "/not-executed", "--frank-arg=--flag")
        self.assertEqual(code, 3)
        row = self.report(out)["rows"][0]
        self.assertNotIn("Frank runner path and flags", row["held"])
        self.assertEqual(row["held"], ["R5 isolated Frank check (Task 10)"])
        self.assertEqual(row["steps"], [])

    def test_harness_handoff_is_only_r4s_and_requires_all_three_inputs(self):
        gate = "Harness copied workspace, r17 seam manifest and named mismatch witness"
        inputs = ("--harness-workspace", "/fixture/workspace", "--harness-manifest", "/fixture/r17.json",
                  "--harness-mismatch-witness", "version_or_schema")
        for n, (args, missing) in enumerate((((), True), (inputs[:-2], True), (inputs, False))):
            with self.subTest(args=args), mock.patch.object(self.runner, "_run_host") as full:
                code, out, _ = self.call("consumers", *args, name=f"handoff-{n}")
                self.assertEqual(code, 3)
                full.assert_not_called()
                result = {row["row"]: row for row in self.report(out)["rows"]}
                self.assertTrue(all(row["outcome"] == "held" and not row["steps"] for row in result.values()))
                self.assertNotIn(gate, result["R1"]["held"])
                self.assertNotIn(gate, result["R3"]["held"])
                self.assertEqual(gate in result["R4"]["held"], missing)
                self.assertIn("R4 harness manifest refusal (Task 8)", result["R4"]["held"])

    def test_missing_gate_never_calls_row_callback(self):
        from release_stage_r import rows

        callback = mock.Mock(side_effect=AssertionError("held row ran"))
        registry = (rows.Row("R7", ("absent gate",), callback),)
        with mock.patch.object(rows, "ROWS", registry):
            code, out, _ = self.call("stage-r", "--rows", "R7")
        self.assertEqual(code, 3)
        self.assertEqual(self.report(out)["rows"][0]["held"], ["absent gate"])
        callback.assert_not_called()


if __name__ == "__main__":
    unittest.main()
