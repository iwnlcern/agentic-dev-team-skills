"""Authority's numbered, append-only approval records."""

from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass, field
from hashlib import sha256
from itertools import count
import json
import os
from threading import RLock
import time
from types import MappingProxyType
from typing import TYPE_CHECKING, Callable, Literal, Mapping
from uuid import uuid4
from weakref import WeakValueDictionary

from . import approval_seal, errors, guardrail, lifecycle_outbox
from .api_principals import OPERATOR_SURFACES
from .jcs import jcs_encode
from .seal_types import EventRow, ReservationEntry, SealUnusable


KINDS: Mapping[str, Literal['granting', 'removing', 'receipt'] | None] = MappingProxyType({
    'chain-start': None,
    'void': None,
    'claim-recorded': 'granting',
    'verification-approved': 'granting',
    'verification-objected': 'removing',
    'waiver': 'granting',
    'reviewer-assigned': 'granting',
    'slip-issued': 'granting',
    'slip-revoked': 'removing',
    'branch-bound': 'removing',
    'verification-interrupted': 'removing',
    'restore-released': 'granting',
    'restore-refused': 'receipt',
    'xproject-refused': 'receipt',
    'xproject-allowed': 'granting',
    'xproject-denied': 'removing',
    'xproject-revoked': 'removing',
    'merge-requested': 'granting',
    'merge-go-ahead': 'granting',
    'apply-stale': 'granting',
    'merge-claim-closed': 'removing',
    'merge-target-changed': 'removing',
})


SURFACES_BY_CALL: Mapping[str, frozenset[str]] = MappingProxyType({
    'operator_go_ahead': frozenset({'page', 'terminal'}),
    'operator_go_ahead_without_review': frozenset({'page', 'terminal'}),
    'apply_waiver': frozenset({'page', 'frank_panel', 'terminal'}),
})


if TYPE_CHECKING:
    from .xproject import ApplyOutcome, ApplyRefused


def __getattr__(name: str):
    # Cross-project Authority already owns these types. Import lazily because
    # its caller-owned record path imports this module.
    if name == 'ApplyOutcome':
        from .xproject import ApplyOutcome

        return ApplyOutcome
    if name == 'ApplyRefused':
        from .xproject import ApplyRefused

        return ApplyRefused
    raise AttributeError(f'module {__name__!r} has no attribute {name!r}')


class RecordsFault(Exception):
    def __init__(self, cause: str):
        self.cause = cause
        super().__init__(cause)


_RECORDS_REFUSALS = {
    'authority.reservation-unresolved': 'E-AUTHORITY-RESERVATION-UNRESOLVED',
    'authority.store-reverted': 'E-AUTHORITY-STORE-REVERTED',
    'authority.counter-behind': 'E-AUTHORITY-STORE-REVERTED',
    'authority.chain-missing': 'E-AUTHORITY-STORE-REVERTED',
}
_OWNING_ROLLBACK_PROOF = object()


def records_refusal(fault: RecordsFault, project_id: str) -> errors.EngineError | None:
    code = _RECORDS_REFUSALS.get(fault.cause)
    return errors.error_for(code, project=project_id) if code is not None else None


def known_unwritten(error: BaseException) -> bool:
    """Report proof from the owning apply's rollback on this raise."""
    return getattr(error, '_owning_rollback_proof', None) is _OWNING_ROLLBACK_PROOF


def _clear_owning_proof(error: BaseException) -> None:
    try:
        del error._owning_rollback_proof
    except AttributeError:
        pass


class OutcomeUnknown(RecordsFault):
    """A recorded writer could not confirm whether its change committed."""


class CommitRefused(RecordsFault):
    """An ordinary exception raised before SQL COMMIT was issued."""


@dataclass(frozen=True)
class AttemptToken:
    project_id: str
    chain_id: str
    ordinal: int


@dataclass
class _Transaction:
    project_id: str
    chain_id: str
    kinds: tuple[str, ...]
    ordinal: int = field(default_factory=lambda: next(_ordinals))
    numbers: list[int] = field(default_factory=list)
    unable: bool = False
    rolled_back: bool = False
    settlement: tuple[str, str] | None = None
    ledger_path: str | None = None
    notices: list[dict] = field(default_factory=list)

    @property
    def token(self):
        return AttemptToken(self.project_id, self.chain_id, self.ordinal)

    def observe(self, sql: str) -> None:
        # Whole-transaction rollback is distinct from ROLLBACK TO. The latter
        # must leave the declaration visible to the close guard.
        if sql.strip().rstrip(';').upper().split() in (['ROLLBACK'],
                                                      ['ROLLBACK', 'TRANSACTION']):
            self.rolled_back = True
            self.notices.clear()


_ordinals = count(1)
_transactions: WeakValueDictionary[int, _Transaction] = WeakValueDictionary()
_attempts: WeakValueDictionary[AttemptToken, _Transaction] = WeakValueDictionary()
_mark_mutex = RLock()
_mark_instance: str | None = None


