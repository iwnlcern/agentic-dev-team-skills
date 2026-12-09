"""Caller-owned transaction witnesses for the standalone system review filer."""

from contextlib import closing, nullcontext
from dataclasses import replace
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest import mock

from relay_engine import errors, submit
from relay_engine.tests import test_submit as fixture


class TestSystemReviewFiler(fixture.Store):
    def setUp(self):
        super().setUp()
        self.submit(fixture.draft(bundle="review-bundle"))
        submit._bundle(self.conn, fixture.FOREIGN, "foreign-only", self.now())
        self.conn.commit()
        self.conn.execute("CREATE TEMP TABLE caller_marks (value TEXT)")
        self.review_ctx = self.ctx(git_state=None)

    def file(self, *, conn=None, ctx=None, notice=False, **overrides):
        args = dict(bundle="review-bundle", to=fixture.IMPL.address,
                    subject="Review requested", body_lines=("First line", "Second line"),
                    restore_authorizer=None)
        args.update(overrides)
        filer = submit.file_system_notice if notice else submit.file_system_review_request
        return filer(
            self.conn if conn is None else conn,
            self.review_ctx if ctx is None else ctx, **args)

    def denied(self, call, code=None, *, reason=None):
        with self.assertRaises(errors.EngineError) as caught:
            call()
        error = caught.exception
        self.assertTrue(error.cause)
        self.assertTrue(error.remedy)
        if code is not None:
            self.assertEqual(error.code, code)
        if reason is not None:
            self.assertEqual(error.params.get("reason"), reason)
        return error

    def test_review_filer_files_in_caller_transaction(self):
        self._check_files_in_caller_transaction(notice=False, kind="REVIEW", needs="review")

    def test_system_notice_files_a_sitrep(self):
        self._check_files_in_caller_transaction(notice=True, kind="SITREP", needs="none")

    def _check_files_in_caller_transaction(self, *, notice, kind, needs):
        for end in ("ROLLBACK", "COMMIT"):
            with self.subTest(end=end):
                before = self.counts()
                self.conn.execute("BEGIN IMMEDIATE")
                try:
                    result = self.file(notice=notice)
                    self.assertIsInstance(result, submit.Admitted)
                    row = self.relay(result.relay_id)
                    self.assertEqual((row["kind"], row["needs"], row["subject"], row["parent_id"]),
                                     (kind, needs, "Review requested", None))
                    self.assertEqual((row["sender_seat_id"], row["sender_special"],
                                      row["team_instance_id"], row["project_id"]),
                                     (None, "system", fixture.PLANNER.team_instance_id, fixture.PROJECT))
                    self.assertEqual((row["handle"], row["created_at"]),
                                     (result.handle, result.created_at_ms))
                    self.assertEqual(self.conn.execute(
                        "SELECT name FROM bundles WHERE id = ?", (row["bundle_id"],)).fetchone(),
                        ("review-bundle",))
                    self.assertEqual(self.conn.execute(
                        "SELECT seat_id, special, role FROM recipients WHERE relay_id = ?",
                        (result.relay_id,)).fetchall(), [(fixture.IMPL.seat_id, None, "to")])
                    self.assertEqual(self.conn.execute(
                        "SELECT body FROM bodies WHERE relay_id = ?", (result.relay_id,)).fetchone(),
                        (b"First line\nSecond line\n",))
                    self.assertEqual(self.counts()["relays"], before["relays"] + 1)
                    self.assertEqual(self.counts()["bundles"], before["bundles"])
                    self.assertTrue(self.conn.in_transaction)
                except BaseException:
                    self.conn.execute("ROLLBACK")
                    raise
                self.conn.execute(end)
                kept = self.conn.execute("SELECT id FROM relays WHERE id = ?",
                                         (result.relay_id,)).fetchone()
                self.assertEqual(kept is not None, end == "COMMIT")
                self.assertEqual(self.counts()["relays"], before["relays"] + (end == "COMMIT"))

    def test_review_filer_refusals(self):
        self._check_refusals(compare_notice=False)

    def test_system_notice_refuses_as_the_review_filer_does(self):
        self._check_refusals(compare_notice=True)
        self._check_busy(compare_notice=True)
        self._check_refused_bundles(compare_notice=True)

    def _refusal_pair(self, compare_notice, code=None, **kwargs):
        review = self.denied(lambda: self.file(**kwargs), code)
        if compare_notice:
            notice = self.denied(lambda: self.file(notice=True, **kwargs), code)
            self.assertEqual((notice.code, notice.params.get("reason")),
                             (review.code, review.params.get("reason")))

    def _check_refusals(self, *, compare_notice):
        def deny(code=None, **kwargs):
            self._refusal_pair(compare_notice, code, **kwargs)

        ctx = self.review_ctx
        def noop(*args):
            return None
        operator = submit.OperatorPrincipal("page")
        deny()
        self.assertFalse(self.conn.in_transaction)
        self.conn.execute("BEGIN IMMEDIATE")
        before = self.counts()
        cases = {
            "wrapped": dict(conn=submit.local_guarded(self.conn)),
            "hook": dict(ctx=replace(ctx, after_admit=noop)),
            "stamp": dict(ctx=replace(ctx, after_stamp=noop)),
            "rollback": dict(ctx=replace(ctx, after_admit=noop, after_rollback=noop)),
            "sender check": dict(ctx=replace(ctx, sender_check=noop)),
            "operator": dict(ctx=replace(ctx, operator=operator)),
            "special sender": dict(ctx=replace(ctx, sender=fixture.SEATS["operator"])),
            "multiline subject": dict(subject="Subject\nSecond line"),
            "multiline body item": dict(body_lines=("First line\rSecond line",)),
            "several recipients": dict(to=f"{fixture.IMPL.address}, {fixture.OTHER.address}"),
            "foreign recipient": dict(to=fixture.FOREIGN.address),
            "special recipient": dict(to="operator"),
            "unknown recipient": dict(to="missing.planner"),
        }
        for name, kwargs in cases.items():
            with self.subTest(case=name):
                code = "E-ADDRESS" if name in {
                    "foreign recipient", "special recipient", "unknown recipient"} else None
                deny(code, **kwargs)
                self.assertTrue(self.conn.in_transaction)
                self.assertEqual(self.counts(), before)
        with self.subTest(case="real seat named with the wrong team"):
            self.conn.execute("SAVEPOINT wrong_team_case")
            try:
                wrong_team = replace(ctx.sender, team_instance_id=fixture.OTHER.team_instance_id)
                with mock.patch.object(submit, "_admit", wraps=submit._admit) as admit:
                    deny("E-SYSTEM-REVIEW-REFUSED", ctx=replace(ctx, sender=wrong_team))
                    admit.assert_not_called()
                self.assertTrue(self.conn.in_transaction)
                self.assertEqual(self.counts(), before)
            finally:
                self.conn.execute("ROLLBACK TO wrong_team_case")
                self.conn.execute("RELEASE wrong_team_case")
        with submit.read_guard(self.conn):
            deny()
            with self.assertRaises(sqlite3.DatabaseError):
                self.conn.execute("SELECT body FROM bodies").fetchall()
        ran = []
        def check(conn):
            ran.append(conn)
            deny(conn=conn)
        submit._run_sender_check(self.conn, replace(ctx, sender_check=check))
        self.assertEqual(ran, [self.conn])
        with submit._hook_frame(self.conn, ctx, "review-filer-test"):
            deny()
            with self.assertRaises(sqlite3.DatabaseError):
                self.conn.execute("SELECT body FROM bodies").fetchall()
        with self.subTest(case="raw query-only connection"):
            self.conn.execute("PRAGMA query_only = ON")
            try:
                deny("E-SYSTEM-REVIEW-REFUSED")
                self.assertTrue(self.conn.in_transaction)
            finally:
                self.conn.execute("PRAGMA query_only = OFF")
        self.assertEqual(self.counts(), before)
        self.conn.execute("INSERT INTO caller_marks VALUES ('caller is usable')")
        self.conn.commit()

    def test_review_filer_failure_keeps_caller_usable(self):
        self._check_failure_keeps_caller_usable(notice=False)

    def test_system_notice_failure_keeps_the_caller_transaction(self):
        self._check_failure_keeps_caller_usable(notice=True)

    def _check_failure_keeps_caller_usable(self, *, notice):
        self.conn.execute("BEGIN IMMEDIATE")
        self.conn.execute("INSERT INTO caller_marks VALUES ('before')")
        before = self.counts()
        real_admit = submit._admit
        failure = errors.error_for("E-ADDRESS", line=2, field="TO",
                                   value=fixture.IMPL.address, reason="injected after admission")
        def write_then_fail(*args, **kwargs):
            real_admit(*args, **kwargs)
            self.assertEqual(self.counts()["relays"], before["relays"] + 1)
            raise failure
        with mock.patch.object(submit, "_admit", side_effect=write_then_fail):
            self.denied(lambda: self.file(notice=notice), "E-ADDRESS")
        self.assertEqual(self.counts(), before)
        self.assertTrue(self.conn.in_transaction)
        self.conn.execute("INSERT INTO caller_marks VALUES ('after')")
        self.conn.commit()
        self.assertEqual(self.conn.execute(
            "SELECT value FROM caller_marks ORDER BY rowid").fetchall(), [("before",), ("after",)])

    def test_review_filer_busy_keeps_caller_transaction_open(self):
        self._check_busy(compare_notice=False)

    def _check_busy(self, *, compare_notice):
        with TemporaryDirectory() as temp:
            path = Path(temp) / "busy.sqlite3"
            with (closing(sqlite3.connect(path, timeout=0)) as caller,
                  closing(sqlite3.connect(path, timeout=0)) as other):
                self.conn.backup(caller)
                before = caller.execute("SELECT count(*) FROM relays").fetchone()
                other.execute("BEGIN IMMEDIATE")
                caller.execute("BEGIN")
                try:
                    self._refusal_pair(compare_notice, "E-STORE-BUSY", conn=caller)
                    self.assertTrue(caller.in_transaction)
                    self.assertEqual(caller.execute("SELECT count(*) FROM relays").fetchone(),
                                     before)
                finally:
                    other.rollback()
                admitted = self.file(conn=caller)
                caller.commit()
                self.assertEqual(caller.execute("SELECT id FROM relays WHERE id = ?",
                                                (admitted.relay_id,)).fetchone(),
                                 (admitted.relay_id,))

    def test_review_filer_restores_authorizer(self):
        self._check_restores_authorizer(notice=False)

    def test_system_notice_restores_the_authorizer(self):
        self._check_restores_authorizer(notice=True)

    def _check_restores_authorizer(self, *, notice):
        def authorizer(action, table, *_):
            if action == sqlite3.SQLITE_INSERT and table == "relays":
                return sqlite3.SQLITE_DENY
            if action == sqlite3.SQLITE_READ and table == "bodies":
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        self.conn.execute("BEGIN IMMEDIATE")
        self.conn.set_authorizer(authorizer)
        self.addCleanup(self.conn.set_authorizer, None)
        self.file(notice=notice, restore_authorizer=authorizer)
        with self.assertRaises(sqlite3.DatabaseError):
            self.conn.execute("SELECT body FROM bodies").fetchall()
        self.denied(lambda: self.file(notice=notice, subject="Bad\nsubject", restore_authorizer=authorizer))
        with self.assertRaises(sqlite3.DatabaseError):
            self.conn.execute("SELECT body FROM bodies").fetchall()
        failure = errors.error_for("E-ADDRESS", line=2, field="TO",
                                   value=fixture.IMPL.address, reason="injected inside savepoint")
        with mock.patch.object(submit, "_admit", side_effect=failure):
            self.denied(lambda: self.file(notice=notice, restore_authorizer=authorizer), "E-ADDRESS")
        with self.assertRaises(sqlite3.DatabaseError):
            self.conn.execute("SELECT body FROM bodies").fetchall()
        self.conn.set_authorizer(None)
        self.file(notice=notice, restore_authorizer=None)
        self.assertTrue(self.conn.execute("SELECT body FROM bodies").fetchall())
        self.conn.rollback()
        if notice:
            def refuse_with_authorizer(conn, *_args, **_kwargs):
                # Admission starts with no authorizer. Reinstall the guard
                # so this refusal distinguishes a restore from a no-op.
                conn.set_authorizer(authorizer)
                raise failure

            self.conn.execute("BEGIN IMMEDIATE")
            self.conn.set_authorizer(authorizer)
            with mock.patch.object(submit, "_admit", side_effect=refuse_with_authorizer):
                self.denied(lambda: self.file(notice=True, restore_authorizer=None), "E-ADDRESS")
            self.assertTrue(self.conn.execute("SELECT body FROM bodies").fetchall())
            self.conn.rollback()

    def test_frames_never_left_registered_by_interrupt(self):
        class InterruptOnce(dict):
            def __init__(self, prior, interrupt):
                super().__init__(prior)
                self.interrupt = interrupt

            def __setitem__(self, key, value):
                super().__setitem__(key, value)
                if self.interrupt is not None:
                    interrupt, self.interrupt = self.interrupt, None
                    raise interrupt

        def installed(action, table, *_):
            if action == sqlite3.SQLITE_READ and table == "seats":
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        cases = (
            ("sender check", "_CHECK_FRAMES"),
            ("admission hook", "_HOOK_FRAMES"),
            ("outermost read guard", "_READ_GUARDS"),
            ("widened read guard", "_READ_GUARDS"),
        )
        for case, table_name in cases:
            with self.subTest(frame=case):
                conn = self.conn
                callback = mock.Mock()
                nested = case == "widened read guard"
                sender = case == "sender check"
                hook = case == "admission hook"

                def enter():
                    if sender:
                        return submit.run_sender_check(
                            conn, replace(self.ctx(git_state=None), sender_check=callback),
                            restore_authorizer=installed)
                    if hook:
                        return submit.submit(
                            conn, replace(self.ctx(git_state=None), after_admit=callback),
                            fixture.draft(bundle="review-bundle", subject="Hook cleanup"))
                    denied = frozenset({"bundles" if nested else "seats"})
                    with submit.read_guard(conn, denied=denied):
                        self.fail("interrupted guard yielded")

                if not hook:
                    conn.execute("BEGIN IMMEDIATE")
                if sender:
                    conn.set_authorizer(installed)
                outer = (submit.read_guard(conn, denied=frozenset({"seats"}))
                         if nested else nullcontext())
                try:
                    with outer:
                        previous = getattr(submit, table_name)
                        interrupt = KeyboardInterrupt("test-only registration interrupt")
                        patched = InterruptOnce(previous, interrupt)
                        with mock.patch.object(submit, table_name, patched):
                            with self.assertRaises(KeyboardInterrupt) as caught:
                                enter()
                            self.assertIs(caught.exception, interrupt)
                            if nested:
                                self.assertIs(patched.get(conn), previous[conn])
                            else:
                                self.assertNotIn(conn, patched)

                            callback.assert_not_called()
                            if nested or sender:
                                with self.assertRaisesRegex(sqlite3.DatabaseError,
                                                            "prohibited|not authorized"):
                                    conn.execute("SELECT count(*) FROM seats").fetchone()
                            else:
                                self.assertGreater(conn.execute(
                                    "SELECT count(*) FROM seats").fetchone()[0], 0)
                                conn.execute("INSERT INTO caller_marks VALUES ('control')")
                                self.assertEqual(conn.execute(
                                    "SELECT value FROM caller_marks").fetchall(), [("control",)])

                            if sender:
                                conn.set_authorizer(None)
                            with submit.read_guard(conn):
                                with self.assertRaises(sqlite3.DatabaseError):
                                    conn.execute("SELECT count(*) FROM bodies").fetchone()
                finally:
                    conn.set_authorizer(None)
                    conn.rollback()

    def test_interrupted_nested_teardown_retains_outer_read_guard(self):
        class InterruptOnMutation(dict):
            interrupt = None

            def after_mutation(self):
                if self.interrupt is not None:
                    interrupt, self.interrupt = self.interrupt, None
                    raise interrupt

            def __setitem__(self, key, value):
                super().__setitem__(key, value)
                self.after_mutation()

            def pop(self, key, default=None):
                value = super().pop(key, default)
                self.after_mutation()
                return value

        conn = self.conn
        interrupt = KeyboardInterrupt("test-only nested teardown interrupt")
        conn.execute("BEGIN IMMEDIATE")
        try:
            with submit.read_guard(conn, denied=frozenset({"seats"})):
                frames = submit._READ_GUARDS
                outer = frames[conn]
                patched = InterruptOnMutation(frames)
                with mock.patch.object(submit, "_READ_GUARDS", patched):
                    with self.assertRaises(KeyboardInterrupt) as caught:
                        with submit.read_guard(conn, denied=frozenset({"bundles"})):
                            patched.interrupt = interrupt
                    self.assertIs(caught.exception, interrupt)
                    self.assertIs(patched.get(conn), outer)
                    with self.assertRaises(sqlite3.DatabaseError):
                        conn.execute("SELECT count(*) FROM seats").fetchone()
                    with submit.read_guard(conn):
                        with self.assertRaises(sqlite3.DatabaseError):
                            conn.execute("SELECT count(*) FROM bodies").fetchone()
                    self.assertIs(patched.get(conn), outer)
                    with self.assertRaises(sqlite3.DatabaseError):
                        conn.execute("SELECT count(*) FROM seats").fetchone()
        finally:
            conn.rollback()

    def test_run_sender_check_public_seam(self):
        run = submit.run_sender_check
        calls = []
        before = self.counts()
        stale = errors.error_for("E-STORE-BUSY")

        def reader(conn):
            calls.append(conn.execute("SELECT count(*) FROM seats").fetchone())
            self.assertIn(conn, submit._CHECK_FRAMES)

        def writer(conn):
            conn.execute("INSERT INTO caller_marks VALUES ('not allowed')")

        def refuses(conn):
            raise stale

        def closes(conn):
            conn.close()

        def installed(action, table, *_):
            if action == sqlite3.SQLITE_READ and table == "bundles":
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        checked = replace(self.review_ctx, sender_check=reader)

        def check_restored(callback):
            self.assertNotIn(self.conn, submit._CHECK_FRAMES)
            with closing(self.conn.cursor()) as cursor:
                if callback is None:
                    self.assertEqual(cursor.execute("SELECT count(*) FROM bundles").fetchone(),
                                     (before["bundles"],))
                else:
                    with self.assertRaises(sqlite3.DatabaseError):
                        cursor.execute("SELECT count(*) FROM bundles")

        self.conn.set_authorizer(installed)
        self.addCleanup(self.conn.set_authorizer, None)
        self.denied(lambda: run(self.conn, checked, restore_authorizer=None),
                    "E-SYSTEM-REVIEW-REFUSED",
                    reason="the sender check requires an open transaction")
        check_restored(installed)
        self.assertEqual(calls, [])
        self.conn.execute("BEGIN IMMEDIATE")
        self.denied(lambda: run(self.conn, self.review_ctx, restore_authorizer=None),
                    "E-SYSTEM-REVIEW-REFUSED",
                    reason="the caller context must carry a sender check")
        check_restored(installed)
        self.denied(lambda: run(self.conn, checked, restore_authorizer=object()),
                    "E-SYSTEM-REVIEW-REFUSED",
                    reason="the caller must supply its authorizer callback or None")
        check_restored(installed)
        self.assertTrue(self.conn.in_transaction)
        self.assertEqual(calls, [])
        self.conn.set_authorizer(None)

        def preflight_refuses(connection=self.conn):
            self.denied(lambda: run(connection, checked, restore_authorizer=None),
                        "E-SYSTEM-REVIEW-REFUSED",
                        reason="the sender check requires a raw connection outside guards and hooks")

        preflight_refuses(submit.local_guarded(self.conn))
        with submit.read_guard(self.conn):
            preflight_refuses()
            with self.assertRaises(sqlite3.DatabaseError):
                self.conn.execute("SELECT body FROM bodies").fetchall()
        with submit._hook_frame(self.conn, self.review_ctx, "public-check-test"):
            preflight_refuses()
            with self.assertRaises(sqlite3.DatabaseError):
                self.conn.execute("SELECT body FROM bodies").fetchall()
        submit._run_sender_check(self.conn, replace(
            self.review_ctx, sender_check=lambda conn: preflight_refuses(conn)))
        self.assertEqual(calls, [])
        check_restored(None)

        for callback in (None, installed):
            with self.subTest(callback=callback):
                self.conn.set_authorizer(callback)
                run(self.conn, checked, restore_authorizer=callback)
                check_restored(callback)
                self.assertTrue(self.conn.in_transaction)
                with self.assertRaisesRegex(sqlite3.DatabaseError, "not authorized"):
                    run(self.conn, replace(checked, sender_check=writer),
                        restore_authorizer=callback)
                check_restored(callback)
                self.assertTrue(self.conn.in_transaction)
                with self.assertRaises(errors.EngineError) as caught:
                    run(self.conn, replace(checked, sender_check=refuses),
                        restore_authorizer=callback)
                self.assertIs(caught.exception, stale)
                check_restored(callback)
                self.assertTrue(self.conn.in_transaction)
        self.conn.set_authorizer(None)
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.counts(), before)
        self.assertEqual(self.conn.execute("SELECT value FROM caller_marks").fetchall(), [])
        self.conn.rollback()

        with closing(sqlite3.connect(":memory:")) as closed_by_check:
            closed_by_check.execute("BEGIN")
            with self.assertRaisesRegex(sqlite3.ProgrammingError,
                                        "the sender check closed the store connection"):
                run(closed_by_check, replace(checked, sender_check=closes),
                    restore_authorizer=None)
            self.assertNotIn(closed_by_check, submit._CHECK_FRAMES)

    def test_review_filer_refuses_unknown_or_foreign_bundle(self):
        self._check_refused_bundles(compare_notice=False)

    def _check_refused_bundles(self, *, compare_notice):
        self.conn.execute("BEGIN IMMEDIATE")
        before = self.counts()
        bundles = self.conn.execute("SELECT * FROM bundles ORDER BY id").fetchall()
        for name in ("absent", "foreign-only"):
            with self.subTest(bundle=name):
                self._refusal_pair(compare_notice, bundle=name)
                self.assertEqual(self.counts(), before)
                self.assertEqual(
                    self.conn.execute("SELECT * FROM bundles ORDER BY id").fetchall(), bundles)
                self.assertTrue(self.conn.in_transaction)
        self.conn.rollback()


    def test_review_filer_bytes_unchanged(self):
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            with mock.patch.object(submit, "_admit", wraps=submit._admit) as admit:
                self.file()
            admit.assert_called_once()
            data = admit.call_args.args[2]
            self.assertEqual(data, (
                f"KIND: REVIEW\nTO: {fixture.IMPL.address}\nBUNDLE: review-bundle\n"
                "NEEDS: review\nSUBJECT: Review requested\n\nFirst line\nSecond line\n"
            ).encode("utf-8"))
        finally:
            self.conn.rollback()
