"""v3 queries and metrics (DD-v3-engine § 7, § 8, § 9, § 11; plan Task 5).

Every check after submit is a query: reads and read state, the bounded
lineage walk, parent candidates, blocking findings, unopened-relay flags,
reference edges both ways, cited-range changes, session and token records,
bundle metrics, loop flags and refusal counts.  Lookups go through the
schema's indexes; no query reads every body.
"""

from contextlib import closing
from dataclasses import dataclass
import json
from types import MappingProxyType
from typing import Mapping
import difflib
import errno
import hashlib
import io
import itertools
import os
from pathlib import Path
import secrets
import stat
import sqlite3
import threading
from typing import Callable, Literal, NamedTuple, Sequence

from relay_engine import addresses
from relay_engine import errors
from relay_engine import fileacl
from relay_engine import held_relays
from relay_engine import refs
from relay_engine import schema
from relay_engine import submit
from relay_engine import strings
from relay_engine.submit import OPERATOR_SEAT_ID, new_uuid7, party_sql

UNOPENED_MS = 900_000  # amendment 4 A4.4 (operator P9): 15 minutes from admission
IDLE_MS = 3_600_000  # 60 minutes without activity while holding open must-act work
IDLE_FOREIGN_CANDIDATES = 64
TOKEN_SOURCES = frozenset({"host-log", "host-reported"})
BLOCKING_STATUSES = ("open", "fixed")


@dataclass(frozen=True)
class RelayRow:
    id: str
    handle: int
    kind: str
    sender_seat_id: str
    parent_id: str | None
    bundle_id: str | None
    created_at: int
    verdict: str | None
    needs: str
    subject: str


@dataclass(frozen=True)
class AddressedRow:
    relay_id: str
    handle: int
    created_at: int
    sender: str
    subject: str
    needs: str
    state: str


@dataclass(frozen=True)
class AddressedPage:
    total: int
    answered: int
    unanswered: int
    imported: int
    truncated: bool
    rows: tuple[AddressedRow, ...]


def addressed_to(conn, project_id: str, seat_id: str, *, limit: int,
                 since_ms: int | None = None,
                 before_handle: int | None = None) -> AddressedPage:
    """List a seat's TO relays and parent-rule answers in one read-only snapshot."""
    if conn.in_transaction:
        raise ValueError("addressed_to needs a connection with no open transaction")
    if type(limit) is not int or not 1 <= limit <= 500:
        raise ValueError("limit must be an int from 1 to 500")
    if since_ms is not None and (type(since_ms) is not int or not 0 <= since_ms < 2**48):
        raise ValueError("since_ms must be None or an int from 0 to 2**48 - 1")
    if before_handle is not None and (type(before_handle) is not int
                                      or not 1 <= before_handle <= 2**63 - 1):
        raise ValueError("before_handle must be None or an int from 1 to 2**63 - 1")
    conn.execute("BEGIN")
    try:
        if conn.execute("SELECT 1 FROM projects WHERE id = ?", (project_id,)).fetchone() is None:
            raise ValueError("the addressed project does not exist")
        if conn.execute("SELECT 1 FROM seats s JOIN team_instances t ON t.id=s.team_instance_id"
                        " WHERE s.id=? AND t.project_id=?", (seat_id, project_id)).fetchone() is None:
            raise ValueError("the addressed seat does not belong to the project")
        selected = (
            "SELECT r.id, r.handle, r.created_at, " + party_sql("r.sender_") +
            " AS sender, r.subject, r.needs, CASE WHEN EXISTS ("
            " SELECT 1 FROM relays child WHERE child.parent_id=r.id"
            " AND child.project_id=r.project_id AND child.sender_seat_id=?)"
            " OR recipient.answered_by IS NOT NULL THEN 'answered'"
            " WHEN r.submission_key IS NULL AND coalesce(r.sender_special, '') != 'system'"
            " THEN 'imported' ELSE 'unanswered' END AS state"
            " FROM recipients recipient JOIN relays r ON r.id=recipient.relay_id"
            " WHERE recipient.role='to' AND recipient.seat_id=? AND r.project_id=?")
        parameters = (seat_id, seat_id, project_id)
        if since_ms is not None:
            selected += " AND r.created_at>=?"
            parameters += (since_ms,)
        if before_handle is not None:
            selected += " AND r.handle<?"
            parameters += (before_handle,)
        total, answered, unanswered, imported = conn.execute(
            "SELECT count(*), coalesce(sum(state='answered'), 0),"
            " coalesce(sum(state='unanswered'), 0), coalesce(sum(state='imported'), 0)"
            " FROM (" + selected + ")", parameters).fetchone()
        rows = tuple(AddressedRow(*row) for row in conn.execute(
            selected + " ORDER BY r.handle DESC LIMIT ?", parameters + (limit,)))
        conn.execute("COMMIT")
        return AddressedPage(total, answered, unanswered, imported, total > len(rows), rows)
    except BaseException:
        if conn.in_transaction:
            try:
                conn.execute("ROLLBACK")
            except BaseException:
                pass  # Keep the original query error, even if cleanup itself fails.
        raise


@dataclass(frozen=True)
class FindingRow:
    id: str
    handle: int
    severity: str
    status: str
    summary: str
    raised_in: str
    raiser_seat_id: str
    fixed_commit: str | None


@dataclass(frozen=True)
class EdgeRow:
    id: str
    from_relay_id: str
    kind: str
    ordinal: int
    target_type: str
    spelling: str
    target_relay_id: str | None
    target_repository_name: str | None
    target_repository_id: str | None
    target_rev: str | None
    target_commit: str | None
    target_path: str | None
    target_line_start: int | None
    target_line_end: int | None
    digest_at_submit: str | None


@dataclass(frozen=True)
class Flag:
    rule: str  # "unopened", or "idle" naming the seat's newest open must-act relay
    relay_id: str
    handle: int
    seat_id: str
    created_at: int
    since_ms: int
    origin_project_id: str


@dataclass(frozen=True)
class LivenessFlags:
    flags: list[Flag]
    incomplete: frozenset[str]


ForeignCandidateKey = tuple[str, str, str]  # source project, relay id, receiving seat

# One feed read confirms at most a full page: DeliveryLimit allows at most 100.
FOREIGN_FEED_CONFIRMS = 100
# The doorbell walk confirms at most this many candidates per seat per tick.
FOREIGN_DOORBELL_CONFIRMS = 16


@dataclass(frozen=True)
class ConfirmedForeignWork:
    source_project_id: str
    relay_id: str
    handle: int
    needs: str
    created_at: int


@dataclass(frozen=True)
class ConfirmResult:
    confirmed: Mapping[ForeignCandidateKey, ConfirmedForeignWork]
    stale: frozenset[ForeignCandidateKey]


@dataclass(frozen=True)
class ForeignOffer:
    relay_id: str
    handle: int
    kind: str
    created_at_ms: int
    sender_address: str | None
    subject: str


@dataclass(frozen=True)
class OfferResult:
    offers: Mapping[ForeignCandidateKey, ForeignOffer]
    opened: frozenset[ForeignCandidateKey]
    dropped: frozenset[ForeignCandidateKey]


@dataclass(frozen=True)
class TokenCounts:
    input: int
    output: int
    cache_read: int
    cache_write: int


@dataclass(frozen=True)
class BundleMetrics:
    bytes_by_kind: dict
    rounds: int
    cited_check_share: float | None


@dataclass(frozen=True)
class ApprovalRow:
    approval_id: str
    request_relay_id: str
    approver_seat_id: str
    note: str
    at_ms: int
    notice_relay_id: str


@dataclass(frozen=True)
class SnapshotRow:
    handle: int
    relay_id: str
    edge_id: str
    artifact: str
    content_sha256: str
    bytes_len: int
    has_bytes: bool
    locked_by: str | None
    locked_at: int | None
    approval_id: str | None


@dataclass(frozen=True)
class RefLine:
    ordinal: int
    spelling: str


@dataclass(frozen=True)
class RaisedFinding:
    handle: int
    severity: str
    status: str
    summary: str
    check: int | None


@dataclass(frozen=True)
class ReadResult:
    body: bytes
    envelope: dict
    meta: dict | None
    unopened: list[tuple[str, int]]
    refs: tuple[RefLine, ...]
    findings: tuple[RaisedFinding, ...]
    repository: str | None


@dataclass(frozen=True)
class ForeignReader:
    project_id: str
    seat_id: str


class ForeignReadRefused(Exception):
    """The relay is not available to this reader."""


@dataclass(frozen=True)
class ForeignReadTarget:
    relay_id: str
    body_sha256: str
    source_project_id: str
    destination_project_id: str
    recipient_seat_id: str
    recipient_role: str


ForeignReleaseCheck = Callable[[sqlite3.Connection, ForeignReadTarget], bool] | None


_RELAY_FIELDS = ("id", "handle", "kind", None, "parent_id", "bundle_id", "created_at", "verdict",
                 "needs", "subject")  # None: the sender, read from its arc


def _relay_columns(alias):
    return ", ".join(party_sql(alias + "sender_") if name is None else alias + name
                     for name in _RELAY_FIELDS)

_FINDING_COLUMNS = ("id, handle, severity, status, summary, raised_in, raiser_seat_id,"
                    " fixed_commit")
_EDGE_COLUMNS = ("id, from_relay_id, kind, ordinal, target_type, spelling, target_relay_id,"
                 " target_repository_name, target_repository_id, target_rev, target_commit, target_path,"
                 " target_line_start, target_line_end, digest_at_submit")

# one row per step up parent_id, from the relay itself, at most ? rows
_LINEAGE_SQL = (
    "WITH RECURSIVE walk(id, depth) AS ("
    " SELECT id, 1 FROM relays WHERE id = ?"
    " UNION ALL SELECT r.parent_id, w.depth + 1 FROM walk w JOIN relays r ON r.id = w.id"
    " WHERE r.parent_id IS NOT NULL AND w.depth < ?)"
    " SELECT " + _relay_columns("r.") +
    " FROM walk w JOIN relays r ON r.id = w.id ORDER BY w.depth")
_BLOCKING_SQL = (
    "SELECT " + _FINDING_COLUMNS + " FROM findings WHERE bundle_id = ? AND severity = 'blocking'"
    " AND status IN ('open', 'fixed') ORDER BY handle")