def _fetchone(conn, sql, arguments):
    with closing(conn.execute(sql, arguments)) as cursor:
        return cursor.fetchone()


def _execute(conn, sql, arguments=()):
    conn.execute(sql, arguments).close()


def _at_ms() -> int:
    return time.time_ns() // 1_000_000


def _principal_fields(by_principal, *, surface: str | None) -> dict:
    fields = {'by_principal': by_principal}
    if by_principal == 'operator':
        if surface not in OPERATOR_SURFACES:
            raise ValueError('operator surface required')
        fields['surface'] = surface
    elif surface is not None:
        raise ValueError('surface is operator-only')
    return fields


def _apply_digest(arguments: Mapping[str, object], by_principal: str, surface: str) -> str:
    return sha256(jcs_encode({**arguments, 'by_principal': by_principal, 'surface': surface})).hexdigest()


def _apply(conn, call: str, project_id: str, apply_key: str, arguments: Mapping[str, object],
           *, by_principal: str, surface: str, refuse: Callable[[], None],
           pins: Callable[[], str | None], effect: Callable[[], int]) -> ApplyOutcome:
    """Decide, record, and remember one attempt under its opaque queue key."""
    from .xproject import ApplyOutcome, ApplyRefused

    if conn.in_transaction:
        raise ValueError('apply requires a clean connection')
    if (not isinstance(apply_key, str) or '\0' in apply_key
            or not 1 <= len(apply_key.encode('utf-8')) <= 256):
        raise ValueError('invalid apply key')
    began = False
    ordinal = None
    try:
        _execute(conn, 'BEGIN IMMEDIATE')
        began = True
        prior = _fetchone(conn, 'SELECT project_id,call,arguments_sha256,status,receipt_id,stale_pin'
                                ' FROM apply_outcomes WHERE apply_key=?', (apply_key,))
        if not isinstance(by_principal, str):
            if prior is not None:
                raise ValueError('apply key already used with different arguments')
            raise ApplyRefused('not-operator')
        digest = _apply_digest({**arguments, 'apply_key': apply_key}, by_principal, surface)
        if prior is not None:
            if (project_id is not None and prior[0] != project_id) or prior[1:3] != (call, digest):
                raise ValueError('apply key already used with different arguments')
            _execute(conn, 'ROLLBACK')
            return ApplyOutcome(*prior[3:])
        if by_principal != 'operator':
            raise ApplyRefused('not-operator')
        if not isinstance(surface, str) or surface not in SURFACES_BY_CALL[call]:
            raise ApplyRefused('surface-not-allowed')
        refuse()
        stale = pins()
        chain_id = _current_chain(conn, project_id)
        at = _at_ms()
        try:
            if stale is not None:
                event = record(conn, project_id, 'apply-stale', {
                    'call': call, 'apply_key': apply_key, 'arguments_sha256': digest, 'stale_pin': stale,
                    **_principal_fields(by_principal, surface=surface),
                })
            else:
                event = effect()
        finally:
            turn = _current_turn(conn)
            if turn is not None and turn.numbers:
                ordinal = turn.ordinal
        result = ApplyOutcome('applied' if stale is None else 'stale', f'{chain_id}:{event}', stale)
        _execute(conn, 'INSERT INTO apply_outcomes'
                 ' (apply_key,project_id,call,arguments_sha256,status,receipt_id,stale_pin,recorded_at)'
                 ' VALUES (?,?,?,?,?,?,?,?)',
                 (apply_key, project_id, call, digest, result.status, result.receipt_id, stale, at))
        commit(conn)
        return result
    except BaseException as fault:
        _clear_owning_proof(fault)
        if began and conn.in_transaction:
            try:
                _execute(conn, 'ROLLBACK')
            except BaseException as rollback_fault:
                _clear_owning_proof(rollback_fault)
                raise
            if (ordinal is None and isinstance(fault, RecordsFault)
                    and fault.cause in _RECORDS_REFUSALS):
                fault._owning_rollback_proof = _OWNING_ROLLBACK_PROOF
        if ordinal is not None and isinstance(fault, Exception):
            try:
                _execute(conn, 'BEGIN IMMEDIATE')
                void_own_open(conn, project_id, occasion='prompt', transaction=ordinal)
                commit(conn)
            except Exception as unresolved:
                if conn.in_transaction:
                    _execute(conn, 'ROLLBACK')
                raise OutcomeUnknown('authority.outcome-unknown') from unresolved
        raise


def _current_chain(conn, project_id: str) -> str:
    row = _fetchone(conn, 'SELECT chain_id FROM approval_chains WHERE project_id = ?'
                         ' ORDER BY rowid DESC LIMIT 1', (project_id,))
    if row is None:
        raise RecordsFault('authority.chain-missing')
    return row[0]


