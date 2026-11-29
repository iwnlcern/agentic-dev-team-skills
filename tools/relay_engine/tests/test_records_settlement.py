"""Task 7 restart settlement under the real seal and Store's 5c stand-in."""

from contextlib import closing, contextmanager
from dataclasses import replace
from pathlib import Path
import sqlite3
from unittest import mock

from relay_engine import approval_seal, approvals, claims, lifecycle_outbox, slips
from relay_engine.seal_types import UnreadableEntry
from relay_engine.tests import test_records_slips as slip_fixture
from relay_engine.tests.records_support import (
    ActJobStandIn, RecordsStore, StoreSteps, crash, put_back_in_place,
)
from relay_engine.tests.test_claims import REVIEWER
from relay_engine.tests.test_submit import IMPL, ORCH, PROJECT


class SettlementTests(RecordsStore):
    turn = slip_fixture.RecordsSlipTests.turn
    state = slip_fixture.RecordsSlipTests.state
    entry = slip_fixture.RecordsSlipTests.entry
    revoke = slip_fixture.RecordsSlipTests.revoke
    issued_slip = slip_fixture.RecordsSlipTests.issued_slip
    fail_revoke_commit = slip_fixture.RecordsSlipTests.fail_revoke_commit
    events = slip_fixture.RecordsSlipTests.events
    notices = slip_fixture.RecordsSlipTests.notices

    def setUp(self):
        super().setUp()
        self.snapshots = 0
        slip_fixture.attach_renderer(self, PROJECT, self.path)

    @property
    def path(self):
        return Path(self.conn.execute("PRAGMA database_list").fetchone()[2])

    @property
    def chain(self):
        return approval_seal.current_chain(PROJECT)

    def snapshot(self):
        self.snapshots += 1
        target = self.path.with_name(f"before-{self.snapshots}.sqlite3")
        conn = sqlite3.connect(target)
        try:
            self.conn.backup(conn)
        finally:
            conn.close()
        return target

    def reset(self):
        self.doCleanups()
        self.setUp()

    def restart(self, snapshot=None):
        if snapshot is not None:
            put_back_in_place(self.path, snapshot)
        crash(self)
        slip_fixture.attach_renderer(self, PROJECT, self.path)

    def start(self):
        return StoreSteps(self).start(PROJECT)

    def act(self, branch="work"):
        return ActJobStandIn(self).act(IMPL.seat_id, slips.Effect("commit", "repo-1", branch), self.clock)

    def reserve_revoke(self, sid, *, kinds=None):
        return approvals.record(
            self.conn, PROJECT, "slip-revoked",
            {"slip_id": sid, "reason": "stop", "by_principal": "operator", "surface": "page"},
            declared_kinds=kinds,
        )

    def pending_slip(self, bundle, *, verified):
        # Different underlying byte paths keep Rule H's same-artifact history separate.
        self.plan = self.plan.with_name(f"{bundle}.md")
        self.plan.write_bytes((bundle + "\n").encode())
        _, claim, issued = self.build(bundle=bundle, design=False, verified=verified, issuer=ORCH)
        return claim, self.issued(issued)

    def pending_authority(self):
        _, b = self.pending_slip("b", verified=True)
        a_claim, a = self.pending_slip("a", verified=False)
        return a_claim, a, b

    def open_revocation(self, *, commit=False):
        sid = self.issued_slip()
        before = self.snapshot()
        if commit:
            self.revoke(sid)
            number = self.events("slip-revoked")[-1].number
        else:
            with self.turn():
                number = self.reserve_revoke(sid)
        return sid, number, before

    def bound(self, branch):
        return self.conn.execute("SELECT seat_id, bundle_id FROM branch_bindings"
                                 " WHERE repository_id='repo-1' AND branch=?", (branch,)).fetchone()

    def all_rows(self):
        return tuple(self.conn.iterdump())

    def assert_notice(self, kind, subject, subkind):
        row, = self.conn.execute(
            "SELECT o.subkind, e.kind, e.subject FROM lifecycle_outbox o JOIN lifecycle_outbox_events e"
            " ON e.project_id=o.project_id AND e.position=o.position WHERE o.project_id=?", (PROJECT,),
        ).fetchall()
        self.assertEqual(row, (subkind, kind, subject))

    def test_split_issue_falls_back_regression(self):
        a_claim, a, b = self.pending_authority()
        with self.turn():
            control = self.entry()
        self.assertEqual(control.slip_id, a)
        self.assertEqual(control.outcome, "held")
        with self.turn():
            n = approvals.record(self.conn, PROJECT, "slip-issued", {"slip_id": "aborted-a2"})
        self.restart()
        result = self.start()
        self.assertEqual((result.outcome, result.numbers), ("voided", (n,)))
        with self.turn():
            answer = self.entry()
        self.assertEqual(answer, control)
        self.assertNotEqual(answer.slip_id, b)
        self.assertEqual(claims.verification_state(self.conn, a_claim.relay_id), "pending")
        self.assertEqual(self.state(a), "live")

    def test_settlement_same_with_inplace_copy(self):
        observations = []
        for copy in (False, True):
            if copy:
                self.reset()
            sid, n, before = self.open_revocation(commit=copy)
            self.restart(before if copy else None)
            result = self.start()
            self.assertEqual(result.numbers, (n,))
            self.assertEqual(self.state(sid), "revoked")
            observations.append((result.outcome, result.events[0].kind, self.act().code))
        self.assertEqual(observations, [("rolled-forward", "slip-revoked", "authority.slip-invalid")] * 2)

    def test_declared_pair_voids_whole(self):
        for reserved in (1, 2):
            with self.subTest(reserved=reserved):
                if reserved > 1:
                    self.reset()
                a, b = self.issued_slip(), self.issued(self.build(bundle="other", design=False)[2])
                with self.turn():
                    head = approval_seal.counter_head(PROJECT, self.chain)
                    with self.assertRaises(approvals.RecordsFault) as mixed:
                        self.reserve_revoke(a, kinds=("slip-revoked", "slip-issued"))
                    self.assertEqual(mixed.exception.cause, "authority.declaration-mixed")
                    self.assertEqual(approval_seal.counter_head(PROJECT, self.chain), head)
                    first = self.reserve_revoke(a, kinds=("slip-revoked", "slip-revoked"))
                    if reserved == 2:
                        second = self.reserve_revoke(b)
                self.restart()
                result = self.start()
                self.assertEqual(result.numbers, (first,) if reserved == 1 else (first, second))
                expected = "live" if reserved == 1 else "revoked"
                self.assertEqual((self.state(a), self.state(b)), (expected, expected))
                self.assertEqual(result.outcome, "voided" if reserved == 1 else "rolled-forward")

    def test_bound_branch_unchanged_by_settlement(self):
        _, b = self.pending_slip("b", verified=True)
        self.assertEqual(self.act("bound-b").slip_id, b)
        _, a = self.pending_slip("a", verified=True)
        self.assertEqual(self.act("bound-a").slip_id, a)
        control = (self.bound("bound-a"), self.bound("bound-b"))
        with self.turn():
            approvals.record(self.conn, PROJECT, "slip-issued", {"slip_id": "aborted-a2"})
        self.restart()
        self.assertEqual(self.start().outcome, "voided")
        self.assertEqual((self.bound("bound-a"), self.bound("bound-b")), control)
        self.assertEqual((self.act("bound-a").slip_id, self.act("bound-b").slip_id), (a, b))

    def test_same_bundle_history_after_void(self):
        _, claim, original = self.build(design=False)
        older = self.issued(original)
        # Reproduce imported A-2's multiple live slips through real admissions;
        # disable only the supersession step for the second historic admission.
        with mock.patch.object(slips, "_supersede", return_value=[]):
            current = self.issued(self.issue(claim, ORCH))
        self.assertNotEqual(older, current)
        self.assertEqual(self.act().slip_id, current)
        with self.turn():
            approvals.record(self.conn, PROJECT, "slip-issued",
                             {"slip_id": "aborted-newest", "supersedes": [current, older]})
        self.restart()
        self.assertEqual(self.start().outcome, "voided")
        self.assertEqual(self.act().slip_id, current)
        self.revoke(current)
        self.assertEqual(self.act().slip_id, older)

    def test_objection_rolls_forward_interrupted(self):
        _, claim = self.claim()
        self.verify(claim)
        before = self.snapshot()
        reply = self.verify(claim, "must-revise", sender=REVIEWER)
        n = self.events("verification-objected")[-1].number
        self.restart(before)
        self.assertIsNone(self.conn.execute("SELECT 1 FROM relays WHERE id=?", (reply.relay_id,)).fetchone())
        result = self.start()
        self.assertEqual(result.numbers, (n,))
        self.assertEqual(result.events[0].kind, "verification-interrupted")
        with closing(self.conn.execute(
                "SELECT project_id, chain_id, event_number FROM verification_answers"
                " WHERE claim_relay_id=? AND reply_relay_id=? AND verdict='interrupted'",
                (claim.relay_id, reply.relay_id))) as answer:
            self.assertEqual(answer.fetchall(), [(PROJECT, self.chain, n)])
        self.assertEqual(claims.verification_state(self.conn, claim.relay_id), "objected")
        self.verify(claim)
        self.assertEqual(claims.verification_state(self.conn, claim.relay_id), "approved")

    def test_out_of_shape_takes_question(self):
        for variant in ("broken", "gap", "disagreement", "missing-row"):
            with self.subTest(variant=variant):
                if variant != "broken":
                    self.reset()
                sid, n, _ = self.open_revocation()
                entries = approval_seal.reservations_above
                def unusable(project, chain, highest):
                    entry, = entries(project, chain, highest)
                    if variant == "broken":
                        return (UnreadableEntry(n, "fixture"),)
                    if variant == "gap":
                        return ()
                    if variant == "disagreement":
                        return (replace(entry, declared_kinds=("branch-bound",)),)
                    return (replace(entry, payload={**entry.payload, "slip_id": "absent"}),)
                self.restart()
                before = self.all_rows()
                with mock.patch.object(approval_seal, "reservations_above", side_effect=unusable):
                    self.assertEqual(self.start().outcome, "question")
                    self.assertEqual(self.all_rows(), before)
                    self.assertEqual(self.act().code, "authority.reservation-unresolved")
                with self.turn():
                    answer = approvals.settle_open(self.conn, PROJECT, self.chain, answer_no=True)
                    self.assertEqual((answer.outcome, answer.numbers), ("voided", (n,)))
                    approvals.note_settlement(self.conn, PROJECT, self.chain)
                    approvals.commit(self.conn)
                self.assertEqual(self.state(sid), "live")

    def test_two_orphans_never_settle(self):
        a_claim, a, b = self.pending_authority()
        before = self.snapshot()
        with mock.patch.object(slips, "_supersede", return_value=[]):
            self.issue(a_claim, ORCH)
        self.assertEqual(self.revoke(a).outcome, "allow")
        self.restart(before)
        rows = self.all_rows()
        self.assertEqual(self.start().outcome, "question")
        self.assertEqual(self.all_rows(), rows)
        answer = self.act()
        self.assertEqual(answer.code, "authority.reservation-unresolved")
        self.assertNotEqual(answer.slip_id, b)

    def test_foreign_open_number_while_running(self):
        sid, n, _ = self.open_revocation()
        self.restart()
        with self.turn():
            with self.assertRaises(approvals.RecordsFault) as held:
                self.reserve_revoke(sid)
            self.assertEqual(held.exception.cause, "authority.reservation-unresolved")
            self.assertEqual(approval_seal.counter_head(PROJECT, self.chain), n)
        self.assertEqual(self.act().code, "authority.reservation-unresolved")
        self.assertEqual(self.events("void"), [])

    def test_act_held_until_settlement(self):
        sid = self.issued_slip()
        self.assertEqual(self.act().slip_id, sid)
        with self.turn():
            n = self.reserve_revoke(sid)
        self.restart()
        self.assertEqual(self.act().code, "authority.reservation-unresolved")
        self.assertEqual(self.start().numbers, (n,))
        self.assertEqual(self.act().code, "authority.slip-invalid")

    def test_binding_recorded_after_release(self):
        sid = self.issued_slip()
        last = approval_seal.counter_head(PROJECT, self.chain)
        original = slips.act
        def after_write(*args, **kwargs):
            answer = original(*args, **kwargs)
            self.assertEqual(answer.slip_id, sid)
            self.assertIsNotNone(self.bound("work"))
            raise RuntimeError("before savepoint release")
        with mock.patch.object(slips, "act", side_effect=after_write):
            self.assertEqual(self.act().code, "authority.check-unavailable")
        self.assertEqual(approval_seal.counter_head(PROJECT, self.chain), last)
        self.assertIsNone(self.bound("work"))
        self.restart()
        self.assertEqual(self.start().outcome, "nothing-open")
        with self.turn():
            answer = self.entry()
            self.assertEqual(answer.slip_id, sid)
            n = self.events("branch-bound")[-1].number
        self.restart()
        self.assertEqual(self.start().numbers, (n,))
        self.assertIsNotNone(self.bound("work"))
        self.assertEqual(self.act("fresh").slip_id, sid)
        self.assertGreater(self.events("branch-bound")[-1].number, n)

    @contextmanager
    def fail_binding_insert(self):
        write = approvals._write_event
        def fail(conn, project, chain, number, kind, canonical):
            if kind == "branch-bound":
                raise sqlite3.OperationalError("after branch reservation")
            return write(conn, project, chain, number, kind, canonical)
        with mock.patch.object(approvals, "_write_event", side_effect=fail):
            yield

    def test_failure_after_last_reservation_settles_to_staged_commit(self):
        sid = self.issued_slip()
        with self.turn(), self.fail_binding_insert():
            self.assertEqual(self.entry().code, "authority.check-unavailable")
            bound = self.bound("work")
            self.assertIsNotNone(bound)
        self.restart()
        self.assertEqual(self.start().outcome, "rolled-forward")
        self.assertEqual(self.bound("work"), bound)
        with self.fail_binding_insert():
            self.assertEqual(self.act("fresh").outcome, "held")
        self.assertIsNone(self.bound("fresh"))
        original = approvals.void_own_open
        def postpone(*args, **kwargs):
            if kwargs["occasion"] == "prompt":
                raise approvals.RecordsFault("prompt interrupted")
            return original(*args, **kwargs)
        with self.fail_revoke_commit(postpone=postpone), self.assertRaises(approvals.OutcomeUnknown):
            self.revoke(sid)
        self.restart()
        self.assertEqual(self.start().outcome, "rolled-forward")
        self.assertEqual(self.state(sid), "revoked")

    def test_finished_revocation_is_noticed(self):
        _, a, b = self.pending_authority()
        with self.turn():
            self.assertEqual(self.entry().slip_id, a)
        with self.fail_revoke_commit():
            self.assertEqual(self.revoke(a).outcome, "held")
        self.assertEqual(self.notices(), [])
        self.assertEqual(self.state(a), "live")
        with self.turn():
            self.reserve_revoke(a)
        self.restart()
        self.assertEqual(self.start().outcome, "rolled-forward")
        self.assert_notice("slip-revoked", a, "settlement_finished")
        self.restart()
        self.assertEqual(self.start().outcome, "nothing-open")
        self.assert_notice("slip-revoked", a, "settlement_finished")
        self.assertEqual(self.act().slip_id, b)

    def test_finished_binding_is_noticed(self):
        _, b = self.pending_slip("b", verified=True)
        with self.fail_binding_insert():
            self.assertEqual(self.act("failed").outcome, "held")
        self.assertIsNone(self.bound("failed"))
        self.assertEqual(self.notices(), [])
        with self.turn(), self.fail_binding_insert():
            self.assertEqual(self.entry().code, "authority.check-unavailable")
        self.restart()
        self.assertEqual(self.start().outcome, "rolled-forward")
        self.assert_notice("branch-bound", "work (b)", "settlement_finished")
        _, a = self.pending_slip("a", verified=False)
        self.assertEqual(self.act().slip_id, b)
        self.assertEqual(self.act("failed").slip_id, a)

    def test_failed_revocation_voided_before_answer(self):
        sid = self.issued_slip()
        with self.fail_revoke_commit():
            self.assertEqual(self.revoke(sid).outcome, "held")
        with self.fail_binding_insert():
            self.assertEqual(self.act("failed").outcome, "held")
        self.restart()
        self.assertEqual(self.start().outcome, "nothing-open")
        self.assertEqual(self.state(sid), "live")
        self.assertIsNone(self.bound("failed"))
        self.assertEqual(self.notices(), [])
        with self.turn(), self.fail_binding_insert():
            self.assertEqual(self.entry("lost").code, "authority.check-unavailable")
        self.restart()
        self.assertEqual(self.start().outcome, "rolled-forward")
        self.assertIsNotNone(self.bound("lost"))
        with self.turn():
            self.reserve_revoke(sid)
        self.restart()
        self.assertEqual(self.start().outcome, "rolled-forward")
        self.assertEqual(self.state(sid), "revoked")

    def test_failed_void_reports_unknown(self):
        for restart in (False, True):
            if restart:
                self.reset()
            sid = self.issued_slip()
            def refuse(*args, **kwargs):
                if kwargs["occasion"] == "prompt":
                    raise approvals.RecordsFault("fixture-prompt-refused")
                return original(*args, **kwargs)
            original = approvals.void_own_open
            with self.fail_revoke_commit(postpone=refuse), self.assertRaises(approvals.OutcomeUnknown):
                self.revoke(sid)
            if restart:
                self.restart()
                self.assertEqual(self.start().outcome, "rolled-forward")
                self.assert_notice("slip-revoked", sid, "settlement_finished")
            else:
                self.assertEqual(self.act("continue-running").slip_id, sid)
                self.assert_notice("slip-revoked", sid, "settlement_undone")

    def test_settlement_raises_before_return(self):
        for outcome in ("rolled-forward", "voided", "answer-no"):
            with self.subTest(outcome=outcome):
                if outcome != "rolled-forward":
                    self.reset()
                sid = self.issued_slip()
                before = self.snapshot()
                with self.turn():
                    if outcome == "voided":
                        n = approvals.record(self.conn, PROJECT, "slip-issued", {"slip_id": "aborted"})
                    else:
                        n = self.reserve_revoke(sid)
                self.restart()
                observed = []
                drain = approval_seal.drain
                def observed_drain(project, chain, *, through):
                    self.assertFalse(self.conn.in_transaction)
                    self.assertLess(approval_seal.rendered_through(project, chain), n)
                    drain(project, chain, through=through)
                    observed.append(approval_seal.rendered_through(project, chain))
                with mock.patch.object(approval_seal, "drain", side_effect=observed_drain):
                    if outcome == "answer-no":
                        with self.turn():
                            settled = approvals.settle_open(self.conn, PROJECT, self.chain, answer_no=True)
                            entry, = settled.entries
                            lifecycle_outbox.append_settlement_row(
                                self.conn, project_id=PROJECT, outcome="undone", occasion="resolve",
                                chain_id=self.chain, runtime_instance_id=entry.runtime_instance_id,
                                transaction_ordinal=entry.transaction, events=(
                                    lifecycle_outbox.SettledEvent(n, entry.kind, entry.subject),),
                                committed_at_ms=self.clock)
                            approvals.note_settlement(self.conn, PROJECT, self.chain)
                            approvals.commit(self.conn)
                    else:
                        self.assertEqual(self.start().outcome, outcome)
                self.assertEqual(observed, [n])
                post = self.snapshot()
                self.restart(before)
                with self.assertRaises(approvals.RecordsFault) as refused:
                    self.start()
                self.assertEqual(refused.exception.cause, "authority.store-reverted")
                with closing(sqlite3.connect(post)) as saved:
                    self.assertEqual(saved.execute("SELECT COUNT(*) FROM lifecycle_outbox").fetchone(), (1,))

    def test_lost_supersede_brings_back_earlier(self):
        _, claim, original = self.build(design=False)
        first = self.issued(original)
        before = self.snapshot()
        later = self.issued(self.issue(claim, ORCH))
        self.assertEqual(self.state(first), "ended")
        self.restart(before)
        self.assertEqual(self.start().outcome, "voided")
        self.assertEqual(self.state(first), "live")
        self.assertEqual(self.act().slip_id, first)
        self.assert_notice("slip-issued", later, "settlement_undone")

    def test_settle_open_order_and_question_writes_nothing(self):
        a = self.issued_slip()
        b = self.issued(self.build(bundle="second", design=False)[2])
        with self.turn():
            n = self.reserve_revoke(a, kinds=("slip-revoked", "slip-revoked"))
            m = self.reserve_revoke(b)
        self.restart()
        with self.turn():
            decision = approvals.settle_open(self.conn, PROJECT, self.chain)
            self.assertEqual(tuple(e.number for e in decision.entries), (n, m))
            self.assertEqual(tuple(e.number for e in decision.events), (n, m))
        wonky = approval_seal.reservations_above
        def reverse(project, chain, highest):
            return tuple(reversed(wonky(project, chain, highest)))
        with self.turn():
            before = self.all_rows()
            with mock.patch.object(approval_seal, "reservations_above", side_effect=reverse):
                self.assertEqual(approvals.settle_open(self.conn, PROJECT, self.chain).outcome, "question")
            self.assertEqual(self.all_rows(), before)
            with mock.patch.object(approval_seal, "rendered_through", return_value=m):
                with self.assertRaises(approvals.RecordsFault) as held:
                    approvals.settle_open(self.conn, PROJECT, self.chain, answer_no=True)
            self.assertEqual(held.exception.cause, "authority.store-reverted")
            self.assertEqual(self.all_rows(), before)