def read(conn, relay_id, seat_id, at_ms, meta=False, *, foreign_release: ForeignReleaseCheck=None):
    """The body and DD § 7's minimal envelope; meta adds digests, edges, read
    state and git state.  Eligibility and a recipient's first-open commit together.

    Platform authenticates the actor before calling in its serialized writer job;
    foreign_release is trusted owner code reading current evidence, not client proof.
    """
    if conn.in_transaction:
        raise ValueError("read helper needs a clean connection")
    conn.execute("BEGIN IMMEDIATE")
    try:
        result = _read_in_transaction(conn, relay_id, seat_id, at_ms, meta, foreign_release)
        conn.execute("COMMIT")
        return result
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def _read_row(conn, relay_id):
    with closing(conn.execute(
        "SELECT r.handle, r.kind, " + party_sql("r.sender_") + ", r.subject, p.handle, r.verdict, r.needs,"
        " r.created_at, b.body, r.body_sha256, r.meta_sha256, r.git_state_id, r.project_id, r.id,"
        " r.submission_key, r.sender_special, r.parent_id, r.repository_id"
        " FROM relays r JOIN bodies b ON b.relay_id = r.id"
        " LEFT JOIN relays p ON p.id = r.parent_id WHERE r.id = ?", (relay_id,))) as cursor:
        return cursor.fetchone()


def _read_in_transaction(conn, relay_id, seat_id, at_ms, meta, foreign_release):
    row = _read_row(conn, relay_id)
    if row is None:
        raise KeyError(relay_id)
    if seat_id != OPERATOR_SEAT_ID:
        reader = conn.execute("SELECT s.id, t.project_id FROM seats s JOIN team_instances t"
                              " ON t.id = s.team_instance_id WHERE s.id = ?",
                              (seat_id,)).fetchone()
        if reader is None:
            raise ValueError("read needs a project seat or the operator")
        if reader[1] != row[12]:
            recipient = conn.execute("SELECT seat_id, role FROM recipients"
                                     " WHERE relay_id = ? AND seat_id = ?",
                                     (relay_id, reader[0])).fetchone()
            if recipient is None or foreign_release is None:
                raise ValueError("foreign read is not released")
            target = ForeignReadTarget(row[13], row[9], row[12], reader[1],
                                       recipient[0], recipient[1])
            _check_foreign_release(conn, target, foreign_release)
    _note_activity(conn, seat_id, at_ms)
    _mark_opened(conn, relay_id, seat_id, at_ms)
    seats = conn.execute("SELECT " + party_sql() + ", role FROM recipients WHERE relay_id = ?"
                         " ORDER BY rowid",
                         (relay_id,)).fetchall()
    unopened = (unopened_in_lineage(conn, relay_id, seat_id)
                if row[6] == "review" and (seat_id, "to") in seats else [])
    read_state = None
    if meta:
        read_state = conn.execute(
            "SELECT " + party_sql() + ", role, delivered_at, delivered_generation, opened_at, answered_by"
            " FROM recipients"
            " WHERE relay_id = ? ORDER BY rowid", (relay_id,)).fetchall()
    return _project_read_result(conn, row, seats, unopened, meta, read_state)


def _project_read_result(conn, row, seats, unopened, meta, read_state):
    relay_id = row[13]
    envelope = {
        "handle": row[0], "kind": row[1], "sender": row[2],
        "to": [seat for seat, role in seats if role == "to"],
        "cc": [seat for seat, role in seats if role == "cc"],
        "subject": row[3], "parent": row[4], "parent_id": row[16],
        "verdict": row[5], "needs": row[6],
        "created_at": row[7],
        "imported": row[14] is None and row[15] != "system",
    }
    envelope.update(foreign_parent(conn, relay_id))
    ref_lines = ref_lines_for(conn, relay_id)
    raised_findings = tuple(RaisedFinding(*item) for item in conn.execute(
        "SELECT f.handle, f.severity, f.status, f.summary, e.ordinal"
        " FROM findings f LEFT JOIN edges e ON e.id = f.check_edge_id"
        " WHERE f.raised_in = ? ORDER BY f.handle", (relay_id,)))
    extra = None
    if meta:
        extra = {
            "digests": {"body_sha256": row[9], "meta_sha256": row[10]},
            "edges": points_to(conn, relay_id),
            "read_state": [
                {"seat": seat, "role": role, "delivered_at": delivered,
                 "delivered_generation": generation, "opened_at": opened, "answered_by": answered}
                for seat, role, delivered, generation, opened, answered in read_state],
            "git_state": _git_state(conn, row[11]),
        }
    repository = None
    if row[17] is not None:
        repository = conn.execute("SELECT name FROM repositories WHERE id = ?",
                                  (row[17],)).fetchone()[0]
    return ReadResult(bytes(row[8]), envelope, extra, unopened, ref_lines, raised_findings,
                      repository)


def ref_lines_for(conn, relay_id: str) -> tuple[RefLine, ...]:
    """Merge local and foreign REF spellings without visiting the target ledgers."""
    with closing(conn.execute(
        "SELECT ordinal, spelling FROM edges WHERE from_relay_id = ? AND kind = 'ref'"
        " UNION ALL SELECT ordinal, spelling FROM foreign_edges WHERE relay_id = ? AND kind = 'ref'"
        " ORDER BY ordinal", (relay_id, relay_id),
    )) as cursor:
        return tuple(RefLine(*item) for item in cursor)


def foreign_parent(conn, relay_id: str) -> dict:
    with closing(conn.execute(
        "SELECT target_handle, target_relay_id, spelling FROM foreign_edges"
        " WHERE relay_id = ? AND kind = 'parent' AND ordinal = 1", (relay_id,),
    )) as cursor:
        row = cursor.fetchone()
    if row is None:
        return {}
    handle, target_id, spelling = row
    return {"parent": handle, "parent_id": target_id, "parent_project": spelling.partition("@")[2]}


def _foreign_recipient(conn, relay_id, reader, digest):
    with closing(conn.execute(
        "SELECT c.role, d.delivered_at, c.opened_at"
        " FROM xproject_recipients c JOIN xproject_deliveries d"
        " ON d.relay_id = c.relay_id AND d.receiver_project_id = c.receiver_project_id"
        " WHERE c.relay_id = ? AND c.receiver_project_id = ? AND c.seat_id = ?"
        " AND d.body_sha256 = ?", (relay_id, reader.project_id, reader.seat_id, digest),
    )) as cursor:
        return cursor.fetchone()


def foreign_read(turn, relay_id: str, reader: ForeignReader, at_ms: int, *, release,
                 meta: bool = False) -> ReadResult:
    """Release and first-open on P, within the writer's transfer turn."""
    conn = turn.sender
    row = _read_row(conn, relay_id)
    if row is None or row[12] == reader.project_id:
        raise ForeignReadRefused()
    recipient = _foreign_recipient(conn, relay_id, reader, row[9])
    if recipient is None:
        raise ForeignReadRefused()
    role, delivered_at, opened_at = recipient
    target = ForeignReadTarget(relay_id, row[9], row[12], reader.project_id, reader.seat_id, role)
    try:
        _check_foreign_release(conn, target, release, in_turn=True)
    except ValueError:
        raise ForeignReadRefused() from None

    turn.open_sender_writes()
    if held_relays.mark_opened(conn, relay_id, reader.project_id, reader.seat_id, at_ms):
        opened_at = at_ms
    parties = [(reader.seat_id, role)]
    read_state = [(reader.seat_id, role, delivered_at, None, opened_at, None)] if meta else None
    return _project_read_result(conn, row, parties, [], meta, read_state)


def foreign_candidates(conn_catalogue, receiver_project_id: str, seat_id: str, *,
                       limit: int, since_ms: int | None = None,
                       before_seq: int | None = None
                       ) -> tuple[tuple[tuple[int, str, str, int], ...], int | None]:
    """Page through the catalogue projection, without treating it as proof."""
    clauses = ["receiver_project_id = ?", "seat_id = ?"]
    args = [receiver_project_id, seat_id]
    if since_ms is not None:
        clauses.append("delivered_at >= ?")
        args.append(since_ms)
    if before_seq is not None:
        clauses.append("inbox_seq < ?")
        args.append(before_seq)
    args.append(limit + 1)
    with closing(conn_catalogue.execute(
        "SELECT inbox_seq, source_project_id, relay_id, delivered_at FROM xproject_inbox"
        " WHERE " + " AND ".join(clauses) + " ORDER BY inbox_seq DESC LIMIT ?", args,
    )) as cursor:
        rows = cursor.fetchall()
    examined = tuple(rows[:limit])
    return examined, examined[-1][0] if len(rows) > limit else None


def foreign_rows(conn_p, receiver_project_id: str, seat_id: str, relay_ids, *,
                 release) -> tuple[AddressedRow, ...]:
    """Confirm the page candidates against a single source read snapshot."""
    conn = submit.local_guarded(conn_p)
    reader = ForeignReader(receiver_project_id, seat_id)
    rows = []
    for relay_id in relay_ids:
        with closing(conn.execute(
            "SELECT r.project_id, r.body_sha256, r.handle, r.created_at, "
            + party_sql("r.sender_") + ", r.subject, r.needs"
            " FROM relays r WHERE r.id = ?", (relay_id,),
        )) as cursor:
            row = cursor.fetchone()
        if row is None or row[0] == receiver_project_id:
            continue
        project_id, digest, handle, created_at, sender, subject, needs = row
        recipient = _foreign_recipient(conn, relay_id, reader, digest)
        if recipient is None:
            continue
        target = ForeignReadTarget(relay_id, digest, project_id, receiver_project_id, seat_id,
                                   recipient[0])
        try:
            _check_foreign_release(conn, target, release, in_turn=True)
        except ValueError:
            continue
        rows.append(AddressedRow(relay_id, handle, created_at, sender, subject, needs, "unanswered"))
    return tuple(rows)


def confirm_foreign_candidates(conn_p, receiver_project_id: str,
                               candidates: Sequence[ForeignCandidateKey]) -> ConfirmResult:
    """Confirm source-scoped TO keys in one read snapshot; absence is not outage.

    The caller bounds the candidates and owns the read source. Neither errors
    from that reader nor an indeterminate release verdict mean stale.
    """
    from relay_engine import xproject

    conn = submit._guarded(conn_p)
    snapshot_owned = not conn.in_transaction
    if snapshot_owned:
        conn.execute("BEGIN").close()
    denied = False

    def authorize(action, _arg1, _arg2, _database, _trigger):
        nonlocal denied
        if action in {sqlite3.SQLITE_READ, sqlite3.SQLITE_SELECT, sqlite3.SQLITE_FUNCTION,
                      sqlite3.SQLITE_RECURSIVE}:
            return sqlite3.SQLITE_OK
        denied = True
        return sqlite3.SQLITE_DENY

    confirmed = {}
    stale = set()
    try:
        with conn.guard(authorize):
            for key in candidates:
                if key in confirmed or key in stale:
                    continue
                source, relay_id, seat = key
                if source == receiver_project_id:
                    stale.add(key)
                    continue
                with closing(conn.execute(
                    "SELECT handle, needs, created_at, body_sha256 FROM relays"
                    " WHERE id = ? AND project_id = ?", (relay_id, source),
                )) as cursor:
                    row = cursor.fetchone()
                if row is None:
                    stale.add(key)
                    continue
                handle, needs, created, digest = row
                reader = ForeignReader(receiver_project_id, seat)
                recipient = _foreign_recipient(conn, relay_id, reader, digest)
                if recipient is None or recipient[0] != "to":
                    stale.add(key)
                    continue
                target = ForeignReadTarget(relay_id, digest, source, receiver_project_id, seat, "to")
                released = xproject.release(conn, target)
                if denied or not conn.in_transaction or (released is not True and released is not False):
                    raise ValueError("foreign release did not yield a definite answer")
                if released is False:
                    stale.add(key)
                else:
                    confirmed[key] = ConfirmedForeignWork(source, relay_id, handle, needs, created)
    finally:
        if snapshot_owned and conn.in_transaction:
            conn.execute("ROLLBACK").close()
    return ConfirmResult(MappingProxyType(confirmed), frozenset(stale))


