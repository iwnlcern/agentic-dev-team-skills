"""Seat-supplied merge claims, requests and recorded closing turns."""

from contextlib import closing
from dataclasses import dataclass, replace
import json
import sqlite3
from typing import Literal

from . import approvals, claims, errors, guardrail, header, restore_cancel, slips, strings, submit


RELEASE_BRANCH = 'refs/heads/main'


@dataclass(frozen=True)
class OperatorPendingItem:
    claim_id: str
    repository_id: str
    pr: int
    head: str
    target_branch: str
    requested_at: int


class MergeClaimRefused(Exception):
    code: Literal['not-planner', 'no-orchestrator', 'no-reviewer', 'reviewer-withheld',
                  'head-branch-unbound', 'repository-unknown']

    def __init__(self, code):
        self.code = code
        super().__init__(code)


def _begin(conn):
    if conn.in_transaction:
        raise ValueError('a merge claim operation needs a clean connection')
    try:
        conn.execute('BEGIN IMMEDIATE').close()
    except sqlite3.OperationalError as error:
        if getattr(error, 'sqlite_errorcode', 0) & 0xff == sqlite3.SQLITE_BUSY:
            raise errors.error_for('E-STORE-BUSY') from error
        raise


def _rollback(conn, fault):
    try:
        if conn.in_transaction:
            conn.rollback()
    except sqlite3.Error as cleanup:
        fault.add_note(f'merge claim rollback failed: {cleanup}')


def _one(conn, sql, args):
    with closing(conn.execute(sql, args)) as cursor:
        return cursor.fetchone()


def _orchestrator_serves(conn, project_id, seat_id=None):
    return _one(conn, 'SELECT 1 FROM seats s JOIN team_instances t ON t.id = s.team_instance_id'
                      " WHERE t.project_id = ? AND t.closed_at IS NULL AND s.state != 'stood-down'"
                      " AND s.role = 'orchestrator-planner' AND (? IS NULL OR s.id = ?)",
                (project_id, seat_id, seat_id)) is not None


def _claim_bundle(conn, sender, repository_id, branch):
    project = sender.project_id
    if not _one(conn, 'SELECT 1 FROM repositories WHERE id = ? AND project_id = ?',
                (repository_id, project)):
        raise MergeClaimRefused('repository-unknown')
    bundle = _one(conn, 'SELECT b.id, b.name, b.team_instance_id FROM branch_bindings bb'
                        ' JOIN bundles b ON b.id = bb.bundle_id'
                        ' WHERE bb.repository_id = ? AND bb.branch = ? AND b.project_id = ?'
                        ' AND b.closed_at IS NULL', (repository_id, branch, project))
    if bundle is None:
        raise MergeClaimRefused('head-branch-unbound')
    if sender.team_instance_id != bundle[2] or not _one(
        conn, 'SELECT 1 FROM seats s JOIN team_instances t ON t.id = s.team_instance_id'
              " WHERE s.id = ? AND t.id = ? AND t.project_id = ? AND s.role = 'planner'"
              " AND t.closed_at IS NULL AND s.state != 'stood-down'",
        (sender.seat_id, bundle[2], project),
    ):
        raise MergeClaimRefused('not-planner')
    if not _orchestrator_serves(conn, project):
        raise MergeClaimRefused('no-orchestrator')
    return bundle


def _review_route(conn, ctx, team_id, restore_authorizer):
    try:
        reviewer = claims.reviewer_for(conn, team_id)
    except errors.EngineError as error:
        if error.code == 'E-REVIEWER-WITHHELD':
            raise MergeClaimRefused('reviewer-withheld') from error
        raise
    finally:
        # reviewer_for uses a metadata read guard, which releases its authorizer.
        if restore_authorizer is not None:
            conn.set_authorizer(restore_authorizer)
    project = ctx.sender.project_id
    row = _one(conn, "SELECT t.name || '.' || s.role FROM seats s"
                    ' JOIN team_instances t ON t.id = s.team_instance_id'
                    ' WHERE s.id = ? AND t.project_id = ?', (reviewer, project))
    if row is None:
        raise MergeClaimRefused('no-reviewer')
    address = row[0]
    system = submit.SeatRef(submit.SYSTEM, submit.SYSTEM, submit.SYSTEM, team_id, project)
    try:
        recipient = ctx.directory.resolve(address, system)
    except header.AddressRefused as error:
        raise MergeClaimRefused('no-reviewer') from error
    if (recipient.project_id, recipient.seat_id) != (project, reviewer):
        raise MergeClaimRefused('no-reviewer')

    class CheckedDirectory:
        def resolve(self, to, sender):
            if to != address or sender != system:
                raise header.AddressRefused("not this merge claim's checked address")
            return recipient

    return reviewer, address, CheckedDirectory()