def _write_event(conn, project_id, chain_id, number, kind, canonical):
    _execute(conn, 'INSERT INTO authority_events'
                   ' (project_id, chain_id, number, kind, payload, at_ms)'
                   ' VALUES (?, ?, ?, ?, ?, ?)',
             (project_id, chain_id, number, kind, canonical.decode('utf-8'), _at_ms()))


def mint_chain(conn, project_id, *, predecessor: tuple[str, int] | None,
               job_id: str | None) -> str:
    if not conn.in_transaction:
        raise RecordsFault('authority.transaction-required')
    chain_id = str(uuid4())
    previous, number = predecessor if predecessor is not None else (None, None)
    cut = None
    if job_id is not None:
        from . import restore_cancel

        row = restore_cancel.row_of(conn, project_id)
        if row is not None and row.job_id == job_id and row.released_at is None:
            cut = {'job_id': row.job_id, 'cut_handle': row.cut_handle, 'held_at': row.held_at}
        elif row is not None or predecessor is not None:
            raise ValueError('chain mint needs an unreleased cancel for this restore job')
    payload = {'predecessor': ({'chain_id': previous, 'm': number}
                               if predecessor is not None else None),
               'restore_cancel': cut}
    _execute(conn, 'INSERT INTO approval_chains'
                   ' (project_id, chain_id, predecessor_chain_id, predecessor_m,'
                   ' minted_at, settle_job_id) VALUES (?, ?, ?, ?, ?, ?)',
             (project_id, chain_id, previous, number, _at_ms(), job_id))
    _write_event(conn, project_id, chain_id, 0, 'chain-start', jcs_encode(payload))
    return chain_id


def events_after(conn, project_id, chain_id, after_seq: int) -> tuple[EventRow, ...]:
    if after_seq < -1:
        raise ValueError('after_seq is below -1')
    with closing(conn.execute(
            'SELECT project_id, chain_id, number, kind, payload, at_ms FROM authority_events'
            ' WHERE project_id = ? AND chain_id = ? AND number > ? ORDER BY number',
            (project_id, chain_id, after_seq))) as rows:
        return tuple(EventRow(project, chain, number, kind, json.loads(payload), at_ms)
                     for project, chain, number, kind, payload, at_ms in rows)


def _declaration(kind, declared_kinds):
    kinds = (kind,) if declared_kinds is None else tuple(declared_kinds)
    if not kinds or kinds[0] != kind or any(KINDS.get(k) is None for k in kinds):
        raise RecordsFault('authority.declaration-kind')
    classes = {KINDS[k] for k in kinds}
    if len(classes) != 1 or ('receipt' in classes and len(kinds) != 1):
        raise RecordsFault('authority.declaration-mixed')
    return kinds


_SUBJECT_FIELDS = {
    'claim-recorded': 'claim_relay_id',
    'merge-claim-closed': 'claim_id',
    'merge-requested': 'claim_id',
    'merge-go-ahead': 'claim_id',
    'apply-stale': 'apply_key',
    'merge-target-changed': 'slip_id',
    'verification-approved': 'claim_relay_id',
    'verification-objected': 'claim_relay_id',
    'verification-interrupted': 'claim_relay_id',
    'waiver': 'claim_relay_id',
    'reviewer-assigned': 'team_instance_id',
    'slip-issued': 'slip_id',
    'slip-revoked': 'slip_id',
    'branch-bound': 'slip_id',
    'restore-released': 'job_id',
    'restore-refused': 'relay_id',
    'xproject-refused': 'call',
    'xproject-allowed': 'relay_id',
    'xproject-denied': 'relay_id',
    'xproject-revoked': 'receiver_project_id',
}


def subject_field(kind: object) -> str | None:
    """Return the payload field for a kind without reading the payload."""
    if not isinstance(kind, str):
        return None
    try:
        return _SUBJECT_FIELDS.get(kind)
    except TypeError:
        return None


def event_subject(kind: str, payload: object) -> str | None:
    """Read a mapped string subject without applying the record fallback."""
    if not isinstance(kind, str) or not isinstance(payload, Mapping):
        return None
    field = _SUBJECT_FIELDS.get(kind)
    if field is None:
        return None
    subject = payload.get(field)
    return subject if isinstance(subject, str) else None


def _missing_number(conn, turn):
    return any(_fetchone(conn, 'SELECT 1 FROM authority_events'
                               ' WHERE project_id = ? AND chain_id = ? AND number = ?',
                         (turn.project_id, turn.chain_id, number)) is None
               for number in turn.numbers)


@dataclass
class _CommitMark:
    project_id: str
    chain_id: str
    numbers: tuple[int, ...]
    outcome: str


_marks: dict[int, _CommitMark] = {}


def _current_turn(conn, custody=None):
    turn = (_transactions.get(id(conn)) if custody is None
            else getattr(custody, '_records_turn', None))
    return None if turn is None or turn.rolled_back else turn


