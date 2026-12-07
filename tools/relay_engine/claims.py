"""Approval claims and reviewer verification, using admission metadata only."""
from dataclasses import dataclass, replace
from typing import Literal

from . import approvals, errors, header, queries, refs, restore_cancel, stamps, strings, submit

WAIVABLE_KINDS = ('design', 'plan')
CLAIM_KINDS = (*WAIVABLE_KINDS, 'implementation', 'merge')
CLAIM_CHECKS = {
    'design': ('approval names this exact document digest',
               'quoted operator answers match the operator relays'),
    'plan': ('approval names this exact plan digest and lineage',
             'independent completeness search with a known-positive control'),
    'implementation': ("the named tests ran at the reported head (their logs and head match), "
                       "and one claim spot-checked by the reviewer's own probe",),
    'merge': ('the head is the verified head, no open blocking finding, '
              'required checks green on the combined result',),
}
CLAIM_WRITES = frozenset({'verification_requests', 'verification_answers', 'authority_events'})
STAMP_WRITES = CLAIM_WRITES
STANDING_VERDICTS_SQL = (
    'SELECT v.claim_relay_id, v.reviewer_seat_id, r.id, r.verdict, r.handle'
    ' FROM verification_requests v CROSS JOIN relays c ON c.id = v.claim_relay_id'
    ' LEFT JOIN relays r ON r.parent_id = v.request_relay_id'
    " AND +r.sender_seat_id = v.reviewer_seat_id AND r.kind = 'REVIEW'"
    ' AND r.verdict IS NOT NULL'
    ' WHERE c.project_id = ? AND v.artifact = ? AND v.content_sha256 = ?')
STANDING_WAIVERS_SQL = (
    'SELECT w.claim_relay_id, w.after_handle FROM waivers w'
    ' JOIN verification_requests v ON v.claim_relay_id = w.claim_relay_id'
    ' AND v.kind = w.kind JOIN relays c ON c.id = v.claim_relay_id'
    ' WHERE c.project_id = ? AND v.artifact = ? AND v.content_sha256 = ?')


class AuthorityFilingFault(Exception):
    """Authority could not file its own verification request."""


@dataclass(frozen=True)
class ClaimLock:
    artifact: str
    snapshot_handle: int
    request_relay_id: str
    content_sha256: str


def edge_artifact(edge):
    """The snapshot artifact key an edge references, or None for a relay or parent edge."""
    if edge.kind != 'ref' or edge.target_type not in ('path', 'git'):
        return None
    return (edge.target_path if edge.target_type == 'path' else
            edge.target_repository_id + ':' + edge.target_path)


def claim_of(conn, admitted, draft, project_id):
    # A plain REVIEW's approve can pin bytes, but never files a D1 or D2 claim.
    if draft.verdict != 'approve' or draft.kind not in ('DESIGN-REVIEW', 'PLAN-REVIEW'):
        return None
    locks = {}
    for edge in queries.points_to(conn, admitted.relay_id):
        artifact = edge_artifact(edge)
        if artifact is None:
            continue
        snap = queries.locked_snapshot(conn, artifact, project_id=project_id)
        if snap is not None and snap.locked_by == admitted.relay_id:
            locks[artifact] = ClaimLock(artifact, snap.handle, snap.relay_id, snap.content_sha256)
    return (draft.kind.partition('-')[0].lower(), tuple(locks.values())) if locks else None


def relay_bundle(conn, relay_id: str) -> tuple[str, str]:
    """Read the relay bundle or refuse an Authority action on a bundleless chain."""
    row = conn.execute('SELECT r.bundle_id, b.name FROM relays r'
                       ' JOIN bundles b ON b.id = r.bundle_id WHERE r.id = ?',
                       (relay_id,)).fetchone()
    if row is None:
        raise errors.error_for('E-AUTHORITY-NO-BUNDLE')
    return row


def _body_digest(conn, relay_id):
    if relay_id is None:
        return None
    return conn.execute('SELECT body_sha256 FROM relays WHERE id = ?', (relay_id,)).fetchone()[0]


