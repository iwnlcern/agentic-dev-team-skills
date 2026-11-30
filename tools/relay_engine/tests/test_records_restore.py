"""Restore and cross-project records on file-backed project ledgers."""

from contextlib import closing, nullcontext
import os
from pathlib import Path
import sqlite3
from types import SimpleNamespace
from unittest import TestCase, mock

from relay_engine import approval_seal, approvals, authority, restore_cancel, slips
from relay_engine.seal_types import PointerMoved
from relay_engine.tests import records_seal, test_records_slips, test_slips, test_xproject
from relay_engine.tests.records_support import (
    RecordsStore, StoreSteps, crash, put_back_in_place,
)
from relay_engine.tests.test_submit import PROJECT


def restart_with_renderer(case):
    crash(case)
    with closing(case.conn.execute("PRAGMA database_list")) as rows:
        path = next(Path(row[2]) for row in rows if row[1] == "main")
    test_records_slips.attach_renderer(case, PROJECT, path)


class TestRestoreRecords(RecordsStore):
    def mint(self, predecessor, job):
        self.conn.execute("BEGIN IMMEDIATE").close()
        try:
            chain = approvals.mint_chain(
                self.conn, PROJECT, predecessor=predecessor, job_id=job,
            )
            return approvals.events_after(self.conn, PROJECT, chain, -1)[0]
        finally:
            self.conn.rollback()

    def test_mint_attests_restore_cancel(self):
        parent = approval_seal.current_chain(PROJECT)
        cut = restore_cancel.cancel_all(self.conn, PROJECT, "restore-a", self.clock)
        event = self.mint((parent, 0), "restore-a")
        self.assertEqual((event.number, event.kind), (0, "chain-start"))
        self.assertEqual(event.payload, {
            "predecessor": {"chain_id": parent, "m": 0},
            "restore_cancel": {
                "job_id": "restore-a", "cut_handle": cut.cut_handle, "held_at": self.clock,
            },
        })

    def test_mint_refuses_absent_or_other_job(self):
        parent = approval_seal.current_chain(PROJECT)

        def refuses(predecessor, job):
            before = self.conn.total_changes
            with self.assertRaises(ValueError):
                self.mint(predecessor, job)
            self.assertEqual(self.conn.total_changes, before)

        refuses((parent, 0), "restore-a")
        restore_cancel.cancel_all(self.conn, PROJECT, "restore-a", self.clock)
        refuses((parent, 0), "restore-b")
        restore_cancel.release(self.conn, PROJECT, "operator", self.clock, surface="terminal")
        for predecessor in (None, (parent, 0)):
            for job in ("restore-a", "restore-b"):
                with self.subTest(predecessor=predecessor, job=job):
                    refuses(predecessor, job)

    def test_first_chain_mint_without_hold_names_null(self):
        event = self.mint(None, "create-a")
        self.assertEqual((event.number, event.kind), (0, "chain-start"))
        self.assertEqual(event.payload, {"predecessor": None, "restore_cancel": None})
        restore_cancel.cancel_all(self.conn, PROJECT, "unrelated", self.clock)
        self.assertEqual(self.mint(None, None).payload, event.payload)

    def test_row_of_reads_whole_row(self):
        def read():
            before = self.conn.total_changes
            result = restore_cancel.row_of(self.conn, PROJECT)
            self.assertEqual(self.conn.total_changes, before)
            return result

        self.assertIsNone(read())
        rows = []
        for job in ("restore-k", "restore-j"):
            cut = restore_cancel.cancel_all(self.conn, PROJECT, job, self.clock)
            restore_cancel.release(
                self.conn, PROJECT, "operator", self.clock + 1, surface="terminal",
            )
            row = read()
            self.assertEqual(row, restore_cancel.CancelRow(
                job, cut.cut_handle, self.clock, self.clock + 1, "operator",
            ))
            self.assertIsNone(restore_cancel.held(self.conn, PROJECT))
            self.assertEqual(restore_cancel.cut_of(self.conn, PROJECT), cut.cut_handle)
            rows.append(row)
        self.assertEqual(rows[0].cut_handle, rows[1].cut_handle)
        self.assertNotEqual(*rows)

    def events(self):
        chain = approval_seal.current_chain(PROJECT)
        return approvals.events_after(self.conn, PROJECT, chain, -1)

    def test_release_records_restore_released(self):
        cut = restore_cancel.cancel_all(self.conn, PROJECT, "release-job", self.clock)
        before = self.events()
        with self.assertRaises(TypeError):
            restore_cancel.release(self.conn, PROJECT, "operator", self.clock + 1)
        with self.assertRaises(ValueError):
            restore_cancel.release(self.conn, PROJECT, "operator", self.clock + 1, surface="api")
        self.assertEqual(self.events(), before)
        self.assertEqual(restore_cancel.held(self.conn, PROJECT).cut_handle, cut.cut_handle)
        restore_cancel.release(self.conn, PROJECT, "operator", self.clock + 1, surface="page")
        self.assertIsNone(restore_cancel.held(self.conn, PROJECT))
        event, = self.events()[len(before):]
        self.assertEqual(event.kind, "restore-released")
        self.assertEqual(event.payload, {
            "project_id": PROJECT, "job_id": "release-job",
            "by_principal": "operator", "surface": "page",
        })

        path = Path(self.conn.execute("PRAGMA database_list").fetchone()[2])
        test_records_slips.attach_renderer(self, PROJECT, path)
        for stores in (False, True):
            with self.subTest(stores=stores):
                restore_cancel.cancel_all(self.conn, PROJECT, "commit-raised", self.clock)
                saved = self.events()
                execute = approvals._execute
                attempts = []

                def raise_once(conn, sql, args=()):
                    if sql == "COMMIT" and not attempts:
                        attempts.append(sql)
                        if stores:
                            execute(conn, sql, args)
                        raise sqlite3.OperationalError("fixture release COMMIT raised")
                    return execute(conn, sql, args)

                expected = approvals.OutcomeUnknown if stores else sqlite3.OperationalError
                with mock.patch.object(approvals, "_execute", side_effect=raise_once):
                    with self.assertRaises(expected):
                        restore_cancel.release(self.conn, PROJECT, "operator", self.clock, surface="page")
                self.assertEqual(attempts, ["COMMIT"])
                self.assertEqual(self.events()[:-1], saved)
                self.assertEqual(self.events()[-1].kind, "restore-released" if stores else "void")
                self.assertEqual(restore_cancel.held(self.conn, PROJECT) is None, stores)

    def test_refusal_records_restore_refused(self):
        from relay_engine.tests.test_submit import IMPL
        _, claim, _ = self.build(issue=False, design=False)
        restore_cancel.cancel_all(self.conn, PROJECT, "refuse-job", self.clock)
        before = self.events()
        refused = self.issue(claim)
        self.assertIsNone(self.slip(refused))
        with closing(self.conn.execute(
            "SELECT seat_id,bundle_id,repository_id,job_id FROM restore_refusals WHERE relay_id=?",
            (refused.relay_id,),
        )) as rows:
            seat_id, bundle_id, repository_id, job_id = rows.fetchone()
            self.assertIsNone(rows.fetchone())
        self.assertEqual((seat_id, job_id), (IMPL.seat_id, "refuse-job"))
        event, = self.events()[len(before):]
        self.assertEqual(event.kind, "restore-refused")
        self.assertEqual(event.payload, {
            "relay_id": refused.relay_id, "seat_id": seat_id, "bundle_id": bundle_id,
            "repository_id": repository_id, "job_id": job_id,
        })

    def test_interrupted_release_voided_hold_stays(self):
        restore_cancel.cancel_all(self.conn, PROJECT, "release-stop", self.clock)
        before = self.events()

        class Stopped(BaseException):
            pass

        with mock.patch.object(approvals, "commit", side_effect=Stopped):
            with self.assertRaises(Stopped):
                restore_cancel.release(
                    self.conn, PROJECT, "operator", self.clock + 1, surface="frank_panel",
                )
        restart_with_renderer(self)
        settled = StoreSteps(self).start(PROJECT)
        entry, = settled.entries
        self.assertEqual((settled.outcome, entry.kind, entry.subject),
                         ("voided", "restore-released", "release-stop"))
        self.assertEqual(self.events()[:-1], before)
        self.assertEqual(self.events()[-1].kind, "void")
        self.assertEqual(restore_cancel.held(self.conn, PROJECT).job_id, "release-stop")
        with closing(self.conn.execute("SELECT count(*) FROM lifecycle_outbox")) as rows:
            self.assertEqual(rows.fetchone(), (1,))


    def test_interrupted_refusal_voided_relay_absent(self):
        _, claim, _ = self.build(issue=False, design=False)
        restore_cancel.cancel_all(self.conn, PROJECT, "refusal-stop", self.clock)
        before = self.events()
        prior = approvals.commit
        staged = []

        class Stopped(BaseException):
            pass

        def stop_if_refused(conn, **kwargs):
            with closing(conn.execute("SELECT relay_id FROM restore_refusals WHERE job_id=?",
                                      ("refusal-stop",))) as rows:
                refused = rows.fetchone()
            if refused:
                staged.append(refused[0])
                raise Stopped
            return prior(conn, **kwargs)

        with mock.patch.object(approvals, "commit", side_effect=stop_if_refused):
            with self.assertRaises(Stopped):
                self.issue(claim)
        relay, = staged
        restart_with_renderer(self)
        settled = StoreSteps(self).start(PROJECT)
        entry, = settled.entries
        self.assertEqual((settled.outcome, entry.kind), ("voided", "restore-refused"))
        self.assertEqual(entry.payload["relay_id"], relay)
        self.assertEqual(self.events()[:-1], before)
        self.assertEqual(self.events()[-1].kind, "void")
        for table, key in (("relays", "id"), ("restore_refusals", "relay_id")):
            with closing(self.conn.execute(f"SELECT {key} FROM {table} WHERE {key}=?", (relay,))) as rows:
                self.assertIsNone(rows.fetchone())
        challenge = self.ask("plan", claim, self.plan)
        objected = self.answer(challenge, "must-revise", self.plan)
        before = self.events()
        invalid = self.issue(objected)
        self.assertIsNone(self.slip(invalid))
        self.assertEqual(self.events(), before)
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM restore_refusals WHERE relay_id=?", (invalid.relay_id,),
        ).fetchone(), (0,))

    def test_cancel_then_stop_then_mint_resumes(self):
        for route in ("active", "creating", "released"):
            with self.subTest(route=route):
                if route != "active":
                    self.doCleanups()
                    self.setUp()
                parent = approval_seal.current_chain(PROJECT)
                progress = {}
                steps = StoreSteps(self)

                class Stopped(Exception):
                    pass

                def stop():
                    raise Stopped

                method = steps.restore_7_3
                with self.assertRaises(Stopped):
                    method(PROJECT, "resume-cut", self.clock, route="creating" if route == "creating" else "active", journal=progress,
                           after_cut=stop)
                self.assertIsNotNone(restore_cancel.held(self.conn, PROJECT))
                self.assertEqual(approval_seal.current_chain(PROJECT), parent)
                if route == "released":
                    progress["cut_receipt"] = restore_cancel.cancel_all(self.conn, PROJECT, "resume-cut", self.clock)
                    restore_cancel.release(self.conn, PROJECT, "operator", self.clock, surface="page")
                    before = self.conn.total_changes
                    with self.assertRaises(ValueError):
                        method(PROJECT, "resume-cut", self.clock + 1, route="active", journal=progress)
                    self.assertEqual(self.conn.total_changes, before)
                    continue
                original = restore_cancel.row_of(self.conn, PROJECT)
                with mock.patch.object(restore_cancel, "cancel_all", wraps=restore_cancel.cancel_all) as cancel:
                    successor = method(PROJECT, "resume-cut", self.clock + 1, route=route, journal=progress)
                    cancel.assert_called_once()
                attested = approvals.events_after(self.conn, PROJECT, successor, -1)[0]
                self.assertEqual(attested.payload["restore_cancel"], {
                    "job_id": original.job_id, "cut_handle": original.cut_handle, "held_at": original.held_at,
                })
                predecessor = None if route == "creating" else {"chain_id": parent, "m": 0}
                self.assertEqual(attested.payload["predecessor"], predecessor)

    def test_live_resume_case_b_by_whole_row(self):
        for method in ("adopt_restored", "new_folder_pass"):
            for situation in ("older-released", "same-released", "replaced", "same-held"):
                with self.subTest(method=method, situation=situation):
                    self.doCleanups()
                    self.setUp()
                    job, older = "our-job", "older-job"
                    restore_cancel.cancel_all(self.conn, PROJECT, older, self.clock)
                    restore_cancel.release(self.conn, PROJECT, "operator", self.clock, surface="page")
                    steps = StoreSteps(self)
                    call = getattr(steps, method)
                    journal = {"cut_intent": restore_cancel.row_of(self.conn, PROJECT)}
                    if situation != "older-released":
                        restore_cancel.cancel_all(
                            self.conn, PROJECT, "other-job" if situation == "replaced" else job, self.clock,
                        )
                    if situation == "same-released":
                        restore_cancel.release(self.conn, PROJECT, "operator", self.clock, surface="page")
                    before = self.conn.total_changes
                    if situation in ("same-released", "replaced"):
                        with self.assertRaises(ValueError):
                            call(PROJECT, job, self.clock + 1, journal=journal)
                        self.assertEqual(self.conn.total_changes, before)
                        self.assertNotIn("cut_receipt", journal)
                    else:
                        successor = call(PROJECT, job, self.clock + 1, journal=journal)
                        receipt = journal["cut_receipt"]
                        self.assertEqual(receipt.already, situation == "same-held")
                        event = approvals.events_after(self.conn, PROJECT, successor, -1)[0]
                        self.assertEqual(event.payload["restore_cancel"], {
                            "job_id": job, "cut_handle": receipt.cut_handle,
                            "held_at": self.clock if receipt.already else self.clock + 1,
                        })

    def test_new_folder_pass_cancelled_not_minted_resumes_before_pointer(self):
        for stop_before in ("mint", "pointer"):
            with self.subTest(stop_before=stop_before):
                self.doCleanups()
                self.setUp()
                steps = StoreSteps(self)
                journal = {}
                job = "folder-pass"
                before = approval_seal.current_chain(PROJECT)
                restore_cancel.cancel_all(self.conn, PROJECT, job, self.clock)
                journal["cut_intent"] = None
                journal["cut_receipt"] = restore_cancel.cancel_all(self.conn, PROJECT, job, self.clock)
                if stop_before == "pointer":
                    self.conn.execute("BEGIN IMMEDIATE").close()
                    minted = approvals.mint_chain(self.conn, PROJECT, predecessor=(before, 0), job_id=job)
                    self.conn.commit()
                    journal["mint_intent"] = True
                    journal["mint_receipt"] = minted
                    journal["pointer_intent"] = before
                with mock.patch.object(restore_cancel, "cancel_all", wraps=restore_cancel.cancel_all) as cancel:
                    successor = steps.new_folder_pass(PROJECT, job, self.clock + 1, journal=journal)
                    cancel.assert_not_called()
                self.assertNotEqual(successor, before)
                self.assertEqual(successor, approval_seal.current_chain(PROJECT))
                if stop_before == "pointer":
                    self.assertEqual(successor, minted)
                with closing(self.conn.execute("SELECT count(*) FROM approval_chains WHERE settle_job_id=?", (job,))) as rows:
                    self.assertEqual(rows.fetchone(), (1,))

    def test_crash_before_raise_restore_refuses(self):
        from relay_engine import slips
        from relay_engine.tests.records_support import ActJobStandIn
        from relay_engine.tests.test_submit import IMPL

        _, _, issued = self.build(design=False)
        sid = self.issued(issued)
        source = Path(self.conn.execute("PRAGMA database_list").fetchone()[2])
        test_records_slips.attach_renderer(self, PROJECT, source)
        snapshot = source.with_name("before-revoke.db")
        with closing(sqlite3.connect(snapshot)) as copied:
            self.conn.backup(copied)
        chain = approval_seal.current_chain(PROJECT)
        highest = self.events()[-1].number
        with mock.patch.object(approval_seal, "committed"):
            self.assertEqual(slips.revoke(
                self.conn, sid, "operator", "withdrawal", self.clock, surface="page",
            ).outcome, "allow")
        self.assertEqual(self.events()[-1].number, highest + 1)
        self.assertGreater(highest + 1, approval_seal.rendered_through(PROJECT, chain))
        reopened = sqlite3.connect(snapshot)
        self.addCleanup(reopened.close)
        self.conn = reopened
        steps = StoreSteps(self)
        before = tuple(self.conn.iterdump())
        with self.assertRaises(approvals.RecordsFault) as refused:
            steps.start(PROJECT)
        self.assertEqual(refused.exception.cause, "authority.store-reverted")
        held = ActJobStandIn(self).act(IMPL.seat_id, slips.Effect("commit", "repo-1", "work"), self.clock)
        self.assertEqual((held.outcome, held.code), ("held", "authority.store-reverted"))
        self.assertEqual(tuple(self.conn.iterdump()), before)
        journal = {}
        steps.adopt_restored(PROJECT, "adopt-after-crash", self.clock + 1, journal=journal)
        self.assertIn((highest + 1, "slip-revoked", sid, False), journal["losses"])

        for control in ("intact", "raised", "rename", "rolled-back"):
            with self.subTest(control=control):
                self.doCleanups()
                self.setUp()
                _, _, issued = self.build(design=False)
                sid = self.issued(issued)
                source = Path(self.conn.execute("PRAGMA database_list").fetchone()[2])
                chain = approval_seal.current_chain(PROJECT)
                highest = self.events()[-1].number
                snapshot = source.with_name("before-control.db")
                with closing(sqlite3.connect(snapshot)) as copied:
                    self.conn.backup(copied)
                if control == "rename":
                    renamed = source.with_name("renamed-ledger.db")
                    self.conn.close()
                    source.rename(renamed)
                    self.conn = sqlite3.connect(renamed)
                    self.addCleanup(self.conn.close)
                    self.assertEqual(slips.revoke(
                        self.conn, sid, "operator", "withdrawal", self.clock, surface="page",
                    ).outcome, "allow")
                    self.assertEqual(self.events()[-1].number, highest + 1)
                    continue
                if control == "rolled-back":
                    class Stopped(BaseException):
                        pass

                    with mock.patch.object(approvals, "commit", side_effect=Stopped):
                        with self.assertRaises(Stopped):
                            slips.revoke(self.conn, sid, "operator", "withdrawal", self.clock, surface="page")
                    self.assertEqual(self.events()[-1].number, highest)
                    self.assertEqual(approval_seal.counter_head(PROJECT, chain), highest + 1)
                    lost = {}
                    StoreSteps(self).adopt_restored(PROJECT, "adopt-rollback", self.clock, journal=lost)
                    self.assertIn((highest + 1, "slip-revoked", sid, False), lost["losses"])
                    continue
                with mock.patch.object(approval_seal, "committed"):
                    self.assertEqual(slips.revoke(
                        self.conn, sid, "operator", "withdrawal", self.clock, surface="page",
                    ).outcome, "allow")
                restart_with_renderer(self)
                self.assertEqual(StoreSteps(self).start(PROJECT).outcome, "nothing-open")
                self.assertEqual(approval_seal.rendered_through(PROJECT, chain), highest + 1)
                if control == "raised":
                    identity = source.stat().st_ino
                    self.conn.close()
                    put_back_in_place(source, snapshot)
                    self.conn = sqlite3.connect(source)
                    self.addCleanup(self.conn.close)
                    self.assertEqual(source.stat().st_ino, identity)
                    with self.assertRaises(approvals.RecordsFault) as refused:
                        StoreSteps(self).start(PROJECT)
                    self.assertEqual(refused.exception.cause, "authority.store-reverted")
                    self.assertEqual(self.events()[-1].number, highest)


