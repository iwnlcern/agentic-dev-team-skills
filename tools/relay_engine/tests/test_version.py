import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from relay_engine.version import (
    FingerprintError,
    KIT_VERSION,
    ROSTER,
    fingerprint,
)


TOOLS = Path(__file__).parents[2]
REPO = TOOLS.parent
GENERATOR = REPO / "tools" / "generate-plugins.py"
EXPECTED_ROSTER = (
    "adt",
    "adt-operator-check",
    "relay",
    "relay_engine/README.md",
    "relay_engine/__init__.py",
    "relay_engine/account_paths.py",
    "relay_engine/addresses.py",
    "relay_engine/act_lookup.py",
    "relay_engine/adt_cli.py",
    "relay_engine/lint_cli.py",
    "relay_engine/api_bridge.py",
    "relay_engine/act_cli.py",
    "relay_engine/api_act.py",
    "relay_engine/api_authority.py",
    "relay_engine/api_checkout.py",
    "relay_engine/api_client.py",
    "relay_engine/api_compose.py",
    "relay_engine/api_definitions.py",
    "relay_engine/api_delivery.py",
    "relay_engine/api_keys.py",
    "relay_engine/api_lifecycle.py",
    "relay_engine/api_operator_bridge.py",
    "relay_engine/api_platform.py",
    "relay_engine/api_principals.py",
    "relay_engine/api_protocol.py",
    "relay_engine/api_provisioning.py",
    "relay_engine/api_provisioning_service.py",
    "relay_engine/api_registry.py",
    "relay_engine/api_relay_reads.py",
    "relay_engine/api_relay_reads_service.py",
    "relay_engine/api_schema.py",
    "relay_engine/api_settings.py",
    "relay_engine/api_settings_service.py",
    "relay_engine/api_service.py",
    "relay_engine/api_sessions.py",
    "relay_engine/api_submit.py",
    "relay_engine/api_terminal.py",
    "relay_engine/api_wire.py",
    "relay_engine/api_writer.py",
    "relay_engine/api_xproject.py",
    "relay_engine/approval_seal.py",
    "relay_engine/approvals.py",
    "relay_engine/authority.py",
    "relay_engine/authority_row.py",
    "relay_engine/engine_liveness_row.py",
    "relay_engine/authority_cli.py",
    "relay_engine/authority_bench.py",
    "relay_engine/catalogue.py",
    "relay_engine/checkout_lock.py",
    "relay_engine/checkout_route.py",
    "relay_engine/checkout_store.py",
    "relay_engine/claims.py",
    "relay_engine/merges.py",
    "relay_engine/raisers.py",
    "relay_engine/cli.py",
    "relay_engine/client.py",
    "relay_engine/commission.py",
    "relay_engine/console_page/index.html",
    "relay_engine/console_page/page.css",
    "relay_engine/console_page/page.js",
    "relay_engine/cycles.py",
    "relay_engine/daemon.py",
    "relay_engine/delivery_state.py",
    "relay_engine/ed25519_verify.py",
    "relay_engine/envelope.py",
    "relay_engine/errors.py",
    "relay_engine/fileacl.py",
    "relay_engine/generated/api/api_3_0.rs",
    "relay_engine/generated/api/api_3_0.ts",
    "relay_engine/generated/api/manifest.json",
    "relay_engine/generated/api/schema-3.0.json",
    "relay_engine/guardrail.py",
    "relay_engine/header.py",
    "relay_engine/held_relays.py",
    "relay_engine/identity_import.py",
    "relay_engine/imports.py",
    "relay_engine/jcs.py",
    "relay_engine/judging.py",
    "relay_engine/ledger.py",
    "relay_engine/lifecycle_lock.py",
    "relay_engine/lifecycle_outbox.py",
    "relay_engine/lifecycle_paths.py",
    "relay_engine/lifecycle_cli.py",
    "relay_engine/lifecycle_state.py",
    "relay_engine/migrate.py",
    "relay_engine/operator_check_install.py",
    "relay_engine/operator_check_words.py",
    "relay_engine/operator_queue/__init__.py",
    "relay_engine/operator_queue/component.py",
    "relay_engine/operator_queue/host_notice.py",
    "relay_engine/operator_queue/ingest.py",
    "relay_engine/operator_queue/kinds.py",
    "relay_engine/operator_queue/liveness.py",
    "relay_engine/operator_queue/notice_text.py",
    "relay_engine/operator_queue/notifier.py",
    "relay_engine/operator_queue/operations.py",
    "relay_engine/operator_queue/records.py",
    "relay_engine/operator_queue/saga.py",
    "relay_engine/operator_queue/terminal_acts.py",
    "relay_engine/operator_terminal.py",
    "relay_engine/owner_start.py",
    "relay_engine/paths.py",
    "relay_engine/provisioning_cli.py",
    "relay_engine/provisioning_files.py",
    "relay_engine/queries.py",
    "relay_engine/reconcile.py",
    "relay_engine/refs.py",
    "relay_engine/render.py",
    "relay_engine/restore_cancel.py",
    "relay_engine/roster.py",
    "relay_engine/rules.py",
    "relay_engine/schema.py",
    "relay_engine/seal_files.py",
    "relay_engine/seal_renderer.py",
    "relay_engine/seal_slots.py",
    "relay_engine/seal_types.py",
    "relay_engine/seal_wiring.py",
    "relay_engine/seal_worker.py",
    "relay_engine/seats.py",
    "relay_engine/serve_diagnostics.py",
    "relay_engine/slips.py",
    "relay_engine/stamps.py",
    "relay_engine/store_backup.py",
    "relay_engine/seat_cli.py",
    "relay_engine/store_cli.py",
    "relay_engine/store_create.py",
    "relay_engine/store_evidence.py",
    "relay_engine/store_import.py",
    "relay_engine/store_migrate.py",
    "relay_engine/store_bind.py",
    "relay_engine/store_items.py",
    "relay_engine/store_join.py",
    "relay_engine/store_layout.py",
    "relay_engine/store_steps.py",
    "relay_engine/strings.py",
    "relay_engine/submit.py",
    "relay_engine/supervision.py",
    "relay_engine/supersede.py",
    "relay_engine/version.py",
    "relay_engine/xproject.py",
)