def file_verification_request(conn, ctx, claim_relay_id, kind, locks, now_ms):
    if kind not in CLAIM_KINDS or bool(locks) != (kind in WAIVABLE_KINDS):
        raise ValueError('a verification needs a supported claim and its locks')
    _, bundle = relay_bundle(conn, claim_relay_id)
    team = conn.execute('SELECT team_instance_id FROM relays WHERE id = ?',
                        (claim_relay_id,)).fetchone()[0]
    reviewer = reviewer_for(conn, team)
    address = None
    if reviewer is not None:
        team_name, role = conn.execute(
            'SELECT t.name, s.role FROM seats s JOIN team_instances t'
            ' ON t.id = s.team_instance_id WHERE s.id = ?', (reviewer,)).fetchone()
        address = team_name + '.' + role
        system = submit.SeatRef(submit.SYSTEM, submit.SYSTEM, submit.SYSTEM,
                                ctx.sender.team_instance_id, ctx.sender.project_id)
        try:
            resolved = ctx.directory.resolve(address, system)
        except header.AddressRefused:
            resolved = None
        if resolved is None or resolved.seat_id != reviewer:
            reviewer = None
    request_id = None
    if reviewer is not None:
        references = ['REF: ' + claim_relay_id]
        for lock in locks:
            spelling, reference_type, commit = conn.execute(
                'SELECT e.spelling, e.target_type, e.target_commit FROM snapshots s'
                ' JOIN edges e ON e.id = s.edge_id WHERE s.handle = ?',
                (lock.snapshot_handle,)).fetchone()
            if reference_type == 'git':
                spelling = refs.render_ref(replace(refs.parse_ref(spelling), rev=commit))
            references.append('REF: ' + spelling)
        body = list(CLAIM_CHECKS[kind])
        body.extend(strings.render('authority-claim-lock', artifact=lock.artifact,
                                   digest=lock.content_sha256) for lock in locks)
        data = ('\n'.join(['KIND: REVIEW', 'TO: ' + address,
                           'BUNDLE: ' + bundle, 'NEEDS: review',
                           'SUBJECT: ' + kind + ' claim verification', *references]) +
                '\n\n' + '\n'.join(body) + '\n').encode('utf-8')
        try:
            request_id = submit.file_system_relay(conn, ctx, data).relay_id
        except errors.EngineError:
            raise AuthorityFilingFault() from None
    snapshots = ((lock.artifact, lock.snapshot_handle, lock.request_relay_id, lock.content_sha256)
                 for lock in locks) if locks else ((kind, None, None, None),)
    for snapshot in snapshots:
        conn.execute('INSERT INTO verification_requests (claim_relay_id, artifact, kind,'
                     ' snapshot_handle, snapshot_request_relay_id, content_sha256,'
                     ' request_relay_id, reviewer_seat_id, created_at)'
                     ' VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)',
                     (claim_relay_id, snapshot[0], kind, *snapshot[1:], request_id, reviewer, now_ms))
    approvals.record(conn, ctx.sender.project_id, 'claim-recorded', {
        'claim_relay_id': claim_relay_id, 'body_sha256': _body_digest(conn, claim_relay_id),
        'kind': kind, 'locks': [
            {'artifact': lock.artifact, 'snapshot_handle': lock.snapshot_handle,
             'request_relay_id': lock.request_relay_id,
             'request_body_sha256': _body_digest(conn, lock.request_relay_id),
             'content_sha256': lock.content_sha256}
            for lock in locks
        ],
        'request_relay_id': request_id, 'request_body_sha256': _body_digest(conn, request_id),
        'reviewer_seat_id': reviewer, 'created_at': now_ms,
    }, custody=ctx.hook_state)
    return request_id


def claim_locks(conn, claim_relay_id):
    with submit.read_guard(conn):
        return tuple(ClaimLock(*row) for row in conn.execute(
            'SELECT artifact, snapshot_handle, snapshot_request_relay_id, content_sha256'
            ' FROM verification_requests WHERE claim_relay_id = ? AND snapshot_handle IS NOT NULL'
            ' ORDER BY rowid',
            (claim_relay_id,)))


