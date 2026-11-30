"""Tests of holder metadata on the real locked descriptor."""
import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from relay_engine import lifecycle_lock as holder


class LifecycleLockTests(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory(prefix='ll-')
        self.addCleanup(scratch.cleanup)
        self.path = Path(scratch.name) / 'store.lock'

    def test_holder_record_cleared_before_release(self):
        with self.path.open('a+b') as owner, self.path.open('rb') as other:
            fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
            holder.write_record(owner.fileno(), holder.HolderRecord(os.getpid(), 'engine'))
            self.assertEqual(holder.read_record(str(self.path)), holder.HolderRecord(os.getpid(), 'engine'))
            holder.clear_record(owner.fileno())
            self.assertEqual(self.path.read_bytes(), b'')
            with self.assertRaises(BlockingIOError):
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(owner, fcntl.LOCK_UN)
            fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertIsNone(holder.read_record(str(self.path)))

    def test_short_record_replaces_long_stale_one(self):
        old = b'{"pid":1,"holder":"adt store ' + b'x' * 160 + b'"}\n'
        record = holder.HolderRecord(os.getpid(), 'engine')
        self.path.write_bytes(old)
        with self.path.open('r+b') as owner:
            fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
            owner.seek(len(old))
            holder.write_record(owner.fileno(), record)
            self.assertEqual(holder.read_record(str(self.path)), record)
            self.assertLess(len(self.path.read_bytes()), len(old))
            self.assertEqual(self.path.read_bytes().count(b'\n'), 1)

    def test_read_record_names_only_live_parsed(self):
        self.assertIsNone(holder.read_record(str(self.path)))
        with subprocess.Popen([sys.executable, '-c', 'pass']) as proc:
            proc.wait(timeout=5)
        for contents in (b'', b'invalid\n', b'{"pid":0,"holder":"engine"}\n',
                         json.dumps({'pid': proc.pid, 'holder': 'engine'}).encode() + b'\n'):
            with self.subTest(contents=contents):
                self.path.write_bytes(contents)
                self.assertIsNone(holder.read_record(str(self.path)))
        live = holder.HolderRecord(os.getpid(), 'adt store restore')
        self.path.write_text(json.dumps({'pid': live.pid, 'holder': live.holder}) + '\n')
        self.assertEqual(holder.read_record(str(self.path)), live)
