"""Seat-supplied merge claims, requests and recorded closing turns."""

from contextlib import closing
from dataclasses import dataclass, replace
import json
import sqlite3
from typing import Literal

from . import approvals, claims, errors, guardrail, header, lifecycle_outbox, queries, restore_cancel, slips, strings, submit


RELEASE_BRANCH = 'refs/heads/main'

MergedOutcome = Literal['consumed-on-target', 'consumed-target-changed', 'alarm-only',
                        'nothing-to-record', 'already-reported']


@dataclass(frozen=True)
class OperatorPendingItem:
    claim_id: str
    repository_id: str
    pr: int
    head: str
    target_branch: str
    requested_at: int


@dataclass(frozen=True)
class ClaimStep:
    outcome: Literal['claimed', 'closed-prior']
    claim_id: str | None


class MergeRequestRefused(ValueError):
    def __init__(self, code: Literal['unknown-claim']):
        self.code = code
        super().__init__(code)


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
    serving = queries.serving_orchestrators(conn, project_id)
    return bool(serving) if seat_id is None else seat_id in serving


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
    recipient_id = reviewer if reviewer is not None else queries.serving_orchestrators(conn, project)[0]
    row = _one(conn, "SELECT t.name || '.' || s.role FROM seats s"
                    ' JOIN team_instances t ON t.id = s.team_instance_id'
                    ' WHERE s.id = ? AND t.project_id = ?', (recipient_id, project))
    if row is None:
        raise MergeClaimRefused('no-reviewer')
    address = row[0]
    system = submit.SeatRef(submit.SYSTEM, submit.SYSTEM, submit.SYSTEM, team_id, project)
    try:
        recipient = ctx.directory.resolve(address, system)
    except header.AddressRefused as error:
        raise MergeClaimRefused('no-reviewer') from error
    if (recipient.project_id, recipient.seat_id) != (project, recipient_id):
        raise MergeClaimRefused('no-reviewer')

    class CheckedDirectory:
        def resolve(self, to, sender):
            if to != address or sender != system:
                raise header.AddressRefused("not this merge claim's checked address")
            return recipient

    return reviewer, address, CheckedDirectory()


def _grant(conn, ctx, bundle_name, route, identity, now_ms, restore_authorizer, *, custody):
    reviewer, address, directory = route
    project = ctx.sender.project_id
    body = [f'Repository: {identity["repository_id"]}', f'PR: {identity["pr"]}',
            f'Head: {identity["head"]}', f'Head branch: {identity["head_branch"]}',
            f'Target branch: {identity["target_branch"]}', '', *claims.CLAIM_CHECKS['merge']]
    filing = replace(ctx, directory=directory, now_ms=lambda: now_ms, sender_check=None,
                     after_admit=None, after_stamp=None, after_rollback=None, operator=None,
                     hook_state=None)
    if reviewer is None:
        admitted = submit.file_system_notice(
            conn, filing, bundle=bundle_name, to=address, subject='Merge claim waits for the operator',
            body_lines=body[:5], restore_authorizer=restore_authorizer,
        )
    else:
        admitted = submit.file_system_review_request(
            conn, filing, bundle=bundle_name, to=address, subject='Verify merge claim',
            body_lines=body, restore_authorizer=restore_authorizer,
        )
    claim_id = admitted.relay_id
    digest = claims._body_digest(conn, claim_id)
    request_id = claim_id if reviewer is not None else None
    payload = {
        'claim_relay_id': claim_id, 'kind': 'merge', 'body_sha256': digest,
        'request_relay_id': request_id, 'request_body_sha256': digest if request_id else None,
        'reviewer_seat_id': reviewer, 'locks': [], 'created_at': now_ms, 'merge_claim': identity,
    }

    approvals.record(conn, project, 'claim-recorded', payload, custody=custody)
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
        (claim_id, request_id, reviewer, now_ms),
    ).close()
    return claim_id


