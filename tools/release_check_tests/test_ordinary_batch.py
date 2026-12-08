"""Controls for the native ordinary batch stages."""

from contextlib import contextmanager
from datetime import datetime
import hashlib
import json
import os
import selectors
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from test_batch import batch, rc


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
                                      steps=rc.step_table, exclusions=())
            scratch = batch.ordinary_scratch
            with patch.object(batch.sys, "platform", "linux"), \
                 patch.object(batch.Path, "home", return_value=self.root), \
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
            "with host_claim(Path(sys.argv[1]), sys.argv[2], sys.argv[3], 'debianhome') as claim:\n"
            "    print('entered', flush=True)\n"
            "    claim.exit = int(sys.stdin.readline())\n"
        )
        tools = str(Path(batch.__file__).resolve().parent)
        with subprocess.Popen([sys.executable, "-B", "-c", source, str(folder), seat, TIP],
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
