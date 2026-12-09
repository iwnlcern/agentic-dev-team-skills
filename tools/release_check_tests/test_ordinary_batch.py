"""Controls for the native ordinary batch stages."""

from contextlib import contextmanager
from datetime import datetime
import hashlib
import json
import os
import selectors
from pathlib import Path
import py_compile
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from test_batch import batch, rc
from relay_engine import approval_seal


TIP = "a" * 40
PLAN = "b" * 64
# /tmp is short even where Python's default temp tree has a long macOS path.
TMP = Path("/tmp")


@contextmanager
def mask(value):
    prior = os.umask(value)
    try:
        yield
    finally:
        os.umask(prior)


class OrdinaryBatchTests(unittest.TestCase):
    def setUp(self):
        # The fold test classes share this setup. Restore the mask after fixture cleanup.
        self.enterContext(mask(0o022))
        area = tempfile.TemporaryDirectory(prefix="obh-", dir=TMP)
        self.addCleanup(area.cleanup)
        self.root = Path(area.name)
        self.repo = self.root / "checkout"
        self.repo.mkdir()

    def git(self, *args):
        return subprocess.check_output(["git", "-C", self.repo, *args],
                                       stderr=subprocess.PIPE, text=True).strip()

    def make_checkout(self):
        self.git("init", "-q")
        path = self.repo / "tracked"
        with mask(0o022):
            path.write_text("tracked\n")
        self.git("add", "tracked")
        self.git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                 "-c", "commit.gpgsign=false", "commit", "-qm", "fixture")
        return path, self.git("rev-parse", "HEAD")

    def assert_stop(self, kind, action, *args, **kwargs):
        self.assertTrue(hasattr(batch, "OrdinaryStop"), "the batch driver has no typed stops")
        with self.assertRaises(batch.OrdinaryStop) as raised:
            action(*args, **kwargs)
        self.assertEqual(raised.exception.kind, kind)
        return raised.exception

    def test_checkout_preflight_refuses_a_copy_with_no_git(self):
        self.assertTrue(hasattr(batch, "check_checkout"), "the batch driver has no Git checkout preflight")
        with mask(0o022):
            stop = self.assert_stop("custody-fault", batch.check_checkout, self.repo, TIP)
        self.assertIn(".git", str(stop))

    def test_checkout_checks_umask_file_mode_and_exact_tip(self):
        self.assertTrue(hasattr(batch, "check_checkout"), "the batch driver has no mode preflight")
        path, tip = self.make_checkout()
        with mask(0o077):
            self.assertIn("umask", str(self.assert_stop("custody-fault", batch.check_checkout,
                                                       self.repo, tip)))
        with mask(0o022):
            batch.check_checkout(self.repo, tip)
            self.assertIn("tip", str(self.assert_stop("custody-fault", batch.check_checkout,
                                                     self.repo, TIP)))
            path.chmod(0o600)
            self.assertIn("mode", str(self.assert_stop("custody-fault", batch.check_checkout,
                                                      self.repo, tip)))

    def test_disk_floor_is_inclusive_and_stops_below_floor(self):
        self.assertTrue(hasattr(batch, "check_ordinary_disk"), "no ordinary disk guard")
        usage = type("Usage", (), {"free": 100 * 1024})
        with patch.object(batch.shutil, "disk_usage", return_value=usage):
            self.assertEqual(batch.check_ordinary_disk(self.root, 100), 100)
            self.assert_stop("incomplete-run", batch.check_ordinary_disk, self.root, 101)

    def test_long_tmp_root_is_replaced_by_short_owned_folder(self):
        self.assertTrue(hasattr(batch, "ordinary_scratch"), "no socket path preflight")
        deep = self.root / ("a" * 100)
        deep.mkdir()
        with batch.ordinary_scratch(deep, TMP) as path:
            self.assertEqual(path.parent, TMP)
            self.assertTrue(path.is_dir())
        self.assertFalse(path.exists())
        self.assertEqual(list(deep.iterdir()), [])

    def test_acl_requires_setting_and_reading_the_default_attribute(self):
        self.assertTrue(hasattr(batch, "check_ordinary_acl"), "no ACL preflight")
        with patch.object(batch.os, "setxattr", create=True) as setter, \
             patch.object(batch.os, "getxattr", return_value=b"bad", create=True) as getter:
            self.assert_stop("custody-fault", batch.check_ordinary_acl, self.root)
            target, name, data = setter.call_args.args
            self.assertEqual(name, "system.posix_acl_default")
            self.assertEqual(getter.call_args.args, (target, name))
            self.assertFalse(target.exists())
            getter.side_effect = lambda *_: setter.call_args.args[2]
            batch.check_ordinary_acl(self.root)
            self.assertEqual(len(data), 28)
        self.assert_stop("custody-fault", batch.check_ordinary_acl, None)

    def test_verified_red_uses_result_ids_only(self):
        self.assertTrue(hasattr(batch, "classify_ordinary_step"), "no typed step classifier")
        result = dict(tests=2, failures=["mod.Case.test_red"], errors=[], skipped=0,
                      expected_failures=0, unexpected_successes=[])
        stop = self.assert_stop("verified-red", batch.classify_ordinary_step, "module", 1, result)
        self.assertEqual(stop.details["failing_tests"], ["mod.Case.test_red"])

    def test_non_test_failure_has_driver_exit_and_missing_test_result_is_incomplete(self):
        self.assertTrue(hasattr(batch, "classify_ordinary_step"), "no typed step classifier")
        stop = self.assert_stop("driver-error", batch.classify_ordinary_step, "generator", 7)
        self.assertEqual(stop.details["exit"], 7)
        self.assert_stop("incomplete-run", batch.classify_ordinary_step, "module", 1, None)

    def test_mac_gate_does_not_turn_foreign_partial_output_into_red(self):
        self.assertTrue(hasattr(batch, "check_ordinary_dependency"), "no sealed Linux stage gate")
        (self.root / "stderr").write_text("FAIL: test_forged\n")
        self.assert_stop("incomplete-run", batch.check_ordinary_dependency, self.root, TIP, PLAN)
        batch.write_json(self.root / "stage.json", {
            "stage": "debianhome", "tip": TIP, "plan": PLAN,
            "status": "stop", "stop": {"kind": "custody-fault"},
        })
        batch.seal(self.root)
        stop = self.assert_stop("incomplete-run", batch.check_ordinary_dependency, self.root, TIP, PLAN)
        self.assertEqual(stop.details["upstream_kind"], "custody-fault")
        self.assert_stop("custody-fault", batch.check_ordinary_dependency, self.root, TIP, TIP + PLAN)

    def test_native_runner_retains_timed_stderr_and_exit(self):
        self.assertTrue(hasattr(batch, "run_ordinary_step"), "no timed native runner")
        out = self.root / "step"
        cmd = [sys.executable, "-B", "-c",
               'import sys; sys.stderr.write("first\\nlast"); sys.exit(7)']
        self.assertEqual(batch.run_ordinary_step(cmd, self.repo, os.environ, out), 7)
        self.assertEqual((out / "stderr").read_bytes(), b"first\nlast")
        rows = [json.loads(line) for line in (out / "stderr-timeline.jsonl").read_text().splitlines()]
        self.assertEqual([row["text"] for row in rows], ["first\n", "last"])
        self.assertTrue(all(datetime.fromisoformat(row["at"]).utcoffset() is not None for row in rows))
        self.assertEqual((out / "exit").read_text().strip(), "7")

    def test_named_linux_selection_keeps_scanners_and_generator_checks(self):
        self.assertTrue(hasattr(batch, "ordinary_roster"), "no maintained cadence roster")
        selected = batch.ordinary_roster(rc, self.repo, "debianhome", {
            "linux": ["relay_engine.tests.test_demo"], "mac": [],
        }, [sys.executable], read_tree=False)
        ids = {step[0] for step in selected}
        self.assertIn("relay_engine.tests.test_demo", ids)
        self.assertTrue(batch.ORDINARY_SCANNERS <= ids)
        self.assertIn("generate-api.py --check", ids)
        self.assertIn("generate-plugins.py --check", ids)
        self.assertNotIn("release_check_tests", ids)

    def test_linux_stage_seals_actual_red_and_does_not_start_next_step(self):
        self.make_checkout()
        with mask(0o022):
            modules = self.repo / "tools/relay_engine/tests"
            modules.mkdir(parents=True)
            for name in sorted(batch.ORDINARY_SCANNERS | {"relay_engine.tests.test_demo"}):
                (modules / (name.rsplit(".", 1)[1] + ".py")).write_text(
                    "import unittest, sys\n"
                    "class Case(unittest.TestCase):\n"
                    "    def test_case(self):\n"
                    "        print('FAIL: unrelated partial output', file=sys.stderr)\n"
                    "        self.fail('actual red')\n")
            for name in ("generate-api.py", "generate-plugins.py"):
                (self.repo / "tools" / name).write_text("# not reached\n")
            self.git("add", "tools")
            self.git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                     "-c", "commit.gpgsign=false", "commit", "-qm", "witness")
            plan = {"tip": self.git("rev-parse", "HEAD"),
                    "linux": ["relay_engine.tests.test_demo"], "mac": ["test-adapter.sh"]}
            output = self.root / "out"
            release = SimpleNamespace(stopped=lambda: False, selected_steps=rc._selected_steps,
                                      steps=rc.step_table, exclusions=(), seal_guard=rc.seal_guard,
                                      seal_error=rc.SetupError, seal_difference=rc.SealDifference)
            scratch = batch.ordinary_scratch
            with patch.object(batch.sys, "platform", "linux"), \
                 patch.object(batch.Path, "home", return_value=self.root), \
                 patch.object(approval_seal, "production_root", return_value=self.root / "fixture-seal"), \
                 patch.object(batch, "ordinary_scratch", side_effect=lambda *_: scratch(TMP, TMP)), \
                 patch.object(batch, "check_ordinary_disk"), patch.object(batch, "check_ordinary_acl"):
                self.assertEqual(batch.run_ordinary(release, self.repo, output, plan,
                                                    "debianhome", os.environ), 2)
        stage = output / "debianhome"
        batch.verify_seal(stage)
        receipt = batch.read_json(stage / "stage.json")
        self.assertEqual(receipt["steps"], ["001-relay_engine.tests.test_demo"])
        self.assertEqual(receipt["stop"]["kind"], "verified-red")
        self.assertEqual(receipt["stop"]["failing_tests"],
                         ["relay_engine.tests.test_demo.Case.test_case"])

    def test_power_history_only_counts_transitions_inside_the_window(self):
        self.assertTrue(hasattr(batch, "ordinary_power_events"), "no native power witness")
        raw = "\n".join([
            "2026-12-08 04:00:00 +0000 Sleep entering sleep",
            "2026-12-08 05:00:02 +0000 Assertions Sleep from another log kind",
            "2026-12-08 05:00:03 +0000 DarkWake DarkWake from Deep Idle",
            "2026-12-08 05:00:10 +0000 Wake from Deep Idle",
        ])
        start = datetime.fromisoformat("2026-12-08T05:00:00+00:00")
        end = datetime.fromisoformat("2026-12-08T05:00:05+00:00")
        self.assertEqual(batch.ordinary_power_events(raw, start, end), [raw.splitlines()[2]])


