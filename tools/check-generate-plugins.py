#!/usr/bin/env python3
"""Behavioral acceptance checks for the canonical plugin generator."""

from __future__ import annotations

import contextlib
import datetime
import io
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Callable
from unittest.mock import patch

from relay_engine import version


ROOT = Path(__file__).resolve().parent.parent
GENERATOR = ROOT / "tools" / "generate-plugins.py"
PLUGINS_ROOT = ROOT / "plugins"
VARIANT_SKILLS = frozenset({"pair-planner", "pair-implementer"})
VARIANT_PLUGINS = frozenset({"adt-master", "adt-orchestrator"})
VARIANTS_ROOT = ROOT / "skills" / "variants"
PREAMBLE_PATH = VARIANTS_ROOT / "subordination-preamble.md"
PYTHON = "python3"
KIT_VERSION = "3.0.0-alpha.1"
MANIFEST_PATH = "PROVENANCE.json"

PLUGINS = {
    "adt-pair": {"pair-planner", "pair-implementer", "design-grill", "sprint-doc-setup"},
    "adt-orchestrator": {
        "pair-planner",
        "pair-implementer",
        "design-grill",
        "orchestrator-planner",
        "orchestrator-reviewer",
        "sprint-doc-setup",
    },
    "adt-master": {
        "pair-planner",
        "pair-implementer",
        "design-grill",
        "orchestrator-planner",
        "orchestrator-reviewer",
        "sprint-doc-setup",
        "domain-planner",
        "domain-reviewer",
        "master-planner",
        "master-reviewer",
    },
}
ROLE_SKILLS = {
    "pair-planner",
    "pair-implementer",
    "orchestrator-planner",
    "orchestrator-reviewer",
    "master-planner",
    "master-reviewer",
    "domain-planner",
    "domain-reviewer",
}
REVIEW_ASSETS = {
    "review-panels.md",
    "reviewer-spawn-prompts.md",
    "design-request-template.md",
}
REVIEW_SKILLS = {"pair-planner", "orchestrator-planner"}
MASTER_SKILLS = {"domain-planner", "domain-reviewer", "master-planner", "master-reviewer"}
LOCKED_SHARED_ASSETS = {
    "protocol.md": frozenset(ROLE_SKILLS),
    "reference.md": frozenset(ROLE_SKILLS),
    "harness-codex.md": frozenset(ROLE_SKILLS),
    "review-panels.md": frozenset({"pair-planner", "orchestrator-planner", "orchestrator-reviewer", "master-reviewer"}),
    "reviewer-spawn-prompts.md": frozenset({"pair-planner", "orchestrator-planner", "orchestrator-reviewer", "master-reviewer"}),
    "design-request-template.md": frozenset({"pair-planner", "orchestrator-planner"}),
    "master-tier-boundary.md": frozenset(MASTER_SKILLS),
}

HOST_ADAPTATION_TEXT = """## Host adaptation

Claude Code is the default host and has no adaptation file.
If your harness is something else, read the matching `harness-<host>.md` beside this protocol before acting — `harness-codex.md` for OpenAI Codex.
Model-specific files (`model-<family>.md`) follow the same pattern and ship empty: one may be added only when it cites a reproducible failure, and it is deleted when the failure stops reproducing.
Host and model files map protocol mechanics onto a host; they never change the protocol, and on conflict the protocol wins.
"""

CODEX_INSTALL_TEXT = """- Codex: install via the plugin route, same repository, no separate artifact (verified 2026-08-20
  on codex-cli 0.149.0 for adt-pair, adt-orchestrator, and adt-master):

  ```text
  codex plugin marketplace add iwnlcern/agentic-dev-team-skills
  codex plugin add adt-<tier>@agentic-dev-team-skills
  ```

  Codex discovers `.claude-plugin/marketplace.json` and `.claude-plugin/plugin.json` natively, so
  the Claude Code marketplace layout serves both hosts unchanged, with skill adjacency intact.
  Fallback (air-gapped installs, or any other `.agents/skills` host): copy
  `plugins/adt-<tier>/skills/*` into `.agents/skills/` (project) or `~/.agents/skills/` (user), and
  `plugins/adt-<tier>/tools/` to `~/.agents/skills/tools/`; `~/.codex/skills` remains a working
  deprecated destination. Manual copy needs no manifest (filesystem discovery:
  https://learn.chatgpt.com/docs/build-skills).
"""