def confirm_foreign_offers(conn_p, receiver_project_id: str,
                           candidates: Sequence[ForeignCandidateKey], *, release) -> OfferResult:
    """Sort source-scoped TO keys into offer, opened or dropped in one read snapshot.

    Each key needs the relay in P, a TO recipient row for the seat in Q with a
    delivery of the same body digest, and a release answer of True. A key that
    passes with opened_at set is opened. Any other key is dropped, an unclear
    release answer included. SQLite errors from the source read propagate.
    """
    conn = submit._guarded(conn_p)
    snapshot_owned = not conn.in_transaction
    if snapshot_owned:
        conn.execute("BEGIN").close()
    denied = False

    def authorize(action, _arg1, _arg2, _database, _trigger):
        nonlocal denied
        if action in {sqlite3.SQLITE_READ, sqlite3.SQLITE_SELECT, sqlite3.SQLITE_FUNCTION,
                      sqlite3.SQLITE_RECURSIVE}:
            return sqlite3.SQLITE_OK
        denied = True
        return sqlite3.SQLITE_DENY

    offers = {}
    opened = set()
    dropped = set()
    try:
        with conn.guard(authorize):
            for key in candidates:
                if key in offers or key in opened or key in dropped:
                    continue
                source, relay_id, seat = key
                if source == receiver_project_id:
                    dropped.add(key)
                    continue
                with closing(conn.execute(
                    "SELECT r.handle, r.kind, r.created_at, r.subject, r.body_sha256,"
                    " ti.name, r.sender_role, ti.closed_at, r.sender_special"
                    " FROM relays r LEFT JOIN team_instances ti ON ti.id = r.team_instance_id"
                    " WHERE r.id = ? AND r.project_id = ?", (relay_id, source),
                )) as cursor:
                    row = cursor.fetchone()
                if row is None:
                    dropped.add(key)
                    continue
                handle, kind, created, subject, digest, name, role, closed_at, special = row
                recipient = _foreign_recipient(conn, relay_id, ForeignReader(receiver_project_id, seat),
                                               digest)
                if recipient is None or recipient[0] != "to":
                    dropped.add(key)
                    continue
                target = ForeignReadTarget(relay_id, digest, source, receiver_project_id, seat, "to")
                denied = False
                try:
                    released = release(conn, target)
                except sqlite3.Error:
                    if not denied:
                        raise
                    released = None
                except Exception:
                    released = None
                if denied or not conn.in_transaction or released is not True:
                    dropped.add(key)
                    continue
                if recipient[2] is not None:
                    opened.add(key)
                    continue
                address = special
                if address is None and name is not None and role is not None and closed_at is None:
                    address = addresses.render(addresses.Address(team=name, role=role))
                offers[key] = ForeignOffer(relay_id, handle, kind, created, address, subject)
    finally:
        if snapshot_owned and conn.in_transaction:
            conn.execute("ROLLBACK").close()
    return OfferResult(MappingProxyType(offers), frozenset(opened), frozenset(dropped))


def foreign_reply_targets(conn_q, seat_id: str) -> frozenset[tuple[str, str]]:
    with closing(conn_q.execute(
        "SELECT e.source_project_id, e.target_relay_id FROM foreign_edges e"
        " JOIN relays r ON r.id = e.relay_id"
        " WHERE r.sender_seat_id = ? AND e.kind IN ('parent', 'answers')", (seat_id,),
    )) as cursor:
        return frozenset(cursor)


def _check_foreign_release(conn, target, foreign_release, *, in_turn=False):
    """Run the release check in a read-only Engine guard."""
    allowed = {sqlite3.SQLITE_READ, sqlite3.SQLITE_SELECT, sqlite3.SQLITE_FUNCTION,
               sqlite3.SQLITE_RECURSIVE}
    denied = False

    def authorize(action, arg1, arg2, database, trigger):
        nonlocal denied
        if action in allowed:
            return sqlite3.SQLITE_OK
        denied = True
        return sqlite3.SQLITE_DENY

    guarded = conn if in_turn else submit.local_guarded(conn)
    with guarded.guard(authorize):
        try:
            released = foreign_release(conn, target)
        except Exception as error:
            if in_turn and isinstance(error, sqlite3.Error):
                raise
            raise ValueError("foreign read is not released") from None
        if denied or not guarded.in_transaction or released is not True:
            raise ValueError("foreign read is not released")


def _git_state(conn, state_id):
    if state_id is None:
        return None
    names = ("repository_id", "head_commit", "branch", "dirty_paths", "porcelain_sha256",
             "measured_at")
    row = conn.execute("SELECT %s FROM git_states WHERE id = ?" % ", ".join(names),
                       (state_id,)).fetchone()
    return dict(zip(names, row))


def lineage(conn, relay_id, max_depth=256):
    return [RelayRow(*row) for row in conn.execute(_LINEAGE_SQL, (relay_id, max_depth))]


def parent_candidates(conn, seat_id, bundle_id=None, kind=None, *, project_id=None):
    """Handles of the relays this seat may name as PARENT (DD E-OP2), in one
    project; the operator's queue spans projects, so it names one (PR-3 R4)."""
    if seat_id == OPERATOR_SEAT_ID and project_id is None:
        raise ValueError("the operator's candidates need a project_id: handles repeat across"
                         " projects")
    sql = ("SELECT handle FROM relays WHERE (" + party_sql("sender_") + " = ? OR id IN"
           " (SELECT relay_id FROM recipients WHERE " + party_sql() + " = ?))")
    params = [seat_id, seat_id]
    if project_id is not None:
        sql += " AND project_id = ?"
        params.append(project_id)
    if bundle_id is not None:
        sql += " AND bundle_id = ?"
        params.append(bundle_id)
    if kind is not None:
        sql += " AND kind = ?"
        params.append(kind)
    return [handle for (handle,) in conn.execute(sql + " ORDER BY created_at", params)]


def blocking_findings(conn, bundle_id):
    return [FindingRow(*row) for row in conn.execute(_BLOCKING_SQL, (bundle_id,))]


def unopened_in_lineage(conn, relay_id, seat_id) -> list[tuple[str, int]]:
    """Ids and handles of the other relays up this relay's lineage that were
    addressed to the seat (TO or CC) and that it has not opened."""
    walk = [row.id for row in lineage(conn, relay_id)[1:]]
    if not walk:
        return []
    marks = ",".join("?" * len(walk))
    rows = dict(conn.execute(
        "SELECT r.id, r.handle FROM relays r JOIN recipients c ON c.relay_id = r.id"
        " WHERE " + party_sql("c.") + " = ? AND c.opened_at IS NULL AND r.id IN (%s)" % marks,
        [seat_id, *walk]).fetchall())
    return [(rid, rows[rid]) for rid in reversed(walk) if rid in rows]


def mark_delivered_step(conn, relay_id: str, seat_id: str, generation: int,
                        at_ms: int) -> Literal["first", "reoffer", "repeat", "stale"]:
    """Record this generation in the caller's write transaction, preserving first delivery."""
    if not conn.in_transaction:
        raise ValueError("delivery step needs an open write transaction")
    target = "relay_id = :relay AND " + party_sql() + " = :seat AND role = 'to'"
    params = {"relay": relay_id, "seat": seat_id, "gen": generation, "at": at_ms}
    row = conn.execute("SELECT delivered_at, delivered_generation FROM recipients WHERE " + target,
                       params).fetchone()
    if row is None:
        raise ValueError("no TO row for the seat on this relay")
    delivered_at, previous = row
    if previous is not None and previous >= generation:
        return "repeat" if previous == generation else "stale"
    conn.execute("UPDATE recipients SET delivered_at = coalesce(delivered_at, :at),"
                 " delivered_generation = :gen WHERE " + target
                 + " AND (delivered_generation IS NULL OR delivered_generation < :gen)", params)
    return "first" if delivered_at is None else "reoffer"


def mark_foreign_delivered_step(conn_q, relay_id: str, source_project_id: str, seat_id: str,
                                generation: int, at_ms: int
                                ) -> Literal["first", "reoffer", "repeat", "stale"]:
    """Record a foreign arrival's acknowledgement in Q's open write transaction.

    The words follow mark_delivered_step: the first delivered_at stays, and
    delivered_generation only rises. opened_seen_at is left as it is.
    """
    if not conn_q.in_transaction:
        raise ValueError("delivery step needs an open write transaction")
    params = {"relay": relay_id, "source": source_project_id, "seat": seat_id,
              "gen": generation, "at": at_ms}
    with closing(conn_q.execute(
        "SELECT delivered_at, delivered_generation FROM foreign_deliveries"
        " WHERE relay_id = :relay AND seat_id = :seat", params,
    )) as cursor:
        row = cursor.fetchone()
    if row is None:
        conn_q.execute(
            "INSERT INTO foreign_deliveries (relay_id, source_project_id, seat_id, delivered_at,"
            " delivered_generation, opened_seen_at) VALUES (:relay, :source, :seat, :at, :gen, NULL)",
            params).close()
        return "first"
    delivered_at, previous = row
    if previous is not None and previous >= generation:
        return "repeat" if previous == generation else "stale"
    conn_q.execute(
        "UPDATE foreign_deliveries SET delivered_at = coalesce(delivered_at, :at),"
        " delivered_generation = :gen WHERE relay_id = :relay AND seat_id = :seat"
        " AND (delivered_generation IS NULL OR delivered_generation < :gen)", params).close()
    return "first" if delivered_at is None else "reoffer"


