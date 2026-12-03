"""The installed store and the cold hook derive paths from the same account."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch


class AccountPathsTests(unittest.TestCase):
    def test_account_paths_agree(self):
        from relay_engine import account_paths, store_layout, submit

        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch).resolve()
            home = root / 'password-home'
            home.mkdir()
            alias = root / 'account-home-link'
            alias.symlink_to(home, target_is_directory=True)
            wrong_home = root / 'shell-home'
            with (patch.dict(os.environ, HOME=str(wrong_home)),
                  patch.object(account_paths.os, 'getuid', return_value=12345),
                  patch.object(account_paths.pwd, 'getpwuid',
                               return_value=SimpleNamespace(pw_dir=str(alias))) as passwd):
                self.assertEqual(account_paths.account_home(), str(home))
                self.assertEqual(submit._home(), str(home))
                self.assertEqual(account_paths.store_root(), home / '.adt')
                production_root = store_layout.production_root()
                self.assertIsInstance(production_root, Path)
                self.assertEqual(production_root, home / '.adt')
            self.assertEqual([call.args for call in passwd.call_args_list], [(12345,)] * 4)

            sentinel = root / 'redirected-home'
            with patch.object(account_paths, 'account_home', return_value=str(sentinel)):
                self.assertEqual(submit._home(), str(sentinel))
                self.assertEqual(store_layout.production_root(), sentinel / '.adt')
            with patch.object(submit, '_home', return_value=str(sentinel)):
                self.assertEqual(store_layout.production_root(), sentinel / '.adt')

    def test_account_paths_cold(self):
        tools = Path(__file__).resolve().parents[2]
        script = """import json, sys
sys.path.insert(0, sys.argv[1])
import relay_engine.account_paths
print(json.dumps(sorted(sys.modules)))
"""
        result = subprocess.run([sys.executable, '-I', '-S', '-B', '-c', script, str(tools)],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        loaded = set(json.loads(result.stdout))
        self.assertNotIn('sqlite3', loaded)
        self.assertEqual({name for name in loaded if name.startswith('relay_engine.')},
                         {'relay_engine.account_paths'})