class HostClaimTests(unittest.TestCase):
    @contextmanager
    def child(self, folder, seat):
        source = (
            "import sys; from pathlib import Path; from release_check_batch import host_claim\n"
            "with host_claim(Path(sys.argv[1]), sys.argv[2], sys.argv[3], 'debianhome', plan=sys.argv[4], out=Path(sys.argv[1])) as claim:\n"
            "    print('entered', flush=True)\n"
            "    claim.exit = int(sys.stdin.readline())\n"
        )
        tools = str(Path(batch.__file__).resolve().parent)
        with subprocess.Popen([sys.executable, "-B", "-c", source, str(folder), seat, TIP, PLAN],
                              env=dict(os.environ, PYTHONPATH=tools), stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as child:
            try:
                yield child
            finally:
                if child.poll() is None:
                    child.kill()
                    child.wait(timeout=5)

    def readable(self, child, timeout):
        with selectors.DefaultSelector() as selector:
            selector.register(child.stdout, selectors.EVENT_READ)
            return bool(selector.select(timeout=timeout))

    def entered(self, child):
        self.assertTrue(self.readable(child, 8), "claimant did not acquire its lock")
        line = child.stdout.readline()
        self.assertEqual(line, "entered\n", child.stderr.read() if not line else "")

    def test_second_claim_waits_for_release_and_each_claim_has_one_line(self):
        self.assertTrue(hasattr(batch, "host_claim"), "no host lock")
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            with self.child(folder / "normal", "test.first") as first:
                self.entered(first)
                with self.child(folder / "normal", "test.second") as second:
                    self.assertFalse(self.readable(second, 0.3))
                    first.stdin.write("7\n")
                    first.stdin.flush()
                    self.assertEqual(first.wait(timeout=5), 0)
                    self.entered(second)
                    second.stdin.write("0\n")
                    second.stdin.flush()
                    self.assertEqual(second.wait(timeout=5), 0)
            rows = [json.loads(line) for line in (folder / "normal" / "claims.jsonl").read_text().splitlines()]
            self.assertEqual([(row["seat"], row["exit"]) for row in rows],
                             [("test.first", 7), ("test.second", 0)])
            for row in rows:
                self.assertEqual((row["tip"], row["stage"]), (TIP, "debianhome"))
                self.assertLessEqual(row["start"], row["end"])

    def test_killed_holder_releases_lock_and_next_claim_records_missing_end(self):
        self.assertTrue(hasattr(batch, "host_claim"), "no host lock")
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            with self.child(folder, "test.first") as first:
                self.entered(first)
                first.kill()
                self.assertLess(first.wait(timeout=5), 0)
            with self.child(folder, "test.second") as second:
                self.entered(second)
                second.stdin.write("0\n")
                second.stdin.flush()
                self.assertEqual(second.wait(timeout=5), 0)
            rows = [json.loads(line) for line in (folder / "claims.jsonl").read_text().splitlines()]
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0]["seat"], "test.first")
            self.assertIsNone(rows[0]["end"])
            self.assertIsNone(rows[0]["exit"])
            self.assertEqual(rows[1]["previous_missing_end"], rows[0]["id"])
            self.assertEqual(rows[1]["exit"], 0)
            self.assertFalse((folder / "active.json").exists())


