"""Focused contracts for the maintained batch driver."""

from pathlib import Path
import json
import os
import sys
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from test_release_check import REPO, rc

sys.path.insert(0, str(REPO / "tools"))
try:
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
HOST = {"os": "Linux", "python": "3.11.2", "git": "git version 2.39.5", "uid": 1000}


class BatchTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.root = Path(self.dir.name)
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

    def test_resolves_validator_and_refuses_before_generator_without_one(self):
        seen = []

        def resolve(env):
            seen.append(dict(env))
            return "/fixture/claude", "2.0 fixture"

        with patch.object(rc, "_pin_validator", side_effect=resolve):
            self.assertEqual(batch.validator_env(rc, {"PATH": "/bin"})["CLAUDE_BIN"], "/fixture/claude")
            self.assertEqual(seen, [{"PATH": "/bin"}])
        with patch.object(rc, "_pin_validator", return_value=(None, None)):
            with self.assertRaisesRegex(batch.Refusal, "validator"):
                batch.validator_env(rc, {"PATH": "/bin"})

    def test_replay_records_come_from_sealed_map_not_tip_json(self):
        out = self.root / "assembly"
        out.mkdir()
        record = {"donor": DONOR, "replay": REPLAY, "tree": TREE, "parent": BASE,
                  "changed_lines_sha256": "f" * 64}
        (out / "replay-map.jsonl").write_text(json.dumps(record) + "\n")
        (out / "tip.json").write_text('{"tip":"do not read me"}')
        batch.seal(out)
        self.assertEqual(batch.replay_records(out), [record])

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
        runner = batch.Runner(self.root, {"BATCH_WITNESS": "from-run", "PATH": os.defpath})
        row = runner.run([sys.executable, "-c", 'import os; print(os.environ["BATCH_WITNESS"])'],
                         self.root / "log", check=False)
        self.assertEqual(row.returncode, 0)
        self.assertEqual(row.stdout.strip(), b"from-run")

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
        with batch.Monitor(sample):
            monitor = sample.call_args_list
            self.assertEqual(monitor[0].args, ("start",))
            # Use the same monitor instance through the red events.
        sample.reset_mock()
        with batch.Monitor(sample) as monitor:
            monitor.red()
            monitor.red()
        self.assertEqual([call.args[0] for call in sample.call_args_list],
                         ["start", "first-red", "end"])

    def test_space_refuses_below_reserve_and_stops_owned_child_below_floor(self):
        path = self.root
        with self.assertRaisesRegex(batch.Refusal, "30408704"):
            batch.Space(path, measure=lambda _: 30_408_703).open()
        values = iter([30_408_704, 20_971_519])
        space = batch.Space(path, measure=lambda _: next(values))
        space.open()
        kill = Mock()
        with self.assertRaisesRegex(batch.Refusal, "20971520"):
            space.active(kill)
        kill.assert_called_once_with()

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

    def test_unknown_keys_refused_at_top_and_in_differences(self):
        for config in ({**self.config, "typo": 1}, {**self.config, "differences": {"typo": 1}}):
            with self.subTest(config=config), self.assertRaisesRegex(batch.Refusal, "unknown.*typo"):
                batch.parse(config)
        self.assertEqual(batch.parse(self.config)["base"], BASE)

    def test_each_consumer_refuses_missing_or_mismatched_input_seal(self):
        for stage, prerequisites in batch.DEPENDS.items():
            for prior in prerequisites:
                with self.subTest(stage=stage, prior=prior), tempfile.TemporaryDirectory() as temp:
                    out = Path(temp)
                    for name in prerequisites:
                        (out / name).mkdir()
                        (out / name / "summary.json").write_text("{}")
                        if name != prior:
                            batch.seal(out / name, "NATIVE-SHA256SUMS" if name == "native" else "SHA256SUMS")
                    with self.assertRaisesRegex(batch.Refusal, "seal"):
                        batch.check_inputs(out, stage)
                    batch.seal(out / prior, "NATIVE-SHA256SUMS" if prior == "native" else "SHA256SUMS")
                    (out / prior / "summary.json").write_text("bad after seal")
                    with self.assertRaisesRegex(batch.Refusal, "seal"):
                        batch.check_inputs(out, stage)

    def test_linux_plan_references_only_history_named_in_test_modules(self):
        plan = json.loads(rc.write_container_plan(self.root, (), "linux", ()).read_text())
        tests = [p.read_bytes() for p in (REPO / "tools").rglob("test*.py")
                 if p.is_file() and p.name != Path(__file__).name]
        self.assertTrue(tests)
        for oid in plan["history"]:
            self.assertTrue(any(oid.encode() in test for test in tests),
                            f"Linux preflight reads {oid}, which no test module names")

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
        docker.write_text(f"#!{sys.executable}\n" + r"""import sys
if sys.argv[1:3] == ['image', 'inspect']:
    print(sys.argv[-1], 'linux/arm64')
elif sys.argv[-2:] == ['git', '--version']:
    print('git version 2.47.3')
else:
    print('Ran 1 test in 0.001s\n\nOK')
""")
        docker.chmod(0o700)
        validator = self.root / "claude"
        validator.write_text(f"#!{sys.executable}\nprint('2.0 fixture')\n")
        validator.chmod(0o700)
        config = {**self.config, "base": base, "members": members,
                  "entry_modules": {"relay_engine.tests.test_one": ["member-1", "member-2"]},
                  "differences": {"adapter_shell": False}}
        driver = batch.Batch(rc, worktree, evidence, config,
                             {**os.environ, "DOCKER": str(docker), "CLAUDE_BIN": str(validator)})
        real_space = batch.Space
        with patch.object(batch, "Space", side_effect=lambda root: real_space(root, measure=lambda _: 30_408_704)), \
             patch.object(batch, "native_identity", side_effect=AssertionError("offline fixture")):
            driver.run("assembly")
            driver.run("host-image-admission")
            # The fixture targets assembly and entry, not the real macOS suite.
            mac = evidence / "mac-checks"
            mac.mkdir()
            batch.write_json(mac / "stage.json", {"stage": "mac-checks",
                             "batch": driver.fingerprint, "status": "pass"})
            batch.write_json(mac / "summary.json", {"mac_generator_fixture":
                             {"result": "not-scheduled", "reason": "no generator script changed"},
                             "mac_release_check": {"exit": 0, "tests": 1, "result": "pass", "tmpdir": "/tmp"},
                             "git_versions": {"mac": "git version 2.50.1", "linux": "git version 2.47.3"}})
            batch.seal(mac)
            driver.run("entry")
        for stage in ("assembly", "entry"):
            batch.verify_seal(evidence / stage)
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
                         (tip["tip"], tip["tree"], "pass", 1))
        self.assertEqual(set(entry["git_versions"]), {"mac", "linux"})
        self.assertEqual(entry["space-01_kib"], 30_408_704)
        self.assertEqual(entry["minimum_available_kib"], 30_408_704)
        self.assertEqual(set(entry["mac_release_check"]), {"exit", "tests", "result", "tmpdir"})
        row = evidence / "entry" / entry["items"][0]["records"]
        self.assertEqual({p.name for p in row.iterdir()},
                         {"argv.json", "start.json", "end.json", "stdout", "stderr", "exit"})