def reserved_attempt(conn) -> AttemptToken | None:
    """Return the open connection turn's token only after it reserved a number."""
    if not conn.in_transaction:
        return None
    turn = _current_turn(conn)
    return turn.token if turn is not None and turn.numbers else None


def _new_turn(conn, project_id, chain_id, kinds=(), *, custody=None):
    turn = _Transaction(project_id, chain_id, kinds)
    if custody is None:
        conn.set_trace_callback(turn.observe)
        _transactions[id(conn)] = turn
    else:
        turn.ledger_path = custody.ledger_path
        custody._records_turn = turn
    return turn


def end_turn(holder, outcome: Literal['committed', 'discarded']) -> None:
    try:
        turn = getattr(holder, '_records_turn', None)
        if turn is not None:
            with _mark_mutex:
                _attempts.pop(turn.token, None)
                turn.notices.clear()
                holder._records_turn = None
    except Exception:
        # This lifecycle notification must not replace the owner's outcome.
        return


def _runtime_marks():
    global _mark_instance
    instance = approval_seal.runtime_instance_id()
    if _mark_instance != instance:
        _marks.clear()
        _mark_instance = instance
    return _marks


def _highest(conn, project_id, chain_id):
    return _fetchone(conn, 'SELECT max(number) FROM authority_events'
                          ' WHERE project_id = ? AND chain_id = ?',
                     (project_id, chain_id))[0]


def highest_number(conn, project_id, chain_id) -> int | None:
    """Return the highest event number for the chain, or None if empty."""
    return _highest(conn, project_id, chain_id)


def _event_kind(conn, project_id, chain_id, number):
    row = _fetchone(conn, 'SELECT kind FROM authority_events'
                         ' WHERE project_id = ? AND chain_id = ? AND number = ?',
                    (project_id, chain_id, number))
    return row[0] if row else None


def _resolve(conn, mark):
    if mark.outcome == 'commit-raised':
        visible = [_event_kind(conn, mark.project_id, mark.chain_id, n)
                   for n in mark.numbers]
        if all(kind not in (None, 'void') for kind in visible):
            mark.outcome = 'committed'
        elif all(kind in (None, 'void') for kind in visible):
            mark.outcome = 'rolled-back'
        else:
            raise RecordsFault('authority.store-reverted')


def resolve_commit_raised(conn, token: AttemptToken) -> None:
    _require_transaction(conn)
    with _mark_mutex:
        mark = _runtime_marks().get(token.ordinal)
        if mark is not None and (mark.project_id, mark.chain_id) == (token.project_id, token.chain_id):
            _resolve(conn, mark)


def _require_transaction(conn):
    if not conn.in_transaction:
        raise RecordsFault('authority.transaction-required')


def _check_current(conn, project_id, chain_id, *, ledger_path=None):
    path = ledger_path if ledger_path is not None else _fetchone(conn, 'PRAGMA database_list', ())[2]
    if not path or approval_seal.current_chain(project_id) != chain_id:
        raise RecordsFault('authority.store-reverted')
    fd = os.open(path, os.O_RDONLY)
    try:
        if not approval_seal.ledger_matches(project_id, chain_id, fd):
            raise RecordsFault('authority.store-reverted')
    finally:
        os.close(fd)
    high_water = approval_seal.rendered_through(project_id, chain_id)
    highest = _highest(conn, project_id, chain_id)
    if highest is None or highest < high_water:
        raise RecordsFault('authority.store-reverted')
    marks = _runtime_marks()
    for ordinal, mark in tuple(marks.items()):
        if (mark.project_id, mark.chain_id) != (project_id, chain_id):
            continue
        _resolve(conn, mark)
        if mark.outcome == 'committed' and any(
            n > high_water and _event_kind(conn, project_id, chain_id, n) in (None, 'void')
            for n in mark.numbers
        ):
            raise RecordsFault('authority.store-reverted')
    if approval_seal.counter_head(project_id, chain_id) < highest:
        approval_seal.mark_broken(project_id, chain_id, cause='counter_behind', number=highest)
        raise RecordsFault('authority.counter-behind')
    for ordinal, mark in tuple(marks.items()):
        if ((mark.project_id, mark.chain_id) == (project_id, chain_id)
                and max(mark.numbers) <= high_water):
            del marks[ordinal]
    return highest


def check_current(conn, project_id: str, *, ledger_path=None) -> None:
    _require_transaction(conn)
    with _mark_mutex:
        _check_current(conn, project_id, _current_chain(conn, project_id), ledger_path=ledger_path)