def _grant(conn, ctx, bundle_name, route, identity, now_ms, restore_authorizer):
    reviewer, address, directory = route
    project = ctx.sender.project_id
    body = [f'Repository: {identity["repository_id"]}', f'PR: {identity["pr"]}',
            f'Head: {identity["head"]}', f'Head branch: {identity["head_branch"]}',
            f'Target branch: {identity["target_branch"]}', '', *claims.CLAIM_CHECKS['merge']]
    filing = replace(ctx, directory=directory, now_ms=lambda: now_ms, sender_check=None,
                     after_admit=None, after_stamp=None, after_rollback=None, operator=None,
                     hook_state=None)
    admitted = submit.file_system_review_request(
        conn, filing, bundle=bundle_name, to=address, subject='Verify merge claim',
        body_lines=body, restore_authorizer=restore_authorizer,
    )
    claim_id = admitted.relay_id
    digest = claims._body_digest(conn, claim_id)
    payload = {
        'claim_relay_id': claim_id, 'kind': 'merge', 'body_sha256': digest,
        'request_relay_id': claim_id, 'request_body_sha256': digest,
        'reviewer_seat_id': reviewer, 'locks': [], 'created_at': now_ms, 'merge_claim': identity,
    }

    def write():
        conn.execute(
            'INSERT INTO merge_claims (id, project_id, repository_id, bundle_id, pr, head, head_branch,'
            ' target_branch, claimer_seat_id, measured_by, state, created_at)'
            " VALUES (:id, :project_id, :repository_id, :bundle_id, :pr, :head, :head_branch,"
            " :target_branch, :claimer_seat_id, :measured_by, 'open', :created_at)",
            dict(identity, id=claim_id, project_id=project, created_at=now_ms),
        ).close()
        conn.execute(
            'INSERT INTO verification_requests (claim_relay_id, artifact, kind, request_relay_id,'
            " reviewer_seat_id, created_at) VALUES (?, 'merge', 'merge', ?, ?, ?)",
            (claim_id, claim_id, reviewer, now_ms),
        ).close()
        return claim_id

    return claims._record_writer(conn, project, 'claim-recorded', payload, write)


def merge_claim(conn, ctx, repository_id: str, pr: int, head: str, head_branch: str,
                target_branch: str, now_ms: int, *, restore_authorizer=None) -> str:
    """File one system review for a pair planner's pinned PR head."""
    if type(pr) is not int or not 1 <= pr < 2**63 or type(now_ms) is not int or not 0 <= now_ms < 2**63:
        raise ValueError('invalid PR number or claim time')
    if any(not isinstance(value, str) or not value or any(c in value for c in '\r\n\0')
           for value in (repository_id, head, head_branch, target_branch)):
        raise ValueError('merge identity fields must be nonempty single-line text')
    sender = ctx.sender
    while True:
        _begin(conn)
        try:
            submit.run_sender_check(conn, ctx, restore_authorizer=restore_authorizer)
            bundle, name, team_id = _claim_bundle(conn, sender, repository_id, head_branch)
            route = _review_route(conn, ctx, team_id, restore_authorizer)
            existing = _one(conn, 'SELECT c.id, c.head, r.handle FROM merge_claims c'
                                  ' JOIN relays r ON r.id = c.id WHERE c.project_id = ?'
                                  " AND c.repository_id = ? AND c.pr = ? AND c.state = 'open'",
                            (sender.project_id, repository_id, pr))
            if existing is not None:
                reason = 'head-moved'
                if existing[1] == head:
                    if not _is_cut(conn, sender.project_id, existing[2],
                                   restore_authorizer=restore_authorizer):
                        conn.rollback()
                        return existing[0]
                    reason = 'withdrawn'
                claims._commit_recorded_change(
                    conn, sender.project_id,
                    lambda: _close_claim(conn, existing[0], reason, now_ms, by_seat=sender.seat_id),
                )
                # Read again under the new writer turn. Another writer may have won it.
                continue

            identity = {
                'repository_id': repository_id, 'bundle_id': bundle, 'pr': pr, 'head': head,
                'head_branch': head_branch, 'target_branch': target_branch,
                'claimer_seat_id': sender.seat_id, 'measured_by': 'seat-supplied',
            }
            return _grant(conn, ctx, name, route, identity, now_ms, restore_authorizer)
        except BaseException as fault:
            _rollback(conn, fault)
            raise


