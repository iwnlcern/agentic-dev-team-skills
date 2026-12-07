"""Authority's consumer of real Engine approval stamps."""

from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock

from relay_engine import approval_seal, approvals, claims, errors, queries, slips, stamps
from relay_engine.tests.records_support import RecordsStore
from relay_engine.tests.test_claims import REVIEWER
from relay_engine.tests import test_slips, test_submit
from relay_engine.tests.test_refs import Repo, clean_git_environment, git
from relay_engine.tests.test_submit import FOREIGN, IMPL, PLANNER, PROJECT, draft


class StampFixture:
    def stamp_request(self, request, sender=IMPL, *, consume=True):
        # The absent consumer leaves the unchanged Engine operation available as
        # the red-first control. The test still exercises a real stamp and locks.
        hook = getattr(claims, 'on_stamped', None) if consume else None
        ctx = replace(self.ctx(sender), after_stamp=hook,
                      after_admit_writes=getattr(claims, 'STAMP_WRITES', frozenset()))
        plan = stamps.stamp_prepare(self.conn, ctx, request.relay_id)
        return stamps.stamp(self.conn, ctx, plan, 'reviewed exact artifacts')

    def make_request(self, kind, *paths, to=IMPL.address, parent=None):
        return self.submit(draft(kind=kind, needs='review', to=to,
                                 parent=None if parent is None else parent.relay_id,
                                 refs=tuple('file:' + str(path) for path in paths)))

    def approval_state(self):
        tables = ('approvals', 'relays', 'snapshots', 'recipients', 'verification_requests',
                  'verification_answers', 'authority_events')
        return tuple(self.conn.execute(f'SELECT * FROM {table} ORDER BY rowid').fetchall()
                     for table in tables)


