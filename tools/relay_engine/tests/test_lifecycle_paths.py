"""Runtime path boundaries and strict local diagnostic metadata."""
from hashlib import sha256
import json
import os
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from relay_engine import errors, lifecycle_paths as lifecycle, store_layout


STORE = '01234567-89ab-4def-8abc-0123456789ab'
INSTANCE = 'ab' * 16


class LifecyclePathsTests(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory(prefix='lp-', dir='/tmp')
        self.addCleanup(scratch.cleanup)
        self.base = Path(scratch.name)
        self.home = self.base / 'h'
        self.xdg = self.base / 'x'
        self.root = self.base / 'store'
        for path in (self.home, self.xdg, self.root):
            path.mkdir(mode=0o700)

    def assert_identity_fault(self, fault, expected):
        root = os.path.realpath(self.root)
        with patch.object(store_layout, 'read_store_id', side_effect=AssertionError('default reader')):
            def reader(received):
                self.assertEqual(received, root)
                raise fault

            with self.assertRaises(lifecycle.StoreUnreadable) as raised:
                lifecycle.store_target(str(self.root), read_store_id=reader)
        self.assertEqual(raised.exception.line, expected.format(root=root))

    def test_store_unreadable_missing(self):
        self.assert_identity_fault(store_layout.LayoutFault('missing'), 'No engine store at {root}.')

    def test_store_unreadable_no_identity(self):
        self.assert_identity_fault(
            store_layout.LayoutFault('no-identity'),
            'The engine store at {root} has no identity record, or an engine was starting while it was read. '
            'Run this command again; if it says this again, the store is incomplete.')

    def test_store_unreadable_schema_mismatch(self):
        self.assert_identity_fault(
            errors.error_for('E-SCHEMA-MISMATCH', found='fixture'),
            'The engine store at {root} was made by a different version of the kit than this command, '
            'or was being written when it was read (E-SCHEMA-MISMATCH). Run this command again; '
            'if it says this again, the store and this kit are different versions.')

    def test_store_unreadable_sqlite_version(self):
        self.assert_identity_fault(
            errors.error_for('E-SQL-VERSION', found='3.8.0', minimum='3.35.0'),
            "This computer's SQLite is older than the kit needs (E-SQLITE-VERSION).")

    def test_store_unreadable_torn_read(self):
        self.assert_identity_fault(
            sqlite3.DatabaseError('torn catalogue'),
            'The engine store at {root} could not be read (DatabaseError). Run this command again.')

    def test_runtime_dir_by_platform(self):
        options = dict(environ={'XDG_RUNTIME_DIR': str(self.xdg)}, home=str(self.home))
        fallback = self.home / '.adt/run/0123456789ab4def'
        selected = self.xdg / 'adt/0123456789ab4def'
        self.assertEqual(Path(lifecycle.runtime_dir(STORE, platform='darwin', **options)), fallback)
        self.assertEqual(Path(lifecycle.runtime_dir(STORE, platform='linux', **options)), selected)
        self.assertEqual(Path(lifecycle.runtime_dir(
            STORE, platform='linux', environ={}, home=str(self.home))), fallback)
        original = os.lstat

        def foreign(path, *args, **kwargs):
            result = original(path, *args, **kwargs)
            if path == str(self.xdg):
                return SimpleNamespace(st_mode=result.st_mode, st_uid=os.getuid() + 1)
            return result

        with patch.object(lifecycle.os, 'lstat', side_effect=foreign):
            self.assertEqual(Path(lifecycle.runtime_dir(STORE, platform='linux', **options)), fallback)
        self.xdg.chmod(0o755)
        self.assertEqual(Path(lifecycle.runtime_dir(STORE, platform='linux', **options)), fallback)
        self.assertEqual(list(self.home.iterdir()), [])

    def test_socket_path_under_sun_path_limit(self):
        suffix = '/.adt/run/0123456789ab4def/api.sock'
        for platform, bound in (('darwin', 104), ('linux', 108)):
            with self.subTest(platform=platform):
                prefix = str(self.base) + '/'
                remaining = bound - 1 - len(os.fsencode(prefix + suffix))
                home = prefix + 'a' * (remaining - 2) + 'é'
                actual = lifecycle.socket_path(STORE, platform=platform, environ={}, home=home)
                self.assertEqual(actual, home + suffix)
                self.assertEqual(len(os.fsencode(actual)) + 1, bound)
                with self.assertRaisesRegex(ValueError, '^socket_path_unsupported$'):
                    lifecycle.socket_path(STORE, platform=platform, environ={}, home=home + 'a')

    def test_canonical_locator_root_exact_bytes(self):
        target = self.root / 'Cafe\u0301'
        target.mkdir()
        alias = self.base / 'alias'
        alias.symlink_to(target)
        expected = os.fsencode(target.resolve())
        names = (str(target), str(alias), os.path.relpath(alias))
        for name in names:
            with self.subTest(name=name):
                self.assertEqual(os.fsencode(lifecycle.canonical_locator_root(name)), expected)
        file = self.base / 'file'
        file.touch()
        for name, error in (
            (str(file), NotADirectoryError), (str(self.base / 'missing'), FileNotFoundError),
            ('\x00', ValueError), ('\ud800', UnicodeError),
        ):
            with self.subTest(name=name), self.assertRaises(error):
                lifecycle.canonical_locator_root(name)

    @staticmethod
    def _write(path, content):
        path.write_bytes(content if isinstance(content, bytes) else json.dumps(content).encode())
        path.chmod(0o600)

    def _diagnostic(self):
        env = patch.dict(os.environ, {'HOME': str(self.home), 'XDG_RUNTIME_DIR': ''})
        env.start()
        self.addCleanup(env.stop)
        paths = lifecycle.held_locator_paths(str(self.root), INSTANCE)
        pointer, descriptor = Path(paths.pointer_path), Path(paths.descriptor_path)
        return paths, pointer, descriptor

    def test_diagnostic_paths_never_normal_ready(self):
        paths, pointer, descriptor = self._diagnostic()
        key = sha256(os.fsencode(self.root.resolve())).hexdigest()
        self.assertEqual(paths.root_key, key)
        directory = self.home / '.adt/run' / ('diagnostic-' + key[:16])
        self.assertEqual(pointer, directory / 'current.json')
        self.assertEqual(descriptor, directory / INSTANCE / 'held.json')
        self.assertEqual(Path(paths.socket_path), directory / INSTANCE / 'api.sock')
        normal = lifecycle.ready_file_path(STORE, platform='linux', environ={}, home=str(self.home))
        self.assertEqual(Path(normal), self.home / '.adt/run/0123456789ab4def/ready.json')
        self.assertFalse(pointer.exists())
        self.assertFalse(descriptor.exists())

    def test_held_metadata_bounded_nonfollowing(self):
        paths, pointer, descriptor = self._diagnostic()
        self.assertIsNone(lifecycle.read_held_locator(str(self.root)))
        for directory in reversed(descriptor.parent.parents):
            if directory.is_relative_to(self.home) and not directory.exists():
                directory.mkdir(mode=0o700)
        descriptor.parent.mkdir(mode=0o700)
        pointer_doc = {'format': 'adt-held-locator-v1', 'root_key': paths.root_key,
                       'runtime_instance_id': INSTANCE}
        descriptor_doc = {
            'format': 'adt-held-diagnostic-v1', 'root_key': paths.root_key, 'runtime_instance_id': INSTANCE,
            'socket': paths.socket_path, 'build_id': 'a' * 64, 'schema_digest': 'b' * 64, 'pid': '17',
            'held_causes': ['catalogue_unopenable'],
        }
        self._write(pointer, json.dumps(pointer_doc).encode().ljust(1024))
        self._write(descriptor, json.dumps(descriptor_doc).encode().ljust(4096))
        metadata = lifecycle.read_held_locator(str(self.root))
        self.assertEqual((metadata.paths, metadata.pid, metadata.held_causes),
                         (paths, 17, ('catalogue_unopenable',)))
        for item, bad in (
            (pointer, b'{}' + b' ' * 1023),
            (descriptor, b'{}' + b' ' * 4095),
            (descriptor, dict(descriptor_doc, pid=None)),
            (descriptor, dict(descriptor_doc, extra={'x': None})),
            (descriptor, {k: v for k, v in descriptor_doc.items() if k != 'socket'}),
            (descriptor, json.dumps(descriptor_doc).encode()[:-1] + b', "pid": "17"}'),
            (pointer, dict(pointer_doc, root_key='f' * 64)),
        ):
            with self.subTest(path=item, bad=repr(bad)[:75]):
                self._write(item, bad)
                with self.assertRaises(lifecycle.HeldMetadataUnavailable):
                    lifecycle.read_held_locator(str(self.root))
                self._write(item, pointer_doc if item == pointer else descriptor_doc)
        descriptor.chmod(0o644)
        with self.assertRaisesRegex(lifecycle.HeldMetadataUnavailable, 'diagnostic_metadata_unsafe'):
            lifecycle.read_held_locator(str(self.root))
        descriptor.unlink()
        target = self.base / 'other'
        self._write(target, descriptor_doc)
        descriptor.symlink_to(target)
        with self.assertRaisesRegex(lifecycle.HeldMetadataUnavailable, 'diagnostic_metadata_unsafe'):
            lifecycle.read_held_locator(str(self.root))