def claim_step(conn, ctx, repository_id: str, pr: int, head: str, head_branch: str,
               target_branch: str, now_ms: int, *, custody) -> ClaimStep:
    """Run one claim turn in a plain writer's transaction."""
    return _claim_step(conn, ctx, repository_id, pr, head, head_branch,
                       target_branch, now_ms, custody=custody, restore_authorizer=None)


def _claim_step(conn, ctx, repository_id, pr, head, head_branch, target_branch,
                now_ms, *, custody, restore_authorizer):
    if not conn.in_transaction:
        raise ValueError('claim step requires the caller transaction')
    if type(pr) is not int or not 1 <= pr < 2**63 or type(now_ms) is not int or not 0 <= now_ms < 2**63:
        raise ValueError('invalid PR number or claim time')
    if any(not isinstance(value, str) or not value or any(c in value for c in '\r\n\0')
           for value in (repository_id, head, head_branch, target_branch)):
        raise ValueError('merge identity fields must be nonempty single-line text')
    sender = ctx.sender
    submit.run_sender_check(conn, ctx, restore_authorizer=restore_authorizer)
    bundle, name, team_id = _claim_bundle(conn, sender, repository_id, head_branch)
    route = _review_route(conn, ctx, team_id, restore_authorizer)
    existing = _one(conn, 'SELECT c.id,c.head,r.handle FROM merge_claims c'
                          ' JOIN relays r ON r.id=c.id WHERE c.project_id=?'
                          " AND c.repository_id=? AND c.pr=? AND c.state='open'",
                    (sender.project_id, repository_id, pr))
    if existing is not None:
        reason = 'head-moved'
        if existing[1] == head:
            if not _is_cut(conn, sender.project_id, existing[2], restore_authorizer=restore_authorizer):
                return ClaimStep('claimed', existing[0])
            reason = 'withdrawn'
        _close_claim(conn, existing[0], reason, now_ms, by_seat=sender.seat_id, custody=custody)
        return ClaimStep('closed-prior', None)

    identity = {
        'repository_id': repository_id, 'bundle_id': bundle, 'pr': pr, 'head': head,
        'head_branch': head_branch, 'target_branch': target_branch,
        'claimer_seat_id': sender.seat_id, 'measured_by': 'seat-supplied',
    }
    claim_id = _grant(conn, ctx, name, route, identity, now_ms, restore_authorizer, custody=custody)
    return ClaimStep('claimed', claim_id)


def merge_claim(conn, ctx, repository_id: str, pr: int, head: str, head_branch: str,
                target_branch: str, now_ms: int, *, restore_authorizer=None) -> str:
    """Own the transaction when the caller does not supply a Store writer."""
    while True:
        _begin(conn)
        try:
            step = claims._commit_recorded_change(conn, ctx.sender.project_id,
                lambda: _claim_step(conn, ctx, repository_id, pr, head, head_branch,
                                    target_branch, now_ms, custody=None,
                                    restore_authorizer=restore_authorizer))
        except BaseException as fault:
            _rollback(conn, fault)
            raise
        if step.outcome == 'claimed':
            return step.claim_id


def _close_claim(conn, claim_id: str,
                 reason: Literal['head-moved', 'merged', 'pr-closed', 'withdrawn'],
                 now_ms: int, *, by_seat: str | None = None, custody=None) -> None:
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
    revoked = None
    if reason == 'withdrawn':
        revoked = _one(conn, "SELECT s.id, s.revision FROM merge_intents i JOIN slips s ON s.id=i.slip_id"
                       " WHERE i.claim_id=? AND s.project_id=? AND s.state='live'", (claim_id, project))
    declared = ('merge-claim-closed', 'slip-revoked') if revoked else None
    approvals.record(conn, project, 'merge-claim-closed',
                     {'claim_id': claim_id, 'reason': reason, 'closed_at': now_ms, 'by_principal': actor},
                     declared_kinds=declared, custody=custody)
    if revoked:
        sid, revision = revoked
        approvals.record(conn, project, 'slip-revoked',
                         {'slip_id': sid, 'reason': reason, 'by_principal': actor}, custody=custody)
        conn.execute("UPDATE slips SET state='revoked', ended_at=?, end_reason='revoked', revision=?"
                     ' WHERE id=?', (now_ms, revision + 1, sid)).close()
        conn.execute('INSERT INTO slip_events (slip_id, revision, event, at, by_seat_id, by_special, detail)'
                     " VALUES (?, ?, 'revoke', ?, ?, NULL, ?)",
                     (sid, revision + 1, now_ms, actor, reason)).close()
    approvals._close_merge_claim_rows(conn, project, claim_id, reason, now_ms, actor)