class _PermissionFixture:
    def permission(self):
        case = test_xproject.TestPermission()
        self.addCleanup(case.doCleanups)
        case.setUp()
        return case

    def check(self, conn, project):
        conn.execute("BEGIN IMMEDIATE").close()
        try:
            approvals.check_current(conn, project)
        finally:
            conn.rollback()

    def record(self, conn, project):
        chain = approval_seal.current_chain(project)
        conn.execute("BEGIN IMMEDIATE").close()
        try:
            number = approvals.record(conn, project, "restore-refused", {"relay_id": "binding-check", "job_id": "binding-check"})
            approvals.commit(conn)
        finally:
            if conn.in_transaction:
                conn.rollback()
        event = approvals.events_after(conn, project, chain, -1)[-1]
        self.assertEqual((event.number, event.kind), (number, "restore-refused"))

class TestPermissionSeal(_PermissionFixture, TestCase):
    def test_permission_two_project_ledgers_share_one_service(self):
        case = self.permission()
        service = approval_seal.runtime_instance_id()
        other = case.ledger(test_xproject.PROJECT_Q)
        self.assertEqual(approval_seal.runtime_instance_id(), service)
        self.check(case.conn, PROJECT)
        self.check(other, test_xproject.PROJECT_Q)

    def test_permission_same_project_ledger_moves_the_pointer(self):
        case = self.permission()
        first = approval_seal.current_chain(PROJECT)
        second = case.ledger(PROJECT)
        self.assertNotEqual(approval_seal.current_chain(PROJECT), first)
        self.check(second, PROJECT)
        self.record(second, PROJECT)

    def test_nested_fixture_shares_the_service(self):
        case = self.permission()
        service = approval_seal.runtime_instance_id()
        outer = approval_seal.current_chain(PROJECT)
        nested = test_slips.SlipStore()
        try:
            nested.setUp()
            self.assertEqual(approval_seal.runtime_instance_id(), service)
            self.assertNotEqual(approval_seal.current_chain(PROJECT), outer)
            self.record(nested.conn, PROJECT)
        finally:
            nested.doCleanups()
        self.assertEqual(approval_seal.current_chain(PROJECT), outer)
        self.check(case.conn, PROJECT)
        self.record(case.conn, PROJECT)
        self.assertEqual(approval_seal.runtime_instance_id(), service)

    def test_restored_copy_records_on_its_successor_chain(self):
        case = self.permission()
        original = approval_seal.current_chain(PROJECT)
        start = approvals.events_after(case.conn, PROJECT, original, -1)[0]
        for job in ("copy-a", "copy-b"):
            with self.subTest(job=job):
                copy = records_seal.adopt_copy(case, case.conn, PROJECT, job, 70)
                successor = approval_seal.current_chain(PROJECT)
                self.assertNotEqual(successor, original)
                self.check(copy, PROJECT)
                event = approvals.events_after(copy, PROJECT, successor, -1)[0]
                self.assertEqual(event.payload, {
                    "predecessor": {"chain_id": original, "m": 0},
                    "restore_cancel": {"job_id": job, "cut_handle": 0, "held_at": 70},
                })
                self.record(copy, PROJECT)
        self.assertIsNone(restore_cancel.held(case.conn, PROJECT))
        self.assertEqual(approvals.events_after(case.conn, PROJECT, original, -1), (start,))

        live = approval_seal.set_current

        def stale_expected(project, chain, **kwargs):
            return live(project, chain, **{**kwargs, "expected": original})

        with mock.patch.object(approval_seal, "set_current", side_effect=stale_expected):
            with self.assertRaises(PointerMoved):
                records_seal.adopt_copy(case, case.conn, PROJECT, "copy-wrong-expected", 70)
        with mock.patch.object(approval_seal, "set_current"):
            unpointed = records_seal.adopt_copy(case, case.conn, PROJECT, "copy-unpointed", 70)
        with self.assertRaises(approvals.RecordsFault) as refused:
            self.check(unpointed, PROJECT)
        self.assertEqual(refused.exception.cause, "authority.store-reverted")

        current = approval_seal.current_chain(PROJECT)
        source = copy
        path = Path(source.execute("PRAGMA database_list").fetchone()[2])
        test_records_slips.attach_renderer(case, PROJECT, path)
        raw_path = path.with_name("raw-copy.db")
        with closing(sqlite3.connect(raw_path)) as raw:
            source.backup(raw)
            with self.assertRaises(approvals.RecordsFault) as refused:
                self.record(raw, PROJECT)
            self.assertEqual(refused.exception.cause, "authority.store-reverted")
            self.record(source, PROJECT)
            highest = approvals.events_after(source, PROJECT, current, -1)[-1].number
            self.assertEqual(StoreSteps(SimpleNamespace(conn=source)).start(PROJECT).outcome, "nothing-open")
            self.assertEqual(approval_seal.rendered_through(PROJECT, current), highest)
            fd = os.open(raw_path, os.O_RDONLY)
            try:
                approval_seal.set_current(PROJECT, current, ledger_fd=fd, expected=current, bind="rebind")
            finally:
                os.close(fd)
            with self.assertRaises(approvals.RecordsFault) as refused:
                self.record(raw, PROJECT)
            self.assertEqual(refused.exception.cause, "authority.store-reverted")


