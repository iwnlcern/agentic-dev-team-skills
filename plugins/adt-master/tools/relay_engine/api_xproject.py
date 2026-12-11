"""Cross-project sweep, derived projections, and operator entries."""
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass, field, replace
import sqlite3
from threading import Event, Lock
from time import time_ns
from typing import Literal

from relay_engine import (addresses, api_writer, approvals, delivery_state, errors, held_relays,
                          store_layout, store_steps, strings, submit, supervision, xproject)
from relay_engine.api_principals import ServicePrincipal
from relay_engine.operator_queue import component, records, saga


_RECEIVER_PAGE = 32
_ROW_PAGE = 256
_NOTICE_PAGE = 64
_SWEEP_STOP_FAULTS = frozenset({
    'stopped', 'closed', 'store_held', 'catalogue_unopenable',
    'stop_unwritten', 'stop_commit_unknown',
})


@dataclass
class SweepReport:
    visited: list[str] = field(default_factory=list)
    aborted_pages: list[tuple[str, str, int]] = field(default_factory=list)
    failed_receivers: list[tuple[str, str]] = field(default_factory=list)
    failed_senders: list[str] = field(default_factory=list)
    indeterminate_pages: list[tuple[str, str, int]] = field(default_factory=list)
    stopped: bool = False
    projections: dict[str, 'ProjectionReport'] = field(default_factory=dict)
    notice_refusals: list[tuple[str, 'NoticeRefusal']] = field(default_factory=list)
    notice_failures: list[tuple[str, 'NoticeFailure']] = field(default_factory=list)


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
                    if outcome.fault in _SWEEP_STOP_FAULTS:
                        report.stopped = True
                        return
                    break
                after = selected
                if outcome.indeterminate:
                    report.indeterminate_pages.append((sender, receiver, after))
                elif not outcome.commit:
                    report.aborted_pages.append((sender, receiver, after))
                if outcome.fault in _SWEEP_STOP_FAULTS:
                    report.stopped = True
                    return
                if final_page:
                    break


def xproject_sweep_pass(writer: api_writer.StorePort, scope: frozenset[str] | None,
                        now_ms: int, *, principal: ServicePrincipal, stop: Event,
                        make_queue=None) -> SweepReport:
    """Visit one snapshot of served senders, each at a fixed admission fence."""
    if not isinstance(principal, ServicePrincipal) or principal.service != 'xproject_transfer':
        raise ValueError('sweep needs the xproject_transfer principal')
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
        if not (stop.is_set() or report.stopped):
            result = xproject_project_pass(writer, sender, principal, make_queue=make_queue)
            report.projections[sender] = result
            if result.fault in _SWEEP_STOP_FAULTS:
                report.stopped = True
        if not (stop.is_set() or report.stopped):
            notices = xproject_notice_phase(writer, sender, 0, stop=stop)
            report.notice_refusals.extend((sender, item) for item in notices.per_event)
            report.notice_failures.extend((sender, item) for item in notices.failures)
            report.stopped |= notices.stopped
    report.stopped |= stop.is_set()
    return report


class XprojectSweepWorker:
    """Coalesce project wakes and run sweeps on the supervisor's thread."""

    def __init__(self, writer: api_writer.StorePort):
        self._writer = writer
        self._principal = ServicePrincipal('xproject_transfer')
        self.signal = Event()
        self._lock = Lock()
        self._pending: frozenset[str] = frozenset()

    def wake(self, scope: frozenset[str]) -> None:
        with self._lock:
            self._pending |= scope
            self.signal.set()

    def _take_scope(self, *, global_pass: bool = False) -> frozenset[str] | None:
        with self._lock:
            # The global scope absorbs any sets queued before this take.
            scope = None if global_pass else self._pending
            self._pending = frozenset()
            return scope

    def run_pass(self, now_ms: int, *, stop: Event,
                 cause: Literal['start', 'tick', 'retry', 'wake']) -> None:
        scope = self._take_scope(global_pass=cause != 'wake')
        while (scope is None or scope) and not stop.is_set():
            xproject_sweep_pass(self._writer, scope, now_ms, principal=self._principal, stop=stop)
            scope = self._take_scope()


