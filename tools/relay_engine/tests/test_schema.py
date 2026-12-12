"""v3 tables: STRICT, versioned, atomic, checked against the header registry (DD-v3-engine § 4, § 8, § 9)."""

from dataclasses import replace
import hashlib
import os
import re
import sqlite3
import tempfile
import unittest
from unittest import mock

from relay_engine import errors
from relay_engine import header
from relay_engine import queries
from relay_engine import schema
from relay_engine import refs
from relay_engine.tests import test_submit
from relay_engine.tests.test_submit import Store as SubmitStore
from relay_engine.tests.test_claims import ClaimStore
from relay_engine import claims


TABLES = {"approvals", "approval_chains", "authority_events", "verification_answers", "restore_cancels", "restore_refusals", "slips", "slip_events", "branch_bindings", "reviewer_assignments", "verification_requests", "waivers", "relays", "bodies", "recipients", "edges", "foreign_edges", "foreign_deliveries", "git_states", "findings",
          "finding_events", "bundles", "refusals", "seat_activity", "liveness_notices",
          "seat_sessions", "token_counts", "snapshots", "schema_version", "projects", "repositories",
          "repository_checkouts", "team_instances", "seats", "seat_occupants", "project_settings", "settings_history", "mutation_receipts",
          "lifecycle_outbox", "lifecycle_outbox_events",
          "evidence_objects", "evidence_object_bundles", "evidence_bundles",
          "evidence_captures", "evidence_uploads", "evidence_retention",
          "evidence_derive", "evidence_prune_marks", "evidence_pruned", "imported_relays",
          "xproject_transfers", "xproject_recipients", "xproject_deliveries", "xproject_events", "xproject_notices",
          "cross_project_allows", "cross_project_decisions", "cross_project_outcomes",
          "merge_claims", "merge_requests", "merge_intents", "waiver_findings", "apply_outcomes", "merge_alarms"}

INDEXES = {
    "liveness_notices": {("project_id", "condition_key")},
    "verification_requests": {("artifact", "content_sha256")},
    "snapshots": {("relay_id",), ("artifact", "handle"), ("content_sha256",)},
    "relays": {("parent_id",), ("bundle_id",), ("project_id", "handle"),
               ("sender_seat_id", "kind"), ("project_id", "id")},
    "recipients": {("seat_id",), ("relay_id",)},
    "foreign_edges": {("source_project_id", "target_relay_id")},
    "edges": {("from_relay_id",), ("target_relay_id",),
              ("target_repository_id", "target_path"), ("target_path",)},
    "findings": {("bundle_id", "status"), ("raised_in",), ("resolved_in",)},
    "finding_events": {("finding_id",)},
    "refusals": {("project_id", "code")},
    "seat_sessions": {("seat_id",), ("host", "host_session_id")},
    "token_counts": {("bundle_id",)},
    "verification_answers": {("claim_relay_id",)},
    "xproject_recipients": {("relay_id",)},
    "xproject_transfers": {("receiver_project_id", "state"), ("receiver_project_id", "admit_seq")},
}

SHA = "a" * 64

TABLES_QUERY = (
    "SELECT name, sql FROM sqlite_master WHERE type = 'table' "
    "AND name NOT LIKE 'sqlite\\_%' ESCAPE '\\'")


def check_values(conn, column):
    """The value set of `table.column IN (...)` read back from the stored CHECK text."""
    table, name = column.split(".")
    sql = conn.execute("SELECT sql FROM sqlite_master WHERE name = ?", (table,)).fetchone()[0]
    found = re.findall(r"(?<![A-Za-z_])%s IN \(([^)]*)\)" % name, sql)
    assert len(found) == 1, (column, found)
    return set(re.findall(r"'([^']*)'", found[0]))


def platform_rows(conn):
    """The platform rows the engine's foreign keys need: projects p and q, an open pair team
    in each, seats s-a (planner, with occupant o1) and s-b in p, and repository repo-1."""
    conn.executescript(f"""
        INSERT INTO projects (id, name, created_at) VALUES ('{test_submit.PROJECT}', 'p', 1), ('{test_submit.PROJECT_Q}', 'q', 1);
        INSERT INTO team_instances (id, project_id, name, level, opened_at, opened_by)
            VALUES ('t1', '{test_submit.PROJECT}', 'v3-engine', 'pair', 1, 'operator'),
                   ('t9', '{test_submit.PROJECT_Q}', 'v3-engine', 'pair', 1, 'operator');
        INSERT INTO seats (id, team_instance_id, role, state)
            VALUES ('s-a', 't1', 'planner', 'occupied'), ('s-b', 't1', 'implementer', 'vacant');
        INSERT INTO seat_occupants (id, seat_id, key_id, key_verifier, issued_at)
            VALUES ('o1', 's-a', 'k1', 'v', 1);
        INSERT INTO repositories (id, project_id, name) VALUES ('repo-1', '{test_submit.PROJECT}', 'bivpak');
    """)


class Store(unittest.TestCase):
    """Schema fixtures build p/q, open pair teams, occupied/vacant seats and rows
    for constraints; they do not build reviewer replacement, actual directory
    resolution, authenticated keys/session lifecycle or concurrent identity changes.
    """
    def connect(self, init=True):
        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        conn.execute("PRAGMA foreign_keys = ON")
        if init:
            schema.init_v3(conn)
            platform_rows(conn)
        return conn

    def objects(self, conn):
        return sorted(conn.execute(
            "SELECT type, name, sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'"
        ).fetchall())

    def relay(self, conn, rid, handle, *, kind="SITREP", verdict=None, needs="none",
              sender="s-a", special=None, created=None, body_sha=SHA, project=test_submit.PROJECT, meta_sha=SHA):
        conn.execute(
            "INSERT INTO relays (id, handle, project_id, kind, verdict, needs, subject,"
            " sender_seat_id, sender_special, created_at, body_sha256, meta_sha256, body_bytes,"
            " header_bytes) VALUES (?, ?, ?, ?, ?, ?, 's', ?, ?, ?, ?, ?, 0, 10)",
            (rid, handle, project, kind, verdict, needs,
             None if sender in schema.SPECIALS else sender,
             sender if sender in schema.SPECIALS else special,
             handle if created is None else created, body_sha, meta_sha))

    def refused(self, conn, sql, params=()):
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute(sql, params)