PDC_CODEX_FORWARD_POINTER = (
    "For Codex, `.agents/skills` is the current convention; "
    "`~/.codex/skills` remains a working deprecated destination."
)
LOCKED_TOOLS_SET = (
    "relay-lint.py",
    "check-relay-lint-fixtures.py",
    "xrootfixgen.py",
    "check-timestamp-drift.py",
    "relay-lint-fixtures",
    "adapters",
)
LOCKED_ENGINE_SET = (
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
EXACT_INVENTORY_SENTINELS = {
    "adt-orchestrator": {
        "skills/orchestrator-planner/handoff-templates.md",
        "skills/orchestrator-planner/orchestration-moves.md",
        "skills/orchestrator-planner/sitrep-reconciliation.md",
        "tools/check-relay-lint-fixtures.py",
        "tools/check-timestamp-drift.py",
    },
    "adt-master": {
        "skills/orchestrator-planner/handoff-templates.md",
        "skills/orchestrator-planner/orchestration-moves.md",
        "skills/orchestrator-planner/sitrep-reconciliation.md",
        "skills/master-planner/charter-template.md",
        "tools/check-relay-lint-fixtures.py",
        "tools/check-timestamp-drift.py",
    },
}
VOCABULARY = (
    ("Master Planner", "t-x.master-planner"),
    ("Master Reviewer", "t-x.master-reviewer"),
    ("Domain Planner", "t-x.domain-planner"),
    ("Domain Reviewer", "t-x.domain-reviewer"),
    ("Pair Planner", "t-x.pair-planner"),
    ("Pair Implementer", "t-x.pair-implementer"),
    ("Planner", "t-x.planner"),
)
RETIRED_M01_COMPOUND_PLACEHOLDERS = (
    "<id/hash/title>",
    "<design id/title to create>",
    "<design id/title/hash",
    "<approved design id/title/hash>",
    "<approved design doc id/hash",
    "<plan id/title to create>",
    "<locked plan id/title/hash>",
)


def expect(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def output(result: subprocess.CompletedProcess[str]) -> str:
    return (result.stdout + result.stderr).strip()


def run_generator(root: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [PYTHON, str(root / "tools" / "generate-plugins.py"), *arguments],
        cwd=root,
        text=True,
        capture_output=True,
    )


def expect_success(result: subprocess.CompletedProcess[str], context: str) -> None:
    expect(result.returncode == 0, f"{context} exited {result.returncode}: {output(result)}")


def expect_drift(result: subprocess.CompletedProcess[str], path: str) -> None:
    expect(result.returncode == 1, f"drift for {path} exited {result.returncode}: {output(result)}")
    expect(f"different: {path}" in output(result), f"drift for {path} was not reported: {output(result)}")


def file_map(root: Path) -> dict[str, tuple[str, int, bytes]]:
    files = {}
    for path in sorted(root.rglob("*")):
        status = path.lstat()
        if stat.S_ISDIR(status.st_mode) or is_bytecode_artifact(path):
            continue
        relative = path.relative_to(root).as_posix()
        mode = stat.S_IMODE(status.st_mode)
        if stat.S_ISREG(status.st_mode):
            files[relative] = ("regular", mode, path.read_bytes())
        else:
            files[relative] = ("non-regular", mode, b"")
    return files


def expected_generated_mode(relative: str, source: str) -> int:
    if relative.endswith(("/.claude-plugin/plugin.json", "/.claude-plugin/icon.png")):
        return 0o644
    return stat.S_IMODE((ROOT / source).lstat().st_mode)


def require_regular_mode(path: Path, expected_mode: int, context: str) -> None:
    status = path.lstat()
    expect(stat.S_ISREG(status.st_mode), f"{context} is non-regular: {path}")
    actual_mode = stat.S_IMODE(status.st_mode)
    hint = ""
    if actual_mode != expected_mode and actual_mode == (expected_mode & ~0o077):
        hint = (
            " (group and other permission bits are missing. "
            "A checkout or copy under a restrictive mask such as 077 is a likely cause. "
            "Check out again under mask 022.)"
        )
    expect(
        actual_mode == expected_mode,
        f"{context} mode differs: {path}: expected {expected_mode:o}, got {actual_mode:o}{hint}",
    )


def check_retired_m01_compound_placeholders() -> None:
    tracked = subprocess.run(
        ["git", "ls-files", "-z", "--", "shared", "skills", "plugins"],
        cwd=ROOT,
        check=True,
        capture_output=True,
    ).stdout.split(b"\0")
    hits: list[str] = []
    for raw_relative in tracked:
        if not raw_relative:
            continue
        relative = Path(os.fsdecode(raw_relative))
        parts = relative.parts
        in_shipped_surface = (
            parts[0] in {"shared", "skills"}
            or (len(parts) >= 3 and parts[0] == "plugins" and parts[2] == "skills")
        )
        if not in_shipped_surface:
            continue
        for line_number, line in enumerate((ROOT / relative).read_text(encoding="utf-8").splitlines(), 1):
            for pattern in RETIRED_M01_COMPOUND_PLACEHOLDERS:
                if pattern in line:
                    hits.append(f"{relative.as_posix()}:{line_number}: {pattern}")
    expect(
        not hits,
        "retired M01 compound placeholders found:\n" + "\n".join(hits),
    )


def is_bytecode_artifact(path: Path) -> bool:
    """Python bytecode caches are never shipped and never compared (test runs leave them under tools/adapters)."""
    return "__pycache__" in path.parts or path.suffix == ".pyc"


def is_shipped_source(path: Path) -> bool:
    """Independent restatement of the generator's shipping rule: regular files, never Python bytecode caches."""
    return path.is_file() and not is_bytecode_artifact(path)


def canonical_files(source: Path, destination: str) -> set[str]:
    expect(source.exists(), f"canonical input is missing: {source.relative_to(ROOT)}")
    if source.is_file():
        return {destination}
    return {
        (Path(destination) / path.relative_to(source)).as_posix()
        for path in source.rglob("*")
        if is_shipped_source(path)
    }


def canonical_source_map() -> dict[str, str]:
    """Derive every generated path-to-source edge without importing the generator."""
    sources: dict[str, str] = {}

    def record(plugin: str, source: Path, destination: Path) -> None:
        generated = (Path(plugin) / destination).as_posix()
        canonical = source.relative_to(ROOT).as_posix()
        expect(generated not in sources, f"duplicate independently derived provenance path: {generated}")
        sources[generated] = canonical

    def record_tree(plugin: str, source: Path, destination: Path) -> None:
        for path in sorted(source.rglob("*")):
            if is_shipped_source(path):
                record(plugin, path, destination / path.relative_to(source))

    for plugin, skills in PLUGINS.items():
        for skill in skills:
            source = (
                VARIANTS_ROOT / skill
                if plugin in VARIANT_PLUGINS and skill in VARIANT_SKILLS
                else ROOT / "skills" / skill
            )
            record_tree(plugin, source, Path("skills") / skill)
        for asset, recipients in LOCKED_SHARED_ASSETS.items():
            for skill in skills & recipients:
                record(plugin, ROOT / "shared" / asset, Path("skills") / skill / asset)
        for tool in LOCKED_TOOLS_SET:
            source = ROOT / "tools" / tool
            destination = Path("tools") / tool
            if source.is_dir():
                record_tree(plugin, source, destination)
            else:
                record(plugin, source, destination)
        record(plugin, ROOT / "tools" / "adapters" / "plugin-hooks.json", Path("hooks") / "hooks.json")
        record(plugin, ROOT / "tools" / "adapters" / "plugin-monitors.json", Path("monitors") / "monitors.json")
        for engine_member in LOCKED_ENGINE_SET:
            record(plugin, ROOT / "tools" / engine_member, Path("tools") / engine_member)
        record_tree(plugin, ROOT / "vendor", Path("vendor"))
        record(plugin, ROOT / "LICENSE", Path("LICENSE"))
        record_tree(plugin, ROOT / "LICENSES", Path("LICENSES"))
        sources[f"{plugin}/.claude-plugin/plugin.json"] = "tools/generate-plugins.py"
        sources[f"{plugin}/.claude-plugin/icon.png"] = "tools/generate-plugins.py"
    return sources


def expected_plugin_files(plugin: str) -> set[str]:
    """Derive a plugin's locked file inventory from canonical inputs, not the generator."""
    expected = {".claude-plugin/plugin.json", ".claude-plugin/icon.png"}
    skills = PLUGINS[plugin]
    for skill in skills:
        source = (
            VARIANTS_ROOT / skill
            if plugin in VARIANT_PLUGINS and skill in VARIANT_SKILLS
            else ROOT / "skills" / skill
        )
        expected |= canonical_files(source, f"skills/{skill}")
    for asset, recipients in LOCKED_SHARED_ASSETS.items():
        for skill in skills & recipients:
            source = ROOT / "shared" / asset
            expect(source.is_file(), f"canonical shared asset is missing: shared/{asset}")
            expected.add(f"skills/{skill}/{asset}")
    for tool in LOCKED_TOOLS_SET:
        expected |= canonical_files(ROOT / "tools" / tool, f"tools/{tool}")
    expected.add("hooks/hooks.json")
    expected.add("monitors/monitors.json")
    for engine_member in LOCKED_ENGINE_SET:
        expected |= canonical_files(ROOT / "tools" / engine_member, f"tools/{engine_member}")
    expected |= canonical_files(ROOT / "vendor" / "mattpocock", "vendor/mattpocock")
    expected |= canonical_files(ROOT / "vendor" / "obra", "vendor/obra")
    expected |= canonical_files(ROOT / "LICENSE", "LICENSE")
    expected |= canonical_files(ROOT / "LICENSES", "LICENSES")
    return expected


def assert_exact_plugin_file_inventory(plugin: str, plugin_root: Path) -> None:
    expected = expected_plugin_files(plugin)
    sentinels = EXACT_INVENTORY_SENTINELS.get(plugin, set())
    expect(sentinels <= expected, f"{plugin} expected inventory omits sentinels: {sorted(sentinels - expected)}")
    actual = {
        path.relative_to(plugin_root).as_posix()
        for path in plugin_root.rglob("*")
        if not stat.S_ISDIR(path.lstat().st_mode)
    }
    missing = sorted(expected - actual)
    extra = sorted(actual - expected)
    expect(
        not missing and not extra,
        f"{plugin} exact file inventory differs: missing: {missing}; extra: {extra}",
    )


def validate_plugin_metadata(plugin: str, plugin_root: Path) -> None:
    assert_exact_plugin_file_inventory(plugin, plugin_root)
    sources = canonical_source_map()
    for relative in sorted(expected_plugin_files(plugin)):
        provenance_path = f"{plugin}/{relative}"
        source = sources[provenance_path]
        require_regular_mode(
            plugin_root / relative,
            expected_generated_mode(provenance_path, source),
            f"{plugin} shipped path",
        )


def copy_generator_inputs(destination: Path) -> Path:
    destination.mkdir(exist_ok=True)
    fixture = destination / "repo"
    fixture.mkdir()
    for name in ("skills", "shared", "tools", "vendor", "LICENSE", "LICENSES"):
        source = ROOT / name
        target = fixture / name
        if source.is_dir():
            shutil.copytree(source, target, ignore=shutil.ignore_patterns("__pycache__"))
        else:
            shutil.copy2(source, target)
    return fixture


def copy_repository_fixture(destination: Path) -> Path:
    fixture = copy_generator_inputs(destination)
    shutil.copytree(PLUGINS_ROOT, fixture / "plugins")
    return fixture


def check_determinism() -> None:
    with tempfile.TemporaryDirectory(prefix="check-generate-plugins-") as temporary:
        temp_root = Path(temporary)
        first = copy_generator_inputs(temp_root / "first")
        second = copy_generator_inputs(temp_root / "second")
        expect_success(run_generator(first), "first generation")
        expect_success(run_generator(second), "second generation")
        expect(file_map(first / "plugins") == file_map(second / "plugins"), "two isolated generations differ")


def check_clean() -> None:
    expect_success(run_generator(ROOT, "--check"), "clean --check")


def check_monitors_declaration() -> None:
    """Each plugin ships exactly one always-on relay-monitor watcher, readable, sourced canonically, with drain, session-start and session-end hooks."""
    for plugin in PLUGINS:
        path = PLUGINS_ROOT / plugin / "monitors" / "monitors.json"
        expect(path.is_file(), f"{plugin} lacks monitors/monitors.json")
        require_regular_mode(path, 0o644, f"{plugin} monitors declaration")
        entries = json.loads(path.read_text(encoding="utf-8"))
        expect(isinstance(entries, list) and len(entries) == 1, f"{plugin} monitors.json must hold exactly one entry")
        entry = entries[0]
        expect(entry.get("name") == "relay-monitor", f"{plugin} monitor name must be relay-monitor")
        expect("${CLAUDE_PLUGIN_ROOT}/tools/adapters/relay-monitor.py" in entry.get("command", ""), f"{plugin} monitor command must reference the plugin's own script")
        expect("follow --host claude-code" in entry.get("command", ""), f"{plugin} monitor must run follow on the claude-code host")
        expect("when" not in entry, f"{plugin} monitor must rely on the documented default when=always")
        hooks = json.loads((PLUGINS_ROOT / plugin / "hooks" / "hooks.json").read_text(encoding="utf-8"))["hooks"]
        def commands(event):
            return [h["command"] for group in hooks.get(event, []) for h in group["hooks"]]
        expect(any('relay-monitor.py" session-start --host auto' in c for c in commands("SessionStart")), f"{plugin} lacks the session-start hook")
        expect(any('relay-monitor.py" session-end --host auto' in c for c in commands("SessionEnd")), f"{plugin} lacks the session-end hook")
        expect(not any('relay-monitor.py" bind' in c for c in commands("PostToolUse")), f"{plugin} still has a bind hook")
        expect(any('relay-monitor.py" drain --host auto' in c for c in commands("Stop")), f"{plugin} lacks the drain hook")
        expect(not any("relay-monitor.py" in c for c in commands("PostToolUseFailure")), f"{plugin} must not run relay-monitor on PostToolUseFailure")
        pre_tool_use = hooks.get("PreToolUse")
        expect(isinstance(pre_tool_use, list) and len(pre_tool_use) == 1,
               f"{plugin} must declare exactly one PreToolUse matcher group")
        group = pre_tool_use[0]
        expect(group.get("matcher") == "*", f"{plugin} PreToolUse must match every tool")
        handlers = group.get("hooks")
        expect(isinstance(handlers, list) and len(handlers) == 1,
               f"{plugin} must declare exactly one PreToolUse handler")
        handler = handlers[0]
        expect(handler.get("type") == "command" and handler.get("command") ==
               'python3 "${CLAUDE_PLUGIN_ROOT}/tools/adapters/authority-hook.py" pre-tool-use --host auto',
               f"{plugin} PreToolUse must run the plugin's authority hook with --host auto")
        expect(handler.get("onFailure") == "block", f"{plugin} PreToolUse must declare onFailure=block")
        expect(handler.get("timeout") == 15, f"{plugin} PreToolUse must declare timeout=15")


def check_no_bytecode_artifacts() -> None:
    """Generated trees and the manifest never carry Python bytecode (test runs leave __pycache__ under tools/adapters)."""
    manifest = json.loads((PLUGINS_ROOT / MANIFEST_PATH).read_text(encoding="utf-8"))
    for entry in manifest:
        path = entry.get("path", "") if isinstance(entry, dict) else str(entry)
        expect("__pycache__" not in path and not path.endswith(".pyc"), f"PROVENANCE.json records bytecode: {path}")
    stray = [p for p in PLUGINS_ROOT.rglob("*") if p.name == "__pycache__" or p.suffix == ".pyc"]
    expect(not stray, f"bytecode under plugins/: {stray[:3]}")


def check_manifest_mutation() -> None:
    with tempfile.TemporaryDirectory(prefix="check-generate-plugins-") as temporary:
        fixture = copy_repository_fixture(Path(temporary))
        manifest = fixture / "plugins" / "PROVENANCE.json"
        manifest.write_bytes(manifest.read_bytes() + b" ")
        expect_drift(run_generator(fixture, "--check"), "PROVENANCE.json")
        expect_success(run_generator(fixture), "manifest mutation regeneration")
        expect_success(run_generator(fixture, "--check"), "manifest mutation regenerated --check")

        previous_umask = os.umask(0o077)
        try:
            restrictive_check = run_generator(fixture, "--check")
        finally:
            os.umask(previous_umask)
        expect_success(restrictive_check, "restrictive-umask synthesized metadata --check")

        relative = "adt-pair/tools/relay_engine/client.py"
        generated = fixture / "plugins" / relative
        same_bytes = fixture / "same-client.py"
        same_bytes.write_bytes(generated.read_bytes())
        generated.unlink()
        generated.symlink_to(same_bytes)
        expect_drift(run_generator(fixture, "--check"), relative)
        expect_success(run_generator(fixture), "symlink mutation regeneration")

        original_mode = stat.S_IMODE(generated.lstat().st_mode)
        generated.chmod(original_mode ^ stat.S_IXUSR)
        expect_drift(run_generator(fixture, "--check"), relative)
        expect_success(run_generator(fixture), "mode mutation regeneration")
        expect_success(run_generator(fixture, "--check"), "metadata mutations regenerated --check")


def check_banner_mutation() -> None:
    with tempfile.TemporaryDirectory(prefix="check-generate-plugins-") as temporary:
        fixture = copy_repository_fixture(Path(temporary))
        relative = "adt-pair/skills/pair-planner/SKILL.md"
        generated = fixture / "plugins" / relative
        text = generated.read_text(encoding="utf-8")
        expect(text.startswith("---\n"), "target frontmatter is not at byte zero")
        closing = text.find("\n---\n", 4)
        expect(closing >= 0, "target lacks a closing frontmatter delimiter")
        banner_position = text.find("<!-- GENERATED by tools/generate-plugins.py", closing)
        expect(banner_position > closing, "target lacks a generated banner after frontmatter")
        current = f"kit v{KIT_VERSION}."
        ending = text.index("\n", banner_position)
        banner = text[banner_position:ending]
        changed = banner.replace(current, "kit v0.0.0.", 1)
        expect(changed != banner, "banner drift control did not change the current version")
        generated.write_text(text[:banner_position] + changed + text[ending:], encoding="utf-8")
        expect_drift(run_generator(fixture, "--check"), relative)


def check_body_mutation() -> None:
    with tempfile.TemporaryDirectory(prefix="check-generate-plugins-") as temporary:
        fixture = copy_repository_fixture(Path(temporary))
        relative = "adt-pair/skills/pair-planner/SKILL.md"
        generated = fixture / "plugins" / relative
        text = generated.read_text(encoding="utf-8")
        expect("name: pair-planner" in text, "target lacks expected generated skill body")
        generated.write_text(text.replace("name: pair-planner", "name: altered-planner", 1), encoding="utf-8")
        expect_drift(run_generator(fixture, "--check"), relative)


def check_strict_json() -> None:
    json_files = sorted(PLUGINS_ROOT.rglob("*.json"))
    expect(json_files, "no generated JSON files found")
    for path in json_files:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as error:
            raise AssertionError(f"invalid JSON in {path.relative_to(ROOT)}: {error}") from error
        if path.name == "plugin.json":
            expect(
                set(payload) == {"author", "description", "keywords", "license", "name", "version"},
                f"plugin manifest schema differs in {path.relative_to(ROOT)}",
            )
            expect(
                payload["author"] == {"name": "Jack Li"},
                f"plugin manifest author differs in {path.relative_to(ROOT)}: {payload['author']!r}",
            )


def frontmatter_name(path: Path) -> str:
    data = path.read_bytes()
    expect(data.startswith(b"---\n"), f"{path.relative_to(ROOT)} does not begin with YAML frontmatter")
    closing = data.find(b"\n---\n", 4)
    expect(closing >= 0, f"{path.relative_to(ROOT)} has no closing YAML frontmatter delimiter")
    block = data[4:closing].decode("utf-8")
    expect("\n\n" not in block, f"{path.relative_to(ROOT)} frontmatter contains a blank line")
    fields: dict[str, str] = {}
    for line in block.splitlines():
        key, separator, value = line.partition(":")
        expect(bool(separator), f"{path.relative_to(ROOT)} frontmatter line lacks a colon: {line!r}")
        key = key.strip()
        expect(bool(key), f"{path.relative_to(ROOT)} frontmatter contains an empty key")
        expect(key not in fields, f"{path.relative_to(ROOT)} frontmatter repeats key {key!r}")
        fields[key] = value.strip().strip("'\"")
    expect(fields.get("name"), f"{path.relative_to(ROOT)} frontmatter has no name")
    expect(fields.get("description"), f"{path.relative_to(ROOT)} frontmatter has no description")
    return fields["name"]


def check_skill_frontmatter() -> None:
    canonical_skill_files = sorted((ROOT / "skills").glob("*/SKILL.md"))
    installed_skill_files = sorted(PLUGINS_ROOT.glob("*/**/SKILL.md"))
    expect(canonical_skill_files, "no canonical SKILL.md files found")
    expect(installed_skill_files, "no installed SKILL.md files found")
    for path in canonical_skill_files + installed_skill_files:
        name = frontmatter_name(path)
        expect(
            name == path.parent.name,
            f"{path.relative_to(ROOT)} frontmatter name {name!r} does not match directory {path.parent.name!r}",
        )


def check_variant_derivation() -> None:
    expect(PREAMBLE_PATH.is_file(), "variant preamble is missing: skills/variants/subordination-preamble.md")
    preamble = PREAMBLE_PATH.read_bytes()
    expect(
        preamble.endswith(b"\n") and not preamble.endswith(b"\n\n"),
        "variant preamble must end with exactly one newline: skills/variants/subordination-preamble.md",
    )
    for skill in sorted(VARIANT_SKILLS):
        base_path = ROOT / "skills" / skill / "SKILL.md"
        base = base_path.read_bytes()
        expect(base.startswith(b"---\n"), f"variant base must start with frontmatter: {base_path.relative_to(ROOT)}")
        delimiter = b"\n---\n"
        delimiter_index = base.find(delimiter, len(b"---\n"))
        expect(delimiter_index != -1, f"variant base lacks closing frontmatter: {base_path.relative_to(ROOT)}")
        frontmatter_end = delimiter_index + len(delimiter)
        expected = base[:frontmatter_end] + b"\n" + preamble + b"\n" + base[frontmatter_end:]
        derived_path = VARIANTS_ROOT / skill / "SKILL.md"
        expect(
            derived_path.is_file() and derived_path.read_bytes() == expected,
            f"variant derivation differs or is missing: {derived_path.relative_to(ROOT)}; derived files are generator-owned and must not be hand-edited",
        )


def expected_bannered_markdown(source: str, data: bytes) -> bytes:
    banner = (
        f"<!-- GENERATED by tools/generate-plugins.py from {source} — kit v{KIT_VERSION}. "
        "Do not edit; edit the canonical source. -->\n\n"
    ).encode("utf-8")
    return banner + data


def check_r1_harness_copies() -> None:
    harness = ROOT / "shared" / "harness-codex.md"
    expect(harness.is_file(), "R1 canonical shared/harness-codex.md is missing")
    expected_harness = expected_bannered_markdown("shared/harness-codex.md", harness.read_bytes())
    for plugin, skills in PLUGINS.items():
        for skill in skills & ROLE_SKILLS:
            installed = PLUGINS_ROOT / plugin / "skills" / skill / "harness-codex.md"
            expect(installed.is_file(), f"R1 {plugin}/{skill} lacks harness-codex.md")
            expect(
                installed.read_bytes() == expected_harness,
                f"R1 {plugin}/{skill} harness-codex.md differs from canonical bannered bytes",
            )
        for skill in skills - ROLE_SKILLS:
            installed = PLUGINS_ROOT / plugin / "skills" / skill / "harness-codex.md"
            expect(not installed.exists(), f"R1 {plugin}/{skill} unexpectedly carries harness-codex.md")


def check_r3_protocol_content() -> None:
    protocol = (ROOT / "shared" / "protocol.md").read_text(encoding="utf-8")
    expect(protocol.count(HOST_ADAPTATION_TEXT) == 1, "R3 protocol lacks the exact host-adaptation section")


def check_r4_readme_content() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    expect(readme.count(CODEX_INSTALL_TEXT) == 1, "R4 README lacks the exact Codex install text")


def check_r5_pdc_pointer() -> None:
    pdc = (
        ROOT
        / "docs/sprints/archive/2026-08-03-v2.9-release/results/v29-split-rename-sitrep-pdc.md"
    ).read_text(encoding="utf-8")
    expect(pdc.count(PDC_CODEX_FORWARD_POINTER) == 1, "R5 pdc template lacks the Codex forward pointer")


def check_locked_engine_roster() -> None:
    expect(
        LOCKED_ENGINE_SET == version.ROSTER,
        "LOCKED_ENGINE_SET differs from relay_engine.version.ROSTER",
    )


def validate_provenance(entries: object, plugins_root: Path) -> None:
    require_regular_mode(
        plugins_root / MANIFEST_PATH, 0o644, "provenance manifest")
    expect(isinstance(entries, list), "PROVENANCE.json is not an array")
    expected_sources = canonical_source_map()
    on_disk = {
        path.relative_to(plugins_root).as_posix()
        for path in plugins_root.rglob("*")
        if (not stat.S_ISDIR(path.lstat().st_mode) and
            path.relative_to(plugins_root).as_posix() != MANIFEST_PATH)
    }
    paths: list[str] = []
    for entry in entries:
        expect(isinstance(entry, dict), f"provenance entry is not an object: {entry!r}")
        expect(
            set(entry) == {"kit_version", "path", "sha256", "source"},
            f"provenance entry keys differ: {entry!r}",
        )
        path = entry["path"]
        expect(isinstance(path, str), f"provenance path is not a string: {path!r}")
        expect(path != MANIFEST_PATH, "PROVENANCE.json records itself")
        paths.append(path)
        expect(path in expected_sources, f"provenance path is not independently derivable: {path}")
        expect(entry["source"] == expected_sources[path], f"provenance source differs for {path}")
        expect(entry["kit_version"] == KIT_VERSION, f"provenance kit version differs for {path}")
        generated = plugins_root / path
        expect(generated.exists() or generated.is_symlink(), f"provenance path is absent on disk: {path}")
        require_regular_mode(
            generated,
            expected_generated_mode(path, expected_sources[path]),
            "provenance path",
        )
        digest = hashlib.sha256(generated.read_bytes()).hexdigest()
        expect(entry["sha256"] == digest, f"provenance hash differs for {path}")
    expect(len(paths) == len(set(paths)), "PROVENANCE.json contains duplicate paths")
    expect(set(paths) == on_disk, "provenance paths differ from on-disk files minus the manifest")
    expect(set(paths) == set(expected_sources), "provenance paths differ from independently derived inputs")


def check_provenance() -> None:
    manifest = PLUGINS_ROOT / MANIFEST_PATH
    require_regular_mode(manifest, 0o644, "provenance manifest")
    entries = json.loads(manifest.read_text(encoding="utf-8"))
    validate_provenance(entries, PLUGINS_ROOT)

    sabotaged = [dict(entry) for entry in entries]
    expect(sabotaged, "cannot run provenance sabotage against an empty manifest")
    sabotaged[0]["sha256"] = "0" * 64
    try:
        validate_provenance(sabotaged, PLUGINS_ROOT)
    except AssertionError as error:
        expect("provenance hash differs" in str(error), f"hash sabotage failed for the wrong reason: {error}")
    else:
        raise AssertionError("provenance hash sabotage was not rejected")

    with tempfile.TemporaryDirectory(prefix="check-generate-plugins-provenance-") as temporary:
        fixture = Path(temporary) / "plugins"
        shutil.copytree(PLUGINS_ROOT, fixture)
        relative = "adt-pair/tools/relay_engine/client.py"
        generated = fixture / relative
        same_bytes = Path(temporary) / "same-client.py"
        same_bytes.write_bytes(generated.read_bytes())
        generated.unlink()
        generated.symlink_to(same_bytes)
        try:
            validate_provenance(entries, fixture)
        except AssertionError as error:
            expect("non-regular" in str(error), f"provenance symlink failed for the wrong reason: {error}")
        else:
            raise AssertionError("provenance accepted a same-byte symlink")

        generated.unlink()
        generated.write_bytes(same_bytes.read_bytes())
        expected_mode = stat.S_IMODE((ROOT / "tools/relay_engine/client.py").lstat().st_mode)
        generated.chmod(expected_mode ^ stat.S_IXUSR)
        try:
            validate_provenance(entries, fixture)
        except AssertionError as error:
            expect("mode differs" in str(error), f"provenance mode mutation failed for the wrong reason: {error}")
        else:
            raise AssertionError("provenance accepted a same-byte mode mutation")
        generated.chmod(expected_mode)

        manifest = fixture / MANIFEST_PATH
        same_manifest = Path(temporary) / "same-provenance.json"
        same_manifest.write_bytes(manifest.read_bytes())
        manifest.unlink()
        manifest.symlink_to(same_manifest)
        try:
            validate_provenance(entries, fixture)
        except AssertionError as error:
            expect("non-regular" in str(error), f"provenance manifest symlink failed for the wrong reason: {error}")
        else:
            raise AssertionError("provenance accepted a same-byte manifest symlink")

        manifest.unlink()
        manifest.write_bytes(same_manifest.read_bytes())
        manifest.chmod(0o600)
        try:
            validate_provenance(entries, fixture)
        except AssertionError as error:
            expect("mode differs" in str(error), f"provenance manifest mode mutation failed for the wrong reason: {error}")
        else:
            raise AssertionError("provenance accepted manifest mode drift")


def check_provenance_manifest_preflight() -> None:
    global PLUGINS_ROOT
    original_root = PLUGINS_ROOT
    with tempfile.TemporaryDirectory(prefix="check-generate-plugins-provenance-preflight-") as temporary:
        fixture = Path(temporary) / "plugins"
        fixture.mkdir()
        (fixture / MANIFEST_PATH).symlink_to(Path(temporary) / "missing.json")
        PLUGINS_ROOT = fixture
        try:
            try:
                check_provenance()
            except AssertionError as error:
                expect("non-regular" in str(error), f"provenance manifest preflight failed for the wrong reason: {error}")
            else:
                raise AssertionError("provenance manifest was read before metadata preflight")
        finally:
            PLUGINS_ROOT = original_root


def check_verbatim_copies() -> None:
    reference = (ROOT / "shared" / "reference.md").read_bytes()
    for plugin, skills in PLUGINS.items():
        plugin_root = PLUGINS_ROOT / plugin
        for skill in skills & LOCKED_SHARED_ASSETS["reference.md"]:
            installed = plugin_root / "skills" / skill / "reference.md"
            expect(installed.read_bytes() == reference, f"{plugin}/{skill} reference differs byte-for-byte")
        for tool in LOCKED_TOOLS_SET:
            canonical = ROOT / "tools" / tool
            installed = plugin_root / "tools" / tool
            if canonical.is_dir():
                expect(file_map(canonical) == file_map(installed), f"{plugin} tool tree differs byte-for-byte: {tool}")
            else:
                expect(canonical.read_bytes() == installed.read_bytes(), f"{plugin} tool differs byte-for-byte: {tool}")
        for engine_member in LOCKED_ENGINE_SET:
            canonical = ROOT / "tools" / engine_member
            installed = plugin_root / "tools" / engine_member
            expect(
                canonical.read_bytes() == installed.read_bytes(),
                f"{plugin} engine member differs byte-for-byte: {engine_member}",
            )
        expect(
            file_map(ROOT / "vendor") == file_map(plugin_root / "vendor"),
            f"{plugin} vendor tree is not copied byte-for-byte",
        )


def check_inventory() -> None:
    actual_plugins = {path.name for path in PLUGINS_ROOT.iterdir() if path.is_dir()}
    expect(actual_plugins == set(PLUGINS), f"plugin inventory differs: expected {set(PLUGINS)}, got {actual_plugins}")
    for plugin, expected_skills in PLUGINS.items():
        actual_skills = {path.name for path in (PLUGINS_ROOT / plugin / "skills").iterdir() if path.is_dir()}
        expect(
            actual_skills == expected_skills,
            f"{plugin} skill inventory differs: missing {expected_skills - actual_skills}, extra {actual_skills - expected_skills}",
        )
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    expected_rows = (
        "| `adt-pair` | `pair-planner`, `pair-implementer`, `design-grill`, `sprint-doc-setup` |",
        "| `adt-orchestrator` | Everything in `adt-pair`, plus `orchestrator-planner`, `orchestrator-reviewer` |",
        "| `adt-master` | Everything in `adt-orchestrator`, plus `domain-planner`, `domain-reviewer`, `master-planner`, `master-reviewer` |",
    )
    for row in expected_rows:
        expect(readme.count(row) == 1, f"README lacks exact locked inventory row: {row}")


def check_adjacency() -> None:
    for plugin, skills in PLUGINS.items():
        plugin_root = PLUGINS_ROOT / plugin
        assert_exact_plugin_file_inventory(plugin, plugin_root)
        for skill in skills:
            skill_root = plugin_root / "skills" / skill
            if skill in ROLE_SKILLS:
                expect((skill_root / "protocol.md").is_file(), f"{plugin}/{skill} lacks protocol.md")
            else:
                expect(not (skill_root / "protocol.md").exists(), f"{plugin}/{skill} unexpectedly carries protocol.md")
            if skill in REVIEW_SKILLS:
                for asset in REVIEW_ASSETS:
                    expect((skill_root / asset).is_file(), f"{plugin}/{skill} lacks {asset}")
            if skill in MASTER_SKILLS:
                expect(plugin == "adt-master", f"{plugin}/{skill} is a master-only skill outside adt-master")
                expect((skill_root / "master-tier-boundary.md").is_file(), f"{plugin}/{skill} lacks master-tier-boundary.md")
        for required in (
            "tools/relay-lint.py",
            "vendor/mattpocock/grill-me/SKILL.md",
            "vendor/obra/superpowers/brainstorming.md",
            "LICENSE",
        ):
            expect((plugin_root / required).is_file(), f"{plugin} lacks file {required}")
        for required in ("tools/relay-lint-fixtures", "tools/adapters", "LICENSES"):
            expect((plugin_root / required).is_dir(), f"{plugin} lacks directory {required}")
    with tempfile.TemporaryDirectory(prefix="check-generate-plugins-exact-inventory-") as temporary:
        fixture = Path(temporary) / "adt-orchestrator"
        missing = "skills/orchestrator-planner/handoff-templates.md"
        shutil.copytree(PLUGINS_ROOT / "adt-orchestrator", fixture)
        (fixture / missing).unlink()
        try:
            assert_exact_plugin_file_inventory("adt-orchestrator", fixture)
        except AssertionError as error:
            expect(f"missing: ['{missing}']" in str(error), f"omitted inventory file was not diagnosed: {error}")
        else:
            raise AssertionError("exact inventory did not fail for a missing non-adjacent skill asset")


def install_tier(plugin: str, scratch_base: Path) -> Path:
    scratch = scratch_base / plugin
    plugin_root = PLUGINS_ROOT / plugin
    validate_plugin_metadata(plugin, plugin_root)
    shutil.copytree(plugin_root / "skills", scratch / "skills")
    shutil.copytree(plugin_root / "tools", scratch / "tools")
    shutil.copytree(plugin_root / "vendor", scratch / "vendor")
    shutil.copytree(plugin_root / "LICENSES", scratch / "LICENSES")
    shutil.copy2(plugin_root / "LICENSE", scratch / "LICENSE")
    return scratch


def check_install_metadata_refusal() -> None:
    global PLUGINS_ROOT
    original_root = PLUGINS_ROOT
    with tempfile.TemporaryDirectory(prefix="check-generate-plugins-install-metadata-") as temporary:
        temporary_root = Path(temporary)
        fixture_root = temporary_root / "plugins"
        fixture_root.mkdir()
        shutil.copytree(original_root / "adt-pair", fixture_root / "adt-pair")
        PLUGINS_ROOT = fixture_root
        try:
            relative = "tools/relay_engine/client.py"
            generated = fixture_root / "adt-pair" / relative
            same_bytes = temporary_root / "same-client.py"
            same_bytes.write_bytes(generated.read_bytes())
            generated.unlink()
            generated.symlink_to(same_bytes)
            try:
                install_tier("adt-pair", temporary_root / "symlink-install")
            except AssertionError as error:
                expect("non-regular" in str(error), f"cold install symlink failed for the wrong reason: {error}")
            else:
                raise AssertionError("cold install dereferenced a same-byte symlink")

            generated.unlink()
            generated.write_bytes(same_bytes.read_bytes())
            expected_mode = stat.S_IMODE((ROOT / "tools/relay_engine/client.py").lstat().st_mode)
            generated.chmod(expected_mode ^ stat.S_IXUSR)
            try:
                install_tier("adt-pair", temporary_root / "mode-install")
            except AssertionError as error:
                expect("mode differs" in str(error), f"cold install mode mutation failed for the wrong reason: {error}")
            else:
                raise AssertionError("cold install copied a same-byte mode mutation")
        finally:
            PLUGINS_ROOT = original_root


def run_linter(linter: Path, relay: Path, empty_cwd: Path, *, no_freshness: bool = False) -> subprocess.CompletedProcess[str]:
    arguments = [PYTHON, str(linter), str(relay)]
    if no_freshness:
        arguments.append("--no-freshness")
    return subprocess.run(arguments, cwd=empty_cwd, text=True, capture_output=True)


def check_cold_install(scratch_base: Path) -> dict[str, Path]:
    installations: dict[str, Path] = {}
    for plugin, skills in PLUGINS.items():
        scratch = install_tier(plugin, scratch_base)
        installations[plugin] = scratch
        for skill in skills:
            skill_root = scratch / "skills" / skill
            if skill in ROLE_SKILLS:
                expect((skill_root / "protocol.md").is_file(), f"{plugin} cold install lacks {skill}/protocol.md")
            else:
                expect(not (skill_root / "protocol.md").exists(), f"{plugin} cold install gives {skill} protocol.md")
            if skill in REVIEW_SKILLS:
                for asset in REVIEW_ASSETS:
                    expect((skill_root / asset).is_file(), f"{plugin} cold install lacks {skill}/{asset}")
            if skill in MASTER_SKILLS:
                expect((skill_root / "master-tier-boundary.md").is_file(), f"{plugin} cold install lacks {skill}/master-tier-boundary.md")
        expect((scratch / "vendor" / "mattpocock" / "grill-me" / "SKILL.md").is_file(), f"{plugin} cold install lacks vendored grill-me")
        expect((scratch / "LICENSES" / "mattpocock-skills-MIT.txt").is_file(), f"{plugin} cold install lacks vendored MIT license")
        expect((scratch / "vendor" / "obra" / "superpowers" / "brainstorming.md").is_file(), f"{plugin} cold install lacks vendored brainstorming")
        expect((scratch / "LICENSES" / "obra-superpowers-MIT.txt").is_file(), f"{plugin} cold install lacks vendored Superpowers MIT license")
        expect((scratch / "LICENSE").is_file(), f"{plugin} cold install lacks kit license")
        linter = scratch / "tools" / "relay-lint.py"
        fixture = scratch / "tools" / "relay-lint-fixtures" / "claude" / "A1-valid-audit.md"
        expect(linter.is_file(), f"{plugin} cold install lacks tools/relay-lint.py")
        expect(fixture.is_file(), f"{plugin} cold install lacks claude/A1-valid-audit.md")
        empty_cwd = scratch_base / f"empty-cwd-{plugin}"
        empty_cwd.mkdir()
        expect_success(run_linter(linter, fixture, empty_cwd, no_freshness=True), f"{plugin} cold-install linter")
        tools_dir = scratch / "tools"
        launcher = tools_dir / "relay"
        expect(launcher.is_file(), f"{plugin} cold install lacks tools/relay")
        for engine_member in LOCKED_ENGINE_SET:
            expect(
                (tools_dir / engine_member).is_file(),
                f"{plugin} cold install lacks tools/{engine_member}",
            )
        excluded_engine_entries = [
            path.relative_to(tools_dir).as_posix()
            for path in (tools_dir / "relay_engine").rglob("*")
            if path.name in {"tests", "fixtures", "__pycache__"}
        ]
        expect(
            not excluded_engine_entries,
            f"{plugin} cold install carries excluded engine entries: {sorted(excluded_engine_entries)}",
        )
        environment = os.environ.copy()
        environment["PYTHONDONTWRITEBYTECODE"] = "1"
        relay_version = subprocess.run(
            [PYTHON, str(launcher), "version"],
            cwd=empty_cwd,
            text=True,
            capture_output=True,
            env=environment,
        )
        expect_success(relay_version, f"{plugin} cold-install relay version")
        expect(
            json.loads(relay_version.stdout)
            == {
                "fingerprint": version.fingerprint(ROOT / "tools"),
                "install": os.path.realpath(tools_dir),
                "kit": KIT_VERSION,
            },
            f"{plugin} cold-install relay version triad differs: {output(relay_version)}",
        )
        excluded_engine_entries = [
            path.relative_to(tools_dir).as_posix()
            for path in (tools_dir / "relay_engine").rglob("*")
            if path.name in {"tests", "fixtures", "__pycache__"}
        ]
        expect(
            not excluded_engine_entries,
            f"{plugin} cold install creates excluded engine entries: {sorted(excluded_engine_entries)}",
        )
        self_test = subprocess.run(
            [PYTHON, str(scratch / "tools" / "check-relay-lint-fixtures.py")],
            cwd=empty_cwd,
            text=True,
            capture_output=True,
        )
        expect_success(self_test, f"{plugin} shipped relay-fixture self-test")
    return installations


def relay_text(role: str, address: str) -> str:
    return "\n".join(
        (
            f"ROLE: {role}",
            "PHASE: AUDIT",
            "AUTHORITY: read-only",
            "DISPATCH_ID: task-7-vocabulary",
            "CEREMONY_TIER: small",
            "EVIDENCE_TARGET: E1",
            "HUMAN_GATE_REQUIRED: no",
            f"FROM: {address}",
            "TO: operator",
            "",
            "FINAL_GIT_STATUS_SHORT: none — clean tree",
            "",
        )
    )


def section_example_blocks(region: str, label: str) -> tuple[list[str], list[int]]:
    """Read all outer fenced blocks and filled-example markers in one section."""
    blocks = []
    markers = []
    body = []
    fence = None
    for line in region.split("\n"):
        if fence is None and line.startswith("## "):
            break
        delimiter = re.fullmatch(r" {0,3}(`{3,}|~{3,})([^`~]*)", line)
        fence_start = re.match(r" {0,3}(?:`{3,}|~{3,})", line)
        if fence is None:
            if line.startswith("Filled example using fictional"):
                markers.append(len(blocks))
            if delimiter:
                expect(delimiter[2].strip() in {"", "text"}, f"{label}: unexpected fence language")
                fence = delimiter[1]
                body = []
            else:
                expect(not fence_start, f"{label}: malformed opening fence")
        elif delimiter and delimiter[1] == fence and not delimiter[2].strip():
            blocks.append("\n".join(body))
            fence = None
        else:
            expect(not fence_start, f"{label}: unmatched or nested fence")
            body.append(line)
    expect(fence is None, f"{label}: unclosed fenced block")
    return blocks, markers


def single_example_block(region: str, label: str) -> str:
    blocks, _ = section_example_blocks(region, label)
    expect(len(blocks) == 1, f"{label}: expected exactly one fenced block")
    return blocks[0]


def check_implementation_report_example(plugin: str, scratch: Path, scratch_base: Path) -> None:
    """Catch copied report parents and citations in the actual installed example."""
    skill = (scratch / "skills/pair-implementer/SKILL.md").read_text(encoding="utf-8")
    headings = list(re.finditer(r"^## Implementation report$", skill, re.MULTILINE))
    expect(len(headings) == 1, f"{plugin} example_extracted_per_tier: expected one report section")
    blocks, markers = section_example_blocks(skill[headings[0].end():], f"{plugin} IMPL report section")
    expect(len(blocks) == 2 and markers == [1],
           f"{plugin} example_extracted_per_tier: expected skeleton, one marker, then example")
    example = blocks[1]
    def field(name: str) -> str:
        matches = re.findall(rf"^{name}: (.+)$", example, re.MULTILINE)
        expect(len(matches) == 1, f"{plugin} example needs one {name}")
        return matches[0]
    dispatch_path = field("IN_REPLY_TO")
    parent = field("PARENT_DISPATCH_ID")
    actor = field("FROM")
    corpus = scratch_base / f"impl-example-{plugin}"
    corpus.mkdir()
    dispatch = corpus / dispatch_path
    dispatch.parent.mkdir(parents=True)
    dispatch.write_text(f"""ROLE: Orchestrator Planner
PHASE: IMPL
AUTHORITY: implementation
DISPATCH_ID: {parent}
RUN_ID: example
CEREMONY_TIER: small
EVIDENCE_TARGET: E2
HUMAN_GATE_REQUIRED: no — fictional test dispatch
FROM: example.orchestrator-planner
TO: {actor}
CC: example.orchestrator-reviewer
SUBJECT: Fictional authorizing dispatch

DISPATCH IMPL

Implement the fictional report example only.
""", encoding="utf-8")
    wrong_id = "example-not-a-dispatch"
    wrong = dispatch.parent / "SITREP-orchestrator-planner-20261013-055900.md"
    wrong.write_text(f"""ROLE: Orchestrator Planner
PHASE: SITREP
AUTHORITY: report-only
DISPATCH_ID: {wrong_id}
RUN_ID: example
CEREMONY_TIER: small
EVIDENCE_TARGET: E2
HUMAN_GATE_REQUIRED: no — fictional context
FROM: example.orchestrator-planner
TO: {actor}
SUBJECT: Context, not a grant

ACTIONS_GIT_REF: none — fictional report-only context
FINAL_GIT_STATUS_SHORT: unavailable — fictional corpus
""", encoding="utf-8")
    report = dispatch.parent / "IMPL-pair-implementer-20261013-060100.md"
    commands = (
        [PYTHON, str(scratch / "tools/relay-lint.py"), "--relay-root", str(corpus)],
        [PYTHON, str(scratch / "tools/relay"), "lint", "--relay-root", str(corpus)],
    )
    for command in commands:
        report.write_text(example, encoding="utf-8")
        expect_success(run_linter(scratch / "tools/relay-lint.py", report, scratch_base, no_freshness=True),
                       f"{plugin} example file lint")
        positive = subprocess.run(command, cwd=scratch_base, text=True, capture_output=True)
        expect_success(positive, f"{plugin} example_lints_against_generated_dispatch {command[1]}")
        report.write_text(example.replace(f"PARENT_DISPATCH_ID: {parent}",
                                          f"PARENT_DISPATCH_ID: {wrong_id}", 1), encoding="utf-8")
        negative = subprocess.run(command, cwd=scratch_base, text=True, capture_output=True)
        expect(negative.returncode != 0 and any(reason in output(negative) for reason in (
                   "none is an earlier DISPATCH IMPL relay", "IMPL report parent must be a DISPATCH IMPL relay"))
               and "does not resolve to a relay" not in output(negative),
               f"{plugin} copied_parent_fails_by_reason: {output(negative)}")
    report.write_text(example, encoding="utf-8")
    def citation_matches(body: str) -> bool:
        citations = re.findall(r"^AUTHORITY_CHECK: (.+)$", body, re.MULTILINE)
        return (len(citations) == 1 and re.fullmatch(
            r"allowed implement " + re.escape(dispatch_path) + r" [0-9]{8}-[0-9]{6}", citations[0]) is not None)
    expect(citation_matches(example), f"{plugin} example_citation_names_its_own_dispatch")
    # These mutations check our citation pattern; neither installed linter enforces it.
    missing = re.sub(r"^AUTHORITY_CHECK: .*\n", "", example, flags=re.MULTILINE)
    different = re.sub(r"^AUTHORITY_CHECK: .*", "AUTHORITY_CHECK: allowed implement wrong/IMPL.md 20261013-060000",
                       example, flags=re.MULTILINE)
    expect(not citation_matches(missing), f"{plugin} citation_mutations_fail: missing")
    expect(not citation_matches(different), f"{plugin} citation_mutations_fail: wrong dispatch")


def check_shipped_grant_examples(plugin: str, scratch: Path, scratch_base: Path) -> None:
    """Judge the grants users actually copy, including extraction and fill failures."""
    skill = scratch / "skills/orchestrator-planner"
    if plugin == "adt-pair":
        expect(not skill.exists(), "adt-pair unexpectedly installs orchestrator-planner")
        return
    source = (skill / "handoff-templates.md").read_text(encoding="utf-8")
    templates = []
    for label, token in (("E", "DISPATCH IMPL"), ("K", "DISPATCH MERGE")):
        headings = list(re.finditer(rf"^## Template {label} —[^\n]*$", source, re.MULTILINE))
        expect(len(headings) == 1, f"{plugin} Template {label}: expected one installed section")
        start = headings[0].end()
        region = source[start:]
        body = single_example_block(region, f"{plugin} Template {label}")
        if label == "E":
            implementation_region = region
        templates.append((label, token, body))
    # Read the actual installed judge's patterns, including flags, in isolation.
    pattern_reader = """import json, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from relay_engine import authority
assert Path(authority.__file__).resolve().parent == (Path(sys.argv[1]) / "relay_engine").resolve()
print(json.dumps({name: [getattr(authority, name).pattern, getattr(authority, name).flags]
                  for name in ('HTML_OPEN', 'HTML_START', 'CONTROL_CHARACTERS')}))
"""
    result = subprocess.run([PYTHON, "-I", "-B", "-c", pattern_reader, str(scratch / "tools")],
                            cwd=scratch_base, text=True, capture_output=True)
    expect_success(result, f"{plugin} installed authority patterns")
    patterns = {name: re.compile(pattern, flags)
                for name, (pattern, flags) in json.loads(result.stdout).items()}
    fictional = {"RUN_ID": "v0", "TO": "v0-x.implementer", "default": "example"}
    def fill(body: str) -> str:
        # Preserve markup before ANY substitution or header alternative handling.
        # Keeping an entire markup-bearing line also protects partial/unclosed forms.
        lines = []
        for line in body.split("\n"):
            if re.match(r"^[A-Z][A-Z0-9_]*:", line):
                expect(not patterns["CONTROL_CHARACTERS"].search(line),
                       f"{plugin} raw template header contains a refused character: {line!r}")
            if patterns["HTML_START"].match(line) or patterns["HTML_OPEN"].search(line):
                lines.append(line)
                continue
            line = re.sub(r"<([^<>\n]*)>",
                          lambda m: m[1].split(" | ")[0] if " | " in m[1] else m[0], line)
            header = re.fullmatch(r"([A-Z][A-Z0-9_]*):[ \t]*(.*)", line)
            if header:
                key, value = header.groups()
                value = value.split(" | ")[0]
                if key == "TO":
                    value = fictional[key]
                else:
                    value = re.sub(r"<[^<>\n]*>", fictional.get(key, fictional["default"]), value)
                line = f"{key}: {value}"
            lines.append(re.sub(r"<[^<>\n]*>", fictional["default"], line))
        return "\n".join(lines)
    # A fresh isolated interpreter binds every judgment to this installed tier.
    judge = """import json, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from relay_engine import authority, envelope, rules
expected = (Path(sys.argv[1]) / "relay_engine").resolve()
for module in (authority, envelope, rules):
    assert Path(module.__file__).resolve().parent == expected, module.__file__
for row in json.load(sys.stdin):
    text, token = row
    print(json.dumps([authority._token(text, token), authority._html_refusal(text), authority._header_refusal(text)]))
"""
    filled = [(label, token, fill(body)) for label, token, body in templates]
    e = filled[0][2]
    subject_mutation = re.sub(r"^SUBJECT:.*$", "SUBJECT: <unfilled>", e, flags=re.MULTILINE)
    cases = [[body, token] for _, token, body in filled]
    cases += [[e + "\n```\n", "DISPATCH IMPL"], [subject_mutation, "DISPATCH IMPL"]]
    # Mutate installed source before extraction and filling: neither may erase
    # separators that the engine refuses in the bytes a user would copy.
    for character in ("\x0b", "\x0c", "\x85", "\u2028", "\u2029"):
        mutated = implementation_region.replace(
            "\nDISPATCH IMPL\n", "\nDISPATCH IMPL\n\ncontrol" + character + "marker\n", 1)
        expect(mutated != implementation_region, f"{plugin} missing token for control mutation")
        cases.append([fill(single_example_block(mutated, f"{plugin} control mutation")), "DISPATCH IMPL"])
    result = subprocess.run([PYTHON, "-I", "-B", "-c", judge, str(scratch / "tools")],
                            input=json.dumps(cases), cwd=scratch_base, text=True, capture_output=True)
    expect_success(result, f"{plugin} installed authority predicates")
    judgments = [json.loads(line) for line in result.stdout.splitlines()]
    expect(len(judgments) == 9, f"{plugin} predicate population")
    for (label, _, _), verdict in zip(filled, judgments[:2]):
        expect(verdict == [True, False, False],
               f"{plugin} Template {label}: expected token/no HTML/no header refusal, got {verdict}")
    expect("SUBJECT:" in e, f"{plugin} Template E needs SUBJECT for its header mutation")
    expect(judgments[2] == [False, False, False], f"{plugin} template_mutations_fail: fence")
    expect(judgments[3][2] is True, f"{plugin} template_mutations_fail: SUBJECT placeholder")
    for verdict in judgments[4:]:
        expect(verdict[2] is True, f"{plugin} template_mutations_fail: raw control character")


def check_protocol_linter_coherence(installations: dict[str, Path], scratch_base: Path) -> None:
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    for plugin, scratch in installations.items():
        check_implementation_report_example(plugin, scratch, scratch_base)
        check_shipped_grant_examples(plugin, scratch, scratch_base)
        for skill in PLUGINS[plugin] & ROLE_SKILLS:
            protocol = (scratch / "skills" / skill / "protocol.md").read_text(encoding="utf-8")
            for role, address in VOCABULARY:
                suffix = address.rsplit(".", 1)[1]
                expect(role in protocol, f"{plugin} {skill} protocol lacks ROLE vocabulary {role}")
                expect(f"`{suffix}`" in protocol, f"{plugin} {skill} protocol lacks address vocabulary {suffix}")
        relay_root = scratch / "acceptance-relays"
        relay_root.mkdir()
        empty_cwd = scratch_base / f"coherence-empty-cwd-{plugin}"
        empty_cwd.mkdir()
        linter = scratch / "tools" / "relay-lint.py"
        for role, address in VOCABULARY:
            filename_role = role.lower().replace(" ", "-")
            relay = relay_root / f"AUDIT-{filename_role}-{stamp}.md"
            relay.write_text(relay_text(role, address), encoding="utf-8")
            expect_success(run_linter(linter, relay, empty_cwd), f"{plugin} vocabulary {role}/{address}")


def check_no_json_banner() -> None:
    for path in sorted(PLUGINS_ROOT.rglob("*.json")):
        first = path.read_bytes()[:1]
        expect(first not in {b"<", b"#"}, f"comment banner found in {path.relative_to(ROOT)}")


def check_validator_diagnostics(value: object, label: str) -> None:
    """Inspect diagnostic fields everywhere, including manifest and directory checks."""
    if isinstance(value, list):
        for item in value:
            check_validator_diagnostics(item, label)
    elif isinstance(value, dict):
        expect(not str(value.get("code", "")).startswith("ICON_"),
               f"{label}: refused icon diagnostic {value}")
        if "severity" in value:
            expect(value["severity"] in ("info", "note"),
                   f"{label}: refused diagnostic {value}")
        for key, item in value.items():
            if key in ("error", "errors", "failure"):
                expect(not item, f"{label}: {key}: {item}")
            elif key == "warnings":
                expect(isinstance(item, list) and not item,
                       f"{label}: refused warnings: {item}")
            check_validator_diagnostics(item, label)


def check_claude_plugin_validation() -> None:
    selected = os.environ.get("CLAUDE_BIN") or shutil.which("claude")
    expect(bool(selected), "Claude Code validator not found; set CLAUDE_BIN to its executable")
    executable = shutil.which(str(selected))
    expect(bool(executable), f"Claude Code validator is not executable: {selected}")
    claude = Path(str(executable)).resolve()
    identity = subprocess.run([str(claude), "--version"], cwd=ROOT, text=True, capture_output=True)
    expect_success(identity, "Claude validator version")
    expect(bool(identity.stdout.strip()) and not identity.stderr.strip(), "Invalid Claude validator identity output")
    print(f"Claude plugin validator: {claude} — {identity.stdout.strip()}")
    for plugin in sorted(PLUGINS):
        result = subprocess.run(
            [str(claude), "plugin", "validate", "--json", str(PLUGINS_ROOT / plugin)],
            cwd=ROOT, text=True, capture_output=True,
        )
        label = f"{plugin} Claude plugin validation"
        expect_success(result, label)
        expect(not result.stderr.strip(), f"{label}: unexpected stderr: {result.stderr}")
        report = json.loads(result.stdout)
        expect(isinstance(report, dict) and report.get("success") is True, f"{label}: unsuccessful report")
        expect(isinstance(report.get("manifest"), dict) and isinstance(report.get("contents"), list)
               and isinstance(report.get("directory"), dict), f"{label}: unrecognized report shape")
        check_validator_diagnostics(report, label)


def check_validator_controls() -> None:
    # Exercise the real gate through a controlled external executable.
    # Removing the code restriction, error check, or exit check breaks a case.
    icon = {"code": "ICON_MISSING", "severity": "warning", "message": "No icon"}
    other = {"code": "OTHER_WARNING", "severity": "warning", "message": "Different warning"}
    error = {"code": "ICON_MISSING", "severity": "error", "message": "An error"}
    cases = (
        ("icon warning", [icon], 0, False),
        ("icon note", [{"code": "ICON_NOTE", "severity": "note"}], 0, False),
        ("icon info", [{"code": "ICON_INFO", "severity": "info"}], 0, False),
        ("different warning", [other], 0, False),
        ("warnings container without severity", [{"warnings": [{"message": "Warning without severity"}]}], 0, False),
        ("mixed warnings", [icon, other], 0, False),
        ("error with allowed code", [error], 0, False),
        ("nonzero exit", [icon], 1, False),
        ("nonzero clean report", [], 1, False),
        ("clean report", [], 0, True),
    )
    with tempfile.TemporaryDirectory(prefix="validator-controls-") as temporary:
        root = Path(temporary)
        validator = root / "claude"
        fixture = root / "result.json"
        validator.write_text(
            f"#!{sys.executable}\n"
            "import json, sys\nfrom pathlib import Path\n"
            "if sys.argv[1:] == ['--version']:\n"
            "    print('test-validator 1.0'); raise SystemExit(0)\n"
            "assert sys.argv[1:3] == ['plugin', 'validate']\n"
            "case = json.loads(Path(__file__).with_name('result.json').read_text())\n"
            "print(json.dumps(case['report']))\n"
            "raise SystemExit(case['exit'])\n", encoding="utf-8")
        validator.chmod(0o755)
        failures = []
        for name, findings, exit_code, allowed in cases:
            report = {"success": True, "strict": False, "target": "fixture/plugin.json",
                      "manifest": {"file": "fixture/plugin.json", "type": "plugin",
                                   "errors": [], "warnings": [], "notes": [], "gatingHooks": []},
                      "contents": [], "advice": [],
                      "directory": {"profile": None, "findings": findings, "undecided": [],
                                    "incomplete": False, "failure": None, "notes": []}}
            fixture.write_text(json.dumps({"report": report, "exit": exit_code}), encoding="utf-8")
            capture = io.StringIO()
            try:
                with patch.dict(os.environ, {"CLAUDE_BIN": str(validator)}), contextlib.redirect_stdout(capture):
                    check_claude_plugin_validation()
            except AssertionError:
                observed = False
            else:
                observed = True
            if observed != allowed:
                failures.append(f"{name}: expected allowed={allowed}, got {observed}")
            if observed and (str(validator.resolve()) not in capture.getvalue()
                             or "test-validator 1.0" not in capture.getvalue()):
                failures.append(f"{name}: missing resolved validator path/version")
        expect(not failures, "; ".join(failures))


def run_check(name: str, check: Callable[[], object]) -> tuple[bool, object | None]:
    try:
        result = check()
    except Exception as error:
        print(f"FAIL {name}: {error}")
        return False, None
    print(f"PASS {name}")
    return True, result


def main() -> int:
    if not GENERATOR.is_file():
        print("FAIL generator present: generate-plugins.py not found")
        return 1

    failures = 0
    for name, check in (
        ("validator controls", check_validator_controls),
        ("determinism", check_determinism),
        ("clean --check", check_clean),
        ("monitors declaration", check_monitors_declaration),
        ("no bytecode artifacts", check_no_bytecode_artifacts),
        ("retired M01 compound placeholders", check_retired_m01_compound_placeholders),
        ("manifest mutation", check_manifest_mutation),
        ("banner mutation", check_banner_mutation),
        ("body mutation", check_body_mutation),
        ("strict JSON", check_strict_json),
        ("installed skill frontmatter", check_skill_frontmatter),
        ("variant derivation", check_variant_derivation),
        ("R1 harness copies", check_r1_harness_copies),
        ("R3 protocol content", check_r3_protocol_content),
        ("R4 README content", check_r4_readme_content),
        ("R5 pdc forward pointer", check_r5_pdc_pointer),
        ("locked engine roster", check_locked_engine_roster),
        ("independent provenance", check_provenance),
        ("provenance manifest preflight", check_provenance_manifest_preflight),
        ("verbatim detection and vendor copies", check_verbatim_copies),
        ("inventory", check_inventory),
        ("adjacency", check_adjacency),
    ):
        passed, _ = run_check(name, check)
        if not passed:
            failures += 1

    with tempfile.TemporaryDirectory(prefix="check-generate-plugins-cold-install-") as temporary:
        scratch_base = Path(temporary)
        install_metadata_passed, _ = run_check("cold-install metadata refusal", check_install_metadata_refusal)
        cold_install_passed, installations = run_check("cold install", lambda: check_cold_install(scratch_base))
        no_banner_passed, _ = run_check("no banner in comment-free formats", check_no_json_banner)
        validator_passed, _ = run_check("per-plugin Claude validation", check_claude_plugin_validation)
        if not no_banner_passed:
            failures += 1
        if not validator_passed:
            failures += 1
        if not install_metadata_passed:
            failures += 1
        if not cold_install_passed:
            failures += 1
            print("FAIL protocol/linter coherence: cold install did not produce scratch installations")
            failures += 1
        else:
            coherence_passed, _ = run_check(
                "protocol/linter coherence",
                lambda: check_protocol_linter_coherence(installations, scratch_base),
            )
            if not coherence_passed:
                failures += 1
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