def merged(conn, seat_id: str, slip_id: str, merge_commit: str, measured_base: str,
           now_ms: int) -> MergedOutcome:
    """Record the holder's measured merge without reviving an ended slip."""
    if (not isinstance(merge_commit, str) or len(merge_commit) not in (40, 64)
            or any(c not in '0123456789abcdef' for c in merge_commit)):
        raise ValueError('invalid merge commit')
    if (not isinstance(measured_base, str) or not measured_base
            or any(c in measured_base for c in '\r\n\0')):
        raise ValueError('invalid measured base')
    if type(now_ms) is not int or not 0 <= now_ms < 2**63:
        raise ValueError('invalid merge report time')

    _begin(conn)
    try:
        report = _one(conn, 'SELECT s.project_id, s.seat_id, s.state,'
                      ' c.id, c.pr, c.target_branch FROM slips s'
                      ' JOIN merge_intents i ON i.slip_id=s.id'
                      ' JOIN merge_claims c ON c.id=i.claim_id AND c.project_id=s.project_id'
                      " WHERE s.id=? AND s.kind='merge'", (slip_id,))
        if report is None or report[1] != seat_id:
            raise ValueError('only the merge slip holder can report its merge')
        project, holder, state, claim, pr, target = report
        if state == 'consumed' or _one(conn, 'SELECT 1 FROM merge_alarms WHERE slip_id=?',
                                       (slip_id,)):
            conn.rollback()
            return 'already-reported'
        changed = not guardrail.same_branch(measured_base, target)
        if state != 'live' and not changed:
            conn.rollback()
            return 'nothing-to-record'

        def record_report() -> MergedOutcome:
            if state == 'live':
                declared = ('merge-claim-closed', 'merge-target-changed') if changed else None
                approvals.record(conn, project, 'merge-claim-closed',
                                 {'claim_id': claim, 'reason': 'merged', 'closed_at': now_ms,
                                  'by_principal': holder}, declared_kinds=declared)
                approvals._close_merge_claim_rows(conn, project, claim, 'merged', now_ms, holder)
            if not changed:
                return 'consumed-on-target'
            approvals.record(conn, project, 'merge-target-changed',
                             {'slip_id': slip_id, 'pr': pr, 'merge_commit': merge_commit,
                              'target': target, 'measured_base': measured_base,
                              'recorded_at': now_ms})
            conn.execute('INSERT INTO merge_alarms (slip_id, project_id, pr, merge_commit, target,'
                         ' measured_base, recorded_at) VALUES (?, ?, ?, ?, ?, ?, ?)',
                         (slip_id, project, pr, merge_commit, target, measured_base, now_ms)).close()
            lifecycle_outbox.append_merge_alarm_row(
                conn, project_id=project, slip_id=slip_id, holder_seat_id=holder, pr=pr,
                merge_commit=merge_commit, allowed_target=target, landed_target=measured_base,
                committed_at_ms=now_ms,
            )
            return 'consumed-target-changed' if state == 'live' else 'alarm-only'

        return claims._commit_recorded_change(conn, project, record_report)
    except BaseException as fault:
        _rollback(conn, fault)
        raise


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
                      holder, issuer, now_ms, *, slip_id=None):
    handle, = _one(conn, 'SELECT coalesce(max(handle), 0) + 1 FROM slips WHERE project_id = ?',
                   (project,))
    sid = submit.new_uuid7(now_ms) if slip_id is None else slip_id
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


