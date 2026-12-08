"""Store transfer turns for the cross-project sweep and operator entries."""
from contextlib import closing
from dataclasses import dataclass, field
import sqlite3
from threading import Event

from relay_engine import api_writer, approvals, held_relays, store_layout, strings, submit, xproject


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


@dataclass(frozen=True)
class ReceiverRead:
    active: bool
    stopped: bool
    seats: set[str] | api_writer.ReceiverUnavailable | None


class AnswerIndeterminate(Exception):
    def __init__(self, apply_key: str, fault: str | None):
        self.apply_key, self.fault = apply_key, fault
        super().__init__(apply_key, fault)


class AnswerNotWritten(Exception):
    def __init__(self, apply_key: str, fault: str | None):
        self.apply_key, self.fault = apply_key, fault
        super().__init__(apply_key, fault)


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


def _receiver_read(turn, receiver, seat_ids, *, eligible) -> ReceiverRead:
    active = store_layout.route_state(turn.catalogue, receiver) == 'active'
    stopped = active and any(
        stop.scope == 'store' or stop.project_id == receiver
        for stop in store_layout.open_stops(turn.catalogue)
    )
    seats = None
    if active and not stopped and eligible:
        seats = turn.read_receiver(receiver, 'optional',
                                   lambda conn: _read_seats(conn, receiver, sorted(seat_ids)))
    return ReceiverRead(active, stopped, seats)


def proof_for_answer(read: ReceiverRead, recipients: set[str]) -> held_relays.ReceiverFacts:
    if isinstance(read.seats, api_writer.ReceiverUnavailable):
        proof = 'unavailable'
    elif read.seats is None:
        proof = 'not_read'
    else:
        proof = 'present' if recipients <= read.seats else 'missing'
    return held_relays.ReceiverFacts('active' if read.active else 'not_active', read.stopped, proof)


def facts_for(read: ReceiverRead, recipients: set[str] | None) -> held_relays.ReceiverFacts:
    # A missing recipients entry means the sweep row was not allowed.
    if recipients is None:
        return held_relays.ReceiverFacts('active' if read.active else 'not_active',
                                        read.stopped, 'not_read')
    return proof_for_answer(read, recipients)


def _recipients(conn, relay_id, receiver):
    with closing(conn.execute(
        'SELECT seat_id FROM xproject_recipients WHERE relay_id=? AND receiver_project_id=?',
        (relay_id, receiver),
    )) as cursor:
        return {seat for (seat,) in cursor.fetchall()}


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
            recipients[row.relay_id] = _recipients(conn, *key)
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
        decisions, recipients = _decisions(turn.sender, receiver, page)
        read = _receiver_read(turn, receiver, set().union(*recipients.values()),
                              eligible=bool(recipients))
        turn.open_sender_writes()
        for row in page:
            facts = facts_for(read, recipients.get(row.relay_id))
            held_relays.step(turn.sender, row.relay_id, receiver, decisions[row.relay_id],
                             facts, now_ms)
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


def _submit_entry(writer, sender, apply_key, apply):
    holder = submit.HookState(ledger_path=writer.ledger_file(sender))

    def run(turn):
        try:
            value = apply(turn, holder)
        except xproject.ApplyRefused as refusal:
            return api_writer.JobOutcome(False, refusal)
        return api_writer.JobOutcome(True, value, records=holder.token)

    outcome = None
    try:
        outcome = writer.submit_transfer(api_writer.TransferJob(sender, run))
    finally:
        committed = outcome is not None and outcome.commit and not outcome.indeterminate
        approvals.end_turn(holder, 'committed' if committed else 'discarded')

    if outcome.indeterminate:
        raise AnswerIndeterminate(apply_key, outcome.fault)
    if outcome.commit:
        if outcome.fault is not None:
            # A diagnostic failure must not change an already committed answer.
            try:
                if outcome.fault == 'rollback_failed':
                    strings.emit('stderr', 'store-writer-rollback-failed')
                else:
                    strings.emit('stderr', 'unexpected-error')
                    strings.report_diagnostic(RuntimeError(outcome.fault))
            except Exception:
                pass
        return outcome.value
    if outcome.fault is None and isinstance(outcome.value, xproject.ApplyRefused):
        raise outcome.value
    raise AnswerNotWritten(apply_key, outcome.fault)


def xproject_answer(writer: api_writer.StorePort, sender: str, relay_id: str,
                    receiver_project_id: str, choice: str, by_principal: str, now_ms: int,
                    *, surface: str, apply_key: str, expected_body_sha256: str,
                    expected_allow_revision: int, expected_restore_job: str) -> xproject.ApplyOutcome:
    """Answer a held transfer and record its outcome in the same sender turn."""
    def apply(turn, holder):
        recipients = _recipients(turn.sender, relay_id, receiver_project_id)
        read = _receiver_read(turn, receiver_project_id, recipients, eligible=True)
        turn.open_sender_writes()
        return xproject.answer(
            turn.sender, relay_id, receiver_project_id, choice, by_principal, now_ms,
            surface=surface, apply_key=apply_key, expected_body_sha256=expected_body_sha256,
            expected_allow_revision=expected_allow_revision, expected_restore_job=expected_restore_job,
            facts=proof_for_answer(read, recipients), custody=holder,
        )

    return _submit_entry(writer, sender, apply_key, apply)


def xproject_revoke(writer: api_writer.StorePort, sender: str, receiver_project_id: str,
                    by_principal: str, now_ms: int, *, surface: str, apply_key: str,
                    expected_allow_revision: int, expected_restore_job: str) -> xproject.ApplyOutcome:
    """Revoke a standing allow and record its outcome in the same sender turn."""
    def apply(turn, holder):
        read = _receiver_read(turn, receiver_project_id, frozenset(), eligible=False)
        turn.open_sender_writes()
        return xproject.revoke_always(
            turn.sender, receiver_project_id, by_principal, now_ms, surface=surface,
            apply_key=apply_key, expected_allow_revision=expected_allow_revision,
            expected_restore_job=expected_restore_job, facts=facts_for(read, None), custody=holder,
        )

    return _submit_entry(writer, sender, apply_key, apply)
