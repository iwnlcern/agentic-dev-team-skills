"""Binding of a Store write to the ledger the command witnessed."""
from contextlib import closing
from dataclasses import replace
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest import mock

from relay_engine import seal_slots, store_layout
from relay_engine.tests.test_api_writer import P
from relay_engine.tests.test_store_lifecycle import _INCUMBENT_STORE_ID


class TestStoreBind(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve() / 'store'
        self.incumbent, _ = store_layout.IncumbentGuard._create_new(
            self.root, _INCUMBENT_STORE_ID, P)
        self.addCleanup(self.incumbent.close)
        self.path = store_layout.ledger_path(self.root, P)
        with closing(store_layout.open_ledger(self.root, P, create=True)) as conn:
            conn.execute("INSERT INTO projects (id,name,created_at) VALUES (?, 'original', 1)", (P,)).close()
            conn.commit()
        with closing(sqlite3.connect(self.path)) as conn:
            self.assertEqual(conn.execute('PRAGMA journal_mode=DELETE').fetchone(), ('delete',))
        self.replacement = self.root / 'replacement.sqlite3'
        self.replacement.write_bytes(self.path.read_bytes())
        with closing(sqlite3.connect(self.replacement)) as conn:
            conn.execute("UPDATE projects SET name='replacement'").close()
            conn.commit()
        self.parked = self.path.with_name('original.sqlite3')

    def binding(self):
        try:
            from relay_engine import store_bind
        except ImportError as error:
            self.fail(f'ledger binding is missing: {error}')
        guard = store_bind.StoreGuard.of(self.incumbent)
        return store_bind, guard, store_bind.witness(guard, self.path)

    def change_path(self):
        self.path.rename(self.parked)
        self.replacement.rename(self.path)

    def files(self):
        return {p.name: p.read_bytes() for p in self.path.parent.iterdir()}

    def name(self, path):
        with closing(sqlite3.connect(path)) as conn:
            return conn.execute('SELECT name FROM projects').fetchone()[0]

    def test_bind_needs_the_guard(self):
        mod, guard, witness = self.binding()
        other = self.root.parent / 'other'
        other.mkdir()
        with mock.patch.object(mod.os, 'open', wraps=os.open) as opened:
            with self.assertRaises(mod.GuardMismatch):
                with mod.bound_ledger(guard, other, P, witness):
                    self.fail('wrong root was admitted')
            opened.assert_not_called()
            self.incumbent.close()
            with self.assertRaises(mod.GuardLost):
                with mod.bound_ledger(guard, self.root, P, witness):
                    self.fail('released guard was admitted')
            opened.assert_not_called()

    def test_guard_lost_mid_binding(self):
        mod, guard, witness = self.binding()
        with mod.bound_ledger(guard, self.root, P, witness) as bound:
            self.incumbent.close()
            with self.assertRaises(mod.GuardLost):
                guard.check(self.root)
                bound.conn.execute("UPDATE projects SET name='unexpected'").close()
                bound.conn.commit()
            with self.assertRaises(mod.GuardLost):
                bound.after_write()
        self.assertEqual(self.name(self.path), 'original')

    def test_bind_uuid_rule(self):
        mod, guard, witness = self.binding()
        fd = os.open(self.path, os.O_RDONLY)
        try:
            real_identity = seal_slots.file_identity(fd)
        finally:
            os.close(fd)
        self.assertEqual((witness.ino, witness.uuid), (real_identity.inode, real_identity.uuid))
        for recorded, current, accepted in ((b'a', b'b', False), (None, b'b', True),
                                             (b'a', None, True), (None, None, True)):
            with (self.subTest(recorded=recorded, current=current),
                  mock.patch.object(seal_slots, 'file_identity',
                                    return_value=seal_slots.LedgerIdentity(witness.ino, current))):
                if accepted:
                    with mod.bound_ledger(guard, self.root, P, replace(witness, uuid=recorded)):
                        pass
                else:
                    with self.assertRaises(mod.BindRefused) as failure:
                        with mod.bound_ledger(guard, self.root, P, replace(witness, uuid=recorded)):
                            self.fail('different UUID was admitted')
                    self.assertEqual(failure.exception.step, 1)
        for different in (replace(witness, dev=witness.dev + 1),
                          replace(witness, ino=witness.ino + 1)):
            with self.assertRaises(mod.BindRefused) as failure:
                with mod.bound_ledger(guard, self.root, P, different):
                    self.fail('different device/inode was admitted')
            self.assertEqual(failure.exception.step, 1)

    def test_bind_refuses_before_sql_open(self):
        mod, guard, witness = self.binding()
        before = self.files()
        replacement = self.replacement.read_bytes()
        real_lstat = os.lstat

        def lstat(path, *args, **kwargs):
            if Path(path) == self.path and self.replacement.exists():
                self.change_path()
            return real_lstat(path, *args, **kwargs)

        with mock.patch.object(mod.os, 'lstat', side_effect=lstat):
            with self.assertRaises(mod.BindRefused) as failure:
                with mod.bound_ledger(guard, self.root, P, witness):
                    self.fail('step 2 accepted a different file')
        self.assertEqual(failure.exception.step, 2)
        self.assertEqual(self.files(), {self.path.name: replacement, self.parked.name: before[self.path.name]})
        with self.assertRaises(mod.BindRefused) as failure:
            with mod.bound_ledger(guard, self.root, P, witness):
                self.fail('step 1 accepted a different file')
        self.assertEqual(failure.exception.step, 1)
        self.assertEqual(self.files(), {self.path.name: replacement, self.parked.name: before[self.path.name]})
        # The misplaced-opener control makes the same byte snapshot assertion red.
        with closing(store_layout.open_ledger(self.root, P)) as conn:
            self.assertEqual(conn.execute('PRAGMA journal_mode').fetchone(), ('wal',))
        self.assertNotEqual(self.path.read_bytes(), replacement)

    def test_bind_stops_after_open(self):
        mod, guard, witness = self.binding()
        real_open = store_layout.open_ledger

        def open_after_path_change(*args, **kwargs):
            self.change_path()
            return real_open(*args, **kwargs)

        with mock.patch.object(store_layout, 'open_ledger', side_effect=open_after_path_change):
            with self.assertRaises(mod.BindStopped) as failure:
                with mod.bound_ledger(guard, self.root, P, witness):
                    self.fail('step 4 accepted a different file')
        self.assertEqual(failure.exception.step, 4)
        self.assertEqual(self.name(self.path), 'replacement')
        self.assertEqual(self.name(self.parked), 'original')
        self.path.rename(self.replacement)
        self.parked.rename(self.path)

        with mod.bound_ledger(guard, self.root, P, witness) as bound:
            bound.conn.execute("UPDATE projects SET name='written'").close()
            self.change_path()
            bound.conn.commit()
            with self.assertRaises(mod.BindStopped) as failure:
                bound.after_write()
            self.assertEqual(failure.exception.step, 6)
            self.assertEqual(bound.conn.execute('SELECT name FROM projects').fetchone(), ('written',))
            self.assertEqual(bound.conn.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()[0], 0)
        self.assertEqual(self.name(self.parked), 'written')
        self.assertEqual(self.name(self.path), 'replacement')