def _close_claim(conn, claim_id: str,
                 reason: Literal['head-moved', 'merged', 'pr-closed', 'withdrawn'],
                 now_ms: int, *, by_seat: str | None = None) -> None:
    """Record a removal and close its claim in the caller's transaction."""
    claim = _one(conn, 'SELECT project_id, state, claimer_seat_id FROM merge_claims WHERE id = ?',
                 (claim_id,))
    if claim is None:
        raise ValueError('unknown merge claim')
    project, state, claimer = claim
    if state == 'closed':
        return
    if reason not in ('head-moved', 'merged', 'pr-closed', 'withdrawn'):
        raise ValueError('unknown merge close reason')
    if type(now_ms) is not int or not 0 <= now_ms < 2**63:
        raise ValueError('invalid merge close time')
    actor = by_seat if by_seat is not None else claimer
    approvals.record(conn, project, 'merge-claim-closed',
                     {'claim_id': claim_id, 'reason': reason, 'closed_at': now_ms, 'by_principal': actor})
    approvals._close_merge_claim_rows(conn, project, claim_id, reason, now_ms, actor)


def pr_closed(conn, seat_id: str, claim_id: str, now_ms: int) -> None:
    """Close the claim at its project's serving orchestrator planner's request."""
    _begin(conn)
    try:
        claim = _one(conn, 'SELECT project_id, state FROM merge_claims WHERE id = ?', (claim_id,))
        if claim is None or not seat_id or not _orchestrator_serves(conn, claim[0], seat_id):
            raise ValueError("only the claim project's serving orchestrator planner can close its PR")
        if claim[1] == 'closed':
            conn.rollback()
            return
        claims._commit_recorded_change(
            conn, claim[0], lambda: _close_claim(conn, claim_id, 'pr-closed', now_ms, by_seat=seat_id),
        )
    except BaseException as fault:
        _rollback(conn, fault)
        raise


def _is_cut(conn, project_id, handle, *, restore_authorizer=None):
    try:
        cut = restore_cancel.cut_of(conn, project_id)
    finally:
        # cut_of's read guard clears its authorizer on exit.
        if restore_authorizer is not None:
            conn.set_authorizer(restore_authorizer)
    return restore_cancel.claim_is_cut(cut, handle)


def _issue_merge_slip(conn, claim_id, project, bundle, repository, pr, head, target,
                      holder, issuer, now_ms):
    handle, = _one(conn, 'SELECT coalesce(max(handle), 0) + 1 FROM slips WHERE project_id = ?',
                   (project,))
    sid = submit.new_uuid7(now_ms)
    binds = json.dumps({'pr': pr, 'head': head, 'target_branch': target},
                       sort_keys=True, separators=(',', ':'))
    party = submit.party_columns(issuer)
    conn.execute('INSERT INTO slips (id, handle, project_id, kind, seat_id, issuer_seat_id,'
                 ' issuer_special, bundle_id, repository_id, issued_in, binds, state, issued_at, revision)'
                 " VALUES (?, ?, ?, 'merge', ?, ?, ?, ?, ?, ?, ?, 'live', ?, 1)",
                 (sid, handle, project, holder, *party, bundle, repository, claim_id, binds, now_ms)).close()
    conn.execute('INSERT INTO slip_events (slip_id, revision, event, at, by_seat_id, by_special, detail)'
                 " VALUES (?, 1, 'issue', ?, ?, ?, ?)", (sid, now_ms, *party, binds)).close()
    return sid