def _stage_roster(destination):
    for relative in EXPECTED_ROSTER:
        source = TOOLS / relative
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)


def _independent_fingerprint(tools_dir):
    digest = hashlib.sha256()
    digest.update(b"adt-engine-fp/1\0")
    for relative in sorted(EXPECTED_ROSTER):
        content = (tools_dir / relative).read_bytes()
        digest.update(relative.encode("utf-8"))
        digest.update(b"\0")
        digest.update(str(len(content)).encode("ascii"))
        digest.update(b"\0")
        digest.update(content)
    return digest.hexdigest()


def _tree_state(root):
    if not root.exists():
        return None
    state = []
    for path in (root, *sorted(root.rglob("*"))):
        status = path.lstat()
        content = (hashlib.sha256(path.read_bytes()).hexdigest()
                   if stat.S_ISREG(status.st_mode) else None)
        state.append((path.relative_to(root).as_posix(),
                      stat.S_IFMT(status.st_mode), status.st_size,
                      status.st_mtime_ns, content))
    return tuple(state)


def _marker_state(path):
    """None when absent, else the entry's type, bytes and mtime; read-only."""
    try:
        status = path.lstat()
    except FileNotFoundError:
        return None
    content = path.read_bytes() if stat.S_ISREG(status.st_mode) else None
    return (stat.S_IFMT(status.st_mode), content, status.st_mtime_ns)


def _invoke_rules(tools_dir):
    environment = os.environ.copy()
    prior = environment.get("PYTHONPATH")
    environment["PYTHONPATH"] = os.fspath(tools_dir)
    if prior:
        environment["PYTHONPATH"] += os.pathsep + prior
    if tools_dir == TOOLS:
        environment["PYTHONDONTWRITEBYTECODE"] = "1"
    else:
        environment.pop("PYTHONDONTWRITEBYTECODE", None)
    return subprocess.run(
        [sys.executable, "-c", "import relay_engine.rules"],
        cwd=tools_dir,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )


def _invoke_version(tools_dir):
    environment = os.environ.copy()
    prior = environment.get("PYTHONPATH")
    environment["PYTHONPATH"] = os.fspath(tools_dir)
    if prior:
        environment["PYTHONPATH"] += os.pathsep + prior
    return subprocess.run(
        [sys.executable, tools_dir / "relay", "version"],
        cwd=tools_dir,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )


def _load_generator():
    specification = importlib.util.spec_from_file_location(
        "generate_plugins_under_test", GENERATOR)
    module = importlib.util.module_from_spec(specification)
    specification.loader.exec_module(module)
    return module