class TestReservedNames(Store):
    @staticmethod
    def catalogue(conn):
        # Independent of the production filter and Store.objects' old wildcard.
        return conn.execute(
            "SELECT type, name, tbl_name, sql FROM sqlite_master "
            "ORDER BY type, name").fetchall()

    @staticmethod
    def opening_error(conn):
        try:
            schema.init_v3(conn)
        except errors.EngineError as error:
            return error
        return None

    def test_pre_records_store_refused(self):
        conn = self.connect(init=False)
        introduced = ("approval_chains", "authority_events", "verification_answers")
        old_tables = tuple(ddl for ddl in schema._TABLES
                           if not any(" " + name + " " in ddl for name in introduced))
        old_indexes = tuple(ddl for ddl in schema._INDEXES
                            if not any(" " + name in ddl for name in introduced))
        old_triggers = tuple(ddl for ddl in schema._TRIGGERS
                             if not any(" ON " + name in ddl for name in introduced))
        old_ddl = old_tables + old_indexes + old_triggers
        for statement in old_ddl:
            conn.execute(statement)
        digest = hashlib.sha256("\n".join(old_ddl).encode("utf-8")).hexdigest()
        conn.execute("INSERT INTO schema_version (id, version, ddl_sha256) VALUES (1, ?, ?)",
                     (schema.SCHEMA_V3, digest))
        conn.commit()
        before = self.catalogue(conn)
        error = self.opening_error(conn)
        self.assertIsNotNone(error, "the pre-records schema must not open")
        self.assertEqual(error.code, "E-SCHEMA-MISMATCH")
        self.assertEqual(self.catalogue(conn), before)
        self.assertEqual(conn.execute("SELECT ddl_sha256 FROM schema_version").fetchone()[0], digest)

    def test_lookalike_objects_refuse(self):
        # Breaks: the catalogue skips a user object whose name only begins like SQLite's own.
        cases = (
            ("table", "sqliteX", "CREATE TABLE sqliteX (value TEXT)"),
            ("index", "sqlite1", "CREATE INDEX sqlite1 ON relays (subject)"),
            ("view", "sqlitev", "CREATE VIEW sqlitev AS SELECT id FROM relays"),
            ("trigger", "sqlitet", "CREATE TRIGGER sqlitet AFTER INSERT ON relays "
             "BEGIN SELECT 1; END"),
            ("table", "SQLiteX", "CREATE TABLE SQLiteX (value TEXT)"),
        )
        for kind, name, statement in cases:
            with self.subTest(kind=kind, name=name):
                conn = self.connect(init=False)
                schema.init_v3(conn)
                conn.execute(statement)
                conn.commit()
                before = self.catalogue(conn)
                self.assertIn((kind, name), {(row[0], row[1]) for row in before})
                error = self.opening_error(conn)
                self.assertIsNotNone(error, "a lookalike user object must refuse")
                self.assertEqual(error.code, "E-SCHEMA-MISMATCH")
                self.assertIn("an extra %s %s" % (kind, name), error.cause)
                self.assertEqual(self.catalogue(conn), before)
                self.assertFalse(conn.in_transaction)

    def test_lookalike_only_file_refuses(self):
        # Breaks: init_v3 treats a lookalike-only file as empty, or counts 0 tables.
        conn = self.connect(init=False)
        conn.execute("CREATE TABLE sqliteX (value TEXT)")
        conn.commit()
        before = self.catalogue(conn)
        error = self.opening_error(conn)
        self.assertIsNotNone(error, "a nonempty lookalike-only file must refuse")
        self.assertEqual(error.code, "E-SCHEMA-MISMATCH")
        self.assertIn("1 table and no v3 version record", error.cause)
        self.assertEqual(self.catalogue(conn), before)
        self.assertEqual(conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
        ).fetchall(), [("sqliteX",)])
        self.assertFalse(conn.in_transaction)

    def test_sqlite_owned_objects_still_ignored(self):
        # Breaks: _SQLITE_OWNED loses SQLite's own sqlite_stat1 or sqlite_stat4 row, so ANALYZE reads as drift.
        for analysed in (False, True):
            with self.subTest(analysed=analysed):
                conn = self.connect(init=False)
                schema.init_v3(conn)
                if analysed:
                    conn.execute("ANALYZE")
                    conn.commit()
                    self.assertIsNotNone(conn.execute(
                        "SELECT name FROM sqlite_master WHERE name='sqlite_stat1'"
                    ).fetchone(), "ANALYZE must supply the SQLite-owned control")
                before = self.catalogue(conn)
                version = conn.execute("SELECT * FROM schema_version").fetchall()
                error = self.opening_error(conn)
                self.assertIsNone(error, str(error))
                self.assertEqual(self.catalogue(conn), before)
                self.assertEqual(conn.execute("SELECT * FROM schema_version").fetchall(),
                                 version)
                self.assertFalse(conn.in_transaction)

    def test_sqlite_owned_only_file_initializes(self):
        # Breaks: init_v3's emptiness check counts sqlite_sequence as a user object.
        conn = self.connect(init=False)
        conn.execute("CREATE TABLE counted (id INTEGER PRIMARY KEY AUTOINCREMENT, value TEXT)")
        conn.execute("INSERT INTO counted (value) VALUES ('one')")
        conn.execute("DROP TABLE counted")
        conn.commit()
        self.assertEqual([row[1] for row in self.catalogue(conn)], ["sqlite_sequence"])
        error = self.opening_error(conn)
        self.assertIsNone(error, "a file holding only SQLite's own objects must initialize")
        self.assertEqual(conn.execute("SELECT version FROM schema_version").fetchall(),
                         [(schema.SCHEMA_V3,)])
        names = {row[1] for row in self.catalogue(conn) if row[0] == "table"}
        for sql in schema._TABLES:
            table = re.search(r"CREATE TABLE IF NOT EXISTS (\w+) ", sql).group(1)
            self.assertIn(table, names)
        self.assertFalse(conn.in_transaction)

    def test_autoincrement_only_file_counts_one_table(self):
        # Breaks: the table count includes sqlite_sequence or the index.
        conn = self.connect(init=False)
        conn.execute("CREATE TABLE counted (id INTEGER PRIMARY KEY AUTOINCREMENT, value TEXT)")
        conn.execute("CREATE INDEX counted_value ON counted (value)")
        conn.execute("INSERT INTO counted (value) VALUES ('one')")
        conn.commit()
        before = self.catalogue(conn)
        self.assertEqual({row[1] for row in before},
                         {"counted", "counted_value", "sqlite_sequence"})
        error = self.opening_error(conn)
        self.assertIsNotNone(error, "a file with one user table and no version record must refuse")
        self.assertEqual(error.code, "E-SCHEMA-MISMATCH")
        self.assertIn("1 table and no v3 version record", error.cause)
        self.assertEqual(self.catalogue(conn), before)
        self.assertFalse(conn.in_transaction)


    def _reserved_catalogue_file(self, setup=(), *, initialize=True):
        from contextlib import closing

        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = os.path.join(folder.name, "store.db")
        with closing(sqlite3.connect(path)) as conn:
            if initialize:
                schema.init_v3(conn)
            for statement in setup:
                conn.execute(statement)
            conn.commit()
        return path

    def _reopen_catalogue_fixture(self, path, statement, params):
        from contextlib import closing

        with closing(sqlite3.connect(path)) as conn:
            conn.execute("PRAGMA writable_schema = ON")
            try:
                self.assertEqual(conn.execute(statement, params).rowcount, 1)
                conn.commit()
            finally:
                conn.execute("PRAGMA writable_schema = OFF")
        conn = sqlite3.connect(path)
        self.addCleanup(conn.close)
        return conn

    @staticmethod
    def _catalogue_with_pages(conn):
        return conn.execute(
            "SELECT type, name, tbl_name, rootpage, sql FROM sqlite_master "
            "ORDER BY type, name").fetchall()

    def test_internal_name_trigger_refused(self):
        # Breaks: a reserved-looking, inert object is skipped during comparison.
        path = self._reserved_catalogue_file()
        conn = self._reopen_catalogue_fixture(
            path, "INSERT INTO sqlite_master VALUES (?, ?, ?, ?, ?)",
            ("trigger", "sqlite_x", "projects", 0,
             "CREATE TRIGGER sqlite_x AFTER INSERT ON projects BEGIN SELECT 1; END"))
        before = self._catalogue_with_pages(conn)
        version = conn.execute("SELECT * FROM schema_version").fetchall()
        error = self.opening_error(conn)
        self.assertIsNotNone(error)
        self.assertEqual(error.code, "E-SCHEMA-MISMATCH")
        self.assertIn("an extra trigger sqlite_x", error.cause)
        self.assertEqual(self._catalogue_with_pages(conn), before)
        self.assertEqual(conn.execute("SELECT * FROM schema_version").fetchall(), version)
        self.assertFalse(conn.in_transaction)

    def test_internal_name_objects_refused(self):
        # Breaks: a partial row match hides a noncanonical catalogue object.
        rename = "UPDATE sqlite_master SET name=?, tbl_name=?, sql=? WHERE name=?"
        insert = "INSERT INTO sqlite_master VALUES (?, ?, ?, ?, ?)"
        cases = (
            (("CREATE TABLE y (a)",), rename,
             ("sqlite_future", "sqlite_future", "CREATE TABLE sqlite_future(a)", "y"),
             "an extra table sqlite_future"),
            ((), insert, ("view", "sqlite_v", "sqlite_v", 0,
                          "CREATE VIEW sqlite_v AS SELECT id FROM projects"),
             "an extra view sqlite_v"),
            (("CREATE TABLE x (tbl, idx, sampleno, sample)",), rename,
             ("sqlite_stat2", "sqlite_stat2", "CREATE TABLE sqlite_stat2(tbl,idx,sampleno,sample)", "x"),
             "an extra table sqlite_stat2"),
            ((), insert, ("trigger", "sqlite_stat1", "projects", 0,
                          "CREATE TRIGGER sqlite_stat1 AFTER INSERT ON projects BEGIN SELECT 1; END"),
             "an extra trigger sqlite_stat1"),
            (("ANALYZE",), "UPDATE sqlite_master SET sql=? WHERE name=?",
             ("CREATE TABLE sqlite_stat1(tbl,idx,stat,extra)", "sqlite_stat1"),
             "an extra table sqlite_stat1"),
            ((), "UPDATE sqlite_master SET tbl_name=? WHERE name=?",
             ("relays", "sqlite_autoindex_projects_1"),
             "a changed index sqlite_autoindex_projects_1"),
        )
        for setup, statement, params, cause in cases:
            with self.subTest(cause=cause):
                path = self._reserved_catalogue_file(setup)
                conn = self._reopen_catalogue_fixture(path, statement, params)
                before = self._catalogue_with_pages(conn)
                error = self.opening_error(conn)
                self.assertIsNotNone(error)
                self.assertEqual(error.code, "E-SCHEMA-MISMATCH")
                self.assertIn(cause, error.cause)
                self.assertEqual(self._catalogue_with_pages(conn), before)
                self.assertFalse(conn.in_transaction)

    def test_internal_only_file_refused(self):
        # Breaks: an unrecognized SQLite-like table makes a nonempty file look empty.
        path = self._reserved_catalogue_file(
            ("CREATE TABLE x (tbl, idx, sampleno, sample)",), initialize=False)
        conn = self._reopen_catalogue_fixture(
            path, "UPDATE sqlite_master SET name=?, tbl_name=?, sql=? WHERE name=?",
            ("sqlite_stat2", "sqlite_stat2", "CREATE TABLE sqlite_stat2(tbl,idx,sampleno,sample)", "x"))
        before = self._catalogue_with_pages(conn)
        error = self.opening_error(conn)
        self.assertIsNotNone(error)
        self.assertEqual(error.code, "E-SCHEMA-MISMATCH")
        self.assertIn("1 table and no v3 version record", error.cause)
        self.assertEqual(self._catalogue_with_pages(conn), before)
        self.assertNotIn("schema_version", {row[1] for row in before})
        self.assertFalse(conn.in_transaction)


