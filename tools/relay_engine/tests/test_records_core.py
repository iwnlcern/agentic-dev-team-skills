"""Authority's event core on a temporary SQLite ledger and a real seal service."""

import importlib
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
from types import MappingProxyType
import unittest
from unittest import mock

from relay_engine import approval_seal, schema, seal_types


PROJECT = "10000000-0000-4000-8000-000000000001"
INSTANCE = "20000000-0000-4000-8000-000000000002"
OTHER_PROJECT = "30000000-0000-4000-8000-000000000004"
KINDS = {
    "chain-start": None, "void": None,
    "claim-recorded": "granting", "verification-approved": "granting",
    "verification-objected": "removing", "waiver": "granting",
    "reviewer-assigned": "granting", "slip-issued": "granting",
    "slip-revoked": "removing", "branch-bound": "removing",
    "verification-interrupted": "removing", "restore-released": "granting",
    "restore-refused": "receipt", "xproject-refused": "receipt",
    "xproject-allowed": "granting", "xproject-denied": "removing",
    "xproject-revoked": "removing",
    "merge-requested": "granting", "merge-go-ahead": "granting",
    "apply-stale": "granting", "merge-claim-closed": "removing", "merge-target-changed": "removing",
}


class RecordsCoreTests(unittest.TestCase):
    def setUp(self):
        self.approvals = importlib.import_module("relay_engine.approvals")
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name)
        self.ledger = self.home / "ledger.db"
        self.root = self.home / "resolved"
        self.conn = sqlite3.connect(self.ledger, isolation_level=None)
        self.addCleanup(self.conn.close)
        self.conn.execute("PRAGMA foreign_keys = ON").close()
        schema.init_v3(self.conn)
        self.conn.execute("INSERT INTO projects (id, name, created_at) VALUES (?, 'records', 1)",
                          (PROJECT,)).close()

    def install(self, root=None):
        service = approval_seal.SealService(root or self.root, runtime_instance_id=INSTANCE,
                                            clock_ms=lambda: 50, report=lambda _report: None)
        self.enterContext(approval_seal.install(service))
        return service

    def mint(self, predecessor=None, previous=None):
        self.conn.execute("BEGIN IMMEDIATE").close()
        chain = self.approvals.mint_chain(self.conn, PROJECT, predecessor=predecessor, job_id=None)
        self.conn.commit()
        fd = os.open(self.ledger, os.O_RDONLY)
        try:
            approval_seal.set_current(PROJECT, chain, ledger_fd=fd, expected=previous,
                                      bind="first")
        finally:
            os.close(fd)
        return chain

    def record(self, kind="slip-revoked", *, declared=None, value="slip A"):
        return self.approvals.record(self.conn, PROJECT, kind, {"slip_id": value},
                                     declared_kinds=declared)

    def begin(self):
        self.conn.execute("BEGIN IMMEDIATE").close()
        self.addCleanup(self.conn.rollback)

    def test_no_chain_refuses_record(self):
        self.begin()
        with mock.patch.object(approval_seal, "reserve") as reserve:
            for kind in KINDS:
                with self.subTest(kind=kind), self.assertRaises(self.approvals.RecordsFault):
                    self.record(kind)
            reserve.assert_not_called()
        self.assertEqual(self.conn.execute("SELECT count(*) FROM authority_events").fetchone()[0], 0)

    def test_every_kind_declares_class(self):
        def require_known(mapping):
            self.assertEqual(dict(mapping), KINDS)
        require_known(self.approvals.KINDS)
        with self.assertRaises(AssertionError):
            require_known(dict(self.approvals.KINDS, invented=None))
        source = Path(self.approvals.__file__).read_text()
        for removed in ("reviewer-withheld", "restore-held", "reapproval-delegated",
                        "reapproval-undelegated", "branch-unbound"):
            self.assertNotIn(removed, source)

    def test_events_after_from_minus_one(self):
        self.install()
        chain = self.mint(predecessor=("30000000-0000-4000-8000-000000000003", 7))
        self.begin()
        self.assertEqual(self.record(value="a"), 1)
        self.approvals.close_transaction(self.conn)
        first = self.approvals.events_after(self.conn, PROJECT, chain, -1)
        self.assertIsInstance(first, tuple)
        self.assertTrue(all(isinstance(row, seal_types.EventRow) for row in first))
        self.assertEqual([(row.number, row.kind, row.payload) for row in first], [
            (0, "chain-start", {"predecessor": {
                "chain_id": "30000000-0000-4000-8000-000000000003", "m": 7},
                "restore_cancel": None}),
            (1, "slip-revoked", {"slip_id": "a"}),
        ])
        self.assertEqual(self.approvals.events_after(self.conn, PROJECT, chain, 0), first[1:])
        with self.assertRaises(ValueError):
            self.approvals.events_after(self.conn, PROJECT, chain, -2)

    def test_highest_number_public(self):
        self.install()
        chain = self.mint()
        self.assertEqual(self.approvals.highest_number(self.conn, PROJECT, chain), 0)
        self.begin()
        self.record(value="first", declared=("slip-revoked", "verification-interrupted"))
        self.record("verification-interrupted", value="second")
        self.approvals.close_transaction(self.conn)
        highest = self.approvals.highest_number(self.conn, PROJECT, chain)
        self.assertEqual(highest, 2)
        self.assertEqual(highest, self.approvals._highest(self.conn, PROJECT, chain))
        self.assertIsNone(self.approvals.highest_number(self.conn, PROJECT, INSTANCE))
        self.assertIsNone(self.approvals.highest_number(self.conn, OTHER_PROJECT, chain))

    def test_event_subject_public(self):
        event_subject = self.approvals.event_subject
        for kind, field in self.approvals._SUBJECT_FIELDS.items():
            with self.subTest(kind=kind):
                self.assertEqual(event_subject(kind, {field: "subject"}), "subject")
        self.assertEqual(event_subject("slip-revoked", {"slip_id": ""}), "")
        self.assertIsNone(event_subject([], {}))
        self.assertEqual(event_subject("slip-revoked", MappingProxyType({"slip_id": "x"})), "x")
        for kind, payload in (
            ("unmapped", {"slip_id": "subject"}),
            ("slip-revoked", {}),
            ("slip-revoked", {"slip_id": 42}),
            ("slip-revoked", ["subject"]),
        ):
            with self.subTest(kind=kind, payload=payload):
                self.assertIsNone(event_subject(kind, payload))

    def test_subject_field_public(self):
        subject_field = self.approvals.subject_field
        for kind, field in self.approvals._SUBJECT_FIELDS.items():
            with self.subTest(kind=kind):
                self.assertEqual(subject_field(kind), field)
        for kind in ("unmapped", 42, []):
            with self.subTest(kind=kind):
                self.assertIsNone(subject_field(kind))

    def test_close_transaction_refuses_owed_position(self):
        self.install()
        chain = self.mint()
        self.begin()
        self.record(declared=("slip-revoked", "verification-interrupted"))
        with self.assertRaises(self.approvals.RecordsFault):
            self.approvals.close_transaction(self.conn)
        self.conn.rollback()
        self.assertEqual([r.number for r in self.approvals.events_after(self.conn, PROJECT, chain, -1)], [0])
        self.begin()
        self.record(declared=("slip-revoked", "verification-interrupted"))
        with self.assertRaises((self.approvals.RecordsFault, seal_types.ReserveRefused)):
            self.record("branch-bound")
        self.record("verification-interrupted")
        with self.assertRaises((self.approvals.RecordsFault, seal_types.ReserveRefused)):
            self.record("verification-interrupted")

    def test_savepoint_rollback_refuses_past_reservation(self):
        self.install()
        chain = self.mint()
        self.begin()
        self.conn.execute("SAVEPOINT authority_act").close()
        self.record()
        with self.assertRaises(self.approvals.RecordsFault):
            self.approvals.savepoint_rollback(self.conn, "authority_act")
        with self.assertRaises(self.approvals.RecordsFault):
            self.approvals.close_transaction(self.conn)
        self.conn.rollback()

        self.begin()
        self.conn.execute("SAVEPOINT authority_act").close()
        self.record()
        self.conn.execute("ROLLBACK TO authority_act").close()
        self.conn.execute("RELEASE authority_act").close()
        with self.assertRaises(self.approvals.RecordsFault):
            self.approvals.close_transaction(self.conn)
        self.assertEqual([r.number for r in self.approvals.events_after(self.conn, PROJECT, chain, -1)], [0])

    def test_authority_never_resolves_seal_path(self):
        alternate = self.home / "deliberately-relocated"
        with mock.patch.object(approval_seal, "production_root", side_effect=AssertionError):
            self.install(alternate)
            chain = self.mint()
            self.begin()
            self.assertEqual(self.record(), 1)
            self.assertEqual(approval_seal.counter_head(PROJECT, chain), 1)
        self.assertTrue(any(alternate.rglob(chain + ".counter")))
        self.assertFalse(self.root.exists())
        modules = ("approvals", "authority", "claims", "slips", "restore_cancel", "xproject")
        for module in modules:
            with self.subTest(module=module):
                source = Path(self.approvals.__file__).with_name(module + ".py").read_text()
                self.assertNotRegex(source, r"production_root|\.counter['\"]|\.high-water['\"]|\.entry\.['\"]")

    def test_counter_copy_refused(self):
        self.install()
        chain = self.mint()
        counter, = self.root.rglob(chain + ".counter")
        copy = counter.with_name("counter-copy")
        shutil.copyfile(counter, copy)
        self.assertNotEqual(counter.stat().st_ino, copy.stat().st_ino)
        self.assertEqual(counter.read_bytes(), copy.read_bytes())
        copy.replace(counter)
        self.begin()
        with self.assertRaises((seal_types.SealUnusable, self.approvals.RecordsFault)):
            self.record()
        self.assertEqual([r.number for r in self.approvals.events_after(self.conn, PROJECT, chain, -1)], [0])

    def test_receipt_beside_other_kind_refused(self):
        self.install()
        chain = self.mint()
        self.begin()
        with self.assertRaises(self.approvals.RecordsFault):
            self.record("restore-refused", declared=("restore-refused", "slip-revoked"))
        self.conn.rollback()
        self.assertEqual(approval_seal.counter_head(PROJECT, chain), 0)
        self.assertEqual([r.number for r in self.approvals.events_after(self.conn, PROJECT, chain, -1)], [0])
        self.begin()
        self.assertEqual(self.record("restore-refused"), 1)
        self.approvals.close_transaction(self.conn)