class AuthorityStampTests(StampFixture, RecordsStore):
    def claim(self, stamp):
        return SimpleNamespace(relay_id=stamp.notice_relay_id)

    def claim_events(self):
        chain = approval_seal.current_chain(PROJECT)
        return [event for event in approvals.events_after(self.conn, PROJECT, chain, -1)
                if event.kind == 'claim-recorded']

    def test_stamp_records_a_claim_and_pending_verification_for_each_real_lock(self):
        request = self.make_request('PLAN', self.plan, self.design,
                                    to=', '.join((IMPL.address, REVIEWER.address)))
        stamp = self.stamp_request(request)
        self.assertEqual(len(stamp.locked_handles), 2)
        self.assertEqual(self.conn.execute(
            'SELECT kind, snapshot_handle, snapshot_request_relay_id, reviewer_seat_id'
            ' FROM verification_requests WHERE claim_relay_id=? ORDER BY snapshot_handle',
            (stamp.notice_relay_id,)).fetchall(),
            [('plan', handle, request.relay_id, REVIEWER.seat_id) for handle in stamp.locked_handles])
        event, = self.claim_events()
        self.assertEqual(event.payload['claim_relay_id'], stamp.notice_relay_id)
        self.assertEqual([lock['snapshot_handle'] for lock in event.payload['locks']],
                         list(stamp.locked_handles))
        self.assertEqual(self.state(self.claim(stamp)), 'pending')
        self.assertEqual(self.conn.execute('SELECT count(*) FROM verification_answers').fetchone(), (0,))

        second = self.stamp_request(request, REVIEWER)
        self.assertEqual(second.locked_handles, ())
        self.assertIsNone(self.request(self.claim(second)))
        self.assertEqual(self.claim_events(), [event])

    def test_repeated_artifact_uses_highest_handle_like_relay_approve(self):
        twin = self.make_request('PLAN', self.plan, self.plan)
        approved = self.answer(twin, 'approve', self.plan)
        twin_handles = self.conn.execute(
            'SELECT handle FROM snapshots WHERE relay_id=? ORDER BY handle',
            (twin.relay_id,)).fetchall()
        self.assertEqual(len(twin_handles), 2)
        relay_lock, = claims.claim_locks(self.conn, approved.relay_id)
        self.assertEqual(relay_lock.snapshot_handle, twin_handles[-1][0])

        request = self.make_request('PLAN', self.plan, self.plan)
        stamp = self.stamp_request(request)
        self.assertEqual(len(stamp.locked_handles), 2)
        stamp_lock, = claims.claim_locks(self.conn, stamp.notice_relay_id)
        self.assertEqual(stamp_lock, replace(relay_lock, snapshot_handle=max(stamp.locked_handles),
                                             request_relay_id=request.relay_id))

    def test_stamp_claim_only_holds_locks_left_by_earlier_relay_approve(self):
        request = self.make_request('PLAN', self.plan, self.design,
                                    to=', '.join((IMPL.address, REVIEWER.address)))
        approved = self.answer(request, 'approve', self.plan)
        prior_lock, = claims.claim_locks(self.conn, approved.relay_id)
        self.assertEqual(prior_lock.artifact, str(self.plan))

        stamp = self.stamp_request(request, REVIEWER)
        locks = claims.claim_locks(self.conn, stamp.notice_relay_id)
        self.assertEqual([lock.artifact for lock in locks], [str(self.design)])
        stamp_lock, = locks
        self.assertEqual(stamp.locked_handles, (stamp_lock.snapshot_handle,))
        self.assertEqual(claims.claim_locks(self.conn, approved.relay_id), (prior_lock,))

    def test_stamp_keeps_its_own_older_revision_lock(self):
        clean_git_environment(self)
        older, newer = 'older plan\n', 'newer plan\n'
        repo = Repo({'plan.md': older})
        self.addCleanup(repo.close)
        self.directory.checkouts['bivpak'] = repo.path
        older_ref = f"bivpak@{git(repo.path, 'rev-parse', 'HEAD')}:plan.md"
        repo.commit_files({'plan.md': newer})
        newer_ref = f"bivpak@{git(repo.path, 'rev-parse', 'HEAD')}:plan.md"

        request = self.submit(draft(kind='PLAN', needs='review', refs=(older_ref, newer_ref),
                                    to=', '.join((IMPL.address, REVIEWER.address))))
        older_handle, newer_handle = (row[0] for row in self.conn.execute(
            'SELECT handle FROM snapshots WHERE relay_id=? ORDER BY handle', (request.relay_id,)))
        artifact = 'repo-1:plan.md'
        older_digest, newer_digest = (sha256(body.encode()).hexdigest() for body in (older, newer))
        older_lock = claims.ClaimLock(artifact, older_handle, request.relay_id, older_digest)
        newer_lock = claims.ClaimLock(artifact, newer_handle, request.relay_id, newer_digest)

        approved = self.submit(draft(kind='PLAN-REVIEW', verdict='approve', parent=request.relay_id,
                                     to=PLANNER.address, cc=self.issuers, refs=(newer_ref,)), IMPL)
        self.assertEqual(claims.claim_locks(self.conn, approved.relay_id), (newer_lock,))

        stamp = self.stamp_request(request, REVIEWER)
        self.assertEqual(stamp.locked_handles, (older_handle,))
        self.assertEqual(self.conn.execute(
            'SELECT handle, locked_by FROM snapshots WHERE relay_id=? ORDER BY handle',
            (request.relay_id,)).fetchall(),
            [(older_handle, stamp.notice_relay_id), (newer_handle, approved.relay_id)])
        self.assertEqual(claims.claim_locks(self.conn, stamp.notice_relay_id), (older_lock,),
                         'stamp must claim its older snapshot')
        self.assertEqual(self.conn.execute(
            'SELECT kind, snapshot_handle, snapshot_request_relay_id'
            ' FROM verification_requests WHERE claim_relay_id=?',
            (stamp.notice_relay_id,)).fetchall(), [('plan', older_handle, request.relay_id)])
        self.assertEqual(claims.claim_locks(self.conn, approved.relay_id), (newer_lock,))

    def test_stamp_verification_and_claim_event_keep_request_kind(self):
        for kind, artifact in (('DESIGN', self.design), ('PLAN', self.plan)):
            with self.subTest(kind=kind):
                stamp = self.stamp_request(self.make_request(kind, artifact))
                rows = self.conn.execute(
                    'SELECT kind FROM verification_requests WHERE claim_relay_id=?',
                    (stamp.notice_relay_id,)).fetchall()
                self.assertEqual(rows, [(kind.lower(),)])
                event, = [event for event in self.claim_events()
                          if event.payload['claim_relay_id'] == stamp.notice_relay_id]
                self.assertEqual(event.payload['kind'], kind.lower())

    def test_stamped_plan_needs_a_normal_review_then_issues_and_act_allows(self):
        go = self.go()
        request = self.make_request('PLAN', self.plan, parent=go)
        stamp = self.stamp_request(request)
        claim = self.claim(stamp)
        notice = queries.approval_for_notice(self.conn, stamp.notice_relay_id, project_id=PROJECT)
        self.assertEqual(notice.approver_seat_id, IMPL.seat_id)
        self.assertEqual(self.conn.execute(
            'SELECT sender_special, kind FROM relays WHERE id=?',
            (stamp.notice_relay_id,)).fetchone(), ('system', 'SITREP'))
        self.assertEqual(self.state(claim), 'pending')
        self.assertIsNotNone(self.request(claim), 'the stamp must file a real verification request')
        self.verify(claim)
        self.assertEqual(self.state(claim), 'approved')

        # Keep the claim, lock, and REVIEW intact. Suppress only the notice read
        # so the ordinary issuance path refuses instead of counting it.
        with mock.patch.object(queries, 'approval_for_notice', return_value=None) as read:
            refused = self.issue(claim)
        self.assertIsNone(self.slip(refused))
        read.assert_called()
        allowed = self.issue(claim)
        self.assertEqual(self.act().slip_id, self.issued(allowed))

    def test_reviewer_objection_still_decides_stamp_made_claim(self):
        request = self.make_request('PLAN', self.plan)
        claim = self.claim(self.stamp_request(request))
        self.assertEqual(self.state(claim), 'pending')
        self.assertIsNotNone(self.request(claim), 'the stamp must file a real verification request')
        self.verify(claim, 'must-revise')
        self.assertEqual(self.state(claim), 'objected')

    def test_stamped_design_without_refs_lifts_design_objection(self):
        go = self.go()
        old = self.make_request('DESIGN', self.design, parent=go)
        objection = self.answer(old, 'must-revise', self.design, kind='design')
        replacement = self.make_request('DESIGN', self.design, parent=objection)
        stamp = self.stamp_request(replacement)
        self.assertEqual(len(stamp.locked_handles), 1)
        self.assertFalse(any(edge.kind == 'ref' for edge in
                             queries.points_to(self.conn, stamp.notice_relay_id)))
        claim = self.claim(stamp)
        self.assertIsNotNone(self.request(claim), 'the design stamp must file a claim')
        self.verify(claim)
        plan = self.approved('plan', parent=stamp.notice_relay_id)
        self.verify(plan)
        issued = self.issue(plan)
        self.assertEqual(self.claim_artifacts(issued, 'design'),
                         {('design', stamp.notice_relay_id): [str(self.design)]})

    def test_non_holder_plan_stamp_is_not_the_holder_approval(self):
        go = self.go()
        request = self.make_request('PLAN', self.plan, to=REVIEWER.address, parent=go)
        stamp = self.stamp_request(request, REVIEWER)
        self.assertEqual(len(stamp.locked_handles), 1)
        claim = self.claim(stamp)
        self.assertIsNotNone(self.request(claim), 'non-holder still files its own stamp claim')
        self.verify(claim)
        self.assertIsNone(self.slip(self.issue(claim)))

    def test_plain_sitrep_and_foreign_notice_do_not_decide(self):
        go = self.go()
        plain = self.submit(draft(parent=go.relay_id))
        complete = queries.lineage(self.conn, go.relay_id)
        self.assertEqual(slips._decide(self.conn, queries.lineage(self.conn, plain.relay_id),
                                       IMPL.seat_id),
                         slips._decide(self.conn, complete, IMPL.seat_id))

        # Real foreign approval, injected only into the reader's test walk to
        # exercise its own project predicate independently of ancestry admission.
        foreign = self.submit(draft(kind='PLAN', needs='review', to=test_slips.QIMPL.address,
                                    refs=('file:' + str(self.design),)), FOREIGN)
        notice = self.stamp_request(foreign, test_slips.QIMPL, consume=False)
        self.assertEqual(len(notice.locked_handles), 1)
        self.assertIsNotNone(queries.approval_for_notice(
            self.conn, notice.notice_relay_id, project_id=FOREIGN.project_id))
        foreign_lineage = queries.lineage(self.conn, notice.notice_relay_id)
        baseline = slips._decide(self.conn, complete, IMPL.seat_id)
        with mock.patch.object(queries, 'approval_for_notice',
                               wraps=queries.approval_for_notice) as lookup:
            result = slips._decide(self.conn, [*foreign_lineage, *complete], IMPL.seat_id)
        # The foreign request adds a referenced path, but its notice must not
        # add a decision or pin for it in this project's walk.
        self.assertEqual(result[1:], baseline[1:])
        lookup.assert_called_once_with(self.conn, notice.notice_relay_id, project_id=PROJECT)

    def test_historical_unbundled_request_refuses_with_its_authority_error(self):
        historical = test_slips.TestNoBundle.imported_parent(self)
        request = self.submit(draft(kind='PLAN', needs='review', to=IMPL.address,
                                    parent=historical, refs=('file:' + str(self.plan),)))
        self.assertEqual(self.conn.execute(
            'SELECT bundle_id FROM relays WHERE id=?', (request.relay_id,)).fetchone(), (None,))
        before = self.approval_state()
        ctx = self.ctx(IMPL)
        plan = stamps.stamp_prepare(self.conn, ctx, request.relay_id)
        self.conn.execute('BEGIN IMMEDIATE').close()
        try:
            control = stamps.stamp_step(self.conn, ctx, plan, 'same real lock')
            self.assertEqual(len(control.locked_handles), 1)
        finally:
            self.conn.rollback()
        self.assertEqual(self.approval_state(), before)
        with self.assertRaises(errors.EngineError) as refused:
            self.stamp_request(request)
        self.assertEqual(refused.exception.code, 'E-AUTHORITY-NO-BUNDLE')
        self.assertEqual(self.approval_state(), before)


class StampWithoutChainTests(StampFixture, test_submit.Store):
    def test_hook_fault_rolls_back_the_whole_stamp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        artifact = Path(directory.name).resolve() / 'plan.md'
        artifact.write_bytes(b'plan to stamp\n')
        request = self.make_request('PLAN', artifact)
        self.assertFalse(self.conn.execute(
            'SELECT 1 FROM approval_chains WHERE project_id=?', (PROJECT,)).fetchone())
        before = self.approval_state()
        with self.assertRaises(errors.EngineError) as refused:
            self.stamp_request(request)
        self.assertEqual(refused.exception.code, 'E-STAMP-HOOK')
        self.assertEqual(self.approval_state(), before)
