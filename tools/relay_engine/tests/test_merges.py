"""Merge-path and queue-apply contracts."""

from contextlib import closing
from dataclasses import replace
from pathlib import Path
import re
import sqlite3
import tempfile
import unittest
from unittest import mock

from relay_engine import approval_seal, approvals, claims, errors, merges, restore_cancel, schema, slips, strings, submit
from relay_engine.tests import records_support
from relay_engine.tests.test_claims import REVIEWER, SECOND
from relay_engine.tests.test_records_slips import attach_renderer
from relay_engine.tests.test_slips import SlipStore
from relay_engine.tests.test_submit import IMPL, ORCH, OTHER, PLANNER, PROJECT, draft


class TestMergeSchema(unittest.TestCase):
    def setUp(self):
        self.catalogue = sqlite3.connect(":memory:")
        self.addCleanup(self.catalogue.close)
        schema.init_v3(self.catalogue)

    def probe(self, table):
        """Execute the stored DDL under a probe name, outside the Authority schema."""
        row = self.catalogue.execute(
            "SELECT sql FROM sqlite_schema WHERE type = 'table' AND name = ?",
            (table,),
        ).fetchone()
        self.assertIsNotNone(row, table)
        ddl, substitutions = re.subn(
            r"^CREATE TABLE (?:IF NOT EXISTS )?" + re.escape(table) + r"(?=\s*\()",
            "CREATE TABLE probe",
            row[0],
        )
        self.assertEqual(substitutions, 1, table)
        self.assertTrue(ddl.rstrip().endswith("STRICT"), table)
        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        conn.execute("PRAGMA foreign_keys = OFF")  # Column constraints only.
        conn.execute(ddl)
        return conn

    def insert(self, table, *, invalid=False, **fields):
        # One independent probe per row, so an existing key cannot cause the refusal.
        conn = self.probe(table)
        columns = ", ".join(fields)
        slots = ", ".join("?" for _ in fields)
        sql = f"INSERT INTO probe ({columns}) VALUES ({slots})"
        if invalid:
            with self.assertRaisesRegex(sqlite3.IntegrityError, "CHECK constraint failed"):
                conn.execute(sql, tuple(fields.values()))
        else:
            conn.execute(sql, tuple(fields.values()))
            self.assertEqual(conn.execute("SELECT count(*) FROM probe").fetchone(), (1,))

    def test_new_kinds_declare_class(self):
        granting = ("merge-requested", "merge-go-ahead", "apply-stale")
        removing = ("merge-claim-closed", "merge-target-changed")
        for expected, kinds in (("granting", granting), ("removing", removing)):
            for kind in kinds:
                with self.subTest(kind=kind):
                    self.assertEqual(approvals.KINDS.get(kind), expected)
                    self.assertEqual(approvals._declaration(kind, None), (kind,))
        for first, second in ((granting[0], removing[0]), (removing[0], granting[0])):
            with self.subTest(first=first, second=second):
                with self.assertRaisesRegex(approvals.RecordsFault, "authority.declaration-mixed"):
                    approvals._declaration(first, (first, second))

    def test_merge_tables_strict(self):
        intent = dict(claim_id="relay", source="orchestrator", surface=None, waive=0,
                      slip_id="slip", recorded_at=1)
        outcome = dict(apply_key="key", project_id="project", call="merges.operator_go_ahead",
                       arguments_sha256="a" * 64, status="applied", receipt_id="receipt",
                       stale_pin=None, recorded_at=1)
        claim = dict(id="relay", project_id="project", bundle_id="bundle",
                     repository_id="repo", pr=1, head="a" * 40, head_branch="change",
                     target_branch="main", claimer_seat_id="seat", measured_by="seat-supplied",
                     state="open", close_reason=None, created_at=1, closed_at=None)
        alarm = dict(slip_id="slip", project_id="project", pr=1, merge_commit="a" * 40,
                     target="main", measured_base="other", recorded_at=1)
        controls = (
            ("merge_intents", intent), ("apply_outcomes", outcome), ("merge_claims", claim),
            ("merge_requests", dict(claim_id="relay", seat_id="seat", requested_at=1)),
            ("waiver_findings", dict(claim_relay_id="relay", finding_id="finding", finding_set="shown")),
            ("merge_alarms", alarm), ("merge_alarms", dict(alarm, merge_commit="a" * 64)),
        )
        for table, row in controls:
            with self.subTest(table=table, control=True, row=row):
                self.insert(table, **row)
        invalid = (
            ("merge_intents", intent, {"surface": "page"}),
            ("merge_intents", intent, {"waive": 1}),
            ("apply_outcomes", outcome, {"status": "stale"}),
            ("apply_outcomes", outcome, {"apply_key": "x" * 257}),
            ("apply_outcomes", outcome, {"apply_key": "x\0x"}),
            ("merge_claims", claim, {"closed_at": 2, "close_reason": "merged"}),
            ("merge_alarms", alarm, {"pr": 0}),
            ("merge_alarms", alarm, {"merge_commit": "A" * 40}),
            ("merge_alarms", alarm, {"merge_commit": "a" * 39}),
            ("merge_alarms", alarm, {"measured_base": "main"}),
            ("merge_alarms", alarm, {"target": ""}),
            ("merge_alarms", alarm, {"recorded_at": -1}),
        )
        for table, row, change in invalid:
            with self.subTest(table=table, change=change):
                self.insert(table, invalid=True, **(row | change))

    def test_lock_free_requests(self):
        merge = dict(claim_relay_id="relay", artifact="merge", kind="merge",
                     snapshot_handle=None, snapshot_request_relay_id=None, content_sha256=None,
                     request_relay_id=None, reviewer_seat_id=None, created_at=1)
        design = dict(merge, artifact="design", kind="design", snapshot_handle=1,
                      snapshot_request_relay_id="request", content_sha256="a" * 64)
        for row in (merge, design):
            with self.subTest(kind=row["kind"], control=True):
                self.insert("verification_requests", **row)
        for row in (dict(merge, artifact="design", kind="design"),
                    dict(merge, content_sha256="a" * 64), dict(design, content_sha256=None)):
            with self.subTest(row=row):
                self.insert("verification_requests", invalid=True, **row)