def _build_sweep_row(context: supervision.RowContext) -> supervision.RowOutput:
    worker = XprojectSweepWorker(context.store)
    return supervision.RowOutput((supervision.WorkerSpec(
        'xproject_sweep', 'platform', 60, True, worker.run_pass,
        signal=worker.signal, pass_stop=True,
    ),))


supervision.ROW_BUILDERS['xproject_sweep'] = _build_sweep_row


@dataclass(frozen=True)
class NoticeRefusal:
    event_id: int
    detail: str
    kind: Literal['per_event'] = 'per_event'


@dataclass(frozen=True)
class NoticeFailure:
    kind: Literal['before_select', 'after_select', 'indeterminate']
    event_range: tuple[int, int] | None
    detail: str


@dataclass(frozen=True)
class NoticeReport:
    filed: int
    per_event: tuple[NoticeRefusal, ...]
    failures: tuple[NoticeFailure, ...]
    cursor: int
    stopped: bool


@dataclass(frozen=True)
class _NoticeJob:
    files: frozenset[str]
    run: Callable[[sqlite3.Connection], api_writer.JobOutcome]


def _notice_page(conn, after, through):
    with closing(conn.execute(
        """WITH classified AS (
            SELECT e.event_id, e.relay_id, e.receiver_project_id, e.to_state,
                   CASE
                     WHEN e.to_state='held' AND e.reason IS NULL AND e.from_state IS NULL
                       THEN 'xproject-notice-held'
                     WHEN e.to_state='held' AND e.reason IS NULL AND e.from_state='allowed'
                       THEN 'xproject-notice-held-again'
                     WHEN e.to_state='allowed' AND e.reason='receiver_stopped'
                       THEN 'xproject-notice-waiting-stopped'
                     WHEN e.to_state='delivered' AND e.reason IS NULL
                       THEN 'xproject-notice-delivered'
                     WHEN e.to_state='denied' AND e.reason IS NULL
                       THEN 'xproject-notice-denied'
                     WHEN e.to_state='returned' AND e.reason='destination_not_active'
                       THEN 'xproject-notice-returned-gone'
                     WHEN e.to_state='returned' AND e.reason='recipient_not_found'
                       THEN 'xproject-notice-returned-seat'
                   END AS kind
            FROM xproject_events e
            WHERE e.event_id>? AND e.event_id<=?
              AND NOT EXISTS (SELECT 1 FROM xproject_notices n WHERE n.event_id=e.event_id)
        )
        SELECT event_id,relay_id,receiver_project_id,to_state,kind FROM classified
        WHERE kind IS NOT NULL ORDER BY event_id LIMIT ?""", (after, through, _NOTICE_PAGE),
    )) as rows:
        return rows.fetchall()


def _notice_destination(conn, relay, receiver):
    # Admission proved each foreign address against this project. Use the
    # retained name even if that project no longer has an active route.
    with closing(conn.execute(
        'SELECT address FROM xproject_recipients WHERE relay_id=? AND receiver_project_id=?'
        ' ORDER BY seat_id LIMIT 1', (relay, receiver),
    )) as rows:
        row = rows.fetchone()
    if row is not None:
        try:
            project = addresses.parse_address(row[0]).project
        except addresses.AddressRefused:
            project = None
        if project is not None:
            return project
    raise RuntimeError('transfer has no qualified recipient address')


def _notice_text(kind, relay, project, state):
    subject = strings.render('xproject-notice-subject', relay=relay, project=project, state=state)
    fields = dict(relay=relay, project=project)
    if kind == 'xproject-notice-held':
        body = (strings.render('xproject-notice-held', **fields),)
    elif kind == 'xproject-notice-held-again':
        body = (strings.render('xproject-notice-held-again', **fields),)
    elif kind == 'xproject-notice-waiting-stopped':
        body = (strings.render('xproject-notice-waiting-stopped', **fields),)
    elif kind == 'xproject-notice-delivered':
        body = (strings.render('xproject-notice-delivered', **fields),)
    elif kind == 'xproject-notice-denied':
        error = errors.error_for('E-AUTHORITY-CROSS-PROJECT-DENIED')
        body = (strings.render('xproject-notice-denied', **fields),
                error.code, error.cause, error.remedy)
    elif kind == 'xproject-notice-returned-gone':
        body = (strings.render('xproject-notice-returned-gone', **fields),)
    elif kind == 'xproject-notice-returned-seat':
        body = (strings.render('xproject-notice-returned-seat', **fields),)
    else:
        raise RuntimeError('notice selector returned an unknown kind')
    return subject, body