def _catalogue_answer(code, unblocker, slip=None):
    return slips._answer(code, errors.error_for('E-AUTHORITY-' + code.upper()).cause,
                         unblocker, slip)


def _pending_answer():
    return _catalogue_answer('operator-pending', 'operator')


def _verification_hold(conn, claim, kind, slip, planner):
    state = claims.verification_state(conn, claim) if claim else 'pending'
    if state in ('approved', 'waived'):
        return None
    if state == 'objected':
        position = _one(conn, restore_cancel.CLAIM_CUT_SQL, (claim,))
        cut = restore_cancel.claim_is_cut(position[1], position[0])
        _, verdict = _one(conn, claims._VERIFICATION_ORDER_SQL, (claim, cut))
        unblocker = 'operator' if verdict == 'human-decision-required' else planner
    else:
        row = _one(conn, 'SELECT reviewer_seat_id FROM verification_requests'
                   ' WHERE kind=? AND claim_relay_id=? LIMIT 1', (kind, claim))
        reviewer = row[0] if row else None
        seat = slips._seat(conn, reviewer) if claims.reviewer_can_answer(conn, reviewer) else None
        unblocker = seat[3] + '.' + seat[2] if seat else 'operator'
    return slips._answer('verification-' + state,
                         strings.render('authority-verification', kind=kind, state=state,
                                        relay=claim or slip['issued_in']),
                         unblocker, slip)


def _act_merge(conn, seat_id, project, effect, *, slip_id=None):
    root = slips._orchestrator(conn, project)
    if not _orchestrator_serves(conn, project, seat_id):
        return slips._answer('slip-missing', strings.render('authority-missing-landing'), root)
    if not effect.repository_id or effect.pr is None:
        return slips._answer('slip-invalid', strings.render('authority-context'), root)
    if not effect.head:
        return _catalogue_answer('merge-head-unpinned', root)
    if not effect.target:
        return _catalogue_answer('merge-target-unmeasured', 'operator')
    args = [seat_id, project, effect.repository_id, effect.pr]
    sql = ('SELECT ' + ', '.join('s.' + name for name in slips._SLIP_FIELDS) +
           ', s.end_reason, i.source, i.waive, c.head, c.target_branch, t.name'
           ' FROM merge_intents i JOIN merge_claims c ON c.id=i.claim_id'
           ' JOIN slips s ON s.id=i.slip_id JOIN bundles b ON b.id=c.bundle_id'
           ' JOIN team_instances t ON t.id=b.team_instance_id'
           " WHERE s.seat_id=? AND c.project_id=? AND c.repository_id=? AND c.pr=? AND s.kind='merge'")
    if slip_id is not None:
        sql += ' AND i.slip_id=?'
        args.append(slip_id)
    row = _one(conn, sql + ' ORDER BY s.issued_at DESC, s.handle DESC LIMIT 1', args)
    if row is None:
        return slips._answer('slip-missing', strings.render('authority-missing-landing'), root)
    n = len(slips._SLIP_FIELDS)
    slip = slips._slip(row[:n])
    ending, source, waive, head, target, team = row[n:]
    planner = team + '.planner'
    if slip['state'] != 'live':
        reason = strings.render('authority-state', state=slip['state'])
        if ending:
            reason = f'{reason} ({ending})'
        return slips._answer('slip-invalid', reason, planner, slip)
    if head != effect.head:
        return _catalogue_answer('head-moved', planner, slip)
    if source == 'orchestrator' and guardrail.protected(effect.target, (RELEASE_BRANCH,)):
        return _catalogue_answer('release-needs-operator', 'operator', slip)
    if not guardrail.same_branch(effect.target, target):
        return _catalogue_answer('target-moved', planner, slip)
    claim = slip['issued_in']
    if not waive:
        hold = _verification_hold(conn, claim, 'merge', slip, planner)
        if hold is not None:
            return hold
        report = _one(conn, "SELECT r.id FROM relays r JOIN verification_requests v ON v.claim_relay_id=r.id"
                      " WHERE r.bundle_id=? AND v.kind='implementation'"
                      ' ORDER BY r.created_at DESC, r.id DESC LIMIT 1', (slip['bundle_id'],))
        hold = _verification_hold(conn, report[0] if report else None, 'implementation', slip, planner)
        if hold is not None:
            return hold
    shown = {row[0] for row in conn.execute("SELECT finding_id FROM waiver_findings"
                                           " WHERE claim_relay_id=? AND finding_set='shown'", (claim,))} if waive else set()
    if any(finding.id not in shown for finding in queries.blocking_findings(conn, slip['bundle_id'])):
        return _catalogue_answer('findings-open', planner, slip)
    return slips._allow(slip)