class TestTask4Waiver(ClaimStore):
    """E5's seat-principal refusal over a real claim, not a fabricated claim row.

    No closed team, absent reviewer or multi-project reviewer selection is built.
    """

    def test_verification_rows_share_request_and_kind(self):
        message = re.escape('verification rows must share request, kind and reviewer')
        columns = ('claim_relay_id', 'artifact', 'kind', 'snapshot_handle',
                   'snapshot_request_relay_id', 'content_sha256', 'request_relay_id',
                   'reviewer_seat_id', 'created_at')

        def first_row(label, paths=None):
            _, claim = self.claim(paths=paths, bundle='gc20-' + label)
            rows = self.conn.execute('SELECT rowid, ' + ', '.join(columns) +
                                     ' FROM verification_requests WHERE claim_relay_id = ?',
                                     (claim.relay_id,)).fetchall()
            self.assertEqual(len(rows), 1)
            return rows[0][0], dict(zip(columns, rows[0][1:]))

        def insert(row):
            return ('INSERT INTO verification_requests (' + ', '.join(columns) +
                    ') VALUES (' + ', '.join('?' for _ in columns) + ')',
                    tuple(row[name] for name in columns))

        def second(row, **changes):
            return dict(row, artifact=row['artifact'] + '.second', **changes)

        def raw_statement(sql, parameters):
            self.conn.execute('SAVEPOINT gc20_case')
            try:
                self.conn.execute(sql, parameters)
            except sqlite3.IntegrityError:
                self.conn.execute('ROLLBACK TO gc20_case')
                raise
            finally:
                self.conn.execute('RELEASE gc20_case')
                self.assertFalse(self.conn.in_transaction)

        def refused(sql, parameters):
            with self.assertRaisesRegex(sqlite3.IntegrityError, message):
                raw_statement(sql, parameters)

        def admitted(sql, parameters):
            try:
                raw_statement(sql, parameters)
            except sqlite3.IntegrityError as error:
                self.fail('admitted row refused: %s' % error)

        # Admission control: a different artifact sharing all three columns is legal.
        _, row = first_row('same')
        extra = second(row)
        admitted(*insert(extra))
        self.assertEqual(self.conn.execute(
            'SELECT request_relay_id, kind, reviewer_seat_id FROM verification_requests'
            ' WHERE claim_relay_id = ? AND artifact = ?',
            (extra['claim_relay_id'], extra['artifact'])).fetchone(),
            (row['request_relay_id'], row['kind'], row['reviewer_seat_id']))

        # GC-20a: this is the first refusal, and the predicted base AssertionError.
        _, row = first_row('request')
        _, other = first_row('request-other')
        refused(*insert(second(row, request_relay_id=other['request_relay_id'])))

        # GC-20b: the nullable pair changes together, so E2's CHECK admits its shape.
        _, row = first_row('null')
        refused(*insert(second(row, request_relay_id=None, reviewer_seat_id=None)))

        # GC-20c and GC-20d each differ in one non-NULL column only.
        _, row = first_row('kind')
        refused(*insert(second(row, kind='design')))
        _, row = first_row('reviewer')
        refused(*insert(second(row, reviewer_seat_id='seat-reviewer-2')))

        # GC-20e: the UPDATE trigger must guard one of two rows in place.
        rowid, row = first_row('update')
        admitted(*insert(second(row)))
        _, other = first_row('update-other')
        refused('UPDATE verification_requests SET request_relay_id = ? WHERE rowid = ?',
                (other['request_relay_id'], rowid))

        # GC-20f: moving a distinct artifact into a claim must check its new peers.
        _, row = first_row('move-target')
        rowid, other = first_row('move-source', paths=(self.design,))
        self.assertNotEqual(other['artifact'], row['artifact'])
        refused('UPDATE verification_requests SET claim_relay_id = ? WHERE rowid = ?',
                (row['claim_relay_id'], rowid))

        # GC-20g: a one-row claim must not compare the new row with its own old row.
        rowid, row = first_row('single-update')
        _, other = first_row('single-update-other')
        admitted('UPDATE verification_requests SET request_relay_id = ?, reviewer_seat_id = ?'
                 ' WHERE rowid = ?',
                 (other['request_relay_id'], 'seat-reviewer-2', rowid))
        self.assertEqual(self.conn.execute(
            'SELECT request_relay_id, kind, reviewer_seat_id FROM verification_requests'
            ' WHERE rowid = ?', (rowid,)).fetchone(),
            (other['request_relay_id'], row['kind'], 'seat-reviewer-2'))

    def test_waiver_principal_is_operator_only(self):
        # WP-M1: restoring the seat arc would let this row waive verification.
        _, claim = self.claim()
        self.conn.execute('SAVEPOINT seat_waiver')
        accepted = False
        try:
            self.conn.execute('INSERT INTO waivers (claim_relay_id, kind, by_special, words, created_at, after_handle)'
                              " VALUES (?, 'plan', 'seat', 'seat waiver', ?, 0)",
                              (claim.relay_id, self.clock))
            accepted = True
        except sqlite3.Error:
            pass
        finally:
            self.conn.execute('ROLLBACK TO seat_waiver')
            self.conn.execute('RELEASE seat_waiver')
        self.assertFalse(accepted, 'a seat principal must not be stored as a waiver')
        self.assertEqual(claims.verification_state(self.conn, claim.relay_id), 'pending')
        claims.waive(self.conn, claim.relay_id, 'plan', 'operator', 'operator waiver', self.clock, surface='page')
        self.assertEqual(claims.verification_state(self.conn, claim.relay_id), 'waived')