def _check_act(conn, project_id) -> None:
    _require_transaction(conn)
    with _mark_mutex:
        chain_id = _current_chain(conn, project_id)
        highest = _check_current(conn, project_id, chain_id)
        head = approval_seal.counter_head(project_id, chain_id)
        if head > highest:
            entries = approval_seal.reservations_above(project_id, chain_id, highest)
            instance = approval_seal.runtime_instance_id()
            if (tuple(entry.number for entry in entries) != tuple(range(highest + 1, head + 1))
                    or any(not isinstance(entry, ReservationEntry) or entry.runtime_instance_id != instance
                           for entry in entries)):
                raise RecordsFault('authority.reservation-unresolved')


def note_settlement(conn, project_id: str, chain_id: str, *, custody=None) -> None:
    _require_transaction(conn)
    turn = _current_turn(conn, custody) or _new_turn(conn, project_id, chain_id, custody=custody)
    if (turn.project_id, turn.chain_id) != (project_id, chain_id):
        raise RecordsFault('authority.settlement-chain')
    turn.settlement = (project_id, chain_id)


def void_own_open(conn, project_id, *, occasion: Literal['prompt', 'running', 'stop'],
                  transaction: int | None = None, ledger_path=None, custody=None):
    _require_transaction(conn)
    if custody is not None and ledger_path is None:
        turn = _current_turn(conn, custody)
        ledger_path = custody.ledger_path if turn is None else turn.ledger_path
        if ledger_path is None:
            raise RecordsFault('authority.store-reverted')
    if occasion not in ('prompt', 'running', 'stop') or (
        (occasion == 'prompt') != (transaction is not None)
    ):
        raise ValueError('invalid void occasion or transaction')
    chain_id = _current_chain(conn, project_id)
    with _mark_mutex:
        highest = _check_current(conn, project_id, chain_id, ledger_path=ledger_path)
        marks = _runtime_marks()
        instance = approval_seal.runtime_instance_id()
        if occasion == 'prompt':
            prior = approval_seal.reservations_above(project_id, chain_id, 0)
            for entry in prior:
                if (isinstance(entry, ReservationEntry) and entry.runtime_instance_id == instance
                        and entry.transaction == transaction
                        and _event_kind(conn, project_id, chain_id, entry.number)
                        not in (None, 'void')):
                    mark = marks.get(transaction)
                    if mark is not None:
                        _resolve(conn, mark)
                    raise RecordsFault('authority.reservation-already-committed')
        entries = approval_seal.reservations_above(project_id, chain_id, highest)
        groups = {}
        for entry in entries:
            if not isinstance(entry, ReservationEntry) or entry.runtime_instance_id != instance:
                raise RecordsFault('authority.reservation-unresolved')
            mark = marks.get(entry.transaction)
            if mark is not None and mark.outcome == 'committed':
                raise RecordsFault('authority.store-reverted')
            groups.setdefault(entry.transaction, []).append(entry)
        if entries:
            note_settlement(conn, project_id, chain_id, custody=custody)
        for entry in entries:
            _write_event(conn, project_id, chain_id, entry.number, 'void', b'{}')
        for ordinal, group in groups.items():
            if occasion == 'prompt' and ordinal == transaction:
                continue
            notice = dict(
                project_id=project_id, outcome='undone',
                occasion='running' if occasion == 'prompt' else occasion, chain_id=chain_id,
                runtime_instance_id=instance, transaction_ordinal=ordinal,
                events=tuple(lifecycle_outbox.SettledEvent(e.number, e.kind, e.subject)
                             for e in group), committed_at_ms=_at_ms(),
            )
            if ledger_path is not None or custody is not None:
                _current_turn(conn, custody).notices.append(notice)
            else:
                lifecycle_outbox.append_settlement_row(conn, **notice)
        if occasion == 'prompt':
            return 'voided' if transaction in groups else 'already-voided'
        return tuple(entry.number for entry in entries)


@dataclass(frozen=True)
class Settlement:
    outcome: Literal['nothing-open', 'rolled-forward', 'voided', 'question']
    numbers: tuple[int, ...]
    entries: tuple[ReservationEntry, ...]
    events: tuple[EventRow, ...]


def _settlement_shape(entries, numbers):
    if (tuple(entry.number for entry in entries) != numbers
            or any(not isinstance(entry, ReservationEntry) for entry in entries)):
        return None
    first = entries[0]
    kinds = first.declared_kinds
    if (not kinds or len(entries) > len(kinds)
            or first.runtime_instance_id == approval_seal.runtime_instance_id()
            or any(entry.runtime_instance_id != first.runtime_instance_id
                   or entry.transaction != first.transaction
                   or entry.position != position or entry.kind != kinds[position]
                   or (position != 0 and entry.declared_kinds is not None)
                   for position, entry in enumerate(entries))):
        return None
    classes = {KINDS.get(kind) for kind in kinds}
    if classes == {'receipt'}:
        return kinds if len(kinds) == 1 else None
    return kinds if classes in ({'removing'}, {'granting'}) else None