def _recorded_reviewer(conn, claim_id):
    row = _one(conn, 'SELECT reviewer_seat_id FROM verification_requests WHERE claim_relay_id=?',
               (claim_id,))
    return row[0] if row is not None else None


def _request_answer(conn, claim_id, seat_id, project, repository, pr, head, target):
    intent = _one(conn, 'SELECT slip_id FROM merge_intents WHERE claim_id = ?', (claim_id,))
    if intent is None:
        return _pending_answer()
    effect = slips.Effect('pr-merge', repository, pr=pr, head=head, target=target)
    return _act_merge(conn, seat_id, project, effect, slip_id=intent[0])


def _record_go_ahead(conn, claim_id: str, *, waive: bool, shown_findings: tuple[str, ...],
                     words: str | None, surface: str, apply_key: str, arguments_sha256: str,
                     now_ms: int) -> str:
    """Record the operator's go-ahead in its caller-owned transaction."""
    if not conn.in_transaction:
        raise ValueError('go-ahead needs the caller transaction')
    principal = approvals._principal_fields('operator', surface=surface)
    row = _one(conn, "SELECT project_id,bundle_id,repository_id,pr,head,target_branch"
               " FROM merge_claims WHERE id=? AND state='open'", (claim_id,))
    if row is None:
        raise ValueError('go-ahead needs an open merge claim')
    project, bundle, repository, pr, head, target = row
    if _one(conn, 'SELECT 1 FROM merge_intents WHERE claim_id=?', (claim_id,)):
        raise ValueError('merge go-ahead already given')
    if not _one(conn, 'SELECT 1 FROM merge_requests WHERE claim_id=?', (claim_id,)):
        raise ValueError('merge go-ahead needs a request')
    holder = _one(conn, "SELECT s.id FROM seats s JOIN team_instances t ON t.id=s.team_instance_id"
                  " WHERE t.project_id=? AND t.closed_at IS NULL AND s.role='orchestrator-planner'"
                  " AND s.state!='stood-down' ORDER BY t.opened_at DESC, s.id LIMIT 1", (project,))
    if holder is None:
        raise ValueError('go-ahead needs an active orchestrator')
    if waive and not words:
        raise ValueError('merge waiver needs recorded words')
    unresolved = tuple(finding.id for finding in queries.blocking_findings(conn, bundle)) if waive else ()
    shown = tuple(sorted(set(shown_findings))) if waive else ()
    after_handle = _one(conn, 'SELECT coalesce(max(handle),0) FROM relays WHERE project_id=?', (project,))[0]
    sid = submit.new_uuid7(now_ms)
    approvals.record(conn, project, 'merge-go-ahead',
                     {'claim_id': claim_id, 'repository_id': repository, 'pr': pr, 'head': head,
                      'target_branch': target, 'slip_id': sid, 'waive': waive, 'words': words if waive else None,
                      'shown_findings': list(shown), 'unresolved_findings': list(unresolved),
                      'seat_id': holder[0], 'apply_key': apply_key, 'arguments_sha256': arguments_sha256,
                      'recorded_at': now_ms, **principal})
    _issue_merge_slip(conn, claim_id, project, bundle, repository, pr, head, target,
                      holder[0], 'operator', now_ms, slip_id=sid)
    conn.execute('INSERT INTO merge_intents (claim_id,source,surface,waive,slip_id,recorded_at)'
                 " VALUES (?,'operator',?,?,?,?)", (claim_id, surface, int(waive), sid, now_ms)).close()
    if waive:
        conn.execute('INSERT INTO waivers (claim_relay_id,kind,by_special,words,created_at,after_handle)'
                     " VALUES (?,'merge','operator',?,?,?)", (claim_id, words, now_ms, after_handle)).close()
        conn.executemany('INSERT INTO waiver_findings (claim_relay_id,finding_id,finding_set) VALUES (?,?,?)',
                         [(claim_id, fid, label) for label, findings in
                          (('shown', shown), ('unresolved-at-apply', unresolved)) for fid in findings]).close()
    return sid


