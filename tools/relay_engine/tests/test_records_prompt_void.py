"""A pre-COMMIT refusal cannot leave a writer's own reservation open."""

from contextlib import closing, contextmanager
from pathlib import Path
import sqlite3
import unittest
from unittest import mock

from relay_engine import approval_seal, approvals, restore_cancel, strings
from relay_engine.tests import test_records_claims, test_records_restore, test_records_slips
from relay_engine.tests.test_submit import PROJECT


class TestPromptVoidAfterRefusedCommit(unittest.TestCase):
    def fixture(self, case_type):
        case = case_type()
        self.addCleanup(case.doCleanups)
        case.setUp()
        return case

    @contextmanager
    def refuse_first_commit(self, case):
        chain = approval_seal.current_chain(PROJECT)
        before = approvals.events_after(case.conn, PROJECT, chain, -1)[-1].number
        close_transaction = approvals.close_transaction
        attempts = []

        def refuse_once(conn, *, _turn=None):
            if attempts:
                return close_transaction(conn, _turn=_turn)
            self.assertIs(conn, case.conn)
            entry, = approval_seal.reservations_above(PROJECT, chain, before)
            attempts.append(entry)
            raise sqlite3.OperationalError("fixture pre-COMMIT refusal")

        with mock.patch.object(approvals, "close_transaction", side_effect=refuse_once):
            yield chain, attempts
        self.assertEqual(len(attempts), 1)

    @contextmanager
    def observer(self, case):
        with closing(case.conn.execute("PRAGMA database_list")) as rows:
            path = next(file for _, name, file in rows if name == "main")
        with closing(sqlite3.connect(path, isolation_level=None)) as conn:
            yield conn

    def assert_void(self, reader, result, kind):
        chain, attempts = result
        entry, = attempts
        self.assertEqual(entry.kind, kind)
        rows = approvals.events_after(reader, PROJECT, chain, entry.number - 1)
        self.assertEqual([(row.number, row.kind) for row in rows], [(entry.number, "void")])

    def test_revoke_voids_refused_commit_before_returning(self):
        case = self.fixture(test_records_slips.RecordsSlipTests)
        slip_id = case.issued_slip()
        sql = "SELECT state, revision, ended_at FROM slips WHERE id=?"
        with self.observer(case) as reader:
            before = reader.execute(sql, (slip_id,)).fetchone()
            self.assertEqual(before[0], "live")
            with self.refuse_first_commit(case) as result:
                answer = case.revoke(slip_id)
            self.assertEqual((answer.outcome, answer.code, answer.reason),
                             ("held", "authority.check-unavailable", strings.render("authority-fault")))
            self.assert_void(reader, result, "slip-revoked")
            self.assertEqual(reader.execute(sql, (slip_id,)).fetchone(), before)

    def test_waive_voids_refused_commit_before_raising(self):
        case = self.fixture(test_records_claims.ClaimRecordsTests)
        _, claim = case.claim()
        sql = "SELECT words FROM waivers WHERE claim_relay_id=? AND kind='plan'"
        with self.observer(case) as reader:
            self.assertIsNone(reader.execute(sql, (claim.relay_id,)).fetchone())
            with self.refuse_first_commit(case) as result:
                with self.assertRaisesRegex(approvals.RecordsFault, "authority.change-failed"):
                    case.waive(claim)
            self.assert_void(reader, result, "waiver")
            self.assertIsNone(reader.execute(sql, (claim.relay_id,)).fetchone())

    def test_restore_release_voids_refused_commit_before_raising(self):
        case = self.fixture(test_records_restore.TestRestoreRecords)
        with closing(case.conn.execute("PRAGMA database_list")) as rows:
            path = next(Path(file) for _, name, file in rows if name == "main")
        test_records_slips.attach_renderer(case, PROJECT, path)
        restore_cancel.cancel_all(case.conn, PROJECT, "release-refused", case.clock)
        with self.observer(case) as reader:
            before = restore_cancel.held(reader, PROJECT)
            self.assertEqual(before.job_id, "release-refused")
            with self.refuse_first_commit(case) as result:
                with self.assertRaises(approvals.CommitRefused) as raised:
                    restore_cancel.release(case.conn, PROJECT, "operator", case.clock + 1,
                                           surface="terminal")
            self.assertIsInstance(raised.exception.__cause__, sqlite3.OperationalError)
            self.assert_void(reader, result, "restore-released")
            self.assertEqual(restore_cancel.held(reader, PROJECT), before)

    def test_restore_release_voids_failed_event_write(self):
        case = self.fixture(test_records_restore.TestRestoreRecords)
        with closing(case.conn.execute("PRAGMA database_list")) as rows:
            path = next(Path(file) for _, name, file in rows if name == "main")
        test_records_slips.attach_renderer(case, PROJECT, path)
        restore_cancel.cancel_all(case.conn, PROJECT, "release-write-failed", case.clock)
        chain = approval_seal.current_chain(PROJECT)
        fault = sqlite3.OperationalError("fixture restore release event write failed")
        attempts = []
        write_event = approvals._write_event

        def fail_release_once(conn, project_id, chain_id, number, kind, canonical):
            if kind == "restore-released" and not attempts:
                self.assertIs(conn, case.conn)
                self.assertEqual((project_id, chain_id), (PROJECT, chain))
                entry, = approval_seal.reservations_above(PROJECT, chain, number - 1)
                self.assertEqual((entry.number, entry.kind), (number, kind))
                attempts.append(entry)
                raise fault
            return write_event(conn, project_id, chain_id, number, kind, canonical)

        with self.observer(case) as reader:
            before = restore_cancel.held(reader, PROJECT)
            self.assertEqual(before.job_id, "release-write-failed")
            with mock.patch.object(approvals, "_write_event", side_effect=fail_release_once):
                with self.assertRaises(sqlite3.OperationalError) as raised:
                    restore_cancel.release(case.conn, PROJECT, "operator", case.clock + 1,
                                           surface="terminal")
            self.assertIs(raised.exception, fault)
            self.assert_void(reader, (chain, attempts), "restore-released")
            self.assertEqual(restore_cancel.held(reader, PROJECT), before)