# The reachable chains must contain every chain, with one chain per depth.
# A missing predecessor or disconnected cycle leaves rows unreachable;
# multiple roots or a fork put more than one row at a depth.
_VERIFICATION_ORDER_SQL = """
WITH RECURSIVE
    project_chains AS (
        SELECT c.chain_id, c.predecessor_chain_id, c.rowid AS insertion
        FROM approval_chains AS c JOIN relays AS r ON r.project_id = c.project_id
        WHERE r.id = ?1
    ),
    lineage(chain_id, depth) AS (
        SELECT chain_id, 0 FROM project_chains WHERE predecessor_chain_id IS NULL
        UNION ALL
        SELECT c.chain_id, l.depth + 1
        FROM project_chains AS c JOIN lineage AS l ON c.predecessor_chain_id = l.chain_id
    )
SELECT
    count(*) > 0 AND count(*) = count(DISTINCT depth)
    AND count(*) = (SELECT count(*) FROM project_chains)
    AND (SELECT chain_id FROM lineage ORDER BY depth DESC LIMIT 1)
        = (SELECT chain_id FROM project_chains ORDER BY insertion DESC LIMIT 1),
    (SELECT a.verdict
     FROM verification_answers AS a JOIN lineage AS l ON l.chain_id = a.chain_id
     WHERE a.claim_relay_id = ?1
       AND a.project_id = (SELECT project_id FROM relays WHERE id = ?1)
       AND (NOT ?2 OR a.verdict != 'approve')
     ORDER BY l.depth DESC, a.event_number DESC LIMIT 1)
FROM lineage
"""


def verification_state(conn, claim_relay_id):
    with submit.read_guard(conn):
        if conn.execute('SELECT 1 FROM waivers WHERE claim_relay_id = ?',
                        (claim_relay_id,)).fetchone():
            return 'waived'
        position = conn.execute(restore_cancel.CLAIM_CUT_SQL, (claim_relay_id,)).fetchone()
        if position is None:
            return 'pending'
        claim_handle, cut = position
        cut_claim = restore_cancel.claim_is_cut(cut, claim_handle)
        valid, verdict = conn.execute(_VERIFICATION_ORDER_SQL, (claim_relay_id, cut_claim)).fetchone()
        if not valid:
            raise approvals.RecordsFault('authority.verification-chain-lineage')
        if verdict is None:
            return 'pending'
        return 'approved' if verdict == 'approve' else 'objected'


@dataclass(frozen=True)
class PendingVerification:
    claim_relay_id: str
    kind: Literal['design', 'plan']
    request_relay_id: str | None
    reviewer_seat_id: str | None
    reviewer_address: str | None
    requested_at: int


def pending_verifications(conn, project_id: str) -> list[PendingVerification]:
    """Read pending design and plan claims and their recorded request routing."""
    with submit.read_guard(conn):
        # Multiple locked artifacts share one request and reviewer.
        rows = conn.execute(
            'SELECT v.claim_relay_id, v.kind, v.request_relay_id, v.reviewer_seat_id,'
            " t.name || '.' || s.role, v.created_at"
            ' FROM verification_requests v JOIN relays c ON c.id = v.claim_relay_id'
            ' LEFT JOIN seats s ON s.id = v.reviewer_seat_id'
            ' LEFT JOIN team_instances t ON t.id = s.team_instance_id'
            ' WHERE c.project_id = ? AND v.kind IN (?, ?)'
            ' AND v.rowid = (SELECT min(x.rowid) FROM verification_requests x'
            ' WHERE x.claim_relay_id = v.claim_relay_id)'
            ' ORDER BY v.created_at, c.handle', (project_id, *WAIVABLE_KINDS)).fetchall()
        return [PendingVerification(*row) for row in rows
                if verification_state(conn, row[0]) == 'pending']


@dataclass(frozen=True)
class StandingObjection:
    review_relay_id: str
    claim_relay_id: str
    verdict: str


def standing_objection(conn, project_id: str, artifact: str,
                       content_sha256: str) -> StandingObjection | None:
    """Newest standing reviewer objection over the project's same locked bytes."""
    with submit.read_guard(conn):
        verdicts = conn.execute(
            STANDING_VERDICTS_SQL,
            (project_id, artifact, content_sha256)).fetchall()
        waivers = conn.execute(
            STANDING_WAIVERS_SQL,
            (project_id, artifact, content_sha256)).fetchall()
        cut = restore_cancel.cut_of(conn, project_id)
        if cut is not None:
            handles, imported = restore_cancel.marks(
                conn, [row[0] for row in verdicts], [row[2] for row in verdicts if row[2] is not None])
            verdicts = [row for row in verdicts if row[3] != 'approve' or
                        restore_cancel.approve_counts(cut, handles[row[0]], row[4], row[2] in imported)]
    waived = {claim for claim, _ in waivers}
    frontier = max((after_handle for _, after_handle in waivers), default=0)
    newest = {}
    for claim, reviewer, review, verdict, handle in verdicts:
        if claim in waived or review is None:
            continue
        if reviewer not in newest or handle > newest[reviewer][0]:
            newest[reviewer] = (handle, review, claim, verdict)
    standing = [row for row in newest.values() if row[3] != 'approve' and row[0] > frontier]
    if not standing:
        return None
    _, review, claim, verdict = max(standing)
    return StandingObjection(review, claim, verdict)