def mark_foreign_opened_step(conn_q, relay_id: str, source_project_id: str, seat_id: str,
                             at_ms: int) -> bool:
    """Record once, in Q's open write transaction, that the seat opened a foreign relay.

    The delivered fields are left as they are. Return True when this call set it.
    """
    if not conn_q.in_transaction:
        raise ValueError("delivery step needs an open write transaction")
    params = {"relay": relay_id, "source": source_project_id, "seat": seat_id, "at": at_ms}
    with closing(conn_q.execute(
        "SELECT opened_seen_at FROM foreign_deliveries WHERE relay_id = :relay AND seat_id = :seat",
        params,
    )) as cursor:
        row = cursor.fetchone()
    if row is None:
        conn_q.execute(
            "INSERT INTO foreign_deliveries (relay_id, source_project_id, seat_id, delivered_at,"
            " delivered_generation, opened_seen_at) VALUES (:relay, :source, :seat, NULL, NULL, :at)",
            params).close()
        return True
    if row[0] is not None:
        return False
    conn_q.execute(
        "UPDATE foreign_deliveries SET opened_seen_at = :at"
        " WHERE relay_id = :relay AND seat_id = :seat AND opened_seen_at IS NULL", params).close()
    return True


def foreign_settlement(conn_q, seat_id: str, generation: int
                       ) -> tuple[frozenset[str], frozenset[str]]:
    """Return the seat's settled foreign relay ids and its known unsettled ids (reoffers)."""
    settled, known = set(), set()
    with closing(conn_q.execute(
        "SELECT relay_id, opened_seen_at IS NOT NULL OR delivered_generation >= ?"
        " FROM foreign_deliveries WHERE seat_id = ?", (generation, seat_id),
    )) as cursor:
        for relay_id, is_settled in cursor:
            (settled if is_settled else known).add(relay_id)
    return frozenset(settled), frozenset(known)


def foreign_inbox_scan(conn_catalogue, receiver_project_id: str, seat_id: str, *,
                       skip: frozenset[str], want: int) -> tuple[tuple[str, str], ...]:
    """Read the seat's TO rows oldest first in one snapshot, skipping ids in skip, until want are found.

    The rows are candidates only, one per relay id. Each settled row costs one catalogue row.
    """
    found = []
    seen = set(skip)
    after = 0
    own_snapshot = not conn_catalogue.in_transaction
    if own_snapshot:
        conn_catalogue.execute("BEGIN").close()
    try:
        while len(found) < want:
            with closing(conn_catalogue.execute(
                "SELECT inbox_seq, source_project_id, relay_id FROM xproject_inbox"
                " WHERE receiver_project_id = ? AND seat_id = ? AND role = 'to' AND inbox_seq > ?"
                " ORDER BY inbox_seq LIMIT ?",
                (receiver_project_id, seat_id, after, FOREIGN_FEED_CONFIRMS),
            )) as cursor:
                rows = cursor.fetchall()
            for seq, source, relay_id in rows:
                after = seq
                if relay_id not in seen:
                    seen.add(relay_id)
                    found.append((source, relay_id))
                    if len(found) == want:
                        break
            if len(rows) < FOREIGN_FEED_CONFIRMS:
                break
    finally:
        if own_snapshot and conn_catalogue.in_transaction:
            conn_catalogue.execute("ROLLBACK").close()
    return tuple(found)


def mark_delivered(conn, relay_id, seat_id, generation, at_ms):
    """Commit the delivery step, as the standalone delivery path used to."""
    own_transaction = not conn.in_transaction
    if own_transaction:
        conn.execute("BEGIN IMMEDIATE")
    try:
        mark_delivered_step(conn, relay_id, seat_id, generation, at_ms)
        conn.commit()
    except BaseException:
        if own_transaction and conn.in_transaction:
            conn.rollback()
        raise


def mark_opened(conn, relay_id, seat_id, at_ms):
    _mark_opened(conn, relay_id, seat_id, at_ms)
    conn.commit()


def _mark_opened(conn, relay_id, seat_id, at_ms):
    conn.execute("UPDATE recipients SET opened_at = ? WHERE relay_id = ? AND " + party_sql()
                 + " = ? AND opened_at IS NULL", (at_ms, relay_id, seat_id))


def note_activity(conn, seat_id, at_ms):
    """A seat's latest engine request; a special (the operator) is not a seat and records none."""
    if seat_id in schema.SPECIALS:
        return
    _note_activity(conn, seat_id, at_ms)
    conn.commit()


def note_foreign_activity(conn_q, seat_id: str, at_ms: int) -> None:
    """Record activity in the caller's separate Q writer transaction."""
    _note_activity(conn_q, seat_id, at_ms)


def _note_activity(conn, seat_id, at_ms):
    if seat_id in schema.SPECIALS:
        return
    conn.execute("INSERT INTO seat_activity (seat_id, last_request_at) VALUES (?, ?)"
                 " ON CONFLICT (seat_id) DO UPDATE SET last_request_at ="
                 " max(last_request_at, excluded.last_request_at)", (seat_id, at_ms))


def serving_orchestrators(conn, project_id) -> tuple[str, ...]:
    """Seat ids of orchestrator-planners serving this project."""
    with closing(conn.execute(
        "SELECT s.id FROM seats s JOIN team_instances t ON t.id = s.team_instance_id"
        " WHERE t.project_id = ? AND t.closed_at IS NULL AND s.state != 'stood-down'"
        " AND s.role = 'orchestrator-planner' ORDER BY s.id", (project_id,),
    )) as cursor:
        return tuple(seat for seat, in cursor)


def open_liveness_notices(conn, project_id) -> tuple[tuple[str, str | None, str | None], ...]:
    """Return (condition key, local seat id, foreign address) for open rows of P."""
    with closing(conn.execute(
        "SELECT condition_key, seat_id, foreign_address FROM liveness_notices"
        " WHERE project_id = ? AND cleared_at IS NULL ORDER BY condition_key", (project_id,),
    )) as cursor:
        return tuple(tuple(row) for row in cursor)


def _local_liveness_inputs(conn, project_id, unopened_cutoff, operator_waiting):
    if operator_waiting is not None and not isinstance(operator_waiting, frozenset):
        raise ValueError("operator_waiting is a frozenset or None")
    # Both rules start from the open TO rows (recipients_open, a partial index),
    # so their cost follows open work, not the project's history (PR-3 R2);
    # CROSS JOIN keeps that join order.  A QUESTION exempts its own project (R12).
    exempt = ("NOT EXISTS (SELECT 1 FROM relays q JOIN recipients o ON o.relay_id = q.id"
              " WHERE q.sender_seat_id = c.seat_id AND q.kind = 'QUESTION'"
              " AND q.project_id = r.project_id AND o.role = 'to'"
              " AND o.answered_by IS NULL) AND c.special IS NULL")
    if operator_waiting is not None:
        exempt = "c.special IS NULL"
    flags = [Flag("unopened", *row) for row in conn.execute(
        "SELECT r.id, r.handle, " + party_sql("c.") + ", r.created_at, r.created_at, r.project_id"
        " FROM recipients c"
        " CROSS JOIN relays r ON r.id = c.relay_id"
        " WHERE r.project_id = ? AND c.role = 'to' AND r.needs != 'none'"
        " AND c.opened_at IS NULL AND c.answered_by IS NULL AND r.created_at <= ? AND "
        + exempt, (project_id, unopened_cutoff))]
    newest = {}  # seat -> (created_at, handle, relay id, origin, activity)
    for relay_id, handle, seat_id, created, active in conn.execute(
            "SELECT r.id, r.handle, " + party_sql("c.") + ", r.created_at, a.last_request_at"
            " FROM recipients c"
            " CROSS JOIN relays r ON r.id = c.relay_id"
            " LEFT JOIN seat_activity a ON a.seat_id = c.seat_id"
            " WHERE r.project_id = ? AND c.role = 'to' AND r.needs IN ('act', 'answer')"
            " AND c.answered_by IS NULL AND " + exempt, (project_id,)):
        work = created, handle, relay_id, project_id, active
        newest[seat_id] = max(newest.get(seat_id, work), work)
    if operator_waiting is not None:
        flags = [flag for flag in flags if flag.seat_id not in operator_waiting]
        newest = {seat: work for seat, work in newest.items() if seat not in operator_waiting}
    return flags, newest


def _foreign_unopened_flags(conn, project_id, cutoff, foreign_waiting):
    with closing(conn.execute(
        "SELECT r.id, r.handle, c.address, r.created_at, c.receiver_project_id, c.seat_id"
        " FROM xproject_recipients c CROSS JOIN relays r ON r.id = c.relay_id"
        " CROSS JOIN xproject_transfers t ON t.relay_id = c.relay_id"
        " AND t.receiver_project_id = c.receiver_project_id"
        " WHERE t.state IN ('held', 'allowed', 'delivered')"
        " AND r.project_id = ? AND c.role = 'to' AND c.opened_at IS NULL"
        " AND r.needs != 'none' AND r.created_at <= ?", (project_id, cutoff),
    )) as cursor:
        return [Flag("unopened", relay, handle, address, created, created, project_id)
                for relay, handle, address, created, receiver, seat in cursor
                if seat not in foreign_waiting.get(receiver, ())]


def unopened_flags(conn, project_id, now_ms, unopened_ms=UNOPENED_MS, idle_ms=IDLE_MS,
                   *, operator_waiting: frozenset[str] | None = None,
                   foreign_waiting: Mapping[str, frozenset[str]] | None = None):
    """P9 liveness flags for the orchestrator (amendment 4 A4.4): a TO addressee
    of a relay with NEEDS other than none that has not opened it unopened_ms
    after admission, delivered or not and active or not ("unopened"); and a
    seat holding open must-act work (act or answer, unanswered) with no
    activity for idle_ms, counted from the later of its last activity and the
    admission of its newest open must-act relay ("idle", naming that relay).
    A seat with an unanswered QUESTION to the operator is never flagged; CC
    and the specials, which are not seats, never flag. Pass the receiving
    projects' question snapshot (possibly empty) to include foreign TO rows
    for held, allowed and delivered transfers. Omitting it preserves the
    local-only result."""
    return liveness_flags(conn, project_id, now_ms, unopened_ms, idle_ms,
                          operator_waiting=operator_waiting, foreign_waiting=foreign_waiting).flags


