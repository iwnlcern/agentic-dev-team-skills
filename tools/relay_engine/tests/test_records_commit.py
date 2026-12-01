"""Transaction and settlement boundaries on a case-owned real seal."""

from contextlib import contextmanager
import sqlite3
import threading
import unittest
from unittest import mock

from relay_engine import approval_seal, approvals, authority
from relay_engine.tests.records_support import ActJobStandIn, FakeCommit, RecordsStore, StoreSteps


class RecordsCommitTests(unittest.TestCase):
    def setUp(self):
        self.store = RecordsStore()
        self.addCleanup(self.store.doCleanups)
        self.store.setUp()
        self.conn = self.store.conn
        self.project, self.chain = self.conn.execute(
            "SELECT project_id, chain_id FROM approval_chains ORDER BY project_id"
        ).fetchone()
        self.drain = self.enterContext(mock.patch.object(approval_seal, "drain"))

    @contextmanager
    def turn(self):
        self.conn.execute("BEGIN IMMEDIATE").close()
        try:
            yield
        finally:
            if self.conn.in_transaction:
                self.conn.rollback()

    def record(self, *, declared=None):
        return approvals.record(self.conn, self.project, "slip-revoked",
                                {"slip_id": "fixture-slip"}, declared_kinds=declared)

    def rows(self):
        return [(row.number, row.kind) for row in
                approvals.events_after(self.conn, self.project, self.chain, -1)]

    def void(self, occasion, transaction=None):
        return approvals.void_own_open(self.conn, self.project, occasion=occasion,
                                       transaction=transaction)

    def open_attempt(self):
        with self.turn():
            number = self.record()
        entry, = approval_seal.reservations_above(self.project, self.chain, number - 1)
        return entry

    def test_reserved_attempt_names_the_reserving_turn(self):
        with self.turn():
            number = self.record()
            entry, = approval_seal.reservations_above(self.project, self.chain, number - 1)
            self.assertEqual(approvals.reserved_attempt(self.conn),
                             approvals.AttemptToken(self.project, self.chain, entry.transaction))

    def test_reserved_attempt_none_without_reservation(self):
        self.assertIsNone(approvals.reserved_attempt(self.conn))
        with self.turn(), mock.patch.object(approval_seal, "reserve",
                                            side_effect=approvals.RecordsFault("fixture.refusal")) as reserve:
            with self.assertRaisesRegex(approvals.RecordsFault, "fixture.refusal"):
                self.record()
            reserve.assert_called_once()
            self.assertIsNone(approvals.reserved_attempt(self.conn))

    def test_reserved_attempt_none_after_commit_or_rollback(self):
        for committed in (True, False):
            with self.subTest(committed=committed), self.turn():
                self.record()
                self.assertIsNotNone(approvals.reserved_attempt(self.conn))
                if committed:
                    approvals.commit(self.conn)
                else:
                    self.conn.rollback()
                self.assertIsNone(approvals.reserved_attempt(self.conn))

    def test_reserved_attempt_survives_unable_turn_until_rollback(self):
        with self.turn(), mock.patch.object(approvals, "_write_event",
                                           side_effect=sqlite3.OperationalError("fixture event insert")):
            with self.assertRaisesRegex(sqlite3.OperationalError, "fixture event insert"):
                self.record()
            entry, = approval_seal.reservations_above(self.project, self.chain, 0)
            self.assertEqual(approvals.reserved_attempt(self.conn),
                             approvals.AttemptToken(self.project, self.chain, entry.transaction))
            self.conn.rollback()
            self.assertIsNone(approvals.reserved_attempt(self.conn))

    def test_act_void_begin_failure_returns_outcome_unknown(self):
        refused_begins = []

        def deny_void_begin(action, operation, _name, _database, _trigger):
            if action == sqlite3.SQLITE_TRANSACTION and operation == "BEGIN":
                refused_begins.append(operation)
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        def fail_after_reservation(conn, _seat, _effect, _now_ms):
            self.assertIs(conn, self.conn)
            self.record()
            # Install the denial only after the act's first BEGIN succeeded.
            conn.set_authorizer(deny_void_begin)
            raise approvals.RecordsFault("fixture.act-refused")

        try:
            with (mock.patch.object(authority, "act_entry", side_effect=fail_after_reservation),
                  mock.patch.object(approvals, "void_own_open", wraps=approvals.void_own_open) as void):
                answer = ActJobStandIn(self.store).act("fixture-seat", None, 100)
            self.assertEqual(refused_begins, ["BEGIN"])
            self.assertEqual([call.kwargs["occasion"] for call in void.call_args_list], ["running"])
            self.assertEqual((answer.outcome, answer.code, answer.reason),
                             ("held", "authority.check-unavailable", "the outcome is not yet known"))
            self.assertFalse(self.conn.in_transaction)
            self.assertEqual(self.rows(), [(0, "chain-start")])
        finally:
            self.conn.set_authorizer(None)

    def test_rolled_back_number_below_later_commit_is_voided(self):
        old = self.open_attempt()
        with self.turn():
            new = self.record()
            approvals.commit(self.conn)
        self.assertEqual(self.rows(), [(0, "chain-start"), (old.number, "void"),
                                       (new, "slip-revoked")])
        self.drain.assert_called_once_with(self.project, self.chain, through=new)

    def test_record_refuses_counter_behind_ledger(self):
        with self.turn():
            number = self.record()
            approvals.commit(self.conn)
        with (mock.patch.object(approval_seal, "counter_head", return_value=0),
              mock.patch.object(approval_seal, "mark_broken") as broken,
              mock.patch.object(approval_seal, "reserve") as reserve,
              self.turn(), self.assertRaises(approvals.RecordsFault)):
            self.record()
        broken.assert_called_once_with(self.project, self.chain, cause="counter_behind",
                                       number=number)
        reserve.assert_not_called()

    def test_reverted_ledger_refuses_and_voids_nothing(self):
        with (mock.patch.object(approval_seal, "rendered_through", return_value=1),
              self.turn()):
            with self.assertRaisesRegex(approvals.RecordsFault, "authority.store-reverted"):
                self.void("stop")
        self.assertEqual(self.rows(), [(0, "chain-start")])
        self.drain.assert_not_called()

    def test_prompt_void_after_running_void(self):
        entry = self.open_attempt()
        with self.turn():
            self.assertEqual(tuple(self.void("running")), (entry.number,))
            approvals.commit(self.conn)
        with self.turn():
            self.assertEqual(self.void("prompt", entry.transaction), "already-voided")
            approvals.commit(self.conn)
        self.assertEqual(self.rows(), [(0, "chain-start"), (entry.number, "void")])
        self.drain.assert_called_once()

    def test_void_own_open_occasions(self):
        for occasion in ("running", "stop", "prompt"):
            with self.subTest(occasion=occasion):
                entry = self.open_attempt()
                with self.turn():
                    if occasion == "prompt":
                        self.assertEqual(self.void(occasion, entry.transaction), "voided")
                    else:
                        self.assertEqual(tuple(self.void(occasion)), (entry.number,))
                    approvals.commit(self.conn)
                self.assertEqual(self.rows()[-1], (entry.number, "void"))
        self.assertEqual(self.drain.call_count, 3)

    def test_prompt_void_reaches_lower_open_number(self):
        lower = self.open_attempt()
        with self.turn(), mock.patch.object(approvals, "void_own_open", return_value=()):
            upper_number = self.record()
        upper, = approval_seal.reservations_above(self.project, self.chain, upper_number - 1)
        with self.turn():
            self.assertEqual(self.void("prompt", upper.transaction), "voided")
            approvals.commit(self.conn)
        self.assertEqual(self.rows()[-2:], [(lower.number, "void"), (upper_number, "void")])

    def test_refused_commit_is_voided_in_run(self):
        with self.turn():
            first = self.record(declared=("slip-revoked", "verification-interrupted"))
            with self.assertRaisesRegex(approvals.RecordsFault, "authority.reservation-owed"):
                approvals.commit(self.conn)
        with self.turn():
            second = self.record()
            approvals.commit(self.conn)
        self.assertEqual(self.rows()[-2:], [(first, "void"), (second, "slip-revoked")])

    def test_note_settlement_one_chain(self):
        with self.turn():
            approvals.note_settlement(self.conn, self.project, self.chain)
            with self.assertRaises(approvals.RecordsFault):
                approvals.note_settlement(self.conn, self.project,
                                          "30000000-0000-4000-8000-000000000003")
        self.drain.assert_not_called()
        self.assertEqual(self.rows(), [(0, "chain-start")])

    def test_graceful_stop_leaves_no_open_number(self):
        entry = self.open_attempt()
        with self.turn():
            self.void("stop")
            approvals.commit(self.conn)
        self.assertEqual(self.rows()[-1], (entry.number, "void"))
        self.assertEqual(approval_seal.reservations_above(self.project, self.chain,
                                                         entry.number), ())

    def test_lower_open_number_does_not_hold_the_raise(self):
        entry = self.open_attempt()
        with self.turn(), mock.patch.object(approvals, "void_own_open", return_value=()):
            later = self.record()
        with self.turn():
            self.void("stop")
            approvals.commit(self.conn)
        self.assertEqual(self.rows()[-2:], [(entry.number, "void"), (later, "void")])
        self.drain.assert_called_once_with(self.project, self.chain, through=later)

    def test_commit_raised_resolves_by_events(self):
        wrapped = FakeCommit(self.conn, stores=True, code=sqlite3.SQLITE_IOERR)
        with self.turn():
            number = approvals.record(wrapped, self.project, "slip-revoked",
                                      {"slip_id": "fixture-slip"})
            with self.assertRaisesRegex(sqlite3.OperationalError, "fixture commit raised"):
                approvals.commit(wrapped)
        entry, = approval_seal.reservations_above(self.project, self.chain, number - 1)
        with self.turn():
            approvals.resolve_commit_raised(self.conn, approvals.AttemptToken(
                self.project, self.chain, entry.transaction))
            with self.assertRaises(approvals.RecordsFault):
                self.void("prompt", entry.transaction)
        self.assertEqual(self.rows()[-1], (number, "slip-revoked"))

    def test_marks_dropped_below_high_water(self):
        with self.turn():
            number = self.record()
            approvals.commit(self.conn)
        self.assertTrue(approvals._marks)
        with (mock.patch.object(approval_seal, "rendered_through", return_value=number) as read,
              self.turn()):
            approvals.check_current(self.conn, self.project)
        read.assert_called_once_with(self.project, self.chain)
        self.assertFalse(approvals._marks)

    def test_only_check_current_drops_marks(self):
        with self.turn(), mock.patch.object(approval_seal, "committed") as signal:
            number = self.record()
            approvals.commit(self.conn)
        signal.assert_called_once_with(self.project, self.chain)
        with mock.patch.object(approval_seal, "rendered_through", return_value=number):
            self.assertTrue(approvals._marks)
            with self.turn():
                approvals.check_current(self.conn, self.project)
        self.assertFalse(approvals._marks)

    def test_start_renders_before_reserving(self):
        with self.turn():
            prior = self.record()
            approvals.commit(self.conn)
        observed = []
        reserve = approval_seal.reserve
        with (mock.patch.object(approval_seal, "drain",
                                side_effect=lambda *args, **kw: observed.append(kw["through"])),
              mock.patch.object(approval_seal, "reserve",
                                side_effect=lambda *args, **kw: (
                                    self.assertTrue(observed), reserve(*args, **kw))[1])):
            StoreSteps(self.store).start(self.project)
            with self.turn():
                self.record()
        self.assertEqual(observed, [prior])

    def test_graceful_stop_raises_high_water(self):
        with self.turn():
            number = self.record()
            approvals.commit(self.conn)
        StoreSteps(self.store).graceful_stop()
        self.drain.assert_any_call(self.project, self.chain, through=number)

    def test_commit_mark_has_no_gap(self):
        observed = []

        class ObserveCommit(FakeCommit):
            def execute(wrapper, sql, parameters=()):
                if sql != "COMMIT":
                    return super().execute(sql, parameters)
                cursor = wrapper.conn.execute(sql, parameters)

                def observer():
                    acquired = approvals._mark_mutex.acquire(blocking=False)
                    observed.append(acquired)
                    if acquired:
                        approvals._mark_mutex.release()

                thread = threading.Thread(target=observer)
                thread.start()
                thread.join(2)
                self.assertFalse(thread.is_alive())
                return cursor

        wrapped = ObserveCommit(self.conn, stores=True, code=sqlite3.SQLITE_IOERR)
        with self.turn(), mock.patch.object(approval_seal, "committed") as signal:
            number = approvals.record(wrapped, self.project, "slip-revoked",
                                      {"slip_id": "fixture-slip"})
            approvals.commit(wrapped)
        self.assertEqual(observed, [False])
        self.assertIn((number,), [mark.numbers for mark in approvals._marks.values()])
        signal.assert_called_once_with(self.project, self.chain)

    def test_paused_reserver_blocks_void(self):
        from contextlib import closing

        path = self.conn.execute("PRAGMA database_list").fetchone()[2]
        with closing(sqlite3.connect(path, timeout=0)) as observer, self.turn():
            self.record()
            with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                observer.execute("BEGIN IMMEDIATE").close()
            approvals.commit(self.conn)
            observer.execute("BEGIN IMMEDIATE").close()
            try:
                self.assertFalse(approvals.void_own_open(observer, self.project,
                                                         occasion="running"))
            finally:
                observer.rollback()