def reviewer_can_answer(conn, seat_id: str | None) -> bool:
    """Whether the recorded reviewer is a standing seat of an open team."""
    if seat_id is None:
        return False
    with submit.read_guard(conn):
        return conn.execute(
            'SELECT 1 FROM seats s JOIN team_instances t ON t.id = s.team_instance_id'
            " WHERE s.id = ? AND s.state != 'stood-down' AND t.closed_at IS NULL",
            (seat_id,)).fetchone() is not None


def reviewer_for(conn, team_instance_id):
    with submit.read_guard(conn):
        own = conn.execute('SELECT project_id FROM team_instances WHERE id = ?',
                           (team_instance_id,)).fetchone()
        if own is None:
            return None
        eligible = conn.execute(
            'SELECT s.id, s.team_instance_id, s.role FROM seats s'
            ' JOIN team_instances t ON t.id = s.team_instance_id'
            " WHERE t.project_id = ? AND t.closed_at IS NULL AND s.state != 'stood-down'",
            (own[0],)).fetchall()
        assigned = conn.execute('SELECT seat_id FROM reviewer_assignments WHERE team_instance_id = ?',
                                (team_instance_id,)).fetchone()
        if assigned:
            return assigned[0] if any(row[0] == assigned[0] for row in eligible) else None
        candidates = {team: seat for seat, team, role in eligible if role == 'orchestrator-reviewer'}
        current, seen = team_instance_id, set()
        while current is not None and current not in seen:
            seen.add(current)
            if current in candidates:
                return candidates[current]
            parent = conn.execute('SELECT parent_instance_id FROM team_instances'
                                  ' WHERE id = ? AND project_id = ?', (current, own[0])).fetchone()
            current = parent[0] if parent else None
        return next(iter(candidates.values())) if len(candidates) == 1 else None


def _record_writer(conn, project_id, kind, payload, write):
    """Record and commit a callee-owned change, including its prompt void on fault."""
    def record_and_write():
        approvals.record(conn, project_id, kind, payload)
        return write()

    return _commit_recorded_change(conn, project_id, record_and_write)


def _commit_recorded_change(conn, project_id, change):
    """Commit a callback that records its own change, or promptly void its turn."""
    ordinal = None
    try:
        try:
            result = change()
        finally:
            turn = approvals._current_turn(conn)
            if turn is not None and turn.numbers:
                ordinal = turn.ordinal
        approvals.commit(conn)
        return result
    except Exception as fault:
        if conn.in_transaction:
            conn.execute('ROLLBACK')
        if ordinal is None:
            raise
        try:
            conn.execute('BEGIN IMMEDIATE')
            settled = approvals.void_own_open(conn, project_id, occasion='prompt', transaction=ordinal)
            approvals.commit(conn)
        except Exception as unresolved:
            if conn.in_transaction:
                conn.execute('ROLLBACK')
            raise approvals.OutcomeUnknown('authority.outcome-unknown') from unresolved
        cause = 'authority.change-undone' if settled == 'already-voided' else 'authority.change-failed'
        raise approvals.RecordsFault(cause) from fault


def assign_reviewer(conn, team_instance_id, seat_id, by_principal, now_ms, *, surface: str | None = None):
    if conn.in_transaction:
        raise ValueError('assignment needs a clean connection')
    if by_principal != 'operator':
        raise ValueError('only the operator assigns reviewers')
    principal = approvals._principal_fields(by_principal, surface=surface)
    conn.execute('BEGIN IMMEDIATE')
    try:
        with submit.read_guard(conn):
            row = conn.execute('SELECT t.project_id FROM team_instances t JOIN seats s'
                               ' JOIN team_instances st ON st.id = s.team_instance_id'
                               ' WHERE t.id = ? AND s.id = ? AND st.project_id = t.project_id',
                               (team_instance_id, seat_id)).fetchone()
            if row is None:
                raise ValueError('reviewer must belong to the same project')
            if not reviewer_can_answer(conn, seat_id):
                raise ValueError('reviewer must be a seat that can answer')

            def write():
                conn.execute('INSERT INTO reviewer_assignments (project_id, team_instance_id,'
                             ' seat_id, assigned_at) VALUES (?, ?, ?, ?) ON CONFLICT(team_instance_id)'
                             ' DO UPDATE SET seat_id = excluded.seat_id, assigned_at = excluded.assigned_at',
                             (row[0], team_instance_id, seat_id, now_ms)).close()

            _record_writer(conn, row[0], 'reviewer-assigned', {
                'team_instance_id': team_instance_id, 'seat_id': seat_id,
                'assigned_at': now_ms, **principal,
            }, write)
    except BaseException:
        if conn.in_transaction:
            conn.execute('ROLLBACK')
        raise