def liveness_flags(conn, project_id, now_ms, unopened_ms=UNOPENED_MS, idle_ms=IDLE_MS,
                   *, operator_waiting: frozenset[str] | None = None,
                   foreign_waiting: Mapping[str, frozenset[str]] | None = None,
                   foreign_work: Mapping[str, Sequence[ConfirmedForeignWork]] | None = None,
                   clipped_seats: frozenset[str] = frozenset(),
                   unavailable_seats: frozenset[str] = frozenset()) -> LivenessFlags:
    """Evaluate local and confirmed foreign work, and identify incomplete idle reads.

    A clipped seat is complete when waiting for the operator or known to
    be recent. Unavailable seats always remain incomplete.
    """
    unopened_cutoff, idle_cutoff = now_ms - unopened_ms, now_ms - idle_ms
    flags, newest = _local_liveness_inputs(conn, project_id, unopened_cutoff, operator_waiting)
    if foreign_waiting is not None:
        flags += _foreign_unopened_flags(conn, project_id, unopened_cutoff, foreign_waiting)

    def is_waiting(seat):
        if operator_waiting is not None:
            return seat in operator_waiting
        return _awaiting_local_operator(conn, project_id, seat)

    for seat, candidates in (foreign_work or {}).items():
        if seat in unavailable_seats or is_waiting(seat):
            continue
        replies = foreign_reply_targets(conn, seat)
        eligible = [(work.created_at, work.handle, work.relay_id, work.source_project_id)
                    for work in candidates if work.needs in ("act", "answer")
                    and (work.source_project_id, work.relay_id) not in replies]
        if eligible:
            latest = max(eligible)
            if seat not in newest or latest > newest[seat][:4]:
                activity = newest[seat][4] if seat in newest else _last_activity(conn, seat)
                newest[seat] = (*latest, activity)

    incomplete = set(unavailable_seats)
    for seat in clipped_seats - incomplete:
        if is_waiting(seat):
            continue
        work = newest.get(seat)
        activity = work[4] if work else _last_activity(conn, seat)
        if not ((work is not None and work[0] > idle_cutoff)
                or (activity is not None and activity > idle_cutoff)):
            incomplete.add(seat)

    for seat, (created, handle, relay, origin, activity) in newest.items():
        if seat in incomplete or seat in clipped_seats:
            continue
        since = max(created, activity or 0)
        if since <= idle_cutoff:
            flags.append(Flag("idle", relay, handle, seat, created, since, origin))
    return LivenessFlags(sorted(flags, key=lambda f: (f.created_at, f.seat_id, f.rule)),
                         frozenset(incomplete))


def _awaiting_local_operator(conn, project_id, seat):
    with closing(conn.execute(
        "SELECT 1 FROM relays q JOIN recipients o ON o.relay_id = q.id"
        " WHERE q.sender_seat_id = ? AND q.project_id = ? AND q.kind = 'QUESTION'"
        " AND o.role = 'to' AND o.answered_by IS NULL LIMIT 1", (seat, project_id),
    )) as cursor:
        return cursor.fetchone() is not None


def _last_activity(conn, seat):
    with closing(conn.execute("SELECT last_request_at FROM seat_activity WHERE seat_id = ?", (seat,))) as cursor:
        row = cursor.fetchone()
    return row[0] if row is not None else None


def points_to(conn, relay_id):
    return [EdgeRow(*row) for row in conn.execute(
        "SELECT " + _EDGE_COLUMNS + " FROM edges WHERE from_relay_id = ?"
        " ORDER BY kind, ordinal", (relay_id,))]


def pointed_from(conn, target, project_id=None):
    """Edges that point at a target, given as a parsed reference.  A Git
    target's repository name maps to J3's repository id (within project_id
    when given), so a rename keeps matching."""
    if target.kind == "relay":
        handle, _, project = target.relay.partition("@")
        if handle.startswith("#") and not project:
            raise ValueError("a bare #<n> names no project; give #<n>@<project> or the id")
        if handle.startswith("#"):
            named = conn.execute("SELECT id FROM projects WHERE name = ?", (project,)).fetchone()
            if named is None:
                return []
            row = conn.execute("SELECT id FROM relays WHERE project_id = ? AND handle = ?",
                               (named[0], int(handle[1:]))).fetchone()
            relay_id = None if row is None else row[0]
        else:
            relay_id = handle
        sql, params = "target_relay_id = ?", [relay_id]
    elif target.kind == "git":
        named = "SELECT id FROM repositories WHERE name = ?"
        params = [target.repo]
        if project_id is not None:
            named += " AND project_id = ?"
            params.append(project_id)
        sql = "target_repository_id IN (" + named + ") AND target_path = ?"
        params.append(target.path)
        if target.line_start is not None:
            sql += (" AND (target_line_start IS NULL OR"
                    " (target_line_start <= ? AND target_line_end >= ?))")
            params += [target.line_end, target.line_start]
    else:
        path = target.path
        if path.startswith("~/"):
            from relay_engine import submit
            path = str(Path(submit._home(), path[2:]))
        sql, params = "target_type = 'path' AND target_path = ?", [path]
    return [EdgeRow(*row) for row in conn.execute(
        "SELECT " + _EDGE_COLUMNS + " FROM edges WHERE " + sql +
        " ORDER BY from_relay_id, ordinal", params)]


def cited_range_changed(conn, edge_id, commit, checkout):
    """Whether a Git edge's cited lines differ at commit from the commit it
    cited (the whole file when it cites no range); a file gone or too short
    for the range has changed."""
    row = conn.execute(
        "SELECT target_type, target_repository_name, target_path, target_line_start,"
        " target_line_end, digest_at_submit FROM edges WHERE id = ?", (edge_id,)).fetchone()
    if row is None or row[0] != "git":
        raise ValueError("cited_range_changed takes a Git edge")
    _, repo, path, start, end, cited_blob = row
    spec = refs.RefSpec("git", "%s@%s:%s" % (repo, commit, path), None, repo, commit, path,
                        None, None)
    try:
        now_blob = refs.resolve_git(checkout, spec).blob_sha
    except errors.EngineError as error:
        if error.code in ("E-REF-UNRESOLVED", "E-REF-RANGE"):
            return True
        raise
    if now_blob == cited_blob:
        return False
    if start is None:
        return True
    before = refs.read_blob(checkout, cited_blob).split(b"\n")
    after = refs.read_blob(checkout, now_blob).split(b"\n")
    return _range_touched(before, after, start - 1, end)


def _range_touched(before, after, low, high):
    """Whether the diff from before to after changes lines [low, high) of
    before: a hunk that replaces or removes one of them, or inserts between
    two of them.  The range maps through hunks elsewhere, so a line inserted
    above it moves it but does not change it (PR-3 fold R5)."""
    matcher = difflib.SequenceMatcher(None, before, after, autojunk=False)
    for tag, i1, i2, _, _ in matcher.get_opcodes():
        if tag == "equal":
            continue
        if i1 == i2:  # a pure insertion before line i1
            if low < i1 < high:
                return True
        elif i1 < high and i2 > low:
            return True
    return False


def record_token_counts(conn, seat_id, bundle_id, source, counts, *, at_ms):
    """at_ms is the caller's clock, as every other write here takes it (PR-3 R13)."""
    if source not in TOKEN_SOURCES:
        raise ValueError("token source must be one of %s" % ", ".join(sorted(TOKEN_SOURCES)))
    conn.execute(
        "INSERT INTO token_counts (seat_id, bundle_id, source, input, output, cache_read,"
        " cache_write, copied_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (seat_id, bundle_id, source, counts.input, counts.output, counts.cache_read,
         counts.cache_write, at_ms))
    conn.commit()


_STEP_SAVEPOINT_LOCK = threading.Lock()
_STEP_SAVEPOINT_NUMBERS = itertools.count(1)


def record_session_step(conn, session_id: str, host: str, seat_id: str, start_ms: int) -> str:
    """Record a session inside the caller's open transaction, without ending it.

    The closing UPDATE takes the write lock before reading the occupant, even
    in a deferred transaction. It never begins, commits or rolls back the
    caller's transaction, and it cannot run inside an admission hook, whose
    authorizer denies SAVEPOINT. Its savepoint is named engine_step_<n>, with
    n unique in the process; a caller creates no savepoint whose name begins
    engine_.

    A ValueError this step raises means it wrote nothing, and the caller may
    continue its transaction, including committing it. After any other
    exception the caller does not know what the step wrote: it rolls back the
    transaction if one is still open and never commits it. The step rolls
    back its own writes when its body raises, but a caller must not rely on
    that. A ValueError that the caller's own signal handlers, finalizers or
    other asynchronously run code raise during the step counts as any other
    exception. Roll back the transaction on any exception the caller does not
    know the step's cleanup handled; a ValueError the step itself raised alone
    guarantees the step wrote nothing.
    """
    if host not in schema.HOSTS:
        raise ValueError("unknown host %r" % (host,))
    if not conn.in_transaction:
        raise ValueError("session step needs an open transaction")
    with _STEP_SAVEPOINT_LOCK:
        n = next(_STEP_SAVEPOINT_NUMBERS)
    name = "engine_step_%d" % n
    conn.execute("SAVEPOINT " + name)
    try:
        conn.execute("UPDATE seat_sessions SET ended_at = ? WHERE seat_id = ? AND ended_at IS NULL",
                     (start_ms, seat_id))
        occupant = conn.execute("SELECT id FROM seat_occupants WHERE seat_id = ? AND ended_at IS NULL",
                                (seat_id,)).fetchone()
        if occupant is None:
            raise ValueError("seat %s has no open occupant" % seat_id)
        generation = conn.execute("SELECT coalesce(max(generation), 0) + 1 FROM seat_sessions"
                                  " WHERE seat_id = ?", (seat_id,)).fetchone()[0]
        internal_id = new_uuid7(start_ms)
        conn.execute(
            "INSERT INTO seat_sessions (id, seat_id, occupant_id, host, host_session_id,"
            " generation, signed_in_at, last_seen_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (internal_id, seat_id, occupant[0], host, session_id, generation, start_ms,
             start_ms))
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK TO " + name)
            conn.execute("RELEASE " + name)
        raise
    try:
        conn.execute("RELEASE " + name)
    except sqlite3.Error:
        if conn.in_transaction:
            conn.execute("ROLLBACK TO " + name)
            conn.execute("RELEASE " + name)
        raise
    return internal_id


def end_session_step(conn, session_id: str, end_ms: int) -> None:
    """End an internal session in the caller's open transaction; never commit it.

    A ValueError this step raises means it wrote nothing, and the caller may
    continue its transaction, including committing it. After any other
    exception the caller does not know what the step wrote: it rolls back the
    transaction if one is still open and never commits it. A ValueError that
    the caller's own signal handlers, finalizers or other asynchronously run
    code raise during the step counts as any other exception. Roll back the
    transaction on any exception other than a ValueError this step raised.
    """
    if not conn.in_transaction:
        raise ValueError("session step needs an open transaction")
    cursor = conn.execute("UPDATE seat_sessions SET ended_at = ? WHERE id = ?"
                          " AND ended_at IS NULL", (end_ms, session_id))
    if cursor.rowcount != 1:
        raise ValueError("no open session %s" % session_id)