def operator_go_ahead(conn, claim_id, repository_id, pr, head, target_branch, by_principal,
                      now_ms, *, surface, apply_key) -> approvals.ApplyOutcome:
    arguments = dict(claim_id=claim_id, repository_id=repository_id, pr=pr, head=head,
                     target_branch=target_branch, apply_key=apply_key)
    return _operator_apply(conn, 'operator_go_ahead', arguments, by_principal, surface, now_ms)


def operator_go_ahead_without_review(conn, claim_id, repository_id, pr, head, target_branch,
                                     shown_state, shown_findings, words, by_principal, now_ms,
                                     *, surface, apply_key) -> approvals.ApplyOutcome:
    arguments = dict(claim_id=claim_id, repository_id=repository_id, pr=pr, head=head,
                     target_branch=target_branch, shown_state=shown_state,
                     shown_findings=list(shown_findings), words=words, apply_key=apply_key)
    return _operator_apply(conn, 'operator_go_ahead_without_review', arguments, by_principal, surface, now_ms)


def _operator_apply(conn, call, args, by_principal, surface, now_ms):
    claim_id, key = args['claim_id'], args['apply_key']
    waive = call == 'operator_go_ahead_without_review'
    if conn.in_transaction:
        raise ValueError('apply requires a clean connection')
    owner = _one(conn, 'SELECT project_id FROM merge_claims WHERE id=?', (claim_id,))
    project_id = None if owner is None else owner[0]
    claim = None

    def refuse():
        nonlocal claim
        claim = _one(conn, 'SELECT c.project_id, c.bundle_id, c.repository_id, c.pr, c.head,'
                     ' c.target_branch, c.state, r.handle, req.claim_id, i.slip_id, s.state'
                     ' FROM merge_claims c JOIN relays r ON r.id=c.id'
                     ' LEFT JOIN merge_requests req ON req.claim_id=c.id'
                     ' LEFT JOIN merge_intents i ON i.claim_id=c.id'
                     ' LEFT JOIN slips s ON s.id=i.slip_id WHERE c.id=?', (claim_id,))
        if claim is None or claim[0] != project_id or claim[8] is None:
            raise approvals.ApplyRefused('subject-unknown')
        if claim[9] is not None and claim[10] == 'revoked' and restore_cancel.claim_is_cut(
                restore_cancel.cut_of(conn, project_id), claim[7]):
            raise approvals.ApplyRefused('subject-unknown')
        if waive and (args['shown_state'] not in ('pending', 'objected', 'approved') or not args['words']):
            raise ValueError('without-review go-ahead needs a shown state and recorded words')

    def pins():
        _, bundle, repository, pr, head, target, state, *_ = claim
        if state != 'open' or (repository, pr) != (args['repository_id'], args['pr']):
            return 'claim_closed'
        if head != args['head']:
            return 'head_moved'
        if not guardrail.same_branch(target, args['target_branch']):
            return 'target_changed'
        if claim[9] is not None:
            return 'already_given'
        if not waive and not claims.reviewer_can_answer(conn, _recorded_reviewer(conn, claim_id)):
            return 'no_reviewer'
        if waive:
            shown_state = args['shown_state']
            if shown_state != claims.verification_state(conn, claim_id):
                return 'verification_changed'
            if shown_state == 'approved':
                report = _one(conn, "SELECT r.id FROM relays r JOIN verification_requests v ON v.claim_relay_id=r.id"
                              " WHERE r.bundle_id=? AND v.kind='implementation'"
                              " ORDER BY r.created_at DESC, r.id DESC LIMIT 1", (bundle,))
                if report is not None and claims.verification_state(conn, report[0]) == 'approved':
                    return 'verification_changed'
            if any(row.id not in args['shown_findings'] for row in queries.blocking_findings(conn, bundle)):
                return 'findings_changed'
        return None

    def effect():
        _record_go_ahead(conn, claim_id, waive=waive, shown_findings=tuple(args.get('shown_findings', ())),
                         words=args.get('words'), surface=surface, apply_key=key,
                         arguments_sha256=approvals._apply_digest(args, by_principal, surface), now_ms=now_ms)
        return approvals._current_turn(conn).numbers[-1]

    return approvals._apply(conn, call, project_id, key, args, by_principal=by_principal,
                            surface=surface, refuse=refuse, pins=pins, effect=effect)