def _close_merge_claim_rows(conn, project, claim, reason, closed_at, actor):
    """Apply the same close transition in a writer turn and in settlement."""
    _execute(conn, "UPDATE merge_claims SET state='closed', close_reason=?, closed_at=?"
                   ' WHERE project_id=? AND id=?', (reason, closed_at, project, claim))
    if reason not in ('head-moved', 'merged', 'pr-closed'):
        return
    row = _fetchone(conn, "SELECT id, revision FROM slips WHERE issued_in=? AND project_id=?"
                          " AND kind='merge' AND state='live'", (claim, project))
    if row is None:
        return
    sid, revision = row
    state, slip_event = ('consumed', 'consume') if reason == 'merged' else ('ended', 'end')
    _execute(conn, 'UPDATE slips SET state=?, end_reason=?, ended_at=?, revision=? WHERE id=?',
             (state, reason, closed_at, revision + 1, sid))
    _execute(conn, 'INSERT INTO slip_events (slip_id, revision, event, at, by_seat_id, by_special, detail)'
                   ' VALUES (?, ?, ?, ?, ?, NULL, ?)', (sid, revision + 1, slip_event, closed_at, actor, reason))


def _settlement_effect(conn, project_id, chain_id, entry):
    """Validate the named state and prepare a write without changing the ledger."""
    payload = entry.payload
    if entry.kind == 'slip-revoked':
        sid, principal, reason = (payload.get(k) for k in ('slip_id', 'by_principal', 'reason'))
        if not all(isinstance(value, str) for value in (sid, principal, reason)):
            return None
        row = _fetchone(conn, "SELECT revision FROM slips WHERE project_id=? AND id=? AND state='live'",
                        (project_id, sid))
        if row is None:
            return None
        actor = (None, 'operator') if principal == 'operator' else (principal, None)
        if actor[0] is not None and not _fetchone(
            conn, 'SELECT 1 FROM seats s JOIN team_instances t ON t.id=s.team_instance_id'
                  ' WHERE s.id=? AND t.project_id=?', (principal, project_id),
        ):
            return None

        def apply(at):
            _execute(conn, "UPDATE slips SET state='revoked', ended_at=?, end_reason='revoked', revision=?"
                           ' WHERE id=?', (at, row[0] + 1, sid))
            _execute(conn, 'INSERT INTO slip_events (slip_id, revision, event, at,'
                           " by_seat_id, by_special, detail) VALUES (?, ?, 'revoke', ?, ?, ?, ?)",
                     (sid, row[0] + 1, at, *actor, reason))

        return ('slip', sid), entry.kind, payload, apply

    if entry.kind == 'merge-claim-closed':
        claim, reason, closed_at = (payload.get(k) for k in ('claim_id', 'reason', 'closed_at'))
        if (not isinstance(claim, str) or not claim
                or reason not in ('head-moved', 'merged', 'pr-closed', 'withdrawn')
                or type(closed_at) is not int or not 0 <= closed_at < 2**63):
            return None
        row = _fetchone(conn, 'SELECT claimer_seat_id FROM merge_claims WHERE project_id=? AND id=?',
                        (project_id, claim))
        if row is None:
            return None
        actor = payload.get('by_principal', row[0])
        if not isinstance(actor, str) or not _fetchone(
            conn, 'SELECT 1 FROM seats s JOIN team_instances t ON t.id=s.team_instance_id'
                  ' WHERE s.id=? AND t.project_id=?', (actor, project_id),
        ):
            return None

        def apply(_at):
            _close_merge_claim_rows(conn, project_id, claim, reason, closed_at, actor)

        return ('merge-claim', claim), entry.kind, payload, apply

    if entry.kind == 'merge-target-changed':
        sid, pr, commit_id, target, measured, recorded_at = (
            payload.get(key) for key in ('slip_id', 'pr', 'merge_commit', 'target',
                                         'measured_base', 'recorded_at')
        )
        if (not isinstance(sid, str) or not sid
                or type(pr) is not int or not 1 <= pr < 2**63
                or not isinstance(commit_id, str) or len(commit_id) not in (40, 64)
                or any(c not in '0123456789abcdef' for c in commit_id)
                or not all(isinstance(ref, str) and ref and not any(c in ref for c in '\r\n\0')
                           for ref in (target, measured))
                or type(recorded_at) is not int or not 0 <= recorded_at < 2**63
                or guardrail.same_branch(measured, target)):
            return None
        holder = _fetchone(conn, "SELECT seat_id FROM slips WHERE id=? AND project_id=? AND kind='merge'",
                           (sid, project_id))
        if holder is None or _fetchone(conn, 'SELECT 1 FROM merge_alarms WHERE slip_id=?', (sid,)):
            return None

        def apply(_at):
            _execute(conn, 'INSERT INTO merge_alarms (slip_id, project_id, pr, merge_commit, target,'
                           ' measured_base, recorded_at) VALUES (?, ?, ?, ?, ?, ?, ?)',
                     (sid, project_id, pr, commit_id, target, measured, recorded_at))
            lifecycle_outbox.append_merge_alarm_row(
                conn, project_id=project_id, slip_id=sid, holder_seat_id=holder[0], pr=pr,
                merge_commit=commit_id, allowed_target=target, landed_target=measured,
                committed_at_ms=recorded_at,
            )

        return ('merge-alarm', sid), entry.kind, payload, apply

    if entry.kind == 'branch-bound':
        parts = tuple(payload.get(key) for key in ('repository_id', 'branch', 'seat_id', 'bundle_id'))
        if not all(isinstance(value, str) and value for value in parts):
            return None
        repo, branch, seat, bundle = parts
        if not _fetchone(conn, 'SELECT 1 FROM repositories r CROSS JOIN bundles b CROSS JOIN seats s'
                              ' JOIN team_instances t ON t.id=s.team_instance_id'
                              ' WHERE r.id=? AND b.id=? AND s.id=?'
                              ' AND r.project_id=? AND b.project_id=? AND t.project_id=?',
                         (repo, bundle, seat, project_id, project_id, project_id)):
            return None
        if _fetchone(conn, 'SELECT 1 FROM branch_bindings WHERE repository_id=? AND branch=?',
                     (repo, branch)):
            return None

        def apply(at):
            _execute(conn, 'INSERT INTO branch_bindings (repository_id, branch, seat_id, bundle_id,'
                           ' bound_at) VALUES (?, ?, ?, ?, ?)', (*parts, at))

        return ('branch', repo, branch), entry.kind, payload, apply

    if entry.kind == 'verification-objected':
        claim, request, reply, sender = (payload.get(k) for k in
                                        ('claim_relay_id', 'request_relay_id', 'reply_relay_id', 'sender_seat_id'))
        if not all(isinstance(value, str) and value for value in (claim, request, reply, sender)):
            return None
        if not _fetchone(conn,
                         'SELECT 1 FROM verification_requests v JOIN relays c ON c.id=v.claim_relay_id'
                         ' WHERE c.project_id=? AND v.claim_relay_id=? AND v.request_relay_id=?'
                         ' AND v.reviewer_seat_id=?', (project_id, claim, request, sender)):
            return None
        interrupted = {'claim_relay_id': claim, 'reply_relay_id': reply}

        def apply(_at):
            _execute(conn, 'INSERT INTO verification_answers (claim_relay_id, request_relay_id, reply_relay_id,'
                           " sender_seat_id, verdict, project_id, chain_id, event_number)"
                           " VALUES (?, ?, ?, ?, 'interrupted', ?, ?, ?)",
                     (claim, request, reply, sender, project_id, chain_id, entry.number))

        return ('answer', entry.number), 'verification-interrupted', interrupted, apply
    return None


