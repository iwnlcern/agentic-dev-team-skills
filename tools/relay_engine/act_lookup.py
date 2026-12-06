"""Read a host session's ledger rows and decide whether one seat is bound."""
from collections.abc import Callable, Sequence
from contextlib import closing
from dataclasses import dataclass, replace
import os
import sqlite3
import stat
from typing import Literal

from . import approvals, authority, slips, store_layout, strings
from .api_writer import JobOutcome


@dataclass(frozen=True)
class SeatFind:
    form: Literal['no-seat', 'seat', 'not-current', 'unanswerable']
    seat_id: str | None
    seat_address: str | None
    project_id: str | None
    project_name: str | None
    cause: str | None


@dataclass(frozen=True)
class SeatHit:
    seat_id: str
    seat_address: str


@dataclass(frozen=True)
class UnboundHit:
    seat_id: str
    seat_address: str
    cause: str


@dataclass(frozen=True)
class LedgerRows:
    project_id: str
    project_name: str
    binding: tuple[SeatHit, ...]
    unbound: tuple[UnboundHit, ...]
    ended: bool


@dataclass(frozen=True)
class ProbeRefused:
    unread: frozenset[str]


def binding_current(conn: sqlite3.Connection, row: sqlite3.Row) -> str | None:
    if row['ended_at'] is not None:
        return 'ended'
    current = conn.execute(
        'SELECT s.state, t.closed_at'
        ' FROM seat_occupants o JOIN seats s ON s.id = o.seat_id'
        ' JOIN team_instances t ON t.id = s.team_instance_id'
        ' WHERE o.id = ? AND o.seat_id = ? AND o.ended_at IS NULL',
        (row['occupant_id'], row['seat_id']),
    ).fetchone()
    if current is None:
        return 'not-occupant'
    state, closed_at = current
    if state == 'stood-down':
        return 'stood-down'
    if closed_at is not None:
        return 'team-closed'
    return None


def read_ledger(conn: sqlite3.Connection, project_id: str, project_name: str,
                host: str, host_session_id: str) -> LedgerRows:
    cursor = conn.cursor()
    cursor.row_factory = sqlite3.Row
    try:
        rows = cursor.execute(
            'SELECT ss.seat_id, ss.occupant_id, ss.ended_at, t.name, s.role'
            ' FROM seat_sessions ss JOIN seats s ON s.id = ss.seat_id'
            ' JOIN team_instances t ON t.id = s.team_instance_id'
            ' WHERE ss.host = ? AND ss.host_session_id = ? AND ss.ended_at IS NULL',
            (host, host_session_id),
        ).fetchall()
        if not rows:
            # The host-session index is partial. Consult history only on a miss.
            ended = cursor.execute(
                'SELECT 1 FROM seat_sessions'
                ' WHERE host = ? AND host_session_id = ? AND ended_at IS NOT NULL LIMIT 1',
                (host, host_session_id),
            ).fetchone() is not None
            return LedgerRows(project_id, project_name, (), (), ended)
    finally:
        cursor.close()
    binding = []
    unbound = []
    for row in rows:
        address = row['name'] + '.' + row['role']
        cause = binding_current(conn, row)
        if cause is None:
            binding.append(SeatHit(row['seat_id'], address))
        else:
            unbound.append(UnboundHit(row['seat_id'], address, cause))
    return LedgerRows(project_id, project_name, tuple(binding), tuple(unbound), False)


def _not_current(cause: str, project_id: str | None = None) -> SeatFind:
    return SeatFind('not-current', None, None, project_id, None, cause)


def decide(reads: Sequence[LedgerRows], unread: frozenset[str],
           record_seat_id: str | None) -> SeatFind | ProbeRefused:
    count = sum(len(read.binding) + len(read.unbound) for read in reads)
    if count > 1:
        return SeatFind('unanswerable', None, None, None, None, None)
    if count == 1:
        for read in reads:
            if read.binding:
                hit = read.binding[0]
                if record_seat_id is not None and record_seat_id != hit.seat_id:
                    return _not_current('record-other-seat')
                return SeatFind('seat', hit.seat_id, hit.seat_address,
                                read.project_id, read.project_name, None)
            if read.unbound:
                return _not_current(read.unbound[0].cause)
    if any(read.ended for read in reads):
        if unread:
            return _not_current('project-unreadable', min(unread))
        return _not_current('ended')
    if unread:
        return ProbeRefused(unread)
    if record_seat_id is not None:
        return _not_current('record-without-row')
    return SeatFind('no-seat', None, None, None, None, None)


@dataclass(frozen=True)
class RouteMatch:
    checkout_id: str
    project_id: str
    repository_id: str


@dataclass(frozen=True)
class Unavailable:
    code: str
    reason: str
    remedy: str
    outcome: Literal['unavailable'] = 'unavailable'


