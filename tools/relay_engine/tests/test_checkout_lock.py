"""Registration Task 1: prove the lock and key operations on real directories."""

import ast
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch


_CHECKOUT_LOCK_MODULES = ('checkout_lock.py',)
_CHECKOUT_ID = '01890f3e-3c00-7000-8000-000000000001'


def _names_lock_un(source):
    return any(
        isinstance(node, ast.Name) and node.id == 'LOCK_UN'
        or isinstance(node, ast.Attribute) and node.attr == 'LOCK_UN'
        or isinstance(node, ast.alias) and node.name == 'LOCK_UN'
        for node in ast.walk(ast.parse(source))
    )


class TestCheckoutLock(unittest.TestCase):
    def setUp(self):
        from relay_engine import checkout_lock

        self.lock = checkout_lock
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'common'
        self.directory.mkdir()

    def test_two_acts_one_directory_serialize(self):
        def measure(hold_for_both, second_hold):
            trying = threading.Event()
            entered = threading.Event()

            def second():
                trying.set()
                with second_hold() as held:
                    entered.set()
                    return self.lock.read_checkout_id(held)

            with ThreadPoolExecutor(max_workers=1) as executor:
                with hold_for_both() as first:
                    outcome = executor.submit(second)
                    self.assertTrue(trying.wait(5))
                    early = entered.wait(0.3)
                    if early:
                        observed = outcome.result(timeout=5)
                    self.lock.write_checkout_id(first, _CHECKOUT_ID)
                return early, observed if early else outcome.result(timeout=5)

        def independent():
            return self.lock.hold(str(self.directory))

        self.assertEqual(measure(independent, independent), (False, _CHECKOUT_ID))
        (self.directory / 'adt-checkout-id').unlink()
        with independent() as shared:
            def same_descriptor():
                return nullcontext(shared)

            self.assertEqual(measure(same_descriptor, same_descriptor), (True, None))

    def test_lock_released_on_death(self):
        code = (
            'import sys; from relay_engine.checkout_lock import hold\n'
            'with hold(sys.argv[1]):\n'
            '    print("held", flush=True); sys.stdin.buffer.read(1)\n'
        )
        with subprocess.Popen(
            [sys.executable, '-c', code, str(self.directory)], stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        ) as child:
            try:
                import select
                self.assertTrue(select.select([child.stdout], [], [], 10)[0])
                self.assertEqual(child.stdout.readline(), 'held\n')
                with self.assertRaises(self.lock.CheckoutBusy):
                    self.lock.hold(str(self.directory), timeout_ns=0)
                child.kill()
                self.assertLess(child.wait(timeout=10), 0)
                with self.lock.hold(str(self.directory), timeout_ns=0):
                    pass
            finally:
                if child.poll() is None:
                    child.kill()
                    child.wait(timeout=10)

    def test_busy_after_deadline(self):
        with self.lock.hold(str(self.directory)):
            actual_open = os.open
            opened = []

            def record_open(*args, **kwargs):
                fd = actual_open(*args, **kwargs)
                opened.append(fd)
                return fd

            with patch.object(self.lock.os, 'open', side_effect=record_open):
                with self.assertRaises(self.lock.CheckoutBusy):
                    self.lock.hold(str(self.directory), monotonic_ns=iter((0, 10_000_000_001)).__next__)
            self.assertEqual(len(opened), 1)
            with self.assertRaises(OSError):
                os.fstat(opened[0])

    def test_keys_from_held_descriptor(self):
        with self.lock.hold(str(self.directory)) as held:
            original = self.directory.stat()
            moved = self.directory.with_name('moved')
            self.directory.rename(moved)
            self.directory.mkdir()
            replacement = self.directory.stat()
            self.assertEqual((held.dev, held.ino), (original.st_dev, original.st_ino))
            self.assertNotEqual((held.dev, held.ino), (replacement.st_dev, replacement.st_ino))
            self.lock.write_checkout_id(held, _CHECKOUT_ID)
            self.assertEqual(self.lock.read_checkout_id(held), _CHECKOUT_ID)
            self.assertEqual((moved / 'adt-checkout-id').read_text(), _CHECKOUT_ID + '\n')
            self.assertFalse((self.directory / 'adt-checkout-id').exists())
            self.assertTrue(self.lock.delete_checkout_id(held))
            self.assertFalse(self.lock.delete_checkout_id(held))

    def test_id_file_format(self):
        path = self.directory / 'adt-checkout-id'
        with self.lock.hold(str(self.directory)) as held:
            self.assertIsNone(self.lock.read_checkout_id(held))
            previous_umask = os.umask(0o077)
            try:
                self.lock.write_checkout_id(held, _CHECKOUT_ID)
            finally:
                os.umask(previous_umask)
            self.assertEqual(self.lock.read_checkout_id(held), _CHECKOUT_ID)
            self.assertEqual(path.read_bytes(), (_CHECKOUT_ID + '\n').encode('ascii'))
            self.assertEqual(path.stat().st_mode & 0o777, 0o644)
            for malformed in (b'0' * 35 + b'\n', b'0' * 37 + b'\n',
                              _CHECKOUT_ID.encode('ascii'), b'x' * 36 + b'\n',
                              (_CHECKOUT_ID + 'x').encode('ascii'),
                              (_CHECKOUT_ID.upper() + '\n').encode('ascii')):
                with self.subTest(malformed=malformed):
                    path.write_bytes(malformed)
                    self.assertIsNone(self.lock.read_checkout_id(held))
            path.unlink()
            for invalid in (_CHECKOUT_ID.upper(), 'not-a-uuid'):
                with self.subTest(invalid=invalid):
                    try:
                        with self.assertRaises(ValueError):
                            self.lock.write_checkout_id(held, invalid)
                        self.assertFalse(path.exists())
                    finally:
                        path.unlink(missing_ok=True)

            def before_rename(source, destination, *, src_dir_fd, dst_dir_fd):
                self.assertEqual((src_dir_fd, dst_dir_fd), (held.fd, held.fd))
                self.assertNotEqual(source, destination)
                self.assertEqual((self.directory / source).read_bytes(),
                                 (_CHECKOUT_ID + '\n').encode('ascii'))
                self.assertFalse(path.exists())
                raise OSError('stop before rename')

            with patch.object(self.lock.os, 'rename', side_effect=before_rename):
                with self.assertRaisesRegex(OSError, 'stop before rename'):
                    self.lock.write_checkout_id(held, _CHECKOUT_ID)
            self.assertFalse(path.exists())

    def test_id_updates_sync_data_before_name_and_directory_after(self):
        from relay_engine import paths

        path = self.directory / 'adt-checkout-id'
        payload = (_CHECKOUT_ID + '\n').encode('ascii')
        data_sync = paths._fdatasync
        dir_sync = os.fsync
        events = []
        with self.lock.hold(str(self.directory)) as held:
            def sync_data(fd):
                files = list(self.directory.iterdir())
                self.assertEqual(len(files), 1)
                temporary, = files
                self.assertNotEqual(temporary, path)
                self.assertTrue(os.path.samestat(temporary.stat(), os.fstat(fd)))
                self.assertEqual(temporary.read_bytes(), payload)
                data_sync(fd)
                events.append('temporary bytes synced before rename')

            def sync_directory(fd):
                self.assertEqual(fd, held.fd)
                dir_sync(fd)
                events.append(path.read_bytes() if path.exists() else None)

            with patch.object(paths, '_fdatasync', side_effect=sync_data), \
                    patch.object(os, 'fsync', side_effect=sync_directory):
                self.lock.write_checkout_id(held, _CHECKOUT_ID)
                self.assertEqual(events, ['temporary bytes synced before rename', payload])
                self.assertTrue(self.lock.delete_checkout_id(held))
                self.assertFalse(self.lock.delete_checkout_id(held))
                self.assertEqual(events, ['temporary bytes synced before rename', payload, None])

    def test_no_lock_un(self):
        root = Path(__file__).resolve().parent.parent
        self.assertEqual(_CHECKOUT_LOCK_MODULES, ('checkout_lock.py',))
        for name in _CHECKOUT_LOCK_MODULES:
            source = (root / name).read_text(encoding='utf-8')
            with self.subTest(module=name):
                self.assertFalse(_names_lock_un(source))
                self.assertTrue(_names_lock_un(source + '\nfcntl.flock(fd, fcntl.LOCK_UN)\n'))