class TestPermissionRecords(_PermissionFixture, TestCase):
    def events(self, case):
        chain = approval_seal.current_chain(PROJECT)
        return approvals.events_after(case.conn, PROJECT, chain, -1)

    def call(self, case, relay, choice, **overrides):
        return case.answers(relay, choice, **overrides)

    def test_xproject_writes_record_events(self):
        case = self.permission()
        q, digest = test_xproject.PROJECT_Q, test_xproject.SHA
        base = len(self.events(case))
        for rid in ("always", "once", "deny", "stale"):
            case.new(rid)
        first = self.call(case, "always", "always", facts=case.unread)
        self.assertEqual(self.call(case, "always", "always", facts=case.unread), first)
        self.call(case, "once", "once", expected_allow_revision=1)
        self.call(case, "deny", "deny", expected_allow_revision=1)
        revoked = case.revoke()
        self.assertEqual(case.revoke(), revoked)
        stale = self.call(case, "stale", "always", expected_allow_revision=1)
        self.assertEqual(stale.stale_pin, "allow_changed")
        self.assertEqual(self.call(case, "stale", "always", expected_allow_revision=1), stale)
        always, once, deny, revoke, refused = self.events(case)[base:]
        for event, kind, choice, revision in (
            (always, "xproject-allowed", "always", 1),
            (once, "xproject-allowed", "once", 1),
            (deny, "xproject-denied", "deny", None),
        ):
            self.assertEqual(event.kind, kind)
            expected = {
                "relay_id": choice, "receiver_project_id": q, "body_sha256": digest,
                "apply_key": "answer-" + choice + "q", "by_principal": "operator", "surface": "page",
            }
            if revision is not None:
                expected.update(choice=choice, revision=revision)
            self.assertEqual(event.payload, expected)
        self.assertEqual((revoke.kind, revoke.payload), ("xproject-revoked", {
            "receiver_project_id": q, "revision": 2, "apply_key": "revoke-q",
            "by_principal": "operator", "surface": "terminal",
        }))
        digest, pin, receipt, now = case.query(
            "SELECT arguments_sha256,stale_pin,receipt_id,recorded_at FROM cross_project_outcomes WHERE apply_key=?",
            ("answer-staleq",),
        )[0]
        self.assertEqual((refused.kind, refused.payload), ("xproject-refused", {
            "call": "answer", "apply_key": "answer-staleq", "arguments_sha256": digest,
            "stale_pin": pin, "receipt_id": receipt, "recorded_at": now,
        }))

    def stopped_answer(self, case, rid, choice, **overrides):
        q, digest = test_xproject.PROJECT_Q, test_xproject.SHA
        params = dict(surface="page", apply_key="stopped-" + rid, expected_body_sha256=digest,
                      expected_allow_revision=0, expected_restore_job="", facts=case.present)
        params.update(overrides)

        class Stopped(Exception):
            pass

        with self.assertRaises(Stopped):
            with case.turn():
                case.x.answer(case.conn, rid, q, choice, "operator", 51, **params)
                raise Stopped

    def test_interrupted_xproject_allow_voided_transfer_held(self):
        case = self.permission()
        case.new("allow-stop")
        counts = case.counts()
        before = self.events(case)
        self.stopped_answer(case, "allow-stop", "always")
        restart_with_renderer(case)
        settled = StoreSteps(case).start(PROJECT)
        entry, = settled.entries
        self.assertEqual((settled.outcome, entry.kind, entry.subject),
                         ("voided", "xproject-allowed", "allow-stop"))
        self.assertEqual(case.status("allow-stop").state, "held")
        self.assertEqual(self.events(case)[:-1], before)
        self.assertEqual(self.events(case)[-1].kind, "void")
        self.assertEqual(case.counts(), counts)
        self.assertEqual(case.answers("allow-stop", "always", apply_key="stopped-allow-stop").status,
                         "applied")

    def test_interrupted_refused_outcome_voided(self):
        case = self.permission()
        case.new("stale-stop")
        before = self.events(case)
        self.stopped_answer(case, "stale-stop", "always", expected_body_sha256="b" * 64)
        restart_with_renderer(case)
        settled = StoreSteps(case).start(PROJECT)
        entry, = settled.entries
        self.assertEqual((settled.outcome, entry.kind), ("voided", "xproject-refused"))
        self.assertEqual(self.events(case)[:-1], before)
        self.assertEqual(self.events(case)[-1].kind, "void")
        self.assertEqual(case.query("SELECT apply_key FROM cross_project_outcomes"), [])
        retry = case.answers("stale-stop", "always", apply_key="stopped-stale-stop",
                             expected_body_sha256="b" * 64)
        self.assertEqual((retry.status, retry.stale_pin), ("stale", "body_changed"))

    def prepare_deny(self):
        case = self.permission()
        case.new("standing")
        case.answers("standing", "always", facts=case.unread)
        case.new("deny")
        return case

    def policy(self, case):
        return case.x.decide(case.conn, "deny", test_xproject.PROJECT_Q, test_xproject.SHA)

    def stop_deny(self, case, *, incomplete=False):
        record = approvals.record

        def declare(*args, **kwargs):
            return record(*args, **kwargs,
                          declared_kinds=("xproject-denied", "xproject-denied"))

        seam = mock.patch.object(approvals, "record", side_effect=declare) if incomplete else nullcontext()
        with seam:
            self.stopped_answer(case, "deny", "deny", expected_allow_revision=1)
        restart_with_renderer(case)

    def assert_question(self, case, kind):
        with case.turn() as ledger:
            ledger.execute(
                "INSERT INTO team_instances (id,project_id,name,level,opened_at,opened_by)"
                " VALUES ('permission-team',?,'permission-test','pair',1,'operator')", (PROJECT,),
            ).close()
            ledger.execute(
                "INSERT INTO seats (id,team_instance_id,role,state)"
                " VALUES ('permission-seat','permission-team','implementer','occupied')",
            ).close()
        before = tuple(case.conn.iterdump())
        with mock.patch.object(case.x.held_relays, "step") as step:
            opened = StoreSteps(case).start(PROJECT)
        step.assert_not_called()
        self.assertEqual(opened.outcome, "question")
        with case.turn() as ledger:
            answer = authority.act_entry(
                ledger, "permission-seat", slips.Effect("commit", "repo-1", "work"), 51,
            )
        self.assertEqual((answer.outcome, answer.code), ("held", "authority.reservation-unresolved"))
        entry, = opened.entries
        self.assertEqual(entry.kind, kind)
        self.assertEqual(tuple(case.conn.iterdump()), before)
        return opened

    def test_complete_deny_with_standing_allow_takes_question(self):
        case = self.prepare_deny()
        self.stop_deny(case)
        self.assert_question(case, "xproject-denied")
        self.assertEqual(self.policy(case), "allowed")
        self.assertEqual(case.status("deny").state, "held")
        with self.assertRaises(approvals.RecordsFault) as raised:
            case.answers("deny", "deny", expected_allow_revision=1)
        self.assertEqual(raised.exception.cause, "authority.reservation-unresolved")
        case.doCleanups()
        case = self.prepare_deny()
        self.stop_deny(case, incomplete=True)
        settled = StoreSteps(case).start(PROJECT)
        self.assertEqual(settled.outcome, "voided")
        self.assertEqual(self.policy(case), "allowed")
        self.assertEqual(case.status("deny").state, "held")

    def test_interrupted_xproject_revoke_takes_question(self):
        case = self.prepare_deny()

        class Stopped(Exception):
            pass

        with self.assertRaises(Stopped):
            with case.turn():
                case.x.revoke_always(
                    case.conn, test_xproject.PROJECT_Q, "operator", 51, surface="terminal",
                    apply_key="stopped-revoke", expected_allow_revision=1,
                    expected_restore_job="", facts=case.present,
                )
                raise Stopped
        crash(case)
        self.assert_question(case, "xproject-revoked")
        self.assertEqual(self.policy(case), "allowed")
        self.assertEqual(case.status("deny").state, "held")

    def snapshot(self, case):
        path = Path(case.query("PRAGMA database_list")[0][2])
        snapshot = path.with_name("prefix-" + path.name)
        with closing(sqlite3.connect(snapshot)) as copy:
            case.conn.backup(copy)
        return path, snapshot

    def test_lost_committed_deny_before_raise_takes_question(self):
        case = self.prepare_deny()
        q = test_xproject.PROJECT_Q
        path, snapshot = self.snapshot(case)
        with mock.patch.object(approval_seal, "committed"):
            case.answers("deny", "deny", expected_allow_revision=1)
        self.assertEqual(self.policy(case), "denied")
        chain = approval_seal.current_chain(PROJECT)
        number = self.events(case)[-1].number
        self.assertGreater(number, approval_seal.rendered_through(PROJECT, chain))
        old_identity = path.stat().st_ino
        put_back_in_place(path, snapshot)
        crash(case)
        self.assertEqual(path.stat().st_ino, old_identity)
        self.assert_question(case, "xproject-denied")
        self.assertEqual(case.x.allow_revision(case.conn, q), 1)
        self.assertEqual(self.policy(case), "allowed")
        self.assertEqual(case.status("deny").state, "held")

    def test_reverted_store_refuses_and_voids_nothing(self):
        for newer in ("wrong-identity", "below-raised"):
            with self.subTest(newer=newer):
                case = self.prepare_deny()
                path, snapshot = self.snapshot(case)
                chain = approval_seal.current_chain(PROJECT)
                if newer == "below-raised":
                    test_records_slips.attach_renderer(case, PROJECT, path)
                    case.answers("deny", "deny", expected_allow_revision=1)
                    highest = self.events(case)[-1].number
                    self.assertEqual(StoreSteps(case).start(PROJECT).outcome, "nothing-open")
                    self.assertGreaterEqual(approval_seal.rendered_through(PROJECT, chain), highest)
                    put_back_in_place(path, snapshot)
                else:
                    case.answers("deny", "deny", expected_allow_revision=1)
                    case.conn = sqlite3.connect(snapshot)
                    case.addCleanup(case.conn.close)
                before = tuple(case.conn.iterdump())
                counter = approval_seal.counter_head(PROJECT, chain)
                with self.assertRaises(approvals.RecordsFault) as refused:
                    StoreSteps(case).start(PROJECT)
                self.assertEqual(refused.exception.cause, "authority.store-reverted")
                self.assertEqual(tuple(case.conn.iterdump()), before)
                self.assertEqual(approval_seal.counter_head(PROJECT, chain), counter)
                case.doCleanups()

    def test_question_no_rechecks_then_voids(self):
        case = self.prepare_deny()
        path, snapshot = self.snapshot(case)
        self.stop_deny(case)
        prompt = self.assert_question(case, "xproject-denied")
        steps = StoreSteps(case)
        with closing(sqlite3.connect(snapshot)) as other:
            live = case.conn
            case.conn = other
            before = tuple(other.iterdump())
            try:
                with self.assertRaises(approvals.RecordsFault) as refused:
                    steps.resolve_no(PROJECT)
                self.assertEqual(refused.exception.cause, "authority.store-reverted")
                self.assertEqual(tuple(other.iterdump()), before)
            finally:
                case.conn = live
        settled = steps.resolve_no(PROJECT)
        self.assertEqual((settled.outcome, settled.numbers), ("voided", prompt.numbers))
        self.assertEqual(case.query("SELECT count(*) FROM lifecycle_outbox"), [(1,)])
        self.assertEqual(case.query("SELECT count(*) FROM cross_project_decisions"), [(0,)])
        self.assertEqual(self.policy(case), "allowed")

    def test_question_yes_runs_adoption(self):
        case = self.prepare_deny()
        self.stop_deny(case)
        self.assert_question(case, "xproject-denied")
        before = tuple(case.query("SELECT * FROM " + table) for table in (
            "lifecycle_outbox", "cross_project_decisions", "cross_project_outcomes", "xproject_transfers",
        ))
        chain = approval_seal.current_chain(PROJECT)
        StoreSteps(case).adopt_restored(PROJECT, "question-yes", 101)
        event, = self.events(case)
        self.assertNotEqual(event.chain_id, chain)
        self.assertEqual(event.payload["restore_cancel"]["job_id"], "question-yes")
        self.assertEqual(tuple(case.query("SELECT * FROM " + table) for table in (
            "lifecycle_outbox", "cross_project_decisions", "cross_project_outcomes", "xproject_transfers",
        )), before)

    def test_restored_once_decision_is_exact(self):
        case = self.permission()
        case.new("standing")
        case.answers("standing", "always", facts=case.unread)
        case.new("once")
        case.answers("once", "once", expected_allow_revision=1, facts=case.unread)
        case.new("not-once")
        q, digest = test_xproject.PROJECT_Q, test_xproject.SHA
        copy = records_seal.adopt_copy(case, case.conn, PROJECT, "restore-once", 110)
        self.assertEqual(case.x.decide(copy, "once", q, digest), "allowed")
        self.assertEqual(case.x.decide(copy, "once", q, "b" * 64), "held")
        self.assertEqual(case.x.decide(copy, "not-once", q, digest), "held")
        self.assertEqual(case.x.allow_revision(copy, q), 2)