def xproject_notice_phase(writer: api_writer.StorePort, sender: str, cursor: int,
                          *, stop: Event) -> NoticeReport:
    """File the sender's unreceipted notices up to the first job's horizon."""
    horizon = None
    filed = 0
    refusals = []
    failures = []
    stopped = False
    while not stop.is_set():
        selected = None
        count = 0

        def run(conn):
            nonlocal horizon, selected, count, cursor
            if horizon is None:
                with closing(conn.execute('SELECT max(event_id) FROM xproject_events')) as rows:
                    horizon, = rows.fetchone()
                if horizon is None:
                    return api_writer.JobOutcome(False, None)
            page = _notice_page(conn, cursor, horizon)
            if not page:
                return api_writer.JobOutcome(False, None)
            selected = page[0][0], page[-1][0]
            count = len(page)
            cursor = selected[1]

            written = 0
            now_ms = time_ns() // 1_000_000
            for event_id, relay, receiver, state, kind in page:
                conn.execute('SAVEPOINT platform_xproject_notice').close()
                try:
                    try:
                        project = _notice_destination(conn, relay, receiver)
                        subject, body = _notice_text(kind, relay, project, state)
                    except RuntimeError as exc:
                        # A preparation fault belongs to this event. A runtime
                        # fault from the filing entry still aborts the page.
                        raise ValueError(str(exc)) from exc
                    notice = submit.file_xproject_notice(
                        conn, sender, event_id, kind, subject, body, now_ms, restore_authorizer=None)
                except (ValueError, errors.EngineError) as exc:
                    conn.execute('ROLLBACK TO platform_xproject_notice').close()
                    refusals.append(NoticeRefusal(event_id, str(exc)))
                else:
                    written += notice is not None
                conn.execute('RELEASE platform_xproject_notice').close()
            return api_writer.JobOutcome(bool(written), written)

        try:
            job = _NoticeJob(frozenset({writer.ledger_file(sender)}), run)
            outcome = writer.submit(sender, job)
        except api_writer.WriterUnavailable as exc:
            outcome = api_writer.JobOutcome(False, exc, fault=exc.reason)
        except (store_layout.LayoutFault, sqlite3.Error, OSError, ValueError, RuntimeError) as exc:
            outcome = api_writer.JobOutcome(False, exc)
        if outcome.indeterminate:
            failures.append(NoticeFailure('indeterminate', selected, outcome.fault or str(outcome.value)))
        elif outcome.commit:
            filed += outcome.value
        elif outcome.fault is not None or isinstance(outcome.value, BaseException):
            kind = 'before_select' if selected is None else 'after_select'
            failures.append(NoticeFailure(kind, selected, outcome.fault or str(outcome.value)))
        stopped = outcome.fault in _SWEEP_STOP_FAULTS
        if stopped or count < _NOTICE_PAGE or cursor >= horizon:
            break
    return NoticeReport(filed, tuple(refusals), tuple(failures), cursor, stopped or stop.is_set())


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


@dataclass(frozen=True)
class AllowRow:
    sender_project_id: str
    receiver_project_id: str
    granted_at: int
    revision: int
    restore_job: str


@dataclass(frozen=True)
class CurrentAllows:
    rows: tuple[AllowRow, ...]
    unreadable: tuple[str, ...]


