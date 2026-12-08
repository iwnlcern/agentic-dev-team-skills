"""Reconcile Authority's pending work against Console's open conditions."""

from collections.abc import Mapping, Sequence
from contextlib import closing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from itertools import pairwise
from types import MappingProxyType
from uuid import uuid4

from . import api_definitions, api_principals, claims, merges, queries
from .operator_queue import kinds
from .operator_queue.records import ClearResult, OpenCondition, QueueRefusal


VERIFICATION_RAISE_AFTER_MS = 900_000
_TURN = ContextVar('authority_condition_turn')
_KEY_FIELDS = {
    'merge_go_ahead': ('claim_id', 'head'),
    'verification_held': ('claim_relay_id', 'request_relay_id'),
}


_ConditionKey = tuple[str, str]
_GO_AHEAD_BASE_PINS = frozenset(('claim_id', 'repository_id', 'pr', 'head', 'target_branch'))
_GO_AHEAD_REVIEW_PINS = _GO_AHEAD_BASE_PINS | {'verification_state', 'blocking_findings'}
_GO_AHEAD_PINS = _GO_AHEAD_REVIEW_PINS | {'reviewer'}
_Wanted = tuple[Mapping[str, str | int | tuple[str, ...] | None], str | None, str]
_FrozenItems = tuple[tuple[_ConditionKey, _Wanted], ...]


@dataclass(frozen=True, slots=True)
class RaiserWants:
    """One project's detached snapshot of the requested conditions."""

    project_id: str
    go_aheads: _FrozenItems
    verifications: _FrozenItems
    retained: tuple[_ConditionKey, ...]


@contextmanager
def bind_queue(queue, principal):
    """Bind the worker's Console port and Authority principal to one polling turn."""
    if (type(principal) is not api_principals.ServicePrincipal
            or principal.service != 'authority_service'):
        raise ValueError('bind_queue requires the authority_service principal')
    token = _TURN.set((queue, principal))
    try:
        yield
    finally:
        _TURN.reset(token)


def _opaque_id(value):
    if type(value) is not str or not value or '\x00' in value:
        return False
    try:
        return len(value.encode('utf-8')) <= api_definitions.MAX_OPAQUE_ID_BYTES
    except UnicodeEncodeError:
        return False


def _well_formed_go_ahead_pins(pins):
    if not isinstance(pins, Mapping):
        return False
    fields = pins.keys()
    if fields not in (_GO_AHEAD_BASE_PINS, _GO_AHEAD_REVIEW_PINS, _GO_AHEAD_PINS):
        return False
    if (type(pins['pr']) is not int or not 0 <= pins['pr'] < 10**15
            or any(not _opaque_id(pins[name]) for name in _GO_AHEAD_BASE_PINS - {'pr'})):
        return False
    if fields != _GO_AHEAD_BASE_PINS:
        findings = pins['blocking_findings']
        if (pins['verification_state'] not in kinds.GO_AHEAD_VERIFICATION_STATES
                or type(findings) is not list or not all(_opaque_id(value) for value in findings)
                or any(left >= right for left, right in pairwise(findings))):
            return False
    return fields != _GO_AHEAD_PINS or pins['reviewer'] in kinds.GO_AHEAD_REVIEWERS


def _open_conditions(queue, principal, project_id):
    rows = queue.open_condition_items(principal, project_id)
    if not isinstance(rows, Sequence) or isinstance(rows, (str, bytes)):
        raise RuntimeError('authority condition read unavailable')
    found = {kind: {} for kind in _KEY_FIELDS}
    for row in rows:
        if not isinstance(row, OpenCondition):
            raise RuntimeError('authority condition read unavailable')
        if row.kind not in found:
            continue
        fields = _KEY_FIELDS[row.kind]
        if (row.subkind is not None or not isinstance(row.condition_key, Mapping)
                or set(row.condition_key) != set(fields)
                or any(not isinstance(row.condition_key[name], str) for name in fields)):
            raise RuntimeError('authority condition read unavailable')
        key = tuple(row.condition_key[name] for name in fields)
        if row.kind == 'merge_go_ahead' and not _well_formed_go_ahead_pins(row.pins):
            raise RuntimeError('authority condition read unavailable')
        if key in found[row.kind]:
            raise RuntimeError('authority condition read unavailable')
        found[row.kind][key] = row
    return found


def _raise_pins(pins):
    return {key: list(value) if key == 'blocking_findings' else value
            for key, value in pins.items()}