class FixtureProjectIDsTests(unittest.TestCase):
    def test_fixture_project_ids_are_canonical(self):
        from relay_engine.tests import (
            test_claims, test_restore_cancel, test_schema, test_slips, test_submit, test_xproject,
        )

        fixtures = (
            (test_schema.Store, lambda fixture: fixture.connect()),
            (test_submit.Store, lambda fixture: fixture.conn),
            (test_claims.ClaimStore, lambda fixture: fixture.conn),
            (test_slips.SlipStore, lambda fixture: fixture.conn),
            (test_restore_cancel.RestoreStore, lambda fixture: fixture.conn),
            (test_xproject.TestPermission, lambda fixture: fixture.conn),
        )
        for fixture_type, connection in fixtures:
            with self.subTest(fixture=fixture_type.__module__):
                fixture = fixture_type()
                try:
                    fixture.setUp()
                    conn = connection(fixture)
                    self.assertGreater(conn.execute('SELECT count(*) FROM projects').fetchone()[0], 0)
                    tables = conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                    ).fetchall()
                    for table, in tables:
                        table_sql = '"' + table.replace('"', '""') + '"'
                        for _, column, *_ in conn.execute(f'PRAGMA table_info({table_sql})'):
                            if not (column == 'project_id' or column.endswith('_project_id')
                                    or (table, column) == ('projects', 'id')):
                                continue
                            column_sql = '"' + column.replace('"', '""') + '"'
                            for project, in conn.execute(
                                f'SELECT DISTINCT {column_sql} FROM {table_sql}'
                                f' WHERE {column_sql} IS NOT NULL'
                            ):
                                try:
                                    seal_types.require_canonical_id(project)
                                except ValueError as error:
                                    self.fail(f'{table}.{column}: {project!r}: {error}')
                finally:
                    fixture.doCleanups()


