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
ROWS = ("R1", "R3", "R4", "R5", "R6", "R7", "R8", "R9", "R10", "R11", "R12")


class StageR(unittest.TestCase):
    def setUp(self):
        spec = importlib.util.spec_from_file_location("stage_r_runner_test", TOOLS / "release-check.py")
        self.runner = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.runner)
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.environ = {"HOME": str(self.home)}
        self.enterContext(mock.patch.object(sys, "path", [str(TOOLS), *sys.path]))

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

    def report(self, out):
        files = list(out.glob("*.json"))
        self.assertEqual(len(files), 1, files)
        return json.loads(files[0].read_text())

    def test_aliases_and_named_selection(self):
        for command, selection, names in (
            ("consumers", (), ("R1", "R3", "R4")),
            ("docs", (), ("R6",)),
            ("frank", (), ("R5",)),
            ("stage-r", ("--rows", "R8,R7"), ("R8", "R7")),
        ):
            with self.subTest(command=command):
                code, out, _ = self.call(command, *selection, name=command)
                self.assertEqual(code, 3)
                self.assertEqual(tuple(row["row"] for row in self.report(out)["rows"]), names)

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

                registry = (rows.Row("R7", (), run_row),)
                with mock.patch.object(self.runner, "_run_host", side_effect=full):
                    with mock.patch.object(rows, "ROWS", registry):
                        code, out, _ = self.call("all", name=f"{failed_leg}-{row_outcome}")
                self.assertEqual(code, expected)
                self.assertEqual(events, ["full", "row"])
                result = self.report(out)
                self.assertEqual(result["legs"], legs)
                self.assertEqual(result["exit"], expected)
                self.assertEqual(result["rows"][0]["outcome"], row_outcome)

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
