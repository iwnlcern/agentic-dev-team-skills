"""Stage R entry contracts. All full-leg seams are local fakes, never live runs."""

import contextlib
import importlib.util
import inspect
import io
import json
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

TOOLS = Path(__file__).resolve().parents[1]
ROWS = ("R1", "R3", "R4", "R5", "R7", "R8", "R9", "R10", "R11", "R12", "R14")
RUN_TIME = "2026-12-03T08:00:00+00:00"
R6_DEFERRAL = {"row": "R6", "disposition": "out of 3.0", "date": "2026-12-03",
               "authority": "v3-run/SITREP-orchestrator-planner-20261113-230349.md item 1b"}


class _ForbiddenArchivePin:
    def __fspath__(self):
        raise ValueError("unit tests require a synthetic archive")


class StageR(unittest.TestCase):
    def setUp(self):
        spec = importlib.util.spec_from_file_location("stage_r_runner_test", TOOLS / "release-check.py")
        self.runner = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.runner)
        self._original_archive = self.runner.R10_ARCHIVE
        self._original_git_dir = self.runner.common_git_dir
        self.enterContext(mock.patch.object(self.runner, "common_git_dir",
                                           side_effect=ValueError("unit tests require a synthetic archive")))
        self.enterContext(mock.patch.object(self.runner, "R10_ARCHIVE", _ForbiddenArchivePin()))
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

    def _r10_staged_paths(self):
        from release_stage_r import migration

        evidence = self.home.resolve() / "evidence"
        evidence.mkdir(mode=0o700)
        source = self.home.resolve() / "fake-archive"
        (source / ".engine" / "drafts").mkdir(parents=True)
        with contextlib.closing(sqlite3.connect(source / ".engine" / "ledger.db")) as db:
            with db:
                db.execute("CREATE TABLE relays(seq INTEGER, rendered_path TEXT)")
        (source / ".engine" / "drafts" / "draft.md").write_bytes(b"synthetic draft")
        reference = migration.file_manifest(source)
        return evidence, source, reference

    def test_r10_real_entries_refuse_missing_archive_before_read(self):
        from release_stage_r import migration, operator_acts

        evidence, source, _ = self._r10_staged_paths()
        with mock.patch.object(migration, "_archive", return_value=source) as resolve, \
             mock.patch.object(migration, "file_manifest") as read, \
             mock.patch.object(migration, "_copy_private_tree") as copy, \
             mock.patch.object(self.runner.sys, "platform", "darwin"), \
             mock.patch.object(operator_acts, "has_terminal", return_value=True), \
             mock.patch.object(operator_acts, "run_rows", return_value=[]) as run, \
             mock.patch.object(self.runner, "_under_home", return_value=True) as under_home, \
             mock.patch.object(migration.Path, "home", return_value=self.home.resolve()):
            commands = (("stage-real-root", (), str(evidence)),
                        ("operator-acts", ("--real-root-copy", str(evidence), "--real-root-manifest",
                                           str(evidence / "manifest"), "--first-real-root"), "out"))
            for command, args, name in commands:
                with self.subTest(command=command):
                    code, _, errors = self.call(command, *args, name=name)
                    self.assertEqual(code, 2, errors)
                    self.assertIn("--archive-root", errors)
            for operation in (resolve, read, copy, run, under_home):
                operation.assert_not_called()
        self.assertEqual(list(evidence.iterdir()), [])
        self.assertFalse((self.home / "out").exists())

    @contextlib.contextmanager
    def _synthetic_cli_archive(self, source):
        with mock.patch.object(self.runner, "R10_ARCHIVE", Path(source.name)), \
             mock.patch.object(self.runner, "common_git_dir", return_value=source.parent / ".git"):
            yield

    def test_r10_given_source_is_checked_without_an_archive_lookup(self):
        from release_stage_r import migration

        evidence, source, _ = self._r10_staged_paths()
        run = migration.MigrationRun(mock.Mock(repo=TOOLS.parent), evidence, "head")
        with mock.patch.object(migration.Path, "resolve",
                               side_effect=AssertionError("no path can be read")), \
             mock.patch.object(migration, "_copy_private_tree") as copy:
            for entry in (lambda: migration._archive(None),
                          lambda: migration.stage_real_root(evidence, archive_root=None),
                          lambda: run.real_root(None, None, None, archive_root=None),
                          lambda: run._real_root(None, None, None, None)):
                with self.assertRaisesRegex(ValueError, "explicit archive root"):
                    entry()
            copy.assert_not_called()
        with mock.patch.object(migration.subprocess, "check_output",
                               side_effect=AssertionError("no Git lookup")):
            self.assertEqual(migration._archive(source), source)

    def test_r10_tests_refuse_the_real_archive_before_any_read(self):
        from release_stage_r import migration, operator_acts

        try:
            checkout = self._original_git_dir(TOOLS.parent).parent
        except self.runner.SetupError:
            checkout = TOOLS.parent
        given = str(checkout / self._original_archive)
        evidence, _, _ = self._r10_staged_paths()
        staged = evidence / "real-root-input"
        manifest = evidence / "real-root-source-manifest.json"
        with mock.patch.object(self.runner, "_under_home", return_value=True) as under_home, \
             mock.patch.object(migration, "stage_real_root", return_value=(staged, manifest)) as stage, \
             mock.patch.object(migration, "file_manifest") as read, \
             mock.patch.object(operator_acts, "run_rows", return_value=[]) as run, \
             mock.patch.object(operator_acts, "has_terminal", return_value=True), \
             mock.patch.object(self.runner, "_commit", return_value="head"), \
             mock.patch.object(self.runner.sys, "platform", "darwin"):
            for command, args, name in (
                ("stage-real-root", (), str(evidence)),
                ("operator-acts", ("--real-root-copy", str(staged), "--real-root-manifest", str(manifest),
                                   "--first-real-root"), "out"),
            ):
                with self.subTest(command=command):
                    code, _, errors = self.call(command, "--archive-root", given, *args, name=name)
                    self.assertEqual(code, 2, errors)
                    self.assertIn("unit tests require a synthetic archive", errors)
            # Exercise the constant guard separately when a test replaces the Git lookup.
            with mock.patch.object(self.runner, "common_git_dir", return_value=checkout / ".git"):
                code, _, errors = self.call("stage-real-root", "--archive-root", given, name=str(evidence))
                self.assertEqual(code, 2, errors)
                self.assertIn("unit tests require a synthetic archive", errors)
            for operation in (under_home, stage, read, run):
                operation.assert_not_called()

    def test_r10_cli_refuses_unpinned_archive_without_opening_it(self):
        from release_stage_r import migration

        evidence, source, _ = self._r10_staged_paths()
        with self._synthetic_cli_archive(source), \
             mock.patch.object(migration, "_archive") as resolve, \
             mock.patch.object(migration, "_copy_private_tree") as copy:
            code, _, errors = self.call("stage-real-root", "--archive-root", str(source.with_name("other")),
                                        name=str(evidence))
        self.assertEqual(code, 2, errors)
        self.assertIn("must name the pinned", errors)
        resolve.assert_not_called()
        copy.assert_not_called()

    def test_r10_operator_entry_forwards_only_the_supplied_synthetic_archive(self):
        from release_stage_r import operator_acts

        evidence, source, _ = self._r10_staged_paths()
        staged = evidence / "real-root-input"
        manifest = evidence / "real-root-source-manifest.json"
        with self._synthetic_cli_archive(source), \
             mock.patch.object(operator_acts, "has_terminal", return_value=True), \
             mock.patch.object(operator_acts, "Session") as session, \
             mock.patch.object(operator_acts, "run_rows", return_value=[]) as run, \
             mock.patch.object(self.runner, "_commit", return_value="head"), \
             mock.patch.object(self.runner.sys, "platform", "darwin"):
            code, out, errors = self.call("operator-acts", "--archive-root", str(source),
                                          "--real-root-copy", str(staged), "--real-root-manifest",
                                          str(manifest), "--first-real-root")
        self.assertEqual(code, 0, errors)
        run.assert_called_once_with(session.return_value, out.resolve(), "head", archive_root=source,
                                    copy=staged, manifest=manifest, pin=None)

    def _without_guard(self, function, original, replacement):
        source = inspect.getsource(function)
        self.assertEqual(source.count(original), 1)
        code = compile(source.replace(original, replacement), "<synthetic guard control>", "exec")
        function_code, = [item for item in code.co_consts if isinstance(item, types.CodeType)]
        mutant = types.FunctionType(function_code, function.__globals__)
        self.assertIs(mutant.__globals__, function.__globals__)
        return mutant

    def test_stage_real_root_cli_copies_synthetic_source_with_private_directories(self):
        from release_stage_r import migration

        evidence, source, reference = self._r10_staged_paths()
        with self._synthetic_cli_archive(source), \
             mock.patch.object(migration.Path, "home", return_value=self.home.resolve()), \
             mock.patch.object(self.runner.sys, "platform", "darwin"), \
             mock.patch.object(shutil, "disk_usage", return_value=mock.Mock(free=5 * sum(
                 item["size"] for item in reference.values()))):
            code, _, errors = self.call("stage-real-root", "--archive-root", str(source), name=str(evidence))
        self.assertEqual(code, 0, errors)
        copy = evidence / "real-root-input"
        manifest = evidence / "real-root-source-manifest.json"
        self.assertEqual(json.loads(manifest.read_text()), reference)
        self.assertEqual(migration.file_manifest(copy), reference)
        self.assertEqual(migration.file_manifest(source), reference)
        for folder in (copy, copy / ".engine", copy / ".engine" / "drafts"):
            self.assertEqual(stat.S_IMODE(folder.stat().st_mode), 0o700, folder)

    def test_stage_real_root_cli_refuses_below_floor_before_any_copy(self):
        from release_stage_r import migration

        evidence, source, reference = self._r10_staged_paths()
        required = 5 * sum(item["size"] for item in reference.values())
        with self._synthetic_cli_archive(source), \
             mock.patch.object(migration.Path, "home", return_value=self.home.resolve()), \
             mock.patch.object(self.runner.sys, "platform", "darwin"), \
             mock.patch.object(shutil, "disk_usage", return_value=mock.Mock(free=required - 1)):
            code, _, errors = self.call("stage-real-root", "--archive-root", str(source), name=str(evidence))
        self.assertEqual(code, 1, errors)
        self.assertIn(str(required - 1), errors)
        self.assertIn(str(required), errors)
        self.assertEqual(list(evidence.iterdir()), [])

    def test_stage_real_root_refuses_custody_failures_without_writing(self):
        from release_stage_r import migration

        controls = (
            ("platform", "restricted to the main Mac", "if sys.platform != 'darwin':", "if False:"),
            ("outside", "under the operator home", " or not evidence.is_relative_to(Path.home())", ""),
            ("mode", "mode-0700", "    _private_dir(evidence)\n", ""),
            ("alias", "must be canonical", "evidence != evidence.resolve(strict=True) or ", ""),
            ("archive", "outside the archive", "evidence == source or evidence.is_relative_to(source) or ", ""),
            ("existing", "input must be new", " or copy.exists()", ""),
        )
        for case, diagnostic, remove, replacement in controls:
            with self.subTest(case=case), tempfile.TemporaryDirectory() as temporary, \
                 mock.patch.object(self, "home", Path(temporary).resolve()):
                evidence, source, _ = self._r10_staged_paths()
                home = self.home
                if case == "outside":
                    home = self.home / "unrelated-home"
                    home.mkdir(mode=0o700)
                elif case == "mode":
                    evidence.chmod(0o755)
                elif case == "alias":
                    link = evidence.with_name("alias")
                    link.symlink_to(evidence, target_is_directory=True)
                    evidence = link
                elif case == "archive":
                    evidence = source / "evidence"
                    evidence.mkdir(mode=0o700)
                elif case == "existing":
                    (evidence / "real-root-input").mkdir(mode=0o700)
                before = tuple(sorted(evidence.iterdir()))

                def resolve(candidate):
                    self.assertEqual(candidate, source)
                    return source

                def read(candidate):
                    self.assertEqual(candidate, source)
                    return {}

                original = migration.stage_real_root
                mutant = self._without_guard(original, remove, replacement)
                with mock.patch.object(migration, "_archive", side_effect=resolve), \
                     mock.patch.object(migration, "file_manifest", side_effect=read), \
                     mock.patch.object(migration.Path, "home", return_value=home), \
                     mock.patch.object(self.runner.sys, "platform", "linux" if case == "platform" else "darwin"), \
                     mock.patch.object(migration, "_copy_private_tree") as copy:
                    copy.side_effect = AssertionError("control reached synthetic copy")
                    if case == "alias":
                        # lstat still refuses a symlink after the canonical-path guard is removed.
                        with self.assertRaisesRegex(ValueError, "mode-0700"):
                            mutant(evidence, archive_root=source)
                        copy.assert_not_called()
                    else:
                        with self.assertRaisesRegex(AssertionError, "control reached synthetic copy"):
                            mutant(evidence, archive_root=source)
                        copy.assert_called_once_with(source, evidence / "real-root-input")
                        copy.reset_mock()
                    with self.assertRaisesRegex(ValueError, diagnostic):
                        original(evidence, archive_root=source)
                    copy.assert_not_called()
                self.assertEqual(tuple(sorted(evidence.iterdir())), before)

    def test_r10_linux_row_is_held_on_the_image_grant(self):
        from release_stage_r import rows

        with mock.patch.object(rows.sys, "platform", "linux"):
            code, out, errors = self.call("stage-r", "--rows", "R10")
        self.assertEqual(code, 3, errors)
        row, = self.report(out)["rows"]
        self.assertEqual(row, {"row": "R10", "outcome": "held", "steps": [],
                               "held": ["R10 Linux operator-acts image (root's image grant)"]})

    def _run_stubbed_real_root(self, variant):
        from release_stage_r import migration

        evidence, source, reference = self._r10_staged_paths()
        copy = evidence / "copy"
        shutil.copytree(source, copy)
        for folder in (copy, copy / ".engine", copy / ".engine" / "drafts"):
            folder.chmod(0o700)
        manifest = evidence / "manifest.json"
        manifest.write_text(json.dumps(reference))
        out = evidence / "out"
        out.mkdir(mode=0o700)
        if variant == "copy":
            (copy / ".engine" / "drafts" / "draft.md").write_bytes(b"changed")
        if variant == "mode":
            (copy / ".engine" / "drafts").chmod(0o755)
        run = migration.MigrationRun(mock.Mock(repo=TOOLS.parent), out, "head")
        original_manifest = migration.file_manifest
        source_reads = 0

        def read(root):
            nonlocal source_reads
            result = original_manifest(root)
            if root == source:
                source_reads += 1
                if variant == "source" and source_reads == 2:
                    result.pop(".engine/drafts/draft.md")
            return result

        required_remaining = 4 * sum(item["size"] for item in reference.values())
        free = required_remaining - (variant == "floor")
        with mock.patch.object(migration, "file_manifest", side_effect=read), \
             mock.patch.object(shutil, "disk_usage", return_value=mock.Mock(free=free)), \
             mock.patch.multiple(run, _service_cycle=mock.DEFAULT, _move=mock.DEFAULT,
                                 _retain=mock.DEFAULT, _real_report=mock.DEFAULT,
                                 _unmark=mock.DEFAULT) as steps:
            steps["_move"].return_value = ("job", {}, {})
            result = migration.run_r10(fixture=tuple,
                                       real_root=lambda: run.real_root(copy, manifest, None, archive_root=source))
        return result, steps["_move"], copy

    def test_r10_run_refuses_unfaithful_copy_before_migration(self):
        result, move, copy = self._run_stubbed_real_root("copy")
        self.assertEqual(result.outcome, "fail")
        self.assertEqual([step.step for step in result.steps if step.exit], ["copy faithful"])
        self.assertTrue(copy.is_dir())
        move.assert_not_called()

    def test_r10_run_refuses_input_with_a_nonprivate_subdirectory(self):
        from release_stage_r import migration

        with tempfile.TemporaryDirectory() as temporary, \
             mock.patch.object(self, "home", Path(temporary).resolve()), \
             mock.patch.object(migration, "_check_private_tree", return_value=None) as guard:
            unguarded, unguarded_move, unguarded_copy = self._run_stubbed_real_root("mode")
        self.assertEqual(unguarded.outcome, "pass")
        guard.assert_called_once_with(unguarded_copy)
        unguarded_move.assert_called_once()
        result, move, copy = self._run_stubbed_real_root("mode")
        self.assertEqual(result.outcome, "fail")
        failed, = [step for step in result.steps if step.exit]
        self.assertIn("mode-0700", failed.observed)
        self.assertIn(".engine/drafts", failed.observed)
        self.assertTrue(copy.exists())
        move.assert_not_called()

    def test_r10_run_fails_when_the_source_changes(self):
        result, move, _ = self._run_stubbed_real_root("source")
        self.assertEqual(result.outcome, "fail")
        self.assertEqual([step.step for step in result.steps if step.exit], ["source unchanged"])
        move.assert_called_once()

    def test_r10_run_accepts_the_floor_boundary_and_stops_before_migration_below_it(self):
        for variant, outcome in (("floor", "fail"), ("clean", "pass")):
            with self.subTest(variant=variant), tempfile.TemporaryDirectory() as temporary, \
                 mock.patch.object(self, "home", Path(temporary)):
                result, move, copy = self._run_stubbed_real_root(variant)
                self.assertEqual(result.outcome, outcome)
                if outcome == "fail":
                    self.assertEqual([step.step for step in result.steps if step.exit], ["real root free space"])
                    move.assert_not_called()
                    self.assertTrue(copy.is_dir())
                else:
                    move.assert_called_once()

    def test_r10_accounting_accepts_each_class_and_reports_nonledger_files(self):
        from release_stage_r import migration

        ledger = ("imported.md", "duplicated.md", "refused.md")
        copied = ".engine/drafts/x"
        steps = migration.accounting_checks({"imported": 1, "deduplicated": 1, "refused": 1},
                                            ("refused.md",), ledger, (*ledger, copied), (copied,))
        self.assertEqual([step.exit for step in steps], [0, 0])
        self.assertEqual(steps[1].observed["copied, not imported"], [copied])

    def test_r10_real_root_retained_copies_use_private_directories(self):
        from relay_engine import store_layout
        from release_stage_r import migration

        evidence, work, reference = self._r10_staged_paths()
        store = evidence / "store"
        (store / "projects" / "project").mkdir(parents=True)
        ledger = store / "projects" / "project" / "ledger.sqlite3"
        with contextlib.closing(sqlite3.connect(ledger)) as db:
            with db:
                db.execute("CREATE TABLE imported_relays(id INTEGER)")
        run = migration.MigrationRun(mock.Mock(repo=TOOLS.parent), evidence, "head")
        with mock.patch.object(store_layout, "ledger_path", return_value=ledger):
            retained = run._retain(evidence, store, work, "job", {"project_id": "project"},
                                   reference, private_copy=True)
        for folder in (retained, *[path for path in retained.rglob("*") if path.is_dir()]):
            self.assertEqual(stat.S_IMODE(folder.stat().st_mode), 0o700, folder)
        self.assertEqual(migration.file_manifest(retained / "legacy"), reference)

    def test_r10_scope_check_rejects_wrapper_writes_to_relays_and_outside_scratch(self):
        from release_stage_r import migration

        home = self.home.resolve()
        for kind in ("relay", "seat", "key", "slip", "approval", "outside"):
            with self.subTest(kind=kind):
                out = home / kind
                out.mkdir(mode=0o700)
                run = migration.MigrationRun(mock.Mock(repo=TOOLS.parent), out, "head")

                def bad_fixture():
                    area = run._area("fixture")
                    path = {"relay": "invented.md", "seat": "seats", "key": "fake.key",
                            "slip": "fake.slip", "approval": "approvals"}.get(kind)
                    destination = home / "outside.txt" if path is None else area / path
                    destination.write_bytes(b"synthetic data")

                with mock.patch.object(run, "_fixtures", side_effect=bad_fixture):
                    steps = run.fixtures()
                self.assertEqual([step.step for step in steps if step.exit], ["R10 write scope"])
                self.assertEqual(list((out / "fixture").iterdir()), [])
                self.assertFalse((home / "outside.txt").exists())

    def test_r10_scope_refuses_writable_v3_ledger_after_read_only_open(self):
        from release_stage_r import migration

        for operation in ("file", "sqlite"):
            with self.subTest(operation=operation):
                home = self.home.resolve()
                out = home / operation
                store = out / "fixture" / "store"
                target = store / "projects" / "synthetic" / "ledger.sqlite3"
                target.parent.mkdir(parents=True)
                with contextlib.closing(sqlite3.connect(target)) as conn:
                    conn.execute("CREATE TABLE witness(id INTEGER)")
                original = target.read_bytes()
                run = migration.MigrationRun(mock.Mock(repo=TOOLS.parent), out, "head")

                def fixture():
                    with contextlib.closing(run._read_stopped_ledger(target)) as conn:
                        self.assertEqual(conn.execute("SELECT count(*) FROM witness").fetchone(), (0,))
                    if operation == "file":
                        target.write_bytes(b"unexpected harness change")
                    else:
                        with contextlib.closing(sqlite3.connect(target)) as conn:
                            with conn:
                                conn.execute("INSERT INTO witness VALUES(1)")

                with mock.patch.object(run, "_fixtures", side_effect=fixture):
                    result = migration.run_r10(fixture=run.fixtures, real_root=None)
                self.assertEqual(result.outcome, "fail")
                denied, = [step for step in result.steps if step.exit]
                self.assertEqual(denied.step, "R10 write scope")
                self.assertEqual(denied.observed["denied"][0]["path"], str(target))
                self.assertEqual(target.read_bytes(), original)

    def test_r10_scope_reports_the_boundary_of_child_observation(self):
        from release_stage_r import migration

        run = migration.MigrationRun(mock.Mock(repo=TOOLS.parent), self.home.resolve(), "head")
        with mock.patch.object(run, "_fixtures", return_value=None):
            scope, = run.fixtures()
        self.assertIn("child writes outside argument targets are not observed", scope.expected)

    def test_r10_scope_reports_the_sql_statement_audit_limit(self):
        from release_stage_r import migration

        run = migration.MigrationRun(mock.Mock(repo=TOOLS.parent), self.home.resolve(), "head")
        with mock.patch.object(run, "_fixtures", return_value=None):
            scope, = run.fixtures()
        self.assertIn("SQLite statements such as ATTACH and VACUUM INTO are not audited.", scope.expected)

    def test_r10_scope_does_not_allow_a_non_uri_connect_with_mode_ro_text(self):
        from release_stage_r import write_scope

        area = self.home.resolve() / "fixture"
        target = area / "store" / "synthetic.sqlite3"
        target.parent.mkdir(parents=True)
        with contextlib.closing(sqlite3.connect(target)) as conn:
            conn.execute("CREATE TABLE witness(id INTEGER)")
        scope = write_scope.WriteScope(area, TOOLS.parent)
        with scope.observe(), self.assertRaises(write_scope.ScopeViolation):
            with contextlib.closing(sqlite3.connect(target.as_uri() + "?mode=ro", uri=False)):
                self.fail("a non-URI connect used the read-only bypass")
        self.assertEqual(scope.denied[0]["path"], str(target))

    def test_r10_scope_blocks_an_unnamed_child_process(self):
        from release_stage_r import migration

        run = migration.MigrationRun(mock.Mock(repo=TOOLS.parent), self.home.resolve(), "head")
        executed = self.home / "test-witness"
        command = (sys.executable, "-B", "-c",
                   "import pathlib,sys; pathlib.Path(sys.argv[1]).touch()", str(executed))

        def fixture():
            area = run._area("fixture")
            subprocess.run(command, cwd=area, check=True)

        with mock.patch.object(run, "_fixtures", side_effect=fixture):
            steps = run.fixtures()
        self.assertEqual([step.step for step in steps if step.exit], ["R10 write scope"])
        self.assertEqual(steps[-1].observed["denied"][0]["operation"], "subprocess.Popen")
        self.assertFalse(executed.exists())

    def test_r10_scope_allows_disposable_ledger_copy_and_cleanup(self):
        from release_stage_r import migration

        run = migration.MigrationRun(mock.Mock(repo=TOOLS.parent), self.home.resolve(), "head")
        areas = []

        def fixture():
            area = run._area("fixture")
            areas.append(area)
            with run._store_read_scratch(area):
                with tempfile.TemporaryDirectory(prefix="copied-ledger-") as temporary:
                    ledger = Path(temporary) / "ledger.db"
                    ledger.write_bytes(b"synthetic ledger")
                    self.assertTrue(ledger.is_relative_to(area))

        with mock.patch.object(run, "_fixtures", side_effect=fixture):
            steps = run.fixtures()
        self.assertEqual([step.exit for step in steps], [0])
        self.assertGreater(steps[0].observed["checked Python writes"], 0)
        self.assertEqual(list(areas[0].iterdir()), [])

    def test_r10_operator_scope_rejects_a_different_foreground_launcher(self):
        from release_stage_r import write_scope

        area = self.home / "real-root"
        area.mkdir()
        scope = write_scope.WriteScope(area, TOOLS.parent)
        argv = (sys.executable, "-c", "pass", "3", sys.executable, str(TOOLS / "adt"), "store", "unmark")
        with scope.observe(), self.assertRaisesRegex(write_scope.ScopeViolation, "unlisted harness child"):
            with write_scope.permit_r10_child("operator", argv, area):
                pass
        self.assertIsNone(scope.allowed_child)

    def test_r10_scope_gives_checked_child_the_step_scratch(self):
        from release_stage_r import migration, operator_acts

        out = self.home.resolve()
        child = mock.Mock(return_value=mock.Mock(returncode=0))
        session = operator_acts.Session(TOOLS.parent, terminal=lambda: True, run=child, scratch=out)
        run = migration.MigrationRun(session, out, "head")

        def fixture():
            area = run._area("fixture")
            run._act(area / "store", "store", "migrate", "undo", "job")

        with mock.patch.object(run, "_fixtures", side_effect=fixture):
            steps = run.fixtures()
        self.assertEqual([step.exit for step in steps], [0, 0])
        _, options = child.call_args
        self.assertEqual(options["cwd"], out / "fixture")
        self.assertEqual(options["env"]["TMPDIR"], str(out / "fixture"))
        self.assertEqual(options["env"]["PYTHONDONTWRITEBYTECODE"], "1")

    def test_r10_scope_refuses_an_outside_product_target_before_dispatch(self):
        from release_stage_r import migration

        home = self.home.resolve()
        out = home / "out"
        out.mkdir(mode=0o700)
        session = mock.Mock(repo=TOOLS.parent)
        run = migration.MigrationRun(session, out, "head")
        with mock.patch.object(run, "_fixtures", side_effect=lambda: run._act(
                home / "outside", "store", "migrate", "undo", "job")):
            steps = run.fixtures()
        session.act.assert_not_called()
        self.assertEqual([step.step for step in steps if step.exit], ["R10 write scope"])
        self.assertEqual(steps[-1].observed["denied"][0]["reason"],
                         "product write target outside the step scratch")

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

    def test_r10_continue_passes_the_isolated_seal_root(self):
        from relay_engine import store_cli
        from release_stage_r import migration, rows

        home = self.home.resolve()
        session = mock.Mock(repo=TOOLS.parent)
        session.act.side_effect = lambda *args: rows.StepRecord("checked act", args, 0, "pass", "pass")
        run = migration.MigrationRun(session, home, "test-head")
        fixture = home / "fixture"
        store = fixture / "store"
        seal = fixture / "approval-seal"

        @contextlib.contextmanager
        def legacy(area, name):
            path = area / name
            path.mkdir()
            yield path, lambda: migration.file_manifest(path)

        with mock.patch.multiple(run, _service_cycle=mock.DEFAULT, _legacy=legacy,
                                 _retain=mock.DEFAULT, _unmark=mock.DEFAULT) as helpers, \
             mock.patch.object(store_cli, "find_started", side_effect=[("job",), ("undo-job",)]), \
             mock.patch.object(store_cli, "_job_state", return_value=("cutover", {}, None)):
            result = run.fixtures()
        self.assertFalse(any(step.exit for step in result))
        self.assertEqual([call.kwargs["seal_root"]
                          for call in helpers["_service_cycle"].call_args_list], [seal, seal])
        continues = [call.args for call in session.act.call_args_list
                     if call.args[:3] == ("store", "migrate", "continue")]
        self.assertEqual(continues, [
            ("store", "migrate", "continue", job, "--seal-root", str(seal),
             "--store-root", str(store)) for job in ("job", "undo-job")
        ])

    def test_r10_fixture_uses_checked_commands_after_service_stop(self):
        from release_stage_r import migration, rows

        session = mock.Mock(repo=TOOLS.parent)
        events = []
        cycles = []
        run = migration.MigrationRun(session, self.home, "test-head")

        def cycle(area, store, anchor, *, seal_root, initialize=False):
            cycles.append((store, seal_root, initialize))
            events.append("initialize and stop" if initialize else "restart and stop")

        @contextlib.contextmanager
        def legacy(area, name):
            root = area / name
            root.mkdir()
            (root / "f").write_bytes(b"fixture")
            def notice():
                events.append("notice and stop " + name)
                return migration.file_manifest(root)

            yield root, notice

        def move(store, work, name, *, seal_root, notice):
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
        self.assertEqual([step.step for step in result], ["checked undo", "undo returns the second legacy root unchanged", "R10 write scope"])
        self.assertFalse(any(step.exit for step in result))
        self.assertEqual(events, ["initialize and stop", "start r10-fixture", "notice and stop r10fixture",
                                  "continue r10-fixture", "restart and stop", "retain", "refuse unmark",
                                  "start r10-undo", "notice and stop r10undo", "continue r10-undo", "undo"])
        area = self.home / "fixture"
        self.assertEqual(cycles, [(area / "store", area / "approval-seal", True),
                                  (area / "store", area / "approval-seal", False)])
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