def request_step(conn, seat_id: str, claim_id: str, now_ms: int, *, custody) -> slips.Answer:
    """Record or read one request inside the caller's transaction."""
    if not conn.in_transaction:
        raise ValueError('request step requires the caller transaction')
    if type(now_ms) is not int or not 0 <= now_ms < 2**63:
        raise ValueError('invalid merge request time')
    row = _one(conn, 'SELECT c.project_id, c.repository_id, c.bundle_id, c.pr, c.head,'
                     ' c.target_branch, c.state, r.handle FROM merge_claims c'
                     ' JOIN relays r ON r.id=c.id WHERE c.id=?', (claim_id,))
    if row is None:
        raise MergeRequestRefused('unknown-claim')
    project, repository, bundle, pr, head, target, state, handle = row
    if not seat_id or not _orchestrator_serves(conn, project, seat_id):
        return slips._answer('not-issuer', strings.render('authority-not-issuer'),
                             slips._orchestrator(conn, project))
    if _one(conn, 'SELECT 1 FROM merge_requests WHERE claim_id=?', (claim_id,)):
        return _request_answer(conn, claim_id, seat_id, project, repository, pr, head, target)
    if state != 'open':
        return slips._answer('slip-missing', strings.render('authority-state', state=state),
                             slips._orchestrator(conn, project))
    wait_for_operator = (not claims.reviewer_can_answer(conn, _recorded_reviewer(conn, claim_id))
                         or guardrail.protected(target, (RELEASE_BRANCH,))
                         or restore_cancel.held(conn, project) is not None
                         or _is_cut(conn, project, handle))
    approvals.record(conn, project, 'merge-requested',
                     {'claim_id': claim_id, 'seat_id': seat_id, 'requested_at': now_ms},
                     custody=custody)
    conn.execute('INSERT INTO merge_requests (claim_id, seat_id, requested_at) VALUES (?, ?, ?)',
                 (claim_id, seat_id, now_ms)).close()
    if not wait_for_operator:
        sid = _issue_merge_slip(conn, claim_id, project, bundle, repository, pr, head,
                                target, seat_id, seat_id, now_ms)
        conn.execute('INSERT INTO merge_intents (claim_id, source, surface, waive, slip_id, recorded_at)'
                     " VALUES (?, 'orchestrator', NULL, 0, ?, ?)", (claim_id, sid, now_ms)).close()
    return _request_answer(conn, claim_id, seat_id, project, repository, pr, head, target)


def merge_request(conn, seat_id: str, claim_id: str, now_ms: int) -> slips.Answer:
    """Own the transaction when the caller does not supply a Store writer."""
    _begin(conn)
    try:
        owner = _one(conn, 'SELECT project_id FROM merge_claims WHERE id=?', (claim_id,))
        if owner is None:
            raise MergeRequestRefused('unknown-claim')
        return claims._commit_recorded_change(conn, owner[0],
            lambda: request_step(conn, seat_id, claim_id, now_ms, custody=None))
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