def current_allows(store: api_writer.StorePort) -> CurrentAllows:
    """List current allows with the pins needed for a later revoke."""
    def read(conn: sqlite3.Connection, project: str) -> tuple[AllowRow, ...]:
        restore_job = xproject.restore_generation(conn, project)
        with closing(conn.execute(
            'SELECT receiver_project_id, granted_at, revision FROM cross_project_allows '
            'WHERE revoked_at IS NULL ORDER BY receiver_project_id'
        )) as cursor:
            return tuple(AllowRow(project, receiver, granted_at, revision, restore_job)
                         for receiver, granted_at, revision in cursor)

    rows = []
    unreadable = []
    for project in sorted(store.served_projects()):
        try:
            rows.extend(store.read(project, lambda conn: read(conn, project)))
        except api_writer.WriterUnavailable as fault:
            if fault.reason != 'project_not_served':
                raise
            unreadable.append(project)
    return CurrentAllows(tuple(rows), tuple(unreadable))


_PERMISSION = 'cross_project_permission'


@dataclass(frozen=True)
class ProjectionReport:
    committed: bool = False
    indeterminate: bool = False
    fault: str | None = None
    refusal: records.QueueRefusal | None = None
    raised: int = 0
    cleared: int = 0
    deferred: tuple[held_relays.AskKey, ...] = ()
    skipped: tuple[tuple[held_relays.AskKey, str, str], ...] = ()
    inbox_inserted: int = 0
    inbox_deleted: int = 0
    inbox_receivers: tuple[str, ...] = ()


@dataclass(frozen=True)
class _ProjectionCatalogue:
    """Run Queue callbacks on this turn. Never acquire another Store job."""
    conn: sqlite3.Connection

    def catalogue(self, fn):
        return fn(self.conn)

    read_catalogue = catalogue

    def read_ledger(self, project_id, fn):
        raise records.JobUnavailable('store_held')

    catalogue_with_ledger_read = read_ledger
    callee_ledger = read_ledger


