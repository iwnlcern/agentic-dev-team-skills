"""Read-only P9 evaluation with one catalogue and one receiving-ledger snapshot."""
from collections import defaultdict
from dataclasses import dataclass
import sqlite3

from relay_engine import api_writer, errors, queries, store_layout
from relay_engine.operator_queue import records


@dataclass(frozen=True)
class Unavailable:
    reason: str


@dataclass(frozen=True)
class P9Result:
    flags: list[queries.Flag]
    incomplete: frozenset[str]


def _catalogue_inputs(conn, project_id):
    if conn.in_transaction:
        raise sqlite3.OperationalError('catalogue transaction already open')
    conn.execute('BEGIN').close()
    try:
        cursor = records.read_cursor(conn, project_id, 'question')
        waiting = defaultdict(set)
        for project, seat in records._rows(conn,
                "SELECT project_id, asking_seat_id FROM queue_items WHERE kind='question' "
                "AND state IN ('pending','applying') AND asking_seat_id IS NOT NULL", ()):
            waiting[project].add(seat)

        by_source = defaultdict(list)
        clipped = set()
        bound = queries.IDLE_FOREIGN_CANDIDATES
        for (seat,) in records._rows(conn,
                "SELECT DISTINCT seat_id FROM xproject_inbox "
                "WHERE receiver_project_id=? AND role='to'", (project_id,)):
            rows = records._rows(conn,
                "SELECT source_project_id, relay_id FROM xproject_inbox "
                "WHERE receiver_project_id=? AND seat_id=? AND role='to' "
                "ORDER BY inbox_seq DESC LIMIT ?", (project_id, seat, bound + 1))
            if len(rows) > bound:
                clipped.add(seat)
            for source, relay in rows[:bound]:
                by_source[source].append((source, relay, seat))
        return cursor, {p: frozenset(seats) for p, seats in waiting.items()}, by_source, frozenset(clipped)
    finally:
        conn.rollback()


def _confirm_sources(project_id, by_source, read_source):
    work = defaultdict(list)
    unavailable = set()
    for source, keys in sorted(by_source.items()):
        try:
            confirmed = read_source(source, lambda conn: queries.confirm_foreign_candidates(
                conn, project_id, keys)).confirmed
        except (sqlite3.Error, records.JobUnavailable, api_writer.WriterUnavailable,
                store_layout.LayoutFault, errors.EngineError, OSError, ValueError):
            # An indeterminate confirmation is not proof that the candidate went stale.
            unavailable.update(seat for _, _, seat in keys)
            continue
        for (_, _, seat), candidate in confirmed.items():
            work[seat].append(candidate)
    return work, frozenset(unavailable)


def p9_flags(catalogue_conn, ledger_conn, project_id: str, now_ms: int, *,
             read_source, **unopened_flags_options) -> P9Result | Unavailable:
    try:
        cursor, foreign_waiting, sources, clipped = _catalogue_inputs(catalogue_conn, project_id)
        if ledger_conn.in_transaction:
            return Unavailable('ledger transaction already open')
    except (sqlite3.Error, records.JobUnavailable) as exc:
        return Unavailable(str(exc))

    work, unavailable = _confirm_sources(project_id, sources, read_source)
    waiting = foreign_waiting.get(project_id, frozenset())
    highwater, anchor = cursor.position, cursor.anchor_id
    ledger_started = False
    try:
        ledger_conn.execute('BEGIN').close()
        ledger_started = True
        if highwater > 0:
            row = queries.operator_questions(ledger_conn, project_id, highwater - 1, 1)
            if not row or row[0].handle != highwater or row[0].relay_id != anchor:
                highwater = 0
        after = highwater
        while True:
            rows = queries.operator_questions(ledger_conn, project_id, after, 100)
            if not rows:
                break
            waiting = waiting | frozenset(row.sender_seat_id for row in rows if row.sender_seat_id is not None)
            after = rows[-1].handle
        result = queries.liveness_flags(ledger_conn, project_id, now_ms,
            operator_waiting=waiting, foreign_waiting=foreign_waiting, foreign_work=work,
            clipped_seats=clipped, unavailable_seats=unavailable, **unopened_flags_options)
        ledger_conn.rollback()
        ledger_started = False
        return P9Result(result.flags, result.incomplete)
    except (sqlite3.Error, records.JobUnavailable) as exc:
        return Unavailable(str(exc))
    finally:
        if ledger_started:
            try:
                ledger_conn.rollback()
            except sqlite3.Error:
                pass
