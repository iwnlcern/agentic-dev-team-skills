"""P9's project ledger, read seam and trusted notice filing."""
import sqlite3
from unittest.mock import patch

from relay_engine import errors, header, merges, queries, strings, submit
from relay_engine.tests.test_submit import FOREIGN, IMPL, ORCH, PLANNER, PROJECT, PROJECT_Q, Store, draft


class TestP9Notices(Store):
    def teams(self):
        for team, name, project, closed, state in (
            ("p9-second", "p9-second", PROJECT, None, "occupied"),
            ("p9-closed", "p9-closed", PROJECT, 2, "occupied"),
            ("p9-down", "p9-down", PROJECT, None, "stood-down"),
            ("p9-foreign", "p9-foreign", PROJECT_Q, None, "occupied"),
        ):
            self.conn.execute(
                "INSERT INTO team_instances(id, name, project_id, level, opened_at, opened_by, closed_at)"
                " VALUES (?, ?, ?, 'pair', 1, 'operator', ?)", (team, name, project, closed))
            self.conn.execute(
                "INSERT INTO seats(id, team_instance_id, role, state)"
                " VALUES (?, ?, 'orchestrator-planner', ?)", (team, team, state))
        self.conn.commit()

    def add_row(self, relay_id, rule, key, seat=IMPL.seat_id, address=None):
        self.conn.execute(
            "INSERT INTO liveness_notices(project_id, rule, condition_key, seat_id,"
            " foreign_address, notice_relay_id, filed_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (PROJECT, rule, key, seat, address, relay_id, self.clock))

    def local(self, relay, rule="unopened"):
        return submit.LivenessCondition(rule, relay.relay_id, PROJECT, seat_id=IMPL.seat_id)

    def foreign(self):
        return submit.LivenessCondition("idle", "foreign-relay", PROJECT_Q, seat_id=IMPL.seat_id)

    def file(self, condition, recipients=(ORCH.seat_id,), restore=None):
        return submit.file_liveness_notice(
            self.conn, PROJECT, condition, recipients, "A liveness notice", "Liveness body",
            self.clock + 10, restore_authorizer=restore)

    def rows(self, project=PROJECT):
        return queries.open_liveness_notices(self.conn, project)

    def fail_after_relay(self):
        self.conn.execute(
            "CREATE TEMP TRIGGER fault BEFORE INSERT ON liveness_notices"
            " BEGIN SELECT RAISE(ABORT, 'injected notice failure'); END")
        self.conn.commit()

    def test_liveness_table_rejects_duplicate_open(self):
        for rule in ("unopened", "idle"):
            with self.subTest(rule=rule):
                first = self.submit(draft())
                recurrence = self.submit(draft())
                key = (f"unopened:{first.relay_id}:{IMPL.seat_id}"
                       if rule == "unopened" else f"idle:{IMPL.seat_id}")
                self.add_row(first.relay_id, rule, key)
                with self.assertRaisesRegex(sqlite3.IntegrityError, "UNIQUE"):
                    self.add_row(recurrence.relay_id, rule, key)
                with self.assertRaisesRegex(sqlite3.IntegrityError, "CHECK"):
                    submit.clear_liveness_notice(self.conn, PROJECT, key, self.clock - 1)
                submit.clear_liveness_notice(self.conn, PROJECT_Q, key, self.clock + 1)
                self.assertIn((key, IMPL.seat_id, None), self.rows())
                submit.clear_liveness_notice(self.conn, PROJECT, key, self.clock + 1)
                self.assertNotIn((key, IMPL.seat_id, None), self.rows())
                self.add_row(recurrence.relay_id, rule, key)
                self.assertIn((key, IMPL.seat_id, None), self.rows())
                self.conn.commit()

    def test_liveness_table_seat_reference_check(self):
        root = self.submit(draft())
        for args in (("idle", "idle:s", IMPL.seat_id, FOREIGN.address),
                     ("idle", "idle:s", None, None),
                     ("idle", "unopened:s", IMPL.seat_id, None)):
            with self.subTest(args=args), self.assertRaisesRegex(sqlite3.IntegrityError, "CHECK"):
                self.add_row(root.relay_id, *args)
        self.add_row(root.relay_id, "idle", f"idle:{FOREIGN.address}", None, FOREIGN.address)
        self.assertEqual(self.rows(), ((f"idle:{FOREIGN.address}", None, FOREIGN.address),))

    def test_serving_orchestrators_matches_predicate(self):
        self.teams()
        seats = tuple(id_ for id_, in self.conn.execute("SELECT id FROM seats ORDER BY id"))
        expected = ("p9-second", ORCH.seat_id)
        self.assertEqual(tuple(s for s in seats if merges._orchestrator_serves(self.conn, PROJECT, s)),
                         expected)
        self.assertEqual(queries.serving_orchestrators(self.conn, PROJECT), expected)
        self.assertEqual(queries.serving_orchestrators(self.conn, PROJECT_Q), ("p9-foreign",))

    def test_filer_writes_relay_and_row(self):
        self.teams()
        root = self.submit(draft(to=IMPL.address, needs="act"))
        self.conn.execute("BEGIN")
        rid = self.file(self.local(root), ("p9-second", ORCH.seat_id))
        row = self.relay(rid)
        self.assertEqual(tuple(row[c] for c in ("kind", "sender_special", "needs", "project_id")),
                         ("SITREP", "system", "none", PROJECT))
        self.assertEqual(self.conn.execute(
            "SELECT seat_id, role FROM recipients WHERE relay_id=? ORDER BY seat_id", (rid,)
        ).fetchall(), [("p9-second", "to"), (ORCH.seat_id, "to")])
        self.assertEqual(self.rows(), ((f"unopened:{root.relay_id}:{IMPL.seat_id}", IMPL.seat_id, None),))
        self.assertEqual(self.conn.execute(
            "SELECT notice_relay_id, filed_at, cleared_at FROM liveness_notices"
        ).fetchone(), (rid, self.clock + 10, None))
        self.assertEqual(self.conn.execute("SELECT body FROM bodies WHERE relay_id=?", (rid,)).fetchone(),
                         (b"Liveness body\n",))

    def test_filer_does_not_write_empty_or_duplicate(self):
        root = self.submit(draft(to=IMPL.address))
        condition = self.local(root)
        self.conn.execute("BEGIN")
        before = self.conn.total_changes
        with self.assertRaises(ValueError):
            self.file(condition, ())
        self.assertEqual(self.conn.total_changes, before)
        self.file(condition)
        before = self.conn.total_changes
        with self.assertRaises(ValueError):
            self.file(condition)
        self.assertEqual(self.conn.total_changes, before)

    def test_filer_refuses_non_serving_recipient(self):
        self.teams()
        root = self.submit(draft(to=IMPL.address))
        condition = self.local(root)
        self.conn.execute("BEGIN")
        before = self.conn.total_changes
        for recipient in (IMPL.seat_id, "p9-down", "p9-closed"):
            with self.subTest(recipient=recipient):
                with self.assertRaisesRegex(ValueError, "recipient is not serving this project"):
                    self.file(condition, (ORCH.seat_id, recipient))
                self.assertEqual(self.conn.total_changes, before)
        self.assertEqual(self.rows(), ())

    def test_filer_uses_shared_serving_predicate(self):
        root = self.submit(draft(to=IMPL.address))
        self.conn.execute("BEGIN")
        before = self.conn.total_changes
        with patch.object(queries, "serving_orchestrators", return_value=()) as serving:
            with self.assertRaisesRegex(ValueError, "recipient is not serving this project"):
                self.file(self.local(root))
        serving.assert_called_once_with(self.conn, PROJECT)
        self.assertEqual(self.conn.total_changes, before)

    def test_filer_rolls_back_whole(self):
        root = self.submit(draft(to=IMPL.address, needs="act"))
        self.fail_after_relay()
        self.conn.execute("BEGIN")
        self.conn.execute("UPDATE projects SET name='caller-work' WHERE id=?", (PROJECT,))
        before = tuple(self.conn.iterdump())
        with self.assertRaisesRegex(sqlite3.IntegrityError, "injected notice failure"):
            self.file(self.local(root))
        self.assertTrue(self.conn.in_transaction)
        self.assertEqual(tuple(self.conn.iterdump()), before)

    def test_filer_local_parent_trusted(self):
        root = self.submit(draft(to=IMPL.address, needs="act"))
        self.refused("E-PARENT-NOT-MEMBER", draft(to=PLANNER.address, parent=root.relay_id), ORCH)
        self.conn.execute("BEGIN")
        rid = self.file(self.local(root))
        row = self.relay(rid)
        self.assertEqual((row["parent_id"], row["bundle_id"]),
                         (root.relay_id, self.relay(root.relay_id)["bundle_id"]))
        self.assertEqual(self.conn.execute(
            "SELECT answered_by FROM recipients WHERE relay_id=?", (root.relay_id,)
        ).fetchall(), [(None,)])
        self.assertEqual(self.conn.execute(
            "SELECT kind FROM edges WHERE from_relay_id=?", (rid,)
        ).fetchall(), [("parent",)])

    def test_filer_foreign_reserved_bundle(self):
        base = self.submit(draft(bundle="liveness"))
        self.conn.execute("BEGIN")
        rid = self.file(self.foreign())
        row = self.relay(rid)
        self.assertIsNone(row["parent_id"])
        self.assertNotEqual(row["bundle_id"], self.relay(base.relay_id)["bundle_id"])
        name, special = self.conn.execute(
            "SELECT name, opened_by_special FROM bundles WHERE id=?", (row["bundle_id"],)
        ).fetchone()
        self.assertEqual(special, "system")
        with self.assertRaises(errors.EngineError):
            header.parse(draft(bundle=name))
        self.assertEqual(header.parse(draft(bundle="liveness")).bundle, "liveness")
        self.assertEqual(self.conn.execute("SELECT count(*) FROM edges WHERE from_relay_id=?", (rid,)
                                          ).fetchone(), (0,))

    def test_reserved_bundle_refuses_inherited_membership(self):
        ordinary = self.submit(draft(to=ORCH.address, bundle="liveness"))
        self.conn.execute("BEGIN")
        notice = self.file(self.foreign())
        self.conn.commit()
        error = self.refused("E-BUNDLE-LIVENESS-RESERVED", draft(parent=notice), ORCH)
        self.assertEqual(error.cause,
                         f"line {error.params['line']}: the parent is in the bundle reserved for liveness notices")
        self.assertEqual(error.remedy, "reply without that PARENT or open your own bundle")
        control = self.submit(draft(parent=ordinary.relay_id), ORCH)
        self.assertEqual(self.relay(control.relay_id)["bundle_id"],
                         self.relay(ordinary.relay_id)["bundle_id"])

    def test_filer_restores_authorizer(self):
        root = self.submit(draft(to=IMPL.address))
        def deny_insert(action, table, column, db, trigger):
            return sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_INSERT else sqlite3.SQLITE_OK

        for fault in (False, True):
            with self.subTest(fault=fault):
                if fault:
                    self.fail_after_relay()
                self.conn.execute("BEGIN")
                self.conn.set_authorizer(deny_insert)
                try:
                    if fault:
                        with self.assertRaisesRegex(sqlite3.IntegrityError, "injected notice failure"):
                            self.file(self.local(root, "idle"), restore=deny_insert)
                    else:
                        self.file(self.local(root), restore=deny_insert)
                    with self.assertRaisesRegex(sqlite3.DatabaseError, "not authorized"):
                        self.conn.execute("INSERT INTO projects(id, name, created_at) VALUES ('p3', 'r', 0)")
                finally:
                    self.conn.set_authorizer(None)
                    self.conn.rollback()

    def test_filer_rolls_back_first_use_bundle(self):
        self.fail_after_relay()
        self.conn.execute("BEGIN")
        before = tuple(self.conn.iterdump())
        with self.assertRaisesRegex(sqlite3.IntegrityError, "injected notice failure"):
            self.file(self.foreign())
        self.assertEqual(tuple(self.conn.iterdump()), before)

    def test_filer_refuses_without_writer_transaction(self):
        before = self.conn.total_changes
        with self.assertRaisesRegex(RuntimeError, "open transaction"):
            self.file(self.foreign())
        self.conn.execute("BEGIN")
        with submit.read_guard(self.conn):
            with self.assertRaisesRegex(RuntimeError, "raw P writer"):
                self.file(self.foreign())
        self.assertEqual(self.conn.total_changes, before)

    def test_flag_since_and_origin(self):
        first = self.submit(draft(to=IMPL.address, needs="act"))
        self.clock += 10
        newest = self.submit(draft(to=IMPL.address, needs="act"))
        self.clock += 20
        self.submit(draft(to=PLANNER.address), IMPL)
        flags = queries.unopened_flags(self.conn, PROJECT, self.clock + 20, unopened_ms=1, idle_ms=1)
        by_condition = {(flag.rule, flag.relay_id): flag for flag in flags}
        self.assertEqual(set(by_condition), {("unopened", first.relay_id),
                                             ("unopened", newest.relay_id), ("idle", newest.relay_id)})
        unopened = by_condition["unopened", first.relay_id]
        idle = by_condition["idle", newest.relay_id]
        self.assertEqual((unopened.since_ms, unopened.origin_project_id), (first.created_at_ms, PROJECT))
        self.assertEqual((idle.since_ms, idle.origin_project_id), (self.clock, PROJECT))

    def test_catalogue_liveness_texts(self):
        local = strings.render("p9-notice-local-relay", handle="#4")
        foreign = strings.render("p9-notice-foreign-relay", handle="#4", project="q")
        self.assertEqual(strings.render("p9-notice-unopened-subject",
                                        addressee=FOREIGN.address, relay=foreign, minutes=20),
                         f"Liveness: {FOREIGN.address} has not opened relay #4 of project q for 20 minutes.")
        self.assertEqual(strings.render("p9-notice-idle-subject",
                                        seat=IMPL.address, relay=local, minutes=60),
                         f"Liveness: {IMPL.address} has open must-act work and no activity for 60 minutes; "
                         "its newest is relay #4.")
        self.assertEqual(strings.render("p9-notice-body"),
                         "This is the P9 liveness flag to the orchestrator; "
                         "it asks nothing of the seat it names and grants nothing.")