class FoldContracts(unittest.TestCase):
    """End-to-end controls for the six review items."""

    setUp = OrdinaryBatchTests.setUp
    git = OrdinaryBatchTests.git
    make_checkout = OrdinaryBatchTests.make_checkout
    assert_stop = OrdinaryBatchTests.assert_stop

    def test_hidden_index_flags_refuse_tampered_tracked_files(self):
        path, tip = self.make_checkout()
        with mask(0o022):
            for flag in ("assume-unchanged", "skip-worktree"):
                with self.subTest(flag=flag):
                    self.git("update-index", "--" + flag, path.name)
                    try:
                        path.write_text("tampered\n")
                        stop = self.assert_stop("custody-fault", batch.check_checkout, self.repo, tip)
                        self.assertIn(path.name, str(stop))
                    finally:
                        path.write_text("tracked\n")
                        self.git("update-index", "--no-" + flag, path.name)

    def test_checkout_refuses_importable_ignored_or_untracked_tools(self):
        _, tip = self.make_checkout()
        with mask(0o022):
            (self.repo / "tools").mkdir()
            (self.repo / ".git" / "info" / "exclude").write_text("tools/shadow.py\n")
            for name in ("shadow.py", "other.py"):
                with self.subTest(name=name):
                    path = self.repo / "tools" / name
                    path.write_text("pass\n")
                    try:
                        self.assert_stop("custody-fault", batch.check_checkout, self.repo, tip)
                    finally:
                        path.unlink()

    def test_checkout_refuses_dirty_content_with_ordinary_git_flags(self):
        path, tip = self.make_checkout()
        path.write_text("changed content in place\n")
        with mask(0o022):
            self.assert_stop("custody-fault", batch.check_checkout, self.repo, tip)

    def test_leftover_step_group_is_gone_before_guard(self):
        out = self.root / "step"
        seen = []
        def guard():
            group = int((out / "stdout").read_text().strip())
            rows = subprocess.check_output(["ps", "-axo", "pgid=,stat="], text=True).splitlines()
            live = [state for raw in rows if len(parts := raw.split()) == 2
                    for pgid, state in [parts] if int(pgid) == group and not state.startswith("Z")]
            self.assertEqual(live, [])
            seen.append(group)
        self.assertEqual(batch.run_ordinary_step(
            ["/bin/bash", "-c", 'echo "$$"; sleep 4 & exit 0'],
            self.repo, os.environ, out, guard), 0)
        self.assertEqual(len(seen), 1)

    def test_quiet_select_followed_by_child_exit_preserves_stderr(self):
        real_selector, real_spawn = selectors.DefaultSelector, subprocess.Popen
        children = []

        def spawn(*args, **kwargs):
            child = real_spawn(*args, **kwargs)
            children.append(child)
            return child

        def quiet_first():
            selector = real_selector()
            wait = selector.select
            def select(timeout=None):
                if not have_quiet:
                    have_quiet.append(True)
                    children[0].wait(timeout=5)
                    return []
                return wait(timeout)
            have_quiet = []
            selector.select = select
            return selector
        out = self.root / "step"
        with patch.object(batch.subprocess, "Popen", side_effect=spawn), \
             patch.object(batch.selectors, "DefaultSelector", side_effect=quiet_first):
            self.assertEqual(batch.run_ordinary_step(
                [sys.executable, "-B", "-c", 'import sys; print("last", file=sys.stderr)'],
                self.repo, os.environ, out), 0)
        self.assertEqual((out / "stderr").read_text(), "last\n")

    def test_post_step_guard_can_stop_zero_exit(self):
        def guard():
            raise batch.OrdinaryStop("incomplete-run", "lost post-step guard")
        out = self.root / "step"
        self.assert_stop("incomplete-run", batch.run_ordinary_step,
                         [sys.executable, "-B", "-c", "pass"], self.repo, os.environ, out, guard)
        self.assertEqual((out / "exit").read_text().strip(), "0")

    def test_power_fault_or_sleep_does_not_replace_test_failure(self):
        for fault in (None, OSError("pmset failed")):
            with self.subTest(history_fault=fault):
                out = self.root / ("fault" if fault else "sleep")
                out.mkdir()
                child = SimpleNamespace(pid=123, poll=lambda: None)
                @contextmanager
                def spawn(*args, **kwargs):
                    yield child
                answer = "pid 123(caffeinate): PreventUserIdleSystemSleep"
                raw = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %z") + " Sleep example"
                with patch.object(batch.subprocess, "Popen", side_effect=spawn), \
                     patch.object(batch.subprocess, "check_output", side_effect=[answer, fault or raw]), \
                     patch.object(batch, "terminate"):
                    with self.assertRaises(batch.OrdinaryStop) as raised:
                        with batch.ordinary_power(out):
                            raise batch.OrdinaryStop("verified-red", "test red", failing_tests=["test.id"])
                self.assertEqual(raised.exception.kind, "verified-red")
                self.assertEqual(raised.exception.details["failing_tests"], ["test.id"])
                power = batch.read_json(out / "power.json")
                if fault:
                    self.assertEqual(power["fault"]["kind"], "custody-fault")
                else:
                    self.assertEqual(power["events"], [raw])

    def check_incomplete_test_receipt(self, **overrides):
        receipt = dict(tests=1, skipped=0, expected_failures=0, failures=[], errors=[],
                       unexpected_successes=[])
        receipt.update(overrides)
        self.assert_stop("incomplete-run", batch.classify_ordinary_step, "fixture", 0, receipt)

    def test_classifier_rejects_skips(self):
        self.check_incomplete_test_receipt(skipped=1)

    def test_classifier_rejects_expected_failures(self):
        self.check_incomplete_test_receipt(expected_failures=1)

    def test_classifier_rejects_zero_tests(self):
        self.check_incomplete_test_receipt(tests=0)

    def test_empty_unittest_child_is_nonzero_and_keeps_receipt(self):
        (self.repo / "test_empty.py").write_text("# nothing to run\n")
        out = self.root / "step"
        receipt = out / "unittest.json"
        code = batch.run_ordinary_step(
            [sys.executable, "-B", "-c", batch._ORDINARY_UNITTEST, str(receipt), "discover", ".", "test_empty.py"],
            self.repo, os.environ, out)
        self.assertEqual(code, 1)
        self.assertEqual(batch.read_json(receipt)["tests"], 0)

    def check_invalid_sealed_dependency(self, **overrides):
        rec = dict(stage="debianhome", tip=TIP, plan=PLAN, status="pass")
        rec.update(overrides)
        batch.write_json(self.root / "stage.json", rec)
        batch.seal(self.root)
        self.assert_stop("custody-fault", batch.check_ordinary_dependency, self.root, TIP, PLAN)

    def test_sealed_dependency_rejects_wrong_tip(self):
        self.check_invalid_sealed_dependency(tip="c" * 40)

    def test_sealed_dependency_rejects_pass_with_stop(self):
        self.check_invalid_sealed_dependency(stop={"kind": "custody-fault"})

    def run_fixture_stage(self, tip, source, stage, output, *, claimed=False, test_args=None):
        plan = {"tip": tip, "linux": ["fixture"], "mac": ["fixture"]}
        release = SimpleNamespace(stopped=lambda: False, seal_guard=rc.seal_guard,
                                  seal_error=rc.SetupError, seal_difference=rc.SealDifference)
        scratch = batch.ordinary_scratch
        argv = [sys.executable, "-B", "-c", source]
        with mask(0o022), patch.object(batch.sys, "platform", "darwin" if stage == "mac-witness" else "linux"), \
             patch.object(batch.Path, "home", return_value=self.root), \
             patch.object(approval_seal, "production_root", return_value=self.root / "fixture-seal"), \
             patch.object(batch, "ordinary_scratch", side_effect=lambda *_: scratch(TMP, TMP)), \
             patch.object(batch, "check_ordinary_disk"), patch.object(batch, "check_ordinary_acl"), \
             patch.object(batch, "ordinary_power", side_effect=lambda _: batch._without_power()), \
             patch.object(batch, "ordinary_roster", return_value=[("fixture", argv, test_args)]):
            args = (release, self.repo, output, plan, stage, os.environ)
            code = (batch.run_claimed_ordinary(*args, seat="test.fixture") if claimed
                    else batch.run_ordinary(*args))
        dst = output / stage
        batch.verify_seal(dst)
        return code, batch.read_json(dst / "stage.json")

    def check_passed_fixture_stage(self, tip, stage, out):
        code, record = self.run_fixture_stage(tip, 'print("own witness")', stage, out)
        self.assertEqual((code, record["status"], record["steps"]), (0, "pass", ["001-fixture"]))
        self.assertNotIn("stop", record)
        self.assertEqual((out / stage / "001-fixture" / "stdout").read_text(), "own witness\n")

    def test_fake_linux_stage_seals_pass(self):
        _, tip = self.make_checkout()
        self.check_passed_fixture_stage(tip, "debianhome", self.root / "out")

    def test_mac_witness_reports_upstream_seal_stop_as_incomplete(self):
        _, tip = self.make_checkout()
        out = self.root / "out"
        root = self.root / "fixture-seal"
        root.mkdir()
        source = f'from pathlib import Path; Path({str(root / "changed")!r}).touch()'
        code, record = self.run_fixture_stage(tip, source, "debianhome", out)
        self.assertEqual((code, record["stop"]["kind"]), (2, "seal-difference"))
        code, record = self.run_fixture_stage(tip, "raise AssertionError('not run')", "mac-witness", out)
        self.assertEqual((code, record["stop"]["kind"], record["stop"].get("upstream_kind"), record["steps"]),
                         (2, "incomplete-run", "seal-difference", []))

    def test_ordinary_keeps_seal_stop_alongside_step_failure(self):
        _, tip = self.make_checkout()
        root = self.root / "fixture-seal"
        root.mkdir()
        source = f'from pathlib import Path; Path({str(root / "changed")!r}).touch(); raise SystemExit(3)'
        code, record = self.run_fixture_stage(tip, source, "debianhome", self.root / "out")
        self.assertEqual((code, record["stop"]["kind"]), (2, "driver-error"))
        self.assertEqual(record["seal_stop"]["kind"], "seal-difference")

    def test_fake_mac_stage_reads_passed_linux_stage_and_seals_pass(self):
        _, tip = self.make_checkout()
        out = self.root / "out"
        self.check_passed_fixture_stage(tip, "debianhome", out)
        self.check_passed_fixture_stage(tip, "mac-witness", out)

    def test_final_checkout_check_prevents_dirty_stage_pass(self):
        _, tip = self.make_checkout()
        code, record = self.run_fixture_stage(
            tip, 'from pathlib import Path; Path("tracked").write_text("dirty\\n")',
            "debianhome", self.root / "out")
        self.assertEqual(code, 2)
        self.assertEqual(record["stop"]["kind"], "custody-fault")
        self.assertEqual(record["steps"], ["001-fixture"])

    def test_driver_holds_lock_and_worker_does_not_inherit_it(self):
        _, tip = self.make_checkout()
        out = self.root / "out"
        log_path = self.root / "remote-work/host-claims"
        lock = log_path / "host.lock"
        source = f"""
import os, fcntl
path = {str(lock)!r}
target = os.stat(path)
for name in os.listdir("/dev/fd"):
    try:
        fd = os.fstat(int(name))
    except OSError:
        continue
    assert (fd.st_dev, fd.st_ino) != (target.st_dev, target.st_ino), "step inherited the host lock"
with open(path, "rb") as contender:
    try:
        fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        pass
    else:
        raise AssertionError("driver held no host lock")
"""
        code, _ = self.run_fixture_stage(tip, source, "debianhome", out, claimed=True)
        self.assertEqual(code, 0, (out / "debianhome/001-fixture/stderr").read_text())

    def test_closed_claim_names_canonical_plan_and_output(self):
        _, tip = self.make_checkout()
        out = self.root / "out"
        code, record = self.run_fixture_stage(tip, "pass", "debianhome", out, claimed=True)
        self.assertEqual(code, 0)
        data = (self.root / "remote-work/host-claims/claims.jsonl").read_bytes()
        self.assertEqual(data.count(b"\n"), 1)
        self.assertTrue(data.endswith(b"\n"))
        row = json.loads(data)
        self.assertEqual((row["plan"], row["out"], row["exit"]), (record["plan"], str(out.resolve()), 0))

    def test_claim_recovery_never_appends_the_same_row_twice(self):
        folder = self.root / "claims"
        with batch.host_claim(folder, "first", TIP, "debianhome", plan=PLAN, out=folder) as claim:
            claim.exit = 0
        log = folder / "claims.jsonl"
        seen = json.loads(log.read_text())
        batch.write_json(folder / "active.json", seen)
        with batch.host_claim(folder, "second", TIP, "debianhome", plan=PLAN, out=folder) as claim:
            claim.exit = 0
        rows = [json.loads(line) for line in log.read_text().splitlines()]
        self.assertEqual([row["seat"] for row in rows], ["first", "second"])
        self.assertFalse((folder / "active.json").exists())

    def test_damaged_last_claim_line_refuses_new_claim_without_modifying_ledger(self):
        folder = self.root / "claims"
        folder.mkdir()
        log = folder / "claims.jsonl"
        old = b'{"id":"lost-newline"}'
        log.write_bytes(old)
        with self.assertRaisesRegex(batch.Refusal, "claims.jsonl"):
            with batch.host_claim(folder, "test.fixture", TIP, "debianhome", plan=PLAN, out=folder):
                self.fail("damaged claim log admitted a new claim")
        self.assertEqual(log.read_bytes(), old)
        self.assertFalse((folder / "active.json").exists())

    def test_claim_append_writes_one_line_then_fsyncs_before_return(self):
        log = self.root / "claims.jsonl"
        events = []
        write, fsync = os.write, os.fsync
        def capture_write(fd, data):
            events.append(("write", data))
            return write(fd, data)
        def capture_sync(fd):
            events.append(("fsync", fd))
            return fsync(fd)
        with patch.object(batch.os, "write", side_effect=capture_write), \
             patch.object(batch.os, "fsync", side_effect=capture_sync):
            batch._append_claim(log, {"id": "first"})
        self.assertEqual([kind for kind, _ in events], ["write", "fsync"])
        self.assertEqual(events[0][1], b'{"id":"first"}\n')
        self.assertEqual(log.read_bytes(), events[0][1])


