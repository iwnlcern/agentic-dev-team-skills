"""Merge-path and queue-apply contracts."""

import re
import sqlite3
import unittest

from relay_engine import approvals, schema


class TestMergeSchema(unittest.TestCase):
    def setUp(self):
        self.catalogue = sqlite3.connect(":memory:")
        self.addCleanup(self.catalogue.close)
        schema.init_v3(self.catalogue)

    def probe(self, table):
        """Execute the stored DDL under a probe name, outside the Authority schema."""
        row = self.catalogue.execute(
            "SELECT sql FROM sqlite_schema WHERE type = 'table' AND name = ?",
            (table,),
        ).fetchone()
        self.assertIsNotNone(row, table)
        ddl, substitutions = re.subn(
            r"^CREATE TABLE (?:IF NOT EXISTS )?" + re.escape(table) + r"(?=\s*\()",
            "CREATE TABLE probe",
            row[0],
        )
        self.assertEqual(substitutions, 1, table)
        self.assertTrue(ddl.rstrip().endswith("STRICT"), table)
        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        conn.execute("PRAGMA foreign_keys = OFF")  # Column constraints only.
        conn.execute(ddl)
        return conn

    def insert(self, table, *, invalid=False, **fields):
        # One independent probe per row, so an existing key cannot cause the refusal.
        conn = self.probe(table)
        columns = ", ".join(fields)
        slots = ", ".join("?" for _ in fields)
        sql = f"INSERT INTO probe ({columns}) VALUES ({slots})"
        if invalid:
            with self.assertRaisesRegex(sqlite3.IntegrityError, "CHECK constraint failed"):
                conn.execute(sql, tuple(fields.values()))
        else:
            conn.execute(sql, tuple(fields.values()))
            self.assertEqual(conn.execute("SELECT count(*) FROM probe").fetchone(), (1,))

    def test_new_kinds_declare_class(self):
        granting = ("merge-requested", "merge-go-ahead", "apply-stale")
        removing = ("merge-claim-closed", "merge-target-changed")
        for expected, kinds in (("granting", granting), ("removing", removing)):
            for kind in kinds:
                with self.subTest(kind=kind):
                    self.assertEqual(approvals.KINDS.get(kind), expected)
                    self.assertEqual(approvals._declaration(kind, None), (kind,))
        for first, second in ((granting[0], removing[0]), (removing[0], granting[0])):
            with self.subTest(first=first, second=second):
                with self.assertRaisesRegex(approvals.RecordsFault, "authority.declaration-mixed"):
                    approvals._declaration(first, (first, second))

    def test_merge_tables_strict(self):
        intent = dict(claim_id="relay", source="orchestrator", surface=None, waive=0,
                      slip_id="slip", recorded_at=1)
        outcome = dict(apply_key="key", project_id="project", call="merges.operator_go_ahead",
                       arguments_sha256="a" * 64, status="applied", receipt_id="receipt",
                       stale_pin=None, recorded_at=1)
        claim = dict(id="relay", project_id="project", bundle_id="bundle",
                     repository_id="repo", pr=1, head="a" * 40, head_branch="change",
                     target_branch="main", claimer_seat_id="seat", measured_by="seat-supplied",
                     state="open", close_reason=None, created_at=1, closed_at=None)
        alarm = dict(slip_id="slip", project_id="project", pr=1, merge_commit="a" * 40,
                     target="main", measured_base="other", recorded_at=1)
        controls = (
            ("merge_intents", intent), ("apply_outcomes", outcome), ("merge_claims", claim),
            ("merge_requests", dict(claim_id="relay", seat_id="seat", requested_at=1)),
            ("waiver_findings", dict(claim_relay_id="relay", finding_id="finding", finding_set="shown")),
            ("merge_alarms", alarm), ("merge_alarms", dict(alarm, merge_commit="a" * 64)),
        )
        for table, row in controls:
            with self.subTest(table=table, control=True, row=row):
                self.insert(table, **row)
        invalid = (
            ("merge_intents", intent, {"surface": "page"}),
            ("merge_intents", intent, {"waive": 1}),
            ("apply_outcomes", outcome, {"status": "stale"}),
            ("apply_outcomes", outcome, {"apply_key": "x" * 257}),
            ("apply_outcomes", outcome, {"apply_key": "x\0x"}),
            ("merge_claims", claim, {"closed_at": 2, "close_reason": "merged"}),
            ("merge_alarms", alarm, {"pr": 0}),
            ("merge_alarms", alarm, {"merge_commit": "A" * 40}),
            ("merge_alarms", alarm, {"merge_commit": "a" * 39}),
            ("merge_alarms", alarm, {"measured_base": "main"}),
            ("merge_alarms", alarm, {"target": ""}),
            ("merge_alarms", alarm, {"recorded_at": -1}),
        )
        for table, row, change in invalid:
            with self.subTest(table=table, change=change):
                self.insert(table, invalid=True, **(row | change))

    def test_lock_free_requests(self):
        merge = dict(claim_relay_id="relay", artifact="merge", kind="merge",
                     snapshot_handle=None, snapshot_request_relay_id=None, content_sha256=None,
                     request_relay_id=None, reviewer_seat_id=None, created_at=1)
        design = dict(merge, artifact="design", kind="design", snapshot_handle=1,
                      snapshot_request_relay_id="request", content_sha256="a" * 64)
        for row in (merge, design):
            with self.subTest(kind=row["kind"], control=True):
                self.insert("verification_requests", **row)
        for row in (dict(merge, artifact="design", kind="design"),
                    dict(merge, content_sha256="a" * 64), dict(design, content_sha256=None)):
            with self.subTest(row=row):
                self.insert("verification_requests", invalid=True, **row)