class TestShape(Store):
    def test_foreign_edges_ref_fixed(self):
        conn = self.connect()
        self.relay(conn, "reply", 1)
        row = ("reply", "ref", 2, "elsewhere", "remote-id", 7, "#7@remote")
        conn.execute("INSERT INTO foreign_edges VALUES (?, ?, ?, ?, ?, ?, ?)", row)
        self.refused(conn, "UPDATE foreign_edges SET target_handle=8")
        self.refused(conn, "DELETE FROM foreign_edges")
        self.refused(conn, "INSERT INTO foreign_edges VALUES (?, ?, ?, ?, ?, ?, ?)",
                     ("reply", "unknown", 3, *row[3:]))
        self.assertEqual(conn.execute("SELECT * FROM foreign_edges").fetchall(), [row])

    def test_foreign_edges_fixed(self):
        conn = self.connect()
        self.relay(conn, "reply", 1)
        row = ("reply", "parent", 1, "elsewhere", "remote-id", 7, "#7@remote")
        conn.execute("INSERT INTO foreign_edges VALUES (?, ?, ?, ?, ?, ?, ?)", row)
        self.refused(conn, "UPDATE foreign_edges SET target_handle=8")
        self.refused(conn, "DELETE FROM foreign_edges")
        self.assertEqual(conn.execute("SELECT * FROM foreign_edges").fetchall(), [row])
        self.assertEqual({name for (name,) in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name='foreign_edges'")},
            {"foreign_edges_no_update", "foreign_edges_no_delete"})
        self.assertEqual(conn.execute("PRAGMA foreign_key_list(foreign_edges)").fetchall(),
                         [(0, 0, "relays", "relay_id", "id", "NO ACTION", "NO ACTION", "NONE")])

    def test_tables_are_strict(self):
        conn = self.connect()
        rows = conn.execute(TABLES_QUERY).fetchall()
        self.assertEqual({name for name, _ in rows}, TABLES)
        for name, sql in rows:
            with self.subTest(table=name):
                self.assertTrue(sql.rstrip().endswith("STRICT"), sql)
                strict = conn.execute(
                    "SELECT strict FROM pragma_table_list WHERE name = ?",
                    (name,)).fetchone()
                self.assertEqual(strict, (1,))

    def test_tables_query_keeps_sqlite_lookalikes(self):
        conn = self.connect()
        conn.execute("CREATE TABLE sqliteX (a INTEGER) STRICT")
        self.assertIn("sqliteX", {name for name, _ in conn.execute(TABLES_QUERY)})

    def test_no_column_is_untyped(self):
        conn = self.connect()
        for table in TABLES:
            for _, column, kind, *_ in conn.execute(
                    "SELECT * FROM pragma_table_info(?)", (table,)):
                with self.subTest(column="%s.%s" % (table, column)):
                    self.assertIn(kind, {"INTEGER", "TEXT", "BLOB", "REAL"})

    def test_wrong_type_refused(self):
        conn = self.connect()
        sql = ("INSERT INTO refusals (project_id, seat_id, code, line, at, draft_sha256)"
               f" VALUES ('{test_submit.PROJECT}', 's-a', 'E-HEADER-GRAMMAR', ?, 1, ?)")
        self.refused(conn, sql, ("line three", SHA))
        conn.execute(sql, (3, SHA))  # positive control
        self.assertEqual(conn.execute("SELECT line FROM refusals").fetchone(), (3,))
        self.refused(conn, "INSERT INTO relays (id, handle, project_id, kind, needs, subject,"
                           " sender_seat_id, created_at, body_sha256, body_bytes, header_bytes)"
                           f" VALUES ('r9', 'x', '{test_submit.PROJECT}', 'SITREP', 'none', 's', 'a.planner', 9, ?, 0, 1)",
                     (SHA,))

    def test_indexes_present(self):
        conn = self.connect()
        for table, wanted in INDEXES.items():
            with self.subTest(table=table):
                found = set()
                for (name,) in conn.execute(
                        "SELECT name FROM pragma_index_list(?)", (table,)).fetchall():
                    found.add(tuple(row[0] for row in conn.execute(
                        "SELECT name FROM pragma_index_info(?) ORDER BY seqno", (name,))))
                self.assertLessEqual(wanted, found)
        named = {re.search(r"EXISTS (\w+) ON", sql).group(1) for sql in schema._INDEXES}
        stored = {name for (name,) in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index' AND name NOT LIKE 'sqlite_%'")}
        self.assertEqual(stored, named)
        self.assertEqual(len(named), 37)


class TestChecks(Store):
    def test_snapshots_table_shape(self):
        conn = self.connect()
        self.assertIn("snapshots", {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")})
        self.assertEqual({r[1] for r in conn.execute("PRAGMA table_info(snapshots)")}, {"id", "handle", "relay_id", "edge_id", "artifact", "content_sha256", "bytes_len", "has_bytes", "locked_by", "locked_at", "approval_id"})
        self.assertEqual(conn.execute("SELECT strict FROM pragma_table_list WHERE name='snapshots'").fetchone(), (1,))
        self.relay(conn, "r1", 1)
        self.relay(conn, "r2", 2)
        conn.execute("INSERT INTO edges (id, from_relay_id, ordinal, kind, target_type, spelling,"
                     " target_path, digest_at_submit) VALUES ('e1', 'r1', 1, 'ref', 'path', 's',"
                     " '/p', ?)", (SHA,))
        conn.execute("INSERT INTO edges (id, from_relay_id, ordinal, kind, target_type, spelling,"
                     " target_path, digest_at_submit) VALUES ('e2', 'r1', 2, 'ref', 'path', 's',"
                     " '/q', ?)", (SHA,))
        row = ("INSERT INTO snapshots (id, handle, relay_id, edge_id, artifact, content_sha256,"
               " bytes_len, has_bytes, locked_by, locked_at) VALUES (?, ?, 'r1', ?, '/p', ?, ?, ?,"
               " ?, ?)")
        conn.execute(row, ("s1", 1, "e1", SHA, 3, 1, None, None))
        conn.execute("UPDATE snapshots SET locked_by = 'r2', locked_at = 5 WHERE id = 's1'")
        for name, values in (("handle taken", ("s2", 1, "e2", SHA, 3, 1, None, None)),
                             ("edge taken", ("s2", 2, "e1", SHA, 3, 1, None, None)),
                             ("handle zero", ("s2", 0, "e2", SHA, 3, 1, None, None)),
                             ("bad digest", ("s2", 2, "e2", "b" * 40, 3, 1, None, None)),
                             ("negative length", ("s2", 2, "e2", SHA, -1, 1, None, None)),
                             ("has_bytes 2", ("s2", 2, "e2", SHA, 3, 2, None, None)),
                             ("lock without time", ("s2", 2, "e2", SHA, 3, 1, "r2", None)),
                             ("time without lock", ("s2", 2, "e2", SHA, 3, 1, None, 5)),
                             ("unknown lock relay", ("s2", 2, "e2", SHA, 3, 1, "nope", 5))):
            with self.subTest(name):
                self.refused(conn, row, values)
        conn.execute(row, ("s2", 2, "e2", SHA, 3, 0, "r2", 5))  # positive control


    def test_enum_checks_equal_the_registry(self):
        conn = self.connect()
        cases = (
            ("relays.kind", header.KINDS | {"BOOT"}),
            ("relays.needs", header.NEEDS),
            ("findings.severity", header.SEVERITIES),
            ("findings.status", {"open", "fixed", "fix-accepted", "withdrawn"}),
            ("finding_events.transition", {"raised", "fixes"} | header.RESOLUTIONS),
            ("recipients.role", {"to", "cc"}),
            ("edges.kind", {"parent", "ref"}),
            ("edges.target_type", {"relay", "git", "path"}),
            ("token_counts.source", {"host-log", "host-reported"}),
        )
        for column, wanted in cases:
            with self.subTest(column=column):
                self.assertEqual(check_values(conn, column), set(wanted))

    def test_kind_and_needs_rows(self):
        conn = self.connect()
        for handle, kind in enumerate(sorted(header.KINDS), start=1):
            verdict = sorted(header.VERDICTS[kind])[0] if kind in header.VERDICTS else None
            self.relay(conn, "k%d" % handle, handle, kind=kind, verdict=verdict)
        self.relay(conn, "boot", 100, kind="BOOT", sender="system")
        self.refused(conn, "UPDATE relays SET kind = 'NOTE' WHERE id = 'k1'")
        self.refused(conn, "UPDATE relays SET needs = NULL WHERE id = 'k1'")
        self.refused(conn, "UPDATE relays SET needs = 'maybe' WHERE id = 'k1'")

    def test_boot_only_from_system(self):
        conn = self.connect()
        self.relay(conn, "b1", 1, kind="BOOT", sender="system")
        with self.assertRaises(sqlite3.IntegrityError):
            self.relay(conn, "b2", 2, kind="BOOT", sender="s-a")

    def test_verdict_tied_to_kind(self):
        conn = self.connect()
        self.relay(conn, "m1", 1, kind="MERGE-GATE", verdict="merge-ready", needs="act")
        self.relay(conn, "d1", 2, kind="DESIGN-REVIEW", verdict="approve", needs="act")
        for rid, handle, kind, verdict in (("x1", 3, "SITREP", "approve"),
                                           ("x2", 4, "MERGE-GATE", "approve"),
                                           ("x3", 5, "LIVE-VERIFY", "merge-ready")):
            with self.subTest(kind=kind, verdict=verdict):
                with self.assertRaises(sqlite3.IntegrityError):
                    self.relay(conn, rid, handle, kind=kind, verdict=verdict)

    def test_same_millisecond_refused(self):
        conn = self.connect()
        self.relay(conn, "r1", 1, created=50)
        with self.assertRaises(sqlite3.IntegrityError):
            self.relay(conn, "r2", 2, created=50)
        self.relay(conn, "r3", 3, created=50, project=test_submit.PROJECT_Q)  # another project may share it

    def test_handle_immutable(self):
        conn = self.connect()
        self.relay(conn, "r1", 1)
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("UPDATE relays SET handle = 2 WHERE id = 'r1'")
        conn.execute("UPDATE relays SET subject = 't' WHERE id = 'r1'")  # other columns change

    def test_digest_columns_are_hex(self):
        conn = self.connect()
        for bad in ("a" * 63, "A" * 64, "g" * 64):
            with self.subTest(bad=bad):
                with self.assertRaises(sqlite3.IntegrityError):
                    self.relay(conn, "r-" + bad[:3], 1, body_sha=bad)
        self.refused(conn, "INSERT INTO refusals (code, at, draft_sha256) VALUES ('E-X', 1, 'z')")
        self.refused(conn, "INSERT INTO git_states (id, repository_id, head_commit, dirty_paths,"
                           " porcelain_sha256, measured_at) VALUES ('g', 'r', NULL, 0, 'z', 1)")

    def test_submit_columns(self):  # Task 4 rulings
        conn = self.connect()
        for bad in (None, "a" * 63, "A" * 64):
            with self.subTest(meta=bad):
                with self.assertRaises(sqlite3.IntegrityError):
                    self.relay(conn, "m-%s" % bad, 1, meta_sha=bad)
        state = ("INSERT INTO git_states (id, repository_id, head_commit, dirty_paths,"
                 " porcelain_sha256, measured_at) VALUES (?, 'repo-1', ?, ?, ?, 1)")
        conn.execute(state, ("g1", None, 0, SHA))          # an unborn branch has no head
        conn.execute(state, ("g2", "c" * 40, 3, SHA))
        conn.execute(state, ("g3", "c" * 64, 0, SHA))
        for name, head, dirty in (("g4", "c" * 39, 0), ("g5", "C" * 40, 0), ("g6", "c" * 40, -1),
                                  ("g7", "c" * 40, "[]")):
            with self.subTest(state=name):
                self.refused(conn, state, (name, head, dirty, SHA))
        self.relay(conn, "r1", 1)
        edge = ("INSERT INTO edges (id, from_relay_id, ordinal, kind, target_type, spelling,"
                " target_relay_id, target_repository_name, target_repository_id, target_commit,"
                " target_path, digest_at_submit) VALUES (?1, 'r1', ?2, 'ref', ?3, 's', NULL,"
                " (SELECT name FROM repositories WHERE id = ?4), ?4, ?5, '/p', ?6)")
        conn.execute(edge, ("e1", 1, "git", "repo-1", "c" * 40, "b" * 40))   # a Git blob id
        conn.execute(edge, ("e2", 2, "git", "repo-1", "c" * 40, "b" * 64))
        conn.execute(edge, ("e3", 3, "path", None, None, SHA))
        self.refused(conn, edge, ("e4", 4, "path", None, None, "b" * 40))  # a file: sha256 only
        self.refused(conn, edge, ("e5", 5, "git", "repo-1", "c" * 40, "B" * 40))

    def test_foreign_keys(self):
        conn = self.connect()
        self.refused(conn, "INSERT INTO bodies (relay_id, body) VALUES ('nope', x'00')")
        self.relay(conn, "r1", 1)
        conn.execute("INSERT INTO bodies (relay_id, body) VALUES ('r1', x'00')")
        self.refused(conn, "INSERT INTO recipients (relay_id, seat_id, role) VALUES ('nope', 's', 'to')")
        self.refused(conn, "INSERT INTO edges (id, from_relay_id, ordinal, kind, target_type,"
                           " spelling, target_relay_id) VALUES ('e', 'nope', 0, 'ref', 'relay', '#1', 'r1')")

    def test_recipient_and_edge_rows(self):
        conn = self.connect()
        self.relay(conn, "r1", 1)
        conn.execute("INSERT INTO recipients (relay_id, seat_id, role) VALUES ('r1', 's-a', 'to')")
        self.refused(conn, "INSERT INTO recipients (relay_id, seat_id, role) VALUES ('r1', 's-b', 'bcc')")
        edge = ("INSERT INTO edges (id, from_relay_id, ordinal, kind, target_type, spelling,"
                " target_relay_id, target_repository_name, target_repository_id, target_commit,"
                " target_path) VALUES (?1, 'r1', ?2, ?3, ?4, 's', ?5,"
                " (SELECT name FROM repositories WHERE id = ?6), ?6, ?7, ?8)")
        conn.execute(edge, ("e1", 0, "ref", "relay", "r1", None, None, None))
        conn.execute(edge, ("e2", 1, "ref", "git", None, "repo-1", "c" * 40, "a.md"))
        conn.execute(edge, ("e3", 2, "ref", "path", None, None, None, "~/x"))
        for args in (("e4", 3, "link", "relay", "r1", None, None, None),     # edge kind
                     ("e5", 4, "ref", "relay", None, None, None, None),       # relay without target
                     ("e6", 5, "ref", "git", None, "repo-1", None, "a.md"),   # git without commit
                     ("e7", 6, "ref", "path", None, None, None, None),        # path without path
                     ("e8", 7, "ref", "path", "r1", None, None, "~/x")):      # path with a relay
            with self.subTest(edge=args[0]):
                self.refused(conn, edge, args)

    def test_findings_rows(self):
        conn = self.connect()
        self.relay(conn, "r1", 1, kind="REVIEW", verdict="must-revise", needs="act")
        finding = ("INSERT INTO findings (id, handle, project_id, raised_in, raiser_seat_id,"
                   f" severity, summary, status) VALUES (?, ?, '{test_submit.PROJECT}', 'r1', 's-a', ?, ?, ?)")
        conn.execute(finding, ("f1", 1, "blocking", "x" * 200, "withdrawn"))
        for args in (("f2", 2, "minor", "s", "open"), ("f3", 3, "advisory", "x" * 201, "open"),
                     ("f4", 4, "advisory", "s", "fix-refused")):
            with self.subTest(finding=args[0]):
                self.refused(conn, finding, args)
        event = ("INSERT INTO finding_events (finding_id, relay_id, transition, from_status,"
                 " to_status, at) VALUES ('f1', 'r1', ?, ?, ?, 1)")
        conn.execute(event, ("withdrawn", "open", "withdrawn"))
        for args in (("closed", "open", "withdrawn"), ("withdrawn", "shut", "withdrawn"),
                     ("withdrawn", "open", "gone")):
            with self.subTest(event=args):
                self.refused(conn, event, args)
        self.refused(conn, "INSERT INTO token_counts (seat_id, source, input, output,"
                           " cache_read, cache_write, copied_at) VALUES ('s', 'guess', 1, 1, 1, 1, 1)")


class TestVersioning(Store):
    def test_init_idempotent(self):
        conn = self.connect()
        before = self.objects(conn)
        schema.init_v3(conn)
        self.assertEqual(self.objects(conn), before)
        self.assertEqual(conn.execute("SELECT version, ddl_sha256 FROM schema_version").fetchall(),
                         [(schema.SCHEMA_V3, schema.ddl_digest())])

    def test_foreign_store_refused(self):
        conn = self.connect(init=False)
        conn.execute("CREATE TABLE relays (path TEXT)")  # a 2.9.7 ledger also has a relays table
        before = self.objects(conn)
        with self.assertRaises(errors.EngineError) as caught:
            schema.init_v3(conn)
        self.assertEqual(caught.exception.code, "E-SCHEMA-MISMATCH")
        self.assertIn("1 table", caught.exception.cause)
        self.assertEqual(self.objects(conn), before)  # nothing written

    def test_drifted_or_other_version_refused(self):
        for column, value, phrase in (("ddl_sha256", "b" * 64, "other table definitions"),
                                      ("version", "4", "version 4")):
            with self.subTest(column=column):
                conn = self.connect()
                conn.execute("UPDATE schema_version SET %s = ?" % column, (value,))
                conn.commit()
                before = self.objects(conn)
                with self.assertRaises(errors.EngineError) as caught:
                    schema.init_v3(conn)
                self.assertEqual(caught.exception.code, "E-SCHEMA-MISMATCH")
                self.assertIn(phrase, caught.exception.cause)
                self.assertEqual(self.objects(conn), before)

    def test_changed_definitions_refused(self):  # A13
        changes = (
            ("CREATE TABLE extra (x INTEGER) STRICT", "an extra table extra"),
            ("ALTER TABLE bodies ADD COLUMN note TEXT", "a changed table bodies"),
            ("DROP INDEX findings_bundle_status", "no index findings_bundle_status"),
            ("DROP TRIGGER relays_handle_fixed", "no trigger relays_handle_fixed"),
        )
        for statement, phrase in changes:
            with self.subTest(statement=statement):
                conn = self.connect()
                conn.execute(statement)
                conn.commit()
                before = self.objects(conn)
                with self.assertRaises(errors.EngineError) as caught:
                    schema.init_v3(conn)
                self.assertEqual(caught.exception.code, "E-SCHEMA-MISMATCH")
                self.assertIn(phrase, caught.exception.cause)
                self.assertEqual(self.objects(conn), before)  # nothing written
        conn = self.connect()
        schema.init_v3(conn)  # positive control: an unchanged store opens

    def test_init_atomic(self):
        conn = self.connect(init=False)
        broken = schema._INDEXES + ("CREATE INDEX IF NOT EXISTS broken ON no_such_table (x)",)
        with mock.patch.object(schema, "_INDEXES", broken):
            with self.assertRaises(sqlite3.OperationalError):
                schema.init_v3(conn)
        self.assertEqual(self.objects(conn), [])
        schema.init_v3(conn)  # positive control: a clean run then creates everything
        self.assertEqual({name for kind, name, _ in self.objects(conn) if kind == "table"}, TABLES)

    def test_file_store_persists_version(self):
        with tempfile.TemporaryDirectory() as name:
            path = os.path.join(name, "store")
            with sqlite3.connect(path) as conn:
                schema.init_v3(conn)
            conn.close()
            reopened = sqlite3.connect(path)
            self.addCleanup(reopened.close)
            schema.init_v3(reopened)  # a matching store opens without change
            self.assertEqual(reopened.execute("SELECT version FROM schema_version").fetchone(),
                             (schema.SCHEMA_V3,))


class TestSqlVersion(unittest.TestCase):
    def test_old_sqlite_refused(self):
        with self.assertRaises(errors.EngineError) as caught:
            schema.require_sqlite((999, 0, 0))
        self.assertEqual(caught.exception.code, "E-SQL-VERSION")
        self.assertIn("999.0.0", caught.exception.cause)
        self.assertNotIn("3.37.0", caught.exception.remedy)  # the remedy names no fixed number
        schema.require_sqlite()
        for version, accepted in (((3, 37, 0), True), ((3, 36, 99), False), ((3, 36, 9), False)):
            with self.subTest(version=version):
                with mock.patch.object(schema.sqlite3, "sqlite_version_info", version):
                    if accepted:
                        schema.require_sqlite()
                    else:
                        with self.assertRaises(errors.EngineError):
                            schema.require_sqlite()

    def test_init_checks_the_version(self):
        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        with mock.patch.object(schema.sqlite3, "sqlite_version_info", (3, 36, 0)):
            with self.assertRaises(errors.EngineError):
                schema.init_v3(conn)



# J3 with amendment J-A1, transcribed from the frozen copy
# designs/DD-v3-platform-20261104-jl-a1.md, sha256
# 6e2022761164a7b3d8f2df3653a35fe58bdae11d4d42930dbc979735ad2e5dcd (never read at test time:
# the sprint tree is untracked and absent from worktrees).
PLATFORM_COLUMNS = {
    "projects": ["id", "name", "created_at", "top_seat_id"],
    "repositories": ["id", "project_id", "name"],
    "repository_checkouts": ["repository_id", "path", "last_seen_at", "checkout_id", "route_created_at", "ended_at"],
    "team_instances": ["id", "project_id", "name", "level", "parent_instance_id", "opened_at",
                       "opened_by", "closed_at"],
    "seats": ["id", "team_instance_id", "role", "state"],
    "seat_occupants": ["id", "seat_id", "key_id", "key_verifier", "issued_at", "ended_at"],
    "seat_sessions": ["id", "seat_id", "occupant_id", "host", "host_session_id", "generation",
                      "signed_in_at", "last_seen_at", "ended_at",
                      "doorbell_state", "doorbell_reason", "doorbell_at"],
    "mutation_receipts": ["principal_kind", "principal_id", "operation", "operation_key",
                          "request_digest", "result", "committed_at"],
}
# Exclusive arcs (v3-engine/SITREP-pair-planner-20261104-074637.md Q1): column prefix, specials.
ARCS = {"relays": ("sender_", {"operator", "system"}), "recipients": ("", {"operator"}),
        "refusals": ("", {"operator", "system"}), "bundles": ("opened_by_", {"operator", "system"})}


class TestDeliverySchema(Store):
    def test_doorbell_columns_checks(self):
        conn = self.connect()
        conn.execute(
            "INSERT INTO seat_sessions (id, seat_id, occupant_id, host, host_session_id,"
            " generation, signed_in_at, last_seen_at) VALUES ('s', 's-a', 'o1', 'codex', 'h', 1, 1, 1)")
        update = "UPDATE seat_sessions SET doorbell_state=?, doorbell_reason=?, doorbell_at=? WHERE id='s'"
        valid = [(None, None, None), ('armed', None, 0), ('armed', 'backlog', 1),
                 ('unavailable', 'monitor-tool', 1)]
        valid.extend(('off', reason, 2) for reason in (
            'window-gone', 'stood-down', 'project-closed', 'replaced',
            'version-refused', 'session-not-current', 'new-conversation'))
        for triple in valid:
            with self.subTest(valid=triple):
                conn.execute(update, triple).close()
                self.assertEqual(conn.execute(
                    "SELECT doorbell_state, doorbell_reason, doorbell_at FROM seat_sessions WHERE id='s'"
                ).fetchone(), triple)
        for triple in ((None, 'backlog', None), (None, None, 1),
                       ('armed', None, None), ('armed', None, -1), ('armed', 'monitor-tool', 1),
                       ('unavailable', None, 1), ('unavailable', 'backlog', 1),
                       ('off', None, 1), ('off', 'backlog', 1), ('unknown', None, 1)):
            with self.subTest(invalid=triple):
                self.refused(conn, update, triple)
        self.relay(conn, 'r', 1)
        recipient = ("INSERT INTO recipients (relay_id, seat_id, role, delivered_generation)"
                     " VALUES ('r','s-b','to',?)")
        self.refused(conn, recipient, (0,))
        conn.execute(recipient, (1,)).close()

    def test_pre_delivery_store_refused(self):
        old_tables = tuple(
            re.sub(r"^    doorbell_state[\s\S]*?(?=^    UNIQUE \(seat_id, generation\),)", "",
                   sql, flags=re.M) if "CREATE TABLE IF NOT EXISTS seat_sessions " in sql else
            re.sub(r"^    delivered_generation[^\n]*\n", "", sql, flags=re.M)
            if "CREATE TABLE IF NOT EXISTS recipients " in sql else sql
            for sql in schema._TABLES)
        conn = self.connect(init=False)
        with mock.patch.object(schema, "_TABLES", old_tables):
            schema.init_v3(conn)
        for table, fields in (('seat_sessions', {'doorbell_state', 'doorbell_reason', 'doorbell_at'}),
                              ('recipients', {'delivered_generation'})):
            with self.subTest(table=table):
                columns = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
                self.assertTrue(columns.isdisjoint(fields))
        before = self.objects(conn)
        digest, = conn.execute("SELECT ddl_sha256 FROM schema_version").fetchone()
        with self.assertRaises(errors.EngineError) as caught:
            schema.init_v3(conn)
        self.assertEqual(caught.exception.code, "E-SCHEMA-MISMATCH")
        self.assertNotEqual(schema.ddl_digest(), digest, caught.exception.params["found"])
        self.assertEqual(caught.exception.params["found"],
                         f"v3 schema version {schema.SCHEMA_V3} with other table definitions")
        self.assertEqual((self.objects(conn), conn.execute(
            "SELECT ddl_sha256 FROM schema_version").fetchone()), (before, (digest,)))


class TestPlatform(Store):
    def test_platform_tables_match_spec(self):
        conn = self.connect()
        for table, columns in PLATFORM_COLUMNS.items():
            with self.subTest(table=table):
                self.assertEqual([row[1] for row in conn.execute(
                    "SELECT * FROM pragma_table_info(?)", (table,))], columns)

    def test_seat_sessions_ja1(self):
        conn = self.connect()
        conn.execute("INSERT INTO seat_occupants (id, seat_id, key_id, key_verifier, issued_at)"
                     " VALUES ('o2', 's-b', 'k2', ?, 1)", (SHA,))
        row = ("INSERT INTO seat_sessions (id, seat_id, occupant_id, host, host_session_id,"
               " generation, signed_in_at, last_seen_at, ended_at) VALUES (?, ?, ?, ?, 'h', ?, 1, 1,"
               " ?)")
        conn.execute(row, ("x1", "s-a", "o1", "claude-code", 1, None))
        for name, values in (("second open session", ("x2", "s-a", "o1", "codex", 2, None)),
                             ("generation reused", ("x2", "s-a", "o1", "codex", 1, 5)),
                             ("generation zero", ("x2", "s-a", "o1", "codex", 0, 5)),
                             ("unknown host", ("x2", "s-a", "o1", "vim", 2, 5)),
                             ("another seat's occupant", ("x2", "s-a", "o2", "codex", 2, 5)),
                             ("generation as text", ("x2", "s-a", "o1", "codex", "two", 5))):
            with self.subTest(name):
                self.refused(conn, row, values)
        conn.execute("UPDATE seat_sessions SET ended_at = 2 WHERE id = 'x1'")
        for host, generation in (("codex", 2), ("frank", 3)):  # positive control
            conn.execute("UPDATE seat_sessions SET ended_at = 9 WHERE ended_at IS NULL")
            conn.execute(row, ("x%d" % generation, "s-a", "o1", host, generation, None))
        conn.execute(row, ("y1", "s-b", "o2", "other", 1, None))  # generations are per seat

    def test_record_session_refuses_second_open_seat_for_host_session(self):
        conn = self.connect()
        conn.execute("UPDATE seats SET state = 'occupied' WHERE id = 's-b'")
        conn.execute("INSERT INTO seat_occupants (id, seat_id, key_id, key_verifier, issued_at)"
                     " VALUES ('o2', 's-b', 'k2', ?, 1)", (SHA,))
        first = queries.record_session_step(conn, "shared-session", "codex", "s-a", 10)
        conn.commit()

        conn.execute("BEGIN")
        try:
            with self.assertRaises(sqlite3.IntegrityError):
                queries.record_session_step(conn, "shared-session", "codex", "s-b", 20)
        finally:
            conn.rollback()

        conn.execute("UPDATE seat_sessions SET ended_at = 20 WHERE id = ?", (first,))
        second = queries.record_session_step(conn, "shared-session", "codex", "s-b", 30)
        conn.commit()
        self.assertEqual(conn.execute(
            "SELECT id, seat_id, ended_at FROM seat_sessions"
            " WHERE host = 'codex' AND host_session_id = 'shared-session' ORDER BY signed_in_at"
        ).fetchall(), [(first, "s-a", 20), (second, "s-b", None)])

    def test_platform_invariants(self):
        conn = self.connect()
        cases = (
            ("project name taken", "INSERT INTO projects (id, name, created_at) VALUES ('p3', 'p',"
             " 1)"),
            ("repository name taken in its project",
             f"INSERT INTO repositories (id, project_id, name) VALUES ('r2', '{test_submit.PROJECT}', 'bivpak')"),
            ("open team name taken", "INSERT INTO team_instances (id, project_id, name, level,"
             f" opened_at, opened_by) VALUES ('t2', '{test_submit.PROJECT}', 'v3-engine', 'pair', 1, 'operator')"),
            ("unknown level", "INSERT INTO team_instances (id, project_id, name, level, opened_at,"
             f" opened_by) VALUES ('t2', '{test_submit.PROJECT}', 'new', 'squad', 1, 'operator')"),
            ("parent in another project", "INSERT INTO team_instances (id, project_id, name,"
             f" level, parent_instance_id, opened_at, opened_by) VALUES ('t2', '{test_submit.PROJECT_Q}', 'new', 'pair',"
             " 't1', 1, 'operator')"),
            ("seat role taken", "INSERT INTO seats (id, team_instance_id, role, state) VALUES"
             " ('s-z', 't1', 'planner', 'vacant')"),
            ("unknown seat state", "INSERT INTO seats (id, team_instance_id, role, state) VALUES"
             " ('s-z', 't1', 'reviewer', 'gone')"),
            ("second open occupant", "INSERT INTO seat_occupants (id, seat_id, key_id,"
             " key_verifier, issued_at) VALUES ('o9', 's-a', 'k9', 'v', 1)"),
            ("checkout of an unknown repository", "INSERT INTO repository_checkouts"
             " (repository_id, path, last_seen_at, checkout_id, route_created_at)"
             " VALUES ('nope', '/x', 1, 'checkout-unknown', 1)"),
        )
        for name, sql in cases:
            with self.subTest(name):
                self.refused(conn, sql)
        # positive controls: same names elsewhere, a closed team's name reused, a sub-team
        conn.execute(f"INSERT INTO repositories (id, project_id, name) VALUES ('r2', '{test_submit.PROJECT_Q}', 'bivpak')")
        conn.execute("UPDATE team_instances SET closed_at = 5 WHERE id = 't1'")
        conn.execute("INSERT INTO team_instances (id, project_id, name, level, parent_instance_id,"
                     f" opened_at, opened_by) VALUES ('t2', '{test_submit.PROJECT}', 'v3-engine', 'pair', 't1', 6,"
                     " 'operator')")
        conn.execute("INSERT INTO seats (id, team_instance_id, role, state) VALUES"
                     " ('s-z', 't2', 'planner', 'vacant')")
        conn.execute("UPDATE seat_occupants SET ended_at = 2 WHERE id = 'o1'")
        conn.execute("INSERT INTO seat_occupants (id, seat_id, key_id, key_verifier, issued_at)"
                     " VALUES ('o9', 's-a', 'k9', 'v', 3)")

    def arc_insert(self, conn, table, seat, special):
        prefix = ARCS[table][0]
        if table == "relays":
            self.relay(conn, "r-arc", 9, sender=seat, special=special)
        elif table == "recipients":
            self.relay(conn, "r-to", 8)
            conn.execute("INSERT INTO recipients (relay_id, seat_id, special, role) VALUES"
                         " ('r-to', ?, ?, 'to')", (seat, special))
        elif table == "refusals":
            conn.execute("INSERT INTO refusals (project_id, seat_id, special, code, at,"
                         f" draft_sha256) VALUES ('{test_submit.PROJECT}', ?, ?, 'E-HEADER-GRAMMAR', 1, ?)",
                         (seat, special, SHA))
        else:
            conn.execute("INSERT INTO bundles (id, project_id, name, %sseat_id, %sspecial) VALUES"
                         f" ('b-arc', '{test_submit.PROJECT}', 'arc', ?, ?)" % (prefix, prefix), (seat, special))

    def test_party_arcs(self):
        for table, (_, allowed) in ARCS.items():
            for seat, special, admitted in (
                    [("s-a", None, True), ("s-a", "operator", False), (None, None, False),
                     ("nope", None, False)]
                    + [(None, name, name in allowed) for name in ("operator", "system", "x")]):
                with self.subTest(table=table, seat=seat, special=special):
                    conn = self.connect()
                    if admitted:
                        self.arc_insert(conn, table, seat, special)
                    else:
                        with self.assertRaises(sqlite3.IntegrityError):
                            self.arc_insert(conn, table, seat, special)

    def test_seat_only_columns(self):
        conn = self.connect()
        for sql in ("INSERT INTO seat_activity (seat_id, last_request_at) VALUES (?, 1)",
                    "INSERT INTO token_counts (seat_id, source, input, output, cache_read,"
                    " cache_write, copied_at) VALUES (?, 'host-log', 0, 0, 0, 0, 1)"):
            with self.subTest(sql=sql):
                for value in ("nope", "operator", None):
                    self.refused(conn, sql, (value,))
                conn.execute(sql, ("s-a",))

    def test_engine_foreign_keys(self):
        conn = self.connect()
        self.relay(conn, "r1", 1)
        for name, sql in (
                ("relay in an unknown project", "INSERT INTO relays (id, handle, project_id,"
                 " kind, needs, subject, sender_seat_id, created_at, body_sha256, meta_sha256,"
                 " body_bytes, header_bytes) VALUES ('r9', 9, 'zz', 'SITREP', 'none', 's', 's-a',"
                 " 9, '%s', '%s', 0, 1)" % (SHA, SHA)),
                ("relay in an unknown team", "UPDATE relays SET team_instance_id = 'nope'"),
                ("finding raised by an unknown seat", "INSERT INTO findings (id, handle,"
                 " project_id, raised_in, raiser_seat_id, severity, summary, status) VALUES"
                 f" ('f', 1, '{test_submit.PROJECT}', 'r1', 'nope', 'advisory', 's', 'open')"),
                ("git state of an unknown repository", "INSERT INTO git_states (id,"
                 " repository_id, dirty_paths, porcelain_sha256, measured_at) VALUES ('g',"
                 " 'bivpak', 0, '%s', 1)" % SHA),
                ("edge to an unknown repository", "INSERT INTO edges (id, from_relay_id, ordinal,"
                 " kind, target_type, spelling, target_repository_name, target_repository_id,"
                 " target_commit, target_path) VALUES ('e', 'r1', 1, 'ref', 'git', 's', 'bivpak',"
                 " 'nope', '%s', 'a')" % ("c" * 40)),
                ("git edge without its repository id", "INSERT INTO edges (id, from_relay_id,"
                 " ordinal, kind, target_type, spelling, target_repository_name, target_commit,"
                 " target_path) VALUES ('e', 'r1', 1, 'ref', 'git', 's', 'bivpak', '%s', 'a')"
                 % ("c" * 40))):
            with self.subTest(name):
                self.refused(conn, sql)
        conn.execute("INSERT INTO git_states (id, repository_id, dirty_paths, porcelain_sha256,"
                     " measured_at) VALUES ('g', 'repo-1', 0, ?, 1)", (SHA,))
        conn.execute("INSERT INTO edges (id, from_relay_id, ordinal, kind, target_type, spelling,"
                     " target_repository_name, target_repository_id, target_commit, target_path)"
                     " VALUES ('e', 'r1', 1, 'ref', 'git', 's', 'bivpak', 'repo-1', ?, 'a')",
                     ("c" * 40,))


class TestMutationReceipts(Store):
    """Slice A receipts stay scoped to an occupant and operation, without cascades."""

    def test_mutation_receipts_constraints(self):
        conn = self.connect()
        self.assertIn("mutation_receipts", {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")})
        sql = ("INSERT INTO mutation_receipts (principal_kind,principal_id,operation,"
               "operation_key,request_digest,result,committed_at) VALUES (?,?,?,?,?,?,?)")
        valid = ("occupant", "o1", "session.sign-in", "same-key", SHA, '{"ok":true}', 2)
        conn.execute(sql, valid)
        for name, index, value in (("wrong principal kind", 0, "operator"),
                                    ("unknown occupant", 1, "missing"),
                                    ("non-hex digest", 4, "g" * 64),
                                    ("short digest", 4, "a" * 63),
                                    ("uppercase digest", 4, "A" * 64),
                                    ("duplicate scope", 5, '{"ok":false}')):
            with self.subTest(name=name):
                values = list(valid)
                if name != "duplicate scope":
                    values[3] = "refused-" + name
                values[index] = value
                self.refused(conn, sql, values)
        for index in range(7):
            with self.subTest(null_column=index):
                values = list(valid)
                values[3] = "null-column-%d" % index
                values[index] = None
                self.refused(conn, sql, values)
        # Same key on another operation or occupant is a separate receipt.
        values = list(valid)
        values[2] = "session.end"
        conn.execute(sql, values)
        conn.execute("INSERT INTO seat_occupants (id,seat_id,key_id,key_verifier,issued_at)"
                     " VALUES ('o2','s-b','k2',?,1)", (SHA,))
        values = list(valid)
        values[1] = "o2"
        conn.execute(sql, values)
        self.assertEqual(conn.execute("SELECT count(*) FROM mutation_receipts").fetchone(), (3,))
        self.assertEqual(conn.execute(
            "SELECT result,committed_at FROM mutation_receipts WHERE principal_id='o1'"
            " AND operation='session.sign-in'").fetchone(), ('{"ok":true}', 2))

    def test_mutation_receipts_has_no_trigger_or_cascade(self):
        conn = self.connect()
        self.assertIn("mutation_receipts", {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")})
        self.assertEqual(conn.execute(
            "SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name='mutation_receipts'"
        ).fetchall(), [])
        keys = conn.execute("PRAGMA foreign_key_list(mutation_receipts)").fetchall()
        self.assertEqual([(row[2], row[3], row[4], row[5], row[6]) for row in keys],
                         [("seat_occupants", "principal_id", "id", "NO ACTION", "NO ACTION")])
        indexes = conn.execute("PRAGMA index_list(mutation_receipts)").fetchall()
        unique = [row[1] for row in indexes if row[2]]
        self.assertEqual(len(unique), 1)
        self.assertEqual([row[2] for row in conn.execute(
            "SELECT * FROM pragma_index_info(?) ORDER BY seqno", (unique[0],))],
            ["principal_kind", "principal_id", "operation", "operation_key"])


class TestAdmissionReplaySchema(Store):
    """Breaks: unpaired receipt metadata, seat-only uniqueness and silent DDL drift."""

    def require_replay_columns(self, conn):
        names = {row[1] for row in conn.execute("PRAGMA table_info(relays)")}
        self.assertIn("submission_key", names, "replay key must be persisted atomically")
        self.assertIn("draft_sha256", names, "the full original input digest must be persisted")

    def test_replay_schema_pairing(self):
        conn = self.connect()
        self.require_replay_columns(conn)
        self.relay(conn, "seat", 1)
        self.relay(conn, "system", 2, sender="system")
        self.assertEqual(conn.execute(
            "SELECT submission_key, draft_sha256 FROM relays WHERE id='system'").fetchone(),
            (None, None))
        for key, digest in (("key", None), (None, SHA), ("", SHA), ("key", "bad"),
                            ("key", "A" * 64), ("key", b"x" * 64)):
            with self.subTest(key=key, digest=digest):
                self.refused(conn, "UPDATE relays SET submission_key=?, draft_sha256=?"
                                   " WHERE id='seat'", (key, digest))
        conn.execute("UPDATE relays SET submission_key='valid', draft_sha256=? WHERE id='seat'",
                     (SHA,))
        self.assertEqual(conn.execute(
            "SELECT submission_key, draft_sha256 FROM relays WHERE id='seat'").fetchone(),
            ("valid", SHA))

    def test_replay_party_unique_index(self):
        conn = self.connect()
        self.require_replay_columns(conn)
        for rid, handle, sender in (("a", 1, "s-a"), ("b", 2, "s-b"),
                                    ("o1", 3, "operator"), ("o2", 4, "operator"),
                                    ("a2", 5, "s-a")):
            self.relay(conn, rid, handle, sender=sender)
        for rid in ("a", "b", "o1"):
            conn.execute("UPDATE relays SET submission_key='same', draft_sha256=? WHERE id=?",
                         (SHA, rid))
        for rid in ("o2", "a2"):
            self.refused(conn, "UPDATE relays SET submission_key='same', draft_sha256=? WHERE id=?",
                         (SHA, rid))
        self.assertEqual(conn.execute(
            "SELECT count(*) FROM relays WHERE submission_key='same'").fetchone(), (3,))

    def test_replay_ddl_digest_refuses_old_store(self):
        # Build a real pre-replay store with its own genuine DDL digest.
        old_tables = tuple(re.sub(
            r"    submission_key TEXT[\s\S]*?(?=    UNIQUE \(project_id, handle\))", "", sql)
            if "CREATE TABLE IF NOT EXISTS relays " in sql else sql
            for sql in schema._TABLES)
        old_indexes = tuple(sql for sql in schema._INDEXES
                            if "relays_submission_party" not in sql)
        conn = self.connect(init=False)
        with mock.patch.object(schema, "_TABLES", old_tables), mock.patch.object(
                schema, "_INDEXES", old_indexes):
            schema.init_v3(conn)
        columns = {row[1] for row in conn.execute("PRAGMA table_info(relays)")}
        self.assertNotIn("submission_key", columns)
        self.assertNotIn("draft_sha256", columns)
        before = self.objects(conn)
        digest = conn.execute("SELECT ddl_sha256 FROM schema_version").fetchone()
        with self.assertRaises(errors.EngineError) as caught:
            schema.init_v3(conn)
        self.assertEqual(caught.exception.code, "E-SCHEMA-MISMATCH")
        self.assertEqual(self.objects(conn), before)
        self.assertEqual(conn.execute("SELECT ddl_sha256 FROM schema_version").fetchone(), digest)
        control = self.connect()
        objects = self.objects(control)
        schema.init_v3(control)
        self.assertEqual(self.objects(control), objects)

    def test_pre_change_store_refused(self):
        old_tables = tuple(sql for sql in schema._TABLES
                           if not any('CREATE TABLE IF NOT EXISTS ' + name + ' ' in sql
                                      for name in ('restore_cancels', 'restore_refusals')))
        conn = self.connect(init=False)
        with mock.patch.object(schema, '_TABLES', old_tables):
            schema.init_v3(conn)
        before = self.objects(conn)
        digest = conn.execute('SELECT ddl_sha256 FROM schema_version').fetchone()
        with self.assertRaises(errors.EngineError) as caught:
            schema.init_v3(conn)
        self.assertEqual(caught.exception.code, 'E-SCHEMA-MISMATCH')
        self.assertEqual(self.objects(conn), before)
        self.assertEqual(conn.execute('SELECT ddl_sha256 FROM schema_version').fetchone(), digest)


    def test_pre_supersede_store_refused(self):
        old_tables = tuple(sql.replace(", 'superseded'", "") if 'CREATE TABLE IF NOT EXISTS slips ' in sql
                           else sql.replace(", 'end'", "") if 'CREATE TABLE IF NOT EXISTS slip_events ' in sql
                           else sql for sql in schema._TABLES)
        conn = self.connect(init=False)
        with mock.patch.object(schema, '_TABLES', old_tables):
            schema.init_v3(conn)
        before = self.objects(conn)
        digest = conn.execute('SELECT ddl_sha256 FROM schema_version').fetchone()
        with self.assertRaises(errors.EngineError) as caught:
            schema.init_v3(conn)
        self.assertEqual(caught.exception.code, 'E-SCHEMA-MISMATCH')
        self.assertEqual(self.objects(conn), before)
        self.assertEqual(conn.execute('SELECT ddl_sha256 FROM schema_version').fetchone(), digest)



class TestTableOwners(Store):
    """Breaks: incomplete or permissive production ownership declarations."""

    def test_imported_relays_not_hook_writable(self):
        # Store provenance must never be admitted as an Authority hook write.
        self.assertEqual(schema.TABLE_OWNERS.get('imported_relays'), 'store')
        fixture = SubmitStore()
        fixture.setUp()
        try:
            with self.assertRaises(ValueError):
                replace(fixture.ctx(), after_admit_writes=frozenset({'imported_relays'}))
        finally:
            fixture.doCleanups()

    def test_table_owners_complete(self):
        self.assertTrue(hasattr(schema, "TABLE_OWNERS"),
                        "the hook needs the complete production table-owner registry")
        conn = self.connect()
        actual = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
        self.assertEqual(set(schema.TABLE_OWNERS), actual)
        self.assertEqual(schema.TABLE_OWNERS["foreign_edges"], "engine")
        self.assertEqual(schema.TABLE_OWNERS["foreign_deliveries"], "engine")
        platform = {"projects", "repositories", "repository_checkouts", "team_instances",
                    "seats", "seat_occupants", "seat_sessions", "mutation_receipts"}
        store = {"evidence_objects", "evidence_object_bundles", "evidence_bundles",
                 "evidence_captures", "evidence_uploads", "evidence_retention",
                 "evidence_derive", "evidence_prune_marks", "evidence_pruned", "imported_relays",
                 "xproject_transfers", "xproject_recipients", "xproject_deliveries", "xproject_events", "xproject_notices"}
        self.assertEqual(len(actual), 64)
        authority = {"reviewer_assignments", "verification_requests", "verification_answers", "waivers",
                     "slips", "slip_events", "branch_bindings", "restore_cancels", "restore_refusals",
                     "cross_project_allows", "cross_project_decisions", "cross_project_outcomes",
                     "approval_chains", "authority_events", "merge_claims", "merge_requests",
                     "merge_intents", "waiver_findings", "apply_outcomes", "merge_alarms"}
        self.assertEqual({t for t, owner in schema.TABLE_OWNERS.items() if owner == "authority"}, authority)
        self.assertEqual({t for t, owner in schema.TABLE_OWNERS.items() if owner == "platform"}, platform)
        self.assertEqual({t for t, owner in schema.TABLE_OWNERS.items() if owner == "store"}, store)
        console = {"lifecycle_outbox", "lifecycle_outbox_events"}
        self.assertEqual({t for t, owner in schema.TABLE_OWNERS.items() if owner == "console"}, console)
        self.assertEqual({t for t, owner in schema.TABLE_OWNERS.items() if owner == "engine"}, actual - platform - console - store - authority)
        fixture = SubmitStore()
        fixture.setUp()
        try:
            for table in sorted((actual - authority) | {"missing_table"}):
                with self.subTest(table=table):
                    with self.assertRaises(ValueError):
                        replace(fixture.ctx(), after_admit_writes=frozenset({table}))
            for table in sorted(authority):
                replace(fixture.ctx(), after_admit_writes=frozenset({table}))
        finally:
            fixture.doCleanups()


class TestSnapshotSchema(Store):
    def test_approvals_schema(self):
        conn = self.connect()
        self.assertIn("approvals", {name for _, name, _ in self.objects(conn)})
        self.assertEqual(schema.TABLE_OWNERS["approvals"], "engine")
        self.assertEqual(conn.execute(
            "SELECT strict FROM pragma_table_list WHERE name='approvals'").fetchone(), (1,))
        for n in range(1, 5):
            self.relay(conn, f"r{n}", n)
        insert = ("INSERT INTO approvals"
                  " (id, project_id, request_relay_id, approver_seat_id, note, at,"
                  f" notice_relay_id, request_key) VALUES (?, '{test_submit.PROJECT}', ?, ?, ?, 20, ?, ?)")
        conn.execute(insert, ("a1", "r1", "s-a", "é" * 200, "r3", "key"))
        for label, args, column in (
            ("empty note", ("a2", "r2", "s-a", "", "r4", "new"), "note"),
            ("overlong note", ("a2", "r2", "s-a", "é" * 201, "r4", "new"), "note"),
            ("duplicate request and seat", ("a2", "r1", "s-a", "ok", "r4", "new"),
             r"approvals.request_relay_id, approvals.approver_seat_id"),
            ("duplicate notice", ("a2", "r2", "s-a", "ok", "r3", "new"),
             r"approvals.notice_relay_id"),
            ("duplicate seat and key", ("a2", "r2", "s-a", "ok", "r4", "key"),
             r"approvals.approver_seat_id, approvals.request_key"),
            ("null key", ("a2", "r2", "s-a", "ok", "r4", None), r"approvals.request_key"),
        ):
            with self.subTest(label=label), self.assertRaisesRegex(sqlite3.IntegrityError, column):
                conn.execute(insert, args)
        # Same request and request key are legal for a different approver.
        conn.execute(insert, ("a2", "r1", "s-b", "ok", "r4", "key"))
        self.assertEqual(conn.execute("SELECT id FROM approvals ORDER BY id").fetchall(),
                         [("a1",), ("a2",)])
        conn.execute(
            "INSERT INTO edges (id, from_relay_id, ordinal, kind, target_type, spelling,"
            " target_path, digest_at_submit) VALUES ('e1','r1',1,'ref','path','s','/p',?)", (SHA,))
        conn.execute(
            "INSERT INTO snapshots (id,handle,relay_id,edge_id,artifact,content_sha256,"
            " bytes_len,has_bytes) VALUES ('s1',1,'r1','e1','/p',?,3,0)", (SHA,))
        self.refused(conn, "UPDATE snapshots SET approval_id='a1' WHERE id='s1'")
        self.refused(conn, "UPDATE snapshots SET locked_by='r3', locked_at=20,"
                     " approval_id='missing' WHERE id='s1'")
        conn.execute("UPDATE snapshots SET locked_by='r3', locked_at=20,"
                     " approval_id='a1' WHERE id='s1'")
        self.assertEqual(conn.execute("SELECT approval_id FROM snapshots").fetchone(), ("a1",))

    def test_snapshots_ddl_refuses_bf2deda_store(self):
        self.assertIn("snapshots", schema.TABLE_OWNERS)
        tables = tuple((t for t in schema._TABLES if "CREATE TABLE IF NOT EXISTS snapshots " not in t))
        indexes = tuple((t for t in schema._INDEXES if " ON snapshots " not in t))
        conn = self.connect(init=False)
        with mock.patch.object(schema, "_TABLES", tables), mock.patch.object(schema, "_INDEXES",
            indexes):
            schema.init_v3(conn)
        before = self.objects(conn)
        digest = conn.execute("SELECT ddl_sha256 FROM schema_version").fetchone()
        with self.assertRaises(errors.EngineError) as caught:
            schema.init_v3(conn)
        self.assertEqual(caught.exception.code, "E-SCHEMA-MISMATCH")
        self.assertEqual(self.objects(conn), before)
        self.assertEqual(conn.execute("SELECT ddl_sha256 FROM schema_version").fetchone(), digest)
        fresh = self.connect()
        objects = self.objects(fresh)
        schema.init_v3(fresh)
        self.assertEqual(self.objects(fresh), objects)

    def test_read_file_keeps_small(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "artifact")
            with open(p, "wb") as f:
                f.write(b"abc\x00def")
            digest = hashlib.sha256(b"abc\x00def").hexdigest()
            for keep in (7, 8):
                self.assertEqual(refs.read_file(p, keep), (digest, 7, b"abc\x00def"))
            self.assertEqual(refs.read_file(p, 6), (digest, 7, None))
            self.assertEqual(refs.file_digest(p), digest)

    def test_snapshot_bytes_check(self):
        fixture = test_submit.Snapshots()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        ref = fixture.artifact("bytes-check", b"x")
        fixture.request(ref)
        row = list(fixture.conn.execute("SELECT * FROM snapshots").fetchone())
        names = [col[1] for col in fixture.conn.execute("PRAGMA table_info(snapshots)")]
        fixture.conn.execute("DELETE FROM snapshots")
        fixture.conn.commit()
        row[names.index("has_bytes")] = 1
        row[names.index("bytes_len")] = 1048577
        sql = "INSERT INTO snapshots VALUES (" + ",".join(("?" for _ in row)) + ")"
        caught = None
        try:
            fixture.conn.execute(sql, row)
        except Exception as exc:
            caught = exc
        self.assertIsInstance(caught, sqlite3.IntegrityError)
        self.assertIn("CHECK", str(caught))
        row[names.index("bytes_len")] = 1048576
        caught = None
        try:
            fixture.conn.execute(sql, row)
        except Exception as exc:
            caught = exc
        self.assertIsNone(caught)
        self.assertEqual(fixture.conn.execute("SELECT bytes_len, has_bytes FROM snapshots").fetchall(), [
            (1048576, 1)])

if __name__ == "__main__":
    unittest.main()


class TestRuleHSchema(ClaimStore):
    """Savepoint-only malformed-row refusal; no direct Authority row survives."""

    def test_reviewer_without_request_refused(self):
        # E2-M2: the reverse implication of the existing NULL-pair witness.
        _, source = self.claim()
        row = self.conn.execute('SELECT artifact, kind, snapshot_handle, snapshot_request_relay_id,'
                                ' content_sha256, reviewer_seat_id, created_at'
                                ' FROM verification_requests WHERE claim_relay_id = ?',
                                (source.relay_id,)).fetchone()
        _, empty = self.claim(paths=())
        self.assertIsNone(self.request(empty))
        accepted = False
        self.conn.execute('SAVEPOINT reviewer_without_request')
        try:
            self.conn.execute('INSERT INTO verification_requests (claim_relay_id, artifact, kind,'
                              ' snapshot_handle, snapshot_request_relay_id, content_sha256,'
                              ' request_relay_id, reviewer_seat_id, created_at)'
                              ' VALUES (?, ?, ?, ?, ?, ?, NULL, ?, ?)',
                              (empty.relay_id, *row))
            accepted = True
        except sqlite3.Error:
            pass
        finally:
            self.conn.execute('ROLLBACK TO reviewer_without_request')
            self.conn.execute('RELEASE reviewer_without_request')
        self.assertFalse(accepted, 'a reviewer with no request must be refused')
        self.assertIsNone(self.request(empty))

    def test_request_and_reviewer_null_together(self):
        # E2-M1: remove the pairing CHECK and this otherwise valid insert succeeds.
        _, source = self.claim()
        row = self.conn.execute('SELECT artifact, kind, snapshot_handle, snapshot_request_relay_id,'
                                ' content_sha256, request_relay_id, created_at'
                                ' FROM verification_requests WHERE claim_relay_id = ?',
                                (source.relay_id,)).fetchone()
        _, empty = self.claim(paths=())
        self.assertIsNone(self.request(empty))
        accepted = False
        self.conn.execute('SAVEPOINT null_pair')
        try:
            self.conn.execute('INSERT INTO verification_requests (claim_relay_id, artifact, kind,'
                              ' snapshot_handle, snapshot_request_relay_id, content_sha256,'
                              ' request_relay_id, reviewer_seat_id, created_at)'
                              ' VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?)',
                              (empty.relay_id, *row))
            accepted = True
        except sqlite3.Error:
            pass
        finally:
            self.conn.execute('ROLLBACK TO null_pair')
            self.conn.execute('RELEASE null_pair')
        self.assertFalse(accepted, 'a request with no reviewer must be refused')
        self.assertIsNone(self.request(empty))


class TestRepositoryField(Store):
    """Breaks: missing repository constraints or acceptance of the previous digest."""
    def test_relays_repository_check(self):
        conn = self.connect()
        try:
            for handle, (kind, needs) in enumerate((("SITREP", "none"), ("IMPL", "none"), ("IMPL", "act")), 1):
                sql = ("INSERT INTO relays (id, handle, project_id, kind, needs, subject,"
                       " sender_seat_id, created_at, body_sha256, meta_sha256, body_bytes,"
                       " header_bytes, repository_id)"
                       f" VALUES (?, ?, '{test_submit.PROJECT}', ?, ?, 's', 's-a', ?, ?, ?, 0, 10, 'repo-1')")
                params = ("repo-relay-" + str(handle), handle, kind, needs, handle, SHA, SHA)
                if kind == "IMPL" and needs == "act":
                    conn.execute(sql, params)
                    self.assertEqual(conn.execute("SELECT repository_id FROM relays WHERE handle = ?", (handle,)).fetchone(), ("repo-1",))
                else:
                    with self.assertRaises(sqlite3.IntegrityError):
                        conn.execute(sql, params)
        except sqlite3.OperationalError as exc:
            self.fail("repository column missing: " + str(exc))

    def test_repositories_name_check(self):
        conn = self.connect()
        for index, name in enumerate(("Repo", "-x", "a_b", "a b", "", "a" * 33, "a\0b")):
            with self.subTest(name=name):
                with self.assertRaises(sqlite3.IntegrityError):
                    conn.execute(f"INSERT INTO repositories (id, project_id, name) VALUES (?, '{test_submit.PROJECT}', ?)", ("bad-repo-" + str(index), name))
        for index, name in enumerate(("a", "0", "agentic-dev-team-skills")):
            conn.execute(f"INSERT INTO repositories (id, project_id, name) VALUES (?, '{test_submit.PROJECT}', ?)", ("good-repo-" + str(index), name))

    def test_old_ledger_refused_at_open(self):
        old = "5b8e0fb408762de241120b1850a8b3082b08bd7d4ce72dc30fada31e9c77686b"
        self.assertNotEqual(schema.ddl_digest(), old)
        conn = self.connect()
        conn.execute("UPDATE schema_version SET ddl_sha256 = ?", (old,))
        conn.commit()
        with self.assertRaises(errors.EngineError) as caught:
            schema.init_v3(conn)
        self.assertEqual(caught.exception.code, "E-SCHEMA-MISMATCH")