class TestVersion(unittest.TestCase):
    def assert_reason(self, tools_dir, reason):
        with self.assertRaises(FingerprintError) as raised:
            fingerprint(tools_dir)
        self.assertEqual(str(raised.exception), reason)

    def test_kit_version_and_roster_match_canonical_universe(self):
        actual = {"relay", "adt", "adt-operator-check"}
        for path in (TOOLS / "relay_engine").rglob("*"):
            relative = path.relative_to(TOOLS)
            if "__pycache__" in relative.parts:
                continue
            if relative.parts[:2] == ("relay_engine", "tests"):
                continue
            if path.suffix == ".pyc":
                continue
            if path.is_file():
                actual.add(relative.as_posix())
        self.assertEqual(KIT_VERSION, "3.0.0-alpha.1")
        self.assertEqual(ROSTER, EXPECTED_ROSTER)
        self.assertEqual(set(ROSTER), actual)

    def test_fingerprint_inventories_adt_launcher(self):
        from relay_engine import version
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            _stage_roster(root)
            launcher = root / "adt"
            launcher.write_bytes(b"#!/usr/bin/env python3\n")
            self.assertRegex(fingerprint(root), r"^[0-9a-f]{64}$")
            launcher.unlink()
            self.assert_reason(root, "missing-member")
            launcher.write_bytes(b"#!/usr/bin/env python3\n")
            actual_inventory = version._inventory
            # 68078196's launcher universe contains relay alone.
            with mock.patch.object(version, "_inventory",
                                   side_effect=lambda path: actual_inventory(path) - {"adt"}):
                self.assert_reason(root, "missing-member")

    def test_staged_fingerprint_is_deterministic_and_canonically_framed(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            first = root / "first"
            second = root / "second"
            _stage_roster(first)
            _stage_roster(second)
            first_fingerprint = fingerprint(first)
            self.assertRegex(first_fingerprint, r"^[0-9a-f]{64}$")
            self.assertEqual(first_fingerprint, fingerprint(second))
            self.assertEqual(
                first_fingerprint,
                _independent_fingerprint(first),
            )

    def test_copy_oracle_ignores_cache_without_polluting_generated_bundles(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            shared = root / "shared" / "tools"
            bundle = root / "bundle" / "tools"
            shutil.copytree(TOOLS, shared)
            _stage_roster(bundle)
            generated_copies = []
            live_caches = [TOOLS / "relay_engine" / "__pycache__"]
            for plugin in ("adt-pair", "adt-orchestrator", "adt-master"):
                generated = REPO / "plugins" / plugin / "tools"
                if (generated / "relay_engine" / "version.py").is_file():
                    live_caches.append(
                        generated / "relay_engine" / "__pycache__")
                    staged_generated = root / "generated" / plugin / "tools"
                    shutil.copytree(generated, staged_generated)
                    generated_copies.append(staged_generated)
            copies = [TOOLS, shared]
            if len(generated_copies) == 3:
                copies.extend(generated_copies)
            else:
                copies.append(bundle)
            live_cache_state = {
                cache: _tree_state(cache) for cache in live_caches
            }
            checkout_marker = (
                TOOLS / "relay_engine" / "__pycache__" / "ignored.pyc")
            checkout_marker_state = _marker_state(checkout_marker)

            before = []
            after = []
            for copy in copies:
                if copy != TOOLS:
                    cache = copy / "relay_engine" / "__pycache__"
                    cache.mkdir(exist_ok=True)
                    (cache / "ignored.pyc").write_bytes(b"ignored cache")
                before.append(fingerprint(copy))
                invoked = _invoke_rules(copy)
                self.assertEqual(invoked.returncode, 0, invoked.stderr)
                after.append(fingerprint(copy))
            self.assertEqual(len(set(before + after)), 1)
            self.assertEqual(
                {cache: _tree_state(cache) for cache in live_caches},
                live_cache_state,
            )
            # The checkout may be read-only: the marker goes only into copies,
            # and one an earlier version of this test left stays as it was.
            self.assertEqual(
                _marker_state(checkout_marker), checkout_marker_state)

    def test_banner_drift_control_follows_version(self):
        path = TOOLS / "check-generate-plugins.py"
        spec = importlib.util.spec_from_file_location("test_plugin_battery", path)
        battery = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(battery)
        generator = _load_generator()
        self.assertEqual(generator.KIT_VERSION, KIT_VERSION)
        self.assertEqual(battery.KIT_VERSION, KIT_VERSION)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            relative = "adt-pair/skills/pair-planner/SKILL.md"
            banner = root / "plugins" / relative
            banner.parent.mkdir(parents=True)
            before = generator.banner(
                "fixture", ".md", b"---\nname: pair-planner\n---\n")
            self.assertIn(f"kit v{KIT_VERSION}.".encode(), before)
            banner.write_bytes(before)

            def check(fixture, *args):
                self.assertEqual((fixture, args), (root, ("--check",)))
                self.assertNotEqual(banner.read_bytes(), before)
                self.assertIn(b"kit v0.0.0", banner.read_bytes())
                return subprocess.CompletedProcess([], 1, stdout=f"different: {relative}", stderr="")

            with mock.patch.object(battery, "copy_repository_fixture", return_value=root), \
                    mock.patch.object(battery, "run_generator", side_effect=check):
                battery.check_banner_mutation()

    def test_generated_bundles_report_the_canonical_version_and_fingerprint(self):
        generator = _load_generator()
        canonical_fingerprint = _independent_fingerprint(TOOLS)
        self.assertEqual(generator.KIT_VERSION, KIT_VERSION)
        self.assertEqual(generator.ENGINE_SET, EXPECTED_ROSTER)
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "plugins"
            output.mkdir()
            generator.generate_tree(output)
            provenance = {
                entry["path"]: entry
                for entry in json.loads((output / "PROVENANCE.json").read_text())
            }
            for plugin in ("adt-pair", "adt-orchestrator", "adt-master"):
                with self.subTest(plugin=plugin):
                    plugin_root = output / plugin
                    tools_dir = plugin_root / "tools"
                    manifest = json.loads((plugin_root / ".claude-plugin" /
                                           "plugin.json").read_text())
                    self.assertEqual(manifest["version"], KIT_VERSION)
                    self.assertEqual(fingerprint(tools_dir), canonical_fingerprint)
                    self.assertFalse((tools_dir / "relay_engine/tests").exists())
                    self.assertFalse((tools_dir / "relay_engine/fixtures").exists())
                    self.assertFalse(any(path.name == "__pycache__"
                                         for path in tools_dir.rglob("__pycache__")))
                    version = _invoke_version(tools_dir)
                    self.assertEqual(version.returncode, 0, version.stderr)
                    self.assertEqual(
                        json.loads(version.stdout),
                        {
                            "fingerprint": canonical_fingerprint,
                            "install": os.path.realpath(tools_dir),
                            "kit": KIT_VERSION,
                        },
                    )
                    for member in EXPECTED_ROSTER:
                        generated = "%s/tools/%s" % (plugin, member)
                        self.assertEqual(provenance[generated]["source"],
                                         "tools/" + member)
                        self.assertEqual(provenance[generated]["kit_version"],
                                         KIT_VERSION)
                        self.assertEqual(provenance[generated]["sha256"], hashlib.sha256(
                            (TOOLS / member).read_bytes()).hexdigest())

    def test_extra_direct_and_nested_members_are_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            direct = root / "direct"
            nested = root / "nested"
            _stage_roster(direct)
            _stage_roster(nested)
            (direct / "relay_engine" / "evil.py").write_text("evil\n")
            (nested / "relay_engine" / "sub").mkdir()
            (nested / "relay_engine" / "sub" / "x.py").write_text("x\n")
            self.assert_reason(direct, "extra-member")
            self.assert_reason(nested, "extra-member")

    def test_symlink_fifo_missing_and_unreadable_members_are_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)

            symlinked = root / "symlinked"
            _stage_roster(symlinked)
            symlink_path = symlinked / "relay_engine" / "rules.py"
            symlink_path.unlink()
            symlink_path.symlink_to("README.md")
            self.assert_reason(symlinked, "non-regular-member")

            fifo = root / "fifo"
            _stage_roster(fifo)
            fifo_path = fifo / "relay_engine" / "rules.py"
            fifo_path.unlink()
            os.mkfifo(fifo_path)
            self.assert_reason(fifo, "non-regular-member")

            missing = root / "missing"
            _stage_roster(missing)
            (missing / "relay_engine" / "rules.py").unlink()
            self.assert_reason(missing, "missing-member")

            unreadable = root / "unreadable"
            _stage_roster(unreadable)
            unreadable_path = unreadable / "relay_engine" / "rules.py"
            unreadable_path.chmod(0)
            try:
                self.assert_reason(unreadable, "unreadable-member")
            finally:
                unreadable_path.chmod(stat.S_IRUSR | stat.S_IWUSR)

    def test_symlink_named_pycache_is_rejected_before_exclusion(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            staged = root / "staged"
            excluded_target = root / "excluded-target"
            _stage_roster(staged)
            excluded_target.mkdir()
            (staged / "relay_engine" / "__pycache__").symlink_to(
                excluded_target, target_is_directory=True)
            self.assert_reason(staged, "non-regular-member")

    def test_symlink_named_top_level_tests_is_rejected_before_exclusion(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            staged = root / "staged"
            excluded_target = root / "excluded-target"
            _stage_roster(staged)
            excluded_target.mkdir()
            (staged / "relay_engine" / "tests").symlink_to(
                excluded_target, target_is_directory=True)
            self.assert_reason(staged, "non-regular-member")

    def test_fifo_named_pyc_is_rejected_before_exclusion(self):
        with tempfile.TemporaryDirectory() as temporary:
            staged = Path(temporary) / "staged"
            _stage_roster(staged)
            os.mkfifo(staged / "relay_engine" / "ignored.pyc")
            self.assert_reason(staged, "non-regular-member")

    def test_member_changes_rename_addition_and_removal_are_detected(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)

            mutated = root / "mutated"
            _stage_roster(mutated)
            original = fingerprint(mutated)
            with (mutated / "relay_engine" / "rules.py").open("ab") as member:
                member.write(b"\n# mutation\n")
            self.assertNotEqual(fingerprint(mutated), original)

            readme = root / "readme"
            _stage_roster(readme)
            original = fingerprint(readme)
            with (readme / "relay_engine" / "README.md").open("ab") as member:
                member.write(b"\nREADME mutation\n")
            self.assertNotEqual(fingerprint(readme), original)

            renamed = root / "renamed"
            _stage_roster(renamed)
            (renamed / "relay_engine" / "rules.py").rename(
                renamed / "relay_engine" / "renamed.py"
            )
            with self.assertRaises(FingerprintError):
                fingerprint(renamed)

            added = root / "added"
            _stage_roster(added)
            (added / "relay_engine" / "added.txt").write_text("added\n")
            self.assert_reason(added, "extra-member")

            removed = root / "removed"
            _stage_roster(removed)
            (removed / "relay_engine" / "rules.py").unlink()
            self.assert_reason(removed, "missing-member")

    def test_version_subcommand_reports_the_local_install_identity(self):
        result = _invoke_version(TOOLS)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            json.loads(result.stdout),
            {
                "fingerprint": _independent_fingerprint(TOOLS),
                "install": os.path.realpath(TOOLS),
                "kit": KIT_VERSION,
            },
        )

    def test_version_subcommand_reports_every_fingerprint_damage_class(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            cases = (
                ("extra-direct", "extra-member", lambda staged: (
                    staged / "relay_engine" / "evil.py").write_text("evil\n")),
                ("extra-nested", "extra-member", lambda staged: (
                    (staged / "relay_engine" / "sub").mkdir(),
                    (staged / "relay_engine" / "sub" / "x.py").write_text("x\n"))),
                ("symlink", "non-regular-member", lambda staged: (
                    (staged / "relay_engine" / "README.md").unlink(),
                    (staged / "relay_engine" / "README.md").symlink_to(
                        "__init__.py"))),
                ("fifo", "non-regular-member", lambda staged: (
                    (staged / "relay_engine" / "README.md").unlink(),
                    os.mkfifo(staged / "relay_engine" / "README.md"))),
                ("missing", "missing-member", lambda staged: (
                    staged / "relay_engine" / "README.md").unlink()),
                ("unreadable", "unreadable-member", lambda staged: (
                    (staged / "relay_engine" / "README.md").chmod(0))),
            )
            for name, reason, damage in cases:
                with self.subTest(name=name):
                    staged = root / name
                    _stage_roster(staged)
                    damage(staged)
                    try:
                        result = _invoke_version(staged)
                    finally:
                        unreadable = staged / "relay_engine" / "README.md"
                        if name == "unreadable":
                            unreadable.chmod(stat.S_IRUSR | stat.S_IWUSR)
                    self.assertEqual(result.returncode, 1, result.stderr)
                    self.assertEqual(
                        json.loads(result.stdout),
                        {
                            "fingerprint_error": reason,
                            "install": os.path.realpath(staged),
                            "kit": KIT_VERSION,
                        },
                    )


if __name__ == "__main__":
    unittest.main()
