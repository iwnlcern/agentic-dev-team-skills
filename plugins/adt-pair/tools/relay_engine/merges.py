"""Seat-supplied merge claims and their recorded closing turns."""

from contextlib import closing
from dataclasses import replace
import sqlite3
from typing import Literal

from . import approvals, claims, errors, header, submit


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
            existing = _one(conn, 'SELECT id, head FROM merge_claims'
                                  " WHERE project_id = ? AND repository_id = ? AND pr = ? AND state = 'open'",
                            (sender.project_id, repository_id, pr))
            if existing is not None:
                if existing[1] == head:
                    conn.rollback()
                    return existing[0]
                claims._commit_recorded_change(
                    conn, sender.project_id, lambda: _close_claim(conn, existing[0], 'head-moved', now_ms),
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
                 now_ms: int) -> None:
    """Record a removal and close its claim in the caller's transaction."""
    claim = _one(conn, 'SELECT project_id, state FROM merge_claims WHERE id = ?', (claim_id,))
    if claim is None:
        raise ValueError('unknown merge claim')
    project, state = claim
    if state == 'closed':
        return
    if reason not in ('head-moved', 'merged', 'pr-closed', 'withdrawn'):
        raise ValueError('unknown merge close reason')
    if type(now_ms) is not int or not 0 <= now_ms < 2**63:
        raise ValueError('invalid merge close time')
    approvals.record(conn, project, 'merge-claim-closed',
                     {'claim_id': claim_id, 'reason': reason, 'closed_at': now_ms})
    conn.execute("UPDATE merge_claims SET state = 'closed', close_reason = ?, closed_at = ? WHERE id = ?",
                 (reason, now_ms, claim_id)).close()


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
            conn, claim[0], lambda: _close_claim(conn, claim_id, 'pr-closed', now_ms),
        )
    except BaseException as fault:
        _rollback(conn, fault)
        raise