@dataclass(frozen=True)
class Waiver:
    claim_relay_id: str
    kind: str
    words: str
    created_at: int
    after_handle: int


def _waiver_claim(conn, claim_relay_id, kind):
    with submit.read_guard(conn):
        return conn.execute(
            'SELECT r.project_id, r.body_sha256, v.request_relay_id FROM verification_requests v'
            ' JOIN relays r ON r.id=v.claim_relay_id WHERE v.claim_relay_id=? AND v.kind=?'
            ' ORDER BY v.rowid LIMIT 1', (claim_relay_id, kind)
        ).fetchone()


def _insert_waiver(conn, claim_relay_id, kind, by_principal, words, now_ms, *, surface: str) -> None:
    if not conn.in_transaction or by_principal != 'operator' or kind not in WAIVABLE_KINDS or not words:
        raise ValueError('a waiver needs a transaction, operator, supported claim and recorded words')
    approvals._principal_fields(by_principal, surface=surface)
    claim = _waiver_claim(conn, claim_relay_id, kind)
    if claim is None:
        raise ValueError('the claim has no verification row')
    conn.execute(
        'INSERT INTO waivers (claim_relay_id,kind,by_special,words,created_at,after_handle)'
        " SELECT ?,?,'operator',?,?,coalesce(max(handle),0) FROM relays WHERE project_id=?",
        (claim_relay_id, kind, words, now_ms, claim[0])
    ).close()


def _record_waiver(conn, claim_relay_id, kind, by_principal, words, now_ms, *, surface, **apply):
    _insert_waiver(conn, claim_relay_id, kind, by_principal, words, now_ms, surface=surface)
    project_id, digest, _ = _waiver_claim(conn, claim_relay_id, kind)
    after_handle, = conn.execute('SELECT after_handle FROM waivers WHERE claim_relay_id=? AND kind=?',
                                (claim_relay_id, kind)).fetchone()
    event = approvals.record(conn, project_id, 'waiver', {
        'claim_relay_id': claim_relay_id, 'body_sha256': digest, 'kind': kind, 'words': words,
        'created_at': now_ms, 'after_handle': after_handle,
        **approvals._principal_fields(by_principal, surface=surface), **apply,
    })
    return event, Waiver(claim_relay_id, kind, words, now_ms, after_handle)


def waive(conn, claim_relay_id, kind, by_principal, words, now_ms, *, surface: str | None = None):
    if conn.in_transaction:
        raise ValueError('waiver needs a clean connection')
    if by_principal != 'operator' or kind not in WAIVABLE_KINDS or not words:
        raise ValueError('only the operator waives a supported claim with recorded words')
    approvals._principal_fields(by_principal, surface=surface)
    conn.execute('BEGIN IMMEDIATE').close()
    try:
        with submit.read_guard(conn):
            existing = conn.execute('SELECT words, created_at, after_handle FROM waivers'
                                    ' WHERE claim_relay_id=? AND kind=?', (claim_relay_id, kind)).fetchone()
            if existing is not None:
                conn.execute('ROLLBACK').close()
                return Waiver(claim_relay_id, kind, *existing)
            claim = _waiver_claim(conn, claim_relay_id, kind)
            if claim is None:
                raise ValueError('the claim has no verification row')

            return _commit_recorded_change(conn, claim[0], lambda: _record_waiver(
                conn, claim_relay_id, kind, by_principal, words, now_ms, surface=surface
            )[1])
    except BaseException:
        if conn.in_transaction:
            conn.execute('ROLLBACK').close()
        raise


