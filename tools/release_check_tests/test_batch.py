"""Focused contracts for the maintained batch driver."""

from pathlib import Path
from contextlib import redirect_stderr
import io
import json
import os
import re
import signal
import sys
import subprocess
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from test_release_check import REPO, rc
sys.path.insert(0, str(REPO / "tools"))
try:
    from relay_engine import approval_seal

    try:
        import release_check_batch as batch
    except ModuleNotFoundError as exc:
        if exc.name != "release_check_batch":
            raise
        batch = None
finally:
    sys.path.pop(0)

ID = "sha256:" + "a" * 64
BASE = "b" * 40
DONOR = "c" * 40
TREE = "d" * 40
REPLAY = "e" * 40
TEST_PROGRESS_S = 30
HOST = {"os": "Linux", "python": "3.11.2", "git": "git version 2.39.5", "uid": 1000}


class BatchTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.root = Path(self.dir.name)
        seal_path = patch.object(approval_seal, "production_root", return_value=self.root / "fixture-seal")
        seal_path.start()
        self.addCleanup(seal_path.stop)
        self.config = {
            "base": BASE,
            "members": [{"name": "fixture", "donor": DONOR, "tree": TREE}],
            "entry_modules": {"relay_engine.tests.test_one": ["fixture"]},
            "kit_modules": ["test_kit_one"],
            "native_base": str(self.root / "native-base"),
            "differences": {},
            "native": {"host": "debianHome", "expected": HOST},
            "image": ID,
        }

    def test_cli_admission_resolves_on_caller_path_and_pins_the_child_environment(self):
        repo = self.root / "fixture-repo"
        repo.mkdir()
        home = self.root / "home"
        evidence = home / "evidence"
        path = self.root / "caller-bin"
        path.mkdir()
        validator = path / "claude"
        validator.write_text(f"#!{sys.executable}\nimport os\n"
                             "if os.environ.get('BATCH_WITNESS') == 'caller': print('2.0 fixture')\n")
        validator.chmod(0o700)
        docker = path / "docker"
        docker.write_text(f"#!{sys.executable}\nprint('{ID} linux/arm64')\n")
        docker.chmod(0o700)
        config = self.root / "batch.json"
        batch.write_json(config, self.config)
        env = {"PATH": str(path), "HOME": str(home), "DOCKER": str(docker), "BATCH_WITNESS": "caller"}
        release = batch.Batch(rc, repo, evidence, self.config, env)
        self.stage_receipt(release, "assembly")
        real_space, real_monitor = batch.Space, batch.Monitor
        invoke = ["batch", "admission", "--file", str(config), "--out", str(evidence)]
        with patch.object(batch.Batch, "expect_tip", return_value=(REPLAY, TREE)), \
             patch.object(batch, "Space", side_effect=lambda root: real_space(root, measure=lambda _: 30_408_704)), \
             patch.object(batch, "Monitor", side_effect=lambda _: real_monitor(lambda _: None)):
            self.assertEqual(rc.main(invoke, repo=repo, environ=env), 0)
        summary = batch.read_json(evidence / "host-image-admission" / "summary.json")
        self.assertEqual((summary["validator_path"], summary["validator"]),
                         (str(validator.resolve()), "2.0 fixture"))
        # Fields present in the Batch 49 admission receipt and read by its gate.
        self.assertLessEqual({"status", "tip", "tree", "outer_id", "platform_effective_id", "recipe_sha256",
                              "validator_path", "validator", "available_kib", "driver", "descriptor"},
                             summary.keys())
        with self.assertRaisesRegex(batch.Refusal, "validator"):
            batch.validator_env(rc, {"PATH": str(path / "missing")})

    def stage_receipt(self, driver, name, *, status="pass", other_batch=False, payload=None):
        dest = driver.output / name
        dest.mkdir(parents=True)
        batch.write_json(dest / "stage.json", {"stage": name, "status": status,
                         "batch": "other" if other_batch else driver.fingerprint})
        for file, data in (payload or {}).items():
            (dest / file).write_text(data)
        batch.seal(dest, "NATIVE-SHA256SUMS" if name == "native" else "SHA256SUMS")
        return dest

    def test_batch_cli_aliases_and_refuses_outside_home(self):
        home = self.root / "home"
        config = self.root / "batch.json"
        batch.write_json(config, self.config)
        with patch.object(batch.Batch, "run", autospec=True) as run:
            for alias, stage in (("admission", "host-image-admission"), ("mac", "mac-checks"),
                                 ("full", "full-ordinary"), ("assembly", "assembly"), ("entry", "entry"),
                                 ("native", "native"), ("report", "report")):
                with self.subTest(alias=alias):
                    args = ["batch", alias, "--file", str(config), "--out", str(home / "out")]
                    self.assertEqual(rc.main(args, repo=REPO, environ={"HOME": str(home)}), 0)
                    self.assertEqual(run.call_args.args[1:], (stage,))
            run.reset_mock()
            error = io.StringIO()
            with redirect_stderr(error):
                args[-1] = str(self.root / "outside")
                self.assertEqual(rc.main(args, repo=REPO, environ={"HOME": str(home)}), 2)
            self.assertIn("batch output must be under HOME", error.getvalue())
            run.assert_not_called()

    def test_replay_records_come_from_sealed_map_not_tip_json(self):
        driver = batch.Batch(rc, self.root / "repo", self.root / "output", self.config, {})
        record = {"donor": DONOR, "replay": REPLAY, "tree": TREE, "parent": BASE,
                  "changed_lines_sha256": "f" * 64}
        out = self.stage_receipt(driver, "assembly", payload={
            "replay-map.jsonl": json.dumps(record) + "\n", "tip.json": '{"tip":"do not read me"}'})
        self.assertEqual(batch.replay_records(out), [record])
        self.assertEqual(driver.tip(), (REPLAY, TREE))
        (out / "replay-map.jsonl").write_text("{}\n")
        with self.assertRaisesRegex(batch.Refusal, "seal"):
            driver.tip()
        (out / "SHA256SUMS").unlink()
        with self.assertRaisesRegex(batch.Refusal, "seal"):
            driver.tip()

    def test_steps_use_argv_and_keep_refspec_literal(self):
        runner = batch.Runner(self.root, {"PATH": "/bin"})
        with patch.object(batch.subprocess, "Popen") as spawn:
            spawn.return_value.__enter__.return_value.wait.return_value = 0
            spawn.return_value.__enter__.return_value.poll.return_value = 0
            runner.run(["git", "fetch", "/a path/$bundle", "refs/heads/x:refs/heads/y"],
                       self.root / "log")
            self.assertEqual(spawn.call_args.args[0][-2:],
                             ["/a path/$bundle", "refs/heads/x:refs/heads/y"])
            self.assertFalse(spawn.call_args.kwargs.get("shell", False))
        with self.assertRaises(TypeError):
            runner.run("git fetch origin", self.root / "bad")

    def test_entry_acl_directory_is_not_tmpfs(self):
        args = batch.entry_argv("docker", self.root, ID, ["true"], "linux/arm64")
        self.assertIn("RELAY_ENGINE_ACL_DIR=/var/tmp", args)
        self.assertFalse(any(a.startswith("/var/tmp:") for a in args))

    def test_every_child_receives_run_environment(self):
        runner = batch.Runner(self.root, {"BATCH_WITNESS": "from-run", "PATH": os.defpath, "OVERRIDE": "old"})
        row = runner.run([sys.executable, "-c",
                          'import os; print(os.environ["BATCH_WITNESS"], os.environ["OVERRIDE"])'],
                         self.root / "log", check=False, env={"OVERRIDE": "new"})
        self.assertEqual(row.returncode, 0)
        self.assertEqual(row.stdout.strip(), b"from-run new")

    def test_only_clean_unittest_final_status_passes(self):
        divider = b"-" * 70
        report = divider + b"\nRan 1 test in 0.001s\n\n"
        for status in (b"OK (skipped=1)", b"OK (expected failures=1)",
                       b"FAILED (unexpected successes=1)", b"note\nOK"):
            with self.subTest(status=status):
                result = subprocess.CompletedProcess(["unittest"], 0, b"OK\n", report + status + b"\n")
                self.assertEqual(batch.result_summary(result), (1, False))
        result = subprocess.CompletedProcess(["unittest"], 0, b"arbitrary stdout\n", report + b"OK\n")
        self.assertEqual(batch.result_summary(result), (1, True))
        result.returncode = 1
        self.assertEqual(batch.result_summary(result), (1, False))
        result.returncode = 0
        result.stderr = b""
        result.stdout = report + b"OK\n"
        self.assertFalse(batch.result_summary(result)[1])

    def test_entry_container_by_id_no_network_user_and_scratch_one_module(self):
        tail = batch.module_argv("relay_engine.tests.test_one")
        args = batch.entry_argv("docker", self.root, ID, tail, "linux/arm64")
        self.assertEqual(args[args.index(ID) + 1:], ["python3", "-B", "-m", "unittest",
                                                   "relay_engine.tests.test_one"])
        self.assertIn("--pull=never", args)
        self.assertEqual(args[args.index("--network") + 1], "none")
        self.assertEqual(args[args.index("--user") + 1], "501:20")
        self.assertEqual(args[args.index("--tmpfs") + 1], "/scratch:rw,exec,mode=1777")
        self.assertIn("HOME=/scratch", args)
        self.assertIn("TMPDIR=/scratch", args)

    def test_kit_modules_use_discovery(self):
        self.assertEqual(batch.module_argv("tools.kit_tests.test_kit_one"),
                         ["python3", "-B", "-m", "unittest", "discover", "-s",
                          "tools/kit_tests", "-p", "test_kit_one.py"])

    def test_mac_discovery_preserves_real_home_and_external_tmp(self):
        home = self.root / "home"
        home.mkdir()
        work = self.root / "outside"
        work.mkdir()
        args, env = batch.mac_checks(home, work, {"HOME": "/wrong", "BATCH_WITNESS": "kept"})
        self.assertEqual(args[1:], ["-B", "-m", "unittest", "discover", "-s",
                                   "tools/release_check_tests"])
        self.assertEqual(env["HOME"], str(home.resolve()))
        self.assertEqual(env["TMPDIR"], str(work.resolve()))
        self.assertEqual(env["BATCH_WITNESS"], "kept")

    def test_records_git_versions_once_on_host_and_immutable_image(self):
        runner = Mock()
        runner.cwd = self.root
        runner.run.return_value = Mock(returncode=0, stdout=b"git version 2.47.3\n")
        versions = batch.git_versions(runner, self.root, "docker", ID, "linux/arm64")
        self.assertEqual(list(versions), ["mac", "linux"])
        self.assertEqual(runner.run.call_count, 2)
        mac, linux = runner.run.call_args_list
        self.assertEqual(mac.args[0], ["git", "--version"])
        self.assertEqual(mac.kwargs["env"].get("PATH"), batch.MAC_PATH)
        self.assertEqual(linux.args[0][-3:], [ID, "git", "--version"])

    def test_sample_start_first_red_and_end_not_every_red(self):
        sample = Mock()
        repo = self.root / "repo"
        repo.mkdir()
        driver = batch.Batch(rc, repo, self.root / "out", self.config, {})
        real_monitor, real_space = batch.Monitor, batch.Space

        def children():
            for i in range(2):
                driver.runner.run([sys.executable, "-c", "raise SystemExit(1)"],
                                  driver.dest / f"child-{i}", check=False)

        with patch.object(batch, "Monitor", side_effect=lambda _: real_monitor(sample)), \
             patch.object(batch, "Space", side_effect=lambda root: real_space(root, measure=lambda _: 30_408_704)), \
             patch.object(driver, "assembly", side_effect=children):
            driver.run("assembly")
        self.assertEqual([call.args[0] for call in sample.call_args_list],
                         ["start", "first-red", "end"])

    def test_space_refuses_below_reserve_and_stops_owned_child_below_floor(self):
        real_space, real_monitor = batch.Space, batch.Monitor
        driver = batch.Batch(rc, self.root, self.root.parent / (self.root.name + "-proof"), self.config, {})
        self.addCleanup(batch.shutil.rmtree, driver.output, ignore_errors=True)
        with patch.object(batch, "Space", side_effect=lambda root: real_space(root, measure=lambda _: 30_408_703)), \
             patch.object(batch, "Monitor", side_effect=lambda _: real_monitor(Mock())), \
             patch.object(driver, "assembly") as assembly:
            with self.assertRaisesRegex(batch.Refusal, "30408704"):
                driver.run("assembly")
            assembly.assert_not_called()
        values = iter([30_408_704, 30_408_704, 20_971_519])
        space = real_space(self.root, measure=lambda _: next(values))
        space.open()
        with patch.object(batch.subprocess, "Popen") as spawn, patch.object(batch.os, "killpg") as kill:
            proc = spawn.return_value.__enter__.return_value
            proc.pid = 314
            proc.poll.side_effect = [None, -signal.SIGTERM]
            proc.wait.side_effect = [subprocess.TimeoutExpired(["child"], 5), -signal.SIGTERM]
            proc.returncode = -signal.SIGTERM
            with self.assertRaisesRegex(batch.Refusal, "20971520"):
                batch.Runner(self.root, {}, space).run(["child"], self.root / "log")
        kill.assert_called_once_with(314, signal.SIGTERM)

    def test_full_supervisor_waits_for_child_cleanup_at_floor_and_on_interrupt(self):
        for reason in ("floor", "interrupt"):
            with self.subTest(reason=reason), patch.object(batch.subprocess, "Popen") as spawn, \
                 patch.object(batch.os, "killpg") as send:
                proc = spawn.return_value.__enter__.return_value
                proc.pid = 314
                proc.returncode = None
                proc.poll.side_effect = lambda: proc.returncode
                owned = {"container", "step in its own session"}
                stopping = False

                def signal_child(pid, sig):
                    nonlocal stopping
                    self.assertEqual(pid, proc.pid)
                    self.assertEqual(sig, signal.SIGTERM, "the parent killed the full-run cleanup owner")
                    stopping = True

                def wait(timeout):
                    if stopping and (timeout is None or timeout >=
                                     rc.KILL_GRACE_SECONDS + rc.DOCKER_STOP_MARGIN_SECONDS +
                                     rc.CONTAINER_MARGIN_SECONDS):
                        owned.clear()
                        proc.returncode = -signal.SIGTERM
                        return proc.returncode
                    raise subprocess.TimeoutExpired(["full"], timeout)

                send.side_effect = signal_child
                proc.wait.side_effect = wait
                free = iter([30_408_704, 20_971_519])
                space = batch.Space(self.root, measure=lambda _: next(free)) if reason == "floor" else None
                stop = iter([False, True])
                runner = batch.Runner(self.root, {}, space, stopped=(lambda: next(stop)) if not space else None)
                with self.assertRaisesRegex(batch.Refusal, "20971520|interrupted"):
                    runner.run(["full"], self.root / reason, terminate_grace=160)
                self.assertEqual(owned, set())

    def test_native_uses_pinned_host_bundle_tree_baseline_and_comparison(self):
        base = self.root / "baseline"
        base.mkdir()
        (base / "summary.json").write_text("{}")
        batch.seal(base)
        transport = Mock()
        transport.preflight.return_value = {**HOST, "available_kib": 100 * 1024**2}
        row = {"group": "engine", "name": "kept", "green": True, "exit": 0, "tests": 1,
               "skipped": 0, "failures": 0, "errors": 0, "wall_seconds": 0.1,
               "summaries": ["OK"], "first_failure_lines": []}
        transport.run_bundle.return_value = {"commit": REPLAY, "tree": TREE, "status": "complete",
                                             "rows": [row]}
        baseline = {"status": "complete", "rows": [row]}
        result = batch.native_leg(transport, HOST, base, baseline, REPLAY, TREE,
                                  self.root / "tip.bundle", set())
        self.assertEqual(result["new_red"], [])
        transport.run_bundle.assert_called_once_with(self.root / "tip.bundle", REPLAY, TREE, 50 * 1024**2)
        transport.reset_mock()
        transport.preflight.return_value = {**HOST, "uid": -1, "available_kib": 100 * 1024**2}
        with self.assertRaisesRegex(batch.Refusal, "uid"):
            batch.native_leg(transport, HOST, base, baseline, REPLAY, TREE,
                             self.root / "tip.bundle", set())
        transport.run_bundle.assert_not_called()
        transport.preflight.return_value = {**HOST, "available_kib": 100 * 1024**2 - 1}
        with self.assertRaisesRegex(batch.Refusal, "100 GiB"):
            batch.native_leg(transport, HOST, base, baseline, REPLAY, TREE,
                             self.root / "tip.bundle", set())
        transport.run_bundle.assert_not_called()
        transport.preflight.return_value = {**HOST, "available_kib": 100 * 1024**2}
        result = transport.run_bundle.return_value
        for bad in ({"commit": DONOR}, {"tree": BASE}):
            transport.run_bundle.return_value = {**result, **bad}
            with self.subTest(bad=bad), self.assertRaisesRegex(batch.Refusal, "different commit/tree"):
                batch.native_leg(transport, HOST, base, baseline, REPLAY, TREE,
                                 self.root / "tip.bundle", set())
        transport.reset_mock()
        (base / "summary.json").write_text("tampered")
        with self.assertRaisesRegex(batch.Refusal, "seal"):
            batch.native_leg(transport, HOST, base, baseline, REPLAY, TREE,
                             self.root / "tip.bundle", set())
        transport.run_bundle.assert_not_called()

    def test_native_comparison_enforces_removed_and_tip_only_and_marks_red(self):
        def row(name, green=True):
            return {"group": "engine", "name": name, "green": green, "exit": int(not green), "tests": 1,
                    "skipped": 0, "failures": int(not green), "errors": 0, "wall_seconds": 0.1,
                    "summaries": ["OK"] if green else ["FAILED (failures=1)"], "first_failure_lines": []}

        base = {"status": "complete", "rows": [row("kept"), row("retired"), row("known-red", False)]}
        tip = {"status": "complete", "rows": [row("kept", False), row("known-red", False), row("new", False)]}
        removed, added = {"engine/retired"}, {"engine/new"}
        with self.assertRaisesRegex(batch.Refusal, "removed roster differs"):
            batch.compare_native(base, tip, set(), added)
        with self.assertRaisesRegex(batch.Refusal, "tip-only roster differs"):
            batch.compare_native(base, tip, removed)
        result = batch.compare_native(base, tip, removed, added)
        self.assertEqual(set(result), {"status", "new_red", "tip_only", "base_findings", "removed", "phases"})
        self.assertEqual(result["status"], "new-red")
        self.assertEqual(result["removed"], ["engine/retired"])
        for key, expected in (("new_red", "engine/kept"), ("tip_only", "engine/new"),
                              ("base_findings", "engine/known-red")):
            self.assertEqual([row["selector"] for row in result[key]], [expected])
        new_only_red = {**tip, "rows": [row("kept"), row("known-red", False), row("new", False)]}
        self.assertEqual(batch.compare_native(base, new_only_red, removed, added)["status"], "new-red")
        tip["rows"].pop(0)
        with self.assertRaisesRegex(batch.Refusal, "engine/kept"):
            batch.compare_native(base, tip, removed, added)

    def test_native_refuses_bundle_for_wrong_head_before_transport(self):
        baseline = Path(self.config["native_base"])
        (baseline / "records").mkdir(parents=True)
        batch.write_json(baseline / "records" / "summary.json",
                         {"status": "complete", "commit": BASE, "tree": TREE, "rows": []})
        batch.seal(baseline)
        driver = batch.Batch(rc, self.root / "repo", self.root / "out", self.config, {})
        driver.dest = driver.output / "native"
        driver.dest.mkdir(parents=True)
        ref = "refs/heads/fixture"
        results = [ref, REPLAY, "", f"{DONOR} {ref}"]
        with patch.object(driver, "expect_tip", return_value=(REPLAY, TREE)), \
             patch.object(driver, "git", side_effect=[Mock(stdout=s.encode()) for s in results]) as git, \
             patch.object(batch, "NativeTransport") as transport:
            with self.assertRaisesRegex(batch.Refusal, "bundle doesn't name the exact tip"):
                driver.native()
            self.assertEqual(git.call_args.args[:3], ("bundle-verify", "bundle", "list-heads"))
            transport.assert_not_called()

    def test_test_batch_loads_without_pythonpath(self):
        result = subprocess.run(
            [sys.executable, "-B", "-c", "import test_batch"],
            cwd=Path(__file__).parent,
            env={key: value for key, value in os.environ.items() if key != "PYTHONPATH"},
            capture_output=True, text=True, timeout=TEST_PROGRESS_S,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_native_stage_writes_comparison_under_batch49_manifest_name(self):
        self.check_native_stage_receipt()

    def test_native_stage_retains_remote_seal_stop(self):
        self.check_native_stage_receipt({"kind": "seal-interrupted", "message": "native signal"})

    def test_native_stage_retains_remote_seal_stop_on_pin_mismatch(self):
        self.check_native_stage_receipt(
            {"kind": "seal-interrupted", "message": "native signal"}, remote_tree="f" * 40)

    def check_native_stage_receipt(self, seal_stop=None, *, remote_tree=TREE):
        base = Path(self.config["native_base"])
        (base / "records").mkdir(parents=True)
        baseline = {"status": "complete", "commit": BASE, "tree": TREE, "rows": [], "run": "/retained/base"}
        batch.write_json(base / "records" / "summary.json", baseline)
        batch.seal(base)
        driver = batch.Batch(rc, self.root / "repo", self.root / "out", self.config, {})
        self.stage_receipt(driver, "assembly")
        ref = "refs/heads/fixture"
        results = [ref, REPLAY, "", f"{REPLAY} {ref}"]
        real_space, real_monitor = batch.Space, batch.Monitor
        with patch.object(batch, "Space", side_effect=lambda root: real_space(root, measure=lambda _: 30_408_704)), \
             patch.object(batch, "Monitor", side_effect=lambda _: real_monitor(Mock())), \
             patch.object(driver, "expect_tip", return_value=(REPLAY, TREE)), \
             patch.object(driver, "git", side_effect=[Mock(stdout=s.encode()) for s in results]), \
             patch.object(batch, "native_roster", return_value={}), \
             patch.object(batch, "NativeTransport") as transport:
            transport.return_value.preflight.return_value = {**HOST, "available_kib": 100 * 1024**2}
            transport.return_value.run_bundle.return_value = {**baseline, "commit": REPLAY, "run": "/retained/tip"}
            if seal_stop:
                transport.return_value.run_bundle.return_value.update(
                    status="stopped", seal_stop=seal_stop, tree=remote_tree)
                blocker = "native execution has different commit/tree" if remote_tree != TREE else "native comparison: stop"
                with self.assertRaisesRegex(batch.Refusal, blocker):
                    driver.run("native")
            else:
                driver.run("native")
        native = driver.output / "native"
        batch.verify_seal(native, "NATIVE-SHA256SUMS")
        if seal_stop:
            self.assertEqual(batch.read_json(native / "stage.json").get("seal_stop"), seal_stop)
        if remote_tree != TREE:
            self.assertFalse((native / "comparison.json").exists())
            return
        comparison = batch.read_json(native / "comparison.json")
        self.assertEqual(set(comparison), {"status", "new_red", "tip_only", "base_findings", "removed", "phases"})
        self.assertEqual(comparison["status"], "stop" if seal_stop else "pass")
        self.assertEqual({key: phase["commit"] for key, phase in comparison["phases"].items()},
                         {"base": BASE, "tip": REPLAY})

    def test_native_remote_checks_identity_space_and_retained_path_before_receiving_bundle(self):
        good = {**HOST, "available_kib": 100 * 1024**2}
        baseline = self.root / "in-the-wrong-place"
        baseline.mkdir()
        baseline = baseline.resolve()
        top = self.root / "remote-work"
        top.mkdir()
        for observed, message in (({**good, "uid": -1}, "remote uid"),
                                  ({**good, "available_kib": good["available_kib"] - 1}, "100 GiB"),
                                  (good, "retained runs directory")):
            with self.subTest(message=message), patch.object(batch, "native_identity", return_value=observed), \
                 patch.object(Path, "home", return_value=self.root), \
                 patch.object(batch.tempfile, "mkdtemp") as receive:
                with self.assertRaisesRegex(batch.Refusal, message):
                    batch.native_remote(b"not transferred", HOST, [], REPLAY, TREE, 50 * 1024**2,
                                        "ignored", {}, str(baseline), "ignored")
                receive.assert_not_called()

    def test_unknown_keys_refused_at_top_and_in_differences(self):
        native = self.config["native"]
        for config in ({**self.config, "typo": 1}, {**self.config, "differences": {"typo": 1}},
                       {**self.config, "members": [{**self.config["members"][0], "typo": 1}]},
                       {**self.config, "native": {**native, "typo": 1}},
                       {**self.config, "native": {**native, "expected": {**HOST, "typo": 1}}}):
            with self.subTest(config=config), self.assertRaisesRegex(batch.Refusal, "unknown.*typo"):
                batch.parse(config)
        self.assertEqual(batch.parse(self.config)["base"], BASE)
        path = self.root / "duplicate.json"
        path.write_text(json.dumps(self.config).replace('"host":', '"host": "other", "host":'))
        with self.assertRaisesRegex(batch.Refusal, "duplicate.*host"):
            batch.read_json(path)

    def test_each_consumer_refuses_missing_or_mismatched_input_seal(self):
        dependencies = {
            "host-image-admission": ("assembly",),
            "mac-checks": ("assembly", "host-image-admission"),
            "entry": ("assembly", "host-image-admission", "mac-checks"),
            "full-ordinary": ("assembly", "host-image-admission", "mac-checks", "entry"),
            "native": ("assembly",),
            "report": ("assembly", "host-image-admission", "mac-checks", "entry", "full-ordinary", "native"),
        }
        methods = {"host-image-admission": "admission", "mac-checks": "mac", "full-ordinary": "full"}
        real_space, real_monitor = batch.Space, batch.Monitor
        for stage, prerequisites in dependencies.items():
            for prior in prerequisites:
                for state in ("missing", "altered", "stopped", "other-batch"):
                    with self.subTest(stage=stage, prior=prior, state=state), \
                         tempfile.TemporaryDirectory(dir=self.root) as temp:
                        out = Path(temp)
                        driver = batch.Batch(rc, self.root / "repo", out, self.config, {})
                        for name in prerequisites:
                            if name == prior and state == "missing":
                                continue
                            dest = self.stage_receipt(driver, name,
                                                      status="stop" if name == prior and state == "stopped" else "pass",
                                                      other_batch=name == prior and state == "other-batch")
                            if name == prior and state == "altered":
                                (dest / "stage.json").write_text("bad after seal")
                        error = "seal" if state in ("missing", "altered") else "not successful for this batch"
                        with patch.object(driver, methods.get(stage, stage),
                                          side_effect=AssertionError("stage body reached with an invalid input")), \
                             patch.object(batch, "Space", side_effect=lambda root: real_space(root, measure=lambda _: 30_408_704)), \
                             patch.object(batch, "Monitor", side_effect=lambda _: real_monitor(Mock())), \
                             self.assertRaisesRegex(batch.Refusal, error):
                            driver.run(stage)
                        self.assertFalse((out / stage).exists())

    def test_report_refuses_a_tampered_run_summary_before_creating_stage(self):
        driver = batch.Batch(rc, self.root / "repo", self.root / "out", self.config, {})
        for name in batch.DEPENDS["report"]:
            self.stage_receipt(driver, name)
        run = self.stage_receipt(driver, "run", payload={"summary.json": json.dumps({"status": "pass", "tip": REPLAY})})
        (run / "summary.json").write_text("{}")
        with self.assertRaisesRegex(batch.Refusal, "mismatched input seal"):
            driver.run("report")
        self.assertFalse((driver.output / "report").exists())

    def test_report_carries_assembly_identity_from_the_sealed_map_not_the_tip_summary(self):
        driver = batch.Batch(rc, self.root / "repo", self.root / "out", self.config, {})
        record = {"donor": DONOR, "replay": REPLAY, "tree": TREE, "parent": BASE,
                  "changed_lines_sha256": "f" * 64}
        self.stage_receipt(driver, "assembly", payload={
            "replay-map.jsonl": json.dumps(record) + "\n", "tip.json": '{"tip":"not the replay"}'})
        for name in batch.DEPENDS["report"][1:]:
            self.stage_receipt(driver, name, payload={"summary.json": "{}", "comparison.json": "{}"})
        self.stage_receipt(driver, "run", payload={"summary.json": json.dumps({"status": "pass", "tip": REPLAY})})
        real_space, real_monitor = batch.Space, batch.Monitor
        with patch.object(batch, "Space", side_effect=lambda root: real_space(root, measure=lambda _: 30_408_704)), \
             patch.object(batch, "Monitor", side_effect=lambda _: real_monitor(Mock())):
            driver.run("report")
        summary = batch.read_json(driver.output / "report" / "summary.json")
        self.assertEqual(summary["assembly"], {"base": BASE, "tip": REPLAY, "tree": TREE})

    def test_linux_plan_references_only_history_named_in_test_modules(self):
        # Let main, _run_host and _run_linux_host forward their real defaults.
        # Stop just short of Docker launch, after the real plan goes to disk.
        out = self.root / "output"
        with patch.object(rc, "step_table", return_value=()), patch.object(rc, "uncovered", return_value=[]), \
             patch.object(rc, "native_platform", return_value="linux/arm64"), \
             patch.object(rc, "resolve_image", return_value=rc.ImageRecord("test", "ready", ID, "linux/arm64", ())), \
             patch.object(rc, "_docker_binary", return_value="docker"), \
             patch.object(rc, "pinned", return_value=ID), patch.object(rc, "common_git_dir", return_value=REPO), \
             patch.object(rc, "_commit", return_value=REPLAY), \
             patch.object(rc.subprocess, "Popen", side_effect=OSError("offline plan witness")):
            with redirect_stderr(io.StringIO()):
                rc.main(["full", "--leg", "linux", "--out", str(out)], repo=REPO, environ={"HOME": str(self.root)})
        plan = json.loads((out / "linux" / rc.CONTAINER_PLAN).read_text())
        tests = [p.read_bytes() for p in (REPO / "tools").rglob("test*.py")
                 if p.is_file() and p.name != Path(__file__).name]
        self.assertTrue(tests)
        for oid in plan["history"]:
            token = rb"(?<![0-9a-fA-F])" + re.escape(oid.encode()) + rb"(?![0-9a-fA-F])"
            self.assertTrue(any(re.search(token, test) for test in tests),
                            f"Linux preflight reads {oid}, which no test module names")

    def test_full_stage_hands_off_stop_budget_and_preserves_gate_receipts(self):
        # Gate-facing fields established from Batch 49 r2 custody, not from the
        # driver's schema. Run the real full stage against two cheap leg fixtures.
        leg_fields = {"cap_seconds", "claude_bin", "claude_version", "commit", "error",
                      "exclusions", "exit", "finished", "image", "interrupted", "leg", "load",
                      "machine", "os", "python", "started", "steps", "unattributed", "workers"}
        step_fields = {"argv", "exit_code", "id", "leaked", "log", "outcome", "reason", "wall_seconds"}
        run_fields = {"end_available_kib", "ended_at", "entry_count", "exit", "image", "inputs",
                      "legs", "minimum_available_kib", "release_summary", "scratch",
                      "start_available_kib", "started_at", "status", "tip", "tree", "verified_replays"}
        repo = self.root / "repo"
        repo.mkdir()
        step = rc.Step("fixture", (sys.executable, "-c", "pass"), frozenset({"mac", "linux"}), ())
        release = SimpleNamespace(_pin_validator=rc._pin_validator, steps=lambda _: (step,),
                                  uncovered=lambda *_: [], selected_steps=rc._selected_steps, exclusions=(),
                                  seal_guard=rc.seal_guard)
        driver = batch.Batch(release, repo, self.root / "output", self.config, {})
        record = {"donor": DONOR, "replay": REPLAY, "tree": TREE, "parent": BASE,
                  "changed_lines_sha256": "f" * 64}
        assembly = self.stage_receipt(driver, "assembly", payload={"replay-map.jsonl": json.dumps(record) + "\n"})
        (assembly / "SHA256SUMS").unlink()
        replay = assembly / DONOR[:8]
        replay.mkdir()
        for label in ("api-check", "plugin-check", "legacy-pin"):
            (replay / f"{label}.exit").write_text("0\n")
        batch.seal(assembly)
        self.stage_receipt(driver, "host-image-admission")
        self.stage_receipt(driver, "mac-checks")
        self.stage_receipt(driver, "entry", payload={"summary.json": json.dumps({
            "status": "pass", "tip": REPLAY, "tree": TREE, "image": ID, "tests": 2})})
        full = driver.output / "full-ordinary"
        validator = self.root / "claude"
        validator.write_text(f"#!{sys.executable}\nprint('2.0 fixture')\n")
        validator.chmod(0o700)
        info = {"outer_id": ID, "validator_path": str(validator.resolve()), "docker": "/offline/docker"}

        def run_step(argv, directory, **kwargs):
            if directory.name == "runner":
                self.assertEqual(argv[2:4], ["tools/release-check.py", "full"])
                self.assertGreaterEqual(kwargs.get("terminate_grace", 0), rc.KILL_GRACE_SECONDS +
                                        rc.DOCKER_STOP_MARGIN_SECONDS + rc.CONTAINER_MARGIN_SECONDS)
                env = {**kwargs["env"], "ADT_IMAGE_ID": ID}
                leaves = {}
                for leg in ("mac", "linux"):
                    with patch.object(rc, "_commit", return_value=REPLAY), patch.object(rc, "_unattributed", return_value=[]), \
                         patch.object(rc, "_new_sampler", return_value=None), \
                         patch.object(rc, "_listing", return_value=[]), redirect_stderr(io.StringIO()) as log:
                        result = rc.run_leg(leg, (step,), 1, 10, full, repo=repo, environ=env, exclusions=())
                    self.assertEqual(result.exit, 0, log.getvalue())
                    leaves[leg] = {"exit": result.exit, "results": str(result.results_path)}
                batch.write_json(full / "release-check.json",
                                 {"legs": leaves, "commit": REPLAY, "exit": 0, "release": False,
                                  "interrupted": False})
            return subprocess.CompletedProcess(argv, 0, b"", b"")

        real_space, real_monitor = batch.Space, batch.Monitor
        with patch.object(batch, "Space", side_effect=lambda root: real_space(root, measure=lambda _: 30_408_704)), \
             patch.object(batch, "Monitor", side_effect=lambda _: real_monitor(Mock())), \
             patch.object(batch.sys, "platform", "darwin"), \
             patch.object(batch.Runner, "run", side_effect=run_step), \
             patch.object(driver, "admitted", return_value=info), patch.object(driver, "head", return_value=[REPLAY, TREE]), \
             patch.object(driver, "status"), patch.object(driver, "base_full_roster", return_value={
                 "mac": ["fixture"], "linux": ["fixture"]}), \
             patch.object(driver, "git", return_value=Mock(stdout=f"{BASE}\n{TREE}\n".encode())):
            driver.run("full-ordinary")
        for leg in ("mac", "linux"):
            value = batch.read_json(full / leg / "results.json")
            self.assertLessEqual(leg_fields, value.keys())
            self.assertLessEqual(step_fields, value["steps"][0].keys())
        self.assertEqual(set(batch.read_json(driver.output / "run" / "summary.json")), run_fields)

    def test_native_guard_records_difference_alongside_primary_error(self):
        repo = self.root / "native"
        tools = repo / "tools"
        tools.mkdir(parents=True)
        (tools / "release-check.py").write_bytes((REPO / "tools/release-check.py").read_bytes())
        records = self.root / "records"
        records.mkdir()
        root = approval_seal.production_root()
        root.mkdir()
        seal_stop = {}
        with self.assertRaisesRegex(ValueError, "primary"):
            with batch.native_seal_guard(repo, records, seal_stop):
                (root / "changed").touch()
                raise ValueError("primary")
        self.assertEqual(seal_stop["kind"], "seal-difference")
        self.assertIn("changed", batch.read_json(records / "seal-after.json")["entries"])

    def test_entry_retains_seal_label_alongside_test_failure(self):
        for command_exit in (0, 1):
            with self.subTest(command_exit=command_exit):
                out = self.root / f"entry-{command_exit}"
                repo = self.root / "repo"
                repo.mkdir(exist_ok=True)
                path = repo / "tools/relay_engine/tests/test_one.py"
                path.parent.mkdir(parents=True, exist_ok=True)
                path.touch()
                config = {**self.config, "differences": {"adapter_shell": False}}
                driver = batch.Batch(rc, repo, out, config, {})
                driver.dest = out / "entry"
                driver.dest.mkdir(parents=True)
                (out / "mac-checks").mkdir()
                batch.write_json(out / "mac-checks" / "summary.json",
                                 dict(mac_generator_fixture={}, mac_release_check={}, git_versions={}))
                driver.space = Mock()
                driver.runner = Mock()

                def container(argv, label, **_):
                    dest = driver.dest / f"{label.name}-seal" / "record"
                    dest.mkdir()
                    batch.write_json(dest / "result.json", {"argv": argv[argv.index("--") + 1:],
                        "exit": 2, "command_exit": command_exit, "seal_difference": True})
                    for which in ("before", "after"):
                        batch.write_json(dest / f"seal-{which}.json", {})
                    outcome = b"OK" if command_exit == 0 else b"FAILED"
                    stderr = (b"----------------------------------------------------------------------\nRan 1 test in 0.001s\n\n"
                              + outcome + b"\nrelease-check guarded: approval seal metadata changed\n")
                    return subprocess.CompletedProcess(argv, 2, b"", stderr)

                driver.runner.run.side_effect = container
                with patch.object(driver, "expect_tip", return_value=(REPLAY, TREE)), \
                     patch.object(driver, "admitted", return_value=dict(outer_id=ID, docker="docker",
                                                                       platform="linux/arm64")), \
                     patch.object(driver, "git", return_value=SimpleNamespace(stdout=b"/common")):
                    with self.assertRaisesRegex(batch.Refusal, "metadata changed" if not command_exit else "entry mismatch"):
                        driver.entry()
                result = batch.read_json(driver.dest / "summary.json")
                self.assertEqual(result["seal_stops"], ["01-test_one"])
                self.assertEqual(result["status"], "stop")

    def test_two_member_fixture_assembly_and_entry_receipts(self):
        source = self.root / "source"
        source.mkdir()
        worktree = self.root / "linked"
        evidence = self.root / "evidence"

        def git(*args):
            return subprocess.check_output(["git", "-C", str(source), *args], text=True).strip()

        git("init", "-q")
        git("config", "user.name", "Batch Fixture")
        git("config", "user.email", "batch-fixture@example.invalid")
        git("config", "commit.gpgSign", "false")
        git("config", "core.hooksPath", "/dev/null")
        (source / "README").write_text("base\n")
        tests = source / "tools/relay_engine/tests"
        tests.mkdir(parents=True)
        (tests / "test_one.py").write_text("import unittest\n")
        (tests / "test_two.py").write_text("import unittest\n")
        git("add", ".")
        git("commit", "-qm", "base")
        base = git("rev-parse", "HEAD")
        members = []
        for i in (1, 2):
            (source / f"member-{i}").write_text(f"fixture {i}\n")
            git("add", ".")
            git("commit", "-qm", f"member {i}")
            members.append(dict(name=f"member-{i}", donor=git("rev-parse", "HEAD"),
                                tree=git("rev-parse", "HEAD^{tree}")))
        git("worktree", "add", "-qb", "batch-fixture", str(worktree), base)
        docker = self.root / "docker"
        docker.write_text(f"#!{sys.executable}\n" + r"""import json, os, sys
from pathlib import Path
if 'guarded' in sys.argv:
    mount = next(a for a in sys.argv if a.endswith(',dst=/seal-evidence'))
    record = Path(mount.removeprefix('type=bind,src=').removesuffix(',dst=/seal-evidence')) / 'record'
    record.mkdir()
    for which in ('before', 'after'):
        (record / f'seal-{which}.json').write_text('{"exists": false}')
    (record / 'result.json').write_text(json.dumps(dict(
        argv=sys.argv[sys.argv.index('--') + 1:], command_exit=0, exit=0, seal_difference=False)))
if sys.argv[1:3] == ['image', 'inspect']:
    print(sys.argv[-1], 'linux/arm64')
elif sys.argv[1:3] == ['rm', '-f']:
    print(os.environ['BATCH_WITNESS'], sys.argv[-1])
elif sys.argv[-2:] == ['git', '--version']:
    print('git version 2.47.3')
elif 'bash' in sys.argv:
    print('PASS relay-monitor unittest')
else:
    print('-' * 70 + '\nRan 1 test in 0.001s\n\nOK', file=sys.stderr)
""")
        docker.chmod(0o700)
        validator = self.root / "claude"
        validator.write_text(f"#!{sys.executable}\nprint('2.0 fixture')\n")
        validator.chmod(0o700)
        config = {**self.config, "base": base, "members": members,
                  "entry_modules": {"relay_engine.tests.test_one": ["member-1", "member-2"],
                                    "relay_engine.tests.test_two": ["member-2"]},
                  "differences": {"mac_generator_fixture": True}}
        driver = batch.Batch(rc, worktree, evidence, config,
                             {**os.environ, "DOCKER": str(docker), "CLAUDE_BIN": str(validator),
                              "BATCH_WITNESS": "carried"})
        real_space, real_monitor, real_run = batch.Space, batch.Monitor, batch.Runner.run
        fixture_home = self.root / "real-home"
        mac_calls = {}
        command_home = Path.home()

        def run_step(runner, argv, directory, **kwargs):
            label = directory.name
            if label in ("mac-generator-fixture", "mac-release-check", "git-version-mac", "git-version-linux"):
                mac_calls[label] = (argv, kwargs["env"])
            if label in ("mac-generator-fixture", "mac-release-check"):
                if label == "mac-generator-fixture":
                    self.assertEqual(argv[1:], ["-B", "tools/check-generate-plugins.py"])
                    script = "print('fixture')"
                else:
                    self.assertEqual(argv[1:], ["-B", "-m", "unittest", "discover", "-s",
                                                "tools/release_check_tests"])
                    script = "import sys; print('-' * 70 + '\\nRan 1 test in 0.001s\\n\\nOK', file=sys.stderr)"
                argv = [sys.executable, "-c", script]
            row = real_run(runner, argv, directory, **kwargs)
            if label == "01-test_one":
                kwargs["cleanup"]()
            return row

        with patch.object(batch, "Space", side_effect=lambda root: real_space(root, measure=lambda _: 30_408_704)), \
             patch.object(batch, "Monitor", side_effect=lambda _: real_monitor(Mock())), \
             patch.object(batch.Runner, "run", autospec=True, side_effect=run_step), \
             patch.object(batch, "native_identity", side_effect=AssertionError("offline fixture")):
            driver.run("assembly")
            driver.run("host-image-admission")
            with patch.object(batch.sys, "platform", "darwin"), patch.object(Path, "home", return_value=fixture_home):
                driver.run("mac-checks")
            driver.run("entry")
        for label in ("mac-generator-fixture", "mac-release-check"):
            argv, env = mac_calls[label]
            self.assertEqual(env["CLAUDE_BIN"], str(validator.resolve()))
            self.assertEqual(env["HOME"], str(fixture_home.resolve()))
            temp = Path(env["TMPDIR"])
            self.assertFalse(temp.is_relative_to(fixture_home))
            self.assertFalse(temp.is_relative_to(command_home))
            self.assertEqual(env["PATH"], batch.MAC_PATH)
            self.assertEqual(env["BATCH_WITNESS"], "carried")
        self.assertEqual(mac_calls["git-version-mac"], (["git", "--version"], {"PATH": batch.MAC_PATH}))
        self.assertEqual(mac_calls["git-version-linux"][0][-3:], [ID, "git", "--version"])
        for stage in ("assembly", "entry"):
            batch.verify_seal(evidence / stage)
            command = ["shasum", "-a", "256"] if sys.platform == "darwin" else ["sha256sum"]
            subprocess.run([*command, "-c", "SHA256SUMS"], check=True, cwd=evidence / stage, capture_output=True)
        rows = batch.replay_records(evidence / "assembly")
        self.assertEqual(len(rows), 2)
        self.assertEqual(set(rows[0]), {"donor", "replay", "tree", "parent", "changed_lines_sha256"})
        self.assertEqual(rows[0]["parent"], base)
        self.assertEqual(rows[1]["parent"], rows[0]["replay"])
        tip = batch.read_json(evidence / "assembly" / "tip.json")
        self.assertEqual(tip, {"base": base, "tip": rows[1]["replay"], "tree": members[1]["tree"]})
        entry = batch.read_json(evidence / "entry" / "summary.json")
        self.assertEqual(set(entry["items"][0]), {"selector", "members", "count", "exit", "verdict", "records"})
        self.assertEqual((entry["tip"], entry["tree"], entry["status"], entry["tests"]),
                         (tip["tip"], tip["tree"], "pass", 2))
        self.assertEqual(set(entry["git_versions"]), {"mac", "linux"})
        self.assertEqual(entry["space-01_kib"], 30_408_704)
        self.assertEqual(entry["minimum_available_kib"], 30_408_704)
        self.assertEqual(set(entry["mac_release_check"]), {"exit", "tests", "result", "tmpdir"})
        row = evidence / "entry" / entry["items"][0]["records"]
        self.assertEqual({p.name for p in row.iterdir()},
                         {"argv.json", "start.json", "end.json", "stdout", "stderr", "exit"})
        containers = {"01-test_one": ["python3", "-B", "-m", "unittest", "relay_engine.tests.test_one"],
                      "02-test_two": ["python3", "-B", "-m", "unittest", "relay_engine.tests.test_two"],
                      "adapter-shell": ["bash", "tools/adapters/claude-code/test-adapter.sh"]}
        for label, tail in containers.items():
            argv = batch.read_json(evidence / "entry" / label / "argv.json")["argv"]
            self.assertEqual(argv[:2], [str(docker), "run"])
            self.assertEqual(argv[argv.index(ID) + 1:],
                             ["python3", "-B", "tools/release-check.py", "guarded",
                              "--out", "/seal-evidence/record", "--", *tail])
            self.assertTrue((evidence / "entry" / f"{label}-seal" / "record" / "seal-after.json").is_file())
            self.assertIn("--pull=never", argv)
            self.assertEqual(argv[argv.index("--network") + 1], "none")
            self.assertEqual(argv[argv.index("--user") + 1], "501:20")
            self.assertEqual(argv[argv.index("--tmpfs") + 1], "/scratch:rw,exec,mode=1777")
            self.assertIn("HOME=/scratch", argv)
            self.assertIn("TMPDIR=/scratch", argv)
            self.assertIn("RELAY_ENGINE_ACL_DIR=/var/tmp", argv)
            self.assertFalse(any(a.startswith("/var/tmp:") for a in argv))
        argv = batch.read_json(row / "argv.json")["argv"]
        name = argv[argv.index("--name") + 1]
        self.assertEqual((evidence / "entry/01-test_one-stop/stdout").read_text().strip(), f"carried {name}")
