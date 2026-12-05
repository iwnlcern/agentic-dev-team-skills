"""Read a host session's ledger rows and decide whether one seat is bound."""
from collections.abc import Sequence
from dataclasses import dataclass
import sqlite3
from typing import Literal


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
