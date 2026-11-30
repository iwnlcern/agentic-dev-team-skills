"""Bounded phase-one sweep of pending cross-project transfers."""
from contextlib import closing
from dataclasses import dataclass, field
import sqlite3
from threading import Event

from relay_engine import api_writer, held_relays, store_layout, xproject


_RECEIVER_PAGE = 32
_ROW_PAGE = 256


@dataclass
class SweepReport:
    visited: list[str] = field(default_factory=list)
    aborted_pages: list[tuple[str, str, int]] = field(default_factory=list)
    failed_receivers: list[tuple[str, str]] = field(default_factory=list)
    failed_senders: list[str] = field(default_factory=list)
    indeterminate_pages: list[tuple[str, str, int]] = field(default_factory=list)
    stopped: bool = False


def _read_seats(conn, project, expected):
    present = set()
    for start in range(0, len(expected), _ROW_PAGE):
        batch = expected[start:start + _ROW_PAGE]
        placeholders = ','.join('?' for _ in batch)
        with closing(conn.execute(
            'SELECT s.id FROM seats s JOIN team_instances t ON t.id=s.team_instance_id '
            'WHERE t.project_id=? AND t.closed_at IS NULL AND s.state<>? '
            f'AND s.id IN ({placeholders})', (project, 'stood-down', *batch),
        )) as cursor:
            present.update(row[0] for row in cursor.fetchall())
    return present


def _decisions(conn, receiver, page):
    decisions = {}
    recipients = {}
    for row in page:
        key = row.relay_id, receiver
        with closing(conn.execute(
            'SELECT body_sha256 FROM xproject_transfers WHERE relay_id=? AND receiver_project_id=?', key,
        )) as cursor:
            digest, = cursor.fetchone()
        decisions[row.relay_id] = xproject.decide(conn, *key, digest)
        if decisions[row.relay_id] == 'allowed':
            with closing(conn.execute(
                'SELECT seat_id FROM xproject_recipients WHERE relay_id=? AND receiver_project_id=?',
                key,
            )) as cursor:
                recipients[row.relay_id] = {seat for (seat,) in cursor.fetchall()}
    return decisions, recipients


def _step_page(writer, sender, receiver, after, through, now_ms):
    """Advance the in-memory cursor even if a selected page rolls back."""
    selected = None
    final_page = False

    def run(turn):
        nonlocal selected, final_page
        page = held_relays.non_terminal_page(turn.sender, receiver, after, _ROW_PAGE,
                                             through=through)
        if not page:
            return api_writer.JobOutcome(False, None)
        selected = page[-1].admit_seq
        final_page = len(page) < _ROW_PAGE
        active = store_layout.route_state(turn.catalogue, receiver) == 'active'
        stopped = active and any(
            stop.scope == 'store' or stop.project_id == receiver
            for stop in store_layout.open_stops(turn.catalogue)
        )
        decisions, recipients = _decisions(turn.sender, receiver, page)
        seats = None
        if active and not stopped and recipients:
            ids = sorted(set().union(*recipients.values()))
            seats = turn.read_receiver(receiver, 'optional',
                                      lambda conn: _read_seats(conn, receiver, ids))
        turn.open_sender_writes()
        for row in page:
            decision = decisions[row.relay_id]
            proof = 'not_read'
            if decision == 'allowed':
                if isinstance(seats, api_writer.ReceiverUnavailable):
                    proof = 'unavailable'
                elif seats is not None:
                    proof = 'present' if recipients[row.relay_id] <= seats else 'missing'
            facts = held_relays.ReceiverFacts('active' if active else 'not_active', stopped, proof)
            held_relays.step(turn.sender, row.relay_id, receiver, decision, facts, now_ms)
        return api_writer.JobOutcome(True, None)

    try:
        outcome = writer.submit_transfer(api_writer.TransferJob(sender, run))
    except api_writer.WriterUnavailable as exc:
        if exc.reason in ('stopped', 'project_not_served'):
            raise
        outcome = api_writer.JobOutcome(False, exc, fault=exc.reason)
    except (store_layout.LayoutFault, sqlite3.Error, OSError) as exc:
        outcome = api_writer.JobOutcome(False, exc)
    return outcome, selected, final_page


def _sweep_sender(writer, sender, scope, now_ms, stop, report):
    try:
        through = writer.read(sender, held_relays.horizon)
    except (store_layout.LayoutFault, sqlite3.Error, OSError):
        report.failed_senders.append(sender)
        return
    receiver_after = None
    while not stop.is_set():
        try:
            receivers = writer.read(sender, lambda conn: held_relays.pending_receivers(
                conn, receiver_after, _RECEIVER_PAGE, through=through))
        except (store_layout.LayoutFault, sqlite3.Error, OSError):
            report.failed_senders.append(sender)
            return
        if not receivers:
            return
        receiver_after = receivers[-1]
        for receiver in receivers:
            if scope is not None and sender not in scope and receiver not in scope:
                continue
            after = None
            while not stop.is_set():
                outcome, selected, final_page = _step_page(
                    writer, sender, receiver, after, through, now_ms)
                if selected is None:
                    if outcome.fault is not None or outcome.value is not None:
                        report.failed_receivers.append((sender, receiver))
                    if outcome.fault in ('stop_unwritten', 'stop_commit_unknown'):
                        report.stopped = True
                        return
                    break
                after = selected
                if outcome.indeterminate:
                    report.indeterminate_pages.append((sender, receiver, after))
                elif not outcome.commit:
                    report.aborted_pages.append((sender, receiver, after))
                if outcome.fault in ('stop_unwritten', 'stop_commit_unknown'):
                    report.stopped = True
                    return
                if final_page:
                    break


def xproject_sweep_pass(writer: api_writer.StorePort, scope: frozenset[str] | None,
                        now_ms: int, *, stop: Event) -> SweepReport:
    """Visit one snapshot of served senders, each at a fixed admission fence."""
    report = SweepReport()
    for sender in sorted(writer.served_projects()):
        if stop.is_set() or report.stopped:
            break
        report.visited.append(sender)
        try:
            _sweep_sender(writer, sender, scope, now_ms, stop, report)
        except api_writer.WriterUnavailable as exc:
            if exc.reason != 'project_not_served':
                report.stopped = True
                break
    report.stopped |= stop.is_set()
    return report
