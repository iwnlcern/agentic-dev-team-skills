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

    def _unmark_case(self, mutate, *, code=1, diagnostic="store-unmark-no-offer"):
        from release_stage_r import migration, rows

        work = self.home / "legacy"
        store = self.home / "store"
        retained = self.home / "retained"
        for root in (work, store, retained):
            root.mkdir()
            (root / "relay.md").write_bytes(b"original")
        lock = store / "api-service.lock"
        lock.touch(mode=0o600)
        job = "019a7850-0000-7000-8000-000000000001"

        def refused(*args):
            self.assertEqual(args, ("store", "unmark", job, "--store-root", str(store)))
            mutate(work, lock, retained)
            return rows.StepRecord("adt store unmark", args, code,
                                   {"diagnostic": diagnostic, "job": job}, "refused")

        session = mock.Mock()
        session.act.side_effect = refused
        steps = migration.check_unmark(session, job, store, work, retained)
        row = rows.RowResult("R10", "fail" if any(step.exit for step in steps) else "pass", steps, ())
        return rows.exit_status([row]), {step.step: step for step in steps}

    def test_r10_unmark_unexpected_write_fails_the_row_and_exit(self):
        status, steps = self._unmark_case(lambda work, *_: (work / "relay.md").write_bytes(b"changed"))
        self.assertEqual(status, 1)
        self.assertEqual(steps["unmark writes nothing"].exit, 1)
        self.assertEqual(steps["unmark no-offer refusal"].exit, 0)

    def test_r10_unmark_leftover_lock_record_fails_the_row_and_exit(self):
        status, steps = self._unmark_case(lambda _, lock, __: lock.write_bytes(b"holder record"))
        self.assertEqual(status, 1)
        self.assertEqual(steps["unmark writes nothing"].exit, 1)

    def test_r10_unmark_accepts_only_working_store_lock_times(self):
        def lock_cycle(_, lock, __):
            lock.write_bytes(b"holder record")
            lock.write_bytes(b"")

        status, steps = self._unmark_case(lock_cycle)
        self.assertEqual(status, 0)
        self.assertEqual(set(steps), {"unmark no-offer refusal", "unmark writes nothing",
                                     "unmark retained copy unchanged"})

    def test_r10_unmark_rejects_a_different_failure(self):
        status, steps = self._unmark_case(lambda *_: None, diagnostic="store-locked")
        self.assertEqual(status, 1)
        self.assertEqual(steps["unmark no-offer refusal"].exit, 1)

    def test_r10_unmark_retained_change_fails_the_row_and_exit(self):
        status, steps = self._unmark_case(lambda _, __, retained: (retained / "relay.md").write_bytes(b"changed"))
        self.assertEqual(status, 1)
        self.assertEqual(steps["unmark retained copy unchanged"].exit, 1)

    def test_r10_real_root_reports_input_failures_before_migration(self):
        from release_stage_r import migration

        source = self.home / "source"
        work = self.home / "work"
        for root in (source, work):
            root.mkdir()
            (root / "x").write_bytes(b"original")
        reference = migration.file_manifest(source)
        (work / "x").write_bytes(b"modified")
        copied = migration.manifest_check("copy faithful", reference, migration.file_manifest(work))
        self.assertEqual(copied.exit, 1)
        (source / "x").write_bytes(b"modified")
        unchanged = migration.manifest_check("source unchanged", reference, migration.file_manifest(source))
        self.assertEqual(unchanged.exit, 1)
        floor = migration.space_check(reference, free=39)
        self.assertEqual(floor.exit, 1)
        self.assertEqual(floor.observed, {"free_bytes": 39, "required_bytes": 40})

    def test_r10_real_root_reports_incomplete_accounting(self):
        from release_stage_r import migration

        steps = migration.accounting_checks({"imported": 1, "deduplicated": 0, "refused": 0}, (),
                                            ("a.md", "b.md"), ("a.md", "b.md", ".engine/drafts/x"), ())
        self.assertEqual([step.exit for step in steps], [1, 1])

    def test_r10_real_root_reports_changed_blocking_items(self):
        from release_stage_r import migration

        for observed in (["new"], [], ["old", "new"]):
            with self.subTest(observed=observed):
                self.assertEqual(migration.pin_check(["old"], observed).exit, 1)
        self.assertEqual(migration.pin_check(["old"], ["old"]).exit, 0)

    def test_r10_missing_real_root_does_not_skip_the_fixture(self):
        from release_stage_r import migration, rows

        witness = rows.StepRecord("fixture migration", (), 0, "fixture passed", "pass")
        fixture = mock.Mock(return_value=(witness,))
        result = migration.run_r10(fixture=fixture, real_root=None)
        fixture.assert_called_once_with()
        self.assertEqual(result.outcome, "held")
        self.assertEqual(result.steps, (witness,))
        self.assertIn("real-root copy and manifest", result.held[0])
        self.assertEqual(rows.exit_status([result]), 3)

    def test_r10_failed_fixture_is_not_hidden_by_a_missing_real_root(self):
        from release_stage_r import migration, rows

        failed = rows.StepRecord("fixture migration", (), 1, "fixture failed", "pass")
        result = migration.run_r10(fixture=lambda: (failed,), real_root=None)
        self.assertEqual(rows.exit_status([result]), 1)
        self.assertEqual(result.steps, (failed,))

    def test_r10_checks_the_fixture_before_the_real_root(self):
        from release_stage_r import migration, rows

        order = []

        def run(name):
            order.append(name)
            return (rows.StepRecord(name, (), 0, "pass", "pass"),)

        result = migration.run_r10(fixture=lambda: run("fixture"), real_root=lambda: run("real-root"))
        self.assertEqual(order, ["fixture", "real-root"])
        self.assertEqual(rows.exit_status([result]), 0)
        self.assertEqual([step.step for step in result.steps], order)

    def test_r10_fixture_uses_checked_commands_after_service_stop(self):
        from release_stage_r import migration, rows

        session = mock.Mock(repo=TOOLS.parent)
        events = []
        run = migration.MigrationRun(session, self.home, "test-head")

        def cycle(area, store, anchor, *, initialize=False):
            events.append("initialize and stop" if initialize else "restart and stop")
            store.mkdir(exist_ok=True)

        @contextlib.contextmanager
        def legacy(area, name):
            root = area / name
            root.mkdir()
            (root / "f").write_bytes(b"fixture")
            def notice():
                events.append("notice and stop " + name)
                return migration.file_manifest(root)

            yield root, notice

        def move(store, work, name, *, notice):
            events.append("start " + name)
            source = notice()
            events.append("continue " + name)
            return name, {"project_id": "project"}, source

        def retain(*args):
            events.append("retain")
            return self.home

        def unmark(*args):
            events.append("refuse unmark")

        def act(*args):
            events.append("undo")
            return rows.StepRecord("checked undo", args, 0, "pass", "pass")

        session.act.side_effect = act
        with mock.patch.multiple(run, _service_cycle=cycle, _legacy=legacy, _move=move,
                                 _retain=retain, _unmark=unmark):
            result = run.fixtures()
        self.assertEqual([step.step for step in result], ["checked undo", "undo returns the second legacy root unchanged"])
        self.assertFalse(any(step.exit for step in result))
        self.assertEqual(events, ["initialize and stop", "start r10-fixture", "notice and stop r10fixture",
                                  "continue r10-fixture", "restart and stop", "retain", "refuse unmark",
                                  "start r10-undo", "notice and stop r10undo", "continue r10-undo", "undo"])
        args = session.act.call_args.args
        self.assertEqual(args[:5], ("store", "migrate", "undo", "r10-undo", "--store-root"))
        self.assertTrue(Path(args[-1]).is_relative_to(self.home))

    def test_r10_failing_control_reaches_operator_acts_report_and_exit(self):
        from release_stage_r import migration, operator_acts, rows

        failed = rows.StepRecord("unmark writes nothing", (), 1, {"working copy": ["changed"]}, "no write")
        with mock.patch.object(operator_acts, "has_terminal", return_value=True), \
             mock.patch.object(self.runner.sys, "platform", "darwin"), \
             mock.patch.object(migration.MigrationRun, "fixtures", return_value=(failed,)):
            code, out, _ = self.call("operator-acts")
        self.assertEqual(code, 1)
        report = json.loads((out / "operator-acts.json").read_text())
        self.assertEqual(report["exit"], 1)
        self.assertEqual(report["rows"][0]["steps"][0]["observed"], {"working copy": ["changed"]})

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
