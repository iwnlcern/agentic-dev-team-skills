"""Read-only, source-scoped P9 flags across project ledgers."""
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
from unittest import mock

from relay_engine import catalogue, held_relays, queries, xproject
from relay_engine.tests.test_submit import FOREIGN, IMPL, PROJECT, PROJECT_Q, Store, draft


class TestCrossProjectLiveness(Store):
    def admit(self, needs="act"):
        reply = self.submit(draft(to=IMPL.address, needs=needs))
        created, digest = self.conn.execute(
            "SELECT created_at, body_sha256 FROM relays WHERE id=?", (reply.relay_id,)
        ).fetchone()
        return reply, created, digest

    def transfer(self, needs="act", role="to", *, delivered=True, sibling=False):
        reply, created, digest = self.admit(needs)
        self.conn.execute(
            "INSERT INTO xproject_transfers VALUES (?, ?, ?, 'delivered', NULL, ?, ?, ?)",
            (reply.relay_id, PROJECT_Q, digest, created, created, reply.handle))
        parties = [(FOREIGN.seat_id, FOREIGN.address, role)]
        if sibling:
            parties.append(("seat-sibling", "v3-other.planner@q", "to"))
        self.conn.executemany(
            "INSERT INTO xproject_recipients VALUES (?, ?, ?, ?, ?, NULL)",
            [(reply.relay_id, PROJECT_Q, *party) for party in parties])
        if delivered:
            self.conn.execute("INSERT INTO xproject_deliveries VALUES (?, ?, ?, ?)",
                              (reply.relay_id, PROJECT_Q, digest, created))
        self.conn.commit()
        return reply, created

    def foreign_flags(self, now, waiting=None):
        flags = queries.unopened_flags(
            self.conn, PROJECT, now, unopened_ms=10, foreign_waiting=waiting or {})
        return [flag for flag in flags if flag.seat_id == FOREIGN.address]

    @staticmethod
    def key(relay, seat=FOREIGN.seat_id, source=PROJECT):
        return source, relay.relay_id, seat

    def confirm(self, *keys):
        return queries.confirm_foreign_candidates(self.conn, PROJECT_Q, keys)

    @staticmethod
    def work(relay_id="a", created=100, *, source=PROJECT, handle=1, needs="act"):
        return queries.ConfirmedForeignWork(source, relay_id, handle, needs, created)

    def idle(self, work=(), *, now=200, clipped=(), unavailable=(), waiting=()):
        return queries.liveness_flags(
            self.conn, PROJECT_Q, now, unopened_ms=10, idle_ms=100,
            operator_waiting=frozenset(waiting), foreign_waiting={},
            foreign_work={FOREIGN.seat_id: work}, clipped_seats=frozenset(clipped),
            unavailable_seats=frozenset(unavailable))

    def test_foreign_to_unopened_flags_on_sender(self):
        relay, created = self.transfer(delivered=False)
        self.transfer(role="cc")
        self.transfer(needs="none")
        self.assertEqual(self.foreign_flags(created + 9), [])
        self.assertEqual(self.foreign_flags(created + 100),
                         [queries.Flag("unopened", relay.relay_id, relay.handle, FOREIGN.address,
                                       created, created, PROJECT)])
        self.conn.execute("UPDATE xproject_recipients SET opened_at=? WHERE relay_id=?",
                          (created + 110, relay.relay_id))
        self.assertEqual(self.foreign_flags(created + 120), [])

    def test_refused_transfer_never_unopened(self):
        party = held_relays.Recipient(FOREIGN.seat_id, FOREIGN.address, "to")
        active = held_relays.ReceiverFacts("active", False, "present")
        stopped = held_relays.ReceiverFacts("active", True, "not_read")
        absent = held_relays.ReceiverFacts("not_active", False, "not_read")
        eligible = set()
        latest_admission = self.clock
        for decision, facts, state in (("denied", active, "denied"),
                                       ("allowed", absent, "returned"),
                                       ("held", active, "held"),
                                       ("allowed", stopped, "allowed")):
            relay, created, digest = self.admit()
            latest_admission = max(latest_admission, created)
            result = held_relays.admit(
                self.conn, relay.relay_id, PROJECT_Q, digest, [party], decision, facts, created)
            self.assertEqual(result.state, state)
            if state in {"held", "allowed"}:
                eligible.add(relay.relay_id)
            if state == "denied":
                # An allowed sibling destination must not qualify Q's denied row.
                sibling = held_relays.Recipient("seat-r", "v3-engine.planner@r", "to")
                held_relays.admit(self.conn, relay.relay_id, "cccccccc-cccc-4ccc-8ccc-cccccccccccc",
                                 digest, [sibling], "allowed", stopped, created)
            self.conn.commit()
        flags = self.foreign_flags(latest_admission + 10)
        self.assertCountEqual([flag.relay_id for flag in flags], eligible)

    def test_local_newer_work_wins_over_foreign(self):
        relay, created, _ = self.admit()
        queries.mark_opened(self.conn, relay.relay_id, IMPL.seat_id, created)
        work = {IMPL.seat_id: [self.work(created=created - 10, source=PROJECT_Q)]}
        inside = queries.liveness_flags(
            self.conn, PROJECT, created + 99, idle_ms=100, foreign_work=work)
        self.assertEqual((inside.flags, inside.incomplete), ([], frozenset()))
        at_cutoff = queries.liveness_flags(
            self.conn, PROJECT, created + 100, idle_ms=100, foreign_work=work)
        self.assertEqual(at_cutoff.flags, [
            queries.Flag("idle", relay.relay_id, relay.handle, IMPL.seat_id,
                         created, created, PROJECT)])

    def test_foreign_work_respects_local_question_without_snapshot(self):
        work = {FOREIGN.seat_id: [self.work(created=self.clock - 100)]}
        now = self.clock + 100
        initial = queries.liveness_flags(self.conn, PROJECT_Q, now, idle_ms=100,
                                        foreign_work=work)
        self.assertEqual([f.seat_id for f in initial.flags], [FOREIGN.seat_id])
        self.submit(draft(kind="QUESTION", to="operator", needs="answer"), sender=FOREIGN)
        waiting = queries.liveness_flags(self.conn, PROJECT_Q, now, idle_ms=100,
                                        foreign_work=work)
        self.assertEqual((waiting.flags, waiting.incomplete), ([], frozenset()))

    def test_confirm_inside_caller_snapshot(self):
        relay, _ = self.transfer()
        key = self.key(relay)
        expected = self.confirm(key, (PROJECT, "missing", FOREIGN.seat_id))
        self.assertIn(key, expected.confirmed)
        self.conn.execute("PRAGMA query_only = ON").close()
        self.conn.execute("BEGIN").close()
        self.addCleanup(self.conn.rollback)
        trace = []
        self.conn.set_trace_callback(trace.append)
        try:
            self.assertEqual(self.confirm(key, (PROJECT, "missing", FOREIGN.seat_id)), expected)
            self.assertTrue(self.conn.in_transaction)
            self.assertFalse(any(sql.lstrip().upper().startswith(("BEGIN", "ROLLBACK", "COMMIT"))
                                 for sql in trace), trace)
        finally:
            self.conn.set_trace_callback(None)

    def test_waiting_seat_never_clipped(self):
        seat = FOREIGN.seat_id
        clipped = frozenset({seat})
        now = self.clock + 100
        self.assertEqual(queries.liveness_flags(
            self.conn, PROJECT_Q, now, idle_ms=100, clipped_seats=clipped).incomplete, clipped)
        self.submit(draft(kind="QUESTION", to="operator", needs="answer"), sender=FOREIGN)
        for snapshot in (None, clipped, frozenset()):
            with self.subTest(snapshot=snapshot):
                opts = {} if snapshot is None else {"operator_waiting": snapshot}
                result = queries.liveness_flags(
                    self.conn, PROJECT_Q, now, idle_ms=100, clipped_seats=clipped, **opts)
                incomplete = clipped if snapshot == frozenset() else frozenset()
                self.assertEqual((result.flags, result.incomplete), ([], incomplete))
                unavailable = queries.liveness_flags(
                    self.conn, PROJECT_Q, now, idle_ms=100, clipped_seats=clipped,
                    unavailable_seats=clipped, **opts)
                self.assertEqual((unavailable.flags, unavailable.incomplete), ([], clipped))

    def test_clipped_seat_activity_at_cutoff(self):
        seat = FOREIGN.seat_id
        clipped = frozenset({seat})
        for activity, expected in ((100, clipped), (101, frozenset())):
            with self.subTest(activity=activity):
                queries.note_activity(self.conn, seat, activity)
                result = self.idle(now=200, clipped=clipped)
                self.assertEqual((result.flags, result.incomplete), ([], expected))

    def test_foreign_unopened_respects_receiver_question(self):
        relay, created = self.transfer()
        without = self.foreign_flags(created + 10, {PROJECT: frozenset({FOREIGN.seat_id})})
        self.assertEqual([flag.relay_id for flag in without], [relay.relay_id])
        self.assertEqual(self.foreign_flags(created + 10, {PROJECT_Q: frozenset({FOREIGN.seat_id})}), [])

    def test_confirm_stale_and_confirmed(self):
        live, created = self.transfer(needs="answer")
        undelivered, _ = self.transfer(delivered=False)
        cc, _ = self.transfer(role="cc")
        live_key = self.key(live)
        stale = {self.key(undelivered), self.key(cc), self.key(live, source="wrong-project"),
                 (PROJECT, "missing", FOREIGN.seat_id)}
        result = self.confirm(live_key, *sorted(stale))
        self.assertEqual(result.confirmed, {
            live_key: self.work(live.relay_id, created, handle=live.handle, needs="answer")})
        self.assertEqual(result.stale, stale)
        with mock.patch.object(xproject, "release", return_value=False):
            refused = self.confirm(live_key)
        self.assertEqual(refused.confirmed, {})
        self.assertEqual(refused.stale, {live_key})

    def test_confirm_release_error_raises(self):
        relay, _ = self.transfer()
        for error in (sqlite3.OperationalError("interrupted"), ValueError("no verdict"),
                      RuntimeError("stopped"), KeyboardInterrupt()):
            with self.subTest(error=type(error).__name__):
                with mock.patch.object(xproject, "release", side_effect=error):
                    with self.assertRaises(type(error)) as caught:
                        self.confirm(self.key(relay))
                self.assertIs(caught.exception, error)
                self.assertFalse(self.conn.in_transaction)
        with mock.patch.object(xproject, "release", return_value=None):
            with self.assertRaisesRegex(ValueError, "definite answer"):
                self.confirm(self.key(relay))

        def deny_write(conn, _target):
            try:
                conn.execute("UPDATE xproject_recipients SET opened_at=1").close()
            except sqlite3.DatabaseError:
                return False

        with mock.patch.object(xproject, "release", side_effect=deny_write):
            with self.assertRaisesRegex(ValueError, "definite answer"):
                self.confirm(self.key(relay))
        self.assertIn(self.key(relay), self.confirm(self.key(relay)).confirmed)

    def test_foreign_must_act_counts_toward_idle(self):
        self.assertEqual(self.idle([self.work(needs="review")]).flags, [])
        self.assertEqual(self.idle([self.work()], now=199).flags, [])
        expected = queries.Flag("idle", "a", 1, FOREIGN.seat_id, 100, 100, PROJECT)
        self.assertEqual(self.idle([self.work()]).flags, [expected])
        self.assertEqual(self.idle([self.work()], waiting=[FOREIGN.seat_id]).flags, [])
        queries.note_activity(self.conn, FOREIGN.seat_id, 125)
        self.assertEqual(self.idle([self.work()], now=224).flags, [])
        self.assertEqual(self.idle([self.work()], now=225).flags, [
            queries.Flag("idle", "a", 1, FOREIGN.seat_id, 100, 125, PROJECT)])

    def test_clipped_seat_recent_input_complete(self):
        clipped = [FOREIGN.seat_id]
        for age, incomplete in ((100, {FOREIGN.seat_id}), (99, set())):
            with self.subTest(age=age):
                result = self.idle([self.work(created=200-age)], clipped=clipped)
                self.assertEqual(result.flags, [])
                self.assertEqual(result.incomplete, incomplete)
        queries.note_activity(self.conn, FOREIGN.seat_id, 101)
        result = self.idle([self.work()], clipped=clipped)
        self.assertEqual((result.flags, result.incomplete), ([], frozenset()))

    def test_unavailable_seat_stays_incomplete(self):
        seat = FOREIGN.seat_id
        queries.note_activity(self.conn, seat, 101)
        for clipped in ([], [seat]):
            result = self.idle([self.work(created=101)], clipped=clipped, unavailable=[seat])
            self.assertEqual((result.flags, result.incomplete), ([], {seat}))
        self.assertEqual(self.idle([self.work(created=101)]).incomplete, set())

    def test_clipped_never_made_idle(self):
        work = [self.work(created=99)]
        self.assertEqual(len(self.idle(work).flags), 1)
        result = self.idle(work, clipped=[FOREIGN.seat_id])
        self.assertEqual((result.flags, result.incomplete), ([], {FOREIGN.seat_id}))

    def test_confirm_keys_by_receiving_seat(self):
        relay, _ = self.transfer(sibling=True)
        self.conn.execute("DELETE FROM xproject_recipients WHERE relay_id=? AND seat_id=?",
                          (relay.relay_id, FOREIGN.seat_id))
        self.conn.commit()
        original, sibling = self.key(relay), self.key(relay, "seat-sibling")
        result = self.confirm(original, sibling)
        self.assertEqual(set(result.confirmed), {sibling})
        self.assertEqual(result.stale, {original})

    def test_foreign_reply_matches_source(self):
        local = self.submit(draft(to=FOREIGN.address), sender=FOREIGN)
        for kind, ordinal in (("answers", 1), ("ref", 2)):
            self.conn.execute("INSERT INTO foreign_edges VALUES (?, ?, ?, ?, 'a', 1, '#1@p')",
                              (local.relay_id, kind, ordinal, PROJECT))
        self.conn.commit()
        other = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"
        activity, = self.conn.execute(
            "SELECT last_request_at FROM seat_activity WHERE seat_id=?", (FOREIGN.seat_id,)
        ).fetchone()
        # Submitting the reply is activity. Observe the surviving source at the
        # inclusive idle cutoff, not while the seat is still active.
        flags = self.idle([self.work(), self.work(source=other)], now=activity+100).flags
        self.assertEqual([(f.relay_id, f.origin_project_id) for f in flags], [("a", other)])
        self.assertEqual(self.idle([self.work()], now=activity+100).flags, [])

    def test_unopened_flags_unchanged_without_foreign_input(self):
        reply, created = self.transfer()
        now = created + 100
        legacy = queries.unopened_flags(self.conn, PROJECT, now, unopened_ms=10, idle_ms=100)
        self.assertEqual(legacy, [
            queries.Flag("idle", reply.relay_id, reply.handle, IMPL.seat_id, created, created, PROJECT),
            queries.Flag("unopened", reply.relay_id, reply.handle, IMPL.seat_id,
                         created, created, PROJECT)])
        self.assertEqual(queries.liveness_flags(
            self.conn, PROJECT, now, unopened_ms=10, idle_ms=100).flags, legacy)

    def test_foreign_unopened_index_is_partial(self):
        actual = self.conn.execute(
            "SELECT sql FROM sqlite_master WHERE name='xproject_recipients_unopened_to'"
        ).fetchone()
        self.assertIsNotNone(actual)
        self.assertIn("ON xproject_recipients (relay_id)", actual[0])
        self.assertIn("WHERE role = 'to' AND opened_at IS NULL", actual[0])

    def test_flag_reads_write_nothing(self):
        relay, created = self.transfer()
        with (tempfile.TemporaryDirectory() as scratch,
              closing(sqlite3.connect(Path(scratch) / "p.db")) as p,
              closing(sqlite3.connect(Path(scratch) / "q.db")) as q,
              closing(sqlite3.connect(Path(scratch) / "catalogue.db")) as cat):
            self.conn.backup(p)
            self.conn.backup(q)
            catalogue.init_catalogue(cat)
            cat.commit()
            paths = sorted(Path(scratch).glob("*.db"))
            before = [file.read_bytes() for file in paths]
            old_totals = [db.total_changes for db in (p, q, cat)]
            for db in (p, q, cat):
                db.execute("PRAGMA query_only=ON").close()
            key = self.key(relay)
            confirmed = queries.confirm_foreign_candidates(p, PROJECT_Q, [key])
            self.assertIn(key, confirmed.confirmed)
            self.assertTrue(queries.unopened_flags(p, PROJECT, created+10,
                                                   unopened_ms=10, foreign_waiting={}))
            self.assertTrue(queries.liveness_flags(
                q, PROJECT_Q, created+100, idle_ms=100,
                foreign_work={FOREIGN.seat_id: [confirmed.confirmed[key]]}).flags)
            self.assertEqual([db.total_changes for db in (p, q, cat)], old_totals)
            self.assertEqual([file.read_bytes() for file in paths], before)