def set_doorbell_state_step(conn, session_id: str, state: str, reason: str | None,
                            at_ms: int) -> None:
    """Set doorbell columns only on an open session, without committing."""
    cursor = conn.execute("UPDATE seat_sessions SET doorbell_state = ?, doorbell_reason = ?,"
                          " doorbell_at = ? WHERE id = ? AND ended_at IS NULL",
                          (state, reason, at_ms, session_id))
    if cursor.rowcount != 1:
        raise ValueError("no open session %s" % session_id)


def record_session(conn, session_id, host, seat_id, start_ms):
    """A sign-in (J3 with J-A1): session_id is the host's session id; the
    session takes the seat's open occupant and the next generation of the
    seat, and closes the seat's previous open session, in one transaction."""
    if host not in schema.HOSTS:
        raise ValueError("unknown host %r" % (host,))
    if conn.in_transaction:
        raise ValueError("session helper needs a clean connection")
    conn.execute("BEGIN IMMEDIATE")
    try:
        internal_id = record_session_step(conn, session_id, host, seat_id, start_ms)
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    return internal_id


def end_session(conn, session_id, end_ms):
    """End exactly the open internal session id returned by record_session."""
    if conn.in_transaction:
        raise ValueError("session helper needs a clean connection")
    conn.execute("BEGIN IMMEDIATE")
    try:
        end_session_step(conn, session_id, end_ms)
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def bundle_metrics(conn, bundle_id):
    """Relay bytes by kind, review rounds (must-revise replies) and the share
    of findings that cite a check (DD § 9)."""
    sizes = dict(conn.execute(
        "SELECT kind, sum(body_bytes + header_bytes) FROM relays WHERE bundle_id = ?"
        " GROUP BY kind", (bundle_id,)).fetchall())
    rounds = conn.execute("SELECT count(*) FROM relays WHERE bundle_id = ?"
                          " AND verdict = 'must-revise'", (bundle_id,)).fetchone()[0]
    total, cited = conn.execute("SELECT count(*), count(check_edge_id) FROM findings"
                                " WHERE bundle_id = ?", (bundle_id,)).fetchone()
    return BundleMetrics(sizes, rounds, None if total == 0 else cited / total)


def loop_flags(conn, bundle_id, checkout):
    """Finding handles whose check or subject path overlaps the paths changed
    by the previous round's fixing commits (DD § 8); this refuses nothing.
    A finding's check path is its check REF's Git path; its subject paths are
    the Git paths its relay's other REF lines name, those no finding of the
    relay cites as its check (PR-3 fold R3)."""
    rounds = [rid for (rid,) in conn.execute(
        "SELECT DISTINCT r.id FROM relays r JOIN findings f ON f.raised_in = r.id"
        " WHERE r.bundle_id = ? ORDER BY r.created_at", (bundle_id,))]
    flagged = []
    for previous, current in zip(rounds, rounds[1:]):
        changed = set()
        for (commit,) in conn.execute("SELECT DISTINCT fixed_commit FROM findings"
                                      " WHERE raised_in = ? AND fixed_commit IS NOT NULL",
                                      (previous,)):
            changed |= refs.changed_paths(checkout, commit)
        subjects = {path for (path,) in conn.execute(
            "SELECT target_path FROM edges WHERE from_relay_id = ? AND kind = 'ref'"
            " AND target_type = 'git' AND id NOT IN (SELECT check_edge_id FROM findings"
            " WHERE raised_in = ? AND check_edge_id IS NOT NULL)", (current, current))}
        for handle, path in conn.execute(
                "SELECT f.handle, e.target_path FROM findings f"
                " LEFT JOIN edges e ON e.id = f.check_edge_id AND e.target_type = 'git'"
                " WHERE f.raised_in = ? ORDER BY f.handle", (current,)):
            if (subjects | ({path} - {None})) & changed:
                flagged.append(handle)
    return flagged


def refusal_counts(conn, project_id):
    return dict(conn.execute("SELECT code, count(*) FROM refusals WHERE project_id = ?"
                             " GROUP BY code ORDER BY code", (project_id,)).fetchall())


# The storage pair's sweep reads (slice 2a D3, D4): bounded, pure, and never reading bodies.
_SWEEP_LIMIT = 500
_HEX = frozenset("0123456789abcdef")


def evidence_pointed(conn, project_id: str, candidates: Sequence[str]) -> frozenset[str]:
    """The candidate digests a snapshot with stored bytes in this project points at.

    At most 500 candidates, each 64 lowercase hexadecimal characters, else
    ValueError before any read; duplicates are answered once. Each distinct
    candidate is one EXISTS probe that stops at its first qualifying row,
    through the partial index snapshots_content_bytes, so digest-only rows
    cost nothing. It runs SELECTs only: no transaction control and no write.
    """
    candidates = list(candidates)
    if len(candidates) > _SWEEP_LIMIT:
        raise ValueError("evidence_pointed takes at most %d candidates" % _SWEEP_LIMIT)
    for digest in candidates:
        if not (isinstance(digest, str) and len(digest) == 64 and set(digest) <= _HEX):
            raise ValueError("each candidate is a 64-character lowercase hexadecimal digest")
    pointed = set()
    for digest in dict.fromkeys(candidates):
        row = conn.execute(
            "SELECT EXISTS (SELECT 1 FROM snapshots s JOIN relays r ON r.id = s.relay_id"
            " WHERE s.content_sha256 = ? AND s.has_bytes = 1 AND r.project_id = ?)",
            (digest, project_id)).fetchone()
        if row[0]:
            pointed.add(digest)
    return frozenset(pointed)


def bundle_closed_at(conn, project_id: str, bundle_ids: Sequence[str]) -> dict[str, int | None]:
    """Each distinct bundle id of this project mapped to its closed_at, None while open.

    At most 500 ids, each a non-empty string, else ValueError before any read;
    an id that names no bundle of this project raises ValueError stating how
    many such ids there were, never the ids. A closed bundle stays closed: the
    bundles_closed_at_fixed trigger refuses clearing or changing a set
    closed_at, so a sweep may rely on an answer it has seen. Any way to reopen
    a bundle is a design change for the storage pair first. It runs SELECTs
    only: no transaction control and no write.
    """
    bundle_ids = list(bundle_ids)
    if len(bundle_ids) > _SWEEP_LIMIT:
        raise ValueError("bundle_closed_at takes at most %d bundle ids" % _SWEEP_LIMIT)
    if any(not isinstance(bundle_id, str) or not bundle_id for bundle_id in bundle_ids):
        raise ValueError("each bundle id is a non-empty string")
    distinct = list(dict.fromkeys(bundle_ids))
    answers = {}
    for bundle_id in distinct:
        row = conn.execute("SELECT closed_at FROM bundles WHERE id = ? AND project_id = ?",
                           (bundle_id, project_id)).fetchone()
        if row is not None:
            answers[bundle_id] = row[0]
    missing = len(distinct) - len(answers)
    if missing == 1:
        raise ValueError("1 bundle id names no bundle of this project")
    if missing:
        raise ValueError("%d bundle ids name no bundle of this project" % missing)
    return answers


_APPROVAL_COLUMNS = "id, request_relay_id, approver_seat_id, note, at, notice_relay_id"


def approvals(conn, request_relay_id: str, *, project_id: str) -> list[ApprovalRow]:
    """Read a project's approvals for a request, oldest approval first."""
    rows = conn.execute(
        "SELECT " + _APPROVAL_COLUMNS + " FROM approvals"
        " WHERE project_id = ? AND request_relay_id = ? ORDER BY at, id",
        (project_id, request_relay_id))
    return [ApprovalRow(*row) for row in rows]


def approval_for_notice(conn, notice_relay_id: str, *, project_id: str) -> ApprovalRow | None:
    """Read the approval behind a notice in this project, if any."""
    row = conn.execute(
        "SELECT " + _APPROVAL_COLUMNS + " FROM approvals"
        " WHERE project_id = ? AND notice_relay_id = ?",
        (project_id, notice_relay_id)).fetchone()
    return None if row is None else ApprovalRow(*row)


_SNAPSHOT_COLUMNS = ("handle, relay_id, edge_id, artifact, content_sha256, bytes_len, has_bytes,"
                     " locked_by, locked_at, approval_id")
_SNAPSHOT_JOIN_COLUMNS = ", ".join("s." + name.strip() for name in _SNAPSHOT_COLUMNS.split(","))


def _snapshot_row(row):
    return SnapshotRow(*row[:6], bool(row[6]), *row[7:])


def locked_snapshot(conn, artifact, *, project_id):
    """Latest approval lock of the exact artifact in this project."""
    row = conn.execute(
        "SELECT " + _SNAPSHOT_JOIN_COLUMNS + " FROM snapshots s JOIN relays r ON r.id = s.relay_id"
        " WHERE s.artifact = ? AND r.project_id = ? AND s.locked_by IS NOT NULL"
        " ORDER BY s.locked_at DESC, s.handle DESC LIMIT 1", (artifact, project_id)).fetchone()
    return None if row is None else _snapshot_row(row)


def _snapshot(conn, handle, project_id):
    row = conn.execute(
        "SELECT " + _SNAPSHOT_JOIN_COLUMNS + " FROM snapshots s JOIN relays r ON r.id = s.relay_id"
        " WHERE s.handle = ? AND r.project_id = ?", (handle, project_id)).fetchone()
    if row is None:
        raise KeyError(handle)
    return _snapshot_row(row)


_UNAVAILABLE_TEXT = {"missing": "the evidence store reports its bytes missing",
                     "corrupt": "the evidence store reports its bytes corrupt",
                     "unsupported-codec": "the evidence store cannot decode its bytes"}


