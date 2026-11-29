"""Task 10 checks against the real approval-records seal service."""

from unittest import mock

from relay_engine import approval_seal, approvals, claims, errors, guardrail, slips, strings, submit
from relay_engine.seal_types import SealUnusable
from relay_engine.tests import test_records_slips as slip_fixture
from relay_engine.tests.records_support import (
    ActJobStandIn, RecordsStore, StoreSteps, crash, put_back_in_place,
)
from relay_engine.tests.test_claims import REVIEWER, SECOND
from relay_engine.tests.test_submit import IMPL, PLANNER, PROJECT, draft


class RecordsFolderTests(RecordsStore):
    chain = slip_fixture.RecordsSlipTests.chain
    path = slip_fixture.RecordsSlipTests.path
    events = slip_fixture.RecordsSlipTests.events
    snapshot = slip_fixture.RecordsSlipTests.snapshot
    turn = slip_fixture.RecordsSlipTests.turn
    state = slip_fixture.RecordsSlipTests.state
    revoke = slip_fixture.RecordsSlipTests.revoke
    entry = slip_fixture.RecordsSlipTests.entry
    issued_slip = slip_fixture.RecordsSlipTests.issued_slip

    def setUp(self):
        super().setUp()
        slip_fixture.attach_renderer(self, PROJECT, self.path)

    def bound_slip(self):
        sid = self.issued_slip()
        answer = ActJobStandIn(self).act(
            IMPL.seat_id, slips.Effect("commit", "repo-1", "work"), self.clock,
        )
        self.assertEqual((answer.outcome, answer.slip_id), ("allow", sid))
        high_water = self.events()[-1].number
        approval_seal.drain(PROJECT, self.chain, through=high_water)
        self.assertEqual(approval_seal.rendered_through(PROJECT, self.chain), high_water)
        return sid, high_water

    def unreadable_folder(self):
        return mock.patch.object(
            approval_seal, "rendered_through",
            side_effect=SealUnusable("fixture_folder_unreadable", self.chain),
        )

    def bound_answer(self):
        with self.turn():
            return self.entry()

    def raise_window(self, *, commit_raised):
        sid, high_water = self.bound_slip()
        snapshot = self.snapshot()
        path, chain = self.path, self.chain
        real_execute = approvals._execute
        real_read = approval_seal.rendered_through
        folder_failed = False

        def rendered_through(project, chain_id):
            if folder_failed:
                raise SealUnusable("fixture_folder_unreadable", chain_id)
            return real_read(project, chain_id)

        def commit_then_raise(conn, sql, args=()):
            nonlocal folder_failed
            result = real_execute(conn, sql, args)
            if sql == "COMMIT":
                folder_failed = True
                raise OSError("fixture: COMMIT stored but raised")
            return result

        with mock.patch.object(approval_seal, "rendered_through", side_effect=rendered_through):
            if commit_raised:
                with mock.patch.object(approvals, "_execute", side_effect=commit_then_raise):
                    with self.assertRaises(approvals.OutcomeUnknown):
                        self.revoke(sid)
            else:
                with mock.patch.object(approval_seal, "committed"):
                    self.revoke(sid)
            revoked_at = self.events("slip-revoked")[-1].number
            self.assertEqual(self.state(sid), "revoked")
            self.assertGreater(revoked_at, high_water)
            self.assertEqual(real_read(PROJECT, chain), high_water)
            folder_failed = True
            put_back_in_place(path, snapshot)
            self.assertEqual(self.events()[-1].number, high_water)
            during_fault = self.bound_answer()
        self.assertEqual(approval_seal.rendered_through(PROJECT, chain), high_water)
        after_repair = self.bound_answer()

        crash(self)
        slip_fixture.attach_renderer(self, PROJECT, self.path)
        settlement = StoreSteps(self).start(PROJECT)
        self.assertEqual((settlement.outcome, settlement.numbers), ("rolled-forward", (revoked_at,)))
        self.assertEqual(self.state(sid), "revoked")
        after_start = self.bound_answer()
        return tuple((answer.outcome, answer.code)
                     for answer in (during_fault, after_repair, after_start))

    def test_putback_in_raise_window_lasts_to_next_start(self):
        for commit_raised, repaired in (
            (True, ("allow", None)),
            (False, ("held", "authority.store-reverted")),
        ):
            with self.subTest(commit_raised=commit_raised):
                if not commit_raised:
                    self.doCleanups()
                    self.setUp()
                self.assertEqual(
                    self.raise_window(commit_raised=commit_raised),
                    (("allow", None), repaired, ("deny", "authority.slip-invalid")),
                )

    def bindings(self):
        return tuple(self.conn.execute(
            "SELECT repository_id, branch, seat_id, bundle_id FROM branch_bindings ORDER BY 1, 2",
        ))

    def assert_unbound_act_held_without_writes(self):
        with self.turn():
            before = self.bindings(), self.events(), approval_seal.counter_head(PROJECT, self.chain)
            answer = self.entry("new-work")
            self.assertEqual(
                (answer.outcome, answer.code, answer.reason, answer.unblocker),
                ("held", "authority.check-unavailable", strings.render("authority-fault"), "operator"),
            )
            self.assertEqual(
                (self.bindings(), self.events(), approval_seal.counter_head(PROJECT, self.chain)),
                before,
            )

    def test_bound_branch_act_answers_while_folder_unusable(self):
        sid, _ = self.bound_slip()
        with self.unreadable_folder():
            answer = self.bound_answer()
            self.assertEqual((answer.outcome, answer.slip_id), ("allow", sid))
            self.assert_unbound_act_held_without_writes()
        answer = ActJobStandIn(self).act(
            IMPL.seat_id, slips.Effect("commit", "repo-1", "new-work"), self.clock,
        )
        self.assertEqual((answer.outcome, answer.slip_id), ("allow", sid))
        self.assertIn("new-work", [row[1] for row in self.bindings()])
        self.assertEqual(self.events()[-1].kind, "branch-bound")

    def test_revoked_slip_denied_while_folder_unusable(self):
        sid, _ = self.bound_slip()
        self.revoke(sid)
        before = self.bindings(), self.events(), approval_seal.counter_head(PROJECT, self.chain)
        with self.unreadable_folder(), self.turn():
            answer = self.entry()
            self.assertEqual((answer.outcome, answer.code), ("deny", "authority.slip-invalid"))
            self.assertEqual(
                (self.bindings(), self.events(), approval_seal.counter_head(PROJECT, self.chain)),
                before,
            )

    def test_putback_while_folder_unusable_until_repair(self):
        for order in ("folder-first", "copy-first"):
            with self.subTest(order=order):
                if order == "copy-first":
                    self.doCleanups()
                    self.setUp()
                sid, high_water = self.bound_slip()
                snapshot = self.snapshot()
                self.revoke(sid)
                number = self.events("slip-revoked")[-1].number
                approval_seal.drain(PROJECT, self.chain, through=number)
                self.assertGreater(number, high_water)
                self.assertEqual(approval_seal.rendered_through(PROJECT, self.chain), number)
                if order == "copy-first":
                    put_back_in_place(self.path, snapshot)
                with self.unreadable_folder():
                    if order == "folder-first":
                        put_back_in_place(self.path, snapshot)
                    self.assertEqual(self.state(sid), "live")
                    answer = self.bound_answer()
                    self.assertEqual((answer.outcome, answer.slip_id), ("allow", sid))
                answer = self.bound_answer()
                self.assertEqual((answer.outcome, answer.code), ("held", "authority.store-reverted"))

    def test_unusable_folder_refuses_narrowing(self):
        sid, high_water = self.bound_slip()
        self.assertEqual(self.state(sid), "live")
        self.assertEqual(self.bound_answer().slip_id, sid)
        before = tuple(self.conn.iterdump())
        with self.unreadable_folder(), self.assertRaises(SealUnusable):
            self.revoke(sid)
        self.assertFalse(self.conn.in_transaction)
        self.assertEqual(tuple(self.conn.iterdump()), before)
        self.assertEqual(approval_seal.counter_head(PROJECT, self.chain), high_water)

    def test_usable_folder_revocation_stays_revoked(self):
        sid, _ = self.bound_slip()
        self.assertEqual(self.revoke(sid).outcome, "allow")
        event = self.events("slip-revoked")[-1]
        approval_seal.drain(PROJECT, self.chain, through=event.number)
        self.assertEqual(approval_seal.rendered_through(PROJECT, self.chain), event.number)
        self.assertEqual(self.state(sid), "revoked")
        answer = self.bound_answer()
        self.assertEqual((answer.outcome, answer.code), ("deny", "authority.slip-invalid"))

    def test_missing_key_numbers_unsealed_and_restores_nothing(self):
        sid, high_water = self.bound_slip()
        folder = approval_seal._installed().folder
        with mock.patch.object(folder, "usable_keys", return_value=()):
            with mock.patch.object(approval_seal, "committed"):
                answer = self.revoke(sid)
            self.assertEqual(answer.outcome, "allow")
            number = self.events("slip-revoked")[-1].number
            self.assertGreater(number, high_water)
            self.assertEqual(approval_seal.counter_head(PROJECT, self.chain), number)
            entry, = approval_seal.reservations_above(PROJECT, self.chain, high_water)
            self.assertEqual((entry.number, entry.kind, entry.sealed),
                             (number, "slip-revoked", False))

    def test_guardrail_refuses_approval_seal_folder(self):
        self.assertIn("approval-seal folder", guardrail.table()["refused_paths"])

    def test_unusable_folder_refuses_every_event(self):
        sid, _ = self.bound_slip()
        _, claim = self.claim()
        request, _ = self.request(claim)
        before = self.events(), self.bindings()
        highest = approval_seal.counter_head(PROJECT, self.chain)
        for verdict in ("approve", "must-revise"):
            with self.subTest(verdict=verdict):
                with self.unreadable_folder(), self.assertRaises(errors.EngineError) as refused:
                    submit.submit(self.conn, self.ctx(REVIEWER), draft(
                        kind="REVIEW", parent=request, verdict=verdict, to=PLANNER.address,
                    ))
                self.assertEqual(refused.exception.code, "E-ADMISSION-HOOK")
        with self.unreadable_folder():
            with self.assertRaises(SealUnusable):
                claims.waive(self.conn, claim.relay_id, "plan", "operator", "fixture waiver",
                             self.clock, surface="page")
            with self.assertRaises(SealUnusable):
                claims.assign_reviewer(self.conn, "t1", SECOND.seat_id, "operator",
                                       self.clock, surface="page")
            answer = self.bound_answer()
            self.assertEqual((answer.outcome, answer.slip_id), ("allow", sid))
            self.assertEqual((self.events(), self.bindings()), before)
            self.assertEqual(approval_seal.counter_head(PROJECT, self.chain), highest)
            self.assertEqual(claims.verification_state(self.conn, claim.relay_id), "pending")
            self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM waivers").fetchone(), (0,))
            self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM reviewer_assignments").fetchone(), (0,))
            self.assert_unbound_act_held_without_writes()