def _reconcile(queue, principal, project_id, kind, existing, wanted, *, retained=()):
    key_fields = _KEY_FIELDS[kind]
    raise_pins = {key: _raise_pins(pins) for key, (pins, _, _) in wanted.items()}
    renewed = set()
    for key, row in existing.items():
        obsolete = key not in wanted and key not in retained
        changed = (kind == 'merge_go_ahead' and key in wanted
                   and raise_pins[key] != row.pins)
        if not (obsolete or changed):
            continue
        result = queue.clear_condition(principal, row.item_id, kind, None,
                                       project_id, row.condition_key)
        if isinstance(result, QueueRefusal):
            raise RuntimeError(f'authority condition clear refused: {result.cause_kind}')
        if changed:
            if (not isinstance(result, ClearResult)
                    or result.outcome not in ('cleared', 'closed', 'already_closed', 'clear_pending')):
                raise RuntimeError('authority condition clear unavailable')
            if result.outcome != 'clear_pending':
                renewed.add(key)
    for key, (_, actor, sentence) in wanted.items():
        if key in existing and key not in renewed:
            continue
        result = queue.run('queue.raise', {
            'kind': kind, 'subkind': None, 'project_id': project_id,
            'condition_key': dict(zip(key_fields, key)), 'pins': raise_pins[key],
            'operation_key': f'authority-condition:{uuid4()}', 'actor_address': actor,
            'texts': {'sentence': sentence},
        }, principal)
        if not isinstance(result, Mapping):
            cause = result.cause_kind if isinstance(result, QueueRefusal) else 'unavailable'
            raise RuntimeError(f'authority condition raise refused: {cause}')


def _go_ahead_items(conn, project_id):
    items = {}
    findings_by_bundle = {}
    for row in merges.operator_pending(conn, project_id):
        with closing(conn.execute(
                'SELECT c.bundle_id, v.reviewer_seat_id FROM merge_claims c'
                ' LEFT JOIN verification_requests v ON v.claim_relay_id=c.id AND v.kind=?'
                ' WHERE c.id=?', ('merge', row.claim_id))) as rows:
            bundle, reviewer = rows.fetchone()
        state = claims.verification_state(conn, row.claim_id)
        if bundle not in findings_by_bundle:
            findings_by_bundle[bundle] = tuple(sorted(
                finding.id for finding in queries.blocking_findings(conn, bundle)))
        items[(row.claim_id, row.head)] = (
            dict(claim_id=row.claim_id, repository_id=row.repository_id, pr=row.pr,
                 head=row.head, target_branch=row.target_branch, verification_state=state,
                 blocking_findings=findings_by_bundle[bundle],
                 reviewer='assigned' if claims.reviewer_can_answer(conn, reviewer) else 'absent'),
            None, f'PR {row.pr} waits for your go-ahead.',
        )
    return items


def _verification_items(conn, project_id, now_ms):
    listed = claims.pending_verifications(conn, project_id)
    return {
        (row.claim_relay_id, row.request_relay_id or 'no-reviewer'): (
            dict(claim_relay_id=row.claim_relay_id, claim_kind=row.kind,
                 expected_request_relay_id=row.request_relay_id),
            row.reviewer_address,
            f'A {row.kind} verification waits for your attention.',
        )
        for row in listed if now_ms - row.requested_at >= VERIFICATION_RAISE_AFTER_MS
    }, {(row.claim_relay_id, 'no-reviewer') for row in listed}


def _freeze_items(items) -> _FrozenItems:
    return tuple((key, (MappingProxyType(dict(pins)), actor, sentence))
                 for key, (pins, actor, sentence) in items.items())


def read_wants(conn, project_id: str, now_ms: int) -> RaiserWants:
    """Read the ledger without calling the queue."""
    own_snapshot = not conn.in_transaction
    if own_snapshot:
        conn.execute('BEGIN').close()
    try:
        go_aheads = _go_ahead_items(conn, project_id)
        verifications, retained = _verification_items(conn, project_id, now_ms)
        return RaiserWants(project_id, _freeze_items(go_aheads), _freeze_items(verifications),
                           tuple(sorted(retained)))
    finally:
        if own_snapshot:
            conn.rollback()


def reconcile(wants: RaiserWants) -> None:
    """Read and update the bound queue without a ledger connection."""
    queue, principal = _TURN.get()
    project_id = wants.project_id
    existing = _open_conditions(queue, principal, project_id)
    _reconcile(queue, principal, project_id, 'merge_go_ahead', existing['merge_go_ahead'],
               dict(wants.go_aheads))
    _reconcile(queue, principal, project_id, 'verification_held', existing['verification_held'],
               dict(wants.verifications), retained=wants.retained)


def poll(conn, project_id: str, now_ms: int) -> None:
    """Check the binding, read the ledger, then reconcile the bound queue."""
    _TURN.get()
    reconcile(read_wants(conn, project_id, now_ms))