def _snapshot_bytes(conn, snapshot, store, directory):
    if snapshot.has_bytes:
        if store is None:
            reason = "no evidence store was given to read its bytes"
        else:
            try:
                data = store.get(snapshot.content_sha256)
            except KeyError:
                reason = "the evidence store does not hold its bytes"
            except submit.EvidenceUnavailable as unavailable:
                reason = _UNAVAILABLE_TEXT[unavailable.reason]
            else:
                if hashlib.sha256(data).hexdigest() != snapshot.content_sha256:
                    raise ValueError("stored bytes no longer match snapshot %d" % snapshot.handle)
                return data
        raise errors.error_for("E-SNAPSHOT-NO-BYTES", handle=snapshot.handle, reason=reason)
    edge = conn.execute("SELECT target_type, target_repository_name, digest_at_submit FROM edges"
                        " WHERE id = ?", (snapshot.edge_id,)).fetchone()
    if edge[0] != "git":
        reason = ("the file was over 1 MiB when the request was submitted"
                  if snapshot.bytes_len > submit.SNAPSHOT_BYTES_MAX else
                  "no evidence store was configured when the request was submitted")
    elif directory is None:
        reason = "a Git snapshot is read from its repository, which was not given"
    else:
        checkout = directory.checkout(edge[1])
        if checkout is None:
            reason = ("a Git snapshot's repository has no registered checkout in this project"
                      if directory.has_repository(edge[1]) else
                      "a Git snapshot's repository is not known to this project")
        else:
            try:
                data = refs.read_blob(checkout, edge[2])
            except errors.EngineError as error:
                if error.code != "E-REF-UNRESOLVED":
                    raise
                reason = "the blob cannot be read from its checkout"
            else:
                if hashlib.sha256(data).hexdigest() != snapshot.content_sha256:
                    raise ValueError("blob %s no longer matches snapshot %d" %
                                     (edge[2], snapshot.handle))
                return data
    raise errors.error_for("E-SNAPSHOT-NO-BYTES", handle=snapshot.handle, reason=reason)


def snapshot_diff(conn, a_handle, b_handle, store, directory=None, *, project_id):
    """The unified line difference between two snapshots of one artifact."""
    first, second = _snapshot(conn, a_handle, project_id), _snapshot(conn, b_handle, project_id)
    if first.artifact != second.artifact:
        raise ValueError("snapshots %d and %d are of different artifacts" % (a_handle, b_handle))
    texts = []
    for snapshot in (first, second):
        data = _snapshot_bytes(conn, snapshot, store, directory)
        try:
            texts.append(data.decode("utf-8"))
        except UnicodeDecodeError:
            raise errors.error_for("E-SNAPSHOT-NOT-TEXT", handle=snapshot.handle) from None
    return "".join(difflib.unified_diff(
        texts[0].splitlines(keepends=True), texts[1].splitlines(keepends=True),
        fromfile="snapshot %d" % a_handle, tofile="snapshot %d" % b_handle))


def _ownership_error(out, reason):
    """E-OUTPUT-OWNERSHIP, with the path shown as E-OUTPUT-EXISTS shows it."""
    shown = os.fspath(out)
    return errors.error_for(
        "E-OUTPUT-OWNERSHIP", reason=reason,
        path=shown if strings._is_show_text(shown) and len(shown) <= 300
        else errors._rejected_identity(shown))


def write_snapshot(conn, handle, out, store, overwrite=False, *, directory=None, project_id):
    """Publish exact bytes through a private file beside the output.

    Creating a copy needs same-directory hard links; a filesystem that refuses
    them raises its OSError after staging cleanup. Overwrite uses os.replace
    and keeps an existing regular file's permission bits, else the umask mode.
    Overwriting a regular file keeps its group and exact ACL too, through a
    stage that never inherits a granting entry; a file another user owns, or
    whose group the writer cannot give the copy, is refused
    (DD-v3-engine-snapshot-acl D1 to D7).
    """
    snapshot = _snapshot(conn, handle, project_id)
    data = _snapshot_bytes(conn, snapshot, store, directory)
    mode = None
    if overwrite:
        try:
            replaced = os.lstat(out)
        except FileNotFoundError:
            pass
        else:
            observed = replaced.st_mode
            if stat.S_ISREG(observed):
                mode = observed
                if replaced.st_uid != os.geteuid():
                    raise _ownership_error(out, "owner")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
    for attempt in range(100):
        target = Path(out).parent / (".snapshot-" + secrets.token_hex(8))
        try:
            if mode is not None:
                fd = fileacl.create_private(target, flags)
            else:
                fd = os.open(target, flags, 0o644)
        except FileExistsError:
            if attempt == 99:
                raise
        else:
            break
    try:
        with io.FileIO(fd, mode="wb", closefd=True) as stream:
            if mode is not None and os.fstat(stream.fileno()).st_gid != replaced.st_gid:
                try:
                    os.fchown(stream.fileno(), -1, replaced.st_gid)
                except OSError as error:
                    if error.errno != errno.EPERM:
                        raise
                    raise _ownership_error(out, "group") from None
            view = memoryview(data)
            while view:
                written = os.write(stream.fileno(), view)
                if written <= 0:
                    raise OSError("snapshot write made no progress")
                view = view[written:]
            if mode is not None:
                fileacl.copy_access(out, stream.fileno())
                os.fchmod(stream.fileno(), stat.S_IMODE(mode) & 0o777)
            os.fsync(stream.fileno())
        if overwrite:
            os.replace(target, out)
        else:
            try:
                os.link(target, out)
            except FileExistsError:
                shown = os.fspath(out)
                raise errors.error_for(
                    "E-OUTPUT-EXISTS",
                    path=shown if strings._is_show_text(shown) and len(shown) <= 300
                    else errors._rejected_identity(shown)) from None
    finally:
        try:
            os.unlink(target)
        except OSError:
            pass


class QuestionRow(NamedTuple):
    relay_id: str
    handle: int
    created_at_ms: int
    sender_seat_id: str | None
    parent_id: str | None
    needs: str
    subject: str
    body: bytes
    answered: bool
    sender_address: str | None


class DoorbellCondition(NamedTuple):
    seat_id: str
    generation: int
    relay_id: str
    handle: int
    created_at_ms: int
    seat_address: str | None


class DeliverableRow(NamedTuple):
    relay_id: str
    handle: int
    kind: str
    created_at_ms: int
    sender_address: str | None
    subject: str
    reoffer: bool


class DeliverablePage(NamedTuple):
    rows: list[DeliverableRow]
    more: int
    newest_handle: int | None
    held: int | None
    operator_pending: int


def deliverable_page(conn, seat_id: str, generation: int, limit: int, *,
                     after_handle: int | None = None,
                     exclude: frozenset[str] = frozenset()) -> DeliverablePage:
    """Read the page and its bounds from one snapshot without marking delivery."""
    if type(limit) is not int or limit < 1:
        raise ValueError("limit is a positive integer")
    if after_handle is not None and (type(after_handle) is not int or after_handle < 0):
        raise ValueError("after_handle is an integer of at least zero")
    if any(not isinstance(relay_id, str) for relay_id in exclude):
        raise ValueError("excluded relay ids must be strings")

    params = {"seat": seat_id, "gen": generation, "after": after_handle, "limit": limit}
    scope = (" WHERE " + party_sql("c.") + " = :seat AND c.role = 'to' AND c.opened_at IS NULL"
             " AND (c.delivered_at IS NULL OR c.delivered_generation < :gen)")
    eligible = "(:after IS NULL OR r.handle > :after)"
    if exclude:
        bindings = []
        for i, relay_id in enumerate(sorted(exclude)):
            name = "excluded_%d" % i
            params[name] = relay_id
            bindings.append(":" + name)
        eligible += " AND r.id NOT IN (" + ", ".join(bindings) + ")"
    source = " FROM recipients c JOIN relays r ON r.id = c.relay_id"

    own_snapshot = not conn.in_transaction
    if own_snapshot:
        conn.execute("BEGIN")
    try:
        raw = conn.execute(
            "SELECT r.id, r.handle, r.kind, r.created_at, r.subject, c.delivered_at IS NOT NULL,"
            " ti.name, r.sender_role, ti.closed_at, r.sender_special"
            + source + " LEFT JOIN team_instances ti ON ti.id = r.team_instance_id"
            + scope + " AND " + eligible + " ORDER BY r.handle LIMIT :limit", params).fetchall()
        count, newest, held, operator_pending = conn.execute(
            "SELECT count(CASE WHEN " + eligible + " THEN 1 END),"
            " max(CASE WHEN " + eligible + " THEN r.handle END),"
            " count(CASE WHEN r.handle <= :after THEN 1 END),"
            " count(CASE WHEN " + eligible + " AND r.sender_special = 'operator' THEN 1 END)"
            + source + scope, params).fetchone()
    finally:
        if own_snapshot and conn.in_transaction:
            conn.execute("ROLLBACK")
    rows = []
    for relay_id, handle, kind, at_ms, subject, reoffer, name, role, closed_at, special in raw:
        address = special
        if address is None and name is not None and role is not None and closed_at is None:
            address = addresses.render(addresses.Address(team=name, role=role))
        rows.append(DeliverableRow(relay_id, handle, kind, at_ms, address, subject, bool(reoffer)))
    return DeliverablePage(rows, count - len(rows), newest, None if after_handle is None else held,
                           operator_pending)


def operator_questions(conn, project_id: str, after_handle: int, limit: int) -> list[QuestionRow]:
    """Page questions and their answer/address fields in the caller's one snapshot.

    An operator child answers regardless of kind or recipient marks. A closed
    or special sender has no routing address; rendering corrupt stored names
    is allowed to fail. This read changes no state or transaction boundary.
    """
    if type(after_handle) is not int or after_handle < 0:
        raise ValueError("after_handle is an integer of at least zero")
    if type(limit) is not int or not 1 <= limit <= 500:
        raise ValueError("limit is an integer from 1 to 500")
    rows = conn.execute(
        "SELECT r.id, r.handle, r.created_at, r.sender_seat_id, r.parent_id, r.needs,"
        " r.subject, b.body, EXISTS (SELECT 1 FROM relays child"
        " WHERE child.parent_id = r.id AND child.project_id = r.project_id"
        " AND child.sender_special = 'operator') OR EXISTS ("
        " SELECT 1 FROM recipients recipient WHERE recipient.relay_id = r.id"
        " AND recipient.special = 'operator' AND recipient.role = 'to'"
        " AND recipient.answered_by IS NOT NULL),"
        " ti.name, r.sender_role, ti.closed_at, r.sender_special"
        " FROM relays r JOIN bodies b ON b.relay_id = r.id"
        " LEFT JOIN team_instances ti ON ti.id = r.team_instance_id"
        " WHERE r.project_id = ? AND r.kind = 'QUESTION' AND r.handle > ?"
        " ORDER BY r.handle LIMIT ?", (project_id, after_handle, limit)).fetchall()
    page = []
    for row in rows:
        name, role, closed_at, special = row[9:]
        address = (addresses.render(addresses.Address(team=name, role=role))
                   if special is None and name is not None and role is not None
                   and closed_at is None else None)
        page.append(QuestionRow(*row[:8], bool(row[8]), address))
    return page


