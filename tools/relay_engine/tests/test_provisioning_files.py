"""Seat boot and key files use private, atomic, immutable final names."""

from pathlib import Path
import shlex
import stat
import tempfile
import unittest
from uuid import UUID

from relay_engine import provisioning_files as f


P = str(UUID(int=1))
S = str(UUID(int=2))
K = str(UUID(int=3))
OLD = str(UUID(int=4))
SECRET = 'a' * 43
BYTES = f'adt-seat-key-v1 {K} {SECRET}\n'.encode('ascii')


class ProvisioningFileTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="boot ' $ ")))
        (self.root / 'projects' / P).mkdir(parents=True)
        self.folder = self.root / 'projects' / P / 'keys' / S
        self.path = self.folder / (K + '.key')

    def test_private_atomic_publication_does_not_replace(self):
        self.assertEqual(Path(f.seat_folder(str(self.root), P, S)), self.root.resolve(strict=True) / self.folder.relative_to(self.root))
        self.assertEqual(stat.S_IMODE(self.folder.stat().st_mode), 0o700)
        self.assertIsNone(f.read_key_secret(str(self.path), K))
        self.assertTrue(f.publish_file(str(self.path), BYTES))
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        self.assertFalse(f.publish_file(str(self.path), b'other'))
        self.assertEqual(f.read_key_secret(str(self.path), K), SECRET)
        self.assertEqual(self.path.read_bytes(), BYTES)
        self.assertEqual(list(self.folder.iterdir()), [self.path])

    def test_final_name_symlink_refused(self):
        f.seat_folder(str(self.root), P, S)
        target = self.root / 'outside'
        target.write_bytes(BYTES)
        target.chmod(0o600)
        self.path.symlink_to(target)
        for check in (lambda: f.publish_file(str(self.path), BYTES),
                      lambda: f.read_key_secret(str(self.path), K)):
            with self.assertRaises(f.KeyFileInvalid):
                check()
        self.assertTrue(self.path.is_symlink())
        self.assertEqual(target.read_bytes(), BYTES)
        self.assertEqual(list(self.folder.iterdir()), [self.path])

    def test_foreign_regular_file_not_replaced(self):
        f.seat_folder(str(self.root), P, S)
        self.path.write_bytes(b'foreign file')
        self.path.chmod(0o600)
        self.assertFalse(f.publish_file(str(self.path), BYTES))
        with self.assertRaises(f.KeyFileInvalid):
            f.read_key_secret(str(self.path), K)
        self.assertEqual(self.path.read_bytes(), b'foreign file')

    def test_connect_line_quoting(self):
        expected_address = 'lane.implementer@demo'
        boot = f.boot_bytes('adt-pair:pair-implementer', expected_address, str(self.path), K)
        lines = boot.decode().splitlines(keepends=True)
        self.assertEqual(len(lines), 5)
        self.assertTrue(all(line.endswith('\n') for line in lines))
        self.assertEqual(lines[:2], ['adt-pair:pair-implementer\n', expected_address + '\n'])
        self.assertEqual(shlex.split(lines[2]), ['adt', 'connect', '--key', str(self.path)])
        self.assertEqual(shlex.split(lines[3]), ['adt', 'read', K])
        self.assertEqual(lines[4], 'This file grants no work authority.\n')

    def test_deletion_uses_only_the_ended_key_names(self):
        f.seat_folder(str(self.root), P, S)
        target = self.root / 'outside'
        target.write_bytes(b'spare')
        for suffix in ('.key', '.boot'):
            (self.folder / (OLD + suffix)).symlink_to(target)
            self.assertTrue(f.publish_file(str(self.folder / (K + suffix)), b'current'))
        (self.folder / (OLD + '.key.tmp-0123456789abcdef')).write_bytes(b'not ours')
        f.delete_occupant_files(str(self.root), P, S, OLD)
        f.delete_occupant_files(str(self.root), P, S, OLD)
        self.assertEqual({path.name for path in self.folder.iterdir()},
                         {K + '.key', K + '.boot', OLD + '.key.tmp-0123456789abcdef'})
        self.assertEqual(target.read_bytes(), b'spare')
