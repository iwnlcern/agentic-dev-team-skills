"""Check the shipped act command through both hooks on a store-free account."""

import json
import os
from pathlib import Path
import shlex
import sys
import unittest

from adapters.tests import test_authority_hooks, test_pre_tool_use
from relay_engine import lifecycle_paths, store_layout


ADT = Path(__file__).resolve().parents[2] / "adt"
NO_SERVICE = {"outcome": "unavailable", "code": "no-service"}


class ActHookBindingTests(unittest.TestCase):
    def binding_result(self, fixture_class, *, real=False, reply=(4, NO_SERVICE)):
        fixture = fixture_class()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        fixture.reply(*reply)
        if real:
            root = store_layout.production_root()
            store_entries = (lifecycle_paths._LIVE_LOCATOR, store_layout._INCUMBENT, "projects", "operator")
            self.assertFalse(any(os.path.lexists(root / name) for name in store_entries),
                             "Shipped adt act finds the v3 store through the account's "
                             "password-database home, not HOME. "
                             "This test fails by design on store accounts and requires a store-free account.")
            self.assertFalse((fixture.home / ".adt" / "projects").exists())
            launcher = fixture.home / ".adt/bin/adt"
            out, status = fixture.scratch / "act.json", fixture.scratch / "act.exit"
            out_arg, status_arg = shlex.quote(str(out)), shlex.quote(str(status))
            cmd = shlex.join([sys.executable, "-B", str(ADT)])
            # Only capture act. The Git stub's outer hook invocation also uses this launcher.
            launcher.write_text(
                "#!/bin/sh\n"
                f'[ "$1" = act ] || exec {cmd} "$@"\n'
                f'{cmd} "$@" >{out_arg}\n'
                "rc=$?\n"
                f'printf "%s\\n" "$rc" >{status_arg}\n'
                f'/bin/cat {out_arg}\nexit "$rc"\n'
            )
        if fixture_class is test_authority_hooks.GitHookTests:
            fixture.mark()
            fixture.record()
            result = fixture.git("commit", "--allow-empty", "-m", "contract witness", check=False)
        else:
            result = fixture.hook()
        if real:
            self.assertEqual(status.read_text().splitlines(), ["4"])
            line, = out.read_text().splitlines()
            result_row = json.loads(line)
            self.assertEqual({key: result_row[key] for key in NO_SERVICE}, NO_SERVICE)
        return result.returncode, result.stdout.splitlines(), result.stderr.splitlines()

    def check_bindings(self, fixture_class, reply=(4, NO_SERVICE)):
        stand_in = self.binding_result(fixture_class, reply=reply)
        real = self.binding_result(fixture_class, real=True)
        self.assertEqual(real, stand_in, "shipped act and stand-in hook results differ")

    def test_real_act_binding(self):
        for fixture in (test_authority_hooks.GitHookTests, test_pre_tool_use.HostTests):
            with self.subTest(hook=fixture.__name__):
                self.check_bindings(fixture)