class FixtureSealTests(unittest.TestCase):
    def _new_case(self):
        case = unittest.TestCase()
        self.addCleanup(case.doCleanups)
        return case

    def _ledger(self, case, project):
        conn = sqlite3.connect(":memory:")
        case.addCleanup(conn.close)
        conn.execute("PRAGMA foreign_keys = ON").close()
        schema.init_v3(conn)
        conn.execute("INSERT INTO projects (id, name, created_at) VALUES (?, ?, 1)",
                     (project, project)).close()
        conn.commit()
        return conn

    def test_fixture_stores_bind_the_real_seal(self):
        from relay_engine import approvals
        from relay_engine.tests.records_support import RecordsStore
        from relay_engine.tests.test_claims import ClaimStore
        from relay_engine.tests.test_restore_cancel import RestoreStore
        from relay_engine.tests.test_slips import SlipStore

        for fixture_type in (RecordsStore, ClaimStore, SlipStore, RestoreStore):
            with self.subTest(fixture=fixture_type.__name__):
                fixture = fixture_type()
                try:
                    fixture.setUp()
                    path = fixture.conn.execute("PRAGMA database_list").fetchone()[2]
                    self.assertTrue(path)
                    self.assertTrue(Path(path).is_file())
                    projects = fixture.conn.execute("SELECT id FROM projects").fetchall()
                    self.assertTrue(projects)
                    fixture.conn.execute("BEGIN IMMEDIATE").close()
                    try:
                        for project, in projects:
                            approvals.check_current(fixture.conn, project)
                    finally:
                        fixture.conn.rollback()
                finally:
                    fixture.doCleanups()

    def test_seal_binding_lifetimes(self):
        from relay_engine import approvals
        from relay_engine.tests import records_seal

        alternate = "10000000-0000-4000-8000-000000000002"
        case = self._new_case()
        first = records_seal.bind_real_seal(case, self._ledger(case, PROJECT))
        instance = approval_seal.runtime_instance_id()
        second = records_seal.bind_real_seal(case, self._ledger(case, alternate))
        self.assertEqual(instance, approval_seal.runtime_instance_id())
        self.assertIs(first, records_seal.bind_real_seal(case, first))

        other = self._new_case()
        source = self._ledger(other, PROJECT)
        nested = records_seal.bind_real_seal(other, source)
        self.assertEqual(instance, approval_seal.runtime_instance_id())
        nested.execute("BEGIN IMMEDIATE").close()
        try:
            approvals.check_current(nested, PROJECT)
        finally:
            nested.rollback()
        other.doCleanups()
        for conn, project in ((first, PROJECT), (second, alternate)):
            conn.execute("BEGIN IMMEDIATE").close()
            try:
                approvals.check_current(conn, project)
            finally:
                conn.rollback()

        case.doCleanups()
        with self.assertRaisesRegex(RuntimeError, "^seal_not_installed$"):
            approval_seal.runtime_instance_id()
        records_seal.bind_real_seal(other, self._ledger(other, PROJECT))
        self.assertNotEqual(instance, approval_seal.runtime_instance_id())

    def test_reenter_claim_store_retires_only_its_own_binding(self):
        from relay_engine.tests.test_claims import ClaimStore

        first, other = ClaimStore(), ClaimStore()
        self.addCleanup(first.doCleanups)
        self.addCleanup(other.doCleanups)
        first.setUp()
        before = approval_seal.runtime_instance_id()
        first.conn.close()
        first.setUp()
        renewed = approval_seal.runtime_instance_id()
        self.assertNotEqual(renewed, before)
        other.setUp()
        self.assertEqual(approval_seal.runtime_instance_id(), renewed)
        other.doCleanups()
        self.assertEqual(approval_seal.runtime_instance_id(), renewed)
        first.doCleanups()
        with self.assertRaisesRegex(RuntimeError, "^seal_not_installed$"):
            approval_seal.runtime_instance_id()
        first.setUp()
        self.assertNotEqual(approval_seal.runtime_instance_id(), renewed)

    def test_crash_restart_keeps_entries_and_binding(self):
        from relay_engine import approvals
        from relay_engine.tests.records_support import RecordsStore, crash

        store = RecordsStore()
        self.addCleanup(store.doCleanups)
        store.setUp()
        chains = store.conn.execute(
            "SELECT project_id, chain_id FROM approval_chains ORDER BY project_id"
        ).fetchall()
        self.assertTrue(chains)
        project, chain = chains[0]
        before = approval_seal.runtime_instance_id()
        store.conn.execute("BEGIN IMMEDIATE").close()
        first = approvals.record(store.conn, project, "slip-revoked", {"slip_id": "old"})
        approvals.commit(store.conn)
        store = crash(store)
        after = approval_seal.runtime_instance_id()
        self.assertNotEqual(before, after)
        self.assertEqual(chains, store.conn.execute(
            "SELECT project_id, chain_id FROM approval_chains ORDER BY project_id"
        ).fetchall())
        store.conn.execute("BEGIN IMMEDIATE").close()
        try:
            for project_id, _ in chains:
                approvals.check_current(store.conn, project_id)
            second = approvals.record(store.conn, project, "slip-revoked", {"slip_id": "new"})
            entries = {entry.number: entry for entry in
                       approval_seal.reservations_above(project, chain, 0)}
            self.assertEqual(entries[first].runtime_instance_id, before)
            self.assertEqual(entries[second].runtime_instance_id, after)
        finally:
            store.conn.rollback()
