"""Task 5 slip writers, their commit answers, and the high-water proof."""

from contextlib import closing, contextmanager
from dataclasses import replace
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest import mock

from relay_engine import approval_seal, approvals, authority, authority_bench, errors, seal_renderer, slips, submit
from relay_engine.api_principals import OperatorPrincipal
from relay_engine.seal_types import SealUnusable, require_canonical_id
from relay_engine.tests.records_support import RecordsStore, StoreSteps, crash, put_back_in_place
from relay_engine.tests.test_slips import with_repo
from relay_engine.tests.test_submit import IMPL, ORCH, PROJECT, SEATS, draft


def attach_renderer(case, project, path):
    service = approval_seal._installed()
    renderer = seal_renderer.SealRenderer(
        service, store_root=path.parent,
        open_reader=lambda _root, _project: sqlite3.connect(path, isolation_level=None),
        events_after=approvals.events_after, clock_ms=approvals._at_ms,
        tick=lambda _seconds: False, wait=lambda e, seconds: e.wait(seconds), bound_s=5,
    )
    service.attach_renderer(renderer)
    renderer.ledger_opened(project)
    # An opened owner handles explicit drains without racing paused raises.
    case.addCleanup(renderer.stop)
    case.addCleanup(renderer.ledger_closing, project)


