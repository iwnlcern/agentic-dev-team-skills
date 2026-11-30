"""Task 6 claim events and the answers derived from those events."""

from dataclasses import replace
import os
from pathlib import Path
import sqlite3
import unittest
from unittest import mock

from relay_engine import approval_seal, approvals, claims, errors, slips, submit
from relay_engine.tests import test_schema
from relay_engine.tests.records_support import RecordsStore
from relay_engine.tests.test_claims import ClaimStore, REVIEWER, SECOND
from relay_engine.tests.test_records_slips import attach_renderer
from relay_engine.tests.test_submit import OTHER, PLANNER, PROJECT, draft


class ClaimRecordsTests(RecordsStore):
    def setUp(self):
        super().setUp()
        path = Path(self.conn.execute("PRAGMA database_list").fetchone()[2])
        attach_renderer(self, PROJECT, path)

    def events(self, kind):
        chain = approval_seal.current_chain(PROJECT)
        return [row for row in approvals.events_after(self.conn, PROJECT, chain, -1)
                if row.kind == kind]

    def send_reply(self, claim, sender=REVIEWER, verdict="approve", *, hook=True):
        request, _ = self.request(claim)
        return self.reply_to(request, sender, verdict, hook=hook)

    def reply_to(self, request, sender, verdict, *, hook=True):
        ctx = self.ctx(sender)
        if not hook:
            ctx = replace(ctx, after_admit=None, after_rollback=None)
        return submit.submit(self.conn, ctx, draft(
            kind="REVIEW", parent=request, verdict=verdict, to=PLANNER.address))

    def add_member(self, conn, ctx, data):
        return self.file_system_relay(conn, ctx, data.replace(
            b"NEEDS: review\n", ("CC: " + OTHER.address + "\nNEEDS: review\n").encode()))

    def claim_with_other_member(self):
        self.file_system_relay = submit.file_system_relay
        with mock.patch.object(submit, "file_system_relay", side_effect=self.add_member):
            return self.claim()[1]

    def answer_rows(self, claim):
        return self.conn.execute(
            "SELECT request_relay_id, reply_relay_id, sender_seat_id, verdict, event_number"
            " FROM verification_answers WHERE claim_relay_id=? ORDER BY event_number",
            (claim.relay_id,),
        ).fetchall()

    def waive(self, claim, words="skip"):
        return claims.waive(self.conn, claim.relay_id, "plan", "operator", words,
                            self.clock, surface="page")

    def test_live_answer_counts_through_its_event(self):
        claim = self.claim_with_other_member()
        orphan = self.send_reply(claim, hook=False)
        self.assertIsNotNone(self.relay(orphan.relay_id))
        self.assertEqual(self.state(claim), "pending")
        self.send_reply(claim, OTHER)
        self.assertEqual(self.answer_rows(claim), [])
        reply = self.send_reply(claim)
        event, = self.events("verification-approved")
        self.assertEqual(self.answer_rows(claim), [
            (self.request(claim)[0], reply.relay_id, REVIEWER.seat_id, "approve", event.number)])
        self.assertEqual(self.state(claim), "approved")

    def test_reader_matches_a2_on_live_histories(self):
        expected = {"approve": "approved", "must-revise": "objected"}
        for verdicts in ((), ("approve",), ("must-revise",),
                         ("approve", "must-revise"), ("must-revise", "approve")):
            with self.subTest(verdicts=verdicts):
                _, claim = self.claim()
                req, seat = self.request(claim)
                for verdict in verdicts:
                    self.clock += 1
                    self.send_reply(claim, verdict=verdict)
                row = self.conn.execute(
                    "SELECT verdict FROM relays WHERE parent_id=? AND sender_seat_id=? "
                    "AND kind='REVIEW' AND verdict IS NOT NULL ORDER BY created_at DESC LIMIT 1",
                    (req, seat),
                ).fetchone()
                self.assertEqual(self.state(claim), expected[row[0]] if row else "pending")
                self.assertEqual(len(self.answer_rows(claim)), len(verdicts))
                self.waive(claim)
                self.assertEqual(self.state(claim), "waived")

    def test_reply_matched_by_parent_and_sender(self):
        claim = self.claim_with_other_member()
        other = self.send_reply(claim, OTHER)
        self.assertIsNotNone(self.relay(other.relay_id))
        self.assertEqual(self.answer_rows(claim), [])
        unrelated = self.submit(draft(kind="REVIEW", needs="review", to=REVIEWER.address))
        self.reply_to(unrelated.relay_id, REVIEWER, "must-revise")
        self.assertEqual(self.answer_rows(claim), [])
        reply = self.send_reply(claim, verdict="must-revise")
        event, = self.events("verification-objected")
        self.assertEqual(self.answer_rows(claim), [
            (self.request(claim)[0], reply.relay_id, REVIEWER.seat_id, "must-revise", event.number)])

    def test_repeated_waive_names_existing(self):
        _, claim = self.claim()
        first = self.waive(claim, "first words")
        again = self.waive(claim, "different words must not replace the waiver")
        self.assertEqual(first, again)
        row, = self.conn.execute(
            "SELECT words FROM waivers WHERE claim_relay_id=?", (claim.relay_id,)).fetchall()
        self.assertEqual(row, ("first words",))
        self.assertIn("first words", repr(again))
        self.assertEqual(len(self.events("waiver")), 1)
        self.assertEqual(self.state(claim), "waived")

    def test_outcome_path_after_unknown(self):
        for writer in ("revoke", "waive", "assign"):
            for branch in ("void-stored", "void-open", "original-stored"):
                with self.subTest(writer=writer, branch=branch):
                    self.doCleanups()
                    self.setUp()
                    if writer == "revoke":
                        slip_id = self.issued(self.build(design=False)[2])
                        call = lambda: slips.revoke(self.conn, slip_id, "operator", "stop",
                                                    self.clock, surface="page")
                        rows = lambda: self.conn.execute(
                            "SELECT state FROM slips WHERE id=?", (slip_id,)).fetchall()
                        final = [("revoked",)]
                    elif writer == "waive":
                        _, claim = self.claim()
                        call = lambda: self.waive(claim)
                        rows = lambda: self.conn.execute(
                            "SELECT words FROM waivers WHERE claim_relay_id=?",
                            (claim.relay_id,)).fetchall()
                        final = [("skip",)]
                    else:
                        call = lambda: claims.assign_reviewer(
                            self.conn, "t1", SECOND.seat_id, "operator", self.clock, surface="page")
                        rows = lambda: self.conn.execute(
                            "SELECT seat_id FROM reviewer_assignments WHERE team_instance_id='t1'").fetchall()
                        final = [(SECOND.seat_id,)]
                    execute = approvals._execute
                    calls = []
                    def fail(conn, sql, args=()):
                        if sql == "COMMIT":
                            calls.append(sql)
                            stored = ((len(calls) == 1 and branch == "original-stored")
                                      or (len(calls) == 2 and branch == "void-stored"))
                            if stored:
                                execute(conn, sql, args)
                            raise sqlite3.OperationalError("fixture ambiguous COMMIT")
                        return execute(conn, sql, args)
                    with mock.patch.object(approvals, "_execute", side_effect=fail):
                        with self.assertRaises(approvals.OutcomeUnknown):
                            call()
                    self.assertFalse(self.conn.in_transaction)
                    call()
                    self.assertEqual(rows(), final)
                    notices = self.conn.execute(
                        "SELECT subkind FROM lifecycle_outbox WHERE subkind='settlement_undone'").fetchall()
                    self.assertEqual(len(notices), int(branch == "void-open"))

    def test_standalone_claim_hook_records_and_rolls_back(self):
        self.ctx = ClaimStore.ctx.__get__(self)
        _, claim = self.claim()
        before, = self.events("claim-recorded")
        self.assertEqual(before.payload["claim_relay_id"], claim.relay_id)
        _, allowed = self.claim()
        self.send_reply(allowed)
        self.assertEqual(len(self.answer_rows(allowed)), 1)
        original = claims.on_admitted_claims
        def fault(conn, admitted, data, ctx):
            original(conn, admitted, data, ctx)
            raise RuntimeError("after reply reservation")
        data = draft(kind="REVIEW", parent=self.request(claim)[0], verdict="must-revise",
                     to=PLANNER.address)
        with self.assertRaises(errors.EngineError) as held:
            submit.submit(self.conn, replace(self.ctx(REVIEWER), after_admit=fault), data)
        self.assertEqual(held.exception.code, "E-ADMISSION-HOOK")
        self.assertEqual(self.answer_rows(claim), [])
        self.assertEqual(self.events("verification-objected"), [])
        self.assertEqual(len(self.events("void")), 1)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM lifecycle_outbox WHERE subkind='settlement_undone'").fetchone(), (0,))
        with self.assertRaises(errors.EngineError):
            ctx = self.ctx(REVIEWER)
            submit.submit(self.conn, replace(ctx, after_admit_writes=ctx.after_admit_writes - {"authority_events"}),
                          data)


    def rechain(self):
        predecessor = approval_seal.current_chain(PROJECT)
        entries = approvals.events_after(self.conn, PROJECT, predecessor, -1)
        self.conn.execute("BEGIN IMMEDIATE").close()
        successor = approvals.mint_chain(
            self.conn, PROJECT, predecessor=(predecessor, entries[-1].number), job_id=None)
        self.conn.commit()
        path = self.conn.execute("PRAGMA database_list").fetchone()[2]
        fd = os.open(path, os.O_RDONLY)
        try:
            approval_seal.set_current(PROJECT, successor, ledger_fd=fd,
                                      expected=predecessor, bind="first")
        finally:
            os.close(fd)
        return predecessor, successor

    def check_rechained_answer(self, *, same_number):
        _, claim = self.claim()
        older = self.send_reply(claim)
        approval, = self.events("verification-approved")
        chain_a, chain_b = self.rechain()
        self.assertEqual(approval.chain_id, chain_a)
        if same_number:
            for _ in range(approval.number - 1):
                self.clock += 1
                self.claim()
        self.clock += 1
        newer = self.send_reply(claim, verdict="must-revise")
        self.assertIsNotNone(self.relay(newer.relay_id))
        objection, = self.events("verification-objected")
        self.assertEqual(objection.chain_id, chain_b)
        if same_number:
            self.assertEqual(objection.number, approval.number)
        else:
            self.assertLess(objection.number, approval.number)
        self.assertEqual(self.state(claim), "objected")
        rows = self.conn.execute(
            "SELECT reply_relay_id, project_id, chain_id, event_number FROM verification_answers"
            " WHERE claim_relay_id=?", (claim.relay_id,)).fetchall()
        self.assertCountEqual(rows, [
            (older.relay_id, PROJECT, chain_a, approval.number),
            (newer.relay_id, PROJECT, chain_b, objection.number),
        ])

    def test_later_objection_on_newer_chain_decides(self):
        self.check_rechained_answer(same_number=False)

    def test_equal_numbers_on_two_chains_both_recorded(self):
        self.check_rechained_answer(same_number=True)

    def test_answer_names_a_real_event(self):
        _, claim = self.claim()
        original_record = approvals.record
        observed = []

        def wrong_number(*args, **kwargs):
            return original_record(*args, **kwargs) + 1000

        def observe(conn, admitted, data, ctx):
            try:
                claims.on_admitted_claims(conn, admitted, data, ctx)
            except sqlite3.IntegrityError as exc:
                observed.append(exc.sqlite_errorcode)
                raise

        ctx = replace(self.ctx(REVIEWER), after_admit=observe,
                      after_admit_writes=claims.CLAIM_WRITES, after_rollback=slips.after_rollback)
        data = draft(kind="REVIEW", parent=self.request(claim)[0], verdict="approve",
                     to=PLANNER.address)
        with mock.patch.object(approvals, "record", side_effect=wrong_number):
            with self.assertRaises(errors.EngineError) as refused:
                submit.submit(self.conn, ctx, data)
        self.assertEqual(refused.exception.code, "E-ADMISSION-HOOK")
        self.assertEqual(observed, [sqlite3.SQLITE_CONSTRAINT_FOREIGNKEY])
        self.assertEqual(self.answer_rows(claim), [])

    def test_broken_lineage_fails_closed(self):
        _, claim = self.claim()
        self.conn.execute("BEGIN IMMEDIATE").close()
        approvals.mint_chain(self.conn, PROJECT, predecessor=None, job_id=None)
        self.conn.commit()
        with self.assertRaises(approvals.RecordsFault):
            self.state(claim)

    def test_lineage_head_is_current_chain(self):
        fixture = test_schema.Store()
        self.addCleanup(fixture.doCleanups)
        parent = "aaaaaaaa-0000-4000-8000-000000000001"
        child = "aaaaaaaa-0000-4000-8000-000000000002"
        for ordered in (False, True):
            conn = fixture.connect()
            fixture.relay(conn, "lineage-witness", 1)
            ids = (parent, child) if ordered else (child, parent)
            with mock.patch.object(approvals, "uuid4", side_effect=ids):
                for chain_id in ids:
                    actual = approvals.mint_chain(
                        conn, PROJECT, predecessor=(parent, 0) if chain_id == child else None,
                        job_id=None)
                    self.assertEqual(actual, chain_id)
            conn.commit()
            self.assertEqual(approvals._current_chain(conn, PROJECT), ids[-1])
            if ordered:
                self.assertEqual(claims.verification_state(conn, "lineage-witness"), "pending")
            else:
                with self.assertRaises(approvals.RecordsFault):
                    claims.verification_state(conn, "lineage-witness")


if __name__ == "__main__":
    unittest.main()