class SecondFoldContracts(unittest.TestCase):
    setUp = FoldContracts.setUp
    git = FoldContracts.git
    make_checkout = FoldContracts.make_checkout
    assert_stop = FoldContracts.assert_stop
    run_fixture_stage = FoldContracts.run_fixture_stage

    def test_fold2_root_module_cannot_shadow_stdlib(self):
        _, tip = self.make_checkout()
        (self.repo / "json.py").write_text("raise RuntimeError('root module loaded')\n")
        with mask(0o022):
            self.assert_stop("custody-fault", batch.check_checkout, self.repo, tip)

    def test_fold2_root_package_cannot_shadow_stdlib(self):
        _, tip = self.make_checkout()
        (self.repo / "json").mkdir()
        (self.repo / "json" / "__init__.py").write_text("# untracked package\n")
        with mask(0o022):
            self.assert_stop("custody-fault", batch.check_checkout, self.repo, tip)

    def test_fold2_linked_root_package_cannot_shadow_stdlib(self):
        _, tip = self.make_checkout()
        outside = self.root / "outside-package"
        outside.mkdir()
        (outside / "__init__.py").write_text("# linked package\n")
        (self.repo / "json").symlink_to(outside, target_is_directory=True)
        with mask(0o022):
            self.assert_stop("custody-fault", batch.check_checkout, self.repo, tip)

    def test_fold2_tracked_tools_namespace_is_importable(self):
        self.make_checkout()
        package = self.repo / "tools" / "adapters"
        package.mkdir(parents=True)
        (package / "__init__.py").write_text("sentinel = 7\n")
        self.git("add", "tools")
        self.git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                 "-c", "commit.gpgsign=false", "commit", "-qm", "adapter fixture")
        tip = self.git("rev-parse", "HEAD")
        code, receipt = self.run_fixture_stage(
            tip, "from tools.adapters import sentinel; assert sentinel == 7", "debianhome", self.root / "result")
        self.assertEqual((code, receipt["status"]), (0, "pass"), receipt)

    def test_fold2_sourceless_bytecode_still_blocks_checkout(self):
        _, tip = self.make_checkout()
        path = self.repo / "tools" / "sample.pyc"
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(b"test file")
        with mask(0o022):
            self.assert_stop("custody-fault", batch.check_checkout, self.repo, tip)

    def test_fold2_leftover_receipt_names_killed_member_and_stage_passes(self):
        _, tip = self.make_checkout()
        source = """import subprocess
p = subprocess.Popen(['/bin/sleep', '30'])
print(p.pid, flush=True)
"""
        code, record = self.run_fixture_stage(tip, source, "debianhome", self.root / "out")
        self.assertEqual((code, record["status"]), (0, "pass"), record)
        out = self.root / "out/debianhome/001-fixture"
        pid = int((out / "stdout").read_text())
        report = out / "group.json"
        self.assertTrue(report.is_file(), "no step group receipt")
        self.assertIn({"pid": pid, "command": "/bin/sleep 30"}, batch.read_json(report)["leftovers"])
        self.assertEqual(record["leftovers"], ["001-fixture"])

    def test_fold2_ps_timeout_is_secondary_to_verified_red(self):
        _, tip = self.make_checkout()
        out = self.root / "out"
        receipt = out / "debianhome/001-fixture/unittest.json"
        source = f"""import json, pathlib, subprocess
subprocess.Popen(['/bin/sleep', '30'])
pathlib.Path({str(receipt)!r}).write_text(json.dumps(dict(
    tests=1, skipped=0, expected_failures=0, failures=['fixture.Case.test_red'],
    errors=[], unexpected_successes=[])))
raise SystemExit(1)
"""
        real = subprocess.check_output

        probes = []

        def probe(argv, *args, **kwargs):
            if argv[0] in {"ps", "/bin/ps"}:
                probes.append(argv[0])
                raise subprocess.TimeoutExpired(argv, 2)
            return real(argv, *args, **kwargs)

        with patch.object(batch.subprocess, "check_output", side_effect=probe):
            code, record = self.run_fixture_stage(tip, source, "debianhome", out, test_args=["fixture"])
        self.assertEqual(code, 2)
        self.assertEqual(record["stop"]["kind"], "verified-red", record)
        self.assertEqual(record["stop"]["failing_tests"], ["fixture.Case.test_red"])
        self.assertTrue(probes)
        self.assertEqual(set(probes), {"/bin/ps"})
        fault = batch.read_json(receipt.parent / "group.json")["fault"]
        self.assertIn("timed out", fault["message"])

    def test_fold2_zombie_not_live_when_signal_probe_denied(self):
        with patch.object(batch.os, "killpg", side_effect=PermissionError), \
             patch.object(batch.subprocess, "check_output", return_value=b"4321 4321 Z Mon Dec  7 10:00:00 2026 exited\n"):
            self.assertFalse(batch._ordinary_group_live(4321))

    def test_fold2_permission_denied_does_not_hide_live_group(self):
        with patch.object(batch.os, "killpg", side_effect=PermissionError), \
             patch.object(batch.subprocess, "check_output", return_value=b"4321 4321 S Mon Dec  7 10:00:00 2026 /bin/sleep 30\n"):
            self.assertTrue(batch._ordinary_group_live(4321))

    def test_fold2_kill_escalation_after_term_ignored(self):
        source = """import os, signal, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
print(os.getpid(), flush=True)
time.sleep(8)
"""
        out = self.root / "step"

        def guard():
            if (out / "stdout").stat().st_size:
                raise batch.OrdinaryStop("incomplete-run", "fixture stop")

        stop = self.assert_stop("incomplete-run", batch.run_ordinary_step,
                                [sys.executable, "-B", "-c", source],
                                self.repo, os.environ, out, guard)
        self.assertIn("fixture stop", str(stop))
        self.assertEqual((out / "exit").read_text().strip(), "-9")

    def test_fold2_open_stderr_outside_group_never_passes(self):
        pidfile = self.root / "outside"
        source = f"""import pathlib, subprocess, sys, time
p = subprocess.Popen([sys.executable, '-B', '-c', 'import time; time.sleep(30)'],
                     start_new_session=True, stdout=subprocess.DEVNULL)
pathlib.Path({str(pidfile)!r}).write_text(str(p.pid))
"""
        try:
            stop = self.assert_stop("incomplete-run", batch.run_ordinary_step,
                                    [sys.executable, "-B", "-c", source],
                                    self.repo, os.environ, self.root / "step")
            self.assertIn("stderr remained open", str(stop))
        finally:
            if pidfile.exists():
                try:
                    os.kill(int(pidfile.read_text()), 9)
                except ProcessLookupError:
                    pass

    def test_fold2_next_claim_stops_owned_work_after_driver_dies(self):
        _, tip = self.make_checkout()
        pidfile = self.root / "worker.pid"
        folder = self.root / "remote-work/host-claims"
        worker = (
            f"import json,os,time; from pathlib import Path; "
            f"Path({str(pidfile)!r}).write_text(json.dumps([os.getpid(), os.getpgrp()]));"
            "time.sleep(30)"
        )
        driver_code = (
            "from test_ordinary_batch import FoldContracts, Path;"
            "case=FoldContracts();"
            f"case.root=Path({str(self.root)!r});case.repo=Path({str(self.repo)!r});"
            f"case.run_fixture_stage({tip!r},{worker!r},'debianhome',case.root/'first',claimed=True)"
        )
        env = dict(os.environ, PYTHONPATH=os.pathsep.join(
            [str(Path(__file__).resolve().parent), str(Path(batch.__file__).resolve().parent)]))
        with subprocess.Popen([sys.executable, "-B", "-P", "-c", driver_code], env=env,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as driver:
            pid = None
            cleaned = False
            try:
                for _ in range(500):
                    if pidfile.is_file() and pidfile.read_text():
                        pid, group = json.loads(pidfile.read_text())
                        break
                    if driver.poll() is not None:
                        break
                    time.sleep(.02)
                self.assertIsNotNone(pid, "worker did not reach the fixture")
                driver.kill()
                self.assertEqual(driver.wait(timeout=5), -9)
                with batch.host_claim(folder, "next", tip, "debianhome", plan=PLAN, out=folder) as claim:
                    listing = subprocess.check_output(["/bin/ps", "-axo", "pid=,stat="], text=True)
                    self.assertFalse(any(int(p) == pid and not state.startswith("Z")
                                         for p, state in (line.split() for line in listing.splitlines())),
                                     "the next driver admitted a claim with the old worker alive")
                    cleaned = True
                    claim.exit = 0
                rows = [json.loads(line) for line in (folder / "claims.jsonl").read_text().splitlines()]
                self.assertEqual(rows[1]["previous_missing_end"], rows[0]["id"])
                self.assertEqual(rows[0]["step_group"]["pgid"], group)
            finally:
                if driver.poll() is None:
                    driver.kill()
                    driver.wait(timeout=5)
                if pid is not None and not cleaned:
                    try:
                        os.killpg(group, 9)
                    except ProcessLookupError:
                        pass


class ThirdFoldContracts(unittest.TestCase):
    setUp = FoldContracts.setUp
    git = FoldContracts.git
    make_checkout = FoldContracts.make_checkout
    assert_stop = FoldContracts.assert_stop
    run_fixture_stage = FoldContracts.run_fixture_stage

    def test_fold3_refuses_unchecked_cache_beside_restored_source(self):
        self.make_checkout()
        module = self.repo / "tools" / "fixture" / "__init__.py"
        module.parent.mkdir(parents=True)
        original = "value = 'tracked'\n"
        module.write_text(original)
        self.git("add", "tools")
        self.git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                 "-c", "commit.gpgsign=false", "commit", "-qm", "tracked fixture")
        tip = self.git("rev-parse", "HEAD")
        module.write_text("value = 'cache-only fixture'\n")
        cache = py_compile.compile(str(module), doraise=True,
                                   invalidation_mode=py_compile.PycInvalidationMode.UNCHECKED_HASH)
        module.write_text(original)
        self.assertTrue(Path(cache).is_file())
        with mask(0o022):
            self.assert_stop("custody-fault", batch.check_checkout, self.repo, tip)

    def test_fold3_refuses_nested_root_cache(self):
        _, tip = self.make_checkout()
        path = self.repo / "fixture" / "__pycache__" / "value.pyc"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"untracked fixture")
        with mask(0o022):
            self.assert_stop("custody-fault", batch.check_checkout, self.repo, tip)

    def test_fold3_refuses_linked_tools_package(self):
        _, tip = self.make_checkout()
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "__init__.py").write_text("sentinel = 1\n")
        tools = self.repo / "tools"
        tools.mkdir(exist_ok=True)
        (tools / "fixture").symlink_to(outside, target_is_directory=True)
        with mask(0o022):
            self.assert_stop("custody-fault", batch.check_checkout, self.repo, tip)

    def recovered_after_driver_kill(self, *, exit_worker, change_zone, record_locale="C", recover_locale=None):
        _, tip = self.make_checkout()
        state = self.root / "worker.json"
        release = self.root / "allow-worker-exit"
        folder = self.root / "remote-work/host-claims"
        worker = f"""import json, os, pathlib, subprocess, time
p = subprocess.Popen(['/bin/sleep', '40'])
pathlib.Path({str(state)!r}).write_text(json.dumps([os.getpid(), os.getpgrp(), p.pid]))
while not pathlib.Path({str(release)!r}).exists():
    time.sleep(.025)
"""
        driver_code = (
            "from test_ordinary_batch import FoldContracts, Path;"
            "case=FoldContracts();"
            f"case.root=Path({str(self.root)!r});case.repo=Path({str(self.repo)!r});"
            f"case.run_fixture_stage({tip!r},{worker!r},'debianhome',case.root/'first',claimed=True)"
        )
        env = dict(os.environ, PYTHONPATH=os.pathsep.join(
            [str(Path(__file__).resolve().parent), str(Path(batch.__file__).resolve().parent)]),
                   TZ="UTC0", LC_ALL=record_locale)
        def is_live(pid):
            raw = subprocess.check_output(["/bin/ps", "-axo", "pid=,stat="], text=True)
            return any(int(p) == pid and not stat.startswith("Z")
                       for p, stat in (line.split() for line in raw.splitlines()))

        with subprocess.Popen([sys.executable, "-B", "-P", "-c", driver_code], env=env,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as driver:
            pids = None
            cleaned = False
            try:
                for _ in range(500):
                    if state.is_file() and state.read_text():
                        pids = json.loads(state.read_text())
                        break
                    if driver.poll() is not None:
                        break
                    time.sleep(.02)
                self.assertIsNotNone(pids, "worker did not start")
                worker_pid, pgid, leftover_pid = pids
                driver.kill()
                self.assertEqual(driver.wait(timeout=5), -9)
                if exit_worker:
                    release.touch()
                    for _ in range(200):
                        if not is_live(worker_pid):
                            break
                        time.sleep(.02)
                    self.assertFalse(is_live(worker_pid), "workload leader did not exit")
                    self.assertTrue(is_live(leftover_pid), "fixture did not leave a live child")
                changes = {"TZ": "PST8PDT", "LC_ALL": "POSIX"} if change_zone else {"TZ": "UTC0", "LC_ALL": "C"}
                if recover_locale is not None:
                    changes["LC_ALL"] = recover_locale
                try:
                    with patch.dict(os.environ, changes), batch.host_claim(
                            folder, "next", tip, "debianhome", plan=PLAN, out=folder) as claim:
                        self.assertFalse(is_live(leftover_pid), "recovery admitted overlap")
                        self.assertFalse(is_live(worker_pid), "recovery left the worker alive")
                        cleaned = True
                        claim.exit = 0
                except batch.OrdinaryStop as stop:
                    self.fail(str(stop))
                rows = [json.loads(line) for line in (folder / "claims.jsonl").read_text().splitlines()]
                self.assertEqual(rows[0]["step_group"]["pgid"], pgid)
                self.assertEqual(rows[1]["previous_missing_end"], rows[0]["id"])
            finally:
                if driver.poll() is None:
                    driver.kill()
                    driver.wait(timeout=5)
                if pids is not None and not cleaned:
                    # This fixture created and recorded the group in this run.
                    try:
                        os.killpg(pids[1], 9)
                    except ProcessLookupError:
                        pass

    def test_fold3_recovers_group_after_workload_exits(self):
        self.recovered_after_driver_kill(exit_worker=True, change_zone=False)

    def test_fold3_recovers_across_timezone_and_locale(self):
        self.recovered_after_driver_kill(exit_worker=False, change_zone=True)

    def test_fold3_unverified_recovery_never_signals(self):
        for fault in (subprocess.TimeoutExpired(["/bin/ps"], 2), None):
            with self.subTest(ps_fault=bool(fault)):
                folder = self.root / ("fault" if fault else "unknown")
                folder.mkdir()
                active = folder / "active.json"
                row = dict(id="previous", seat="first", tip=TIP, stage="debianhome", start="start",
                           end=None, exit=None, step_group={"pgid": 4321, "leader_start": "old leader"})
                batch.write_json(active, row)
                before = active.read_bytes()
                with patch.object(batch.subprocess, "check_output", side_effect=[fault] if fault else None,
                                  return_value=b"4322 4321 S Mon Dec  7 10:00:00 2026 unrelated\n"), \
                     patch.object(batch.os, "killpg") as signal_group:
                    with self.assertRaises(batch.OrdinaryStop):
                        with batch.host_claim(folder, "next", TIP, "debianhome", plan=PLAN, out=folder):
                            self.fail("unverified recovery admitted a new claim")
                    signal_group.assert_not_called()
                self.assertEqual(active.read_bytes(), before)
                self.assertFalse((folder / "claims.jsonl").exists())

    def test_fold3_recovery_ps_fault_after_term_prevents_escalation(self):
        token = "e" * 32
        started = "Mon Dec 7 10:00:00 2026"
        members = f"4321 4321 S {started} anchor {token}\n".encode()
        with patch.object(batch.subprocess, "check_output",
                          side_effect=[members, subprocess.TimeoutExpired(["/bin/ps"], 2)]), \
             patch.object(batch.os, "killpg") as signal_group:
            self.assert_stop("custody-fault", batch._stop_ordinary_group, 4321, {"leftovers": []},
                             leader_start=started, anchor_token=token)
        self.assertEqual([c.args[1] for c in signal_group.call_args_list], [15, 0])

    def test_fold3_reused_leader_with_a_different_token_is_not_signaled(self):
        started = "Mon Dec 7 10:00:00 2026"
        members = f"4321 4321 S {started} unrelated\n".encode()
        with patch.object(batch.subprocess, "check_output", return_value=members), \
             patch.object(batch.os, "killpg") as signal_group:
            self.assert_stop("custody-fault", batch._stop_ordinary_group, 4321, {"leftovers": []},
                             leader_start=started, anchor_token="e" * 32)
        signal_group.assert_not_called()

    def test_fold4_recovers_under_a_locale_that_changes_ps_start_time(self):
        locales = subprocess.check_output(["locale", "-a"], text=True).splitlines()
        french = next((name for name in locales
                       if name.lower().replace("-", "") == "fr_fr.utf8"), None)
        if french is None:
            self.skipTest("host lacks the fr_FR.UTF-8 locale")
        ps = ["/bin/ps", "-p", str(os.getpid()), "-o", "lstart="]
        c_start = subprocess.check_output(ps, env=dict(os.environ, TZ="UTC0", LC_ALL="C")).strip()
        fr_start = subprocess.check_output(ps, env=dict(os.environ, TZ="UTC0", LC_ALL=french)).strip()
        self.assertNotEqual(b" ".join(fr_start.split()), b" ".join(c_start.split()),
                            "the installed French locale must change the actual ps start time")
        self.recovered_after_driver_kill(exit_worker=False, change_zone=False,
                                         record_locale=french, recover_locale="C")

    def test_fold4_legacy_receipt_with_wrong_start_time_cannot_signal_group(self):
        active = self.root / "active.json"
        row = dict(id="legacy", seat="first", tip=TIP, stage="debianhome", start="start",
                   end=None, exit=None, step_group={"pgid": 4321, "leader_start": "Mon Dec 7 09:00:00 2026"})
        batch.write_json(active, row)
        before = active.read_bytes()
        different = b"4321 4321 S Mon Dec 7 10:00:00 2026 unrelated\n"
        with patch.object(batch.subprocess, "check_output", side_effect=[different, b""]), \
             patch.object(batch.os, "killpg") as signal_group:
            with self.assertRaises(batch.OrdinaryStop) as raised:
                with batch.host_claim(self.root, "next", TIP, "debianhome", plan=PLAN, out=self.root):
                    self.fail("recovery admitted a new claim for the wrong group")
            self.assertEqual(raised.exception.kind, "custody-fault")
            signal_group.assert_not_called()
        self.assertEqual(active.read_bytes(), before)
        self.assertFalse((self.root / "claims.jsonl").exists())

    def test_fold4_recovery_refuses_kill_if_the_leader_changes_after_term(self):
        token = "e" * 32
        started = "Mon Dec 7 10:00:00 2026"
        owner = f"4321 4321 S {started} anchor {token}\n".encode()
        replacement = f"4321 4321 S {started} unrelated\n".encode()
        with patch.object(batch.subprocess, "check_output",
                          side_effect=[owner, replacement, replacement, b""]), \
             patch.object(batch.os, "killpg") as signal_group:
            self.assert_stop("custody-fault", batch._stop_ordinary_group, 4321, {"leftovers": []},
                             leader_start=started, anchor_token=token)
        self.assertEqual([call.args[1] for call in signal_group.call_args_list], [signal.SIGTERM, 0])

    def test_fold4_step_started_refuses_an_anchor_with_the_wrong_token(self):
        active = self.root / "active.json"
        row = {"id": "current"}
        batch.write_json(active, row)
        different = f"4321 4321 S Mon Dec 7 10:00:00 2026 anchor {'f' * 32}\n".encode()
        claim = batch.HostClaim(active, row)
        with patch.object(batch.subprocess, "check_output", return_value=different):
            self.assert_stop("custody-fault", claim.step_started, 4321, "e" * 32)
        self.assertEqual(batch.read_json(active), {"id": "current"})

    def test_fold4_generator_check_leaves_checkout_admissible(self):
        source = Path(batch.__file__).resolve().parent.parent
        env = {key: value for key, value in os.environ.items()
               if not key.startswith("GIT_") and key not in ("PYTHONDONTWRITEBYTECODE", "PYTHONPYCACHEPREFIX")}
        with mask(0o022):
            subprocess.run(["git", "clone", "--quiet", "--shared", str(source), str(self.repo)],
                           env=env, check=True, timeout=60)
            tip = self.git("rev-parse", "HEAD")
            batch.check_checkout(self.repo, tip)
            checked = subprocess.run([sys.executable, "-B", "tools/generate-plugins.py", "--check"],
                                     cwd=self.repo, env=env, capture_output=True, text=True, timeout=120)
            self.assertEqual(checked.returncode, 0, checked.stdout + checked.stderr)
            try:
                batch.check_checkout(self.repo, tip)
            except batch.OrdinaryStop as stop:
                self.fail(f"generator check dirtied the checkout: {stop}")

    def test_fold3_held_stderr_is_secondary_to_verified_red(self):
        _, tip = self.make_checkout()
        out = self.root / "out"
        receipt = out / "debianhome/001-fixture/unittest.json"
        pidfile = self.root / "outside.pid"
        source = f"""import json, pathlib, subprocess, sys
p = subprocess.Popen([sys.executable, '-B', '-c', 'import time; time.sleep(30)'],
                     start_new_session=True, stdout=subprocess.DEVNULL)
pathlib.Path({str(pidfile)!r}).write_text(str(p.pid))
pathlib.Path({str(receipt)!r}).write_text(json.dumps(dict(
    tests=1, skipped=0, expected_failures=0, failures=['fixture.Case.test_red'],
    errors=[], unexpected_successes=[])))
raise SystemExit(1)
"""
        try:
            code, record = self.run_fixture_stage(tip, source, "debianhome", out, test_args=["fixture"])
            self.assertEqual(code, 2)
            self.assertEqual(record["stop"]["kind"], "verified-red", record)
            self.assertEqual(record["stop"]["failing_tests"], ["fixture.Case.test_red"])
            group = batch.read_json(receipt.parent / "group.json")
            self.assertIn("stderr remained open", group["stderr_fault"]["message"])
        finally:
            if pidfile.is_file():
                try:
                    os.kill(int(pidfile.read_text()), 9)
                except ProcessLookupError:
                    pass