def settle_open(conn, project_id: str, chain_id: str, *, answer_no: bool = False) -> Settlement:
    """Decide open numbers under Store's write lock, without committing or raising notices."""
    _require_transaction(conn)
    with _mark_mutex:
        highest = _check_current(conn, project_id, chain_id)
        head = approval_seal.counter_head(project_id, chain_id)
        numbers = tuple(range(highest + 1, head + 1))
        if not numbers:
            return Settlement('nothing-open', (), (), ())
        entries = approval_seal.reservations_above(project_id, chain_id, highest)
        readable = tuple(entry for entry in entries if isinstance(entry, ReservationEntry))
        effects = ()
        if not answer_no:
            kinds = _settlement_shape(entries, numbers)
            if kinds is None:
                return Settlement('question', numbers, readable, ())
            if KINDS[kinds[0]] == 'removing' and len(entries) == len(kinds):
                effects = tuple(_settlement_effect(conn, project_id, chain_id, entry) for entry in entries)
                if any(effect is None for effect in effects) or len({effect[0] for effect in effects}) != len(effects):
                    return Settlement('question', numbers, readable, ())
        if effects:
            for entry, (_, kind, payload, apply) in zip(entries, effects):
                if kind != 'verification-interrupted':
                    apply(_at_ms())
                _write_event(conn, project_id, chain_id, entry.number, kind, jcs_encode(payload))
                if kind == 'verification-interrupted':
                    # The interrupted answer has an immediate FK to this event.
                    apply(_at_ms())
        else:
            for number in numbers:
                _write_event(conn, project_id, chain_id, number, 'void', b'{}')
        rows = events_after(conn, project_id, chain_id, highest)
        return Settlement('rolled-forward' if effects else 'voided', numbers, readable, rows)