def _projection_queue(port):
    runtime = saga.QueueRuntime()
    runtime.ready = True
    return component.QueueService(port, runtime, lambda: time_ns() // 1_000_000)


def _ask_markers(catalogue, sender):
    with closing(catalogue.execute(
        'SELECT relay_id,receiver_project_id,incarnation,last_item_id '
        'FROM xproject_asks WHERE source_project_id=?', (sender,),
    )) as cursor:
        return {(relay, receiver): held_relays.AskRow((relay, receiver), incarnation, item)
                for relay, receiver, incarnation, item in cursor}


def _inbox_rows(catalogue, sender):
    with closing(catalogue.execute(
        'SELECT source_project_id,relay_id,receiver_project_id,seat_id,role,delivered_at '
        'FROM xproject_inbox WHERE source_project_id=?', (sender,),
    )) as cursor:
        return tuple(held_relays.InboxRow(*row) for row in cursor)


def _wanted_asks(ledger, sender):
    receivers = {key.receiver_project_id for key in held_relays.non_terminal(ledger)}
    revisions = {receiver: xproject.allow_revision(ledger, receiver) for receiver in sorted(receivers)}
    return held_relays.desired_asks(ledger, revisions, xproject.restore_generation(ledger, sender))


def _reconcile_projection(catalogue, ledger, sender, principal, make_queue):
    queue = make_queue(_ProjectionCatalogue(catalogue))
    desired = _wanted_asks(ledger, sender)
    conditions = queue.open_condition_items(principal, sender)
    if isinstance(conditions, records.QueueRefusal):
        return conditions
    keys = {}
    open_items = []
    for condition in conditions:
        if (condition.kind, condition.subkind) != (_PERMISSION, None):
            continue
        key = condition.condition_key
        keys[condition.item_id] = key
        open_items.append(held_relays.OpenAsk(
            condition.item_id, (key['relay_id'], key['receiver_project_id']),
            condition.pins, condition.state,
        ))
    clears = {}
    deferred = set()
    for item in held_relays.plan_clears(desired, open_items):
        result = queue.clear_condition(principal, item.item_id, _PERMISSION, None,
                                       sender, keys[item.item_id])
        if isinstance(result, records.QueueRefusal):
            return result
        clears[item.item_id] = held_relays.ClearOutcome(item.item_id, result.outcome)
        if result.outcome == 'clear_pending':
            deferred.add(item.key)

    planned = held_relays.plan_raises(sender, desired, open_items, clears, _ask_markers(catalogue, sender))
    raised = {}
    skipped = []
    stops = store_layout.open_stops(catalogue) if planned else ()
    stop_store = any(stop.scope == 'store' for stop in stops)
    stopped = {stop.project_id for stop in stops}
    for ask in planned:
        relay, receiver = ask.key
        sentence = ('Cross-project relay held: the receiving project is stopped.'
                    if stop_store or receiver in stopped else 'Allow this cross-project relay?')
        key = dict(relay_id=relay, receiver_project_id=receiver,
                   body_sha256=ask.pins['expected_body_sha256'])
        outcome = queue.run('queue.raise', dict(
            kind=_PERMISSION, subkind=None, project_id=sender, texts={'sentence': sentence},
            pins=ask.pins, condition_key=key, operation_key=ask.operation_key,
        ), principal)
        if isinstance(outcome, records.QueueRefusal):
            skipped.append((ask.key, outcome.code, outcome.cause_kind))
            continue
        raised[ask.key] = held_relays.RaiseOutcome(outcome['item_id'], outcome['replayed'],
                                                  ask.operation_key)

    accepted = tuple(ask for ask in planned if ask.key in raised)
    markers = held_relays.ask_rows_for(accepted, raised, frozenset(item.item_id for item in open_items))
    inbox = held_relays.plan_inbox(sender, held_relays.delivered_recipients(ledger),
                                  _inbox_rows(catalogue, sender))
    held_relays.apply_ask_rows(catalogue, sender, markers)
    held_relays.apply_inbox(catalogue, sender, inbox)
    return ProjectionReport(raised=len(raised),
                            cleared=sum(outcome.outcome != 'clear_pending' for outcome in clears.values()),
                            deferred=tuple(sorted(deferred)), skipped=tuple(skipped),
                            inbox_inserted=len(inbox.inserts), inbox_deleted=len(inbox.deletes),
                            inbox_receivers=tuple(sorted({row.receiver_project_id for row in inbox.inserts})))


def _wake_receivers(writer, receivers):
    """Wake parked delivery reads after the commit; a failed wake changes no report."""
    if not receivers:
        return
    try:
        store_id = writer.store_id()
    except (api_writer.WriterUnavailable, api_writer.UndeclaredFile, store_layout.LayoutFault,
            sqlite3.Error, errors.EngineError):
        return
    except Exception as error:
        _diagnose(error)
        return
    for receiver in receivers:
        # The catalogue write is durable; a wake is only a hint, so each receiver is tried.
        try:
            delivery_state.notify_admitted(store_id, receiver)
        except Exception as error:
            _diagnose(error)


def _diagnose(error):
    try:
        strings.report_diagnostic(error)
    except Exception:
        pass


def xproject_project_pass(writer: api_writer.StorePort, sender: str, principal: ServicePrincipal,
                          *, make_queue=None) -> ProjectionReport:
    """Reconcile one served sender in a catalogue write and a sender read."""
    if not isinstance(principal, ServicePrincipal) or principal.service != 'xproject_transfer':
        return ProjectionReport(fault='invalid_principal')
    if make_queue is None:
        make_queue = _projection_queue

    def run(connections):
        result = _reconcile_projection(connections['catalogue'], connections[sender],
                                       sender, principal, make_queue)
        return api_writer.JobOutcome(not isinstance(result, records.QueueRefusal), result)

    try:
        job = api_writer.DeclaredJob(store_steps.Declared('written', {sender: 'read'}), run)
        outcome = writer.submit_declared(job)
        if outcome.commit and not outcome.indeterminate:
            report = replace(outcome.value, committed=True, fault=outcome.fault)
            _wake_receivers(writer, report.inbox_receivers)
            return report
        refusal = outcome.value if isinstance(outcome.value, records.QueueRefusal) else None
        return ProjectionReport(indeterminate=outcome.indeterminate, fault=outcome.fault, refusal=refusal)
    except api_writer.WriterUnavailable as error:
        return ProjectionReport(fault=error.reason)
    except (store_layout.LayoutFault, sqlite3.Error, OSError) as error:
        return ProjectionReport(fault=type(error).__name__)
    except Exception as error:
        try:
            strings.report_diagnostic(error)
        except Exception:
            pass
        return ProjectionReport(fault='unexpected')