def match_checkout(catalogue: sqlite3.Connection, common_dir: str) -> RouteMatch | None:
    try:
        directory = os.open(common_dir, os.O_RDONLY | os.O_DIRECTORY)
        try:
            identity = os.fstat(directory)
            marker = os.open('adt-checkout-id', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                             dir_fd=directory)
            try:
                if not stat.S_ISREG(os.fstat(marker).st_mode):
                    return None
                checkout_id = os.read(marker, 38).decode('ascii').removesuffix('\n')
            finally:
                os.close(marker)
        finally:
            os.close(directory)
    except (OSError, UnicodeError, ValueError):
        return None
    for route in store_layout.checkout_routes(catalogue, dev=identity.st_dev, ino=identity.st_ino):
        if route.ended_at is None and route.checkout_id == checkout_id:
            return RouteMatch(route.checkout_id, route.project_id, route.repository_id)
    return None


def _checkout_unregistered() -> slips.Answer:
    return slips.Answer('deny', 'authority.checkout-unregistered',
                        strings.render('error-authority-checkout-unregistered-cause'),
                        'operator', None, None)


def act_answer(found: SeatFind, route: RouteMatch | None, stopped: bool,
               run_job: Callable[[], slips.Answer | Unavailable]) -> slips.Answer | Unavailable:
    if route is None:
        return _checkout_unregistered()
    if found.project_id != route.project_id:
        return slips.Answer('deny', 'authority.cross-project-commit',
                            strings.render('error-authority-cross-project-commit-cause'),
                            'operator', None, None)
    if stopped:
        return slips.project_stopped_answer()
    return run_job()


def _late_job() -> JobOutcome:
    code = 'seat-found-unavailable'
    return JobOutcome(False, Unavailable(code, *slips.unavailable_words(code)))


def _current_cause(conn: sqlite3.Connection, host: str,
                   host_session_id: str, seat_id: str | None) -> str | None:
    with closing(conn.cursor()) as cursor:
        cursor.row_factory = sqlite3.Row
        rows = cursor.execute(
            'SELECT seat_id, occupant_id, ended_at FROM seat_sessions'
            ' WHERE host = ? AND host_session_id = ? AND ended_at IS NULL'
            ' AND seat_id = ? LIMIT 2',
            (host, host_session_id, seat_id),
        ).fetchall()
    if len(rows) > 1:
        raise RuntimeError('multiple open host session rows in one ledger')
    if not rows:
        return 'ended'
    return binding_current(conn, rows[0])


def _rollback_interrupt(conn: sqlite3.Connection, interrupt: BaseException) -> None:
    try:
        if conn.in_transaction:
            conn.rollback()
    except BaseException as cleanup:
        # A callee must preserve the original interrupt. The writer owns
        # cleanup and fencing for a connection still in a transaction.
        interrupt.add_note('callee rollback failed: ' + type(cleanup).__name__)


def _prompt_void(conn: sqlite3.Connection, attempt: approvals.AttemptToken) -> JobOutcome:
    try:
        conn.execute('BEGIN IMMEDIATE').close()
        result = approvals.void_own_open(conn, attempt.project_id, occasion='prompt',
                                         transaction=attempt.ordinal)
        approvals.commit(conn)
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        reason = strings.render('authority-act-outcome-unknown')
    except BaseException as interrupt:
        _rollback_interrupt(conn, interrupt)
        raise
    else:
        reason = (strings.render('authority-act-not-bound-notice') if result == 'already-voided'
                  else strings.render('authority-act-not-bound'))
    return JobOutcome(False, slips.Answer('held', 'authority.check-unavailable',
                                         reason, 'operator', None, None))


@dataclass(frozen=True)
class ActJob:
    files: frozenset[str]
    found: SeatFind
    route: RouteMatch
    effect: slips.Effect
    host: str
    host_session_id: str
    deadline_at_ms: int
    clock_ms: Callable[[], int]
    now_ms: int

    def run(self, conn: sqlite3.Connection) -> JobOutcome:
        if self.clock_ms() > self.deadline_at_ms:
            return _late_job()
        attempt = None
        act_called = False
        try:
            conn.execute('BEGIN IMMEDIATE').close()
            with closing(conn.execute('SELECT 1 FROM repositories WHERE id = ?',
                                      (self.route.repository_id,))) as cursor:
                registered = cursor.fetchone() is not None
            if not registered:
                conn.rollback()
                return JobOutcome(False, _checkout_unregistered())
            cause = _current_cause(conn, self.host, self.host_session_id, self.found.seat_id)
            if cause is not None:
                conn.rollback()
                reason, _ = slips.session_not_current_words(cause, None)
                return JobOutcome(False, slips.Answer('held', 'authority.session-not-current',
                                                     reason, 'operator', None, None))
            effect = replace(self.effect, repository_id=self.route.repository_id)
            act_called = True
            answer = authority.act_entry(conn, self.found.seat_id, effect, self.now_ms)
            attempt = approvals.reserved_attempt(conn)
            late = self.clock_ms() > self.deadline_at_ms
            if late or answer.outcome != 'allow':
                conn.rollback()
            else:
                approvals.commit(conn)
                return JobOutcome(True, answer)
        except Exception:
            if attempt is None and act_called and conn.in_transaction:
                attempt = approvals.reserved_attempt(conn)
            if conn.in_transaction:
                conn.rollback()
            if attempt is None:
                raise
            return _prompt_void(conn, attempt)
        except BaseException as interrupt:
            _rollback_interrupt(conn, interrupt)
            raise
        if attempt is not None:
            return _prompt_void(conn, attempt)
        return _late_job() if late else JobOutcome(False, answer)