def commit(conn, *, transaction: AttemptToken | None = None) -> None:
    # Preflight is the only region that may turn an error into a definite refusal.
    with _mark_mutex:
        try:
            if transaction is None:
                turn = _current_turn(conn)
                if turn is None and any(
                    _event_kind(conn, candidate.project_id, candidate.chain_id, n) not in (None, 'void')
                    for candidate in list(_attempts.values()) for n in candidate.numbers
                ):
                    raise RecordsFault('authority.reservation-token-required')
                close_transaction(conn)
            else:
                turn = _attempts.get(transaction)
                if (turn is None or not conn.in_transaction
                        or _current_chain(conn, transaction.project_id) != transaction.chain_id):
                    raise RecordsFault('authority.reservation-token-invalid')
                close_transaction(conn, _turn=turn)
            if turn is not None:
                through = _highest(conn, *turn.settlement) if turn.settlement is not None else None
                marks = _runtime_marks()
                mark = _CommitMark(turn.project_id, turn.chain_id, tuple(turn.numbers), 'commit-raised')
                for notice in turn.notices:
                    lifecycle_outbox.append_settlement_row(conn, **notice)
        except Exception as error:
            raise CommitRefused(getattr(error, 'cause', 'authority.commit-refused')) from error
        if turn is None:
            _execute(conn, 'COMMIT')
            return
        try:
            _execute(conn, 'COMMIT')
        except Exception:
            if mark.numbers:
                marks[turn.ordinal] = mark
            raise
        else:
            if mark.numbers:
                mark.outcome = 'committed'
                marks[turn.ordinal] = mark
        finally:
            if transaction is None:
                _transactions.pop(id(conn), None)
            else:
                _attempts.pop(transaction, None)
            turn.notices.clear()
    if turn.settlement is not None:
        try:
            approval_seal.drain(*turn.settlement, through=through)
        except SealUnusable:
            # The renderer reports the folder fault; COMMIT already succeeded.
            pass
    elif mark.numbers:
        approval_seal.committed(mark.project_id, mark.chain_id)


def record(conn, project_id, kind, payload, *, declared_kinds: tuple[str, ...] | None = None,
           custody=None) -> int:
    if not conn.in_transaction:
        raise RecordsFault('authority.transaction-required')
    chain_id = _current_chain(conn, project_id)
    turn = _current_turn(conn, custody)
    first = turn is None or not turn.kinds
    if first:
        kinds = _declaration(kind, declared_kinds)
        if custody is not None:
            turn = turn or _new_turn(conn, project_id, chain_id, custody=custody)
            if turn.ledger_path is None:
                raise RecordsFault('authority.store-reverted')
        void_own_open(conn, project_id, occasion='running', custody=custody)
        turn = _current_turn(conn, custody) or _new_turn(conn, project_id, chain_id)
        turn.kinds = kinds
    else:
        position = len(turn.numbers)
        if (turn.unable or turn.project_id != project_id or turn.chain_id != chain_id
                or declared_kinds is not None or position >= len(turn.kinds)
                or turn.kinds[position] != kind):
            raise RecordsFault('authority.declaration-kind')
        if _missing_number(conn, turn):
            turn.unable = True
            raise RecordsFault('authority.reserved-event-missing')
    if not isinstance(payload, dict):
        raise ValueError('event payload must be an object')
    canonical = jcs_encode(payload)
    subject = payload.get(_SUBJECT_FIELDS[kind], project_id)
    if kind == 'branch-bound' and all(isinstance(payload.get(field), str)
                                     for field in ('branch', 'bundle_id')):
        bundle_id = payload['bundle_id']
        bundle = _fetchone(conn, 'SELECT name FROM bundles WHERE id=? AND project_id=?',
                           (bundle_id, project_id))
        subject = f"{payload['branch']} ({bundle[0] if bundle else bundle_id})"
    if first and custody is not None:
        with _mark_mutex:
            custody.token = turn.token
            _attempts[turn.token] = turn
    try:
        number = approval_seal.reserve(
            project_id, chain_id, kind=kind, subject=subject, payload=canonical,
            transaction=turn.ordinal, declared_kinds=turn.kinds if first else None)
        turn.numbers.append(number)
        _write_event(conn, project_id, chain_id, number, kind, canonical)
    except Exception:
        turn.unable = True
        raise
    return number


def close_transaction(conn, *, _turn=None) -> None:
    turn = _current_turn(conn) if _turn is None else _turn
    if turn is None or turn.rolled_back:
        return
    if turn.unable or _missing_number(conn, turn):
        raise RecordsFault('authority.reserved-event-missing')
    if len(turn.numbers) != len(turn.kinds):
        raise RecordsFault('authority.reservation-owed')


def savepoint_rollback(conn, name: str) -> None:
    if not name or '\x00' in name:
        raise ValueError('invalid savepoint name')
    _execute(conn, 'ROLLBACK TO "' + name.replace('"', '""') + '"')
    turn = _transactions.get(id(conn))
    if turn is not None and not turn.rolled_back and _missing_number(conn, turn):
        turn.unable = True
        raise RecordsFault('authority.savepoint-crossed-reservation')