def operator_admission(conn, submission_key: str, data: bytes) -> submit.Admitted | None:
    """Read the operator party's replay receipt for the exact persisted draft bytes.

    The party/key is store-wide, as in submit replay; team and recipient
    lifecycle state cannot change an already admitted receipt.
    """
    if (not isinstance(submission_key, str) or not submission_key
            or "\x00" in submission_key):
        raise ValueError("submission_key is a non-empty UTF-8 string without NUL")
    try:
        key_bytes = submission_key.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("submission_key must be UTF-8 encodable") from None
    if len(key_bytes) > 256:
        raise ValueError("submission_key is at most 256 UTF-8 bytes")
    if not isinstance(data, bytes):
        raise ValueError("data must be bytes")
    row = conn.execute(
        "SELECT id, handle, created_at, draft_sha256 FROM relays WHERE "
        + party_sql("sender_") + " = ? AND submission_key = ?",
        (OPERATOR_SEAT_ID, submission_key)).fetchone()
    if row is None:
        return None
    if row[3] != hashlib.sha256(data).hexdigest():
        raise errors.error_for("E-SUBMISSION-KEY-REUSED")
    return submit.Admitted(row[0], row[1], row[2])


def doorbell_off(conn, project_id: str, now_ms: int, threshold_ms: int) -> list[DoorbellCondition]:
    """Oldest unopened, undelivered TO arrival for each seat with an open session.

    Age is admission age, independent of sign-in. The partial recipient
    index excludes delivered and opened history before the joins. Addresses
    are display-only and disappear when the seat's own team closes.
    """
    if type(threshold_ms) is not int or threshold_ms <= 0:
        raise ValueError("threshold_ms is a positive integer")
    rows = conn.execute(
        "SELECT c.seat_id, ss.generation, r.id, r.handle, r.created_at,"
        " ti.name, s.role, ti.closed_at"
        " FROM seat_sessions ss CROSS JOIN recipients c ON c.seat_id = ss.seat_id"
        " CROSS JOIN relays r ON r.id = c.relay_id"
        " JOIN seats s ON s.id = c.seat_id"
        " JOIN team_instances ti ON ti.id = s.team_instance_id"
        " WHERE ss.ended_at IS NULL AND ss.generation = (SELECT max(latest.generation)"
        " FROM seat_sessions latest WHERE latest.seat_id = ss.seat_id AND latest.ended_at IS NULL)"
        " AND c.role = 'to' AND c.delivered_at IS NULL AND c.opened_at IS NULL"
        " AND r.project_id = ? ORDER BY c.seat_id, r.created_at, r.handle", (project_id,)).fetchall()
    conditions = []
    seen = set()
    for row in rows:
        seat_id = row[0]
        if seat_id in seen:
            continue
        seen.add(seat_id)
        if now_ms - row[4] < threshold_ms:
            continue
        address = (addresses.render(addresses.Address(team=row[5], role=row[6]))
                   if row[7] is None else None)
        conditions.append(DoorbellCondition(*row[:5], address))
    return conditions


class ForeignSourceOutage(Exception):
    """A store-wide refusal ended the foreign walk (design erratum 7 r4 section 2)."""


class ForeignDoorbell(NamedTuple):
    conditions: list[DoorbellCondition]
    complete: bool


FOREIGN_CANDIDATE_STATES = frozenset({"opened", "untaken", "skip"})


def foreign_doorbell_off(conn_q, conn_catalogue, project_id: str, now_ms: int, threshold_ms: int, *,
                         confirm_opened: Callable[[str, str, str], str]) -> ForeignDoorbell:
    """Oldest untaken foreign TO arrival, for each seat with an open session.

    A relay the seat acknowledged or opened in any generation is skipped, as
    doorbell_off skips a row with delivered_at or opened_at set (erratum 7 r7).
    Age is the catalogue's delivered_at. For each seat the walk asks
    confirm_opened(source, relay, seat) oldest first. It answers "opened",
    "untaken" or "skip" (the source drops the candidate); the walk names the
    first untaken one and stops, or stops after FOREIGN_DOORBELL_CONFIRMS asks,
    a bound that keeps the result complete.
    A relay id keeps its first row by inbox_seq before the age test, as the
    feed's scan and the acknowledgement's read do (erratum 3).
    confirm_opened raises ForeignSourceOutage on a store-wide refusal; the walk
    then ends for the whole project and returns complete False. The catalogue
    rows have the filters of the feed's scan. Foreign conditions carry handle
    0: a foreign relay has no handle in this ledger.
    """
    if type(threshold_ms) is not int or threshold_ms <= 0:
        raise ValueError("threshold_ms is a positive integer")
    with closing(conn_q.execute(
        "SELECT ss.seat_id, ss.generation, ti.name, s.role, ti.closed_at"
        " FROM seat_sessions ss JOIN seats s ON s.id = ss.seat_id"
        " JOIN team_instances ti ON ti.id = s.team_instance_id"
        " WHERE ss.ended_at IS NULL AND ti.project_id = ? AND ss.generation = (SELECT max(latest.generation)"
        " FROM seat_sessions latest WHERE latest.seat_id = ss.seat_id AND latest.ended_at IS NULL)"
        " ORDER BY ss.seat_id", (project_id,))) as cursor:
        seats = cursor.fetchall()
    conditions = []
    own_snapshot = not conn_catalogue.in_transaction
    if own_snapshot:
        conn_catalogue.execute("BEGIN").close()
    try:
        for seat_id, generation, team, role, closed_at in seats:
            with closing(conn_q.execute(
                "SELECT relay_id FROM foreign_deliveries WHERE seat_id = ?"
                " AND (delivered_at IS NOT NULL OR opened_seen_at IS NOT NULL)", (seat_id,))) as cursor:
                settled = {relay_id for (relay_id,) in cursor}
            with closing(conn_catalogue.execute(
                "SELECT inbox_seq, source_project_id, relay_id, delivered_at FROM xproject_inbox"
                " WHERE receiver_project_id = ? AND seat_id = ? AND role = 'to'"
                " ORDER BY inbox_seq", (project_id, seat_id))) as cursor:
                rows = cursor.fetchall()
            first = {}
            for seq, source, relay_id, delivered_at in rows:
                if relay_id not in settled and relay_id not in first:
                    first[relay_id] = (delivered_at, seq, source)
            asked = 0
            for relay_id, (delivered_at, _seq, source) in sorted(first.items(), key=lambda item: item[1][:2]):
                if now_ms - delivered_at < threshold_ms or asked == FOREIGN_DOORBELL_CONFIRMS:
                    break
                asked += 1
                try:
                    state = confirm_opened(source, relay_id, seat_id)
                except ForeignSourceOutage:
                    return ForeignDoorbell(conditions, False)
                if state not in FOREIGN_CANDIDATE_STATES:
                    raise ValueError(f"unknown foreign candidate state {state!r}")
                if state != "untaken":
                    continue
                address = (addresses.render(addresses.Address(team=team, role=role))
                           if closed_at is None else None)
                conditions.append(DoorbellCondition(seat_id, generation, relay_id, 0, delivered_at, address))
                break
    finally:
        if own_snapshot and conn_catalogue.in_transaction:
            conn_catalogue.execute("ROLLBACK").close()
    return ForeignDoorbell(conditions, True)


@dataclass(frozen=True)
class SettingSpec:
    value_type: type
    default: bool | int
    minimum: int | None = None
    maximum: int | None = None


SETTINGS: Mapping[str, SettingSpec] = MappingProxyType({
    "doorbell_off_minutes": SettingSpec(int, 15, 1, 1440),
    "delivery_interval_seconds": SettingSpec(int, 300, 0, 600),
})


class ProjectSettings(NamedTuple):
    values: dict[str, bool | int]
    revision: int


class SettingChange(NamedTuple):
    revision: int
    key: str
    old: bool | int | None
    new: bool | int
    by_principal: str
    at_ms: int


def _settings_project(conn, project_id):
    if conn.execute("SELECT 1 FROM projects WHERE id = ?", (project_id,)).fetchone() is None:
        raise ValueError("unknown project")


def project_settings(conn, project_id: str) -> ProjectSettings:
    """Read every registered setting and the project's current history revision."""
    _settings_project(conn, project_id)
    values = {key: spec.default for key, spec in SETTINGS.items()}
    values.update((key, json.loads(value)) for key, value in conn.execute(
        "SELECT key, value FROM project_settings WHERE project_id = ?", (project_id,)))
    revision = conn.execute("SELECT coalesce(max(revision), 0) FROM settings_history"
                            " WHERE project_id = ?", (project_id,)).fetchone()[0]
    return ProjectSettings(values, revision)


def settings_history(conn, project_id: str, limit: int) -> list[SettingChange]:
    """Read the newest setting changes without changing the caller's transaction."""
    if type(limit) is not int or not 1 <= limit <= 500:
        raise ValueError("limit must be an integer from 1 to 500")
    _settings_project(conn, project_id)
    return [SettingChange(revision, key, None if old is None else json.loads(old),
                          json.loads(new), by, at)
            for revision, key, old, new, by, at in conn.execute(
                "SELECT revision, key, old, new, by_principal, at FROM settings_history"
                " WHERE project_id = ? ORDER BY revision DESC LIMIT ?", (project_id, limit))]


def set_project_setting_step(conn, project_id: str, key: str, value: bool | int,
                             *, principal: str, now_ms: int) -> int:
    """Apply one operator change inside the caller's transaction, without committing."""
    if not conn.in_transaction:
        raise ValueError("setting step requires a caller transaction")
    _settings_project(conn, project_id)
    if principal != "operator":
        raise errors.error_for("E-SETTING-OPERATOR-ONLY")
    if not isinstance(key, str) or key not in SETTINGS:
        raise errors.error_for("E-SETTING-UNKNOWN")
    spec = SETTINGS[key]
    if (type(value) is not spec.value_type or
            (spec.minimum is not None and not spec.minimum <= value <= spec.maximum)):
        raise errors.error_for("E-SETTING-VALUE")
    current = project_settings(conn, project_id)
    if ((key == "delivery_interval_seconds" and
            value > current.values["doorbell_off_minutes"] * 60 - 60) or
            (key == "doorbell_off_minutes" and
             current.values["delivery_interval_seconds"] > value * 60 - 60)):
        raise errors.error_for("E-DELIVERY-INTERVAL-MARGIN")
    if value == current.values[key]:
        return current.revision
    stored = conn.execute("SELECT value FROM project_settings WHERE project_id = ? AND key = ?",
                          (project_id, key)).fetchone()
    old = None if stored is None else stored[0]
    new = json.dumps(value, separators=(",", ":"))
    revision = current.revision + 1
    conn.execute("INSERT INTO project_settings (project_id, key, value) VALUES (?, ?, ?)"
                 " ON CONFLICT(project_id, key) DO UPDATE SET value = excluded.value",
                 (project_id, key, new))
    conn.execute("INSERT INTO settings_history"
                 " (project_id, revision, key, old, new, by_principal, at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                 (project_id, revision, key, old, new, principal, now_ms))
    return revision