def _read_fixture_session(conn):
    conn.execute('SELECT 1').close()


class TestMergeClaims(SlipStore):
    repository = 'repo-1'
    head = 'a' * 40
    head_branch = 'work'
    target_branch = 'v3'
    pr = 24

    def setUp(self):
        super().setUp()
        start = self.submit(draft(kind='SITREP', to=ORCH.address, bundle='merge-work'), PLANNER)
        _, _, grant = self.build(bundle='merge-work', prefix=start.relay_id)
        self.assertEqual(self.act(branch=self.head_branch).outcome, 'allow')
        self.bundle_id = self.relay(grant.relay_id)['bundle_id']

    def merge_claim(self, *, sender=PLANNER, repo=None, head=None, branch=None, pr=None, target=None,
                    sender_check=_read_fixture_session, now_ms=None, restore_authorizer=None):
        from relay_engine import merges
        ctx = replace(self.ctx(sender), sender_check=sender_check)
        return merges.merge_claim(self.conn, ctx,
                                  self.repository if repo is None else repo, self.pr if pr is None else pr,
                                  self.head if head is None else head,
                                  self.head_branch if branch is None else branch,
                                  self.target_branch if target is None else target,
                                  self.clock if now_ms is None else now_ms,
                                  restore_authorizer=restore_authorizer)

    def assert_refused(self, code, **kwargs):
        from relay_engine import merges
        before = self.conn.total_changes
        with self.assertRaises(merges.MergeClaimRefused) as error:
            self.merge_claim(**kwargs)
        self.assertEqual(error.exception.code, code)
        self.assertEqual(self.conn.total_changes, before)
        self.assertFalse(self.conn.in_transaction)

    def test_merge_claim_files_request(self):
        claims.assign_reviewer(self.conn, PLANNER.team_instance_id, SECOND.seat_id,
                               'operator', self.clock, surface='page')
        def granting_rows():
            return (self.counts()['relays'],
                    self.conn.execute('SELECT count(*) FROM merge_claims').fetchone()[0],
                    self.conn.execute('SELECT count(*) FROM verification_requests').fetchone()[0],
                    len(self.events('claim-recorded')))

        before = granting_rows()
        record = approvals.record
        observed = []
        injected = OSError('fail in the granting turn after the filer')

        def record_or_stop(conn, project_id, kind, payload, **kwargs):
            if kind == 'claim-recorded':
                claim_id = payload['claim_relay_id']
                observed.append((conn.in_transaction, self.relay(claim_id)['sender_special']))
                raise injected
            return record(conn, project_id, kind, payload, **kwargs)

        with mock.patch.object(approvals, 'record', side_effect=record_or_stop):
            with self.assertRaises(Exception) as caught:
                self.merge_claim()
        chain = caught.exception
        while chain is not None and chain is not injected:
            chain = chain.__cause__
        self.assertIs(chain, injected)
        self.assertEqual(observed, [(True, 'system')])
        self.assertFalse(self.conn.in_transaction)
        self.assertEqual(granting_rows(), before)

        claim_ms = self.clock + 100
        claim_id = self.merge_claim(now_ms=claim_ms)
        relay = self.relay(claim_id)
        self.assertEqual(relay['created_at'], claim_ms)
        self.assertEqual(self.conn.execute(
            'SELECT created_at FROM merge_claims WHERE id = ?', (claim_id,)).fetchone(), (claim_ms,))
        self.assertEqual(granting_rows(), tuple(value + 1 for value in before))
        self.assertEqual((relay['kind'], relay['needs'], relay['sender_special'], relay['bundle_id']),
                         ('REVIEW', 'review', 'system', self.bundle_id))
        self.assertEqual(self.conn.execute(
            'SELECT seat_id FROM recipients WHERE relay_id = ? AND role = ?',
            (claim_id, 'to')).fetchall(), [(SECOND.seat_id,)])
        row = self.conn.execute(
            'SELECT artifact, kind, snapshot_handle, snapshot_request_relay_id, content_sha256,'
            ' request_relay_id, reviewer_seat_id FROM verification_requests WHERE claim_relay_id = ?',
            (claim_id,)).fetchall()
        self.assertEqual(row, [('merge', 'merge', None, None, None, claim_id, SECOND.seat_id)])
        body = self.conn.execute('SELECT body FROM bodies WHERE relay_id = ?', (claim_id,)).fetchone()[0]
        self.assertIn(claims.CLAIM_CHECKS['merge'][0].encode(), body)
        before = self.conn.total_changes
        self.assertEqual(self.merge_claim(), claim_id)
        self.assertEqual(self.conn.total_changes, before)

    def test_merge_claim_busy_at_begin_never_checks_session_or_writes(self):
        with tempfile.TemporaryDirectory() as directory:
            path = directory + '/merge.db'
            writer = sqlite3.connect(path)
            caller = sqlite3.connect(path, timeout=0)
            try:
                self.conn.backup(writer)
                writer.execute('BEGIN IMMEDIATE')
                sender_check = mock.Mock(side_effect=_read_fixture_session)
                filer = mock.Mock(wraps=submit.file_system_review_request)
                trace = []
                caller.set_trace_callback(trace.append)
                with mock.patch.object(self, 'conn', caller), mock.patch.object(
                        submit, 'file_system_review_request', filer):
                    with self.assertRaises(errors.EngineError) as refused:
                        self.merge_claim(sender_check=sender_check)
                self.assertEqual(refused.exception.code, 'E-STORE-BUSY')
                self.assertIn('BEGIN IMMEDIATE', [sql.strip().upper() for sql in trace])
                sender_check.assert_not_called()
                filer.assert_not_called()
                self.assertEqual(caller.total_changes, 0)
                self.assertFalse(caller.in_transaction)
            finally:
                caller.close()
                writer.close()

    def test_merge_claim_refuses_stale_session_before_write(self):
        fault = errors.error_for('E-SENDER-NOT-CURRENT', reason='session_not_current')
        seen = []

        def stale(conn):
            seen.append(conn.in_transaction)
            raise fault

        before = self.conn.total_changes
        with self.assertRaises(errors.EngineError) as refused:
            self.merge_claim(sender_check=stale)
        self.assertEqual(refused.exception.code, fault.code)
        self.assertEqual(seen, [True])
        self.assertEqual(self.conn.total_changes, before)
        self.assertFalse(self.conn.in_transaction)

    def test_merge_claim_propagates_denied_sender_sql_as_fault(self):
        before = self.conn.total_changes

        def write(conn):
            conn.execute('CREATE TABLE sender_check_probe (value TEXT)').close()

        with self.assertRaises(sqlite3.DatabaseError):
            self.merge_claim(sender_check=write)
        self.assertFalse(self.conn.in_transaction)
        self.assertEqual(self.conn.total_changes, before)
        self.assertIsNone(self.conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE name = 'sender_check_probe'").fetchone())

    def test_merge_claim_restores_caller_authorizer(self):
        def authorizer(action, table, column, database, trigger):
            if action == sqlite3.SQLITE_READ and table == 'findings':
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        self.conn.set_authorizer(authorizer)
        self.addCleanup(self.conn.set_authorizer, None)
        with mock.patch.object(submit, 'run_sender_check', wraps=submit.run_sender_check) as check, \
                mock.patch.object(submit, 'file_system_review_request',
                                  wraps=submit.file_system_review_request) as filer:
            claim_id = self.merge_claim(restore_authorizer=authorizer)
        self.assertIs(check.call_args.kwargs['restore_authorizer'], authorizer)
        self.assertIs(filer.call_args.kwargs['restore_authorizer'], authorizer)
        self.assertIsNone(filer.call_args.args[1].sender_check)
        with self.assertRaises(sqlite3.DatabaseError):
            self.conn.execute('SELECT * FROM findings')
        self.assertEqual(self.relay(claim_id)['sender_special'], 'system')

        def assert_authorizer():
            with self.assertRaises(sqlite3.DatabaseError) as rejected:
                self.conn.execute('SELECT count(*) FROM findings').close()
            self.assertEqual(rejected.exception.sqlite_errorcode, sqlite3.SQLITE_AUTH)

        with self.subTest(path='same-head'):
            self.assertEqual(self.merge_claim(restore_authorizer=authorizer), claim_id)
            assert_authorizer()

        self.restore()
        self.conn.set_authorizer(authorizer)
        record = approvals.record

        def observe_close(conn, project, kind, payload, **kwargs):
            if kind == 'merge-claim-closed':
                self.assertEqual(payload['reason'], 'withdrawn')
                assert_authorizer()
            return record(conn, project, kind, payload, **kwargs)

        with self.subTest(path='cut-successor'), \
                mock.patch.object(approvals, 'record', side_effect=observe_close) as records:
            self.assertNotEqual(self.merge_claim(restore_authorizer=authorizer), claim_id)
            self.assertIn('merge-claim-closed', [call.args[2] for call in records.call_args_list])
            assert_authorizer()

    def test_merge_claim_refuses_missing_session_check(self):
        before = self.conn.total_changes
        with self.assertRaises(errors.EngineError):
            self.merge_claim(sender_check=None)
        self.assertEqual(self.conn.total_changes, before)
        self.assertFalse(self.conn.in_transaction)

    def test_merge_claim_refuses_reviewer_address_bound_to_other_seat(self):
        original = self.directory.resolve

        def misroute(address, sender):
            return SECOND if address == REVIEWER.address else original(address, sender)

        with mock.patch.object(self.directory, 'resolve', side_effect=misroute):
            self.assert_refused('no-reviewer')

    def test_claim_recorded_carries_merge_identity(self):
        claim_id = self.merge_claim()
        event, = [event for event in self.events('claim-recorded')
                  if event.payload['claim_relay_id'] == claim_id]
        payload = event.payload
        self.assertEqual(payload['kind'], 'merge')
        self.assertEqual(payload['body_sha256'], self.relay(claim_id)['body_sha256'])
        self.assertEqual(payload['request_relay_id'], claim_id)
        self.assertEqual(payload['reviewer_seat_id'], REVIEWER.seat_id)
        self.assertEqual(payload['merge_claim'], {
            'repository_id': self.repository, 'bundle_id': self.bundle_id, 'pr': self.pr,
            'head': self.head, 'head_branch': self.head_branch, 'target_branch': self.target_branch,
            'claimer_seat_id': PLANNER.seat_id, 'measured_by': 'seat-supplied',
        })

    def test_merge_claim_bundle_from_binding(self):
        self.assert_refused('head-branch-unbound', branch='unbound')
        self.assert_refused('not-planner', sender=OTHER)
        claim_id = self.merge_claim()
        row = self.conn.execute('SELECT bundle_id, repository_id, pr, head, head_branch, target_branch,'
                                ' claimer_seat_id, measured_by FROM merge_claims WHERE id = ?',
                                (claim_id,)).fetchone()
        self.assertEqual(row, (self.bundle_id, self.repository, self.pr, self.head, self.head_branch,
                               self.target_branch, PLANNER.seat_id, 'seat-supplied'))

    def test_merge_claim_refusals(self):
        self.assert_refused('repository-unknown', repo='unregistered')
        for seat, code in ((REVIEWER, 'no-reviewer'), (ORCH, 'no-orchestrator')):
            with self.subTest(code=code):
                self.conn.execute("UPDATE seats SET state = 'stood-down' WHERE id = ?", (seat.seat_id,))
                self.conn.commit()
                self.assert_refused(code)
                self.conn.execute("UPDATE seats SET state = 'occupied' WHERE id = ?", (seat.seat_id,))
                self.conn.commit()

    def test_new_head_closes_old_claim_first(self):
        old = self.merge_claim()
        relays_before = self.counts()['relays']
        new_head = 'b' * 40
        record = approvals.record
        fault = OSError('stop before recording the new claim')

        def record_until_new_claim(conn, project_id, kind, payload, **kwargs):
            if kind == 'claim-recorded':
                raise fault
            return record(conn, project_id, kind, payload, **kwargs)

        with mock.patch.object(approvals, 'record', side_effect=record_until_new_claim):
            with self.assertRaises(Exception) as stopped:
                self.merge_claim(head=new_head)
        cause = stopped.exception
        while cause is not None and cause is not fault:
            cause = cause.__cause__
        self.assertIs(cause, fault)
        self.assertFalse(self.conn.in_transaction)
        self.assertEqual(self.counts()['relays'], relays_before)
        self.assertEqual(self.conn.execute(
            'SELECT id, head, state, close_reason FROM merge_claims').fetchall(),
            [(old, self.head, 'closed', 'head-moved')])
        new = self.merge_claim(head=new_head)
        self.assertNotEqual(new, old)
        self.assertEqual(self.conn.execute(
            'SELECT head, state FROM merge_claims WHERE id = ?', (new,)).fetchone(),
            (new_head, 'open'))

    def test_filer_refusal_preserves_committed_head_moved_close(self):
        old = self.merge_claim()
        before = self.counts()['relays']
        fault = errors.error_for('E-SYSTEM-REVIEW-REFUSED', reason='fixture refuses new filing')
        with mock.patch.object(submit, 'file_system_review_request', side_effect=fault):
            with self.assertRaises(errors.EngineError) as refused:
                self.merge_claim(head='b' * 40)
        self.assertEqual(refused.exception.code, 'E-SYSTEM-REVIEW-REFUSED')
        self.assertFalse(self.conn.in_transaction)
        self.assertEqual(self.counts()['relays'], before)
        self.assertEqual(self.conn.execute(
            'SELECT id, state, close_reason FROM merge_claims').fetchall(),
            [(old, 'closed', 'head-moved')])
        self.assertEqual(self.conn.execute(
            "SELECT claim_relay_id FROM verification_requests WHERE kind = 'merge'").fetchall(),
            [(old,)])
        self.assertEqual([event.payload['claim_relay_id'] for event in self.events('claim-recorded')
                          if event.payload['kind'] == 'merge'], [old])

    def test_pr_closed_ends(self):
        from relay_engine import merges
        claim_id = self.merge_claim()
        before = self.conn.total_changes
        with self.assertRaises(ValueError):
            merges.pr_closed(self.conn, PLANNER.seat_id, claim_id, self.clock)
        self.assertEqual(self.conn.total_changes, before)
        merges.pr_closed(self.conn, ORCH.seat_id, claim_id, self.clock)
        self.assertEqual(self.conn.execute(
            'SELECT state, close_reason, closed_at FROM merge_claims WHERE id = ?',
            (claim_id,)).fetchone(), ('closed', 'pr-closed', self.clock))
        event, = self.events('merge-claim-closed')
        self.assertEqual(event.payload['claim_id'], claim_id)
        self.assertEqual(event.payload['reason'], 'pr-closed')

    def request_merge(self, claim, seat=ORCH):
        return merges.merge_request(self.conn, seat.seat_id, claim, self.clock)

    def pending(self):
        return merges.operator_pending(self.conn, PROJECT)

    def request_count(self, claim):
        return self.conn.execute(
            'SELECT count(*) FROM merge_requests WHERE claim_id = ?', (claim,)).fetchone()[0]

    def live_merge_slips(self):
        return tuple(row.slip_id for row in slips.standing(self.conn, ORCH.seat_id, self.clock).slips
                     if row.kind == 'merge')

    def assert_operator_pending(self, answer):
        self.assertEqual((answer.outcome, answer.code, answer.unblocker, answer.slip_id),
                         ('held', 'authority.operator-pending', 'operator', None))

    def restore(self):
        restore_cancel.cancel_all(self.conn, PROJECT, 'task5-restore', self.clock)

    def release_restore(self):
        restore_cancel.release(self.conn, PROJECT, 'operator', self.clock, surface='page')

    def test_orchestrator_request_issues_for_v3(self):
        claim = self.merge_claim()
        answer = self.request_merge(claim)
        event, = self.events('merge-requested')
        self.assertEqual(approvals.event_subject(event.kind, event.payload), claim)
        sid, = self.live_merge_slips()
        self.assertEqual(self.conn.execute(
            'SELECT issued_in, seat_id, issuer_seat_id FROM slips WHERE id = ?', (sid,)).fetchone(),
            (claim, ORCH.seat_id, ORCH.seat_id))
        self.assertEqual(self.conn.execute(
            'SELECT source, waive, slip_id FROM merge_intents WHERE claim_id = ?', (claim,)).fetchone(),
            ('orchestrator', 0, sid))
        effect = slips.Effect('pr-merge', self.repository, pr=self.pr, head=self.head)
        self.assertEqual(answer, slips.act(self.conn, ORCH.seat_id, effect, self.clock, digest=None))
        before = self.conn.total_changes
        self.assertEqual(self.request_merge(claim), answer)
        self.assertEqual(self.conn.total_changes, before)
        release = self.merge_claim(pr=self.pr + 1, target='main')
        self.assert_operator_pending(self.request_merge(release))
        self.assertEqual(self.request_count(release), 1)
        self.assertEqual(self.live_merge_slips(), (sid,))

    def test_merge_request_only_orchestrator(self):
        claim = self.merge_claim()
        before = self.conn.total_changes
        for seat in (PLANNER, IMPL):
            with self.subTest(seat=seat):
                answer = self.request_merge(claim, seat)
                self.assertEqual((answer.outcome, answer.code), ('deny', 'authority.not-issuer'))
                self.assertEqual(answer.reason, strings.render('authority-not-issuer'))
                self.assertEqual(self.conn.total_changes, before)

    def test_merge_request_closed_without_request(self):
        claim = self.merge_claim()
        merges.pr_closed(self.conn, ORCH.seat_id, claim, self.clock)
        before = self.conn.total_changes
        answer = self.request_merge(claim)
        self.assertEqual((answer.outcome, answer.code), ('deny', 'authority.slip-missing'))
        self.assertEqual(answer.reason, strings.render('authority-state', state='closed'))
        self.assertEqual(self.conn.total_changes, before)

    def test_merge_request_during_restore_hold(self):
        cut = self.merge_claim()
        self.restore()
        held = self.merge_claim(pr=self.pr + 1)
        self.assert_operator_pending(self.request_merge(held))
        self.assertEqual([row.claim_id for row in self.pending()], [held])
        self.assertIsNone(self.conn.execute(
            'SELECT id FROM slips WHERE issued_in = ?', (held,)).fetchone())
        self.release_restore()
        new = self.merge_claim(pr=self.pr + 2)
        self.request_merge(new)
        sid, = self.live_merge_slips()
        self.assert_operator_pending(self.request_merge(cut))
        self.assertEqual(self.request_count(cut), 1)
        self.assertEqual(self.live_merge_slips(), (sid,))
        self.assertEqual({row.claim_id for row in self.pending()}, {held, cut})

    def test_operator_pending_lists_and_clears(self):
        old = self.merge_claim(target='refs/heads/main')
        answer = self.request_merge(old)
        self.assert_operator_pending(answer)
        before = self.conn.total_changes
        self.assertEqual(self.request_merge(old), answer)
        self.assertEqual(self.conn.total_changes, before)
        self.assertEqual(self.pending(), [
            merges.OperatorPendingItem(old, self.repository, self.pr, self.head,
                                       'refs/heads/main', self.clock)])
        moved = self.merge_claim(head='b' * 40, target='main')
        self.assertEqual(self.pending(), [])
        self.assert_operator_pending(self.request_merge(moved))
        self.assertEqual([item.claim_id for item in self.pending()], [moved])
        merges.pr_closed(self.conn, ORCH.seat_id, moved, self.clock)
        self.assertEqual(self.pending(), [])

    def test_merge_slip_not_superseded(self):
        first = self.merge_claim()
        self.request_merge(first)
        first_id, = self.live_merge_slips()
        old_impl, = self.conn.execute(
            "SELECT id FROM slips WHERE kind = 'implement' AND state = 'live'").fetchone()
        _, _, grant = self.build(bundle='merge-work')
        new_impl = self.issued(grant)
        self.assertNotEqual(new_impl, old_impl)
        self.assertEqual(self.conn.execute(
            "SELECT bundle_id, repository_id, state FROM slips WHERE id = ?", (new_impl,)).fetchone(),
            (self.bundle_id, self.repository, 'live'))
        # Only an implementer can receive an implement slip, but the merge holder is the orchestrator.
        self.assertEqual(self.live_merge_slips(), (first_id,))
        second = self.merge_claim(pr=self.pr + 1)
        self.request_merge(second)
        self.assertEqual(len(self.live_merge_slips()), 2)
        self.assertIn(first_id, self.live_merge_slips())

    def test_cut_claim_succeeded_at_same_head(self):
        during = self.merge_claim()
        released = self.merge_claim(pr=self.pr + 1, target='main')
        self.restore()
        self.assert_operator_pending(self.request_merge(during))
        for old, pr, release in ((during, self.pr, False), (released, self.pr + 1, True)):
            with self.subTest(after_release=release):
                if release:
                    self.release_restore()
                target = 'main' if release else 'v3'
                new = self.merge_claim(pr=pr, target=target)
                self.assertNotEqual(new, old)
                self.assertEqual(self.conn.execute(
                    'SELECT state, close_reason FROM merge_claims WHERE id = ?', (old,)).fetchone(),
                    ('closed', 'withdrawn'))
                events = [event for event in self.events('merge-claim-closed')
                          if event.payload['claim_id'] == old]
                self.assertEqual([event.payload['reason'] for event in events], ['withdrawn'])
                self.assertEqual(self.conn.execute(
                    'SELECT count(*) FROM verification_requests WHERE kind = ? AND claim_relay_id = ?',
                    ('merge', new)).fetchone()[0], 1)
                before = self.conn.total_changes
                self.assertEqual(self.merge_claim(pr=pr), new)
                self.assertEqual(self.conn.total_changes, before)
                self.assertTrue({old, new}.isdisjoint(row.claim_id for row in self.pending()))
                self.assert_operator_pending(self.request_merge(new))
                self.assertIn(new, [row.claim_id for row in self.pending()])

    def events(self, kind):
        chain = approval_seal.current_chain(PROJECT)
        return [event for event in approvals.events_after(self.conn, PROJECT, chain, -1)
                if event.kind == kind]

    def assert_close_fault_voids_promptly(self, close):
        claim_id = self.merge_claim()
        path = Path(self.conn.execute('PRAGMA database_list').fetchone()[2])
        attach_renderer(self, PROJECT, path)
        chain = approval_seal.current_chain(PROJECT)
        before = approvals.events_after(self.conn, PROJECT, chain, -1)[-1].number
        relay_count = self.counts()['relays']
        execute = approvals._execute
        attempted = []

        def refuse_commit_once(conn, sql, arguments=()):
            if conn is self.conn and sql == 'COMMIT' and not attempted:
                event, = approval_seal.reservations_above(PROJECT, chain, before)
                self.assertEqual((event.kind, event.subject), ('merge-claim-closed', claim_id))
                attempted.append(event.number)
                raise sqlite3.OperationalError('fixture COMMIT did not store')
            return execute(conn, sql, arguments)

        def rows(conn):
            return conn.execute('SELECT id, state, close_reason FROM merge_claims').fetchall()

        with mock.patch.object(approvals, '_execute', side_effect=refuse_commit_once):
            with self.assertRaisesRegex(approvals.RecordsFault, 'authority.change-failed'):
                close(claim_id)
        number, = attempted
        with closing(sqlite3.connect(path)) as reader:
            events = approvals.events_after(reader, PROJECT, chain, before)
            self.assertEqual([(e.number, e.kind) for e in events], [(number, 'void')])
            self.assertEqual(rows(reader), [(claim_id, 'open', None)])
        self.assertEqual(self.counts()['relays'], relay_count)

        records_support.crash(self)
        attach_renderer(self, PROJECT, path)
        settlement = records_support.StoreSteps(self).start(PROJECT)
        self.assertEqual(settlement.outcome, 'nothing-open')
        self.assertEqual(rows(self.conn), [(claim_id, 'open', None)])
        self.assertEqual(self.counts()['relays'], relay_count)

    def test_pr_closed_commit_fault_voids_promptly(self):
        from relay_engine import merges

        self.assert_close_fault_voids_promptly(
            lambda claim: merges.pr_closed(self.conn, ORCH.seat_id, claim, self.clock),
        )

    def test_head_moved_close_commit_fault_voids_promptly(self):
        self.assert_close_fault_voids_promptly(lambda _claim: self.merge_claim(head='b' * 40))

    def assert_merge_slip_ended(self, slip, reason):
        self.assertEqual(self.conn.execute(
            'SELECT state, end_reason, revision FROM slips WHERE id = ?', (slip,)).fetchone(),
            ('ended', reason, 2))
        self.assertEqual(self.conn.execute(
            'SELECT event FROM slip_events WHERE slip_id = ? ORDER BY revision', (slip,)).fetchall(),
            [('issue',), ('end',)])

    def test_close_ends_live_slip(self):
        claim = self.merge_claim()
        self.request_merge(claim)
        slip, = self.live_merge_slips()
        moved = self.merge_claim(head='b' * 40)
        self.assert_merge_slip_ended(slip, 'head-moved')
        self.request_merge(moved)
        moved_slip, = self.live_merge_slips()
        merges.pr_closed(self.conn, ORCH.seat_id, moved, self.clock)
        self.assert_merge_slip_ended(moved_slip, 'pr-closed')

    def test_stopped_close_rolls_forward(self):
        from relay_engine import merges
        claim_id = self.merge_claim()
        self.request_merge(claim_id)
        slip, = self.live_merge_slips()
        write = approvals._write_event
        reserved = []

        def stop_after_reservation(conn, project, chain, number, kind, payload):
            if kind == 'merge-claim-closed':
                reserved.append(number)
                raise SystemExit('stop after close reservation')
            return write(conn, project, chain, number, kind, payload)

        self.conn.execute('BEGIN IMMEDIATE').close()
        try:
            with mock.patch.object(approvals, '_write_event', side_effect=stop_after_reservation):
                with self.assertRaisesRegex(SystemExit, 'stop after close reservation'):
                    merges._close_claim(self.conn, claim_id, 'pr-closed', self.clock)
        finally:
            if self.conn.in_transaction:
                self.conn.rollback()
        number, = reserved
        self.assertEqual(self.events('merge-claim-closed'), [])
        self.assertEqual(self.conn.execute(
            'SELECT state FROM merge_claims WHERE id = ?', (claim_id,)).fetchone(), ('open',))

        path = Path(self.conn.execute('PRAGMA database_list').fetchone()[2])
        records_support.crash(self)
        attach_renderer(self, PROJECT, path)
        result = records_support.StoreSteps(self).start(PROJECT)
        self.assertEqual((result.outcome, result.numbers), ('rolled-forward', (number,)))
        event, = self.events('merge-claim-closed')
        self.assertEqual((event.number, event.payload['claim_id'], event.payload['reason']),
                         (number, claim_id, 'pr-closed'))
        self.assertEqual(self.conn.execute(
            'SELECT state, close_reason FROM merge_claims WHERE id = ?', (claim_id,)).fetchone(),
            ('closed', 'pr-closed'))
        self.assert_merge_slip_ended(slip, 'pr-closed')

    def test_stopped_close_with_no_claim_row_asks(self):
        missing = '00000000-0000-4000-8000-000000000001'
        self.conn.execute('BEGIN IMMEDIATE').close()
        try:
            number = approvals.record(self.conn, PROJECT, 'merge-claim-closed',
                                      {'claim_id': missing, 'reason': 'pr-closed',
                                       'closed_at': self.clock})
        finally:
            self.conn.rollback()
        records_support.crash(self)
        result = records_support.StoreSteps(self).start(PROJECT)
        self.assertEqual((result.outcome, result.numbers), ('question', (number,)))
        self.assertEqual(self.events('merge-claim-closed'), [])