def _pending_answer():
    # The catalogue and act's PR-merge reader land in Task 6.
    return slips.Answer('held', 'authority.operator-pending',
                        'This merge needs the operator to go ahead.', 'operator', None, None)


def _request_answer(conn, claim_id, seat_id, repository, pr, head, now_ms):
    if not _one(conn, 'SELECT 1 FROM merge_intents WHERE claim_id = ?', (claim_id,)):
        return _pending_answer()
    # Task 5 still has the A-2 refusal, which does not select any slip.
    return slips._act(conn, seat_id, slips.Effect('pr-merge', repository, pr=pr, head=head), now_ms, None)


def merge_request(conn, seat_id: str, claim_id: str, now_ms: int) -> slips.Answer:
    """Record one merge request for its claim, or read back its existing answer."""
    if type(now_ms) is not int or not 0 <= now_ms < 2**63:
        raise ValueError('invalid merge request time')
    _begin(conn)
    try:
        row = _one(conn, 'SELECT c.project_id, c.repository_id, c.bundle_id, c.pr, c.head,'
                         ' c.target_branch, c.state, r.handle FROM merge_claims c'
                         ' JOIN relays r ON r.id = c.id WHERE c.id = ?', (claim_id,))
        if row is None:
            raise ValueError('unknown merge claim')
        project, repository, bundle, pr, head, target, state, handle = row
        if not seat_id or not _orchestrator_serves(conn, project, seat_id):
            conn.rollback()
            return slips._answer('not-issuer', strings.render('authority-not-issuer'),
                                 slips._orchestrator(conn, project))
        if _one(conn, 'SELECT 1 FROM merge_requests WHERE claim_id = ?', (claim_id,)):
            answer = _request_answer(conn, claim_id, seat_id, repository, pr, head, now_ms)
            conn.rollback()
            return answer
        if state != 'open':
            conn.rollback()
            return slips._answer('slip-missing', strings.render('authority-state', state=state),
                                 slips._orchestrator(conn, project))
        wait_for_operator = (guardrail.protected(target, (RELEASE_BRANCH,))
                             or restore_cancel.held(conn, project) is not None
                             or _is_cut(conn, project, handle))

        def write():
            conn.execute('INSERT INTO merge_requests (claim_id, seat_id, requested_at) VALUES (?, ?, ?)',
                         (claim_id, seat_id, now_ms)).close()
            if not wait_for_operator:
                sid = _issue_merge_slip(conn, claim_id, project, bundle, repository, pr, head,
                                        target, seat_id, seat_id, now_ms)
                conn.execute('INSERT INTO merge_intents (claim_id, source, surface, waive, slip_id, recorded_at)'
                             " VALUES (?, 'orchestrator', NULL, 0, ?, ?)", (claim_id, sid, now_ms)).close()
            return _request_answer(conn, claim_id, seat_id, repository, pr, head, now_ms)

        payload = {'claim_id': claim_id, 'seat_id': seat_id, 'requested_at': now_ms}
        return claims._record_writer(conn, project, 'merge-requested', payload, write)
    except BaseException as fault:
        _rollback(conn, fault)
        raise


def operator_pending(conn, project_id: str) -> list[OperatorPendingItem]:
    """Read open claims requested by the orchestrator and still without a go-ahead."""
    with closing(conn.execute(
        'SELECT c.id, c.repository_id, c.pr, c.head, c.target_branch, r.requested_at'
        ' FROM merge_claims c JOIN merge_requests r ON r.claim_id = c.id'
        " WHERE c.project_id = ? AND c.state = 'open'"
        ' AND NOT EXISTS (SELECT 1 FROM merge_intents i WHERE i.claim_id = c.id)'
        ' ORDER BY r.requested_at, c.id', (project_id,),
    )) as rows:
        return [OperatorPendingItem(*row) for row in rows]