class RecordsSlipTests(RecordsStore):
    def setUp(self):
        super().setUp()
        attach_renderer(self, PROJECT, self.path)

    @property
    def chain(self):
        return approval_seal.current_chain(PROJECT)

    @property
    def path(self):
        return Path(self.conn.execute("PRAGMA database_list").fetchone()[2])

    def events(self, kind=None):
        return [e for e in approvals.events_after(self.conn, PROJECT, self.chain, -1)
                if kind is None or e.kind == kind]

    def snapshot(self):
        snapshot = self.path.with_name("before.sqlite3")
        with closing(sqlite3.connect(snapshot)) as copy:
            self.conn.backup(copy)
        return snapshot

    @contextmanager
    def turn(self):
        self.conn.execute("BEGIN IMMEDIATE").close()
        try:
            yield
        finally:
            if self.conn.in_transaction:
                self.conn.rollback()

    def state(self, slip_id):
        return self.conn.execute("SELECT state FROM slips WHERE id=?", (slip_id,)).fetchone()[0]

    def revoke(self, slip_id):
        return slips.revoke(self.conn, slip_id, "operator", "stop", self.clock, surface="terminal")

    def entry(self, branch="work"):
        return authority.act_entry(self.conn, IMPL.seat_id,
                                   slips.Effect("commit", "repo-1", branch), self.clock)

    def issued_slip(self):
        return self.issued(self.build(design=False)[2])

    def notices(self):
        return self.conn.execute("SELECT subkind, occasion, transaction_ordinal "
                                 "FROM lifecycle_outbox ORDER BY position").fetchall()

    @contextmanager
    def fail_revoke_commit(self, *, stores=False, postpone=None):
        execute = approvals._execute
        attempts = []
        def fail_once(conn, sql, args=()):
            if sql == "COMMIT" and not attempts:
                attempts.append(1)
                if stores:
                    execute(conn, sql, args)
                ex = sqlite3.OperationalError("fixture revoke COMMIT")
                ex.sqlite_errorcode = sqlite3.SQLITE_IOERR if stores else sqlite3.SQLITE_BUSY
                raise ex
            return execute(conn, sql, args)
        with mock.patch.object(approvals, "_execute", side_effect=fail_once):
            if postpone is None:
                yield
            else:
                with mock.patch.object(approvals, "void_own_open", side_effect=postpone):
                    yield
        self.assertEqual(attempts, [1])

    def assert_restart_refuses(self, snapshot, *, before_start=True):
        if before_start:
            put_back_in_place(self.path, snapshot)
        crash(self)
        attach_renderer(self, PROJECT, self.path)
        with self.assertRaises(approvals.RecordsFault) as fault:
            StoreSteps(self).start(PROJECT)
        self.assertEqual(fault.exception.cause, "authority.store-reverted")
        self.assertFalse(any(row[0] == "settlement_finished" for row in self.notices()))

    def test_slip_issued_records_supersession(self):
        _, claim, first = self.build(design=False)
        self.plan.write_bytes(b"plan Y\n")
        last_claim = self.answer(self.ask("plan", claim, self.plan), "approve", self.plan)
        self.verify(last_claim)
        count = len(self.events())
        last = self.issue(last_claim)
        event, = self.events()[count:]
        self.assertEqual(event.kind, "slip-issued")
        self.assertEqual(event.payload["slip_id"], self.issued(last))
        self.assertEqual(event.payload["supersedes"], [self.issued(first)])
        self.assertEqual(self.state(self.issued(first)), "ended")

    def test_void_own_open_checks_before_voiding(self):
        sid = self.issued_slip()
        snapshot = self.snapshot()
        self.revoke(sid)
        n = self.events("slip-revoked")[-1].number
        approval_seal.drain(PROJECT, self.chain, through=n)
        put_back_in_place(self.path, snapshot)
        with self.turn():
            initial = self.events()
            for occasion in ("stop", "running", "prompt"):
                with self.subTest(occasion=occasion):
                    with self.assertRaises(approvals.RecordsFault) as failure:
                        approvals.void_own_open(self.conn, PROJECT, occasion=occasion,
                                                transaction=-1 if occasion == "prompt" else None)
                    self.assertEqual(failure.exception.cause, "authority.store-reverted")
            self.assertEqual(self.events(), initial)
            self.assertEqual(self.notices(), [])
            self.assertEqual(self.entry().code, "authority.store-reverted")

    def test_prompt_void_refuses_committed_transaction(self):
        sid = self.issued_slip()
        with self.fail_revoke_commit(stores=True), self.assertRaises(approvals.OutcomeUnknown):
            self.revoke(sid)
        self.assertEqual(self.state(sid), "revoked")
        self.assertEqual(self.events()[-1].kind, "slip-revoked")
        self.assertEqual(self.notices(), [])

    def check_committed_put_back(self, call):
        sid = self.issued_slip()
        snapshot = self.snapshot()
        with mock.patch.object(approval_seal, "committed"):
            self.revoke(sid)
        put_back_in_place(self.path, snapshot)
        with self.turn():
            initial = self.events()
            call(sid)
            self.assertEqual(self.events(), initial)
            self.assertEqual(self.notices(), [])

    def test_committed_ordinal_refuses_void_after_put_back(self):
        def check(sid):
            calls = (lambda: approvals.void_own_open(self.conn, PROJECT, occasion="running"),
                     lambda: approvals.void_own_open(self.conn, PROJECT, occasion="stop"),
                     lambda: approvals.record(self.conn, PROJECT, "slip-revoked", {"slip_id": sid}))
            for call in calls:
                with self.assertRaises(approvals.RecordsFault) as failure:
                    call()
                self.assertEqual(failure.exception.cause, "authority.store-reverted")
            self.assertNotEqual(self.entry().outcome, "allow")
        self.check_committed_put_back(check)

    def test_act_refuses_after_put_back_before_raise(self):
        def check(_sid):
            answer = self.entry()
            self.assertEqual((answer.outcome, answer.code), ("held", "authority.store-reverted"))
            with self.assertRaises(approvals.RecordsFault) as failure:
                approvals.check_current(self.conn, PROJECT)
            self.assertEqual(failure.exception.cause, "authority.store-reverted")
        self.check_committed_put_back(check)

    def test_prompt_void_resolves_its_mark(self):
        sid = self.issued_slip()
        snapshot = self.snapshot()
        with self.fail_revoke_commit(stores=True), self.assertRaises(approvals.OutcomeUnknown):
            self.revoke(sid)
        n = self.events("slip-revoked")[-1].number
        mark, = [m for m in approvals._marks.values() if n in m.numbers]
        self.assertEqual(mark.outcome, "committed")
        put_back_in_place(self.path, snapshot)
        with self.turn():
            self.assertEqual(self.entry().code, "authority.store-reverted")

    def test_check_current_reads_high_water_once(self):
        sid = self.issued_slip()
        snapshot = self.snapshot()
        initial_water = approval_seal.rendered_through(PROJECT, self.chain)
        with mock.patch.object(approval_seal, "committed"):
            self.revoke(sid)
        n = self.events("slip-revoked")[-1].number
        put_back_in_place(self.path, snapshot)
        for first in (initial_water, n):
            with self.subTest(first=first), self.turn(), mock.patch.object(
                approval_seal, "rendered_through", side_effect=[first, n]
            ) as water:
                with self.assertRaises(approvals.RecordsFault) as failure:
                    approvals.void_own_open(self.conn, PROJECT, occasion="running")
                self.assertEqual(failure.exception.cause, "authority.store-reverted")
                water.assert_called_once_with(PROJECT, self.chain)
                self.assertEqual(self.events("void"), [])

    def test_commit_signals_reserving_transaction(self):
        sid = self.issued_slip()
        def after_mark(project, chain):
            number = self.events("slip-revoked")[-1].number
            self.assertTrue(any(number in mark.numbers and mark.outcome == "committed"
                                for mark in approvals._marks.values()))
        with mock.patch.object(approval_seal, "committed", side_effect=after_mark) as signal, \
             mock.patch.object(approval_seal, "drain") as drain:
            self.revoke(sid)
            signal.assert_called_once_with(PROJECT, self.chain)
            drain.assert_not_called()
            signal.reset_mock()
            self.revoke(sid)
            signal.assert_not_called()
            drain.assert_not_called()

    def assert_start_finishes_without_void_raise(self, scenario):
        self.doCleanups()
        self.setUp()
        sid = self.issued_slip()
        snapshot = self.snapshot()
        void = approvals.void_own_open
        def postpone(*args, **kwargs):
            if kwargs["occasion"] == "prompt":
                raise approvals.RecordsFault("fixture-prompt-unavailable")
            return void(*args, **kwargs)
        drain = approval_seal.drain
        def unsafe_drain(project, chain, *, through):
            if scenario == "copy-during-drain":
                put_back_in_place(self.path, snapshot)
                # A drain choosing its frontier from the copied ledger would raise only to here.
                through = self.events()[-1].number
                return drain(project, chain, through=through)
        with mock.patch.object(approval_seal, "drain", side_effect=unsafe_drain):
            if scenario == "running":
                with self.fail_revoke_commit(postpone=postpone), self.assertRaises(approvals.OutcomeUnknown):
                    self.revoke(sid)
                with self.turn():
                    approvals.void_own_open(self.conn, PROJECT, occasion="running")
                    approvals.commit(self.conn)
            else:
                with self.fail_revoke_commit():
                    self.assertEqual(self.revoke(sid).outcome, "held")
        if scenario != "copy-during-drain":
            put_back_in_place(self.path, snapshot)
        crash(self)
        attach_renderer(self, PROJECT, self.path)
        settlement = StoreSteps(self).start(PROJECT)
        self.assertEqual(settlement.outcome, "rolled-forward")
        self.assertEqual(self.state(sid), "revoked")
        self.assertEqual([row[:2] for row in self.notices()], [("settlement_finished", "start")])

    def test_failed_answer_waits_for_raise(self):
        sid = self.issued_slip()
        snapshot = self.snapshot()
        drain = approval_seal.drain
        release = threading.Event()
        observed = []
        def hold_raise(project, chain, *, through):
            self.assertFalse(self.conn.in_transaction)
            self.assertLess(approval_seal.rendered_through(project, chain), through)
            observed.append(through)
            release.set()
            return drain(project, chain, through=through)
        with self.fail_revoke_commit(), mock.patch.object(approval_seal, "drain", side_effect=hold_raise):
            answer = self.revoke(sid)
        self.assertTrue(release.is_set())
        self.assertEqual(answer.outcome, "held")
        self.assertEqual(self.state(sid), "live")
        self.assertEqual(approval_seal.rendered_through(PROJECT, self.chain), observed[0])
        self.assertEqual(self.notices(), [])
        self.assert_restart_refuses(snapshot)
        self.assert_start_finishes_without_void_raise("prompt")

    def test_running_void_gives_one_notice(self):
        sid = self.issued_slip()
        snapshot = self.snapshot()
        void = approvals.void_own_open
        def postpone(*args, **kwargs):
            if kwargs["occasion"] == "prompt":
                raise approvals.RecordsFault("fixture-prompt-unavailable")
            return void(*args, **kwargs)
        with self.fail_revoke_commit(postpone=postpone), self.assertRaises(approvals.OutcomeUnknown):
            self.revoke(sid)
        with self.turn():
            n, = approvals.void_own_open(self.conn, PROJECT, occasion="running")
            approvals.commit(self.conn)
        self.assertEqual(self.notices()[0][:2], ("settlement_undone", "running"))
        self.assertEqual(len(self.notices()), 1)
        self.assertEqual(approval_seal.rendered_through(PROJECT, self.chain), n)
        self.assert_restart_refuses(snapshot)
        self.assert_start_finishes_without_void_raise("running")

    def test_drain_failure_still_answers_failed(self):
        sid = self.issued_slip()
        with self.fail_revoke_commit(), mock.patch.object(
            approval_seal, "drain", side_effect=SealUnusable("high_water_unusable", self.chain)
        ) as drain:
            answer = self.revoke(sid)
        self.assertEqual(answer.outcome, "held")
        self.assertEqual(self.state(sid), "live")
        self.assertEqual(self.events()[-1].kind, "void")
        drain.assert_called_once()

    def test_copy_during_drain_still_refused(self):
        sid = self.issued_slip()
        snapshot = self.snapshot()
        drain = approval_seal.drain
        def copy_then_raise(project, chain, *, through):
            self.assertFalse(self.conn.in_transaction)
            self.assertEqual(self.events()[-1].kind, "void")
            put_back_in_place(self.path, snapshot)
            return drain(project, chain, through=through)
        with self.fail_revoke_commit(), mock.patch.object(approval_seal, "drain", side_effect=copy_then_raise):
            answer = self.revoke(sid)
        self.assertEqual(answer.outcome, "held")
        with self.turn():
            self.assertEqual(self.entry().code, "authority.store-reverted")
        self.assert_restart_refuses(snapshot, before_start=False)
        self.assert_start_finishes_without_void_raise("copy-during-drain")

    def test_record_failure_after_release_refuses_commit(self):
        self.issued_slip()
        with self.turn(), mock.patch.object(
            approval_seal, "reserve", side_effect=SealUnusable("counter_unusable", self.chain)
        ) as reserve:
            answer = self.entry()
            reserve.assert_called_once()
            self.assertEqual(answer.code, "authority.check-unavailable")
            with self.assertRaises(approvals.RecordsFault):
                approvals.close_transaction(self.conn)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM branch_bindings").fetchone(), (0,))
        crash(self)
        attach_renderer(self, PROJECT, self.path)
        StoreSteps(self).start(PROJECT)
        self.assertEqual(self.notices(), [])

    def test_operator_surface_from_principal(self):
        operator = SEATS["operator"]
        data = with_repo(draft(kind="IMPL", needs="act", bundle="direct", to=IMPL.address), "bivpak")
        for surface in ("page", "terminal"):
            with self.subTest(surface=surface):
                receipt = submit.submit(self.conn, replace(self.ctx(operator),
                                        operator=OperatorPrincipal(surface)), data)
                self.assertEqual(self.events("slip-issued")[-1].payload["surface"], surface)
                self.assertEqual(self.events("slip-issued")[-1].payload["slip_id"], self.issued(receipt))
        _, claim, _ = self.build(design=False, issue=False)
        for sender, principal in ((operator, None), (ORCH, OperatorPrincipal("page"))):
            with self.subTest(sender=sender):
                invalid = (data if sender == operator else
                           with_repo(draft(kind="IMPL", needs="act", parent=claim.relay_id,
                                           to=IMPL.address), "bivpak"))
                before = self.conn.execute("SELECT COUNT(*) FROM slips").fetchone()
                with self.assertRaises(errors.EngineError) as rejected:
                    submit.submit(self.conn, replace(self.ctx(sender), operator=principal), invalid)
                self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM slips").fetchone(), before)
                self.assertEqual(rejected.exception.code, "E-ADMISSION-HOOK")
        self.assertEqual(len(self.events("slip-issued")), 2)

    def test_operator_party_without_principal_refused(self):
        operator = SEATS["operator"]
        _, claim, _ = self.build(design=False, issue=False)
        parent = self.submit(draft(kind="SITREP", to="operator", bundle="long-lineage"), ORCH)
        for _ in range(256):
            parent = self.submit(draft(kind="SITREP", to="operator", parent=parent.relay_id), ORCH)

        cases = (
            (operator, None, draft(kind="IMPL", needs="act", bundle="operator-missing", to=IMPL.address),
             True),
            (ORCH, OperatorPrincipal("page"),
             draft(kind="IMPL", needs="act", parent=claim.relay_id, to=IMPL.address), True),
            (operator, None, draft(kind="IMPL", needs="act", parent=parent.relay_id, to=IMPL.address),
             False),
            (ORCH, OperatorPrincipal("page"),
             draft(kind="IMPL", needs="act", parent=parent.relay_id, to=IMPL.address), False),
        )

        def stored():
            return (self.counts()["relays"],
                    self.conn.execute("SELECT count(*) FROM slips").fetchone()[0],
                    self.conn.execute("SELECT count(*) FROM slip_events").fetchone()[0],
                    tuple(self.events()))

        for sender, wrong, data, issuing in cases:
            with self.subTest(sender=sender.seat_id, issuing=issuing):
                data = with_repo(data, "bivpak")
                before = stored()
                with self.assertRaises(errors.EngineError) as rejected:
                    submit.submit(self.conn, replace(self.ctx(sender), operator=wrong), data)
                self.assertEqual(rejected.exception.code, "E-ADMISSION-HOOK")
                self.assertEqual(stored(), before)

                admitted = submit.submit(self.conn, self.ctx(sender), data)
                if issuing:
                    self.assertIsNotNone(self.slip(admitted))
                else:
                    self.assertIsNone(self.slip(admitted))
                    self.assertEqual(slips._evidence(self.conn, admitted.relay_id, sender.seat_id,
                                                     IMPL.seat_id)[0], "lineage-long")

    def test_seat_submit_records_no_surface(self):
        self.assertIsNone(self.ctx(ORCH).operator)
        _, claim, _ = self.build(design=False, issue=False)
        receipt = self.issue(claim, ORCH)
        event, = self.events("slip-issued")
        self.assertEqual(event.payload["slip_id"], self.issued(receipt))
        self.assertNotIn("surface", event.payload)


class RecordsBenchTests(unittest.TestCase):
    def test_bench_seed_project_ids_are_canonical(self):
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch) / "store"
            authority_bench.seed(root, relays=500, seats=8)
            with closing(sqlite3.connect(root / "store.sqlite3")) as conn:
                projects = conn.execute("SELECT id, name FROM projects ORDER BY name").fetchall()
                self.assertEqual([name for _, name in projects], ["active-a", "active-b", "held"])
                for project, _ in projects:
                    require_canonical_id(project)
                for table, in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall():
                    sql_table = '"' + table.replace('"', '""') + '"'
                    for _, column, *_ in conn.execute(f"PRAGMA table_info({sql_table})").fetchall():
                        if column == "project_id" or column.endswith("_project_id"):
                            for value, in conn.execute(f'SELECT DISTINCT "{column}" FROM {sql_table}'):
                                if value is not None:
                                    require_canonical_id(value)