def apply_waiver(conn, claim_relay_id, kind, words, by_principal, now_ms, *, surface, apply_key,
                 expected_request_relay_id) -> approvals.ApplyOutcome:
    if conn.in_transaction:
        raise ValueError('apply requires a clean connection')
    with submit.read_guard(conn):
        owner = conn.execute('SELECT project_id FROM relays WHERE id=?', (claim_relay_id,)).fetchone()
    project_id = None if owner is None else owner[0]
    claim = None
    arguments = dict(claim_relay_id=claim_relay_id, kind=kind, words=words, apply_key=apply_key,
                     expected_request_relay_id=expected_request_relay_id)

    def refuse():
        nonlocal claim
        claim = _waiver_claim(conn, claim_relay_id, kind)
        if kind not in WAIVABLE_KINDS or claim is None or claim[0] != project_id:
            raise approvals.ApplyRefused('subject-unknown')
        if not words:
            raise ValueError('a waiver needs recorded words')

    def pins():
        if claim[2] != expected_request_relay_id:
            return 'request_changed'
        if verification_state(conn, claim_relay_id) != 'pending':
            return 'verification_resolved'
        return None

    def effect():
        digest = approvals._apply_digest(arguments, by_principal, surface)
        number, _ = _record_waiver(conn, claim_relay_id, kind, by_principal, words, now_ms,
                                   surface=surface, apply_key=apply_key, arguments_sha256=digest)
        return number

    return approvals._apply(conn, 'apply_waiver', project_id, apply_key, arguments,
                            by_principal=by_principal, surface=surface, refuse=refuse, pins=pins, effect=effect)


def on_stamped(conn, stamp: stamps.Stamp, ctx: submit.SubmitContext) -> None:
    """File the stamp's newly locked claim within the Engine hook transaction."""
    if not stamp.locked_handles:
        return
    kind, = conn.execute('SELECT kind FROM relays WHERE id = ?',
                         (stamp.request_relay_id,)).fetchone()
    # Match relay approvals: one verification per artifact, keeping its latest lock.
    locks = {}
    for row in conn.execute(
        'SELECT artifact, handle, relay_id, content_sha256 FROM snapshots'
        ' WHERE relay_id = ? AND locked_by = ? ORDER BY handle',
        (stamp.request_relay_id, stamp.notice_relay_id),
    ):
        locks[row[0]] = ClaimLock(*row)
    if locks:
        file_verification_request(conn, ctx, stamp.notice_relay_id, kind.lower(),
                                  tuple(locks.values()), stamp.at_ms)


def on_admitted_claims(conn, admitted, draft, ctx):
    if draft.kind == 'IMPL' and draft.needs == 'review' and ctx.sender.role == 'implementer':
        claim = ('implementation', ())
    else:
        claim = claim_of(conn, admitted, draft, ctx.sender.project_id)
    if claim is not None:
        file_verification_request(conn, ctx, admitted.relay_id, *claim, ctx.now_ms())
    if draft.kind != 'REVIEW' or draft.verdict is None:
        return
    answer = conn.execute(
        'SELECT DISTINCT v.claim_relay_id, v.request_relay_id, r.body_sha256'
        ' FROM relays r JOIN verification_requests v ON v.request_relay_id = r.parent_id'
        ' AND v.reviewer_seat_id = r.sender_seat_id WHERE r.id = ?', (admitted.relay_id,),
    ).fetchone()
    if answer is None:
        return
    claim_id, request_id, digest = answer
    kind = 'verification-approved' if draft.verdict == 'approve' else 'verification-objected'
    project_id = ctx.sender.project_id
    chain_id = approvals._current_chain(conn, project_id)
    number = approvals.record(conn, project_id, kind, {
        'claim_relay_id': claim_id, 'claim_body_sha256': _body_digest(conn, claim_id),
        'request_relay_id': request_id, 'request_body_sha256': _body_digest(conn, request_id),
        'reply_relay_id': admitted.relay_id, 'body_sha256': digest,
        'sender_seat_id': ctx.sender.seat_id, 'verdict': draft.verdict,
    }, custody=ctx.hook_state)
    conn.execute('INSERT INTO verification_answers (claim_relay_id, request_relay_id, reply_relay_id,'
                 ' body_sha256, sender_seat_id, verdict, project_id, chain_id, event_number)'
                 ' VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)',
                 (claim_id, request_id, admitted.relay_id, digest, ctx.sender.seat_id, draft.verdict,
                  project_id, chain_id, number))
